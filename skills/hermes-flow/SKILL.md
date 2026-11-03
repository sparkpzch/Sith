---
name: hermes-flow
description: "Plan and run Sith Flow artifact workflows for research, reports, investigation and multi-deliverable analysis; discover Hermes models, use native selection/confirmation menus, inspect evidence, pause or resume. Software execution uses code_run.py and live security audits use Aunda."
version: 2.0.0
author: pjirawat
platforms: [macos, linux]
metadata:
  hermes:
    tags: [workflow, team, models, evidence]
prerequisites:
  commands: [python3, hermes]
---

# Sith Flow

Software implementation uses the separate `pstack` skill and code_run.py, not this artifact
runner. Flow may synthesize supplied engineering evidence into a report, but does not own
the coding retry loop or independently prove application behavior.

Use `sith_flow` for structured plans and artifact generation. Quick questions and short
standalone drafts can stay in the current chat. Choose only the roles the task needs:
Router, Planner, Worker, Reviewer, Reporter. Multiple roles may share the current model;
multiple roles do not imply multiple models. Do not claim one model or provider is faster,
cheaper or better without task-specific measured evidence.

## Plan and clarify

1. Summarize goal, scope, constraints and observable success. Select investigation,
   bug-fix, feature, refactor, research-report or authorized-audit. Define the verification
   contract before splitting work. Tool-free artifact units are suitable for synthesis;
   gather needed sources using the existing tools first. Run software in code_run.py;
   execute authorized audit commands through Aunda's scoped approval workflow.
2. `sith_flow(action="discover")` reads Hermes configuration/auth and caches catalogs for
   five minutes. `refresh=true` refreshes them. Credential present, catalog reachable and
   inference verified are separate states. A listed model may have unknown entitlement,
   capabilities, underlying identity and price. Do not turn unknown into supported/free.
3. Call `sith_flow(action="plan", spec={...})`. Include goal, success, constraints,
   playbook, units and verification. Without a supplied or scoped remembered mode, this
   returns a native mode question. Pass its exact `questions` to `clarify`. Terminal uses
   Hermes' arrow/Enter interface; chat uses the channel's supported buttons/forms or
   explicit text response fallback. Never emulate this by merely printing choices.
4. “Recommend” means propose a plan, never permission to call multiple models. For custom
   teams use discovered provider/model IDs and ask only for missing preferences. Independent
   questions can share a form; dependent questions follow their prerequisite answers.
   Required but unknown capabilities must block that selection. A reviewer gets its own
   fresh context and only the necessary dependency artifacts and rubric.
5. Call `plan` again with the selected team. Show its complete structured plan: goal,
   playbook, roles→provider/model, dependencies, verification commands/human checks,
   data sent to each provider, permissions, time/concurrency/retry/repair budgets and
   stopping conditions. Then pass the returned exact confirmation question to `clarify`.
   Only a submitted “เริ่มตามแผนนี้” result approves that exact plan hash. Skipped,
   canceled, timeout, unavailable delivery and preselected Recommended never approve.
   Show “ปรับ…” choices as adjustment requests and return a new plan to confirm.

## Reasoning toggle

Auto Reasoning defaults off. When the user asks to toggle it or choose an effort, call
`sith_flow(action="reasoning")` and pass the exact returned questions to `clarify`.
After submission call `plan` again; the selection is task-scoped and never approves inference.
The plan confirmation also offers “ปรับ Reasoning”. A new goal resets task selections.

For Auto, supply `spec.reasoning` with `auto: true` and explicit assessments of `complexity`,
`uncertainty`, and `impact` (`low`, `medium`, `high`, or `unknown`). Base them on inspected
scope, unknowns and consequences, not prompt length or file count. Explain the assessment to
the user. Unknown assessments preserve the configured effort unless one signal is high.
The default Auto ceiling is high; `max_effort` may lower it. Show each unit's
`reasoning_decision`: source, requested/effective effort, support, reason and repair effort.
Null effective effort means the model/runtime default, not a measured reasoning level.

Manual task `reasoning.effort` overrides Auto; unit `reasoning_effort` overrides the task.
Manual choices require declared support for that exact provider/model. Unknown Auto support
preserves existing settings. Catalog `reasoning_efforts` or operator-maintained
`config/reasoning-models.json` provides supported levels; never invent capabilities or edit
declarations just to bypass an unsupported selection. No global worker setting is changed.

Only mark a deterministic verification contract `failure_kind: "reasoning"` when its
failure actually identifies an analytical correctness problem. That permits one preplanned
effort increase for the named units within existing repair/time budgets. Infrastructure,
missing-tool, network and 429 failures must never be labeled reasoning failures.

A minimal spec is `{"goal":"...","success":["observable criterion"],"playbook":"investigation"}`.
`units` use safe IDs, role, instruction, depends_on and optionally a discovered model.
Verification commands are argv arrays run from the artifact directory, with criterion,
id, timeout and affected `units` for targeted repair. Commands must test delivered output,
not echo an expected answer. A missing command is a human check and remains unverified.
Read `~/Downloads/_Work/Sith/docs/sith-flow.md` for the schema and adapter limits.

## Execute and deliver

After native confirmation, call `sith_flow(action="run")`. Only say dispatched after its
result contains `status=dispatched`, pid and run_dir. This starts the runner, not proof of
completion. Use `status` for the actual state; do not poll unchanged state repeatedly.
`pause`, `resume`, `cancel` operate on the same session's run. No silent provider fallback.
When a model fails, keep the checkpoint and offer the same-model retry within budget,
a newly confirmed plan using another discovered model, or cancellation. A crash leaving
a running unit is ambiguous and blocks replay until reviewed; never delete its checkpoint
just to force execution. Canceled runs stay canceled.

Read `evidence.json` and its logs. Report pass/fail/unverified/blocked/canceled/budget_exhausted
accurately, with artifact paths/hashes, tested revision, checks and limitations. A model's
agreement or review response alone is not verification. Changed artifacts cannot reuse old
evidence. Repeated failure stops within the repair budget; propose a structural correction
with a behavioral regression check rather than merely adding more prompt instructions.

Remember mode/budget/reasoning only if useful and requested: call `remember` with scope project or
playbook, key and preferences, then use its native consent menu. This stores suggestions,
never approval, credentials or an unrestricted provider grant. Task-only is the default.

## Compatibility

`sith-flow` and `hflow flow` use the same new CLI. Existing `hflow --status/--follow/--cancel`
commands still operate legacy Kanban runs; they are not migrated or restarted automatically.
Do not use legacy `--mode`, `--api-fallback` or CROSS_VERIFIER to choose a new workflow.
Scheduling/external triggers are a separate step requiring an explicit trigger, scope,
budget and permission. Installation does not activate any schedule or perform inference.
