"""Per-item runner scheduling, internals, Perfetto fragments, and cleanup."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.pytest import _observer, _runner
from livery.workshop._footprint import ItemReadSet, dir_listing_digest
from livery.workshop_sdk import RunContext

# --- 6. Unmeasured files start before the longest ----------------------------


def test_a_file_with_no_duration_starts_before_the_longest(tmp_path: Path) -> None:
    """Files missing from durations start before measured files, then longest first."""
    items = [
        "tests/test_fast.py",
        "tests/test_slow.py",
        "tests/test_unmeasured_b.py",
        "tests/test_medium.py",
        "tests/test_unmeasured_a.py",
    ]
    durations = {
        "tests/test_fast.py": 0.5,
        "tests/test_medium.py": 5.0,
        "tests/test_slow.py": 42.0,
    }
    ordered = _runner.order_items(items, durations)
    assert ordered == (
        "tests/test_unmeasured_a.py",
        "tests/test_unmeasured_b.py",
        "tests/test_slow.py",
        "tests/test_medium.py",
        "tests/test_fast.py",
    )

    # Verify actual launch order through run_items with max_workers=1.
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    for rel in ("tests/test_fast.py", "tests/test_slow.py", "tests/test_new.py"):
        (root / rel).write_text("def test_ok() -> None:\n    assert True\n")
    launched: list[str] = []
    outcomes = _runner.run_items(
        root,
        ["tests/test_fast.py", "tests/test_slow.py", "tests/test_new.py"],
        pytest_args=("-o", "addopts="),
        durations={"tests/test_fast.py": 1.0, "tests/test_slow.py": 20.0},
        max_workers=1,
        on_start=launched.append,
    )
    assert launched == [
        "tests/test_new.py",
        "tests/test_slow.py",
        "tests/test_fast.py",
    ]
    assert all(o.verdict == "green" for o in outcomes)


def test_observer_and_runner_internals_cover_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-process unit tests covering observer, path, and runner edge branches."""
    # ensure_pth: creates new file, then reuses unchanged file.
    site_dir = tmp_path / "site"
    pth = _observer.ensure_pth(site_dir)
    assert pth.is_file() and _observer.OBSERVER_VARIABLE in pth.read_text()
    assert _observer.ensure_pth(site_dir) == pth

    # _strip_windows_prefix UNC + regular + plain.
    assert _observer._strip_windows_prefix(r"\\?\UNC\srv\share\a") == r"\\srv\share\a"
    assert _observer._strip_windows_prefix(r"\\?\C:\a") == r"C:\a"
    assert _observer._strip_windows_prefix("/plain") == "/plain"

    # normalize_repo_path edge cases: empty, win '..', root, real_case.
    win_root = Path(r"C:\Work\Repo")
    assert _observer.normalize_repo_path("", win_root) is None
    assert (
        _observer.normalize_repo_path(
            r"C:\Work\Repo\sub\.\dir\..\file.py", win_root, windows=True
        )
        == "sub/file.py"
    )
    if os.name != "nt":
        assert (
            _observer.normalize_repo_path(
                r"sub\.\dir\..\file.py", win_root, windows=True
            )
            == "sub/file.py"
        )
    assert (
        _observer.normalize_repo_path(r"C:\Work\Repo", win_root, windows=True) is None
    )
    assert (
        _observer.normalize_repo_path(
            r"C:\Work\Repo", win_root, windows=True, allow_root=True
        )
        == "."
    )
    assert (
        _observer.normalize_repo_path(r"C:\..\Work\Repo\a.py", win_root, windows=True)
        == "a.py"
    )
    assert _observer.normalize_repo_path(r"C:\Work", win_root, windows=True) is None

    # Exercise _is_pytest_config_search() returning True from a synthetic frame.
    ns: dict[str, object] = {"check": _observer._is_pytest_config_search}
    exec(
        compile(
            "def _inner():\n    return check()\ndef _probe():\n    return _inner()\n",
            "/_pytest/config/findpaths.py",
            "exec",
        ),
        ns,
    )
    probe = ns["_probe"]
    assert callable(probe) and probe() is True

    # Exercise _is_importlib_path_cache() returning True from a synthetic frame.
    imp_ns: dict[str, object] = {"check": _observer._is_importlib_path_cache}
    exec(
        compile(
            "def _inner():\n    return check()\n"
            "def _fill_cache():\n    return _inner()\n",
            "<frozen importlib._bootstrap_external>",
            "exec",
        ),
        imp_ns,
    )
    imp_probe = imp_ns["_fill_cache"]
    assert callable(imp_probe) and imp_probe() is True

    meta_ns: dict[str, object] = {"check": _observer._is_importlib_path_cache}
    exec(
        compile(
            "def _inner():\n    return check()\ndef children():\n    return _inner()\n",
            "/usr/lib/python3.14/importlib/metadata/__init__.py",
            "exec",
        ),
        meta_ns,
    )
    meta_probe = meta_ns["children"]
    assert callable(meta_probe) and meta_probe() is True

    pytest_ns: dict[str, object] = {"check": _observer._is_importlib_path_cache}
    exec(
        compile(
            "def _inner():\n    return check()\ndef scandir():\n    return _inner()\n",
            "/venv/lib/python3.14/site-packages/_pytest/pathlib.py",
            "exec",
        ),
        pytest_ns,
    )
    pytest_probe = pytest_ns["scandir"]
    assert callable(pytest_probe) and pytest_probe() is True

    # Windows backslash paths for importlib.metadata, _pytest.pathlib, and
    # coverage.files.actual_path (which walks ancestor dirs via os.listdir).
    for fn_name, win_path in (
        ("children", r"C:\Python314\Lib\importlib\metadata\__init__.py"),
        ("scandir", r"C:\venv\Lib\site-packages\_pytest\pathlib.py"),
        ("actual_path", r"C:\venv\Lib\site-packages\coverage\files.py"),
    ):
        win_ns: dict[str, object] = {"check": _observer._is_importlib_path_cache}
        exec(
            compile(
                f"def _inner():\n    return check()\n"
                f"def {fn_name}():\n    return _inner()\n",
                win_path,
                "exec",
            ),
            win_ns,
        )
        win_probe = win_ns[fn_name]
        assert callable(win_probe) and win_probe() is True

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    monkeypatch.chdir(repo)
    assert (
        _observer.normalize_repo_path(
            "src/missing_dir/file.py", repo, real_case=lambda p: p
        )
        == "src/missing_dir/file.py"
    )
    assert (
        _observer.normalize_repo_path("src/missing_dir/../file.py", repo)
        == "src/file.py"
    )
    assert _observer.normalize_repo_path(repo, repo, allow_root=True) == "."
    assert _observer.normalize_repo_path(repo, repo, allow_root=False) is None
    anchor = Path(repo.resolve().anchor)
    assert _observer.normalize_repo_path(anchor, repo) is None
    nonexistent = anchor / "nonexistent_top_abc_xyz"
    assert _observer._resolve_with_junctions(nonexistent) == nonexistent

    # _is_python_executable, _executable_exists, _env_has_observer.
    assert _observer._is_python_executable(sys.executable)
    assert _observer._is_python_executable("python3.exe")
    assert not _observer._is_python_executable("/nonexistent/not_py_bin")
    assert _observer._executable_exists(sys.executable)
    assert _observer._executable_exists("git")
    assert not _observer._executable_exists("/no/such/binary/at/all")
    assert _observer._env_has_observer(None) is True
    assert _observer._env_has_observer({b"LIVERY_OBSERVER": b"x"}) is True
    assert _observer._env_has_observer({"OTHER": "1"}) is False

    # In-process _ProcessObserver exercising audit/open/listdir/popen/flush.
    out_dir = tmp_path / "obs_out"
    out_dir.mkdir()
    (repo / "src" / "a.py").write_text("x = 1\n")
    (repo / "pyproject.toml").write_text("[project]\n")
    obs = _observer._ProcessObserver(repo, out_dir)
    obs.write_alive()
    # Busy guard skips re-entrant audit events.
    _observer._LOCAL.busy = True
    obs.audit("open", (str(repo / "src" / "a.py"), "r", 0))
    _observer._LOCAL.busy = False
    assert not obs.files
    # Regular open, write-only skip, non-path skip, empty/synthetic skip,
    # os.open (mode=None) dir_fd/flags handling, dedupe, and config search skip.
    obs.audit("open", (123, "r", 0))
    obs.audit("open", ("", "r", 0))
    obs.audit("open", ("<unknown>", "r", 0))
    obs.audit("open", (str(repo / "src" / "a.py"), "w", 0))
    obs.audit("open", ("00", None, os.O_RDONLY))
    obs.audit("open", (str(repo / "src" / "a.py"), None, os.O_WRONLY))
    obs.audit("open", (str(repo / "src" / "a.py"), None, os.O_RDWR | os.O_CREAT))
    obs.audit("open", (str(repo / "src" / "a.py"), "r", 0))
    obs.audit("open", (str(repo / "src" / "a.py"), "r", 0))
    obs.audit("open", ("src/a.py", "r", 0))
    obs.audit("open", (str(repo / "src" / ".." / "src" / "a.py"), "r", 0))
    obs.audit("open", (str(repo), "r", 0))
    obs.audit("open", (str(tmp_path / "outside.txt"), "r", 0))
    with monkeypatch.context() as mp:
        mp.setattr(_observer, "_is_pytest_config_search", lambda: True)
        obs.audit("open", (str(repo / "pyproject.toml"), "r", 0))
    obs.audit("open", (str(repo / "pyproject.toml"), "r", 0))
    assert "00" not in obs.files
    assert "pyproject.toml" in obs.files
    # listdir: None (cwd), empty, non-path, importlib skip, dedupe, outside, inside.
    obs.audit("os.listdir", (None,))
    obs.audit("os.listdir", ("",))
    obs.audit("os.scandir", (123,))
    with monkeypatch.context() as mp:
        mp.setattr(_observer, "_is_importlib_path_cache", lambda: True)
        obs.audit("os.listdir", (str(repo / "src"),))
    assert "src" not in obs.dirs
    obs.audit("os.listdir", (str(tmp_path),))
    obs.audit("os.listdir", (str(repo / "src"),))
    obs.audit("os.listdir", (str(repo / "src"),))
    assert "src" in obs.dirs
    # write_alive suppresses OSError when out_dir is missing.
    _observer._ProcessObserver(repo, tmp_path / "no_such_obs_dir").write_alive()
    # popen: executable str, list argv, quoted str argv, unquoted str argv, empty,
    # missing python, real python (env ok & env stripped), native tool, unknown event.
    obs.audit("subprocess.Popen", (None, [], None, None))
    obs.audit("subprocess.Popen", (None, "", None, None))
    obs.audit("subprocess.Popen", (None, [123], None, None))
    obs.audit("subprocess.Popen", (None, [sys.executable, "-c", "pass"], None, None))
    obs.audit("subprocess.Popen", (sys.executable, None, None, {"PATH": ""}))
    obs.audit("subprocess.Popen", ("/no/such/python3", None, None, None))
    obs.audit("subprocess.Popen", (None, '"git.exe" status', None, None))
    obs.audit("subprocess.Popen", (None, "uv --version", None, None))
    obs.audit("other.event", ())
    assert "src/a.py" in obs.files
    assert "src" in obs.dirs and "." in obs.dirs
    assert "git" in obs.native_tools and "uv" in obs.native_tools
    assert obs.spawned_python_children == 2 and obs.lost_child_hook is True
    # Flush with a synthetic first-party module + corrupt/missing trace edge cases.
    from types import ModuleType

    fake_mod = ModuleType("fake_first_party")
    fake_mod.__file__ = str(repo / "src" / "a.py")
    monkeypatch.setitem(sys.modules, "fake_first_party", fake_mod)
    obs.flush()
    monkeypatch.delitem(sys.modules, "fake_first_party", raising=False)
    (out_dir / "proc-bad-0.json").write_text("{bad", encoding="utf-8")
    (out_dir / "proc-list-0.json").write_text("[]", encoding="utf-8")
    (out_dir / "proc-0-0.json").write_text(
        json.dumps({"pid": 0, "ppid": 0, "files": ["src"], "dists": None}),
        encoding="utf-8",
    )
    (out_dir / "alive-bad-x.flag").write_text("1", encoding="utf-8")
    raw = _observer.collect_raw_reads(out_dir, repo, "src/a.py")
    assert raw.unrecorded is True
    assert "src/a.py" in raw.files
    assert dir_listing_digest(repo, "nonexistent_dir") == "missing"
    before_root = dir_listing_digest(repo, ".")
    (repo / ".coverage.host.123").write_text("x", encoding="utf-8")
    (repo / "fm-profile-check.json").write_text("{}", encoding="utf-8")
    (repo / "fm-profile.json").write_text("{}", encoding="utf-8")
    (repo / "fm-profile.d").mkdir()
    (repo / "fm-gate.json").write_text("{}", encoding="utf-8")
    (repo / ".ruff_cache").mkdir()
    (repo / ".mypy_cache").mkdir()
    (repo / "htmlcov").mkdir()
    (repo / ".DS_Store").write_text("x", encoding="utf-8")
    assert dir_listing_digest(repo, ".") == before_root
    assert _observer._is_ignored_relative(".ruff_cache/x") is True
    assert _observer._is_ignored_relative("fm-profile.json") is True
    assert _observer._is_ignored_relative("fm-gate.json") is True

    # Windows venv launcher shim: child registers with intermediate launcher PPID.
    shim_dir = tmp_path / "shim_out"
    shim_dir.mkdir()
    (shim_dir / "proc-1000-500.json").write_text(
        json.dumps(
            {
                "pid": 1000,
                "ppid": 500,
                "files": ["src/a.py"],
                "dirs": [],
                "dists": {},
                "native-tools": [],
                "lost-child-hook": False,
                "spawned-python-children": 1,
            }
        ),
        encoding="utf-8",
    )
    (shim_dir / "alive-1000-500.flag").write_text("1", encoding="utf-8")
    (shim_dir / "alive-3000-2000.flag").write_text("1", encoding="utf-8")
    (shim_dir / "proc-3000-2000.json").write_text(
        json.dumps(
            {
                "pid": 3000,
                "ppid": 2000,
                "files": [],
                "dirs": [],
                "dists": {},
                "native-tools": [],
                "lost-child-hook": False,
                "spawned-python-children": 0,
            }
        ),
        encoding="utf-8",
    )
    shim_raw = _observer.collect_raw_reads(shim_dir, repo, "src/a.py")
    assert shim_raw.unrecorded is False

    # _dist_versions_by_top: dedupes names, skips missing packages, caches result.
    import importlib.metadata as _im

    with monkeypatch.context() as mp:
        mp.setattr(_observer, "_DIST_CACHE", None)
        mp.setattr(
            _im,
            "packages_distributions",
            lambda: {
                "dup_mod": ["My_Pkg", "my-pkg"],
                "ghost_mod": ["ghost-pkg"],
                "shared_mod": ["My_Pkg"],
            },
        )

        def _fake_version(name: str) -> str:
            if name == "ghost-pkg":
                raise _im.PackageNotFoundError(name)
            return "1.2.3"

        mp.setattr(_im, "version", _fake_version)
        first = _observer._dist_versions_by_top()
        assert first == {
            "dup_mod": (("my-pkg", "1.2.3"),),
            "shared_mod": (("my-pkg", "1.2.3"),),
        }
        assert _observer._dist_versions_by_top() is first
    monkeypatch.setattr(_observer, "_DIST_CACHE", None)

    # start() guards: already active, unset var, bad json, non-dict, bad out.
    monkeypatch.setattr(_observer, "_ACTIVE", True)
    assert _observer.start() is False
    monkeypatch.setattr(_observer, "_ACTIVE", False)
    monkeypatch.delenv(_observer.OBSERVER_VARIABLE, raising=False)
    assert _observer.start() is False
    cfg = tmp_path / "bad.json"
    cfg.write_text("{bad")
    monkeypatch.setenv(_observer.OBSERVER_VARIABLE, str(cfg))
    assert _observer.start() is False
    cfg.write_text("[]")
    assert _observer.start() is False
    cfg.write_text('{"root": 1}')
    assert _observer.start() is False
    cfg.write_text(
        json.dumps({"root": str(repo), "out": str(tmp_path / "missing_out")})
    )
    assert _observer.start() is False

    # _runner helpers: _strip_xdist_args, _expand_targets,
    # parallel pool (max_workers=2), red items, ci_item_runner.
    assert _runner._strip_xdist_args(
        (
            "-q",
            "-n",
            "auto",
            "-n4",
            "--dist=worksteal",
            "--numprocesses=2",
            "--tb=short",
        )
    ) == ("-q", "--tb=short")
    assert _runner.run_items(repo, ()) == ()

    # _merge_profile_fragments edge cases: missing dir, bad json, non-dict,
    # non-list traceEvents, non-dict entries, metadata filtering, empty events.
    prof_target = tmp_path / "prof_target"
    bad_dir = tmp_path / "prof_bad"
    bad_dir.mkdir()
    (bad_dir / "pytest-1.json").write_text("{bad", encoding="utf-8")
    (bad_dir / "pytest-2.json").write_text("[]", encoding="utf-8")
    (bad_dir / "pytest-3.json").write_text(
        json.dumps({"traceEvents": "not-a-list"}), encoding="utf-8"
    )
    (bad_dir / "pytest-4.json").write_text(
        json.dumps({"traceEvents": [123, {"ph": "M", "name": "process_name"}]}),
        encoding="utf-8",
    )
    assert (
        _runner._merge_profile_fragments(
            ((0, tmp_path / "missing_prof"), (1, bad_dir)), prof_target
        )
        is None
    )

    # Parallel run_items + ci_item_runner with one passing and one failing item.
    tdir = repo / "tests"
    tdir.mkdir(exist_ok=True)
    (tdir / "test_pass_1.py").write_text("def test_ok() -> None:\n    assert True\n")
    (tdir / "test_fail_1.py").write_text("def test_bad() -> None:\n    assert False\n")
    (tdir / "helper.py").write_text("X = 1\n")
    expanded = _runner._expand_targets(
        repo, ("no_such_dir", "tests", "tests/test_pass_1.py")
    )
    assert expanded == ("tests/test_fail_1.py", "tests/test_pass_1.py")
    assert _runner.item_runner(repo) is _runner.ci_item_runner
    assert _runner.ci_item_runner(dirs=(), root=repo, env=os.environ) == []

    from datetime import UTC, datetime

    ci_ctx = RunContext("github", "42", "push", "refs/heads/main", leg="check-u-3.14")
    monkeypatch.setattr(_runner, "ci_run", lambda: ci_ctx)
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: ci_ctx)
    monkeypatch.setattr(
        "livery.workshop._shard.checkout_time", lambda r: datetime.now(UTC)
    )
    monkeypatch.setattr(
        "livery.workshop._shard.read_durations", lambda *a, **kw: ({}, 0.0, (), "")
    )
    monkeypatch.setattr(
        "livery.workshop._proved.record_item_observations",
        lambda *a, **kw: "store offline",
    )
    monkeypatch.setattr(
        _runner,
        "run_items",
        lambda *a, **kw: (
            _runner.ItemOutcome("t1.py", 1, True, "red", "", "err\n", None, 0.1),
            _runner.ItemOutcome("t2.py", 1, True, "red", "out\n", "", None, 0.1),
            _runner.ItemOutcome("t3.py", 0, True, "green", "", "", None, 0.1),
        ),
    )
    ci_failures = _runner.ci_item_runner(
        "--as-livery",
        dirs=("tests",),
        root=repo,
        env=os.environ,
        serial=True,
    )
    assert len(ci_failures) == 2

    monkeypatch.setattr(_runner, "ci_run", lambda: None)
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: None)
    assert len(_runner.ci_item_runner(dirs=("tests",), root=repo, env=os.environ)) == 2

    monkeypatch.undo()
    monkeypatch.setattr(
        "livery.workshop._proved.record_item_observations",
        lambda *a, **kw: "store offline",
    )
    _runner.run_items(
        repo,
        ["tests/test_pass_1.py", "tests/test_fail_1.py"],
        pytest_args=("--as-livery", "-o", "addopts="),
        max_workers=2,
        record=True,
    )


def test_per_item_runner_consolidates_perfetto_fragments_into_one_process(
    tmp_path: Path,
) -> None:
    """Per-item profile fragments merge into one process track per worker slot."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    items = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    for idx, item in enumerate(items):
        (repo / item).write_text(
            f"def test_ok_{idx}() -> None:\n    assert True\n", encoding="utf-8"
        )

    for workers in (1, 2):
        prof_dir = tmp_path / f"profile-{workers}"
        prof_dir.mkdir()
        env = {**os.environ, _runner.PROFILE_DIR_VARIABLE: str(prof_dir)}
        outcomes = _runner.run_items(
            repo,
            items,
            pytest_args=("-o", "addopts="),
            env=env,
            max_workers=workers,
        )
        assert all(o.verdict == "green" for o in outcomes)
        fragments = sorted(prof_dir.glob("pytest-*.json"))
        assert len(fragments) == 1
        trace = json.loads(fragments[0].read_text(encoding="utf-8"))
        events = trace["traceEvents"]
        proc_meta = [
            e for e in events if e.get("ph") == "M" and e.get("name") == "process_name"
        ]
        thread_meta = [
            e for e in events if e.get("ph") == "M" and e.get("name") == "thread_name"
        ]
        spans = [e for e in events if e.get("ph") == "X"]
        assert len(proc_meta) == 1
        assert proc_meta[0]["args"]["name"] == "pytest"
        pid = proc_meta[0]["pid"]
        assert 1 <= len(thread_meta) <= workers
        assert all(m["args"]["name"].startswith("worker-") for m in thread_meta)
        valid_tids = {m["tid"] for m in thread_meta}
        assert len(spans) >= len(items)
        assert all(s["pid"] == pid and s["tid"] in valid_tids for s in spans)


def test_observer_survives_monkeypatched_os_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Monkeypatching ``os.name`` in a test never breaks audit-hook path reads."""
    repo = tmp_path / "repo"
    repo.mkdir()
    sample = repo / "sample.txt"
    sample.write_text("hello\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    observer = _observer._ProcessObserver(repo, out_dir)
    monkeypatch.setattr(os, "name", "posix" if _observer._HOST_IS_NT else "nt")
    observer.audit("open", (str(sample), "r", 0))
    assert "sample.txt" in observer.files


def test_run_items_ignores_tempdir_cleanup_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-item scratch cleanup ignores errors left by root-owned Docker outputs."""
    import shutil

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )

    seen_flags: list[bool] = []
    real_rmtree = shutil.rmtree

    def _recording_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        seen_flags.append(bool(kwargs.get("ignore_errors", False)))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _recording_rmtree)
    outcomes = _runner.run_items(
        repo,
        ["tests/test_ok.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert [o.verdict for o in outcomes] == ["green"]
    assert seen_flags == [True]


def test_run_items_unlocks_sealed_directories_in_scratch(tmp_path: Path) -> None:
    """Sealed read-only directories created by a test are cleaned up safely."""
    import stat

    ext = tmp_path / "external"
    ext.mkdir()
    outside = ext / "outside.txt"
    outside.write_text("readonly", encoding="utf-8")
    outside.chmod(0o444)

    record_file = tmp_path / "recorded_basetemp.txt"
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_sealed.py").write_text(
        "import os\n"
        "from pathlib import Path\n\n"
        "def test_seal(tmp_path: Path) -> None:\n"
        "    sealed = tmp_path / 'sealed' / 'bin'\n"
        "    sealed.mkdir(parents=True)\n"
        "    f = sealed / 'tool'\n"
        "    f.write_text('x', encoding='utf-8')\n"
        "    f.chmod(0o444)\n"
        f"    os.symlink({str(outside)!r}, sealed / 'ext-link')\n"
        "    zero_dir = tmp_path / 'zero'\n"
        "    zero_dir.mkdir()\n"
        "    (zero_dir / 'inner').write_text('x', encoding='utf-8')\n"
        "    zero_dir.chmod(0o000)\n"
        "    sealed.chmod(0o555)\n"
        "    sealed.parent.chmod(0o555)\n"
        f"    Path({str(record_file)!r}).write_text(str(tmp_path), encoding='utf-8')\n",
        encoding="utf-8",
    )

    outcomes = _runner.run_items(
        repo,
        ["tests/test_sealed.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert [o.verdict for o in outcomes] == ["green"]
    recorded = Path(record_file.read_text(encoding="utf-8"))
    assert not recorded.exists()
    root_link = tmp_path / "root-link"
    os.symlink(outside, root_link)
    _runner._unlock_readonly_tree(root_link)
    assert stat.S_IMODE(outside.stat().st_mode) == 0o444
    outside.chmod(0o600)


def test_run_items_leaves_unrecorded_item_ran_key_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unrecorded items leave an empty ran key so coverage keys by owner closure."""
    from livery.workshop._proved import read_ran_items

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_unrec.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    unrecorded_rs = ItemReadSet(
        files={},
        absent=(),
        dirs={},
        dists={},
        native_tools=(),
        unrecorded=True,
    )
    monkeypatch.setattr(
        _runner,
        "_run_one_item",
        lambda root, item, scratch, **kw: _runner.ItemOutcome(
            item, 0, True, "green", "", "", unrecorded_rs, 0.05
        ),
    )
    outcomes = _runner.run_items(
        repo,
        ["tests/test_unrec.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert [o.verdict for o in outcomes] == ["green"]
    assert read_ran_items(repo).ran == {"tests/test_unrec.py": ""}


def test_run_items_records_unified_fingerprint_for_unrecorded_item_with_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unrecorded items with fallback_fingerprint record their unified key K."""
    from livery.workshop._proved import read_ran_items

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_unrec_fb.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    unrecorded_rs = ItemReadSet(
        files={"partial/a.py": "d1"},
        absent=("ghost.py",),
        dirs={".": "dir1"},
        dists={},
        native_tools=(),
        unrecorded=True,
        fallback_fingerprint="closure-fp-xyz",
    )
    monkeypatch.setattr(
        _runner,
        "_run_one_item",
        lambda root, item, scratch, **kw: _runner.ItemOutcome(
            item, 0, True, "green", "", "", unrecorded_rs, 0.05
        ),
    )
    outcomes = _runner.run_items(
        repo,
        ["tests/test_unrec_fb.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert [o.verdict for o in outcomes] == ["green"]
    assert read_ran_items(repo).ran == {
        "tests/test_unrec_fb.py": unrecorded_rs.fingerprint()
    }


def test_run_items_bounds_shadow_select_by_checkout_time_on_sharded_legs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sharded CI runs pass checkout_time(root) as before to shadow_select_items."""
    from datetime import UTC, datetime

    from livery import git
    from livery.workshop._proved import ItemSelection
    from livery.workshop_sdk import RunContext

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_sharded.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    sharded_run = RunContext(
        "github",
        "900",
        "pull_request",
        "refs/pull/1/merge",
        leg="check-ubuntu-latest-3.14-1of2",
    )
    seen_before: list[datetime | None] = []
    expected_bound = datetime(2026, 12, 19, 2, 0, tzinfo=UTC)

    def _fake_shadow(root: Path, items: Any, **kw: Any) -> tuple[ItemSelection, str]:
        seen_before.append(kw.get("before"))
        return ItemSelection(selected=tuple(items), skipped=(), reasons={}), ""

    monkeypatch.setattr(_runner, "ci_run", lambda: sharded_run)
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: sharded_run)
    monkeypatch.setattr(
        "livery.workshop._shard.checkout_time", lambda _r: expected_bound
    )
    monkeypatch.setattr("livery.workshop._proved.shadow_select_items", _fake_shadow)
    monkeypatch.setattr(
        _runner,
        "_run_one_item",
        lambda root, item, scratch, **kw: _runner.ItemOutcome(
            item, 0, True, "green", "", "", None, 0.01
        ),
    )

    _runner.run_items(
        repo,
        ["tests/test_sharded.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        select=True,
    )
    assert seen_before == [expected_bound]

    # GitError from checkout_time falls back cleanly to before=None.
    def _fail_checkout(_r: Path) -> datetime:
        raise git.GitError("no HEAD")

    monkeypatch.setattr("livery.workshop._shard.checkout_time", _fail_checkout)
    _runner.run_items(
        repo,
        ["tests/test_sharded.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        select=True,
    )
    assert seen_before == [expected_bound, None]


def test_observer_ignores_importlib_filefinder_path_probes_but_keeps_explicit_listdir(
    tmp_path: Path,
) -> None:
    """FileFinder._fill_cache probes on unrelated sys.path dirs stay out of dirs."""
    repo = tmp_path / "repo"
    (repo / "packages" / "alpha" / "src").mkdir(parents=True)
    (repo / "packages" / "beta" / "src").mkdir(parents=True)
    (repo / "packages" / "gamma" / "src").mkdir(parents=True)
    (repo / "packages" / "alpha" / "src" / "alpha_probe_mod.py").write_text(
        "VALUE = 42\n", encoding="utf-8"
    )
    (repo / "packages" / "beta" / "src" / "beta_unused.py").write_text(
        "X = 1\n", encoding="utf-8"
    )
    (repo / "packages" / "gamma" / "src" / "gamma_data.txt").write_text(
        "ok\n", encoding="utf-8"
    )
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_probe.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "def test_import_and_explicit_listdir():\n"
        "    root = Path.cwd()\n"
        "    for pkg in ('beta', 'gamma', 'alpha'):\n"
        "        sys.path.insert(0, str(root / 'packages' / pkg / 'src'))\n"
        "    import alpha_probe_mod\n"
        "    assert alpha_probe_mod.VALUE == 42\n"
        "    # Explicit os.listdir on gamma must still be recorded even after\n"
        "    # FileFinder probed gamma during the import above.\n"
        "    gamma = root / 'packages' / 'gamma' / 'src'\n"
        "    assert 'gamma_data.txt' in os.listdir(gamma)\n",
        encoding="utf-8",
    )
    outcomes = _runner.run_items(
        repo,
        ["tests/test_probe.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert len(outcomes) == 1 and outcomes[0].verdict == "green"
    rs = outcomes[0].read_set
    assert rs is not None and not rs.unrecorded
    assert "packages/alpha/src/alpha_probe_mod.py" in rs.files
    assert "packages/beta/src" not in rs.dirs
    assert "packages/gamma/src" in rs.dirs


def test_worker_cap_cgroup_quota_blas_pinning_and_session_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test LIVERY_TEST_WORKERS, cgroup v1/v2 quotas, BLAS pinning, and sessions."""
    from livery.footman import Failed

    # Refusals FIRST: non-integer or non-positive LIVERY_TEST_WORKERS.
    for bad in ("abc", "0", "-3"):
        with pytest.raises(Failed, match="LIVERY_TEST_WORKERS"):
            _runner.effective_worker_limit({"LIVERY_TEST_WORKERS": bad})

    # Explicit LIVERY_TEST_WORKERS wins over host CPUs and cgroup quota.
    cg_v2 = tmp_path / "cg-v2"
    cg_v2.mkdir()
    (cg_v2 / "cpu.max").write_text("400000 100000\n", encoding="utf-8")
    assert (
        _runner.effective_worker_limit(
            {"LIVERY_TEST_WORKERS": "2"}, cgroup_root=cg_v2, cpu_count=16
        )
        == 2
    )
    assert (
        _runner.explicit_worker_cap(
            {"LIVERY_TEST_WORKERS": "2"}, cgroup_root=cg_v2, cpu_count=16
        )
        == 2
    )

    # cgroup v2 finite quota caps host CPUs; 'max' or malformed falls back.
    assert _runner.effective_worker_limit({}, cgroup_root=cg_v2, cpu_count=16) == 4
    assert _runner.explicit_worker_cap({}, cgroup_root=cg_v2, cpu_count=16) == 4
    assert _runner.explicit_worker_cap({}, cgroup_root=cg_v2, cpu_count=2) is None
    (cg_v2 / "cpu.max").write_text("max 100000\n", encoding="utf-8")
    assert _runner.effective_worker_limit({}, cgroup_root=cg_v2, cpu_count=12) == 12
    assert _runner.explicit_worker_cap({}, cgroup_root=cg_v2, cpu_count=12) is None
    (cg_v2 / "cpu.max").write_text("0 100000\n", encoding="utf-8")
    assert _runner._cgroup_cpu_quota(cg_v2) is None
    (cg_v2 / "cpu.max").write_text("not-a-number 100000\n", encoding="utf-8")
    assert _runner._cgroup_cpu_quota(cg_v2) is None

    # cgroup v1 fallback when cpu.max is absent.
    cg_v1 = tmp_path / "cg-v1"
    (cg_v1 / "cpu").mkdir(parents=True)
    (cg_v1 / "cpu" / "cpu.cfs_quota_us").write_text("300000\n", encoding="utf-8")
    (cg_v1 / "cpu" / "cpu.cfs_period_us").write_text("100000\n", encoding="utf-8")
    assert _runner.effective_worker_limit({}, cgroup_root=cg_v1, cpu_count=16) == 3
    (cg_v1 / "cpu" / "cpu.cfs_quota_us").write_text("-1\n", encoding="utf-8")
    assert _runner._cgroup_cpu_quota(cg_v1) is None
    (cg_v1 / "cpu" / "cpu.cfs_quota_us").write_text("bad\n", encoding="utf-8")
    assert _runner._cgroup_cpu_quota(cg_v1) is None

    # Blank/unset env falls back to host CPU count without cgroup.
    monkeypatch.delenv(_runner.WORKERS_VARIABLE, raising=False)
    assert _runner.effective_worker_limit(None, cgroup_root=cg_v1, cpu_count=6) == 6
    assert _runner.effective_worker_limit({}, cpu_count=6) == 6
    assert _runner.explicit_worker_cap(None, cpu_count=6) is None

    # BLAS thread pinning defaults unset/empty vars to "1" and keeps explicit values.
    pinned = _runner.pin_blas_threads({"OMP_NUM_THREADS": "4", "MKL_NUM_THREADS": ""})
    assert pinned["OMP_NUM_THREADS"] == "4"
    for var in _runner.BLAS_THREAD_VARIABLES:
        if var != "OMP_NUM_THREADS":
            assert pinned[var] == "1"

    # Session configurator applies BLAS pinning and appends -n <cap> unless -n set.
    assert _runner.session_config(tmp_path) is _runner.configure_pytest_session
    cfg_env, cfg_args = _runner.configure_pytest_session(
        {"LIVERY_TEST_WORKERS": "3"}, ("-q",)
    )
    assert cfg_env["OPENBLAS_NUM_THREADS"] == "1"
    assert cfg_args == ("-q", "-n", "3")
    for explicit_n in (("-n", "0"), ("-n=4",), ("-n2",), ("--numprocesses=1",)):
        _, kept_args = _runner.configure_pytest_session(
            {"LIVERY_TEST_WORKERS": "3"}, explicit_n
        )
        assert kept_args == explicit_n
    # Without cap, args stay untouched.
    _, plain_args = _runner.configure_pytest_session({}, ("-q",))
    assert plain_args == ("-q",)

    # End-to-end subprocess proof: run_items pins BLAS vars in child process.
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_blas.py").write_text(
        "import os\n"
        "def test_blas_pinned():\n"
        "    assert os.environ['OMP_NUM_THREADS'] == '1'\n"
        "    assert os.environ['OPENBLAS_NUM_THREADS'] == '1'\n"
        "    assert os.environ['VECLIB_MAXIMUM_THREADS'] == '1'\n",
        encoding="utf-8",
    )
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in _runner.BLAS_THREAD_VARIABLES and k != _runner.WORKERS_VARIABLE
    }
    clean_env[_runner.WORKERS_VARIABLE] = "1"
    outcomes = _runner.run_items(
        repo,
        ["tests/test_blas.py"],
        pytest_args=("-o", "addopts="),
        env=clean_env,
    )
    assert [o.verdict for o in outcomes] == ["green"]


def test_dotfile_and_prefix_normalisation_preserves_leading_dot(
    tmp_path: Path,
) -> None:
    """Path normalisation strips leading `./` without stripping leading `.`."""
    repo = tmp_path / "repo"
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "test_ci.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    (repo / ".coveragerc").write_text("[run]\n", encoding="utf-8")
    (repo / "packages" / "foo").mkdir(parents=True)
    (repo / "packages" / "foo" / "test_mod.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )

    expanded = _runner._expand_targets(
        repo,
        [
            ".coveragerc",
            "./.coveragerc",
            ".github/workflows/test_ci.py",
            "./packages/foo/test_mod.py",
            "././packages/foo/test_mod.py",
        ],
    )
    assert expanded == (
        ".coveragerc",
        ".github/workflows/test_ci.py",
        "packages/foo/test_mod.py",
    )

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    reads = _observer.collect_raw_reads(out_dir, repo, "./.github/workflows/test_ci.py")
    assert ".github/workflows/test_ci.py" in reads.files
    assert "github/workflows/test_ci.py" not in reads.absent
    assert _observer._normalize_relpath("/.coveragerc") == ".coveragerc"
    assert _observer._normalize_relpath(".\\packages\\foo") == "packages/foo"
    assert _observer._normalize_relpath(".") == ""
    assert _observer._is_ignored_relative(".coveragerc") is False
    assert _observer._is_ignored_relative(".coverage") is True
    assert _observer._is_ignored_relative(".coverage.worker1") is True


def test_pp1_filtered_or_mixed_trigger_items_never_write_proved_green_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP1: dry-run/filtered runs and partially deselected files write 0 proved rows."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "pytest.toml").write_text(
        '[pytest]\nmarkers = ["merge: m", "scheduled: s", "release: r"]\n',
        encoding="utf-8",
    )
    mixed = repo / "tests" / "test_mixed.py"
    mixed.write_text(
        "import pytest\n\n"
        "def test_fast() -> None:\n"
        "    assert True\n\n"
        "@pytest.mark.scheduled\n"
        "def test_nightly_only() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    recorded: list[object] = []

    def _record(_root: Path, _step: str, results: list[object], **_kw: object) -> str:
        recorded.extend(results)
        return ""

    monkeypatch.setattr("livery.workshop._proved.record_item_observations", _record)

    # 1. Dry-run / filtering flags disable recording even when record=True.
    for args in (
        ("--setup-plan",),
        ("--setup-only",),
        ("--deselect", "tests/test_mixed.py::test_nightly_only"),
        ("--deselect=tests/test_mixed.py::test_nightly_only",),
        ("--sw",),
        ("-k", "fast"),
        ("-kfast",),
        ("-m", "custom"),
        ("-m=custom",),
        ("-mcustom",),
    ):
        assert _runner._args_disable_recording(args, {}), args
    assert _runner._args_disable_recording((), {"WORKSHOP_TRIGGER": "release"})
    assert not _runner._args_disable_recording(
        ("-m", "not merge and not scheduled and not release"),
        {"WORKSHOP_TRIGGER": "pull-request"},
    )
    assert not _runner._args_disable_recording(
        ("-m=not release or scheduled",),
        {"WORKSHOP_TRIGGER": "scheduled"},
    )
    assert not _runner._args_disable_recording(
        ("-m=not release or scheduled",),
        {"WORKSHOP_TRIGGER": "audit"},
    )

    # 2. `--setup-plan` writes 0 proved rows.
    _runner.run_items(
        repo,
        ["tests/test_mixed.py"],
        pytest_args=("-o", "addopts=", "--setup-plan"),
        max_workers=1,
        record=True,
    )
    assert recorded == []

    # 3. Pull-request run over mixed-trigger file deselects @pytest.mark.scheduled:
    #    outcome.deselected is True and 0 proved rows are written, so a later
    #    scheduled audit cannot suffer a false ESCAPE reset.
    outcomes = _runner.run_items(
        repo,
        ["tests/test_mixed.py"],
        pytest_args=(
            "-o",
            "addopts=",
            "-m",
            "not merge and not scheduled and not release",
        ),
        max_workers=1,
        record=True,
    )
    assert len(outcomes) == 1
    assert outcomes[0].verdict == "green"
    assert outcomes[0].deselected is True
    assert recorded == []

    # 4. Scheduled run executes ALL tests in test_mixed.py (0 deselected) and
    #    records the proved row cleanly.
    outcomes_sched = _runner.run_items(
        repo,
        ["tests/test_mixed.py"],
        pytest_args=("-o", "addopts=", "-m", "not release or scheduled"),
        max_workers=1,
        record=True,
    )
    assert len(outcomes_sched) == 1
    assert outcomes_sched[0].verdict == "green"
    assert outcomes_sched[0].deselected is False
    assert len(recorded) == 1


def test_item_mode_core_selection_plugin_disabling_and_subprocesses(
    tmp_path: Path,
) -> None:
    """Item mode picks sysmon on 3.14+, disables unused plugins, attributes files."""
    from livery.extensions.pytest import _coverage

    # Core selection by Python version.
    assert _runner._item_coverage_core((3, 14, 0)) == "sysmon"
    assert _runner._item_coverage_core((3, 15, 0)) == "sysmon"
    assert _runner._item_coverage_core((3, 13, 9)) == "ctrace"
    assert _runner._item_coverage_core((3, 11, 11)) == "ctrace"

    # Config table parsing edge cases: missing, malformed TOML, non-table [pytest].
    empty_repo = tmp_path / "empty_cfg"
    empty_repo.mkdir()
    assert _runner._read_pytest_config_table(empty_repo) == {}
    (empty_repo / "pytest.toml").write_text("[pytest\nbroken", encoding="utf-8")
    assert _runner._read_pytest_config_table(empty_repo) == {}
    (empty_repo / "pytest.toml").write_text(
        'pytest = "not-a-table"\n', encoding="utf-8"
    )
    assert _runner._read_pytest_config_table(empty_repo) == {}

    # String addopts with xdist flags strips xdist and adds -o addopts=...
    (empty_repo / "pytest.toml").write_text(
        '[pytest]\naddopts = "-q -n auto --dist=worksteal --tb=short"\n',
        encoding="utf-8",
    )
    str_args = _runner._item_pytest_args(empty_repo, ())
    assert "-p" in str_args and "no:xdist" in str_args
    assert "no:xdist.looponfail" in str_args
    assert "no:cacheprovider" in str_args
    assert "no:livery-extensions-pytest-contexts" in str_args
    assert "no:pytest_cov" in str_args
    assert "no:doctest" in str_args
    assert "no:pastebin" in str_args
    assert "no:junitxml" in str_args
    assert "-o" in str_args and "addopts=-q --tb=short" in str_args

    # Addopts without xdist flags does not append -o addopts=...
    (empty_repo / "pytest.toml").write_text(
        '[pytest]\naddopts = ["-q"]\ndoctest_optionflags = ["ELLIPSIS"]\n'
        'junit_family = "xunit2"\n',
        encoding="utf-8",
    )
    kept_args = _runner._item_pytest_args(
        empty_repo, ("--as-livery", "--cov=pkg", "--pastebin=failed")
    )
    assert "no:xdist" in kept_args and "no:cacheprovider" in kept_args
    assert "no:pytest_cov" not in kept_args
    assert "no:doctest" not in kept_args
    assert "no:pastebin" not in kept_args
    assert "no:junitxml" not in kept_args
    assert "-o" not in kept_args

    # End-to-end item-mode subprocess against full rendered-style pytest.toml + meter.
    repo = tmp_path / "repo"
    (repo / "packages" / "demo" / "src" / "demo").mkdir(parents=True)
    (repo / "packages" / "demo" / "tests").mkdir(parents=True)
    (repo / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nnamespace = "demo"\n'
        'extensions = ["python", "pytest", "coverage"]\n',
        encoding="utf-8",
    )
    (repo / "packages" / "demo" / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n', encoding="utf-8"
    )
    (repo / "pytest.toml").write_text(
        "[pytest]\n"
        'testpaths = ["packages"]\n'
        'cache_dir = ".workshop/.cache/pytest"\n'
        'addopts = ["-q", "-n", "auto", "--dist=worksteal",'
        ' "--import-mode=importlib"]\n'
        "strict_config = true\n"
        'faulthandler_timeout = "120"\n'
        "faulthandler_exit_on_timeout = true\n"
        'filterwarnings = ["error"]\n',
        encoding="utf-8",
    )
    (repo / ".coveragerc").write_text(
        "[run]\nbranch = true\nparallel = true\nrelative_files = true\ncore = ctrace\n"
        "source =\n    packages/demo/src\n",
        encoding="utf-8",
    )
    (repo / "packages" / "demo" / "src" / "demo" / "calc.py").write_text(
        "def double(n: int) -> int:\n    return n * 2\n", encoding="utf-8"
    )
    expected_core = _runner._item_coverage_core()
    item_rel = "packages/demo/tests/test_calc.py"
    (repo / item_rel).write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "import pytest\n\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))\n"
        "from demo.calc import double\n\n"
        "def test_item_runtime(pytestconfig: pytest.Config) -> None:\n"
        f"    assert os.environ.get('COVERAGE_CORE') == {expected_core!r}\n"
        "    pm = pytestconfig.pluginmanager\n"
        "    assert not pm.has_plugin('xdist')\n"
        "    assert not pm.has_plugin('cacheprovider')\n"
        "    assert not pm.has_plugin('livery-extensions-pytest-contexts')\n"
        "    assert pytestconfig.getini('faulthandler_timeout') == '120'\n"
        "    assert double(21) == 42\n",
        encoding="utf-8",
    )
    meter_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COVERAGE_", "COV_CORE_"))
    }
    meter_env["COVERAGE_PROCESS_START"] = str(repo / ".coveragerc")
    meter_env["LLVM_PROFILE_FILE"] = str(repo / ".workshop" / "raw" / "%p.profraw")
    outcomes = _runner.run_items(
        repo,
        [item_rel],
        pytest_args=(),
        env=meter_env,
        max_workers=1,
    )
    assert len(outcomes) == 1
    assert outcomes[0].verdict == "green", outcomes[0].stdout + outcomes[0].stderr
    cov_dir = _coverage.item_coverage_dir(repo, item_rel)
    assert (cov_dir / _coverage.ITEM_MARKER).read_text(encoding="utf-8").strip() == (
        item_rel
    )
    (part,) = _coverage.Arcs().leg(
        repo,
        [
            {
                "unit": item_rel,
                "tests": f"{item_rel}::",
                "within": ["packages/demo/"],
            }
        ],
    )
    assert part["contexts"] == [item_rel]
    assert part["files"]["packages/demo/src/demo/calc.py"]["hits"] == "1-2"
    (left_part,) = _coverage.Arcs().left(repo)
    assert left_part["contexts"] == [item_rel]
    assert left_part["files"]["packages/demo/src/demo/calc.py"]["hits"] == "1-2"

    # Null-sink LLVM_PROFILE_FILE (from [env.LLVM_PROFILE_FILE]) is left alone
    # rather than rewritten to rust-%p-%m.profraw.
    sink_item_rel = "packages/demo/tests/test_calc_sink.py"
    (repo / sink_item_rel).write_text(
        "import os\n\n"
        "def test_null_sink_preserved() -> None:\n"
        f"    assert os.environ.get('LLVM_PROFILE_FILE') == {os.devnull!r}\n",
        encoding="utf-8",
    )
    sink_env = {**meter_env, "LLVM_PROFILE_FILE": os.devnull}
    sink_outcomes = _runner.run_items(
        repo,
        [sink_item_rel],
        pytest_args=(),
        env=sink_env,
        max_workers=1,
    )
    assert len(sink_outcomes) == 1
    assert sink_outcomes[0].verdict == "green", (
        sink_outcomes[0].stdout + sink_outcomes[0].stderr
    )
