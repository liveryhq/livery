# livery-extensions-maturin

A Python package whose extension module is written in Rust, bound through [PyO3](https://pyo3.rs/) and built with [maturin](https://www.maturin.rs/).

## The systems a wheel runs on

A release builds one set of wheels on each runner in `[maturin] wheel-platforms`, with maturin and the workspace's own locked tools.
No container is involved.

- Linux wheels run on glibc 2.28 and newer, tagged `manylinux_2_28`, whatever distribution the runner has.
  The build links them with [Zig](https://ziglang.org/), which carries the symbols of each glibc version.
- To add musl wheels, tagged `musllinux_1_2`, list the runner's musl target under `[toolchain.rust] targets`, like `x86_64-unknown-linux-musl`.
- macOS wheels run on macOS 11.0 and newer on Apple silicon, and 10.12 and newer on Intel.
  Export `MACOSX_DEPLOYMENT_TARGET` to choose another version.
- Windows wheels are linked with the runner's Visual Studio build tools.

## The build the tests use

The tests run against an editable install, which `uv sync` and `fm check` compile.
A new package compiles it with Cargo's `dev` profile, through `editable-profile = "dev"` under `[tool.maturin]`.
Wheels always use the `release` profile, which makes faster code and takes two to three times as long to compile.

Remove the line when the tests themselves do heavy work in Rust, so that faster code saves more than the longer build costs.

## When a stored test result still counts

A test that imports the compiled module depends on the Rust sources, the `Cargo.toml` files and the `Cargo.lock` the module is built from, and on the version of Rust.
Its stored result names those, and not the compiled file.
CI's plan job compiles nothing, so it can find the result without the file.
When no selected test needs a compiled module, CI's test jobs skip compiling them.

A change to one of those sources, or to the locked Rust, runs the test again.
The version of maturin is not part of the result: `[build-system] requires` gives a range and nothing locks the version inside it.
