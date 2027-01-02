# livery-extensions-criterion

Runs the benchmarks of a Rust crate for `fm bench`. It is for crates whose benchmarks use
[Criterion](https://docs.rs/criterion), and needs nothing installed beside the
workspace's Rust tools.

Each benchmark program of the crate, a `[[bench]]` in its `Cargo.toml`, is one part:

```sh
fm bench packages/acme
fm bench packages/acme --part=reader
```

`cargo bench` builds and runs the program with the features it requires. `--only` and
`--quick` are passed on to Criterion. The build goes to `.workshop/benchmarks/`, so it
does not replace what other builds made.

The time of a benchmark is Criterion's median, with the range Criterion gives for it.

## Where the numbers come from

Criterion saves each result as JSON files, and the extension reads those. Criterion does
not promise to keep their form. The crate's `Cargo.lock` fixes the version of Criterion, so
the form can change only with an update of Criterion. `fm bench` then stops and names the
file that it cannot read.

## Results that Criterion does not measure

A benchmark program can hand over other numbers, such as peak memory. It appends them to
the file that the environment variable `WORKSHOP_BENCH_RESULTS` names, in the form that
the `benchmarks` extension describes. A program that does only that does not need
Criterion.
