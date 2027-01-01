<!-- Seeded from the package-base seeds at
     birth; this file is the workspace's own. Edit it directly:
     nothing rewrites it.
-->
# livery-extensions-kani

Kani as a check of the livery workshop: proves `#[kani::proof]` bounded model-checking
harnesses across Rust workspace crates on supported POSIX hosts (`kani@!windows`).

## How `lint.kani` runs

`lint.kani` runs as a host-scoped lint step (`platform-independent = false`) so
non-Rust changes and Windows legs never sync `kani`. For scoped Rust crates declaring
`kani::proof` in `src/**/*.rs`, the step invokes the pinned `cargo-kani` toolroom
binary with:

- A dedicated `--target-dir <root>/.workshop/.cache/kani` so Kani's paired toolchain artifacts
  stay separate from stable `rust`.
- Parallel harness execution (`--output-format=terse --jobs`).
- A sanitized environment that strips ambient `RUSTC`, `CARGO`, `RUSTDOC`,
  `RUSTUP_HOME`, `RUSTUP_TOOLCHAIN`, `RUSTFLAGS`, `CARGO_ENCODED_RUSTFLAGS`, and
  `RUSTC_BOOTSTRAP`, sets `CARGO_NET_OFFLINE=true`, and prepends Kani's bundled
  `toolchain/bin` directory to `PATH`.

In CI, `lint.kani` runs on Linux legs (`sys.platform == "linux"`) and narrows
pull-request and `livery-queue/*` batch runs to Cargo crates reachable from changed
Rust files. Changes to root `Cargo.toml`, `Cargo.lock`, `workshop.toml`,
`toolroom.lock`, `.cargo/`, `packages/extensions/kani/`, or
`packages/extensions/rust/` widen back to all crates with proofs, as do `audit`,
`scheduled`, and `workflow_dispatch` runs.

Proofs can take several minutes per run. To prove at a desk only, set this in the root
`workshop.toml`; CI then neither runs the step nor installs Kani:

```toml
[phases.lint.kani]
ci = false
```
