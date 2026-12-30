# Structured Error Codes

Every Strongroom and CBOR exception carries a closed `snake_case` `.code: str`
attribute mapping 1:1 to Rust error enum variants (`StoreError`,
`FormatErrorKind`, and `livery_cbor::CodecError`).

Structured `.code` **never** replaces or shortens the human-readable English
diagnostic: every raised error carries a data-tailored message naming the
offending field, path, key, or byte offset, what was found, and what was
expected. Tests and golden vectors assert `.code` and non-empty `str(err)`
instead of matching English prose regexes.

## `StoreError` codes

| Python class | `.code` | Meaning |
| --- | --- | --- |
| `StoreError` | `store_error` | Base store refusal |
| `ManifestError` | `manifest_error` | Missing, malformed, or mismatched `strongroom.cbor` |
| `IntegrityError` | `digest_mismatch` | Bytes or CRC32C do not match their digest/checksum |
| `MissingObject` | `object_missing` | Object digest is not present in the store |
| `ErasedObject` | `object_erased` | Object was physically erased (tombstone present) |
| `UnknownNamespace` | `unknown_namespace` | Namespace was not declared when opening the store |
| `RefConflict` | `ref_conflict` | Compare-and-swap lost or ref is not in conflict |
| `WriteOnceRefused` | `write_once_refused` | Write-once ref already names a different digest |
| `NotFastForward` | `not_fast_forward` | Monotone ref target does not descend from current head |
| `LockTimeout` | `store_busy` | Live lock was not released before timeout |
| `RefProtected` | `ref_protected` | Namespace mutation mode forbids dropping the ref |
| `FormatError` | `invalid_format` | Encoded bytes or arguments violate a format spec (refined below) |
| `Unreachable` | `source_unavailable` | Remote tier failed to answer for an object |
| `PolicyDenied` | `policy_denied` | Remote tier rejected access (HTTP 401/403/451) |

## `FormatError` sub-codes (`FormatErrorKind`)

| `.code` | Meaning |
| --- | --- |
| `bad_magic` | Missing or wrong format magic tag |
| `compression_error` | Zstd compression/decompression or dictionary training failure |
| `dirty_view` | Materialised view contains uncollected local modifications |
| `duplicate_entry` | Duplicate entry, digest, parent, or annotation key |
| `empty_collection` | Required non-empty array, map, or subject value is empty |
| `empty_recipe` | `SRR1` recipe contains no segments |
| `forbidden_char` | Name or prefix contains a character forbidden by the profile |
| `invalid_cbor` | Embedded CBOR payload failed deterministic decoding |
| `invalid_chunk_size` | Fixed or FastCDC chunker parameters are invalid |
| `invalid_digest` | Digest is wrong length, wrong type, non-hex, or mismatched |
| `invalid_escape` | `%XX` escape sequence is truncated, lowercase, or forbidden |
| `invalid_format` | Default structural/type mismatch against format schema |
| `invalid_key` | Unexpected, missing, empty, or wrong-typed map/ref/header key |
| `invalid_name` | Empty, `.`, `..`, or otherwise malformed entry name |
| `invalid_path` | Path is absolute, escapes root, contains `..`, or is not a directory |
| `invalid_policy` | Namespace or storage policy field value is invalid |
| `invalid_timestamp` | Timestamp does not match exact 20-byte `YYYY-MM-DDTHH:MM:SSZ` |
| `invalid_utf8` | Non-UTF-8 bytes or lone UTF-16 surrogates in text or entry name |
| `max_depth` | Pack delta reference chain exceeded depth limit |
| `merge_conflict` | Unresolvable 3-way merge conflict in `ProllyMap` |
| `missing_annotation` | Required annotation key missing from tree entry |
| `missing_node` | Referenced `SRP1` prolly node not found in block store |
| `missing_ref_target` | Pack dict/delta `ref_digest` missing or unresolvable |
| `name_too_long` | Entry name exceeds 255 UTF-8 bytes (including post-`%XX` escaping) |
| `not_nfc` | Text or name is not in Unicode NFC normalization form |
| `out_of_range` | Integer or size parameter falls outside allowed bounds |
| `reserved_name` | Entry name collides with a Windows reserved device name |
| `size_mismatch` | Declared count, byte total, or decoded size disagrees with payload |
| `symlink_escape` | Symlink target escapes the view root after real-path resolution |
| `trailer_mismatch` | Pack, idx, or midx trailer digest mismatch |
| `trailing_bytes` | Unconsumed bytes follow the end of a pack body |
| `truncated` | Input ended before the header, record, or payload completed |
| `unknown_algorithm` | Unrecognized or mismatched hash algorithm name |
| `unknown_encoding` | Unrecognized pack entry encoding byte |
| `unknown_kind` | Unrecognized tree entry, subject, recipe segment, or prolly schema kind |
| `unknown_profile` | Unrecognized filesystem profile name |
| `unresolved_conflict` | Operation refused because tree contains unresolved conflict entries |
| `unsorted_entries` | Entries, keys, candidates, fanout, or paths are not strictly sorted |
| `unsupported_flags` | Non-zero or unsupported binary header/row flags |
| `unsupported_layout` | Root manifest `layout` value is unsupported |
| `view_exists` | Materialisation destination already exists |
| `view_mismatch` | `.strongroom-view` `view_id` does not match expected view |
| `view_missing` | View marker file or recorded view entry is absent |
| `wrong_arity` | CBOR array length does not match schema requirement |

## `cbor.CodecError` codes

Matches `livery_cbor::CodecError::code()` in `packages/rust/cbor/src/error.rs`:

| `.code` | Rust variant | Meaning |
| --- | --- | --- |
| `not_shortest_form` | `NotShortestForm` | Integer/length argument uses more bytes than required |
| `indefinite_length` | `IndefiniteLength` | Indefinite-length header or standalone break byte (`0xff`) |
| `reserved_additional_info` | `ReservedAdditionalInfo` | Additional info 28, 29, 30, or invalid 31 |
| `tag_refused` | `TagRefused` | CBOR tag (major type 6) refused |
| `simple_value_refused` | `SimpleValueRefused` | Simple value other than `false`, `true`, or `null` |
| `float_not_shortest` | `FloatNotShortest` | IEEE 754 float has a shorter exact representation |
| `non_canonical_nan` | `NonCanonicalNan` | `NaN` bit pattern other than `f97e00` |
| `map_key_not_text` | `MapKeyNotText` | Map key is not a text string (major type 3) |
| `map_keys_not_sorted` | `MapKeysNotSorted` | Map key precedes previous key in canonical byte order |
| `duplicate_map_key` | `DuplicateMapKey` | Map contains a duplicate text key |
| `invalid_utf8` | `InvalidUtf8` | Text payload contains invalid UTF-8 |
| `truncated` | `Truncated` | Input ended before item or declared payload completed |
| `trailing_bytes` | `TrailingBytes` | Unconsumed bytes follow top-level item |
| `integer_out_of_range` | `IntegerOutOfRange` | Integer outside `-2^64 ..= 2^64 - 1` |
| `max_depth_exceeded` | `MaxDepthExceeded` | Container nesting exceeds `MAX_DEPTH` |
| `unsupported_type` | (Python encoder only) | Python value type is outside the deterministic subset |

Rust's streaming and slice APIs also define `unexpected_kind`, `integer_narrowing`,
`container_length_mismatch`, `length_overflow`, `buffer_too_small`, and
`unexpected_byte_length` for typed reads/writes.
