# livery-extensions-nextest

cargo-nextest as a check of the livery workshop. Listed as `nextest` in a workspace's `[workspace] extensions` or a member's `extensions`, it renders `.config/nextest.toml` with a preserved region and registers `test.nextest` for partitioned test runs, JUnit timings emission, and library doctests.
