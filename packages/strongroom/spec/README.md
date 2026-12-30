# Strongroom Specification

Status: frozen at `layout = 1` (2026-12-29). All hashed CBOR magic tags
(`SRT1`, `SRP1`, `SRV1`, `SRR1`, `SRA1`), `.pack` / `.idx` / `midx` binary
headers, closed error codes ([errors.md](errors.md)), golden vectors
(`vectors/*.json`), and conformance suites (`conformance/*.json`) are frozen
as the byte-exact contract for the native Rust `livery-os` and
`livery-strongroom` crates.

All structured objects encode with deterministic CBOR ([cbor.md](../../rust/cbor/spec/cbor.md))
using integer-only schemas and 4-byte ASCII magic tags at array element `0`.
Every digest inside CBOR objects and control records is a raw 32-byte `bstr(32)`.

## Documents

- [digest.md](digest.md): address spaces, `sha256`, optional `blake3`, and Bao outboards.
- [tree.md](tree.md): flat `SRT1` directory trees and entry kinds.
- [prolly.md](prolly.md): `SRP1` content-defined sorted maps with parent aggregates.
- [version.md](version.md): `SRV1` immutable version objects and ordered headers.
- [recipe.md](recipe.md): `SRR1` unified recipes for chunks, slices, literals, holes, and spans.
- [chunkers.md](chunkers.md): `fixed` and normalized `fastcdc` with pinned gear table.
- [refs.md](refs.md): single-head MVCC namespaces, 32-byte raw heads, `ref_meta` attachment, conflict entries, and group commit.
- [records.md](records.md): `Tombstone`, `TierListing`, `WriterLease`, `PrunedCut`, `ViewMarker`, and `ViewRecord`.
- [pack.md](pack.md): `.pack` (`SRPACK\x00\x01`) and `.idx` (`SRPIDX\x00\x01`) binary layouts.
- [midx.md](midx.md): `midx` (`SRMIDX\x00\x01`) 256-entry fanout index plus 45-byte CRC32C `verified.log`.
- [compression.md](compression.md): `plain`, `zstd`, trained dictionaries, and raw-prefix deltas.
- [annotation.md](annotation.md): `SRA1` detached path-scoped claims and coverage resolution.
- [profiles.md](profiles.md): `portable` and `permissive` filesystem profiles and `%XX` escaping.
- [policy.md](policy.md): orthogonal namespace policies and store defaults.
- [layout.md](layout.md): on-disk `strongroom.cbor`, `objects/`, `refs/`, and disposable `index/`.
- [sources.md](sources.md): tier backend contract, grants, redirects, and `PolicyDenied`.
- [lifecycle.md](lifecycle.md): writer epochs, zero-leaf-read `sweep`, live view retention, compaction, and physical erasure.
- [materialiser.md](materialiser.md): staged parallel views, sparse `paths`, `unescape="auto"`, containment, and stat cache.
- [errors.md](errors.md): closed `snake_case` `.code` tables for `StoreError`, `FormatError`, and `cbor.CodecError`.
