# Structured errors and closed error codes

Every failure raised by `livery.toolroom` inherits from `ToolroomError`
and carries a closed `snake_case` machine-readable `code` alongside a
human-readable English message tailored with the failing input, value,
and remediation.

## Base contract (`ToolroomError`)

```python
class ToolroomError(Exception):
    CODES: ClassVar[tuple[str, ...]] = ()
    _VALID_CODES: ClassVar[frozenset[str]] = frozenset()
    code: str

    def __init__(self, message: str, *, code: str) -> None: ...
```

- `code` is a closed `snake_case` string drawn from the subclass's
  `CODES` tuple.
- When a subclass defines `CODES`, `__init_subclass__` freezes
  `_VALID_CODES = frozenset(cls.CODES)`. Constructing an instance with a
  `code` outside `_VALID_CODES` raises `ValueError`.
- Programmatic callers, tests, and cross-language ports MUST match on
  `code`, never on human message prose.
- Messages stay rich, data-tailored English naming the tool, file,
  field, URL, digest, or remediation action.

### Mapping to Rust error enums

Each `ToolroomError` subclass maps 1:1 to a Rust enum (or tagged error
variant group), and each string in its `CODES` tuple maps 1:1 to a
`PascalCase` variant on that enum. For example:

- `TableError(code="missing_config")` <-> `TableError::MissingConfig`
- `StoreError(code="strict_sources_miss")` <-> `StoreError::StrictSourcesMiss`
- `FetchError(code="http_error", status=Some(404))` <-> `FetchError::HttpError { status: Some(404), .. }`
- `PolicyDenied(code="policy_denied", status=Some(403))` <-> `PolicyDenied { status: Some(403), .. }`

## Subclass summary

| Subclass | Module | Bases | Extra attributes | Code count |
| --- | --- | --- | --- | --- |
| `CatalogueError` | `_catalogue.py` | `ToolroomError`, `ValueError` | | 11 |
| `EnvError` | `_env.py` | `ToolroomError` | | 10 |
| `FetchError` | `_fetch.py` | `ToolroomError`, `livery.strongroom.Unreachable` | `status: int \| None` | 3 |
| `LockError` | `_lock.py` | `ToolroomError`, `ValueError` | | 7 |
| `NameCollision` | `_stubs_python.py` | `ToolroomError`, `ValueError` | | 1 |
| `PolicyDenied` | `_fetch.py` | `ToolroomError`, `livery.strongroom.PolicyDenied` | `status: int \| None` | 1 |
| `RecordError` | `_record.py` | `ToolroomError`, `ValueError` | | 18 |
| `RequirementError` | `_requirement.py` | `ToolroomError`, `ValueError` | | 10 |
| `SignatureError` | `_signing.py` | `ToolroomError`, `ValueError` | | 15 |
| `StoreError` | `_engine.py` | `ToolroomError` | | 24 |
| `TableError` | `_table.py` | `ToolroomError`, `ValueError` | | 13 |
| `UnpackError` | `_fetch.py` | `ToolroomError` | | 2 |

### Strongroom inheritance and `status`

Two subclasses inherit directly from Strongroom exception types so
callers handling Strongroom transport or policy errors catch them
without translation:

- `FetchError` inherits from `ToolroomError` and
  `livery.strongroom.Unreachable` (whose base is Strongroom's
  `StoreError`). It adds `status: int | None = None`: an HTTP status
  code when the remote server responded, or `None` for transport
  errors, timeouts, broken redirect chains, or invalid JSON bodies.
  When `code` is omitted, it defaults to `"http_error"` if
  `status is not None`, and `"transport_error"` otherwise.
- `PolicyDenied` inherits from `ToolroomError` and
  `livery.strongroom.PolicyDenied` (whose base is Strongroom's
  `StoreError`). It adds `status: int | None = None` (typically `401`,
  `403`, or `451`) and defaults `code` to `"policy_denied"`. Access
  denials fail closed with zero retries and zero upstream origin
  fallback.

`UnpackError` overrides `__init__` to default `code` to
`"extract_failed"`.

## Error codes by subclass

### `CatalogueError`

An index or records directory that cannot be read as a catalogue.

| Code | Meaning |
| --- | --- |
| `invalid_config` | Invalid catalogue configuration, override list, or source path/URL |
| `invalid_core` | Malformed or unexpected deterministic-CBOR tool core blob |
| `invalid_pointer` | Malformed `pointer.cbor` or wrong pointer schema version |
| `invalid_record` | Tool record inside the catalogue failed parsing or validation |
| `invalid_surface` | Malformed surface observation or resolved surface payload |
| `missing_deployment` | Requested version or host deployment is absent from the tool |
| `missing_object` | Referenced strongroom blob or tree object is missing |
| `missing_surface` | Requested tool or version has no recorded CLI surface observation |
| `pointer_unreachable` | Index `pointer.cbor` or `keys.cbor` could not be fetched or read |
| `pointer_verification_failed` | Signature, key, expiry, or rollback check failed for index metadata |
| `unknown_tool` | Requested tool name is not present in the catalogue |

### `EnvError`

An environment operation (`create`, `refresh`, `check`, `state`, or
`remove`) that cannot proceed.

| Code | Meaning |
| --- | --- |
| `conflicting_targets` | Environment target specification conflicts (for example project dir and named env both given) |
| `deployment_mismatch` | Provisioned deployment digest disagrees with `toolroom.lock` |
| `env_not_found` | Requested environment directory or named env has no `state.cbor` |
| `glibc_incompatible` | Required Linux glibc version exceeds the host or deployment floor |
| `invalid_mode` | Provisioning mode is outside `link`, `path`, `none` |
| `invalid_state` | `.toolroom/state.cbor` is malformed, wrong schema, or violates field invariants |
| `missing_digest` | Locked store deployment lacks a required artifact or graph digest |
| `missing_lock_entry` | Required tool is absent from `toolroom.lock` |
| `supply_failed` | Underlying store supply failed while provisioning the environment |
| `unsupported_host` | Current or requested host key is not supported |

### `FetchError`

Inherits `ToolroomError` and `livery.strongroom.Unreachable`. Carries
`status: int | None`.

| Code | Meaning |
| --- | --- |
| `http_error` | Remote host returned a non-success HTTP status (after retries if transient) |
| `invalid_json` | Remote host answered, but the body did not decode as UTF-8 JSON |
| `transport_error` | Connection failure, timeout, or broken redirect chain with no HTTP status |

### `LockError`

A requirement the catalogue cannot satisfy, or a malformed `toolroom.lock`.

| Code | Meaning |
| --- | --- |
| `constraint_unsatisfied` | No available tool version satisfies all active constraints and filters |
| `invalid_config` | Invalid locking configuration (for example host list or policy option) |
| `invalid_graph` | Embedded delegated dependency graph is malformed or digest-mismatched |
| `invalid_lock` | `toolroom.lock` is missing, unparseable, wrong schema, or structurally invalid |
| `missing_host` | Required tool has no deployment for one or more locked target hosts |
| `missing_runtime` | Required runtime or installer tool (for example `python`/`uv`, `node`/`bun`, `dotnet`) is missing from the lock |
| `unknown_tool` | Required tool is absent from the catalogue |

### `NameCollision`

A CLI verb would generate a Python stub class shadowing a reserved import.

| Code | Meaning |
| --- | --- |
| `reserved_import_collision` | Title-cased verb name collides with an import inside the generated `.pyi` tool class body |

### `PolicyDenied`

Inherits `ToolroomError` and `livery.strongroom.PolicyDenied`. Carries
`status: int | None`. Fail closed on HTTP `401`, `403`, or `451`: zero
retries and zero fallback to upstream origins.

| Code | Meaning |
| --- | --- |
| `policy_denied` | Remote host or mirror denied access (HTTP `401`, `403`, or `451`) |

### `RecordError`

A `.jsonl` tool record that violates record format or domain rules.

| Code | Meaning |
| --- | --- |
| `duplicate_entry` | Duplicate version, host, or entry inside a record |
| `invalid_abi` | Malformed or unsupported ABI tag |
| `invalid_argv` | Malformed `argv` command prefix (must be a non-empty list of non-empty strings) |
| `invalid_artifact` | Malformed artifact URL, filename, digest, or archive specification |
| `invalid_deployment` | Malformed per-host deployment definition |
| `invalid_extends` | Invalid `extends` overlay target, kind, mode, or multi-hop chain |
| `invalid_host` | Unknown or invalid host key |
| `invalid_kind` | Tool kind is outside `download`, `pypi`, `npm`, `dotnet`, `system` |
| `invalid_mode` | Tool mode is outside `link`, `path`, `none` |
| `invalid_name` | Invalid tool name |
| `invalid_origin` | Disallowed or malformed artifact origin URL |
| `invalid_record` | General malformed `.jsonl` line, missing required field, or invalid structure |
| `invalid_runtime` | Invalid or incompatible `runtime` field for the tool kind |
| `invalid_surface` | Malformed CLI surface observation or delta line |
| `invalid_timestamp` | Malformed RFC 3339 UTC timestamp or date |
| `invalid_verify` | Invalid provenance or verification configuration |
| `invalid_version_args` | Malformed `version_args` list |
| `unknown_version` | Referenced version does not exist in the record |

### `RequirementError`

A requirement string rejected by the requirement grammar.

| Code | Meaning |
| --- | --- |
| `contradictory_scope` | Host scope expression evaluates to an empty host set (for example `tea@!windows,windows-x64` or `ruff@linux,!linux`) |
| `empty_constraint` | Empty version constraint clause |
| `empty_scope` | Empty `@...` host scope clause |
| `invalid_requirement` | Requirement string fails top-level grammar parsing |
| `invalid_target` | Malformed version target in a constraint |
| `invalid_wildcard` | Invalid wildcard placement or syntax in a version constraint |
| `missing_operator` | Version constraint omits a comparison operator |
| `missing_target` | Comparison operator is missing its target version |
| `unknown_scope_token` | Unrecognised platform or host key token in `@...` scope |
| `unsupported_operator` | Constraint uses an unsupported comparison operator |

### `SignatureError`

A key, signature, envelope, or signed index document that fails verification.

| Code | Meaning |
| --- | --- |
| `expired_key` | Signing key in `keys.cbor` is past its expiry timestamp |
| `expired_pointer` | Signed `pointer.cbor` is past its `expires` timestamp |
| `invalid_digest` | Malformed digest string or length |
| `invalid_envelope` | Malformed signed document envelope structure |
| `invalid_payload` | Signed payload fails schema or field validation |
| `invalid_public_key` | Malformed or unsupported public key encoding |
| `invalid_seed` | Invalid Ed25519 private seed bytes or length |
| `invalid_signature` | Signature verification failed for the payload and key |
| `invalid_sshsig` | Malformed OpenSSH `SSHSIG` blob or truncated SSH string |
| `invalid_timestamp` | Malformed RFC 3339 UTC timestamp |
| `invalid_version` | Missing, non-integer, or non-positive monotonic document version |
| `unsigned_document` | Required signature list is missing or empty |
| `unsupported_algorithm` | Unrecognised signing or key algorithm |
| `untrusted_signer` | Signing key is not trusted by the pinned root keys or `keys.cbor` |
| `version_rollback` | Document version is lower than the persisted high-water mark |

### `StoreError`

A tool the store engine cannot supply or materialise.

| Code | Meaning |
| --- | --- |
| `archive_extract_failed` | Archive extraction failed during view build |
| `checksum_mismatch` | Downloaded artifact bytes did not match the expected SHA-256 digest |
| `deployment_required` | Download tool supply was called without a deployment |
| `entry_point_missing` | Declared entry point or console script was not produced |
| `graph_unreadable` | Embedded delegated dependency graph could not be materialised or read |
| `installer_failed` | Delegated installer (`uv`, `npm`, `bun`, `dotnet`) exited non-zero or left no launcher |
| `invalid_host` | Unknown or invalid host key passed to the store |
| `invalid_root` | Invalid archive root stripping or deployment root directory |
| `missing_env_bin` | Workspace language environment lacks the requested tool binary |
| `missing_installer` | Delegated install lacks its installer executable (for example `uv`) |
| `missing_npm` | `node` installation does not include `npm-cli.js` |
| `missing_runtime` | Delegated install lacks its required runtime executable (`python`, `node`, `bun`, or `dotnet`) |
| `missing_view` | Expected materialised tool view directory is missing |
| `offline_miss` | Artifact digest is absent from local store and sources while offline |
| `origin_unreachable` | Upstream origin failed to serve an artifact missing from all mirrors |
| `path_escape` | Archive member, rename, entry point, or delegated launcher escaped the target directory |
| `policy_denied` | Mirror or remote source denied access (HTTP `401`, `403`, or `451`); upstream fallback refused |
| `probe_failed` | System, host, or env binary did not report a satisfying version |
| `rename_source_missing` | Source path named by a deployment rename rule does not exist |
| `strict_sources_empty` | `[toolroom] strict-sources = true` while `[toolroom] sources` is empty |
| `strict_sources_miss` | Artifact is absent from all configured sources while `strict-sources = true`; upstream origin refused |
| `tool_not_found` | Requested system or host tool executable was not found |
| `unsupported_kind` | Tool kind is not supported by the store |
| `view_conflict` | Existing tool view directory disagrees with the expected deployment |

### `TableError`

A `[toolroom]` configuration table that cannot be read or validated.

| Code | Meaning |
| --- | --- |
| `conflicting_configs` | Both `workshop.toml` and `toolroom.toml` exist in the project directory |
| `conflicting_stub_patch` | Conflicting edits requested while patching `[toolroom.stubs]` |
| `empty_hosts` | `[toolroom] hosts` resolved to an empty host set |
| `invalid_exclude_newer` | Malformed `[toolroom] exclude-newer` cooldown or timestamp |
| `invalid_glibc` | Malformed `[toolroom] glibc` floor version |
| `invalid_host_token` | Unrecognised platform or host key token in `[toolroom] hosts` |
| `invalid_stub_path` | Stub output path is absolute, escapes the project root, or is malformed |
| `invalid_toml` | Configuration file failed TOML parsing |
| `invalid_type` | Configuration value has the wrong TOML type |
| `invalid_value` | Configuration value is outside its allowed domain |
| `missing_config` | Explicitly specified `--config` file does not exist |
| `unknown_key` | Unrecognised key inside `[toolroom]` |
| `unknown_stub_target` | Unrecognised target name in `[toolroom.stubs]` |

### `UnpackError`

An archive that cannot be unpacked. Defaults `code` to `"extract_failed"`.

| Code | Meaning |
| --- | --- |
| `extract_failed` | Archive extraction failed (corrupt archive or I/O error) |
| `unsupported_archive` | File suffix is not a supported zip or tar archive format |
