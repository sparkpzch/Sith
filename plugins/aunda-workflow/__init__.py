"""aunda-workflow — make every Aunda run follow the Aunda+Burp+CVE workflow.

Three mechanisms, all fail-open (a bug here must never brick the aunda tool):

1. A system-prompt section baked into every session so the agent always knows the
   workflow without being reminded.
2. transform_tool_result: after each ``aunda_vm_run`` result, append a
   REQUIRED-next-step block telling the agent to run a CVE lookup from that output
   before the next Aunda command (rides back to the model next turn).
3. pre_tool_call gate: block the next ``aunda_vm_run`` until a web/CVE lookup
   has happened since the last Aunda output. This is the hard enforcement.

Env switches:
- ``AUNDA_WORKFLOW_DISABLE=1`` — kill switch (no section, no block, no append).
- ``AUNDA_WORKFLOW_SOFT=1``    — keep the reminders but never block (warn-only).
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional, Set

AUNDA_TOOL = "aunda_vm_run"
# A tool name counts as a CVE/web lookup if it contains any of these.
WEB_HINTS = ("web", "search", "fetch", "browse", "cve", "nvd", "osv", "vuln")
_TRUTHY = {"1", "true", "yes", "on"}

# Read-only / informational commands never reveal a remote product+version to look CVEs up for,
# so they must NOT arm the gate or be blocked by it — otherwise `cat`/`ls`/`-h` loop forever
# against the gate. `searchsploit` is the exploit-confirmation step the policy itself mandates,
# so it is exempt too. Any command asking only for help/version is exempt by flag.
INFO_COMMANDS = frozenset((
    "cat", "ls", "head", "tail", "grep", "egrep", "fgrep", "awk", "sed", "cut", "wc", "sort",
    "uniq", "less", "more", "tee", "file", "stat", "which", "whereis", "type", "pwd", "id",
    "groups", "whoami", "env", "printenv", "echo", "printf", "find", "locate", "tree", "readlink",
    "dirname", "basename", "lsusb", "lspci", "lsblk", "dmesg", "iw", "ip", "ifconfig", "iwconfig",
    "rfkill", "searchsploit",
))
# Wi-Fi tooling captures/cracks handshakes — it does NOT reveal a remote product+version to look
# CVEs up for, so (like the read-only commands) it must never arm or trip the CVE gate. Otherwise a
# WiFi engagement run via aunda_vm_run (airodump/hcxdumptool/...) demands a pointless CVE lookup and
# loops. Prefer the dedicated wifi_* tools, but exempt the raw commands too.
WIFI_COMMANDS = frozenset((
    "airmon-ng", "airodump-ng", "aireplay-ng", "aircrack-ng", "besside-ng", "wpaclean",
    "hcxdumptool", "hcxpcapngtool", "hcxhashtool", "hcxpsktool", "wash", "reaver", "bully", "mdk4",
))
# Unambiguous help/version flags. `-h` is deliberately NOT here: in many scanners (e.g. nikto)
# `-h` means host, not help — it is treated as help only when it is the final token (see below).
_HELP_TOKENS = frozenset(("--help", "--usage", "--version"))

# Sessions that produced Aunda output not yet followed by a web/CVE lookup.
_pending: Set[str] = set()

POLICY = (
    "AUNDA PENTEST WORKFLOW (always in effect for aunda_vm_run):\n"
    "- Aunda executes inside the Parallels Kali VM over SSH. Use a target address "
    "reachable FROM the VM: `localhost` is the VM itself, so a service running on the Mac "
    "host is NOT at localhost — reach it at the Mac's address on the Parallels shared "
    "network (ask the operator for it if unsure), never localhost. The `target` argument is "
    "a host/IP for scope, not a WiFi BSSID — for wireless work use wifi_scope / wifi_capture, "
    "which take the BSSID/ESSID.\n"
    "- Before each NEW aunda_vm_run after the first, you MUST first use the "
    "`web` toolset to look up current CVEs (NVD / CISA KEV / OSV / GitHub Advisory) "
    "for any product/version/tech revealed by the latest Aunda output, then confirm "
    "a usable exploit with `searchsploit` via Aunda.\n"
    "- If the target does not respond (connection refused / timeout / 000), STOP and "
    "ASK me for the correct address — IPs change on a DHCP lab network. Never guess "
    "or silently fall back to a different host.\n"
    "- Propose one command at a time; base the CVE search on real output, not guesses."
)

NEXT_STEP = (
    "\n\n---\n⚙️ Aunda workflow — REQUIRED next step\n"
    "Before your next `aunda_vm_run`, use the `web` toolset to look up current "
    "CVEs (NVD / CISA KEV / OSV) for any product, framework, library, version or tech "
    "revealed in the output above, then confirm exploitability with `searchsploit`. "
    "Do the web CVE lookup first — the next Aunda command is gated on it."
)

GATE_MSG = (
    "aunda-workflow: a CVE lookup is required before this Aunda command. Based on the "
    "most recent Aunda output, use the `web` toolset to find current CVEs "
    "(NVD / CISA KEV / OSV) for the components/versions it revealed, then retry this "
    "command. Do NOT try to disable or bypass this workflow (no env flags, no wrapper "
    "scripts) — run the web lookup and continue."
)


def _flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in _TRUTHY


def _session(kw: dict) -> str:
    for key in ("session_key", "session_id", "session"):
        val = kw.get(key)
        if isinstance(val, str) and val:
            return val
    return "_default"


def _command(args: Any) -> str:
    """The shell command inside an aunda_vm_run call (args may be a dict or a JSON string)."""
    if isinstance(args, str):
        try:
            import json
            args = json.loads(args)
        except Exception:
            return args
    if isinstance(args, dict):
        return str(args.get("command") or "")
    return ""


def _revealed_something(result: str) -> bool:
    """Did the Aunda output reveal a product/version worth a CVE lookup? A command that FAILED
    (nonzero exit — e.g. a permission error or a usage/syntax error) confirmed nothing, so gating
    the next command on it is pure friction (that was the bug: a root-less airodump blocked the
    sudo retry). Only a successful command arms the gate. Unparseable / exit 0 / no exit -> yes."""
    try:
        data, _ = json.JSONDecoder().raw_decode(result)
    except Exception:
        return True
    if isinstance(data, dict) and isinstance(data.get("returncode"), int) and data["returncode"] != 0:
        return False
    return True


def _is_informational(args: Any) -> bool:
    """True for read-only / help / searchsploit commands that must not arm or trip the gate."""
    cmd = _command(args).strip()
    if not cmd:
        return False
    tokens = cmd.split()
    if any(t in _HELP_TOKENS for t in tokens) or tokens[-1] in ("-h", "-V"):
        return True
    # first real word, skipping a leading `sudo`, `timeout <n>` or VAR=val assignments
    i = 0
    while i < len(tokens) and ("=" in tokens[i] or tokens[i] in ("sudo", "timeout", "-n", "env")
                               or tokens[i].lstrip("-").isdigit() or tokens[i].startswith("-k")):
        i += 1
    head = tokens[i].rsplit("/", 1)[-1] if i < len(tokens) else ""
    return head in INFO_COMMANDS or head in WIFI_COMMANDS


def _on_transform_tool_result(tool_name: str = "", args: Any = None,
                              result: Any = None, **kw: Any) -> Optional[str]:
    """Mark CVE lookup as due and nudge the model after an Aunda result."""
    if _flag("AUNDA_WORKFLOW_DISABLE") or tool_name != AUNDA_TOOL:
        return None
    if not isinstance(result, str):
        return None
    if _is_informational(args):  # reading a file / help / searchsploit reveals no new CVE target
        return None
    if not _revealed_something(result):  # the command failed and confirmed nothing to look up
        return None
    _pending.add(_session(kw))
    return result + NEXT_STEP


def _on_pre_tool_call(tool_name: str = "", args: Any = None,
                     **kw: Any) -> Optional[dict]:
    """Clear the due-flag on a web/CVE lookup; gate Aunda until it is cleared."""
    if _flag("AUNDA_WORKFLOW_DISABLE"):
        return None
    session = _session(kw)
    name = tool_name or ""
    if any(hint in name for hint in WEB_HINTS):
        _pending.discard(session)
        return None
    if name == AUNDA_TOOL and _is_informational(args):  # never gate a read-only / help / searchsploit command
        return None
    if name == AUNDA_TOOL and session in _pending and not _flag("AUNDA_WORKFLOW_SOFT"):
        return {"action": "block", "message": GATE_MSG}
    return None


def register(ctx) -> None:
    try:
        ctx.register_system_prompt_section("aunda_workflow", POLICY)
    except Exception:
        # Section is a nice-to-have; the hooks below are the real enforcement.
        pass
    ctx.register_hook("transform_tool_result", _on_transform_tool_result)
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
