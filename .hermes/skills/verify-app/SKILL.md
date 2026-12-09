---
name: verify-app
description: Verify Wi-Fi workflow optimization and Antigravity discovery and dispatch stops offline.
---

# Wi-Fi workflow verification

Offline testing is authorized for this task. No services, ports, credentials, model calls,
real radio, VM/SSH connections, captures, cracking, actual benchmarks, GUI or installs are
needed. Verification uses registered tools, guard pre/post/transform hooks and the actual
installed Hermes native clarification normalization/callback/result handling. Only machine,
transport, clock and process boundaries are doubled. Consent is never assigned into guard
state. Native lifecycle observers are suppressed to prevent writes outside temporary state.

## Launch and doctor

This is a library/CLI surface, not an app server. Instance identity is the Git revision,
working tree and fresh temporary fixture directories. Run from the Sith repository root:

```sh
export PYTHONDONTWRITEBYTECODE=1
test -x /opt/homebrew/bin/python3.14
test -f "$HOME/.hermes/hermes-agent/tools/clarify_tool.py"
git rev-parse HEAD
git status --short
```

The existing bootstrap supports the host Python 3.9 and selects an installed Python >=3.10
for its child commands. `--python` overrides `SITH_VERIFY_PYTHON`; an invalid explicit choice
fails without installation or PATH/config changes. The native Hermes source path is resolved
before product HOME isolation; product scope, hints, caches, job records, captures and audits
live only under context-managed temporary directories. Missing native dependencies are gaps,
not permission to substitute a fake clarification result.

## Drive and assert

Run these exact exiting commands; preserve stdout/stderr and each exit code:

```sh
python3 -c "import ast; [ast.parse(open(f).read(), f) for f in ['plugins/aunda-parallels/__init__.py','plugins/aunda-parallels/wifi_scan.py']]"
/opt/homebrew/bin/python3.14 -B -m unittest evals.test_wifi_workflow.RegisteredWorkflowTests.test_registered_six_phase_optimization -v
PYTHONDONTWRITEBYTECODE=1 python3 scripts/verify_local.py wifi-offline
/opt/homebrew/bin/python3.14 -B scripts/verify_wifi_audit.py --offline --workflow-optimization
```

The exact unittest entry point executes one substantive integrated journey; missing tests
must fail rather than passing zero-test discovery. `wifi-offline` runs every `test_wifi*.py`
and the extended runtime verifier. All child commands must exit zero. The old invocation
`/opt/homebrew/bin/python3.14 -B scripts/verify_wifi_audit.py --offline` remains compatible.

Expected runtime JSON: top-level `status: pass`, Mac and VM discovery cases with three
synthetic deduplicated APs each, and `optimization.status: pass` with exactly six phases:

| Phase | Required observed assertions |
| --- | --- |
| `scan_scope` | Every BSSID directly selectable, duplicate SSIDs and hidden AP retained; no scope from selection alone; cross-session, forged, expired, wrong-call and canceled authorization rejected; exact BSSID privately persisted. New scan failure invalidates old scan prefill. |
| `capture` | Unknown/mixed/SAE/Enterprise cannot yield an executable WPA2 plan; WPA2 recommendation preserves unknown capabilities; unconfirmed/canceled/changed/replayed starts rejected; exact confirmed plan launches through registry and parses transport evidence. |
| `benchmark` | Synthetic per-device plus aggregate output yields 3000 fixture H/s, never double-counted. Real parser/cache execute; restart reuse, Mac/VM separation, device/version/options changes, expiry/future timestamps and failures are checked. Registered methods exercise the 32-record bound. No failed measurement issues a ready plan; changed identity blocks confirmed start. |
| `hints` | Proposed facts are unsaved until native confirmation; schema/provenance and private atomic files checked; restart and per-BSSID isolation; corrections/clearing/diff; malformed records, guessed fields and full-password fields rejected. Advice validates target against capture bytes. |
| `progress` | Registry inventory survives module reload; status leaves the complete fixture filesystem unchanged and signals nothing; other-session jobs hidden; unreachable state unknown; cancellation requires exact native confirmation and ownership; pending versus observed exit distinguished; capture restoration failure remains visible. |
| `evidence` | Shared completion/advice/start/restart staging copies once; real format/SHA validation runs on synthetic bytes; source mutation, corruption and source/destination symlinks rejected; verified copy is mode 0400; failed transfer temporaries removed; originals retained. |

The runtime helper also executes the generated cancellation shell with fake ps/signal
functions. Stale process birth, wrong or merely substring-matching driver, PID 0 and malformed
PID must issue no signals. Only the exact owned process can reach the fake signal function.
No process enumeration permission or real process signaling is needed by this test.

Existing `ShellDiscovery` and PMKID runner cases execute generated shell with isolated fake
hardware binaries which refuse unexpected operations. They assert capability disclosures,
restoration before fallback, bounded deadlines, failure/cancellation, PHY exclusion and cleanup.
These are software tests, not evidence that physical adapters restore correctly.

The original staging comparison remains: nine rounds of the same two synthetic requests,
frozen baseline source/digest in `evals/fixtures/wifi_scan/staging_baseline.py`, two baseline
copies versus one reusable copy. Timing is actual local filesystem timing only; added
validation may cost more CPU. Do not claim radio, SSH, VM or GPU acceleration from it.

## Native typecheck without hardware

The exact harness command remains:

```sh
swiftc -typecheck plugins/aunda-parallels/wifi_scan_mac.swift
```

This environment denies writes to the compiler's default cache under `~/.cache/clang`;
the exact command is blocked here. A separate permitted check uses temporary compiler data:

```sh
swiftc -typecheck -module-cache-path /private/tmp/sith-wifi-optimization-module-cache plugins/aunda-parallels/wifi_scan_mac.swift
```

Do not change the harness command or sandbox policy to hide the restriction. Do not run the
native helper; compilation proves SDK compatibility, not Location Services or radio readiness.

## Full regression and limits

```sh
PYTHONDONTWRITEBYTECODE=1 python3 scripts/verify_local.py full-self-test
```

This runs every `evals/test_*.py`, without skipping tests or weakening assertions. On this
restricted host, localhost bind and nested `sandbox-exec` are denied. The observed full run
has 314 tests, 29 failures and 3 errors, confined to `test_harness`; its verdict is FAILED,
not passed. Direct permission diagnostics and downstream harness assertion failures are
preserved in the evidence. Rerun in an execution context allowing those existing operations;
do not infer full-suite success from Wi-Fi acceptance.

## Evidence and cleanup

Offline verification on 2026-11-11 at revision
`95f07fb8d869afc0b2eb4bcadd8fd4ffb4f6d4b7` plus the dirty working tree:

- Exact registered acceptance: PASS, one integrated test.
- Wi-Fi regressions: PASS, 153 tests plus extended runtime acceptance.
- Runtime: PASS, all six phase assertions and failure/cancellation paths.
- Syntax: PASS. Temporary-cache Swift typecheck: PASS; exact default-cache command: BLOCKED.
- Full regressions: FAILED as described above; environment-restricted coverage remains UNVERIFIED.

Task logs are in `tmp/wifi-optimization-acceptance.log`, `tmp/wifi-optimization-runtime.log`,
`tmp/wifi-optimization-offline-verified.log` and `tmp/wifi-optimization-full-suite-final.log`.
Record commands/exit codes, revision, working-tree state and source digests alongside logs;
rerun after later implementation changes. Logs contain synthetic identities only. Never dump
credentials, real captures, full passwords or environment variables into evidence.

The guide's offline journey has been run end to end; the full guide is not a full-suite PASS.
Real radio/VM/SSH/GPU performance, physical cleanup, native GUI rendering and permissions
remain UNVERIFIED. Fixture directories clean up through context managers; no persistent
services start. Keep verification evidence. Never delete user evidence, reset unrelated
work, kill unrelated processes or automatically clean original captures.

## Antigravity discovery and dispatch stop

Use the repository root and an installed Python. This is a finite CLI journey. The verifier
creates a temporary project, HOME, PStack state and exclusive executable search path. Its
synthetic `agy` responds only to `models` on closed stdin. A synthetic `claude` records any
unexpected fallback attempt. Neither executable has network or authentication behavior.
The only readiness requirement is that Python can spawn the fixture executables from a
writable temporary directory.

```sh
git rev-parse HEAD
git --no-optional-locks status --short
python3 -B -m unittest evals.test_antigravity evals.test_engines_gateway
python3 -B scripts/verify_antigravity.py --offline
```

The same verifier drives the provider-free doctor through the actual CLI. For a standalone
doctor report, run the following command and expect exit `9`, `verdict` `BLOCKED`, and
`reason` `PROVIDER_BOUNDARY_UNVERIFIED`.

```sh
python3 -B scripts/code_run.py --antigravity-probe doctor --model antigravity:gemini-3.8-flash-low
```

The verifier supplies an isolated configuration path that would fail if read. It checks the
structured missing prerequisites, zero executable calls, and unchanged project and history.
Malformed model specs, reserved `plan` and `edit` cases, and combinations with discovery,
resume, or check flags must exit `2` without launching anything.

The test suite and verifier must exit zero. The verifier records each `code_run.py` command,
exit code, and output. `--engines` lists the supplied fixture IDs with `pricing unknown` and
`execution unsupported`, or displays `ENGINE_MISSING`, `NOT_LOGGED_IN`, or `DISCOVERY_UNKNOWN`.
Explicit selection stops with the corresponding verdict, `MODEL_UNKNOWN`, or
`ENGINE_UNSUPPORTED`. Sign-in required exits `6`; the other selection stops exit `9`. The
verifier compares the exact selected name, subprocess argv, and fixture state. It asserts that
plan/edit/resume attempts never run the supplied `--check` or `--runtime-check` canaries,
launch a fallback, create a session, or change existing history. The temporary directory is
removed after the run. Retain the verifier output, revision, and working-tree status as evidence.

Run these same commands under the existing locked check sandbox when available. If the sandbox
refuses to start, retain the refusal and report sandboxed verification as blocked. Offline
evidence covers the production dispatch stop and catalog handling against synthetic output.
Signed-in discovery, permission enforcement, terminal events, and native resume require
separately authorized live validation. See [PStack's Antigravity support gates](../../../docs/pstack-hermes.md#google-antigravity-cli).
