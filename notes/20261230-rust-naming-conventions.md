# Rust naming conventions

Status: active design record, 2026-12-30. Companion to
[20261230-python-naming-conventions.md](20261230-python-naming-conventions.md),
[20261229-rust-architecture-and-performance.md](20261229-rust-architecture-and-performance.md),
[20261023-core-vocabulary.md](20261023-core-vocabulary.md), and
[20261230-rust-strongroom-plan.md](archive/20261230-rust-strongroom-plan.md).

Follows RFC 430 and the Rust API Guidelines so crates under `packages/rust/` read like
standard Rust while sharing one domain vocabulary across wire formats, specs, and the
Python bindings.

## Crates, modules, features, and casing

| Item | Convention | Example |
| --- | --- | --- |
| Published crate (`Cargo.toml` name) | `livery-<domain>` | `livery-cbor`, `livery-os`, `livery-strongroom` |
| Library import path | `livery_<domain>` | `use livery_cbor::{Reader, Writer};` |
| Types, traits, enum variants | `PascalCase` | `CodecError`, `MapKind::Refs`, `MadeRung::Clone` |
| Functions, methods, fields, locals | `snake_case` | `read_exact_at`, `bytes_written`, `linux_libc` |
| Constants and statics | `SCREAMING_SNAKE_CASE` | `MAX_DEPTH`, `ALL_HOSTS`, `UTC_TIMESTAMP_LEN` |
| Cargo features, CLI flags, TOML keys | `kebab-case` | `blake3`, `--no-default-features` |
| CBOR / JSON wire keys and `.code()` strings | `snake_case` | `"lock_timeout"`, `"map_key_not_text"` |

Model closed tag and mode sets as `Copy` enums with `PascalCase` variants, a
`pub const fn as_str(self) -> &'static str` method, and a `Display` impl delegating to
`as_str`.

## Domain vocabulary

| Concept | Canonical Rust name | Avoid | Notes |
| --- | --- | --- | --- |
| Directory / store format version | `layout: u64` (`1`) | `version`, `schema_id` | Multi-file tree version such as `strongroom.cbor`. |
| Single-file envelope version | `schema: u64` (`1`) | `version`, `schema_id` | Single-file format version such as `state.cbor` or `pointer.cbor`. |
| Closed variant discriminant | `kind` / `*Kind` | `type`, `schema_id`, `version` | `ItemKind`, `EntryKind`, `MapKind`, `DirKind`, `SegmentKind`, `SubjectKind`, `FormatErrorKind`. |
| Hash algorithm | `Algorithm` / `algorithm` | `alg`, `DigestAlg`, `hash_alg` | Variants: `Sha256`, `Blake3` (`"sha256"`, `"blake3"`). |
| Content-addressed digest | `Digest` / `digest` | `hash`, `oid`, `checksum` | Wire `bstr(32)`; text `"<algorithm>:<64hex>"`. Reserve `hash` for `Hash`. |
| Cryptographic signature | `signature` | `sig` | Wire `bstr(64)` for Ed25519 signatures. |
| Signing key identifier | `key_id` | `kid` | Matches `keys.cbor` and `pointer.cbor`. |
| Target host triple | `Host` / `host` | `target`, `triple` | One of the 8 canonical Livery host keys (for example `"macos-arm64"`). |
| OS family | `Platform` / `platform` | `system`, `os_name`, `os` | `Linux`, `Macos`, `Windows`. |
| CPU architecture | `Arch` / `arch` | `machine`, `arch_name` | `Arm64`, `X64`. |
| Linux C runtime ABI | `LinuxLibc` / `linux_libc` | `libc`, `abi` | `Option<LinuxLibc>` (`Glibc`, `Musl` on Linux; `None` elsewhere). |
| Env-var namespace prefix | `env_prefix` | `prefix` | For example `"TOOLROOM"` resolves `TOOLROOM_HOST` and `TOOLROOM_DATA_DIR`. |
| Single filesystem path | `path` | `file`, `filepath` | Use `staging_path` / `target_path` on atomic staging handles. |
| Two-path operation | `src`, `dst` | `from`/`to`, `source`/`dest` | Applies to `replace_atomic`, `clone_file`, `clone_tree`, and `OsError::IoPair`. |
| Atomic staging paths | `staging_path`, `target_path` | `tmp_path`, `dest_path` | Paired accessors on `AtomicFile` and `AtomicDir`. |
| Store / checkout / workspace root | `root` | `base`, `home`, `top` | `root` for directory roots; `path` for a handle's location. |
| Mutability flag | `writable: bool` | `writeable`, `readonly` | Spell without `e` everywhere. |
| Flush durability policy | `Durability` / `durability` | `sync`, `fsync` | `Durability::Os`, `Durability::Full`. |
| Materialisation tier achieved | `MadeRung` | `rung_name`, `strategy` | `MadeRung::Clone`, `MadeRung::Hardlink`, `MadeRung::Copy`. |
| RFC 3339 UTC timestamp | `UtcTimestamp` | `Timestamp`, `datetime` | Exact 20-byte ASCII `YYYY-MM-DDTHH:MM:SSZ`. Name fields `*_at` or `expires`. |
| Integer wire timestamps | `*_ns`, `*_ms`, `*_us`, `*_secs` | bare `timestamp`, `at`, `epoch` | Always suffix integer timestamps with their unit (`at_ns`, `epoch_ns`, `unix_secs`). |
| Timeouts, backoffs, TTLs | `timeout`, `stale_after`, `initial_backoff`, `max_backoff` | `*_secs`, `*_ms` | No unit suffix in API names; use `std::time::Duration`. |
| Maintenance / transfer outcome | `*Report` | `*Result`, `*Summary` | `SweepReport`, `CompactReport`, `ScrubReport`, `ImportReport`. |
| Action counters | `*Stats` | `*Counts`, `*Metrics` | Counters returned alongside an action, such as `ViewStats`. |
| Read-only inspection snapshot | `*Status` | `*State`, `*Info` | Point-in-time read-only state, such as `ViewStatus`. |

## Constructors, options, getters, lengths, and conversions

| Pattern | Convention | Example |
| --- | --- | --- |
| Primary constructor | `Type::new(...)` | `Reader::new(buf)`, `Writer::new(&mut out)` |
| Preallocated constructor | `Type::with_capacity(n)` | `Map::with_capacity(cap)` |
| Fallible text parser | `Type::parse(&str) -> Result<Self>` plus `FromStr` | `Host::parse("macos-arm64")`, `UtcTimestamp::parse(s)` |
| Byte / component constructors | `from_bytes(&[u8])`, `from_parts(...)` | `UtcTimestamp::from_bytes(raw)`, `Host::from_parts(platform, arch, libc)` |
| Discovery / clock | `detect()`, `now()` | `Host::detect()`, `Host::detect_with_override(env_prefix)`, `UtcTimestamp::now()` |
| Store lifecycle constructors | `open(path, &opts)`, `create(path, &opts)` | `Store::open(root, &StoreOptions::default())` |
| Kani / `const` helpers | `pub(crate)` `*_opt` / `*_const` | `Host::parse_opt`, `Host::classify_parts`, `UtcTimestamp::parse_bytes_const` |
| Convenience functions | Return the domain type; avoid redundant `validate_*` | `current_host() -> Result<Host>`, `utc_now() -> Result<UtcTimestamp>` |
| Configuration options | `#[non_exhaustive]` `*Options` struct implementing `Default` | `LockOptions`, `CloneOptions`, `StoreOptions`, `SweepOptions`, `CompactOptions` |
| Field / state getters | Zero-arg methods without `get_` | `reader.offset()`, `host.platform()`, `ts.year()`, `err.code()`, `view.path()` |
| Keyed lookup | `get(key)` | `map.get(key)`, `store.get(digest)` |
| Length and emptiness | `len(&self) -> usize \| u64` paired with `is_empty(&self) -> bool` | Always implement both together |
| Borrowed conversions | `as_str(&self) -> &str`, `as_bytes(&self) -> &[u8]`, `as_path(&self) -> &Path` | Paired with `Display`, `AsRef`, and `Borrow` where appropriate |
| Owned / numeric conversions | `into_bytes(self)`, `to_unix_secs(self) -> i64` | Follow RFC 430 `as_` / `to_` / `into_` cost prefixes |
| Zero-copy borrowed views | `*Ref<'a>` | `TreeRef<'a>`, `ProllyNodeRef<'a>` |
| Path parameters and returns | `impl AsRef<Path>` in; `&Path` / `PathBuf` out | `fn open_readonly_shared(path: impl AsRef<Path>)` |
| Buffer parameters and returns | `&[u8]` in; `&mut [u8]` / `&mut Vec<u8>` for `*_into` / `*_into_slice`; `&'a [u8]` or `Vec<u8>` out | `encode_into(value, &mut out)`, `encode_into_slice(value, &mut buf)` |

## Streaming cursors

Reserve `remaining` strictly for remaining element or entry counts:

- `offset(&self) -> usize`: current byte position in the backing buffer.
- `bytes_written(&self) -> usize`: bytes emitted so far by a writer.
- `remaining_bytes(&self) -> &'a [u8]`: unconsumed byte slice on byte cursors
  (`Reader`, `WalkReader`).
- `remaining(&self) -> u64`: remaining element or entry count on container cursors
  (`ArrayReader`, `MapReader`, `ArrayWriter`, `MapWriter`).
- `bounded_capacity`: safe preallocation hint capped by remaining input bytes (on
  `ArrayReader::bounded_capacity()`, `MapReader::bounded_capacity()`, and
  `Token::{Array, Map}::bounded_capacity`).
- `MapReader::next_key`: canonical UTF-8 map key cursor (matching `next_entry`,
  `next_item`, and `next_token`).

## Resource lifecycles and deletion verbs

Reserve `drop(x)` strictly for freeing an in-memory handle. Never name a method that
deletes persisted state `drop*`.

| Resource category | Methods and `Drop` contract |
| --- | --- |
| In-memory codecs and cursors (`Reader`, `Writer`, `Array*`, `Map*`, `ConstWriter`) | `finish(self)` (`finish_len`, `finish_array`) |
| Staged atomic transactions (`AtomicFile`, `AtomicDir`, `WriteBatch`) | `commit(self)` (`commit_if_absent`, `commit_new`, `commit_replace`, `commit_refs`) and `abort(self)`; uncommitted `Drop` rolls back |
| Cross-process locks (`LockFile`) | `acquire(path, &opts)` and `release(self)`; `Drop` releases if still owned |
| Open OS / store handles (`SharedFile`, `ObjectReader`, `Store`, `View`) | `drop(handle)` frees the handle without deleting files |
| Delete persisted object, entry, checkout, or store | `remove` (`remove_sealed_all`, `Store::remove`, `View::remove`, `WriteBatch::remove_ref`, `Map::remove`, `Tier::remove`). Keep `unlink_retry` only for the low-level single-file OS unlink primitive. |
| Reclaim recoverable local cache copies | `Store::evict(digest, EvictScope)` |
| Permanent physical purge with tombstone | `Store::erase(digest)` |
| Garbage collection and repacking | `Store::sweep(...)` (prune unreachable) and `Store::compact(...)` (repack live) |

## Errors and diagnostics

- Name each crate's primary error enum `<Domain>Error`: `CodecError`, `OsError`,
  `StoreError`, and `ToolroomError`.
- Mark error enums `#[non_exhaustive]`, implement `Display` and `std::error::Error`,
  and expose `pub const fn code(&self) -> &'static str` returning a closed `snake_case`
  code mapped 1:1 to variants.
- Preserve lower-layer `.code()` values when wrapping errors across crate boundaries
  (for example `"lock_timeout"`, never `"store_busy"`, alongside `"invalid_path"`,
  `"invalid_utf8"`, `"truncated"`, and `"trailing_bytes"`).
- Render descriptive, data-tailored English messages in `Display` naming the offending
  value, path, key, or offset.
- Standard variant field names:
  - Mismatches: `{ expected, actual }` (plus `offset` when applicable; never mix
    `found`, `wanted`, or `left`).
  - Buffer capacity errors: `{ needed, capacity }`.
  - Configured limit errors: `{ limit }`.
  - Byte positions: `offset`.
  - OS I/O errors: `{ op, path, source }` (single path) and
    `{ op, src, dst, source }` (two paths).

## Example

```rust
let host = Host::from_parts("linux", "arm64", Some(LinuxLibc::Musl))?;
let lock = LockFile::acquire(path, &LockOptions::default())?;
let ts = UtcTimestamp::parse("2026-12-30T21:58:18Z")?;
assert_eq!(ts.as_str(), "2026-12-30T21:58:18Z");
assert_eq!(ts.to_unix_secs(), 1_798_667_898);
if !array_reader.is_empty() && array_reader.len() > 0 {
    let _rem_items: u64 = array_reader.remaining();
    let _rem_bytes: &[u8] = reader.remaining_bytes();
}
let _ = lock.release()?;
```
