# Build & CI Optimisation

Out-of-the-box defaults for Rust and Cargo packages in a workshop workspace.
All defaults run on **stable Cargo** with zero `-Z` flags and no
`RUSTC_BOOTSTRAP`.

## Active defaults

- **One test runner (`nextest` + doctests):** `test.nextest` runs
  `cargo nextest run --locked` for unit and integration tests and automatically
  pairs `cargo test --doc --locked` on library crates.
- **Sub-crate and target narrowing:** `graph.subtargets` projects `crates/*`
  sub-crates into the dependency graph (using `cargo metadata --no-deps` when
  available, with a static `Cargo.toml` fallback). Build, clippy, rustdoc, and
  nextest scope `-p <crate>` (and `--test <name>` when only an integration test
  file changed) to affected targets.
- **Inline-test piece splitting:** The `.rs` piece splitter separates module-level
  `#[cfg(test)]`, `#[cfg(all(test, ...))]`, and `#[test]` items (plus files
  declared under `#[cfg(test)] mod <name>;`) from `source`, masking non-doc
  comments while preserving exact line and column numbers. Starter presets
  (`rust-library`, `rust-binary`) emit `#[cfg(test)] mod tests;` with a
  separate `src/tests.rs` file. Crates with `build.rs` or non-inert macro
  attributes fall back conservatively to `source`.
- **Object-equivalence proof:** Nightly `audit.yml` runs verify that
  split-skipped `.rs` edits produce identical `.o` object files inside each
  crate's `.rlib` archive.
- **Dep-info footprints & `CARGO_PKG_VERSION`:** Compiler `.d` dep-info files
  are parsed into `Footprint` records. A version stamp only invalidates crates
  whose dep-info records `# env-dep:CARGO_PKG_VERSION=` (or that read
  `CARGO_PKG_VERSION` / `crate_version!`).
- **Stable-Cargo content-mtime cache:** `build.cargo` snapshots content hashes,
  mtimes, and directory entry lists into `target/.livery-mtime-cache.json`. On
  restore, unchanged files get their saved mtimes (avoiding recompilation even
  for `build.rs` crates), changed files are bumped past the snapshot max mtime,
  and crates with added/removed/kind-changed entries have their fingerprints and
  build-script outputs cleared (preventing stale-green `E0761`).

## Opting into unstable Cargo CI flags

If a repository explicitly wants unstable Cargo `-Z` flags in CI (such as
`-Z checksum-freshness` or `-Z panic-abort-tests`), declare them in root
`workshop.toml`:

```toml
[toolchain.rust]
unstable-cargo-flags = ["checksum-freshness"]
```

When `unstable-cargo-flags` is non-empty, `rust` sets `RUSTC_BOOTSTRAP=1` and
automatically pairs `-Zallow-features=` onto the active Cargo flag source
(`CARGO_ENCODED_RUSTFLAGS`, `RUSTFLAGS`, or `.cargo/config.toml`
`[build] rustflags`) so dependencies such as `anyhow`, `thiserror`, and
`proc-macro2` compile identical stable code in CI and release builds.
