"""aunda-workflow — make every Aunda run follow the Aunda+Burp+CVE workflow.

Three mechanisms, all fail-open (a bug here must never brick the aunda tool):

1. A system-prompt section baked into every session so the agent always knows the
   workflow without being reminded.
2. transform_tool_result: after each ``aunda_run_command`` result, append a
   REQUIRED-next-step block telling the agent to run a CVE lookup from that output
   before the next Aunda command (rides back to the model next turn).
3. pre_tool_call gate: block the next ``aunda_run_command`` until a web/CVE lookup
   has happened since the last Aunda output. This is the hard enforcement.

Env switches:
- ``AUNDA_WORKFLOW_DISABLE=1`` — kill switch (no section, no block, no append).
- ``AUNDA_WORKFLOW_SOFT=1``    — keep the reminders but never block (warn-only).
"""
from __future__ import annotations

import os
from typing import Any, Optional, Set

AUNDA_TOOL = "aunda_run_command"
# A tool name counts as a CVE/web lookup if it contains any of these.
WEB_HINTS = ("web", "search", "fetch", "browse", "cve", "nvd", "osv", "vuln")
_TRUTHY = {"1", "true", "yes", "on"}

# Sessions that produced Aunda output not yet followed by a web/CVE lookup.
_pending: Set[str] = set()

POLICY = (
    "AUNDA PENTEST WORKFLOW (always in effect for aunda_run_command):\n"
    "- Aunda executes inside the Aunda Docker container (Kali-based). Use a target "
    "address reachable FROM the container: a service on the Mac host is at "
    "host.docker.internal:<port> (e.g. Juice Shop on the Mac at :3000 -> "
    "http://host.docker.internal:3000). NEVER use localhost in an Aunda command unless "
    "the service truly runs inside the container — there, localhost is the container "
    "itself. Burp on the Mac reaches a Mac service at localhost; the container reaches "
    "Burp at host.docker.internal:<port>.\n"
    "- Before each NEW aunda_run_command after the first, you MUST first use the "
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
    "Before your next `aunda_run_command`, use the `web` toolset to look up current "
    "CVEs (NVD / CISA KEV / OSV) for any product, framework, library, version or tech "
    "revealed in the output above, then confirm exploitability with `searchsploit`. "
    "Do the web CVE lookup first — the next Aunda command is gated on it."
)

GATE_MSG = (
    "aunda-workflow: a CVE lookup is required before this Aunda command. Based on the "
    "most recent Aunda output, use the `web` toolset to find current CVEs "
    "(NVD / CISA KEV / OSV) for the components/versions it revealed, then retry this "
    "command. (Set AUNDA_WORKFLOW_SOFT=1 to turn blocking into a reminder.)"
)


def _flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in _TRUTHY


def _session(kw: dict) -> str:
    for key in ("session_key", "session_id", "session"):
        val = kw.get(key)
        if isinstance(val, str) and val:
            return val
    return "_default"


def _on_transform_tool_result(tool_name: str = "", args: Any = None,
                              result: Any = None, **kw: Any) -> Optional[str]:
    """Mark CVE lookup as due and nudge the model after an Aunda result."""
    if _flag("AUNDA_WORKFLOW_DISABLE") or tool_name != AUNDA_TOOL:
        return None
    if not isinstance(result, str):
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
