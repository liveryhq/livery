# Structured Error Codes

Every Strongroom error carries a closed `snake_case` `.code() -> &'static str`
mapping 1:1 to `StoreError` and `FormatErrorKind` variants (and preserving lower
layer `.code()` strings from [cbor.md](../../cbor/spec/cbor.md) and `livery-os`
when wrapping across crate boundaries).

Structured `.code()` never replaces or shortens the human-readable English
diagnostic: every error carries a data-tailored message naming the offending
field, path, key, or byte offset, what was found, and what was expected. Tests
and golden vectors assert `.code()` and non-empty `Display` output instead of
matching English prose regexes.

## `StoreError` codes

| Variant | `.code()` | Meaning |
| --- | --- | --- |
| `Store` | `store_error` | Base store or OS I/O refusal |
| `Manifest` | `manifest_error` | Missing, malformed, or mismatched `strongroom.cbor` |
| `Integrity` | `digest_mismatch` | Bytes or CRC32C do not match their digest/checksum |
| `MissingObject` | `object_missing` | Object digest is not present in the store |
| `ErasedObject` | `object_erased` | Object was physically erased (tombstone present) |
| `UnknownNamespace` | `unknown_namespace` | Namespace was not declared when opening the store |
| `RefConflict` | `ref_conflict` | Compare-and-swap lost or ref is in unresolved conflict |
| `WriteOnceRefused` | `write_once_refused` | Write-once ref already names a different `(digest, meta)` |
| `NotFastForward` | `not_fast_forward` | Monotone ref target does not descend from current head |
| `LockTimeout` | `lock_timeout` | Live lock was not released before timeout |
| `RefProtected` | `ref_protected` | Namespace mutation mode forbids removing the ref |
| `Format` | `<FormatErrorKind::code>` | Encoded bytes or arguments violate a format spec (refined below) |
| `Unreachable` | `source_unavailable` | Remote tier failed to answer for an object |
| `PolicyDenied` | `policy_denied` | Remote tier rejected access (HTTP 401/403/451) |

## `FormatErrorKind` sub-codes

| `.code()` | Meaning |
| --- | --- |
| `bad_magic` | Missing or wrong format magic tag |
| `compression_error` | Zstd compression/decompression or dictionary training failure |
| `dirty_view` | Materialised view contains uncollected local modifications |
| `duplicate_entry` | Duplicate entry, digest, parent, candidate, or annotation key |
| `empty_collection` | Required non-empty array, candidate list, metadata map, or subject value is empty |
| `empty_recipe` | `SRR1` recipe contains no segments |
| `forbidden_char` | Name or prefix contains a character forbidden by the profile |
| `invalid_cbor` | Embedded CBOR payload failed deterministic decoding |
| `invalid_chunk_size` | Fixed or FastCDC chunker parameters are invalid |
| `invalid_digest` | Digest is wrong length, wrong type, non-hex, or mismatched |
| `invalid_escape` | `%XX` escape sequence is truncated, lowercase, or forbidden |
| `invalid_format` | Default structural/type mismatch against format schema |
| `invalid_key` | Unknown, missing, empty, or wrong-typed map/ref/header key |
| `invalid_name` | Empty, `.`, `..`, or otherwise malformed entry name, or a directory to collect has names that cannot be stored |
| `invalid_path` | Path is absolute, escapes root, contains `..`, or is not a directory |
| `invalid_policy` | Namespace or storage policy field value is invalid (including non-empty `meta` under `map-union`) |
| `invalid_utf8` | Non-UTF-8 bytes or lone UTF-16 surrogates in text or entry name |
| `max_depth` | Pack delta reference chain, directory tree, recipe span chain, or nested map exceeded its depth limit |
| `merge_conflict` | Unresolvable 3-way merge conflict in `ProllyMap` |
| `missing_annotation` | Required annotation key missing from tree entry |
| `missing_node` | Referenced `SRP1` prolly node not found in block store |
| `missing_ref_target` | Pack dict/delta `ref_digest` missing or unresolvable |
| `name_too_long` | Entry name exceeds 255 UTF-8 bytes (including post-`%XX` escaping) |
| `not_nfc` | Text or name is not in Unicode `16.0.0` NFC normalization form |
| `out_of_range` | Integer or size parameter falls outside allowed bounds |
| `reserved_name` | Entry name collides with a Windows reserved device name, or, at the root of a view, with the view marker or the staging prefix |
| `size_mismatch` | Declared count, byte total, or decoded size disagrees with payload |
| `symlink_escape` | Symlink target escapes the view root after real-path resolution |
| `too_many_entries` | A result has more entries than the caller allowed |
| `trailer_mismatch` | Pack, idx, midx, or dag trailer digest mismatch |
| `trailing_bytes` | Unconsumed bytes follow the end of a pack or index body |
| `truncated` | Input ended before the header, record, or payload completed |
| `unknown_algorithm` | Unrecognized or mismatched hash algorithm name |
| `unknown_encoding` | Unrecognized pack entry encoding byte |
| `unknown_kind` | Unrecognized tree entry, subject, recipe segment, or prolly `map_kind` |
| `unknown_profile` | Unrecognized filesystem profile name |
| `unresolved_conflict` | Operation refused because tree contains unresolved conflict entries |
| `unsorted_entries` | Entries, keys, candidates, fanout, or paths are not strictly sorted |
| `unsupported_flags` | Non-zero or unsupported binary header/row flags |
| `unsupported_layout` | Root manifest `layout` value is unsupported |
| `view_exists` | Materialisation destination already exists |
| `view_mismatch` | `.strongroom-view` `view_id` does not match expected view, or the directory is a copy of a view that is still in place |
| `view_missing` | View marker file or recorded view entry is absent |
| `wrong_arity` | CBOR array length does not match schema requirement |
