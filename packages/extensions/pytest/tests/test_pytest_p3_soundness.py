"""Phase P3 soundness tests for the pytest observer and unified directory digest."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.pytest import _observer, _runner
from livery.workshop._footprint import dir_listing_digest
from livery.workshop._proved import item_read_set_matches

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_collected_reads_hold_the_listing_digest_the_proof_compares(
    tmp_path: Path,
) -> None:
    """A directory an item listed is digested as the proof digests it again."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("build/\ndist/\nsite/\nnode_modules/\n")
    (repo / "scikit" / "build").mkdir(parents=True)
    (repo / "scikit" / "build" / "core.py").write_text("X = 1\n")
    _git(repo, "add", "-f", ".gitignore", "scikit/build/core.py")
    _git(repo, "commit", "-q", "-m", "seed")

    trace = tmp_path / "trace"
    trace.mkdir()
    (trace / "alive-1-0.flag").write_text("1")
    (trace / "proc-1-0.json").write_text(
        json.dumps({"pid": 1, "ppid": 0, "dirs": ["scikit", "."]})
    )
    raw = _observer.collect_raw_reads(trace, repo, "test_x.py")
    assert raw.dirs == {
        "scikit": dir_listing_digest(repo, "scikit"),
        ".": dir_listing_digest(repo, "."),
    }


def test_terminated_child_and_forked_child_mark_unrecorded(tmp_path: Path) -> None:
    """Terminated Python children and os.fork() children both set unrecorded=True."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)

    # 1. Terminated child: writes alive-*.flag at startup, killed before atexit flush.
    term_test = root / "tests" / "test_terminated_child.py"
    term_test.write_text(
        "import subprocess, sys, time\n"
        "def test_killed_server() -> None:\n"
        "    proc = subprocess.Popen(\n"
        '        [sys.executable, "-c", "import time; print(\'ready\', flush=True);'
        ' time.sleep(60)"],\n'
        "        stdout=subprocess.PIPE,\n"
        "        text=True,\n"
        "    )\n"
        "    assert proc.stdout is not None\n"
        '    assert proc.stdout.readline().strip() == "ready"\n'
        "    proc.kill()\n"
        "    proc.wait(timeout=10)\n",
        encoding="utf-8",
    )

    items = ["tests/test_terminated_child.py"]
    if hasattr(os, "fork"):
        fork_test = root / "tests" / "test_forked_child.py"
        fork_test.write_text(
            "import os\n"
            "def test_fork_os_exit() -> None:\n"
            "    pid = os.fork()\n"
            "    if pid == 0:\n"
            "        os._exit(0)\n"
            "    os.waitpid(pid, 0)\n",
            encoding="utf-8",
        )
        items.append("tests/test_forked_child.py")

    outcomes = _runner.run_items(
        root,
        items,
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert len(outcomes) == len(items)
    for outcome in outcomes:
        assert outcome.verdict == "green", outcome.stdout + outcome.stderr
        assert outcome.read_set is not None
        assert outcome.read_set.unrecorded is True

    # Direct unit test of fork audit event + alive-without-proc on all platforms.
    out_fork = tmp_path / "out_fork"
    out_fork.mkdir()
    obs = _observer._ProcessObserver(root, out_fork)
    obs.write_alive()
    obs.audit("os.fork", ())
    assert obs.forked is True
    assert list(out_fork.glob("forked-*.flag"))
    obs.flush()
    raw_fork = _observer.collect_raw_reads(
        out_fork, root, "tests/test_terminated_child.py"
    )
    assert raw_fork.unrecorded is True

    out_alive_only = tmp_path / "out_alive_only"
    out_alive_only.mkdir()
    (out_alive_only / "alive-10-1.flag").write_text("1", encoding="utf-8")
    (out_alive_only / "alive-20-10.flag").write_text("1", encoding="utf-8")
    (out_alive_only / "proc-10-1.json").write_text(
        json.dumps(
            {
                "pid": 10,
                "ppid": 1,
                "files": [],
                "dirs": [],
                "native-tools": [],
                "lost-child-hook": False,
                "spawned-python-children": 1,
            }
        ),
        encoding="utf-8",
    )
    raw_alive = _observer.collect_raw_reads(
        out_alive_only, root, "tests/test_terminated_child.py"
    )
    assert raw_alive.unrecorded is True


def test_tracked_cache_and_coverage_paths_stay_in_read_set(tmp_path: Path) -> None:
    """Tracked http_cache/ and .coveragerc.jinja stay recorded; untracked drops."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "http_cache").mkdir()
    (repo / "http_cache" / "store.py").write_text("DATA = 'v1'\n", encoding="utf-8")
    (repo / ".coveragerc.jinja").write_text("[run]\nbranch = true\n", encoding="utf-8")
    (repo / ".coverage.sample").write_text("sample = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_tracked_names.py").write_text(
        "from pathlib import Path\n"
        "def test_reads() -> None:\n"
        '    assert "v1" in Path("http_cache/store.py").read_text()\n'
        '    assert "branch" in Path(".coveragerc.jinja").read_text()\n'
        '    assert "sample" in Path(".coverage.sample").read_text()\n',
        encoding="utf-8",
    )
    _git(
        repo,
        "add",
        "-f",
        "http_cache/store.py",
        ".coveragerc.jinja",
        ".coverage.sample",
        "tests/test_tracked_names.py",
    )
    _git(repo, "commit", "-q", "-m", "seed tracked cache and coverage files")

    # Add untracked ephemeral files that must stay out of the read-set.
    (repo / ".ruff_cache").mkdir()
    (repo / ".ruff_cache" / "junk.txt").write_text("junk\n", encoding="utf-8")
    (repo / ".coverage.host.999").write_text("cov\n", encoding="utf-8")

    (outcome,) = _runner.run_items(
        repo,
        ["tests/test_tracked_names.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr
    assert outcome.read_set is not None
    assert outcome.read_set.unrecorded is False
    assert "http_cache/store.py" in outcome.read_set.files
    assert ".coveragerc.jinja" in outcome.read_set.files
    assert ".coverage.sample" in outcome.read_set.files
    assert ".ruff_cache/junk.txt" not in outcome.read_set.files
    assert ".coverage.host.999" not in outcome.read_set.files

    # Editing tracked http_cache/store.py invalidates the item!
    (repo / "http_cache" / "store.py").write_text("DATA = 'v2'\n", encoding="utf-8")
    assert item_read_set_matches(outcome.read_set, repo) == (
        False,
        "http_cache/store.py",
    )


def test_mid_test_file_mutation_marks_unrecorded(tmp_path: Path) -> None:
    """Modifying a repo file after opening it sets unrecorded=True."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "data.txt").write_text("initial\n", encoding="utf-8")
    (root / "tests" / "test_mutate.py").write_text(
        "from pathlib import Path\n"
        "def test_edit_in_place() -> None:\n"
        '    p = Path("data.txt")\n'
        '    assert p.read_text() == "initial\\n"\n'
        '    p.write_text("mutated-content-longer\\n")\n',
        encoding="utf-8",
    )

    (outcome,) = _runner.run_items(
        root,
        ["tests/test_mutate.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert outcome.verdict == "red", outcome.stdout + outcome.stderr
    assert "data.txt" in outcome.stderr
    assert outcome.read_set is not None
    assert outcome.read_set.unrecorded is True
    assert "data.txt" in outcome.read_set.writes

    # Also test stat mismatch in collect_raw_reads (e.g., external modification
    # or deletion before hashing) and differing stats across two processes.
    (root / "watched.txt").write_text("abc\n", encoding="utf-8")
    out_stat = tmp_path / "out_stat"
    out_stat.mkdir()
    (out_stat / "proc-1-0.json").write_text(
        json.dumps(
            {
                "pid": 1,
                "ppid": 0,
                "files": ["watched.txt"],
                "file-stats": {"watched.txt": [999, 12345]},
                "dirs": [],
                "native-tools": [],
                "lost-child-hook": False,
                "spawned-python-children": 0,
            }
        ),
        encoding="utf-8",
    )
    raw_stat = _observer.collect_raw_reads(out_stat, root, "tests/test_mutate.py")
    assert raw_stat.unrecorded is True

    out_gone = tmp_path / "out_gone"
    out_gone.mkdir()
    (out_gone / "proc-1-0.json").write_text(
        json.dumps(
            {
                "pid": 1,
                "ppid": 0,
                "files": ["vanished.txt"],
                "file-stats": {"vanished.txt": [4, 100]},
                "dirs": [],
                "native-tools": [],
                "lost-child-hook": False,
                "spawned-python-children": 0,
            }
        ),
        encoding="utf-8",
    )
    raw_gone = _observer.collect_raw_reads(out_gone, root, "tests/test_mutate.py")
    assert raw_gone.unrecorded is True


def test_pep420_shared_namespace_third_party_dist_resolved_by_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Third-party module sharing first-party PEP 420 namespace lands in dists."""
    root = tmp_path / "repo"
    (root / "packages" / "alpha" / "src" / "livery" / "alpha").mkdir(parents=True)
    first_party = root / "packages" / "alpha" / "src" / "livery" / "alpha" / "mod.py"
    first_party.write_text("X = 1\n", encoding="utf-8")

    site_pkg = tmp_path / "site-packages"
    addon_dir = site_pkg / "livery" / "addon"
    addon_dir.mkdir(parents=True)
    addon_file = addon_dir / "helper.py"
    addon_file.write_text("Y = 2\n", encoding="utf-8")
    addon_pyc = addon_dir / "__pycache__" / "helper.cpython-314.pyc"
    addon_pyc.parent.mkdir()
    addon_pyc.write_bytes(b"")

    out_dir = tmp_path / "obs_ns"
    out_dir.mkdir()
    obs = _observer._ProcessObserver(root, out_dir)
    obs.write_alive()

    from types import ModuleType

    mod_fp = ModuleType("livery.alpha.mod")
    mod_fp.__file__ = str(first_party)
    mod_tp = ModuleType("livery.addon.helper")
    mod_tp.__file__ = str(addon_file)
    monkeypatch.setitem(sys.modules, "livery.alpha.mod", mod_fp)
    monkeypatch.setitem(sys.modules, "livery.addon.helper", mod_tp)
    obs.flush()
    monkeypatch.delitem(sys.modules, "livery.alpha.mod", raising=False)
    monkeypatch.delitem(sys.modules, "livery.addon.helper", raising=False)

    class _FakeDist:
        def __init__(self, name: str, version: str, files: list[str]) -> None:
            self.name = name
            self.version = version
            self.files = files
            self.requires: list[str] = []

        def locate_file(self, path: str) -> Path:
            return site_pkg / path

        def read_text(self, filename: str) -> None:
            del filename

    monkeypatch.setattr(_observer, "_DIST_FILE_CACHE", None)
    monkeypatch.setattr(_observer, "_DIST_GRAPH", None)
    monkeypatch.setattr(
        "importlib.metadata.distributions",
        lambda: [
            _FakeDist("", "0.0", []),
            _FakeDist("livery_addon", "2.4.0", ["livery/addon/helper.py"]),
        ],
    )
    monkeypatch.setattr(_observer, "_dist_versions_by_top", lambda: {})

    raw = _observer.collect_raw_reads(
        out_dir, root, "packages/alpha/src/livery/alpha/mod.py"
    )
    assert raw.unrecorded is False
    assert raw.dists == {"livery-addon": "2.4.0"}
    # Also verify .pyc -> .py fallback lookup.
    assert _observer._lookup_external_dist(
        str(addon_pyc), _observer._dist_by_file()
    ) == ("livery-addon", "2.4.0")


@pytest.mark.parametrize("linked", [True, False])
def test_a_distribution_s_files_resolve_through_links_and_once_per_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    """A linked install resolves each file; a copied one each folder, once."""
    site = tmp_path / "site"
    wheel = tmp_path / "wheel"
    names = ["addon/a.py", "addon/b.py", "addon-1.0.dist-info/METADATA"]
    for name in names:
        source = (wheel if linked else site) / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("Name: addon\nVersion: 1.0\n")
        if linked:
            target = site / name
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                target.symlink_to(source)
            except OSError:
                pytest.skip("this host makes no links")
    script = site / "bin" / "addon"
    script.parent.mkdir()
    script.write_text("")
    # The script comes first, as an installer that sorts its record writes it.
    (site / "addon-1.0.dist-info" / "RECORD").write_text(
        "".join(f"{name},,\n" for name in ["bin/addon", *names]) + "\n"
    )
    (found,) = importlib.metadata.distributions(path=[str(site)])
    resolved: list[str] = []
    realpath = os.path.realpath

    def counted(path: str) -> str:
        resolved.append(path)
        return realpath(path)

    monkeypatch.setattr(os.path, "realpath", counted)
    files = list(_observer._installed_files(found))
    home = wheel if linked else site
    assert files == [
        realpath(script),
        *(realpath(home / name) for name in names),
    ]
    # Three folders, and the four files only where they are links.
    assert len(resolved) == (7 if linked else 3)


def test_missing_file_exists_and_is_file_probes_invalidate_item(
    tmp_path: Path,
) -> None:
    """Probing a missing repo file via Path.exists()/is_file() records it absent."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "cfg").mkdir()
    (root / "tests" / "test_probe.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "def test_missing_probes() -> None:\n"
        '    assert not Path("cfg/optional.toml").exists()\n'
        '    assert not Path("cfg/extra.ini").is_file()\n'
        '    assert not Path("cfg/missing_dir").is_dir()\n'
        '    assert not Path("cfg").is_file()\n'
        '    assert not os.path.lexists("cfg/link.cfg")\n',
        encoding="utf-8",
    )

    (outcome,) = _runner.run_items(
        root,
        ["tests/test_probe.py"],
        pytest_args=("-o", "addopts="),
        max_workers=1,
    )
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr
    assert outcome.read_set is not None
    assert outcome.read_set.unrecorded is False
    assert "cfg/optional.toml" in outcome.read_set.absent
    assert "cfg/extra.ini" in outcome.read_set.absent
    assert "cfg/missing_dir" in outcome.read_set.absent
    assert "cfg/link.cfg" in outcome.read_set.absent
    assert "cfg" not in outcome.read_set.absent
    # Framework probes through Python 3.14 frozen genericpath/posixpath/ntpath
    # and shutil (pytest cacheprovider) must not leak into absent read-sets.
    assert not any(
        p.endswith(
            (
                ".pytest.ini",
                ".pytest.toml",
                "pyvenv.cfg",
                "conda-meta/history",
            )
        )
        or p.startswith("pytest-cache-files-")
        for p in outcome.read_set.absent
    )
    assert item_read_set_matches(outcome.read_set, root) == (True, "")

    # Creating the probed file invalidates the recorded item read-set!
    (root / "cfg" / "optional.toml").write_text("flag = true\n", encoding="utf-8")
    assert item_read_set_matches(outcome.read_set, root) == (
        False,
        "cfg/optional.toml",
    )


def test_observer_p3_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover edge branches in P3 observer stat, open, fork, and collection paths."""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    target = root / "src" / "item.py"
    target.write_text("x = 1\n", encoding="utf-8")
    inside_out = root / "obs_dir"
    inside_out.mkdir()

    # _is_framework_stat_probe max_depth exhaustion returns False.
    assert _observer._is_framework_stat_probe(max_depth=0) is False

    # _ProcessObserver ignores paths inside out_dir when out_dir is under root.
    obs = _observer._ProcessObserver(root, inside_out)
    assert obs._normalize(str(inside_out / "alive-1-0.flag"), allow_root=False) is None

    # mark_forked suppresses OSError when out_dir does not exist.
    missing_obs = _observer._ProcessObserver(root, tmp_path / "no_such_dir")
    missing_obs.mark_forked()
    assert missing_obs.forked is True

    # _on_stat_miss guards: busy, non-path, empty string, duplicate, framework.
    _observer._LOCAL.busy = True
    obs._on_stat_miss(str(root / "missing_busy.txt"))
    _observer._LOCAL.busy = False
    obs._on_stat_miss(123)
    obs._on_stat_miss("")
    with monkeypatch.context() as mp:
        mp.setattr(_observer, "_is_framework_stat_probe", lambda: True)
        obs._on_stat_miss(str(root / "missing_fw.txt"))
    assert "missing_fw.txt" not in obs.absent
    obs._on_stat_miss(str(root / "missing_a.txt"))
    obs._on_stat_miss(str(root / "missing_a.txt"))
    assert "missing_a.txt" in obs.absent

    # _on_open write/mutation branches: r+, O_RDWR, write-only after read,
    # seen-key write, missing file stat, and changed stat on second open.
    obs.audit("open", (str(target), "r", 0))
    obs.audit("open", (str(target), "r+", 0))
    obs.audit("open", (str(target), "w", 0))
    obs.audit("open", (str(target), None, os.O_RDWR))
    obs.audit("open", (str(target), None, os.O_RDONLY))
    obs.audit("open", (str(target), "", 0))
    outside_f = tmp_path / "outside_seen.txt"
    outside_f.write_text("out\n", encoding="utf-8")
    obs.audit("open", (str(outside_f), "r", 0))
    obs.audit("open", (str(outside_f), "r+", 0))
    assert "src/item.py" in obs.mutated_files

    obs2 = _observer._ProcessObserver(root, inside_out)
    obs2.audit("open", (str(root / "src" / "missing_open.py"), "r", 0))
    assert "src/missing_open.py" in obs2.files
    assert "src/missing_open.py" not in obs2.file_stats
    obs2.audit("open", (str(target), "r", 0))
    target.write_text("x = 123456789\n", encoding="utf-8")
    monkeypatch.chdir(root)
    obs2.audit("open", ("src/item.py", "r", 0))
    assert "src/item.py" in obs2.mutated_files

    # _install_stat_hooks dir_fd pass-through and Windows nt._path_* fast-path.
    orig_stat = os.stat
    orig_lstat = os.lstat
    orig_exists = os.path.exists
    orig_lexists = os.path.lexists
    orig_isfile = os.path.isfile
    orig_isdir = os.path.isdir
    try:
        # Simulate Windows nt._path_* probes that bypass os.stat completely.
        def _win_exists(path: str | bytes | os.PathLike[str]) -> bool:
            return os.fsdecode(path).endswith("src")

        def _win_false(path: object) -> bool:
            del path
            return False

        os.path.__dict__["exists"] = _win_exists
        os.path.__dict__["lexists"] = _win_false
        os.path.__dict__["isfile"] = _win_false
        os.path.__dict__["isdir"] = _win_false
        _observer._install_stat_hooks(obs2)
        assert not os.path.exists("win_exists.toml")
        assert not os.path.lexists("win_lexists.toml")
        assert not os.path.isfile("win_isfile.toml")
        assert not os.path.isfile("src")  # exists as dir -> not absent
        assert not os.path.isdir("win_isdir")
        assert "win_exists.toml" in obs2.absent
        assert "win_lexists.toml" in obs2.absent
        assert "win_isfile.toml" in obs2.absent
        assert "win_isdir" in obs2.absent
        assert "src" not in obs2.absent
        with monkeypatch.context() as mp:

            def _boom_stat(path: object, **kw: object) -> os.stat_result:
                raise FileNotFoundError(str(path))

            mp.setattr(_observer, "_ORIG_STAT", _boom_stat)
            mp.setattr(_observer, "_ORIG_LSTAT", _boom_stat)
            _observer._install_stat_hooks(obs2)
            with pytest.raises(FileNotFoundError):
                os.stat("dirfd_miss.txt", dir_fd=0)
            with pytest.raises(FileNotFoundError):
                os.lstat("dirfd_lmiss.txt", dir_fd=0)
    finally:
        os.stat = orig_stat
        os.lstat = orig_lstat
        os.path.__dict__["exists"] = orig_exists
        os.path.__dict__["lexists"] = orig_lexists
        os.path.__dict__["isfile"] = orig_isfile
        os.path.__dict__["isdir"] = orig_isdir

    # collect_raw_reads: conflicting file-stats across procs, malformed stat entry,
    # absent entry already in present_files or now existing on disk, and stat OSError.
    out_c = tmp_path / "out_c"
    out_c.mkdir()
    existing_extra = root / "src" / "now_exists.py"
    existing_extra.write_text("ok = 1\n", encoding="utf-8")
    (out_c / "proc-1-0.json").write_text(
        json.dumps(
            {
                "pid": 1,
                "ppid": 0,
                "files": ["src/item.py"],
                "absent": ["src/item.py", "src/now_exists.py", ".ruff_cache/x"],
                "file-stats": {
                    "src/item.py": [1, 1],
                    "src/same.py": [5, 5],
                    "bad": ["not", "ints"],
                },
                "dirs": [],
                "native-tools": [],
                "lost-child-hook": False,
                "spawned-python-children": 0,
            }
        ),
        encoding="utf-8",
    )
    (out_c / "proc-2-1.json").write_text(
        json.dumps(
            {
                "pid": 2,
                "ppid": 1,
                "files": ["src/item.py"],
                "file-stats": {"src/item.py": [2, 2], "src/same.py": [5, 5]},
                "dirs": [],
                "native-tools": [],
                "lost-child-hook": False,
                "spawned-python-children": 0,
            }
        ),
        encoding="utf-8",
    )
    raw_c = _observer.collect_raw_reads(out_c, root, "src/item.py")
    assert raw_c.unrecorded is True
    assert "src/item.py" not in raw_c.absent
    assert "src/now_exists.py" not in raw_c.absent

    # stat OSError during collect_raw_reads sets unrecorded=True cleanly.
    out_err = tmp_path / "out_err"
    out_err.mkdir()
    (out_err / "proc-1-0.json").write_text(
        json.dumps(
            {
                "pid": 1,
                "ppid": 0,
                "files": ["src/item.py"],
                "dirs": [],
                "native-tools": [],
                "lost-child-hook": False,
                "spawned-python-children": 0,
            }
        ),
        encoding="utf-8",
    )
    real_read_bytes = Path.read_bytes

    def _fail_read(self: Path) -> bytes:
        if self.name == "item.py":
            raise OSError("unreadable")
        return real_read_bytes(self)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_bytes", _fail_read)
        raw_err = _observer.collect_raw_reads(out_err, root, "src/item.py")
    assert raw_err.unrecorded is True

    # Also test native_tool_versions population alongside native_tools.
    (root / "toolroom.lock").write_text(
        '[tools.git]\nversion = "2.48.0"\n', encoding="utf-8"
    )
    raw_nt = _observer.RawReads(
        files={}, absent=(), dirs={}, dists={}, native_tools=("git",), unrecorded=False
    )
    merged = _runner._merge_extra_reads(raw_nt, root, "src/item.py")
    assert merged.native_tools == ("git",)
    assert "git" in merged.native_tool_versions
