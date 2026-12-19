<!-- Shipped as livery.extensions.pytest extension content, delivered to the workspace
     by the sync verb. Edit this copy in the extension and release it;
     an edited delivered copy is a local override, kept and named.
-->
# Pytest test suite rules

- Performance and scalability tests in pytest unit and integration suites
  assert deterministic work counts, never wall-clock latency ceilings.
- Count observable operations instead of elapsed seconds: process spawns,
  git or file blob reads, TOML or lock parses, and HTTP or forge requests.
- Do not write `assert elapsed < ...` or `assert time.perf_counter() - t0 < ...`
  in pytest suites: shared CI runners vary in CPU contention and fail
  wall-clock assertions on healthy code.
- Wall-clock latency budgets and regression profiling belong in
  `fm ci.scale` and `fm ci.timings`, not in pytest assertions.
- Split multi-test files (`tests > 1`) whose wall time exceeds 15 s on Ubuntu or
  30 s on Windows into smaller cohesive modules so sharding and per-file selection
  distribute work evenly; check `fm ci.balance` and `fm ci.narrowing` for flagged
  files.
