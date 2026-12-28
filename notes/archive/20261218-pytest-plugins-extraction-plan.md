# Extracting pytest plugins out of `livery-workshop`

Status: Complete (2026-12-18; completes `#1736` P2b and closes `PP1`).

## Ground-truth contracts (do not violate)

1. **`livery-workshop` stays tool-agnostic after Phase 3.** `packages/workshop/pyproject.toml` declares zero `pytest11` entry points and `packages/workshop/src/` contains zero `import pytest` statements. Non-pytest workspaces never load pytest plugins from `livery-workshop`.
2. **Isolated release legs stay starved.** `run_isolated_test` and `_verify.run_tests` never install `livery-extensions-pytest` or `livery-workshop` into a base package's isolated wheel-test environment. Standard pytest markers (`merge`, `scheduled`, `release`) work with plain `pytest -m` in every isolated environment.
3. **No false-green proved rows (`PP1`).** Item-mode proved-changes never records a file green when pytest deselected tests via `-m`, `-k`, `--deselect`, `--setup-plan`, `--sw`, or a non-default trigger. Exit code 5 (`NO_TESTS_COLLECTED`) is accepted only at `--trigger=release` and is handled by the runner, never by mutating `session.exitstatus` inside a plugin.
4. **CI metrics, `proved`, `ci.balance`, and `ci.timings` keep working.** Retiring `_pytest_speed` and all speed-marks machinery (`[ci] speed-marks`, `fm speed.judge`, `fm speed.accept`, `speed/marks` series) leaves `proved`, `_fold`, `_metrics`, `ci.timings`, and `ci.balance` intact via the remaining leg/shard/package helpers (`leg_label`, `display_shard`, `platform_display`, `forge_shard_row`, `leg_of`, `package_of`).
5. **Opt-in / minimal `pytest11` footprint.** After Phase 3, `livery-extensions-pytest` registers only `_contexts`, `_guard`, and `_layout` under `pytest11`. `_examples.py` is loaded explicitly via `-p livery.extensions.pytest._examples` from `fm examples.pytest` (never on ordinary `fm test` / `pytest` sessions), and `_pytest_console.py` is deleted outright.
6. **Consistent test-file matching and zero workshop imports on single-item runs.** Moving `_pytest_layout.py` into `livery-extensions-pytest` keeps its inline stdlib `_raw_package_roots` helper (and moves `from livery.workshop import package_directories` inside the unscoped branch) so single-item pytest runs never pull `livery.workshop` into unrelated `ItemReadSet`s (see `#2317`), and treats both `test_*.py` and `*_test.py` as test modules rather than helper offenders.
7. **Coordinated release wave.** `livery-workshop`, `livery-extensions-pytest`, `livery-extensions-python`, and `livery-workshop-e2e` ship together in one release wave once Phase 3 lands (after removing `speed-marks = true` from `example-python/workshop.toml` across all forges) so downstream repositories never receive a `livery-workshop` wheel without the moved plugins in `livery-extensions-pytest`.

## Phases

### Phase 1: Retire `_pytest_speed` and all speed-marks machinery (`#2303`)

**Deliverables:**
- `notes/20261218-pytest-plugins-extraction-plan.md`: record this plan and the 2026-12-18 rulings.
- `packages/workshop/`:
  - Delete `src/livery/workshop/_pytest_speed.py` and `src/livery/workshop/_speed_tasks.py`; remove `livery-workshop-speed` from `packages/workshop/pyproject.toml`.
  - Strip `src/livery/workshop/_speed.py` down to the leg/shard/package helpers (`leg_label`, `display_shard`, `platform_display`, `forge_shard_row`, `leg_of`, and re-exported `PACKAGE_TREES`, `PACKAGES_DIR`, `package_of`, `raw_package_roots`).
  - Remove `SPEED_FILE_VARIABLE`, `SpeedMark`, and `speed_marks` from `_pytest_common.py` and `workshop/__init__.py` (`__all__`, docstring, lazy table).
  - Remove `_speed_tasks` from `_tasks.py`, `Entry("pull-request", "gate", "speed.judge")` from `_triggers.py`, `_speed.SERIES` (`speed/marks`) from `_series.py`, `render_marks` / `"speed/marks"` from `_ci_tasks.py`, and `[contract.root.ci.speed-marks]` from `contract.toml`.
  - Remove speed-marks sections and references from `docs/reference.md`, `docs/ci-profiles.md`, and `_balance.py` docstrings.
  - Trim `tests/test_workshop_speed.py` to unit tests for the remaining leg/shard/package helpers and update `test_workshop_package.py`, `test_workshop_pytest_layout.py`, `test_workshop_ci_context.py`, `test_workshop_fold.py`, `test_workshop_fork_pr.py`, `test_workshop_store_tasks.py`, `test_workshop_triggers.py`, and `tests/test_descendant_chain.py`.
- `packages/extensions/pytest/`:
  - Remove `SPEED_FILE_VARIABLE`, `_merge_speed_files`, `speed_file`, and `sums_file` from `_runner.py` and update `tests/test_pytest_observer_runner.py` and `tests/test_pytest_c5_repeats.py`.
- `packages/extensions/python/`:
  - Remove `_merge_speed_jsons`, `speed_lines`, `SpeedMark`, `speed_marks`, and `SPEED_FILE_VARIABLE` plumbing from `_backend.py`; delete `tests/test_speed.py` and update `tests/test_extensions_python.py`.
- `packages/workshop-e2e/`:
  - Remove `speed-marks = true` injection from `src/livery/workshop_e2e/_e2e.py`.

**Acceptance:**
- [x] `git grep -nE 'SPEED_FILE_VARIABLE|WORKSHOP_SPEED_FILE|_pytest_speed|livery-workshop-speed|speed_lines|_merge_speed_|speed-marks|speed\.judge|speed\.accept|speed/marks|_speed_tasks|SpeedMark|speed_marks|render_marks|drop_marks|\bjudge_run\b' packages/ tests/ docs/` prints 0 matches.
- [x] `fm test packages/workshop packages/extensions/pytest packages/extensions/python packages/workshop-e2e` exits 0.
- [x] `fm check` exits 0 (including `lint.docrefs`, `lint.docstrings`, `lint.ruff`, `format.ruff`, `typecheck.*`, `drift.check`, `test.pytest`).

### Phase 2: Replace `_pytest_triggers` with standard pytest markers + `-m` and fix `PP1`

**Deliverables:**
- `packages/extensions/pytest/src/livery/extensions/pytest/content/root/pytest.toml.jinja` and root `pytest.toml`:
  - Declare standard `markers = ["merge: ...", "scheduled: ...", "release: ..."]` so `strict-markers` accepts them in workspace sessions and starved isolated release legs alike.
- `packages/extensions/python/` and `packages/extensions/pytest/`:
  - Map `--trigger` / `WORKSHOP_TRIGGER` to standard `-m` marker expressions:
    - `pull-request`: `not merge and not scheduled and not release`
    - `merge`: `(not scheduled and not release) or merge`
    - `scheduled`: `not release or scheduled`
    - `release`: `release`
    - isolated release legs (`_backend.py` `run_isolated_test` and `_verify.py`): `not scheduled and not release`
  - Combine with any user-supplied `-m` expression cleanly instead of duplicating `-m`.
  - Handle exit code 5 (`NO_TESTS_COLLECTED`) in the runner only when `trigger == "release"`.
  - Fix `PP1` in `_runner.py` / `_backend.py`: fall back to single-session or skip proved-row writes whenever tests are filtered/deselected (`-m`, `-k`, `--deselect`, `--setup-plan`, `--sw`, non-default triggers, or exit 5), and ensure mixed-trigger files do not trigger false `ESCAPE:` resets on scheduled audits.
- Migrate `@pytest.mark.only_at("scheduled")` to `@pytest.mark.scheduled` in `packages/extensions/pytest/tests/test_pytest_coverage.py` and `tests/test_editor_extensions.py`.
- `packages/workshop/`:
  - Delete `src/livery/workshop/_pytest_triggers.py` and remove `livery-workshop-triggers` from `packages/workshop/pyproject.toml`.
  - Replace `tests/test_workshop_pytest_triggers.py` with runner marker-selection and `PP1` regression tests in `packages/extensions/python/tests/` and `packages/extensions/pytest/tests/`.
  - Update docs and golden `pytest.toml` fixtures.

**Acceptance:**
- [x] `git grep -n '_pytest_triggers\|livery-workshop-triggers\|--workshop-trigger\|only_at\|also_at' packages/ tests/ docs/` prints 0 production/docs matches.
- [x] Regression test proves `fm test --trigger=release` and `fm test -- --setup-plan` write 0 proved-green rows (`PP1`).
- [x] Regression test proves isolated wheel test skips `@pytest.mark.scheduled` without installing `livery-extensions-pytest` or `livery-workshop`.
- [x] `fm check` exits 0.

### Phase 3: Move `_pytest_layout` & opt-in `_pytest_examples`, delete `_pytest_console` & `_pytest_common` (`#1736` P2b)

**Deliverables:**
- Delete `packages/workshop/src/livery/workshop/_pytest_console.py` and its tests/entry point outright (finished one-off Windows diagnostic).
- Move `packages/workshop/src/livery/workshop/_pytest_examples.py` to `packages/extensions/pytest/src/livery/extensions/pytest/_examples.py` **without** registering it in `pytest11`; load it explicitly via `-p livery.extensions.pytest._examples` from `fm examples.pytest` so normal `fm test` / `pytest` sessions never load it.
- Move `packages/workshop/src/livery/workshop/_pytest_layout.py` to `packages/extensions/pytest/src/livery/extensions/pytest/_layout.py` and register `livery-extensions-pytest-layout = "livery.extensions.pytest._layout"` as the only new `pytest11` entry point in `packages/extensions/pytest/pyproject.toml`.
- Remove `[project.entry-points.pytest11]` from `packages/workshop/pyproject.toml`.
- Keep `_layout.py`'s inline stdlib `_raw_package_roots` (and defer `from livery.workshop import package_directories` to the unscoped branch) so single-item runs never import `livery.workshop` (aligning with `#2317`), and accept both `test_*.py` and `*_test.py` as test files.
- Relocate remaining non-pytest constants and helpers (`LEG_VARIABLE`, `TRIGGER_VARIABLE`, `PACKAGES_DIR`, `PACKAGE_TREES`, `SKIP_DIRS`, `is_group`, `package_directories`, `package_of`, `raw_package_roots`, `set_active_package_roots`) from `_pytest_common.py` into `packages/workshop/src/livery/workshop/_roots.py` and delete `_pytest_common.py`.
- Move plugin unit tests to `packages/extensions/pytest/tests/` and add a test in `packages/workshop/tests/test_workshop_package.py` pinning zero `pytest11` entry points and zero `import pytest` in `packages/workshop/src/`.

**Acceptance:**
- [x] `git grep -n 'import pytest\|from pytest' packages/workshop/src/` prints 0 matches.
- [x] `packages/workshop/pyproject.toml` has no `pytest11` entry-point table.
- [x] `packages/extensions/pytest/pyproject.toml` registers only `_contexts`, `_guard`, and `_layout` under `pytest11`, and `fm examples.pytest` still runs example tests via `-p livery.extensions.pytest._examples`.
- [x] `fm check` exits 0.

## Temporary, replaced by

| Scaffold | Replaced by |
| :--- | :--- |
| None | — |

## Decision record

- 2026-12-18, Willem: ruled Option A with retiring `_pytest_speed` AND deleting all speed-marks machinery (retaining only the helpers needed by `proved`, `_fold`, `_metrics`, `ci.timings`, and `ci.balance`); ruled Option B for the remaining plugins — delete `_pytest_console.py` outright, move `_pytest_examples.py` to `livery-extensions-pytest` loaded explicitly via `-p` from `fm examples.pytest` (not `pytest11`), and move `_pytest_layout.py` to `livery-extensions-pytest` as the only new `pytest11` plugin.

## Open

None.
