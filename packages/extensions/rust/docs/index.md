# livery-extensions-rust

Rust as a language and Cargo toolchain, as an extension of the workshop:
file categories for Rust crates, pinned stable toolchain materialisation
from `toolroom.lock`, host linker discovery through `cpp`, and job-local
`CARGO_HOME` caching.

```toml
extensions = ["rust"]
```

## Toolchain pinning and receipt

`rust` pins the workspace's stable Rust toolchain (`rustc`, `cargo`,
`rustdoc`, `rustfmt`, `clippy`, and the host `rust-std`) from
`toolroom.lock`. Workspace or package `rust-toolchain.toml` and
`rust-toolchain` files are refused by name so one lock governs every
machine and CI runner.

During `fm sync`, `sync.rust` verifies the host C linker via `cpp`,
probes `rustc -vV` and `cargo -V`, and records the active toolchain
metadata at `.workshop/receipts/toolchain/rust.json`.

See [Build & CI Optimisation](build-and-ci.md) for defaults covering target
narrowing, inline-test piece splitting, `.d` dep-info footprints, the
stable-Cargo content-mtime cache, and opt-in
`[toolchain.rust] unstable-cargo-flags`.
