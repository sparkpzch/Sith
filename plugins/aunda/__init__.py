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
        return {"container": name, "status": "already running"}
    if not _image_exists(image):
        raise RuntimeError(f"Image '{image}' is not built yet. Build it once: scripts/aunda-docker.sh build")
    _run_docker(["rm", "-f", name], 30)
    # NET_RAW/NET_ADMIN let Kali's capability-wrapped tools (nmap, masscan, …) exec.
    result = _run_docker(["run", "-d", "--name", name,
                          "--add-host", "host.docker.internal:host-gateway",
                          "--cap-add=NET_RAW", "--cap-add=NET_ADMIN", image], 60)
    if result.returncode:
        raise RuntimeError(f"docker run failed: {result.stderr[-500:]}")
    return {"container": name, "status": "started"}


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
                  "returncode": proc.returncode, "stdout": proc.stdout,
                  "stderr": proc.stderr[-4000:], "ts": time.time()}
        _save_artifact(ctx, session_id, record)
        _audit(ctx, {"ts": record["ts"], "run_id": run_id, "session": session_id,
                     "target": target, "command": command, "mode": mode,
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
