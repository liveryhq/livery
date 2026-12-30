# Machine-wide home layout, root leases, GC, and isolation

`Home` is the single machine-wide directory shared by every checkout
using toolroom. Resolution precedence for the CLI is `--home`, then
`TOOLROOM_HOME` (both resolved via `.resolve()`), then the platform
user data directory:

- POSIX (Linux and macOS alike): `$XDG_DATA_HOME/toolroom` (default
  `~/.local/share/toolroom`)
- Windows: `%LOCALAPPDATA%\toolroom`

For `fm`, `FOOTMAN_DATA_DIR` redirects to `<FOOTMAN_DATA_DIR>/toolroom`
only when explicitly set and `TOOLROOM_HOME` is unset.

The library itself never reads environment variables; callers pass the
resolved `Home` root explicitly.

## Layout version and CI caching

- `LAYOUT_VERSION = 1` defines the on-disk directory layout version.
  Bump it whenever directory naming, ref metadata, or delegated-tool
  placement changes in a way that invalidates restored caches.
- CI workflow generators embed `v{LAYOUT_VERSION}` in cache keys with
  the prefix `toolroom-v1-...` (for example
  `toolroom-v1-<os>-<arch>-<lock-hash>`, with restore key prefix
  `toolroom-v1-<os>-<arch>-`).
- `CACHE_DIRS = ("store", "uv", "npm", "dotnet", "graphs", "indexes")`.
  CI caches archive only those six subdirectories. They exclude:
  - `tools/` (materialised views rebuilt offline from `store/objects/`
    on restore without duplicating blobs in the cache archive)
  - `locks/` (per-process advisory lock files)
  - `roots/` (machine-local environment lease files)
  - `envs/` (named environments)

## Directory tree

```text
<home>/
  store/                  # Strongroom store (strongroom.cbor; namespaces: tools, urls)
    objects/              # Content-addressed loose objects and packs
    refs/                 # tools/<name>@<version>, tools/index/<name>, urls/...
  tools/                  # Materialised views for download tools (excluded from CI cache)
    <name>@<version>[-<short-deployment>]/
    .build-<name>@<version>-<rand>/     # In-flight extraction scratch (swept if older than 1 hour)
    .viewing-<name>@<version>-<rand>/   # In-flight view staging (swept if older than 1 hour)
  index/views/            # Recorded view metadata entries (*.cbor; orphans swept by gc)
  roots/                  # GC root lease files, one per live environment
    <sha256(resolved_env_dir)>.cbor
  locks/                  # Advisory locks
    <name>@<version>[-<short-deployment>].lock
    gc.lock               # Exclusive lock held during toolroom gc
  graphs/                 # Content-addressed delegated dependency graphs
    pylock.<sha256>.toml  # PEP 751 pylock graph for uv
    npm-<sha256>.json     # package-lock.json graph for npm ci
    bun-<sha256>.lock     # bun.lock graph for bun install --frozen-lockfile
  indexes/                # Per-index cached metadata and rollback high-water state
    <sha256(normalized_source)[:24]>/
      state.cbor          # Cached verified pointer, keys, and high-water versions
  uv/                     # Delegated Python tool installs and runtimes
    tools/<name>@<version>[-<short-graph>]/
  npm/                    # Delegated npm/bun tool installs
    tools/<name>@<version>[-<short-graph>]/
  dotnet/                 # Delegated .NET tool installs
    tools/<name>@<version>/
  envs/                   # Named environments created under this home
    <name>/
      state.cbor
      bin/
```

Strongroom namespaces created in `<home>/store/`:

- `tools`: volatile, `merge = "lww"`, `history = "none"`.
  `tools/<name>@<version>` names the extracted archive tree;
  `tools/index/<name>` names the tree last read from the catalogue.
- `urls`: volatile, `merge = "lww"`, `history = "none"`. URL-keyed
  downloads.

`<short-deployment>` and `<short-graph>` are the first 12 lowercase
hex characters of the SHA-256 digest (`short_digest`).

### `Home.drop`

- `drop()` removes `store`, `tools`, `indexes`, and `locks`.
- `drop(all=True)` additionally removes `graphs`, `uv`, `npm`, and
  `dotnet`.
- Named environments under `envs/` and leases under `roots/` are
  preserved.

## Environment root leases (`roots/*.cbor`)

Each live environment records a deterministic-CBOR lease file at:

```text
<home>/roots/<sha256(resolved_env_dir)>.cbor
```

where `resolved_env_dir` is the UTF-8 string of the resolved absolute
environment directory path (`env_dir.resolve()`).

### Exact CBOR schema (`ROOT_LEASE_SCHEMA = 1`)

Encoded with RFC 8949 Section 4.2.1 length-first deterministic CBOR:

| Key | Type | Notes |
| --- | --- | --- |
| `env_dir` | `tstr` | Resolved absolute path to the environment directory |
| `host` | `tstr` | Runtime host key |
| `schema` | `uint` | Must equal `1` (`ROOT_LEASE_SCHEMA`) |
| `tools` | `{tstr: tool_entry}` | Active receipts keyed by sorted tool name |
| `updated_at` | `uint` | Unix epoch seconds when the lease was written |

Each `tool_entry` map carries:

| Key | Type | Notes |
| --- | --- | --- |
| `kind` | `tstr` | Tool kind (`download`, `pypi`, `npm`, `dotnet`, `system`) |
| `version` | `tstr` | Locked tool version |
| `digest` | `bstr(32)` | Optional raw 32-byte SHA-256 deployment or graph digest (omitted when empty) |
| `tree` | `bstr(32)` | Optional raw 32-byte SHA-256 unpacked Strongroom content-tree digest (omitted when empty) |

### Lease lifecycle

- `Env.create()` and `Env.refresh()` write the lease atomically via a
  sibling temporary file (`.<name>.<pid>.<rand>.tmp`), flush, and
  replace (`os.replace`) after updating `state.cbor`.
- `Env.remove(*, home=...)` unlinks the lease file when `home` is
  supplied (returning `True` if removed).
- Retaining the raw 32-byte `tree` digest in both `state.cbor` and
  `roots/*.cbor` protects the unpacked Strongroom tree across GC sweeps
  and enables direct immutable `toolroom-fs` mounting straight from
  `<home>/store` + `state.cbor` without re-extracting archives.

## Garbage collection (`toolroom gc`)

```text
toolroom gc [--dry-run] [--max-age=<days>]
```

`max_age_days` must be `>= 0` when provided (negative values raise
`ValueError`). The collector executes under an exclusive advisory lock:

1. **Lock**: acquire `<home>/locks/gc.lock` exclusively.
2. **Validate and prune leases**: iterate sorted `*.cbor` files under
   `<home>/roots/`. Mark a lease stale if any of the following hold:
   - The file cannot be read or fails CBOR decoding, or does not decode
     to a map.
   - `schema` is a boolean or `schema != 1`.
   - `env_dir` is missing, not a string, or empty.
   - `updated_at` is a boolean or not an integer.
   - `tools` is missing or not a map.
   - `<env_dir>/state.cbor` does not exist as a regular file.
   - `max_age_days` is set and
     `now - updated_at > max_age_days * 86400`.

   When stale, unlink the lease file (unless `--dry-run`) and increment
   `pruned_leases`. Otherwise increment `kept_leases` and collect roots:
   - Add every 32-byte `bstr` `tree` value in `tools` to `extra_roots`.
   - For every entry with a non-empty string `version`, add
     `<name>@<version>` to `live_views` and `live_delegated`.
   - When `digest` is a 32-byte `bstr`, also add
     `<name>@<version>-<digest_hex[:12]>` to `live_views` and
     `live_delegated`.
3. **Remove unreferenced views and stale staging dirs**: iterate sorted
   entries directly under `<home>/tools/`:
   - Skip non-directories.
   - For directories whose name starts with `.build-` or `.viewing-`,
     skip them when newer than 1 hour; sweep them when older than 1 hour.
   - Skip names present in `live_views`.
   - Count bytes (without following symlinks), increment
     `removed_views`, and remove the tree (clearing read-only bits)
     unless `--dry-run`.
4. **Remove unreferenced delegated installs, graphs, and orphaned view
   records**:
   - For each of `<home>/uv/tools`, `<home>/npm/tools`, and
     `<home>/dotnet/tools`, remove every subdirectory whose name is not
     in `live_delegated` (counting bytes and `removed_delegated`,
     skipping removal on `--dry-run`).
   - Sweep unreferenced files under `<home>/graphs/*` whose graph digest
     is not referenced by any live lease.
   - Sweep orphaned `<home>/index/views/*.cbor` entries whose view no
     longer exists.
   `audit_views()` complements GC by flagging unrecorded directories
   under `<home>/tools/` and stale `.viewing-*` staging directories.
5. **Sweep and compact Strongroom**: if `<home>/store/strongroom.cbor`
   exists, open the store and run:
   - `strongroom.sweep(store.engine, store.ref_engine, extra_roots=extra_roots, dry_run=dry_run)`
     so every live lease's content tree digest stays reachable even if
     its `tools/` view was deleted.
   - When not `--dry-run`, run `strongroom.compact(store.engine)` and
     record `compacted_packs = max(0, packs_before - packs_after)`.
   - Close the store.

Returns `GcReport(pruned_leases, kept_leases, removed_views, removed_delegated, swept_objects, bytes_reclaimed, compacted_packs)`.

## Config-isolated delegated installs

Delegated installers MUST ignore user, project, and machine-global
configuration files so builds remain reproducible across machines:

- **Python (`uv`)**: every `uv` invocation (`uv tool install`,
  `uv venv`, `uv pip install`, and `uv pip compile`) passes
  `--no-config` and `--no-python-downloads`. Graph installs add
  `--require-hashes` against the verified `pylock.<sha256>.toml`.
- **Node / Bun (`npm`, `bun`)**: `npm_isolation_env(tool_dir)` creates
  two empty files inside `tool_dir`: `.npmrc.user` and `.npmrc.global`.
  Every `npm` and `bun` child process receives:
  - `NPM_CONFIG_USERCONFIG=<tool_dir>/.npmrc.user`
  - `NPM_CONFIG_GLOBALCONFIG=<tool_dir>/.npmrc.global`
  - `NPM_CONFIG_UPDATE_NOTIFIER=false`
  For `bun`, an empty `package.json` (`{}\n`) is also written at
  `<tool_dir>/install/global/package.json` so `bun add --global` stops
  walking upward for an ancestor project.
- **.NET (`dotnet`)**: a minimal `NuGet.Config` clearing inherited
  sources and configuring only `nuget.org`
  (`https://api.nuget.org/v3/index.json`) is written inside `tool_dir`,
  and `dotnet tool install` passes `--configfile <tool_dir>/NuGet.Config`
  with `DOTNET_CLI_HOME=<tool_dir>`, `DOTNET_NOLOGO=1`,
  `DOTNET_CLI_TELEMETRY_OPTOUT=1`, and
  `DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1`.

## Fail-closed access denial and strict sources

### `PolicyDenied` (HTTP `401`, `403`, `451`)

When any remote fetch or mirror returns HTTP `401`, `403`, or `451`,
Strongroom raises `livery.strongroom.PolicyDenied`. Toolroom MUST fail
closed:

- **Zero retries**: `fetch_bytes` and `fetch_file` catch
  `livery.strongroom.PolicyDenied` immediately and raise
  `livery.toolroom.PolicyDenied(code="policy_denied", status=error.status)`
  without sleeping or retrying.
- **Atomic downloads**: `fetch_file()` writes streamed bytes to a
  sibling `.part` file, verifies that the received byte count matches
  `Content-Length` when sent (failing closed on truncation), and
  atomically moves the completed file into place with `os.replace`.
- **Zero upstream origin fallback**: `_land()` catches
  `livery.strongroom.PolicyDenied` from mirror fetches and raises
  `StoreError(code="policy_denied")` immediately, never attempting the
  upstream origin URL.
- **Batch provisioning (`supply_many()`) and CLI error handling**:
  `supply_many()` fails closed immediately on `PolicyDenied` instead of
  continuing to subsequent tools, while recording
  `(StoreError, StrongroomError, OSError)` failures per tool. The
  `toolroom` CLI catches `StrongroomError` alongside `ToolroomError`
  and reports clean errors without tracebacks.

### `[toolroom] strict-sources = true`

When `[toolroom] strict-sources = true` is configured (or
`strict_sources=True` is passed to the store):

- Constructing the store with an empty `sources` list refuses
  immediately with `StoreError(code="strict_sources_empty")`.
- When an artifact digest is absent from every configured source (and
  the store is not offline), `_land()` refuses upstream origin fallback
  with `StoreError(code="strict_sources_miss")`.
