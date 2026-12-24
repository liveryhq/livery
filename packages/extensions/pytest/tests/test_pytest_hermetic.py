"""Negative and positive hermeticity enforcement tests for `run_items`."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery.extensions.pytest import _observer, _runner
from livery.workshop import (
    PART_CONFIG,
    Footprint,
    build_repository_graph,
    discover_packages,
    inside,
    node_id,
    unit_test_reach,
)


def _init_hermetic_workspace(root: Path) -> None:
    """Create a minimal git-backed workspace with two independent packages."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n',
        encoding="utf-8",
    )
    (root / ".gitignore").write_text(
        "dist/\n.pytest_cache/\n.workshop/\n", encoding="utf-8"
    )
    (root / ".vscode").mkdir()
    (root / ".vscode" / "settings.json").write_text("{}\n", encoding="utf-8")
    (root / "tracked.txt").write_text("original\n", encoding="utf-8")

    for name in ("alpha", "beta"):
        pkg = root / "packages" / name
        (pkg / "src" / name).mkdir(parents=True)
        (pkg / "tests").mkdir(parents=True)
        (pkg / "workshop.toml").write_text(
            f'name = "{name}"\nextensions = []\n',
            encoding="utf-8",
        )
        (pkg / "src" / name / "__init__.py").write_text("", encoding="utf-8")
    (root / "packages" / "beta" / "secret.txt").write_text("hidden\n", encoding="utf-8")

    subprocess.run(["git", "init", "-q", "--initial-branch=main"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        cwd=root,
        check=True,
    )


def test_forced_out_of_reach_sibling_read_fails_immediately(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    _init_hermetic_workspace(root)
    item = "packages/alpha/tests/test_leak.py"
    (root / item).write_text(
        "from pathlib import Path\n"
        "def test_leak():\n"
        f"    target = {str(root / 'packages/beta/secret.txt')!r}\n"
        "    assert Path(target).read_text() == 'hidden\\n'\n",
        encoding="utf-8",
    )
    (outcome,) = _runner.run_items(root, [item], max_workers=1, record=False)
    assert outcome.verdict == "red"
    assert outcome.code != 0
    assert (
        "hermeticity violation in packages/alpha/tests/test_leak.py" in outcome.stderr
    )
    assert "packages/beta/secret.txt" in outcome.stderr
    assert "packages/beta:config" in outcome.stderr
    assert "pyproject.toml" in outcome.stderr


def test_forced_vscode_read_fails_immediately(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    _init_hermetic_workspace(root)
    item = "packages/alpha/tests/test_vscode.py"
    (root / item).write_text(
        "from pathlib import Path\n"
        "def test_vscode():\n"
        f"    target = {str(root / '.vscode/settings.json')!r}\n"
        "    assert Path(target).read_text() == '{{}}\\n'\n",
        encoding="utf-8",
    )
    (outcome,) = _runner.run_items(root, [item], max_workers=1, record=False)
    assert outcome.verdict == "red"
    assert outcome.code != 0
    assert ".vscode/settings.json" in outcome.stderr

    # Even workspace tests (full graph.nodes) may never read .vscode/**.
    pkgs = discover_packages(root)
    graph = build_repository_graph(root, pkgs)
    ok, violations = inside(
        Footprint(files={".vscode/settings.json": "a" * 64}),
        unit_test_reach(graph, None),
        graph.locate,
    )
    assert ok is False
    assert violations == (".vscode/settings.json",)


def test_forced_checkout_writes_fail_immediately(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    _init_hermetic_workspace(root)

    cases = [
        (
            "packages/alpha/tests/test_write_tracked.py",
            f"Path({str(root / 'tracked.txt')!r}).write_text('mutated\\n')\n",
            "tracked.txt",
        ),
        (
            "packages/alpha/tests/test_write_ignored.py",
            f"d = Path({str(root / 'dist')!r})\n"
            "    d.mkdir(exist_ok=True)\n"
            "    (d / 'out.txt').write_text('x')\n",
            "dist/out.txt",
        ),
        (
            "packages/alpha/tests/test_write_untracked.py",
            f"Path({str(root / 'untracked_leak.txt')!r}).write_text('bad\\n')\n",
            "untracked_leak.txt",
        ),
        (
            "packages/alpha/tests/test_mkdir_untracked.py",
            f"Path({str(root / 'untracked_dir')!r}).mkdir()\n",
            "untracked_dir",
        ),
    ]
    for item, body, expected_path in cases:
        (root / item).write_text(
            "from pathlib import Path\ndef test_write():\n    " + body,
            encoding="utf-8",
        )
        (outcome,) = _runner.run_items(root, [item], max_workers=1, record=False)
        assert outcome.verdict == "red", (item, outcome.stdout, outcome.stderr)
        assert outcome.code != 0
        assert f"hermeticity violation in {item}" in outcome.stderr
        assert expected_path in outcome.stderr
        assert "tmp_path" in outcome.stderr


def test_allowed_cache_and_tmp_path_writes_pass(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    _init_hermetic_workspace(root)
    item = "packages/alpha/tests/test_clean_writes.py"
    (root / item).write_text(
        "from pathlib import Path\n"
        "def test_clean_writes(tmp_path: Path):\n"
        "    (tmp_path / 'ok.txt').write_text('ok')\n"
        f"    pc = Path({str(root / '.pytest_cache')!r}); pc.mkdir(exist_ok=True)\n"
        "    (pc / 'marker').write_text('ok')\n"
        f"    ws = Path({str(root / '.workshop')!r}); ws.mkdir(exist_ok=True)\n"
        "    (ws / 'marker').write_text('ok')\n",
        encoding="utf-8",
    )
    (outcome,) = _runner.run_items(root, [item], max_workers=1, record=False)
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr
    assert outcome.read_set is not None
    assert outcome.read_set.writes == ()


def test_inside_root_dir_listing_and_prune_sys_path(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    _init_hermetic_workspace(root)
    pkgs = discover_packages(root)
    graph = build_repository_graph(root, pkgs)

    ok_root, viol_root = inside(
        Footprint(dirs={".": "a" * 64}),
        frozenset({node_id(".", PART_CONFIG)}),
        graph.locate,
    )
    assert ok_root is True
    assert viol_root == ()

    bad_root, bad_viol = inside(
        Footprint(dirs={".": "a" * 64}),
        frozenset(),
        graph.locate,
    )
    assert bad_root is False
    assert bad_viol == (".",)

    # Direct unit test of _is_allowed_write_relative.
    assert _observer._is_allowed_write_relative(".workshop/state") is True
    assert _observer._is_allowed_write_relative(".pytest_cache/v") is True
    assert _observer._is_allowed_write_relative(".venv/lib") is True
    assert _observer._is_allowed_write_relative("dist/out.txt") is False
    assert (
        _observer._is_allowed_write_relative("packages/alpha/__pycache__/x.txt")
        is False
    )


def test_observer_bytecode_prune_write_target_and_audit_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    # _is_importlib_bytecode_write: False in normal frame, True in rewrite.py frame.
    assert _observer._is_importlib_bytecode_write() is False
    namespace: dict[str, object] = {"check": _observer._is_importlib_bytecode_write}
    code = compile(
        "def _run():\n    return check()\nresult = _run()\n",
        "/_pytest/assertion/rewrite.py",
        "exec",
    )
    exec(code, namespace)
    assert namespace["result"] is True

    # _prune_sys_path edge branches (restoring sys.path via monkeypatch).
    root = tmp_path / "ws"
    root.mkdir()
    allowed = root / "packages" / "alpha" / "src"
    sibling = root / "packages" / "beta" / "src"
    venv = root / ".venv" / "lib"
    outside = tmp_path / "outside"
    for directory in (allowed, sibling, venv, outside):
        directory.mkdir(parents=True)
    obs = _observer._ProcessObserver(root, tmp_path / "out")

    monkeypatch.setattr(sys, "path", [str(allowed), str(sibling)])
    _observer._prune_sys_path(obs._root_cmp, obs._root_prefix_cmp, [""])
    assert sys.path == [str(allowed), str(sibling)]

    monkeypatch.setattr(
        sys,
        "path",
        ["", str(venv), str(allowed), str(sibling), str(outside)],
    )
    _observer._prune_sys_path(obs._root_cmp, obs._root_prefix_cmp, ["", str(allowed)])
    assert sys.path == ["", str(venv), str(allowed), str(outside)]

    # _normalize_write_target edge branches.
    assert obs._normalize_write_target(123) is None
    assert obs._normalize_write_target("") is None
    assert obs._normalize_write_target("<stdin>") is None
    monkeypatch.chdir(root)
    assert obs._normalize_write_target("rel.txt") == "rel.txt"
    assert obs._normalize_write_target(str(root / "packages" / ".." / "up.txt")) == (
        "up.txt"
    )
    assert obs._normalize_write_target(str(tmp_path / "out" / "flag")) is None
    assert obs._normalize_write_target(str(root)) == "."
    assert obs._normalize_write_target(str(outside / "file.txt")) is None
    assert obs._normalize_write_target(str(root / ".workshop" / "state")) is None
    assert obs._normalize_write_target(str(root / "tracked.txt")) == "tracked.txt"

    # audit() mutation event arities.
    mkdir_target = root / "d1"
    rename_src = root / "r1"
    rename_dst = root / "r2"
    link_dst = root / "l2"
    obs.audit("os.mkdir", ())
    obs.audit("os.mkdir", (str(mkdir_target),))
    obs.audit("os.rename", ())
    obs.audit("os.rename", (str(rename_src),))
    obs.audit("os.rename", (str(rename_src), str(rename_dst)))
    obs.audit("os.symlink", (str(outside),))
    obs.audit("os.symlink", (str(outside), str(link_dst)))
    assert obs.writes == {
        "d1",
        "r1",
        "r2",
        "l2",
    }
