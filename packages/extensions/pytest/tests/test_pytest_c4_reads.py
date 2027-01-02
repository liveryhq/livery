"""Phase C4: [tests] reads, runner config invalidation, dirs, and dist closure."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery import git
from livery.extensions.pytest import _observer, _runner
from livery.workshop._footprint import ItemReadSet
from livery.workshop._proved import item_read_set_matches, shadow_select_items
from livery.workshop._sdk_host import bind_workshop_host
from livery.workshop_sdk import Package, ask, dir_listing_digest

_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _desk_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


# --- Transitive distribution dependency closure ------------------------------


def test_parse_requirement_name_skips_extras_and_normalizes() -> None:
    """Requirement parser strips specifiers, normalizes names, skips extras."""
    assert _observer._parse_requirement_name("Pluggy_Core>=1.5,<2") == "pluggy-core"
    assert (
        _observer._parse_requirement_name("colorama>=0.4; sys_platform == 'win32'")
        == "colorama"
    )
    assert _observer._parse_requirement_name("pkg[cli]>=1.0") == "pkg"
    assert _observer._parse_requirement_name("sphinx>=7; extra == 'docs'") == ""
    assert _observer._parse_requirement_name("ruff; extra=='dev'") == ""


def test_expand_dist_closure_follows_transitive_deps_and_handles_cycles() -> None:
    """Transitive dependencies of imported dists enter ItemReadSet.dists."""
    graph: dict[str, tuple[str, tuple[str, ...]]] = {
        "alpha": ("1.0.0", ("beta", "missing-opt")),
        "beta": ("2.0.0", ("gamma", "alpha")),
        "gamma": ("3.0.0", ()),
        "unrelated": ("9.0.0", ()),
    }
    expanded = _observer._expand_dist_closure(
        {"alpha": "1.0.0", "ghost": "0.1.0"}, graph
    )
    assert expanded == {
        "alpha": "1.0.0",
        "beta": "2.0.0",
        "gamma": "3.0.0",
        "ghost": "0.1.0",
    }

    # Changing transitive dep gamma invalidates the ItemReadSet.
    rs = ItemReadSet(files={}, dists=expanded)
    ok_same, _ = item_read_set_matches(
        rs,
        Path("."),
        installed_dists={
            "alpha": "1.0.0",
            "beta": "2.0.0",
            "gamma": "3.0.0",
            "ghost": "0.1.0",
        },
    )
    assert ok_same is True
    ok_moved, reason = item_read_set_matches(
        rs,
        Path("."),
        installed_dists={
            "alpha": "1.0.0",
            "beta": "2.0.0",
            "gamma": "3.1.0",
            "ghost": "0.1.0",
        },
    )
    assert ok_moved is False
    assert reason == "dist:gamma"


def test_threads_that_ask_together_read_the_installed_records_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One thread reads for all, and an entry without a name is left out."""

    class _FakeDist:
        def __init__(self, name: str, version: str, requires: list[str] | None) -> None:
            self.name = name
            self.version = version
            self.requires = requires
            self.files: list[str] = []

        def read_text(self, filename: str) -> str | None:
            return f"{self.name}_mod\nshared" if filename == "top_level.txt" else None

    calls = 0
    asking = threading.Barrier(4)

    def _fake_dists() -> list[_FakeDist]:
        nonlocal calls
        calls += 1
        # Long enough for the other threads to ask while this one reads.
        time.sleep(0.05)
        return [
            _FakeDist("", "0.0", None),
            _FakeDist(
                "Alpha_Pkg", "1.0", ["beta>=1", "alpha-pkg", "doc; extra == 'd'"]
            ),
            _FakeDist("beta", "2.0", None),
        ]

    def _ask(_n: int) -> object:
        asking.wait(timeout=30)
        return _observer._installed()

    monkeypatch.setattr(_observer, "_INSTALLED", None)
    monkeypatch.setattr("importlib.metadata.distributions", _fake_dists)
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(_ask, range(4)))
    found = _observer._installed()
    assert calls == 1
    assert all(answer is found for answer in answers)
    assert found.graph == {"alpha-pkg": ("1.0", ("beta",)), "beta": ("2.0", ())}
    assert found.by_top == {
        "Alpha_Pkg_mod": (("alpha-pkg", "1.0"),),
        "beta_mod": (("beta", "2.0"),),
        "shared": (("alpha-pkg", "1.0"), ("beta", "2.0")),
    }


def test_the_names_a_distribution_provides_are_the_standard_library_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same names as `packages_distributions`, from the records alone."""
    site = tmp_path / "lib" / "site"
    records = {
        "declares": ("RECORD", "private/__init__.py,,\n"),
        "infers": (
            "RECORD",
            "pkg/__init__.py,,\npkg/deep/mod.py,,\none.py,,\nfast.abi3.so,,\n"
            "hook.pth,,\n../../bin/tool,,\ninfers-1.0.dist-info/METADATA,,\n",
        ),
        "recordless": ("top_level.txt", "\n"),
    }
    for name, (file, text) in records.items():
        info = site / f"{name}-1.0.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Name: {name}\nVersion: 1.0\n", "utf-8")
        (info / file).write_text(text, "utf-8")
        for line in text.split():
            listed = site / line.partition(",")[0]
            listed.parent.mkdir(parents=True, exist_ok=True)
            listed.touch()
    (site / "declares-1.0.dist-info" / "top_level.txt").write_text(
        "told other\n", "utf-8"
    )
    monkeypatch.setattr(sys, "path", [str(site)])
    expected = {
        top: tuple((name, "1.0") for name in names)
        for top, names in importlib.metadata.packages_distributions().items()
    }
    assert {"told", "other", "pkg", "one"} <= set(expected)
    assert _observer._read_installed().by_top == expected


@pytest.mark.parametrize("unrecorded", [True, False])
def test_files_that_end_together_work_out_a_shared_answer_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unrecorded: bool
) -> None:
    asked: list[str] = []
    together = threading.Barrier(3)

    def _slow(kind: str) -> None:
        asked.append(kind)
        time.sleep(0.05)

    def _reads(_root: Path, _package: Package) -> tuple[str, ...]:
        _slow("reads")
        return ("data/*",)

    def _op(_root: Path, op: str, _payload: object) -> object:
        _slow(op)
        return "digest"

    monkeypatch.setattr(_runner, "_asked_test_reads", _reads)
    monkeypatch.setattr(_runner, "_host_unit_op", _op)
    package = Package(
        directory=tmp_path / "packages" / "demo",
        path="packages/demo",
        name="demo",
        depends=(),
    )
    extra: dict[str, tuple[str, ...]] = {}
    fallback: dict[str, str] = {}

    def _merge(_n: int) -> str:
        together.wait(timeout=30)
        raw = _observer.RawReads(
            files={},
            absent=(),
            dirs={},
            dists={},
            native_tools=(),
            unrecorded=unrecorded,
        )
        return _runner._merge_extra_reads(
            raw,
            tmp_path,
            "packages/demo/tests/test_a.py",
            package=package,
            fallback_cache=fallback,
            extra_cache=extra,
        ).fallback_fingerprint

    with ThreadPoolExecutor(3) as pool:
        # Each thread runs in the test's context, which binds the host.
        ends = [pool.submit(copy_context().run, _merge, n) for n in range(3)]
        digests = {end.result() for end in ends}
    assert asked == (["reads", "fallback-fp"] if unrecorded else ["reads"])
    assert digests == ({"digest"} if unrecorded else {""})


def test_collect_raw_reads_skips_closure_when_no_dists_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When imported tops map to no third-party dist, dists remains empty."""
    out = tmp_path / "obs"
    out.mkdir()
    item = tmp_path / "test_x.py"
    item.write_text("def test_x(): pass\n")
    (out / "proc-1-0.json").write_text(
        '{"dirs":[],"files":[],"imported-tops":["stdlib_only"],'
        '"lost-child-hook":false,"native-tools":[],"pid":1,"ppid":0,'
        '"spawned-python-children":0}'
    )
    raw = _observer.collect_raw_reads(out, tmp_path, "test_x.py")
    assert raw.dists == {}


# --- Runner configuration files and declared [tests] reads -------------------


def test_runner_config_reads_tracks_configs_and_ancestor_conftest(
    tmp_path: Path,
) -> None:
    """Runner config reads track pytest configs/conftests and piece-scope manifests."""
    (tmp_path / "pytest.toml").write_text("[pytest]\n")
    pkg_dir = tmp_path / "packages" / "demo"
    (pkg_dir / "tests" / "sub").mkdir(parents=True)
    (pkg_dir / "workshop.toml").write_text('name = "demo"\n')
    (pkg_dir / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    (pkg_dir / "tests" / "conftest.py").write_text("# fixture\n")
    pkg = Package(
        directory=pkg_dir,
        path="packages/demo",
        name="demo",
        depends=(),
    )

    present, absent = _runner.runner_config_reads(
        tmp_path, "packages/demo/tests/sub/test_a.py", package=pkg
    )
    assert "pytest.toml" in present
    assert "packages/demo/workshop.toml" not in present
    assert "packages/demo/pyproject.toml" not in present
    assert "packages/demo/tests/conftest.py" in present
    assert ".coveragerc" in absent
    assert "conftest.py" in absent
    assert "packages/demo/tests/sub/conftest.py" in absent

    pieces, piece_absent = _runner.runner_config_pieces(
        tmp_path,
        package=pkg,
    )
    assert ("packages/demo/workshop.toml", "depends") in pieces
    assert ("packages/demo/pyproject.toml", "dependency-names") in pieces
    assert "workshop.toml" in piece_absent

    # Creating a new ancestor conftest.py immediately invalidates the read-set.
    rs = ItemReadSet(files=present, absent=absent, pieces=pieces)
    assert item_read_set_matches(rs, tmp_path) == (True, "")
    (pkg_dir / "tests" / "sub" / "conftest.py").write_text("# new\n")
    assert item_read_set_matches(rs, tmp_path) == (
        False,
        "packages/demo/tests/sub/conftest.py",
    )


def test_declared_test_reads_handles_files_dirs_globs_and_absent(
    tmp_path: Path,
) -> None:
    """declared_test_reads covers literal files, dirs, globs, // root, and absent."""
    (tmp_path / "root.txt").write_text("root\n")
    pkg = tmp_path / "packages" / "demo"
    (pkg / "fixtures" / "nested").mkdir(parents=True)
    (pkg / "fixtures" / "a.txt").write_text("a\n")
    (pkg / "fixtures" / "nested" / "b.txt").write_text("b\n")
    (pkg / "fixtures" / "__pycache__").mkdir()
    (pkg / "fixtures" / "__pycache__" / "skip.pyc").write_bytes(b"x")
    (pkg / "dir_only").mkdir()
    (pkg / "dir_only" / "c.txt").write_text("c\n")
    (pkg / "dir_only" / "__pycache__").mkdir()
    (pkg / "dir_only" / "__pycache__" / "skip.pyc").write_bytes(b"x")
    (pkg / "dir_only" / "sub").mkdir()

    present, absent, dirs = _runner.declared_test_reads(
        tmp_path,
        "packages/demo",
        [
            "//root.txt",
            "fixtures/**",
            "dir_only",
            "missing.txt",
            "no_such_dir/*.json",
            "*.missing",
        ],
    )
    assert "root.txt" in present
    assert "packages/demo/fixtures/a.txt" in present
    assert "packages/demo/fixtures/nested/b.txt" in present
    assert "packages/demo/dir_only/c.txt" in present
    assert all("__pycache__" not in p for p in present)
    assert "packages/demo/fixtures" in dirs
    assert "packages/demo/fixtures/nested" in dirs
    assert "packages/demo/dir_only" in dirs
    assert "packages/demo/missing.txt" in absent
    assert "packages/demo/no_such_dir" in absent

    # Adding a new file matching fixtures/** invalidates via dir digest.
    rs = ItemReadSet(files=present, absent=absent, dirs=dirs)
    assert item_read_set_matches(rs, tmp_path) == (True, "")
    (pkg / "fixtures" / "new.txt").write_text("new\n")
    ok, reason = item_read_set_matches(rs, tmp_path)
    assert ok is False
    assert reason == "packages/demo/fixtures"


def test_declared_test_reads_handles_py311_dir_only_doublestar_glob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trailing /** globs still hash nested files when Path.glob yields dirs alone."""
    pkg = tmp_path / "packages" / "demo"
    (pkg / "fixtures" / "nested").mkdir(parents=True)
    (pkg / "fixtures" / "a.txt").write_text("a\n")
    (pkg / "fixtures" / "nested" / "b.txt").write_text("b\n")

    real_glob = Path.glob

    def _py311_glob(self: Path, pattern: str) -> object:
        results = list(real_glob(self, pattern))
        if pattern.endswith("/**") or pattern == "**":
            return iter(p for p in results if p.is_dir())
        return iter(results)

    monkeypatch.setattr(Path, "glob", _py311_glob)
    present, absent, dirs = _runner.declared_test_reads(
        tmp_path, "packages/demo", ["fixtures/**"]
    )
    assert "packages/demo/fixtures/a.txt" in present
    assert "packages/demo/fixtures/nested/b.txt" in present
    assert "packages/demo/fixtures" in dirs
    assert "packages/demo/fixtures/nested" in dirs
    assert absent == ()


def test_package_for_item_picks_longest_prefix_and_handles_root_items(
    tmp_path: Path,
) -> None:
    """_package_for_item resolves nested package prefixes and returns None at root."""
    outer = Package(tmp_path / "packages" / "a", "packages/a", "a", ())
    inner = Package(tmp_path / "packages" / "a" / "b", "packages/a/b", "ab", ())
    assert _runner._package_for_item(
        "packages/a/b/tests/test_x.py", (outer, inner)
    ) == (inner)
    assert _runner._package_for_item("packages/a/tests/test_x.py", (outer, inner)) == (
        outer
    )
    assert _runner._package_for_item("tests/test_root.py", (outer, inner)) is None


def test_run_items_tolerates_invalid_packages_directory(tmp_path: Path) -> None:
    """A malformed packages/ directory falls back gracefully to no declared reads."""
    (tmp_path / "workshop.toml").write_text("[workspace]\n")
    (tmp_path / "packages" / "broken").mkdir(parents=True)
    # Missing workshop.toml under packages/broken triggers ValueError.
    test_file = tmp_path / "test_ok.py"
    test_file.write_text("def test_ok():\n    assert True\n")
    outcomes = _runner.run_items(tmp_path, ["test_ok.py"], max_workers=1)
    assert len(outcomes) == 1
    assert outcomes[0].verdict == "green"


# --- C4 Acceptance: scratch workspace reading a file through git -------------


def test_git_read_escapes_without_declaration_and_selects_with_tests_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test reading a file through git selects iff declared in [tests] reads."""
    for marker in ("CI", "GITHUB_ACTIONS", "GITEA_ACTIONS", "GITLAB_CI"):
        monkeypatch.delenv(marker, raising=False)
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")
    repo = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(bare), str(repo))

    (repo / "workshop.toml").write_text("[workspace]\n")
    (repo / "pytest.toml").write_text("[pytest]\n")
    pkg = repo / "packages" / "demo"
    (pkg / "fixtures").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (pkg / "fixtures" / "banner.txt").write_text("v1\n")
    item_rel = "packages/demo/tests/test_git_banner.py"
    (repo / item_rel).write_text(
        "import subprocess\n"
        "from pathlib import Path\n\n"
        "def test_banner_is_v1():\n"
        "    out = subprocess.check_output(\n"
        '        ["git", "show", "HEAD:packages/demo/fixtures/banner.txt"],\n'
        f"        cwd={str(repo)!r},\n"
        "        text=True,\n"
        "    ).strip()\n"
        '    assert out == "v1"\n'
    )
    # 1. Without [tests] reads: hook sees git in native_tools, NOT banner.txt.
    (pkg / "workshop.toml").write_text('name = "acme-demo"\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed without declared reads")
    _git(repo, "push", "-q", "-u", "origin", "main")

    store = _desk_store(repo)
    outcomes1 = _runner.run_items(
        repo, [item_rel], max_workers=1, record=True, local=True, store=store
    )
    assert outcomes1[0].verdict == "green"
    assert outcomes1[0].read_set is not None
    assert "git" in outcomes1[0].read_set.native_tools
    assert "packages/demo/fixtures/banner.txt" not in outcomes1[0].read_set.files

    # Edit & commit banner.txt -> without [tests] reads, selection misses it (escape)!
    (pkg / "fixtures" / "banner.txt").write_text("v2\n")
    _git(repo, "add", "packages/demo/fixtures/banner.txt")
    _git(repo, "commit", "-q", "-m", "change banner to v2")
    sel_undeclared, why = shadow_select_items(
        repo, [item_rel], step="test.pytest", store=store
    )
    assert why == ""
    assert sel_undeclared.skipped == (item_rel,)
    # Confirm a full run actually fails (escape confirmed!).
    escape_run = _runner.run_items(repo, [item_rel], max_workers=1)
    assert escape_run[0].verdict == "red"

    # 2. Restore v1 and declare [tests] reads = ["fixtures/banner.txt"]!
    (pkg / "fixtures" / "banner.txt").write_text("v1\n")
    (pkg / "workshop.toml").write_text(
        'name = "acme-demo"\n\n[tests]\nreads = ["fixtures/banner.txt"]\n'
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "declare [tests] reads")

    # The next run is another step's, which has a host of its own.
    with bind_workshop_host(repo):
        outcomes2 = _runner.run_items(
            repo, [item_rel], max_workers=1, record=True, local=True, store=store
        )
    assert outcomes2[0].verdict == "green"
    assert outcomes2[0].read_set is not None
    assert "packages/demo/fixtures/banner.txt" in outcomes2[0].read_set.files

    # Unchanged tree -> proved!
    sel_clean, _ = shadow_select_items(
        repo, [item_rel], step="test.pytest", store=store
    )
    assert sel_clean.skipped == (item_rel,)

    # Now edit & commit banner.txt -> declared read immediately selects the item!
    (pkg / "fixtures" / "banner.txt").write_text("v2\n")
    _git(repo, "add", "packages/demo/fixtures/banner.txt")
    _git(repo, "commit", "-q", "-m", "change banner to v2 with declared reads")
    sel_declared, _ = shadow_select_items(
        repo, [item_rel], step="test.pytest", store=store
    )
    assert sel_declared.selected == (item_rel,)
    assert sel_declared.reasons[item_rel] == "packages/demo/fixtures/banner.txt"


def test_extension_test_reads_handles_missing_contract_empty_and_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.pytest import _runner
    from livery.workshop_sdk import Package

    pkg = Package(
        path="packages/demo",
        directory=tmp_path / "packages" / "demo",
        name="demo",
        depends=(),
        extensions=(),
    )
    # Missing workshop.toml -> empty.
    assert _runner._extension_test_reads(tmp_path, pkg) == ()  # pyright: ignore[reportPrivateUsage]

    (tmp_path / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    # Empty providers -> empty.
    monkeypatch.setattr(_runner, "ask", lambda _r, _q: ())
    assert _runner._extension_test_reads(tmp_path, pkg) == ()  # pyright: ignore[reportPrivateUsage]

    # Multiple providers deduplicate overlapping patterns in order.
    monkeypatch.setattr(
        _runner,
        "ask",
        lambda _r, _q: (
            lambda _root, _pkg: ("//a.hpp", "//b.hpp"),
            lambda _root, _pkg: ("//b.hpp", "//c.hpp"),
        ),
    )
    assert _runner._extension_test_reads(tmp_path, pkg) == (  # pyright: ignore[reportPrivateUsage]
        "//a.hpp",
        "//b.hpp",
        "//c.hpp",
    )


def test_a_run_asks_for_a_package_s_extra_reads_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two items of one package share its patterns, and another package asks anew."""
    (tmp_path / "workshop.toml").write_text("[workspace]\n")
    (tmp_path / "pytest.toml").write_text("[pytest]\n")
    items: list[str] = []
    for member, names in (("one", ("test_a", "test_b")), ("two", ("test_c",))):
        tests = tmp_path / "packages" / member / "tests"
        tests.mkdir(parents=True)
        (tests.parent / "workshop.toml").write_text(f'name = "acme-{member}"\n')
        (tests.parent / "input.txt").write_text(member)
        for name in names:
            (tests / f"{name}.py").write_text("def test_it():\n    pass\n")
            items.append(f"packages/{member}/tests/{name}.py")
    asked: list[str] = []

    def given(_root: Path, package: Package) -> tuple[str, ...]:
        asked.append(package.path)
        return (f"//{package.path}/input.txt",)

    def answering(root: Path, query: object) -> object:
        if query is _runner.EXTRA_TEST_READS:
            return (given,)
        return ask(root, query)  # type: ignore[arg-type]

    monkeypatch.setattr(_runner, "ask", answering)
    outcomes = _runner.run_items(tmp_path, items, max_workers=1)

    assert [outcome.verdict for outcome in outcomes] == ["green"] * 3
    assert sorted(asked) == ["packages/one", "packages/two"]
    for outcome in outcomes:
        package = outcome.item.split("/tests/")[0]
        assert outcome.read_set is not None
        assert f"{package}/input.txt" in outcome.read_set.files


@pytest.mark.parametrize("contract", [True, False])
def test_a_result_names_the_builder_of_a_built_file_and_not_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contract: bool
) -> None:
    """A checkout that never built the module still matches, until the tool changes."""
    lock = '[tools.rust]\nversion = "{}"\n'
    (tmp_path / "toolroom.lock").write_text(
        "schema = 1\nhosts = []\n\n" + lock.format("1.0.0"), encoding="utf-8"
    )
    (tmp_path / "pytest.toml").write_text("[pytest]\n")
    if contract:
        (tmp_path / "workshop.toml").write_text("[workspace]\n")
    source = tmp_path / "packages" / "demo" / "src"
    source.mkdir(parents=True)
    (source / "kept.so").write_bytes(b"tracked")
    (source / "lib.rs").write_text("// source\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "start")
    unbuilt_listing = dir_listing_digest(tmp_path, "packages/demo/src")
    for name in ("_native.so", "stray.so"):
        (source / name).write_bytes(name.encode())
    assert dir_listing_digest(tmp_path, "packages/demo/src") == unbuilt_listing

    package = Package(tmp_path / "packages" / "demo", "packages/demo", "demo", ())

    def built(_root: Path, member: Package) -> dict[str, tuple[str, ...]]:
        return {
            f"{member.path}/src/{name}": ("rust",)
            for name in ("_native.so", "kept.so", "unread.so")
        }

    def answering(root: Path, query: object) -> object:
        if query is _runner.BUILT_TEST_FILES:
            return (built,)
        return ()

    monkeypatch.setattr(_runner, "ask", answering)
    names = ("_native.so", "kept.so", "lib.rs", "stray.so")
    raw = _observer.RawReads(
        files={
            f"packages/demo/src/{name}": _runner._file_sha256(source / name)
            for name in names
        },
        absent=(),
        dirs={"packages/demo/src": unbuilt_listing},
        dists={},
        native_tools=("sh",),
        unrecorded=False,
    )
    item = "packages/demo/tests/test_a.py"
    read_set = _runner._merge_extra_reads(raw, tmp_path, item, package=package)
    recorded = {name for name in names if f"packages/demo/src/{name}" in read_set.files}
    if not contract:
        assert recorded == set(names)
        assert read_set.native_tools == ("sh",)
        return
    # No provider answers for the stray module, and git holds the kept one.
    assert recorded == {"kept.so", "lib.rs", "stray.so"}
    assert read_set.native_tools == ("rust", "sh")
    assert read_set.native_tool_versions == {"rust": "1.0.0"}

    (source / "_native.so").unlink()
    assert item_read_set_matches(read_set, tmp_path) == (True, "")
    (tmp_path / "toolroom.lock").write_text(
        "schema = 1\nhosts = []\n\n" + lock.format("1.1.0"), encoding="utf-8"
    )
    assert item_read_set_matches(read_set, tmp_path) == (False, "tool:rust")


def test_native_tool_versions_recorded_merged_and_invalidated_on_lock_bump(
    tmp_path: Path,
) -> None:
    """_merge_extra_reads and _union_read_sets pin toolroom.lock tool versions."""
    (tmp_path / "pytest.toml").write_text("[pytest]\n")
    (tmp_path / "toolroom.lock").write_text(
        "schema = 1\nhosts = []\n\n"
        '[tools.node]\nversion = "24.1.0"\n\n'
        '[tools.git]\nversion = "2.48.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "test_node.py").write_text("def test_ok(): pass\n")
    raw_node = _observer.RawReads(
        files={"test_node.py": _runner._file_sha256(tmp_path / "test_node.py")},
        absent=(),
        dirs={},
        dists={},
        native_tools=("node", "sh"),
        unrecorded=False,
    )
    raw_git = _observer.RawReads(
        files={"test_node.py": _runner._file_sha256(tmp_path / "test_node.py")},
        absent=(),
        dirs={},
        dists={},
        native_tools=("git",),
        unrecorded=False,
    )
    rs_node = _runner._merge_extra_reads(raw_node, tmp_path, "test_node.py")
    rs_git = _runner._merge_extra_reads(raw_git, tmp_path, "test_node.py")
    assert rs_node.native_tool_versions == {"node": "24.1.0"}
    assert rs_git.native_tool_versions == {"git": "2.48.0"}

    merged = _runner._union_read_sets([rs_node, rs_git])
    assert merged.native_tools == ("git", "node", "sh")
    assert merged.native_tool_versions == {"git": "2.48.0", "node": "24.1.0"}
    assert item_read_set_matches(rs_node, tmp_path) == (True, "")
    assert item_read_set_matches(rs_git, tmp_path) == (True, "")

    # Bumping node invalidates only the node-spawning read-set, not the git one.
    (tmp_path / "toolroom.lock").write_text(
        "schema = 1\nhosts = []\n\n"
        '[tools.node]\nversion = "24.2.0"\n\n'
        '[tools.git]\nversion = "2.48.0"\n',
        encoding="utf-8",
    )
    assert item_read_set_matches(rs_node, tmp_path) == (False, "tool:node")
    assert item_read_set_matches(rs_git, tmp_path) == (True, "")


def test_runner_config_pieces_and_run_items_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover missing manifests, subtarget stripping, and package_roots fallbacks."""
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\nextensions = []\n', encoding="utf-8"
    )
    pkg_dir = tmp_path / "packages" / "a"
    (pkg_dir / "tests").mkdir(parents=True)
    (pkg_dir / "workshop.toml").write_text('name = "a"\n')
    (pkg_dir / "tests" / "test_ok.py").write_text("def test_ok(): pass\n")
    bare_dir = tmp_path / "packages" / "bare"
    bare_dir.mkdir(parents=True)
    dep_dir = tmp_path / "packages" / "dep"
    dep_dir.mkdir(parents=True)
    (dep_dir / "pyproject.toml").write_text('[project]\nname = "dep"\n')
    dep_no_py_dir = tmp_path / "packages" / "dep_no_py"
    dep_no_py_dir.mkdir(parents=True)
    (dep_no_py_dir / "workshop.toml").write_text('name = "dep-no-py"\n')

    bare_pkg = Package(bare_dir, "packages/bare", "bare", ())
    dep_pkg = Package(dep_dir, "packages/dep", "dep", ())
    dep_no_py_pkg = Package(dep_no_py_dir, "packages/dep_no_py", "dep-no-py", ())
    pieces, absent = _runner.runner_config_pieces(
        tmp_path,
        package=bare_pkg,
        reached_packages=(dep_pkg, dep_no_py_pkg),
    )
    assert "packages/bare/workshop.toml" in absent
    assert "packages/bare/pyproject.toml" in absent
    assert ("packages/dep/pyproject.toml", "dependency-names") in pieces
    assert ("packages/dep_no_py/workshop.toml", "depends") in pieces
    assert all(path != "packages/dep/workshop.toml" for path, _ in pieces)

    # _run_one_item without precomputed_sys_paths leaves observer.json without the key.
    import subprocess

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: type(
            "R", (), {"returncode": 5, "stdout": "", "stderr": ""}
        )(),
    )
    res = _runner._run_one_item(  # pyright: ignore[reportPrivateUsage]
        tmp_path,
        "packages/a/tests/test_ok.py",
        tmp_path / "scratch",
        base_args=(),
        base_env={},
        python_exe="python",
        on_start=None,
        precomputed_sys_paths=None,
    )
    assert res.collected is False

    # run_items handles package_roots/package_directories errors and subtarget nodes.
    pkg_a = Package(pkg_dir, "packages/a", "a", ())
    monkeypatch.setattr(_runner, "_discover_suites", lambda _r: (pkg_a,))
    monkeypatch.setattr(
        _runner, "package_roots", lambda _r: (_ for _ in ()).throw(ValueError("bad"))
    )
    monkeypatch.setattr(
        _runner,
        "package_directories",
        lambda _r: (_ for _ in ()).throw(OSError("bad")),
    )

    monkeypatch.setattr(_runner, "harness_packages", lambda _r: frozenset())
    monkeypatch.setattr(
        _runner, "tested_packages", lambda _r, _starts: {"packages/a": ()}
    )
    monkeypatch.setattr(_runner, "ensure_pth", lambda: None)
    monkeypatch.setattr(
        _runner,
        "_run_one_item",
        lambda _r, item, *_a, **_kw: _runner.ItemOutcome(
            item=item,
            code=0,
            collected=True,
            verdict="green",
            stdout="",
            stderr="",
            read_set=ItemReadSet(),
            duration=0.0,
        ),
    )
    outcomes = _runner.run_items(
        tmp_path, ["packages/a/tests/test_ok.py"], max_workers=1, record=False
    )
    assert [o.verdict for o in outcomes] == ["green"]


#: A program that frees one cycle and leaves another; each says when it is freed.
_LEAVES_A_CYCLE = """
import gc
import os


class Cycle:
    def __init__(self, name):
        self.name = name
        self.own = self

    def __del__(self, write=os.write):
        write(1, self.name)


Cycle(b"searched ")
gc.collect()
Cycle(b"left ")
"""


def test_an_observed_process_ends_without_searching_what_it_leaves(
    tmp_path: Path,
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    config = tmp_path / "observer.json"
    # The process also reports to the run this test is in, where there is one.
    outer = os.environ.get(_observer.OBSERVER_VARIABLE, "")
    config.write_text(
        json.dumps(
            {"item": "a.py", "out": str(out), "root": str(tmp_path), "outer": outer}
        ),
        "utf-8",
    )
    done = subprocess.run(
        [sys.executable, "-c", _LEAVES_A_CYCLE],
        env={**os.environ, _observer.OBSERVER_VARIABLE: str(config)},
        capture_output=True,
        text=True,
    )
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout == "searched "
    # What it read is on disk all the same.
    assert len(list(out.glob("proc-*.json"))) == 1


def test_a_released_member_s_test_file_imports_its_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    started: list[str] = []

    def _run(*_args: object, env: dict[str, str], **_options: object) -> object:
        started.append(env.get("PYTHONPATH", ""))
        return type("R", (), {"returncode": 5, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(subprocess, "run", _run)
    directory = tmp_path / "packages" / "codec"
    for used_from_release in (False, True):
        _runner._run_one_item(  # pyright: ignore[reportPrivateUsage]
            tmp_path,
            "packages/codec/tests/test_ok.py",
            tmp_path / f"scratch-{used_from_release}",
            base_args=(),
            base_env={},
            python_exe="python",
            on_start=None,
            package=Package(
                directory,
                "packages/codec",
                "codec",
                (),
                use_release=used_from_release,
            ),
        )
    assert started == ["", str(directory / "src")]
