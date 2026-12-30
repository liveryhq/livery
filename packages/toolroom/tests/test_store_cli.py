"""Standalone `toolroom` CLI tests: end-to-end multi-version, wheel isolation, coverage."""

from __future__ import annotations

import io
import os
import platform
import shutil
import stat
import subprocess
import sys
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from livery.strongroom import Store as ObjectStore
from livery.strongroom import digest_of
from livery.toolroom import (
    LOCK_FILE,
    Artifact,
    Catalogue,
    Env,
    Graph,
    Home,
    Layout,
    Lock,
    Record,
    RecordDelta,
    Surface,
    __version__,
    _cli,
    default_home,
    host_key,
)

HERE = host_key(platform.system(), platform.machine())
REPO_ROOT = Path(__file__).resolve().parents[3]


def _zip_executable(name: str, version: str) -> bytes:
    """A zip holding a real runnable script (`name` on POSIX, `name.cmd` on Windows)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if sys.platform == "win32":
            info = zipfile.ZipInfo(f"bin/{name}.cmd", date_time=(2026, 1, 1, 0, 0, 0))
            zf.writestr(info, f"@echo {name} {version}\r\n".encode())
        else:
            info = zipfile.ZipInfo(f"bin/{name}", date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = (stat.S_IFREG | 0o755) << 16
            zf.writestr(info, f"#!/bin/sh\necho '{name} {version}'\n".encode())
    return buf.getvalue()


def _entry_name(name: str) -> str:
    return f"bin/{name}.cmd" if sys.platform == "win32" else f"bin/{name}"


def _make_tea_records(
    records_dir: Path, mirror_dir: Path, versions: tuple[str, ...]
) -> None:
    store = ObjectStore.create(mirror_dir)
    deltas: list[RecordDelta] = []
    for seq, ver in enumerate(versions, start=1):
        payload = _zip_executable("tea", ver)
        digest = store.put(payload)
        deltas.append(
            RecordDelta(
                seq,
                ver,
                "2026-01-01",
                {HERE: Artifact(f"https://origin.test/tea-{ver}.zip", digest.encoded)},
            )
        )
    Record(
        "tea",
        kind="download",
        mode="link",
        hosts=(HERE,),
        layout=Layout(entry_points=(_entry_name("tea"),), paths=("bin",)),
        deltas=tuple(deltas),
    ).save(records_dir)


def test_cli_end_to_end_multiversion_and_remove_keeps_store_views(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Lock, create `.toolroom/`, emit, check, run, remove, and run a named alt env."""
    records_dir = tmp_path / "records"
    mirror_dir = tmp_path / "mirror"
    home_dir = tmp_path / "home"
    _make_tea_records(records_dir, mirror_dir, ("1.0.0", "2.0.0"))

    proj = tmp_path / "project"
    proj.mkdir()
    (proj / "toolroom.toml").write_text(
        "[toolroom]\n"
        f'index = "{records_dir.as_posix()}"\n'
        f'sources = ["{mirror_dir.as_posix()}"]\n'
        f'hosts = ["{HERE}"]\n'
        'requires = ["tea>=1.0"]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(proj)

    # 1. `toolroom lock` resolves newest eligible version (2.0.0) into toolroom.lock.
    assert _cli.main(["--home", str(home_dir), "lock", "--no-graphs"]) == 0
    assert "toolroom.lock: 1 tool(s)" in capsys.readouterr().out
    lock = Lock.load(proj / LOCK_FILE)
    assert lock.tools["tea"].version == "2.0.0"

    # 2. `toolroom create` provisions `.toolroom/` offline from mirror.
    assert _cli.main(["--home", str(home_dir), "create", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "installed tea" in out
    assert (proj / ".toolroom" / "state.cbor").is_file()
    assert (proj / ".toolroom" / "bin").is_dir()

    # Second create is idempotent ("up to date").
    assert _cli.main(["--home", str(home_dir), "create", "--offline"]) == 0
    assert "up to date" in capsys.readouterr().out

    # 3. `toolroom env` emits POSIX, Windows, and isolated activation commands.
    assert _cli.main(["--home", str(home_dir), "env", "--shell", "posix"]) == 0
    assert "export PATH=" in capsys.readouterr().out
    assert _cli.main(["--home", str(home_dir), "env", "--shell", "windows"]) == 0
    assert "$env:PATH =" in capsys.readouterr().out
    assert (
        _cli.main(["--home", str(home_dir), "env", "--shell", "posix", "--isolated"])
        == 0
    )
    iso_out = capsys.readouterr().out
    assert "export PATH=" in iso_out and '"$PATH"' not in iso_out

    # 3b. `toolroom status` renders human summary and deterministic JSON.
    import json

    assert _cli.main(["--home", str(home_dir), "status"]) == 0
    status_text = capsys.readouterr().out
    assert "schema: 1" in status_text and "tea@2.0.0" in status_text
    assert _cli.main(["--home", str(home_dir), "status", "--json"]) == 0
    status_json = json.loads(capsys.readouterr().out)
    assert status_json["schema"] == 1
    assert status_json["fp"].startswith("sha256:")
    assert status_json["lock_sha"].startswith("sha256:")
    assert status_json["receipts"]["tea"]["digest"].startswith("sha256:")
    assert status_json["receipts"]["tea"]["tree"].startswith("sha256:")

    # 4. `toolroom check` verifies receipts and exits 0.
    assert _cli.main(["--home", str(home_dir), "check"]) == 0
    assert "tea: ok" in capsys.readouterr().out

    # 5. `toolroom run -- tea --version` executes the locked 2.0.0 binary.
    assert _cli.main(["--home", str(home_dir), "run", "--", "tea", "--version"]) == 0
    # Run via subprocess to capture child stdout cleanly as well.
    paths, extra_env = Env.for_project(proj).emission()
    assert paths and not extra_env
    run_env = dict(os.environ)
    run_env["PATH"] = os.pathsep.join([*paths, run_env.get("PATH", "")])
    tea_exe = shutil.which("tea", path=run_env["PATH"])
    assert tea_exe is not None
    res = subprocess.run(
        [tea_exe, "--version"], env=run_env, capture_output=True, text=True, check=True
    )
    assert "tea 2.0.0" in res.stdout

    # 6. `toolroom remove` deletes `.toolroom/` while `Home.tools/tea@2.0.0-...` remains.
    assert _cli.main(["--home", str(home_dir), "remove"]) == 0
    assert "removed" in capsys.readouterr().out
    assert not (proj / ".toolroom").exists()
    locked_dep = Lock.load(proj / LOCK_FILE).tools["tea"].hosts[HERE]
    assert Home(home_dir).tool_dir("tea", "2.0.0", locked_dep).is_dir()
    # Second remove reports not present.
    assert _cli.main(["--home", str(home_dir), "remove"]) == 0
    assert "not present" in capsys.readouterr().out

    # 7. Second lock pinning 1.0.0 in a named env `--name alt`, listed by `toolroom list`.
    alt_dir = tmp_path / "alt-proj"
    alt_dir.mkdir()
    alt_cfg = alt_dir / "toolroom.toml"
    alt_cfg.write_text(
        "[toolroom]\n"
        f'index = "{records_dir.as_posix()}"\n'
        f'sources = ["{mirror_dir.as_posix()}"]\n'
        f'hosts = ["{HERE}"]\n'
        'requires = ["tea"]\n',
        encoding="utf-8",
    )
    # Seed a lock pinned at 1.0.0 so `toolroom lock` without `--relock` keeps 1.0.0.
    alt_lock = Lock(
        (HERE,),
        {
            "tea": Lock.load(proj / LOCK_FILE).tools["tea"],
        },
    )
    # Build an explicit 1.0.0 lock by locking against a 1.0.0-only record first,
    # or writing a pinned lock and confirming `--relock` upgrades it later.
    v1_records = tmp_path / "v1-records"
    v1_mirror = tmp_path / "v1-mirror"
    _make_tea_records(v1_records, v1_mirror, ("1.0.0",))
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "lock",
                str(alt_dir),
                "--index",
                str(v1_records),
                "--no-graphs",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert Lock.load(alt_dir / LOCK_FILE).tools["tea"].version == "1.0.0"

    assert _cli.main(["--home", str(home_dir), "list"]) == 0
    assert "no named environments" in capsys.readouterr().out

    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "create",
                "--name",
                "alt",
                "--config",
                str(alt_cfg),
                "--lock",
                str(alt_dir / LOCK_FILE),
                "--offline",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert _cli.main(["--home", str(home_dir), "list"]) == 0
    listed = capsys.readouterr().out
    assert "alt" in listed and "tea@1.0.0" in listed

    # `toolroom check alt` resolves the lock recorded in `toolroom.json`.
    assert _cli.main(["--home", str(home_dir), "check", "alt"]) == 0
    assert "tea: ok" in capsys.readouterr().out

    # `toolroom run alt -- tea --version` runs 1.0.0 from the named env.
    assert (
        _cli.main(["--home", str(home_dir), "run", "alt", "--", "tea", "--version"])
        == 0
    )
    alt_paths, _ = Env.named(Home(home_dir), "alt").emission()
    alt_env = dict(os.environ)
    alt_env["PATH"] = os.pathsep.join([*alt_paths, alt_env.get("PATH", "")])
    alt_exe = shutil.which("tea", path=alt_env["PATH"])
    assert alt_exe is not None
    res_alt = subprocess.run(
        [alt_exe, "--version"], env=alt_env, capture_output=True, text=True, check=True
    )
    assert "tea 1.0.0" in res_alt.stdout

    # `toolroom lock --relock` upgrades alt_dir's lock from 1.0.0 to 2.0.0.
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "lock",
                str(alt_dir),
                "--relock",
                "--no-graphs",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert Lock.load(alt_dir / LOCK_FILE).tools["tea"].version == "2.0.0"
    # Now `toolroom check alt` detects the version drift (receipt 1.0.0 vs lock 2.0.0).
    assert _cli.main(["--home", str(home_dir), "check", "alt"]) == 1
    assert "receipt 1.0.0, lock 2.0.0" in capsys.readouterr().out

    # `toolroom remove alt` removes the named env; list is empty again.
    assert _cli.main(["--home", str(home_dir), "remove", "alt"]) == 0
    capsys.readouterr()
    assert _cli.main(["--home", str(home_dir), "list"]) == 0
    assert "no named environments" in capsys.readouterr().out
    del alt_lock


def test_cli_flags_graphs_runtimes_refusals_and_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cover every option, branch, and refusal path in `_cli` for 100% coverage."""
    # default_home honors explicit override and TOOLROOM_HOME.
    assert default_home(str(tmp_path / "h1")) == Home((tmp_path / "h1").resolve())
    monkeypatch.setenv("TOOLROOM_HOME", str(tmp_path / "h2"))
    assert default_home() == Home((tmp_path / "h2").resolve())
    monkeypatch.delenv("TOOLROOM_HOME", raising=False)
    assert default_home().root.name == "toolroom"

    # --version prints version and exits 0.
    with pytest.raises(SystemExit) as exited:
        _cli.main(["--version"])
    assert exited.value.code == 0
    assert __version__ in capsys.readouterr().out

    # Build records with pypi (ruff), npm (biome -> runtime node), and optional missing tool.
    records_dir = tmp_path / "records"
    mirror_dir = tmp_path / "mirror"
    home_dir = tmp_path / "home"
    _make_tea_records(records_dir, mirror_dir, ("1.0.0",))
    extra_dir = tmp_path / "extra"
    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1, "0.16.0", "2026-01-01", {}, surface=Surface(("Linux",), 1, "R.", {})
            ),
        ),
    ).save(extra_dir)
    Record(
        "python",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=(_entry_name("python"),), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "3.14.0",
                "2026-01-01",
                {HERE: Artifact("https://origin.test/python.zip", "0" * 64)},
            ),
        ),
    ).save(extra_dir)
    Record(
        "uv",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=(_entry_name("uv"),), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "0.6.0",
                "2026-01-01",
                {HERE: Artifact("https://origin.test/uv.zip", "0" * 64)},
            ),
        ),
    ).save(extra_dir)
    Record(
        "node",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=(_entry_name("node"),), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "22.0.0",
                "2026-01-01",
                {HERE: Artifact("https://origin.test/node.zip", "0" * 64)},
            ),
        ),
    ).save(extra_dir)
    Record(
        "biome",
        kind="npm",
        runtime="node",
        deltas=(
            RecordDelta(
                1, "1.0.0", "2026-01-01", {}, surface=Surface(("Linux",), 1, "B.", {})
            ),
        ),
    ).save(extra_dir)

    proj = tmp_path / "ws"
    proj.mkdir()
    monkeypatch.chdir(proj)

    # Refusal when both toolroom.toml and workshop.toml exist.
    (proj / "toolroom.toml").write_text("[toolroom]\n", encoding="utf-8")
    (proj / "workshop.toml").write_text("[toolroom]\n", encoding="utf-8")
    assert _cli.main(["--home", str(home_dir), "lock"]) == 1
    assert "both" in capsys.readouterr().err
    (proj / "workshop.toml").unlink()

    # Refusal when requires is empty.
    assert _cli.main(["--home", str(home_dir), "lock"]) == 1
    assert "lists no tools" in capsys.readouterr().err

    # _table_floors picks the highest floor per tool and ignores floorless requirements.
    assert _cli._table_floors(
        {"requires": ["tea", "tea>=1.0", "tea>=0.5", "tea>=2.0"]}, where="cfg"
    ) == {"tea": ("2.0", "cfg")}

    # Lock with --records, --platform, transitive runtime, optional missing tool (note),
    # and delegated graphs (one resolved, one noted, one silent empty).
    Record(
        "ty",
        kind="pypi",
        deltas=(
            RecordDelta(
                1, "0.1.0", "2026-01-01", {}, surface=Surface(("Linux",), 1, "T.", {})
            ),
        ),
    ).save(extra_dir)
    (proj / "toolroom.toml").write_text(
        "[toolroom]\n"
        f'index = "{records_dir.as_posix()}"\n'
        'requires = ["tea>=1.0", "tea>=0.5", "ruff", "ty", "biome", "ghost?"]\n',
        encoding="utf-8",
    )
    pylock = 'lock-version = "1.0"\n'
    pylock_graph = Graph("pylock", digest_of(pylock.encode()), pylock, by="uv")

    def fake_with_graphs(
        lock: Lock, catalogue: Catalogue, **kwargs: object
    ) -> tuple[Lock, list[str]]:
        _ = (catalogue, kwargs)
        updated = dict(lock.tools)
        updated["ruff"] = replace(updated["ruff"], graph=pylock_graph)
        return Lock(lock.hosts, updated, lock.notes), [
            "graphs: biome 1.0.0: no npm resolver"
        ]

    monkeypatch.setattr(_cli, "with_graphs", fake_with_graphs)
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "lock",
                "--records",
                str(extra_dir),
                "--platform",
                f"{HERE},",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "toolroom.lock: 7 tool(s)" in captured.out
    assert "note:" in captured.out
    assert "graphs: biome 1.0.0: no npm resolver" in captured.err
    lock = Lock.load(proj / LOCK_FILE)
    assert {"tea", "ruff", "ty", "biome", "node", "python", "uv"} == set(lock.tools)
    assert lock.tools["ruff"].graph is not None
    # Keeping existing lock graph on re-lock without --relock, and dropping with --relock-graph.
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "lock",
                "--records",
                str(extra_dir),
                "--platform",
                HERE,
                "--no-graphs",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert Lock.load(proj / LOCK_FILE).tools["ruff"].graph == pylock_graph
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "lock",
                "--records",
                str(extra_dir),
                "--platform",
                HERE,
                "--no-graphs",
                "--relock-graph=ruff",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert Lock.load(proj / LOCK_FILE).tools["ruff"].graph is None

    # create refusals: both path and --name, and missing lock file.
    assert _cli.main(["--home", str(home_dir), "create", "dir", "--name", "x"]) == 1
    assert "not both" in capsys.readouterr().err
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "create",
                "--lock",
                str(tmp_path / "missing.lock"),
            ]
        )
        == 1
    )
    assert "not found" in capsys.readouterr().err

    # create with explicit path + host-allowed note printing.
    custom_env = tmp_path / "custom-env"
    (proj / "toolroom.toml").write_text(
        "[toolroom]\n"
        f'index = "{records_dir.as_posix()}"\n'
        f'sources = ["{mirror_dir.as_posix()}"]\n'
        f'hosts = ["{HERE}"]\n'
        'host-allowed = ["tea"]\n'
        'requires = ["tea>=1.0"]\n',
        encoding="utf-8",
    )
    assert _cli.main(["--home", str(home_dir), "lock", "--relock", "--no-graphs"]) == 0
    capsys.readouterr()
    monkeypatch.setattr("shutil.which", lambda name, path=None: None)
    assert (
        _cli.main(["--home", str(home_dir), "create", str(custom_env), "--offline"])
        == 0
    )
    assert "the store's 1.0.0 serves" in capsys.readouterr().out

    # env on missing target refuses with env_not_found.
    assert (
        _cli.main(["--home", str(home_dir), "env", str(tmp_path / "nonexistent")]) == 1
    )
    assert "environment not found" in capsys.readouterr().err
    assert _cli.main(["--home", str(home_dir), "env", "no-such-named-env"]) == 1
    assert "environment not found" in capsys.readouterr().err

    # list handles unreadable state.cbor and empty named env cleanly.
    home = Home(home_dir)
    empty_named = home.env_dir("empty")
    empty_named.mkdir(parents=True)
    broken_named = home.env_dir("broken")
    broken_named.mkdir(parents=True)
    (broken_named / "state.cbor").write_bytes(b"\xff\xfe{corrupt")
    assert _cli.main(["--home", str(home_dir), "list"]) == 0
    list_out = capsys.readouterr().out
    assert "(empty)" in list_out and "(unreadable:" in list_out

    # status on missing env prints empty JSON / no state.cbor.
    assert _cli.main(["--home", str(home_dir), "status", "empty"]) == 0
    assert "no state.cbor" in capsys.readouterr().out
    assert _cli.main(["--home", str(home_dir), "status", "empty", "--json"]) == 0
    assert capsys.readouterr().out.strip() == "{}"

    # check with explicit --lock, cwd fallback, and missing lock error.
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "check",
                str(custom_env),
                "--lock",
                str(proj / LOCK_FILE),
            ]
        )
        == 0
    )
    capsys.readouterr()
    env_custom = Env(custom_env)
    env_custom.write_receipts(
        env_custom.receipts(),
        host=env_custom.metadata()["host"],
        links=env_custom.state().get("links", ()),
    )
    assert _cli.main(["--home", str(home_dir), "check", str(custom_env)]) == 0
    capsys.readouterr()
    (proj / LOCK_FILE).unlink()
    assert _cli.main(["--home", str(home_dir), "check", str(custom_env)]) == 1
    assert "not found" in capsys.readouterr().err

    # run error cases: missing command, too many args before `--`, empty PATH, no `--`.
    assert _cli.main(["--home", str(home_dir), "run"]) == 2
    assert "missing command" in capsys.readouterr().err
    assert _cli.main(["--home", str(home_dir), "run", "a", "b", "--", "echo"]) == 2
    assert "at most one" in capsys.readouterr().err

    seen_calls: list[tuple[list[str], dict[str, str]]] = []

    class _FakeProc:
        returncode = 0

    def fake_run(cmd: list[str], *, env: dict[str, str], check: bool) -> _FakeProc:
        seen_calls.append((cmd, env))
        return _FakeProc()

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.delenv("PATH", raising=False)
    assert _cli.main(["--home", str(home_dir), "run", "echo", "hi"]) == 1
    assert "environment not found" in capsys.readouterr().err
    assert (
        _cli.main(["--home", str(home_dir), "run", str(custom_env), "--", "echo", "ok"])
        == 0
    )
    assert str(custom_env / "bin") in seen_calls[-1][1]["PATH"]
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "run",
                "--isolated",
                str(custom_env),
                "--",
                "echo",
                "iso",
            ]
        )
        == 0
    )
    iso_path = seen_calls[-1][1]["PATH"].split(os.pathsep)
    assert str(custom_env / "bin") == iso_path[0]
    from livery.toolroom import system_base_paths

    assert iso_path[1:] == list(system_base_paths(HERE, os.environ))


def test_wheel_install_runs_toolroom_without_footman_or_workshop(
    tmp_path: Path,
) -> None:
    """Installing only `livery-toolroom` into a fresh venv runs `toolroom --help`."""
    packages_dir = REPO_ROOT / "packages"
    if not (packages_dir / "strongroom" / "pyproject.toml").is_file():
        pytest.skip("requires monorepo source tree")
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("requires uv on PATH")

    dist = tmp_path / "dist"
    dist.mkdir()
    for pkg in ("strongroom", "toolroom"):
        subprocess.run(
            [uv, "build", "--wheel", "--out-dir", str(dist), str(packages_dir / pkg)],
            check=True,
            capture_output=True,
            text=True,
        )

    venv = tmp_path / "venv"
    subprocess.run(
        [uv, "venv", "--python", sys.executable, str(venv)],
        check=True,
        capture_output=True,
        text=True,
    )
    venv_python = (
        venv / "Scripts" / "python.exe"
        if sys.platform == "win32"
        else venv / "bin" / "python"
    )
    wheels = [str(p) for p in sorted(dist.glob("*.whl"), key=lambda p: p.as_posix())]
    install_cmd = [
        uv,
        "pip",
        "install",
        "--python",
        str(venv_python),
        "--offline",
        *wheels,
    ]
    installed = subprocess.run(
        install_cmd,
        check=False,
        capture_output=True,
        text=True,
    )
    if installed.returncode != 0:
        subprocess.run(
            [
                uv,
                "pip",
                "install",
                "--python",
                str(venv_python),
                *wheels,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    toolroom_bin = (
        venv / "Scripts" / "toolroom.exe"
        if sys.platform == "win32"
        else venv / "bin" / "toolroom"
    )
    help_res = subprocess.run(
        [str(toolroom_bin), "--help"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "Manage pinned tool environments" in help_res.stdout
    for forbidden in ("livery.tools", "livery.footman", "livery.workshop"):
        probe = subprocess.run(
            [str(venv_python), "-c", f"import {forbidden}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe.returncode != 0

    # Run `toolroom create` against a tiny local fixture project with a local records dir.
    fixture_dir = tmp_path / "fixture"
    fixture_dir.mkdir()
    index_dir = tmp_path / "local-records"
    Record(
        "demo",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                surface=Surface(("Linux",), 1, "Demo.", {}),
            ),
        ),
    ).save(index_dir)
    home_dir = tmp_path / "home"
    (fixture_dir / "toolroom.toml").write_text(
        f'[toolroom]\nindex = "{index_dir.as_posix()}"\nrequires = []\n',
        encoding="utf-8",
    )
    (fixture_dir / "toolroom.lock").write_text(
        f'schema = 1\nhosts = ["{HERE}"]\n\n[tools]\n',
        encoding="utf-8",
    )
    create_res = subprocess.run(
        [
            str(toolroom_bin),
            "--home",
            str(home_dir),
            "create",
            "--offline",
            str(fixture_dir / ".toolroom"),
        ],
        cwd=fixture_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    assert create_res.returncode == 0
    assert (fixture_dir / ".toolroom").is_dir()


def test_cli_audit_reports_lag_yanked_unlisted_and_verification_method(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`toolroom audit` reports locked vs latest versions, yank status, and verify method."""
    from livery.toolroom import Locked

    records_dir = tmp_path / "records"
    extra_dir = tmp_path / "extra"
    proj = tmp_path / "proj"
    proj.mkdir()
    home_dir = tmp_path / "home"

    Record(
        "ruff",
        kind="pypi",
        verify={"method": "attestation", "repo": "astral-sh/ruff"},
        deltas=(
            RecordDelta(
                1,
                "0.14.0",
                "2026-01-01",
                surface=Surface(("Linux",), 1, "Ruff.", {}),
                provenance={"method": "attestation"},
            ),
            RecordDelta(
                2,
                "0.15.0",
                "2026-02-01",
                surface=Surface(("Linux",), 1),
                provenance={"method": "attestation"},
            ),
        ),
    ).save(records_dir)
    Record(
        "badtool",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                surface=Surface(("Linux",), 1, "Bad.", {}),
                yanked="CVE-2026-9999",
            ),
        ),
    ).save(records_dir)
    Record(
        "currenttool",
        kind="pypi",
        verify={"method": "checksum"},
        deltas=(
            RecordDelta(
                1,
                "2.0.0",
                "2026-01-01",
                surface=Surface(("Linux",), 1, "Current.", {}),
            ),
        ),
    ).save(extra_dir)

    (proj / "toolroom.toml").write_text("[toolroom]\nrequires = []\n", encoding="utf-8")
    Lock(
        (HERE,),
        {
            "ruff": Locked("0.14.0"),
            "badtool": Locked("1.0.0"),
            "currenttool": Locked("2.0.0"),
            "vanished": Locked("0.1.0"),
        },
    ).save(proj / LOCK_FILE)
    monkeypatch.chdir(proj)

    # Non-strict audit exits 0 and prints all four statuses + methods.
    rc = _cli.main(
        [
            "--home",
            str(home_dir),
            "audit",
            "--index",
            str(records_dir),
            "--records",
            str(extra_dir),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "ruff\t0.14.0\t0.15.0\tbehind\tattestation" in out
    assert "badtool\t1.0.0\t-\tyanked (CVE-2026-9999)\tpin-on-first-sight" in out
    assert "currenttool\t2.0.0\t2.0.0\tcurrent\tchecksum" in out
    assert "vanished\t0.1.0\t-\tunlisted\tunverified" in out

    # Strict audit exits 1 when behind/yanked/unlisted, and 0 when everything is current.
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "audit",
                "--index",
                str(records_dir),
                "--records",
                str(extra_dir),
                "--strict",
            ]
        )
        == 1
    )
    capsys.readouterr()

    Lock((HERE,), {"currenttool": Locked("2.0.0")}).save(proj / LOCK_FILE)
    (proj / "toolroom.toml").write_text(
        f'[toolroom]\nindex = "{extra_dir.as_posix()}"\nrequires = ["currenttool"]\n',
        encoding="utf-8",
    )
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "audit",
                "--strict",
            ]
        )
        == 0
    )
    assert "currenttool\t2.0.0\t2.0.0\tcurrent\tchecksum" in capsys.readouterr().out


def test_cli_lock_honours_exclude_newer_flag_and_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`toolroom lock` applies `[toolroom] exclude-newer` and `--exclude-newer`."""
    records_dir = tmp_path / "records"
    Record(
        "python",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=(_entry_name("python"),), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "3.14.0",
                "2026-01-01",
                {HERE: Artifact("https://origin.test/python.zip", "0" * 64)},
                published_at="2026-01-01T00:00:00Z",
            ),
        ),
    ).save(records_dir)
    Record(
        "uv",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=(_entry_name("uv"),), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "0.6.0",
                "2026-01-01",
                {HERE: Artifact("https://origin.test/uv.zip", "0" * 64)},
                published_at="2026-01-01T00:00:00Z",
            ),
        ),
    ).save(records_dir)
    Record(
        "demo",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Demo tool."),
                published_at="2026-01-01T00:00:00Z",
            ),
            RecordDelta(
                2,
                "2.0.0",
                "2099-01-01",
                {},
                surface=Surface(("Linux",), 1),
                published_at="2099-01-01T00:00:00Z",
            ),
        ),
    ).save(records_dir)

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "toolroom.toml").write_text(
        f'[toolroom]\nindex = "{records_dir.as_posix()}"\n'
        'requires = ["demo"]\nexclude-newer = "30d"\n',
        encoding="utf-8",
    )
    home_dir = tmp_path / "home"
    monkeypatch.chdir(proj)
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "lock",
                "--platform",
                HERE,
                "--no-graphs",
            ]
        )
        == 0
    )
    assert Lock.load(proj / LOCK_FILE).tools["demo"].version == "1.0.0"

    # CLI flag overrides config (explicit date in 2099 admits 2.0.0 on --relock).
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "lock",
                "--platform",
                HERE,
                "--no-graphs",
                "--relock",
                "--exclude-newer",
                "2099-12-31",
            ]
        )
        == 0
    )
    assert Lock.load(proj / LOCK_FILE).tools["demo"].version == "2.0.0"


def test_cli_drop_dry_run_default_all_and_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home_dir = tmp_path / "home"
    home = Home(home_dir)
    assert _cli.main(["--home", str(home_dir), "drop"]) == 0
    assert "nothing to drop" in capsys.readouterr().out

    home.open_store().close()
    home.uv.mkdir(parents=True, exist_ok=True)
    (home.uv / "m").write_bytes(b"1")

    assert _cli.main(["--home", str(home_dir), "drop", "--dry-run"]) == 0
    assert "would drop store" in capsys.readouterr().out
    assert home.store.is_dir()

    assert _cli.main(["--home", str(home_dir), "drop"]) == 0
    assert "dropped store" in capsys.readouterr().out
    assert not home.store.exists() and home.uv.is_dir()

    assert _cli.main(["--home", str(home_dir), "drop", "--all"]) == 0
    assert "dropped uv" in capsys.readouterr().out
    assert not home.uv.exists()


def test_cli_status_minimal_state_with_stubs_and_empty_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Cover `toolroom status` when optional fields are absent and stubs are present."""
    from livery.strongroom import cbor

    home_dir = tmp_path / "home"
    minimal_dir = tmp_path / "minimal-env"
    minimal_dir.mkdir()
    (minimal_dir / "state.cbor").write_bytes(
        cbor.encode(
            {
                "schema": 1,
                "stubs": {
                    "targets": {
                        "python": {"dir": "typings"},
                        "rust": {"dir": "gen/rs"},
                    }
                },
            }
        )
    )
    assert _cli.main(["--home", str(home_dir), "status", str(minimal_dir)]) == 0
    out = capsys.readouterr().out
    assert "schema: 1" in out
    assert "stubs: python, rust" in out
    assert "host:" not in out
    assert "fp:" not in out
    assert "lock_sha:" not in out
    assert "lock_path:" not in out
    assert "config_path:" not in out
    assert "paths:" not in out
    assert "links:" not in out
    assert "tools (" not in out


def test_cli_lock_regenerates_over_legacy_lock_while_create_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`toolroom lock` overwrites an invalid legacy lock; `toolroom create` refuses."""
    records_dir = tmp_path / "records"
    Record(
        "demo",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=(_entry_name("demo"),), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {HERE: Artifact("https://origin.test/demo.zip", "0" * 64)},
                published_at="2026-01-01T00:00:00Z",
            ),
        ),
    ).save(records_dir)

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "toolroom.toml").write_text(
        f'[toolroom]\nindex = "{records_dir.as_posix()}"\n'
        f'hosts = ["{HERE}"]\nrequires = ["demo"]\n',
        encoding="utf-8",
    )
    legacy_host = "macos-" + "arm"
    (proj / "toolroom.lock").write_text(
        f'schema = 1\nhosts = ["{legacy_host}"]\n\n[tools]\n',
        encoding="utf-8",
    )
    home_dir = tmp_path / "home"
    monkeypatch.chdir(proj)

    assert _cli.main(["--home", str(home_dir), "create"]) == 1
    assert legacy_host in capsys.readouterr().err

    assert _cli.main(["--home", str(home_dir), "lock", "--no-graphs"]) == 0
    rebuilt = Lock.load(proj / "toolroom.lock")
    assert rebuilt.hosts == (HERE,)
    assert rebuilt.tools["demo"].version == "1.0.0"


def test_cli_probe_tool_exe_and_strongroom_error_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.strongroom import StoreError as StrongroomError
    from livery.toolroom import Ensured, Locked, Store

    home = Home(tmp_path / "home")
    store = Store(home, host=HERE)
    records_dir = tmp_path / "records"
    Record(
        "dl",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=("bin/dl",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {HERE: Artifact("https://origin.test/dl.zip", "0" * 64)},
            ),
        ),
    ).save(records_dir)
    Record(
        "other-host",
        kind="download",
        hosts=("windows-x64",),
        layout=Layout(entry_points=("other.exe",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {"windows-x64": Artifact("https://origin.test/other.zip", "0" * 64)},
            ),
        ),
    ).save(records_dir)
    Record(
        "pytool",
        kind="pypi",
        deltas=(
            RecordDelta(
                1, "1.0.0", "2026-01-01", {}, surface=Surface(("Linux",), 1, "P.", {})
            ),
        ),
    ).save(records_dir)
    cat = Catalogue.of_records(records_dir)
    lock = Lock(
        (HERE,),
        {
            "dl": Locked("1.0.0"),
            "other-host": Locked("1.0.0"),
            "pytool": Locked("1.0.0"),
            "ghost": Locked("1.0.0"),
        },
    )
    assert _cli._probe_tool_exe(store, cat, lock, "missing") == (None, "")
    assert _cli._probe_tool_exe(store, cat, lock, "ghost") == (None, "")
    assert _cli._probe_tool_exe(store, cat, lock, "other-host") == (None, "")
    assert _cli._probe_tool_exe(store, cat, lock, "dl") == (None, "")
    assert _cli._probe_tool_exe(store, cat, lock, "pytool") == (None, "")

    dep = cat.deployment("dl", "1.0.0", HERE)
    dl_dir = tmp_path / "dl"
    monkeypatch.setattr(
        Store,
        "_probe_download",
        lambda self, name, ver, d: Ensured(name, ver, False, dl_dir, dep, None),
    )
    assert _cli._probe_tool_exe(store, cat, lock, "dl") == (dl_dir / "bin/dl", "1.0.0")

    # StrongroomError raised by a command handler is caught and printed cleanly.
    def _boom_list(args: object, h: Home) -> int:
        _ = (args, h)
        raise StrongroomError("corrupt strongroom")

    monkeypatch.setattr(_cli, "_cmd_list", _boom_list)
    assert _cli.main(["--home", str(tmp_path / "home"), "list"]) == 1
    assert "corrupt strongroom" in capsys.readouterr().err
