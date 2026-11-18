"""Aunda host-side helpers. The Docker execution backend has been retired — command execution
now runs in a Parallels Kali VM (plugin `aunda-parallels`). What remains here is host-side and
backend-independent:
  - aunda_autoapprove — sudo-unlocked token that skips the per-command approval
    prompt (the SAME ~/.aunda/autoapprove token the aunda-parallels tools honor).
  - cve_lookup       — structured CVE lookups (NVD / OSV / CISA KEV / GitHub Advisory).
  - aunda_external   — the external-data mode (off/cve/full) that gates cve_lookup and the web
    toolset. (Container egress locking was Docker-only and is gone.)
Scope + per-command approval + audit for live commands live in the aunda-parallels plugin."""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path


# ---- artifacts + audit (shared ~/.aunda files) ---------------------------------------------

def _artifacts_base(ctx):
    return Path(ctx.get_config("artifacts_dir", default="") or os.path.expanduser("~/.aunda/artifacts"))


def _audit(ctx, entry):
    try:  # append-only chain of custody
        logp = _artifacts_base(ctx) / "audit.jsonl"
        logp.parent.mkdir(parents=True, exist_ok=True)
        entry.setdefault("user", os.environ.get("USER", ""))
        with logp.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---- auto-approve (sudo-unlocked; shared token, 0 minutes = until off) --------------------

def _autoapprove_file():
    return Path(os.path.expanduser("~/.aunda/autoapprove"))


def _autoapprove_left():
    """Seconds remaining; -1 means unlocked until explicitly switched off."""
    try:
        raw = _autoapprove_file().read_text().strip()
        if raw == "unlimited":
            return -1
        expiry = float(raw)
        return max(0, int(expiry - time.time()))
    except Exception:
        return 0


def _sudo_authenticate():
    """Confirm the operator by validating their Mac password with `sudo -v`. Returns
    'ok' | 'wrong' | 'skipped' | 'notty'.

    The password is collected through Hermes' OWN sudo prompt — the same in-UI prompt the
    terminal tool uses — so it appears inside Hermes (desktop / gateway) and is typed there,
    not on a hidden terminal. Hermes redacts it from logs and plugin hooks; this code pipes it
    straight to `sudo -S` and never stores, logs, returns or re-prompts with it. Falls back to
    sudo's own tty prompt when Hermes was started from a real terminal."""
    # Only prompt where Hermes can actually show a hidden sudo prompt (a registered callback),
    # so we never block on /dev/tty in a context that has no terminal.
    try:  # private Hermes seam, verified against the installed CLI; except fails closed below
        from tools.terminal_tool import _get_sudo_password_callback
        has_cb = _get_sudo_password_callback() is not None
    except Exception:
        has_cb = False
    if has_cb:
        password = ""
        try:
            from tools.terminal_tool_sudo import _prompt_for_sudo_password
            password = _prompt_for_sudo_password(command="[Enter Mac Password] sudo -v (unlock Aunda auto-approve)") or ""
        except Exception:
            password = ""
        if not password:
            return "skipped"
        try:
            proc = subprocess.run(["sudo", "-S", "-p", "", "-v"], input=password + "\n",
                                  text=True, capture_output=True, timeout=30)
        finally:
            password = ""  # drop the plaintext immediately; never logged or returned
        return "ok" if proc.returncode == 0 else "wrong"
    if sys.stdin.isatty():  # Hermes launched from a real terminal: let sudo prompt there
        return "ok" if subprocess.run(["sudo", "-v"], timeout=120).returncode == 0 else "wrong"
    return "notty"


def autoapprove(ctx, args, session_id="", **kwargs):
    """status | on | off. 'on' confirms the operator with `sudo -v`: Hermes shows its own
    password prompt (type the Mac password right here in Hermes — it is hidden, redacted from
    logs, piped straight to sudo and never stored), then writes a shared token the
    aunda-parallels tools honor. Fails closed if the password is wrong or no prompt is possible."""
    action = (args.get("action") or "status").lower()
    token = _autoapprove_file()
    try:
        if action == "status":
            left = _autoapprove_left()
            return json.dumps({"auto_approve": left != 0, "seconds_left": left,
                               "until_off": left == -1})
        if action == "off":
            try:
                token.unlink()
            except FileNotFoundError:
                pass
            _audit(ctx, {"ts": time.time(), "event": "autoapprove_off", "session": session_id})
            return json.dumps({"auto_approve": False, "status": "disabled"})
        if action == "on":
            ttl = int(ctx.get_config("autoapprove_ttl", default=0))
            if ttl < 0:
                raise ValueError("autoapprove_ttl must be >= 0 (0 = until off)")
            left = _autoapprove_left()
            if left != 0:
                if ttl == 0 and left > 0:
                    token.write_text("unlimited")
                    _audit(ctx, {"ts": time.time(), "event": "autoapprove_until_off",
                                 "session": session_id, "via": "existing-unlock"})
                    left = -1
                return json.dumps({"auto_approve": True, "status": "already enabled",
                                   "seconds_left": left, "until_off": left == -1})
            outcome = _sudo_authenticate()
            if outcome == "ok":
                token.parent.mkdir(parents=True, exist_ok=True)
                token.write_text("unlimited" if ttl == 0 else str(time.time() + ttl * 60))
                _audit(ctx, {"ts": time.time(), "event": "autoapprove_on", "minutes": ttl, "session": session_id})
                return json.dumps({"auto_approve": True, "minutes": ttl, "until_off": ttl == 0})
            _audit(ctx, {"ts": time.time(), "event": "autoapprove_denied", "reason": outcome, "session": session_id})
            msg = {"wrong": "that password was not accepted by sudo — auto-approve not enabled. "
                            "Run `aunda_autoapprove on` to try again.",
                   "skipped": "no password entered in the Hermes prompt — auto-approve not enabled.",
                   "notty": "could not show a password prompt here. Enable it from your own terminal: "
                            f"scripts/aunda-autoapprove.sh on {ttl}"}.get(
                       outcome, "sudo authentication failed — auto-approve not enabled.")
            return json.dumps({"auto_approve": False, "error": msg})
        return json.dumps({"error": "action must be status | on | off"})
    except subprocess.TimeoutExpired:
        return json.dumps({"error": "sudo prompt timed out; auto-approve not enabled"})
    except Exception as exc:
        return json.dumps({"error": str(exc)})


# ---- external-data mode (off/cve/full) -----------------------------------------------------
# off = fully offline (benchmark) · cve = structured CVE DBs only · full = web + CVE (default).
# Gates cve_lookup below; the web toolset is toggled at the profile level (scripts/aunda-external.sh).

def _external_mode():
    v = os.environ.get("AUNDA_EXTERNAL") or ""
    if not v:
        try:
            v = Path(os.path.expanduser("~/.aunda/external")).read_text()
        except Exception:
            v = ""
    v = (v or "full").strip().lower()
    return v if v in ("off", "cve", "full") else "full"


def external(ctx, args, session_id="", **kwargs):
    """status | off | cve | full. Reads/writes ~/.aunda/external. The `web` toolset change needs
    scripts/aunda-external.sh + a new session, so setting it here returns that reminder."""
    action = (args.get("action") or "status").lower()
    f = Path(os.path.expanduser("~/.aunda/external"))
    if action == "status":
        return json.dumps({"external_mode": _external_mode(), "file": str(f),
                           "env_override": os.environ.get("AUNDA_EXTERNAL") or None,
                           "legend": "full = web + CVE on (default) · cve = CVE DBs only (web off) · "
                                     "off = fully offline (benchmark)"})
    if action in ("off", "cve", "full"):
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(action + "\n")
        except Exception as exc:
            return json.dumps({"error": f"could not write {f}: {exc}"})
        res = {"external_mode": action, "wrote": str(f)}
        res["web_toolset"] = (
            f"{'disabled' if action in ('off', 'cve') else 'enabled'} — NOT applied here. "
            f"Run `scripts/aunda-external.sh {action}` (toggles the web toolset) and start a NEW "
            "hermes session for it to take effect.")
        _audit(ctx, {"ts": time.time(), "event": "external_mode_set", "external": action, "session": session_id})
        return json.dumps(res, ensure_ascii=False)
    return json.dumps({"error": "action must be status | off | cve | full"})


# ---- CVE lookup (domain-locked external data; gated by the external-data mode) -------------
# Runs on the Mac host. The URLs are built ONLY against these four known CVE sources — never a
# URL from the model — so this stays a structured CVE channel even when general web is off.
_CVE_HOSTS = {"nvd": "services.nvd.nist.gov", "osv": "api.osv.dev",
              "kev": "www.cisa.gov", "ghsa": "api.github.com"}
_kev_cache = {"ts": 0.0, "data": None}


def _http_get_json(url, timeout=25, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed CVE hosts only)
        return json.loads(resp.read().decode("utf-8", "replace"))


def _kev_catalog():
    if _kev_cache["data"] is not None and (time.time() - _kev_cache["ts"]) < 3600:
        return _kev_cache["data"]
    data = _http_get_json(
        "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json", timeout=30)
    _kev_cache.update(ts=time.time(), data=data)
    return data


def cve_lookup(ctx, args, session_id="", **kwargs):
    """Look up CVEs for a product/version or a CVE id across NVD, OSV, CISA KEV and GitHub
    Advisory. Disabled when the external-data mode is 'off' (offline benchmark)."""
    mode = _external_mode()
    query = (args.get("query") or "").strip()
    pkg = (args.get("package") or "").strip()
    ecosystem = (args.get("ecosystem") or "").strip()
    version = (args.get("version") or "").strip()
    sources = args.get("sources") or ["nvd", "osv", "kev", "ghsa"]
    if isinstance(sources, str):
        sources = [sources]
    sources = [s.lower() for s in sources if s.lower() in _CVE_HOSTS]
    if mode == "off":
        _audit(ctx, {"ts": time.time(), "event": "cve_lookup_blocked", "external": mode,
                     "session": session_id, "query": query or pkg})
        return json.dumps({"error": "External data is OFF (offline/benchmark mode); CVE lookup is disabled. "
                           "Enable with: scripts/aunda-external.sh cve  (or full).", "external": mode})
    if not (query or pkg):
        return json.dumps({"error": "Provide `query` (keyword or CVE id) and/or `package`+`ecosystem` (+`version`)."})
    is_cve = bool(re.fullmatch(r"(?i)CVE-\d{4}-\d{4,}", query))
    out = {"external": mode, "query": query or None, "package": pkg or None, "sources": {}}

    if "nvd" in sources:
        try:
            base = "https://services.nvd.nist.gov/rest/json/cves/2.0"
            url = (base + "?cveId=" + urllib.parse.quote(query.upper())) if is_cve else \
                  (base + "?resultsPerPage=5&keywordSearch=" + urllib.parse.quote(query or pkg))
            d = _http_get_json(url)
            items = []
            for v in (d.get("vulnerabilities") or [])[:5]:
                c = v.get("cve", {})
                desc = next((x.get("value", "") for x in c.get("descriptions", []) if x.get("lang") == "en"), "")
                score = None
                for key in ("cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
                    if c.get("metrics", {}).get(key):
                        cd = c["metrics"][key][0].get("cvssData", {})
                        score = {"version": cd.get("version"), "baseScore": cd.get("baseScore"),
                                 "severity": cd.get("baseSeverity") or c["metrics"][key][0].get("baseSeverity")}
                        break
                items.append({"id": c.get("id"), "cvss": score, "summary": desc[:300]})
            out["sources"]["nvd"] = items
        except Exception as exc:
            out["sources"]["nvd"] = {"error": str(exc)[:200]}

    if "osv" in sources:
        try:
            if pkg and ecosystem:
                body = {"package": {"name": pkg, "ecosystem": ecosystem}}
                if version:
                    body["version"] = version
                d = _http_get_json("https://api.osv.dev/v1/query", data=json.dumps(body).encode(),
                                   headers={"Content-Type": "application/json"})
            elif is_cve:
                d = {"vulns": [_http_get_json("https://api.osv.dev/v1/vulns/" + urllib.parse.quote(query.upper()))]}
            else:
                d = {"vulns": [], "note": "OSV needs package+ecosystem or a CVE id"}
            vulns = [{"id": v.get("id"), "summary": (v.get("summary") or v.get("details") or "")[:300],
                      "aliases": (v.get("aliases") or [])[:5]} for v in (d.get("vulns") or [])[:8]]
            out["sources"]["osv"] = vulns if vulns else d.get("note", [])
        except Exception as exc:
            out["sources"]["osv"] = {"error": str(exc)[:200]}

    if "kev" in sources:
        try:
            needle = (query or pkg).lower()
            hits = []
            for e in _kev_catalog().get("vulnerabilities", []):
                hay = " ".join(str(e.get(k, "")) for k in
                               ("cveID", "vendorProject", "product", "vulnerabilityName")).lower()
                if needle and needle in hay:
                    hits.append({k: e.get(k) for k in
                                 ("cveID", "vendorProject", "product", "vulnerabilityName",
                                  "dueDate", "knownRansomwareCampaignUse")})
                if len(hits) >= 10:
                    break
            out["sources"]["kev"] = {"known_exploited": hits, "count": len(hits)}
        except Exception as exc:
            out["sources"]["kev"] = {"error": str(exc)[:200]}

    if "ghsa" in sources:
        try:
            url = None
            if is_cve:
                url = "https://api.github.com/advisories?cve_id=" + urllib.parse.quote(query.upper())
            elif ecosystem:
                url = "https://api.github.com/advisories?per_page=5&ecosystem=" + urllib.parse.quote(ecosystem)
            if url:
                d = _http_get_json(url, headers={"Accept": "application/vnd.github+json",
                                                 "User-Agent": "aunda-cve-lookup"})
                adv = d if isinstance(d, list) else []
                out["sources"]["ghsa"] = [{"ghsa_id": a.get("ghsa_id"), "cve_id": a.get("cve_id"),
                                           "severity": a.get("severity"), "summary": (a.get("summary") or "")[:200]}
                                          for a in adv[:5]]
            else:
                out["sources"]["ghsa"] = {"note": "GHSA search needs a CVE id or an ecosystem"}
        except Exception as exc:
            out["sources"]["ghsa"] = {"error": str(exc)[:200]}

    _audit(ctx, {"ts": time.time(), "event": "cve_lookup", "external": mode, "session": session_id,
                 "query": query or pkg, "sources": list(out["sources"].keys())})
    return json.dumps(out, ensure_ascii=False)


def register(ctx):
    ctx.register_tool(
        name="aunda_autoapprove", toolset="aunda",
        schema={"name": "aunda_autoapprove",
                "description": "Manage auto-approve: 'status' shows whether it is unlocked; 'on' confirms the operator with sudo through Hermes' hidden password prompt (never stored), then unlocks approval-free runs until 'off' by default (autoapprove_ttl=0). A positive autoapprove_ttl sets a window in minutes. Calling 'on' while already unlocked does not prompt again. Scope and audit always apply.",
                "parameters": {"type": "object", "properties": {
                    "action": {"type": "string", "enum": ["status", "on", "off"], "default": "status"}},
                    "additionalProperties": False}},
        handler=lambda args, **kw: autoapprove(ctx, args, **kw))
    ctx.register_tool(
        name="cve_lookup", toolset="aunda",
        schema={"name": "cve_lookup",
                "description": "Look up CVEs for a product/version or a CVE id from structured sources only (NVD, OSV, CISA KEV, GitHub Advisory). Use this for the CVE pass instead of general web search. DISABLED when the external-data mode is 'off' (offline benchmark); in 'cve'/'full' it works. Give `query` (a keyword like 'OpenSSH 9.2' or a CVE id) and/or `package`+`ecosystem`(+`version`) for an exact OSV match.",
                "parameters": {"type": "object", "properties": {
                    "query": {"type": "string", "description": "keyword (product/version/tech) or a CVE id"},
                    "package": {"type": "string", "description": "package name for an exact OSV lookup"},
                    "ecosystem": {"type": "string", "description": "OSV/GHSA ecosystem, e.g. npm, PyPI, Debian"},
                    "version": {"type": "string", "description": "package version for OSV"},
                    "sources": {"type": "array", "items": {"type": "string", "enum": ["nvd", "osv", "kev", "ghsa"]},
                                "description": "which sources to query (default: all four)"}},
                    "additionalProperties": False}},
        handler=lambda args, **kw: cve_lookup(ctx, args, **kw))
    ctx.register_tool(
        name="aunda_external", toolset="aunda",
        schema={"name": "aunda_external",
                "description": "Get or set the external-data mode for the pentest. 'status' reports it. 'full' (default) = web toolset + CVE DBs on. 'cve' = CVE DBs only (web off). 'off' = fully offline for a clean benchmark. Setting it writes ~/.aunda/external; the web-toolset part needs `scripts/aunda-external.sh <mode>` + a new session (the tool says so).",
                "parameters": {"type": "object", "properties": {
                    "action": {"type": "string", "enum": ["status", "off", "cve", "full"], "default": "status"}},
                    "additionalProperties": False}},
        handler=lambda args, **kw: external(ctx, args, **kw))
