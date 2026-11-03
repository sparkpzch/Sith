# Sith Flow

Sith Flow adds a provider-neutral plan and artifact runner to the existing Sith installation.
It uses Hermes' own provider registry, configuration, catalog helpers and credential resolver.
It does not install pstack or copy its model defaults. See the pinned [reference](references/pstack.md).

## What executes

The artifact adapter invokes Hermes AIAgent in separate processes with a new context per unit,
no tools, no memory/persona injection, no background review, no fallback chain and no credential
pool rotation. Goal, constraints, success criteria, unit instructions and dependency outputs
are sent to the model pinned in the approved plan. It saves the returned text to
`artifacts/<unit>/output.md`; worker directories are separate and the run has an exclusive lock.
This is context/filesystem organization, not an OS security boundary. No worker has write tools.

The scheduler follows a validated acyclic dependency graph and runs independent units up to
both total and provider limits. Reviewer contexts receive only explicitly named dependencies.
Use a review instruction containing the rubric. Reports must distinguish model opinions from
independent evidence. Tool-required coding goes through `code_run.py`; live audit stays under
the existing Aunda scope/approval tools. The artifact adapter cannot browse, implement a code
change in another project, run a live pentest or independently verify current web claims.

## Data shapes

- Task: task_id, goal, constraints, observable success, selected playbook.
- Provider: Hermes ID, configured, credential_present, catalog_reachable, inference_verified,
  checked_at, reason. Null means unknown; credentials never leave the private adapter.
- Model: provider, exact model ID, resolved base_url, explicit capability metadata, kind,
  source, pricing (null when unknown), underlying_identity (null when undisclosed).
- ExecutionPlan: task plus units (ID, role, dependencies, selected model), budget,
  verification contract, data scope, permissions and stopping conditions.
- Budget: total/unit seconds, total/provider concurrency, retries, repairs. The artifact
  adapter has one model turn per unit. Token/currency ceilings are rejected because this
  adapter cannot reliably meter them. Unknown usage/cost is null, never zero.
- Approval: full canonical plan SHA-256, time and origin. Any plan edit invalidates it.
- Evidence: plan hash, runner revision, artifact hashes, actual command argv/exit status,
  output log/hash, checked time, unknown usage/cost and unverified human criteria.

`plan.json` and its state/evidence/approval files live in `runs/sith-flow/<task UUID>/`.
State files use atomic replacement and private modes. Do not put secrets in task instructions,
checks or artifacts. The private adapter does not return raw auth exceptions. Known runtime
credentials are redacted from returned model text; known secret environment values are removed
from check logs. These are leak reduction measures, not a general-purpose secret classifier.

## Discovery and model selection

Discovery reads the current Hermes config/auth before using the catalog cache. Its opaque
fingerprint invalidates on config/auth changes. Catalog TTL is 300 seconds; refresh is explicit.
Catalog subprocesses are bounded to 20 seconds, HTTP probes to 5 seconds, without automatic
retry. A catalog HTTP 401/403/429/timeout is distinct from inference permission. Static or
merged Hermes catalogs are marked readiness unknown; no model is inferred verified from them.
OAuth providers and custom/local endpoints use Hermes resolution, without another registry.

Capability metadata is used only when explicitly supplied. Non-chat model kinds are filtered;
unknown kinds remain visible as unknown. Required capabilities with unknown/false support block
a plan. No model ID reasoning suffixes are constructed. Exact repeated IDs are deduplicated
within each provider; cross-provider/gateway identity is not assumed independent or equivalent.
Prices are unknown until a metered, sourced adapter is added. There is no paid inference probe
in discovery or planning. An approved run is the first inference request.

## Operator CLI and native menus

After `scripts/setup-sith.sh --keep-model`, `sith-flow` is available. `hflow flow` is an explicit
alias namespace with identical arguments. `python3 scripts/sith_flow.py` also works directly.

1. `sith-flow discover [--refresh]`
2. `sith-flow plan docs/examples/flow-investigation.json`
3. Read the complete displayed plan, then `sith-flow approve <run-dir> <plan-hash>`.
4. `sith-flow run <run-dir>` uses quota/money from the selected configured provider.
5. `sith-flow show|pause|resume|cancel <run-dir>`.

In Hermes use the `sith_flow` tool and the `hermes-flow` skill. The tool returns exact native
`clarify` questions. The guard consumes real submitted results; model-authored spec fields cannot
approve a run. Cancellation/timeout/skip/undelivered pauses the menu. Recommended never submits
itself. A single-model catalog omits multi-model menu choices. Team/budget adjustments create a
new plan and confirmation. Scoped preferences can skip the mode question but never confirmation.
If the native channel cannot deliver a menu, do not start: use the explicit operator CLI or
Hermes' supported clarify fallback. UI behavior in a live Terminal/chat channel requires its
own manual acceptance pass; a simulated result test does not establish end-to-end UX quality.

The compatibility boundary is deliberate: `hflow --pipeline`, `--follow`, `--status`, `--watch`
and existing board records keep their legacy behavior. They do not gain the new approval gate.
Existing scripts can finish their current runs; migrate new callers to the new spec/approval
interface. Legacy profile names and stage names remain internal identifiers. Rename the UI to
Router/Planner/Worker/Reviewer/Reporter without rewriting or deleting historical runs.

## Auto Reasoning and manual selection

Auto defaults **off**; existing configured effort is preserved. Toggle it in Hermes with
`sith_flow(action="reasoning")`, submit the returned native clarify menu, then regenerate
the plan. The confirmation menu offers “ปรับ Reasoning” as well. Choices include off,
Auto, and manual low/medium/high. The CLI/spec accepts all supported effort names.
Cancellation/timeout never changes the selection or approves a run. Task choices reset
on a new goal; remember `{"reasoning":{"auto":true}}` through the existing project/playbook
preference consent menu only when the user wants a persistent default.

CLI examples (planning only, no inference):

```sh
sith-flow plan docs/examples/flow-investigation.json --auto-reasoning --complexity medium --uncertainty low --impact low
sith-flow plan docs/examples/flow-investigation.json --no-auto-reasoning
sith-flow plan docs/examples/flow-investigation.json --reasoning-effort high
```

Spec policy example:

```json
"reasoning": {
  "auto": true,
  "complexity": "medium",
  "uncertainty": "low",
  "impact": "low",
  "max_effort": "high"
}
```

Assessment is supplied from inspected task facts; the policy does not run a classifier LLM.
Each signal is low/medium/high/unknown. Any high signal selects high; otherwise all three
must be known and the highest selects low or medium. Missing information preserves the
configured effort. Word count/file count is not a difficulty estimate. The nearest supported
level within the Auto ceiling is selected (ties prefer lower). A ceiling limits new Auto
choices, not an existing configured default when Auto cannot resolve a selection.

Priority: unit `reasoning_effort` → task `reasoning.effort` → Auto → existing setting.
Manual settings require explicit support; unknown/unsupported choices block planning with
an actionable message. Auto with unknown/unavailable support preserves existing settings.
Supported levels come from the catalog's explicit `reasoning_efforts` array or the operator's
`config/reasoning-models.json`, matched by exact provider/model IDs. Empty arrays declare
no selectable levels; an absent array means unknown. Example operator declaration (replace
IDs and levels with verified values for your endpoint; these are not built-in defaults):

```json
{"models":[{"provider":"your-provider-id","model":"your-exact-model-id",
             "reasoning_efforts":["low","medium","high"]}]}
```

OpenAI-compatible transport does not prove support for OpenAI reasoning parameters.
Declarations are operator-supplied capability evidence, not an inference probe or a quality
guarantee. Discovery/plan never edits them or calls inference. The shipped declaration file
is empty to avoid making unsupported claims about local models and gateways.

Plans display Auto status and per-unit `reasoning_decision` (source, requested, effective,
support, explanation, repair effort). Null effective effort means runtime/model default;
it does not claim the provider's internal reasoning level. The selected value is sent through
Hermes `reasoning_config`; provider acceptance/internal behavior still needs a live trial.
Settings are pinned per run, included in the approval hash and never written to shared
Hermes profiles or `TEAM_REASONING`. Legacy hflow and coding engines retain their settings.

For analytical checks only, set `failure_kind: "reasoning"` and name affected `units`.
On a real failed check, Auto may increase those units by one supported step, once per run,
only if the plan explicitly lists `repair_effort`. Downstream repairs inherit no automatic
increase. Manual/off selections, unverified checks, transport errors and 429s never escalate.
The existing time/repair/no-progress limits still apply; no new retry or model fallback is
introduced. Actual attempted effort is checkpointed in state; elevation decisions are logged.

Compare fixed versus Auto with matched runs:
`python3 scripts/sith_flow_eval.py trials.json --compare reasoning`.
Each task needs both fixed and Auto trials with the same goal, checks, models, units and
budgets. Supply external rubric assessments as below. The report includes task success,
time, repair count, per-unit effort, known tokens/cost and unknowns. Fixture tests establish
mechanics only; quality/cost benefits require real matched trials before enabling Auto by default.

## Durability, budgets and repair

A run lock prevents concurrent runners. Durable intent is saved before dispatch. Finished unit
hashes are checked on resume; they are not dispatched again. A process crash leaving `running`
is ambiguous: automatic replay blocks rather than guessing whether side effects occurred.
Inspect and retain that run, then create a fresh explicitly approved plan if needed. This is
at-most-once protection, not a distributed transaction guarantee. The artifact adapter has no
external write tools, which keeps this boundary enforceable.

Pause/cancel kill active child process groups; canceled runs cannot resume. The total elapsed
budget persists across restarts, and no new unit starts once it is exhausted. A 429/error/timeout
blocks without switching model. Explicit resume may retry the same model up to the stored retry
budget; retries are not performed indefinitely in the background. Hermes may make same-model
transport retries inside a single bounded turn; the subprocess wall-clock ceiling still applies.
Configuration changes block the current run rather than changing its model invisibly.

Verification runs real argv commands from the artifact directory. Store a human criterion with
`command: null`; it remains unverified. A failing check can name affected unit IDs in `units`.
Only those units and downstream dependents are repaired. The repair context includes the
previous artifact and redacted failing check output (bounded to 8,000 characters per check). Unmapped failures stop. Repair is capped
at three (default one), total time still applies, and identical failed artifact hashes stop early.
Check mutation of artifacts yields unverified. Successful final checks can reuse the completed
result only while artifact hashes match. No checks means unverified. The command contracts are
trusted operator-approved code; this runner is not a sandbox for untrusted verification commands.

## Evaluation and activation

`python3 -m unittest discover -s evals -p 'test_sith_flow.py'` checks mechanisms with fixtures and
real verification subprocesses. The full existing evaluation suite checks compatibility. Neither
counts as evidence that a particular model/team is best on real tasks.

Use the same bounded task set for single-agent/single-model, multi-agent/single-model and
multi-model trials. Record task success, evidence coverage, false-pass, wall time, known tokens/
actual billed cost, and human interventions. Blind-review outputs against the same rubric and
retain failed/unverified outcomes. Until actual inference budgets and sharing scope are approved,
those quality trials remain unverified; no fabricated price, speed or success score is supplied.

Scheduling and external triggers remain disabled. Activate one only after naming trigger, scope,
provider/data boundary, budget and permissions and validating resume behavior for that domain.
Installation adds commands and the menu integration; it never schedules work or calls a model.

Matched-trial aggregation: `python3 scripts/sith_flow_eval.py <trials.json>`. Supply a JSON
array with task, run_dir and an external assessment object: success/false_pass booleans,
evidence_coverage from 0 to 1, and human_interventions when measured. Every task must include
all three modes. The summarizer rejects stale artifacts and leaves missing values unknown.
