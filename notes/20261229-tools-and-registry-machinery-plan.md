# Tools handles and registry machinery hardening

Status: active

Supersedes Phase W6 of the retired `20261221-work-loss-and-library-safety-plan.md`
after the Stage 2 three-way split (`livery-tools`, `livery-toolroom`,
`livery-toolroom-registry`) and incorporates the remaining `livery-tools` and
`livery-toolroom-registry` machinery items from `notes/20261229-toolroom-review.md`.
Per-record `verify`, `allowed_origins`, and `Driver` coverage is tracked
separately in `notes/20261229-toolroom-registry-quality-plan.md`. Workflows
follow `notes/20260830-development-workflows.md`.

## Ground-truth contracts (do not violate)

1. **Zero-dependency `livery-tools` and PEP 420 namespace invariant:** Never
   create `livery/__init__.py`. `livery.tools` remains a pure-stdlib runtime
   package with zero mandatory third-party dependencies and zero dependency on
   `livery-footman`, `livery-toolroom`, or `livery-strongroom`.
2. **Exact CLI token fidelity:** Keyword flags emitted by `livery.tools` handles
   must never land after an explicit `--` end-of-options marker or after a
   script/command positional on interpreter or wrapper tools (`bash`, `node`,
   `python`, `eclint`, `dotnet_coverage`, `tea`). Every generated stub parameter
   in `livery.toolroom._stubs_python` must be a valid Python identifier that
   round-trips back to the tool's real CLI spelling without colliding with
   `*args` or Python keywords.
3. **Secret redaction across standalone and Footman hosts:** Any value carrying
   the `livery.tools` secret-reveal protocol (`reveal()`) must remain redacted in
   `Result.command`, `ToolError`, reprs, and `fm --verbose` command traces
   regardless of its constructor signature.
4. **Records remain pure data and observations run hermetically:** `--help`
   extraction, `fm toolroom.provision`, and `fm toolroom.refresh` strip ambient
   environment variables via `observed_tool_env()` and pass `--ignore-scripts` to
   `npm` and `bun` during maintainer provisioning. `submit_refresh` never runs
   unscoped `git add -A`, and auto-armed refresh PRs strictly require additive
   surface diffs with zero withdrawn verbs or narrowed option types.
5. **Incremental R2 index publishing and live reader continuity:** Published
   index builds seal one compact `core` pack plus deterministic per-tool
   `surface` packs so updating one tool leaves unchanged tools' `<digest>.pack`
   objects byte-identical on R2 and keeps `core` pack downloads free of `surface`
   trees. Local-only Strongroom control files (`index/midx`,
   `index/verified.log`, `refs/*`, `build.json`) are never uploaded to R2.
6. **Standalone bare `fm` execution:** Every task and gate runs as standalone
   bare `fm ...` or `fm -C=<worktree> ...`.

## Phases

### Phase 1: `livery-tools` flag placement, scoped negations, and standalone Windows safety

- Status: pending
- Depends on: none
- Deliverables:
  - **`--` and wrapper/interpreter flag placement (`TH1`):** Update
    `packages/tools/src/livery/tools/__init__.py` (`_assemble`, `_is_wrapper`,
    and handle call assembly) so keyword flags are inserted before `--`
    (`git.log("--", "README.md", oneline=True)` ->
    `['git', 'log', '--oneline', '--', 'README.md']`) and before script/command
    positionals on interpreter and wrapper tools (`bash("echo hi", norc=True)`,
    `node("app.js", inspect=True)`, `eclint`). Fix `_is_wrapper` so valued flags
    prepended via `.flags(H="tcp://x")` do not consume their argument into the
    dotted subcommand path.
  - **Subcommand-scoped negations and wrapper table parity (`TH5`):** Key
    `_NEGATIONS` in `packages/tools/src/livery/tools/__init__.py` by
    `(tool, subcommand)` (with tool-wide `(tool, "")` fallback) so
    `git.add.argv(all=off)` emits `--ignore-removal` while
    `git.commit.argv(all=off)` emits `--no-all`. Align `ty`
    `exclude_scripts=off` -> `--include-scripts` and add `dotnet_coverage` and
    `tea` to `_WRAPPERS` (Note: `TH6` exact flag overrides, keyword verb
    unescaping, leading-digit `_3way`, `lead in _RESERVED`, `single_dash`
    `-color=-1`, `packages/tools/README.md`, and `test_bench_drivers.py` already
    landed in `4349270a75`).
  - **Minor API/stub cleanups:** Reject or cleanly coerce non-string scalar
    mapping errors in `livery.tools`, pass `in_process` through
    `render_python_observation` in
    `packages/toolroom/src/livery/toolroom/_stubs_python.py`, add `__all__` to
    `livery.tools`, and fix stale `.opts()` and `(F50, F53)` comments.
  - **Standalone Windows launcher resolution and `ToolError` wrapping (`TH10`):**
    In `packages/tools/src/livery/tools/_host.py`, resolve standalone `argv[0]`
    through `shutil.which` so Windows `.cmd`/`.bat` tool shims execute cleanly,
    wrap `FileNotFoundError` and `subprocess.TimeoutExpired` into `ToolError`
    consistent with the Footman host bridge, and fix stale `.windows()` and
    `(F39)` docstrings/comments.
- Acceptance:
  - `fm test --select=livery-tools --select=livery-toolroom` passes with new
    unit tests covering `--` separator ordering, `.flags(...)` wrapper verbs,
    `git.add` vs `git.commit` `all=off`, Windows `.cmd` `shutil.which`
    resolution, and `ToolError` wrapping on missing executables and timeouts.
  - `fm check` passes.

### Phase 2: Colour-agnostic `livery.tools.testing.answers()` and cross-host secret redaction

- Status: pending
- Depends on: Phase 1
- Deliverables:
  - **Pre-colour logical matching in `testing.answers()` (`TH4`):** Update
    `packages/tools/src/livery/tools/testing.py` so `named` command keys match
    against the caller's logical `argv` before `_forced` injects
    `-c color.ui=always` or `--color=always` under `FORCE_COLOR=1`. Remove
    `"CLICOLOR"` from `_FORCE_VARS` in `packages/tools/src/livery/tools/_host.py`
    (`CLICOLOR=1` means colour only when stdout is a TTY, unlike
    `CLICOLOR_FORCE` / `FORCE_COLOR`).
  - **Constructor-agnostic secret redaction across `livery.tools` and
    `livery.footman` (`TH7`):** Update `_attach` in
    `packages/tools/src/livery/tools/__init__.py` to wrap non-1-arg `reveal()`
    secret objects in an internal redacted token proxy instead of falling back to
    plain `str` (which leaked the revealed secret into `Result.command` and
    `ToolError`). Update `redact()` in
    `packages/footman/src/livery/footman/_describe.py` to recognise objects
    implementing the `reveal()` / secret marker protocol alongside
    `footman._params.Secret` so `fm --verbose` redacts secret arguments passed
    through `livery.tools` handles.
- Acceptance:
  - `fm test --select=livery-tools --select=livery-footman` passes with
    regression tests running `answers({("git", "push"): 1})` under
    `FORCE_COLOR=1` and `CLICOLOR=1`, multi-arg `reveal()` secret types in
    `ToolError` / `Result.command`, and `fm --verbose` command trace redaction.
  - `fm check` passes.

### Phase 3: Registry `--help` value detection, `fold()` platform priority, Aqua converter fixes, and refresh safety

- Status: pending
- Depends on: Phase 1
- Deliverables:
  - **`--help` `{a,b,c}` choice and `...` value extraction (`TH3`):** Extend
    `_META` in
    `packages/toolroom-registry/src/livery/toolroom_registry/_toolhelp.py` to
    recognise `{a,b,c}` inline choice metavars (emitting 5-variant `"enum"` with
    parsed `choices`) and `...` value placeholders (emitting `"string"` /
    `"list"` rather than `"bool"`). Update affected `records/pytest.jsonl`,
    `records/node.jsonl`, and regenerated `typings/livery/tools_stubs/` entries
    (`import_mode`, `doctest_report`, `lfnf`, `log_file_mode`, `show_capture`,
    `eval`, `import_`, `require`, `conditions`, `env_file`).
  - **Deterministic `fold()` platform priority (`TH11`):** Fix `fold()` in
    `packages/toolroom-registry/src/livery/toolroom_registry/_surfaces.py` to
    iterate `sorted(looked, key=rank, reverse=True)` so `Linux` (`rank 0`)
    overwrites `macOS` (`1`) and `Windows` (`2`), matching `_preferred()` in
    `merge()`.
  - **Aqua converter accuracy and bulk fault isolation (`TH8`, `TH9`):** In
    `packages/toolroom-registry/src/livery/toolroom_registry/_convert.py`:
    1. Replace `tag.lstrip("v")` with single-prefix `v` stripping
       (`_normalize_version` / `removeprefix("v")`) so tags like `vault-1.18.0`
       are not corrupted.
    2. Evaluate `version_constraint` predicates (`semver(...)`, `Version == ...`,
       `true`) against the target release version in `_merge_aqua_package` rather
       than applying only `"true"` overrides.
    3. Support wrapped multiline plain scalars in `parse_yaml` so trailing
       `checksum` and `version_overrides` blocks are not truncated.
    4. Support Go template functions/pipes (`title`, `tolower`, `toupper`,
       `trimV`) in `_render_aqua_template` and version-stamped checksum asset
       names (`<repo>_<ver>_checksums.txt`) in `_auto_detect_verify_rule`.
    5. Catch `strongroom.Unreachable` / `FetchError` per package in bulk
       `convert` and record the failure in `BatchReport.failed` instead of
       aborting the batch.
  - **Hermetic maintainer provisioning and scoped refresh commits (`RG3`/`TH2`,
    refresh safety, `RG12`, `TH12`):**
    1. Switch `packages/toolroom-registry/src/livery/toolroom_registry/_provision.py`
       from `{**os.environ, ...}` to `observed_tool_env()` and pass
       `--ignore-scripts` to `npm install --global` and `bun add --global` in
       both `_provision.py` and `_toolfetch.py`.
    2. Replace `git add -A` in `submit_refresh` (`_tasks.py`) with explicit
       registry paths (`packages/toolroom-registry/records`,
       `packages/toolroom-registry/immutability.jsonl`, `typings`,
       `toolroom.lock`) and refuse dirty unrelated checkout paths up front.
    3. Tighten `_additions_only` in `_tasks.py` so auto-arming refuses any diff
       with withdrawn verbs (`span["verbs"]`), reverted options (`span["revert"]`),
       or narrowed option types/choices.
    4. Fail non-zero on `fm toolroom.verify-host --only=<unknown>`, record hole
       failure reasons in `TH12` diagnostics, and align stale verb hints and
       bench docstrings (`RG12`).
- Acceptance:
  - `fm test --select=livery-toolroom-registry` passes with unit tests for
    `{a,b,c}` / `...` `--help` lines, `fold()` Linux-over-Windows precedence, all
    four Aqua converter fixtures plus bulk `Unreachable` isolation,
    `--ignore-scripts` + `observed_tool_env()` in `_provision.py`, scoped
    `submit_refresh` staging, and `_additions_only` rejection of withdrawn verbs.
  - `fm check` passes.

### Phase 4: Incremental core + per-tool surface packs and R2 publishing hygiene (`RG11`)

- Status: landed
- Depends on: Phase 3
- Deliverables:
  - **Compact `core` pack + per-tool `surface` packs:** Update `build_index` in
    `packages/toolroom-registry/src/livery/toolroom_registry/_index.py` to write
    all `core` blobs and trees first and call `store.seal()` once for the compact
    `core` pack, then write and `store.seal()` each tool's `surface` tree
    deterministically so unchanged tools produce identical `<pack_digest>.pack`
    and `.idx` files across clean CI runs and `core`-only consumers never fetch
    `surface` bytes.
  - **Clean R2 sync payload and stale-pack lifecycle:** Update
    `packages/toolroom-registry/src/livery/toolroom_registry/_publish_entry.py`,
    `packages/toolroom-registry/extension.toml`, and
    `packages/extensions/cloudflare/src/livery/extensions/cloudflare/_r2.py` to:
    1. Exclude local-only Strongroom files (`index/midx`, `index/verified.log`,
       `refs/*`, `build.json`) from R2 uploads.
    2. Honour `[toolroom-publish] index` from `workshop.toml` rather than a
       hardcoded `dist/tools-index` task argument.
    3. Refuse `delete-stale = true` when `prefix` is empty unless an explicit
       root-bucket flag/setting is opted into, and bound or prune unreferenced
       packs cleanly when `delete-stale` is enabled.
    4. Deduplicate `_decode_seed` between `_tasks.py` and `_publish_entry.py`.
- Acceptance:
  - [x] `fm test --select=livery-toolroom-registry --select=livery-extensions-cloudflare`
    proves:
    1. Rebuilding the index twice after modifying 1 of N tools keeps the other
       N-1 surface `.pack` digests byte-identical and produces a `core` pack free
       of `surface` blobs.
    2. `plan_r2_sync` never schedules `index/midx`, `index/verified.log`,
       `refs/*`, or `build.json` for upload and refuses `delete_stale=True` on an
       empty prefix by default.
  - [x] `fm check` passes.

#### Audit

- **Audit (2026-12-31):**
  - Updated `open_index` (`_INDEX_PACK_THRESHOLD = 4 MiB`) and `build` in
    `packages/toolroom-registry/src/livery/toolroom_registry/_index.py` to batch
    `INDEX` and `SURFACES` ref updates via `set_refs`, seal and compact one
    `core` pack free of `surface` blobs/trees, and seal one deterministic
    `<pack_digest>.pack` + `.idx` per tool with observed CLI surfaces (writing
    `listing.cbor` with `include_pack_sizes=True`).
  - Excluded local-only Strongroom control files (`build.json`, `index/midx`,
    `index/verified.log`, `index/seal.lock`, `index/writers/*`, `index/views/*`,
    `index/pruned/*`, `refs/*`, `.strongroom-view`) and `target.exclude` globs
    in `packages/extensions/cloudflare/src/livery/extensions/cloudflare/_r2.py`,
    added `allow-root-delete` / `allow_root_delete` root-bucket deletion opt-in,
    and refused `delete_stale=True` on empty or missing-entry directories (`ND2`).
  - Updated `packages/toolroom-registry/src/livery/toolroom_registry/extension.toml`
    and `_tasks.py:index_build` to honour `[toolroom-publish] index` under
    `--from-contract`, added dead/superseded subset pack pruning under
    `delete_stale=True` in `_publish_entry.py` while preserving `delete_stale=False`
    `listing.cbor` continuity (including `pack_sizes`), and deduplicated
    `decode_seed` across `_publish_entry.py` and `_tasks.py`.
  - Measured on all 67 checked-in records (`50` with surfaces, `17` without):
    - **Before:** `117` `.pack` files (`3,096,368` bytes) + `117` `.idx` files
      (`269,280` bytes) + `18` loose files (`2,099,048` bytes, including `ty`'s
      `74,245`-byte core blob); `core`-only pack/idx/loose footprint `928,189`
      bytes across `66` packs + `1` loose object + `117` `.idx` files; updating
      `ruff` invalidated `30` of `117` packs (`733,384` pack + `97,744` `.idx` =
      `831,128` bytes), and updating `abi3audit` invalidated `117` of `117`
      packs (`3,096,808` pack + `269,448` `.idx` = `3,366,256` bytes).
    - **After:** `51` `.pack` files (`1` `core` pack of `490,280` bytes + `5,640`
      `.idx` bytes, plus `50` per-tool `surface` packs totaling `4,381,744`
      bytes; `4,872,024` total `.pack` bytes, `176,200` total `.idx` bytes, `0`
      loose files), `4` local-only control files excluded by `plan_r2_sync` on a
      clean build (`build.json`, `index/midx`, `refs/index`, `refs/surfaces`),
      and updating 1 of 67 tools (`ruff` or `abi3audit`) keeps `49` of `50`
      surface `.pack` and `.idx` files 100% byte-identical and re-uploads only
      `2` packs (`539,288` pack + `10,216` `.idx` = `549,504` bytes for `ruff`;
      `491,264` pack + `7,136` `.idx` = `498,400` bytes for `abi3audit`).
  - Evidence: `fm -C=<worktree> test packages/toolroom-registry packages/extensions/cloudflare`
    passed (`100.0%` coverage on `packages/extensions/cloudflare`, `89.9%` on
    `packages/toolroom-registry`), and `fm -C=<worktree> check` passed green
    with all ground-truth contracts intact and zero undeclared temporaries.

## Temporary, replaced by

| Scaffold | Replaced by | Status |
| --- | --- | --- |
| None | - | - |

## Decision record

- **2026-12-17 (Machinery vs registry quality split):** Keep converter, `--help`
  extraction, provisioning, and pack/index machinery separate from the per-tool
  registry quality pass (`verify` rules, `allowed_origins`, and `Driver` coverage
  across every record).
- **2026-12-29 (Decision `3A`, post-Stage-2 plan replacement):** Replace stale
  Phase W6 of `20261221-work-loss-and-library-safety-plan.md` with two dedicated
  plans matching the Stage 2 package boundaries: this machinery plan
  (`livery-tools` + `livery-toolroom-registry` engine/publishing) and
  `notes/20261229-toolroom-registry-quality-plan.md`.

## Open

None.
