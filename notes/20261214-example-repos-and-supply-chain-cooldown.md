# Live Example Repositories & Unified Supply-Chain Cooldown

Status: In progress — Track A Phases 1–3 complete (2026-12-15); ready for Phase 4 (GitHub `livery-examples`) and Phase 5 (work Gitea `livery-examples`).

## Goal

Stand up the **smallest set of small, readable, forge-agnostic example repositories** exercising all **30 workshop extensions**, all **8 package presets**, `<org>/workshop-config`, local `fm lodge.create <url>` cloning & releasing, unified 30-day supply-chain cooldown (exempting `livery-*`), automated `livery` update/release canaries with bounded artifact retention, and live status + regression history on `livery.sh`.

Every example repository must pass end-to-end on a **local lodge first** before being created on the public GitHub organisation and work Gitea organisation (recreating any remote repo from scratch until it passes green from birth through release into steady waiting state with zero errors).

## Split: Ready Now (Track A) vs. Waits for Scalability (Track B)

The four example repositories are intentionally small (1–4 packages each) and have **zero hard blockers** on the 50–500 package scalability work in `notes/20261214-monorepo-scalability.md`.

- **Track A (Ready immediately — execute now):**
  - **Phase 1:** `_forge_config.py` SSH `gitea@` fix, unified `[dependencies]` supply-chain cooldown (`exclude-newer` + `exclude-newer-allow` across `toolroom`, `uv`, `astro`), and cheap workspace/e2e invariants (banning hardcoded `.__version__ == "0.` in tests).
  - **Phase 2:** Scheduled canary auto-update, auto-release, and bounded release retention support via `[[ci.tasks]]` + PyPI release.
  - **Phase 3:** `<org>/workshop-config` + all 4 example repos built and verified green end-to-end on **local lodges** (including `fm lodge.create <url>` -> fresh release).
  - **Phase 4:** Public GitHub org (`livery-examples`) — all 4 repos + `workshop-config` proven green from zero into steady waiting state.
  - **Phase 5:** Work Gitea org (`livery-examples` on `gitea.humain-studios.com`) — identical repo sources, org `workshop-config` supplying work runners, `ssh` deploy, and `store = "forge"`.
  - **Phase 6:** Append-only status/history row series + live status & regression-history panel on `packages/website/` (`livery.sh`).
- **Track B (Unblocked — `notes/20261214-monorepo-scalability.md` Phases S1–S6 complete):**
  - **Phase B1 — Large-scale stress/benchmark example (optional 5th repo or synthetic harness):** 100–200 package monorepo proving closure-scoped `proved` + glob/plugin root configs (S1), pruned/lazy state-store refs (S2), cached sub-second `fm sync` + non-conflict `uv.lock` rebase healing (S3), incremental `docs` + narrowed `ty`/`pyrefly` (S4), CI matrix bounds + concurrent release waves (S5), and end-to-end speed/storage benchmarks (S6). Multi-root layout and sparse checkouts are tracked in `notes/20261215-package-layout-and-sparse-checkouts-plan.md`.
  - **Automatic upgrade flow:** Once the next workshop release publishes Phases S1–S6, the 4 Track A example repos will automatically pick up those improvements via their scheduled `workflow.update` canary PRs without needing manual migration.

## Example Repository Matrix (4 repos = 30/30 extensions + 8/8 presets)

All 4 repos keep **identical `workshop.toml` across GitHub, work Gitea, and local lodges** by inheriting forge-specific infrastructure from `<org>/workshop-config` (`[enforced.forge]`, `[defaults.ci]` runners/speed-marks/auto-balance, `[defaults.dependencies]` 30d cooldown, `[[defaults.registries.python]]`, `[[defaults.destinations.site]]`, and scheduled `[[defaults.ci.tasks]]`).

| Repo | Packages & presets | Extensions exercised | Core features exercised |
|---|---|---|---|
| `example-python` | `core` (`python-library`), `cli` (`python-library` + CLI entry point, `[[depends]]` on `core`) | `python`, `pytest`, `ruff`, `basedpyright` (+ `typecomplete`), `mypy`, `pyrefly`, `ty`, `rumdl`, `typos`, `coverage`, `docs`, `mkdocstrings`, `changelog`, `workflow`, `issues`, `queue` (`batched`), `agents`, `launchers`, `pages` + `ssh` | `examples.pytest`, `[owners]` -> `CODEOWNERS`, `[ci] shards` + `auto-balance` + `speed-marks`, layering rules, `store = "releases"` (GitHub) / `"forge"` (Gitea) |
| `example-native` | `mathlib` (`cpp-package`), `cmakelib` (`python-cmake-library` / `cmake-package`), `pymath-nb` (`nanobind-module` over `mathlib`), `pymath-skbuild` (`scikit-build-module`, `wheel-builder = "host"` + pure-Python fallback) | `cpp`, `cmake`, `conan`, `clang-format`, `clang-tidy`, `nanobind`, `scikit-build-core`, `lfs` (1KB asset), `queue` (`speculative` / `serial`), `python`, `pytest`, `coverage`, `docs`, `changelog`, `workflow` | 3-OS matrix (`ubuntu`, `macos`, `windows`), `[tests.routes]` per-OS routing, native CMake coverage union, multi-platform wheels + Conan archive on `store = "releases"` |
| `example-web` | `site` (`astro-site`) | `astro`, `cloudflare` + `ssh`, `rumdl`, `typos`, `workflow`, `queue` | `sync.astro`, `typecheck.astro`, `build.astro`, `lint.astro-links`, `fm run` preview, Cloudflare R2 (GitHub) / SSH atomic swap (Gitea) |
| `example-extension` | `spdx-headers` (`workshop-extension`), `acme-cli` (`workshop-extension-app`) | self-hosted custom extension + branded CLI, `python`, `pytest`, `ruff`, `basedpyright`, `docs`, `mkdocstrings`, `changelog`, `workflow`, `pages` + `ssh` | Custom `[headers] spdx = "MIT"` schema, custom `--fix` check step with `proved`, custom `fm headers.*` verbs, shipped content + provenance |

## Ground-truth contracts (do not violate)

1. **Zero red birth CI:** Every example repository must go green on its initial birth push, setup PR #1, first release, and steady-state waiting without manual intervention or workarounds.
2. **Forge-agnostic repositories:** Repo `workshop.toml` files carry zero hardcoded work URLs, internal runner labels, or forge-specific secrets; all forge/org specifics come from `<org>/workshop-config` resolved relative to `origin` / CI env.
3. **Local lodge first:** Every example repo must pass full birth -> PR -> release AND `fm lodge.create <url>` -> fresh release on a local lodge before touching GitHub or work Gitea.
4. **No git history resets on public repos:** Keep git history intact; bound storage via release/package retention (keep latest N releases) rather than force-pushing `main`.
5. **State store stays 100% deletable:** Wiping `refs/workshop/*` on any example repo must never fail CI.
6. **Supply-chain cooldown consistency:** One `[dependencies] exclude-newer` setting governs `toolroom`, `uv`, and `astro`/`npm`, with `exclude-newer-allow` exempting named packages/prefixes (such as `livery-*`).

## Phases (Track A)

### Phase 1 — Foundation in `livery` (`_forge_config` SSH fix, unified cooldown, cheap invariants) — COMPLETE

**Evidence (2026-12-15):** Landed in PR `#2194` and published to PyPI in release waves `#2207` and `#2222`.

**Deliverables:**
- `packages/workshop/src/livery/workshop/_forge_config.py`: widen `_SSH_REMOTE_RE` from `git@` to `[^/@]+@` so `gitea@host:owner/repo.git` and `ssh://gitea@host/owner/repo.git` resolve `<org>/workshop-config` cleanly; add tests in `packages/workshop/tests/test_workshop_forge_config.py`.
- Unified workspace supply-chain cooldown:
  - Add `[dependencies]` root contract table (`exclude-newer`, `exclude-newer-allow`) in `packages/workshop/src/livery/workshop/contract.toml` and `packages/workshop/src/livery/workshop/_dependencies.py` (with validation reusing `livery.toolroom.env.resolve_exclude_newer`).
  - Cascade `[dependencies] exclude-newer` into `[toolroom] exclude-newer` when `[toolroom] exclude-newer` is unset (`packages/workshop/src/livery/workshop/_tools.py`).
  - Render `[tool.uv] exclude-newer` and `exclude-newer-package = { "<pkg>" = false, ... }` into root `pyproject.toml` via `packages/workshop/src/livery/workshop/_templates.py` and `pyproject.toml.jinja`, expanding glob patterns in `exclude-newer-allow` (e.g. `livery-*`) against the workspace's declared/extension/locked Python distributions.
  - Cascade `[dependencies] exclude-newer` into `packages/extensions/astro/src/livery/extensions/astro/_node.py` (helper converting duration/timestamp to npm `--min-release-age` / `.npmrc` cutoff for dependency updates).
- Cheap workspace invariant test in `packages/extensions/python/tests/test_python_workspace_invariants.py` asserting no test file hardcodes `.__version__ == "0.` (must read `importlib.metadata.version(...)`).
- Add `notes/20261214-monorepo-scalability.md` and `notes/20261214-example-repos-and-supply-chain-cooldown.md`.

**Acceptance:**
- `fm check --fix` green across all workspace units.
- Unit tests prove: `gitea@` SSH remote resolution, `[dependencies] exclude-newer` inheritance into `toolroom`, `pyproject.toml` `[tool.uv]` `exclude-newer` + `exclude-newer-package` expansion for `livery-*` (verified with real `uv lock --dry-run`), `astro` cooldown conversion, and refusal of hardcoded `__version__ == "0.x.y"` in tests.

### Phase 2 — Scheduled canary update, auto-release & release retention + PyPI release — COMPLETE

**Evidence (2026-12-15):** Landed `livery.forge` `Releases.list()` / `Releases.delete(tag)`, `workflow.release --no-wait`, `workflow.release.prune`, `workflow.canary`, and enforced-CI runner/test-route/wheel-platform filtering; published to PyPI in release waves `#2207` and `#2222` (`livery-workshop 0.17.0`, `livery-forge 0.14.0`, `livery-extensions-workflow 0.4.0`, `livery-extensions-python 0.4.0`, `livery-lodge 0.1.0`, etc.).

**Deliverables:**
- Reusable canary maintenance verb (callable from `[[ci.tasks]]` on `scheduled` / `workflow_dispatch`) that:
  1. Updates dependencies (`fm workflow.update --armed`, picking up fresh `livery-*` releases immediately thanks to `exclude-newer-allow = ["livery-*"]`).
  2. When unreleased commits exist on `main` (and no wave is already flying), opens an armed release (`fm workflow.release --all-unreleased --armed`).
  3. Prunes releases & forge packages older than the configured retention count (`keep-releases = N`, default e.g. 5) without rewriting git history.
- Release updated `livery-*` packages to PyPI so all example repos consume published versions.

**Acceptance:**
- Unit tests covering update-only, update+release, and bounded release retention against `FakeForge`.
- `fm check --fix` green and PyPI release wave completes green.

### Phase 3 — Local Lodge Verification (all 4 example repos + `workshop-config`) — COMPLETE

**Evidence (2026-12-15):** All 4 example repos + reference `<org>/workshop-config` templates staged under `/Users/willem/Documents/Repositories/livery-examples/`, refreshed onto `livery-workshop 0.17.0`, and proven end-to-end on local Gitea lodges with zero workarounds:
- `example-python` (`fcf8665`): `lodge.create` (`16s`) → feature PR (`feat(core): add multiply helper`) + batched merge queue (`1m10s`) → `workflow.release --all-unreleased --armed` (`2m21s`, `example-core v0.0.0` + `example-cli v0.0.0`, `release run 22` green) → `workflow.canary --dry-run --release --keep-releases=5` (`0.3s`).
- `example-web` (`ee52dde`): `lodge.create` (`15s`) → feature PR (`feat(site): add status banner`, `typecheck.astro` + `build.astro` + `lint.astro-links`) + serial merge queue (`54s`) → `workflow.canary --dry-run` (`0.1s`). Updated to Linux-only runners and `https://example-web.livery.sh` (`cloudflare-pages`).
- `example-extension` (`2fa691d`): `lodge.create` (`23s`) → feature PR exercising custom `lint.spdx-headers` (`52s`) → `workflow.release --all-unreleased --armed` (`1m28s`, `acme-spdx-headers v0.0.0`) → `fm lodge.create <http-url>` into `clone-ext` (`16s`) → feature PR (`52s`) → fresh `acme-spdx-headers v0.1.0` release (`1m54s`).
- `example-native` (`d2f64e3`): `lodge.create` (`20s`, with Git LFS) → feature PR (`feat(mathlib): add mathlib::add helper`) + speculative merge queue (`1m24s`) → `workflow.release packages/mathlib packages/cmakelib packages/pymath-skbuild --armed` (`3m17s`, `release run 22` green: Conan archive + pure-Python fallback wheel + macOS arm64 native wheel with Linux-routed test skipped in isolated wheel check) → `workflow.canary --dry-run` (`0.4s`) → `fm lodge.create <http-url>` into `clone-native` (`19s`, mirroring Git LFS objects + tags + skipping `refs/pull/*`) → feature PR (`1m28s`) → fresh `example-mathlib v0.1.0` release (`2m54s`, `release run 22` green).
- 14 real bugs caught and fixed during Phase 3 across PRs `#2206`, `#2209`, `#2212`, `#2214`, `#2216`, `#2218`, and `#2224` (and published in PyPI waves `#2207` and `#2222`).

**Deliverables:**
- Author `<org>/workshop-config` + all 4 example repos (`example-python`, `example-native`, `example-web`, `example-extension`) in local lodges.
- Prove for every repo: green birth push -> setup PR #1 merge -> feature PR merge -> `fm workflow.release` green -> `fm lodge.create <url>` clone into a second fresh lodge -> new release green.

**Acceptance:**
- All 4 repos + `workshop-config` pass every check and release cleanly in local lodges, and each clones & releases cleanly via `fm lodge.create <url>`.

### Phase 4 — Public GitHub Org (`livery-examples`)

**Deliverables:**
- Create `livery-examples/workshop-config` + the 4 example repos on GitHub.
- Verify every repo runs green from birth -> setup PR #1 -> initial release -> steady waiting state (deleting and recreating any repo cleanly until it passes end-to-end with zero errors).

**Acceptance:**
- All 4 GitHub repos show green `ci.yml`, green `release.yml`, populated GitHub Releases / Pages / staging site, and clean steady-state waiting.

### Phase 5 — Work Gitea Org (`livery-examples` on `gitea.humain-studios.com`)

**Deliverables:**
- Create `livery-examples/workshop-config` (work runners, `ssh` destinations, `store = "forge"`) + the 4 identical example repos on `gitea.humain-studios.com`.
- Verify every repo runs green from birth -> setup PR #1 -> initial release -> steady waiting state.

**Acceptance:**
- All 4 work Gitea repos show green `ci.yml` + `release.yml` with packages in Gitea Packages / Releases and docs deployed via `ssh`, using zero repo-level `workshop.toml` edits compared to GitHub.

### Phase 6 — Status History Series & `livery.sh` Dashboard

**Deliverables:**
- Append-only history row series (`ts`, `forge`, `repo`, `workshop`, `ci`, `release`, `duration_s`, `failed_job`, `url` — with internal work hostnames redacted on public `livery.sh`).
- Live status + 30/90-day regression history section on `packages/website/` showing current status, covered extensions, `livery-workshop` version, uptime history, and copy-pasteable `fm lodge.create <url>` commands.

**Acceptance:**
- `fm check` (including `build.astro` + `lint.astro-links`) green and status page renders live/fixture history cleanly.

## Temporary, replaced by

| Temporary | Replaced by |
|---|---|
| `humain/livery-test` scratch repo on work Gitea | Deleted 2026-12-14; replaced by Phase 3–5 `livery-examples` repos |

## Decision record

- 2026-12-14, Willem: Use 4 small forge-agnostic example repos (`example-python`, `example-native`, `example-web`, `example-extension` with a `spdx-headers` self-hosted extension) backed by `<org>/workshop-config` resolved relative to `origin`/CI env so `workshop.toml` stays identical across GitHub, work Gitea, and local lodges.
- 2026-12-14, Willem: Add unified workspace-level supply-chain cooldown (`30d` default for examples, exempting `livery-*`) driving `toolroom`, `uv`, and `astro`/`npm`.
- 2026-12-14, Willem: Keep git history intact (no resets), bound release artifact retention, track historical pass/fail results for visibility into break frequency, and prove every example repo on local lodges before publishing to GitHub (recreating GitHub repos cleanly until zero-error green steady state).
- 2026-12-14, Willem: Split out scalability work into `notes/20261214-monorepo-scalability.md` and proceed immediately with Track A.
- 2026-12-15, Willem: Confirmed `livery-examples` as the organisation name on both public GitHub (`github.com/livery-examples`) and work Gitea (`gitea.humain-studios.com/livery-examples`).
- 2026-12-15, Willem: Full Cloudflare provider dogfooding with zero `.dev` URLs — `https://example-web.livery.sh` on `cloudflare-pages`, `https://livery.sh` and `https://examples.livery.sh` on `cloudflare-workers` (migrating `packages/website/` off `wrangler.jsonc`), and `https://tools.livery.sh` on `cloudflare-r2`. `example-web` stays Linux-only (`runners = ["linux"]`).

## Open

None for Track A Phases 4–5. `examples.livery.sh` site design (replacing the Phase 6 `packages/website/` panel) is tracked in a dedicated design session.
