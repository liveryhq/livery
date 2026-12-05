"""Per-item recording and observer hook (Phase C2): refusals and fallbacks first."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.extensions.pytest import _observer, _runner
from livery.footman import Failed
from livery.workshop import (
    ItemReadSet,
    _proved,
    _store_tasks,
    dir_listing_digest,
    item_read_set_matches,
)
from livery.workshop._ci_context import RunContext

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _bare_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(bare), str(clone))
    (clone / "workshop.toml").write_text("[workspace]\n")
    _git(clone, "add", "workshop.toml")
    _git(clone, "commit", "-q", "-m", "seed")
    _git(clone, "push", "-q", "-u", "origin", "main")
    return bare, clone


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _desk_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


# --- 1. Refusal / fallback: child that lost the hook -------------------------


def test_a_child_that_lost_the_hook_marks_its_item_unrecorded(tmp_path: Path) -> None:
    """A Python child that strips LIVERY_OBSERVER or disables site marks unrecorded."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    # Case A: child launched with stripped env (no LIVERY_OBSERVER).
    test_env = root / "tests" / "test_lost_env.py"
    test_env.write_text(
        "import os, subprocess, sys\n"
        "def test_stripped_env() -> None:\n"
        '    clean = {"PATH": os.environ.get("PATH", "")}\n'
        '    if "SYSTEMROOT" in os.environ:\n'
        '        clean["SYSTEMROOT"] = os.environ["SYSTEMROOT"]\n'
        '    subprocess.run([sys.executable, "-c", "pass"], env=clean, check=True)\n',
        encoding="utf-8",
    )
    # Case B: child launched with -S (disables site.py / .pth even with env intact).
    test_nosite = root / "tests" / "test_lost_site.py"
    test_nosite.write_text(
        "import subprocess, sys\n"
        "def test_no_site() -> None:\n"
        '    subprocess.run([sys.executable, "-S", "-c", "pass"], check=True)\n',
        encoding="utf-8",
    )

    outcomes = _runner.run_items(
        root,
        ["tests/test_lost_env.py", "tests/test_lost_site.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert len(outcomes) == 2
    for outcome in outcomes:
        assert outcome.verdict == "green", outcome.stdout + outcome.stderr
        assert outcome.collected and outcome.read_set is not None
        assert outcome.read_set.unrecorded is True
        matched, reason = item_read_set_matches(outcome.read_set, root)
        assert matched is False
        assert "unrecorded" in reason


# --- 2. Child with replaced PYTHONPATH keeps the .pth hook -------------------


def test_a_child_with_another_pythonpath_keeps_the_hook(tmp_path: Path) -> None:
    """A child with replaced PYTHONPATH still loads the .pth hook and records reads."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "data").mkdir()
    (root / "data" / "secret.txt").write_text("hello from child\n", encoding="utf-8")
    extra_py = tmp_path / "other_pypath"
    extra_py.mkdir()
    test_file = root / "tests" / "test_child_pypath.py"
    test_file.write_text(
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "def test_child() -> None:\n"
        f'    env = {{**os.environ, "PYTHONPATH": {str(extra_py)!r}}}\n'
        "    code = 'from pathlib import Path; Path(\"data/secret.txt\").read_text()'\n"
        '    subprocess.run([sys.executable, "-c", code], env=env, check=True)\n',
        encoding="utf-8",
    )

    (outcome,) = _runner.run_items(
        root,
        ["tests/test_child_pypath.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr
    assert outcome.read_set is not None
    assert outcome.read_set.unrecorded is False
    assert "data/secret.txt" in outcome.read_set.files
    assert item_read_set_matches(outcome.read_set, root) == (True, "")
    # Changing the file the child opened invalidates the item's read-set.
    (root / "data" / "secret.txt").write_text("changed\n", encoding="utf-8")
    assert item_read_set_matches(outcome.read_set, root) == (False, "data/secret.txt")


# --- 3. Item that collects no test writes no row -----------------------------


def test_an_item_that_collects_no_test_writes_no_row(tmp_path: Path) -> None:
    """An item exiting pytest with code 5 (0 collected) is not red and writes no row."""
    _, clone = _bare_and_clone(tmp_path)
    (clone / "tests").mkdir()
    (clone / "tests" / "test_empty.py").write_text(
        "# No test functions at this trigger.\n", encoding="utf-8"
    )
    desk_store = _desk_store(clone)

    (outcome,) = _runner.run_items(
        clone,
        ["tests/test_empty.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        local=True,
        store=desk_store,
    )
    assert outcome.code == _runner.EXIT_NO_TESTS
    assert outcome.collected is False
    assert outcome.verdict == "skipped"
    assert outcome.read_set is None

    rows, why = _proved.read_unit_rows(clone, local=True, store=desk_store)
    assert why == ""
    assert rows == ()


# --- 4. Open of a missing path is recorded as absent -------------------------


def test_an_open_of_a_missing_path_is_recorded_as_absent(tmp_path: Path) -> None:
    """Opening a missing repo file records it under absent; creating it invalidates."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "data").mkdir()
    (root / "tests" / "test_absent.py").write_text(
        "from pathlib import Path\n"
        "def test_missing_open() -> None:\n"
        "    try:\n"
        '        Path("data/optional.toml").read_text()\n'
        "    except FileNotFoundError:\n"
        "        pass\n",
        encoding="utf-8",
    )

    (outcome,) = _runner.run_items(
        root,
        ["tests/test_absent.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr
    assert outcome.read_set is not None
    assert "data/optional.toml" in outcome.read_set.absent
    assert "data/optional.toml" not in outcome.read_set.files
    assert item_read_set_matches(outcome.read_set, root) == (True, "")

    # Creating the previously absent path invalidates the item.
    (root / "data" / "optional.toml").write_text("enabled = true\n", encoding="utf-8")
    assert item_read_set_matches(outcome.read_set, root) == (
        False,
        "data/optional.toml",
    )


# --- 5. Canonical path spelling across platforms -----------------------------


def test_a_recorded_path_has_one_spelling_on_every_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    r"""Drive case, \\?\ prefix, and junctions normalize to one POSIX spelling."""
    win_root = Path(r"C:\Work\Livery")
    # Drive letter in another case + backslashes.
    assert (
        _observer.normalize_repo_path(
            r"c:\work\livery\packages\forge\src\livery\forge\_types.py",
            win_root,
            windows=True,
        )
        == "packages/forge/src/livery/forge/_types.py"
    )
    # Extended-length \\?\ prefix.
    assert (
        _observer.normalize_repo_path(
            r"\\?\C:\Work\Livery\packages\forge\src\livery\forge\_types.py",
            win_root,
            windows=True,
        )
        == "packages/forge/src/livery/forge/_types.py"
    )
    # Outside root or ignored dirs return None.
    assert (
        _observer.normalize_repo_path(r"\\?\D:\Other\file.py", win_root, windows=True)
        is None
    )
    assert (
        _observer.normalize_repo_path(
            r"C:\Work\Livery\.git\HEAD", win_root, windows=True
        )
        is None
    )

    # Symlink / junction inside a real repo resolves to the canonical target spelling.
    repo = tmp_path / "repo"
    real_dir = repo / "packages" / "forge" / "src"
    real_dir.mkdir(parents=True)
    real_file = real_dir / "mod.py"
    real_file.write_text("x = 1\n", encoding="utf-8")
    link_dir = repo / "junction_alias"
    link_dir.symlink_to(real_dir)

    # Simulate os.path.isjunction returning True alongside symlink handling.
    monkeypatch.setattr(
        os.path,
        "isjunction",
        lambda p: Path(p) == link_dir,
        raising=False,
    )
    assert (
        _observer.normalize_repo_path(link_dir / "mod.py", repo)
        == "packages/forge/src/mod.py"
    )
    # Junction pointing outside the repo is NOT recorded as inside the repo.
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "ext.py"
    outside_file.write_text("y = 2\n", encoding="utf-8")
    ext_link = repo / "ext_junction"
    ext_link.symlink_to(outside)
    assert _observer.normalize_repo_path(ext_link / "ext.py", repo) is None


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


# --- 7. Listed directory gaining a file invalidates the item -----------------


def test_a_listed_directory_gaining_a_file_makes_the_item_run(tmp_path: Path) -> None:
    """Adding a file under a directory listed by an item invalidates its read-set."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    fixtures = root / "fixtures"
    fixtures.mkdir()
    (fixtures / "a.txt").write_text("a\n", encoding="utf-8")
    (root / "tests" / "test_listdir.py").write_text(
        "import os\n"
        "def test_scan() -> None:\n"
        '    assert "a.txt" in os.listdir("fixtures")\n',
        encoding="utf-8",
    )

    (outcome,) = _runner.run_items(
        root,
        ["tests/test_listdir.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr
    assert outcome.read_set is not None
    assert "fixtures" in outcome.read_set.dirs
    assert item_read_set_matches(outcome.read_set, root) == (True, "")

    # Adding a new file to the listed directory invalidates the item.
    (fixtures / "b.txt").write_text("b\n", encoding="utf-8")
    assert item_read_set_matches(outcome.read_set, root) == (False, "fixtures")


# --- 8. fm store.show proved --item <path> & flag refusals -------------------


def test_store_show_proved_item_lists_what_it_read_and_refuses_bad_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """store.show proved --item prints recorded reads and refuses bad combinations."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    # Refusals first.
    with pytest.raises(Failed, match="--item applies only to the proved family"):
        _store_tasks.show_flow(clone, "metrics", item="tests/test_a.py")
    with pytest.raises(Failed, match="cannot combine --item"):
        _store_tasks.show_flow(
            clone, "proved", item="tests/test_a.py", key="main,ubuntu"
        )
    with pytest.raises(Failed, match="cannot combine --differences"):
        _store_tasks.show_flow(
            clone, "proved", item="tests/test_a.py", differences=True
        )

    # Record a real item in CI mode with files, absent, dirs, and dists.
    item_path = "packages/forge/tests/test_gitea_pulls.py"
    target_file = clone / item_path
    target_file.parent.mkdir(parents=True)
    (clone / "data").mkdir()
    (clone / "data" / "fixture.json").write_text("{}\n", encoding="utf-8")
    target_file.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "def test_reads() -> None:\n"
        '    Path("data/fixture.json").read_text()\n'
        '    os.listdir("data")\n'
        "    try:\n"
        '        Path("data/missing.json").read_text()\n'
        "    except FileNotFoundError:\n"
        "        pass\n",
        encoding="utf-8",
    )

    ci_ctx = RunContext(
        "github",
        "9901",
        "pull_request",
        "refs/pull/42/merge",
        head_sha="a" * 40,
        head_ref="feat/c2",
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ci_ctx)

    (outcome,) = _runner.run_items(
        clone,
        [item_path],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        store=store,
    )
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr

    lines = _store_tasks.show_flow(clone, "proved", item=item_path)
    joined = "\n".join(lines)
    assert f"proved (item {item_path}): 1 record(s)" in joined
    assert "data/fixture.json" in joined
    assert "data/missing.json" in joined
    assert "dirs (" in joined
    assert "      data" in joined

    payload = json.loads(
        _store_tasks.show_flow(clone, "proved", item=item_path, as_json=True)[0]
    )
    assert len(payload) == 1
    assert payload[0]["target"] == item_path
    assert "data/fixture.json" in payload[0]["reads"]["files"]
    assert "data/missing.json" in payload[0]["reads"]["absent"]
    assert "data" in payload[0]["reads"]["dirs"]


# --- 9. A4 isolation: _observer imports no workshop cycle --------------------


def test_observer_module_imports_no_workshop_cycle() -> None:
    """Importing the .pth observer module loads zero livery.workshop modules."""
    code = (
        "import sys; "
        "import livery.extensions.pytest._observer; "
        "loaded = [m for m in sys.modules if m == 'livery.workshop'"
        " or m.startswith('livery.workshop.')]; "
        "assert not loaded, loaded"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_item_read_set_round_trip_and_dist_invalidation(tmp_path: Path) -> None:
    """ItemReadSet serializes cleanly and detects third-party distribution changes."""
    rs = ItemReadSet(
        files={},
        absent=(),
        dirs={},
        dists={"pytest": "9.1.1"},
        native_tools=("git",),
        unrecorded=False,
    )
    assert ItemReadSet.from_dict(rs.to_dict()) == rs
    assert item_read_set_matches(rs, tmp_path, installed_dists={"pytest": "9.1.1"}) == (
        True,
        "",
    )
    assert item_read_set_matches(rs, tmp_path, installed_dists={"pytest": "9.2.0"}) == (
        False,
        "dist:pytest",
    )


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
    assert _observer._dir_digest(repo, "nonexistent_dir") == "missing"
    before_root = _observer._dir_digest(repo, ".")
    (repo / ".coverage.host.123").write_text("x", encoding="utf-8")
    (repo / "fm-profile-check.json").write_text("{}", encoding="utf-8")
    (repo / "fm-profile.json").write_text("{}", encoding="utf-8")
    (repo / "fm-profile.d").mkdir()
    (repo / "fm-gate.json").write_text("{}", encoding="utf-8")
    (repo / ".ruff_cache").mkdir()
    (repo / ".mypy_cache").mkdir()
    (repo / "htmlcov").mkdir()
    (repo / ".DS_Store").write_text("x", encoding="utf-8")
    assert _observer._dir_digest(repo, ".") == before_root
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

    # _runner helpers: _strip_xdist_args, _merge_speed_files, _expand_targets,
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

    s1 = tmp_path / "s1.json"
    s2 = tmp_path / "s2.json"
    s3 = tmp_path / "s3.json"
    s4 = tmp_path / "s4.json"
    s1.write_text(json.dumps({"packages/a": {"seconds": 1.2, "tests": 2}, "bad": 1}))
    s2.write_text("{bad")
    s3.write_text("[]")
    merged_speed = tmp_path / "merged.json"
    _runner._merge_speed_files((), merged_speed)
    assert not merged_speed.exists()
    _runner._merge_speed_files((s1, s2, s3, s4), merged_speed)
    assert json.loads(merged_speed.read_text()) == {
        "packages/a": {"seconds": 1.2, "tests": 2}
    }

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
    monkeypatch.setattr(_runner, "checkout_time", lambda r: datetime.now(UTC))
    monkeypatch.setattr(_runner, "read_durations", lambda *a, **kw: ({}, 0.0, (), ""))
    monkeypatch.setattr(
        _runner, "record_item_observations", lambda *a, **kw: "store offline"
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
    assert len(_runner.ci_item_runner(dirs=("tests",), root=repo, env=os.environ)) == 2

    monkeypatch.undo()
    monkeypatch.setattr(
        _runner, "record_item_observations", lambda *a, **kw: "store offline"
    )
    _runner.run_items(
        repo,
        ["tests/test_pass_1.py", "tests/test_fail_1.py"],
        pytest_args=("--as-livery", "-o", "addopts="),
        max_workers=2,
        record=True,
        sums_file=tmp_path / "ci_speed.json",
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


def test_shadow_item_selection_runs_all_items_and_records_measures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Phase C3: shadow mode runs every item, logs selection, and writes measures."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    (clone / "tests").mkdir()
    (clone / "data").mkdir()
    (clone / "data" / "a.txt").write_text("alpha-v1\n", encoding="utf-8")
    (clone / "data" / "b.txt").write_text("beta-v1\n", encoding="utf-8")
    (clone / "tests" / "test_alpha.py").write_text(
        "from pathlib import Path\n"
        "def test_a() -> None:\n"
        '    assert Path("data/a.txt").read_text()\n',
        encoding="utf-8",
    )
    (clone / "tests" / "test_beta.py").write_text(
        "from pathlib import Path\n"
        "def test_b() -> None:\n"
        '    assert Path("data/b.txt").read_text()\n',
        encoding="utf-8",
    )

    items = ["tests/test_alpha.py", "tests/test_beta.py"]
    run1 = RunContext(
        "github",
        "8101",
        "push",
        "refs/heads/main",
        head_sha="a" * 40,
        head_ref="main",
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: run1)
    monkeypatch.setattr(_runner, "ci_run", lambda: run1)

    from livery.workshop import ItemSelection

    # Refusal / fallback first: shadow lookup failure and measure write failure
    # never abort the test run; every item still executes.
    with monkeypatch.context() as mp:
        mp.setattr(
            _runner,
            "shadow_select_items",
            lambda root, its, **kw: (
                ItemSelection(
                    selected=tuple(its),
                    skipped=(),
                    reasons=dict.fromkeys(its, "store offline"),
                ),
                "store offline",
            ),
        )
        outcomes_failopen = _runner.run_items(
            clone,
            items,
            pytest_args=("-o", "addopts="),
            max_workers=1,
            record=False,
            shadow=True,
            store=store,
        )
        assert len(outcomes_failopen) == 2
        assert "proved (shadow items): store offline" in capsys.readouterr().out

    with monkeypatch.context() as mp:
        mp.setattr(
            _runner,
            "record_selection_measure",
            lambda *a, **kw: "measures write refused",
        )
        outcomes_mfail = _runner.run_items(
            clone,
            items,
            pytest_args=("-o", "addopts="),
            max_workers=1,
            record=False,
            shadow=True,
            store=store,
        )
        assert len(outcomes_mfail) == 2
        assert "measures: measures write refused" in capsys.readouterr().out

    # Seed main's proved item rows in run #1 (no prior rows -> 2/2 selected).
    outcomes1 = _runner.run_items(
        clone,
        items,
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        shadow=True,
        store=store,
    )
    assert [o.verdict for o in outcomes1] == ["green", "green"]
    out1 = capsys.readouterr().out
    assert "would run 2/2 item(s), skipping 0" in out1

    # Change ONLY data/a.txt; run #2 on a PR branch must still execute BOTH
    # items, report 1/2 would run (skipping test_beta.py), and write measures.
    (clone / "data" / "a.txt").write_text("alpha-v2\n", encoding="utf-8")
    run2 = RunContext(
        "github",
        "8102",
        "pull_request",
        "refs/pull/77/merge",
        head_sha="b" * 40,
        head_ref="feat/c3-test",
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: run2)
    monkeypatch.setattr(_runner, "ci_run", lambda: run2)

    outcomes2 = _runner.run_items(
        clone,
        items,
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        shadow=True,
        store=store,
    )
    assert [o.verdict for o in outcomes2] == ["green", "green"]
    out2 = capsys.readouterr().out
    assert "would run 1/2 item(s), skipping 1" in out2

    lines = _store_tasks.show_flow(clone, "measures")
    joined = "\n".join(lines)
    assert "measures: 2 row(s)" in joined
    assert "run=8102" in joined
    assert "1/2 items (50.0%)" in joined

    payload = json.loads(
        _store_tasks.show_flow(clone, "measures", limit=1, as_json=True)[0]
    )
    assert len(payload) == 1
    row = payload[0]
    assert row["measure"] == "selected"
    assert row["run"] == "8102"
    assert row["items-total"] == 2
    assert row["items-selected"] == 1
    assert row["items-skipped"] == 1
    assert row["items-ratio"] == 0.5
    assert row["seconds-total"] > 0
    assert row["reasons"] == {"data/a.txt": 1}


def test_run_items_ignores_tempdir_cleanup_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-item scratch cleanup ignores errors left by root-owned Docker outputs."""
    import tempfile

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )

    seen_flags: list[bool] = []
    real_tempdir = tempfile.TemporaryDirectory

    def _recording_tempdir(*args: Any, **kwargs: Any) -> Any:
        seen_flags.append(bool(kwargs.get("ignore_cleanup_errors", False)))
        return real_tempdir(*args, **kwargs)

    monkeypatch.setattr(tempfile, "TemporaryDirectory", _recording_tempdir)
    outcomes = _runner.run_items(
        repo,
        ["tests/test_ok.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert [o.verdict for o in outcomes] == ["green"]
    assert seen_flags == [True]


def test_run_items_leaves_unrecorded_item_ran_key_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unrecorded items leave an empty ran key so coverage keys by owner closure."""
    from livery.workshop import read_ran_items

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
        lambda root, item, scratch, **kw: (
            _runner.ItemOutcome(item, 0, True, "green", "", "", unrecorded_rs, 0.05),
            scratch / "speed.json",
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
