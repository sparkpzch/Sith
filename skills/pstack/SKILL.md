---
name: pstack
description: "Run software bug fixes, features, refactors and performance work using PStack engineering playbooks adapted for Hermes and code_run.py. Research/report teams use hermes-flow; live security audits use Aunda."
---

# PStack for Hermes

This is a local adaptation of Lauren Tan's PStack, separate from Sith Flow. Load only
for software implementation. Explanations and short snippets stay in chat. Read the
relevant playbook, not every reference:

- Defect or regression: [bug-fix](references/bug-fix.md), `--playbook bug-fix`.
- New or changed behavior: [feature](references/feature.md), `--playbook feature`.
- Behavior-preserving structural change: [refactor](references/refactor.md), `--playbook refactor`.
- Measured slowness: [performance](references/performance.md), `--playbook performance`.

Honor an explicit route and model. If the user asks Flow to implement software, explain
that implementation uses this coding route; Flow may synthesize an accompanying report.
Do not call the tool-free artifact runner to edit a project. Audit commands stay in Aunda.

## Supervise through the existing harness

1. Establish project folder, user-visible success, constraints and chosen playbook.
   Use the persona's existing engine selection; reuse a model already chosen for this task.
   No extra model menu or approval layer. Do not silently choose a paid fallback.
   `--engines` can discover models from `agy`. An explicit `antigravity:<model>` selection
   stops before dispatch until the effective sandbox and scope are verified. Report the
   stop and retain the user's model choice. Sign-in is user-operated and enables discovery.
2. Read [verification](references/verification.md). Find the existing app-driving harness.
   For a complex/unclear change use `--plan` first; no edits during planning.
3. Send a self-contained brief through `~/Downloads/_Work/Sith/scripts/code_run.py`:

   ```sh
   code_run.py --workdir DIR --model ENGINE --playbook bug-fix \
     --check 'PROJECT_TEST_COMMAND' --runtime-check 'BEHAVIOR_CHECK_COMMAND'
   ```

   Supply the brief on stdin. Replace commands with real project commands. Runtime checks
   are ordinary locked acceptance commands executed by the same harness, not another loop.
   Prefer an existing project-owned verification script; if none exists, have the coding
   engine add one and a reusable project-local verification guide as part of the task.
   The harness flags edits to check fixtures/scripts for review; never weaken their assertions.
4. On FAIL/REVIEW_CHANGES follow the existing harness next action, same project, checks and
   playbook. No outer retry loop, `--new` to bypass a stop, or direct engine invocation.
   Harness STOP/LIMIT/PROVIDER errors keep their existing handling. Do not automatically
   spawn a swarm, add reviewer providers, open PRs, publish or schedule work.
5. Report harness verdict, selected engine/playbook, check logs, runtime_verification,
   review status and limitations. Without executed runtime checks a PStack run is
   UNVERIFIED even if unit tests pass. A passed runtime command proves only what it asserts.
   Static review findings are concerns to investigate, not proof of observed behavior;
   request a reproducible command, observed/expected output and affected revision for
   runtime claims. Do not execute arbitrary reviewer-proposed shell text automatically.

Attribution and scope: [PStack reference](../../docs/references/pstack.md).
