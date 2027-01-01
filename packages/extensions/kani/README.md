# livery-extensions-kani

Kani as a check of the livery workshop. Listed as `kani` in a workspace's
`[workspace] extensions` or a member's `extensions`, it locks the hermetic `kani`
toolroom record on supported POSIX hosts (`kani@!windows`) and registers `lint.kani`
to verify `#[kani::proof]` bounded model-checking harnesses across Rust crates.

## Behaviour

- Skips cleanly on Windows hosts and for Rust crates that do not contain
  `kani::proof` in `src/**/*.rs`.
- Preserves the `cargo-kani` symlink name (`argv[0]`) so `kani-driver` runs in Cargo
  workspace mode without calling `rustup`.
- Strips ambient `RUSTC`, `CARGO`, `RUSTDOC`, `RUSTUP_*`, `RUSTFLAGS`,
  `CARGO_ENCODED_RUSTFLAGS`, and `RUSTC_BOOTSTRAP` before prepending Kani's bundled
  toolchain binaries to `PATH`.
- Runs offline with `--target-dir <root>/.workshop/.cache/kani`, `--output-format=terse`, and
  `--jobs` unless overridden via `fm lint.kani -- ...`.
- In CI, runs on Linux legs (`sys.platform == "linux"`) and narrows pull-request
  and `livery-queue/*` batch runs to Cargo crates reachable from changed Rust files
  (widening on root Cargo/lock/contract files, `kani`/`rust` extension edits, and
  `audit`, `scheduled`, or `workflow_dispatch` runs). `[phases.lint.kani] ci = false`
  in the root `workshop.toml` keeps the step and its tool out of CI.
