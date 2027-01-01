"""Per-item recording and observer hook (Phase C2): refusals and fallbacks first."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from extensions_pytest_observer import (
    _bare_and_clone,
    _desk_store,
)
from livery.extensions.pytest import _observer, _runner
from livery.workshop import _proved
from livery.workshop._footprint import ItemReadSet
from livery.workshop._proved import item_read_set_matches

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


def test_importlib_metadata_and_pytest_collection_do_not_record_repo_dirs(
    tmp_path: Path,
) -> None:
    """Pytest collection descent and importlib.metadata scans skip repo dirs."""
    root = tmp_path / "repo"
    test_dir = root / "packages" / "sample" / "tests"
    test_dir.mkdir(parents=True)
    (root / "packages" / "sample" / "workshop.toml").write_text("", encoding="utf-8")
    (test_dir / "test_nested.py").write_text(
        "import importlib.metadata, sys\n"
        "def test_metadata_scan() -> None:\n"
        '    sys.path.insert(0, "")\n'
        f"    sys.path.insert(0, {str(root)!r})\n"
        "    list(importlib.metadata.distributions())\n"
        "    list(importlib.metadata.entry_points())\n",
        encoding="utf-8",
    )

    (outcome,) = _runner.run_items(
        root,
        ["packages/sample/tests/test_nested.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr
    assert outcome.read_set is not None
    assert "." not in outcome.read_set.dirs
    assert "packages" not in outcome.read_set.dirs
    assert "packages/sample" not in outcome.read_set.dirs


def test_direct_listdir_and_scandir_of_repo_root_still_record_dot(
    tmp_path: Path,
) -> None:
    """Explicit os.listdir / os.scandir on repo root from user code records '.'."""
    root = tmp_path / "repo"
    test_dir = root / "packages" / "sample" / "tests"
    test_dir.mkdir(parents=True)
    (test_dir / "test_listdir_root.py").write_text(
        "import os\n"
        "def test_listdir() -> None:\n"
        '    assert "packages" in os.listdir(".")\n',
        encoding="utf-8",
    )
    (test_dir / "test_scandir_root.py").write_text(
        "import os\n"
        "def test_scandir() -> None:\n"
        '    with os.scandir(".") as it:\n'
        '        assert any(entry.name == "packages" for entry in it)\n',
        encoding="utf-8",
    )

    outcomes = _runner.run_items(
        root,
        [
            "packages/sample/tests/test_listdir_root.py",
            "packages/sample/tests/test_scandir_root.py",
        ],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert len(outcomes) == 2
    for outcome in outcomes:
        assert outcome.verdict == "green", outcome.stdout + outcome.stderr
        assert outcome.read_set is not None
        assert "." in outcome.read_set.dirs
