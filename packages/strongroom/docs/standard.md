# Standard

The `spec/` directory beside `packages/strongroom/` defines the wire and
on-disk contract for strongroom (`layout = 1`):

- `manifest`: `strongroom.cbor` identifying `layout`, `algorithm`, `store_id`,
  and optional filesystem `profile`.
- `packages/rust/cbor/spec/cbor.md`: deterministic RFC 8949 subset (no tags,
  no indefinite lengths, shortest-width IEEE 754 floats, strict key ordering,
  iterative encoder, `MAX_DEPTH = 512`).
- `digest.md`: `sha256` and optional `blake3` (with Bao outboards).
- `pack.md` and `midx.md`: immutable `SRPACK\x00\x01` / `SRPIDX\x00\x01`
  archives and disposable `index/midx` (256-entry fanout) + 45-byte CRC32C
  `index/verified.log`.
- `tree.md` and `prolly.md`: flat `SRT1` trees and `SRP1` prolly maps with
  `subtree_count` and `subtree_bytes`.
- `version.md`, `refs.md`, `policy.md`: `SRV1` ref versions, single-head MVCC
  refs, and orthogonal `mutation`, `merge`, `history`, and `durability` modes.
- `recipe.md` and `annotation.md`: `SRR1` streaming recipes and `SRA1`
  path-scoped detached annotations.
- `profiles.md` and `materialiser.md`: `portable` / `permissive` profiles,
  reversible `%XX` escaping, sibling-staged views (including sparse `paths`),
  streaming ingest, and flat stat caches.
- `errors.md`: closed `snake_case` `.code` tables for `StoreError`,
  `FormatError`, and `cbor.CodecError`.
