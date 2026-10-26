"""Aunda CLI adapter. The Mac owns approval; a Kali-based Docker container owns
execution. No VM, no SSH: each command runs with `docker exec`.

Any command in the Kali container is allowed, but three controls always apply, in this order:
  1. SCOPE — the target host and every host literal in the command must be in the allowlist
     (config `scope` + ~/.aunda/scope). Out of scope => blocked, never run.
  2. APPROVAL — per-command human approval on the Mac, UNLESS auto-approve is unlocked
     (a sudo-authenticated, time-limited token: aunda_autoapprove / scripts/aunda-autoapprove.sh).
     Auto-approve skips only the prompt; scope and audit still apply.
  3. AUDIT — every attempt (run, denied, blocked) is appended to <artifacts>/audit.jsonl.
The container name and image come from config/env, never from the model, so these tools can
only ever touch the configured Aunda container."""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit


def _docker():
    return os.environ.get("AUNDA_DOCKER", "docker")


def _image():
    return os.environ.get("AUNDA_IMAGE", "aunda:latest")


def _run_docker(args, timeout):
    return subprocess.run([_docker(), *args], text=True, capture_output=True, timeout=timeout)


def _normalize_target(raw):
    """Accept a bare host / host:port / [ipv6]:port OR a full http(s) URL, and break it
    down so the approval prompt and the artifact record both show exactly what is hit.
    Best-effort: an unparseable value still goes through (host stays empty)."""
    raw = (raw or "").strip()
    info = {"raw": raw, "scheme": "", "host": "", "port": None, "url": ""}
    if not raw:
        return info
    if "://" in raw:
        try:
            parts = urlsplit(raw)
            info["scheme"] = parts.scheme
            info["host"] = parts.hostname or ""
            info["port"] = parts.port
        except ValueError:
            pass
        info["url"] = raw
        return info
    match = re.fullmatch(r"\[(?P<h>[^\]]+)\](?::(?P<p>\d+))?", raw)  # [ipv6]:port
    if match:
        info["host"] = match.group("h")
        info["port"] = int(match.group("p")) if match.group("p") else None
    elif raw.count(":") == 1:  # host:port (a lone ipv6 has >1 colon)
        host, port = raw.rsplit(":", 1)
        if port.isdigit():
            info["host"], info["port"] = host, int(port)
        else:
            info["host"] = raw
    else:
        info["host"] = raw
    return info


def _container_name(ctx):
    name = ctx.get_config("container", default="aunda")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name or ""):
        raise ValueError("Configure a valid container name (plugins.entries.aunda.settings.container)")
    return name


# ---- scope enforcement -----------------------------------------------------------------

_LOOPBACK = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}  # container-local, not a net target


def _scope_hosts(ctx):
    """In-scope hosts from config `scope` and the live file ~/.aunda/scope (unioned, lower)."""
    hosts = set()
    raw = ctx.get_config("scope", default="") or ""
    hosts |= {h.strip().lower() for h in re.split(r"[,\s]+", raw) if h.strip()}
    try:
        f = Path(os.path.expanduser("~/.aunda/scope"))
        if f.exists():
            hosts |= {l.strip().lower() for l in f.read_text().splitlines()
                      if l.strip() and not l.strip().startswith("#")}
    except Exception:
        pass
    return hosts


def _hosts_in_command(command):
    found = set()
    for m in re.finditer(r'https?://([^/\s:"\'`]+)', command):
        found.add(m.group(1).lower())
    for m in re.finditer(r'\b(\d{1,3}(?:\.\d{1,3}){3})\b', command):
        found.add(m.group(1).lower())
    return found


def _scope_check(ctx, target, command):
    allow = _scope_hosts(ctx)
    if not allow:
        return True, "scope: UNRESTRICTED (set AUNDA_SCOPE / ~/.aunda/scope to lock)"
    tinfo = _normalize_target(target)
    th = (tinfo["host"] or "").lower()
    if th and th not in allow and th not in _LOOPBACK:
        return False, f"target host '{th}' not in scope {sorted(allow)}"
    for h in _hosts_in_command(command):
        if h not in allow and h not in _LOOPBACK:
            return False, f"command references out-of-scope host '{h}' (scope {sorted(allow)})"
    return True, f"scope OK {sorted(allow)}"


# ---- auto-approve (sudo-unlocked, time-limited) --------------------------------------------

def _autoapprove_file():
    return Path(os.path.expanduser("~/.aunda/autoapprove"))


def _autoapprove_left():
    """Seconds of auto-approve left, else 0. The token holds only an expiry epoch."""
    try:
        expiry = float(_autoapprove_file().read_text().strip())
        return max(0, int(expiry - time.time()))
    except Exception:
        return 0


# ---- daemon / container lifecycle ----------------------------------------------------------

def _daemon_up():
    try:
        return _run_docker(["version", "--format", "{{.Server.Version}}"], 15).returncode == 0
    except Exception:
        return False


def _ensure_daemon(wait_seconds=30):
    if _daemon_up():
        return True
    if sys.platform == "darwin":
        try:
            subprocess.run(["open", "-a", "Docker"], capture_output=True, timeout=15)
        except Exception:
            pass
        for _ in range(max(1, wait_seconds // 2)):
            time.sleep(2)
            if _daemon_up():
                return True
    return False


def _container_running(name):
    return bool(_run_docker(["ps", "-q", "-f", f"name=^{name}$"], 30).stdout.strip())


def _image_exists(image):
    return _run_docker(["image", "inspect", image], 30).returncode == 0


def _start_container(ctx):
    name = _container_name(ctx)
    image = _image()
    if _container_running(name):
        res = {"container": name, "status": "already running"}
    else:
        if not _image_exists(image):
            raise RuntimeError(f"Image '{image}' is not built yet. Build it once: scripts/aunda-docker.sh build")
        _run_docker(["rm", "-f", name], 30)
        # NET_RAW/NET_ADMIN let Kali's capability-wrapped tools (nmap, masscan, …) exec,
        # and let us lock outbound egress per the external-data mode (see _apply_egress).
        result = _run_docker(["run", "-d", "--name", name,
                              "--add-host", "host.docker.internal:host-gateway",
                              "--cap-add=NET_RAW", "--cap-add=NET_ADMIN", image], 60)
        if result.returncode:
            raise RuntimeError(f"docker run failed: {result.stderr[-500:]}")
        res = {"container": name, "status": "started"}
    res["external_mode"] = _external_mode()
    res["egress"] = _apply_egress(ctx, name)
    return res


# ---- external-data mode + container egress ------------------------------------------------
# off = fully offline (benchmark) · cve = structured CVE DBs only · full = web + CVE (default).
# The web toolset is toggled at the profile level (scripts/aunda-external.sh); here we enforce
# the other two channels: cve_lookup self-gates on this mode, and the container's outbound net
# is locked to the in-scope target(s) so the model cannot curl the internet from inside Kali.

def _external_mode():
    v = os.environ.get("AUNDA_EXTERNAL") or ""
    if not v:
        try:
            v = Path(os.path.expanduser("~/.aunda/external")).read_text()
        except Exception:
            v = ""
    v = (v or "full").strip().lower()
    return v if v in ("off", "cve", "full") else "full"


_EGRESS_SCRIPT = r'''
set -e
command -v iptables >/dev/null 2>&1 || { echo MISSING_IPTABLES >&2; exit 3; }
allow=""
for h in $SCOPE_HOSTS; do
  case "$h" in
    *[!0-9.]*) ips=$(getent ahostsv4 "$h" 2>/dev/null | awk '{print $1}' | sort -u) ;;
    *)         ips="$h" ;;
  esac
  allow="$allow $ips"
done
gw=$(getent ahostsv4 host.docker.internal 2>/dev/null | awk '{print $1}' | sort -u)
allow="$allow $gw"
iptables -F OUTPUT
iptables -A OUTPUT -o lo -j ACCEPT
iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
for ip in $allow; do [ -n "$ip" ] && iptables -A OUTPUT -d "$ip" -j ACCEPT; done
iptables -P OUTPUT DROP
echo "ALLOW:$allow"
'''


def _apply_egress(ctx, name):
    """Enforce the container's outbound policy for the current mode (best-effort, idempotent).
    full → outbound open; off/cve → allow loopback + established + in-scope targets + the
    host.docker.internal gateway, DROP the rest."""
    mode = _external_mode()
    try:
        if mode == "full":
            _run_docker(["exec", name, "bash", "-lc",
                         "command -v iptables >/dev/null 2>&1 && { iptables -P OUTPUT ACCEPT; iptables -F OUTPUT; } || true"], 30)
            return {"state": "open", "mode": mode}
        hosts = " ".join(sorted(_scope_hosts(ctx)))
        proc = _run_docker(["exec", "-e", f"SCOPE_HOSTS={hosts}", name, "bash", "-lc", _EGRESS_SCRIPT], 45)
        locked = proc.returncode == 0 and _egress_locked(name)
        return {"state": "restricted" if locked else "FAILED", "mode": mode,
                "detail": ((proc.stdout or "") + (proc.stderr or "")).strip()[-300:]}
    except Exception as exc:
        return {"state": "error", "mode": mode, "error": str(exc)}


def _egress_locked(name):
    """True iff the container's OUTPUT chain is in default-DROP (offline lockdown is active)."""
    try:
        proc = _run_docker(["exec", name, "bash", "-lc",
                            "iptables -S OUTPUT 2>/dev/null | grep -q -- '-P OUTPUT DROP' && echo LOCKED || echo OPEN"], 20)
        return "LOCKED" in (proc.stdout or "")
    except Exception:
        return False


# ---- artifacts + audit ---------------------------------------------------------------------

def _artifacts_base(ctx):
    return Path(ctx.get_config("artifacts_dir", default="") or os.path.expanduser("~/.aunda/artifacts"))


def _save_artifact(ctx, session_id, record):
    try:  # best-effort; never fail a run over it
        directory = _artifacts_base(ctx) / (session_id or "_default")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{record['run_id']}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2))
    except Exception:
        pass


def _audit(ctx, entry):
    try:  # append-only chain of custody
        logp = _artifacts_base(ctx) / "audit.jsonl"
        logp.parent.mkdir(parents=True, exist_ok=True)
        entry.setdefault("user", os.environ.get("USER", ""))
        with logp.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def ask_once(command, description):
    # Verified against the installed Hermes CLI. Fail closed if its prompt API changes.
    from tools.terminal_tool import _get_approval_callback
    from tools.approval_prompt import prompt_dangerous_approval
    callback = _get_approval_callback()
    if callback is None and not sys.stdin.isatty():
        return False
    return prompt_dangerous_approval(
        command, description, allow_permanent=False, allow_session=False,
        approval_callback=callback) == "once"


# ---- tools ---------------------------------------------------------------------------------

def up(ctx, args, session_id="", **kwargs):
    try:
        if not _ensure_daemon():
            return json.dumps({"error": "Docker daemon is not running and could not be started. Open Docker Desktop and retry."})
        return json.dumps(_start_container(ctx), ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


def down(ctx, args, session_id="", **kwargs):
    try:
        name = _container_name(ctx)
        if not _daemon_up():
            return json.dumps({"container": name, "status": "daemon not running (nothing to stop)"})
        result = _run_docker(["rm", "-f", name], 60)
        if result.returncode and "No such container" not in result.stderr:
            return json.dumps({"error": result.stderr[-500:]})
        return json.dumps({"container": name, "status": "stopped"}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


def autoapprove(ctx, args, session_id="", **kwargs):
    """status | on | off. 'on' authenticates the operator with `sudo -v` (the password is
    typed into sudo's OWN prompt on the terminal; this code never sees, stores or transmits
    it) and writes a time-limited token. Fails closed where sudo cannot prompt."""
    action = (args.get("action") or "status").lower()
    token = _autoapprove_file()
    try:
        if action == "status":
            left = _autoapprove_left()
            return json.dumps({"auto_approve": left > 0, "seconds_left": left})
        if action == "off":
            try:
                token.unlink()
            except FileNotFoundError:
                pass
            _audit(ctx, {"ts": time.time(), "event": "autoapprove_off", "session": session_id})
            return json.dumps({"auto_approve": False, "status": "disabled"})
        if action == "on":
            ttl = int(ctx.get_config("autoapprove_ttl", default=15) or 15)
            result = subprocess.run(["sudo", "-v"], timeout=120)  # inherits tty; no password captured
            if result.returncode != 0:
                return json.dumps({"error": "sudo authentication failed or no terminal to prompt. "
                                   f"Enable from your terminal: scripts/aunda-autoapprove.sh on {ttl}"})
            token.parent.mkdir(parents=True, exist_ok=True)
            token.write_text(str(time.time() + ttl * 60))
            _audit(ctx, {"ts": time.time(), "event": "autoapprove_on", "minutes": ttl, "session": session_id})
            return json.dumps({"auto_approve": True, "minutes": ttl})
        return json.dumps({"error": "action must be status | on | off"})
    except subprocess.TimeoutExpired:
        return json.dumps({"error": "sudo prompt timed out; auto-approve not enabled"})
    except Exception as exc:
        return json.dumps({"error": str(exc)})


def run_command(ctx, args, session_id="", **kwargs):
    run_id = uuid.uuid4().hex[:12]
    try:
        name = _container_name(ctx)
        command = (args.get("command") or "").strip()
        target = args.get("target") or ""
        explanation = args.get("explanation") or ""
        timeout = int(args.get("timeout", 300))
        if not command:
            raise ValueError("Empty command")

        in_scope, scope_msg = _scope_check(ctx, target, command)
        if not in_scope:
            _audit(ctx, {"ts": time.time(), "run_id": run_id, "session": session_id,
                         "target": target, "command": command, "mode": "blocked", "reason": scope_msg})
            return json.dumps({"error": f"Out of scope — not run. {scope_msg}", "run_id": run_id})

        if not _container_running(name):  # bring Aunda up on demand
            if not _ensure_daemon():
                return json.dumps({"error": "Docker daemon is not running and could not be started. Open Docker Desktop and retry."})
            _start_container(ctx)

        # External-data mode: in off/cve the container must NOT reach the internet. Fail closed
        # if the egress lockdown is not in place (so an offline benchmark can never leak).
        ext_mode = _external_mode()
        if ext_mode in ("off", "cve") and not _egress_locked(name):
            eg = _apply_egress(ctx, name)
            if not _egress_locked(name):
                _audit(ctx, {"ts": time.time(), "run_id": run_id, "session": session_id,
                             "target": target, "command": command, "mode": "blocked", "external": ext_mode,
                             "reason": f"egress lockdown not in place: {eg}"})
                return json.dumps({"error": f"External mode '{ext_mode}' requires the container's outbound net to be "
                                   f"locked to the target, but that is not in place ({eg}). Command NOT run (fail-closed). "
                                   "Ensure iptables + NET_ADMIN in the container, or switch to full.", "run_id": run_id})

        tinfo = _normalize_target(target)
        tgt_desc = target or "(unspecified)"
        if tinfo["host"]:
            parsed = f"host={tinfo['host']}" + (f" port={tinfo['port']}" if tinfo["port"] else "")
            tgt_desc = f"{target}  [{parsed}]"
        description = (f"Run inside Aunda container '{name}'; target: {tgt_desc}; "
                       f"timeout: {timeout}s; {scope_msg}\n{explanation}")

        if _autoapprove_left() > 0:
            mode = "auto"
        elif ask_once(command, description):
            mode = "manual"
        else:
            _audit(ctx, {"ts": time.time(), "run_id": run_id, "session": session_id,
                         "target": target, "command": command, "mode": "denied"})
            return json.dumps({"denied": True, "run_id": run_id,
                               "message": "No human approval; command was not run. Do not retry without user instruction."})

        proc = _run_docker(["exec", name, "bash", "-lc", command], timeout + 30)
        record = {"run_id": run_id, "session_id": session_id, "target": target,
                  "target_info": tinfo, "command": command, "approval": mode, "scope": scope_msg,
                  "external": ext_mode, "returncode": proc.returncode, "stdout": proc.stdout,
                  "stderr": proc.stderr[-4000:], "ts": time.time()}
        _save_artifact(ctx, session_id, record)
        _audit(ctx, {"ts": record["ts"], "run_id": run_id, "session": session_id,
                     "target": target, "command": command, "mode": mode, "external": ext_mode,
                     "returncode": proc.returncode})
        return json.dumps(record, ensure_ascii=False)
    except subprocess.TimeoutExpired:
        return json.dumps({"error": "docker exec timed out; execution state is unknown. "
                           "Check status; do not auto-retry.", "run_id": run_id})
    except Exception as exc:
        return json.dumps({"error": str(exc), "run_id": run_id})


def status(ctx, args, session_id="", **kwargs):
    try:
        name = _container_name(ctx)
        directory = _artifacts_base(ctx) / (session_id or "_default")
        files = sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime,
                       reverse=True)[:20] if directory.exists() else []
        records = []
        for path in files:
            try:
                data = json.loads(path.read_text())
                records.append({k: data.get(k) for k in
                                ("run_id", "target", "command", "approval", "returncode", "ts")})
            except Exception:
                continue
        return json.dumps({"container": name, "running": _daemon_up() and _container_running(name),
                           "auto_approve_seconds_left": _autoapprove_left(), "records": records},
                          ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


# ---- CVE lookup (domain-locked external data; gated by the external-data mode) -------------
# Runs on the Mac host (the Hermes process), independent of the container's egress lock. The
# URLs are built ONLY against these four known CVE sources — never a URL from the model — so
# this stays a structured CVE channel even when general web + container internet are off.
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


def external(ctx, args, session_id="", **kwargs):
    """status | off | cve | full. Reads/writes ~/.aunda/external and re-applies the container
    egress lock immediately. The `web` toolset change needs scripts/aunda-external.sh + a new
    session, so setting it here returns that reminder."""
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
        try:
            name = _container_name(ctx)
            if _daemon_up() and _container_running(name):
                res["egress"] = _apply_egress(ctx, name)
        except Exception as exc:
            res["egress"] = {"error": str(exc)}
        res["web_toolset"] = (
            f"{'disabled' if action in ('off', 'cve') else 'enabled'} — NOT applied here. "
            f"Run `scripts/aunda-external.sh {action}` (toggles the web toolset) and start a NEW "
            "hermes session for it to take effect.")
        _audit(ctx, {"ts": time.time(), "event": "external_mode_set", "external": action, "session": session_id})
        return json.dumps(res, ensure_ascii=False)
    return json.dumps({"error": "action must be status | off | cve | full"})


def register(ctx):
    ctx.register_tool(
        name="aunda_run_command", toolset="aunda",
        schema={"name": "aunda_run_command",
                "description": "Run ANY command in the Kali Aunda container (full Kali CLI toolset) via docker exec. Enforces the in-scope host allowlist (out-of-scope is blocked), logs every attempt to the audit trail, and requires human approval on the Mac per command — unless auto-approve is unlocked (aunda_autoapprove), which skips only the prompt (scope + audit still apply). Auto-starts the container if needed. No automatic retry after denial or a transport failure.",
                "parameters": {"type": "object", "properties": {
                    "command": {"type": "string"},
                    "target": {"type": "string"},
                    "explanation": {"type": "string"},
                    "timeout": {"type": "integer", "minimum": 1, "maximum": 3600, "default": 300}},
                    "required": ["command", "target", "explanation"],
                    "additionalProperties": False}},
        handler=lambda args, **kw: run_command(ctx, args, **kw))
    ctx.register_tool(
        name="aunda_autoapprove", toolset="aunda",
        schema={"name": "aunda_autoapprove",
                "description": "Manage auto-approve: 'status' shows time left; 'on' authenticates the operator via sudo (password typed into sudo's own prompt — never seen or stored here) and unlocks approval-free runs for a time window; 'off' relocks. Scope checks and the audit log always apply, even while on.",
                "parameters": {"type": "object", "properties": {
                    "action": {"type": "string", "enum": ["status", "on", "off"], "default": "status"}},
                    "additionalProperties": False}},
        handler=lambda args, **kw: autoapprove(ctx, args, **kw))
    ctx.register_tool(
        name="aunda_up", toolset="aunda",
        schema={"name": "aunda_up",
                "description": "Start the Aunda Docker container (and Docker Desktop if needed) so pentest commands can run. Safe to call when it is already up. No approval prompt; the image must be built first (scripts/aunda-docker.sh build).",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
        handler=lambda args, **kw: up(ctx, args, **kw))
    ctx.register_tool(
        name="aunda_down", toolset="aunda",
        schema={"name": "aunda_down",
                "description": "Stop and remove the Aunda Docker container to free resources. Safe to call when it is already stopped. No approval prompt.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
        handler=lambda args, **kw: down(ctx, args, **kw))
    ctx.register_tool(
        name="aunda_session_status", toolset="aunda",
        schema={"name": "aunda_session_status",
                "description": "Report whether the Aunda container is running, auto-approve time left, and the latest 20 command records for this session (target, command, approval mode, return code).",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
        handler=lambda args, **kw: status(ctx, args, **kw))
    ctx.register_tool(
        name="cve_lookup", toolset="aunda",
        schema={"name": "cve_lookup",
                "description": "Look up CVEs for a product/version or a CVE id from structured sources only (NVD, OSV, CISA KEV, GitHub Advisory). Use this for the CVE pass instead of general web search. DISABLED when the external-data mode is 'off' (offline benchmark); in 'cve'/'full' it works. Runs host-side, so it is unaffected by the container's egress lock. Give `query` (a keyword like 'OpenSSH 9.2' or a CVE id) and/or `package`+`ecosystem`(+`version`) for an exact OSV match.",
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
                "description": "Get or set the external-data mode for the pentest. 'status' reports it. 'full' (default) = web toolset + CVE DBs + container internet all ON. 'cve' = CVE DBs only (web off, container internet cut). 'off' = fully offline for a clean benchmark. Setting it writes ~/.aunda/external and re-applies the container egress lock now; the web-toolset part needs `scripts/aunda-external.sh <mode>` + a new session (the tool says so). Default stays 'full' unless changed.",
                "parameters": {"type": "object", "properties": {
                    "action": {"type": "string", "enum": ["status", "off", "cve", "full"], "default": "status"}},
                    "additionalProperties": False}},
        handler=lambda args, **kw: external(ctx, args, **kw))
