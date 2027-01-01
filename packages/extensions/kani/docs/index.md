<!-- Seeded from the package-base seeds at
     birth; this file is the workspace's own. Edit it directly:
     nothing rewrites it.
-->
# livery-extensions-kani

Kani as a check of the livery workshop: proves `#[kani::proof]` bounded model-checking
harnesses across Rust workspace crates on supported POSIX hosts (`kani@!windows`).

## How `lint.kani` runs

`lint.kani` declares `variants = []`: a proof's verdict does not depend on the host, so
CI proves it once, on the primary runner, which has to be a Linux or macOS one. For
scoped Rust crates declaring
`kani::proof` in `src/**/*.rs`, the step invokes the pinned `cargo-kani` toolroom
binary with:

- A dedicated `--target-dir <root>/.workshop/.cache/kani` so Kani's paired toolchain artifacts
  stay separate from stable `rust`.
- Parallel harness execution (`--output-format=terse --jobs`).
- A sanitized environment that strips ambient `RUSTC`, `CARGO`, `RUSTDOC`,
  `RUSTUP_HOME`, `RUSTUP_TOOLCHAIN`, `RUSTFLAGS`, `CARGO_ENCODED_RUSTFLAGS`, and
  `RUSTC_BOOTSTRAP`, sets `CARGO_NET_OFFLINE=true`, and prepends Kani's bundled
  `toolchain/bin` directory to `PATH`.

A pull request proves the crates of the packages its change reaches. The `audit` and
`scheduled` runs prove every crate.

Proofs can take several minutes per run. To prove at a desk only, set this in the root
`workshop.toml`; CI then neither runs the step nor installs Kani:

```toml
[phases.lint.kani]
ci = false
```
