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
- Runs offline with `--target-dir <root>/target/kani`, `--output-format=terse`, and
  `--jobs` unless overridden via `fm lint.kani -- ...`.
