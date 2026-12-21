# Observatory Extension, Interactive Docs Flowchart & `observatory.livery.sh`

Status: active

## Ground-truth contracts (do not violate)

1. **Plain everyday CI language on user-facing surfaces**: neither the
   Observatory web app nor the documentation What-If diagram leaks
   internal compiler node names (`PipelineSpec`, `WorkflowSpec`,
   `JobSpec`, `StepOutputRef`, `if-unproved`). Both diagram views inside
   Observatory's **Pipeline Runs** lens (**Workflows & Shards** and
   **Lifecycle Flow**) and the standalone documentation flowchart
   (**How a Change Reaches `main`**) use direct human labels while
   preserving individual parallel runner shard boxes and their measured
   timings.
2. **Official workshop extension**: `livery-extensions-observatory`
   (`packages/extensions/observatory`, PEP 420 namespace
   `livery.extensions.observatory`; never create `livery/__init__.py` or
   `livery/extensions/__init__.py`) declares `[coverage] floor = 100`
   and `[ci] platform-neutral = true` with `100.0%` line and branch
   coverage and zero `# pragma: no cover` exclusions.
3. **Self-contained static site & zero-rate-limit telemetry index**:
   `observatory.build` emits self-contained static HTML/JSON with zero
   external CDN script dependencies, using the shared `*.livery.sh`
   visual chrome and `Domain=.livery.sh` theme cookie. `observatory.index`
   publishes a rolling `index.json` on `refs/workshop/observatory/index`
   (registered via `store.series` and failing open cleanly on read-only
   runs) so browsers can refresh directly from
   `raw.githubusercontent.com` (`Access-Control-Allow-Origin: *`)
   without consuming anonymous `api.github.com` quota.
4. **Tier-1 isolated Cloudflare deployment**: `observatory.livery.sh`
   deploys through the existing `[[destinations.site]]` seam
   (`provider = "cloudflare-workers"`, `build-task = "observatory.build"`,
   `script = "observatory-livery-sh"`) in `environment: tools-publish`.

## Phases

### Phase 1: `livery-extensions-observatory` package (`100%` coverage)

Status: landed
Depends on: none

Deliver `packages/extensions/observatory` (`livery-extensions-observatory`
`0.1.0`):

- `pyproject.toml`, `workshop.toml` (`[coverage] floor = 100`,
  `[ci] platform-neutral = true`, `[docs] name = "workshop.extensions.observatory"`),
  `README.md`, `CHANGELOG.md`, `LICENSE`, `docs/index.md`, `docs/nav.toml`.
- `src/livery/extensions/observatory/extension.toml` declaring
  `[contract.root.observatory]` (`enabled`, `output`, `window`, `title`,
  `oauth-client-id`, `rates.{linux,windows,macos}`),
  `[ci.jobs.pull-request.gate] entries = ["observatory.index"]`, and
  `[queries] "store.series" = "livery.extensions.observatory._snapshot:store_series"`.
- `_contract.py`: typed `ObservatoryRates`, `ObservatoryConfig`, and
  `read_observatory_config(root)`.
- `_snapshot.py`: `OBSERVATORY_INDEX = git.Series("observatory/index", window=1, ci_only=False)`,
  `collect_observatory_snapshot(...)` transforming `metrics` rows,
  `queue/batches`, `queue/state`, package contracts, and compiled
  workflow/job topology into plain-language run, shard, queue, shadow
  cost, and schedule records; and fail-open `update_observatory_index(...)`.
- `_render.py`: `render_observatory_html(snapshot)` and
  `build_observatory_site(...)` emitting `index.html` and
  `observatory-data.json` with all 4 lenses (**Pipeline Runs** with
  **Workflows & Shards** and **Lifecycle Flow**, **Merge Queue** with
  GitHub sign-in dispatch controls, **Runner Time & Cost**, and
  **Health & Schedules**).
- `_tasks.py`: `fm observatory.build`, `fm observatory.index`,
  `fm observatory.status`, and `attended()`-guarded `fm observatory.serve`.
- `tests/`: deterministic unit tests covering 100% of lines and branches.

#### Acceptance

- [x] `fm -C=.claude/worktrees/observatory test packages/extensions/observatory`
  passes with `100.0%` line and branch coverage.
- [x] `fm -C=.claude/worktrees/observatory typecheck` and
  `fm -C=.claude/worktrees/observatory lint` pass clean.

#### Audit (2026-12-21)

- `fm -C=.claude/worktrees/observatory test packages/extensions/observatory` -> `100.0%` coverage (`21 passed`, `0` uncovered lines or branches).
- `fm -C=.claude/worktrees/observatory typecheck` (`ty`, `pyrefly`, `mypy`, `basedpyright`, `astro`) -> green.
- `fm -C=.claude/worktrees/observatory lint` & `docs.build` -> green.

### Phase 2: Workspace mount, docs What-If diagram, and live `observatory.livery.sh`

Status: pending
Depends on: Phase 1

Wire Observatory across the monorepo, documentation, and Cloudflare:

- Mount `"observatory"` in root `workshop.toml` `[workspace] extensions`
  and declare `[[destinations.site]]` (`name = "observatory"`,
  `provider = "cloudflare-workers"`, `path = ".workshop/observatory/dist"`,
  `build-task = "observatory.build"`, `script = "observatory-livery-sh"`).
- Run `fm -C=.claude/worktrees/observatory sync` so `pyproject.toml`,
  `uv.lock`, `.github/workflows/deploy-observatory.yml`, and rendered
  manifests compose cleanly without drift.
- Add `Observatory` (`https://observatory.livery.sh/`) to shared
  `packages/website/src/chrome/Header.astro` and `Footer.astro`.
- Add the standalone plain-language interactive What-If documentation
  page `packages/workshop/docs/how-changes-land.md` with
  `assets/how-changes-land.css` and `assets/how-changes-land.js`, wired
  via `packages/workshop/workshop.toml` `[docs]` and
  `packages/workshop/docs/nav.toml`.
- Submit and merge via the merge queue, track `deploy-observatory.yml`
  to green completion, bind custom domain `observatory.livery.sh` to
  Cloudflare Worker `observatory-livery-sh` on zone `livery.sh`
  (`13e1e654cab26a989aac767dcd475048`), seed
  `refs/workshop/observatory/index`, and verify
  `https://observatory.livery.sh/` live.

#### Acceptance

- [x] `fm -C=.claude/worktrees/observatory observatory.build --offline`
  produces `.workshop/observatory/dist/index.html` and
  `observatory-data.json`.
- [x] `fm -C=.claude/worktrees/observatory check` passes completely green.
- [ ] `deploy-observatory.yml` succeeds on `main` and
  `https://observatory.livery.sh/` serves HTTP 200 over TLS.

## Temporary, replaced by

| Temporary | Replaced by |
| --- | --- |
| None | — |

## Decision record

- **2026-12-21**: Shipped as official workshop extension
  `packages/extensions/observatory` (`livery-extensions-observatory`)
  rather than a standalone top-level library because Observatory reads
  workshop contracts, compiled pipeline topology, and workshop
  state-store refs; making it an official extension also indexes it
  automatically on `extensions.livery.sh`.
- **2026-12-21**: Separated the live project dashboard
  (`observatory.livery.sh`) from the didactic What-If simulator
  (`packages/workshop/docs/how-changes-land.md`), keeping both diagram
  modes inside Observatory's **Pipeline Runs** tab under plain-language
  titles (**Workflows & Shards** with individual parallel shard timings,
  and **Lifecycle Flow**).

## Open

None.
