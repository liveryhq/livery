"""Receipts and materialisation: refusals, then the modes, the emission, the drift."""

from __future__ import annotations

import io
import os
import tomllib
import zipfile
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.strongroom import Digest, digest_of
from livery.strongroom import Store as ObjectStore
from livery.toolroom import (
    Artifact,
    Layout,
    Record,
    RecordDelta,
    Surface,
    _engine,
)
from livery.workshop import _env_tasks, _sync, _tool_tasks, _tools
from livery.workshop._tools import ToolReceipt, store_home, tool_receipts
from workshop_hosts import (  # noqa: F401
    HOSTS,
    lock_for_this_host,
    no_graph_resolution,
)

_REAL_RESOLVE_GRAPH = _tools.resolve_graph

THREE = HOSTS


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _read(*versions: str) -> tuple[RecordDelta, ...]:
    first = Surface(
        ("Linux",),
        1,
        "A tool.",
        {
            "": {
                "help": "",
                "wraps": False,
                "positional": "any",
                "lead": "",
                "options": {},
            }
        },
    )
    return tuple(
        RecordDelta(n, v, "", surface=first if n == 1 else Surface(("Linux",), 1))
        for n, v in enumerate(versions, start=1)
    )


def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A python workspace that requires nothing beyond one archive and one uv tool.

    The archive `tea` is served from a folder source beside the records,
    never from the network; the uv tool `ruff` through the installer seam.
    """
    root = tmp_path / "ws"
    (root / "packages" / "member").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\nsources = ["mirror"]\n'
        'requires = ["tea", "ruff"]\n'
    )
    (root / "packages" / "member" / "workshop.toml").write_text(
        'name = "acme-member"\n'
    )
    (root / "packages" / "member" / "pyproject.toml").write_text(
        '[project]\nname = "acme-member"\n'
    )
    # The root lists nothing, so no step judges its own files, and the
    # base's own requirement is left out, so nothing beyond what the
    # contract requires is a requirement.
    monkeypatch.setattr("livery.workshop._tools.base_requirements", tuple)
    payload = _zip({"tea": b"#!/bin/sh\necho tea\n", "docs/readme": b"r"})
    digest = digest_of(payload)
    py_payload = _zip({"bin/python3": b"#!/bin/sh\necho python\n"})
    py_digest = digest_of(py_payload)
    uv_payload = _zip({"uv": b"#!/bin/sh\necho uv\n"})
    uv_digest = digest_of(uv_payload)
    Record(
        "tea",
        kind="download",
        hosts=THREE,
        layout=Layout(entry_points=("tea",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "",
                {
                    host: Artifact(
                        f"https://origin.test/tea/{host}.zip", digest.encoded
                    )
                    for host in THREE
                },
            ),
        ),
    ).save(root / "records")
    Record(
        "python",
        kind="download",
        hosts=THREE,
        layout=Layout(entry_points=("bin/python3",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "3.14.0",
                "",
                {
                    host: Artifact(
                        f"https://origin.test/python/{host}.zip", py_digest.encoded
                    )
                    for host in THREE
                },
            ),
        ),
    ).save(root / "records")
    Record(
        "uv",
        kind="download",
        hosts=THREE,
        layout=Layout(entry_points=("uv",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "0.11.0",
                "",
                {
                    host: Artifact(
                        f"https://origin.test/uv/{host}.zip", uv_digest.encoded
                    )
                    for host in THREE
                },
            ),
        ),
    ).save(root / "records")
    Record("ruff", kind="pypi", deltas=_read("0.16.0")).save(root / "records")
    mirror = ObjectStore.create(root / "mirror")
    mirror.put(payload)
    mirror.put(py_payload)
    mirror.put(uv_payload)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.footman._context.data_dir", lambda: tmp_path / "data")

    def installing(argv: list[str], env: dict[str, str]) -> int:
        bin_dir = Path(env["UV_TOOL_BIN_DIR"])
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / "ruff").write_text("launcher")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)

    def no_network(url: str) -> bytes:
        raise AssertionError(f"the network was reached for {url}")

    monkeypatch.setattr(_engine, "download", no_network)
    return root


# --- the refusals ---------------------------------------------------------------


def test_materialising_without_a_lock_or_an_unlocked_tool_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, monkeypatch)
    with pytest.raises(Failed, match=r"no toolroom\.lock: lock the tools first"):
        _tools.materialise(root)
    assert _sync.materialise_tools(root) == [
        "  tools: no toolroom.lock; `fm toolroom.lock` writes one"
    ]
    _tools.write_lock(root)
    with pytest.raises(
        Failed,
        match=r"black is not in toolroom\.lock; the lock holds python, ruff, tea, uv",
    ):
        _tools.materialise(root, ("black",))


def test_a_mode_outside_the_three_and_a_receipt_off_its_shape_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, monkeypatch)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\nrequires = ["tea"]\n'
        'modes = { tea = "float" }\n'
    )
    with pytest.raises(
        Failed, match=r"toolroom.modes.tea is 'float'; it takes one of link, path, none"
    ):
        _tools.mode_of(root, "tea", "download", paths=("bin",))
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\nmodes = 1\n'
    )
    with pytest.raises(Failed, match=r"toolroom.modes is an integer \(1\)"):
        _tools.mode_of(root, "tea", "download", paths=("bin",))
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\nsources = "x"\n'
    )
    with pytest.raises(Failed, match=r"toolroom.sources is a string"):
        _tools.sources(root)
    from livery.strongroom import cbor
    from livery.toolroom import Env, EnvError

    env = Env.for_project(root)
    env.state_path.parent.mkdir(parents=True, exist_ok=True)
    env.state_path.write_bytes(b"\xff\xff\xff")
    with pytest.raises(EnvError, match=r"state\.cbor"):
        tool_receipts(root)
    env.state_path.write_bytes(cbor.encode({"schema": 9}))
    with pytest.raises(EnvError, match=r"schema"):
        tool_receipts(root)
    env.state_path.write_bytes(
        cbor.encode({"schema": 1, "host": "linux-x64", "receipts": {"tea": {}}})
    )
    with pytest.raises(EnvError, match=r"state\.cbor|receipt|tea"):
        tool_receipts(root)


def test_a_store_refusal_and_a_host_the_lock_lacks_refuse_naming_the_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, monkeypatch)
    _tools.write_lock(root)
    monkeypatch.setattr(_engine, "run_installer", lambda argv, env: 7)
    with pytest.raises(
        Failed,
        match=(
            r"ruff 0\.16\.0: `.* tool install --no-config"
            r" --python=.* --no-python-downloads ruff==0\.16\.0` exited 7"
        ),
    ):
        _tools.materialise(root, ("ruff",))
    # Sync is not strict: the others are supplied and the failure is named.
    lines = _sync.materialise_tools(root)
    assert lines[0] == "  tools: 3 receipt(s), installed tea"
    assert "ruff 0.16.0:" in lines[1] and "tool install" in lines[1]
    assert set(tool_receipts(root)) == {"python", "tea", "uv"}
    # A host the workspace does not support refuses as a host, once.
    monkeypatch.setattr(_engine, "_default_host", lambda: "linux-arm64")
    with pytest.raises(
        Failed, match=r"this host \(linux-arm64\) is not one the workspace"
    ):
        _tools.materialise(root, ("tea",))
    # Supported, but missing from a lock written before: the tool is named.
    monkeypatch.setattr(_tools, "DEFAULT_HOSTS", ())
    contract = root / "workshop.toml"
    contract.write_text(
        contract.read_text().replace(
            "[toolroom]\n", '[toolroom]\nhosts = ["linux", "macos", "windows"]\n', 1
        )
    )
    with pytest.raises(Failed, match=r"tea 1\.0\.0: not locked for linux-arm64"):
        _tools.materialise(root, ("tea",))


def test_a_system_tool_is_held_to_the_highest_floor_and_the_site_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The highest floor holds, the record's or a site's, and the site is named."""
    root = _workspace(tmp_path, monkeypatch)
    Record(
        "git", kind="system", min_version="2.40", deltas=_read("2.40.0", "2.55.0")
    ).save(root / "records")
    contract = root / "workshop.toml"
    contract.write_text(contract.read_text().replace('"ruff"]', '"ruff", "git>=2.50"]'))
    _tools.write_lock(root)
    import re

    fake_git = tmp_path / "git"
    fake_git.write_text("git-2.45.0", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name, path=None: str(fake_git))
    monkeypatch.setattr(_engine, "read_version", lambda argv: "git version 2.45.0")
    with pytest.raises(
        Failed,
        match=rf"git: {re.escape(str(fake_git))} reports 2\.45\.0, below the floor"
        r" 2\.50; workshop\.toml requires git>=2\.50$",
    ):
        _tools.materialise(root, ("git",))
    lines = _sync.materialise_tools(root)
    assert any("workshop.toml requires git>=2.50" in line for line in lines)
    fake_git.write_text("git-2.55.0-ok", encoding="utf-8")
    monkeypatch.setattr(_engine, "read_version", lambda argv: "git version 2.55.0")
    (done,) = _tools.materialise(root, ("git",))
    assert done.receipt is not None and done.receipt.tool == "git"
    # A site floor below the record's: the record's floor holds, unnamed.
    contract.write_text(contract.read_text().replace("git>=2.50", "git>=2.30"))
    fake_git.write_text("git-2.35.0-downgraded", encoding="utf-8")
    monkeypatch.setattr(_engine, "read_version", lambda argv: "git version 2.35.0")
    with pytest.raises(Failed, match=r"below the floor 2\.40$"):
        _tools.materialise(root, ("git",))
    assert _tools.site_floors(root) == {"git": ("2.30", "workshop.toml")}


# --- materialisation, the modes and the receipts ------------------------------------


def test_sync_materialises_the_bundle_from_the_folder_source_with_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, monkeypatch)
    _tools.write_lock(root)
    lines = _sync.materialise_tools(root)
    assert lines == ["  tools: 4 receipt(s), installed python, uv, ruff, tea"]
    held = tool_receipts(root)
    assert set(held) == {"python", "ruff", "tea", "uv"}
    tea = held["tea"]
    assert (tea.version, tea.kind, tea.mode) == ("1.0.0", "download", "path")
    assert tea.host == _engine._default_host()
    lock = _tools.current_lock(root)
    assert lock is not None and tea.digest == str(lock.tools["tea"].hosts[tea.host])
    assert tea.paths == (tea.tool_dir,) and Path(tea.tool_dir, "tea").is_file()
    ruff = held["ruff"]
    assert (ruff.kind, ruff.mode, ruff.digest) == ("pypi", "path", "")
    assert ruff.paths == (str(Path(ruff.tool_dir) / "bin"),)
    # A second sync finds everything present.
    assert _sync.materialise_tools(root)[0] == "  tools: up to date"
    from livery.toolroom import Env

    state = Env.for_project(root).state()
    # The receipt names what reached PATH, in path mode too: a check
    # resolves the tool by these names, never by its lock name.
    assert state["schema"] == 1 and held["tea"].entry_points == ("tea",)


def test_a_tool_that_left_the_lock_takes_its_receipt_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipt kept past its tool keeps the tool's paths on PATH.

    A narrowed materialise touches no other tool's receipt.
    """
    root = _workspace(tmp_path, monkeypatch)
    _tools.write_lock(root)
    _tools.materialise(root)
    assert set(tool_receipts(root)) == {"python", "ruff", "tea", "uv"}
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\nrequires = ["tea"]\n'
    )
    _tools.write_lock(root)
    _tools.materialise(root, ("tea",))
    assert set(tool_receipts(root)) == {
        "python",
        "ruff",
        "tea",
        "uv",
    }  # narrowed: untouched
    _tools.materialise(root)
    assert set(tool_receipts(root)) == {"tea"}


def test_the_frozen_sync_supplies_the_bundle_and_writes_the_stubs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """What the entry script runs on a runner: receipts and stubs, nothing else.

    Frozen resolves nothing, so a checkout with no lock has nothing to
    install and says so rather than writing one: a runner's checkout is
    judged, never re-resolved.
    """
    root = _workspace(tmp_path, monkeypatch)
    _tool_tasks.tools_sync(frozen=True)
    assert (
        "tools: no toolroom.lock; `fm toolroom.lock` writes one"
        in capsys.readouterr().out
    )
    _tools.write_lock(root)
    _tool_tasks.tools_sync(frozen=True)
    out = capsys.readouterr().out
    assert "tools: 4 receipt(s), installed python, uv, ruff, tea" in out
    assert set(tool_receipts(root)) == {"python", "ruff", "tea", "uv"}


def test_an_npm_install_is_supplied_after_node_through_its_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Node is the tool's locked dependency, materialised first, its path handed on."""
    root = _workspace(tmp_path, monkeypatch)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\n'
        'sources = ["mirror", "mirror2"]\n'
        'requires = ["tea", "ruff", "basedpyright"]\n'
    )
    # One archive serves the three hosts: node under bin with npm's
    # script beside it, the way node publishes for POSIX.
    payload = _zip(
        {
            "bin/node": b"#!/bin/sh\necho node\n",
            "bin/node.exe": b"MZ",
            "lib/node_modules/npm/bin/npm-cli.js": b"// npm\n",
        }
    )
    digest = digest_of(payload)
    Record(
        "node",
        kind="download",
        hosts=THREE,
        layout=Layout(entry_points=("bin/node",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "24.0.0",
                "",
                {
                    host: Artifact(
                        f"https://origin.test/node/{host}.zip", digest.encoded
                    )
                    for host in THREE
                },
            ),
        ),
    ).save(root / "records")
    Record("basedpyright", kind="npm", deltas=_read("1.39.0")).save(root / "records")
    ObjectStore.create(root / "mirror2").put(payload)
    lock = _tools.write_lock(root)
    # node joins the lock as basedpyright's dependency, though no site names it.
    assert set(lock.tools) == {"tea", "ruff", "basedpyright", "node", "python", "uv"}
    calls: list[tuple[list[str], dict[str, str]]] = []

    def installing(argv: list[str], env: dict[str, str]) -> int:
        calls.append((argv, env))
        if "--global" in argv:
            prefix = Path(
                next(a for a in argv if a.startswith("--prefix=")).split("=", 1)[1]
            )
            bin_dir = prefix if prefix.name == "bin" else prefix / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "basedpyright").write_text("#!/usr/bin/env node\n")
        else:
            bin_dir = Path(env["UV_TOOL_BIN_DIR"])
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "ruff").write_text("launcher")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)
    done = _tools.materialise(root)
    names = [m.receipt.tool for m in done if m.receipt is not None]
    assert names[0] == "node" and "basedpyright" in names
    held = tool_receipts(root)
    node = held["node"]
    assert Path(node.tool_dir, "bin", "node").is_file()
    argv, env = next(c for c in calls if "--global" in c[0])
    assert argv[:2] == [
        str(Path(node.tool_dir, "bin", "node")),
        str(Path(node.tool_dir, "lib", "node_modules", "npm", "bin", "npm-cli.js")),
    ]
    assert argv[2:4] == ["install", "--global"] and argv[-1] == "basedpyright@1.39.0"
    assert env["PATH"].split(os.pathsep)[0] == str(Path(node.tool_dir, "bin"))
    assert held["basedpyright"].kind == "npm"
    assert held["basedpyright"].entry_points == ("basedpyright",)
    # A basedpyright asked for alone still brings node, which it runs on.
    calls.clear()
    (Path(held["basedpyright"].tool_dir) / "bin" / "basedpyright").unlink()
    made = [
        m.receipt.tool for m in _tools.materialise(root, ("basedpyright",)) if m.receipt
    ]
    assert made == ["node", "basedpyright"]
    assert calls and calls[0][0][2:4] == ["install", "--global"]


def test_a_bun_install_is_supplied_after_bun_through_its_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bun is the tool's locked dependency, materialised first, its path handed on."""
    root = _workspace(tmp_path, monkeypatch)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\n'
        'sources = ["mirror", "mirror2"]\n'
        'requires = ["tea", "ruff", "cspell"]\n'
    )
    # Both spellings, since one archive serves the three hosts and the
    # Windows shim is a copy of bun.exe.
    payload = _zip({"bun": b"#!/bin/sh\necho bun\n", "bun.exe": b"MZ"})
    digest = digest_of(payload)
    Record(
        "bun",
        kind="download",
        hosts=THREE,
        layout=Layout(entry_points=("bun",), paths=(".",), shims={"node": "bun"}),
        deltas=(
            RecordDelta(
                1,
                "1.3.0",
                "",
                {
                    host: Artifact(
                        f"https://origin.test/bun/{host}.zip", digest.encoded
                    )
                    for host in THREE
                },
            ),
        ),
    ).save(root / "records")
    Record("cspell", kind="npm", runtime="bun", deltas=_read("9.0.0")).save(
        root / "records"
    )
    ObjectStore.create(root / "mirror2").put(payload)
    lock = _tools.write_lock(root)
    # bun joins the lock as cspell's dependency, though no site names it.
    assert set(lock.tools) == {"tea", "ruff", "cspell", "bun", "python", "uv"}
    calls: list[tuple[list[str], dict[str, str]]] = []

    def installing(argv: list[str], env: dict[str, str]) -> int:
        calls.append((argv, env))
        if "BUN_INSTALL" in env:
            bin_dir = Path(env["BUN_INSTALL"]) / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "cspell").write_text("#!/usr/bin/env node\n")
        else:
            bin_dir = Path(env["UV_TOOL_BIN_DIR"])
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "ruff").write_text("launcher")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)
    done = _tools.materialise(root)
    names = [m.receipt.tool for m in done if m.receipt is not None]
    assert names[0] == "bun" and "cspell" in names
    held = tool_receipts(root)
    bun = held["bun"]
    assert Path(bun.tool_dir, "bun").is_file()
    assert any(Path(bun.tool_dir, n).exists() for n in ("node", "node.exe"))  # the shim
    argv, env = next(c for c in calls if "BUN_INSTALL" in c[1])
    assert argv == [str(Path(bun.tool_dir, "bun")), "add", "--global", "cspell@9.0.0"]
    assert env["PATH"].split(os.pathsep)[0] == bun.tool_dir
    assert held["cspell"].kind == "npm"
    assert held["cspell"].entry_points == ("cspell",)
    # A cspell asked for alone still brings bun, which it is installed through.
    calls.clear()
    (Path(held["cspell"].tool_dir) / "bin" / "cspell").unlink()
    made = [m.receipt.tool for m in _tools.materialise(root, ("cspell",)) if m.receipt]
    assert made == ["bun", "cspell"]
    assert calls and calls[0][0][1:] == ["add", "--global", "cspell@9.0.0"]


def test_a_checkout_that_never_synced_has_every_tool_on_path_before_its_first_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook's offline sync supplies the tools from the machine's store.

    A start whose sync failed leaves a checkout holding the lock and no
    receipt, so the gate's PATH holds no tool. The store already has
    them from another checkout's sync; nothing is installed again and
    nothing is downloaded.
    """
    from livery.workshop import _reconcile
    from livery.workshop._fragment_engine import LOCAL_RECEIPT
    from livery.workshop._sync import materialise_tools

    root = _workspace(tmp_path, monkeypatch)
    _tools.write_lock(root)
    _tools.materialise(root)
    from livery.toolroom import Env

    Env.for_project(root).clear_receipts()
    assert _tools.emission(root) == ((), {})

    def installing_again(argv: list[str], env: dict[str, str]) -> int:
        raise AssertionError(f"installed again: {argv}")

    monkeypatch.setattr(_engine, "run_installer", installing_again)
    (root / LOCAL_RECEIPT).parent.mkdir(parents=True)
    (root / LOCAL_RECEIPT).write_text("{}\n")
    assert _reconcile.tools_current(root).startswith("no receipt for ")
    lines = materialise_tools(root, offline=True)
    assert lines[0] == "  tools: up to date"
    held = tool_receipts(root)
    assert _tools.emission(root)[0] == (
        held["python"].paths[0],
        held["ruff"].paths[0],
        held["tea"].paths[0],
        held["uv"].paths[0],
    )
    assert _reconcile.tools_current(root) == ""


def test_link_mode_fills_the_checkouts_bin_directory_and_the_emission_leads_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, monkeypatch)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\nsources = ["mirror"]\n'
        'requires = ["tea", "ruff"]\nmodes = { tea = "link", ruff = "none" }\n'
    )
    _tools.write_lock(root)
    _tools.materialise(root)
    held = tool_receipts(root)
    assert held["tea"].mode == "link" and held["tea"].entry_points == ("tea",)
    assert held["tea"].paths == ()
    assert (_tools.bin_dir(root) / "tea").exists() or (
        _tools.bin_dir(root) / "tea.exe"
    ).exists()
    assert held["ruff"].mode == "none" and held["ruff"].paths == ()
    paths, env = _tools.emission(root)
    assert (
        paths
        == (
            str(_tools.bin_dir(root)),
            held["python"].paths[0],
            held["uv"].paths[0],
        )
        and env == {}
    )
    delta = _env_tasks.workspace_delta(root, root)
    assert delta.paths == (
        str(_env_tasks.venv_bin(root)),
        str(_tools.bin_dir(root)),
        held["python"].paths[0],
        held["uv"].paths[0],
    )
    agent = _env_tasks.agent_delta(root, root, {})
    assert agent.paths == delta.paths


def test_path_mode_puts_the_tools_directories_on_path_in_tool_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, monkeypatch)
    _tools.write_lock(root)
    _tools.materialise(root)
    paths, _env = _tools.emission(root)
    held = tool_receipts(root)
    assert paths == (
        held["python"].paths[0],
        held["ruff"].paths[0],
        held["tea"].paths[0],
        held["uv"].paths[0],
    )
    assert not _tools.bin_dir(root).exists()


def test_add_declares_locks_and_writes_a_receipt_with_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _workspace(tmp_path, monkeypatch)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\nsources = ["mirror"]\n'
    )
    _tool_tasks.tools_add("tea")
    out = capsys.readouterr().out
    assert "tea 1.0.0: installed at" in out and "receipt written" in out
    assert list(tool_receipts(root)) == ["tea"]
    lock = tomllib.loads((root / "toolroom.lock").read_text())
    assert list(lock["tools"]) == ["tea"]


# --- drift ------------------------------------------------------------------------


def test_a_tool_required_on_other_hosts_alone_is_no_requirement_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither supplied nor missed: env.check judges the tools this host needs."""
    from workshop_hosts import HERE

    root = _workspace(tmp_path, monkeypatch)
    elsewhere = "linux" if HERE.startswith("windows") else "windows"
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\nsources = ["mirror"]\n'
        f'requires = ["tea", "ruff@{elsewhere}"]\n'
    )
    _tools.write_lock(root)
    assert "ruff" in tomllib.loads((root / "toolroom.lock").read_text())["tools"]
    _tools.materialise(root)
    assert set(tool_receipts(root)) == {"tea"}
    assert _tools.drift(root) == {"tea": ""}
    assert _env_tasks.tool_profile(root) == ("tea",)


def test_env_check_finds_a_tool_by_its_executables_not_its_lock_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`git_cliff` puts `git-cliff` on PATH: the lock name is no binary."""
    root = _workspace(tmp_path, monkeypatch)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\n'
        'sources = ["mirror", "mirror2"]\n'
        'requires = ["tea", "ruff", "cliff_tool"]\n'
    )
    payload = _zip({"cliff-tool": b"#!/bin/sh\necho cliff\n"})
    digest = digest_of(payload)
    Record(
        "cliff_tool",
        kind="download",
        hosts=THREE,
        layout=Layout(entry_points=("cliff-tool",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "",
                {
                    host: Artifact(
                        f"https://origin.test/cliff/{host}.zip", digest.encoded
                    )
                    for host in THREE
                },
            ),
        ),
    ).save(root / "records")
    ObjectStore.create(root / "mirror2").put(payload)
    _tools.write_lock(root)
    _tools.materialise(root)
    assert tool_receipts(root)["cliff_tool"].entry_points == ("cliff-tool",)
    # Nothing on PATH: every tool resolves through its receipt's paths.
    monkeypatch.setattr("livery.workshop._env_tasks.shutil.which", lambda tool: None)
    monkeypatch.setattr("livery.workshop._env_tasks._uv_drift", lambda root: "")
    assert _env_tasks.env_check() == 0
    out = capsys.readouterr().out
    assert "cliff_tool: receipt ok" in out and "tea: receipt ok" in out


def test_env_check_names_each_receipt_and_the_drift_under_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "livery.workshop._env_tasks.shutil.which", lambda tool: "/x/" + tool
    )
    monkeypatch.setattr("livery.workshop._env_tasks._uv_drift", lambda root: "")
    # No lock and nothing materialised: every required tool is a miss,
    # whatever the host carries of that name, and the remedy is the
    # declaration and the lock rather than a sync that would supply
    # nothing.
    assert _env_tasks.env_check() == 1
    out = capsys.readouterr().out
    assert "tea: MISSING (no receipt" in out
    assert "not locked; run `fm toolroom.lock`" in out
    _tools.write_lock(root)
    assert _env_tasks.env_check() == 1
    out = capsys.readouterr().out
    # The lock names a version the store has not installed, so the
    # answer is still the receipt's absence and not the host's PATH.
    assert "ruff: MISSING (no receipt" in out
    _tools.materialise(root)
    assert _env_tasks.env_check() == 0
    out = capsys.readouterr().out
    assert "tea: receipt ok" in out and "ruff: receipt ok" in out

    # The record moves under the lock: a new artifact for the same version.
    record = Record.load(root / "records" / "tea.jsonl")
    moved = Record(
        "tea",
        kind="download",
        hosts=THREE,
        layout=Layout(entry_points=("tea",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "",
                {
                    host: Artifact(f"https://origin.test/tea/{host}-2.zip", "f" * 64)
                    for host in THREE
                },
            ),
        ),
    )
    moved.save(root / "records")
    _tools.write_lock(root)  # the lock's deployment digest moves with the record
    assert _env_tasks.env_check() == 1
    out = capsys.readouterr().out
    assert "tea: DRIFT: the deployment of 1.0.0 on" in out and "run `fm sync`" in out
    del record

    # A tool not resolving at all is missing, breakdown and remedy printed.
    monkeypatch.setattr("livery.workshop._env_tasks.shutil.which", lambda tool: None)
    from livery.toolroom import Env

    env = Env.for_project(root)
    remaining_receipts = {k: v for k, v in env.receipts().items() if k != "ruff"}
    env.write_receipts(remaining_receipts, host=_engine._default_host())
    assert _env_tasks.env_check() == 1
    out = capsys.readouterr().out
    assert "ruff: MISSING" in out and "materialise them" in out

    # A receipt at another version than the lock is named too.
    monkeypatch.setattr(
        "livery.workshop._env_tasks.shutil.which", lambda tool: "/x/" + tool
    )
    Record("ruff", kind="pypi", deltas=_read("0.16.0", "0.17.0")).save(root / "records")
    _tools.materialise(root, ("ruff",))
    _tools.write_lock(root, upgrade=("ruff",))
    assert _tools.drift(root)["ruff"] == "receipt 0.16.0, lock 0.17.0; run `fm sync`"


def test_the_receipt_round_trips_and_the_default_modes_follow_the_kind(
    tmp_path: Path,
) -> None:
    receipt = ToolReceipt(
        "tea",
        "1.0.0",
        "linux-x64",
        "download",
        "path",
        "sha256:" + "0" * 64,
        "/t",
        ("/t",),
        {"A": "b"},
        (),
    )
    from livery.toolroom import Env

    env = Env.for_project(tmp_path)
    env.write_receipts({"tea": receipt}, host="linux-x64")
    assert env.receipts()["tea"] == receipt
    from livery.toolroom import default_mode

    assert (
        default_mode("download"),
        default_mode("download", ("bin",)),
        default_mode("pypi"),
    ) == (
        "none",
        "path",
        "path",
    )
    assert default_mode("system") == "link"


def test_the_store_home_is_toolroom_in_the_runner_s_data_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _paths
    from livery.toolroom import Home, default_home

    monkeypatch.delenv("TOOLROOM_HOME", raising=False)
    monkeypatch.delenv(_paths.env_var("DATA_DIR"), raising=False)
    assert store_home() == default_home()

    custom_data = tmp_path / "custom-data"
    monkeypatch.setenv(_paths.env_var("DATA_DIR"), str(custom_data))
    assert store_home() == Home.under(custom_data.resolve())

    explicit_home = tmp_path / "explicit-toolroom"
    monkeypatch.setenv("TOOLROOM_HOME", str(explicit_home))
    assert store_home() == default_home()
    assert store_home() == Home(explicit_home)


def test_bun_executable_and_resolve_graph_bun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.toolroom import Env, Graph

    root = tmp_path / "ws"
    root.mkdir()
    missing_exe, missing_ver, missing_msg = _tools._bun_executable(root)
    assert missing_exe is None and missing_ver == ""
    assert "bun is not materialised" in missing_msg

    bun_dir = tmp_path / "bun-tool"
    bun_bin = bun_dir / "bin" / _tools.exe("bun")
    bun_bin.parent.mkdir(parents=True)
    bun_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    env = Env.for_project(root)
    env.write_receipts(
        {
            "bun": ToolReceipt(
                "bun",
                "1.3.0",
                "linux-x64",
                "download",
                "path",
                "sha256:" + "0" * 64,
                str(bun_dir),
                (str(bun_bin.parent),),
                {},
                (),
            )
        },
        host="linux-x64",
    )
    found_exe, found_ver, found_msg = _tools._bun_executable(root)
    assert found_exe == bun_bin and found_ver == "1.3.0" and found_msg == ""

    seen: dict[str, object] = {}

    def fake_resolve(package: str, version: str, **kwargs: object) -> tuple[Graph, str]:
        seen["package"] = package
        seen["version"] = version
        seen.update(kwargs)
        content = "bun-lock\n"
        return (
            Graph("bun-lock", digest_of(content.encode()), content, by="bun 1.3.0"),
            "",
        )

    monkeypatch.setattr(_tools, "resolve_graph", _REAL_RESOLVE_GRAPH)
    monkeypatch.setattr("livery.toolroom.resolve_graph", fake_resolve)
    graph, reason = _tools.resolve_graph(
        root, "cspell", "cspell", "8.0.0", kind="npm", runtime="bun"
    )
    assert graph is not None and reason == ""
    assert seen["kind"] == "npm"
    assert seen["runtime"] == "bun"
    assert seen["bun"] == bun_bin
    assert seen["bun_version"] == "1.3.0"

    none_graph, unsupported = _tools.resolve_graph(
        root, "cspell", "cspell", "8.0.0", kind="npm", runtime="deno"
    )
    assert none_graph is None
    assert "deno" in unsupported


def test_a_records_directory_is_read_once_until_a_record_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from livery.toolroom import Catalogue, records_in

    root = _workspace(tmp_path, monkeypatch)
    reads: list[Path] = []
    from typing import cast

    real = Catalogue.of_records.__func__  # type: ignore[attr-defined]

    def counted(cls: type[Catalogue], directory: Path) -> Catalogue:
        reads.append(directory)
        return cast(Catalogue, real(cls, directory))

    monkeypatch.setattr(Catalogue, "of_records", classmethod(counted))
    _tools.forget_catalogues()
    first = _tools.catalogue(root)
    assert _tools.catalogue(root) is first
    assert len(reads) == 1
    record = records_in(root / "records")[0]
    stamp = record.stat().st_mtime_ns + 2_000_000_000
    os.utime(record, ns=(stamp, stamp))
    assert _tools.catalogue(root) is not first
    assert len(reads) == 2


# The tools step reads its receipts before it supplies anything: the
# off cases first, then the current one.


def test_the_tools_step_supplies_when_a_receipt_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop import _sync
    from livery.workshop._tool_tasks import sync_tools
    from workshop_receipts import synced

    synced(tmp_path, "something-1.0.0")
    from livery.toolroom import Env

    env = Env.for_project(tmp_path)
    remaining_receipts = {k: v for k, v in env.receipts().items() if k != "ruff"}
    env.write_receipts(remaining_receipts)
    supplied: list[Path] = []

    def materialise_tools(root: Path, *, offline: bool = False) -> list[str]:
        supplied.append(root)
        return ["  tools: 1 receipt(s), installed ruff"]

    monkeypatch.setattr(_sync, "materialise_tools", materialise_tools)
    sync_tools(tmp_path, frozen=True, offline=True)
    assert supplied == [tmp_path]
    assert capsys.readouterr().out.splitlines() == [
        "  tools: no receipt for ruff; supplying",
        "  tools: 1 receipt(s), installed ruff",
    ]


def test_a_checkout_without_a_tool_lock_is_told_so_by_the_supply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.toolroom import LOCK_FILE
    from livery.workshop import _sync
    from livery.workshop._tool_tasks import sync_tools
    from workshop_receipts import synced

    synced(tmp_path, "something-1.0.0")
    (tmp_path / LOCK_FILE).unlink()
    supplied: list[Path] = []

    def materialise_tools(root: Path, *, offline: bool = False) -> list[str]:
        supplied.append(root)
        return [f"  tools: no {LOCK_FILE}"]

    monkeypatch.setattr(_sync, "materialise_tools", materialise_tools)
    sync_tools(tmp_path, frozen=True, offline=True)
    assert supplied == [tmp_path]


def test_the_tools_step_skips_the_supply_when_every_receipt_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop import _sync
    from livery.workshop._tool_tasks import sync_tools
    from workshop_receipts import synced

    synced(tmp_path, "something-1.0.0")
    monkeypatch.setattr(
        _sync,
        "materialise_tools",
        lambda root, *, offline=False: pytest.fail("supplied a current checkout"),
    )
    sync_tools(tmp_path, frozen=True, offline=True)
    assert capsys.readouterr().out == "  tools: up to date\n"


def test_materialise_supplies_independent_tools_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`materialise` runs independent downloads in parallel and links once."""
    import threading

    root = _workspace(tmp_path, monkeypatch)
    coffee_zip = _zip({"bin/coffee": b"#!/bin/sh\necho coffee\n"})
    coffee_digest = digest_of(coffee_zip)
    Record(
        "coffee",
        kind="download",
        hosts=THREE,
        layout=Layout(entry_points=("bin/coffee",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "",
                {
                    host: Artifact(
                        f"https://origin.test/coffee/{host}.zip", coffee_digest.encoded
                    )
                    for host in THREE
                },
            ),
        ),
    ).save(root / "records")
    # Remove the local mirror so both tea and coffee download from origin.
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\nrequires = ["tea", "coffee"]\n'
    )
    _tools.write_lock(root)

    tea_record = Record.load(root / "records" / "tea.jsonl")
    tea_bytes = (
        ObjectStore.open(root / "mirror")
        .path(Digest("sha256", tea_record.deltas[0].artifacts[THREE[0]].sha256))
        .read_bytes()
    )
    barrier = threading.Barrier(2, timeout=5)

    def downloading(url: str) -> bytes:
        barrier.wait()
        return coffee_zip if "/coffee/" in url else tea_bytes

    monkeypatch.setattr(_engine, "download", downloading)
    done = _tools.materialise(root)
    assert [m.receipt.tool for m in done if m.receipt is not None] == ["coffee", "tea"]
    assert all(m.installed for m in done)
    assert set(tool_receipts(root)) == {"tea", "coffee"}


def test_materialise_writes_into_dot_toolroom_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Materialising populates `.toolroom/bin` and `.toolroom/state.cbor` only."""
    root = _workspace(tmp_path, monkeypatch)
    linked_zip = _zip({"bin/cli": b"#!/bin/sh\necho cli\n"})
    linked_digest = digest_of(linked_zip)
    Record(
        "cli",
        kind="download",
        mode="link",
        hosts=THREE,
        layout=Layout(entry_points=("bin/cli",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "",
                {
                    host: Artifact(
                        f"https://origin.test/cli/{host}.zip", linked_digest.encoded
                    )
                    for host in THREE
                },
            ),
        ),
    ).save(root / "records")
    ObjectStore.open(root / "mirror").put(linked_zip)
    contract = root / "workshop.toml"
    contract.write_text(contract.read_text().replace('"ruff"]', '"ruff", "cli"]'))
    _tools.write_lock(root)
    done = _tools.materialise(root)
    assert any(m.installed for m in done)
    assert (root / ".toolroom" / "bin").is_dir()
    assert (root / ".toolroom" / "state.cbor").is_file()
    assert {"tea", "cli", "ruff"} <= set(_tools.tool_receipts(root))
    assert not (root / ".toolroom" / "receipts").exists()
    assert not (root / ".workshop" / "bin").exists()
    assert not (root / ".workshop" / "receipts").exists()
    # A second materialise changes nothing.
    again = _tools.materialise(root)
    assert again and not any(m.installed for m in again)


def test_workshop_sync_and_toolroom_create_produce_identical_toolroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`fm sync` (`_tools.materialise`) and `toolroom create` match byte for byte."""
    import subprocess
    import sys

    root = _workspace(tmp_path, monkeypatch)
    linked_zip = _zip({"bin/cli": b"#!/bin/sh\necho cli\n"})
    linked_digest = digest_of(linked_zip)
    Record(
        "cli",
        kind="download",
        mode="link",
        hosts=THREE,
        layout=Layout(entry_points=("bin/cli",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "",
                {
                    host: Artifact(
                        f"https://origin.test/cli/{host}.zip", linked_digest.encoded
                    )
                    for host in THREE
                },
            ),
        ),
    ).save(root / "records")
    ObjectStore.open(root / "mirror").put(linked_zip)
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "records"\nsources = ["mirror"]\n'
        'requires = ["tea", "cli"]\n',
        encoding="utf-8",
    )
    _tools.write_lock(root)

    # 1. Materialise via workshop (`fm sync` path) into `<root>/.toolroom`.
    _tools.materialise(root)
    from livery.toolroom import Env

    ws_state = Env.for_project(root).state_path.read_bytes()
    ws_links = sorted(p.name for p in (root / ".toolroom" / "bin").iterdir())

    # 2. Materialise the exact same lock via standalone `toolroom create`.
    cli_env = tmp_path / "cli-toolroom"
    exe = (
        Path(sys.executable).parent / "toolroom.exe"
        if sys.platform == "win32"
        else Path(sys.executable).parent / "toolroom"
    )
    subprocess.run(
        [
            str(exe),
            "--home",
            str(store_home().root),
            "create",
            str(cli_env),
            "--offline",
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert Env(cli_env).state_path.is_file()
    cli_links = sorted(p.name for p in (cli_env / "bin").iterdir())

    ws_fp = Env.for_project(root).fingerprint()
    assert ws_fp is not None and Env(cli_env).fingerprint() == ws_fp
    assert cli_links == ws_links

    # At the same target path, state.cbor is byte-for-byte identical.
    Env.for_project(root).remove()
    subprocess.run(
        [
            str(exe),
            "--home",
            str(store_home().root),
            "create",
            str(root / ".toolroom"),
            "--offline",
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert Env.for_project(root).state_path.read_bytes() == ws_state


def test_the_entry_script_materialises_the_tools_before_it_emits(
    tmp_path: Path,
) -> None:
    """The receipts must exist before the emission puts their paths on PATH."""
    from livery.workshop._entry import entry_script

    root = tmp_path / "ws"
    root.mkdir()
    (root / "uv.lock").write_text('[[package]]\nname = "uv"\nversion = "0.11.0"\n')
    script = entry_script(root)
    assert '_run sync --locked "${_ci_sync_args[@]}" >&2' in script
    assert "sync --locked refused; its message names why" in script
    assert (
        script.index("uv sync")
        < script.index("_run sync --locked")
        < script.index("env.emit")
    )


def test_a_shell_missing_a_tool_with_no_lock_is_told_to_lock_before_syncing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`sync` supplies nothing without a lock, so the remedy names the lock."""
    root = tmp_path / "ws"
    (root / "packages" / "member").mkdir(parents=True)
    (root / "packages" / "member" / "workshop.toml").write_text(
        'name = "acme-member"\n'
    )
    (root / "packages" / "member" / "pyproject.toml").write_text(
        '[project]\nname = "acme-member"\n'
    )
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nrequires = ["ruff>=0.1"]\n'
    )
    monkeypatch.setattr("livery.workshop._tools.base_requirements", tuple)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.footman._context.data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr("livery.workshop._env_tasks._uv_drift", lambda root: "")
    assert _env_tasks.env_check() == 1
    said = capsys.readouterr().out
    assert "are not locked" in said
    assert said.index("toolroom.lock") < said.index("sync` supplies")
    assert "index =" not in said


def test_an_index_is_read_once_per_process_until_its_pointer_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One read of the pointer serves the process until the pointer moves."""
    from livery.strongroom import cbor
    from livery.toolroom import (
        POINTER,
        _catalogue,
        encode_envelope,
        encode_pointer_payload,
    )

    root = tmp_path / "ws"
    (root / "packages" / "member").mkdir(parents=True)
    (root / "packages" / "member" / "workshop.toml").write_text(
        'name = "acme-member"\n'
    )
    (root / "packages" / "member" / "pyproject.toml").write_text(
        '[project]\nname = "acme-member"\n'
    )
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nindex = "index"\nrequires = ["ruff"]\n'
    )
    monkeypatch.setattr("livery.workshop._tools.base_requirements", tuple)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.footman._context.data_dir", lambda: tmp_path / "data")

    index = root / "index"
    store = ObjectStore.create(index)
    record = Record("ruff", kind="pypi", deltas=_read("1.0.0"))
    core_bytes = cbor.encode(
        {
            "tool": record.to_json(),
            "versions": [{"version": "1.0.0", "date": ""}],
        }
    )
    (index / POINTER).write_bytes(
        encode_envelope(
            encode_pointer_payload(
                tools={
                    "ruff": {"core": str(store.put(core_bytes)), "record": b"\x02" * 32}
                },
                version=1,
            )
        )
    )

    reads: list[str] = []
    real = _catalogue._read_pointer_bytes

    def counted(source: str) -> bytes:
        reads.append(source)
        return real(source)

    monkeypatch.setattr(_catalogue, "_read_pointer_bytes", counted)
    _tools.forget_catalogues()
    first = _tools.catalogue(root)
    assert _tools.catalogue(root) is first
    assert len(reads) == 1
    assert _tools.catalogue(root, offline=True) is not first
    assert len(reads) == 2
    pointer = index / POINTER
    stamp = pointer.stat().st_mtime_ns + 2_000_000_000
    os.utime(pointer, ns=(stamp, stamp))
    assert _tools.catalogue(root) is not first
    assert len(reads) == 3
    _tools.forget_catalogues()
    assert _tools.catalogue(root) is not first
    assert len(reads) == 4


def test_workshop_enforces_index_key_for_local_and_http_indexes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`fm` honours `[toolroom] index-key` for local and self-hosted HTTP indexes."""
    from livery.footman import Failed
    from livery.strongroom import cbor
    from livery.toolroom import (
        POINTER,
        _engine,
        encode_envelope,
        encode_pointer_payload,
        generate_keypair,
        sign_document,
    )

    root = tmp_path / "ws"
    (root / "packages" / "member").mkdir(parents=True)
    (root / "packages" / "member" / "workshop.toml").write_text(
        'name = "acme-member"\n'
    )
    (root / "packages" / "member" / "pyproject.toml").write_text(
        '[project]\nname = "acme-member"\n'
    )
    monkeypatch.setattr("livery.workshop._tools.base_requirements", tuple)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.footman._context.data_dir", lambda: tmp_path / "data")

    seed, pub = generate_keypair()
    _other_seed, other_pub = generate_keypair()

    index = root / "index"
    store = ObjectStore.create(index)
    record = Record("ruff", kind="pypi", deltas=_read("1.0.0"))
    core_bytes = cbor.encode(
        {
            "tool": record.to_json(),
            "versions": [{"version": "1.0.0", "date": ""}],
        }
    )
    unsigned_pointer = encode_pointer_payload(
        tools={"ruff": {"core": str(store.put(core_bytes)), "record": b"\x00" * 32}},
        version=1,
        expires="2099-01-01T00:00:00Z",
    )
    (index / POINTER).write_bytes(encode_envelope(unsigned_pointer, ()))

    # 1. Unsigned local index is refused when [toolroom] index-key is set.
    (root / "workshop.toml").write_text(
        f'[workspace]\n\n[toolroom]\nindex = "index"\nindex-key = "{pub}"\n'
        'requires = ["ruff"]\n',
        encoding="utf-8",
    )
    _tools.forget_catalogues()
    with pytest.raises(Failed, match="unsigned"):
        _tools.catalogue(root)

    # 2. Signed local index passes with the matching index-key and refuses wrong key.
    signed_pointer = sign_document(unsigned_pointer, seed)
    (index / POINTER).write_bytes(signed_pointer)
    assert list(_tools.catalogue(root).tools) == ["ruff"]

    # Changing index-key misses the per-process cache and refuses with the wrong key.
    (root / "workshop.toml").write_text(
        f'[workspace]\n\n[toolroom]\nindex = "index"\nindex-key = "{other_pub}"\n'
        'requires = ["ruff"]\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="no signature matches a trusted active key"):
        _tools.catalogue(root)

    # 3. Self-hosted HTTP index signed by index-key passes through _tools.catalogue.
    served = {"https://selfhosted.test/pointer.cbor": signed_pointer}

    def fake_download(url: str) -> bytes:
        if url not in served:
            raise OSError("404")
        return served[url]

    monkeypatch.setattr(_engine, "download", fake_download)
    (root / "workshop.toml").write_text(
        f'[workspace]\n\n[toolroom]\nindex = "https://selfhosted.test"\n'
        f'index-key = "{pub}"\nrequires = ["ruff"]\n',
        encoding="utf-8",
    )
    _tools.forget_catalogues()
    assert list(_tools.catalogue(root).tools) == ["ruff"]


def test_tools_current_catches_deployment_drift_and_write_lock_propagates_exclude_newer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`tools_current` catches DRIFT; `write_lock` passes `exclude-newer` to graphs."""
    import sys
    from dataclasses import replace

    from livery.toolroom import Graph
    from livery.workshop import _reconcile

    root = _workspace(tmp_path, monkeypatch)
    # Give both records published_at dates before the 2026-11-01 cooldown.
    for name in ("tea", "ruff", "python", "uv"):
        rec = Record.load(root / "records" / f"{name}.jsonl")
        replace(
            rec,
            deltas=tuple(
                replace(d, published_at="2026-01-01T00:00:00Z") for d in rec.deltas
            ),
        ).save(root / "records")
    _tools.forget_catalogues()

    (root / "workshop.toml").write_text(
        '[workspace]\n\n[dependencies]\nexclude-newer = "2026-11-01"\n\n'
        '[toolroom]\nindex = "records"\nsources = ["mirror"]\n'
        'requires = ["tea", "ruff"]\n',
        encoding="utf-8",
    )
    seen_cutoffs: list[object] = []

    def fake_resolve(
        _root: Path,
        _name: str,
        package: str,
        version: str,
        *,
        kind: str,
        runtime: str,
        exclude_newer: object = None,
    ) -> tuple[Graph | None, str]:
        _ = (package, version, kind, runtime)
        seen_cutoffs.append(exclude_newer)
        return Graph("pylock", digest_of(b"lock\n"), "lock\n", by="uv"), ""

    exe = ".exe" if sys.platform == "win32" else ""

    def fake_install(argv: list[str], env: dict[str, str]) -> int:
        _ = env
        if argv[1] == "venv":
            made = _engine._venv_bin(Path(argv[-1]))
            made.mkdir(parents=True, exist_ok=True)
            (made / f"ruff{exe}").write_text("#!/bin/sh\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(_tools, "resolve_graph", fake_resolve)
    monkeypatch.setattr(_engine, "run_installer", fake_install)
    monkeypatch.setattr(_engine, "read_version", lambda argv: f'["ruff{exe}"]')
    _tools.write_lock(root)
    assert seen_cutoffs == ["2026-11-01"]

    _tools.materialise(root)
    assert _reconcile.tools_current(root) == ""

    # When the lock moves a tool's deployment digest, tools_current reports DRIFT.
    lock = _tools.current_lock(root)
    assert lock is not None
    tea_entry = lock.tools["tea"]
    drifted_hosts = {h: digest_of(b"moved-deployment") for h in tea_entry.hosts}
    drifted_lock = replace(
        lock,
        tools={**lock.tools, "tea": replace(tea_entry, hosts=drifted_hosts)},
    )
    drifted_lock.save(_tools.lock_path(root))
    why = _reconcile.tools_current(root)
    assert why.startswith("tea: DRIFT: the deployment of 1.0.0")

    # When the lock moves a delegated tool's graph digest, tools_current catches DRIFT.
    ruff_entry = lock.tools["ruff"]
    new_graph = Graph("pylock", digest_of(b"lock2\n"), "lock2\n", by="uv")
    graph_drifted = replace(
        lock,
        tools={**lock.tools, "ruff": replace(ruff_entry, graph=new_graph)},
    )
    graph_drifted.save(_tools.lock_path(root))
    why_graph = _reconcile.tools_current(root)
    assert why_graph.startswith("ruff: DRIFT: the graph of 0.16.0")


def test_toolroom_drop_skips_reconcile_and_clears_home_and_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.toolroom import Env, Home
    from livery.workshop import _reconcile

    assert _reconcile.apply(tmp_path, "toolroom.drop", {}) is False

    home = Home(tmp_path / "home")
    ws = tmp_path / "ws"
    env = Env.for_project(ws)
    env.write_receipts(
        {"ruff": ToolReceipt("ruff", "1.0.0", "linux-x64", "pypi", "path")},
        host="linux-x64",
    )

    monkeypatch.setattr(_tools, "store_home", lambda: home)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: ws
    )
    dry_flag = {"on": True}
    monkeypatch.setattr(_tool_tasks, "dry_run", lambda: dry_flag["on"])

    assert _tool_tasks.tools_drop() == ()
    assert "nothing to drop" in capsys.readouterr().out
    assert env.state_path.is_file()

    home.open_store().close()
    home.uv.mkdir(parents=True, exist_ok=True)
    (home.uv / "m").write_bytes(b"1")

    assert _tool_tasks.tools_drop() == ("store",)
    assert "would drop store" in capsys.readouterr().out
    assert home.store.is_dir() and env.state_path.is_file()

    dry_flag["on"] = False
    assert _tool_tasks.tools_drop() == ("store",)
    assert "dropped store" in capsys.readouterr().out
    assert not home.store.exists() and not env.state_path.exists() and home.uv.is_dir()

    assert _tool_tasks.tools_drop(all_=True) == ("uv",)
    assert "dropped uv" in capsys.readouterr().out
    assert not home.uv.exists()


def test_deployed_tool_prefers_tool_name_over_sorted_entry_points(
    tmp_path: Path,
) -> None:
    """Sorted `entry_points` must not resolve `cmake` to `ccmake`."""
    from livery.toolroom import Env, Stamp

    cmake_dir = tmp_path / "cmake-bin"
    cmake_dir.mkdir()
    for exe_name in ("ccmake", "cmake", "cpack", "ctest"):
        (cmake_dir / exe_name).write_text("", encoding="utf-8")

    ssh_dir = tmp_path / "ssh-bin"
    ssh_dir.mkdir()
    ssh_keygen = ssh_dir / "ssh-keygen"
    ssh_keygen.write_text("", encoding="utf-8")

    env = Env.for_project(tmp_path)
    env.write_receipts(
        {
            "cmake": ToolReceipt(
                tool="cmake",
                version="4.5.1",
                host="macos-arm64",
                kind="download",
                mode="path",
                paths=(str(cmake_dir),),
                entry_points=("ccmake", "cmake", "cpack", "ctest"),
            ),
            "ssh_keygen": ToolReceipt(
                tool="ssh_keygen",
                version="9.9",
                host="macos-arm64",
                kind="system",
                mode="path",
                paths=(str(ssh_dir),),
                entry_points=("ssh-keygen",),
                stamp=Stamp(
                    path=str(ssh_keygen),
                    size=0,
                    mtime_ns=ssh_keygen.stat().st_mtime_ns,
                ),
            ),
        },
        host="macos-arm64",
    )

    assert _tools.deployed_tool(tmp_path, "cmake") == cmake_dir / "cmake"
    assert _tools.deployed_tool(tmp_path, "ssh_keygen") == ssh_keygen
    assert (
        _tools.deployed_tool(tmp_path, "cmake", binary="ctest") == cmake_dir / "ctest"
    )
