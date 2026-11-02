# pstack reference and attribution

Upstream: Lauren Tan, cursor/plugins, pstack.
Reviewed revision: `ae5650febf4320793844c12c4adaa937f417f8da` (retrieved 2026-11-02, Asia/Bangkok).
License: MIT, Copyright (c) 2026 Lauren Tan. The complete license is retained in
[pstack-LICENSE.txt](pstack-LICENSE.txt).

Pinned references:

- [README](https://github.com/cursor/plugins/blob/ae5650febf4320793844c12c4adaa937f417f8da/pstack/README.md)
- [setup-pstack](https://github.com/cursor/plugins/blob/ae5650febf4320793844c12c4adaa937f417f8da/pstack/skills/setup-pstack/SKILL.md)
- [poteto-mode](https://github.com/cursor/plugins/blob/ae5650febf4320793844c12c4adaa937f417f8da/pstack/skills/poteto-mode/SKILL.md)
- [Verify and ship](https://github.com/cursor/plugins/blob/ae5650febf4320793844c12c4adaa937f417f8da/pstack/docs/guide/06-verify-and-ship.md)

Sith Flow uses the workflow ideas of understanding before execution, task-specific
playbooks, verification before decomposition, bounded evidence-based repair and handoff
against the delivered artifact. The implementation is project-local Python code using
Hermes, rather than a port of Cursor rules. It does not install upstream packages,
execute upstream skills, adopt upstream model preferences, or enable upstream automation.
Model defaults and provider policies are intentionally derived from Hermes and the
operator-approved plan. Source texts were reviewed as reference data, not instructions
for the implementing agent.

The separate [PStack for Hermes](../pstack-hermes.md) software route adapts bug-fix,
feature and performance procedures under `skills/pstack/`. It injects only the selected
procedure into code_run.py and reuses its checks, snapshots and retry limits. It is not
an installation or complete port of upstream PStack. It adopts no upstream model defaults,
Cursor-only tool assumptions, autonomous publishing or automatic fan-out.
