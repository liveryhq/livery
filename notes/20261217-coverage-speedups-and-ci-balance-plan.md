# Python coverage speedups, stateless-PR skip, and `ci.balance` selective-CI tuning

Status: complete 2026-12-17.

## Ground-truth contracts (do not violate)

1. **Line-format v3 validation and error wording stay byte-for-byte intact:** Fast-path decoding (`from_stored(..., contexts=False, facts_cache=...)`), C-speed set validation (`_validate_set`), and identity-numbering fast paths (`renumbered`) must raise the exact same `PartError` and `OtherVersion` diagnostics on every malformed or out-of-bounds input as full decoding.
2. **Global coverage union never shrinks silently:** Skipping PR `proved-parts` fetches and writes is permitted **only** when every expected check leg ran `full` with zero unmeasured units, `[ci] affected-legs` is `false`, no unit sets `[tests] selection = "on"`, every configured runner runs on pull requests, and `main_check_policy(root) == "always"`. Whenever any leg or unit is carried or promoted, `proved-parts` remains authoritative.
3. **Degraded and absent legs survive `selection` granularity transitions:** Transitioning a package between `[tests] selection = "on"` (per-item rows) and `"off"`/`"shadow"` (whole-suite row) while a platform leg is `ABSENT` on PRs or degraded on `main` must carry existing counterpart rows on `ABSENT` legs and retain counterpart rows on actively degraded `main` legs until that runner runs again.
4. **Base/extension layering intact:** `livery.workshop._balance` imports zero extension modules and names zero coverage-specific formats; proposals for `[ci] affected-legs` and `[tests] selection` read generic `metrics` rows and workspace package contracts alone.
5. **Performance proposals honour hysteresis and `auto-balance`:** `[ci] affected-legs` and per-package `[tests] selection` proposals carry `kind = "performance"`, `auto_merge = True`, and `needs_sync = True`, applying `HYSTERESIS` (`10%`) in both directions so boundary suites never flap between weekly balance runs; active unresolved `Escape` rows continue forcing full-suite fallback at runtime.
6. **Deterministic work-count tests, never wall-clock pytest ceilings:** Unit and integration tests assert deterministic operation counts (git fetches/pushes, `parse_ranges` / `facts` decodes, `pack_set` / `unpack_set` calls, TOML rewrites) rather than `perf_counter()` wall-clock ceilings.
7. **Refusals and edge cases tested first:** Malformed sets/facts under fast paths, degraded-leg granularity transitions, insufficient `metrics` rows (`< ROWS_NEEDED`), non-rewritable dotted TOML keys, and hysteresis no-ops are tested before happy paths.

## Phases

### Phase B1 — Python coverage speedups in `_format`, `coverage.leg`, `coverage.union`, and `put_record`

**Deliverables:**
- `packages/extensions/coverage/src/livery/extensions/coverage/_format.py`:
  - Add C-speed `_validate_set` / `_validate_reached` checking delta-encoded index sets without allocating `frozenset[int]` (falling back to `unpack_set` on failure so `PartError` wording is unchanged).
  - Add `contexts: bool = True` and `facts_cache` to `from_stored` so `combine_union` (`contexts=False`) decodes each content-addressed `(facts_key, measurer)` static template once per union and skips allocating per-line `reached` maps.
  - Add identity-numbering fast path in `renumbered` (`moved == list(range(len(contexts)))`) validating `reached` in place without unpacking and repacking `sets`.
  - Add optional `facts_cache` to `stored` so sibling item units sharing `(file_digest, measurer)` compute `(fixed, facts_key)` once per leg.
- `packages/extensions/coverage/src/livery/extensions/coverage/_leg.py` and `packages/extensions/pytest/src/livery/extensions/pytest/_coverage.py`:
  - Reuse the serialized leg JSON size in `_leave_leg` instead of re-dumping the whole leg bundle, cache `(raw_bytes, gzip_bytes)` per unique `facts_key` across `shown_sizes` calls in a leg, thread `facts_cache` through `docs.publish` page decoding (`_pages.py`), and cache `kept_lines` on `_Static` in `pytest/_coverage.py`.
  - Return early from `top_up` without opening `remote_snapshot` when `not pkg_candidates and not item_candidates`, and narrow `top_up`'s snapshot fetch to `active_leg`'s `proved` and `proved-parts` series when `active_leg` is known.

**Acceptance:**
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-coverage-speed-and-balance test packages/extensions/coverage packages/extensions/pytest` exits 0, including tests proving identical `PartError` refusals and deterministic decode/fetch count reductions.

### Phase B2 — Stateless-PR `proved-parts` skip & `ABSENT`/degraded granularity transitions

**Deliverables:**
- `packages/extensions/coverage/src/livery/extensions/coverage/_union.py`:
  - Pass `load_facts=any_pending` to `_preload_records` so full-scope runs with zero carried units skip parsing remote `blobs/facts/*.json`.
  - Skip PR `proved-parts` fetches, `_moved_on`, and `put_record` pushes (and `persist_partial_legs`) when `run.event == "pull_request"`, zero units are pending across `every`, `not affected_legs(root)`, no unit has `test_selection == "on"`, `len(due) == len(every)`, and `main_check_policy(root) == "always"`.
  - On `ABSENT` legs, fall back across whole-suite (`packages/<pkg>`) and per-item (`packages/<pkg>/tests/*`) rows when a package transitions `selection` between `"on"` and `"off"`/`"shadow"`.
- `packages/workshop/src/livery/workshop/_proved.py`:
  - Preserve existing counterpart rows on actively degraded `main` legs during `sweep_proved_store` when the owning package still exists in the workspace.

**Acceptance:**
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-coverage-speed-and-balance test packages/extensions/coverage packages/workshop` exits 0, including tests proving `0` `proved-parts` fetches/pushes on stateless full-gate PRs and lossless `ABSENT`/degraded coverage across `selection` `"on" <-> "off"` transitions.

### Phase B3 — `ci.balance` proposals for `[ci] affected-legs` and per-package `[tests] selection`

**Deliverables:**
- `packages/workshop/src/livery/workshop/_balance.py`:
  - Propose `[ci] affected-legs` (`true` vs `false`, `kind = "performance"`, `auto_merge = True`, `needs_sync = True`) from `metrics` platform readings, per-package `tests_ms`, and workspace reverse-dependency closures with `10%` hysteresis around `SELECTIVE_OVERHEAD_SECONDS` (`30.0s`).
  - Propose per-package `[tests] selection` (`kind = "performance"`, `auto_merge = True`, `needs_sync = True`) from per-package wall-equivalent test seconds $W_P = \max_r (s_{P,r} / p_r)$ and test-file counts $k_P$: enable `[tests] selection = "on"` in `packages/<pkg>/workshop.toml` only on multi-file runtime suites ($k_P \ge 2$) whose expected item-skipping savings $\frac{1}{2} \frac{k_P - 1}{k_P} W_P$ beat $20.0 + 0.35 (k_P - 1)$ with `10%` hysteresis; strip stale `selection = "on"` overrides from non-qualifying package contracts and rewrite root `[tests] selection = "on"` to `"off"` when not all suites qualify (or when `affected-legs` is `false`), preserving all TOML comments.

**Acceptance:**
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-coverage-speed-and-balance test packages/workshop` exits 0, including tests for small-repo `affected-legs = false`, growth to `affected-legs = true`, per-package `selection = "on"` promotion and demotion, hysteresis stability, comment preservation, and dotted-key refusals.

### Phase B4 — Apply `ci.balance --write` to `livery`, full `fm check`, and CI submission

**Deliverables:**
- Run `fm ci.balance --write` and `fm sync` in `livery`, moving root `workshop.toml` to `[tests] selection = "off"` and enabling `[tests] selection = "on"` on the qualifying heavy multi-file suites.
- Update plan status and pass full monorepo `fm check`.

**Acceptance:**
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-coverage-speed-and-balance ci.balance` reports no further due changes after `--write`.
- [x] `fm -C=/Users/willem/.local/share/footman/worktrees/livery/feat-coverage-speed-and-balance check` exits 0.

## Temporary, replaced by

| Temporary mechanism | Introduced in | Replaced / retired by |
|---|---|---|
| Retired per-item `proved-parts` rows on `main` for packages moving from `selection = "on"` to `"off"` | Phase B4 | Automatically demoted and pruned after `PARTS_KEPT_FOR` (`24h`) by `sweep_proved_store` (`valid_row_names`) once active check legs promote whole-suite rows |

## Decision record

- 2026-12-17, Willem: Approved implementing the Python coverage hot-path wins alongside `ci.balance` tuning of `proved-parts` / `[tests] selection`, with three design rulings: (1) write `[tests] selection = "on"` as per-package `packages/<pkg>/workshop.toml` overrides on heavy multi-file suites with root default `"off"`/`"shadow"` (zero new schema keys), (2) classify both `selection` and `affected-legs` tuning as `kind = "performance"` proposals (auto-mergeable under `[ci] auto-balance = true` with 10% hysteresis, relying on runtime escape fallback for unresolved escapes), and (3) skip PR `proved-parts` fetches/writes automatically whenever no consumer needs them (`affected-legs = false`, `selection = "off"`, all PR runners active, `main-check = "always"`) while letting `ci.balance` toggle `[ci] affected-legs` around workspace break-even.
- 2026-12-17, Execution evidence: Measured local Python hot-path speedups at `livery` scale (`476 -> 320` rows/leg across 3 platforms): `leg stored+shown_sizes` (140 items) `4,349 ms -> 2,469 ms` (`1.8x`), `union from_stored` (3 platforms) `26,059 ms -> 8,383 ms` (`3.1x`) and `6,930 ms` (`3.8x`) after balanced row reduction, and `put_record renumbered` `4,449 ms -> 1,160 ms` (`3.8x`) and `786 ms` (`5.7x`) after balanced row reduction. Live `fm ci.balance --write` against `952` `metrics` rows moved root `[tests] selection` to `"off"` and enabled `[tests] selection = "on"` on the 7 qualifying suites (`workshop`, `extensions/workflow`, `footman`, `workshop-e2e`, `git`, `extensions/coverage`, `extensions/pytest`), bundling the remaining 33 fast suites into one shared `pytest` session and reducing `proved-parts` rows per leg by `33%` (`476 -> 320`).

## Open

None.
