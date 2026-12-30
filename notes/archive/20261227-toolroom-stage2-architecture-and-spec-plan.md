# Toolroom Stage 2 architecture split and spec freeze

Status: done

Execute Stage 2 of `notes/20261217-toolroom-roadmap.md` together with Stage 4's
`version_key` comparison constraint grammar so `packages/toolroom/spec/` is
frozen with golden vectors before Stage 5's native Rust `toolroom` port begins.
Workflows follow `notes/20260830-development-workflows.md`.

## Ground-truth contracts (do not violate)

1. **PEP 420 root intact, normal package leaves:** Never create
   `livery/__init__.py`. Only `livery` and `livery/extensions` remain PEP 420
   namespaces (`NAMESPACES = ("livery", "livery/extensions")` in
   `tests/test_namespaces.py`). `livery.tools`, `livery.toolroom`, and
   `livery.toolroom_registry` are normal packages with `__init__.py` and
   `py.typed`.
2. **Clean package boundaries and dependency budgets:**
   - `livery-tools` (`packages/tools`, `livery.tools`) has zero third-party
     runtime dependencies (`dependencies = []`, Python stdlib only) and reaches
     `footman` strictly through the dynamic `_host` seam when `footman` is
     loaded in-process.
   - `livery-toolroom` (`packages/toolroom`, `livery.toolroom`, CLI `toolroom`)
     depends at runtime only on `livery-strongroom` and `pynacl`. It imports
     none of `livery-tools`, `livery-footman`, or `livery-workshop`.
   - `livery-toolroom-registry` (`packages/toolroom-registry`,
     `livery.toolroom_registry`) depends on `livery-footman`, `livery-tools`,
     and `livery-toolroom`; neither `livery-tools` nor `livery-toolroom`
     imports `livery-toolroom-registry`.
   - `livery.forge` continues to import only the Python stdlib at module import
     time.
3. **Target-extensible stub architecture and sibling Python stub namespace:**
   Stub generation separates language-neutral CLI surface IR (`_surface.py`:
   `Option`, `Verb`, `ToolSpec`, `SurfaceObservation`, `spec_from`) and
   target-dispatched orchestration (`_stubs.py`: `STUB_TARGETS`, `StubTarget`,
   target-keyed `[toolroom.stubs] <target> = "<relpath>"`, target-keyed
   `.toolroom/stubs.json` `schema = 1`, and declarative `toolroom stubs`
   supporting `--add=<target>[:<relpath>]`, `--remove=<target>`, `--restub`, and
   `--check`) from per-language renderers (`_stubs_python.py` today;
   `_stubs_typescript.py` later as a single additive module + `STUB_TARGETS`
   entry). Layer 1 (`_surface.py`) keeps `Option.type_name` inside the closed
   5-variant canonical enum `("bool", "str", "int", "float", "list[str]")`
   (paired with `choices` and `optional_value: bool`) and `Option.name` in
   canonical `snake_case` ASCII identifier grammar (preserving case only on
   case-sensitive upstream flags such as `-G` vs `-g`). Standalone `toolroom`
   never falls back implicitly to `("python",)` when `[toolroom.stubs]` has no
   active targets configured; inside `workshop`, `livery-extensions-python`
   calls `write_target_stubs(root, "python", default_dir="typings", ...)`
   directly so Python `workshop` repos remain zero-config unless
   `[toolroom.stubs] python = ""` disables Python stubs. For the `python`
   target, `packages/tools/src/livery/tools/__init__.pyi` re-exports
   `from livery.tools_stubs.handles import *`, and `livery-toolroom` renders
   `<out>/livery/tools_stubs/stubs/<tool>.pyi`,
   `<out>/livery/tools_stubs/stubs/__init__.pyi`, and
   `<out>/livery/tools_stubs/handles.pyi` (default `typings/`). Repositories
   without `[toolroom.stubs]` or a mounted language extension generate zero stub
   files for any language.
4. **Ephemeral `.toolroom/` directory, `Env` naming, and clean `.toolenv/` migration:**
   `livery.toolroom.Env` (`Env.for_project(root)` at
   `DEFAULT_ENV_DIR = ".toolroom"`) manages `.toolroom/`, holding only
   reproducible links, Windows PE trampolines, tool receipts
   (`receipts/<tool>.json`), the multi-target stub freshness receipt
   (`stubs.json`, `STUBS_META = "stubs.json"`, `schema = 1` keyed by
   `targets.<target>`), and `toolroom.json` (`ENV_META = "toolroom.json"`,
   `ENV_SCHEMA = 1`). It is always gitignored and never stores committed config
   or `.env` secrets. `Env.metadata()` falls back to legacy
   `toolenv.json` (`LEGACY_ENV_META = "toolenv.json"`) when `toolroom.json` is
   absent; `_write_meta()` writes `toolroom.json` and unlinks any legacy
   `toolenv.json`. `Env.remove()` deletes `bin/`, `receipts/`, `stubs.json`,
   `toolroom.json`, and legacy `toolenv.json`, removing `.toolroom/` if empty.
   `Env.create()` (at `<root>/.toolroom`) and `fm sync` remove any legacy
   `<root>/.toolenv/` (`LEGACY_ENV_DIR = ".toolenv"`) managed directory via
   `Env(legacy).remove()`, while workspace discovery, provenance, and pytest
   file observation ignore both `.toolroom/` and `.toolenv/` so unsynced
   checkouts never fail discovery before `fm sync`.
5. **Spec-first golden vectors for Stage 5 Rust portability:** Every file
   format, signed-index rule, constraint evaluation rule, and `.pyi` stub
   rendering rule lives in `packages/toolroom/spec/` (`table.md`, `record.md`,
   `index.md`, `lock.md`, `env.md`, `stubs.md`) with JSON golden vectors under
   `packages/toolroom/spec/vectors/` and lifecycle scenarios under
   `packages/toolroom/spec/conformance/`. Verified `pointer.json` (`schema = 2`)
   and `keys.json` (`schema = 1`) require positive integer `version >= 1` (and
   future RFC 3339 UTC `expires` on `pointer.json`) even on first contact with
   no prior local high-water state. Comma-joined `version_key` comparison
   constraints support `>=`, `>`, `<=`, `<`, `==`, `!=`, `==X.*`, and `!=X.*`
   only, and refuse SemVer-assuming operators (`^`, `~`, `~=`).
6. **Atomic release wave and 3-forge `livery-examples` parity:** Release
   `livery-tools` (`0.1.0`), `livery-toolroom` (`0.17.0`, continuing PyPI
   `>=0.16.0` after `0.16.1` with a breaking changelog entry retiring
   `livery-toolroom-env`), `livery-toolroom-registry` (`0.8.0`),
   `livery-workshop`, and widened dependent packages in one topological
   `fm workflow.release` wave after `--local` desk rehearsal and pre-PyPI
   `examples.prove-wheels` verification across all 5 `livery-examples`
   repositories. Keep authored trees byte-identical across GitHub, Work Gitea,
   and GitLab, and keep GitLab `livery-examples` schedules paused until
   `2027-01-01`.
7. **Runner and gate discipline:** Always invoke bare global `fm` inside a
   checkout or `fm -C=<worktree>` when targeting a worktree under
   `.claude/worktrees/`. Every phase lands gate-green (`fm check`,
   `fm layering.graph`, `fm docs.build`) at `100%` workspace coverage floor.

## Phases

### Phase 1: Retire `Toolenv` naming for `Env`, migrate `.toolenv/` and `toolenv.json` to `.toolroom/` and `toolroom.json`, and clean legacy checkouts

Status: landed
Depends on: none

Deliverables:
- `packages/toolroom-env/src/livery/toolroom/env/_env.py` (renamed from
  `_toolenv.py`), `__init__.py`, `_cli.py`, `_home.py`, and `_record.py`:
  - Rename `Toolenv` to `Env`, `ToolenvError` to `EnvError`,
    `DEFAULT_TOOLENV` to `DEFAULT_ENV_DIR = ".toolroom"`, `TOOLENV_META` to
    `ENV_META = "toolroom.json"`, and `TOOLENV_SCHEMA` to `ENV_SCHEMA = 1`.
    Export `LEGACY_ENV_DIR = ".toolenv"`, `LEGACY_ENV_META = "toolenv.json"`,
    and `STUBS_META = "stubs.json"`. Keep `RECEIPT_SCHEMA = 1` unchanged.
  - `Env.metadata()` reads `toolroom.json` and falls back to legacy
    `toolenv.json` when `toolroom.json` is absent; `Env._write_meta()` writes
    `toolroom.json` and unlinks any legacy `toolenv.json`.
  - `Env.remove()` deletes `bin/`, `receipts/`, `stubs.json`, `toolroom.json`,
    and legacy `toolenv.json`, then removes `self.directory` if empty.
  - When `Env.create()` provisions a project's default `<root>/.toolroom`
    directory (`self.directory.name == DEFAULT_ENV_DIR`) and a sibling
    `<root>/.toolenv` directory exists, invoke `Env(legacy).remove()` so
    managed `bin/`, `receipts/`, `toolenv.json`, `stubs.json`, and an empty
    `.toolenv/` directory are cleaned automatically without deleting untracked
    user files.
  - Update `toolroom` CLI `--help` text, status output (`"no named
    environments"`), and docstrings from `toolenv` / `.toolenv` to
    `environment` / `.toolroom`.
- `packages/workshop/src/livery/workshop/_tools.py`, `_sync.py`,
  `_reconcile.py`, `_tool_tasks.py`, `_packages.py`, `_proved.py`,
  `_provenance.py`, `content/root/.gitignore`, and `testing/_env.py` (renamed
  from `testing/_toolenv.py`):
  - Rename `toolenv()` to `tool_env()` and `materialise_test_toolenv` to
    `materialise_test_env` (updating `testing/__init__.py` and all workspace,
    extension, and root test callers), and update `RECEIPTS`, `BIN`, docstrings,
    and test helpers to `Env` and `.toolroom`.
  - Clean legacy `<root>/.toolenv` via `Env(root / LEGACY_ENV_DIR).remove()`
    at the start of `_sync_locked_tools` (including `WORKSHOP_SKIP_TOOLS=1`
    passes).
  - Replace `.toolenv/` with `.toolroom/` in `content/root/.gitignore` (and
    rendered root `.gitignore` via `fm sync`).
  - Keep `LEGACY_ENV_DIR` alongside `DEFAULT_ENV_DIR` in `_packages.py`
    ignored directories, `_proved.py` path filters (`_receipt_tool_aliases`
    reading `.toolroom/receipts` with fallback to `.toolenv/receipts`), and
    `_provenance.py` runtime-state classification so unsynced checkouts with a
    pre-existing `.toolenv/` never trip discovery or provenance checks.
- `packages/lodge/src/livery/lodge/_paths.py` (renaming `toolenv_dir` to
  `toolroom_dir`), `_tools.py`,
  `packages/extensions/{astro,conan,pytest,rust}/src/**`,
  `packages/workshop-e2e/src/livery/workshop_e2e/_e2e.py` (adding `.toolroom`
  to `KEPT_BY_SYNC`), `packages/website/src/pages/start.astro` (renaming
  `toolenvTools` / `toolenvHosts` to `toolroomTools` / `toolroomHosts`),
  `packages/toolroom-env/spec/env.md` (renamed from `toolenv.md`),
  `packages/toolroom-env/spec/vectors/env.json` (renamed from `toolenv.json`),
  `packages/toolroom-env/spec/{README.md,record.md}`,
  `packages/toolroom-env/spec/conformance/README.md`, docs, and tests across
  `toolroom-env` (`test_store_env.py` renamed from `test_store_toolenv.py`),
  `workshop`, `lodge`, `workshop-e2e`, and extensions:
  - Update all `.toolenv`, `toolenv.json`, `Toolenv`, and `toolenv` paths,
    symbols, assertions, prose, and vectors to `.toolroom`, `toolroom.json`,
    `Env`, and `environment` (with `conan/_package.py` and `pytest/_observer.py`
    ignoring both `.toolroom` and legacy `.toolenv`, keeping `_observer.py`
    stdlib-only).
- `notes/20261217-toolroom-roadmap.md` and
  `notes/20261217-toolroom-supply-chain-and-crypto-plan.md`:
  - Mark Stage 1 (`Plan 1B`, Phases `T1` to `T4`, plus offline root re-sign of
    `packages/toolroom-registry/keys.json` at `"version": 1` in `8a56d8760`) as
    `(complete)` on lines 15 to 17 and lines 85 to 112 of
    `notes/20261217-toolroom-roadmap.md`, and link
    `notes/20261227-toolroom-stage2-architecture-and-spec-plan.md` beside the
    Stage 1 plan.
  - Close Open item #2 in
    `notes/20261217-toolroom-supply-chain-and-crypto-plan.md` (`keys.json`
    re-signed at `version = 1` in `8a56d8760`).

Acceptance:
- [x] `fm -C=<worktree> test packages/toolroom-env packages/workshop packages/lodge packages/workshop-e2e` exits `0`, including new tests proving `Env.for_project(root).create(...)`, `Env.remove()` (cleaning `stubs.json`, `toolroom.json`, and legacy `toolenv.json`), `Env.metadata()` legacy fallback, and `fm sync` populate `<root>/.toolroom/` and remove a pre-existing managed `<root>/.toolenv/` while leaving unrelated user files in `.toolenv/` untouched.
- [x] `git -C <worktree> grep -in 'toolenv' -- ':!notes/*' ':!**/CHANGELOG.md'` matches only `LEGACY_ENV_DIR` / `LEGACY_ENV_META` migration/ignore sites and their dedicated migration tests, and `git -C <worktree> ls-files | grep -i 'toolenv'` matches only `notes/*toolenv*.md`.
- [x] `fm -C=<worktree> layering.graph`, `fm -C=<worktree> docs.build`, and `fm -C=<worktree> check` exit `0`.

**Audit** (2026-12-27): Verified all Phase 1 deliverables and ground-truth contracts 4 and 7 in `.claude/worktrees/toolroom-stage2-p1-env` (branch `feat/toolroom-stage2-p1-env` off `e7ef9c6e5`). Evidence:
- `fm -C=.claude/worktrees/toolroom-stage2-p1-env sync --offline` exited `0` (16s), updating `.gitignore` and syncing `.toolroom/` + tools + stubs.
- `git -C .claude/worktrees/toolroom-stage2-p1-env grep -in 'toolenv' -- ':!notes/*' ':!**/CHANGELOG.md'` matched exactly 6 lines: `LEGACY_ENV_DIR` in `_observer.py:45`, `_env.py:58`, and `_packages.py:580`, `LEGACY_ENV_META` and its docstring in `_env.py:67,390`, and legacy `toolenv.json` removal documentation in `spec/env.md:94`.
- `git -C .claude/worktrees/toolroom-stage2-p1-env ls-files | grep -i 'toolenv'` matched only `notes/20261006-toolenv-plan.md` and `notes/20261206-toolenv-client-plan.md`.
- `fm -C=.claude/worktrees/toolroom-stage2-p1-env layering.graph` exited `0` (1.1s); `fm -C=.claude/worktrees/toolroom-stage2-p1-env docs.build` exited `0` (4m39s, `No issues found`).
- `fm -C=.claude/worktrees/toolroom-stage2-p1-env check` exited `0` (7m53s, `proved: wrote 505 unit(s) to proved-local`, `0` coverage hints on changed lines; single-OS coverage: `packages/lodge` `100.0%`, `packages/toolroom` `100.0%`, `packages/toolroom-env` `99.5%`, `packages/workshop` `89.6%`, `packages/workshop-e2e` `78.5%`; `test.pytest` passed including `test_env_legacy_dir_and_metadata_migration_and_stubs_removal`, `test_sync_locked_tools_cleans_legacy_env_dir_when_skipped`, and `test_proved_receipt_tool_aliases_falls_back_to_legacy_dir`). Note: `_packages.py` keeps `_DEFAULT_ENV_DIR` and `LEGACY_ENV_DIR` as zero-import string constants so `import livery.workshop._tasks` continues to load no store engine (`test_mounting_the_workshop_loads_no_forge_backend_and_no_store_engine` green).
- Stage 1 housekeeping landed in `notes/20261217-toolroom-roadmap.md` and `notes/20261217-toolroom-supply-chain-and-crypto-plan.md`.

### Phase 2: Move `livery-toolroom-registry` off `livery.toolroom.registry` to `livery.toolroom_registry`

Status: landed
Depends on: none

Deliverables:
- `packages/toolroom-registry/src/livery/toolroom_registry/` (moved from
  `packages/toolroom-registry/src/livery/toolroom/registry/`),
  `packages/toolroom-registry/pyproject.toml`, and
  `packages/toolroom-registry/workshop.toml`:
  - Set `[tool.uv.build-backend] module-name = "livery.toolroom_registry"`.
  - Update `[project.entry-points."footman.tasks"]` to
    `"livery.toolroom_registry" = "livery.toolroom_registry:tasks"` and
    `[project.entry-points."workshop.extensions"]` to
    `"toolroom-registry" = "livery.toolroom_registry"`.
  - Add `[docs] name = "toolroom.registry"` to
    `packages/toolroom-registry/workshop.toml` so the docs `Packages` tree
    keeps `toolroom.registry` grouped under `toolroom` (matching
    `workshop-e2e`'s `[docs] name = "workshop.e2e"`).
  - Update `extension.toml` (`plugin`, `phases.security.toolroom-keys`,
    `phases.security.toolroom-immutability`, and
    `isolated = "livery.toolroom_registry._publish_entry"`), all internal
    imports, docstrings (`[livery.toolroom_registry.*][]`), and tests under
    `packages/toolroom-registry/tests/`.
- `tests/test_namespaces.py`, `tests/test_run_mode_and_effects.py`, and
  `fm sync` generated outputs:
  - Replace `"livery.toolroom.registry"` with `"livery.toolroom_registry"` in
    `SOURCES` and root tests.
  - Run `fm sync` to update `uv.lock` and `.github/workflows/tools-publish.yml`
    (`python -I -m livery.toolroom_registry._publish_entry`).

Acceptance:
- [x] `fm -C=<worktree> test packages/toolroom-registry tests/test_namespaces.py tests/test_docs_workspace_invariants.py tests/test_run_mode_and_effects.py` exits `0`.
- [x] `git -C <worktree> grep -n 'livery\.toolroom\.registry' -- ':!notes/*' ':!**/CHANGELOG.md'` outputs nothing.
- [x] `fm -C=<worktree> layering.graph`, `fm -C=<worktree> docs.build`, and `fm -C=<worktree> check` exit `0`.

**Audit** (2026-12-28): Verified all Phase 2 deliverables and ground-truth contracts 1, 2, and 7 in `.claude/worktrees/toolroom-stage2-p2-registry` (branch `feat/toolroom-stage2-p2-registry`, rebased onto `6a5546117`). Evidence:
- `git -C .claude/worktrees/toolroom-stage2-p2-registry grep -n 'livery\.toolroom\.registry' -- ':!notes/*' ':!**/CHANGELOG.md'` exited `1` (zero matches).
- `fm -C=.claude/worktrees/toolroom-stage2-p2-registry sync --offline` exited `0` (22s), regenerating `.github/workflows/tools-publish.yml`.
- `fm -C=.claude/worktrees/toolroom-stage2-p2-registry test packages/toolroom-registry tests/test_namespaces.py tests/test_docs_workspace_invariants.py tests/test_run_mode_and_effects.py` exited `0` (34s, `packages/toolroom-registry` `89.6%` vs `89.0%` floor).
- `fm -C=.claude/worktrees/toolroom-stage2-p2-registry layering.graph` exited `0` (0.7s); `fm -C=.claude/worktrees/toolroom-stage2-p2-registry docs.build` exited `0` (3m13s, `887 page(s) under docs/`, `No issues found`).
- `fm -C=.claude/worktrees/toolroom-stage2-p2-registry check` exited `0` (3m52s, `0` coverage hints on changed lines; all lint, format, 5 typecheckers, layering, security, and drift checks green).

### Phase 3: Split `livery-tools` (`livery.tools`) and consolidate `livery-toolroom` (`livery.toolroom`), retiring `livery-toolroom-env`

Status: landed
Depends on: Phase 1, Phase 2

Deliverables:
- **`packages/tools` (`livery-tools`, `livery.tools`):**
  - Create `packages/tools/pyproject.toml` (`name = "livery-tools"`,
    `version = "0.1.0"`, `dependencies = []`,
    `optional-dependencies.test = ["livery-footman>=0.67.1,<0.68.0a0"]`,
    `[tool.uv.build-backend] module-name = "livery.tools"`), `LICENSE`,
    `README.md`, `CHANGELOG.md`, `cliff.toml`, and `workshop.toml`
    (`generators = ["toolroom.docs"]`,
    `[phases.docs.mkdocstrings] paths = ["docs/_generated/stubs"]`).
  - Move the zero-dependency handle runtime into
    `packages/tools/src/livery/tools/`: `__init__.py`
    (`__version__ = _distribution_version("livery-tools")`, `Tool`, `ArgvTool`,
    `Result`, `Argv`, `ToolError`, `off`, `Flag`, `Value`, `ValuedFlag`,
    `read_version`, `version_tuple`, `console_script`, `negations`, `wrappers`,
    `colour_controls`, `__getattr__`), `__init__.pyi` (re-exporting
    `from livery.tools_stubs.handles import *`), `_host.py`, `_colordata.py`,
    `testing.py`, and `py.typed`.
  - Move handle docs, playground assets, and handle/bridge test suites into
    `packages/tools/docs/` and `packages/tools/tests/`, updating
    `packages/toolroom-registry/src/livery/toolroom_registry/_docsgen.py` and
    `_tasks.py` (`_colordata.py` path and `packages/tools/docs/_generated`).
- **`packages/toolroom` (`livery-toolroom`, `livery.toolroom`):**
  - Absorb `packages/toolroom-env` (`src/`, `spec/`, `trampoline/`, `docs/`,
    `tests/`, `ruff.toml`) into `packages/toolroom/src/livery/toolroom/` with a
    normal `__init__.py` and `py.typed`, and split the absorbed stub surface and
    renderer cleanly from day one into:
    - `livery.toolroom._surface` (language-neutral CLI surface IR: `Option`,
      `Verb`, `ToolSpec`, `SurfaceObservation`, `spec_from`, `platforms_phrase`,
      shared by every future stub target; `spec_from()` normalizes
      `Option.type_name` into the closed 5-variant canonical enum
      `OPTION_TYPES = ("bool", "str", "int", "float", "list[str]")`, mapping
      record `"choice"` to `"str"` with `choices`, `"choice[]"` to `"list[str]"`
      with `choices`, and `"optvalue"` to `"str"` with
      `Option.optional_value: bool = True`, while `Option.name` follows
      canonical `snake_case` ASCII identifier grammar
      `^[A-Za-z_][A-Za-z0-9_]*$` preserving case only on case-sensitive
      upstream flags such as `-G` vs `-g`).
    - `livery.toolroom._stubs_python` (Python `.pyi` target renderer:
      `NameCollision`, `python_class_name`, `render_python_stub`,
      `render_python_observation`, `render_python_handles`, emitting
      `from livery.tools import ...` in rendered `.pyi` headers so no top-level
      `livery.toolroom` symbol assumes Python is the only stub language).
    Delete `packages/toolroom-env/`.
  - Inline `version_tuple` inside `livery.toolroom._record` so
    `packages/toolroom/pyproject.toml` (`name = "livery-toolroom"`, keeping
    `version = "0.16.1"` on `main` so `derive_version` bumps to `0.17.0` on
    release) declares `dependencies = ["livery-strongroom>=0.6.4,<0.7.0a0",
    "pynacl>=1.5"]`, CLI `[project.scripts] toolroom = "livery.toolroom._cli:main"`,
    and `footman.doctors` / `footman.sweepers` entry points under
    `"livery.toolroom"`, with zero dependency on `livery-tools`,
    `livery-footman`, or `livery-workshop`.
- **Workspace migration across callers, templates, invariants, and sites:**
  - Update `tests/test_namespaces.py` (`NAMESPACES = ("livery",
    "livery/extensions")`, `SOURCES` replacing `livery.toolroom.env` and
    `livery.toolroom.tools` with `livery.toolroom` and `livery.tools`,
    `EAGER = {"livery.tools": ["livery.tools._colordata",
    "livery.tools._host"]}`), `tests/test_docs_workspace_invariants.py`, and
    `tests/test_mkdocstrings_workspace_invariants.py`.
  - Update all workspace imports and `pyproject.toml` dependencies across
    `workshop`, `footman` (tests, README, `docs/examples/*.py`,
    `docs/assets/playground.js`), `forge`, `git`, `lodge`,
    `toolroom-registry`, `workshop-e2e`, and `extensions/*`: handle consumers
    depend on `"livery-tools>=0.1.0,<0.2.0a0"` (`import livery.tools as tools`);
    store/lock consumers depend on `"livery-toolroom>=0.16.1,<0.17.0a0"`
    (`from livery.toolroom import ...`, widened to `>=0.17.0,<0.18.0a0` at
    release).
  - Update `packages/extensions/python/src/livery/extensions/python/_stubs.py`
    to `TYPINGS_PACKAGE = ("livery", "tools_stubs")` (`from livery.tools import
    Result` and `from livery.tools_stubs.stubs.<name> import ...`), cleaning up
    stale `typings/livery/toolroom/`, and update
    `packages/extensions/mypy/src/livery/extensions/mypy/content/root/mypy.ini.jinja`
    (plus `tests/fixtures/three-seeds/mypy.ini.golden`) to
    `[mypy-*.tools_stubs.stubs.*]`.
  - Update `packages/workshop/src/livery/workshop/content/root/pyproject.toml.jinja`
    (and `tests/fixtures/three-seeds/pyproject.toml.golden`,
    `tests/test_stranger_conformance.py`) from `"livery-toolroom>=0.6.2"` to
    `"livery-tools>=0.1.0"`, update `CORE_ECOSYSTEM_DISTS` in
    `_dependencies.py` (adding `"livery-tools"`, removing
    `"livery-toolroom-env"`), and update `_rebase.py` and
    `toolroom-registry/extension.toml` `push-paths`.
  - Update `packages/website/` (`src/lib/repo.ts`, `AdoptionLadder.astro`,
    `HeroWorkbench.astro`, `ReceiptsAndEthos.astro`, `StackExplorer.astro`,
    `pages/index.astro`, `pages/start.astro` `uv tool install livery-toolroom`)
    and `packages/tools-site/src/lib/app.ts` (`from livery.tools import ...`
    and `/packages/tools/` / `/packages/toolroom/` doc links).
  - Run `fm toolroom.goldens` and `fm sync` to regenerate golden stubs, root
    `pyproject.toml`, `mypy.ini`, `.github/CODEOWNERS`, `.workshop-pins/*.txt`,
    `.github/workflows/*.yml`, and `typings/livery/tools_stubs/`.

Acceptance:
- [x] `git -C <worktree> grep -n -E 'livery\.toolroom\.(tools|env|registry)|livery-toolroom-env' -- ':!notes/*' ':!**/CHANGELOG.md'` outputs nothing, and `test ! -e <worktree>/packages/tools/src/livery/__init__.py && test ! -e <worktree>/packages/toolroom/src/livery/__init__.py` exits `0`.
- [x] `fm -C=<worktree> test packages/tools packages/toolroom packages/toolroom-registry tests/test_namespaces.py tests/test_stranger_conformance.py` exits `0`, including isolated venv wheel-install tests proving `livery-tools` installs with zero third-party packages (`from livery.tools import Tool, Result`) and `livery-toolroom` runs `toolroom --help` and `toolroom create` with none of `livery-tools`, `livery-footman`, or `livery-workshop` installed.
- [x] `fm -C=<worktree> layering.graph`, `fm -C=<worktree> docs.build`, and `fm -C=<worktree> check` exit `0`.

**Audit** (2026-12-28): Verified all Phase 3 deliverables and ground-truth contracts 1, 2, 3, and 7 in `.claude/worktrees/toolroom-stage2-p3-split` (branch `feat/toolroom-stage2-p3-split` off `3a0d0af5b`). Evidence:
- Split handle runtime/docs/tests into `packages/tools` (`livery-tools` `0.1.0`, `dependencies = []`, `livery.tools.__init__.pyi` re-exporting `from livery.tools_stubs.handles import *`), consolidated `packages/toolroom-env` into `packages/toolroom` (`livery-toolroom` `0.16.1`, `dependencies = ["livery-strongroom>=0.6.4,<0.7.0a0", "pynacl>=1.5"]`, inlined `_version_tuple`, closed 5-variant `OPTION_TYPES` Surface IR in `_surface.py`, Python `.pyi` renderer in `_stubs_python.py`), and removed `packages/toolroom-env/`.
- All 66 records (931 surfaces, 113,556 options) under `packages/toolroom-registry/records/*.jsonl` parse cleanly through `spec_from`.
- `fm -C=.claude/worktrees/toolroom-stage2-p3-split sync --offline` exited `0` (15s), `fm -C=.claude/worktrees/toolroom-stage2-p3-split toolroom.goldens` regenerated all 4 golden stubs, `fm -C=.claude/worktrees/toolroom-stage2-p3-split drift.check` exited `0` (4.5s), and `fm -C=.claude/worktrees/toolroom-stage2-p3-split layering.graph` exited `0` (0.6s).
- `test ! -e .claude/worktrees/toolroom-stage2-p3-split/packages/tools/src/livery/__init__.py && test ! -e .claude/worktrees/toolroom-stage2-p3-split/packages/toolroom/src/livery/__init__.py` exited `0`, and stale-reference grep across tracked and untracked files (excluding `notes/`, `CHANGELOG.md`, `.release-manifests/`, `uv.lock`) returned zero matches.
- `fm -C=.claude/worktrees/toolroom-stage2-p3-split test packages/tools packages/toolroom packages/toolroom-registry tests/test_namespaces.py tests/test_stranger_conformance.py tests/test_docs_workspace_invariants.py tests/test_mkdocstrings_workspace_invariants.py` exited `0` (32s; `packages/tools` `100.0%`, `packages/toolroom-registry` `89.6%` vs `89.0%` floor, `packages/toolroom` `99.5%`, including isolated wheel-install tests for both `livery-tools` and `livery-toolroom`). Removed dead `_class_name` alias in `_stubs_python.py` and added `banner=""` / multi-line banner tests in `test_stub.py`.
- `fm -C=.claude/worktrees/toolroom-stage2-p3-split docs.build` exited `0` (2m18s, `886 page(s) under docs/`, `No issues found`).
- `fm -C=.claude/worktrees/toolroom-stage2-p3-split check` exited `0` (4m59s, `proved: wrote 93 unit(s) to proved-local`, all lint, format, 5 typecheckers, Astro builds, security, layering, drift, and tests green; single-OS coverage: `packages/extensions/coverage` `99.6%`, `packages/extensions/pytest` `99.9%`, `packages/extensions/workflow` `86.5%`, `packages/footman` `93.1%`, `packages/git` `99.9%`, `packages/workshop` `89.1%`, `packages/workshop-e2e` `78.5%`).

### Phase 4: Multi-target `toolroom stubs` (`[toolroom.stubs]`), Python target & extension delegation, and `spec/stubs.md` golden-vector freeze

Status: landed
Depends on: Phase 3

Deliverables:
- `packages/toolroom/src/livery/toolroom/contract.toml`, `_table.py`,
  `_stubs.py`, `_stubs_python.py`, `_cli.py`, and `__init__.py`:
  - Add `[contract.root.toolroom.stubs]` (`types = ["table"]`, wildcard entry
    `[contract.root.toolroom.stubs."*"]` `types = ["str"]`) validated by
    `parse_stub_targets(table)` against registered `STUB_TARGETS` (initially
    `("python",)` so adding `"typescript"` later is one `STUB_TARGETS` entry +
    one `_stubs_typescript.py` module with zero schema or config migration).
    Every non-empty value is validated as a project-relative directory path
    (refusing absolute paths or `..` traversal with `TableError`), while `""`
    explicitly disables an extension's default for that target alone.
  - Implement target-dispatched orchestration in `livery.toolroom._stubs`
    (`StubTarget` descriptor, `Stubbed(target, out_dir, written, kept, skipped,
    removed)`, `write_stubs`, `write_target_stubs`, `check_stubs`,
    `check_target_stubs`, `stubs_current`, `target_stubs_current`) with zero
    runtime dependency on `livery-tools`, `livery-footman`, or
    `livery-workshop`. Resolve the catalogue and locked tool observations once
    across all active targets in a call.
  - Key `.toolroom/stubs.json` (`STUBS_SCHEMA = 1`) by target from day one:
    `{"schema": 1, "targets": {"<target>": {"out": "<relpath>", "source": "...",
    "lock": "sha256:...", "locked": [...], "written": [...]}}}` so multiple
    language targets (or independent workshop language extensions) update their
    own slice without clobbering sibling targets or ever needing a receipt
    schema bump, and changing `<out>` invalidates that target's cache cleanly.
  - Add declarative `toolroom stubs [dir] [--add=<target>[:<relpath>]]
    [--remove=<target>] [--restub] [--check] [--config <path>] [--lock <path>]
    [--offline]` to the standalone `toolroom` CLI (zero `tomlkit` dependency;
    uses a stdlib-only surgical TOML section editor verified by `tomllib.loads()`,
    mapping cleanly to `toml_edit` in Rust):
    - `--add=<target>[:<relpath>]` (repeatable and/or comma-joined; omitting
      `:<relpath>` uses the target default, `"typings"` for `python`): validates
      target against `STUB_TARGETS` and safe project-relative path rules,
      patches `[toolroom.stubs]` in `toolroom.toml` or `workshop.toml`
      (creating `toolroom.toml` if neither exists), and implies `--restub`.
    - `--remove=<target>` (repeatable and/or comma-joined): removes `<target>`
      from `[toolroom.stubs]` (dropping an empty `[toolroom.stubs]` header
      cleanly), deletes managed generated stub files recorded under
      `targets.<target>` in `.toolroom/stubs.json` (plus now-empty managed
      parent directories), and implies `--restub`.
    - `--restub` (and bare `toolroom stubs`, plus `--check`): reads
      `[toolroom.stubs]` and reconciles disk + `.toolroom/stubs.json`. Never
      falls back implicitly to `("python",)` when `[toolroom.stubs]` has no
      active targets configured (prints an actionable message pointing to
      `toolroom stubs --add=<target>`, while `toolroom create` silently skips
      stub generation when `[toolroom.stubs]` has no active targets).
- `packages/extensions/python/src/livery/extensions/python/_stubs.py`,
  `packages/extensions/{basedpyright,mypy,pyrefly,ty}/`, and
  `packages/workshop/src/livery/workshop/_tool_tasks.py`:
  - Delegate `livery-extensions-python` (`fm sync`, `fm toolroom.restub`,
    `fm env.check`) to `write_target_stubs(root, "python",
    default_dir="typings", ...)`, `check_target_stubs`, and
    `target_stubs_current`, skipping cleanly when `[toolroom.stubs] python = ""`
    disables Python stubs and updating typechecker stub paths when a custom
    `[toolroom.stubs] python` path is configured.
  - Make `fm toolroom.restub`'s docstring and status output in
    `workshop/_tool_tasks.py` language-neutral so future extensions (such as
    TypeScript/Astro) plug into `toolroom.post-sync`, `toolroom.check`, and
    `toolroom.current` with zero changes to `livery-workshop`.
- `packages/toolroom/spec/stubs.md`, `packages/toolroom/spec/table.md`,
  `packages/toolroom/spec/README.md`,
  `packages/toolroom/spec/vectors/stubs.json`, and
  `packages/toolroom/tests/test_spec_vectors.py`:
  - Structure `spec/stubs.md` into two layers: (1) target-neutral closed
    Layer 1 Surface IR (`Option.type_name` 5-variant enum,
    `Option.optional_value`, `Option.choices`, `Option.name` ASCII identifier
    grammar), `[toolroom.stubs]` discovery/validation, surgical TOML patching
    rules for `--add`/`--remove`, commandless-tool filtering, `env = true`
    nearest observation fallback, and the `targets`-keyed `.toolroom/stubs.json`
    `schema = 1` receipt; and (2) per-target rendering specifications starting
    with `## Target: python (.pyi)` (so `## Target: typescript (.d.ts)` appends
    later without editing existing sections).
  - Structure `spec/vectors/stubs.json` with target-neutral `ir_cases`
    (closed 5-variant `type_name` normalization and `Option.name` grammar),
    `config_cases`, `config_refusals` (unknown target, `..` traversal, absolute
    path), `toml_patch_cases` (`--add` / `--remove` section edits including
    dropping empty `[toolroom.stubs]`), and `receipt_cases` alongside
    target-namespaced `targets.python.{cases,index_cases,refusals}` covering
    nested subcommands, `positional` shapes (`none`, `required`, `any`,
    lead-option collision), Python keyword and reserved-parameter escaping,
    `Flag` / `ValuedFlag` / `Value` / hoisted `Literal` aliases and
    alias-collision numbering, custom `negation` with `Defaults on.`,
    Markdown/backslash docstring escaping, `platforms_phrase`, `handles.pyi`,
    and `NameCollision`.
  - Add an integration test in `packages/toolroom/tests/` executing
    `toolroom stubs` (including `--add=python`, `--remove=python`, `--restub`,
    and multi-target receipt preservation) from an isolated `livery-toolroom`
    install and verifying that `mypy`, `basedpyright`, `pyrefly`, and `ty` all
    resolve `from livery.tools import ruff` (typed `Ruff[Result]` handle,
    catching invalid flag types) and `from livery.tools import Tool`.

Acceptance:
- [x] `fm -C=<worktree> test packages/toolroom packages/tools packages/extensions/python packages/workshop` exits `0`, including `test_spec_vectors.py` over target-namespaced `spec/vectors/stubs.json`, multi-target `.toolroom/stubs.json` non-clobbering tests, isolated-wheel `toolroom stubs` verification, non-Python `toolroom create` zero-stub proof, and the 4-typechecker (`mypy`, `basedpyright`, `pyrefly`, `ty`) resolution test.
- [x] `fm -C=<worktree> layering.graph`, `fm -C=<worktree> docs.build`, and `fm -C=<worktree> check` exit `0`.

**Audit** (2026-12-28): Verified all Phase 4 deliverables and ground-truth contracts 1, 2, 3, 4, 5, and 7 in `.claude/worktrees/toolroom-stage2-p4-stubs` (branch `feat/toolroom-stage2-p4-stubs` off `169cb5e06`). Evidence:
- Added `[contract.root.toolroom.stubs]` (`KNOWN_STUB_TARGETS = ("python",)`), `normalize_stub_relpath`, `parse_stub_targets`, eager `validate_table()` validation, target-dispatched `livery.toolroom._stubs` (`STUBS_SCHEMA = 1` keyed by `targets.<target>` in `.toolroom/stubs.json`), stdlib-only surgical TOML editor `patch_stub_targets_toml`, declarative standalone `toolroom stubs` (`--add`, `--remove`, `--restub`, `--check`), `[toolroom.stubs]` hook in `toolroom create`, two-layer `spec/stubs.md`, and `spec/vectors/stubs.json` (`ir_cases`, `ir_refusals`, `config_cases`, `config_refusals`, `toml_patch_cases`, `receipt_cases`, `targets.python.{platform_cases,cases,index_cases,refusals}`).
- Delegated `livery-extensions-python` (`_stubs.py`) to `livery.toolroom`'s `write_target_stubs`, `check_target_stubs`, `target_stubs_current`, and `parse_stub_targets`; wired custom and disabled `[toolroom.stubs] python` paths into `basedpyright`, `mypy`, `pyrefly`, `ty`, and `.gitignore` (keeping default renders byte-identical); made `fm toolroom.restub` language-neutral.
- Isolated wheel test (`test_wheel_install_stubs_lifecycle_and_typecheckers`) installed `livery-strongroom`, `livery-toolroom`, and `livery-tools` wheels into a fresh venv, exercised `toolroom stubs --add=python`, `--check`, and `--remove=python`, and verified `mypy`, `basedpyright`, `pyrefly`, and `ty` all resolve `from livery.tools import Tool, ruff` (accepting `ruff.check("a.py", fix=True)` and rejecting `ruff.check(fix=123)`).
- `test ! -e .claude/worktrees/toolroom-stage2-p4-stubs/packages/toolroom/src/livery/__init__.py && test ! -e .claude/worktrees/toolroom-stage2-p4-stubs/packages/tools/src/livery/__init__.py` exited `0`; `toolenv` grep matched only the 6 `LEGACY_ENV_DIR` / `LEGACY_ENV_META` migration and ignore sites.
- `fm -C=.claude/worktrees/toolroom-stage2-p4-stubs layering.graph` exited `0` (1.0s); `fm -C=.claude/worktrees/toolroom-stage2-p4-stubs docs.build` exited `0` (2m44s, `886 page(s) under docs/`, `No issues found`).
- `fm -C=.claude/worktrees/toolroom-stage2-p4-stubs check` exited `0` (7m22s, `proved: wrote 446 unit(s) to proved-local`, `0` coverage hints; single-OS coverage: `packages/toolroom` `99.6%`, `packages/extensions/python` `99.9%`, `packages/extensions/basedpyright` `100.0%`, `packages/extensions/mypy` `100.0%`, `packages/extensions/pyrefly` `100.0%`, `packages/extensions/ty` `100.0%`, `packages/workshop` `89.7%`, `packages/extensions/workflow` `87.1%`, `packages/toolroom-registry` `89.6%`, `packages/footman` `93.1%`, `packages/workshop-e2e` `78.5%`).

### Phase 5: Retire unversioned signed-index tolerance, add comma-joined `version_key` constraints, and freeze `spec/` golden vectors

Status: landed
Depends on: Phase 4

Deliverables:
- Retire the Plan 1B Phase T3 temporary unversioned signed-document tolerance
  (`notes/20261217-toolroom-supply-chain-and-crypto-plan.md` line 119):
  - Verify live `https://tools.livery.sh/pointer.json` (`schema = 2`,
    `version >= 1`, `expires`) and `https://tools.livery.sh/keys.json`
    (`version >= 1`) before flipping the client floor.
  - In `packages/toolroom/src/livery/toolroom/_signing.py` and `_catalogue.py`,
    raise default `min_version` and `min_keys_version` from `0` to `1` on
    `verify_keys_document`, `_verify_keys_with_expired`, and `verify_pointer`
    (defaulting `version: int = 1` on `sign_keys_document`), and require a
    valid future RFC 3339 UTC `expires` string on every signed `pointer.json`
    verified through `verify_pointer` (unsigned local development indexes
    without `[toolroom] index-key` do not call `verify_pointer` and remain
    unaffected).
  - Update `packages/toolroom/spec/index.md` and
    `packages/toolroom/spec/vectors/signing.json` (migrating `pointer_cases`
    and `pointer_refusals` from legacy unversioned `schema = 1` fixtures to
    `schema = 2` with signed `version >= 1` and `expires`, and adding golden
    refusal vectors for unversioned `pointer.json`, unversioned `keys.json`,
    and missing `expires` on first contact), update synthetic signed-pointer
    fixtures in `packages/toolroom/tests/` and
    `packages/toolroom-registry/tests/`, and retire the `Temporary, replaced by`
    row in `notes/20261217-toolroom-supply-chain-and-crypto-plan.md`.
- `packages/toolroom/src/livery/toolroom/_requirement.py`, `_lock.py`,
  `_env.py`, `_cli.py`, and `__init__.py`:
  - Add `Constraint` (`op`, `target`, `prefix_wildcard`) and `CONSTRAINT_OPS =
    (">=", ">", "<=", "<", "==", "!=")` evaluated over `version_key`
    (`(right_zero_padded_nums, patchlevel)`, with `.*` allowed strictly as the
    trailing dot-segment on `==` and `!=`, and unreadable `nums == ()`
    versions excluded from positive numeric bounds and `==` / `==X.*`).
  - Extend `Spec.parse` (`name[options]?<constraints>@scope`) and
    `Requirement.parse` to parse comma-joined comparators before `@scope`
    (for example `node>=22,<23@linux,macos-arm` or `node==22.*,!=22.1.*`),
    canonicalising `str(spec)` without interior spaces.
  - Explicitly refuse SemVer-assuming operators (`^`, `~`, `~=`), wildcards on
    ordering operators (`>=22.*`, `<22.*`, `>22.*`, `<=22.*`), bare or
    malformed wildcards (`==*`, `==10.4p1.*`), empty clauses (`ruff>=0.5,`),
    and non-numeric targets (`ruff>=nightly`) with `SpecError` / `LockError`
    naming the offending clause and supported operators.
  - Preserve `Spec.floor` and `Requirement.floor` (returning the highest `>=`
    lower bound when present, `""` otherwise, and accepting `floor=` in
    constructors) while evaluating full `constraints` across `resolve_lock`
    (including invalidating a `keep` pin when a newly added upper bound or
    `!=` excludes it), `env_tools` version validation, and `Env.create`
    `allow-host` / `system-check` / `env` binary probing.
- `packages/toolroom/spec/table.md`, `packages/toolroom/spec/lock.md`,
  `packages/toolroom/spec/README.md`,
  `packages/toolroom/spec/vectors/scope.json`,
  `packages/toolroom/spec/vectors/lock.json`, and
  `packages/toolroom/tests/test_spec_vectors.py`:
  - Document the exact constraint grammar, right-zero-padded
    `(nums, patchlevel)` comparator rules, prefix-wildcard matching, kept-pin
    re-resolution, and refusals in `spec/table.md` and `spec/lock.md`.
  - Expand `spec/vectors/scope.json` and `spec/vectors/lock.json` (plus vector
    runners in `test_spec_vectors.py`) with golden cases for all 8 comparator
    forms across SemVer, 2-part (`2.40` vs `>=2.40.0`), 4-part, OpenSSH
    patchlevels (`10.4p1` vs `10.4p2`), build-tagged versions (`0.6.0-wk.5`),
    unreadable `"nightly"`, upper-bound lock selection, kept-pin eviction on
    tightened upper bound, and refusals for `^`, `~`, `~=`, and invalid
    wildcards.

Acceptance:
- [x] `fm -C=<worktree> test packages/toolroom packages/toolroom-registry packages/workshop` exits `0`, with `test_spec_vectors.py` passing 100% of `version.json`, `scope.json`, `record.json`, `lock.json`, `env.json`, `signing.json` (`schema = 2`, mandatory `version >= 1` and `expires`), and `stubs.json` vectors, and `verify_pointer` / `verify_keys_document` refusing unversioned or non-expiring signed documents on first contact (`min_version = 1`).
- [x] `fm -C=<worktree> layering.graph`, `fm -C=<worktree> docs.build`, and `fm -C=<worktree> check` exit `0`.

**Audit** (2026-12-28): Verified all Phase 5 deliverables and ground-truth contracts 2, 5, and 7 in `.claude/worktrees/toolroom-stage2-p5-spec` (branch `feat/toolroom-stage2-p5-spec`, based on merged Phase 4 `91947b3c`). Evidence:
- Confirmed live `https://tools.livery.sh` endpoints serve `pointer.json` (`schema = 2`, `version = 26`, `expires = 2027-01-27T03:19:54Z`) and `keys.json` (`schema = 1`, `version = 1`) before raising the client floor.
- Raised default `min_version = 1` and `min_keys_version = 1` on `verify_keys_document`, `_verify_keys_with_expired`, and `verify_pointer` (defaulting `sign_keys_document(..., version=1)`), required valid future RFC 3339 UTC `expires` on every verified `pointer.json`, raised `_read_index_state` default floor to `(1, 1)` on first contact, migrated `spec/vectors/signing.json` to `schema = 2` with `version = 1` and `expires` plus 3 new first-contact refusal vectors, updated `spec/index.md` and synthetic signed fixtures in `toolroom`, `toolroom-registry`, and `workshop`, and retired the Plan 1B `Temporary, replaced by` row in `notes/20261217-toolroom-supply-chain-and-crypto-plan.md`.
- Added `CONSTRAINT_OPS` and `Constraint(op, target, prefix_wildcard)` evaluated over right-zero-padded `(nums, patchlevel)` from `version_key` across `_requirement.py`, `_lock.py`, `_engine.py`, `_env.py`, `_cli.py`, `__init__.py`, and `workshop/_tools.py` (with `redundant_extension_tool_warnings` constraint implication checks and `Env.create` / `Store.supply` probing active host constraints), updated `spec/table.md`, `spec/lock.md`, `spec/vectors/scope.json` (40 `constraint_eval_cases`, `==1.0` valid, SemVer/wildcard/empty/non-numeric refusals), and `spec/vectors/lock.json` (`resolution_cases`, `resolution_refusals`), and wired runners in `test_spec_vectors.py`.
- `fm -C=.claude/worktrees/toolroom-stage2-p5-spec layering.graph` exited `0` (0.6s); `fm -C=.claude/worktrees/toolroom-stage2-p5-spec docs.build` exited `0` (2m36s, `886 page(s) under docs/`, `No issues found`).
- `fm -C=.claude/worktrees/toolroom-stage2-p5-spec check` exited `0` (7m26s, `proved: wrote 446 unit(s) to proved-local`, `0` coverage hints; single-OS coverage: `packages/toolroom` `99.6%`, `packages/toolroom-registry` `89.6%`, `packages/workshop` `89.7%`, `packages/extensions/python` `99.9%`, `packages/extensions/workflow` `87.1%`, `packages/footman` `93.1%`, `packages/workshop-e2e` `78.5%`).

### Phase 6: `UpdateDriver` re-lock guard, release wave rehearsal, `livery-examples` wheel proof, and publication

Status: landed
Depends on: Phase 5

Deliverables:
- `packages/extensions/workflow/src/livery/extensions/workflow/_update_driver.py`
  and `/Users/willem/Documents/Repositories/livery-examples/example-web/scripts/examples_fleet.py`:
  - In `UpdateDriver.prepare()` (and `examples_fleet.py:prove_wheels_against_examples`),
    detect when `apply_project` rewrites `pyproject.toml` after `uv sync` (such
    as migrating `[dependency-groups] dev` from `livery-toolroom>=0.6.2` to
    `livery-tools>=0.1.0` and adding `"livery-tools" = false` under
    `[tool.uv.exclude-newer-package]`), and re-run `uv lock` + `uv sync` +
    `apply_project` once before `run_gate` / `fm drift.check` so `uv.lock` and
    `.workshop-pins/*.txt` stay completely consistent in one update pass.
- Desk release rehearsal and pre-PyPI `livery-examples` proof:
  - Run `fm workflow.release --local` on clean `main` across the full
    unreleased topological wave:
    1. Wave root foundations: `livery-tools` (`v0.1.0`) and `livery-toolroom`
       (`v0.17.0`, breaking bump from `0.16.1` carrying the breaking changelog
       entry that replaces the handles package with `livery-tools` and retires
       `livery-toolroom-env`).
    2. Direct core dependents: `livery-git`, `livery-forge`, `livery-lodge`,
       `livery-toolroom-registry` (`v0.8.0`, breaking bump for
       `livery.toolroom_registry`), and `livery-workshop` (`v0.23.0`).
    3. Widened extensions (`livery-extensions-python`,
       `livery-extensions-workflow`, `livery-extensions-mypy`, and all
       extensions whose `livery-toolroom` / `livery-toolroom-env` /
       `livery-workshop` bounds moved).
  - Run `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web examples.prove-wheels`
    against the rehearsed `packages/**/dist/*.whl` wheelhouse across all 5
    example repositories (`example-python`, `example-native`, `example-rust`,
    `example-web`, `example-extension`) before publishing anything to PyPI.
- PyPI publication, site deployment, and 3-forge `livery-examples` rollout:
  - Execute `fm workflow.release ... --armed` reusing
    `<git-dir>/workshop/release-rehearsal.json`, tracking the release PR and
    `release.yml` run to completion and verifying PyPI availability of
    `livery-tools`, `livery-toolroom` (`0.17.0`), `livery-toolroom-registry`
    (`0.8.0`), `livery-workshop`, and widened extensions, plus green deployment
    of `livery.sh` (`deploy-website.yml`), `tools.livery.sh`
    (`deploy-tools-site.yml`), and `docs.livery.sh` (`pages.yml`).
  - Upgrade `livery-examples` across GitHub and Work Gitea (staging matching
    authored-tree parity locally on `gitlab/*` without triggering paused GitLab
    SaaS pipelines before `2027-01-01`), verify `examples.parity` across all 3
    forges, and update `notes/20261217-toolroom-roadmap.md` to mark Stage 2
    (and Stage 4's `version_key` constraint deliverable) complete.

Acceptance:
- [x] `fm -C=<worktree> test packages/extensions/workflow` and `fm -C=<worktree> check` exit `0` for the `UpdateDriver` re-lock guard. (`2026-12-28`: `test packages/extensions/workflow` exit `0` in 1m50s, `packages/extensions/workflow` `86.2%`; full `check` exit `0` in 9m22s, `87.0%` vs `85.0%` floor, `0` coverage hints.)
- [x] `fm workflow.release ... --local` on clean `main` writes `<git-dir>/workshop/release-rehearsal.json` and candidate wheels under `packages/*/dist/`.
- [x] `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web examples.prove-wheels` exits `0` across all 5 example repositories against the local candidate wheels prior to PyPI publish.
- [x] `fm workflow.release ... --armed` merges and `release.yml`, `pages.yml`, `deploy-website.yml`, and `deploy-tools-site.yml` complete green, with `uv pip install --dry-run` resolving `livery-tools==0.1.0` and `livery-toolroom==0.17.0` from PyPI.
- [x] `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web check` and `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web examples.parity` exit `0` across `github`, `gitea`, and `gitlab`.

**Audit** (2026-12-28): All Phase 6 deliverables, release wave publication, site deployments, and 3-forge `livery-examples` parity verified green:
- `nextest` wheel extra fix: PR `#2475` (`fix(extensions/nextest): declare livery-extensions-docs in wheel test extra`, `a33cbd6b`) merged onto `main` at `a1800f3e463592900091f6e7dec38a968e67bbd6` (21m56s, 22m19s total).
- Local 44/44 release rehearsal: `fm -k workflow.release --all-unreleased --local` exited `0` (`validated 44/44 member(s); 0 failed` in 22m18s, receipt `.git/workshop/release-rehearsal.json` recorded at `a1800f3e463592900091f6e7dec38a968e67bbd6`).
- Pre-PyPI wheel proof: `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web examples.prove-wheels` exited `0` in 1m20s (5/5 `prove ok`: `example-python`, `example-native`, `example-rust`, `example-web`, `example-extension`).
- Release PR & wave: `fm workflow.release --all-unreleased --armed` kept all 44 wheels/legs from the local rehearsal and merged PR `#2476` (`chore(release): released 44 packages`) onto `main` at `eafa0c53d3` in 11m42s.
  - `release.yml` `#52255437797` published, served, and tagged 32/44 packages (including `livery-tools v0.1.0`, `livery-toolroom v0.17.0`, `livery-toolroom-registry v0.8.0`, `livery-workshop v0.23.0`, `livery-footman v0.67.2`, `livery-forge v0.16.3`, `livery-git v0.7.3`, `livery-lodge v0.2.3`, `livery-extensions-workflow v0.7.4`, `livery-extensions-docs v0.7.0`) before transient PyPI HTTP 502 Bad Gateway hit `.tar.gz` uploads for `cpp`, `launchers`, `python`, and `ruff`.
  - Re-dispatched `release.yml` `#52257121742` (`fm workflow.release.dispatch --again`) succeeded in 2m11s, cutting the remaining 12 receipt tags; `fm workflow.release.dispatch` confirmed all 44/44 receipt tags cut (`nothing to dispatch`).
- Site deployments: `tools-publish.yml` (`#52255437737`), `pages.yml` (`#52255437721`), `deploy-observatory.yml` (`#52255437589`), `deploy-extensions-site.yml` (`#52255437494`), and `deploy-website.yml` (`#52255437443`) all succeeded on `eafa0c53d3`. Latest path-filtered `deploy-tools-site.yml` run `#52215920128` succeeded on `169cb5e06b` (Phase 3).
- PyPI verification: `uv pip install --dry-run --refresh --no-config --python 3.14 --target <tmp>` resolved 25 packages in 778ms including `livery-tools==0.1.0`, `livery-toolroom==0.17.0`, `livery-toolroom-registry==0.8.0`, `livery-workshop==0.23.0`, `livery-extensions-python==0.7.3`, `livery-extensions-nextest==0.1.1`, `livery-extensions-maturin==0.1.5`, and `livery-extensions-nanobind==0.5.3`.
- `livery-examples` rollout across GitHub and Work Gitea (all 10 PRs merged, `gitlab/*` updated locally and staged without pushing while GitLab CI stays paused until `2027-01-01`; `ci.degrade` cleared on every repo where used):
  - `example-python`: GitHub PR `#10` (`ef48b6f3464acb5e698fac31acfbdb3d16edc129`, 13m17s), Work Gitea PR `#9` (`997817ad70bec4108af9d65857ce64ff4ac0721b`, 3m05s).
  - `example-native`: GitHub PR `#11` (`40f2048cff61916a412d4bc99539813ca0c40960`, 14m17s), Work Gitea PR `#7` (`83e1f283da7cf6d7ee2521f552c08cd38baf30dc`, 4m22s).
  - `example-rust`: GitHub PR `#4` (`5e4700f`, rerun 3m49s after `ci.degrade --skip=macos`, cleared), Work Gitea PR `#8` (`692abd0`, 5m19s).
  - `example-web` (including `scripts/examples_fleet.py` re-lock guard): GitHub PR `#19` (`907689c8ad721ff8a9bfc9961829f5905b2faef3`, 1m51s), Work Gitea PR `#12` (`97deedb5a7422c4479849a4cdeadf8822b73a395`, 2m26s).
  - `example-extension`: GitHub PR `#10` (`6f08b7b84a3b24c5c048e6daa43d33b28e4fe30d`, rerun ~2m15s after `ci.degrade --skip=macos`, cleared), Work Gitea PR `#5` (`f9dfb2be6911e14aa491a581ed4bad3fe4a0bf41`, 2m20s).
- Parity and gate: `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web examples.parity` exited `0` (0.2s, 5/5 `parity ok` across `gitea, github, gitlab`); `fm -C=/Users/willem/Documents/Repositories/livery-examples/example-web check` exited `0` (0.4s).

## Temporary, replaced by

| Scaffold | Replaced by |
| --- | --- |
| `LEGACY_ENV_DIR = ".toolenv"` and `LEGACY_ENV_META = "toolenv.json"` auto-removal in `Env.create` / `Env._write_meta` / `fm sync`, fallback reads in `Env.metadata()`, and ignore entries in discovery, provenance, and pytest observer | Removal of `LEGACY_ENV_DIR` and `LEGACY_ENV_META` compatibility once active developer checkouts, lodges, and `livery-examples` have synced onto `.toolroom/` and `toolroom.json` (Stage 6 `1.0` cleanup) |
| Legacy `typings/livery/toolroom/` directory cleanup inside `livery.toolroom.write_stubs` | Removal at Stage 6 `1.0` once all workspaces carry `typings/livery/tools_stubs/` |
| Historical `livery-toolroom-env` `0.5.4` release on PyPI | Retired in `livery-toolroom` `0.17.0` changelog and docs; no further `livery-toolroom-env` releases cut |
| Paused GitLab `livery-examples` schedules during Phase 6 fleet rollout | Re-enabled weekly `workshop: maintenance` schedule after GitLab Free CI minutes reset on `2027-01-01` (`notes/20261227-releases-and-examples-lifecycle-plan.md`) |

## Decision record

- **2026-12-17, Willem:** Split toolroom right after Plan 1B into
  `livery-tools` (`livery.tools`, zero-dependency Python handle runtime),
  `livery-toolroom` (`livery.toolroom`, standalone `toolroom` CLI, store, and
  opt-in `toolroom stubs`, continuing PyPI `>=0.16.0` and retiring
  `livery-toolroom-env`), and `livery-toolroom-registry`
  (`livery.toolroom_registry`, records, surface extraction, and index
  publishing); rename `.toolenv/` to `.toolroom/`; re-export generated handles
  via `from livery.tools_stubs.handles import *` under configurable `typings/`.
- **2026-12-17, Willem:** Standardise one version-constraint grammar across all
  upstream versioning schemes: comma-joined comparators (`>=`, `>`, `<=`, `<`,
  `==`, `!=`) plus prefix wildcards (`==22.*`, `!=22.1.*`) evaluated on
  `version_key`, omitting SemVer-specific `^`, `~`, and `~=`.
- **2026-12-27:** Start `livery-tools` at `0.1.0` (matching workshop's native
  initial release baseline) while bumping `livery-toolroom` from `0.16.1` to
  `0.17.0` via a breaking commit (`!`) so `widen_breaking_members` widens and
  re-stamps all dependent workspace packages atomically in one topological
  release wave.
- **2026-12-27:** Design stub generation as a declarative, multi-target
  architecture from `schema = 1` so future targets (such as `typescript` `.d.ts`
  or shell completions) land additively with zero schema, CLI, or API breaks:
  separate language-neutral `_surface.py` IR (closed 5-variant
  `Option.type_name` enum `("bool", "str", "int", "float", "list[str]")`,
  `optional_value`, `choices`, canonical `snake_case` ASCII `Option.name`
  grammar preserving case-sensitive upstream flags) and `_stubs.py`
  target-registry orchestration (`STUB_TARGETS`, `StubTarget`, declarative
  `toolroom stubs --add/--remove/--restub/--check` backed by a stdlib-only
  surgical `[toolroom.stubs]` TOML editor with zero implicit `("python",)`
  fallback) from `_stubs_python.py`; key `.toolroom/stubs.json` by
  `targets.<target>.{out,source,lock,locked,written}`; and namespace
  `spec/vectors/stubs.json` under `targets.<target>`.
- **2026-12-27:** Retire `Toolenv` naming in favour of `livery.toolroom.Env`,
  rename `toolenv.json` to `toolroom.json` (`ENV_META` / `LEGACY_ENV_META`),
  rename `spec/toolenv.md` and `spec/vectors/toolenv.json` to `spec/env.md` and
  `spec/vectors/env.json`, and include `stubs.json` plus both `toolroom.json`
  and legacy `toolenv.json` in `Env.remove()` so `"toolenv"` survives only in
  legacy migration cleanup and its migration tests.
- **2026-12-27:** Right-zero-pad numeric tuples when evaluating `version_key`
  constraint comparators (`(22,)` equals `(22, 0, 0)` at patchlevel `0`, and
  prefix `==22.*` pads short tuples to prefix length) and exclude unreadable
  versions (`nums == ()`, such as `"nightly"`) from matching positive numeric
  bounds so `<23` never selects `"nightly"`.
- **2026-12-27:** Sequence `livery.toolroom_registry` ahead of the
  `livery-tools` / `livery-toolroom` split so `livery/toolroom/` ceases to be a
  multi-distribution PEP 420 namespace before `livery/toolroom/__init__.py` is
  created, keeping every intermediate commit gate-green under
  `tests/test_namespaces.py`.
- **2026-12-27:** Stage 1 (`Plan 1B` Phases `T1` to `T4` plus offline root
  re-sign of `packages/toolroom-registry/keys.json` at `version = 1` in
  `8a56d8760`) is already complete on `main`. Mark Stage 1 complete in
  `notes/20261217-toolroom-roadmap.md` during Phase 1, and retire Phase T3's
  temporary first-contact tolerance for unversioned / non-expiring signed
  `pointer.json` and `keys.json` documents (`min_version = 1`, `schema = 2`
  `signing.json` vectors) in Phase 5 so Stage 5 Rust targets a single strict
  signed-index specification.

## Open

None.
