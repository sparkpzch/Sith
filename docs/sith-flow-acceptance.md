# Sith Flow — delivery and acceptance status

Source request: TODO LIST — Aunda + Sith, dated 2026-11-02. Implementation was explicitly
requested in chat, including push to master; the source note's planning-only status does
not override that request. The original Obsidian note is unchanged. This file distinguishes
implemented mechanisms from live acceptance that has not been demonstrated.

## Phase 1 — domain and reference

- [x] Pin upstream revision, inspect the MIT license and retain attribution.
- [x] Task, Provider, Model/Capabilities, ExecutionPlan, VerificationContract, Evidence,
  Budget and Approval shapes with validation at the plan boundary.
- [x] Six task-specific playbooks, observable success, verification before decomposition,
  evidence handoff, explicit uncertainty, decision trail and bounded repair.
- [x] Public role names Router / Planner / Worker / Reviewer / Reporter, only as needed.
- [x] Sith Flow documentation and display naming; preserve historical profile identifiers.

## Phase 2 — discovery and menus

- [x] Hermes registry/resolution as the source for built-in/custom/OAuth/local providers.
- [x] Separate configured, credential-present, catalog-reachable and inference-verified
  status; bounded probes, cache/refresh, config/auth invalidation, unknown entitlement.
- [x] Explicit capability filtering, non-chat kinds, no guessed reasoning suffixes,
  unknown gateway identity/pricing, no secrets in public adapter results.
- [x] Native clarify mode and exact-plan confirmation, adjustment choices, cancellation,
  timeout/skip/undelivered handling; Recommended is never automatic approval.
- [x] Scoped mode/budget preferences with explicit native consent and scope precedence.
- [x] Guard allows exact pending conditional menus and blocks agent CLI self-approval.
- [ ] End-to-end arrow/Enter UX in a real Hermes Terminal and the user's active chat channel.
- [ ] Account inference entitlement/capabilities for each model (no paid probes performed).

## Phase 3 — reliable single-model workflow

- [x] Read current Hermes model per new task, pin provider/model/endpoint/reasoning per plan.
- [x] Run artifact units, independent command checks, evidence logs/hash/revision and
  explicit pass/fail/unverified/blocked/canceled/budget_exhausted states.
- [x] Atomic checkpoint, run lock, pause/resume/cancel, retry/time/repair limits,
  no-progress detection, artifact-integrity enforcement and idempotent completed restart.
- [x] Fail closed on ambiguous restart, changed plan/config, missing/changed artifacts.
- [x] Initialize the real Hermes AIAgent adapter without inference: zero tools, zero fallbacks.
- [ ] Live model output quality and interruptions during actual provider calls.

## Phase 4 — teams and parallel execution

- [x] Explicit multi-model plan/approval and per-role discovered selections.
- [x] Fresh isolated role contexts, selected dependency artifacts and reviewer rubric.
- [x] Dependency graph, separate worker artifact directories, total/provider concurrency.
- [x] No model/provider fallback; changed team needs a fresh plan and approval.
- [x] Existing coding harness/Aunda routes retained for tool-required work.
- [ ] Live cross-provider review and parallel inference under an approved quota/data scope.

## Phase 5 — evaluation and automation

- [x] Durable intent before dispatch; no automatic replay of ambiguous side effects.
- [x] CLI compatibility namespace `hflow flow`; legacy Kanban callers/runs remain usable.
- [x] Matched-task evaluation summarizer validates artifact/plan hashes, requires the same
  tasks across three modes and preserves unknown assessments/usage/cost.
- [ ] Real-task comparisons of single-agent/single-model, multi-agent/single-model,
  multi-model: success, evidence coverage, false-pass, time, known tokens/cost, human help.
- [ ] Scheduled/external-trigger activation: intentionally disabled until a concrete trigger,
  scope, budget and permissions are authorized. Installation never schedules inference.

## Evidence and limitations

The user explicitly selected code/mechanism validation only, with no model quota use,
on 2026-11-02. Real inference trials remain outside this delivery's authorized test scope.


Mechanism tests use fake model adapters but real state files, subprocess checks, timeouts,
locks and concurrency. Native menu tests feed submitted/canceled results into the same
production handlers; they do not establish live UI quality. Catalog discovery and CLI
plan/show/unapproved-run checks were exercised against the installed Hermes runtime without
inference. The current custom endpoint returned HTTP 403 to its catalog request; that is
recorded as catalog failure rather than readiness. A model configured in Hermes can still
be proposed with that limitation, but inference has not been verified.

The artifact adapter generates text with no tools. It does not itself execute coding,
browse sources or run live audits; those retain the existing domain harnesses. It supports
time/concurrency budgets, not enforceable token/currency ceilings. A crash can block until
review rather than seamlessly resume a partially completed inference call. No claim is made
that all live acceptance criteria in the original TODO have passed.

## Validation recorded 2026-11-02

- Full existing plus new suite: `python3 -m unittest discover -s evals -p 'test_*.py' -q`:
  227 tests passed. The existing suite emits a ResourceWarning from a subprocess fixture;
  no test failed. Its printed failing-check examples are expected negative-case fixtures.
- New Flow mechanism suite: 29 tests passed, including real check subprocesses, missing
  commands/timeouts, repair/no-progress, concurrency, idempotence, menus and adapter controls.
- `git diff --check` and shell syntax checks for both setup scripts passed.
- Skill core validation passed using Hermes' YAML parser; existing Hermes-specific
  frontmatter (platforms/prerequisites/version/author) was retained and parsed separately.
- Installed-runtime discovery and plan/show/alias/unapproved-run smoke checks passed without
  inference. Adapter preflight initialized with zero tools and zero fallbacks.
- Installed `sith-flow` launcher and updated the sith-guard plugin/toolset for new sessions.
  No running chat/gateway was restarted, no schedule was activated, no quota was consumed.
