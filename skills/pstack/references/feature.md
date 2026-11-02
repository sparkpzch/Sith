# Feature or refactor

1. Read the existing subsystem and its callers. State the observable behavior being added,
   or preserved for a refactor, and its acceptance criteria.
2. Choose the core data shape and boundaries before writing logic. Prefer the smallest
   structure that fits the domain; remove obsolete paths when the task requires it.
3. Record blocking prerequisites, independent workstreams and shared mutable files/state.
   Keep coupled edits under one owner. Parallel work is optional and must respect the
   user's model, data and spending permissions; no automatic multi-model fan-out.
4. Implement in small verifiable units. Exercise normal, failure and relevant boundary
   journeys on the real interface, checking persisted/returned state as well as appearance.
5. Run the project's regression checks. Report design decisions, tested behavior and gaps.
   Avoid unrelated cleanup. Commit/PR actions require the user's request.
