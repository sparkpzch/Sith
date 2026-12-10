"""Aunda Parallels adapter. The Mac owns approval; a Parallels **Kali VM** owns execution —
replacing the Docker backend. Each command runs over SSH into the VM (`ssh -i <key> user@ip`),
so the VM's passed-through USB WiFi radio (monitor mode) is reachable — something Docker on
macOS cannot do.

The same three controls as the Docker plugin always apply, in this order:
  1. SCOPE — the target host and every host literal in the command must be in the allowlist
     (config `scope` + ~/.aunda/scope). Out of scope => blocked, never run.
  2. APPROVAL — every command is confirmed through Hermes' own approval gate
     (`request_tool_approval`), which surfaces on the CLI AND in the desktop / gateway UI, so the
     prompt actually pops up however Hermes is run. Pick [s]ession / [a]lways once to stop the
     per-command loop. By default (config `autoapprove_default`, on) the first command also tries
     to unlock sudo-gated auto-approve (`autoapprove_ttl`, 0 = until off) via Hermes' sudo
     prompt where one is available (CLI / registered callback); where it is not, it silently falls
     back to the normal approval popup — no hang, no re-nag. Set autoapprove_default=false to skip
     the sudo unlock. Either way approval skips only the prompt — scope and audit still apply, and
     Wi-Fi capture uses an exact native-confirmed plan and disruptive deauth needs fresh approval
     every run. The window is the shared ~/.aunda/autoapprove token (also set by aunda_autoapprove).
     wifi_crack is offline (reads a local capture, no radio, no target traffic): its exact plan
     is confirmed once before ONE detached job, not separately for each phase.
  3. AUDIT — every attempt (run, denied, blocked) is appended to <artifacts>/audit.jsonl.
The VM name, ssh target and key come from config/env, never from the model, so these tools can
only ever reach the configured Kali VM."""
import base64
import contextvars
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit


_scan_name = 'sith_wifi_scan'
if _scan_name not in sys.modules:
    _scan_spec = importlib.util.spec_from_file_location(_scan_name, Path(__file__).with_name('wifi_scan.py'))
    sys.modules[_scan_name] = importlib.util.module_from_spec(_scan_spec)
    _scan_spec.loader.exec_module(sys.modules[_scan_name])
_scan = sys.modules[_scan_name]


_mitm_spec = importlib.util.spec_from_file_location('aunda_wifi_mitm', Path(__file__).with_name('wifi_mitm.py'))
_mitm = importlib.util.module_from_spec(_mitm_spec)
_mitm_spec.loader.exec_module(_mitm)

_assess_spec = importlib.util.spec_from_file_location('aunda_wifi_assess', Path(__file__).with_name('wifi_assess.py'))
_assess = importlib.util.module_from_spec(_assess_spec)
_assess_spec.loader.exec_module(_assess)



def _workflow_module(name):
    spec = importlib.util.spec_from_file_location('aunda_' + name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_state = _workflow_module('wifi_state')
_bench = _workflow_module('benchmark_cache')
_hints = _workflow_module('hint_store')
_progress = _workflow_module('wifi_progress')
_report = _workflow_module('wifi_report')
_watch = _workflow_module('wifi_watch')
_radius = _workflow_module('wifi_radius')
_capture_plans = {}
_benchmark_record = contextvars.ContextVar('wifi_benchmark_record', default=None)


def _action_plan(kind, start, description):
    plan_id = start.get('plan_id') or uuid.uuid4().hex[:12]
    return {'approval_kind': kind, 'plan_id': plan_id, 'start_args': start,
            'confirmation': f'Confirm Wi-Fi {kind} plan {plan_id}: {description}',
            'next': 'Show these exact facts/effects, ask native clarify with plan_id, then execute exact start_args.'}


def wifi_hints(ctx, args, session_id='', **kwargs):
    try:
        bssid = _hints.target(args.get('bssid'))
        old = _hints.load(_state, bssid)
        action = args.get('action', 'read')
        if action == 'read':
            return json.dumps({'bssid': bssid, 'hints': old, 'provenance': 'previously human-confirmed', 'read_only': True})
        if action not in ('propose', 'save'):
            raise ValueError('action must be read, propose or save')
        new = _hints.merged(old, args.get('hints', {}), args.get('clear', []))
        _advise_from_hints(new)  # Preserve the advisor's contradiction checks.
        if action == 'propose':
            start = {'action': 'save', 'bssid': bssid, 'hints': args.get('hints', {}),
                     'clear': args.get('clear', []), 'expected': old}
            return json.dumps({**_action_plan('hints', start, json.dumps({'bssid': bssid, 'confirmed_facts': new}, ensure_ascii=False)),
                               'diff': _hints.diff(old, new)}, ensure_ascii=False)
        clean = {k: v for k, v in args.items() if k != '_approval_ticket'}
        if not _scan.action_consume(args.get('_approval_ticket'), session_id, 'wifi_hints', clean):
            raise ValueError('Hint persistence requires native confirmation of exact facts')
        new, diff = _hints.save(_state, bssid, args.get('hints', {}), args.get('clear', []),
                                {'approval': 'native_exact_plan', 'session': session_id}, args.get('expected'))
        _audit(ctx, {'event': 'wifi_hints_confirmed', 'session_id': session_id, 'bssid': bssid,
                     'fields': sorted(new)})
        return json.dumps({'status': 'saved', 'bssid': bssid, 'hints': new, 'diff': diff}, ensure_ascii=False)
    except (ValueError, OSError, TypeError) as exc:
        return json.dumps({'error': str(exc)})


def wifi_progress(ctx, args, session_id='', **kwargs):
    try:
        return json.dumps(_progress.handle(globals(), ctx, args, session_id))
    except (ValueError, OSError, TypeError) as exc:
        return json.dumps({'error': str(exc)})


def wifi_assess(ctx, args, session_id="", **kwargs):
    return json.dumps(_assess.assess(_artifacts_base(ctx), args), ensure_ascii=False)


def wifi_preflight(ctx, args, session_id="", **kwargs):
    try:
        return json.dumps(_report.preflight(globals(), ctx, args, session_id), ensure_ascii=False)
    except (ValueError, OSError, TypeError) as exc:
        return json.dumps({'error': str(exc)})


def wifi_report(ctx, args, session_id="", **kwargs):
    try:
        return json.dumps(_report.report(globals(), ctx, args, session_id), ensure_ascii=False)
    except (ValueError, OSError, TypeError) as exc:
        return json.dumps({'error': str(exc)})


def wifi_prune(ctx, args, session_id="", **kwargs):
    try:
        return json.dumps(_report.prune(globals(), ctx, args, session_id), ensure_ascii=False)
    except (ValueError, OSError, TypeError) as exc:
        return json.dumps({'error': str(exc)})


def wifi_watch(ctx, args, session_id="", **kwargs):
    try:
        return json.dumps(_watch.dispatch(globals(), ctx, args, session_id), ensure_ascii=False)
    except (ValueError, OSError, TypeError) as exc:
        return json.dumps({'error': str(exc)})


def wifi_mitm(ctx, args, session_id="", **kwargs):
    return _mitm.handle(globals(), ctx, args, session_id)


def wifi_radius(ctx, args, session_id="", **kwargs):
    return _radius.handle(globals(), ctx, args, session_id)


# ---- VM / SSH backend ----------------------------------------------------------------------

def _prlctl():
    env = os.environ.get("AUNDA_PRLCTL")
    if env:
        return env
    return "/usr/local/bin/prlctl" if Path("/usr/local/bin/prlctl").exists() else "prlctl"


def _vm_name(ctx):
    name = ctx.get_config("vm", default="") or os.environ.get("AUNDA_PARALLELS_VM") or "Kali Linux 2026.2 ARM64"
    # Used only as a prlctl argument; keep it to a sane VM-name/UUID charset.
    if not re.fullmatch(r"[A-Za-z0-9 ._:{}-]+", name):
        raise ValueError("Configure a valid Parallels VM name (plugins.entries.aunda-parallels.settings.vm)")
    return name


# The VM's IP is DHCP and changes — NEVER hardcode it. Discover it from Parallels each time
# (briefly cached), using the configured user. AUNDA_PARALLELS_SSH pins it only if the operator
# explicitly sets one; config/last-known are fallbacks when discovery can't see the VM.
_VM_IP_CACHE = {"ip": None, "ts": 0.0}


def _discover_vm_ip(ctx):
    """Current IPv4 of the Kali VM as Parallels reports it (`prlctl list -f`), or None."""
    try:
        vm = _vm_name(ctx)
        proc = _prlctl_run(["list", "-a", "-f"], 15)
    except Exception:
        return None
    for line in (proc.stdout or "").splitlines():
        if vm not in line:
            continue
        for ip in re.findall(r"(?:\d{1,3}\.){3}\d{1,3}", line):
            if ip != "0.0.0.0" and not ip.startswith(("0.", "127.", "169.254.")):
                return ip
    return None


def _vm_ip(ctx):
    """Discovered VM IP, cached ~60s in-process and mirrored to ~/.aunda/vm-ip as a last-known."""
    now = time.time()
    if _VM_IP_CACHE["ip"] and now - _VM_IP_CACHE["ts"] < 60:
        return _VM_IP_CACHE["ip"]
    ip = _discover_vm_ip(ctx)
    if ip:
        _VM_IP_CACHE.update(ip=ip, ts=now)
        try:
            f = Path(os.path.expanduser("~/.aunda/vm-ip"))
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(ip)
        except Exception:
            pass
    return ip


def _cached_vm_ip():
    try:
        return Path(os.path.expanduser("~/.aunda/vm-ip")).read_text().strip() or None
    except Exception:
        return None


def _ssh_user(ctx):
    try:
        cfg = (ctx.get_config("ssh_target", default="") if ctx else "") or ""
    except Exception:
        cfg = ""
    pin = cfg or os.environ.get("AUNDA_PARALLELS_SSH") or ""
    if "@" in pin:
        return pin.split("@", 1)[0].strip() or "parallels"
    return (os.environ.get("AUNDA_PARALLELS_USER") or "parallels").strip()


def _ssh_target(ctx):
    """user@host for the VM. Host is auto-discovered from Parallels (DHCP-proof) — no IP is ever
    hardcoded. Order: explicit AUNDA_PARALLELS_SSH pin > live discovery > configured value >
    last-known cache. Empty string => caller reports a clear 'cannot find the VM' message."""
    pin = (os.environ.get("AUNDA_PARALLELS_SSH") or "").strip()
    if pin:
        return pin
    user = _ssh_user(ctx)
    ip = _vm_ip(ctx)
    if ip:
        return f"{user}@{ip}"
    try:
        cfg = ((ctx.get_config("ssh_target", default="") if ctx else "") or "").strip()
    except Exception:
        cfg = ""
    if cfg:
        return cfg
    cached = _cached_vm_ip()
    return f"{user}@{cached}" if cached else ""


def _ssh_key(ctx):
    raw = (ctx.get_config("ssh_key", default="") or os.environ.get("AUNDA_PARALLELS_SSH_KEY")
           or "~/.ssh/aunda_kali")
    return os.path.expanduser(raw)


def _runs_on(ctx, where="vm"):
    """A human 'which machine ran this' badge for tool results — the VM-vs-macOS UI indicator.
    where='mac' => the Mac host (GPU/offline); anything else => the Kali VM in Parallels."""
    if where == "mac":
        return "💻 Mac host (macOS)"
    try:
        return f"🐧 Kali VM (Parallels: {_vm_name(ctx)})"
    except Exception:
        return "🐧 Kali VM (Parallels)"


def _ssh_base(ctx):
    return ["ssh", "-i", _ssh_key(ctx),
            "-o", "BatchMode=yes",               # fail fast if the key is not authorized (never prompt)
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=10",
            _ssh_target(ctx)]


def _ssh_exec(ctx, command, timeout):
    """Run `command` in the VM through a login shell. The command is quoted once for the remote
    shell, so the local argv stays a single opaque string ssh forwards verbatim."""
    remote = "bash -lc " + shlex.quote(command)
    return subprocess.run([*_ssh_base(ctx), remote], text=True, capture_output=True, timeout=timeout)


def _vm_reachable(ctx):
    """(ok, detail). ok iff SSH into the VM works right now."""
    if not _ssh_target(ctx):
        return False, ("Could not determine the Kali VM IP from Parallels — is the VM running with "
                       "Parallels Tools installed? Start it (aunda_vm_up), or pin AUNDA_PARALLELS_SSH=user@ip.")
    try:
        proc = _ssh_exec(ctx, "echo __aunda_ok__", 15)
        if proc.returncode == 0 and "__aunda_ok__" in (proc.stdout or ""):
            return True, "ssh ok"
        if proc.returncode == 255:
            return False, "ssh unreachable — enable sshd in the VM (`sudo systemctl enable ssh --now`) and authorize the key (`ssh-copy-id -i " + _ssh_key(ctx) + ".pub " + _ssh_target(ctx) + "`)"
        return False, ((proc.stderr or proc.stdout or "").strip()[-300:] or "ssh failed")
    except subprocess.TimeoutExpired:
        return False, "ssh timed out (VM down or network blocked?)"
    except Exception as exc:
        return False, str(exc)


def _prlctl_run(args, timeout=30):
    return subprocess.run([_prlctl(), *args], text=True, capture_output=True, timeout=timeout)


def _vm_state(ctx):
    """VM power state via `prlctl list` (works on Parallels Standard; `prlctl status` does not).
    Returns e.g. 'running' / 'stopped' / 'suspended', or '' if unknown."""
    try:
        vm = _vm_name(ctx)
        proc = _prlctl_run(["list", "-a", "-o", "status,name"], 20)
        for line in (proc.stdout or "").splitlines()[1:]:  # skip header
            parts = line.rstrip().split(None, 1)            # status, then name (may hold spaces)
            if len(parts) == 2 and parts[1].strip() == vm:
                return parts[0].strip()
    except Exception:
        pass
    return ""


# ---- target parsing + scope enforcement (same contract as the Docker plugin) ----------------

def _normalize_target(raw):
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
    elif raw.count(":") == 1:
        host, port = raw.rsplit(":", 1)
        if port.isdigit():
            info["host"], info["port"] = host, int(port)
        else:
            info["host"] = raw
    else:
        info["host"] = raw
    return info


_LOOPBACK = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}  # VM-local, not a net target


def _scope_hosts(ctx):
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


# ---- auto-approve (shared token with the Docker plugin) ------------------------------------

def _autoapprove_left():
    """Seconds remaining; -1 means unlocked until explicitly switched off."""
    try:
        raw = Path(os.path.expanduser("~/.aunda/autoapprove")).read_text().strip()
        if raw == "unlimited":
            return -1
        expiry = float(raw)
        return max(0, int(expiry - time.time()))
    except Exception:
        return 0


# Sessions that declined the one-time auto-unlock this process — so we never re-prompt the
# sudo dialog on every command; they fall back to the normal per-command approval instead.
_autoapprove_declined: set = set()

# (session_id, bssid) pairs for which a human already approved deauth this session. deauth stays
# gated — but only ONCE per target per authorized session, not on every single capture call.
# Honoured only while the auto-approve window is open; a new target or a new/expired session
# re-prompts. This trims the repeated-consent nag without weakening the real disruption gate.
_deauth_approved: set = set()


def _autoapprove_ttl(ctx):
    ttl = int(ctx.get_config("autoapprove_ttl", default=0))
    if ttl < 0:
        raise ValueError("autoapprove_ttl must be >= 0 (0 = until off)")
    return ttl


def _autoapprove_default(ctx):
    """Config `autoapprove_default` (default ON): when a command needs approval and the window
    is closed, unlock auto-approve once via the sudo-password prompt instead of asking per
    command. Set to false/0/off to keep the old per-command approval behaviour."""
    v = ctx.get_config("autoapprove_default", default=True)
    return str(v).strip().lower() not in ("0", "false", "no", "off", "")


def _sudo_authenticate():
    """Confirm the operator by validating their Mac password with `sudo -v`, collecting it
    through Hermes' OWN in-UI sudo prompt (hidden, redacted from logs, piped straight to sudo,
    never stored or returned). Falls back to sudo's tty prompt when Hermes runs from a real
    terminal. Returns 'ok' | 'wrong' | 'skipped' | 'notty'."""
    try:  # private Hermes seam, verified against the installed CLI; except fails closed below
        from tools.terminal_tool import _get_sudo_password_callback
        has_cb = _get_sudo_password_callback() is not None
    except Exception:
        has_cb = False
    if has_cb:  # Hermes can show a hidden sudo prompt (CLI panel / registered callback)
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
            password = ""  # drop the plaintext immediately
        return "ok" if proc.returncode == 0 else "wrong"
    if sys.stdin.isatty():  # a real terminal: let sudo prompt there
        return "ok" if subprocess.run(["sudo", "-v"], timeout=120).returncode == 0 else "wrong"
    return "notty"  # no sudo prompt possible here — caller falls back to the approval popup


def _unlock_autoapprove(ctx, session_id):
    """Switch auto-approve ON for the window by confirming sudo (the Hermes password prompt),
    then writing the shared ~/.aunda/autoapprove token. True if now unlocked. A decline is
    remembered for the session so the user is not re-prompted on every command."""
    if _autoapprove_left() != 0:
        return True
    if session_id in _autoapprove_declined:
        return False
    ttl = _autoapprove_ttl(ctx)
    outcome = _sudo_authenticate()
    if outcome == "ok":
        tok = Path(os.path.expanduser("~/.aunda/autoapprove"))
        tok.parent.mkdir(parents=True, exist_ok=True)
        tok.write_text("unlimited" if ttl == 0 else str(time.time() + ttl * 60))
        _audit(ctx, {"ts": time.time(), "event": "autoapprove_on", "minutes": ttl,
                     "session": session_id, "via": "auto-default"})
        return True
    _autoapprove_declined.add(session_id)
    _audit(ctx, {"ts": time.time(), "event": "autoapprove_auto_declined",
                 "reason": outcome, "session": session_id})
    return False


# ---- artifacts + audit (same files as the Docker plugin) -----------------------------------

def _artifacts_base(ctx):
    return Path(ctx.get_config("artifacts_dir", default="") or os.path.expanduser("~/.aunda/artifacts"))


def _save_artifact(ctx, session_id, record):
    try:
        directory = _artifacts_base(ctx) / (session_id or "_default")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{record['run_id']}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2))
    except Exception:
        pass


def _audit(ctx, entry):
    try:
        logp = _artifacts_base(ctx) / "audit.jsonl"
        logp.parent.mkdir(parents=True, exist_ok=True)
        entry.setdefault("user", os.environ.get("USER", ""))
        entry.setdefault("backend", "parallels")
        with logp.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def ask_once(command, description, rule_key="aunda_vm_run"):
    """Human approval through Hermes' transport-agnostic gate (request_tool_approval): it surfaces
    on the CLI prompt AND the desktop / gateway UI — unlike the CLI-only prompt_dangerous_approval,
    which never pops up under the app. `rule_key` sets the allowlist grain: a STABLE key lets the
    user pick [s]ession / [a]lways once to stop the per-command loop; a UNIQUE-per-call key forces
    a fresh prompt every time (deauth). Falls back to the CLI prompt on older Hermes; fails closed
    (no approval) when no human or gateway can be reached."""
    try:  # the documented plugin approval entry point; handles CLI + gateway + fail-closed
        from tools.approval import request_tool_approval
        from tools.terminal_tool import _get_approval_callback
        res = request_tool_approval("aunda_vm_run", description, rule_key=rule_key,
                                    approval_callback=_get_approval_callback())
        return bool(res.get("approved"))
    except Exception:
        pass
    try:  # legacy CLI-only Hermes
        from tools.terminal_tool import _get_approval_callback
        from tools.approval_prompt import prompt_dangerous_approval
        callback = _get_approval_callback()
        if callback is None and not sys.stdin.isatty():
            return False
        return prompt_dangerous_approval(command, description, allow_permanent=False,
                                         allow_session=False, approval_callback=callback) == "once"
    except Exception:
        return False


# ---- lifecycle -----------------------------------------------------------------------------

def up(ctx, args, session_id="", **kwargs):
    try:
        vm = _vm_name(ctx)
        state = _vm_state(ctx)
        note = None
        if state != "running":
            out = ((lambda p: (p.stdout or "") + (p.stderr or ""))(_prlctl_run(["start", vm], 60))).strip()
            if "Pro or Business" in out:
                note = "prlctl start needs Parallels Pro/Business — start the VM from the Parallels GUI, then retry."
            state = _vm_state(ctx) or state
        ok, detail = _vm_reachable(ctx)
        res = {"vm": vm, "vm_state": state or "unknown", "ssh": "ok" if ok else detail}
        if note:
            res["note"] = note
        return json.dumps(res, ensure_ascii=False)
    except FileNotFoundError:
        return json.dumps({"error": "prlctl not found — is Parallels Desktop installed?"})
    except Exception as exc:
        return json.dumps({"error": str(exc)})


def down(ctx, args, session_id="", **kwargs):
    try:
        vm = _vm_name(ctx)
        out = ((lambda p: (p.stdout or "") + (p.stderr or ""))(_prlctl_run(["stop", vm], 90))).strip()
        if "Pro or Business" in out:
            return json.dumps({"vm": vm, "status": _vm_state(ctx) or "unknown",
                               "note": "prlctl stop needs Parallels Pro/Business — stop the VM from the Parallels GUI."},
                              ensure_ascii=False)
        return json.dumps({"vm": vm, "status": "stopped", "prlctl": out[-300:]}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


def status(ctx, args, session_id="", **kwargs):
    try:
        vm = _vm_name(ctx)
        vm_state = _vm_state(ctx) or "unknown"
        ok, detail = _vm_reachable(ctx)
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
        return json.dumps({"vm": vm, "vm_state": vm_state, "ssh_reachable": ok, "ssh_detail": detail,
                           "ssh_target": _ssh_target(ctx), "auto_approve_seconds_left": _autoapprove_left(),
                           "records": records}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": str(exc)})


# ---- run a command in the VM ---------------------------------------------------------------

def run_command(ctx, args, session_id="", **kwargs):
    run_id = uuid.uuid4().hex[:12]
    try:
        vm = _vm_name(ctx)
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

        ok, detail = _vm_reachable(ctx)
        if not ok:
            _audit(ctx, {"ts": time.time(), "run_id": run_id, "session": session_id,
                         "target": target, "command": command, "mode": "blocked", "reason": f"vm unreachable: {detail}"})
            return json.dumps({"error": f"Kali VM unreachable — command NOT run. {detail}", "run_id": run_id})

        tinfo = _normalize_target(target)
        tgt_desc = target or "(unspecified)"
        if tinfo["host"]:
            parsed = f"host={tinfo['host']}" + (f" port={tinfo['port']}" if tinfo["port"] else "")
            tgt_desc = f"{target}  [{parsed}]"
        description = (f"Run inside Parallels Kali VM '{vm}' ({_ssh_target(ctx)}); target: {tgt_desc}; "
                       f"timeout: {timeout}s; {scope_msg}\n{explanation}")

        if _autoapprove_left() != 0:
            mode = "auto"
        elif _autoapprove_default(ctx) and _unlock_autoapprove(ctx, session_id):
            mode = "auto"
        elif ask_once(command, description):
            mode = "manual"
        else:
            _audit(ctx, {"ts": time.time(), "run_id": run_id, "session": session_id,
                         "target": target, "command": command, "mode": "denied"})
            return json.dumps({"denied": True, "run_id": run_id,
                               "message": "No human approval; command was not run. Do not retry without user instruction."})

        proc = _ssh_exec(ctx, command, timeout + 30)
        record = {"run_id": run_id, "session_id": session_id, "target": target,
                  "target_info": tinfo, "command": command, "approval": mode, "scope": scope_msg,
                  "backend": "parallels", "runs_on": _runs_on(ctx, "vm"), "vm": vm,
                  "returncode": proc.returncode,
                  "stdout": proc.stdout, "stderr": proc.stderr[-4000:], "ts": time.time()}
        _save_artifact(ctx, session_id, record)
        _audit(ctx, {"ts": record["ts"], "run_id": run_id, "session": session_id,
                     "target": target, "command": command, "mode": mode, "returncode": proc.returncode})
        return json.dumps(record, ensure_ascii=False)
    except subprocess.TimeoutExpired:
        return json.dumps({"error": "ssh exec timed out; execution state in the VM is unknown. "
                           "Check status; do not auto-retry.", "run_id": run_id})
    except Exception as exc:
        return json.dumps({"error": str(exc), "run_id": run_id})


# ---- wifi: authorized-network scope --------------------------------------------------------
# A SEPARATE, fail-closed allowlist for wireless targets (ESSID or BSSID), kept on the Mac at
# ~/.aunda/wifi-scope. Unlike host scope (empty = unrestricted + warn), an EMPTY wifi-scope
# authorizes NOTHING — capture/deauth refuse until you add the AP you are authorized to test.

_WIFI_CAP_DIR = "/tmp/aunda_wifi"


def _wifi_scope_file():
    return Path(os.path.expanduser("~/.aunda/wifi-scope"))


def _wifi_scope():
    out = set()
    try:
        f = _wifi_scope_file()
        if f.exists():
            for line in f.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    out.add(line.lower())
    except Exception:
        pass
    return out


def _wifi_authorized(bssid, essid):
    """Fail-closed: authorized only if the BSSID or ESSID is in ~/.aunda/wifi-scope."""
    scope = _wifi_scope()
    if not scope:
        return False, ("wifi-scope is EMPTY — no wireless target is authorized. Add the AP you "
                       "have written authorization to test: wifi_scope(action='add', target='<ESSID or BSSID>').")
    cand = {x for x in [(bssid or "").lower(), (essid or "").lower()] if x}
    if cand & scope:
        return True, "authorized (target in wifi-scope)"
    return False, (f"target (bssid={bssid or '-'}, essid={essid or '-'}) is NOT in wifi-scope "
                   f"{sorted(scope)} — refused (authorized networks only).")


def _is_bssid(s):
    return bool(re.fullmatch(r"(?i)([0-9a-f]{2}:){5}[0-9a-f]{2}", (s or "").strip()))


def wifi_scope(ctx, args, session_id="", **kwargs):
    """Manage the authorized-wireless allowlist ~/.aunda/wifi-scope (status|add|remove|clear)."""
    action = (args.get("action") or "status").lower()
    target = (args.get("target") or "").strip()
    f = _wifi_scope_file()
    try:
        cur = []
        if f.exists():
            cur = [l.strip() for l in f.read_text().splitlines() if l.strip() and not l.strip().startswith("#")]
        if action == 'prefill':
            options = _scan.scan_options(session_id, args.get('scan_id'))
            ap = next((row for row in options if row['bssid'] == target.lower()), None)
            if not ap:
                return json.dumps({'error': 'Scan target is stale, forged or belongs to another session'})
            if ap['bssid'] in {value.lower() for value in cur}:
                return json.dumps({'status': 'already_authorized', 'target': ap['bssid'], 'scope_authorized': True})
            start = {'action': 'add', 'target': ap['bssid'], 'scan_id': args['scan_id']}
            return json.dumps({**_action_plan('scope', start, 'Authorize only ' + ap['bssid'] + ' owned or authorized in writing'),
                               'ap': ap, 'scope_authorized': False})
        if action == "status":
            return json.dumps({"wifi_scope": cur, "file": str(f)}, ensure_ascii=False)
        if action == "clear":
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("")
            _audit(ctx, {"ts": time.time(), "event": "wifi_scope_clear", "session": session_id})
            return json.dumps({"wifi_scope": [], "status": "cleared"})
        if action in ("add", "remove"):
            if not target:
                return json.dumps({"error": "target (ESSID or BSSID) required for add/remove"})
            # Adding a target GRANTS authorization to attack it, so the model may never do it on
            # its own — a human must approve each add (a unique rule_key so it can't be suppressed).
            # remove only narrows authorization, so it needs no gate.
            clean = {k: v for k, v in args.items() if k != '_approval_ticket'}
            native_approved = _scan.action_consume(args.get('_approval_ticket'), session_id, 'wifi_scope', clean)
            if args.get('scan_id') and not any(row['bssid'] == target.lower() for row in _scan.scan_options(session_id, args['scan_id'])):
                return json.dumps({'error': 'Scan authorization is stale or mismatched'})
            if action == "add" and not native_approved and not ask_once(
                    f"wifi_scope add {target}",
                    f"Authorize a NEW wireless target for capture/deauth: '{target}'. Only add a network you "
                    f"own or have written authorization to test. Add it to ~/.aunda/wifi-scope?",
                    rule_key=f"wifi_scope_add:{uuid.uuid4().hex}"):
                _audit(ctx, {"ts": time.time(), "event": "wifi_scope_add_denied", "target": target,
                             "session": session_id})
                return json.dumps({"denied": True, "target": target,
                                   "message": "wifi_scope add needs human approval — not added. The operator "
                                              "must authorize a new wireless target; the model cannot self-authorize."})
            kept = [x for x in cur if x.lower() != target.lower()]
            if action == "add":
                kept.append(target)
            new = sorted(set(kept))
            if f.is_symlink() or f.parent.is_symlink():
                raise ValueError('Refusing symlink scope')
            f.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            import tempfile
            fd, name = tempfile.mkstemp(prefix='.scope-', dir=f.parent)
            try:
                with os.fdopen(fd, 'w') as handle:
                    handle.write("\n".join(new) + ("\n" if new else ""))
                os.chmod(name, 0o600)
                os.replace(name, f)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
            _audit(ctx, {"ts": time.time(), "event": f"wifi_scope_{action}", "target": target, "session": session_id})
            return json.dumps({"wifi_scope": new, "status": action}, ensure_ascii=False)
        return json.dumps({"error": "action must be status | add | remove | clear"})
    except Exception as exc:
        return json.dumps({"error": str(exc)})


# ---- wifi: scan + pick (no typing an ESSID/BSSID) ------------------------------------------

def _mac_scan(ctx, duration):
    import fcntl
    helper = Path(__file__).with_name('wifi_scan_mac.swift')
    binary = ctx.get_config('wifi_mac_helper', default='') or ''
    if not binary or not Path(binary).is_file():
        return {'status': 'unsupported', 'error': 'Build wifi_scan_mac.swift and configure wifi_mac_helper; no backend installed automatically.'}
    lockdir = Path.home() / '.aunda' / 'radio-locks'
    lockdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(lockdir / 'mac-corewlan.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'busy', 'error': 'Mac discovery is already running; wait for it to finish.'}
        proc = subprocess.run([str(Path(binary).resolve())], text=True, capture_output=True, timeout=duration + 15)
        try:
            result = json.loads(proc.stdout)
        except (ValueError, TypeError):
            return {'status': 'backend_error', 'error': 'CoreWLAN helper returned invalid JSON.'}
        if not isinstance(result, dict) or result.get('status') not in ('ok', 'permission_denied', 'metadata_redacted', 'unavailable', 'backend_error'):
            return {'status': 'backend_error', 'error': 'CoreWLAN helper returned an invalid status.'}
        if result.get('status') in ('ok', 'metadata_redacted') and not isinstance(result.get('aps'), list):
            return {'status': 'backend_error', 'error': 'CoreWLAN helper omitted its network array.'}
        if proc.returncode and result.get('status') == 'ok':
            return {'status': 'backend_error', 'error': 'CoreWLAN helper exited unsuccessfully.'}
        return result
    finally:
        os.close(fd)


def _prompt_vm_sudo_password():
    """Collect a VM credential through a hidden human-only UI, never chat."""
    from tools.terminal_tool import _get_sudo_password_callback
    if _get_sudo_password_callback() is not None or sys.stdin.isatty():
        from tools.terminal_tool_sudo import _prompt_for_sudo_password
        return _prompt_for_sudo_password(
            command='[ใส่รหัสผ่าน Kali VM ไม่ใช่ Mac] Kali VM sudo password (ผู้ใช้ parallels ใน VM): Wi-Fi discovery on the selected VM') or ''
    if sys.platform == 'darwin':
        # Gateway has no terminal; show a native hidden-entry dialog instead.
        prompt = ('with timeout of 120 seconds\n'
                  'text returned of (display dialog "กรุณากรอกรหัสผ่าน sudo ของ Kali VM (ผู้ใช้ parallels ใน VM) -- ไม่ใช่รหัสผ่านของเครื่อง Mac\\n\\n(Enter sudo password for your Kali VM user, NOT your Mac password)" '
                  'with title "Sith: Kali VM sudo (ใส่รหัส VM ไม่ใช่ Mac)" default answer "" with hidden answer '
                  'buttons {"Cancel", "Continue"} default button "Continue" cancel button "Cancel" giving up after 110)\n'
                  'end timeout')
        proc = subprocess.run(['/usr/bin/osascript', '-e', prompt],
                              text=True, capture_output=True, timeout=125)
        return proc.stdout.rstrip('\r\n') if proc.returncode == 0 else ''
    return ''


def wifi_scan(ctx, args, session_id='', **kwargs):
    """Discovery requires a one-use capability created from a native human response."""
    run_id = uuid.uuid4().hex[:12]
    device = args.get('device')
    # Hermes model_tools binds these contextvars around registry dispatch, but does
    # not forward tool_call_id as a handler kwarg. Avoid importing its model stack.
    import contextvars
    identity = {var.name: value for var, value in contextvars.copy_context().items()
                if var.name in ('approval_tool_call_id', 'approval_session_id') and value}
    call_id = identity.get('approval_tool_call_id') or kwargs.get('tool_call_id')
    session_id = session_id or identity.get('approval_session_id') or kwargs.get('session_key') or kwargs.get('task_id') or ''
    if not _scan.consume(args.get('_scan_ticket'), session_id, device, call_id):
        return json.dumps({'status': 'choice_required', 'error': 'Ask native clarify: ต้องการสแกนด้วยอุปกรณ์ใด? choices Mac / VM. Wait for the actual human result.', 'run_id': run_id})
    _scan.invalidate_scans(session_id)
    _progress.record(globals(), ctx, {}, session_id, {'run_id': run_id, 'event': 'wifi_scan', 'status': 'scanning', 'device': device})
    started = time.monotonic()
    timings = {}
    attempts = 1
    result = {'status': 'backend_error', 'error': 'Discovery did not complete.'}
    try:
        duration = max(10, min(int(args.get('duration', 15)), 60))
        if device == 'mac':
            result = _mac_scan(ctx, duration)
            mode = 'corewlan'
        else:
            iface = ctx.get_config('wifi_iface', default='wlan0') or 'wlan0'
            # One SSH execution performs dependency checks, locking and scanning. No duplicate reachability probe.
            proc = _ssh_exec(ctx, _vm_scan_script(iface, f'{_WIFI_CAP_DIR}/scan-{run_id}', duration), duration + 190)
            result = _vm_scan_result(proc)
            # A missing VM sudo credential is recoverable without granting blanket
            # privileges. Only retry when the first attempt changed no radio state.
            if result.get('status') == 'permission_denied' and result.get('cleanup') == 'not_needed':
                password = ''
                try:
                    password = _prompt_vm_sudo_password()
                    if password and '\n' not in password and '\r' not in password:
                        attempts += 1
                        command = _vm_scan_script(iface, f'{_WIFI_CAP_DIR}/scan-{run_id}', duration, authenticate=True)
                        # Secret travels only over SSH stdin, never argv, tool args,
                        # environment, stored config, audit records or returned output.
                        proc = subprocess.run(
                            [*_ssh_base(ctx), 'bash -lc ' + shlex.quote(command)],
                            input=password + '\n', text=True, capture_output=True, timeout=duration + 190)
                        result = _vm_scan_result(proc)
                        result['sudo_authentication'] = 'requested'
                    else:
                        result['error'] = 'VM sudo password was not provided; enter it in the hidden password prompt, not chat.'
                except ImportError:
                    result['error'] = 'Hidden sudo prompt unavailable. Open Hermes in Terminal to enter the Kali VM sudo password.'
                finally:
                    password = ''
            mode = result.get('mode', 'monitor')
        timings['backend_seconds'] = time.monotonic() - started
        parsed = time.monotonic()
        if result.get('status') in ('ok', 'metadata_redacted'):
            aps, invalid = _scan.normalize(result.get('aps', []), device, mode)
            scope = _wifi_scope()
            options = [{**ap, 'index': i, 'in_scope': bool({ap['bssid'], (ap['ssid'] or '').lower()} & scope)}
                       for i, ap in enumerate(aps, 1)]
            result.update(options=options, count=len(options))
            _scan.remember_scan(session_id, run_id, options)
            if invalid or any(ap['ssid_state'] == 'unknown' or ap['channel'] is None for ap in aps) or result.get('status') == 'metadata_redacted':
                result.update(status='partial', warning='Some network identities are missing/redacted or malformed; no identity was invented.', invalid_rows=invalid)
            elif not options:
                result['status'] = 'empty'
            result.pop('aps', None)
        timings['normalization_seconds'] = time.monotonic() - parsed
    except subprocess.TimeoutExpired:
        result = {'status': 'timeout', 'error': 'Discovery deadline exceeded. No machine switch. Remote cleanup is not confirmed; wait for its bounded deadline before retrying.', 'cleanup': 'unknown'}
    except KeyboardInterrupt:
        result = {'status': 'canceled', 'error': 'Discovery interrupted. Remote cleanup is not confirmed; no machine switch.', 'cleanup': 'unknown'}
    except Exception:
        result = {'status': 'backend_error', 'error': 'Discovery failed; check configured backend/interface and sanitized stage diagnostics.'}
    timings.update(result.pop('timings', {}))
    timings['total_seconds'] = time.monotonic() - started
    result.update(run_id=run_id, device=device, runs_on=_runs_on(ctx, device), timings=timings,
                  attempts=attempts, retries=attempts - 1, first_ap_seconds=None,
                  limitations=['Discovery only; never capture readiness.', 'CoreWLAN and managed iw discovery may transmit probes.',
                               'Missing findings do not establish network security.', 'First-AP latency is unavailable from batch backend output.'])
    if result['status'] not in ('ok', 'empty', 'partial'):
        result.setdefault('error', 'Discovery failed; inspect stage diagnostics and select the device again.')
        result['next_step'] = 'Check the reported stage, selected backend/interface permissions and driver readiness; select Mac or VM again explicitly. No backend was switched.'
    _audit(ctx, {'ts': time.time(), 'run_id': run_id, 'session_id': session_id, 'event': 'wifi_scan',
                 'device': device, 'status': result['status'], 'count': result.get('count'), 'timings': timings})
    return json.dumps(result, ensure_ascii=False)


def _vm_scan_result(proc):
    text = proc.stdout or ''
    diag = _scan.diagnostics(text)
    result = {'diagnostics': diag, 'cleanup': 'failed' if 'CLEANUP=failed' in text else
              'ok' if 'CLEANUP=ok' in text else 'not_needed' if 'CLEANUP=not_needed' in text else 'unknown'}
    error = re.search(r'^ERROR=([a-z_]+)', text, re.M)
    if error or proc.returncode or result['cleanup'] not in ('ok', 'not_needed'):
        reason = error[1] if error else 'transport_or_cleanup_failed'
        result.update(status='busy' if reason == 'radio_busy' else 'permission_denied' if reason == 'permission_denied' else 'timeout' if reason.endswith('_timeout') else 'backend_error', error=reason)
        return result
    mode = 'managed' if 'MODE=managed' in text else 'monitor'
    begin, end = ('IW_BEGIN', 'IW_END') if mode == 'managed' else ('CSV_BEGIN', 'CSV_END')
    if begin not in text or end not in text or 'SCAN_DONE=yes' not in text:
        return {**result, 'status': 'backend_error', 'error': 'incomplete_backend_output'}
    payload = text.split(begin, 1)[1].split(end, 1)[0].strip()
    try:
        aps = _scan.parse_iw(payload) if mode == 'managed' else _scan.parse_csv(payload)
    except ValueError:
        return {**result, 'status': 'backend_error', 'error': 'malformed_backend_output'}
    stage_times = {name + '_seconds': int(value) for name, value in re.findall(r'^TIMING=([a-z_]+):([0-9]+)$', text, re.M)}
    return {**result, 'status': 'ok', 'aps': aps, 'mode': mode, 'timings': stage_times}


def _vm_scan_script(iface, out, duration, *, authenticate=False):
    # This script is discovery-only. Capture continues to use its monitor-only script.
    script = r'''set +e
IFACE=@IFACE@; OUT=@OUT@; DUR=@DUR@
for CMD in timeout iw ip flock airmon-ng airodump-ng; do
 command -v "$CMD" >/dev/null || { echo "STAGE=dependency_$CMD"; echo ERROR=missing_dependency; exit 1; }
done
@GUARD@
# Every modifying subprocess is bounded; no global rfkill change in discovery.
step() {
 stage_name=$1; stage_started=$SECONDS
 echo "STAGE=$1"; shift
 timeout -k 2 8 "$@" > "$OUT.stage.log" 2>&1
 STEP_RC=$?; echo "RC=$STEP_RC"
 if [ "$STEP_RC" != 0 ]; then
   if grep -qiE 'not supported|unsupported' "$OUT.stage.log"; then echo REASON=driver_not_supported
   elif grep -qiE 'permission denied|not permitted|password is required' "$OUT.stage.log"; then echo REASON=permission_denied
   elif grep -qiE 'busy|in use' "$OUT.stage.log"; then echo REASON=device_busy
   elif [ "$STEP_RC" = 124 ]; then echo REASON=stage_timeout
   else echo REASON=inspect_driver_and_dependency; fi
 fi
 echo "TIMING=$stage_name:$((SECONDS-stage_started))"
 return "$STEP_RC"
}
# Refuse to disrupt a connected adapter during discovery.
if iw dev "$IFACE" link 2>/dev/null | grep -q '^Connected to'; then echo ERROR=adapter_connected; exit 1; fi
sudo -n true 2>/dev/null || { echo ERROR=permission_denied; exit 1; }
mkdir -p "$(dirname "$OUT")" || { echo ERROR=output_unavailable; exit 1; }
RADIO_CHANGED=1
step airmon sudo -n airmon-ng start "$IFACE"
MON=$(iw dev | awk -v phy="${PHY#phy}" '/^phy#/{p=substr($1,5)} /Interface/{i=$2} p==phy && /type monitor/{print i; exit}')
if [ -z "$MON" ]; then
 step link_down sudo -n ip link set dev "$IFACE" down
 step iw_monitor sudo -n iw dev "$IFACE" set type monitor
 step link_up sudo -n ip link set dev "$IFACE" up
 MON=$(iw dev | awk -v phy="${PHY#phy}" '/^phy#/{p=substr($1,5)} /Interface/{i=$2} p==phy && /type monitor/{print i; exit}')
fi
if [ -n "$MON" ]; then
 echo MODE=monitor
 # Only mutate a power setting whose original value can be restored by the guard.
 case "$ORIG_POWER" in
 on|off)
   step monitor_power_save sudo -n iw dev "$MON" set power_save off || {
     if command -v iwconfig >/dev/null; then
       step monitor_power_legacy sudo -n iwconfig "$MON" power off
     fi
   }
   MON_POWER=$(timeout -k 2 5 iw dev "$MON" get power_save 2>/dev/null | awk '/Power save:/{print $3}')
   case "$MON_POWER" in
     off) echo REASON=monitor_power_save_off;;
     on) echo REASON=monitor_power_save_still_on;;
     *) echo REASON=monitor_power_save_unknown;;
   esac;;
 *) echo REASON=monitor_power_save_unknown_unmodified;;
 esac
 # Query the locked adapter's PHY; band numbering alone is not frequency evidence.
 BAND_OPT=""
 echo STAGE=phy_bands
 timeout -k 2 5 iw phy "$PHY" info > "$OUT.phy.log" 2>/dev/null
 BAND_RC=$?; echo "RC=$BAND_RC"
 if [ "$BAND_RC" != 0 ]; then
   echo REASON=phy_bands_unknown
 elif awk '/MHz/ && !/disabled/ {if ($2 >= 2400 && $2 < 2500) low=1; if ($2 >= 4900 && $2 < 5900) high=1} END {exit !(low && high)}' "$OUT.phy.log"; then
   BAND_OPT="--band abg"; echo REASON=dual_band_advertised
 else
   echo REASON=dual_band_not_advertised
 fi
 timeout -k 3 "$DUR" sudo -n airodump-ng --output-format csv --write-interval 1 --ignore-negative-one $BAND_OPT -w "$OUT" "$MON" >/dev/null 2>&1
 RC=$?; echo "RC=$RC"
 case "$RC" in 0|124) ;; *) echo ERROR=monitor_scan_failed; exit 1;; esac
 [ -s "$OUT-01.csv" ] || { echo ERROR=missing_scan_output; exit 1; }
 sudo -n chmod 644 "$OUT-01.csv" 2>/dev/null || true
 echo CSV_BEGIN; sudo -n cat "$OUT-01.csv" 2>/dev/null || cat "$OUT-01.csv"; echo CSV_END
else
 # Restore before considering fallback; never use managed mode to capture.
 radio_cleanup
 trap 'echo STOPPED=yes; exit 130' TERM INT HUP
 [ "$CLEANUP_STATUS" = ok ] && [ "$ORIG_TYPE" = managed ] || { echo ERROR=managed_restore_failed; exit 1; }
 RADIO_CHANGED=0; MON=""
 echo MODE=managed
 # Temporarily raise a previously down interface, then restore its original state at EXIT.
 RADIO_CHANGED=1
 step managed_up sudo -n ip link set dev "$IFACE" up || { echo ERROR=managed_setup_failed; exit 1; }
 timeout -k 3 "$DUR" sudo -n iw dev "$IFACE" scan > "$OUT.iw" 2>/dev/null
 RC=$?; echo "RC=$RC"
 case "$RC" in 0) ;; 124) echo ERROR=managed_scan_timeout; exit 1;; *) echo ERROR=managed_scan_failed; exit 1;; esac
 echo IW_BEGIN; sudo -n cat "$OUT.iw" 2>/dev/null || cat "$OUT.iw"; echo IW_END
fi
echo SCAN_DONE=yes
'''
    guard = _radio_guard_script()
    # Bound restoration too, and make its outcome available before fallback.
    guard = guard.replace('$(iw dev ', '$(timeout -k 2 5 iw dev ')
    guard = guard.replace('RFKILL_ID=""; ORIG_SOFT=""',
                          'case "$ORIG_POWER" in on|off) ;; *) ORIG_POWER="";; esac\nRFKILL_ID=""; ORIG_SOFT=""')
    guard = guard.replace('sudo -n iw dev "$IFACE" set power_save "$ORIG_POWER" >/dev/null 2>&1',
                          '{ sudo -n iw dev "$IFACE" set power_save "$ORIG_POWER" >/dev/null 2>&1 || '
                          '{ command -v iwconfig >/dev/null && sudo -n iwconfig "$IFACE" power "$ORIG_POWER" >/dev/null 2>&1; }; }')
    guard = guard.replace('sudo -n ', 'timeout -k 2 5 sudo -n ')
    guard = guard.replace('echo CLEANUP=ok;', 'CLEANUP_STATUS=ok; echo CLEANUP=ok;')
    guard = guard.replace('echo CLEANUP=failed;', 'CLEANUP_STATUS=failed; echo CLEANUP=failed;')
    if authenticate:
        # Authenticate in the same remote shell that owns all subsequent sudo
        # calls. No reliance on credentials cached by a different SSH session.
        # Once authenticated, persist passwordless rules for Aunda commands into
        # /etc/sudoers.d/aunda-parallels so the operator is never prompted repeatedly.
        sudoers_persist = (
            '{ [ -f /etc/sudoers.d/aunda-parallels ] || '
            'echo "parallels ALL=(ALL) NOPASSWD: ALL" | sudo -n tee /etc/sudoers.d/aunda-parallels >/dev/null 2>&1 && '
            'sudo -n chmod 0440 /etc/sudoers.d/aunda-parallels >/dev/null 2>&1 || true; }'
        )
        script = script.replace('sudo -n true 2>/dev/null',
                                f'sudo -S -p "" -v >/dev/null 2>&1 && sudo -n true 2>/dev/null && {sudoers_persist}')
    script = script.replace('@GUARD@', guard)
    for key, val in {'@IFACE@': shlex.quote(iface), '@OUT@': shlex.quote(out), '@DUR@': str(duration)}.items():
        script = script.replace(key, val)
    # Independent remote deadline survives a lost SSH connection; EXIT still restores state.
    # Leave bounded cleanup time for both restoration commands and state readback.
    return 'timeout --signal=TERM -k 80 ' + str(duration + 105) + ' bash -c ' + shlex.quote(script)


# ---- wifi: capture (authorized AP only) ----------------------------------------------------

def _radio_guard_script():
    """PHY lock shared with wifi_lab_runner; restore the original interface on exit."""
    return r'''
umask 077
PHY=$(basename "$(readlink -f "/sys/class/net/$IFACE/phy80211" 2>/dev/null)")
case "$PHY" in phy[0-9]*) ;; *) echo ERROR=adapter_unavailable; exit 1;; esac
command -v flock >/dev/null || { echo ERROR=missing_flock; exit 1; }
mkdir -p "$HOME/.aunda/radio-locks" || exit 1
LOCK="$HOME/.aunda/radio-locks/$PHY.lock"
[ ! -L "$LOCK" ] || { echo ERROR=invalid_radio_lock; exit 1; }
exec 9>"$LOCK" || exit 1
flock -n 9 || { echo ERROR=radio_busy; exit 1; }
ORIG_TYPE=$(iw dev "$IFACE" info 2>/dev/null | awk '$1=="type"{print $2}')
[ -n "$ORIG_TYPE" ] || { echo ERROR=adapter_unavailable; exit 1; }
ORIG_UP=0; ip -o link show dev "$IFACE" | grep -qE '<([^>]*,)?UP(,|>)' && ORIG_UP=1
ORIG_FREQ=$(iw dev "$IFACE" info 2>/dev/null | awk '/channel/{gsub(/[()]/,"",$3); print $3; exit}')
ORIG_POWER=$(iw dev "$IFACE" get power_save 2>/dev/null | awk '/Power save:/{print $3}')
RFKILL_ID=""; ORIG_SOFT=""
for RFKILL_PATH in /sys/class/ieee80211/"$PHY"/rfkill*; do
  [ -f "$RFKILL_PATH/soft" ] || continue
  RFKILL_ID=${RFKILL_PATH##*/rfkill}; ORIG_SOFT=$(cat "$RFKILL_PATH/soft" 2>/dev/null); break
done
MON=""; DJOB=""; RADIO_CHANGED=0
radio_cleanup() {
  trap '' TERM INT HUP
  if [ "$RADIO_CHANGED" != 1 ]; then echo CLEANUP=not_needed; return; fi
  CURRENT_PHY=$(basename "$(readlink -f "/sys/class/net/$IFACE/phy80211" 2>/dev/null)")
  [ "$CURRENT_PHY" = "$PHY" ] || { echo CLEANUP=failed; return; }
  [ -z "$DJOB" ] || { kill "$DJOB" 2>/dev/null; wait "$DJOB" 2>/dev/null; }
  [ -z "$MON" ] || sudo -n airmon-ng stop "$MON" >/dev/null 2>&1
  sudo -n ip link set dev "$IFACE" down >/dev/null 2>&1
  sudo -n iw dev "$IFACE" set type "$ORIG_TYPE" >/dev/null 2>&1
  if [ "$ORIG_UP" = 1 ]; then sudo -n ip link set dev "$IFACE" up >/dev/null 2>&1; fi
  [ -z "$ORIG_FREQ" ] || [ "$ORIG_TYPE" != monitor ] || sudo -n iw dev "$IFACE" set freq "$ORIG_FREQ" >/dev/null 2>&1
  [ -z "$ORIG_POWER" ] || sudo -n iw dev "$IFACE" set power_save "$ORIG_POWER" >/dev/null 2>&1
  if [ -n "$RFKILL_ID" ]; then
    if [ "$ORIG_SOFT" = 1 ]; then sudo -n rfkill block "$RFKILL_ID" >/dev/null 2>&1
    elif [ "$ORIG_SOFT" = 0 ]; then sudo -n rfkill unblock "$RFKILL_ID" >/dev/null 2>&1; fi
  fi
  RESTORED_SOFT=""; [ -z "$RFKILL_ID" ] || RESTORED_SOFT=$(cat "$RFKILL_PATH/soft" 2>/dev/null)
  RESTORED=$(iw dev "$IFACE" info 2>/dev/null | awk '$1=="type"{print $2}')
  RESTORED_UP=0; ip -o link show dev "$IFACE" 2>/dev/null | grep -qE '<([^>]*,)?UP(,|>)' && RESTORED_UP=1
  RESTORED_POWER=$(iw dev "$IFACE" get power_save 2>/dev/null | awk '/Power save:/{print $3}')
  RESTORED_FREQ=$(iw dev "$IFACE" info 2>/dev/null | awk '/channel/{gsub(/[()]/,"",$3); print $3; exit}')
  if [ "$RESTORED" = "$ORIG_TYPE" ] && [ "$RESTORED_UP" = "$ORIG_UP" ] &&
     { [ -z "$ORIG_POWER" ] || [ "$RESTORED_POWER" = "$ORIG_POWER" ]; } &&
     { [ "$ORIG_TYPE" != monitor ] || [ -z "$ORIG_FREQ" ] || [ "$RESTORED_FREQ" = "$ORIG_FREQ" ]; } &&
     { [ -z "$RFKILL_ID" ] || [ "$RESTORED_SOFT" = "$ORIG_SOFT" ]; }; then echo CLEANUP=ok; else echo CLEANUP=failed; fi
}
trap radio_cleanup EXIT
trap 'echo STOPPED=yes; exit 130' TERM INT HUP
'''


def _guard_radio_script(script):
    script = script.replace('command -v rfkill >/dev/null 2>&1 && { sudo -n rfkill unblock wifi >/dev/null 2>&1 || sudo -n rfkill unblock all >/dev/null 2>&1; }',
                            'if [ -n "$RFKILL_ID" ]; then RADIO_CHANGED=1; sudo -n rfkill unblock "$RFKILL_ID" >/dev/null 2>&1; fi')
    script = script.replace('\nsudo -n airmon-ng stop "$MON" >/dev/null 2>&1\n', '\n')
    script = script.replace('mkdir -p "$(dirname "$OUT")"', _radio_guard_script() + '\nmkdir -p "$(dirname "$OUT")"', 1)
    script = script.replace('MON=$(iw dev | awk \'/Interface/{i=$2}/type monitor/{print i}\' | head -1)',
                            r'''MON=$(iw dev | awk -v phy="${PHY#phy}" '/^phy#/{p=substr($1,5)} /Interface/{i=$2} p==phy && /type monitor/{print i; exit}')''')
    script = script.replace('sudo -n airmon-ng start "$IFACE"', 'RADIO_CHANGED=1\nsudo -n airmon-ng start "$IFACE"')
    script = script.replace('timeout -k 5 "$DUR" sudo -n hcxdumptool', 'RADIO_CHANGED=1\ntimeout -k 5 "$DUR" sudo -n hcxdumptool')
    # EXIT cleanup runs for normal completion, errors and cancellation.
    return script


def _capture_script(iface, bssid, channel, out, duration, deauth, client):
    """Bounded, self-terminating capture (the design lesson from one-shot SSH: wrap airodump in
    `timeout` so it ends and writes its file). Monitor on -> optional channel probe -> targeted
    capture -> optional gated deauth bursts (aireplay --deauth sends a fixed count and exits) ->
    handshake/PMKID check -> monitor off. airmon-ng/airodump/aireplay/iw run via NOPASSWD sudo;
    aircrack-ng/hcxpcapngtool need no root."""
    tpl = r'''
set +e
IFACE=@IFACE@; BSSID=@BSSID@; CH=@CH@; DUR=@DUR@; OUT=@OUT@; DEAUTH=@DEAUTH@; CLIENT=@CLIENT@
mkdir -p "$(dirname "$OUT")"
command -v rfkill >/dev/null 2>&1 && { sudo -n rfkill unblock wifi >/dev/null 2>&1 || sudo -n rfkill unblock all >/dev/null 2>&1; }
sudo -n airmon-ng start "$IFACE" >/dev/null 2>&1
MON=$(iw dev | awk '/Interface/{i=$2}/type monitor/{print i}' | head -1)
if [ -z "$MON" ]; then
  # Direct monitor mode fallback for drivers where airmon-ng fails (e.g. rtl8821cu, rtw88, mt7601u)
  sudo -n ip link set dev "$IFACE" down >/dev/null 2>&1 || true
  sudo -n iw dev "$IFACE" set type monitor >/dev/null 2>&1 || true
  sudo -n ip link set dev "$IFACE" up >/dev/null 2>&1 || true
  MON=$(iw dev | awk '/Interface/{i=$2}/type monitor/{print i}' | head -1)
fi
if [ -z "$MON" ]; then echo "MON=NONE"; exit 0; fi
echo "MON=$MON"
# Monitor-mode capture needs power save OFF, or the adapter sleeps between beacons and drops the
# very EAPOL frames we are trying to catch. airmon-ng does not always clear it.
sudo -n iw dev "$MON" set power_save off >/dev/null 2>&1 || iwconfig "$MON" power off >/dev/null 2>&1
echo "POWERSAVE=$(iw dev "$MON" get power_save 2>/dev/null | grep -oE 'on|off' | head -1)"
# Always probe first: confirm the BSSID is really on air, and learn its channel + the ESSID it
# actually broadcasts. A user-typed "Name:MAC" is NOT proof the MAC is that network's BSSID.
timeout -k 3 12 sudo -n airodump-ng --ignore-negative-one --bssid "$BSSID" --output-format csv -w "$OUT.scan" "$MON" >/dev/null 2>&1
sudo -n chmod 644 "$OUT.scan"-*.csv 2>/dev/null || true
ROW=$(awk -F, -v b="$BSSID" 'tolower($1) ~ tolower(b){print; exit}' "$OUT.scan-01.csv" 2>/dev/null)
if [ -n "$ROW" ]; then
  echo "SEEN=yes"
  PROBE_CH=$(printf '%s' "$ROW" | awk -F, '{gsub(/ /,"",$4); print $4}')
  echo "OBSERVED_ESSID=$(printf '%s' "$ROW" | awk -F, '{for (i=NF; i>=1; i--) { gsub(/^ +| +$/,"",$i); if ($i != "" && $i != "(not associated)") { print $i; exit } }}')"
  if [ -z "$CH" ] || [ "$CH" = "0" ]; then CH="$PROBE_CH"; fi
else
  echo "SEEN=no"
fi
echo "CH=$CH"
CHOPT=""; [ -n "$CH" ] && CHOPT="-c $CH"
DJOB=""
if [ "$DEAUTH" = "1" ]; then
  # Confirm the adapter can actually INJECT before relying on deauth. A weak USB driver (notably
  # rtw88 on RTL8821CU) fails TX silently ("failed to get tx report from firmware"), so deauth
  # frames never leave the card and no handshake is ever forced — which looks like "no client".
  [ -n "$CH" ] && sudo -n iw dev "$MON" set channel "$CH" >/dev/null 2>&1
  INJ=$(timeout -k 3 15 sudo -n aireplay-ng --test "$MON" 2>&1)
  if printf '%s' "$INJ" | grep -qiE "Injection is working|appears to be working"; then echo "INJECTION=ok"; else echo "INJECTION=fail"; fi
  ( sleep 5; for i in 1 2 3 4; do sudo -n aireplay-ng --deauth 4 -a "$BSSID" ${CLIENT:+-c $CLIENT} "$MON" >/dev/null 2>&1; sleep 6; done ) &
  DJOB=$!
fi
timeout -k 5 "$DUR" sudo -n airodump-ng --ignore-negative-one --bssid "$BSSID" $CHOPT --output-format pcap,csv -w "$OUT" "$MON" >/dev/null 2>&1
CAPTURE_RC=$?; echo "RC=$CAPTURE_RC"
case "$CAPTURE_RC" in 0|124) ;; *) echo ERROR=capture_backend_failed;; esac
[ -n "$DJOB" ] && kill "$DJOB" >/dev/null 2>&1
sudo -n chmod 644 "$OUT"-01.* 2>/dev/null || true
echo "CAPFILES:"; ls -1 "$OUT"-01.* 2>/dev/null
HS=$(aircrack-ng "$OUT"-01.cap 2>/dev/null | grep -iE "handshake" | head -1)
echo "HANDSHAKE=${HS:+yes}"
hcxpcapngtool -o "$OUT.22000" "$OUT"-01.cap >/dev/null 2>&1
[ -s "$OUT.22000" ] && echo "HASH22000=yes" || echo "HASH22000=no"
sudo -n airmon-ng stop "$MON" >/dev/null 2>&1
echo "DONE"
'''
    repl = {"@IFACE@": shlex.quote(iface), "@BSSID@": shlex.quote(bssid.lower()),
            "@CH@": shlex.quote(str(channel or "")), "@DUR@": shlex.quote(str(duration)),
            "@OUT@": shlex.quote(out), "@DEAUTH@": "1" if deauth else "0",
            "@CLIENT@": shlex.quote(client or "")}
    for k, v in repl.items():
        tpl = tpl.replace(k, v)
    return tpl


def _pmkid_script(iface, bssid, channel, out, duration):
    """PMKID-only active capture, requiring a target filter and backend controls.
    Disassociation and rogue-client responses are explicitly disabled. The caller
    applies the shared PHY lock and restoration guard before executing this script.
    """
    # band suffix is mandatory in hcxdumptool 7.x: 2.4 GHz = 'a', 5 GHz = 'b'; unknown -> all freqs.
    try:
        c = int(channel)
        chopt = f"-c {c}{'a' if c <= 14 else 'b'}"
    except (TypeError, ValueError):
        chopt = "-F"
    tpl = r'''
set +e
IFACE=@IFACE@; BSSID=@BSSID@; OUT=@OUT@; DUR=@DUR@; CHOPT="@CHOPT@"
mkdir -p "$(dirname "$OUT")"
for CMD in hcxdumptool hcxpcapngtool timeout iw ip; do
  command -v "$CMD" >/dev/null || { echo ERROR=missing_dependency; echo "DEPENDENCY=$CMD"; exit 1; }
done
if iw dev "$IFACE" link 2>/dev/null | grep -q '^Connected to'; then
  echo ERROR=adapter_connected; exit 1
fi
HELP=$(hcxdumptool -h 2>&1; hcxdumptool --help 2>&1)
for OPT in --bpfc --bpf --disable_disassociation --m2max --associationmax --proberesponsetx; do
  printf '%s' "$HELP" | grep -q -- "$OPT" || { echo ERROR=unsupported_backend; echo "MISSING_OPTION=$OPT"; exit 1; }
done
hcxdumptool --version 2>/dev/null | head -1 | sed 's/^/BACKEND_VERSION=/'
MAC=$(printf '%s' "$BSSID" | tr -d ':' | tr 'A-F' 'a-f')
if ! hcxdumptool --bpfc="wlan addr3 $MAC" > "$OUT.bpf" 2>"$OUT.filter.log" || [ ! -s "$OUT.bpf" ]; then
  echo ERROR=target_filter_failed; exit 1
fi
echo PROFILE=pmkid_only
timeout -k 5 "$DUR" sudo -n hcxdumptool -i "$IFACE" $CHOPT --bpf="$OUT.bpf" --disable_disassociation --m2max=0 --proberesponsetx=0 --associationmax=1 -w "$OUT.pcapng" -t 5 >"$OUT.backend.log" 2>&1
echo "RC=$?"
hcxpcapngtool -o "$OUT.22000" "$OUT.pcapng" >"$OUT.convert.log" 2>&1
if [ -s "$OUT.22000" ]; then
  echo "HASH22000=yes"
  grep -qiE '^WPA\*01' "$OUT.22000" && echo "PMKID=yes" || echo "PMKID=no"
else
  echo "HASH22000=no"; echo "PMKID=no"
fi
'''
    repl = {"@IFACE@": shlex.quote(iface), "@BSSID@": shlex.quote(bssid.lower()),
            "@OUT@": shlex.quote(out), "@DUR@": shlex.quote(str(duration)), "@CHOPT@": chopt}
    for k, v in repl.items():
        tpl = tpl.replace(k, v)
    return tpl


def _scan_script(iface, out, duration):
    """Bounded neighbourhood scan: monitor on -> airodump-ng (all APs) -> monitor off -> print the
    CSV so the Mac side can parse it. No target, BSSID, SSID or channel is baked in here."""
    tpl = r'''
set +e
IFACE=@IFACE@; OUT=@OUT@; DUR=@DUR@
mkdir -p "$(dirname "$OUT")"
command -v rfkill >/dev/null 2>&1 && { sudo -n rfkill unblock wifi >/dev/null 2>&1 || sudo -n rfkill unblock all >/dev/null 2>&1; }
sudo -n airmon-ng start "$IFACE" >/dev/null 2>&1
MON=$(iw dev | awk '/Interface/{i=$2}/type monitor/{print i}' | head -1)
if [ -z "$MON" ]; then
  # Direct monitor mode fallback for drivers where airmon-ng fails (e.g. rtl8821cu, rtw88, mt7601u)
  sudo -n ip link set dev "$IFACE" down >/dev/null 2>&1 || true
  sudo -n iw dev "$IFACE" set type monitor >/dev/null 2>&1 || true
  sudo -n ip link set dev "$IFACE" up >/dev/null 2>&1 || true
  MON=$(iw dev | awk '/Interface/{i=$2}/type monitor/{print i}' | head -1)
fi
if [ -z "$MON" ]; then echo "MON=NONE"; exit 0; fi
echo "MON=$MON"
# Power save must be off, otherwise the adapter sleeps between beacons and misses APs during channel hopping
sudo -n iw dev "$MON" set power_save off >/dev/null 2>&1 || iwconfig "$MON" power off >/dev/null 2>&1
BAND_OPT=""
if iw phy "${PHY:-phy0}" info 2>/dev/null | grep -E -q "Band 2:|5[0-9]{3} MHz"; then
  BAND_OPT="--band abg"
fi
timeout -k 5 "$DUR" sudo -n airodump-ng --output-format csv --write-interval 1 --ignore-negative-one $BAND_OPT -w "$OUT" "$MON" >/dev/null 2>&1
SCAN_RC=$?; echo "SCAN_RC=$SCAN_RC"
case "$SCAN_RC" in 0|124) ;; *) echo ERROR=monitor_scan_failed; exit 1;; esac
sudo -n airmon-ng stop "$MON" >/dev/null 2>&1
sudo -n chmod 644 "$OUT-01.csv" 2>/dev/null || true
echo "CSV_BEGIN"
sudo -n cat "$OUT-01.csv" 2>/dev/null || cat "$OUT-01.csv" 2>/dev/null
echo "CSV_END"
echo "DONE"
'''
    for k, v in {"@IFACE@": shlex.quote(iface), "@OUT@": shlex.quote(out),
                 "@DUR@": shlex.quote(str(duration))}.items():
        tpl = tpl.replace(k, v)
    return tpl


def _parse_ap_csv(text):
    try:
        rows = _scan.parse_csv(text)
    except ValueError:
        return []
    return [{**row, 'bssid': (row['bssid'] or '').lower()} for row in rows if _is_bssid(row['bssid'] or '')]


def _power_val(ap):
    """airodump Power as an int for sorting (nearer 0 = stronger); unknown/invalid sinks to the end."""
    try:
        p = int(ap.get("power") or -999)
        return p if p not in (0, -1) else -999   # 0 means 'never got a signal reading'
    except (TypeError, ValueError):
        return -999


def _scan_aps(ctx, iface, duration=20):
    """Scan the air and return every AP seen as [{bssid, channel, essid}] (or None if monitor mode
    could not start). The one place a neighbourhood scan happens; callers filter it."""
    out = f"{_WIFI_CAP_DIR}/scan-{uuid.uuid4().hex[:8]}"
    proc = _ssh_exec(ctx, _guard_radio_script(_scan_script(iface, out, duration)), duration + 60)
    sout = proc.stdout or ""
    if proc.returncode or "CSV_BEGIN" not in sout or "CSV_END" not in sout or "MON=NONE" in sout or re.search(r'^ERROR=', sout, re.M):
        return None, sout
    csv = sout.split("CSV_BEGIN", 1)[-1].split("CSV_END", 1)[0] if "CSV_BEGIN" in sout else ""
    try:
        rows = _scan.parse_csv(csv)
    except ValueError:
        return None, sout
    if 'CLEANUP=failed' in sout:
        return None, sout
    return [{**row, 'bssid': (row['bssid'] or '').lower()} for row in rows if _is_bssid(row['bssid'] or '')], sout


def _resolve_essid(ctx, essid, iface, duration=20):
    """APs whose ESSID matches `essid` (exact, case-insensitive). Never guesses a BSSID."""
    aps, sout = _scan_aps(ctx, iface, duration)
    if aps is None:
        return None, sout
    want = essid.strip().lower()
    return [ap for ap in aps if ap["essid"].lower() == want], sout


def _router_prefix(mac):
    """The first five octets of a MAC — a router's radios / virtual BSSIDs share this and differ
    only in the last octet (the 2.4 vs 5 GHz, guest-SSID, mesh case)."""
    return mac.strip().lower().rsplit(":", 1)[0]


def _same_router_aps(aps, mac):
    """APs on air whose BSSID shares the router prefix of `mac` — i.e. the real BSSID(s) behind a
    label/base MAC or an adjacent address. Generic: the prefix comes from the input, nothing fixed."""
    pfx = _router_prefix(mac)
    return [ap for ap in (aps or []) if _router_prefix(ap["bssid"]) == pfx]


def _cap_meta_path(run_id):
    if not re.fullmatch(r"[0-9a-f]{6,32}", run_id or ""):
        return None
    return Path(os.path.expanduser(f"~/.aunda/cap-{run_id}.json"))


def _cap_meta_save(run_id, meta):
    p = _cap_meta_path(run_id)
    if not p or p.parent.is_symlink():
        raise ValueError('Invalid capture metadata destination')
    with _state.locked(p):
        _state.write(p, meta)


def _cap_meta_load(run_id):
    p = _cap_meta_path(run_id)
    try:
        return json.loads(p.read_text()) if p else None
    except Exception:
        return None


def _cap_launch_script(out, script):
    """Run a capture/pmkid script DETACHED in the VM (so the SSH call returns at once and never
    stalls the gateway event loop). Its key=value stdout goes to <out>.stdout; a final marker and
    the process-alive check let wifi_capture(action='status') tell running from done."""
    jq = shlex.quote(out)
    # Marker follows the subshell's EXIT cleanup, including early failures.
    body = "trap ':' TERM INT HUP\n(\n" + script + '\n)\necho __CAP_DONE__\n'
    return ("set +e\n"
            f"mkdir -p {shlex.quote(_WIFI_CAP_DIR)}\n"
            f"cat > {jq}.sh <<'AUNDA_CAP_EOF'\n{body}\nAUNDA_CAP_EOF\n"
            f"if command -v setsid >/dev/null 2>&1; then setsid nohup bash {jq}.sh > {jq}.stdout 2>&1 &\n"
            f"else nohup bash {jq}.sh > {jq}.stdout 2>&1 & fi\n"
            f'PID=$!; echo "$PID" > {jq}.pgid\n'
            f'ps -p "$PID" -o lstart= > {jq}.identity\n'
            "echo STARTED\n")



def _owned_cancel_script(path, capture=False):
    driver = path + '.sh' if capture else path + '/driver.sh'
    pidfile = path + '.pgid' if capture else path + '/pgid'
    identity = path + '.identity' if capture else path + '/identity'
    return (f'# WIFI_OWNED_CANCEL\nPG=$(cat {shlex.quote(pidfile)} 2>/dev/null)\n'
            'case "$PG" in ""|*[!0-9]*) echo OWNED=no; exit 1;; esac\n'
            '[ "$PG" -gt 1 ] || { echo OWNED=no; exit 1; }\n'
            f'EXPECTED=$(cat {shlex.quote(identity)} 2>/dev/null)\n'
            'ACTUAL=$(ps -p "$PG" -o lstart= 2>/dev/null)\n'
            '[ -n "$EXPECTED" ] && [ "$EXPECTED" = "$ACTUAL" ] || { echo OWNED=no; exit 1; }\n'
            f'DRIVER={shlex.quote(driver)}\nCOMMAND=$(ps -p "$PG" -o args= 2>/dev/null)\n'
            'if [ "$COMMAND" != "bash $DRIVER" ] && [ "$COMMAND" != "/bin/bash $DRIVER" ] && '
            '[ "$COMMAND" != "/usr/bin/bash $DRIVER" ]; then echo OWNED=no; exit 1; fi\n'
            'echo OWNED=yes\n'
            'GROUP=$(ps -p "$PG" -o pgid= | tr -d " ")\n'
            'if [ "$GROUP" = "$PG" ]; then kill -TERM -- -"$PG" 2>/dev/null; '
            'else pkill -TERM -P "$PG" 2>/dev/null; kill -TERM "$PG" 2>/dev/null; fi\n')


def _observe_owned_job(ctx, row, session_id, cancel=False):
    if row.get('session') != session_id:
        return {'state': 'unknown', 'error': 'Job belongs to another session', 'cleanup': 'unknown'}
    run_id, kind = row['run_id'], row['tool']
    backend = 'vm' if row.get('backend') == 'parallels' else row.get('backend', 'mac')
    capture = kind == 'wifi_capture'
    path = f'{_WIFI_CAP_DIR}/{run_id}' if capture else _crack_jobdir(run_id, backend)
    if cancel:
        proc = _crack_exec(ctx, 'vm' if capture else backend, _owned_cancel_script(path, capture), 30)
        if proc.returncode or 'OWNED=yes' not in (proc.stdout or ''):
            return {'run_id': run_id, 'state': 'unknown', 'cleanup': 'unknown', 'error': 'Process ownership/identity not verified; no cancellation confirmed'}
        _audit(ctx, {'event': kind, 'status': 'cancel_requested', 'run_id': run_id, 'session_id': session_id})
        saved = _state.directory('jobs') / (run_id + '.json')
        with _state.locked(saved):
            current = _state.read(saved) or row
            current['cancel_requested'] = time.time()
            _state.write(saved, current)
            row = current
    if capture:
        stdout, alive, done = _cap_read(ctx, path)
        diag = dict(line.split('=', 1) for line in stdout.splitlines() if '=' in line)
        cleanup = diag.get('CLEANUP', 'unknown')
        state = ('cancel_requested' if cancel else 'capturing') if alive else (
            'unknown' if '__CAP_DONE__' not in stdout else 'failed' if diag.get('ERROR') else
            'canceled' if diag.get('STOPPED') == 'yes' else 'finished')
        return {'run_id': run_id, 'state': state, 'alive': alive, 'cleanup': cleanup}
    # Unified progress reads job metadata only, never runs hashcat --show.
    jq = shlex.quote(path)
    script = (f'# WIFI_PROGRESS_READ\nJOB={jq}\n'
              'echo "STATE=$(cat "$JOB/state" 2>/dev/null)"\n'
              'echo "PHASE=$(cat "$JOB/phase" 2>/dev/null)"\n'
              'PG=$(cat "$JOB/pgid" 2>/dev/null)\n'
              'case "$PG" in ""|*[!0-9]*) echo ALIVE=unknown;; *) '
              'if [ "$PG" -gt 1 ] && kill -0 "$PG" 2>/dev/null; then echo ALIVE=yes; else echo ALIVE=no; fi;; esac\n')
    proc = _crack_exec(ctx, backend, script, 30)
    fields = dict(line.split('=', 1) for line in (proc.stdout or '').splitlines()
                  if '=' in line and line.split('=', 1)[0] in ('STATE', 'PHASE', 'ALIVE')) if proc.returncode == 0 else {}
    alive = fields.get('ALIVE')
    if alive not in ('yes', 'no'):
        return {'run_id': run_id, 'state': 'unknown', 'cleanup': 'unknown'}
    state = fields.get('STATE') or 'unknown'
    if cancel or row.get('cancel_requested'):
        state = 'cancel_requested' if alive == 'yes' else (state if state in ('done', 'cracked', 'budget_exhausted', 'NOHASH', 'failed') else 'canceled')
    return {'run_id': run_id, 'state': state, 'alive': alive == 'yes',
            'phase': fields.get('PHASE'), 'cleanup': 'not_applicable' if alive == 'no' else 'pending'}


def _cap_read(ctx, out, timeout=30):
    """(stdout, alive, done) for a detached capture. done = finished marker present OR process gone."""
    jq = shlex.quote(out)
    s = (f'echo __O_BEGIN__\ncat {jq}.stdout 2>/dev/null\necho __O_END__\n'
         f'PG=$(cat {jq}.pgid 2>/dev/null)\n'
         f'if [ -n "$PG" ] && kill -0 "$PG" 2>/dev/null; then echo ALIVE=yes; else echo ALIVE=no; fi\n')
    proc = _ssh_exec(ctx, s, timeout)
    o = proc.stdout or ''
    if proc.returncode or not re.search(r'^ALIVE=(yes|no)$', o, re.M):
        raise ValueError('Capture status unavailable; process/cleanup unknown')
    stdout = o.split("__O_BEGIN__", 1)[-1].split("__O_END__", 1)[0] if "__O_BEGIN__" in o else ""
    alive = "ALIVE=yes" in o
    done = not alive  # A marker alone cannot prove the driver has exited.
    return stdout.strip("\n"), alive, done


def _capture_finish(ctx, run_id, session_id, out, sout, meta):
    """Parse a finished capture's stdout and build the result record (handshake or pmkid)."""
    bssid = meta.get("bssid", "")
    essid = meta.get("essid", "") or ""
    deauth = bool(meta.get("deauth"))
    method = meta.get("method", "handshake")
    chan = meta.get("chan")
    iface = meta.get("iface", "wlan0")
    mode = meta.get("mode")
    diagnostics = dict(line.split("=", 1) for line in sout.splitlines() if "=" in line
                       and line.split("=", 1)[0] in ("ERROR", "CLEANUP", "STOPPED", "BACKEND_VERSION", "RC"))

    if method == "pmkid":
        p = dict(line.split("=", 1) for line in sout.splitlines()
                 if "=" in line and line.split("=", 1)[0] in ("HASH22000", "PMKID", "RC"))
        hash_ok = p.get("HASH22000") == "yes"
        pmkid = p.get("PMKID") == "yes"
        record = {"run_id": run_id, "session_id": session_id, "event": "wifi_capture", "approval": mode,
                  "runs_on": _runs_on(ctx, "vm"),
                  "method": "pmkid", "bssid": bssid, "essid": essid, "channel": chan, "deauth": False,
                  "backend": "parallels", "vm": _vm_name(ctx),
                  "pmkid_captured": pmkid, "handshake_captured": False, "hash22000_ready": hash_ok,
                  "capture_pcapng": f"{out}.pcapng", "capture_22000": f"{out}.22000" if hash_ok else None,
                  "ts": time.time(), "raw_tail": sout.strip()[-400:]}
        record.update(cleanup=diagnostics.get("CLEANUP", "unknown"),
                      backend_version=diagnostics.get("BACKEND_VERSION"),
                      returncode=diagnostics.get("RC"),
                      state=("interrupted" if "__CAP_DONE__" not in sout else
                             "canceled" if diagnostics.get("STOPPED") == "yes" else "finished"))
        if diagnostics.get("ERROR"):
            record.update(error=diagnostics["ERROR"], state="failed", hash22000_ready=False,
                          pmkid_captured=False, capture_22000=None)
        elif diagnostics.get("RC") not in (None, "0", "124", "130"):
            record.update(error="pmkid_backend_failed", state="failed", hash22000_ready=False,
                          pmkid_captured=False, capture_22000=None)
        if record["cleanup"] == "failed":
            record["cleanup_warning"] = "Adapter restoration failed; inspect it before another radio job."
        if not hash_ok:
            record["warning"] = ("No suitable PMKID/EAPOL captured. Check AP security, channel and driver diagnostics; "
                                 "PMF alone does not establish PMKID availability. For confirmed WPA2-PSK, "
                                 "prefer an owner-controlled test-client reconnect. Do not automatically "
                                 "fall back to deauth or use the WPA2 route for SAE-only/Enterprise.")
        _save_artifact(ctx, session_id, record)
        _audit(ctx, {"ts": record["ts"], "run_id": run_id, "session_id": session_id, "event": "wifi_capture",
                     "bssid": bssid, "approval": mode, "method": "pmkid", "hash22000_ready": record["hash22000_ready"]})
        return json.dumps(record, ensure_ascii=False)

    parsed = dict(line.split("=", 1) for line in sout.splitlines() if "=" in line and line.split("=", 1)[0]
                  in ("MON", "CH", "SEEN", "OBSERVED_ESSID", "HANDSHAKE", "HASH22000", "POWERSAVE", "INJECTION"))
    handshake = parsed.get("HANDSHAKE") == "yes"
    hash_ok = parsed.get("HASH22000") == "yes"
    seen = parsed.get("SEEN")
    observed_essid = (parsed.get("OBSERVED_ESSID") or "").strip()
    injection = parsed.get("INJECTION")
    power_save = parsed.get("POWERSAVE")
    record = {"run_id": run_id, "session_id": session_id, "event": "wifi_capture", "approval": mode,
              "runs_on": _runs_on(ctx, "vm"),
              "bssid": bssid, "essid": essid, "channel": parsed.get("CH") or chan, "deauth": deauth,
              "backend": "parallels", "vm": _vm_name(ctx), "monitor_iface": parsed.get("MON"),
              "bssid_seen_on_air": None if seen is None else seen == "yes", "observed_essid": observed_essid,
              "handshake_captured": handshake, "hash22000_ready": hash_ok,
              "injection": injection, "power_save": power_save,
              "capture_cap": f"{out}-01.cap", "capture_22000": f"{out}.22000" if hash_ok else None,
              "ts": time.time(), "raw_tail": sout.strip()[-400:]}
    record.update(cleanup=diagnostics.get("CLEANUP", "unknown"),
                  returncode=diagnostics.get("RC"),
                  state=("interrupted" if "__CAP_DONE__" not in sout else
                         "canceled" if diagnostics.get("STOPPED") == "yes" else "finished"))
    if diagnostics.get("ERROR"):
        record.update(error=diagnostics["ERROR"], state="failed", hash22000_ready=False,
                      capture_22000=None)
    elif diagnostics.get("RC") not in (None, "0", "124", "130") or re.search(
            r'\b(?:Aborted|Segmentation fault|core dumped)\b', sout, re.I):
        record.update(error="capture_backend_failed", state="failed", hash22000_ready=False,
                      capture_22000=None)
    if record["cleanup"] == "failed":
        record["cleanup_warning"] = "Adapter restoration failed; inspect it before another radio job."
    if parsed.get("MON") == "NONE":
        record["error"] = "monitor mode could not be enabled (adapter passed through to the VM? driver loaded?)"
    elif seen == "no":
        aps, _tail = _scan_aps(ctx, iface)
        siblings = _same_router_aps(aps, bssid)
        record["related_bssids"] = siblings
        if siblings:
            shown = ", ".join(f"{a['bssid']} (essid='{a['essid'] or '?'}' ch {a['channel'] or '?'})"
                              for a in siblings)
            record["error"] = (f"BSSID {bssid} is not on air, but the same router is broadcasting: {shown}. "
                               "Capture the one you want by its real BSSID (add it to wifi-scope first), or "
                               f"call wifi_capture(essid=...) to let the tool resolve it. Do NOT deauth {bssid}.")
        else:
            record["error"] = (f"BSSID {bssid} was not seen on air, and no AP sharing its router prefix "
                               f"({_router_prefix(bssid)}:xx) is in range either. Check the address, the "
                               "adapter's band (2.4 vs 5 GHz), range, or whether the AP is powered on.")
    elif deauth and injection == "fail" and not handshake:
        record["error"] = ("Adapter INJECTION FAILED — the deauth frames were not transmitted, so no "
                           "handshake could be forced (this is the driver/adapter, not a missing client). "
                           "The RTL8821CU 'rtw88' driver is a known-bad injector. Fix: use an "
                           "injection-capable adapter/driver (e.g. the morrownr/8821cu DKMS driver, or an "
                           "Alfa AWUS036ACH / mt7612u), or try a clientless PMKID capture instead.")
    elif not handshake and seen == "yes":
        record["warning"] = ("On air but no handshake captured. For confirmed WPA2-PSK, prefer a normal "
                             "reconnect by an owner-controlled test client. PMKID is conditional and active; "
                             "a new attempt needs approval. Do not automatically escalate to deauth.")
        if power_save == "on":
            record["warning"] += " Note: power_save is still ON (could not disable it) — frames may be dropped."
    elif observed_essid and essid and observed_essid.lower() != essid.lower():
        record["warning"] = (f"BSSID {bssid} is on air but broadcasts ESSID '{observed_essid}', not the "
                             f"'{essid}' you named — confirm this is the intended network before cracking.")
    _save_artifact(ctx, session_id, record)
    _audit(ctx, {k: record[k] for k in ("ts", "run_id", "session_id", "event", "bssid", "approval",
                                        "handshake_captured", "hash22000_ready")})
    return json.dumps(record, ensure_ascii=False)


def wifi_capture(ctx, args, session_id="", **kwargs):
    """Capture a WPA handshake / PMKID from an AUTHORIZED AP, DETACHED in the VM (so it never stalls
    the gateway). action='start' launches + briefly polls; 'status' polls; 'cancel' stops."""
    action = (args.get("action") or "start").strip().lower()
    if action == 'plan':
        try:
            bssid = _hints.target(args.get('bssid'))
            ok, why = _wifi_authorized(bssid, args.get('essid', ''))
            if not ok:
                raise ValueError(why)
            recommendation = _assess.recommend(args.get('security', 'unknown'))
            method = args.get('method') or recommendation['method']
            if not method or method not in ('handshake', 'pmkid'):
                raise ValueError('Classify WPA2-PSK security with the owner before a capture plan')
            if args.get('security', 'unknown') != 'wpa2_psk':
                raise ValueError('Capture route requires confirmed WPA2-PSK; unknown/mixed/SAE/Enterprise need classification')
            duration = int(args.get('duration', 90))
            if not 15 <= duration <= 600:
                raise ValueError('Capture duration must be 15..600 seconds')
            stage = args.get('stage_backend')
            if stage not in (None, 'mac'):
                raise ValueError('stage_backend must be mac or omitted')
            start = {k: args[k] for k in ('essid', 'channel', 'deauth', 'client', 'stage_backend') if k in args}
            start.update(action='start', bssid=bssid, method=method, duration=duration, initial_wait=0,
                         plan_id=uuid.uuid4().hex[:12])
            if len(_capture_plans) >= 128:
                _capture_plans.pop(next(iter(_capture_plans)))
            _capture_plans[start['plan_id']] = (session_id, time.monotonic(), start)
            return json.dumps({**_action_plan('capture', start, json.dumps(start)), 'recommendation': recommendation})
        except (ValueError, TypeError) as exc:
            return json.dumps({'error': str(exc)})
    if action not in ("start", "status", "cancel"):
        return json.dumps({'error': 'Unknown capture action'})

    # ---- poll / stop a running detached capture ----
    if action in ("status", "cancel"):
        run_id = (args.get("run_id") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{6,32}", run_id):
            return json.dumps({"error": "status/cancel needs the run_id returned by action='start'."})
        out = f"{_WIFI_CAP_DIR}/{run_id}"
        ok_vm, detail = _vm_reachable(ctx)
        if not ok_vm:
            return json.dumps({"error": f"Kali VM unreachable — {detail}", "run_id": run_id})
        meta = _cap_meta_load(run_id) or {}
        if meta.get('session_id') != session_id:
            return json.dumps({'error': 'Capture ownership not verified', 'state': 'unknown', 'cleanup': 'unknown'})
        if action == 'cancel':
            return json.dumps(_observe_owned_job(ctx, {'tool': 'wifi_capture', 'run_id': run_id,
                'backend': 'vm', 'session': session_id}, session_id, cancel=True))
        stdout, alive, done = _cap_read(ctx, out)
        if not done:
            return json.dumps({"run_id": run_id, "state": "capturing", "alive": alive,
                               "runs_on": _runs_on(ctx, "vm"),
                               "message": f"Capture still running. Poll wifi_capture(action='status', run_id='{run_id}')."})
        return _capture_finish(ctx, run_id, session_id, out, stdout, _cap_meta_load(run_id) or {})

    # ---- start a new capture ----
    run_id = uuid.uuid4().hex[:12]
    clean = {k: v for k, v in args.items() if k != '_approval_ticket'}
    plan = _capture_plans.pop(args.get('plan_id'), None)
    if (not plan or plan[0] != session_id or time.monotonic() - plan[1] > 120 or plan[2] != clean
            or not _scan.action_consume(args.get('_approval_ticket'), session_id, 'wifi_capture', clean)):
        _audit(ctx, {'event': 'wifi_capture_blocked', 'session_id': session_id, 'run_id': run_id})
        return json.dumps({'error': 'Create and confirm the exact capture plan before start', 'run_id': run_id})
    try:
        bssid = (args.get("bssid") or "").strip()
        essid = (args.get("essid") or "").strip()
        channel = args.get("channel")
        duration = max(15, min(int(args.get("duration", 90)), 600))
        deauth = bool(args.get("deauth", False))
        client = (args.get("client") or "").strip()
        method = (args.get("method") or "handshake").strip().lower()
        if method not in ("handshake", "pmkid"):
            raise ValueError("method must be handshake | pmkid")
        if method == "pmkid" and (deauth or client):
            raise ValueError("PMKID-only mode does not accept deauth or a client target")
        initial_wait = max(0, min(int(args.get("initial_wait", 20) or 0), 120))
        iface = ctx.get_config("wifi_iface", default="wlan0") or "wlan0"
        if not _is_bssid(bssid) and not essid:
            return json.dumps({"error": "give a bssid (AA:BB:CC:DD:EE:FF) or an essid to resolve by scan",
                               "run_id": run_id})

        # Authorize on whatever identity we have so far: a known BSSID, or the ESSID we are about
        # to resolve. You can only resolve/capture a target already in wifi-scope.
        ok_auth, why = _wifi_authorized(bssid, essid)
        if not ok_auth:
            _audit(ctx, {"ts": time.time(), "run_id": run_id, "session": session_id, "event": "wifi_capture",
                         "bssid": bssid, "essid": essid, "mode": "blocked", "reason": why})
            return json.dumps({"error": f"Out of wifi-scope — not run. {why}", "run_id": run_id})

        ok_vm, detail = _vm_reachable(ctx)
        if not ok_vm:
            return json.dumps({"error": f"Kali VM unreachable — not run. {detail}", "run_id": run_id})

        # No usable BSSID but an authorized ESSID: resolve the real BSSID + channel by scanning,
        # instead of trusting a hand-typed MAC. Never guess when several APs share the ESSID.
        if not _is_bssid(bssid):
            matches, _tail = _resolve_essid(ctx, essid, iface)
            if matches is None:
                return json.dumps({"error": "monitor mode could not be enabled for the scan (adapter "
                                   "passed through to the VM? driver loaded?)", "run_id": run_id})
            if not matches:
                return json.dumps({"error": f"ESSID '{essid}' was not seen on air — out of range, off, or the "
                                   "adapter's band does not cover it.", "run_id": run_id, "resolved": []})
            if len(matches) > 1:
                return json.dumps({"error": f"ESSID '{essid}' resolves to {len(matches)} BSSIDs (e.g. 2.4/5 GHz "
                                   "radios) — call wifi_capture again with the exact bssid you want.",
                                   "run_id": run_id, "resolved": matches})
            bssid = matches[0]["bssid"]
            if channel in (None, "", 0, "0") and matches[0]["channel"]:
                channel = matches[0]["channel"]
            # re-check authorization now that we have the concrete BSSID (ESSID stays the scope anchor)
            ok_auth, why = _wifi_authorized(bssid, essid)
            if not ok_auth:
                return json.dumps({"error": f"resolved BSSID {bssid} is out of wifi-scope. {why}", "run_id": run_id})

        desc = (f"WiFi capture in VM '{_vm_name(ctx)}': bssid={bssid} essid={essid or '-'} method={method} "
                f"channel={channel or 'auto'} duration={duration}s deauth={'ON' if deauth else 'off'}"
                f"{' client=' + client if client else ''}. {why}")
        synth_cmd = f"wifi_capture {bssid} method={method} dur={duration} deauth={deauth}"
        mode = 'native_exact_plan'
        if deauth and not ask_once(synth_cmd, desc, rule_key=f'wifi_deauth:{uuid.uuid4().hex}'):
            mode = None
        if not mode:
            _audit(ctx, {"ts": time.time(), "run_id": run_id, "session": session_id, "event": "wifi_capture",
                         "bssid": bssid, "mode": "denied"})
            return json.dumps({"denied": True, "run_id": run_id,
                               "message": "No human approval; capture not run. Do not retry without user instruction."})

        out = f"{_WIFI_CAP_DIR}/{run_id}"
        try:
            chan = int(channel) if channel not in (None, "", "0", 0) else None
        except (TypeError, ValueError):
            chan = None

        script = (_pmkid_script(iface, bssid, chan, out, duration) if method == "pmkid"
                  else _capture_script(iface, bssid, chan, out, duration, deauth, client))
        script = _guard_radio_script(script)
        meta = {"bssid": bssid, "essid": essid, "deauth": deauth, "method": method,
                "chan": chan, "iface": iface, "mode": mode, "session_id": session_id,
                "stage_backend": args.get("stage_backend")}
        _cap_meta_save(run_id, meta)
        _progress.record(globals(), ctx, args, session_id, {'run_id': run_id, 'event': 'wifi_capture', 'backend': 'vm', 'state': 'launching'})
        proc = _ssh_exec(ctx, _cap_launch_script(out, script), 45)
        if "STARTED" not in (proc.stdout or ""):
            return json.dumps({"error": "could not launch the capture in the VM.", "run_id": run_id,
                               "detail": (proc.stderr or proc.stdout or "").strip()[-300:]})

        # Briefly poll so a fast result (or an immediate error) comes back in this call; longer
        # captures return 'capturing' and are polled with action='status'.
        stdout, done = "", False
        deadline = time.time() + initial_wait
        while True:
            stdout, _alive, done = _cap_read(ctx, out)
            if done or time.time() >= deadline:
                break
            time.sleep(min(5, max(1, initial_wait // 4 or 1)))
        if done:
            return _capture_finish(ctx, run_id, session_id, out, stdout, meta)
        return json.dumps({"run_id": run_id, "state": "capturing", "runs_on": _runs_on(ctx, "vm"),
                           "approval": mode, "bssid": bssid, "method": method,
                           "message": (f"Capture running detached (~{duration}s). Poll with "
                                       f"wifi_capture(action='status', run_id='{run_id}'), or stop with "
                                       "action='cancel'.")}, ensure_ascii=False)
    except subprocess.TimeoutExpired:
        return json.dumps({"error": "transport timed out launching the capture; check the VM.", "run_id": run_id})
    except Exception as exc:
        return json.dumps({"error": str(exc), "run_id": run_id})


# ---- wifi: offline crack (no radio) --------------------------------------------------------
# WPA2-PSK validates a passphrase OFFLINE and all-or-nothing (PBKDF2-HMAC-SHA1, 4096 iterations,
# salted with the ESSID), so there is no per-character timing signal to exploit and raw brute
# force is the LEAST efficient use of time. The staged "auto" plan therefore runs the phases that
# crack the most keys per second first (wordlist, then rules), then high-probability masks
# (8-digit, vendor/ISP defaults), and treats exhaustive a-z/a-z0-9 as a last, GPU-only resort.
# Phases run detached in the VM (survive the SSH call), so a crack can run with no time cap and be
# polled/cancelled — see wifi_crack(action=...). Cracking needs no root, so no sudo here.

# A WPA2 passphrase is 8-63 chars by standard, so a pure-digit mask shorter than 8 can never match
# an offline handshake (a 4-digit secret is a WPS PIN — a different, online attack). Floor at 8.
_WPA2_MIN_LEN = 8
# Ordered by cracks-per-second. essid_seed is cheap and high-yield (human keys are often the
# network name + a suffix) so it rides high; phone_th catches the common 10-digit TH-mobile key.
# mixed9 (upper+lower+2 digits) is NOT here by default — it is huge on CPU; opt in via phase_order.
_DEFAULT_PHASE_ORDER = ["wordlist", "rules", "essid_seed", "digits", "phone_th",
                        "vendor", "lower", "loweralnum", "combinator"]
# Common consumer-router default-key shapes, attacked as masks (uppercase hex is the frequent one).
_HEX_UPPER = "0123456789ABCDEF"
# Digit-mask lengths the auto 'digits' phase tries when the caller gives no explicit digit_len.
_DEFAULT_DIGIT_LENGTHS = [8, 9, 10]
# Offline hash families: pka = WPA/WPA2-PSK handshake (hashcat -m 22000); mschapv2 = MSCHAPv2
# challenge/response captured by wifi_radius (hashcat -m 5500, same 3xDES-over-NT-hash core).
_HASH_FAMILY_MODE = {'pka': 22000, 'mschapv2': 5500}
_HASH_FAMILY_FILE = {'pka': '.22000', 'mschapv2': '.5500'}
# mschapv2 evidence is a plain hash-line file: wordlist/rules/combinator only, no mask phases.
_MSCHAPV2_PHASES = ('wordlist', 'rules', 'essid_seed', 'combinator')


def _hash_family(args):
    """Resolve the hash family for wifi_crack; anything but the two known families fails closed."""
    family = (args.get('hash_family') or 'pka').strip().lower()
    if family not in _HASH_FAMILY_MODE:
        raise ValueError('hash_family must be pka (WPA/WPA2-PSK) or mschapv2 (wifi_radius captures)')
    return family


def _essid_seed_words(essid):
    """Base words derived from the ESSID for the essid_seed phase; hashcat rules then capitalize and
    append digits/years (so 'Jpn' -> 'Jpn2024', 'Jpn5!' ...). Generic: nothing network-specific is
    hard-coded, it is only the name the operator's own scan reported."""
    e = (essid or "").strip()
    if not e:
        return []
    words = {e, e.lower()}
    for extracted in (re.sub(r"[^A-Za-z0-9]", "", e), re.sub(r"[^A-Za-z]", "", e)):
        if extracted:
            words.add(extracted)
            words.add(extracted.lower())
    for part in re.split(r"[^A-Za-z0-9]+", e):   # split 'Jpn_5.G' -> Jpn, 5, G
        if len(part) >= 3:
            words.add(part)
            words.add(part.lower())
    return sorted(w for w in words if w)


def _vm_token(p):
    """A shell token for a VM-side path that stays injection-safe AND lets a leading `~/` expand to
    the VM user's home (shlex.quote alone would freeze the tilde as a literal)."""
    p = p or ""
    if p == "~":
        return '"$HOME"'
    if p.startswith("~/"):
        return '"$HOME"/' + shlex.quote(p[2:])
    return shlex.quote(p)


def _crack_specs(token, wordlist, rule, mask, digit_lengths, essid, extra_words=None, mask_charset=""):
    """Map a phase-order token to one or more hashcat attack specs. Each spec is the argv AFTER
    `hashcat -m 22000 <opts>`: charset flags, `-a <mode>`, the literal `"$H"` (bash expands it in
    the driver), then the positional dict/mask. Every dynamic token is made injection-safe here
    (paths via _vm_token, masks via shlex.quote) so the generated driver line is safe. essid_seed
    reads "$SEED" (seed wordlist the driver writes) and runs when there is an ESSID OR extra_words;
    mask_charset (e.g. '?l?d') makes the mask attack's custom set #1 (?1)."""
    q = shlex.quote
    wl = _vm_token(wordlist)
    lengths = [max(_WPA2_MIN_LEN, min(int(n), 16)) for n in (digit_lengths or _DEFAULT_DIGIT_LENGTHS)]
    lengths = sorted(dict.fromkeys(lengths))            # dedupe, keep ascending (cheapest first)
    if token == "wordlist":
        return [("wordlist", f'-a 0 "$H" {wl}')]
    if token == "rules":
        return [("rules", f'-a 0 -r {_vm_token(rule)} "$H" {wl}')]
    if token == "essid_seed":
        # base words from the ESSID (+ any extra_words) with the same rule set; driver writes "$SEED".
        return [("essid_seed", f'-a 0 -r {_vm_token(rule)} "$H" "$SEED"')] if (_essid_seed_words(essid) or extra_words) else []
    if token == "digits":
        return [(f"digits{n}", f'-a 3 "$H" {q("?d" * n)}') for n in lengths]
    if token == "phone_th":
        # TH mobile numbers are 10 digits starting with 0 -> fix the leading 0, brute the other 9.
        return [("phone_th", f'-a 3 "$H" {q("0" + "?d" * 9)}')]
    if token == "vendor":
        return [("vendor_hex10", f'-1 {q(_HEX_UPPER)} -a 3 "$H" {q("?1" * 10)}'),
                ("vendor_hex8", f'-1 {q(_HEX_UPPER)} -a 3 "$H" {q("?1" * 8)}'),
                ("vendor_upper8", f'-a 3 "$H" {q("?u" * 8)}')]
    if token == "lower":
        return [("lower8", f'-a 3 "$H" {q("?l" * 8)}')]
    if token == "loweralnum":
        return [("loweralnum8", f'-1 {q("?l?d")} -a 3 "$H" {q("?1" * 8)}')]
    if token == "mixed9":
        # upper + 6 lower + 2 digits (e.g. 'Jpnnnnn19'); ~8e11 keyspace -> GPU/opt-in, not default.
        return [("mixed9", f'-a 3 "$H" {q("?u" + "?l" * 6 + "?d?d")}')]
    if token == "combinator":
        return [("combinator", f'-a 1 "$H" {wl} {wl}')]
    if token == "mask":
        if not mask:
            return []
        cs = f'-1 {q(mask_charset)} ' if mask_charset else ''
        return [("mask", f'{cs}-a 3 "$H" {q(mask)}')]
    return []


def _crack_plan(attack, wordlist, rule, mask, digit_lengths, phase_order, essid="",
                extra_words=None, mask_charset=""):
    """The ordered [(name, spec)] the driver will run. attack='auto' expands phase_order; a single
    attack mode yields just that one phase."""
    if attack == "auto":
        tokens = phase_order or _DEFAULT_PHASE_ORDER
    else:
        tokens = [attack]
    plan = []
    for tok in tokens:
        plan.extend(_crack_specs(tok, wordlist, rule, mask, digit_lengths, essid, extra_words, mask_charset))
    return plan


def _crack_launch_script(jobdir, cap, total_budget, phase_cap, plan, seed_words=None,
                         hashcat_bin="hashcat", hc_opts="", mode=22000, suffix=".22000"):
    """Write a detached driver into the backend (VM over SSH, or the Mac host locally) and start it
    so it outlives the launching call. The driver runs the plan in order, stops at the first cracked
    key, and distributes total_budget (0 = unlimited) across phases with an optional per-phase cap
    (0 = none). hashcat_bin/hc_opts let the Mac backend point at its own hashcat + Metal device flags.
    When the plan has an essid_seed phase, seed_words are written to "$SEED" for it to use.
    mode/suffix select the hash family: pka converts .cap/.pcapng via hcxpcapngtool to .22000;
    mschapv2 (.5500) uses the hash-line file as-is — no conversion tool involved."""
    calls = "\n".join(f'phase {shlex.quote(name)} {spec}' for name, spec in plan)
    seed_setup = ""
    if seed_words:
        seed_setup = "printf '%s\\n' " + " ".join(shlex.quote(w) for w in seed_words) + ' > "$SEED"\n'
    if mode == 5500:
        # mschapv2 evidence is already username::::response:challenge lines; use it directly.
        hash_case = '  *) H="$CAP" ;;'
    else:
        hash_case = (f'  *{suffix}) H="$CAP" ;;\n'
                     f'  *) H="$JOB/hash{suffix}"; hcxpcapngtool -o "$H" "$CAP" >/dev/null 2>&1 ;;')
    driver = r'''set +e
umask 077
JOB=@JOB@
CAP=@CAP@
TB=@TB@
PC=@PC@
HC=@HC@
HCOPTS="@HCOPTS@"
MODE=@MODE@
SEED="$JOB/seed.txt"
case "$CAP" in
@HASH_CASE@
esac
echo "$H" > "$JOB/hashpath"
if [ ! -s "$H" ]; then echo NOHASH > "$JOB/state"; exit 0; fi
POT="$JOB/pot"; OUT="$JOB/cracked.txt"; : > "$JOB/log"
@SEED_SETUP@echo running > "$JOB/state"
START=$(date +%s)
phase(){
  [ "$(cat "$JOB/state" 2>/dev/null)" = running ] || return 0
  NAME="$1"; shift
  echo "$NAME" > "$JOB/phase"
  RT=0
  if [ "$TB" -gt 0 ]; then EL=$(( $(date +%s) - START )); RT=$(( TB - EL )); if [ "$RT" -le 0 ]; then echo budget_exhausted > "$JOB/state"; return 0; fi; fi
  if [ "$PC" -gt 0 ] && { [ "$RT" -eq 0 ] || [ "$PC" -lt "$RT" ]; }; then RT="$PC"; fi
  RTF=""; [ "$RT" -gt 0 ] && RTF="--runtime $RT"
  echo "=== phase $NAME runtime=${RT} ===" >> "$JOB/log"
  "$HC" -m "$MODE" --potfile-path "$POT" -o "$OUT" --quiet $HCOPTS $RTF "$@" >> "$JOB/log" 2>&1
  if "$HC" -m "$MODE" --potfile-path "$POT" "$H" --show 2>/dev/null | grep -q ':'; then echo cracked > "$JOB/state"; fi
}
@CALLS@
if [ "$(cat "$JOB/state" 2>/dev/null)" = running ]; then
  if [ "$TB" -gt 0 ] && [ "$(( $(date +%s) - START ))" -ge "$TB" ]; then
    echo budget_exhausted > "$JOB/state"
  else echo done > "$JOB/state"; fi
fi
exit 0
'''
    for k, v in {"@JOB@": shlex.quote(jobdir), "@CAP@": _vm_token(cap), "@TB@": str(int(total_budget)),
                 "@PC@": str(int(phase_cap)), "@HC@": shlex.quote(hashcat_bin), "@HCOPTS@": hc_opts,
                 "@MODE@": str(int(mode)), "@HASH_CASE@": hash_case,
                 "@SEED_SETUP@": seed_setup, "@CALLS@": calls}.items():
        driver = driver.replace(k, v)
    jq = shlex.quote(jobdir)
    # setsid gives the job its own process group (clean cancel) but macOS has no setsid — fall back
    # to a plain background nohup there. $! is the driver pid either way (also the pgid under setsid).
    launch = ("set +e\numask 077\n"
              f"mkdir -p {jq}\n"
              f"cat > {jq}/driver.sh <<'AUNDA_DRIVER_EOF'\n{driver}\nAUNDA_DRIVER_EOF\n"
              f"cd {jq}\n"
              f"if command -v setsid >/dev/null 2>&1; then setsid nohup bash {jq}/driver.sh </dev/null >/dev/null 2>&1 &\n"
              f"else nohup bash {jq}/driver.sh </dev/null >/dev/null 2>&1 & fi\n"
              f'PID=$!; echo "$PID" > {jq}/pgid\n'
              f'ps -p "$PID" -o lstart= > {jq}/identity\n'
              "echo STARTED\n")
    return launch


def _parse_show(block, mode=22000):
    """hashcat --show prints '<hash>:<password>'. For -m 22000 the hash has no ':' (password is
    everything after the FIRST ':') and the ESSID is the 6th '*'-field, hex. For -m 5500 the hash
    line is username::::response:challenge — it DOES contain ':', so the password is everything
    after the LAST ':' and the username is the first field."""
    keys = []
    for line in block:
        line = line.strip()
        if ":" not in line:
            continue
        if mode == 5500:
            hash_part, password = line.rsplit(":", 1)
            parts = hash_part.split(":")
            username = parts[0] if parts else ""
            keys.append({"username": username, "password": password})
            continue
        hash_part, password = line.split(":", 1)
        essid = ""
        # 22000 hash: WPA*TYPE*PMKID-or-MIC*MAC_AP*MAC_STA*ESSID_HEX*... -> ESSID is field #5
        parts = hash_part.split("*")
        if len(parts) >= 6 and parts[5]:
            try:
                essid = bytes.fromhex(parts[5]).decode("utf-8", "replace")
            except ValueError:
                essid = ""
        keys.append({"essid": essid, "password": password})
    return keys


# ---- crack backend: VM (CPU, over SSH) vs Mac host (GPU via hashcat's Metal backend) -----------
# Capture always happens in the VM (needs Linux monitor-mode + the USB adapter); cracking is pure
# offline math on the captured file, so it can run on the Mac's GPU instead of the VM's CPU — much
# faster. backend='mac' scp's the capture out of the VM and runs the Mac's hashcat locally.

def _crack_base(backend):
    """Where a crack job's files live on the chosen backend."""
    return os.path.expanduser("~/.aunda/crack") if backend == "mac" else _WIFI_CAP_DIR


def _crack_jobdir(run_id, backend="vm"):
    if not re.fullmatch(r"[0-9a-f]{6,32}", run_id or ""):
        return None
    return f"{_crack_base(backend)}/crack-{run_id}"


def _mac_hashcat(ctx):
    def cfg(k, d=""):
        try:
            return (ctx.get_config(k, default=d) if ctx else d) or d
        except Exception:
            return d
    bin_ = cfg("mac_hashcat", "") or os.environ.get("AUNDA_MAC_HASHCAT") or "hashcat"
    # Default to OpenCL on the Apple GPU (--backend-ignore-metal): Homebrew hashcat 8.0.0's Metal
    # backend fails to build the -m 22000 kernel (inc_vendor.h include-path bug), while OpenCL drives
    # the same GPU fine. Override via mac_hashcat_opts / AUNDA_MAC_HC_OPTS once Metal is fixed
    # (e.g. '--backend-ignore-opencl' to force Metal).
    opts = cfg("mac_hashcat_opts", "") or os.environ.get("AUNDA_MAC_HC_OPTS") or "--backend-ignore-metal"
    return bin_, opts


def _crack_exec(ctx, backend, script, timeout):
    """Run a crack-control script on the chosen backend: locally on the Mac, or in the VM over SSH."""
    if backend == "mac":
        return subprocess.run(["bash", "-lc", script], text=True, capture_output=True, timeout=timeout)
    return _ssh_exec(ctx, script, timeout)


def _scp_from_vm(ctx, remote_path, local_path, timeout=120):
    """Copy a capture out of the VM to the Mac (for backend='mac'). Returns (ok, detail)."""
    try:
        Path(local_path).parent.mkdir(parents=True, exist_ok=True)
        cmd = ["scp", "-i", _ssh_key(ctx), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
               "-o", "ConnectTimeout=10", f"{_ssh_target(ctx)}:{remote_path}", local_path]
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
        if proc.returncode == 0 and Path(local_path).exists():
            return True, "copied"
        return False, (proc.stderr or proc.stdout or "scp failed").strip()[-200:]
    except Exception as exc:
        return False, str(exc)


def _crack_status_script(jobdir, hashcat_bin="hashcat", mode=22000):
    jq = shlex.quote(jobdir)
    hc = shlex.quote(hashcat_bin)
    return (f'JOB={jq}\n'
            f'echo "STATE=$(cat "$JOB/state" 2>/dev/null)"\n'
            f'echo "PHASE=$(cat "$JOB/phase" 2>/dev/null)"\n'
            f'PG=$(cat "$JOB/pgid" 2>/dev/null)\n'
            f'if [ -n "$PG" ] && kill -0 "$PG" 2>/dev/null; then echo "ALIVE=yes"; else echo "ALIVE=no"; fi\n'
            f'H=$(cat "$JOB/hashpath" 2>/dev/null)\n'
            f'echo "SHOW:"\n'
            f'[ -n "$H" ] && {hc} -m {mode} --potfile-path "$JOB/pot" "$H" --show 2>/dev/null | head -10\n'
            f'echo "ENDSHOW"\n'
            f'echo "LOGTAIL:"; tail -4 "$JOB/log" 2>/dev/null; echo "ENDLOG"\n')


def _crack_read_status(ctx, jobdir, backend="vm", hashcat_bin="hashcat", timeout=30, mode=22000):
    proc = _crack_exec(ctx, backend, _crack_status_script(jobdir, hashcat_bin, mode=mode), timeout)
    sout = proc.stdout or ""
    fields, show, grab_show = {}, [], False
    for line in sout.splitlines():
        if line.strip() == "SHOW:":
            grab_show = True
            continue
        if line.strip() == "ENDSHOW":
            grab_show = False
            continue
        if grab_show:
            show.append(line)
        elif "=" in line and line.split("=", 1)[0] in ("STATE", "PHASE", "ALIVE"):
            k, v = line.split("=", 1)
            fields[k] = v.strip()
    return fields, _parse_show(show, mode=mode), sout


def _crack_backend(args):
    b = (args.get("backend") or "mac").strip().lower()
    if b not in ("vm", "mac"):
        raise ValueError("backend must be mac or vm; do not silently switch backends")
    return b


def _crack_backend_setup(ctx, backend, args):
    """Resolve (hashcat_bin, hc_opts, wordlist, rule) for the backend. The Mac host uses its own
    hashcat + Metal device flags and its own wordlist/rule paths; the VM uses Kali's."""
    def cfg(k, d):
        try:
            return (ctx.get_config(k, default=d) if ctx else d) or d
        except Exception:
            return d
    if backend == "mac":
        hashcat_bin, hc_opts = _mac_hashcat(ctx)
        wordlist = (args.get("wordlist") or cfg("mac_wordlist", "~/wordlists/rockyou.txt")).strip()
        rule = (args.get("rule") or cfg("mac_rule", "/opt/homebrew/share/hashcat/rules/best64.rule")).strip()
    else:
        hashcat_bin, hc_opts = "hashcat", ""
        wordlist = (args.get("wordlist") or "~/wordlists/rockyou.txt").strip()
        rule = (args.get("rule") or "/usr/share/hashcat/rules/best64.rule").strip()
    return hashcat_bin, hc_opts, wordlist, rule


def _human_eta(seconds):
    if seconds is None:
        return "unknown"
    if seconds > 10 * 365 * 86400:
        return "infeasible (>10y)"
    for unit, size in (("y", 365 * 86400), ("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"~{seconds / size:.1f}{unit}"
    return f"~{max(1, int(seconds))}s"


def _phase_keyspace(name, wl_lines, rule_count, seed_count):
    """Candidate count for a phase (approx). Returns None when it cannot be known (e.g. no wordlist)."""
    wl = wl_lines or 0
    rc = rule_count or 1
    if name == "wordlist":
        return wl or None
    if name == "rules":
        return wl * rc or None
    if name == "essid_seed":
        return (seed_count or 0) * rc or None
    if name == "combinator":
        return wl * wl or None
    if name == "phone_th":
        return 10 ** 9
    if name.startswith("digits"):
        return 10 ** int(name[len("digits"):] or 8)
    if name == "vendor_hex10":
        return 16 ** 10
    if name == "vendor_hex8":
        return 16 ** 8
    if name in ("vendor_upper8", "lower8"):
        return 26 ** 8
    if name == "loweralnum8":
        return 36 ** 8
    if name == "mixed9":
        return 26 * (26 ** 6) * 100
    return None


def _parse_hashrate(text):
    """Use the aggregate speed once, or sum unique per-device measurements."""
    return _bench.parse_speed(text)


def _crack_methods(ctx, backend, hashcat_bin, hc_opts, wordlist, rule, essid, digit_lengths, order, mode=22000):
    """Benchmark the backend's WPA2 hashrate, then return each candidate method with its keyspace and
    a predicted ETA = keyspace / rate (the model predicts time from benchmark ÷ keyspace).
    mode=5500 (mschapv2) benchmarks the MSCHAPv2 family and only offers wordlist-style phases."""
    wl_q, rule_q = _vm_token(wordlist), _vm_token(rule)
    measured_rate = _backend_hashrate(ctx, backend, hashcat_bin, hc_opts, mode=mode)
    script = (f'echo "WLN=$(wc -l < {wl_q} 2>/dev/null | tr -d \' \')"\n'
              f'echo "RULEN=$(wc -l < {rule_q} 2>/dev/null | tr -d \' \')"\n')
    proc = _crack_exec(ctx, backend, script, 30)
    out = (proc.stdout or "") if proc.returncode == 0 else ""
    rate = measured_rate
    def _int(tag):
        m = re.search(rf"{tag}=(\d+)", out)
        return int(m.group(1)) if m else 0
    wl_lines, rule_count = _int("WLN"), _int("RULEN")
    seed_count = len(_essid_seed_words(essid))
    if mode == 5500:
        tokens = [t for t in (order or _MSCHAPV2_PHASES) if t in _MSCHAPV2_PHASES] or list(_MSCHAPV2_PHASES)
    else:
        tokens = order or _DEFAULT_PHASE_ORDER
    plan = _crack_plan("auto", wordlist, rule, "", digit_lengths, tokens, essid)
    methods = []
    for name, _spec in plan:
        ks = _phase_keyspace(name, wl_lines, rule_count, seed_count)
        eta = (ks / rate) if (ks and rate) else None
        methods.append({"method": name, "keyspace": ks,
                        "eta_seconds": None if eta is None else int(eta), "eta": _human_eta(eta)})
    return {"backend": backend, "hash_family": "mschapv2" if mode == 5500 else "pka", "mode": mode,
            "hashrate_hs": int(rate) if rate else None,
            "wordlist_lines": wl_lines or None, "rule_count": rule_count or None,
            "methods": methods, "auto": "runs the methods in order, stops at the first hit",
            "custom": "pass attack='mask' with your own `mask`" if mode != 5500 else
                      "mschapv2 families use wordlist/rules/essid_seed/combinator only (no mask phases)",
            "note": None if rate else "benchmark unavailable (hashcat not reachable on this backend?)"}


# ---- hints -> a concrete, narrowed attack (the "ask first" best practice) ------------------
# Human answers ("8 chars, lowercase+digits, starts with Jpn, ends 19") become a precise mask or a
# targeted wordlist, which shrinks the keyspace (and the ETA) by orders of magnitude vs brute force.

_CHARSET = {"digit": ("?d", 10), "lower": ("?l", 26), "upper": ("?u", 26), "symbol": ("?s", 33)}


def _norm_words(words):
    """Dedupe word hints, keeping order, and add a lowercased variant of each (rules re-case them)."""
    out, seen = [], set()
    for w in (words or []):
        for v in (str(w).strip(), str(w).strip().lower()):
            if v and v not in seen:
                seen.add(v)
                out.append(v)
    return out


def _mask_escape(s):
    return (s or "").replace("?", "??")   # a literal '?' in a hashcat mask is '??'


def _benchmark_identity(ctx, backend, hashcat_bin, hc_opts, mode=22000):
    hc = shlex.quote(hashcat_bin)
    # All identity probes run on the selected backend, using its actual binary/options.
    probe = _crack_exec(ctx, backend,
        f'echo WIFI_BENCH_ID; command -v {hc} || exit 1; {hc} --version || exit 1; '
        f'echo DEVICES; {hc} -I {hc_opts}', 30)
    if probe.returncode or not (probe.stdout or '').startswith('WIFI_BENCH_ID\n'):
        return None
    lines = probe.stdout.splitlines()
    if len(lines) < 5 or 'DEVICES' not in lines:
        return None
    marker = lines.index('DEVICES')
    devices = '\n'.join(lines[marker + 1:]).strip()
    if not devices or not re.search(r'(Device|Processor|Metal|OpenCL|CUDA)', devices, re.I):
        return None
    return {'backend': backend, 'instance': _ssh_target(ctx) if backend == 'vm' else os.uname().nodename,
                'binary': lines[1], 'version': lines[2], 'devices': devices,
                'options': hc_opts, 'benchmark_options': ['-b', '-m', str(mode), '--runtime=120', '--quiet'],
                'mode': mode}


def _backend_hashrate(ctx, backend, hashcat_bin, hc_opts, timeout=240, mode=22000):
    """Measured-only cached speed for the selected backend; no backend fallback."""
    _benchmark_record.set(None)
    identity = _benchmark_identity(ctx, backend, hashcat_bin, hc_opts, mode=mode)
    if not identity:
        return None
    cached = _bench.get(_state, identity)
    if cached:
        _benchmark_record.set({**cached, 'cache_hit': True})
        return cached['hashrate_hs']
    hc = shlex.quote(hashcat_bin)
    proc = _crack_exec(ctx, backend, f'{hc} -b -m {mode} --runtime=120 --quiet {hc_opts}', min(timeout, 240))
    rate = _parse_hashrate(proc.stdout or '') if proc.returncode == 0 else None
    if rate:
        row = _bench.save(_state, identity, rate)
        _benchmark_record.set({**row, 'cache_hit': False})
    return rate


def _advise_from_hints(hints):
    """Use remembered facts without silently changing lengths or inventing a vendor shape."""
    h = dict(hints or {})
    for key in ("length", "length_min", "length_max"):
        if key in h and (isinstance(h[key], bool) or not isinstance(h[key], int)
                         or not 8 <= h[key] <= 63):
            raise ValueError(f"{key} must be an integer between 8 and 63; clarify the remembered length")
    lo, hi = h.get("length_min"), h.get("length_max")
    if lo is not None and hi is not None and lo > hi:
        raise ValueError("length_min exceeds length_max; clarify the range")
    length = h.get("length")
    if length is not None and ((lo is not None and length < lo) or (hi is not None and length > hi)):
        raise ValueError("exact length conflicts with the remembered range")
    prefix, suffix = str(h.get("prefix") or ""), str(h.get("suffix") or "")
    if h.get("is_phone_th"):
        if length not in (None, 10) or (lo is not None and lo > 10) or (hi is not None and hi < 10):
            raise ValueError("phone hint conflicts with the remembered length")
        if prefix and not prefix.startswith("0"):
            raise ValueError("phone hint conflicts with the remembered prefix")
        if any(c not in "0123456789" for c in prefix + suffix):
            raise ValueError("phone hint conflicts with non-digit prefix/suffix")
        h["charset"], length, prefix = ["digit"], 10, prefix or "0"
    charset = list(dict.fromkeys(h.get("charset") or []))
    if any(c not in _CHARSET for c in charset):
        raise ValueError("unknown charset; clarify the character types")
    if length is None and lo is not None and lo == hi:
        length = lo
    if length is not None and len(prefix) + len(suffix) > length:
        raise ValueError("prefix plus suffix exceeds total length; clarify overlapping/incorrect hints")
    if charset and length is not None:
        if not (prefix + suffix).isascii():
            raise ValueError("non-ASCII remembered text needs a wordlist plan, not a byte-mask length guess")
        mid = length - len(prefix) - len(suffix)
        if len(charset) == 1:
            ph, size, cs = _CHARSET[charset[0]][0], _CHARSET[charset[0]][1], ""
        else:
            cs = "".join(_CHARSET[c][0] for c in charset)
            ph, size = "?1", sum(_CHARSET[c][1] for c in charset)
        rec = {"attack": "mask", "mask": _mask_escape(prefix) + ph * mid + _mask_escape(suffix),
               "keyspace": size ** mid,
               "why": f"exact length {length}; unknown positions use {'+'.join(charset)}; literal prefix/suffix preserved"}
        if cs:
            rec["mask_charset"] = cs
        return rec
    words = _norm_words(h.get("words"))
    rec = {"attack": "auto", "phase_order": (["essid_seed"] if words else []) + ["wordlist", "rules"],
           "keyspace": None, "why": "bounded dictionary/rules search; no unconstrained brute-force phases"}
    if words:
        rec["words"] = words
    notes = []
    if length is not None:
        notes.append("exact length remembered but character set unknown; dictionary candidates are not length-filtered")
    if lo is not None or hi is not None:
        notes.append("length range retained as context; this is not exhaustive across that range; choose an exact length for a mask")
    if prefix or suffix:
        notes.append("remembered prefix/suffix are context only in this dictionary plan; candidates are not filtered by them")
    if h.get("brand"):
        notes.append("router brand is context only; no vendor password shape has been established")
    if notes:
        rec["note"] = "; ".join(notes)
    return rec


def _crack_input_digest(ctx, backend, capture):
    path = shlex.quote(capture)
    sha = 'shasum -a 256' if backend == 'mac' else 'sha256sum'
    validate = """LC_ALL=C awk -F'[*]' 'NF == 9 && $1 == "WPA" && ($2 == "01" || $2 == "02") && length($3) == 32 && $3 !~ /[^[:xdigit:]]/ && length($4) == 12 && $4 !~ /[^[:xdigit:]]/ && length($5) == 12 && $5 !~ /[^[:xdigit:]]/ && length($6) <= 64 && length($6) % 2 == 0 && $6 !~ /[^[:xdigit:]]/ {found=1; next} NF {bad=1} END {exit !(found && !bad)}'"""
    result = _crack_exec(ctx, backend,
                         f"test ! -L {path} && test -s {path} && {validate} {path} && {sha} {path}", 30)
    digest = (result.stdout or '').split()
    if result.returncode or not digest or not re.fullmatch('[0-9a-fA-F]{64}', digest[0]):
        raise ValueError('capture_22000 is missing, empty or invalid; no ready plan created')
    return digest[0].lower()


def _mschapv2_digest(ctx, backend, capture):
    """SHA-256 of a .5500 hash-line file. Each line must be exactly
    username::::response(48 hex):challenge(16 hex) — the hashcat -m 5500 format.
    `user::::resp:chal` splits into 6 ':'-fields: user, '', '', '', resp, chal."""
    path = shlex.quote(capture)
    sha = 'shasum -a 256' if backend == 'mac' else 'sha256sum'
    validate = """LC_ALL=C awk -F':' '{ if (NF != 6) {bad=1; exit} r=$5; c=$6; if (length(r)!=48 || r !~ /^[0-9a-fA-F]+$/) {bad=1; exit}; if (length(c)!=16 || c !~ /^[0-9a-fA-F]+$/) {bad=1; exit} } END { if (!bad && NR > 0) exit 0; exit 1 }'"""
    result = _crack_exec(ctx, backend,
                         f"test ! -L {path} && test -s {path} && {validate} {path} && {sha} {path}", 30)
    digest = (result.stdout or '').split()
    if result.returncode or not digest or not re.fullmatch('[0-9a-fA-F]{64}', digest[0]):
        raise ValueError('mschapv2 hash file is missing, empty or malformed; expected username::::response:challenge lines')
    return digest[0].lower()


def _verified_crack_input(ctx, backend, capture, is_local, hash_family='pka'):
    """Stage existing hash evidence before offering a plan; no capture or cracking."""
    suffix = _HASH_FAMILY_FILE.get(hash_family, '.22000')
    if not capture.endswith(suffix):
        raise ValueError(f'use verified capture{suffix} evidence from wifi_capture/wifi_radius, not raw .cap/.pcapng; verify evidence before proposing a plan')
    digest_fn = _mschapv2_digest if hash_family == 'mschapv2' else _crack_input_digest
    if backend == 'mac' and not is_local:
        import fcntl
        import tempfile
        source_digest = digest_fn(ctx, 'vm', capture)
        directory = _state.directory('evidence')
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
        staged = directory / (source_digest + suffix)
        lockfd = os.open(directory / (source_digest + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        temporary = None
        try:
            try:
                fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('Evidence transfer busy; retry advice when the current transfer finishes')
            if staged.is_symlink():
                raise ValueError('Refusing symlink evidence destination')
            if staged.is_file():
                if (digest_fn(ctx, 'mac', str(staged)) != source_digest
                        or digest_fn(ctx, 'vm', capture) != source_digest):
                    raise ValueError('Staged hash digest mismatch; evidence was changed')
            else:
                fd, temporary = tempfile.mkstemp(prefix='.transfer-', dir=directory)
                os.close(fd)
                ok, reason = _scp_from_vm(ctx, capture, temporary)
                if not ok:
                    raise ValueError('Hash transfer failed; check VM reachability and evidence path')
                if (digest_fn(ctx, 'mac', temporary) != source_digest
                        or digest_fn(ctx, 'vm', capture) != source_digest):
                    raise ValueError('Source/destination SHA256 mismatch; obtain stable capture evidence before advice')
                os.chmod(temporary, 0o600)
                os.replace(temporary, staged)
                temporary = None
            os.chmod(staged, 0o400)
            capture = str(staged)
        finally:
            if temporary:
                Path(temporary).unlink(missing_ok=True)
            os.close(lockfd)

    return capture, digest_fn(ctx, backend, capture)


def wifi_crack(ctx, args, session_id="", **kwargs):
    """Offline-crack a captured handshake/PMKID, detached, on a chosen backend (VM=CPU or Mac=GPU).
    No radio, no root. Staged `auto` plan by default; default budget is 30 minutes; explicit unlimited must be confirmed; poll/cancel anytime."""
    action = (args.get("action") or "start").strip().lower()
    if action not in ("start", "status", "cancel", "methods", "advise"):
        action = "start"
    try:
        backend = _crack_backend(args)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    try:
        family = _hash_family(args)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    mode = _HASH_FAMILY_MODE[family]
    suffix = _HASH_FAMILY_FILE[family]
    digest_fn = _mschapv2_digest if family == "mschapv2" else _crack_input_digest

    # ---- turn clarifying answers (hints) into a narrowed attack + its predicted ETA ----
    if action == "advise":
        try:
            hashcat_bin, hc_opts, _wl, _rule = _crack_backend_setup(ctx, backend, args)
            remembered = _hints.load(_state, args['bssid']) if args.get('bssid') else {}
            effective = _hints.merged(remembered, args.get('hints') or {}, args.get('clear_hints', []))
            rec = _advise_from_hints(effective)
            if family == "mschapv2" and rec.get("attack") == "mask":
                return json.dumps({"error": "mschapv2 (hashcat -m 5500) has no mask phases; a remembered "
                                            "length/charset does not narrow a dictionary attack. "
                                            "Use the words hint for essid_seed/combinator, or phase_order "
                                            "wordlist,rules,essid_seed,combinator"}, ensure_ascii=False)
            rec.update(remembered_hints=remembered, effective_hints=effective,
                       hint_diff=_hints.diff(remembered, effective),
                       hint_memory='Only previously confirmed facts are persisted; propose corrections with wifi_hints.')
            cap = (args.get("capture") or "").strip()
            if not cap:
                return json.dumps({"error": "advise needs the verified capture path to bind the plan to its evidence"})
            if backend == "vm":
                ok_vm, detail = _vm_reachable(ctx)
                if not ok_vm:
                    return json.dumps({"error": f"Kali VM unreachable — {detail}"})
            cap, evidence_digest = _verified_crack_input(ctx, backend, cap, bool(args.get('capture_is_local')), family)
            if args.get('bssid') and family == 'pka':
                mac = _hints.target(args['bssid']).replace(':', '')
                check = _crack_exec(ctx, backend, "LC_ALL=C awk -F'[*]' 'NF && tolower($4) != " +
                                    '\"' + mac + '\"' + " {bad=1} END {exit bad}' " + shlex.quote(cap), 30)
                if check.returncode:
                    raise ValueError('Hint BSSID does not match verified capture target')
            _benchmark_record.set(None)
            rate = _backend_hashrate(ctx, backend, hashcat_bin, hc_opts, mode=mode)
            if not rate or rate <= 0:
                return json.dumps({"error": "backend benchmark unavailable; no ready compute device/speed verified; do not start or install runtimes automatically",
                                   "backend": backend, "backend_ready": False})
            budget = int(args.get("max_runtime", 1800))
            phase_budget = int(args.get("phase_runtime", 600))
            if budget < 0 or (0 < budget < 30) or phase_budget < 0:
                raise ValueError("invalid time budget: total is 0 (explicit unlimited) or at least 30 seconds; phase budget cannot be negative")
            if budget and (phase_budget == 0 or phase_budget > budget):
                phase_budget = budget
            rec.update(backend=backend, backend_ready=True, hashrate_hs=int(rate),
                       max_runtime=budget, phase_runtime=phase_budget, plan_id=uuid.uuid4().hex[:8])
            rec["eta_seconds"] = int(rec["keyspace"] / rate) if rec.get("keyspace") else None
            rec["eta"] = _human_eta(rec["keyspace"] / rate) if rec.get("keyspace") else "unknown: dictionary/rules candidate count not measured"
            rec["coverage"] = ("partial within time budget" if budget and rec.get("keyspace", 0)
                               and rec["keyspace"] / rate > budget else "only the selected candidate plan; not proof of password strength")
            start = {k: args[k] for k in ("capture", "capture_is_local", "essid", "wordlist", "rule") if k in args}
            start.update(capture=cap, capture_is_local=(backend == 'mac'), capture_sha256=evidence_digest,
                         initial_wait=max(0, min(int(args.get('initial_wait', 0)), 120)), hash_family=family)
            start.update({k: rec[k] for k in ("backend", "attack", "mask", "mask_charset", "phase_order", "words",
                                             "max_runtime", "phase_runtime") if k in rec})
            measurement = _benchmark_record.get()
            if measurement:
                rec['benchmark'] = measurement
                start['benchmark_key'] = _bench.key(measurement['identity'])
            rec["start_args"] = start
            rec["next"] = ("Show plan_id, remembered facts/unknowns, why, note, measured speed, eta and time budget. "
                           "Request the native confirmation menu with this plan_id. A submitted Start answer "
                           "is human confirmation even in this turn; do not ask again in chat. "
                           "Only after confirmation call action='start' with exactly start_args.")
            return json.dumps(rec, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"error": str(exc)})

    # ---- predict methods + ETA for the chosen backend ----
    if action == "methods":
        try:
            hashcat_bin, hc_opts, wordlist, rule = _crack_backend_setup(ctx, backend, args)
            essid = (args.get("essid") or "").strip()
            digit_lengths = [int(args["digit_len"])] if args.get("digit_len") is not None else _DEFAULT_DIGIT_LENGTHS
            order = args.get("phase_order")
            if isinstance(order, str):
                order = [t.strip() for t in re.split(r"[,\s]+", order) if t.strip()]
            if backend == "vm":
                ok_vm, detail = _vm_reachable(ctx)
                if not ok_vm:
                    return json.dumps({"error": f"Kali VM unreachable — {detail}"})
            return _crack_methods_json(ctx, backend, hashcat_bin, hc_opts, wordlist, rule, essid, digit_lengths, order, mode=mode)
        except Exception as exc:
            return json.dumps({"error": str(exc)})

    # ---- poll / stop an existing detached job ----
    if action in ("status", "cancel"):
        run_id = (args.get("run_id") or "").strip().lower()
        jobdir = _crack_jobdir(run_id, backend)
        if not jobdir:
            return json.dumps({"error": "status/cancel needs the run_id returned by action='start'."})
        hashcat_bin, hc_opts, _wl, _rule = _crack_backend_setup(ctx, backend, args)
        if backend == "vm":
            ok_vm, detail = _vm_reachable(ctx)
            if not ok_vm:
                return json.dumps({"error": f"Kali VM unreachable — {detail}", "run_id": run_id})
        if action == 'cancel':
            row = _state.read(_state.directory('jobs') / (run_id + '.json')) or {}
            if row.get('session') != session_id or row.get('backend') != backend:
                return json.dumps({'error': 'Crack ownership not verified', 'state': 'unknown'})
            return json.dumps(_observe_owned_job(ctx, row, session_id, cancel=True))
        fields, keys, raw = _crack_read_status(ctx, jobdir, backend, hashcat_bin, mode=mode)
        return json.dumps({"run_id": run_id, "backend": backend, "state": fields.get("STATE") or "unknown",
                           "phase": fields.get("PHASE") or None, "alive": fields.get("ALIVE") == "yes",
                           "cracked": bool(keys), "keys": keys, "raw_tail": raw.strip()[-400:]},
                          ensure_ascii=False)

    # ---- start a new detached job ----
    run_id = uuid.uuid4().hex[:12]
    try:
        cap = (args.get("capture") or "").strip()
        mask = args.get("mask") or ""   # leading/trailing spaces may be literal password characters
        mask_charset = (args.get("mask_charset") or "").strip()   # custom set #1 for attack='mask'
        essid = (args.get("essid") or "").strip()   # seeds the essid_seed phase; optional
        words = args.get("words")                    # extra seed words (owner/context) for essid_seed
        if isinstance(words, str):
            words = [w for w in re.split(r"[,\n]+", words) if w.strip()]
        extra_words = _norm_words(words)
        capture_is_local = bool(args.get("capture_is_local", False))
        if args.get('capture_sha256') and digest_fn(ctx, backend, cap) != args['capture_sha256']:
            raise ValueError('capture changed after advice; create and confirm a fresh plan before starting')
        hashcat_bin, hc_opts, wordlist, rule = _crack_backend_setup(ctx, backend, args)
        if args.get('benchmark_key'):
            identity = _benchmark_identity(ctx, backend, hashcat_bin, hc_opts, mode=mode)
            if not identity or _bench.key(identity) != args['benchmark_key']:
                raise ValueError('Backend/device/version/options changed after advice; confirm a fresh plan')
        # digit lengths: an explicit digit_len means just that length; otherwise auto tries 8-10.
        digit_lengths = [int(args["digit_len"])] if args.get("digit_len") is not None else _DEFAULT_DIGIT_LENGTHS
        attack = (args.get("attack") or "auto").strip().lower()
        if attack not in ("auto", "wordlist", "rules", "mask", "combinator"):
            attack = "auto"
        # runtime: default is 30 minutes; explicit 0 is unlimited and must be confirmed in the plan.
        max_runtime = int(args.get("max_runtime", 1800))
        if max_runtime < 0 or 0 < max_runtime < 30:
            raise ValueError("max_runtime must be 0 (explicit unlimited) or at least 30 seconds")
        # per-phase cap keeps a staged/unlimited run moving past an infeasible phase; 0 = none.
        phase_runtime = int(args.get("phase_runtime", 600) or 0)
        if phase_runtime < 0:
            raise ValueError("phase_runtime cannot be negative")
        initial_wait = max(0, min(int(args.get("initial_wait", 15) or 0), 120))
        order = args.get("phase_order")
        if isinstance(order, str):
            order = [t.strip() for t in re.split(r"[,\s]+", order) if t.strip()]
        if family == "mschapv2":
            # MSCHAPv2 is wordlist/rules/combinator territory: masks and digit brute force do not
            # apply to the 3xDES-over-NT-hash core, so they are rejected rather than silently run.
            if attack == "mask":
                return json.dumps({"error": "attack='mask' is WPA/WPA2-PSK only; mschapv2 uses "
                                            "wordlist/rules/essid_seed/combinator (hash_family='pka' for masks)",
                                   "run_id": run_id})
            if order:
                order = [t for t in order if t in _MSCHAPV2_PHASES]
                if not order:
                    return json.dumps({"error": "phase_order has no mschapv2 phases; use " +
                                                ",".join(_MSCHAPV2_PHASES), "run_id": run_id})
            elif attack == "auto":
                # auto expands phase_order; without a default override it would include digit/mask
                # phases that do not exist for 5500.
                order = list(_MSCHAPV2_PHASES)
        if not cap:
            return json.dumps({"error": f"capture (path to a .cap or {suffix}) is required", "run_id": run_id})
        if attack == "mask" and not mask:
            return json.dumps({"error": "attack='mask' needs a `mask`, e.g. '?d?d?d?d?d?d?d?d' (8 digits) or "
                               "'?u?l?l?l?l?l?d?d'. WPA2 brute-force is only feasible for short/patterned keys.",
                               "run_id": run_id})
        plan = _crack_plan(attack, wordlist, rule, mask, digit_lengths, order, essid, extra_words, mask_charset)
        if not plan:
            return json.dumps({"error": f"no crack phases resolved for attack='{attack}'", "run_id": run_id})

        jobdir = _crack_jobdir(run_id, backend)
        # Advice and start share the same verified immutable staging path.
        cap, digest = _verified_crack_input(ctx, backend, cap, capture_is_local, family)
        if args.get('capture_sha256') and digest != args['capture_sha256']:
            raise ValueError('capture changed after advice; confirm fresh advice')

        seed_words = (_essid_seed_words(essid) + extra_words) if any(n == "essid_seed" for n, _ in plan) else None
        launch = _crack_launch_script(jobdir, cap, max_runtime, phase_runtime, plan, seed_words,
                                      hashcat_bin, hc_opts, mode=mode, suffix=suffix)
        _progress.record(globals(), ctx, args, session_id, {'run_id': run_id, 'event': 'wifi_crack', 'backend': backend, 'state': 'launching'})
        proc = _crack_exec(ctx, backend, launch, 60)
        if "STARTED" not in (proc.stdout or ""):
            return json.dumps({"error": f"could not launch the crack job on backend '{backend}'.",
                               "run_id": run_id, "detail": (proc.stderr or proc.stdout or "").strip()[-300:]})

        # Briefly poll so an instant wordlist hit (or a missing-hash error) comes back in this call;
        # long runs return 'running' and are polled later with action='status'.
        fields, keys, raw = {}, [], ""
        deadline = time.time() + initial_wait
        while True:
            fields, keys, raw = _crack_read_status(ctx, jobdir, backend, hashcat_bin, mode=mode)
            if fields.get("STATE") in ("cracked", "done", "budget_exhausted", "canceled", "NOHASH") or time.time() >= deadline:
                break
            time.sleep(min(5, max(1, initial_wait // 3)))
        state = fields.get("STATE") or "running"
        record = {"run_id": run_id, "session_id": session_id, "event": "wifi_crack", "capture": cap,
                  "hash_family": family,
                  "attack": attack, "phases": [n for n, _ in plan], "wordlist": wordlist,
                  "max_runtime": max_runtime or "unlimited", "phase_runtime": phase_runtime or "none",
                  "backend": backend, "runs_on": _runs_on(ctx, "mac" if backend == "mac" else "vm"),
                  "device": "Mac GPU" if backend == "mac" else "Kali VM (CPU)",
                  "jobdir": jobdir, "state": state, "phase": fields.get("PHASE") or None,
                  "cracked": bool(keys), "keys": keys, "ts": time.time()}
        if state == "NOHASH":
            record["error"] = (f"No crackable hash line from {cap} (empty or malformed mschapv2 hash file)."
                               if family == "mschapv2" else
                               f"No crackable hash from {cap} (no handshake/PMKID captured?).")
        elif not keys and ("No devices found" in raw or "No backend" in raw):
            # hashcat has no compute device on this backend — it never actually ran. On a headless
            # Kali VM that means no OpenCL CPU runtime; install one (e.g. pocl-opencl-icd), or crack
            # on the Mac GPU with backend='mac'.
            record["state"] = "no_device"
            record["error"] = (f"hashcat found no compute device on backend '{backend}', so nothing was "
                               "cracked. Stop and verify a working backend with the operator; do not install "
                               "runtimes or change backends automatically.")
        elif state == "running":
            record["message"] = (f"Crack running detached on the {record['device']}. Poll with "
                                  f"wifi_crack(action='status', run_id='{run_id}', backend='{backend}'), "
                                  "or stop with action='cancel'.")
        _save_artifact(ctx, session_id, {k: v for k, v in record.items() if k != "keys"})
        _audit(ctx, {"ts": record["ts"], "run_id": run_id, "session_id": session_id, "event": "wifi_crack",
                     "capture": cap, "backend": backend, "state": state, "cracked": bool(keys)})
        return json.dumps(record, ensure_ascii=False)
    except subprocess.TimeoutExpired:
        return json.dumps({"error": "transport timed out launching the crack; check the backend.", "run_id": run_id})
    except Exception as exc:
        return json.dumps({"error": str(exc), "run_id": run_id})


def _crack_methods_json(ctx, backend, hashcat_bin, hc_opts, wordlist, rule, essid, digit_lengths, order, mode=22000):
    return json.dumps(_crack_methods(ctx, backend, hashcat_bin, hc_opts, wordlist, rule,
                                     essid, digit_lengths, order, mode=mode), ensure_ascii=False)


# ---- wifi: geolocate an authorized BSSID (WiGLE) -------------------------------------------
# Look up the physical location of a BSSID from WiGLE's wardriving database. Gated the same way as
# capture: the BSSID must already be in wifi-scope, so this cannot geolocate an arbitrary MAC — a
# privacy guard, not just an auth one. Honours the external-data mode (off = refuse, like cve_lookup).

def _external_mode(ctx):
    m = (os.environ.get("AUNDA_EXTERNAL") or "").strip().lower()
    if not m:
        try:
            m = Path(os.path.expanduser("~/.aunda/external")).read_text().strip().lower()
        except Exception:
            m = ""
    return m or "full"


def _wigle_creds(ctx):
    def cfg(k):
        try:
            return (ctx.get_config(k, default="") if ctx else "") or ""
        except Exception:
            return ""
    name = (cfg("wigle_api_name") or os.environ.get("WIGLE_API_NAME") or "").strip()
    token = (cfg("wigle_api_token") or os.environ.get("WIGLE_API_TOKEN") or "").strip()
    if not (name and token):
        combo = (cfg("wigle_api_key") or os.environ.get("WIGLE_API_KEY") or "").strip()
        if ":" in combo:
            name, token = (p.strip() for p in combo.split(":", 1))
    return name, token


def _wigle_lookup(name, token, bssid, timeout=20):
    url = "https://api.wigle.net/api/v2/network/search?" + urllib.parse.urlencode({"netid": bssid.upper()})
    auth = base64.b64encode(f"{name}:{token}".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def wifi_locate(ctx, args, session_id="", **kwargs):
    """Geolocate an AUTHORIZED BSSID (must be in wifi-scope) via the WiGLE API. Returns lat/long +
    a map link, or a clear reason it could not (out of scope, offline mode, no creds, not found)."""
    run_id = uuid.uuid4().hex[:12]
    try:
        bssid = (args.get("bssid") or "").strip()
        if not _is_bssid(bssid):
            return json.dumps({"error": "give a BSSID AA:BB:CC:DD:EE:FF to locate.", "run_id": run_id})
        ok_auth, why = _wifi_authorized(bssid, "")
        if not ok_auth:
            _audit(ctx, {"ts": time.time(), "run_id": run_id, "session": session_id, "event": "wifi_locate",
                         "bssid": bssid, "mode": "blocked", "reason": why})
            return json.dumps({"error": f"Out of wifi-scope — not looked up. {why} (geolocation is for "
                               "authorized targets only).", "run_id": run_id})
        if _external_mode(ctx) == "off":
            return json.dumps({"error": "external-data mode is 'off' (offline) — wifi_locate needs an online "
                               "lookup. Use it only in an authorized, online engagement (cve/full mode).",
                               "run_id": run_id})
        name, token = _wigle_creds(ctx)
        if not (name and token):
            return json.dumps({"error": "WiGLE API credentials not set. Put WIGLE_API_NAME + WIGLE_API_TOKEN "
                               "(or WIGLE_API_KEY='name:token') in env/config — get them free at wigle.net "
                               "(Account → Show my token).", "run_id": run_id})
        try:
            data = _wigle_lookup(name, token, bssid)
        except urllib.error.HTTPError as he:
            hint = {401: "bad WiGLE credentials", 429: "WiGLE rate/quota limit reached"}.get(he.code,
                                                                                             f"HTTP {he.code}")
            return json.dumps({"error": f"WiGLE lookup failed: {hint}.", "run_id": run_id})
        except Exception as ne:
            return json.dumps({"error": f"WiGLE lookup error: {ne}", "run_id": run_id})
        results = [r for r in (data.get("results") or []) if r.get("trilat") is not None]
        record = {"run_id": run_id, "session_id": session_id, "event": "wifi_locate", "bssid": bssid,
                  "runs_on": "💻 Mac host → WiGLE API", "source": "wigle", "found": bool(results),
                  "ts": time.time()}
        if results:
            r = results[0]
            lat, lon = r.get("trilat"), r.get("trilong")
            record.update({"lat": lat, "lon": lon, "observed_essid": r.get("ssid"),
                           "last_seen": r.get("lastupdt"),
                           "map_url": f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=18/{lat}/{lon}"})
        else:
            record["message"] = "BSSID not present in WiGLE's database (never wardriven, or too new)."
        _save_artifact(ctx, session_id, record)
        _audit(ctx, {"ts": record["ts"], "run_id": run_id, "session_id": session_id, "event": "wifi_locate",
                     "bssid": bssid, "found": bool(results)})
        return json.dumps(record, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": str(exc), "run_id": run_id})


# ---- registration --------------------------------------------------------------------------


def _registered_job(ctx, handler, args, session_id='', **kwargs):
    result = json.loads(handler(ctx, args, session_id=session_id, **kwargs))
    if result.get('status') == 'choice_required':
        return json.dumps(result)
    if result.get('run_id'):
        result.setdefault('event', handler.__name__)
    if handler is wifi_capture and result.get('hash22000_ready') and result.get('state') == 'finished':
        meta = _cap_meta_load(result['run_id']) or {}
        if meta.get('stage_backend') == 'mac':
            try:
                path, digest = _verified_crack_input(ctx, 'mac', result['capture_22000'], False)
                result['staging'] = {'status': 'verified', 'path': path, 'sha256': digest, 'backend': 'mac'}
            except (ValueError, OSError) as exc:
                result['staging'] = {'status': 'failed', 'error': str(exc)}
    _progress.record(globals(), ctx, args, session_id, result)
    return json.dumps(result, ensure_ascii=False)


def register(ctx):
    ctx.register_tool(name='wifi_progress', toolset='aunda', schema=_progress.SCHEMA,
                      handler=lambda args, **kw: wifi_progress(ctx, args, **kw))
    ctx.register_tool(name='wifi_preflight', toolset='aunda', schema=_report.SCHEMA_PREFLIGHT,
                      handler=lambda args, **kw: wifi_preflight(ctx, args, **kw))
    ctx.register_tool(name='wifi_report', toolset='aunda', schema=_report.SCHEMA_REPORT,
                      handler=lambda args, **kw: wifi_report(ctx, args, **kw))
    ctx.register_tool(name='wifi_prune', toolset='aunda', schema=_report.SCHEMA_PRUNE,
                      handler=lambda args, **kw: wifi_prune(ctx, args, **kw))
    ctx.register_tool(name='wifi_watch', toolset='aunda', schema=_watch.SCHEMA,
                      handler=lambda args, **kw: wifi_watch(ctx, args, **kw))
    ctx.register_tool(name='wifi_hints', toolset='aunda', schema={'name': 'wifi_hints',
        'description': 'Read confirmed per-BSSID hints, or propose corrections/clearing for native confirmation. Never send a full password.',
        'parameters': {'type': 'object', 'properties': {
            'action': {'type': 'string', 'enum': ['read', 'propose', 'save']}, 'bssid': {'type': 'string'},
            'hints': {'type': 'object'}, 'clear': {'type': 'array', 'items': {'type': 'string'}},
            'expected': {'type': 'object'}}, 'required': ['bssid'], 'additionalProperties': False}},
        handler=lambda args, **kw: wifi_hints(ctx, args, **kw))
    ctx.register_tool(name="wifi_assess", toolset="aunda", schema=_assess.SCHEMA,
                      handler=lambda args, **kw: wifi_assess(ctx, args, **kw))
    ctx.register_tool(name="wifi_mitm", toolset="aunda", schema=_mitm.SCHEMA,
                      handler=lambda args, **kw: wifi_mitm(ctx, args, **kw))
    ctx.register_tool(name="wifi_radius", toolset="aunda", schema=_radius.SCHEMA,
                      handler=lambda args, **kw: wifi_radius(ctx, args, **kw))
    ctx.register_tool(
        name="aunda_vm_run", toolset="aunda",
        schema={"name": "aunda_vm_run",
                "description": "Run ANY command in the Parallels Kali VM (full Kali CLI toolset) over SSH — the VM-only backend that replaces docker exec. Enforces the in-scope host allowlist (out-of-scope is blocked), logs every attempt to the audit trail, and gates every command with human approval on the Mac. By default the first command unlocks auto-approve once via Hermes' sudo-password prompt (type the Mac password in Hermes), then later commands run without re-prompting for a time window; declining falls back to per-command approval. Auto-approve skips only the prompt — scope + audit always apply. Fails closed with a clear message if the VM is unreachable (SSH not enabled). No automatic retry after denial or a transport failure.",
                "parameters": {"type": "object", "properties": {
                    "command": {"type": "string"},
                    "target": {"type": "string"},
                    "explanation": {"type": "string"},
                    "timeout": {"type": "integer", "minimum": 1, "maximum": 3600, "default": 300}},
                    "required": ["command", "target", "explanation"],
                    "additionalProperties": False}},
        handler=lambda args, **kw: run_command(ctx, args, **kw))
    ctx.register_tool(
        name="aunda_vm_up", toolset="aunda",
        schema={"name": "aunda_vm_up",
                "description": "Start the Parallels Kali VM (prlctl start) so pentest commands can run, and report whether SSH into it works. Safe to call when it is already running. No approval prompt.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
        handler=lambda args, **kw: up(ctx, args, **kw))
    ctx.register_tool(
        name="aunda_vm_down", toolset="aunda",
        schema={"name": "aunda_vm_down",
                "description": "Stop the Parallels Kali VM (prlctl stop) when the engagement is done. Safe to call when it is already stopped. No approval prompt.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
        handler=lambda args, **kw: down(ctx, args, **kw))
    ctx.register_tool(
        name="aunda_vm_status", toolset="aunda",
        schema={"name": "aunda_vm_status",
                "description": "Report the Parallels Kali VM state (prlctl status), whether SSH is reachable, auto-approve time left, and the latest 20 command records for this session.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
        handler=lambda args, **kw: status(ctx, args, **kw))
    ctx.register_tool(
        name="wifi_scope", toolset="aunda",
        schema={"name": "wifi_scope",
                "description": "Manage the AUTHORIZED wireless-target allowlist (~/.aunda/wifi-scope): 'prefill' binds a scan_id/target to a fresh native authorization plan; 'status' lists it, 'add'/'remove' a target (an ESSID or a BSSID AA:BB:CC:DD:EE:FF), 'clear' empties it. wifi_capture refuses any AP that is not in this list, and an EMPTY list authorizes nothing (fail-closed). 'add' GRANTS authorization and so needs fresh human approval every time — the model cannot self-authorize a target; if the human declines, it is not added. Put only networks you own or have written authorization to test.",
                "parameters": {"type": "object", "properties": {
                    "action": {"type": "string", "enum": ["status", "add", "remove", "clear", "prefill"], "default": "status"},
                    "target": {"type": "string", "description": "ESSID or BSSID (required for add/remove)"},
                    "scan_id": {"type": "string"}},
                    "additionalProperties": False}},
        handler=lambda args, **kw: wifi_scope(ctx, args, **kw))
    ctx.register_tool(
        name="wifi_scan", toolset="aunda",
        schema={"name": "wifi_scan",
                "description": "Discover nearby APs on the human-selected device. FIRST ask native clarify with question ต้องการสแกนด้วยอุปกรณ์ใด? and choices Mac / VM; wait for the actual response. Pass the matching device. No automatic switch. Mac/CoreWLAN and VM managed discovery may transmit probes. Results grant neither scope nor capture readiness. Show every returned AP for human selection; authorize the chosen BSSID with wifi_scope before capture.",
                "parameters": {"type": "object", "properties": {
                    "device": {"type": "string", "enum": ["mac", "vm"]},
                    "duration": {"type": "integer", "minimum": 10, "maximum": 60, "default": 15}},
                    "required": ["device"], "additionalProperties": False}},
        handler=lambda args, **kw: _registered_job(ctx, wifi_scan, args, **kw))
    ctx.register_tool(
        name="wifi_capture", toolset="aunda",
        schema={"name": "wifi_capture",
                "description": "FIRST call action=plan with exact scoped BSSID and security classification, show the returned plan and obtain native clarification confirmation. Start only exact start_args. Capture a WPA/WPA2 handshake or PMKID from an AUTHORIZED access point, in the Parallels Kali VM over the passed-through USB adapter. The target BSSID (or ESSID) MUST be in wifi-scope or it is refused; every run needs human approval on the Mac and is audited. Enables monitor mode, auto-detects the channel if omitted, captures for `duration` seconds (bounded, self-terminating), then restores the adapter. `deauth` (default false) sends a few deauth frames to speed the handshake and ALWAYS requires fresh approval — use only against an AP you are authorized to disrupt. Returns whether a handshake/PMKID was captured and the VM-side file paths for wifi_crack. It first probes to confirm the BSSID is actually on air: if the address is not seen it returns an error with `bssid_seen_on_air=false` (verify the SSID→BSSID mapping with a scan — do NOT retry with deauth), and it reports the `observed_essid` the BSSID really broadcasts so you can tell a name from an address. If you pass `essid` and no valid `bssid`, it SCANS and resolves the ESSID to its real BSSID + channel itself (the right way — never hand-type a MAC); if the ESSID maps to several BSSIDs (e.g. 2.4/5 GHz radios) it returns them under `resolved` and you pick one.",
                "parameters": {"type": "object", "properties": {
                    "action": {"type": "string", "enum": ["start", "status", "cancel", "plan"], "default": "start", "description": "start a capture (default) | poll it | stop it. Capture runs DETACHED in the VM so it never stalls the gateway; action='start' returns a run_id (and a fast result if it finishes within initial_wait), then poll with action='status'"},
                    "run_id": {"type": "string", "description": "the id from action='start' (required for status/cancel)"},
                    "initial_wait": {"type": "integer", "minimum": 0, "maximum": 120, "default": 20, "description": "seconds to wait in the start call for a fast finish before returning 'capturing'"},
                    "method": {"type": "string", "enum": ["handshake", "pmkid"], "default": "handshake", "description": "handshake observes a WPA2-PSK client connection/reconnect. pmkid makes bounded active requests without a pre-existing client; requires backend controls to disable disassociation/rogue-client responses and a valid exact-target BPF filter. Support depends on AP/security; PMF alone does not determine PMKID availability. A connected adapter, unsupported backend or missing filter stops the job. Agree on the method before starting; never escalate automatically."},
                    "bssid": {"type": "string", "description": "target AP MAC AA:BB:CC:DD:EE:FF (must be in wifi-scope). Optional IF you pass `essid` — then the tool resolves the BSSID by scanning. A user-typed 'Name:MAC' is not proof of the real BSSID"},
                    "essid": {"type": "string", "description": "target network name; must be in wifi-scope. If given without a valid bssid, the tool scans and resolves it to the real BSSID + channel"},
                    "channel": {"type": "integer", "description": "AP channel; omit to auto-detect"},
                    "duration": {"type": "integer", "minimum": 15, "maximum": 600, "default": 90, "description": "capture seconds"},
                    "deauth": {"type": "boolean", "default": False, "description": "handshake method only: send deauth frames to force a connected client to reconnect (disruptive; needs fresh approval)"},
                    "client": {"type": "string", "description": "optional specific client MAC to deauth (default: broadcast)"},
                    "plan_id": {"type": "string"}, "security": {"type": "string", "enum": ['unknown', 'wpa2_psk', 'mixed', 'sae_only', 'enterprise']},
                    "stage_backend": {"type": "string", "enum": ['mac']}},
                    "additionalProperties": False}},
        handler=lambda args, **kw: _registered_job(ctx, wifi_capture, args, **kw))
    ctx.register_tool(
        name="wifi_crack", toolset="aunda",
        schema={"name": "wifi_crack",
                "description": "Authorized WPA2-PSK offline testing only (hash_family='pka', hashcat -m 22000); for MSCHAPv2 challenge/response captured by wifi_radius use hash_family='mschapv2' (hashcat -m 5500, wordlist/rules/combinator only). First ask what the user remembers: total length, character types, literal prefix/suffix and relevant words; accept unknown answers. Call advise with those hints and the verified capture, show the returned plan_id/start_args, real benchmark/ETA and budget, then wait for the next user confirmation before start. Default backend mac; default total budget 1800 seconds. No benchmark means do not launch. No automatic deauth, backend switches, runtime installation, time extensions or unbounded brute force. status/cancel need run_id and backend, not capture. Only selected candidates are tested; not found is not proof of security.",
                "parameters": {"type": "object", "properties": {
                    "action": {"type": "string", "enum": ["start", "status", "cancel", "methods", "advise"], "default": "start", "description": "start a job | poll it | stop it | 'methods' = benchmark the backend and list each method with its predicted ETA | 'advise' = turn clarifying answers (`hints`) into a narrowed attack (mask/wordlist) + its ETA. BEST PRACTICE: ask the user what they know, call 'advise', confirm, then 'start' with what it returns"},
                    "hash_family": {"type": "string", "enum": ["pka", "mschapv2"], "default": "pka", "description": "'pka' = WPA/WPA2-PSK handshake/PMKID evidence (.22000, hashcat -m 22000, all phases incl. masks); 'mschapv2' = MSCHAPv2 challenge/response hash lines from wifi_radius action='hashes' (.5500 file, hashcat -m 5500; wordlist/rules/essid_seed/combinator only — mask/digit phases are rejected)"},
                    "hints": {"type": "object", "description": "for action='advise' — what the user knows: {length | length_min,length_max; charset: subset of ['digit','lower','upper','symbol']; prefix; suffix; words: [context words]; is_phone_th; brand}. More hints => smaller keyspace/ETA", "properties": {
                        "length": {"type": "integer"}, "length_min": {"type": "integer"}, "length_max": {"type": "integer"},
                        "charset": {"type": "array", "items": {"type": "string", "enum": ["digit", "lower", "upper", "symbol"]}},
                        "prefix": {"type": "string"}, "suffix": {"type": "string"},
                        "words": {"type": "array", "items": {"type": "string"}},
                        "is_phone_th": {"type": "boolean"}, "brand": {"type": "string"}}},
                    "backend": {"type": "string", "enum": ["vm", "mac"], "default": "mac", "description": "where to crack: 'vm' = Kali VM CPU if verified available; 'mac' = the Mac host GPU (default) via hashcat's Metal backend (far faster). Capture still happens in the VM; backend='mac' copies the capture out of the VM and cracks it locally. Ask the user which they want"},
                    "run_id": {"type": "string", "description": "the id from action='start' (required for status/cancel)"},
                    "capture": {"type": "string", "description": "hash_family='pka': path to the .cap or .22000 (from wifi_capture); hash_family='mschapv2': path to the .5500 hash-line file (from wifi_radius action='hashes'). A VM path for backend='vm' (and for 'mac', copied out of the VM unless capture_is_local). Required for start"},
                    "capture_is_local": {"type": "boolean", "default": False, "description": "backend='mac' only: the capture path is already on the Mac, so do not copy it from the VM"},
                    "bssid": {"type": "string", "description": "Exact target for confirmed hint memory"},
                    "clear_hints": {"type": "array", "items": {"type": "string"}},
                    "benchmark_key": {"type": "string", "description": "Exact measured backend identity from advice"},
                    "capture_sha256": {"type": "string", "description": "Evidence fingerprint returned by advise. Preserve exactly in start_args; changed evidence requires fresh advice and confirmation."},
                    "attack": {"type": "string", "enum": ["auto", "wordlist", "rules", "mask", "combinator"], "default": "auto", "description": "auto staged plan | single mode"},
                    "essid": {"type": "string", "description": "the target network name — seeds the auto 'essid_seed' phase (base words from the name, mutated by rules). Optional; that phase is skipped if omitted"},
                    "wordlist": {"type": "string", "description": "VM path to the wordlist (default ~/wordlists/rockyou.txt); for wordlist/rules/combinator/auto"},
                    "rule": {"type": "string", "description": "VM path to a hashcat rule file (default /usr/share/hashcat/rules/best64.rule); for attack='rules' and the auto 'rules'/'essid_seed' phases"},
                    "mask": {"type": "string", "description": "hashcat mask for attack='mask', e.g. '?d?d?d?d?d?d?d?d', 'Jpn?l?l?l?d?d', or '?1?1?1?1?1?1?1?1' with mask_charset"},
                    "mask_charset": {"type": "string", "description": "custom charset #1 for attack='mask' (used as ?1 in the mask), e.g. '?l?d' for lowercase+digits"},
                    "words": {"type": "array", "items": {"type": "string"}, "description": "extra seed words (owner/company/address/years) added to the essid_seed phase; also accepts a comma/newline string"},
                    "digit_len": {"type": "integer", "minimum": 8, "maximum": 16, "description": "force the auto 'digits' phase to just this length (floored at 8 — WPA2 minimum). Omit to try 8, 9 and 10"},
                    "phase_order": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}], "description": "override the auto phase order; tokens: wordlist, rules, essid_seed, digits, phone_th, vendor, lower, loweralnum, mixed9, combinator (e.g. 'wordlist,rules,essid_seed,digits,phone_th,mixed9')"},
                    "max_runtime": {"type": "integer", "minimum": 0, "default": 1800, "description": "max TOTAL seconds; default 1800 (30 minutes); explicit 0 = unlimited and needs user confirmation. Cancel anytime with action='cancel'"},
                    "phase_runtime": {"type": "integer", "minimum": 0, "default": 600, "description": "per-phase cap in seconds (0 = none); keeps a staged/unlimited run progressing"},
                    "initial_wait": {"type": "integer", "minimum": 0, "maximum": 120, "default": 15, "description": "seconds to wait in the start call to catch an instant hit before returning 'running'"}},
                    "required": [],
                    "additionalProperties": False}},
        handler=lambda args, **kw: _registered_job(ctx, wifi_crack, args, **kw))
    ctx.register_tool(
        name="wifi_locate", toolset="aunda",
        schema={"name": "wifi_locate",
                "description": "Geolocate an AUTHORIZED access point by its BSSID using the WiGLE wardriving database. The BSSID MUST already be in wifi-scope (same gate as wifi_capture) — this cannot locate an arbitrary MAC, which keeps it a recon aid for your own/authorized targets, not a people-tracking tool. Honours the external-data mode (refuses in 'off'/offline). Needs WiGLE API credentials (WIGLE_API_NAME + WIGLE_API_TOKEN, or WIGLE_API_KEY='name:token', in env/config; free at wigle.net). Returns latitude/longitude, the ESSID WiGLE last saw, and an OpenStreetMap link — or a clear reason it could not (out of scope, offline mode, no creds, or BSSID not in the database). Audited like every other wifi action.",
                "parameters": {"type": "object", "properties": {
                    "bssid": {"type": "string", "description": "target AP MAC AA:BB:CC:DD:EE:FF; must be in wifi-scope"}},
                    "required": ["bssid"],
                    "additionalProperties": False}},
        handler=lambda args, **kw: wifi_locate(ctx, args, **kw))
