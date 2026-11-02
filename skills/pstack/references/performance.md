# Performance

1. Define the symptom, workload, metric/unit and acceptance target. Measure the unchanged
   baseline before editing, including build mode, hardware/environment, dataset, warmup,
   repetitions and variability. Do not invent a target or claim an unmeasured speedup.
2. Locate the limiting operation with profiling or instrumentation. Test one bottleneck
   hypothesis at a time; remove changes whose premise is disproved.
3. Compare equivalent before/after runs with the same workload and environment. Check that
   the benchmark measures the intended work and that caching or skipped work cannot fake
   improvement. Report raw observations and the aggregation, including regressions.
4. Verify correctness and the real user journey as well as speed. Runtime checks should
   assert the agreed behavior/metric with a tolerance justified by observed variability.
5. Report measurements, cause, change and limits. If the environment cannot produce a
   trustworthy comparison, mark the performance claim unverified.
