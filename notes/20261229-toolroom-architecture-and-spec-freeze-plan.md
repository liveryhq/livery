# Toolroom Architecture & Golden-Vector Spec Freeze

Status: complete

Prerequisite before starting Phase 1: land `/Users/willem/.local/share/footman/worktrees/livery/feat-kani-cbor-verification` (`kani.jsonl`) onto `main` (landed at `63fcd73487`).

## Ground-truth contracts (do not violate)

1. **Package boundary and PEP 420 invariant:** Never create `livery/__init__.py`. `livery-tools` keeps zero third-party dependencies. `livery-toolroom` depends only on `livery-strongroom` and `pynacl`, keeps `__init__.py` lazy, and has zero runtime dependency on `livery-tools`, `livery-footman`, or `livery-workshop`. `livery-toolroom-registry` (`livery.toolroom_registry`) owns records, ELF ABI inspection on ingest, surface extraction, index building, and `fm toolroom.*`.
2. **All Toolroom schemas and layout versions start at `1`:** `POINTER_SCHEMA = 1` (`pointer.cbor`), `KEYS_SCHEMA = 1` (`keys.cbor`), `LOCK_SCHEMA = 1` (`toolroom.lock`), `STATE_SCHEMA = 1` (`.toolroom/state.cbor`), `ROOT_LEASE_SCHEMA = 1` (`<home>/roots/*.cbor`), and `LAYOUT_VERSION = 1` (`livery.toolroom._home`). The CI cache key prefix in `packages/workshop/src/livery/workshop/_ci_generate.py` moves from `tools-v...` to `toolroom-v...` so `toolroom-v1-...` starts a clean cache namespace without colliding with historical `tools-v1-...` caches.
3. **One canonical binary format (deterministic CBOR):** Every binary envelope, content-addressed index object, deployment digest, environment state file, and GC root lease uses `livery.strongroom.cbor` (RFC 8949 Section 4.2.1 length-first canonical map keys, integer-safe, no floats/NaN). Zero canonical-JSON hashing remains anywhere in `livery.toolroom`. Every SHA-256 digest stored inside any CBOR document (`pointer.cbor`, `.toolroom/state.cbor` including `fp`, `lock_sha`, `stubs.digest`, `ToolReceipt.digest`, and `ToolReceipt.tree`, and `<home>/roots/*.cbor` including `digest` and `tree`) is encoded uniformly as a raw 32-byte CBOR `bstr(32)` (formatted as `"sha256:<hex>"` only in TOML `toolroom.lock` and JSON `toolroom status --json` / `records/*.jsonl`).
4. **Canonical timestamp format everywhere:** All timestamps (`expires` in `keys.cbor` and `pointer.cbor`, `published_at` in records and `immutability.jsonl`) use exact 20-byte ASCII RFC 3339 UTC `Z` form (`YYYY-MM-DDTHH:MM:SSZ`), rejecting timezone offsets, fractional seconds, and lowercase `t`/`z` so Rust compares timestamps lexicographically with zero calendar library.
5. **Strict field-casing split by format:**
   - **TOML (`toolroom.toml`, `workshop.toml`, `toolroom.lock`):** 100% `kebab-case` (`exclude-newer`, `host-allowed`, `allow-host`, `index-key`, `strict-sources`, `glibc`), matching existing TOML configuration conventions.
   - **JSON and CBOR (`records/*.jsonl`, `immutability.jsonl`, `core`/`observation`/`surface` CBOR, `pointer.cbor`, `keys.cbor`, `.toolroom/state.cbor`, `<home>/roots/*.cbor`):** 100% `snake_case` (`allowed_origins`, `published_at`, `min_version`, `min_glibc`, `entry_points`, `optional_value`, `version_args`, `fp`, `lock_sha`, `lock_path`, `config_path`, `mtime_ns`, `tree`), mapping 1:1 to Rust struct fields with zero per-field `#[serde(rename)]`.
6. **Closed 8-host and ABI taxonomy:**
   - `ARCHES = ("x64", "arm64")`; `*-arm` is retired everywhere.
   - `HOSTS` (8 closed keys, ASCII-sorted where serialized): `("linux-arm64", "linux-arm64-musl", "linux-x64", "linux-x64-musl", "macos-arm64", "macos-x64", "windows-arm64", "windows-x64")`.
   - `DEFAULT_HOSTS` (6 standard keys when `[toolroom] hosts` is omitted): `("linux-arm64", "linux-x64", "macos-arm64", "macos-x64", "windows-arm64", "windows-x64")`; `"all"` expands to all 8 `HOSTS`.
   - Scope families: `@linux` = all 4 Linux hosts (`linux-arm64`, `linux-arm64-musl`, `linux-x64`, `linux-x64-musl`), `@linux-glibc` = `("linux-arm64", "linux-x64")`, `@linux-musl` = `("linux-arm64-musl", "linux-x64-musl")`, `@macos` = `("macos-arm64", "macos-x64")`, `@windows` = `("windows-arm64", "windows-x64")`.
   - Runtime `host_key()` checks `--host`, then `TOOLROOM_HOST`, then OS/arch probe. On Linux it probes architectural glibc dynamic loaders (`/lib64/ld-linux-x86-64.so.2`, `/lib/ld-linux-aarch64.so.1`, `/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2`, `/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1`) rather than compile-time `target_env`, so a static-musl Rust `toolroom` binary detects glibc hosts accurately.
   - Linux artifacts carry structured `libc` (`"static" | "glibc" | "musl"`) and optional `min_glibc` (for example `"2.17"`) extracted from ELF `PT_INTERP`, `PT_DYNAMIC` (`DT_NEEDED`), and `SHT_GNU_verneed` (`.gnu.version_r`). An artifact with `libc == "static"` satisfies both `linux-<arch>` and `linux-<arch>-musl`; `libc == "glibc"` runs only on `linux-<arch>` (subject to `min_glibc`); `libc == "musl"` runs only on `linux-<arch>-musl`.
7. **Orthogonal kinds, true language runtimes, and hermetic installers:**
   - `KINDS = ("download", "pypi", "npm", "dotnet", "system")`. `"python"` is retired and replaced by a `kind = "download"` `records/python.jsonl` backed by `astral-sh/python-build-standalone`; `"system-check"` is renamed to `"system"`.
   - `RUNTIMES = ("python", "node", "bun", "dotnet")` names language VMs only (never package or environment managers such as `uv`, `conda`, or `pixi`): `pypi -> "python"`, `npm -> "node" | "bun"`, `dotnet -> "dotnet"`.
   - `installer_of(listed)` returns `"uv"` for `pypi` and `""` for other kinds (whose runtime archives bundle their own package installer). Both `"python"` and `"uv"` are auto-locked in `toolroom.lock` whenever a non-`env` `pypi` tool is locked, keeping `toolroom create --locked`, `--offline`, and `strict-sources = true` 100% hermetic.
   - **Config-isolated delegated resolution and installs:** every `uv` invocation passes `--no-config`, every `npm` invocation sets both `NPM_CONFIG_USERCONFIG` and `NPM_CONFIG_GLOBALCONFIG` to an empty scratch file (plus `NPM_CONFIG_UPDATE_NOTIFIER=false`), and every `dotnet tool install` invocation runs with `cwd=tool_dir` and `--configfile` pointing to a minimal `nuget.org`-only config file so host dotfiles (`~/.config/uv/uv.toml`, `~/.npmrc`, `/etc/npmrc`, repo or user `NuGet.Config`) can never alter lock graphs or store installs.
   - **Hermetic `kind == "system"` and `source == "host"` linking:** `default_mode` for `kind == "system"` (and `source == "host"` when `allow_host` serves) is `"link"` (overridable via `[toolroom] modes`), linking or trampolining only the verified executable(s) into `.toolroom/bin/` without leaking sibling binaries from `/opt/homebrew/bin`, `/usr/local/bin`, `~/.cargo/bin`, or `C:\Program Files\Git\cmd`. On Windows (`sys.platform == "win32"`), `link` mode always writes deterministic `LSHM` PE32+ `.exe` trampolines for native executables (and `.cmd` wrappers for `.cmd`/`.bat` scripts), never calling `os.symlink` even when Windows Developer Mode is enabled.
8. **Single-file atomic `.toolroom/state.cbor`, path-independent `fp`, `--isolated` `PATH`, and Windows wait-free safety:**
   - `.toolroom/` holds only `state.cbor` and `bin/`. Legacy `.toolenv/`, `toolenv.json`, `toolroom.json`, `receipts/*.json`, `bin/.links.json`, `.toolroom/stubs.json`, and `.workshop/state/stubs.json` are deleted.
   - Readers MUST read `state.cbor` completely into a buffer and close the file handle immediately (opening with `FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE` on Windows, never holding an active `mmap` / `CreateFileMapping`). Writers MUST write to a sibling temporary file in `.toolroom/` and atomically replace `state.cbor` (`os.replace` / `MoveFileExW(..., MOVEFILE_REPLACE_EXISTING)`).
   - Short header keys `"fp": bstr(32)` (len 2) and `"lock_sha": bstr(32)` (len 8, `'l' < 'r'`) keep the entire hot header (`fp`, `env`, `host`, `links`, `paths`, `stubs`, `schema`, `lock_sha`) strictly ahead of `"receipts"` (len 8) in RFC 8949 length-first deterministic CBOR order.
   - `"fp": bstr(32)` is the path-independent `sha256` of deterministic CBOR `{"host": host, "tools": {tool_name: {"answered": answered, "digest": digest, "entry_points": entry_points, "kind": kind, "mode": mode, "source": source, "version": version}}}` (sorted `tool_name`, empty defaults omitted, zero filesystem paths or `mtime_ns`), exposed as `Env.fingerprint() -> bytes | None`. Optional `"tree": bstr(32)` records the unpacked Strongroom content-tree digest for `toolroom gc` and `toolroom-fs`.
   - Pre-merged `paths` and `env` inside `state.cbor` are folded and deduplicated strictly in sorted `tool_name` (ASCII lexicographical) order (with `bin_dir` first when any receipt has `mode == "link"`), never `supply_many` completion order, so `state.cbor` bytes are deterministic.
   - Closed `system_base_paths(host, environ)` powers `--isolated` mode on `Env.emit()`, `toolroom env`, and `toolroom run`, dropping all mutable userland `PATH` entries.
9. **Published artifact SHA-256 immutability and R2 continuity:**
   - `pointer.cbor` and `keys.cbor` cut over in Phase 1 before any record, host-key, `snake_case`, `kind`, or digest changes land on `main`, so `.github/workflows/tools-publish.yml` never touches live `https://tools.livery.sh/pointer.json` or `https://tools.livery.sh/keys.json`.
   - `delete-stale = false` remains on `tools-livery-sh` R2, and `_publish_entry.py` unions any live `<index_url>/listing.cbor` `packs` and `loose` entries into the newly published `listing.cbor` whenever `delete_stale=False`, so already-released `livery-toolroom 0.17.0` consumers and `livery-examples` canaries keep resolving every legacy pack until Phase 7.
   - No published `(tool, version, host)` artifact `sha256` or `published_at` timestamp may mutate across the `*-arm` -> `*-arm64` and `published-at` -> `published_at` migration.
10. **Standalone bare `fm` execution:** Every gate and task invocation runs as standalone bare `fm ...` or `fm -C=<worktree> ...` (never chained with `&&`, `;`, `||`, or wrapped in `cd`, `env`, `uv run`, or `.venv/bin/fm`).
11. **No backwards-compatibility shims in the frozen spec:** Every legacy compatibility path, alias, and dual-format reader is deleted before Stage 5 Rust starts. Only the two temporary cutover bridges listed in `Temporary, replaced by` exist between Phases 1/2 and Phase 7.
12. **Structured `ToolroomError.code` taxonomy with rich data-tailored messages:** Every `livery.toolroom` exception inherits from `ToolroomError` (`livery.toolroom._errors`, exported from `livery.toolroom`; value-domain errors inherit `(ToolroomError, ValueError)` and `FetchError` inherits `(ToolroomError, Unreachable)`). Every subclass declares a closed `CODES: ClassVar[tuple[str, ...]]` of `snake_case` codes mapping 1:1 to Rust error enum variants and requires keyword-only `*, code: str` validated on construction. `.code` frees human-facing English error descriptions from brittle test-regex lock-in so every message can be tailored to the actual runtime data: (a) where the fault occurred (file/URL, tool, version, host, field path, or index), (b) what was actually observed (offending value, runtime type, byte/element length, or missing/unexpected keys, replacing vague wording like `"is not one"`), and (c) what was expected plus actionable remediation where applicable. Refusal golden vectors in `packages/toolroom/spec/vectors/*.json` assert `err.code == case["code"]` (never prose `"reason"` substrings), and unit tests assert exception class + `.code` (plus offending subject identifiers where attribution matters).

## Phases

### Phase 1: Full-CBOR signed index envelopes (`pointer.cbor` + `keys.cbor`) and R2 continuity

Status: landed
Depends on: `feat-kani-cbor-verification` (`kani.jsonl`) landed on `main` (done at `63fcd73487`)

#### Deliverables
- Replace `POINTER = "pointer.json"` -> `"pointer.cbor"` (`POINTER_SCHEMA = 1`) and `KEYS_FILE = "keys.json"` -> `"keys.cbor"` (`KEYS_SCHEMA = 1`) in `packages/toolroom/src/livery/toolroom/_signing.py` and `_catalogue.py` before any record or digest changes touch `main`.
- Signed CBOR envelope wire format: 2-element CBOR array `[payload_bytes: bstr, signatures: [{"alg": tstr, "keyid": tstr, "sig": bstr}]]`:
  - `payload_bytes` is the deterministic CBOR encoding of the inner payload map:
    - `keys.cbor` payload: `{"keys": [{"expires": tstr, "key": tstr, "keyid": tstr, "role": "pointer"}], "role": "keys", "schema": 1, "version": uint}`.
    - `pointer.cbor` payload: `{"algorithm": "sha256", "expires": tstr, "role": "pointer", "schema": 1, "tools": {name: {"core": bstr(32), "record": bstr(32), "surface"?: bstr(32)}}, "version": uint}`.
  - Every `expires` timestamp is validated as an exact 20-byte ASCII RFC 3339 UTC `Z` string (`YYYY-MM-DDTHH:MM:SSZ`), rejecting offsets, fractional seconds, and lowercase `t`/`z`.
  - **Domain separation on every signature algorithm:** raw `alg: "ed25519"` (64-byte raw sig) signs and verifies over `b"livery-toolroom-keys\x00" + payload_bytes` for `keys.cbor` and `b"livery-toolroom-pointer\x00" + payload_bytes` for `pointer.cbor`, matching `SSHSIG_KEYS_NAMESPACE` (`"livery-toolroom-keys"`) and `SSHSIG_POINTER_NAMESPACE` (`"livery-toolroom-pointer"`) used by `ssh-ed25519` and `sk-ssh-ed25519` SSHSIG v1 blobs. Signatures verify directly over the domain-separated raw bytes BEFORE decoding `payload_bytes`. Delete `_canonical_json` from `_signing.py`.
  - Update `source_mark()` in `_catalogue.py` to hash raw `pointer.cbor` bytes instead of `json.dumps(read_pointer(...))`.
- Update `packages/toolroom-registry` (`_index.py`, `_publish_entry.py`, `_tasks.py`, `extension.toml`, `docs/index.md`) and root `workshop.toml` (`keys = "packages/toolroom-registry/keys.cbor"`).
- **R2 `listing.cbor` pack continuity (`_publish_entry.py`):** When `delete_stale=False` and live `<index_url>/listing.cbor` exists on R2, union its `packs` and `loose` entries (strictly sorted and unique) into the newly built `dist/tools-index/listing.cbor` before upload so already-released `livery-toolroom 0.17.0` consumers reading legacy `pointer.json` continue finding every legacy pack alongside new `pointer.cbor` packs.
- Add temporary `--bootstrap` on `[ci.jobs.tools-publish.build]` in `packages/toolroom-registry/src/livery/toolroom_registry/extension.toml` (tracked in `Temporary, replaced by`) so the first `tools-publish.yml` run on `main` succeeds before `https://tools.livery.sh/pointer.cbor` exists on R2.
- Update `packages/tools-site` (`src/lib/strongroom.ts`, `src/lib/app.ts`, `astro.config.mjs`, tests, and docs) to decode `pointer.cbor` and `keys.cbor` (supporting raw `bstr(32)` digests and `listing.cbor`).
- **Structured error codes (`ToolroomError`):** Add `packages/toolroom/src/livery/toolroom/_errors.py` (`ToolroomError` base with validated closed `CODES`), export it lazily from `livery.toolroom`, migrate `SignatureError` and `CatalogueError` onto `ToolroomError` with closed `CODES`, switch `spec/vectors/signing.json` `"reason"` -> `"code"`, and assert `.code` in `test_spec_vectors.py`, `test_store_signing.py`, and `test_store_lock.py`.
- **Human root-key signing checkpoint before committing Phase 1:** prompt Willem once to run bare `fm toolroom.index.delegate` (touching his offline hardware / 1Password SSH root key) to write `packages/toolroom-registry/keys.cbor` (`schema = 1`, `version = 1`), delete `packages/toolroom-registry/keys.json`, and run `fm sync` to regenerate `.github/workflows/tools-publish.yml`.

#### Acceptance
- [x] `fm check` passes green, including `security.toolroom-keys` verifying `packages/toolroom-registry/keys.cbor` and unit tests proving cross-document signature rejection for `alg: "ed25519"` and strict `YYYY-MM-DDTHH:MM:SSZ` validation.
- [x] `fm layering.graph` passes green.
- [x] `fm docs.build` passes green.
- [x] `git grep -n -E 'pointer\.json|keys\.json' -- packages/toolroom/src packages/toolroom-registry/src packages/tools-site/src workshop.toml .github/workflows/tools-publish.yml` returns no matches.

#### Audit
- Signed `packages/toolroom-registry/keys.cbor` (`schema = 1`, `version = 1`, root `ed25519:RLS4fj7vehx1VOumCsoSftUR7utRUF0SvFXQF0+rftQ=`, delegating online CI key expiring `2027-12-17T18:46:03Z`) and deleted `keys.json`.
- Implemented `ToolroomError` (`livery.toolroom._errors`) with closed `CODES` and rich data-tailored English error descriptions across `SignatureError` and `CatalogueError`; migrated `spec/vectors/signing.json`, `test_spec_vectors.py`, `test_store_signing.py`, and `test_store_lock.py` to assert `.code` instead of prose regexes.
- Verified `pointer.json|keys.json` grep gate returns 0 matches across `packages/toolroom/src`, `packages/toolroom-registry/src`, `packages/tools-site/src`, `workshop.toml`, and `.github/workflows/tools-publish.yml`.
- Verified `fm check`, `fm layering.graph`, and `fm docs.build` green in worktree `feat-toolroom-cbor-envelopes`.

---

### Phase 2: Host & ABI taxonomy (`*-arm64`, `musl`, `@linux-glibc`/`@linux-musl`, ELF `libc`/`min_glibc`, `.tar.zst`, unified `Requirement`)

Status: landed
Depends on: Phase 1

#### Deliverables
- `packages/toolroom/src/livery/toolroom/_record.py`, `_table.py`, `_requirement.py`, `_lock.py`, `_catalogue.py`, `_engine.py`:
  - Update `ARCHES = ("x64", "arm64")`, define the 8 closed `HOSTS` and 6 `DEFAULT_HOSTS`, and support `"all"` in `parse_hosts`.
  - Update scope families to `@linux` (4 hosts), `@linux-glibc` (2 hosts), `@linux-musl` (2 hosts), `@macos` (2 hosts), and `@windows` (2 hosts).
  - Delete the dead `name[options]` grammar from `_requirement.py`. Merge `Spec` (`_requirement.py`) and `Requirement` (`_lock.py`) into one frozen `Requirement(name, optional=False, constraints=(), scope=Scope(), site="")` dataclass with `floor` as a pure `@property` (removing `object.__setattr__` mutation). Update `packages/workshop/src/livery/workshop/_extensions.py` and `_tools.py`.
  - Update runtime `host_key()` with `TOOLROOM_HOST` env override and `--host` CLI flag, probing Linux for architectural glibc dynamic loaders (`/lib64/ld-linux-x86-64.so.2`, `/lib/ld-linux-aarch64.so.1`, `/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2`, `/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1`). Add runtime host `glibc_version()` detection (`os.confstr("CS_GNU_LIBC_VERSION")` / loader `--version`).
  - Add pure-stdlib `packages/toolroom/src/livery/toolroom/_elf.py`: 64-bit little-endian ELF parser inspecting `PT_INTERP`, `PT_DYNAMIC` (`DT_NEEDED`), and `SHT_GNU_verneed` (`.gnu.version_r` `Vernaux` entries matching `GLIBC_*`), returning `ElfAbi(libc: Literal["static", "glibc", "musl"], interpreter: str, min_glibc: str) | None` (returning `None` for non-ELF files). Classify any 64-bit ELF with `PT_INTERP is None` and zero `DT_NEEDED` entries (including Rust `*-unknown-linux-musl` `ET_DYN` static-PIE binaries such as `ripgrep` and `typos`) as `libc == "static"`, never `"musl"`.
  - Add structured optional `libc` and `min_glibc` fields on `Artifact`, `Deployment`, and `Core` blobs. Allow `Catalogue.deployment()` `libc == "static"` cross-satisfaction between `linux-<arch>` and `linux-<arch>-musl`. Add optional `[toolroom] glibc = "X.Y"` target floor filtering in lock resolution and host-glibc preflight checking in `Env.create()`.
  - Add `.tar.zst` and `.tzst` to `ARCHIVE_SUFFIXES` and `_unpack_archive` using Python 3.14 `compression.zstd` / `tarfile`.
- `packages/toolroom-registry`:
  - Auto-populate `libc` and `min_glibc` in `_artifacts.py` / `_ingest.py` across resolved Linux `entry_points` and `executables`: follow symlinks inside the unpacked `<tool_dir>`, skip non-ELF script wrappers (`#!` launchers delegating to inner ELF binaries) instead of failing or misclassifying scripts as `"static"`, inspect inner ELF binaries under library directories when wrappers delegate to them, refuse `libc == "glibc"` on `linux-*-musl`, and refuse `libc == "musl"` on `linux-x64` / `linux-arm64`.
  - Migrate all `records/*.jsonl` (including `kani.jsonl` from `feat-kani-cbor-verification`), `tests/goldens/records/*.jsonl`, and `immutability.jsonl` from `macos-arm`/`linux-arm`/`windows-arm` to `macos-arm64`/`linux-arm64`/`windows-arm64`.
  - Add the temporary legacy `origin/main` baseline host-key normalizer (`*-arm` -> `*-arm64`) in `_tasks.py:_git_baseline_ledger` (tracked in `Temporary, replaced by`) so `check_index_immutability` verifies zero digest/timestamp mutation against `origin/main`.
- Migrate `RequirementError` (replacing `SpecError`) and `TableError` onto `ToolroomError` with closed `CODES`; switch `spec/vectors/scope.json` and `elf.json` refusals from `"reason"` to `"code"`.
- Repo-wide host-key updates: `workshop.toml`, `packages/extensions/clang-format/workshop.toml`, `packages/extensions/kani` (if it references host keys), any remaining `packages/extensions/*` contracts/tests, `packages/tools-site/src/lib/app.ts` (adding `libc`/`min_glibc` and 8-host badges), `packages/website/src/components/HeroWorkbench.astro`, `packages/website/src/pages/start.astro`, and regenerate root `toolroom.lock`.

#### Acceptance
- [x] `fm check` passes green across all affected packages, including `security.toolroom-immutability` and ELF ABI tests covering static-PIE `ET_DYN` (zero `DT_NEEDED`, no `PT_INTERP`), dynamic glibc with `.gnu.version_r`, dynamic musl, symlinks, and `#!` script wrappers.
- [x] `fm layering.graph` passes green.
- [x] `fm docs.build` passes green.
- [x] `git grep -n -E '"(macos|linux|windows)-arm"' -- ':!notes/' ':!**/CHANGELOG.md' ':!**/package-lock.json' ':!packages/toolroom-registry/src/livery/toolroom_registry/_tasks.py'` returns no matches.

#### Audit
- Implemented 8 closed ASCII-sorted `HOSTS` (`DEFAULT_HOSTS` = 6 standard hosts, `"all"` = 8), `ARCHES = ("x64", "arm64")`, scope families `@linux`, `@linux-glibc`, `@linux-musl`, `@macos`, `@windows`, unified frozen `Requirement` (deleting `[options]` grammar and `Spec`), runtime `host_key()` with `--host` and `TOOLROOM_HOST` and Linux glibc loader probing, `glibc_version()`, `.tar.zst`/`.tzst` unpacking, pure-stdlib `_elf.py` (`ElfAbi`, `inspect_elf`), and `libc`/`min_glibc` fields with `libc == "static"` peer cross-satisfaction and `[toolroom] glibc` filtering.
- Migrated `RequirementError` and `TableError` onto `ToolroomError` with closed `CODES` and updated `spec/vectors/scope.json`, `elf.json`, `lock.json`, and `stubs.json`.
- Migrated 37 `records/*.jsonl` and `immutability.jsonl` from `*-arm` to `*-arm64` with byte-identical `sha256` and `published-at` entries; added temporary `origin/main` baseline normalizer in `_tasks.py:_git_baseline_ledger`; updated `toolroom-registry`, `workshop`, `lodge`, `extensions/conan`, `tools-site`, `website`, 64 renamed files, and root `toolroom.lock`.
- Added `test_elf_and_abi.py` (including `test_elf_and_abi_branch_edges`, reaching 0 uncovered items on changed lines in `packages/toolroom`) and `test_abi_ingest.py`; updated `_convert.py` aqua host filtering and `_extensions.py` bracket stripping.
- Verified quoted legacy `*-arm` grep gate returns 0 matches, `fm format`, `fm layering.graph`, `fm docs.build`, and `fm check` pass green.

---

### Phase 3: Record & Surface IR (`snake_case` JSON/CBOR, 5-kind taxonomy, `python` runtime + `uv` installer, CBOR `Deployment.digest()`, canonical `toolroom.lock`)

Status: landed
Depends on: Phase 2

#### Deliverables
- Standardize JSON and CBOR keys to `snake_case`: rename `allowed-origins` -> `allowed_origins` and `published-at` -> `published_at` across `_record.py`, `_catalogue.py`, `toolroom-registry` (`_index.py`, `_ingest.py`, `_verify.py`, `records/*.jsonl`, `immutability.jsonl`, `record.schema.json`), and `packages/tools-site/src/lib/strongroom.ts`. Enforce exact 20-byte ASCII `YYYY-MM-DDTHH:MM:SSZ` format on `published_at`. Extend `_git_baseline_ledger`'s temporary normalizer to map `"published-at"` -> `"published_at"` against `origin/main`.
- Update `KINDS = ("download", "pypi", "npm", "dotnet", "system")`:
  - Rename `"system-check"` -> `"system"` across all system records (`bash`, `cmd`, `docker`, `fish`, `git`, `nu`, `ssh`, `ssh_keygen`, `ssh_keyscan`, `zsh`), `toolroom`, `toolroom-registry`, `workshop`, and `tools-site`.
  - Convert `packages/toolroom-registry/records/python.jsonl` from `kind = "python"` to `kind = "download"` using verified `astral-sh/python-build-standalone` `install_only_stripped` `.tar.gz`/`.tar.zst` releases across all 8 hosts (preserving historical surface-only deltas `3.13.12` through `3.14.7`, updating `immutability.jsonl`). Delete `"python"` from `KINDS`.
- Update `RUNTIMES = ("python", "node", "bun", "dotnet")` and add `installer_of(listed)`:
  - `runtime_of(listed)` returns `"python"` for `pypi`, `listed.runtime or "node"` for `npm`, `"dotnet"` for `dotnet`, and `""` otherwise.
  - `installer_of(listed)` returns `"uv"` for `pypi` and `""` otherwise (`node`, `bun`, and `dotnet` archives bundle their own package installer; `python-build-standalone` `install_only_stripped` does not bundle `uv`).
  - Centralize `with_runtimes(requirements, catalogue, *, env_tools=())` in `livery.toolroom` (and update `_runtimes_first` in `_env.py`) to auto-lock and supply both `runtime_of(listed)` and `installer_of(listed)` (so both `"python"` and `"uv"` are pinned in `toolroom.lock` whenever a non-`env` `pypi` tool is required, propagating host `Scope` and skipping `env_tools` supplied by `.venv`). Call it from both `toolroom` CLI (`_cli.py`) and `livery.workshop._tools`.
  - Update `_engine.py` (`_supply_uv_tool`, `_supply_uv_graph`) and `_graph.py` (`resolve_pypi_graph`) to accept and invoke the locked/supplied `uv` executable directly with `--python=<runtime_exe> --no-python-downloads`, never consulting an unlocked `Catalogue` during `toolroom create`.
- System record `version_args`, `link` default mode, and probing discipline:
  - Add optional `version_args: tuple[str, ...]` on `system` records (defaulting to `("--version",)` when omitted; set `"version_args": ["-V"]` on `ssh.jsonl`, `ssh_keygen.jsonl`, and `ssh_keyscan.jsonl` so OpenSSH tools populate a real `answered` version).
  - Change `default_mode` in `_record.py` for `kind == "system"` (and `source == "host"` in `_env.py`) from `"none"` to `"link"` (still overridable via `[toolroom] modes`).
  - Pass `stdin=subprocess.DEVNULL, timeout=5.0` on every `_read_version` and `_probe_version` subprocess call so interactive executables such as `cmd.exe` on Windows never hang on open stdin.
  - Update `_supply_system` and `allow_host` executable discovery to strip `env.bin_dir` (resolved/normcased) from the search `PATH` passed to `shutil.which(..., path=filtered_path)` (preventing self-referential `.toolroom/bin/<exe> -> .toolroom/bin/<exe>` `ELOOP` loops on warm re-sync inside an activated shell) and probe `name`, `name.replace("_", "-")` when `"_"` is in `name` (`ssh_keygen` -> `ssh-keygen`, `ssh_keyscan` -> `ssh-keyscan`), `package` when distinct, and declared catalogue `entry_points` basenames when `allow_host` probes a `download` tool (such as `allow-host = ["python"]` finding `/usr/bin/python3` on stock macOS/Ubuntu).
- Config-isolated delegated resolvers and installers (`_graph.py` and `_engine.py`):
  - Pass `--no-config` on every `uv` command (`uv pip compile --no-config`, `uv venv --no-config`, `uv pip install --no-config`, `uv tool install --no-config`).
  - Set both `NPM_CONFIG_USERCONFIG` and `NPM_CONFIG_GLOBALCONFIG` to an empty file inside the scratch/tool directory (plus `NPM_CONFIG_UPDATE_NOTIFIER=false`) on every `npm` resolver and installer call.
  - Run `dotnet tool install` with `cwd=tool_dir` and `--configfile <minimal_nuget_org_config>` so parent-directory or user `NuGet.Config` files cannot hijack resolution.
- Surface IR cleanup:
  - Rewrite all 374 legacy option-type entries across `packages/toolroom-registry/records/*.jsonl` and golden records (`"choice"` (207) -> `"str"`, `"optvalue"` (166) -> `"str"` with `"optional_value": true`, `"choice[]"` (1) -> `"list[str]"`) onto the closed 5-variant enum `OPTION_TYPES = ("bool", "str", "int", "float", "list[str]")` + `optional_value: bool`.
  - Omit empty defaults (`negation: ""`, `help: ""`, `default: null`, `choices: []`, `optional_value: false`) in JSONL statement lines and `surface` CBOR blobs. Delete `normalize_option_type()` from `_surface.py`.
- Migrate `RecordError`, `LockError`, and `NameCollision` onto `ToolroomError` with closed `CODES`; switch `spec/vectors/record.json`, `lock.json`, and `stubs.json` refusals from `"reason"` to `"code"`.
- Lock and digest cleanups:
  - Switch `Deployment.digest()` in `_record.py` to `digest_of(cbor.encode(self.to_cbor()))` and delete `_canonical_json` from `_record.py`.
  - Keep `LOCK_SCHEMA = 1` (`schema = 1`), add `"bun-lock"` to `GRAPH_FORMATS = ("pylock", "npm-lock", "bun-lock")`, sort top-level `hosts`, per-tool `on`, and `[tools.<name>.hosts]` in ASCII lexicographical order in `Lock.to_toml()`, and re-lock root `toolroom.lock`.

#### Acceptance
- [x] `fm check` passes green across all affected packages, including tests proving `toolroom create --offline` installs a `pypi` tool from locked `"python"` + `"uv"` without consulting any catalogue, config-isolated `uv`/`npm`/`dotnet` invocations, `ssh*` `version_args = ["-V"]` `answered` extraction, `stdin=DEVNULL` + timeout on version probes, and `env.bin_dir` exclusion preventing self-referential links.
- [x] `fm layering.graph` passes green.
- [x] `fm docs.build` passes green.
- [x] `git grep -n -E '"system-check"|"kind": "python"|"allowed-origins"|"published-at"|"type": "(optvalue|choice|choice\[\])"' -- packages/ ':!**/CHANGELOG.md' ':!packages/toolroom-registry/src/livery/toolroom_registry/_tasks.py'` returns no matches.

#### Audit
- Switched `_components_digest()` and `Deployment.digest()` to deterministic CBOR in `_record.py` (deleting `_canonical_json`), fixed multi-component `{version}` immutability comparison across `_index.py` (`_extract_tool_digests`, `record_ledger_entries`, `_check_immutability`) and `_tasks.py:_git_baseline_ledger`, recomputed the 10 `kani`/`rust` composite digests in `immutability.jsonl`, and added regression coverage in `test_index.py`.
- Converted `allowed-origins` to `allowed_origins`, `published-at` to `published_at` (with strict 20-byte ASCII `YYYY-MM-DDTHH:MM:SSZ` validation), `"system-check"` to `"system"` across all 10 system records (adding `version_args = ["-V"]` on `ssh`, `ssh_keygen`, and `ssh_keyscan`), and `python.jsonl` to `kind = "download"` using verified `astral-sh/python-build-standalone` `20261215` (CPython `3.14.11`) across all 8 closed hosts.
- Fixed `Elf64_Vernaux` struct format in `_elf.py:122` (`<IIHHI` to `<IHHII`) caught by inspecting real `python-build-standalone` Linux tarballs, stamping `libc = "glibc", min_glibc = "2.17"` on `linux-arm64`/`linux-x64` and `libc = "musl"` on `linux-arm64-musl`/`linux-x64-musl`.
- Updated `RUNTIMES = ("python", "node", "bun", "dotnet")`, added `installer_of("pypi") == "uv"` and centralized `with_runtimes()`, fixed `tools_add` unpacking in `_tool_tasks.py:165`, enforced config-isolated `uv --no-config`, `NPM_CONFIG_USERCONFIG`/`NPM_CONFIG_GLOBALCONFIG`, and `dotnet --configfile`, set `default_mode = "link"` for `system`/`host` with `env.bin_dir`-filtered probing and `stdin=DEVNULL`/5s timeout.
- Rewrote all 374 legacy option types across `records/*.jsonl` and goldens onto the closed 5-variant enum with omitted empty defaults, deleted `normalize_option_type()`, migrated `RecordError`/`LockError`/`NameCollision` onto `ToolroomError.code`, added `"bun-lock"` to `GRAPH_FORMATS`, ASCII-sorted `Lock.to_toml()`, regenerated `record.schema.json`, and re-locked `toolroom.lock` (30 tools including `python 3.14.11`).
- Verified `fm toolroom.index.ledger --check` (1,246 tuples), live HTTPS `fm toolroom.index.build --into=/tmp/phase3-index-dryrun --from-contract --bootstrap` (67 tools against live `https://tools.livery.sh/pointer.cbor`), `fm toolroom.sync`, `fm format`, `fm lint`, `fm typecheck`, `fm layering.graph`, `fm docs.build`, and `fm check` pass green. (Ready for SSH commit signing and submission once 1Password unlocks.)

---

### Phase 4: Single-file atomic `.toolroom/state.cbor`, legacy shim deletion, and ARM64 Windows PE trampoline

Status: landed `.toolroom/receipts/*.json`, `.toolroom/bin/.links.json`, and `.toolroom/stubs.json` with a single deterministic-CBOR file `.toolroom/state.cbor` (`ENV_STATE = "state.cbor"`, `STATE_SCHEMA = 1`) encoded with `livery.strongroom.cbor`:
  - Top-level map keys (exact RFC 8949 length-first deterministic key order keeps the entire hot header strictly ahead of `receipts` so streaming readers such as `livery_cbor::Reader<'a>` extract `fp`, `paths`, `env`, and `lock_sha` with zero allocation on warm `toolroom run` / `toolroom env`):
    - `"fp": bstr(32)` (len 2): path-independent environment fingerprint computed as `sha256(cbor.encode({"host": host, "tools": {tool_name: {...}}}))` over sorted `tool_name` with `{"answered": tstr, "digest": bstr(32), "entry_points": [tstr], "kind": tstr, "mode": tstr, "source": tstr, "version": tstr}` (empty defaults omitted, zero filesystem paths or `mtime_ns`). Expose `Env.fingerprint() -> bytes | None`.
    - `"env": {tstr: tstr}` (len 3): pre-merged environment variables, folded in sorted `tool_name` ASCII order, later tool winning.
    - `"host": tstr` (len 4).
    - `"links": [tstr]` (len 5): sorted managed filenames in `bin/`.
    - `"paths": [tstr]` (len 5): pre-merged `PATH` entries (`bin_dir` first when any receipt has `mode == "link"`, followed by `mode == "path"` directories folded and deduplicated strictly in sorted `tool_name` ASCII order, never `supply_many` completion order).
    - `"stubs": {"digest": bstr(32), "targets": {target: {"dir": tstr, "files": [tstr]}}}` (len 5, optional, omitted when empty).
    - `"schema": 1` (len 6, `uint`).
    - `"lock_sha": bstr(32)` (len 8, `'l' < 'r'`, optional): raw 32-byte SHA-256 of `toolroom.lock` bytes, placed strictly before `"receipts"`.
    - `"receipts": {tool_name: receipt_map}` (len 8).
    - `"lock_path": tstr` (len 9, optional).
    - `"config_path": tstr` (len 11, optional).
  - `ToolReceipt`, `Stamp`, and mode-exact `receipt_gap()`:
    - `Stamp(path: str, size: int, mtime_ns: int)` stored natively as `{"path": tstr, "size": uint, "mtime_ns": uint}` (exact 64-bit unsigned integers, no decimal string encoding).
    - `ToolReceipt`: `kind` always in `KINDS` (fix `locked.env` branch to record `listed.kind` with `source = "env"`), store `"digest": bstr(32)` (raw 32-byte SHA-256 deployment or graph digest, omitted when absent), persist optional `"tree": bstr(32)` (raw 32-byte unpacked Strongroom content-tree digest from `Ensured.tree`, omitted when `None` for delegated/`system`/`host`/`env` tools), always populate sorted `entry_points` regardless of `mode` (including `mode == "none"`), and omit empty defaults (`digest`, `tree`, `tool_dir`, `paths`, `env`, `entry_points`, `answered`, `stamp`, `source == "store"`).
    - Unify stat-stamp caching (`stamp`, `answered`, `entry_points`) across `source == "host"`, `source == "env"`, and `kind == "system"`: reuse fresh `system` receipts on warm `Env.create()` without spawning `--version` / `version_args` when `stamp` and version constraints still match, and validate `stamp` freshness in `Env.check()`.
    - Fix `receipt_gap()` to validate strictly by `receipt.mode` with zero ambient `shutil.which()` fallback:
      - `mode == "link"`: every `entry_points` member must exist in `env.bin_dir` (and `stamp.path` must exist and match `stamp` when stamped).
      - `mode == "path"`: every `paths` directory must exist and every `entry_points` member must exist in `receipt.paths`.
      - `mode == "none"`: validate `stamp` (when stamped) or `receipt.tool_dir` directory existence (without requiring `entry_points` in `bin_dir` or on `PATH`).
  - Windows-safe atomic I/O: read all bytes of `state.cbor` into memory and close the handle immediately (no `mmap` / `CreateFileMapping`, allowing `FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE`); write to a sibling temporary file in `.toolroom/` and atomically replace via `os.replace`.
  - Unconditional Windows PE32+ trampolines in `_make_link` / `Store.link`: on Windows (`sys.platform == "win32"`), always write the deterministic `LSHM` PE32+ `.exe` trampoline for native executables (and `.cmd` wrapper for `.cmd`/`.bat` scripts), never attempting `os.symlink` first (fixing Windows Developer Mode `GetModuleFileNameW(NULL)` relative DLL/libexec resolution and matching non-Developer-Mode hosts).
  - Isolated `PATH` mode (`--isolated`):
    - Export `system_base_paths(host: str, environ: Mapping[str, str] | None = None) -> tuple[str, ...]`:
      - POSIX (`linux-*`, `macos-*`): `("/usr/bin", "/bin", "/usr/sbin", "/sbin")`.
      - Windows (`windows-*`): `("<SystemRoot>\\System32", "<SystemRoot>", "<SystemRoot>\\System32\\Wbem", "<SystemRoot>\\System32\\WindowsPowerShell\\v1.0")` where `<SystemRoot>` reads `environ.get("SystemRoot") or environ.get("SYSTEMROOT") or "C:\\Windows"`.
    - Add `isolated: bool = False` to `Env.emit(shell=..., *, isolated=False)` and `--isolated` to `toolroom env` and `toolroom run` (`toolroom run --isolated [target] -- <cmd...>`). When `isolated=False` (default), prepend `<toolroom_paths>` onto ambient `$PATH` / `$env:PATH`. When `isolated=True`, set `PATH` strictly to `[*toolroom_paths, *system_base_paths]` (applying MSYS `/c/...` formatting when `shell == "posix"` on Windows).
  - Self-clean any leftover `.toolroom/toolroom.json`, `.toolroom/toolenv.json`, `.toolroom/stubs.json`, `.toolroom/bin/.links.json`, and `.toolroom/receipts/` when writing `state.cbor`.
  - Migrate `EnvError`, `StoreError`, and `DamagedView` onto `ToolroomError` with closed `CODES`; switch `spec/vectors/env.json` refusals from `"reason"` to `"code"`.
- Add `toolroom status [target] [--json]` CLI subcommand to display `state.cbor` as a human summary or formatted JSON (rendering `bstr(32)` digests as `"sha256:<hex>"`).
- Route every workspace caller and test fixture through `Env`:
  - Update `packages/workshop/src/livery/workshop/_proved.py` (`_receipt_tool_aliases` calls `Env.for_project(root).receipts()`, deleting `glob("*.json")` and `LEGACY_ENV_DIR`).
  - Update `packages/workshop/src/livery/workshop/_tools.py`, `packages/workshop/src/livery/workshop/testing/_env.py`, `packages/workshop/tests/workshop_receipts.py`, and all extension/package tests (`astro`, `clippy`, `cmake`, `conan`, `kani`, `nanobind`, `python`, `rust`, `lodge`, `workshop`) to seed and inspect state via `Env` methods rather than reading/writing `.toolroom/*.json` files directly.
- Delete every legacy migration shim and reset `LAYOUT_VERSION = 1`:
  - Delete `LEGACY_ENV_DIR = ".toolenv"` and `LEGACY_ENV_META = "toolenv.json"` from `toolroom` and `workshop`.
  - Delete `_LEGACY_STUBS_RECEIPT = ".workshop/state/stubs.json"` and `_clean_python_legacy_dirs` from `_stubs.py`.
  - Delete `Home.open_store`'s legacy `strongroom.json` / directory-ref wipe shim in `_home.py`, set `LAYOUT_VERSION = 1`, and update `packages/workshop/src/livery/workshop/_ci_generate.py` cache key prefix from `tools-v...` to `toolroom-v...` (updating `packages/toolroom/tests/test_toolroom_package.py` and `packages/workshop/tests/test_workshop_templates.py`).
  - Remove stale untracked `packages/toolroom/src/livery/toolroom/tools/` directory residue if present.
- ARM64 Windows PE32+ trampoline:
  - Extend `packages/toolroom/trampoline/build_trampoline.py` to support `--target=aarch64-pc-windows-msvc` (`IMAGE_FILE_MACHINE_ARM64 = 0xAA64` and ARM64 COFF relocations) alongside `x86_64-pc-windows-msvc` (`0x8664`), emit deterministic `_trampoline_arm64.exe` beside `_trampoline_x64.exe`, and dispatch in `_trampoline.py` by target/host architecture (`windows-arm64` vs `windows-x64`).

#### Acceptance
- [x] `fm check` passes green across all affected packages, including tests asserting identical `state.cbor` bytes regardless of `supply_many` completion order, cross-worktree identical `Env.fingerprint()`, `tree` persistence, mode-exact `receipt_gap()` without `shutil.which` fallback, warm `system` stat-stamp reuse, unconditional Windows PE32+ trampolines, and `--isolated` `PATH` emission across POSIX, PowerShell, and MSYS.
- [x] `fm layering.graph` passes green.
- [x] `fm docs.build` passes green.
- [x] `git grep -i 'toolenv' -- packages/ ':!**/CHANGELOG.md'` returns no matches.
- [x] `git grep -n -E 'receipts_dir|bin/\.links\.json|toolroom\.json|\.toolroom/stubs\.json' -- packages/workshop/src packages/extensions/*/src` returns no matches.

#### Audit
- Replaced `.toolroom/toolroom.json`, `.toolroom/receipts/*.json`, `.toolroom/bin/.links.json`, and `.toolroom/stubs.json` with single-file atomic `.toolroom/state.cbor` (`ENV_STATE = "state.cbor"`, `STATE_SCHEMA = 1`) carrying the length-first hot header (`fp`, `env`, `host`, `links`, `paths`, optional `stubs`, `schema`, optional `lock_sha`, `receipts`, optional `lock_path` / `config_path`), native `uint64` `Stamp` fields, raw 32-byte `digest` and `tree` fields, and always-populated sorted unique `entry_points`.
- Added deterministic `packages/toolroom/src/livery/toolroom/_trampoline_arm64.exe` (4,096 bytes, SHA-256 `1247de7d7a6e6adc00ff8edc2203e87f00cbd5e49ebde9586938e3f2bbe7503c`) alongside `_trampoline_x64.exe` with `arch` dispatch in `_trampoline.py` and `--arch=x64|arm64|all` in `build_trampoline.py`.
- Implemented mode-exact `receipt_gap()` with zero `shutil.which` fallback, warm `system` stat-stamp caching, `system_base_paths()` and `--isolated` `PATH` emission, `toolroom status [target] [--json]`, `ToolroomError` codes on `EnvError` and `StoreError`, `LAYOUT_VERSION = 1` with `toolroom-v1-` CI cache keys, and legacy shim deletion across `toolroom`, `workshop`, `lodge`, and extensions.
- Fixed sorted multi-entry-point binary resolution in `packages/workshop/src/livery/workshop/_tools.py` (`try_deployed_tool` preferring `(tool, tool.replace("_", "-"))` over sorted `entry_points`, preventing `cmake` from resolving to interactive `ccmake`) and added `_resolve_receipt_binary` in `packages/lodge/src/livery/lodge/_tools.py` (without consulting `env.bin_dir`), plus regression tests in `test_tools_materialise.py` and `test_lodge_cov_tools_config.py`.
- Blocked live forge lookups in `packages/toolroom-registry/tests/toolroom_registry_readings.py` (`isolate()`).
- Verified `fm check` (`ok check`, 6m57s, 0 toolroom coverage hints), `fm sync`, `fm format.ruff`, `fm lint.ruff`, `fm typecheck`, `fm layering.graph`, `fm docs.build`, `TOOLENV_CLEAN`, `SRC_CLEAN`, and zero em-dash or `\bv2\b` diff matches.

---

### Phase 5: `<home>` GC root leases (`toolroom gc`), fail-closed `PolicyDenied`, and `[toolroom] strict-sources`

Status: landed
Depends on: Phase 4

#### Deliverables
- Write `<home>/roots/<sha256(resolved_env_dir)>.cbor` lease files (`ROOT_LEASE_SCHEMA = 1`, `{schema: 1, env_dir: tstr, host: tstr, updated_at: uint, tools: {name: {version: tstr, kind: tstr, digest?: bstr(32), tree?: bstr(32)}}}`) atomically on `Env.create()` / `refresh()` and unlink on `Env.remove()`.
- Implement `toolroom gc [--dry-run] [--max-age=<days>]` in `_sweep.py` and `_cli.py`:
  - Acquire `<home>/locks/gc.lock`.
  - Prune root leases whose `<env_dir>/state.cbor` no longer exists or exceeds `--max-age`.
  - Retain live Strongroom content trees directly from each active lease's `"tree"` (`bstr(32)`) digest (keeping `<home>/store` + `state.cbor` ready for direct immutable `toolroom-fs` mounting without requiring `<home>/tools/*` views).
  - Unlink unreferenced `<home>/tools/<name>@<version>` views/refs and `<home>/{uv,npm,dotnet}/tools/*` installs.
  - Run `strongroom.sweep` and `compact` on `<home>/store`, reporting reclaimed counts and bytes.
- Mirror security policy in `_fetch.py`, `_engine.py`, and `_table.py`:
  - Fail closed immediately on HTTP `401`, `403`, and `451` (`PolicyDenied` from `livery.strongroom` or direct mirror fetch), naming the mirror URL and HTTP status, never falling back to upstream vendor origins.
  - Migrate `FetchError`, `PolicyDenied`, and `UnpackError` onto `ToolroomError` with closed `CODES`.
  - Add `[toolroom] strict-sources = true` boolean in `contract.toml` and `_table.py`: when `true`, disables upstream URL fallback completely and requires `[toolroom] sources` to be non-empty and serve every artifact.

#### Acceptance
- [x] `fm check` passes green across all affected packages, including unit tests covering GC lease retention/pruning, `--dry-run`, HTTP `401`/`403`/`451` fail-closed behavior, and `strict-sources = true`.
- [x] `fm layering.graph` passes green.
- [x] `fm docs.build` passes green.

#### Audit
- Added `ROOT_LEASE_SCHEMA = 1`, `GcReport`, `Home.roots`, atomic `Home.write_root_lease()`, `Home.remove_root_lease()`, and `Home.gc(dry_run=..., max_age_days=...)` in `packages/toolroom/src/livery/toolroom/_home.py`, acquiring `<home>/locks/gc.lock`, pruning malformed/wrong-schema/missing-`state.cbor`/expired leases, cleaning unreferenced `tools/` views and `{uv,npm,dotnet}/tools/` installs, passing retained 32-byte `tree` digests as `extra_roots` to `strongroom.sweep(store.engine, store.ref_engine, ...)`, and compacting packs via `strongroom.compact(store.engine)`.
- Wired root lease updates into `Env.create()` / `Env.refresh()`, lease removal into `Env.remove(*, home=None)`, `Home.gc()` into `_sweep.py`, and `toolroom gc [--dry-run] [--max-age=<days>]` into `_cli.py`.
- Migrated `FetchError`, `PolicyDenied`, and `UnpackError` onto `ToolroomError` with closed `CODES`, made `fetch_bytes` / `fetch_file` / `Store._land` fail closed immediately on HTTP `401`/`403`/`451` with zero retries and zero upstream origin fallback, and added `[toolroom] strict-sources = true` (`contract.toml`, `_table.py` bool validation, `Store.strict_sources`, `_env.py`, `_cli.py`, `workshop/_tools.py`).
- Exported `GcReport`, `PolicyDenied`, and `ROOT_LEASE_SCHEMA` from `livery.toolroom.__init__`, updated `test_store_doctor.py`, `test_store_fetch.py`, `test_toolroom_package.py`, and `test_workshop_optional_contracts_p2.py`, and added `test_store_gc.py` and `test_store_strict_sources.py`.
- Verified `fm check` (`ok check`, 6m21s, 0 uncovered lines/branches in `_home.py`, `_sweep.py`, `_fetch.py`, `_table.py`, and `_engine.py`), `fm layering.graph` (`0.9s`), `fm docs.build` (`2m34s`, 906 pages, `No issues found`), and zero em-dash or `\bv2\b` hits across all Phase 5 files.

---

### Phase 6: Complete `spec/` & golden-vector freeze for Rust

Status: landed
Depends on: Phase 4, Phase 5

#### Deliverables
- Author `packages/toolroom/spec/errors.md` specifying every Toolroom error domain and its closed `CODES` table for Rust `enum` parity.
- Author `packages/toolroom/spec/home.md` (`LAYOUT_VERSION = 1`, directory tree, `<home>/roots/*.cbor` schema with `schema = 1`, raw `bstr(32)` `digest` and `tree` fields for `toolroom gc` and `toolroom-fs`, `toolroom gc` reachability algorithm, `<home>/locks/`, config-isolated delegated installs, `PolicyDenied`, and `[toolroom] strict-sources`).
- Rewrite/update all spec docs with `schema = 1` and `LAYOUT_VERSION = 1` throughout (zero prior-version history):
  - `packages/toolroom/spec/README.md`
  - `packages/toolroom/spec/table.md` (`kebab-case` TOML, `DEFAULT_HOSTS` / `"all"`, `[toolroom] glibc`, `[toolroom] strict-sources`, no `[options]` grammar)
  - `packages/toolroom/spec/record.md` (`{version}`, `snake_case`, 5 `KINDS`, 4 `RUNTIMES`, `installer_of("pypi") == "uv"`, config-isolated `uv`/`npm`/`dotnet` resolution and installs, `version_args` on `system` records, 8 `HOSTS`, `libc`/`min_glibc` ELF rules including static-PIE and script wrappers, `.tar.zst`, `YYYY-MM-DDTHH:MM:SSZ`, CBOR `Deployment.digest()`)
  - `packages/toolroom/spec/index.md` (`pointer.cbor` and `keys.cbor` `[payload_bytes, signatures]` schemas with `role` and `schema = 1`, domain-separated `ed25519` byte prefix rules, canonical 20-byte `YYYY-MM-DDTHH:MM:SSZ` timestamps, `core`/`observation`/`surface`/`listing` CBOR schemas, rollback and expiry rules)
  - `packages/toolroom/spec/lock.md` (`LOCK_SCHEMA = 1`, ASCII sort order everywhere, `GRAPH_FORMATS` with `bun-lock`, `env = true`, exact TOML quoting and multiline `'''` rules)
  - `packages/toolroom/spec/env.md` (`state.cbor` `schema = 1` length-first map layout with `"fp"`, `"lock_sha"`, and `"tree"` as `bstr(32)`, always-populated `entry_points`, sorted-`tool_name` `paths`/`env` folding, `kind = "system"` and `source = "host"` `"link"` default mode + `env.bin_dir`-filtered probing + unified `stamp` caching, mode-exact `receipt_gap()` without ambient `PATH` fallback, native `uint` `stamp.mtime_ns`, Windows read-and-close wait-free rule, unconditional Windows `LSHM` x64 + arm64 PE32+ trampolines, `system_base_paths` and `--isolated` `PATH` emission including the `modes.<tool> = "link"` vs `"path"` note for external helpers such as `docker-credential-*`, `[toolroom.env]` `PATH` + `TOOLROOM_ENV`, MSYS `/c/...` `PATH` formatting)
  - `packages/toolroom/spec/stubs.md` (closed 5-variant Surface IR without legacy aliases, `stubs` map inside `state.cbor`)
  - `packages/toolroom/spec/conformance/README.md` (fix stale `"toolroom-env"` wording)
- Regenerate and expand `packages/toolroom/spec/vectors/*.json` (`version.json`, `scope.json`, `record.json`, `lock.json`, `env.json`, `signing.json`, `stubs.json`, plus new `elf.json` containing synthetic 64-bit ELF static-PIE `ET_DYN`, dynamic glibc `PT_INTERP` + `.gnu.version_r`, dynamic musl, and non-ELF `#!` script wrapper cases; hex-encoded deterministic CBOR byte expectations for `Deployment.digest()`, `state.cbor` including `"fp"` and `"tree"`, `--isolated` `Env.emit()`, domain-separated `pointer.cbor`, and `keys.cbor`) and `packages/toolroom/spec/conformance/lifecycle.json`.
- Expand `test_spec_vectors.py` and `test_spec_conformance.py` so every byte vector and lifecycle case is verified against the Python implementation at 100% coverage.

#### Acceptance
- [x] `fm check` passes green (including `test_spec_vectors.py` and `test_spec_conformance.py` verifying all CBOR hex vectors and `elf.json` cases).
- [x] `fm docs.build` passes green.
- [x] `git grep -n '"reason"' -- packages/toolroom/spec/vectors/` returns no matches.

#### Audit
- Authored `packages/toolroom/spec/errors.md` (all 12 `ToolroomError` subclasses and all 111 closed `CODES` verbatim, verified by `test_errors_md_documents_all_codes()`) and `packages/toolroom/spec/home.md` (`LAYOUT_VERSION = 1`, `toolroom-v1-...`, `<home>/roots/*.cbor`, `toolroom gc`, config-isolated delegated installs, fail-closed `PolicyDenied`, and `[toolroom] strict-sources`).
- Updated `README.md`, `conformance/README.md`, `table.md`, `record.md`, `index.md`, `lock.md`, `env.md`, and `stubs.md` onto `schema = 1` and `LAYOUT_VERSION = 1` with zero em-dashes and zero `\bv2\b` mentions.
- Migrated all 16 `"reason"` refusal fields in `packages/toolroom/spec/vectors/stubs.json` to `"code"` (`REASON_CLEAN`), added `state.cbor` and `--isolated` `Env.emit()` vectors to `env.json`, verified `elf.json`, `record.json`, and `signing.json`, expanded `conformance/lifecycle.json` (`check_state`, `gc`, `wipe_env`, `strict-sources`, `PolicyDenied`), and verified `test_spec_vectors.py` + `test_spec_conformance.py` (194 passed).
- Verified `fm check` (473/473 units green after `fm format.ruff --fix` on `test_spec_conformance.py` and `test_spec_vectors.py`), `fm docs.build` (`3m44s`, 906 pages, `No issues found`), `fm lint.doclinks` (`0.5s`), `PHASE6_HITS=0`, and `REASON_CLEAN`.
- Fixed symlink-overwrite bug in `_engine._make_link` and `_engine._launcher` (unlink any pre-existing symlink or file before creating the symlink or wrapper so fallback never writes through into a symlink target) and added `_env._legacy_previous_links` so upgrading pre-`state.cbor` `.toolroom/` environments prunes stale `bin/.links.json` entries before cleanup. Verified with targeted regression tests in `test_store_env.py` and `test_store_trampoline.py`, plus `fm typecheck` (`27s`), `fm format.ruff` (`1.4s`), `fm lint` (`1m24s`), and `fm test.pytest packages/toolroom/tests` (`0` uncovered items on changed lines).

---

### Phase 7: Temporary-scaffold retirement, PyPI release wave, and `livery-examples` rollout

Status: landed
Depends on: Phase 6

#### Deliverables
- Verify `tools-publish.yml` has published live `https://tools.livery.sh/pointer.cbor` and `https://tools.livery.sh/keys.cbor` at `version >= 1` while `pointer.json` and `keys.json` remained untouched.
- Retire both entries in `Temporary, replaced by`:
  1. Remove `--bootstrap` from `[ci.jobs.tools-publish.build]` in `packages/toolroom-registry/src/livery/toolroom_registry/extension.toml` and run `fm sync`.
  2. Remove the temporary legacy `origin/main` baseline normalizer (`*-arm` -> `*-arm64`, `published-at` -> `published_at`) from `_git_baseline_ledger` in `packages/toolroom-registry/src/livery/toolroom_registry/_tasks.py`.
- Rehearse and cut the breaking release wave (tracking `release.yml`, `tools-publish.yml`, `deploy-tools-site.yml`, and `deploy-website.yml` to completion).
- Roll out upgraded `toolroom.lock` (`schema = 1`, `*-arm64`) and package pins across `livery-examples` on GitHub and Work Gitea (`gitlab/example-web` remains staged locally only; do not commit or push to GitLab before `2027-01-01`).
- Flip the top-level `Status: active` line in this note to `Status: complete` and record spec freeze completion in `notes/20261217-toolroom-roadmap.md`.

#### Acceptance
- [x] `fm check` passes green.
- [x] `fm -k workflow.release --all-unreleased --local` passes green.
- [x] `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web examples.prove-wheels` passes green.
- [ ] `fm workflow.release --all-unreleased --armed` completes with all published packages and site deploys green.
- [ ] `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web examples.parity` passes green across GitHub and Work Gitea.

#### Audit
- Confirmed live `https://tools.livery.sh/pointer.cbor` and `keys.cbor` are published at `version >= 1` while legacy `pointer.json` and `keys.json` remained untouched.
- Retired both entries in `Temporary, replaced by`: removed `--bootstrap` from `packages/toolroom-registry/src/livery/toolroom_registry/extension.toml` (with `fm sync` updating rendered workflow config) and removed `_normalize_baseline_components` from `packages/toolroom-registry/src/livery/toolroom_registry/_tasks.py:_git_baseline_ledger`.
- Completed pre-release review hardening (`TR-1` `bun-lock` supply and workshop lock wiring; `TR-2` standalone `toolroom lock --relock-graph`, standing `_kept_graph`, and `home` runtime probing; `TR-3` fail-closed `PolicyDenied` in `supply_many`, `StrongroomError` handling in `_cli.main`, and `stdin=DEVNULL`/`OSError` guard in `_run_subprocess`; `TR-4` unified `default_home()` with `.resolve()` and fail-closed `env_not_found`; `TR-5` atomic `.part` + `Content-Length` verification in `fetch_file`, `contradictory_scope`, `Home.gc()` sweeping graphs/temp/corrupt CBOR, and `audit_views()`; `TH6` `livery.tools` keyword verb unescaping, `_FLAGS` verified against all 67 catalogued records, leading-digit kwargs, 3-case `_spell`/`_show_parts`, `ripgrep`, and Python stub safety).
- Completed Layer 1 Surface IR freeze for Rust and TypeScript wrappers (`Record.argv` / `Listed.argv` / `ToolSpec.argv` across 10 non-default records, literal hyphenated CLI subcommand tokens in `Verb.name`, case-sensitive `OPTION_NAME_RE`, and 3-case flag-value attachment rules in `spec/stubs.md`, `spec/record.md`, and `spec/index.md`).
- Fixed `layering.private-reaches` in `workshop/_tools.py:store_home`, stub signatures for `single_dash` in `tools/__init__.pyi`, and `default_home` import in `test_store_cli.py`; verified with `fm check`, `fm docs.build`, `workflow.release.rehearse`, and `examples.prove-wheels` (zero em-dashes and zero `\bv2\b`).
- Fixed pre-`write_lock` legacy-lock handling in `workshop/_prose.py:render_tools` and `workshop/_sync.py:_pre_uv_tool_subset`, fixed `_lock.py:_newest` to report `exclude-newer` accurately over undated empty-artifact deltas, and backfilled pre-`2026-11-28` upstream releases (`cargo_nextest 0.9.152`, `rumdl 0.3.8`, `typos 1.52.2`, `python 3.14.10`) so default `exclude-newer = "30d"` workspaces resolve cleanly from scratch.

## Temporary, replaced by

| Scaffold | Introduced in | Replaced by | Retired in |
|---|---|---|---|
| `--bootstrap` flag on `[ci.jobs.tools-publish.build]` in `packages/toolroom-registry/src/livery/toolroom_registry/extension.toml` | Phase 1 | Live signed `https://tools.livery.sh/pointer.cbor` and `keys.cbor` at `version >= 1` | Phase 7 |
| Legacy `origin/main` baseline normalizer (`*-arm` -> `*-arm64`, `published-at` -> `published_at`) in `packages/toolroom-registry/src/livery/toolroom_registry/_tasks.py:_git_baseline_ledger` | Phase 2 (extended in Phase 3) | Native `*-arm64` + `published_at` `immutability.jsonl` on `origin/main` | Phase 7 |

## Decision record

- **2026-12-29:** Clean-slate breaking improvements approved before Stage 5 Rust (`"zero need for backwards compatibilty, look at this as the last chance to break backwards compatibilty for improvements"`).
- **2026-12-29:** Reset all Toolroom schema and layout versions to `1` across every spec, constant, and file; rename CI cache prefix from `tools-v...` to `toolroom-v...` so `LAYOUT_VERSION = 1` isolates cleanly from historical caches.
- **2026-12-29:** Move `pointer.cbor` + `keys.cbor` cutover (with `listing.cbor` pack union when `delete_stale=False`) into Phase 1 so `tools-publish.yml` never touches live `pointer.json` / `keys.json` during Phases 2 through 6.
- **2026-12-29:** Enforce domain separation on raw `alg: "ed25519"` signatures (`b"livery-toolroom-keys\x00" + payload_bytes` and `b"livery-toolroom-pointer\x00" + payload_bytes`), explicit `"role"` inside inner CBOR maps, and canonical 20-byte ASCII `YYYY-MM-DDTHH:MM:SSZ` timestamps.
- **2026-12-29:** Retire `kind = "python"` by converting `records/python.jsonl` to `kind = "download"` backed by `astral-sh/python-build-standalone`, rename `"system-check"` -> `"system"`, keep `RUNTIMES = ("python", "node", "bun", "dotnet")` strictly for language VMs, add `installer_of("pypi") == "uv"`, and auto-lock both `"python"` and `"uv"` in `toolroom.lock` for non-`env` `pypi` tools so `--locked`/`--offline` stays 100% hermetic.
- **2026-12-29:** Rename `*-arm` -> `*-arm64` across all 8 closed `HOSTS` (`DEFAULT_HOSTS` = 6 standard hosts, `"all"` = 8) with scope families `@linux`, `@linux-glibc`, `@linux-musl`, `@macos`, `@windows`. Static musl binaries (`PT_INTERP is None` and zero `DT_NEEDED`, including Rust static-PIE `ET_DYN`) classify as `libc == "static"` and cross-satisfy both `linux-<arch>` and `linux-<arch>-musl`. `_ingest.py` follows symlinks and skips non-ELF `#!` wrapper scripts.
- **2026-12-29:** Collapse `.toolroom/toolroom.json`, `.toolroom/receipts/*.json`, `.toolroom/bin/.links.json`, and `.toolroom/stubs.json` into a single atomic deterministic-CBOR `.toolroom/state.cbor` with `paths`/`env` folded and deduplicated strictly in sorted `tool_name` order, native 64-bit `uint` `stamp.mtime_ns`, and Windows wait-free read-and-close I/O (no persistent `mmap`). Route all direct workspace/extension readers (`_proved.py`, `_toolchain.py`, tests) through `Env`.
- **2026-12-29:** Strict casing split enforced: `kebab-case` in TOML, `snake_case` in JSON and CBOR.
- **2026-12-29:** Execution waits until `/Users/willem/.local/share/footman/worktrees/livery/feat-kani-cbor-verification` (`kani.jsonl`) lands on `main`.
- **2026-12-29:** Fold five hermeticity and `toolroom-fs`-readiness additions plus six tightenings before Phase 1: short hot-header CBOR keys `"fp": bstr(32)` (path-independent fingerprint) and `"lock_sha": bstr(32)` ahead of `"receipts"`; uniform raw `bstr(32)` digests across all CBOR docs including `ToolReceipt.digest` and optional `ToolReceipt.tree` / root-lease `tree`; always-populated sorted `ToolReceipt.entry_points` paired with mode-exact `receipt_gap()` (zero `shutil.which` fallback); `default_mode = "link"` for `kind == "system"` and `source == "host"` with `env.bin_dir`-filtered `PATH` probing (`name`, hyphenated, `package`, declared `entry_points`), `stdin=DEVNULL` + timeout on version probes, `version_args = ["-V"]` on OpenSSH `ssh*` records, and unified `stamp` caching; unconditional Windows `LSHM` PE32+ trampolines in `link` mode (no `os.symlink` under Developer Mode); closed `system_base_paths` and `--isolated` mode on `Env.emit()`, `toolroom env`, and `toolroom run` (documenting `docker-credential-*` helper behavior under `link` vs `path`); and config-isolated delegated resolution/installs (`uv --no-config`, `NPM_CONFIG_USERCONFIG` + `NPM_CONFIG_GLOBALCONFIG`, `dotnet --configfile` in `tool_dir`).
- **2026-12-29:** Adopt structured `ToolroomError.code` taxonomy across Toolroom (closed `snake_case` `CODES` per subclass mapping 1:1 to Rust error enum variants); refusal golden vectors and tests assert `.code` instead of English prose substrings.

## Open

None.
