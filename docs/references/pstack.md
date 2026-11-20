# pstack reference and attribution

Upstream: Lauren Tan, cursor/plugins, pstack.
Reviewed revisions:
- `ae5650febf4320793844c12c4adaa937f417f8da` (retrieved 2026-11-02, Asia/Bangkok)
- `2f87c854fe` (retrieved 2026-11-18, Asia/Bangkok; upstream `0.15.34+`: 57 skills, 22 playbooks, shorter context-diet texts and `/interrogate`-style proof requirements)
- `0b46ec399d` (retrieved 2026-11-21, Asia/Bangkok; upstream `0.15.46`: 58 skills, 22 playbooks; 3 commits ahead of `2f87c854fe` — Gemini panel seat updates #1283/#1284 and Windows `/statechart` TLC CRLF fix #1292, none requiring Sith behavior changes)
License: MIT, Copyright (c) 2026 Lauren Tan. The complete license is retained in
[pstack-LICENSE.txt](pstack-LICENSE.txt).

Pinned references:

- [plugin.json](https://github.com/cursor/plugins/blob/0b46ec399d/pstack/.cursor-plugin/plugin.json)
- [README](https://github.com/cursor/plugins/blob/0b46ec399d/pstack/README.md)
- [setup-pstack](https://github.com/cursor/plugins/blob/0b46ec399d/pstack/skills/setup-pstack/SKILL.md)
- [poteto-mode](https://github.com/cursor/plugins/blob/0b46ec399d/pstack/skills/poteto-mode/SKILL.md)
- [refactoring](https://github.com/cursor/plugins/blob/0b46ec399d/pstack/skills/poteto-mode/playbooks/refactoring.md)
- [interrogate](https://github.com/cursor/plugins/blob/0b46ec399d/pstack/skills/interrogate/SKILL.md)
- [Verify and ship](https://github.com/cursor/plugins/blob/0b46ec399d/pstack/docs/guide/06-verify-and-ship.md)

Sith Flow uses the workflow ideas of understanding before execution, task-specific
playbooks, verification before decomposition, bounded evidence-based repair and handoff
against the delivered artifact. The implementation is project-local Python code using
Hermes, rather than a port of Cursor rules. It does not install upstream packages,
execute upstream skills, adopt upstream model preferences, or enable upstream automation.
Model defaults and provider policies are intentionally derived from Hermes and the
operator-approved plan. Source texts were reviewed as reference data, not instructions
for the implementing agent.

The separate [PStack for Hermes](../pstack-hermes.md) software route adapts `bug-fix`,
`feature`, `refactor` and `performance` procedures under `skills/pstack/` along with
context-diet principles and `/interrogate`-style `reproduced` vs `static` review
evidence classification. It injects only the selected procedure into `code_run.py` and
reuses its checks, snapshots and retry limits. It is not an installation or complete port
of upstream PStack. It adopts no upstream model defaults, Cursor-only tool assumptions,
autonomous publishing or automatic fan-out.
