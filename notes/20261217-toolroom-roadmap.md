# Toolroom roadmap

Status: active roadmap created 2026-12-17 against `main` (`59eb717b63`).
Consolidates toolroom's medium- and long-term direction across
`livery-toolroom`, `livery-toolroom-env`, `livery-toolroom-registry`,
and `livery-strongroom`. Detailed execution plans live beside this
roadmap:

- Client, `.toolenv/`, and `spec/` (complete):
  `notes/20261206-toolenv-client-plan.md`
- Central registry, signing, and `mise`/`aqua` converter (code merged;
  live refresh run ID open): `notes/20261206-toolroom-registry-plan.md`
- Live `https://tools.livery.sh` R2 deployment and root key ceremony
  (complete): `notes/20261207-cloudflare-and-tools-index-plan.md`
- Supply-chain and cryptography hardening, Plan 1B (complete; Phases
  T1 to T4 landed and `packages/toolroom-registry/keys.json` signed at
  `version = 1` in `8a56d8760`):
  `notes/20261217-toolroom-supply-chain-and-crypto-plan.md`
- Package architecture split and spec freeze, Stage 2 (complete; shipped
  in `livery-tools 0.1.0`, `livery-toolroom 0.17.0`,
  `livery-toolroom-registry 0.8.0`, and `livery-workshop 0.23.0`):
  `notes/archive/20261227-toolroom-stage2-architecture-and-spec-plan.md`
- Clean-slate architecture and golden-vector spec freeze ahead of Stage 5
  native Rust `toolroom` (complete; Phases 1 to 7 landed on `main`):
  `notes/20261229-toolroom-architecture-and-spec-freeze-plan.md`

## Where toolroom stands (2026-12-17)

- **Packages:** `livery-toolroom` (`0.15.0`, typed Python handles under
  `livery.toolroom.tools`), `livery-toolroom-env` (`0.5.1`, standalone
  `toolroom` CLI, store over `livery-strongroom` `0.6.0`, and frozen
  `spec/` with golden vectors), and `livery-toolroom-registry`
  (`0.6.0`, maintainer bench under `fm toolroom.*`).
- **Registry:** 61 records in `packages/toolroom-registry/records/`
  (33 `download`, 12 `pypi`, 10 `system-check`, 4 `npm`, 1 `dotnet`,
  1 `python`). Ten of 61 declare a `verify` rule (`attestation`: 4,
  `checksum`: 4, `pin-on-first-sight`: 2). `https://tools.livery.sh`
  publishes signed indexes from Cloudflare R2 with a two-level offline
  Ed25519 root key hierarchy.
- **What is working well:** zero-script declarative records, immutable
  signed index pointers, content-addressed CoW storage (`strongroom`),
  self-contained TOML `toolroom.lock` with inline `pylock` and
  `npm-lock` graphs, native Windows PE `.exe` trampolines, offline
  mirrors, `[toolroom] exclude-newer` cooldowns, and typed Python
  handles rendered from observed `--help` surfaces.
- **Main gaps versus `mise` and similar tools:** Python 3.11+ bootstrap
  requirement (Rust port parked), floor-only `>=` version specs (no
  upper bounds or LTS tracks), 61-tool catalogue with no installable
  Python/Go/Java/Deno/Zig/Rust runtimes yet, manual shell activation
  (no opt-in `cd` hook, IDE shims, `gc`, or global toolenv), and
  incomplete supply-chain hardening and per-record `verify` coverage.

## Ground-truth contracts (do not violate)

1. **Records are pure data.** No install-time scripts, hooks, or plugin
   backends (`asdf`, `vfox`, `postinstall`).
2. **The public index hosts records, never binaries.** Content stays at
   upstream origins or configured `strongroom` mirror tiers (`sources`).
3. **Published `(tool, version, host)` digests are immutable.**
   Compromised releases are marked `yanked` with a reason, never
   overwritten.
4. **Verification happens at ingestion; clients stay thin and offline
   verifiable.** Consumer installs check only
   `(index URL, pinned root key) -> signed pointer -> strongroom tree
   -> artifact SHA-256`. Enterprise policy gateways speak the exact
   same index protocol with zero client changes.
5. **Spec-first for Rust portability.** Every file format, constraint
   solver rule, and stub output format is specified in `spec/` with
   golden vectors before the Rust port implements it.
6. **Clean package boundaries.** `livery-tools` stays zero-dependency
   (Python stdlib only). `livery-toolroom` imports none of `footman`,
   `workshop`, or `livery-tools`.
7. **Stubs stay opt-in and scoped to tool surfaces.** Non-Python
   repositories (C++, Rust, Astro) never get `.pyi` files generated
   unless enabled. Stub generation covers only the CLI surfaces of
   locked tools (Python `.pyi`, and optionally TypeScript `.d.ts` or
   shell completions later), never project-source codegen such as
   `protoc`.
8. **Project env directory is ephemeral.** `.toolroom/` holds only
   reproducible links, trampolines, receipts, and metadata. It is
   always gitignored and never stores committed config or `.env`
   secrets.
9. **Intentional non-goals (the 5% left to other tools):** compiling
   custom source builds of legacy runtimes (`mise`/`asdf`), hermetic
   OS/C-library distribution (`Nix`/`Devbox`/`Pixi`), and a built-in
   task runner (`footman`).

## Stages

Each stage maps to one or more small, gate-green execution plans in
`notes/`.

### Stage 1: Supply-chain and cryptography hardening (complete)

Tracked and executed in
`notes/20261217-toolroom-supply-chain-and-crypto-plan.md` (Plan 1B).

**Deliverables:**
- Phase T1 (done at `74f4b0b3f4`): lock-digest enforcement before
  supply, deployment-keyed views, `[toolroom] index-key` parity across
  `toolroom` and `fm`, strict layout and `allowed-origins` containment,
  atomic delegated graph markers, and `exclude-newer` propagation.
- Phase T2 (done): delegated Ed25519 signing/verification in
  `toolroom-env` to PyCA `pynacl` (zero hand-rolled crypto, small-order
  keys rejected).
- Phase T3 (done): signed monotonic `version` and `expires` on
  `pointer.json` and `keys.json`, persisted high-water rollback
  protection, offline verified pointer cache, key-expiry gate check,
  verified `index.delegate --append`, and one-time offline root re-sign
  of `packages/toolroom-registry/keys.json` (`"version": 1` in
  `8a56d8760`).
- Phase T4 (done): removed unsigned offline attestation bypass, ran
  `_ingest.verify` on every fresh download version, executed observed
  binaries in a tokenless allowlisted environment with release-age
  cooldown, gated artifact immutability against a committed append-only
  ledger, and added `fm toolroom.yank`.

**Acceptance:**
- Plan 1B Phases T1 to T4 acceptance items checked off and audited
  (`Status: done`).
- `packages/toolroom-registry/keys.json` committed at `"version": 1`
  (`8a56d8760`) and passing `fm check`.

### Stage 2: Package architecture split (`livery-tools`, `livery-toolroom`, `livery-toolroom-registry`) (complete)

Runs right after Stage 1 (Plan 1B), so subsequent registry docs,
website copy, and external adoption land on the final names and layout.
Aligns distribution names, import paths, and docs with the three-product
lineup (`toolroom`, `footman`, `workshop`) and eliminates version skew
between installed binaries and Python type stubs for standalone users.

**Target layout:**
- **`livery-tools`** (`packages/tools`, import `livery.tools`): tiny,
  zero-dependency Python runtime for the generic `Tool` handle,
  `Result`, `Argv`, `ToolError`, `off`, `testing.answers()`, and the
  optional footman host lane. Keeps a normal `livery/tools/__init__.py`
  and `__init__.pyi` so callers write `from livery.tools import ruff,
  git, Tool`.
- **`livery-toolroom`** (`packages/toolroom`, import `livery.toolroom`,
  CLI `toolroom`, PyPI version continuing from `>=0.16.0`): absorbs
  `livery-toolroom-env`, removes the 3-line `version_tuple` dependency
  on `livery-tools`, owns `toolroom.toml`, `toolroom.lock`, `.toolroom/`
  (replacing `.toolenv/` to match the tool name, paralleling `.venv/`
  and `.workshop/`), the store over `strongroom`, and opt-in stub
  instantiation (`toolroom stubs` / `[toolroom.stubs]`) that renders
  `.pyi` files from catalogue surface JSON blobs (pure text generation,
  zero runtime import of `livery-tools`, specified with golden vectors
  so the Rust port emits byte-identical stubs).
- **`livery-toolroom-registry`** (`packages/toolroom-registry`, import
  `livery.toolroom_registry`): moves off `livery.toolroom.registry` so
  `livery/toolroom/__init__.py` is a normal package (only `livery/`
  stays PEP 420). Owns record authoring, `--help` surface extraction,
  `fm toolroom.*` verbs, and `tools.livery.sh` publishing.

**Stub typing mechanism (no PEP 420 merge inside `livery/tools/`):**
`livery/tools/__init__.pyi` re-exports generated handles from a sibling
stub namespace (`from livery.tools_stubs.handles import *`), and
`toolroom` writes `stubs/*.pyi` + `handles.pyi` into that sibling path
under the configured typings directory (default `typings/`, the built-in
default for Pyright, Basedpyright, and Pylance; configurable via
`[toolroom.stubs] python = "..."`). This avoids merging two directories
into `livery/tools/` and reuses the layout already proven across
`mypy`, `basedpyright`, `pyrefly`, and `ty`. `livery-extensions-python`
delegates `fm sync` and `fm toolroom.restub` to `toolroom` instead of
carrying its own stub writer.

**Release coordination:**
1. Publish `livery-tools` (`0.1.0` or `0.16.0`).
2. Publish `livery-toolroom` (`>=0.16.0`, since `0.15.0` already exists
   on PyPI) with breaking changelog entry replacing the handles package
   and retiring `livery-toolroom-env`.
3. Publish updated `livery-toolroom-registry`, `livery-workshop`, and
   extensions in the same wave; update `livery.sh` and `tools.livery.sh`.

**Acceptance:**
- `fm check`, `fm layering.graph`, and `fm docs.build` exit 0.
- Isolated wheel install of `livery-tools` succeeds with zero third-party
  dependencies and passes `from livery.tools import Tool, Result`.
- Isolated wheel install of `livery-toolroom` runs `toolroom --help`,
  `toolroom create` (writing `.toolroom/`), and `toolroom stubs`
  (writing `typings/` by default) with none of `livery-tools`,
  `livery-footman`, or `livery-workshop` installed.
- `mypy`, `basedpyright`, `pyrefly`, and `ty` all resolve typed handles
  from `from livery.tools import ruff` and `from livery.tools import Tool`.

### Stage 3: Registry quality, core runtimes, and broad coverage (in progress)

Closes the coverage and verification gap so `https://tools.livery.sh`
is useful out of the box for real projects. Record `.jsonl` edits can
proceed in parallel with Stage 2 because the record format is unchanged.

**Deliverables:**
- **Registry quality pass:** populate `allowed-origins` and upstream
  `verify` rules (`attestation`, `cosign`, `minisign`, `checksum`)
  across the 20 existing unverified download records, add refresh
  drivers for the 13 driverless download records, and run one live
  host-matrix refresh recording its run ID (closing the last open item
  in `notes/20261206-toolroom-registry-plan.md`).
- **Delegated `bun` lock graphs:** embed hash-verified lock graphs in
  `toolroom.lock` for `bun`-backed tools (`claude`, `cspell`,
  `markdownlint`).
- **Prebuilt core language runtimes as `download` records:** ship
  installable prebuilt records for Python (`python-build-standalone`,
  replacing the refusing `python` kind), Go, Java (Adoptium/Temurin),
  Deno, Zig, and Rust toolchains beside existing `node`, `bun`,
  `dotnet`, and `uv` — extending `spec/record.md` declaratively with
  multi-archive `components` overlays (so `rust` assembles its sysroot
  and future `rust-std-wasm32-*` targets as pure data without
  `install.sh`), an `executables` layout field for internal sysroot
  helpers, and sealed `0o555` view directories enforcing strict runtime
  immutability of installed tool trees (`notes/20261013-adding-rust-support.md`).
- **Bulk conversion and fast ingestion:** roll out `fm toolroom.convert`
  waves across the ~880 eligible download-only `mise`/`aqua` tools.
  Separate fast scheduled ingestion for download-only records (no
  binary execution on refresh) from surface observation so new releases
  appear promptly while client `[toolroom] exclude-newer` controls
  cooldown.
- **Linux `musl` support:** add `linux-x64-musl` and `linux-arm-musl`
  host targets (or static binary selection) for Alpine and minimal CI
  containers.
- **Ad-hoc local record scaffolding:** add a command (such as
  `toolroom record init github:owner/repo`) that inspects an upstream
  release once and writes a pure-data `.jsonl` into `[toolroom]
  records`, giving ad-hoc tool reach without hand-authoring JSONL or
  allowing install scripts.
- **Verification policy visibility:** expose verification methods and
  filters (such as `min-verification`) in `toolroom audit` and on
  `tools.livery.sh`.

**Acceptance:**
- `fm check` exits 0.
- `fm toolroom.audit --supply-chain` reports zero unverified records
  without explicit `pin-on-first-sight` classification.
- End-to-end lock and create tests install prebuilt Python, Go, Node,
  and converted download tools across supported hosts, and `bun` tools
  carry embedded lock graphs in `toolroom.lock`.

### Stage 4: Version constraints and daily-driver CLI ergonomics

Closes the usability gap with `mise` for everyday individual and team
workflows.

**Deliverables:**
- **Version constraints over `version_key` (complete in Stage 2 Phase 5,
  shipped in `livery-toolroom 0.17.0`):** extend `Spec.parse` and
  `resolve_lock` beyond `>=floor` to comma-joined comparison operators
  (`>=`, `>`, `<=`, `<`, `==`, `!=`) plus prefix wildcards (`==22.*`,
  `!=22.1.*`), evaluated against `version_key` so one method works
  across every upstream versioning scheme (SemVer, 2-part, 4-part,
  OpenSSH `10.4p2`, date-based). Deliberately omit `^`, `~`, and `~=`
  because they encode SemVer assumptions and conflict across ecosystems.
  Specified in `spec/table.md` and `spec/lock.md` with golden vectors.
- **High-level verbs and housekeeping:** `toolroom add <spec>`,
  `toolroom upgrade [tool]`, `toolroom sync` (lock-if-stale plus
  materialise), `toolroom gc` (complete in
  `notes/20261229-toolroom-architecture-and-spec-freeze-plan.md`:
  reclaim unreferenced store views, delegated installs, and blobs via
  `<home>/roots/*.cbor` leases), and a user-level global toolenv
  (`toolroom global`).
- **Opt-in shell hook and IDE shims:** `toolroom activate
  bash|zsh|fish|pwsh` for automatic `.toolroom/` switching on `cd`, plus
  an opt-in shims directory for GUI IDEs (VS Code, IntelliJ, Zed) that
  do not source shell hooks.
- **Project environment variables (`[toolroom.env]` and `.env`):**
  static committed key-value declarations in `toolroom.toml` (literal
  strings plus safe `$root` and `$toolroom` placeholders, zero shell
  command interpolation) and optional runtime-only `.env` file loading
  in `toolroom env` / `toolroom run` (never persisted into `.toolroom/`
  receipts or `toolroom.lock`). Explicit precedence: tool record `env`
  -> `[toolroom.env]` -> `.env` files -> `workshop` overlays.
- **Ecosystem interop:** import/read common version files
  (`.python-version`, `.node-version`, `.nvmrc`, `global.json`,
  `.tool-versions`), an official `setup-toolroom` GitHub Action / GitLab
  CI component, and Renovate/Dependabot support for `toolroom.toml` and
  `toolroom.lock`.
- **Optional additional surface targets (post-Python):** TypeScript
  `.d.ts` handles and version-matched shell completions generated from
  the same catalogue surface blobs.

**Acceptance:**
- New `spec/` vectors for version constraints and shell hooks pass
  pytest.
- Functional tests run `toolroom activate` against real shells in CI.
- `toolroom gc` reclaims unreferenced cached versions while active
  toolenvs pass `toolroom check`.
- `fm check` exits 0.

### Stage 5: Native Rust `toolroom` binary

Parked until livery's Rust support lands (2026-12-07 ruling); serves as
the flagship Rust project in the monorepo targeting the frozen
`strongroom` and `toolroom` specs and following
`notes/20261229-rust-architecture-and-performance.md`.

**Deliverables:**
- Rust implementations of `strongroom` and `toolroom` (`ed25519-dalek`
  for pointer/keys verification, native APFS/FICLONE/ReFS cloning,
  opt-in `.pyi` stub rendering).
- Single static binary distributed via Homebrew, `winget`, `scoop`,
  shell/PowerShell installers, GitHub Releases, and a PyPI wheel
  wrapper under `livery-toolroom` so Python users keep `uv tool install
  livery-toolroom` while non-Python users need no Python runtime.

**Acceptance:**
- Rust binary passes 100% of `packages/strongroom/spec/` and
  `packages/toolroom/spec/` golden vectors and conformance suites.
- Parity test verifies byte-identical `toolroom.lock`, `.toolroom/`
  receipts, and rendered `.pyi` stubs against the Python reference.
- Warm `toolroom run` / `toolroom env` startup benchmark measures under
  20 ms.

### Stage 6: 1.0 stability and enterprise gateway

**Deliverables:**
- Freeze `schema = 1` across `table`, `record`, `index`, `lock`,
  `toolenv`, and `stubs`, with a written stability promise and bake
  cycle (matching `packages/footman/ROADMAP.md`).
- Document and conformance-test the enterprise supply-chain gateway
  pattern (curated mirror + CVE/quarantine policy publishing a signed
  `pointer.json` consumed via `[toolroom] index`, `index-key`, and
  `sources`).
- Cut `1.0.0` across `livery-tools`, `livery-toolroom`, and
  `livery-strongroom`.

**Acceptance:**
- Stability page published and bake cycle completed with zero schema
  breaks.
- Reference mirror/gateway conformance test passes end-to-end.

## Temporary, replaced by

| Scaffold | Replaced by | Target |
| --- | --- | --- |
| `livery-toolroom` (handles) + `livery-toolroom-env` (CLI/store) | `livery-tools` (handles) + `livery-toolroom` (CLI/store) | Stage 2 |
| `livery.toolroom.registry` PEP 420 subpackage | `livery.toolroom_registry` top-level subpackage | Stage 2 |
| `.toolenv/` project environment directory | `.toolroom/` project environment directory | Stage 2 |
| `version_tuple` imported from `livery.toolroom.tools` into `toolroom-env` | Self-contained version parser in `livery-toolroom` | Stage 2 |
| Python stub writer inside `livery-extensions-python` | Opt-in `toolroom stubs` in `livery-toolroom` (called by `livery-extensions-python`) | Stage 2 |
| Python `toolroom` CLI reference implementation | Native Rust `toolroom` binary conforming to `spec/` | Stage 5 |

## Decision record

- **2026-10-06, Willem:** standalone `toolroom` CLI with `virtualenv`/
  `uv` ergonomics over a shared cache, central metadata-only index,
  zero scripts/plugins, supply-chain awareness first, Rust-portable
  design.
- **2026-12-06, Willem:** split client from registry so verification
  runs at ingestion and an enterprise supply-chain gateway fits between
  clients and upstream with zero client changes; TOML `toolroom.lock`
  with embedded delegated graphs; `.toolenv/` as the single checkout
  layout; two-level Ed25519 key hierarchy; bulk-convert `mise`/`aqua`
  download-only records.
- **2026-12-07, Willem:** park the Rust port until livery implements
  Rust support.
- **2026-12-17, Willem:** use PyCA `pynacl` for Ed25519 in
  `toolroom-env`; scope Plan 1B to hardening machinery and follow with
  the Registry Quality pass; consolidate toolroom direction into a
  roadmap including the `livery-tools` / `livery-toolroom` /
  `livery-toolroom-registry` split.
- **2026-12-17, Willem:** schedule the package split right after Plan 1B
  (Stage 2); rename `.toolenv/` to `.toolroom/` to match the tool name
  (ephemeral and gitignored, like `.venv/`); keep generated Python stubs
  configurable and defaulting to `typings/`; include pure-data
  `[toolroom.env]` and runtime-only `.env` support in Stage 4.
- **2026-12-17, Willem:** use one version-constraint grammar across all
  tools in Stage 4: comma-joined comparators (`>=`, `>`, `<=`, `<`,
  `==`, `!=`) plus prefix wildcards (`==22.*`, `!=22.1.*`) evaluated on
  `version_key`, omitting `^`, `~`, and `~=` (a strict subset of PEP 440
  operators with no SemVer assumptions).

## Open

None.
