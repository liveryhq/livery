# livery-extensions-benchmarks

Benchmarks for the livery workshop. Listed as `benchmarks` in a workspace's
`[workspace] extensions`, it adds `fm bench <package>`, which measures the benchmarks of
one package and compares two commits on the same machine.

It knows no language and no benchmark tool. An extension per tool runs the benchmarks and
hands over the results, such as `criterion` for Rust. A package can also list plain
programs that measure something themselves.

It reports and judges nothing.
