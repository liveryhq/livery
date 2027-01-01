# Python naming conventions

Status: active design record, 2026-12-30. Companion to
[20261230-rust-naming-conventions.md](20261230-rust-naming-conventions.md),
[20261229-rust-architecture-and-performance.md](20261229-rust-architecture-and-performance.md),
and [20261023-core-vocabulary.md](20261023-core-vocabulary.md).

Follows PEP 8, the Python standard library, and `typeshed` so pure-Python packages and
`maturin` wrappers under `packages/python/` feel native to Python callers while sharing
one domain vocabulary with the Rust crates and wire formats.

## Distributions, namespace modules, `maturin` layout, and casing

| Item | Convention | Example |
| --- | --- | --- |
| Distribution (`pyproject.toml` name) | `livery-<domain>` | `livery-cbor`, `livery-os`, `livery-strongroom` |
| Import path | PEP 420 namespace `livery.<domain>` (never create `livery/__init__.py`) | `import livery.cbor as cbor` |
| Native PyO3 extension | `livery.<domain>._native` (`gil_used = false`), paired with `_native.pyi` and `_errors.py` | `livery/cbor/_native.pyi` |
| Classes, protocols, type aliases | `PascalCase` | `CodecError`, `ReadableBuffer`, `HostKey` |
| Closed tag / mode sets | Lowercase `Literal[...]` `TypeAlias` (no `enum.Enum`) | `Durability = Literal["os", "full"]` |
| Domain values with invariants | `@final` frozen `#[pyclass(..., frozen)]` class | `Raw`, `Host`, `UtcTimestamp`, `Digest` |
| Functions, methods, properties, kwargs | `snake_case` | `read_exact_at`, `bytes_written`, `linux_libc` |
| Module constants | `SCREAMING_SNAKE_CASE` | `MAX_DEPTH`, `ALL_HOSTS`, `UTC_TIMESTAMP_LEN` |
| CLI flags and TOML keys | `kebab-case` | `--env-prefix`, `rust-version` |
| CBOR / JSON wire keys and `.code` strings | `snake_case` | `"lock_timeout"`, `"map_key_not_text"` |

Use `Literal[...]` aliases for lightweight string tags and mode options so callers avoid
importing `enum.Enum` or unwrapping `.value`. Reserve frozen classes for objects that
enforce invariants, own resources, or expose behavior.

## Domain vocabulary

| Concept | Canonical Python name | Avoid | Notes |
| --- | --- | --- | --- |
| Directory / store format version | `layout: int` (`1`) | `version`, `schema_id` | Multi-file tree version such as `strongroom.cbor`. |
| Single-file envelope version | `schema: int` (`1`) | `version`, `schema_id` | Single-file format version such as `state.cbor` or `pointer.cbor`. |
| Closed variant discriminant | `kind` / `*Kind` | `type`, `schema_id`, `version` | `ItemKind`, `EntryKind`, `MapKind`, `DirKind`, `SegmentKind`, `SubjectKind`. |
| Hash algorithm | `Algorithm` / `algorithm` | `alg`, `DigestAlg`, `hash_alg` | `Literal["sha256", "blake3"]`. |
| Content-addressed digest | `Digest` / `digest` | `hash`, `oid`, `checksum` | `str(d)` is `"<algorithm>:<64hex>"`; `bytes(d)` is 32 raw bytes. Reserve `hash` for `__hash__`. |
| Cryptographic signature | `signature: bytes` | `sig` | 64-byte Ed25519 signature. |
| Signing key identifier | `key_id: str` | `kid` | Matches `keys.cbor` and `pointer.cbor`. |
| Target host triple | `Host` / `HostKey` / `host` | `target`, `triple` | One of the 8 canonical Livery host keys (for example `"macos-arm64"`). |
| OS family | `platform: PlatformName` | `system`, `os_name`, `os` | `Literal["linux", "macos", "windows"]`. |
| CPU architecture | `arch: ArchName` | `machine`, `arch_name` | `Literal["arm64", "x64"]`. |
| Linux C runtime ABI | `linux_libc: LinuxLibcName \| None` | `libc`, `abi` | `Literal["glibc", "musl"] \| None` (`None` off Linux). |
| Env-var namespace prefix | `env_prefix: str \| None` | `prefix` | For example `"TOOLROOM"` resolves `TOOLROOM_HOST` and `TOOLROOM_DATA_DIR`. |
| Single filesystem path | `path: PathLike` | `file`, `filepath` | Use `staging_path` / `target_path` on atomic staging handles. |
| Two-path operation | `src`, `dst` | `from`/`to`, `source`/`dest` | Applies to `replace_atomic`, `clone_file`, and `clone_tree`. |
| Atomic staging paths | `staging_path`, `target_path` | `tmp_path`, `dest_path` | `@property` values returning `pathlib.Path`. |
| Store / checkout / workspace root | `root: PathLike` | `base`, `home`, `top` | `root` for directory roots; `path` for a handle's location. |
| Mutability flag | `writable: bool` | `writeable`, `readonly` | Spell without `e` everywhere (also `WritableBuffer`). |
| Flush durability policy | `Durability` / `durability` | `sync`, `fsync` | `Literal["os", "full"]`. |
| Materialisation tier achieved | `MadeRung` | `rung_name`, `strategy` | `Literal["clone", "hardlink", "copy"]`. |
| RFC 3339 UTC timestamp | `UtcTimestamp` | `Timestamp`, `datetime` | Exact 20-byte ASCII `YYYY-MM-DDTHH:MM:SSZ`. Name fields `*_at` or `expires`. |
| Integer wire timestamps | `*_ns`, `*_ms`, `*_us`, `*_secs` | bare `timestamp`, `at`, `epoch` | Always suffix integer timestamps with their unit (`at_ns`, `epoch_ns`, `unix_secs`). |
| Timeouts, backoffs, TTLs | `timeout`, `stale_after`, `initial_backoff`, `max_backoff` | `*_secs`, `*_ms` | No unit suffix in kwarg names; always `float` seconds. |
| Maintenance / transfer outcome | `*Report` | `*Result`, `*Summary` | `SweepReport`, `CompactReport`, `ScrubReport`, `ImportReport`. |
| Action counters | `*Stats` | `*Counts`, `*Metrics` | Counters returned alongside an action, such as `ViewStats`. |
| Read-only inspection snapshot | `*Status` | `*State`, `*Info` | Point-in-time read-only state, such as `ViewStatus`. |

## Constructors, options, properties, lengths, and dunder protocols

| Pattern | Convention | Example |
| --- | --- | --- |
| Primary constructor | `Type(...)` (`__new__` or `__init__`) | `Reader(data)`, `Writer()`, `UtcTimestamp("2026-12-30T21:58:18Z")` |
| Fallible parser / alternate constructors | `@staticmethod` / `@classmethod` `parse`, `from_bytes`, `from_parts`, `from_unix_secs` | `Host.parse(key)`, `Host.from_parts(platform, arch, linux_libc=None)` |
| Discovery / clock | `Host.detect(*, env_prefix=None)`, `UtcTimestamp.now()` | Avoid redundant `validate_*` helpers; any module helper returns the domain class (`Host`, `UtcTimestamp`), never raw `str` |
| Store lifecycle constructors | `Store.open(path, ...)`, `Store.create(path, ...)` | Match Rust factory verbs |
| Options | Keyword-only parameters (`*`) directly on the callable | `def atomic_write(path, data, *, durability: Durability = "os") -> None`; no `*Options` classes |
| Field and state getters | `@property` attributes | `reader.offset`, `host.platform`, `ts.year`, `ts.unix_secs`, `err.code`, `view.path`, `handle.closed`, `lock.released` |
| Keyed lookup | `get(key)` | `map.get(key)`, `store.get(digest)` |
| Length and emptiness | `__len__(self) -> int` (`len(x)` and `len(x) == 0`) | Never expose `.len`, `.length`, or `.is_empty` properties on types implementing `__len__` |
| String conversion | `str(x)` (`__str__`) | Do not add Rust-style `.as_str()` methods |
| Byte conversion | `bytes(x)` (`__bytes__`) | Do not add Rust-style `.as_bytes()` methods |
| Lossless integer conversion | `int(x)` (`__int__`) when lossless and unambiguous | `int(ts)` returns `unix_secs` |
| Multi-representation properties | `uuid.UUID`-style `@property` accessors | `str(digest)` (`"<algorithm>:<64hex>"`), `bytes(digest)` (32 bytes), `digest.hex`, `digest.algorithm` |
| Standard value dunders | `__repr__`, `__eq__`, `__ne__`, `__hash__`, `__reduce__` | Preserve value equality, hashing, and `pickle` round-trips |
| Paths | `PathLike` (`str \| os.PathLike[str]`) in; `pathlib.Path` out | Implement `__fspath__` on path-like domain objects |
| Read-only buffers | `ReadableBuffer = bytes \| bytearray \| memoryview[int]` | Input to encoders, decoders, writers, and lock tokens |
| Mutable buffers | `WritableBuffer = bytearray \| memoryview[int]` (no `e`) | Output target for `encode_into`, `finish_into`, and `read_into_at` |

## Streaming cursors

Reserve `remaining` strictly for remaining element or entry counts:

- `offset: int`: `@property` for current byte position in the backing buffer.
- `bytes_written: int`: `@property` for bytes emitted so far by a writer.
- `remaining_bytes: bytes`: `@property` for unconsumed bytes on `Reader`.
- `remaining: int`: `@property` for remaining element or entry count on `ArrayReader`,
  `MapReader`, `ArrayWriter`, and `MapWriter` (paired with `len(cursor)` via `__len__`).
- `MapReader.next_key() -> str | None`: reads and validates the next canonical UTF-8 map
  key.

## Context managers, lifecycles, and deletion verbs

| Resource category | Methods, context manager, and state property |
| --- | --- |
| In-memory codecs and cursors (`Reader`, `Writer`, `Array*`, `Map*`, `ConstWriter`) | `finish()` (`finish_raw`, `finish_into`) and `with` context manager |
| Staged atomic transactions (`AtomicFile`, `AtomicDir`, `WriteBatch`) | `commit(...)` (`commit_if_absent`, `commit_new`, `commit_replace`, `commit_refs`) and `abort()`, `with` commits on clean exit and aborts on exception, plus `.closed: bool` |
| Cross-process locks (`LockFile`) | `acquire(path, ...)` and `release()`, `with` releases on exit, plus `.released: bool` |
| Open OS / store handles (`SharedFile`, `ObjectReader`, `Store`, `View`) | `close()`, `with` closes on exit, plus `.closed: bool` where an OS file handle is held |
| Delete persisted object, entry, checkout, or store | `remove` (`remove_sealed_all`, `store.remove()`, `view.remove()`, `batch.remove_ref()`, `map.remove()`, `tier.remove()`). Keep `unlink_retry` only for the low-level single-file OS unlink primitive. |
| Reclaim recoverable local cache copies | `store.evict(digest, scope=...)` |
| Permanent physical purge with tombstone | `store.erase(digest)` |
| Garbage collection and repacking | `store.sweep(...)` (prune unreachable) and `store.compact(...)` (repack live) |

## Exceptions and diagnostics

- Subclass the native Python exception matching the error domain:
  - `CodecError(ValueError)`
  - `OsError(OSError)` (populating `.errno`, `.filename`, and `.filename2`)
  - `StoreError(Exception)` and `ToolroomError(Exception)`
- Expose `.code: ErrorCode` typed as a closed lowercase `Literal[...]` `TypeAlias`.
- Preserve lower-layer `.code` values when errors cross package boundaries (for example
  `"lock_timeout"`, never `"store_busy"`, alongside `"invalid_path"`, `"invalid_utf8"`,
  `"truncated"`, and `"trailing_bytes"`).
- Implement `__reduce__` so `.code` and structured attributes survive `pickle`
  round-trips.
- Keep descriptive, data-tailored English messages in `str(err)` naming the offending
  value, path, key, or offset.

## Example

```python
host = Host.from_parts("linux", "arm64", linux_libc="musl")
with LockFile.acquire(path, timeout=5.0, stale_after=30.0) as lock:
    ts = UtcTimestamp.parse("2026-12-30T21:58:18Z")
    assert str(ts) == "2026-12-30T21:58:18Z"
    assert bytes(ts) == b"2026-12-30T21:58:18Z"
    assert int(ts) == 1_798_667_898
    assert not lock.released
if len(array_reader) > 0:
    rem_items: int = array_reader.remaining
    rem_bytes: bytes = reader.remaining_bytes
```
