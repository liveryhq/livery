"""Per-package coverage rollups: O(changed) union, legacy fallback, and htmlcov."""

from __future__ import annotations

import gc
import gzip
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from extensions_coverage_host import (
    _bind_coverage_sdk_host as _bind_coverage_sdk_host,
)
from extensions_coverage_meter import (
    COVERAGE_PY,
    GCOV,
    part,
    stored_unit,
    write_run_file,
)
from extensions_coverage_seeds import pushed
from extensions_coverage_workspace import skip_unless_installed
from livery import git
from livery.extensions.coverage import _format, _leg, _pages, _parts, _record, _union
from livery.footman import Failed
from livery.git.testing import seeded
from livery.workshop import _ci_context, state_store
from livery.workshop_sdk import Edge, Package

UBUNTU = "test-ubuntu-latest-3.14"
MACOS = "test-macos-latest-3.14"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _make_pkg(root: Path, name: str, depends: tuple[str, ...] = ()) -> None:
    directory = root / "packages" / name
    (directory / "src" / name).mkdir(parents=True, exist_ok=True)
    (directory / "tests").mkdir(exist_ok=True)
    (directory / "src" / name / "mod.py").write_text(
        "def pick(flag: int) -> int:\n"
        "    if flag == 1:\n"
        "        return 1\n"
        "    if flag == 2:\n"
        "        return 2\n"
        "    return 3\n",
        encoding="utf-8",
    )
    (directory / "tests" / "test_a.py").write_text(
        "def test_a() -> None:\n    assert True\n", encoding="utf-8"
    )
    (directory / "tests" / "test_b.py").write_text(
        "def test_b() -> None:\n    assert True\n", encoding="utf-8"
    )
    (directory / "workshop.toml").write_text(
        '[tests]\nselection = "on"\n\n'
        "[docs]\n"
        'coverage = [{ label = "Python", path = "htmlcov" }]\n',
        encoding="utf-8",
    )
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "acme-{name}"\nversion = "0"\n', encoding="utf-8"
    )
    del depends


def _fill_workspace(repo: Path) -> None:
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "acme"\nrequires-python = ">=3.14"\n', encoding="utf-8"
    )
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (repo / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nnamespace = "acme"\n'
        'extensions = ["docs", "python", "coverage"]\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n'
        'python-versions = ["3.14"]\n',
        encoding="utf-8",
    )
    _make_pkg(repo, "base")
    _make_pkg(repo, "top")


def _build_seed(base: Path) -> None:
    pushed(base, fill=_fill_workspace)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    return seeded(_build_seed, tmp_path) / "work"


def _packages(root: Path) -> tuple[Package, Package]:
    base = Package(
        directory=root / "packages" / "base",
        path="packages/base",
        name="acme-base",
        depends=(),
        extensions=("python",),
        test_selection="on",
    )
    top = Package(
        directory=root / "packages" / "top",
        path="packages/top",
        name="acme-top",
        depends=(Edge(path="packages/base", kind="build", floor="0"),),
        extensions=("python",),
        test_selection="on",
    )
    return base, top


def _item_unit(
    root: Path,
    item_path: str,
    file_hits: dict[str, list[int]],
    *,
    closure: str,
    run_id: str,
    sha: str,
    contexts: tuple[str, ...] | None = None,
) -> _record.Unit:
    ctx_list = (item_path,) if contexts is None else contexts
    entries: dict[str, _format.Entry] = {}
    for name, ran in file_hits.items():
        content = (root / name).read_bytes()
        entries[name] = _format.Entry(
            digest=_format.digest(content),
            statements=frozenset(range(1, content.count(b"\n") + 1)),
            counts=dict.fromkeys(ran, 1),
            reached={line: frozenset({0}) for line in ran} if ctx_list else {},
        )
    kept, facts = _format.stored(
        _format.Part(item_path, COVERAGE_PY, entries, ctx_list)
    )
    return _record.Unit(item_path, closure, run_id, sha, (kept,), facts)


def _stage_leg(
    root: Path,
    run: _ci_context.RunContext,
    *,
    leg: str,
    scope: str,
    packages: tuple[str, ...],
    units: dict[str, _record.Unit],
    item_keys: dict[str, str],
) -> None:
    from livery.workshop._metrics import RUN_LEGS

    slug = git.slug(leg)
    leg_dir = root / RUN_LEGS / slug
    leg_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "schema": 1,
        "leg": leg,
        "scope": scope,
        "packages": list(packages),
        "run": run.run_id,
        "forge": run.forge,
        "units": {p: _record.unit_fields(u) for p, u in sorted(units.items())},
        "facts": _record.units_facts(units.values()),
    }
    if item_keys:
        payload["item-keys"] = dict(sorted(item_keys.items()))
    write_run_file(leg_dir, payload)


def _clear_run_legs(root: Path) -> None:
    import shutil

    from livery.workshop._metrics import RUN_LEGS

    shutil.rmtree(root / RUN_LEGS, ignore_errors=True)


def test_rollup_parsing_building_and_clamping_edge_cases(tmp_path: Path) -> None:
    """Exercise rollup naming, parsing rejections, clamping, and conflict handling."""
    assert _record.rollup_name("packages/core") == "rollups/packages-core.json"
    assert _record._is_rollup("rollups/packages-core.json") is True
    assert _record._is_rollup("rollups/sub/packages-core.json") is False
    assert _record._is_rollup("packages-core.json") is False
    assert _record._owner_package_path("tests") == "tests"
    assert _record._owner_package_path("tests/test_root.py") == "tests"
    assert _record._owner_package_path("packages/a/tests/test_x.py") == "packages/a"
    assert _record._owner_package_path("packages/a") == "packages/a"

    # Malformed rollups are rejected cleanly.
    for bad in (
        "not-a-dict",
        {"package": "", "units": {}, "parts": []},
        {"package": "packages/a", "units": [], "parts": []},
        {"package": "packages/a", "units": {}, "parts": "bad"},
        {"package": "packages/a", "units": {"": "k"}, "parts": []},
        {"package": "packages/a", "units": {"p": 123}, "parts": []},
        {"package": "packages/a", "units": {"p": "k"}, "parts": ["not-dict"]},
        {"package": "packages/a", "units": {"p": "k"}, "parts": [{"format": 99}]},
    ):
        parsed, why = _record._parse_rollup(bad)
        assert parsed is None and why

    # Empty parts produce an empty rollup.
    empty_u = _record.Unit("packages/a/tests/test_empty.py", "k1", "1", "a" * 40, ())
    empty_rollup = _record.build_rollup(
        "packages/a", {"packages/a/tests/test_empty.py": empty_u}
    )
    assert empty_rollup == _record.Rollup(
        "packages/a", {"packages/a/tests/test_empty.py": "k1"}, (), {}
    )

    # Corrupt stored part fails build_rollup cleanly (returns None).
    bad_u = _record.Unit(
        "packages/a/tests/test_bad.py", "k1", "1", "a" * 40, ({"format": 3},)
    )
    assert (
        _record.build_rollup("packages/a", {"packages/a/tests/test_bad.py": bad_u})
        is None
    )

    # Presence measurer clamps line hits and branch taken counts to 1.
    src = tmp_path / "packages" / "a" / "src" / "a" / "mod.py"
    src.parent.mkdir(parents=True)
    src.write_text("if x:\n    y = 1\n", encoding="utf-8")
    mod_rel = "packages/a/src/a/mod.py"
    p1 = part(tmp_path, "packages/a/tests/test_1.py", {mod_rel: [1, 2]})
    p2 = part(tmp_path, "packages/a/tests/test_2.py", {mod_rel: [1, 2]})
    p1["files"][mod_rel]["branches"] = [[1, 2, 0, 1, "why"]]
    p2["files"][mod_rel]["branches"] = [[1, 2, 0, 1, "why"]]
    u1 = stored_unit("packages/a/tests/test_1.py", [p1], closure="k1")
    u2 = stored_unit("packages/a/tests/test_2.py", [p2], closure="k2")
    rolled = _record.build_rollup("packages/a", {u1.path: u1, u2.path: u2})
    assert rolled is not None
    assert rolled.parts[0]["contexts"] == []
    assert rolled.parts[0]["files"][mod_rel]["hits"] == "1-2"
    assert rolled.parts[0]["files"][mod_rel]["taken"] == "1"
    assert "reached" not in rolled.parts[0]["files"][mod_rel]
    assert rolled.named == u1.named

    # Conflicting digests across units return None so combine_union folds items.
    p2_conflict = part(tmp_path, "packages/a/tests/test_2.py", {mod_rel: [1, 2]})
    p2_conflict["files"][mod_rel]["digest"] = "0" * 40
    u2_conflict = stored_unit("packages/a/tests/test_2.py", [p2_conflict], closure="k2")
    assert (
        _record.build_rollup("packages/a", {u1.path: u1, u2_conflict.path: u2_conflict})
        is None
    )

    # COUNTS measurer keeps summed counts without clamping to 1.
    entry = _format.Entry(
        digest=_format.digest(src.read_bytes()),
        statements=frozenset({1, 2}),
        counts={1: 2, 2: 3},
        excluded=frozenset(),
        spans=(),
        branches=(),
        regions=(),
    )
    kept_c, facts_c = _format.stored(_format.Part("u1", GCOV, {mod_rel: entry}))
    uc1 = _record.Unit(
        "packages/a/tests/test_1.py", "k1", "1", "a" * 40, (kept_c,), facts_c
    )
    uc2 = _record.Unit(
        "packages/a/tests/test_2.py", "k2", "1", "a" * 40, (kept_c,), facts_c
    )
    rolled_c = _record.build_rollup("packages/a", {uc1.path: uc1, uc2.path: uc2})
    assert rolled_c is not None
    assert rolled_c.parts[0]["files"][mod_rel]["counts"] == [[1, 4], [2, 6]]


def test_the_union_decodes_no_part_a_rollup_was_built_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parts `build_rollup` decoded are read by the union as they are."""
    mod_rel = "packages/a/src/a/mod.py"
    (tmp_path / mod_rel).parent.mkdir(parents=True)
    (tmp_path / mod_rel).write_text("if x:\n    y = 1\n", encoding="utf-8")
    units = {
        path: stored_unit(path, [part(tmp_path, path, {mod_rel: [1, 2]})], closure=path)
        for path in ("packages/a/tests/test_1.py", "packages/a/tests/test_2.py")
    }
    decoded: dict[tuple[int, int], _format.Part] = {}
    assert _record.build_rollup("packages/a", units, parts_cache=decoded) is not None
    assert {found.unit for found in decoded.values()} == set(units)

    merged = [(unit, "the run") for unit in units.values()]
    _union._write_merged(tmp_path, merged)
    expected = (tmp_path / _parts.UNION).read_bytes()

    def refused(*args: object, **kwargs: object) -> _format.Part:
        raise AssertionError("a part was decoded twice")

    monkeypatch.setattr(_format, "from_stored", refused)
    _union._write_merged(tmp_path, merged, decoded=decoded)
    assert (tmp_path / _parts.UNION).read_bytes() == expected


def test_coverage_union_rollups_reuse_unchanged_skip_item_reads_and_render_htmlcov(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR union reuses rollups with 0 item reads and matches full-fold output."""
    skip_unless_installed("docs")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    base, top = _packages(work)
    packages = (base, top)
    sha = git.head_sha(work)
    base_a = "packages/base/tests/test_a.py"
    base_b = "packages/base/tests/test_b.py"
    top_a = "packages/top/tests/test_a.py"
    top_b = "packages/top/tests/test_b.py"
    base_mod = "packages/base/src/base/mod.py"
    top_mod = "packages/top/src/top/mod.py"
    keys = {base_a: "ka1", base_b: "kb1", top_a: "kt1", top_b: "kt2"}

    # 1. Main push writes full unit rows + per-package rollups on ubuntu & macos.
    main_run = _ci_context.RunContext("gitea", "100", "push", "refs/heads/main")
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: main_run)
    monkeypatch.setattr(
        "livery.extensions.coverage._union._moved_on", lambda *a, **kw: ("", "")
    )
    ubuntu_units = {
        base_a: _item_unit(
            work,
            base_a,
            {base_mod: [1, 2, 3]},
            closure=keys[base_a],
            run_id="100",
            sha=sha,
        ),
        base_b: _item_unit(
            work,
            base_b,
            {base_mod: [1, 4, 5]},
            closure=keys[base_b],
            run_id="100",
            sha=sha,
        ),
        top_a: _item_unit(
            work,
            top_a,
            {top_mod: [1, 2, 3]},
            closure=keys[top_a],
            run_id="100",
            sha=sha,
        ),
        top_b: _item_unit(
            work,
            top_b,
            {top_mod: [1, 4, 5]},
            closure=keys[top_b],
            run_id="100",
            sha=sha,
        ),
    }
    macos_units = {
        base_a: _item_unit(
            work,
            base_a,
            {base_mod: [1, 6]},
            closure=keys[base_a],
            run_id="100",
            sha=sha,
        ),
        base_b: _item_unit(
            work,
            base_b,
            {base_mod: [1, 2]},
            closure=keys[base_b],
            run_id="100",
            sha=sha,
        ),
        top_a: _item_unit(
            work, top_a, {top_mod: [1, 6]}, closure=keys[top_a], run_id="100", sha=sha
        ),
        top_b: _item_unit(
            work, top_b, {top_mod: [1, 2]}, closure=keys[top_b], run_id="100", sha=sha
        ),
    }
    _stage_leg(
        work,
        main_run,
        leg=UBUNTU,
        scope="full",
        packages=(),
        units=ubuntu_units,
        item_keys=keys,
    )
    _stage_leg(
        work,
        main_run,
        leg=MACOS,
        scope="full",
        packages=(),
        units=macos_units,
        item_keys=keys,
    )
    assert _union.combine_union(work, packages) == packages
    _clear_run_legs(work)

    # Verify rollups exist on main refs, carry contexts=[], share facts, stay compact.
    store = state_store(work)
    for leg_label in (UBUNTU, MACOS):
        ref = _record.record_ref(leg_label, _record.MAIN)
        res = git.read(store, ref)
        assert not res.failed and res.files is not None
        assert "rollups/packages-base.json" in res.files
        assert "rollups/packages-top.json" in res.files
        rollup_bytes = sum(
            len(res.files[k].encode("utf-8"))
            for k in res.files
            if _record._is_rollup(k)
        )
        assert (
            len(gzip.compress(res.files["rollups/packages-base.json"].encode())) < 1024
        )
        assert rollup_bytes > 0
        parsed_r = json.loads(res.files["rollups/packages-base.json"])
        assert parsed_r["package"] == "packages/base"
        assert parsed_r["units"] == {base_a: "ka1", base_b: "kb1"}
        assert parsed_r["parts"][0]["contexts"] == []
        assert "reached" not in parsed_r["parts"][0]["files"][base_mod]

    # Verify htmlcov renders test-file contexts from main's record with rollups.
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: None)
    assert _pages.draw(work, merged=True) == ["base", "top"]
    base_html = (work / "packages" / "base" / "htmlcov").glob("*.html")
    combined_html = "\n".join(p.read_text(encoding="utf-8") for p in base_html)
    assert base_a in combined_html and base_b in combined_html

    # 2. PR editing ONLY packages/top on ubuntu (macos absent): spy on git.read.
    _git(work, "checkout", "-qb", "feat/top")
    (work / top_mod).write_text(
        "def pick(flag: int) -> int:\n"
        "    if flag == 1:\n"
        "        return 10\n"
        "    if flag == 2:\n"
        "        return 2\n"
        "    return 3\n",
        encoding="utf-8",
    )
    _git(work, "add", top_mod)
    _git(work, "commit", "-qm", "edit top")
    pr_sha = git.head_sha(work)
    pr_run = _ci_context.RunContext(
        "gitea",
        "101",
        "pull_request",
        "refs/pull/1/merge",
        head_ref="feat/top",
        head_sha=pr_sha,
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: pr_run)
    pr_keys = {base_a: "ka1", base_b: "kb1", top_a: "kt1-new", top_b: "kt2-new"}
    pr_ubuntu_units = {
        top_a: _item_unit(
            work,
            top_a,
            {top_mod: [1, 2, 3]},
            closure="kt1-new",
            run_id="101",
            sha=pr_sha,
        ),
        top_b: _item_unit(
            work,
            top_b,
            {top_mod: [1, 4, 5]},
            closure="kt2-new",
            run_id="101",
            sha=pr_sha,
        ),
    }
    _stage_leg(
        work,
        pr_run,
        leg=UBUNTU,
        scope="affected",
        packages=("packages/top",),
        units=pr_ubuntu_units,
        item_keys=pr_keys,
    )
    from livery.workshop._shard import write_plan_meta

    write_plan_meta(work, pr_run.run_id, {UBUNTU: 1})

    real_series_rows = git.Series.rows
    read_from_main: list[tuple[str, list[str]]] = []

    def _spy_rows(self: git.Series, s: Any, **kw: Any) -> Any:
        result = real_series_rows(self, s, **kw)
        if "/main/" in self.ref and not result.failed:
            names = [row.name for row in result.rows] + sorted(result.blobs)
            if names:
                read_from_main.append((self.ref, names))
        return result

    monkeypatch.setattr(git.Series, "rows", _spy_rows)
    assert _union.combine_union(work, packages) == packages
    monkeypatch.setattr(git.Series, "rows", real_series_rows)

    # Assert ZERO unchanged item rows of packages/base (ubuntu & macos) or
    # packages/top (macos) were read from main's refs.
    all_read_names = [name for _ref, names in read_from_main for name in names]
    assert _record.row_name(base_a) not in all_read_names
    assert _record.row_name(base_b) not in all_read_names
    assert _record.row_name(top_a) not in all_read_names or all(
        _record.row_name(top_a) not in names
        for ref, names in read_from_main
        if "macos" in ref
    )
    assert "rollups/packages-base.json" in all_read_names
    assert "rollups/packages-top.json" in all_read_names
    rollup_union = _parts.read_union(work)
    assert rollup_union is not None

    # 3. Main push after merge: main reuses own base rollup (0 base item reads)
    #    and copies top's full item rows + rollup from feat/top onto main.
    _clear_run_legs(work)
    _stage_leg(
        work,
        pr_run,
        leg=UBUNTU,
        scope="verified",
        packages=(),
        units={},
        item_keys=pr_keys,
    )
    _stage_leg(
        work,
        pr_run,
        leg=MACOS,
        scope="verified",
        packages=(),
        units={},
        item_keys=keys,
    )
    merge_run = _ci_context.RunContext("gitea", "102", "push", "refs/heads/main")
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: merge_run)
    monkeypatch.setattr(
        _union, "_record_bases", lambda _r, _run: (("feat/top", "main"), "main")
    )
    read_from_main.clear()
    monkeypatch.setattr(git.Series, "rows", _spy_rows)
    assert _union.combine_union(work, packages) == packages
    monkeypatch.setattr(git.Series, "rows", real_series_rows)
    main_read_names = [name for _ref, names in read_from_main for name in names]
    assert _record.row_name(base_a) not in main_read_names
    assert _record.row_name(base_b) not in main_read_names
    # Main now holds feat/top's full item rows AND updated rollup for packages/top!
    main_ubuntu_full = _record.recorded(work, leg=UBUNTU, base=_record.MAIN)
    assert main_ubuntu_full.units[top_a].closure == "kt1-new"
    assert main_ubuntu_full.units[base_a].closure == "ka1"
    main_ubuntu_rollups = _record.recorded(
        work, leg=UBUNTU, base=_record.MAIN, rollups_only=True
    )
    assert main_ubuntu_rollups.rollups["packages/top"].units == {
        top_a: "kt1-new",
        top_b: "kt2-new",
    }

    # 4. Backward compatibility: delete rollups/ from main and run legacy PR fold;
    #    union.json files & numbers match the rollup fold byte-for-byte!
    for leg_label in (UBUNTU, MACOS):
        series = _record.record_series(leg_label, _record.MAIN)
        assert (
            series.put(
                store,
                {},
                message="strip rollups for legacy test",
                remove=("rollups/packages-base.json", "rollups/packages-top.json"),
            )
            == ""
        )
    # Restore main's ubuntu packages/top to original keys for fair PR comparison.
    assert (
        _record.put_record(
            work,
            main_run,
            leg=UBUNTU,
            fresh={top_a: ubuntu_units[top_a], top_b: ubuntu_units[top_b]},
            base=_record.MAIN,
        )
        == ""
    )
    _clear_run_legs(work)
    _stage_leg(
        work,
        pr_run,
        leg=UBUNTU,
        scope="affected",
        packages=("packages/top",),
        units=pr_ubuntu_units,
        item_keys=pr_keys,
    )
    from livery.workshop._shard import write_plan_meta

    write_plan_meta(work, pr_run.run_id, {UBUNTU: 1})
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: pr_run)
    monkeypatch.setattr(
        _union,
        "_record_bases",
        lambda _r, _run: (("feat/legacy", "main"), "feat/legacy"),
    )
    pr_legacy_run = _ci_context.RunContext(
        "gitea",
        "103",
        "pull_request",
        "refs/pull/2/merge",
        head_ref="feat/legacy",
        head_sha=pr_sha,
    )
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: pr_legacy_run)
    write_plan_meta(work, "103", {UBUNTU: 1})
    assert _union.combine_union(work, packages) == packages
    legacy_union = _parts.read_union(work)
    assert legacy_union is not None
    assert sorted(legacy_union.files) == sorted(rollup_union.files)
    for fname in rollup_union.files:
        assert legacy_union.files[fname].entry == rollup_union.files[fname].entry
        assert legacy_union.files[fname].measurer == rollup_union.files[fname].measurer


def test_rollup_edge_cases_invalidation_revert_and_absent_paths(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover lazy record helpers, revert invalidation, absent paths, and errors."""
    skip_unless_installed("docs")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    base, top = _packages(work)
    packages = (base, top)
    sha = git.head_sha(work)
    base_a = "packages/base/tests/test_a.py"
    base_b = "packages/base/tests/test_b.py"
    base_mod = "packages/base/src/base/mod.py"
    top_mod = "packages/top/src/top/mod.py"

    # 1. Record lazy methods no-op cleanly without preload callbacks.
    bare = _record.Record({})
    bare.warm_rows(["packages/base"])
    bare.warm_row_files(["packages-base.json"])
    assert bare.warm_facts(["abc"]) == ""
    assert bare.all_row_names() == frozenset()

    # 2. Seed main with base rows + rollup, then exercise lazy preload & invalidation.
    main_run = _ci_context.RunContext("gitea", "200", "push", "refs/heads/main")
    ua = _item_unit(
        work, base_a, {base_mod: [1, 2]}, closure="ka", run_id="200", sha=sha
    )
    ub = _item_unit(
        work, base_b, {base_mod: [3, 4]}, closure="kb", run_id="200", sha=sha
    )
    rollup_base = _record.build_rollup("packages/base", {base_a: ua, base_b: ub})
    assert rollup_base is not None
    assert (
        _record.put_record(
            work,
            main_run,
            leg=UBUNTU,
            fresh={base_a: ua, base_b: ub},
            rollups={"packages/base": rollup_base},
        )
        == ""
    )

    lazy = _record.recorded(work, leg=UBUNTU, base=_record.MAIN, rollups_only=True)
    assert lazy.units == {}
    assert _record.row_name(base_a) in lazy.unread_rows
    assert "packages/base" in lazy.rollups
    # preload_rows with absent names is a no-op; warming base_a loads only base_a.
    assert lazy.preload_rows is not None
    lazy.preload_rows(["not-present.json"])
    lazy.warm_rows([base_a])
    assert base_a in lazy.units and base_b not in lazy.units
    # Calling warm_facts loads missing facts and skips already-loaded facts.
    assert lazy.preload_facts is not None
    assert lazy.warm_facts(rollup_base.named.keys()) == ""
    assert lazy.preload_facts(rollup_base.named.keys()) == ""

    # Updating base_a via put_record without rollups invalidates main's base rollup.
    ua_new = _item_unit(
        work, base_a, {base_mod: [1, 2, 3]}, closure="ka2", run_id="201", sha=sha
    )
    assert (
        _record.put_record(
            work,
            main_run,
            leg=UBUNTU,
            fresh={base_a: ua_new},
            held=lazy,
        )
        == ""
    )
    after_inv = _record.recorded(work, leg=UBUNTU, base=_record.MAIN, rollups_only=True)
    assert "packages/base" not in after_inv.rollups
    assert after_inv.held_rollups == ()

    # Re-write rollup on main, then drop base_b via remove -> also invalidates rollup.
    assert (
        _record.put_record(
            work,
            main_run,
            leg=UBUNTU,
            fresh={base_a: ua, base_b: ub},
            rollups={"packages/base": rollup_base},
        )
        == ""
    )
    lazy2 = _record.recorded(work, leg=UBUNTU, base=_record.MAIN, rollups_only=True)
    assert (
        _record.put_record(
            work,
            main_run,
            leg=UBUNTU,
            fresh={},
            remove=[_record.row_name(base_b)],
            held=lazy2,
        )
        == ""
    )
    assert (
        _record.recorded(work, leg=UBUNTU, base=_record.MAIN, rollups_only=True).rollups
        == {}
    )

    # 3. Direct unit tests for _rollup_for_package edge branches.
    cu_a = _leg.CoverageUnit(base_a, base, item=True)
    cu_b = _leg.CoverageUnit(base_b, base, item=True)
    cu_suite = _leg.CoverageUnit("packages/base", base, item=False)

    # Missing item key returns None on non-absent leg.
    leg_missing_key = _record.Leg(
        "u", UBUNTU, "affected", (), {}, item_keys={base_a: "ka"}
    )
    assert (
        _union._rollup_for_package(
            "packages/base",
            (cu_a, cu_b),
            leg=leg_missing_key,
            bases=("main",),
            target="",
            keys={},
            read_rec=lambda _b: _record.Record({}),
        )
        is None
    )

    # Revert: PR holds stale rollup for packages/base while main matches -> None.
    stale_pr_rec = _record.Record(
        {},
        rollups={
            "packages/base": _record.Rollup(
                "packages/base", {base_a: "old", base_b: "kb"}
            )
        },
        held_rollups=("rollups/packages-base.json",),
    )
    matching_main_rec = _record.Record(
        {},
        rollups={"packages/base": rollup_base},
        facts=dict(rollup_base.facts),
    )
    leg_due = _record.Leg(
        "u", UBUNTU, "affected", (), {}, item_keys={base_a: "ka", base_b: "kb"}
    )
    assert (
        _union._rollup_for_package(
            "packages/base",
            (cu_a, cu_b),
            leg=leg_due,
            bases=("feat/revert", "main"),
            target="feat/revert",
            keys={},
            read_rec=lambda b: (
                stale_pr_rec if b == "feat/revert" else matching_main_rec
            ),
        )
        is None
    )

    # Rollup missing its facts returns None (due and absent legs).
    no_facts_rec = _record.Record(
        {},
        rollups={"packages/base": rollup_base},
        unread_rows={_record.row_name(base_a), _record.row_name(base_b)},
    )
    assert (
        _union._rollup_for_package(
            "packages/base",
            (cu_a, cu_b),
            leg=leg_due,
            bases=("main",),
            target="",
            keys={},
            read_rec=lambda _b: no_facts_rec,
        )
        is None
    )
    leg_abs = _record.Leg("m", MACOS, _union.ABSENT, (), {})
    assert (
        _union._rollup_for_package(
            "packages/base",
            (cu_a, cu_b),
            leg=leg_abs,
            bases=("main",),
            target="",
            keys={},
            read_rec=lambda _b: no_facts_rec,
        )
        is None
    )

    # ABSENT leg: higher-priority base has unrolled row -> returns None.
    unrolled_branch = _record.Record({}, unread_rows={_record.row_name(base_a)})
    assert (
        _union._rollup_for_package(
            "packages/base",
            (cu_a, cu_b),
            leg=leg_abs,
            bases=("feat/x", "main"),
            target="feat/x",
            keys={},
            read_rec=lambda b: unrolled_branch if b == "feat/x" else matching_main_rec,
        )
        is None
    )

    # ABSENT leg: deleted test file (rollup has extra row) -> None.
    assert (
        _union._rollup_for_package(
            "packages/base",
            (cu_a,),
            leg=leg_abs,
            bases=("main",),
            target="",
            keys={},
            read_rec=lambda _b: _record.Record(
                {},
                rollups={"packages/base": rollup_base},
                facts=dict(rollup_base.facts),
                unread_rows={_record.row_name(base_a), _record.row_name(base_b)},
            ),
        )
        is None
    )

    # ABSENT leg: suite counterpart rollup on main satisfies item-mode PR, and item
    # counterpart rollup satisfies suite-mode leg.
    suite_u = _item_unit(
        work, "packages/base", {base_mod: [1, 2]}, closure="ks", run_id="200", sha=sha
    )
    suite_rollup = _record.build_rollup("packages/base", {"packages/base": suite_u})
    assert suite_rollup is not None
    suite_rec = _record.Record(
        {},
        rollups={"packages/base": suite_rollup},
        facts=dict(suite_rollup.facts),
        unread_rows={_record.row_name("packages/base")},
    )
    assert _union._rollup_for_package(
        "packages/base",
        (cu_a, cu_b),
        leg=leg_abs,
        bases=("main",),
        target="",
        keys={},
        read_rec=lambda _b: suite_rec,
    ) == ("main", suite_rollup)
    item_rec = _record.Record(
        {},
        rollups={"packages/base": rollup_base},
        facts=dict(rollup_base.facts),
        unread_rows={_record.row_name(base_a), _record.row_name(base_b)},
    )
    assert _union._rollup_for_package(
        "packages/base",
        (cu_suite,),
        leg=leg_abs,
        bases=("main",),
        target="",
        keys={},
        read_rec=lambda _b: item_rec,
    ) == ("main", rollup_base)

    # ABSENT leg with target == main and rollup only on branch returns None.
    assert (
        _union._rollup_for_package(
            "packages/base",
            (cu_a, cu_b),
            leg=leg_abs,
            bases=("feat/x", "main"),
            target=_record.MAIN,
            keys={},
            read_rec=lambda b: item_rec if b == "feat/x" else _record.Record({}),
        )
        is None
    )

    # 4. _write_merged marks degraded rollups and refuses corrupt rollup parts.
    _union._write_merged(
        work,
        [],
        rollups=[(rollup_base, "main's rollup on macos, packages/base")],
        degraded_sources={"main's rollup on macos, packages/base"},
    )
    bad_rollup = _record.Rollup("packages/base", {base_a: "ka"}, ({"format": 3},), {})
    with pytest.raises(Failed, match="coverage:"):
        _union._write_merged(work, [], rollups=[(bad_rollup, "bad rollup")])

    # 5. Corrupt rollup, corrupt current row, and missing-fact current row are
    #    skipped cleanly in recorded(..., rollups_only=True) and preload_rows.
    store = state_store(work)
    series = _record.record_series(UBUNTU, _record.MAIN)
    missing_fact_row = {
        "unit": "packages/ghost/tests/test_ghost.py",
        "closure": "kg",
        "run": "200",
        "sha": sha,
        "parts": [
            {
                "format": 3,
                "unit": "packages/ghost/tests/test_ghost.py",
                "measurer": {"name": "coverage.py"},
                "contexts": [],
                "files": {
                    "packages/ghost/src/mod.py": {
                        "digest": "d" * 40,
                        "facts": "f" * 40,
                    }
                },
            }
        ],
    }
    assert (
        series.put(
            store,
            {
                "rollups/packages-corrupt.json": {
                    "package": "",
                    "units": {},
                    "parts": [],
                },
                "packages-corrupt.json": {"unit": "", "parts": "bad"},
                "packages-ghost-tests-test_ghost-py.json": missing_fact_row,
            },
            message="inject malformed rows for lazy read coverage",
        )
        == ""
    )
    lazy_mixed = _record.recorded(
        work, leg=UBUNTU, base=_record.MAIN, rollups_only=True
    )
    assert "packages/corrupt" not in lazy_mixed.rollups
    lazy_mixed.warm_row_files(
        ["packages-corrupt.json", "packages-ghost-tests-test_ghost-py.json"]
    )
    assert "packages/ghost/tests/test_ghost.py" not in lazy_mixed.units
    assert (
        series.put(
            store,
            {},
            message="clean malformed rows",
            remove=(
                "rollups/packages-corrupt.json",
                "packages-corrupt.json",
                "packages-ghost-tests-test_ghost-py.json",
            ),
        )
        == ""
    )

    # 6. combine_union handles degraded absent rollup reuse + empty rollup (no facts).
    empty_rollup = _record.Rollup("packages/base", {base_a: "ka", base_b: "kb"}, (), {})
    macos_series = _record.record_series(MACOS, _record.MAIN)
    assert (
        _record.put_record(
            work,
            main_run,
            leg=MACOS,
            fresh={base_a: ua, base_b: ub},
            rollups={"packages/base": rollup_base},
        )
        == ""
    )
    assert (
        _record.put_record(
            work,
            main_run,
            leg=UBUNTU,
            fresh={base_a: ua, base_b: ub},
            rollups={"packages/base": empty_rollup},
        )
        == ""
    )
    top_a = "packages/top/tests/test_a.py"
    top_b = "packages/top/tests/test_b.py"
    ut1 = _item_unit(
        work, top_a, {top_mod: [1, 2]}, closure="kt1", run_id="200", sha=sha
    )
    ut2 = _item_unit(
        work, top_b, {top_mod: [3, 4]}, closure="kt2", run_id="200", sha=sha
    )
    _clear_run_legs(work)
    pr_deg_run = _ci_context.RunContext(
        "gitea",
        "204",
        "pull_request",
        "refs/pull/8/merge",
        head_ref="feat/deg",
        head_sha=sha,
    )
    _stage_leg(
        work,
        pr_deg_run,
        leg=UBUNTU,
        scope="affected",
        packages=("packages/top",),
        units={top_a: ut1, top_b: ut2},
        item_keys={base_a: "ka", base_b: "kb", top_a: "kt1", top_b: "kt2"},
    )
    with monkeypatch.context() as mp:
        mp.setenv("LIVERY_SKIP_RUNNERS", "macos-latest@2099-01-01T00:00:00Z")
        mp.setattr("livery.workshop._ci_context.ci_run", lambda: pr_deg_run)
        mp.setattr(
            "livery.extensions.coverage._union._moved_on", lambda *a, **kw: ("", "")
        )
        assert _union.combine_union(work, packages) == packages
        # Second identical run hits the unchanged-rollup skip branch on feat/deg.
        assert _union.combine_union(work, packages) == packages
    del macos_series

    # 7. combine_union fails loudly when rollup facts cannot be read, and handles
    #    record preload/batch read failures gracefully in _record.recorded callbacks.
    orig_rows = git.Series.rows

    def _fail_rows(self: git.Series, store: Any, **kw: Any) -> Any:
        if self.ref == series.ref:
            return git.Rows((), (), failed=True, reason="disk error")
        return orig_rows(self, store, **kw)

    assert (
        _record.put_record(
            work,
            main_run,
            leg=UBUNTU,
            fresh={base_a: ua, base_b: ub},
            rollups={"packages/base": rollup_base},
        )
        == ""
    )
    lazy_err = _record.recorded(work, leg=UBUNTU, base=_record.MAIN, rollups_only=True)
    with monkeypatch.context() as mp:
        mp.setattr(git.Series, "rows", _fail_rows)
        assert lazy_err.preload_rows is not None
        lazy_err.preload_rows([_record.row_name(base_a)])
        assert lazy_err.units == {}
        assert lazy_err.warm_facts(rollup_base.named.keys()) == "disk error"

    # Unparseable facts blob in preload_facts is ignored cleanly.
    def _corrupt_blob_rows(self: git.Series, store: Any, **kw: Any) -> Any:
        if self.ref == series.ref:
            fname = next(iter(rollup_base.named))
            return git.Rows((), (), blobs={_record.facts_file(fname): "{not-json"})
        return orig_rows(self, store, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(git.Series, "rows", _corrupt_blob_rows)
        assert lazy_err.warm_facts(rollup_base.named.keys()) == ""
        assert lazy_err.facts == {}

    # Unparseable facts during preload_rows leaves unit out when facts fail to load.
    with monkeypatch.context() as mp:
        real_read_facts = _record._read_facts
        mp.setattr(_record, "_read_facts", lambda *a, **kw: "facts failed")
        lazy_err.warm_rows([base_a])
        assert base_a not in lazy_err.units
        mp.setattr(_record, "_read_facts", real_read_facts)

    # Combine_union fails when warm_facts fails for a reused rollup.
    _clear_run_legs(work)
    pr_run = _ci_context.RunContext(
        "gitea",
        "205",
        "pull_request",
        "refs/pull/9/merge",
        head_ref="feat/err",
        head_sha=sha,
    )
    _stage_leg(
        work,
        pr_run,
        leg=UBUNTU,
        scope="affected",
        packages=("packages/top",),
        units={top_a: ut1, top_b: ut2},
        item_keys={base_a: "ka", base_b: "kb", top_a: "kt1", top_b: "kt2"},
    )
    from livery.workshop._shard import write_plan_meta

    write_plan_meta(work, pr_run.run_id, {UBUNTU: 1})
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: pr_run)
    monkeypatch.setattr(
        "livery.extensions.coverage._union._moved_on", lambda *a, **kw: ("", "")
    )
    orig_recorded = _record.recorded

    def _rec_with_bad_facts(root: Path, **kw: Any) -> _record.Record:
        rec = orig_recorded(root, **kw)
        if kw.get("base") == _record.MAIN and kw.get("leg") == UBUNTU:
            return _record.Record(
                rec.units,
                rec.skipped,
                kept=rec.kept,
                facts=rec.facts,
                held_facts=rec.held_facts,
                rollups=rec.rollups,
                held_rollups=rec.held_rollups,
                unread_rows=rec.unread_rows,
                preload_rows=rec.preload_rows,
                preload_facts=lambda _names: "boom facts",
            )
        return rec

    # Keep _DEFAULT_RECORDED identity so rollups_only path runs.
    monkeypatch.setattr(_union, "_DEFAULT_RECORDED", _rec_with_bad_facts)
    monkeypatch.setattr(_record, "recorded", _rec_with_bad_facts)
    with pytest.raises(Failed, match="boom facts"):
        _union.combine_union(work, packages)


def test_mains_rows_are_read_for_the_units_the_branch_has_no_row_of(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch's second run numbers its tests by its own rows, and reads no other."""
    skip_unless_installed("docs")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    packages = _packages(work)
    sha = git.head_sha(work)
    paths = {
        f"packages/{name}/tests/test_{letter}.py": f"packages/{name}/src/{name}/mod.py"
        for name in ("base", "top")
        for letter in ("a", "b")
    }
    units = {
        path: _item_unit(work, path, {mod: [1]}, closure=path, run_id="300", sha=sha)
        for path, mod in paths.items()
    }
    main_run = _ci_context.RunContext("gitea", "300", "push", "refs/heads/main")
    assert _record.put_record(work, main_run, leg=UBUNTU, fresh=units) == ""

    read: list[list[str]] = []
    numbered_like = _union._numbered_like

    def _seen(*args: Any, **named: Any) -> dict[str, _record.Unit]:
        found = numbered_like(*args, **named)
        if UBUNTU in args:
            read.append(sorted(found))
        return found

    monkeypatch.setattr(_union, "_numbered_like", _seen)
    monkeypatch.setattr(_union, "_moved_on", lambda *a, **kw: ("", ""))
    from livery.workshop._shard import write_plan_meta

    for run_id in ("301", "302"):
        _clear_run_legs(work)
        pr_run = _ci_context.RunContext(
            "gitea",
            run_id,
            "pull_request",
            "refs/pull/3/merge",
            head_ref="feat/twice",
            head_sha=sha,
        )
        _stage_leg(
            work,
            pr_run,
            leg=UBUNTU,
            scope="full",
            packages=tuple(pkg.path for pkg in packages),
            units=units,
            item_keys={path: path for path in units},
        )
        write_plan_meta(work, run_id, {UBUNTU: 1})
        monkeypatch.setattr(
            "livery.workshop._ci_context.ci_run", lambda run=pr_run: run
        )
        assert _union.combine_union(work, packages) == packages
    assert read == [sorted(units), []]


@pytest.mark.parametrize("was_on", [True, False])
def test_the_collector_is_left_as_it_was_after_a_union(was_on: bool) -> None:
    before = gc.isenabled()
    try:
        (gc.enable if was_on else gc.disable)()
        with pytest.raises(LookupError), _union._collector_paused():
            assert not gc.isenabled()
            raise LookupError
        assert gc.isenabled() is was_on
    finally:
        (gc.enable if before else gc.disable)()
