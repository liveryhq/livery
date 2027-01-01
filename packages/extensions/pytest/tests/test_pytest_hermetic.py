"""Negative and positive hermeticity enforcement tests for `run_items`."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from livery.extensions.pytest import _observer, _runner
from livery.git.testing import seeded
from livery.workshop import discover_packages
from livery.workshop._footprint import inside
from livery.workshop._graph import build_repository_graph, unit_test_reach
from livery.workshop_sdk import PART_CONFIG, Footprint, node_id, scripts_dir


def _build_hermetic_workspace(base: Path) -> None:
    base.mkdir(parents=True, exist_ok=True)
    (base / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n',
        encoding="utf-8",
    )
    (base / ".gitignore").write_text(
        "dist/\n.pytest_cache/\n.workshop/\n", encoding="utf-8"
    )
    (base / ".vscode").mkdir()
    (base / ".vscode" / "settings.json").write_text("{}\n", encoding="utf-8")
    (base / "tracked.txt").write_text("original\n", encoding="utf-8")

    for name in ("alpha", "beta"):
        pkg = base / "packages" / name
        (pkg / "src" / name).mkdir(parents=True)
        (pkg / "tests").mkdir(parents=True)
        (pkg / "workshop.toml").write_text(
            f'name = "{name}"\n',
            encoding="utf-8",
        )
        (pkg / "src" / name / "__init__.py").write_text("", encoding="utf-8")
    (base / "packages" / "beta" / "secret.txt").write_text("hidden\n", encoding="utf-8")

    subprocess.run(["git", "init", "-q", "--initial-branch=main"], cwd=base, check=True)
    subprocess.run(["git", "add", "."], cwd=base, check=True)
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
        cwd=base,
        check=True,
    )


def _init_hermetic_workspace(root: Path) -> None:
    """Create a minimal git-backed workspace with two independent packages."""
    seeded(_build_hermetic_workspace, root)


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
    for item, body, _expected_path in cases:
        (root / item).write_text(
            "from pathlib import Path\ndef test_write():\n    " + body,
            encoding="utf-8",
        )
    outcomes = {
        outcome.item: outcome
        for outcome in _runner.run_items(
            root, [item for item, _body, _path in cases], max_workers=4, record=False
        )
    }
    assert set(outcomes) == {item for item, _body, _path in cases}
    for item, _body, expected_path in cases:
        outcome = outcomes[item]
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


def _write_executable_script(target_dir: Path, stem: str, exit_code: int = 0) -> Path:
    """Create a cross-platform decoy or undeclared executable in *target_dir*."""
    import os

    target_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        script = target_dir / f"{stem}.cmd"
        script.write_text(f"@echo off\r\nexit /b {exit_code}\r\n", encoding="utf-8")
        return script
    script = target_dir / stem
    script.write_text(f"#!/bin/sh\nexit {exit_code}\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def test_decoy_executable_on_outer_path_is_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decoy executable placed on outer PATH cannot be resolved inside run_items."""
    import os
    import shutil

    root = tmp_path / "ws"
    _init_hermetic_workspace(root)
    decoy_dir = tmp_path / "outer-decoy-bin"
    _write_executable_script(decoy_dir, "decoy-outer-tool")
    outer_path = os.pathsep.join([str(decoy_dir), os.environ.get("PATH", "")])
    monkeypatch.setenv("PATH", outer_path)
    assert shutil.which("decoy-outer-tool") is not None

    item = "packages/alpha/tests/test_no_decoy_path.py"
    (root / item).write_text(
        "import os\n"
        "import shutil\n"
        "def test_isolated_path():\n"
        "    assert shutil.which('decoy-outer-tool') is None\n"
        "    raw_parts = os.environ['PATH'].split(os.pathsep)\n"
        "    entries = [os.path.normcase(p) for p in raw_parts if p]\n"
        f"    assert os.path.normcase({str(decoy_dir)!r}) not in entries\n",
        encoding="utf-8",
    )
    (outcome,) = _runner.run_items(root, [item], max_workers=1, record=False)
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr


def test_poisoned_outer_home_gitconfig_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poisoned ~/.gitconfig in outer HOME/XDG_CONFIG_HOME is isolated per item."""
    root = tmp_path / "ws"
    _init_hermetic_workspace(root)
    poison_home = tmp_path / "poisoned-home"
    poison_xdg = poison_home / ".config" / "git"
    poison_xdg.mkdir(parents=True)
    (poison_home / ".gitconfig").write_text(
        "[user]\n\tname = PoisonedOuterHome\n[commit]\n\tgpgsign = true\n",
        encoding="utf-8",
    )
    (poison_xdg / "config").write_text(
        "[user]\n\temail = poisoned@outer.invalid\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(poison_home))
    monkeypatch.setenv("USERPROFILE", str(poison_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(poison_home / ".config"))

    item = "packages/alpha/tests/test_home_sandbox.py"
    (root / item).write_text(
        "import os\n"
        "import subprocess\n"
        "from pathlib import Path\n"
        "def test_scratch_home():\n"
        f"    poison = Path({str(poison_home)!r}).resolve()\n"
        "    cur_home = Path(os.environ['HOME']).resolve()\n"
        "    assert cur_home != poison\n"
        "    home_gcfg = (cur_home / '.gitconfig').read_text(encoding='utf-8')\n"
        "    assert 'PoisonedOuterHome' not in home_gcfg\n"
        "    gcfg = Path(os.environ['GIT_CONFIG_GLOBAL']).resolve()\n"
        "    assert poison not in gcfg.parents\n"
        "    assert os.environ['GIT_CONFIG_NOSYSTEM'] == '1'\n"
        "    res = subprocess.run(\n"
        "        ['git', 'config', '--global', '--list'],\n"
        "        capture_output=True,\n"
        "        text=True,\n"
        "        check=False,\n"
        "    )\n"
        "    assert 'PoisonedOuterHome' not in res.stdout\n"
        "    assert 'poisoned@outer.invalid' not in res.stdout\n",
        encoding="utf-8",
    )
    (outcome,) = _runner.run_items(root, [item], max_workers=1, record=False)
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr


def test_ambient_overrides_and_repo_env_local_scrubbed_unless_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PYTHONPATH, TZ, and .repo.env.local stay out unless [tests] env opts them in."""
    root = tmp_path / "ws"
    _init_hermetic_workspace(root)
    (root / ".repo.env.local").write_text(
        "PRIVATE_LOCAL_SECRET=super-secret\n"
        "OPTED_IN_FLAG=from-local-env\n"
        "CONTAINS_FLAG=present\n",
        encoding="utf-8",
    )
    shared_env = tmp_path / "shared.env"
    shared_env.write_text("PRIVATE_SHARED_SECRET=shared-val\n", encoding="utf-8")
    (root / "packages" / "beta" / "workshop.toml").write_text(
        'name = "beta"\n\n[tests]\nenv = ["OPTED_IN_FLAG", "CONTAINS_FLAG"]\n',
        encoding="utf-8",
    )

    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "rogue-pythonpath"))
    monkeypatch.setenv("MYPYPATH", str(tmp_path / "rogue-mypypath"))
    monkeypatch.setenv("RUFF_CACHE_DIR", str(tmp_path / "rogue-ruff"))
    monkeypatch.setenv("TZ", "Pacific/Kiritimati")
    monkeypatch.setenv("PRIVATE_LOCAL_SECRET", "super-secret")
    monkeypatch.setenv("PRIVATE_SHARED_SECRET", "shared-val")
    monkeypatch.setenv("WORKSHOP_SHARED_ENV_FILE", str(shared_env))
    monkeypatch.setenv("OPTED_IN_FLAG", "from-local-env")
    monkeypatch.setenv("CONTAINS_FLAG", "present")

    item_alpha = "packages/alpha/tests/test_scrubbed_env.py"
    (root / item_alpha).write_text(
        "import os\n"
        "def test_scrubbed():\n"
        "    assert 'PYTHONPATH' not in os.environ\n"
        "    assert 'MYPYPATH' not in os.environ\n"
        "    assert 'RUFF_CACHE_DIR' not in os.environ\n"
        "    assert os.environ['TZ'] == 'UTC'\n"
        "    assert os.environ['LC_ALL'] == 'C.UTF-8'\n"
        "    assert os.environ['LANG'] == 'C.UTF-8'\n"
        "    assert 'PRIVATE_LOCAL_SECRET' not in os.environ\n"
        "    assert 'PRIVATE_SHARED_SECRET' not in os.environ\n"
        "    assert 'OPTED_IN_FLAG' not in os.environ\n",
        encoding="utf-8",
    )

    item_beta = "packages/beta/tests/test_opted_in_env.py"
    (root / item_beta).write_text(
        "import os\n"
        "def test_opted_in():\n"
        "    assert 'PRIVATE_LOCAL_SECRET' not in os.environ\n"
        "    assert 'PRIVATE_SHARED_SECRET' not in os.environ\n"
        "    assert os.environ['OPTED_IN_FLAG'] == 'from-local-env'\n"
        "    assert os.environ.get('OPTED_IN_FLAG') == 'from-local-env'\n"
        "    assert ('CONTAINS_FLAG' in os.environ) is True\n",
        encoding="utf-8",
    )

    outcomes = {
        o.item: o
        for o in _runner.run_items(
            root, [item_alpha, item_beta], max_workers=2, record=False
        )
    }
    out_a = outcomes[item_alpha]
    out_b = outcomes[item_beta]
    assert out_a.verdict == "green", out_a.stdout + out_a.stderr
    assert out_a.read_set is not None
    assert out_a.read_set.env_keys == ()

    assert out_b.verdict == "green", out_b.stdout + out_b.stderr
    assert out_b.read_set is not None
    assert out_b.read_set.env_keys == ("CONTAINS_FLAG", "OPTED_IN_FLAG")


def test_spawning_undeclared_host_binary_fails_red_naming_toolroom_requires(
    tmp_path: Path,
) -> None:
    """Spawning a non-allowlisted host binary fails red naming [toolroom] requires."""
    root = tmp_path / "ws"
    _init_hermetic_workspace(root)
    rogue_dir = tmp_path / "rogue-host-tools"
    rogue_exe = _write_executable_script(rogue_dir, "undeclared-rogue-tool")

    item = "packages/alpha/tests/test_rogue_spawn.py"
    (root / item).write_text(
        "import subprocess\n"
        "def test_spawn_rogue():\n"
        f"    res = subprocess.run([{str(rogue_exe)!r}], check=False)\n"
        "    assert res.returncode == 0\n",
        encoding="utf-8",
    )
    (outcome,) = _runner.run_items(root, [item], max_workers=1, record=False)
    assert outcome.verdict == "red"
    assert outcome.code != 0
    assert "hermeticity violation" in outcome.stderr
    assert "undeclared-rogue-tool" in outcome.stderr
    assert "[toolroom] requires" in outcome.stderr


def test_observer_and_runner_hermetic_helpers_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct unit coverage for _observer and _runner hermetic helper edge branches."""
    import json
    import os
    import shutil
    from types import SimpleNamespace

    # 1. _matches_python_basename free-threaded 't' suffix.
    assert _observer._matches_python_basename("python3.14t") is True
    assert _observer._matches_python_basename("python3.14") is True

    # 2. _resolve_executable relative path with explicit cwd, None cwd, and OSError.
    sub_dir = tmp_path / "relbin"
    rel_tool = _write_executable_script(sub_dir, "myrel")
    rel_arg = f"relbin/{rel_tool.name}"
    assert _observer._resolve_executable(rel_arg, cwd=tmp_path) == str(rel_tool)
    monkeypatch.chdir(tmp_path)
    assert _observer._resolve_executable(rel_arg, cwd=None) == str(rel_tool)

    monkeypatch.setattr(os, "getcwd", lambda: (_ for _ in ()).throw(OSError("no cwd")))
    assert _observer._resolve_executable(rel_arg, cwd=None) == ""
    monkeypatch.undo()

    # 3. _resolve_executable env PATH scanning, shutil.which OSError, relative return.
    env_with_path = {"OTHER": "1", "PATH": str(sub_dir)}
    assert _observer._resolve_executable(rel_tool.name, env=env_with_path) == str(
        rel_tool
    )
    assert _observer._resolve_executable("no-such-bin", env={"OTHER": "1"}) == ""

    monkeypatch.setattr(
        shutil, "which", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("bad which"))
    )
    assert _observer._resolve_executable("git") == ""

    monkeypatch.setattr(shutil, "which", lambda *_a, **_kw: "rel/found")
    assert os.path.isabs(_observer._resolve_executable("git"))
    monkeypatch.setattr(
        os.path, "abspath", lambda _p: (_ for _ in ()).throw(OSError("bad abspath"))
    )
    assert _observer._resolve_executable("git") == "rel/found"
    monkeypatch.undo()

    # 4. _ProcessObserver._on_popen missing executable with & without path sep.
    root = tmp_path / "ws2"
    _init_hermetic_workspace(root)
    obs = _observer._ProcessObserver(root, tmp_path / "traces")
    obs._on_popen((str(tmp_path / "missing" / "nope"), [], None, None))
    obs._on_popen(("completely_missing_bare_tool_xyz", [], None, {"PATH": ""}))
    assert obs.native_tools == set()

    # 5. _install_environ_hooks _record_key busy, bytes key, and non-str/bytes key.
    fake_env: dict[object, str] = {"DECL_KEY": "v"}

    class _FakeEnviron(dict[object, str]):
        pass

    fe = _FakeEnviron(fake_env)
    monkeypatch.setattr(os, "environ", fe)
    _observer._install_environ_hooks(obs, frozenset())
    _observer._install_environ_hooks(obs, frozenset({"DECL_KEY", "BYTES_KEY"}))
    _observer._LOCAL.busy = True
    try:
        _ = fe.get("DECL_KEY")
    finally:
        _observer._LOCAL.busy = False
    assert "DECL_KEY" not in obs.env_keys
    _ = fe.get(b"BYTES_KEY")
    _ = fe.get(123)
    assert "BYTES_KEY" in obs.env_keys
    monkeypatch.undo()

    # 6. collect_raw_reads ignores malformed spawned-tools items and keeps valid ones.
    trace_dir = tmp_path / "agg-traces"
    trace_dir.mkdir()
    (trace_dir / "proc-1-0.json").write_text(
        json.dumps(
            {
                "files": [],
                "spawned-tools": ["not-a-list", ["only-one"], ["git", "/usr/bin/git"]],
                "env-keys": ["K1"],
            }
        ),
        encoding="utf-8",
    )
    raw_reads = _observer.collect_raw_reads(
        trace_dir, root, "packages/alpha/tests/test_x.py"
    )
    assert raw_reads.spawned_tools == (("git", "/usr/bin/git"),)
    assert raw_reads.env_keys == ("K1",)

    # 7. _toml_toolroom_requires malformed & non-list, _declared_tool_reach_for_package.
    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text("= invalid toml\n", encoding="utf-8")
    assert _runner._toml_toolroom_requires(bad_toml) == set()
    non_list_toml = tmp_path / "nonlist.toml"
    non_list_toml.write_text('[toolroom]\nrequires = "not-a-list"\n', encoding="utf-8")
    assert _runner._toml_toolroom_requires(non_list_toml) == set()

    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\n'
        'extensions = ["ext_a", { name = "ext_b" }, {}, "missing_ext"]\n',
        encoding="utf-8",
    )
    ext_toml_dir = root / "packages" / "alpha" / "src" / "alpha"
    (ext_toml_dir / "extension.toml").write_text(
        '[toolroom]\nrequires = ["jq>=1.7"]\n', encoding="utf-8"
    )
    pkgs = discover_packages(root)
    fake_decls = {
        "ext_a": SimpleNamespace(
            requires=("ext_b", ""),
            tools=("rg>=14.0", ""),
            phases={"lint": (SimpleNamespace(tools=("fd", "")),)},
            target_tools={"native": ("cmake>=3.28", "")},
        ),
        "ext_b": SimpleNamespace(
            requires=("ext_a",),
            tools=(),
            phases={},
            target_tools={},
        ),
    }
    monkeypatch.setattr(
        "livery.workshop._extensions.installed_declaration",
        lambda name: fake_decls.get(name),
    )
    reach_tools = _runner._declared_tool_reach_for_package(root, None, pkgs)
    assert {"uv", "git", "jq", "rg", "fd", "cmake"} <= reach_tools

    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[toolroom]\nindex = "packages/alpha/records"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        _runner, "tool_receipts", lambda _r: {"basedpyright": object(), "ty-cli": 1}
    )
    idx_tools = _runner._declared_tool_reach_for_package(root, pkgs[0], ())
    assert {"basedpyright", "ty_cli"} <= idx_tools
    rec_dir = root / "packages" / "alpha" / "records"
    rec_dir.mkdir(parents=True)
    (rec_dir / "docker.jsonl").write_text("{}\n", encoding="utf-8")
    idx_tools_with_records = _runner._declared_tool_reach_for_package(root, pkgs[0], ())
    assert "docker" in idx_tools_with_records
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[toolroom]\nindex = "https://index.example.invalid/v1"\n',
        encoding="utf-8",
    )
    non_pkg_idx = _runner._declared_tool_reach_for_package(root, pkgs[0], ())
    assert "basedpyright" not in non_pkg_idx

    # _preserve_tool_caches handles empty outer home, no-cache home, and warm caches.
    empty_env: dict[str, str] = {}
    _runner._preserve_tool_caches(empty_env, {}, tmp_path / "h0")
    assert empty_env == {}

    bare_outer = tmp_path / "bare-outer"
    bare_outer.mkdir()
    _runner._preserve_tool_caches(
        empty_env, {"HOME": str(bare_outer)}, tmp_path / "h-bare"
    )
    assert empty_env == {}

    fake_outer = tmp_path / "outer-h"
    (fake_outer / ".cache" / "uv").mkdir(parents=True)
    (fake_outer / ".local" / "share" / "uv" / "python").mkdir(parents=True)
    (fake_outer / ".cargo" / "registry").mkdir(parents=True)
    (fake_outer / ".cargo" / "git").mkdir(parents=True)
    (fake_outer / ".cargo" / "config.toml").write_text("bad = 1\n", encoding="utf-8")
    h1 = tmp_path / "h1"
    h1.mkdir()
    c_env: dict[str, str] = {}
    _runner._preserve_tool_caches(c_env, {"HOME": str(fake_outer)}, h1)
    assert c_env["UV_CACHE_DIR"] == str(fake_outer / ".cache" / "uv")
    assert c_env["UV_PYTHON_INSTALL_DIR"] == str(
        fake_outer / ".local" / "share" / "uv" / "python"
    )
    assert (h1 / ".cargo" / "registry").exists()
    assert not (h1 / ".cargo" / "config.toml").exists()
    _runner._preserve_tool_caches(c_env, {"HOME": str(fake_outer)}, h1)

    # 8. _ToolReachPolicy.build and _verify_spawned_native_tools branches.
    store_rg_dir = tmp_path / "store-rg"
    _write_executable_script(store_rg_dir, "rg")
    stamp_bin = _write_executable_script(tmp_path / "sys-stamp", "stamped-tool")
    venv_tool = _write_executable_script(scripts_dir(root / ".venv"), "pytest-helper")
    basetemp_dir = tmp_path / "item-basetemp"
    temp_exe = _write_executable_script(basetemp_dir, "compiled-test-bin")

    fake_cellar_git = _write_executable_script(
        tmp_path / "Cellar" / "git" / "2.56.1" / "bin", "git"
    )
    fake_receipts = {
        "other": {
            "entry_points": ("no_dir_ep",),
            "tool_dir": str(tmp_path / "other-store"),
            "stamp": "",
        },
        "ripgrep": {
            "entry_points": ("rg",),
            "tool_dir": str(store_rg_dir),
            "stamp": "",
        },
        "stamped": {
            "entry_points": ("stamped-ep",),
            "tool_dir": "",
            "stamp": str(stamp_bin),
        },
        "git": {
            "entry_points": ("git",),
            "tool_dir": str(fake_cellar_git.parent),
            "stamp": str(fake_cellar_git),
        },
    }
    assert _runner._tool_install_root(str(store_rg_dir), "ripgrep") is None
    assert _runner._tool_install_root(
        str(tmp_path / "Git" / "cmd" / "git.exe"), "git"
    ) == str(tmp_path / "Git")
    assert _runner._tool_install_root(str(fake_cellar_git), "git") == str(
        tmp_path / "Cellar" / "git" / "2.56.1"
    )
    monkeypatch.setattr(_runner, "tool_receipts", lambda _r: fake_receipts)
    policy = _runner._ToolReachPolicy.build(root, os.environ)
    with monkeypatch.context() as mp:
        mp.setattr("sys.prefix", str(tmp_path / "no-host-toolroom" / ".venv"))
        _ = _runner._ToolReachPolicy.build(root, os.environ)
    (root / ".toolroom").mkdir(exist_ok=True)
    _ = _runner._ToolReachPolicy.build(root, os.environ)
    assert (
        _runner._verify_spawned_native_tools(
            (), basetemp=basetemp_dir, policy=policy, allowed_tools=frozenset()
        )
        == ()
    )

    sub_store_exe = _write_executable_script(store_rg_dir / "libexec", "rg-sub")
    sys_coreutil = str(Path(policy.system_dirs[0]) / "sh")
    sys_docker = str(Path(policy.system_dirs[0]) / "docker")
    violations = _runner._verify_spawned_native_tools(
        [
            ("compiled-test-bin", str(temp_exe)),
            ("pytest-helper", str(venv_tool)),
            ("rg-sub", str(sub_store_exe)),
            ("sh", sys_coreutil),
            ("docker", sys_docker),
            ("stamped-tool", str(stamp_bin)),
        ],
        basetemp=basetemp_dir,
        policy=policy,
        allowed_tools=frozenset({"ripgrep", "docker"}),
    )
    assert violations == (("stamped-tool", str(stamp_bin)),)
