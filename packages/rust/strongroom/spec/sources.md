# Tier Backends and Sources

`Tier` mirrors a synchronous object store (`get`, `get_range`, `get_ranges`,
`head`, `list`, `put` with `if_none_match`, `cas`, `remove`, `capabilities`,
plus `fs`-gated `local_path`) with opaque `grant` / header threading on every
call. `MemoryTier` adds Sans-IO async-host bridging (`seed`, sparse
non-overlapping byte-extent `seed_range`, demand-paging miss capture
`take_missing_reads`, and dirty-write journal `take_writes`) so `wasm32` /
Worker hosts drive synchronous `Store` operations without `async` in Rust.

- HTTP backends pool keep-alive connections per thread and origin.
- Redirects strip authorization and grant headers whenever `(scheme, hostname,
  port)` changes, including `https -> http` downgrades.
- Transport exception handling wraps only network I/O and never converts
  caller exceptions (such as local disk-full `OSError`) into `Unreachable`.
- HTTP `401`, `403`, and `451` raise `PolicyDenied` and abort immediately
  without falling back to origin. HTTP `404` raises `MissingObject`.
- Stores refuse to source from themselves by comparing manifest `store_id`.
