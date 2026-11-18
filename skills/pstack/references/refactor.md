# Refactor

1. Pin the behavior contract first. Trace the affected subsystem and capture current
   behavior with a characterization test, snapshot or equivalence harness before any
   structure moves. Type checks and lint alone are not a behavior pin.
2. Name the missing domain structure and target shape (module layout, types, call graph).
   Leave boring local code alone; a reshape must delete branches or invalid states, not
   add indirection.
3. Subtract before you add: remove dead code, collapse single-caller wrappers and drop
   redundant validators before introducing the new shape.
4. Move in small behavior-preserving steps, keeping the pin green. For API reshapes,
   migrate every caller and delete the old API in the same wave (no compatibility shims).
   Spot-check renames in strings, docs and references.
5. Prove equivalence on the real interface (`--runtime-check` diffing old-vs-new output
   or replaying a baseline journey). Confirm reader load is reduced; otherwise revert.
