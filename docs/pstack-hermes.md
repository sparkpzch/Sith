# PStack for Hermes

Sith routes software to the `pstack` skill and existing `code_run.py`, while research and
report artifacts stay in Sith Flow and live security commands stay in Aunda. This is a
local adaptation, not the complete Cursor plugin. See [upstream attribution](references/pstack.md)
and its [MIT license](references/pstack-LICENSE.txt).

## Workflow

1. Sith selects `bug-fix`, `feature`, `refactor` (behavior-preserving structural change), or
   `performance` from the request.
   Read only the selected reference and verification contract. An explicit model selection
   is retained. Existing model selection/approval behavior remains authoritative.
2. `code_run.py --playbook NAME` appends the procedure to every supported coding engine.
   A `--plan` run gets read-only planning instructions. Listing `--playbooks` is local and
   does not initialize an engine or start inference. No model-name routing heuristics.
3. The engine uses existing verification infrastructure or creates a focused helper/guide
   in the target project through the harness. The guide describes Launch, Doctor, Drive,
   Evidence and Cleanup, with actual commands/selectors and retained proof.
4. `--runtime-check COMMAND` is merged into the same locked checks as `--check`. It is
   executed by the harness after the engine finishes, with existing sandbox/time limits.
   It must assert the real behavior; a compilation check or screenshot alone is inadequate.
5. JSON includes `workflow` and `runtime_verification`. With a playbook selected, passing
   ordinary tests but no runtime check yields UNVERIFIED. A failing runtime check enters
   the same FAIL/no-progress/round-limit path as any other check. The existing verdict can
   still be FAIL, REVIEW_CHANGES or an engine error even when runtime proof passes.

## Google Antigravity CLI

`code_run.py --engines` uses the official `agy models` command with stdin closed and a
five-second deadline. It shows the catalog returned by the CLI with unknown pricing and an
unsupported execution status, or reports that `agy` is missing, needs sign-in, or could not
return a recognized catalog. To enable model discovery, a signed-out user can launch `agy`
in their own Terminal and sign in. The harness uses the native CLI for account access.

`--model 'antigravity:<model>'` preserves the selected name. A name present as a slug or
display name in the catalog returns `ENGINE_UNSUPPORTED`. A name absent from a recognized
catalog returns `MODEL_UNKNOWN`. An Antigravity selection stops before the engine, reviewer,
checks, and run state. The same stop applies to `--plan`, `--resume`, and dry runs. Antigravity
is excluded from automatic fallback in both directions. Discovery supplies no native
conversation ID and creates no PStack history.

Use the local doctor to see what blocks a future live probe.

```sh
python3 -B scripts/code_run.py --antigravity-probe doctor --model antigravity:gemini-3.8-flash-low
```

The doctor returns `BLOCKED` with exit `9` and reason `PROVIDER_BOUNDARY_UNVERIFIED`.
The model is a label for the report. The doctor starts no subprocess, reads no provider
config or credentials, and writes no session state. It accepts only an explicit model.
Other modes and combinations with ordinary run or inspection options are rejected.

Qualify the exact `agy` build and account type in a supported, isolated host or guest before
requesting approval for a future provider send. Use deterministic local tests of the same
boundary that would launch the provider process.

| Doctor prerequisite | Evidence required before live approval |
| --- | --- |
| `whole_process_isolation` | Exercise the real launcher and an owned child process. Verify that descendants inherit confinement, cannot reach host services, and are terminated on deadline. A successful `sandbox-exec /usr/bin/true` is a launcher smoke test. |
| `protected_native_auth` | Demonstrate supported native sign-in within the isolated account or guest. Verify unrelated host credentials, configuration, and keyrings are inaccessible. Keep auth material out of fixtures and evidence. |
| `synthetic_filesystem_scope` | Use disposable canaries to demonstrate read-only plan scope and in-tree writes in edit scope. Verify sibling paths, symlink targets outside the tree, the repository, and the real home remain inaccessible. |
| `provider_only_egress` | Verify that an independently enforced egress policy denies unrelated outbound destinations and local services and admits only the required native auth and provider endpoints. Keep the locked check runner localhost-only. |

Enabling live execution requires evidence for the supported CLI build, host, and account type.
Confirm effective sandbox and settings precedence, read-only planning, workspace-only edits,
and denial of actions that require approval. Google documents that `--sandbox` may have no
effect without host support and that headless approval denials can still exit zero. Confirm the
actual terminal, denial, and resume events before accepting a run. A failed, denied, or missing
terminal result must stop the run even if partial edits pass checks. Any future native
conversation ID must be separate from PStack's local history key and scoped to the same engine,
model, and project. [Google terminal sandbox](https://antigravity.google/docs/sandbox/) ·
[Google permissions](https://antigravity.google/docs/permissions?tab=cli) ·
[Google headless CLI](https://antigravity.google/docs/cli/headless/)

The offline verifier runs the real PStack CLI with synthetic `agy` responses and an isolated
PATH and HOME. It verifies discovery, the dispatch stop, and the doctor's zero-launch behavior.
See the [verification guide](../.hermes/skills/verify-app/SKILL.md#antigravity-discovery-and-dispatch-stop).

## Ownership and persistence

The harness alone owns retries, locked checks, snapshots, sessions, regression and verdicts.
PStack never invokes an engine directly or starts a second retry loop. Selected playbooks
survive failed/planning follow-ups; after PASS a new task must select a playbook again.
Runtime commands remain locked with the session's acceptance checks, including engine
switches. After PASS they still protect existing behavior, but a new task must designate
its own runtime checks; prior proof does not establish the new goal. `--new` is not an
automatic escape from a stopped task.

The reviewer is asked for `/interrogate`-style evidence on each finding (`evidence_kind`:
`reproduced` or `static`, plus `command`, `observed` and `expected` output), separating
reproduced failures (`reproduced_blocking`) from unrun static concerns (`static_blocking`).
Returned commands are not automatically executed. Static major concerns still trigger
the normal review path unless noted; review text alone is never independent runtime evidence.

## Limits

Playbook adherence is agent guidance, not a machine-enforced proof of every step. Runtime
checks are operator-designated trusted commands: their semantics/coverage need review.
The harness does not infer that a command name like verify_app actually drives a UI, nor
that its assertions are sufficient. It reports actual check results and touched fixtures.
Evidence is per-run, not a promise about later edits. Missing browser binaries, unsupported
GUI access or manual-only journeys remain explicit gaps; do not relax the sandbox.

This initial adaptation does not add automatic swarms, multi-model design tournaments,
PR/CI watchers, shipping, scheduling or an automatic upstream plugin sync/installer. It
does not authorize network writes, new providers, publishing or security tests. Broader
upstream skills can be adapted later without changing the separation between Flow and
software workflows.

## Upstream patch tracking

Use `scripts/pstack_sync.py` to inspect upstream `cursor/plugins/pstack` patches safely:

- `scripts/pstack_sync.py --status` — offline check of the currently pinned SHA and version in
  [docs/references/pstack.md](references/pstack.md).
- `scripts/pstack_sync.py --check` (or `--check --json`) — read-only fetch of upstream commits
  since the pinned SHA, classifying each commit as `relevant` (adapted playbooks/verification/
  interrogate surface), `out_of_scope` (upstream model defaults/seats, Cursor-only hooks, or
  unadapted skills) or `version_or_meta`. Never installs packages, overwrites `skills/pstack/`,
  or executes upstream prompts/scripts.
- `scripts/pstack_sync.py --pin <SHA> --version <VER> --dry-run` — previews metadata updates to
  [docs/references/pstack.md](references/pstack.md) and `README.md` after human review; omit
  `--dry-run` only once you have reviewed the upstream diff.

## Activation and validation

`setup-sith.sh --keep-model` already registers the repository skills directory and links
each skill into Hermes. The Sith persona routes implementation to `pstack`; new sessions
load the skill. Existing sessions may need to reload their skills/persona. The flow-coder
profile is updated by the existing `setup-profiles.sh`; its PStack behavior is also appended
by code_run for all engines, independent of profile installation.

`python3 -m unittest discover -s evals -p 'test_harness.py'` exercises the adapter with fake
coding engines and real check subprocesses: runtime gaps, pass/fail, persistence, no-progress
stop, read-only planning and invalid commands. This is mechanism testing, not a live model
or full browser UX trial. The full eval suite also covers Sith Flow compatibility.
