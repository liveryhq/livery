# Strongroom Specification

Status: frozen at `layout = 1` (2026-12-31). All hashed CBOR magic tags
(`SRT1`, `SRP1`, `SRV1`, `SRR1`, `SRA1`), `.pack` / `.idx` / `midx` / `dag`
binary headers, closed error codes ([errors.md](errors.md)), golden vectors
(`vectors/*.json`), and conformance suites (`conformance/*.json`) are frozen
as the byte-exact contract for the native Rust `livery-strongroom` crate.

All structured objects encode with deterministic CBOR ([cbor.md](../../cbor/spec/cbor.md))
using integer-only schemas and 4-byte ASCII magic tags at array element `0`.
Every digest inside CBOR objects and control records is a raw 32-byte `bstr(32)`.
[strongroom.cddl](strongroom.cddl) gives the shape of every CBOR object and record in
CDDL (RFC 8610). The pages below state the rules that a shape cannot carry.

## Documents

- [digest.md](digest.md): address spaces, `sha256`, default-on Cargo feature `blake3`, and Bao outboards.
- [tree.md](tree.md): flat `SRT1` directory trees and entry kinds.
- [merge.md](merge.md): algebraic 3-way conflict trees and deterministic line-level `diff3` text merge.
- [prolly.md](prolly.md): `SRP1` content-defined sorted maps (`MapKind`) with parent aggregates.
- [version.md](version.md): `SRV1` immutable version objects and ordered headers.
- [recipe.md](recipe.md): `SRR1` unified recipes for chunks, slices, literals, holes, and spans.
- [chunkers.md](chunkers.md): `fixed` and `fastcdc` (FastCDC 2020) with every constant.
- [refs.md](refs.md): single-head MVCC namespaces, 32-byte raw heads, uniform `[digest, ?meta]` candidates, and single-namespace `commit_refs`.
- [records.md](records.md): `Tombstone`, `TierListing`, `WriterLease`, `PrunedCut`, `ViewMarker`, `ViewRecord`, and `StatCache`.
- [pack.md](pack.md): `.pack` (`SRPACK\x00\x01`, including wire-only `PACK_FLAG_THIN`) and `.idx` (`SRPIDX\x00\x01`) binary layouts.
- [midx.md](midx.md): incremental `midx` (`SRMIDX\x00\x01`) 256-entry fanout index plus 45-byte CRC32C `verified.log`.
- [dag.md](dag.md): disposable `index/dag` (`SRDAG\x00\x00\x01`) commit-graph and first-parent changed-path Bloom filter index.
- [compression.md](compression.md): `plain`, `zstd`, trained dictionaries, and window-bounded raw-prefix deltas.
- [annotation.md](annotation.md): `SRA1` detached path-scoped claims and coverage resolution.
- [profiles.md](profiles.md): `portable` and `permissive` filesystem profiles, pinned Unicode `16.0.0`, and `%XX` escaping.
- [policy.md](policy.md): orthogonal namespace policies and store defaults.
- [layout.md](layout.md): on-disk `strongroom.cbor`, `objects/`, `refs/`, and `index/`, with what can be made again when `index/` is lost.
- [sources.md](sources.md): tier backend contract, grants, redirects, and `PolicyDenied`.
- [lifecycle.md](lifecycle.md): private `WriteBatch` staging, `.roots` leases, `ObjectReader::read_at` verification, `sweep`, `compact`, `evict`, and `erase`.
- [materialiser.md](materialiser.md): staged zero-copy views, lockstep `WalkFilter` and quarantine, sparse `paths`, and stat cache alias preservation.
- [errors.md](errors.md): closed `snake_case` `.code` tables for `StoreError` and `FormatErrorKind`.
