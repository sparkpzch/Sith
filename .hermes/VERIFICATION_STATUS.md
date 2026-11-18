# Verification status — 2026-11-10

2026-11-11 addition: saved-run `wifi_assess`, capture crash/return-code classification,
persisted final diagnostics, and regression sources added. UNVERIFIED; no tests, handlers,
syntax checks, compilation, VM or radio operations executed for this addition. Latest saved
capture 1ec11a7fad5a contains an Aborted backend and no usable hash; preceding PMKID capture
4fc379d4bac0 was canceled. Neither proves AP PMKID suppression. Original artifacts unchanged.

**UNVERIFIED / testing pending user confirmation.** This implementation-only round follows
STOP_ROUNDS under fresh explicit authorization. It does not reset or replace run history.

The previous independent 311-test pass, smoke/baseline measurements and compiled Swift
artifact in `tmp/wifi-audit-evidence/` are historical evidence for the previous source only.
Those files are preserved. They establish no correctness claim after this patch.

This patch restores selected-PHY dual-band monitor discovery and bounded power-save handling,
freezes the historical staging baseline at revision 95f07fb8d869afc0b2eb4bcadd8fd4ffb4f6d4b7,
and adds an installed-Python >=3.10 verification launcher plus regression source and instructions.
Only source/diff inspection was performed; no tests, syntax/type checks, compilation,
benchmarks, generated shell execution, handlers, scans, VM or other live tools were run.

After confirmation, use `.hermes/skills/verify-app/SKILL.md`. Offline Wi-Fi acceptance and
full self-tests have distinct commands and scopes. Full self-tests require an environment
that permits the existing macOS sandbox/listener checks; restrictions must not be bypassed.
Mac helper operational configuration, Location Services, real Mac/VM adapter behavior,
physical state restoration, captures and cracking remain pending confirmation and scope.
