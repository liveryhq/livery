# livery-extensions-criterion

Criterion benchmarks for the livery workshop. Listed as `criterion` in a workspace's
`[workspace] extensions`, it lets `fm bench <package>` run the benchmarks of a Rust crate
with `cargo bench` and reads the results that Criterion saves.

It needs the extensions `benchmarks` and `rust`, and no other tool.
