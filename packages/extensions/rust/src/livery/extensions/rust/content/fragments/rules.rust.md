<!-- Shipped as livery.extensions.rust extension content, delivered to the workspace
     by the sync verb. Edit this copy in the extension and release it;
     an edited delivered copy is a local override, kept and named.
-->
# Rust workspace and crate rules

- Toolchain versions and MSRV come strictly from `toolroom.lock` and
  `[toolchain.rust] rust-version` in `workshop.toml`; never add
  `rust-toolchain.toml` or `rust-toolchain` files.
- Prefer `#![forbid(unsafe_code)]` on pure crates and `[lints] workspace = true`
  across workspace members; where FFI or OS syscalls require `unsafe`, scope
  `#[expect(unsafe_code)]` narrowly to the item and document every `unsafe`
  block with a `// SAFETY:` invariant comment
  (`clippy::undocumented_unsafe_blocks`). Set `#![deny(missing_docs)]` on
  published library crates.
- Minimize and preallocate heap allocations on hot paths: borrow `&[u8]` and
  `&str` slices directly from input buffers, prefer contiguous `Vec` layouts
  over node-allocated trees, preallocate with `Vec::with_capacity` or
  caller-reused `&mut Vec<u8>` buffers, and prove zero-allocation hot paths
  with a counting `#[global_allocator]` integration test.
- Keep global allocators (`mimalloc`, `jemalloc`) and `panic = "abort"` strictly
  in top-level binary crates, never in library crates.
- Run checks through `fm` (`fm format.rustfmt`, `fm lint.clippy`,
  `fm lint.rustdoc`, `fm build.cargo`, `fm test.nextest`, and `fm lint.kani`
  when mounted), and state exact verified properties and bounds whenever
  documenting model-checking proofs.
