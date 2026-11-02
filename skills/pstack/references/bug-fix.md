# Bug fix

1. Read the affected subsystem and reproduce the reported defect on its actual UI, CLI,
   API or library interface. Record input, observed output and expected output. If it cannot
   be reproduced, instrument or narrow the trigger; disclose an inconclusive result.
2. Form competing causes and eliminate them with observations. Confirm the surviving
   mechanism before implementing. Remove experiments that the evidence disproves.
3. Make the smallest fix supported by that evidence. For a change crossing boundaries,
   settle the caller-facing data shape first. Do not add unrelated defensive layers.
4. Repeat the original journey and relevant edge cases, then regression checks. Where a
   cheap local regression test fits, demonstrate that it fails before the fix and passes
   after. Keep before/after output. Do not alter the expected result to match the bug.
5. Report root cause, fix, executed proof and remaining gaps. If preparing review feedback,
   distinguish a reproduced failure from a static concern. Do not commit or open a PR
   unless the user requested it.
