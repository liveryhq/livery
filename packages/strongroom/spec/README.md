# Strongroom v2 Specification

Status: frozen at `layout = 1` (2026-12-24). All hashed CBOR magic tags
(`SRT1`, `SRP1`, `SRV1`, `SRR1`, `SRA1`), `.pack` / `.idx` / `midx` binary
headers, golden vectors (`vectors/*.json`), and conformance suites
(`conformance/*.json`) are frozen as the byte-exact contract for Stage 5's
native Rust `strongroom` crate and `fm watch` daemon.

This directory defines the byte-level formats, algorithms, policies, and
runtime contracts for strongroom v2 (`layout = 1`). All structured objects
encode with deterministic CBOR ([cbor.md](cbor.md)) using integer-only schemas
and 4-byte ASCII magic tags at array element `0`.

## Documents

- [digest.md](digest.md): address spaces, `sha256`, optional `blake3`, and Bao outboards.
- [tree.md](tree.md): flat `SRT1` directory trees and entry kinds.
- [prolly.md](prolly.md): `SRP1` content-defined sorted maps with parent aggregates.
- [version.md](version.md): `SRV1` immutable version objects and ordered headers.
- [recipe.md](recipe.md): `SRR1` unified recipes for chunks, slices, literals, holes, and spans.
- [chunkers.md](chunkers.md): `fixed` and normalized `fastcdc` with pinned gear table.
- [refs.md](refs.md): single-head MVCC namespaces, conflict entries, and group commit.
- [records.md](records.md): `Tombstone`, `TierListing`, `WriterLease`, `PrunedCut`, and `ViewMarker`.
- [pack.md](pack.md): `.pack` (`SRPACK\x00\x01`) and `.idx` (`SRPIDX\x00\x01`) binary layouts.
- [midx.md](midx.md): `midx` (`SRMIDX\x00\x01`) multi-pack and verified-loose index plus `verified.log`.
- [compression.md](compression.md): `plain`, `zstd`, trained dictionaries, and raw-prefix deltas.
- [annotation.md](annotation.md): `SRA1` detached path-scoped claims and coverage resolution.
- [profiles.md](profiles.md): `portable` and `permissive` filesystem profiles and `%XX` escaping.
- [policy.md](policy.md): orthogonal namespace policies and store defaults.
- [layout.md](layout.md): on-disk `strongroom.cbor`, `objects/`, `refs/`, and SQLite-free `index/`.
- [sources.md](sources.md): tier backend contract, grants, redirects, and `PolicyDenied`.
- [lifecycle.md](lifecycle.md): writer epochs, zero-leaf-read `sweep`, compaction, and physical erasure.
- [materialiser.md](materialiser.md): staged parallel views, containment, and stat cache.
