# Toolenv and standalone `toolroom` (`livery-toolroom-env`)

Status: Complete (Phases 1-5 merged/implemented 2026-12-06). Replaces Phases 1-4 of
`notes/20261006-toolenv-plan.md` (updated for `main`'s `[toolroom]` table,
`toolroom.lock`, Windows trampolines, and `packages/extensions/*`). Companion
plan to `notes/20261206-toolroom-registry-plan.md` (the registry and supply
chain side).

## The prompt (Willem)

> Add a command line app to toolroom that exposes its functionality, so it no
> longer depends on footman. Used like virtualenv, or parts of uv: multiple
> toolenvs with different versions of the same tool, a shared cache, quick
> bringup and bringdown. The whole idea is that it is a central store, like
> PyPI, except we host no content, just records. Not interested in scripts and
> plugins, and I want to be very aware of supply chain issues. Nothing in this
> should be Python specific; it should port cleanly to Rust. (Willem, 2026-10-06)

> Split the client/toolenv side from the registry side so the client stays
> minimal and low-hassle, and a supply chain protection product can sit in
> between later. Move `toolroom.lock` to TOML and embed delegated graphs in it.
> Make local private records configurable in `[toolroom]` (out of workshop),
> refuse collisions by default with explicit opt-in overrides, and guard the
> configured `records` path automatically in `CODEOWNERS`. (Willem, 2026-12-06)

> Rename `toolroom-store` to `toolroom-env` (`livery.toolroom.env`) and
> `toolroom-bench` to `toolroom-registry` (`livery.toolroom.registry`). Use
> `.toolenv/` as the one way to provision tools inside workshop checkouts as
> well as standalone projects (like `.venv/` for Python). (Willem, 2026-12-06)

## What exists on `main` (2026-12-06)

- `livery-toolroom` (`livery.toolroom.tools`): typed Python tool handles.
  Optional footman lane via `_host.py`; unchanged by this plan.
- `livery-toolroom-store` (to be renamed `livery-toolroom-env` /
  `livery.toolroom.env`): depends only on `livery-strongroom` and
  `livery-toolroom` (no footman, no workshop). Already owns `_record.py`,
  `_catalogue.py`, `_lock.py`, `_engine.py`, `_trampoline.py` +
  `_trampoline_x64.exe`, `_home.py`, and `_table.py` (`contract.toml`).
- `livery-toolroom-bench` (to be renamed `livery-toolroom-registry` /
  `livery.toolroom.registry`): record authoring, `--help` surface probing, and
  published index building (`packages/toolroom-bench/records/`).
- `packages/workshop/src/livery/workshop/_tools.py` (2,008 lines): still holds
  the checkout toolenv lifecycle (`ToolReceipt`, `materialise`, host-copy stat
  caching, `.workshop/bin` linking, `.workshop/receipts/`, shell env emission,
  receipt gap checks), delegated graph resolution (`_pypi_graph`, `_npm_graph`),
  hardcoded root `records/` layering (`_local_records`), and `[workspace] hosts`.
- `packages/workshop/src/livery/workshop/_governance.py`: currently hardcodes
  `/records/` in `privileged_paths()`.
- `packages/toolroom-store/` has no `spec/` directory and no golden vectors yet
  (unlike `packages/strongroom/spec/`).

## Ground-truth contracts (do not violate)

1. **The client verifies hashes, not vendor plugins.** Consumer install checks
   only the signed index pointer (Registry Plan), immutable strongroom trees,
   and exact artifact SHA-256 digests. No scripts, no hooks, no plugins, no
   external verifier binaries required on consumer machines.
2. **Tools are per machine, never per environment.** A toolenv is links,
   trampolines, receipts, and env metadata pointing into the shared store under
   `Home`. Removing a toolenv deletes its links and receipts, never cached
   versions in `Home.tools`.
3. **One project toolenv layout everywhere: `.toolenv/`.** Both standalone
   `toolroom` projects and workshop checkouts provision tools into `.toolenv/`
   (beside `.venv/`), replacing `.workshop/bin` and `.workshop/receipts/`.
4. **One self-contained lockfile.** `toolroom.lock` is TOML and embeds delegated
   tool graphs directly, so `toolroom create --lock <file>` needs only that one
   file with no sibling graphs directory and no `.gitignore` carve-outs.
5. **One implementation of `Toolenv`, two callers.** `toolroom` (CLI) and
   `fm sync` / `fm env.emit` / `fm env.check` (workshop) both call `Toolenv` in
   `livery-toolroom-env`. The CLI holds no logic the package API does not expose.
6. **No footman or workshop in `livery-toolroom-env`.** Installing
   `livery-toolroom-env` alone in a clean venv gives a working `toolroom` CLI.
7. **Explicit local records, strict by default.** Private repository records are
   configured via `[toolroom] records` (no silent root `records/` discovery),
   use the exact same `.jsonl` record format as the central index, refuse name
   collisions with the index by default, and allow explicit opt-in via
   `[toolroom] overrides`. Workshop automatically guards the configured path in
   `CODEOWNERS`.
8. **Specified for Rust portability.** Nothing in `livery-toolroom-env`, the
   lock, `.toolenv/`, or the index requires Python on the consumer machine.
   Every format and ordering rule is specified in `packages/toolroom-env/spec/`
   with golden vectors before a second implementation starts.
9. **Kebab-case keys, no backwards-compatibility shims.** Pre-beta: migrate in
   place, keep `schema = 1`, and do not encode retired spellings or legacy
   format handlers in source code. Unknown keys simply fail normal schema
   validation.

## Phases

Each phase lands gate-green and mergeable alone. Refusals and edge cases are
tested before happy paths.

### Phase 1: Rename `toolroom-store` -> `toolroom-env` and `toolroom-bench` -> `toolroom-registry`

Pure mechanical rename with zero behavior change, keeping diffs clean before
changing formats or moving code out of workshop.

**Deliverables:**
- Rename `packages/toolroom-store` -> `packages/toolroom-env`:
  - Distribution name: `livery-toolroom-env`, module: `livery.toolroom.env`,
    footman doctor entry point updated to `livery.toolroom.env._doctor:doctor`.
- Rename `packages/toolroom-bench` -> `packages/toolroom-registry`:
  - Distribution name: `livery-toolroom-registry`, module:
    `livery.toolroom.registry`, footman plugin entry points updated to
    `livery.toolroom.registry:tasks`.
- Update all imports, `pyproject.toml` dependencies, `workshop.toml`
  (`[toolroom] index = "packages/toolroom-registry/records"`), `uv.lock`,
  `CODEOWNERS`, docs, and tests across the monorepo.

**Acceptance:**
- `fm sync`, `fm docs.build`, and `fm check` exit 0.
- `grep -rn "toolroom_store\|toolroom\.store\|toolroom-store\|toolroom_bench\|toolroom\.bench\|toolroom-bench" packages/ workshop.toml pyproject.toml`
  returns only CHANGELOG/historical notes (zero live code/config references).

### Phase 2: `[toolroom]` ownership, TOML `toolroom.lock` with embedded graphs, and configurable local `records`

Move table validation, local record layering, delegated graph resolution, and
the TOML lock format into `livery-toolroom-env`.

**Deliverables:**
- `packages/toolroom-env/src/livery/toolroom/env/contract.toml` and `_table.py`:
  - Add `hosts`, `records`, and `overrides` keys to `[toolroom]`.
  - Validate `[toolroom]` keys and value types inside `read_table()` so
    standalone `toolroom.toml` gets the same unknown-key / wrong-type refusals
    as workshop.
  - Refuse when both `workshop.toml` and `toolroom.toml` exist in one directory
    (naming both files); support explicit `path` override for `--config`.
- `packages/toolroom-env/src/livery/toolroom/env/_catalogue.py`:
  - Move local record layering out of `workshop/_tools.py` into
    `livery-toolroom-env` (e.g. `Catalogue.from_table(root, table, ...)`).
  - Read local records only when `[toolroom] records` is configured (relative to
    the config directory). Refuse collisions with the primary index unless the
    tool name is listed in `[toolroom] overrides`; refuse an override naming a
    tool absent from `[toolroom] records`.
- `packages/toolroom-env/src/livery/toolroom/env/_lock.py` and `_engine.py`:
  - Switch `toolroom.lock` to deterministic TOML (`schema = 1`), read with
    stdlib `tomllib` and written with a small stdlib canonical TOML serializer
    (zero third-party deps). Migrate `toolroom.lock` in place with no legacy
    JSON reader.
  - Embed delegated tool graphs (`pypi`, `npm`) directly inside `toolroom.lock`
    and retire `GRAPHS = ".workshop/graphs"`.
  - Verify empirically whether `uv pip compile --format pylock.toml --universal`
    produces byte-deterministic output and works with `uv pip install
    --require-hashes`; adopt PEP 751 `pylock.toml` if deterministic and
    strictly hash-verified, otherwise keep hashed `requirements.txt` as a
    literal TOML multiline string (and record the verdict in the decision
    record).
  - Materialise embedded graphs to a content-addressed file under
    `Home.graphs / <sha256>` before invoking `uv pip install` or `npm ci`.
  - Move delegated graph resolvers (`pypi`, `npm`) into `livery-toolroom-env`
    (accepting optional `python_version` instead of importing `workshop._pythons`).
- `packages/workshop/src/livery/workshop/_tools.py`, `_contract.py`,
  `_governance.py`, root `workshop.toml`, `.gitignore`:
  - Move `hosts` from `[workspace]` to `[toolroom]` in place (remove `hosts`
    from `[workspace]` schema; normal unknown-key validation rejects it with
    no special-case retired-key message).
  - Update `privileged_paths()` in `_governance.py` to guard whatever path
    `[toolroom] records` names (plus `/toolroom.toml` when present) instead of
    hardcoding `/records/`.
  - Remove `!.workshop/graphs/` from `.gitignore`, delete `.workshop/graphs/`,
    and regenerate root `toolroom.lock` in TOML.

**Acceptance:**
- `fm check` exits 0.
- Refusal tests pass for: unknown `[toolroom]` key in standalone
  `toolroom.toml`; both `workshop.toml` and `toolroom.toml` present; colliding
  local record without override; unused entry in `[toolroom] overrides`;
  malformed TOML in `toolroom.lock`.
- `privileged_paths()` test proves a custom `[toolroom] records = "tools/recs"`
  appears in generated `CODEOWNERS` under root owners.
- `.workshop/graphs/` is gone and `toolroom.lock` is valid TOML carrying all
  delegated graphs inline.

### Phase 3: `Toolenv` in `livery-toolroom-env` and `.toolenv/` as the single workshop layout

Extract the toolenv lifecycle out of `workshop/_tools.py` into `Toolenv` in
`livery-toolroom-env`, and move workshop checkouts from `.workshop/bin` +
`.workshop/receipts/` to `.toolenv/`.

**Deliverables:**
- `packages/toolroom-env/src/livery/toolroom/env/_home.py`:
  - Add `Home.envs` (`envs/` for named toolenvs) and `Home.graphs` (`graphs/`
    for content-addressed materialised delegated graphs).
- `packages/toolroom-env/src/livery/toolroom/env/_toolenv.py` (exported from
  `livery.toolroom.env`):
  - `Toolenv` bound to any directory (`bin/`, `receipts/`, env metadata linking
    it to its lock), defaulting to `.toolenv/` in a project directory.
  - `ToolReceipt`, `Materialised`, `create()`, `refresh()`, `emit(shell)`
    (`posix` / `windows`), `check()` (receipt gap verification), `receipts()`,
    and `remove()` (removes links, trampolines, receipts, and toolenv metadata;
    never deletes cached versions in `Home.tools`).
  - Preserves file-stat `host-allowed` receipt caching, `link`/`path`/`none`
    modes, Windows script trampolines, and `allow-host` floor checks.
- `packages/workshop/src/livery/workshop/_tools.py`, `_render.py`, `setup.sh`,
  and `.gitignore` template:
  - Provision workshop checkouts at `<root>/.toolenv/` (beside `.venv/`) via
    `Toolenv`, retiring `.workshop/bin/` and `.workshop/receipts/`.
  - Add `.toolenv/` to the rendered `.gitignore` template (and root
    `.gitignore`).
  - Keep workspace-only responsibilities in `_tools.py`: 6-site requirement
    union, `VERDICT_PHASES` / `PINNED_TOOLS` policy, and CI step emission.
  - `fm env.emit` layers workshop variables on top of `Toolenv.emit(shell)`.
  - Drop `livery-workshop`'s direct `livery-strongroom` dependency once
    `_tools.py` and `_ci_tasks.py` go through `livery-toolroom-env` errors and
    helpers.
- Move Python `.pyi` stub generation out of `livery-toolroom-env` and
  `livery-workshop` core:
  - Move `_stub.py` from `packages/toolroom-env` into `packages/toolroom`
    (`livery-toolroom`), so `livery-toolroom-env` stays 100% language-neutral
    for the Rust port and `livery-workshop` core has no knowledge of Python
    stubs.
  - Wire `typings/` stub refresh (`restub`) through `livery-extensions-python`
    on `fm sync` so Python repositories generate stubs automatically while
    non-Python repositories (C++, Astro, Rust) do not.

**Acceptance:**
- `fm check` exits 0.
- Running `fm sync` creates `.toolenv/bin` and `.toolenv/receipts` (and no
  `.workshop/bin` or `.workshop/receipts`); running `fm sync` a second time
  changes nothing (idempotent refresh pinned by test).
- `fm env.emit posix` and `fm env.emit pwsh` emit `.toolenv/bin` (or tool store
  directories under `mode = "path"`) and match all updated emission and receipt
  gap tests (standalone `toolroom env --shell` accepts `posix|windows`).
- `Toolenv.remove()` deletes bin links, trampolines, and receipts while leaving
  `Home.tools/<name>@<version>` intact (pinned by test).

### Phase 4: Standalone `toolroom` CLI in `livery-toolroom-env`

Expose the `livery-toolroom-env` API through a zero-footman `toolroom` console
script.

**Deliverables:**
- `packages/toolroom-env/src/livery/toolroom/env/_cli.py`:
  - Stdlib `argparse` CLI over `read_table`, `Catalogue`, `resolve_lock`,
    `Lock`, `Home`, `Store`, and `Toolenv`.
  - Config discovery: `toolroom.toml` or `workshop.toml` in the target
    directory (refusing when both exist), or explicit `--config <path>`.
  - Verbs:
    - `toolroom lock [dir]` (`--config`, `--index`, `--records`, `--platform`,
      `--relock`)
    - `toolroom create [path] | --name <name>` (defaults to `.toolenv`,
      supports `--lock`, `--config`, `--offline`)
    - `toolroom env [path|name] --shell posix|windows` (defaults to `.toolenv`)
    - `toolroom list` (named toolenvs under `Home.envs` and their locked tools)
    - `toolroom check [path|name]` (verify receipts against lock and disk)
    - `toolroom remove [path|name]`
    - `toolroom run [path|name] -- <cmd...>` (execute under toolenv PATH/env)
- `packages/toolroom-env/pyproject.toml`:
  - Register `[project.scripts] toolroom = "livery.toolroom.env._cli:main"`.
- `packages/toolroom-env/docs/`:
  - Add CLI and `toolroom.toml` reference page, registered in `nav.toml`.

**Acceptance:**
- `fm check` and `fm docs.build` exit 0.
- Building the `livery-toolroom-env` wheel and installing it into a fresh venv
  with no `livery-footman` or `livery-workshop` runs `toolroom --help` cleanly
  (pinned by test / `fm workflow.release --local`).
- End-to-end test in a scratch directory with `toolroom.toml`: `toolroom lock`,
  `toolroom create` (writes `.toolenv/`), `toolroom run -- <tool> --version`,
  `toolroom remove` (views remain in `Home.tools`), second lock pinning a
  different version in `--name alt`, and `toolroom list` showing the named env.
- Parity test: `fm sync` and `toolroom create` on this repository's
  `toolroom.lock` produce identical `.toolenv/` receipts and bin links.

### Phase 5: Written `spec/` and golden vectors for Rust portability

Freeze every client-side format and algorithm as a language-neutral standard
beside `livery-toolroom-env`, following `packages/strongroom/spec/`.

**Deliverables:**
- `packages/toolroom-env/spec/`:
  - `README.md`: scope, versioning, and how to run conformance.
  - `table.md`: `[toolroom]` TOML config, keys, `records`, `overrides`, and
    refusals.
  - `record.md`: `.jsonl` record lines, layer inheritance, deployment
    resolution, and refusals.
  - `index.md`: `pointer.json`, per-tool strongroom trees, HTTP layout, and
    local-record layering rules.
  - `lock.md`: TOML `toolroom.lock` (`schema = 1`), embedded delegated graphs,
    canonical serialization, and resolution rules.
  - `toolenv.md`: `.toolenv/` layout (`bin/`, `.links.json`, Windows
    trampolines, `receipts/`, `host-allowed` stat stamps, POSIX/Windows shell
    emission).
- `packages/toolroom-env/spec/vectors/`:
  - Golden vectors for canonical records, `version_key` ordering, host/scope
    resolution and refusals, TOML lock resolution and canonical bytes, and
    POSIX/Windows env emission.
- `packages/toolroom-env/spec/conformance/`:
  - Conformance scenarios for `create`, `refresh`, `check`, `remove`,
    `host-allowed`, and offline rebuild, driven by `packages/toolroom-env/tests/`.

**Acceptance:**
- `fm check` exits 0 with every vector and conformance scenario executed by
  pytest.
- `fm lint.doclinks` and `fm docs.build` exit 0.
- Deliberately perturbing `version_key` fails a golden vector (verified once
  during development and reverted).

## Temporary, replaced by

| Scaffold | Replaced by | Trigger |
| --- | --- | --- |
| `toolroom-store` and `toolroom-bench` names | `toolroom-env` and `toolroom-registry` | Phase 1 |
| `[workspace] hosts` | `[toolroom] hosts` | Phase 2 |
| `.workshop/graphs/` | Embedded graphs in TOML `toolroom.lock` | Phase 2 |
| Hardcoded root `records/` auto-discovery | Explicit `[toolroom] records` + `[toolroom] overrides` | Phase 2 |
| `.workshop/bin` and `.workshop/receipts/` in `workshop/_tools.py` | `Toolenv` at `.toolenv/` in `livery-toolroom-env` | Phase 3 |
| Unsigned `pointer.json` | Signed `pointer.json` in `notes/20261206-toolroom-registry-plan.md` | Registry Plan Phase 1 |

## Decision record

- 2026-10-06, Willem: standalone `toolroom` CLI (no footman), virtualenv/uv
  ergonomics (multiple toolenvs at paths or by name over one shared cache),
  central index hosting records only, no scripts/plugins, Rust-portable design.
- 2026-12-06, Willem: split client/toolenv (this plan) from central registry
  (`notes/20261206-toolroom-registry-plan.md`) so the client stays lightweight
  and a supply-chain gateway can sit between client and upstream later.
- 2026-12-06, Willem: move `toolroom.lock` to TOML (consistent with footman and
  workshop) and embed delegated tool graphs directly in `toolroom.lock`.
- 2026-12-06, empirical verification (`uv 0.13.0`): `uv pip compile --format
  pylock.toml --universal --quiet --no-header --no-annotate` is byte-deterministic
  and embeds direct wheel/sdist SHA-256 hashes; `uv pip install --require-hashes`
  verifies them strictly when the materialised file uses a PEP 751 filename
  (`pylock.<sha256>.toml`). Adopted PEP 751 `pylock` as the `pypi` embedded
  graph format.
- 2026-12-06, Willem: move local private records out of workshop into
  `livery-toolroom-env` under configurable `[toolroom] records`, refuse name
  collisions by default with explicit `[toolroom] overrides`, and guard the
  configured path automatically in `CODEOWNERS`.
- 2026-12-06, Willem: rename `toolroom-store` -> `toolroom-env`
  (`livery.toolroom.env`) and `toolroom-bench` -> `toolroom-registry`
  (`livery.toolroom.registry`); reuse `.toolenv/` as the single tool
  provisioning layout inside workshop checkouts (beside `.venv/`).
- 2026-12-06, Willem: no backwards-compatibility code or retired-spelling
  refusals pre-beta; migrate `livery` in place and keep `schema = 1` on
  `toolroom.lock`.
- 2026-12-06, Willem: move `_stub.py` into `livery-toolroom` and wire `restub`
  through `livery-extensions-python` so `livery-toolroom-env` stays 100%
  language-neutral and `livery-workshop` core knows nothing about Python stubs.
- 2026-12-07, phase-audit (Phases 1–5 at `8da7fe7211`):
  - **Verified:**
    - `fm check` exited 0 (`4m38s`; `livery-toolroom-env`: 237 tests / 100.0%
      local coverage; `livery-workshop`: 2,258 tests / 100.0% local coverage;
      `lint.doclinks`, `lint.docrefs`, `drift.check`, `layering.*` all green).
    - `fm layering.graph` exited 0 (`1.2s`).
    - `fm sync` exited 0 twice (`2.8s`, `5.6s`, idempotent: `tools: up to date`).
    - `fm docs.build` exited 0 (`3m12s`, 922 pages, `No issues found`).
    - `fm env.emit posix` and `fm env.emit pwsh` exited 0.
    - `git grep` for retired `toolroom-store` / `toolroom-bench` spellings
      under `packages/`, `workshop.toml`, `pyproject.toml` returned only
      `CHANGELOG.md` and historical `notes/` (zero live code/config hits).
    - `toolroom.lock` parses cleanly with stdlib `tomllib` (`schema = 1`, 20
      tools, 7 inline graphs: 1 `npm-lock`, 6 `pylock`), `.workshop/graphs/` is
      absent, and `.toolenv/` holds `toolenv.json` + 18 receipts.
    - All 9 ground-truth contracts hold: zero `footman`/`workshop` imports in
      `packages/toolroom-env/src/`, zero `strongroom` imports in
      `packages/workshop/src/`, standalone wheel install test
      (`test_wheel_install_runs_toolroom_without_footman_or_workshop`),
      parity test (`test_workshop_sync_and_toolroom_create_produce_identical_toolenv`),
      governance test (`test_workshop_governance.py` guarding `/tools/recs/`),
      all 6 vector files (`spec/vectors/*.json`) and conformance suite
      (`spec/conformance/lifecycle.json`) executed fresh by pytest.
  - **Drift found (reported, not silently fixed):**
    - Phase 3 acceptance wording names `fm env.emit windows`; the actual CLI
      target is `fm env.emit pwsh` (`fm env.emit windows` exits 64), whereas
      standalone `toolroom env --shell` accepts `posix|windows`.
    - `## Open` item 1 (`pylock.toml` vs `requirements.txt`) is still listed
      under Open even though it was empirically resolved and adopted on
      2026-12-06 (see Decision record above).
    - `packages/toolroom-env/docs/cli.md` omits `[toolroom] index-key` from the
      config keys table and omits `toolroom audit` from the Commands section
      (added in Registry Plan Phases 1–2).
    - Local checkout still retains an untracked pre-Phase-3
      `.workshop/receipts/` directory (ignored by git, no code reads it).
- 2026-12-07, audit follow-up: fixed Phase 3 acceptance wording (`fm env.emit
  pwsh`), closed resolved Open item 1 (`pylock.toml`), updated `toolroom-env`
  CLI docs (`index-key`, `toolroom audit`), and recorded Willem's ruling that
  the Rust port waits for Rust support in livery after extension/workflow/queue
  design settles.

## Open

1. **Delegated trees in strongroom** (agent, after Phase 4): measure whether
   deduplicating delegated venv/npm trees in strongroom is worth the
   relocatability work across this repository's delegated tools. Out of scope
   here.
2. **Rust port of `livery-toolroom-env` and `toolroom`** (Willem, parked):
   deferred until livery implements Rust support (after the extension model,
   workflow, and merge queue settle), at which point this will likely serve as
   the test project targeting the frozen `spec/` and golden vectors from Phase
   5.
