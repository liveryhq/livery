# Toolroom review (`livery-toolroom`, `livery-tools`, and `livery-toolroom-registry`)

Status: complete (Part 1 `TR-1`..`TR-5` and `TH6` landed in `4349270a75`; remaining Parts 2 and 3 tracked in `notes/20261229-tools-and-registry-machinery-plan.md` and `notes/20261229-toolroom-registry-quality-plan.md`)

Verified against `main` at `3e0251fce2` (2026-12-29), after the Stage 2 three-way
package split (`169cb5e06b`), Plan 1B supply-chain hardening, and Phases 1-3 of
`notes/20261229-toolroom-architecture-and-spec-freeze-plan.md` (`6f76aa1488`,
`f714549303`, `cbef7803d7`).

Scope:
- `packages/toolroom/` (`livery-toolroom`, plus `workshop/_tools.py` consumer seam)
- `packages/tools/` (`livery-tools`, zero-dep typed CLI handles, plus
  `packages/toolroom/src/livery/toolroom/_stubs_python.py`)
- `packages/toolroom-registry/` (`livery-toolroom-registry`, records, `--help`
  extraction, converters, index builder, and R2 publisher)
- Cross-checked against pending Phases 4-7 of
  `notes/20261229-toolroom-architecture-and-spec-freeze-plan.md` and stale
  Phase W6 of `notes/20261221-work-loss-and-library-safety-plan.md`

---

## Part 1: `livery-toolroom` (`packages/toolroom`) - Pre-spec-freeze findings

The items below are still live at `3e0251fce2` and are **not** currently covered
by pending Phases 4-7 of
`notes/20261229-toolroom-architecture-and-spec-freeze-plan.md`. Folding them in
before Phase 6 freezes `packages/toolroom/spec/` avoids carrying defects into
the `livery-toolroom` Rust binary.

### 1. `bun-lock` graph resolution and supply are half-wired (`TR-1` / `T9`, High)

- **Where:**
  - `packages/toolroom/src/livery/toolroom/_engine.py:1352, 1386-1390`
  - `packages/workshop/src/livery/workshop/_tools.py:1041-1042`
  - `packages/toolroom/src/livery/toolroom/_home.py:209-214`
  - `packages/toolroom/src/livery/toolroom/_graph.py:234-268`
- **Verified state on `main` (`3e0251fce2`):**
  Phase 3 (`cbef7803d7`) added `"bun-lock"` to `GRAPH_FORMATS` and added
  `_resolve_bun_graph` in `_graph.py:234-268`, **but four gaps remain**:
  1. `_engine.py:1352` explicitly discards any `bun` graph at install time
     (`effective_graph = graph if runtime == "node" else None`) and runs
     unlocked `bun add --global <pkg>@<ver>` (`:1387`) against live npm instead
     of installing the verified `bun.lock` with `bun install --frozen-lockfile`!
  2. `packages/workshop/src/livery/workshop/_tools.py:1041-1042` still checks
     `if runtime != "node": return None, f"a graph of a {runtime} tool is not written yet"`,
     so `fm sync` / `fm toolroom.lock` still never writes a `bun-lock` graph.
  3. `Home.materialize_graph` (`_home.py:213-214`) names a `bun-lock` file
     `bun-lock-<sha256>` with no `.lock` extension.
  4. `_resolve_bun_graph` (`_graph.py:243`) does `_ = exclude_newer`, silently
     ignoring `[toolroom] exclude-newer` cooldowns without passing a release-age
     flag or emitting a note.
- **Fix:**
  Implement `_supply_bun_graph` in `_engine.py` (staging `package.json` +
  `bun.lock` and running `bun install --frozen-lockfile`, copying the package's
  declared `bin` launchers just like `_supply_npm_graph`), wire `_bun_executable`
  in `workshop/_tools.py:resolve_graph`, give `bun-lock` a clean
  `bun-<sha256>.lock` filename in `Home.materialize_graph`, and honour or
  explicitly enforce `exclude_newer` on `bun.lock` resolutions.

### 2. Standalone `toolroom lock` bypasses `with_graphs`, drops kept graphs, and never resolves `npm`/`bun` graphs (`TR-2` / `T11`, High)

- **Where:**
  - `packages/toolroom/src/livery/toolroom/_cli.py:178-195, 620-624`
  - `packages/toolroom/src/livery/toolroom/_graph.py:43-62, 165-168, 224-227, 260-263`
  - `packages/toolroom/src/livery/toolroom/_engine.py:1609, 1682`
- **Verified state on `main` (`3e0251fce2`):**
  `_cmd_lock` in `_cli.py:178-195` still runs a hand-rolled `resolve_graph(...)`
  loop instead of calling `with_graphs(..., kept=keep)`:
  1. Every `toolroom lock` re-resolves every `pypi` graph over the network even
     when versions stood in `keep`.
  2. It ignores `locked.env` (resolving graphs for `.venv`-backed tools).
  3. It never passes `node=`, `bun=`, `uv=`, or `runtime_exe=`, so standalone
     `toolroom lock` **always** prints `"node is not materialised here; the next
     lock writes it"` and never writes `npm` or `bun` graphs.
  4. Passing `--no-graphs` or `--offline` skips the loop after `resolve_lock`
     returned graphless `Locked` entries, silently **erasing** all previously
     committed graphs from `toolroom.lock`.
  5. `_run_resolver` (`_graph.py:51-61`) captures and discards `stderr`, hiding
     why `uv` / `npm` / `bun` failed; and `_engine.py:1609, 1682` tells
     standalone `toolroom` users to run `fm toolroom.lock --relock=<name>`
     (while `toolroom lock --relock` is a boolean upgrading all tool versions).
- **Fix:**
  Route `_cmd_lock` through `with_graphs(..., kept=keep)`, preserving `kept`
  graphs when `--no-graphs` or `--offline` is passed, supplying or locating the
  locked host `uv`/`python`/`node`/`bun` binaries from `home` when needed for
  graph resolution, surfacing trimmed resolver `stderr` in failure notes, and
  supporting `--relock-graph=<tool>` (or targeted `toolroom lock --upgrade <tool>`)
  with CLI-neutral error hints in `_engine.py`.

### 3. `supply_many`, `_run_subprocess`, and `_cli.py:main` miss `strongroom.StoreError`, `PolicyDenied`, and `OSError` (`TR-3` / `T6`, High)

- **Where:**
  - `packages/toolroom/src/livery/toolroom/_engine.py:294-312, 982-984, 1003`
  - `packages/toolroom/src/livery/toolroom/_env.py:676`
  - `packages/toolroom/src/livery/toolroom/_cli.py:803-815`
- **Verified state on `main` (`3e0251fce2`):**
  - `supply_many._run` (`_engine.py:982`) catches only `livery.toolroom.StoreError`.
    Any `livery.strongroom.StoreError` (`LockTimeout`, `RefConflict`,
    `ManifestError`, `FormatError`), `PolicyDenied`, or `OSError` (including
    `FileNotFoundError` from `_run_subprocess` at `:296`, which also lacks
    `stdin=subprocess.DEVNULL` and `timeout`) escapes `future.result()` at
    `:1003`, aborting the entire concurrent batch and discarding sibling
    results.
  - Note: Phase 5 (`20261229-toolroom-architecture-and-spec-freeze-plan.md:228`)
    requires `PolicyDenied` to fail closed immediately, whereas transient or
    per-tool `StrongroomError` / `OSError` in `supply_many` should be recorded
    in `SupplyResult.error` (except `PolicyDenied`, which should cancel/fail
    closed) and caught cleanly without a raw traceback in `_cli.py:main`.
- **Fix:**
  Add `stdin=subprocess.DEVNULL`, configurable timeout, and `OSError -> StoreError`
  wrapping to `_run_subprocess`; catch `(StoreError, StrongroomError, OSError)`
  in `supply_many._run` (re-raising `PolicyDenied` so enterprise mirror `401`/`403`/`451`
  refusals fail closed as required by Phase 5); and add `StrongroomError` +
  `ToolroomError` to `_cli.py:main`.

### 4. `fm` and standalone `toolroom` default to two different machine-wide stores, and `toolroom run/env <typo>` silently runs without an env (`TR-4`, Medium-High)

- **Where:**
  - `packages/toolroom/src/livery/toolroom/_cli.py:55-76, 86-98, 270-278, 353-371`
  - `packages/workshop/src/livery/workshop/_tools.py:714-725`
- **Verified state on `main` (`3e0251fce2`):**
  1. **Split default `Home`:** Standalone `toolroom` (`_cli.py:55-76`) uses
     `~/Library/Application Support/toolroom` on macOS, `~/.local/share/toolroom`
     on Linux, and `%LOCALAPPDATA%\toolroom` on Windows (and does not `.resolve()`
     relative `--home` / `TOOLROOM_HOME` paths, breaking relative symlinks into
     the store). Meanwhile, `fm` (`workshop/_tools.py:724`) ignores
     `TOOLROOM_HOME` and uses `Home.under(footman.data_dir())`
     (`~/.local/share/footman/toolroom` on macOS/Linux,
     `%LOCALAPPDATA%\footman\toolroom` on Windows). Every tool is downloaded
     twice, and Phase 5's `<home>/roots/*.cbor` GC leases will be split across
     two stores!
  2. **Silent typo fallback in `toolroom run` and `toolroom env`:**
     `_resolve_target` (`_cli.py:86-98`) returns `Env(Path("typo"))` when
     `typo` is neither an existing directory nor a named env under
     `<home>/envs/typo`. `_cmd_run` and `_cmd_env` then read empty `emission()`
     and silently execute the command from the host's ambient `PATH` (or print
     nothing with exit 0) instead of raising `EnvError(code="env_not_found")`.
- **Fix (Ruled 2026-12-29, Decision `2A`):**
  - Unify default `Home` resolution (`.resolve()`d) across `livery.toolroom` and
    `livery.workshop._tools.store_home()` before Phase 6 freezes `spec/home.md`:
    both standalone `toolroom` and `fm` share `~/.local/share/toolroom`
    (`$XDG_DATA_HOME/toolroom` when `XDG_DATA_HOME` is set) on both macOS and
    Linux, and `%LOCALAPPDATA%\toolroom` on Windows. `TOOLROOM_HOME` wins
    everywhere (`.resolve()`d); `FOOTMAN_DATA_DIR` redirects `fm` to
    `<FOOTMAN_DATA_DIR>/toolroom` only when `FOOTMAN_DATA_DIR` is explicitly set
    in `os.environ` (for isolated CI and test environments) and `TOOLROOM_HOME`
    is unset.
  - Require the resolved `Env` in `toolroom env` and `toolroom run` to exist and
    hold `state.cbor` (raising `EnvError(..., code="env_not_found")`).

### 5. `fetch_file` caches truncated downloads, contradictory `@scope` silently drops tools, POSIX `_launcher` follows existing symlinks, and `Phase 5` GC details (`TR-5` / `D7`, `T12`, `T5`, `PF11`, Medium)

- **Where:**
  - `packages/toolroom/src/livery/toolroom/_fetch.py:136-171` (`D7`)
  - `packages/toolroom/src/livery/toolroom/_requirement.py:299-349` (`T12`)
  - `packages/toolroom/src/livery/toolroom/_engine.py:1953-1977, 2502` (`T5`,
    POSIX `_launcher`)
  - `packages/toolroom/src/livery/toolroom/_sweep.py:15-25` (`PF11`)
- **Verified state on `main` (`3e0251fce2`):**
  1. **`D7` (`fetch_file`):** Streams directly into `dest.open("wb")` (no
     `.part` temp file + `os.replace`), does not check `Content-Length` /
     `response.length == 0` after `shutil.copyfileobj` (Python's
     `HTTPResponse.read(amt)` returns `b""` on premature EOF without raising
     `IncompleteRead`), and unlinks only on `(Unreachable, OSError)` (leaving a
     non-empty partial file on `KeyboardInterrupt` that line 148 returns
     forever as a cache hit).
  2. **`T12` (contradictory `@scope`):** `Scope.parse` accepts contradictory
     scopes (`tea@!windows,windows-x64`, `ruff@linux,!linux`) whose
     `hosts(HOSTS)` is empty `()`, causing `resolve_lock` / `toolroom lock` to
     omit the tool silently with zero error or note.
  3. **POSIX `_launcher` (`_engine.py:2502`):** Calls `link.write_text(...)`
     without `link.unlink(missing_ok=True)` first; if `symlink` failed with
     `FileExistsError` on an existing symlink, `write_text` writes through the
     symlink into its target.
  4. **`doctor` (`_engine.py:1953`):** `audit_views()` inspects only recorded
     Strongroom views, missing stray `.viewing-*` markers or unrecorded
     `<home>/tools/*` directories.
  5. **Phase 5 `toolroom gc` subtle gaps:** `_sweep.py:15-25` (`footman.sweepers`
     entry point for `fm janitor`) currently calls `home.sweep()` (object store
     only) rather than the new lease-based `toolroom gc`, and `toolroom gc` must
     sweep `<name>@<version>-<12hex>` view dirs, `<home>/graphs/*`, `.build-*`,
     and `.viewing-*` (plus delete duplicate docstring at `_home.py:82`).

---

## Part 2: `livery-tools` (`packages/tools` + `_stubs_python.py`)

`notes/20261221-work-loss-and-library-safety-plan.md` Phase W6 still cites
deleted pre-split `packages/toolroom/src/livery/toolroom/tools/` paths. All
seven findings below are verified still open at `3e0251fce2`:

| ID | Severity | Live Location (`3e0251fce2`) | Verified Defect |
| --- | --- | --- | --- |
| **`TH1`** | High | `packages/tools/src/livery/tools/__init__.py:220-237, 475-479, 958-963, 1004-1011, 1297-1302` | Keyword flags are placed *after* `--` (`git.log("--", "README.md", oneline=True)` -> `['git', 'log', '--', 'README.md', '--oneline']`) and after script/command positionals (`bash("echo hi", norc=True)` -> `['bash', '-c', 'echo hi', '--norc']`, `node("app.js", inspect=True)`). `_is_wrapper` joins all non-`-` base tokens, so `docker.flags(H="tcp://x").run(...)` produces `"tcp://x.run"` and loses wrapper flag ordering. |
| **`TH3`** | High | `packages/toolroom-registry/src/livery/toolroom_registry/_toolhelp.py:108-120`; `typings/livery/tools_stubs/stubs/{pytest,node}.pyi` | `_META` misses `{a,b,c}` choice specs and `...` placeholders. Phase 3 (`cbef7803d7`) migrated existing `"choice"`/`"optvalue"` records to the 5-variant enum, **but** options that `_toolhelp.py` already mis-extracted as `"bool"` (`pytest` `import_mode`, `doctest_report`, `lfnf`, `log_file_mode`, `show_capture`; `node` `eval`, `import_`, `require`, `conditions`, `env_file`) are still `"type": "bool"` (`Flag`) in `records/{pytest,node}.jsonl` and `typings/`! |
| **`TH4`** | Medium | `packages/tools/src/livery/tools/testing.py:250, 275`; `packages/tools/src/livery/tools/_host.py:234` | `answers()` matches `named` keys against `exact` *after* `_forced` injects `-c color.ui=always` / `--color=always`, breaking `answers({("git", "push"): 1})` under `FORCE_COLOR=1`; `_FORCE_VARS` in `_host.py:234` also treats `CLICOLOR=1` (meaning "colour if TTY") as forced colour. |
| **`TH5`** | Medium | `packages/tools/src/livery/tools/__init__.py:189-230` | `_NEGATIONS` is keyed by `tool` instead of `(tool, subcommand)` (`git.commit.argv(all=off)` emits `--ignore-removal`); `ty` `exclude_scripts=off` emits `--no-exclude-scripts` while `ty.pyi` documents `--include-scripts`; `dotnet_coverage` and `tea` are missing from `_WRAPPERS`. |
| **`TH6`** | Medium | `packages/tools/src/livery/tools/__init__.py:341, 812-816`; `packages/toolroom/src/livery/toolroom/_stubs_python.py:300, 306, 452-458, 491-496` | Keyword-to-flag translation cannot round-trip dotted flags (`--tls-min-v1.2`), single-dash multi-char flags (`-Werror`, `-OO`), or keyword verb attributes (`docker.import_` -> `'import-'`); `_stubs_python.py:_safe` fails to escape leading-digit option names (`3way`) or `lead == "args"` colliding with `*args`. |
| **`TH7`** | Medium | `packages/tools/src/livery/tools/__init__.py:386-408`; `packages/footman/src/livery/footman/_describe.py:1005-1046` | `_attach` falls back to plain `str` (leaking secrets into `Result.command` / `ToolError`) when a custom secret wrapper's constructor is not 1-arg; `footman._describe.redact()` checks only `footman._params.Secret` and ignores `livery.tools`'s `reveal()` protocol under `fm --verbose`. |
| **`TH10`** | Medium | `packages/tools/src/livery/tools/_host.py:457-465, 520-527` | Standalone execution calls `subprocess.run(argv, ...)` without `shutil.which` (failing on Windows `.cmd`/`.bat` launchers) and lets raw `FileNotFoundError` / `TimeoutExpired` escape instead of raising `ToolError`. |
| **Minors** | Low | `packages/tools/README.md:9`; `tools/__init__.py:43, 349, 381, 822`; `_host.py:48, 454`; `_stubs_python.py:681` | `README.md:9` `cmake.build("build", parallel=8)` emits `cmake build build --parallel 8` (should be `cmake("--build", "build", parallel=8)`); missing `__all__` in `livery.tools`; `render_python_observation` omits `in_process`; `single_dash` negative value gluing (`-color-1`); stale `.opts()`/`windows()` docstrings and `(F39)`/`(F50)` citations. |

---

## Part 3: `livery-toolroom-registry` (`packages/toolroom-registry`)

Plan 1B and Toolroom Phases 1-3 closed `RG1`, `RG2`, `RG4`, `RG6`, `RG7`, `RG8`,
`RG9`, `RG10`, `{version}` verify interpolation, `build.json` path leakage, and
`toolroom.index.sign`. The following findings remain valid at `3e0251fce2`:

| ID | Severity | Live Location (`3e0251fce2`) | Verified Defect |
| --- | --- | --- | --- |
| **`RG5`** | Medium-High | `packages/toolroom-registry/records/*.jsonl`; `_drivers.py:280-799`; `_ingest.py:625, 767` | **27 of 67** download records still lack `verify`, **23** lack `allowed_origins`, **19** have no `Driver` in `_drivers.py` (never exercised by `fm toolroom.verify-host` or `fm toolroom.refresh`), and `ingest_release` / `poll_upstream` remain uncalled outside unit tests. |
| **`RG11`** | Medium | `_index.py:884-1010`; `_publish_entry.py:165-197`; `extensions/cloudflare/.../_r2.py:153-193` | In `tools-publish.yml`, `dist/tools-index` starts empty and `build_index` calls `store.seal()` once at `:1008`, packing all 67 tools' `core` and `surface` blobs into one monolithic `<digest>.pack`. Updating 1 tool changes the monolithic pack's digest (re-uploading everything, pulling `surface` bytes into pack fetches, and growing remote `listing.cbor` pack unions forever when `delete_stale=False`), while `plan_r2_sync` also uploads local-only `index/midx`, `refs/*`, and `build.json` to R2. Sealing one compact `core` pack + per-tool `surface` packs makes 66/67 surface packs immutable R2 skips. |
| **`RG3` / `TH2` leftovers** | Medium | `_provision.py:238-245, 303, 314, 433-462, 535-546`; `_toolfetch.py:1121-1135` | `fm toolroom.provision` still passes `{**os.environ, ...}` instead of `observed_tool_env()` to `uv`/`npm`/`bun`/`dotnet`, and neither `_provision.py` nor `_toolfetch.py` passes `--ignore-scripts` to `npm install --global` / `bun add --global` (nor verifies digests in `_provision.py`). |
| **`TH8`** | Medium | `_convert.py:404-439, 557-575, 602-623, 1083, 1094, 1104-1114` | Four Aqua converter bugs remain: (1) `_default_latest_release` at `:1083, :1094` still runs `tag.lstrip("v")`, turning `vault-1.18.0` into `ault-1.18.0`; (2) `_merge_aqua_package` ignores `version_constraint` semver ranges; (3) `parse_yaml` stops early on wrapped multiline plain scalars (`:408`), dropping `checksum`/`version_overrides` blocks below; (4) `_render_aqua_template` leaves Go template pipes (`{{.Arch \| title}}`, `{{tolower .OS}}`) literal and `_auto_detect_verify_rule` misses versioned checksum filenames (`gh_2.65.0_checksums.txt`). |
| **`TH9`** | Medium | `_convert.py:1703, 1729-1747` | `FetchError` (`strongroom.Unreachable`) is not a subclass of `(OSError, ValueError, ConversionError)`, so one unreachable upstream release aborts bulk `fm toolroom.convert` with an uncaught traceback instead of recording in `BatchReport.failed`. |
| **`TH11`** | Medium | `_surfaces.py:223-233` vs `:278-283` | `PLATFORM_PRIORITY = ("Linux", "macOS", "Windows")` assigns `Linux` rank `0` and `Windows` rank `2`. `fold()` loops `for platform in sorted(looked, key=rank): # best last: it overwrites` without `reverse=True`, so `Windows` (`2`) overwrites `Linux` (`0`), contradicting `_preferred()` in `merge()`. |
| **Refresh `git add -A` & `_additions_only`** | Medium | `_tasks.py:1805-1825, 2362` | `submit_refresh` runs `git add -A` (`:2362`), committing any dirty/untracked checkout files; `_additions_only` (`:1805`) checks only `span.get("add")` and misses withdrawn verbs in `span["verbs"]` or narrowed option types in `span["revert"]` when auto-arming refresh PRs. |
| **`RG12`, `TH12` & minors** | Low | `_tasks.py:17, 1034, 1362, 1478, 1592, 1798, 1987, 3567, 4226`; `extension.toml:123-128`; `cloudflare/_r2.py:210-217` | Overlapping bench verbs and stale `"no record - run sync first"` hints (`fm toolroom.read` is the bench verb; `fm toolroom.sync` is the workspace installer); unread holes record no reason (`TH12`); `verify-host --only=<typo>` exits 0 printing `0 of 0`; `[toolroom-publish] index` contract path is ignored by `extension.toml`'s hardcoded `dist/tools-index`; `delete-stale = true` with empty R2 `prefix` lacks a root-bucket refusal guard; `packages/toolroom-registry/workshop.toml` coverage floor is `89` (below `100`). |

---

## Resolved / in-active-plan items verified on `main`

| Original Finding | Status on `main` (`3e0251fce2`) | Verification |
| --- | --- | --- |
| **`T1`**, **`T2`**, **`T3`**, **`T4`/`RG6`**, **`T7`**, **`T8`**, **`T10`**, **`M7`** | **Fixed** | Deployment digest pin verification, `<version>-<12hex>` views, `index-key` in `fm`, layout/env containment, `.toolroom-complete`, `pointer.cbor`/`keys.cbor` rollback & expiry, offline index cache, PyNaCl Ed25519. |
| **`T12`** (`Requirement` constraints), **`Deployment.digest()` CBOR**, **8-host ABI + `_elf.py`**, **5-kind taxonomy + `python-build-standalone`**, **config-isolated `uv`/`npm`/`dotnet`**, **5-variant Surface IR** | **Fixed** (Phases 1-3) | Landed in `6f76aa1488`, `f714549303`, and `cbef7803d7`. |
| **`.toolroom/state.cbor`**, **ARM64 Windows PE trampoline**, **`--isolated` `PATH`**, **mode-exact `receipt_gap()`**, **`TokenLock` supply locks** | **Fixed** (Phase 4) | Landed in `61203edea9`. |
| **`<home>/roots/*.cbor` GC leases (`toolroom gc`)**, **fail-closed `PolicyDenied` (`401`/`403`/`451`)**, **`[toolroom] strict-sources`** | **In Active Plan** (Phase 5) | `notes/20261229-toolroom-architecture-and-spec-freeze-plan.md:221-244`. |
| **`RG1`**, **`RG2`**, **`RG4`**, **`RG7`**, **`RG8`**, **`RG9`**, **`RG10`** | **Fixed** (Plan 1B & Phase 1) | Offline/online bundle + `--signer-workflow`, download ingest verification, seed env stripping + hash-pinned Tier-1 `tools-publish`, `immutability.jsonl` + `toolroom.yank`, verified `index.delegate --append`, 30-day key expiry gate, transient 5xx catch. |

---

## Decision record

- **2026-12-29 (Owner & sequencing):** `TR-1` through `TR-5` in Part 1 are owned
  by Willem's Toolroom and Strongroom pre-Rust track ahead of freezing
  `packages/toolroom/spec/` and porting `livery-strongroom` and
  `livery-toolroom` to Rust. Parts 2 and 3 (`livery-tools` and
  `livery-toolroom-registry`) are planned separately in
  `notes/20261229-tools-and-registry-machinery-plan.md` and
  `notes/20261229-toolroom-registry-quality-plan.md`.
- **2026-12-30 (Verification on `main` at `83f1ee1b8a`):** All five Part 1
  `livery-toolroom` findings (`TR-1` `bun-lock` graph resolution & frozen supply,
  `TR-2` `_cmd_lock` `with_graphs` + `--relock-graph` + resolver `stderr`, `TR-3`
  `_run_subprocess` / `supply_many` / `main()` `StrongroomError` & `OSError`
  handling, `TR-4` unified `default_home()` Decision `2A` + `env_not_found` on
  `toolroom env`/`run`, and `TR-5` atomic `.part` + `Content-Length` `fetch_file`,
  contradictory `@scope` refusal, POSIX `_launcher` unlinking, and `Home.gc`
  sweeping `<home>/graphs/*` + `.viewing-*` + orphan `ViewRecord`s) plus `TH6`
  landed in `4349270a75`, completing
  `notes/20261229-toolroom-architecture-and-spec-freeze-plan.md`.
