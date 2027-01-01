"""Contract tests for Phase 3: CBOR digests, snake_case records, closed Surface IR, and isolation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import Store as ObjectStore
from livery.strongroom import cbor, digest_of
from livery.toolroom import (
    GRAPH_FORMATS,
    KINDS,
    OPTION_KEYS,
    RUNTIMES,
    Artifact,
    Catalogue,
    Component,
    Env,
    Graph,
    Home,
    Layout,
    Lock,
    Locked,
    LockError,
    NameCollision,
    Option,
    Record,
    RecordDelta,
    RecordError,
    Requirement,
    Surface,
    ToolroomError,
    ToolSpec,
    Verb,
    _engine,
    _graph,
    components_digest,
    host_key,
    installer_of,
    observations,
    render_python_stub,
    resolve,
    resolve_lock,
    resolve_npm_graph,
    resolve_pypi_graph,
    runtime_of,
    sources_from_table,
    with_runtimes,
)

HERE = host_key()
EXE = ".exe" if sys.platform == "win32" else ""
SHA_A = "a" * 64
SHA_B = "b" * 64


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_kinds_runtimes_and_option_keys() -> None:
    assert KINDS == ("download", "pypi", "npm", "dotnet", "system")
    assert "python" not in KINDS
    assert "system-check" not in KINDS
    assert RUNTIMES == ("python", "node", "bun", "dotnet")
    assert "optional_value" in OPTION_KEYS
    assert "bun-lock" in GRAPH_FORMATS


def test_published_at_requires_exact_20_byte_utc_z() -> None:
    for bad in (
        "2026-01-01",
        "2026-01-01T00:00:00+00:00",
        "2026-01-01T00:00:00.123Z",
        "2026-01-01t00:00:00Z",
        "2026-13-01T00:00:00Z",
    ):
        with pytest.raises(RecordError) as raised:
            Record(
                "demo",
                kind="pypi",
                deltas=(
                    RecordDelta(
                        1,
                        "1.0.0",
                        "2026-01-01",
                        published_at=bad,
                        surface=Surface(("Linux",), 1, "Demo."),
                    ),
                ),
            )
        assert raised.value.code == "invalid_timestamp"


def test_version_args_validation_and_ssh_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = Record(
        "ssh",
        kind="system",
        version_args=("-V",),
        deltas=(
            RecordDelta(
                1, "9.9p2", "2026-01-01", surface=Surface(("Linux",), 1, "SSH.")
            ),
        ),
    )
    assert rec.to_json()["version_args"] == ["-V"]
    rec.save(tmp_path)
    assert Record.load(tmp_path / "ssh.jsonl") == rec

    with pytest.raises(RecordError) as raised:
        Record("ruff", kind="pypi", version_args=("-V",))
    assert raised.value.code == "invalid_version_args"

    with pytest.raises(RecordError) as raised:
        Record("ssh", kind="system", version_args=("",))
    assert raised.value.code == "invalid_version_args"

    seen_argv: list[list[str]] = []

    def fake_read(argv: list[str]) -> str:
        seen_argv.append(argv)
        return "OpenSSH_9.9p2, OpenSSL 3.3.0"

    monkeypatch.setattr("shutil.which", lambda name, path=None: "/usr/bin/ssh")
    monkeypatch.setattr(_engine, "read_version", fake_read)
    ensured = _engine.Store(Home(tmp_path / "home"), host=HERE).ensure(rec, "9.9p2")
    assert seen_argv == [["/usr/bin/ssh", "-V"]]
    assert ensured.answered == "9.9"


def test_read_version_and_probe_version_use_devnull_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="tool 1.2.3\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert _engine._read_version(["tool", "--version"]) == "tool 1.2.3\n"
    assert _graph._probe_version(["tool", "--version"]) == "1.2.3"
    assert len(calls) == 2
    for kwargs in calls:
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["timeout"] == 5.0


def test_env_bin_dir_excluded_and_candidate_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_bin = tmp_path / ".toolroom" / "bin"
    env_bin.mkdir(parents=True)
    host_bin = tmp_path / "hostbin"
    host_bin.mkdir()
    real_exe = host_bin / f"my-pkg-cli{EXE}"
    real_exe.write_text("#!/bin/sh\necho 2.0.0\n", encoding="utf-8")

    monkeypatch.setenv("PATH", os.pathsep.join([str(env_bin), str(host_bin)]))
    probed: list[tuple[str, str | None]] = []

    def fake_which(cmd: str, path: str | None = None) -> str | None:
        probed.append((cmd, path))
        if cmd == f"my-pkg-cli{EXE}" and path and str(host_bin) in path:
            return str(real_exe)
        return None

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr(_engine, "read_version", lambda argv: "2.0.0")
    ensured = _engine.Store(Home(tmp_path / "home"), host=HERE).supply(
        "my_tool",
        "system",
        "2.0.0",
        package="my-pkg",
        exclude_path_dirs=(env_bin,),
        entry_points=(f"bin/my-pkg-cli{EXE}",),
    )
    assert ensured.tool_dir == host_bin
    assert [c for c, _ in probed] == [
        "my_tool",
        "my-tool",
        "my-pkg",
        f"my-pkg-cli{EXE}",
    ]
    for _, search_path in probed:
        assert search_path is not None
        assert str(env_bin.resolve()) not in search_path


def test_multicomponent_cbor_digest_uses_resolved_version() -> None:
    from livery.toolroom import Layout

    c1 = Component("https://example.test/a.tar.xz", SHA_A, "pkg-{version}")
    c2 = Component("https://example.test/b.tar.xz", SHA_B)
    art = Artifact.from_json({"components": [c1.to_json(), c2.to_json()]}, where="art")
    rec = Record(
        "multi",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=("bin/multi",), paths=("bin",)),
        deltas=(RecordDelta(1, "2.5.0", "2026-01-01", {HERE: art}),),
    )
    dep = resolve(rec, "2.5.0", HERE)
    resolved_comps = (
        Component("https://example.test/a.tar.xz", SHA_A, "pkg-2.5.0"),
        c2,
    )
    assert dep.sha256 == components_digest(resolved_comps)
    assert dep.digest() == digest_of(cbor.encode(dep.to_cbor()))
    assert dep.sha256 != art.sha256


@pytest.mark.parametrize("legacy_type", ["optvalue", "choice", "choice[]", "str[]"])
def test_surface_ir_rejects_legacy_option_types(legacy_type: str) -> None:
    with pytest.raises(ValueError, match="unsupported option type"):
        Option("flag", type_name=legacy_type)

    raw = "\n".join(
        [
            json.dumps({"name": "demo", "kind": "pypi"}),
            json.dumps(
                {
                    "version": "1.0.0",
                    "date": "2026-01-01",
                    "read": {"platforms": ["Linux"], "extractor": 1, "help": "Demo."},
                }
            ),
            json.dumps(
                {
                    "verb": "",
                    "help": "",
                    "wraps": False,
                    "positional": "any",
                    "lead": "",
                }
            ),
            json.dumps(
                {"verb": "", "option": "x", "flags": ["-x"], "type": legacy_type}
            ),
        ]
    )
    with pytest.raises(RecordError) as raised:
        Record.parse(raw, where="demo.jsonl")
    assert raised.value.code == "invalid_surface"


def test_surface_omits_empty_defaults_and_keeps_false_default() -> None:
    raw = "\n".join(
        [
            json.dumps({"name": "demo", "kind": "pypi"}),
            json.dumps(
                {
                    "version": "1.0.0",
                    "date": "2026-01-01",
                    "read": {"platforms": ["Linux"], "extractor": 1, "help": "Demo."},
                }
            ),
            json.dumps(
                {
                    "verb": "",
                    "help": "",
                    "wraps": False,
                    "positional": "any",
                    "lead": "",
                }
            ),
            json.dumps(
                {
                    "verb": "",
                    "option": "flag",
                    "flags": ["--flag"],
                    "negation": "",
                    "help": "",
                    "type": "bool",
                    "default": False,
                    "choices": [],
                    "optional_value": False,
                }
            ),
        ]
    )
    rec = Record.parse(raw, where="demo.jsonl")
    (obs,) = observations(rec)
    assert obs.verbs[""]["options"]["flag"] == {
        "flags": ["--flag"],
        "type": "bool",
        "default": False,
    }


def test_toolroom_error_codes_on_lock_record_and_name_collision() -> None:
    with pytest.raises(LockError) as lock_err:
        Lock.loads("not valid [toml")
    assert isinstance(lock_err.value, ToolroomError)
    assert lock_err.value.code == "invalid_lock"

    with pytest.raises(RecordError) as rec_err:
        Record("bad", kind="unknown")
    assert isinstance(rec_err.value, ToolroomError)
    assert rec_err.value.code == "invalid_kind"

    with pytest.raises(NameCollision) as nc_err:
        render_python_stub(ToolSpec("demo", verbs=(Verb("flag"),)))
    assert isinstance(nc_err.value, ToolroomError)
    assert nc_err.value.code == "reserved_import_collision"


def test_with_runtimes_locks_python_and_uv_and_skips_env_tools(tmp_path: Path) -> None:
    from livery.toolroom import Layout

    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1, "0.16.0", "2026-01-01", surface=Surface(("Linux",), 1, "R.")
            ),
        ),
    ).save(tmp_path)
    Record(
        "black",
        kind="pypi",
        deltas=(
            RecordDelta(
                1, "25.1.0", "2026-01-01", surface=Surface(("Linux",), 1, "B.")
            ),
        ),
    ).save(tmp_path)
    Record(
        "python",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=("bin/python",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1, "3.14.0", "2026-01-01", {HERE: Artifact("https://x/py.zip", SHA_A)}
            ),
        ),
    ).save(tmp_path)
    Record(
        "uv",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=("bin/uv",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1, "0.6.0", "2026-01-01", {HERE: Artifact("https://x/uv.zip", SHA_B)}
            ),
        ),
    ).save(tmp_path)
    cat = Catalogue.of_records(tmp_path)
    assert runtime_of(cat.listed("ruff")) == "python"
    assert installer_of(cat.listed("ruff")) == "uv"

    reqs = [Requirement.parse("ruff@linux", site="workshop.toml"), Requirement("black")]
    aug = with_runtimes(reqs, cat, env_tools=("black",))
    names = [r.name for r in aug]
    assert "python" in names and "uv" in names
    # Only ruff contributed python/uv (scoped to linux), black was skipped as env.
    for dep in ("python", "uv"):
        matched = [r for r in aug if r.name == dep]
        assert len(matched) == 1
        assert str(matched[0].scope) == "linux"


def test_lock_to_toml_ascii_sorts_hosts_and_on() -> None:
    lock = Lock(
        ("windows-x64", "linux-x64", "macos-arm64"),
        {
            "tea": Locked(
                "1.0.0",
                hosts={
                    "windows-x64": digest_of(b"w"),
                    "linux-x64": digest_of(b"l"),
                },
                on=("windows-x64", "linux-x64"),
            )
        },
    )
    rendered = lock.to_toml()
    assert (
        'hosts = [\n  "linux-x64",\n  "macos-arm64",\n  "windows-x64",\n]' in rendered
    )
    assert 'on = ["linux-x64", "windows-x64"]' in rendered
    assert rendered.index("linux-x64 = ") < rendered.index("windows-x64 = ")


def test_offline_create_installs_pypi_from_locked_python_and_uv_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.toolroom import Layout

    py_zip = _zip({f"bin/python{EXE}": b"#!/bin/sh\necho Python 3.14.0\n"})
    uv_zip = _zip({f"bin/uv{EXE}": b"#!/bin/sh\necho uv 0.6.0\n"})
    mirror = ObjectStore.create(tmp_path / "mirror")
    py_sha = mirror.put(py_zip).encoded
    uv_sha = mirror.put(uv_zip).encoded
    src = sources_from_table({"sources": ["mirror"]}, tmp_path)

    records_dir = tmp_path / "records"
    Record(
        "python",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=(f"bin/python{EXE}",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1, "3.14.0", "2026-01-01", {HERE: Artifact("https://x/py.zip", py_sha)}
            ),
        ),
    ).save(records_dir)
    Record(
        "uv",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=(f"bin/uv{EXE}",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1, "0.6.0", "2026-01-01", {HERE: Artifact("https://x/uv.zip", uv_sha)}
            ),
        ),
    ).save(records_dir)
    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1, "0.16.0", "2026-01-01", surface=Surface(("Linux",), 1, "R.")
            ),
        ),
    ).save(records_dir)
    cat = Catalogue.of_records(records_dir)
    home = Home(tmp_path / "home")
    env = Env.for_project(tmp_path / "proj")

    uv_calls: list[list[str]] = []

    def fake_install(argv: list[str], env_: dict[str, str]) -> int:
        _ = env_
        uv_calls.append(argv)
        if argv[1] == "venv":
            made = _engine._venv_bin(Path(argv[-1]))
            made.mkdir(parents=True, exist_ok=True)
            (made / f"ruff{EXE}").write_text("#!/bin/sh\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer", fake_install)
    monkeypatch.setattr(_engine, "read_version", lambda argv: f'["ruff{EXE}"]')
    graph_text = 'lock-version = "1.0"\n'
    graph = Graph("pylock", digest_of(graph_text.encode()), graph_text, by="uv 0.6.0")
    lock = Lock(
        (HERE,),
        {
            "python": Locked(
                "3.14.0", {HERE: cat.deployment("python", "3.14.0", HERE).digest()}
            ),
            "uv": Locked("0.6.0", {HERE: cat.deployment("uv", "0.6.0", HERE).digest()}),
            "ruff": Locked("0.16.0", graph=graph),
        },
    )
    results = {
        m.receipt.tool: m
        for m in env.create(lock, cat, home=home, sources=src, offline=True)
        if m.receipt is not None
    }
    assert set(results) == {"python", "uv", "ruff"}
    assert len(uv_calls) == 2
    assert "uv@" in uv_calls[0][0]
    assert "--no-config" in uv_calls[0]
    assert any(a.startswith("--python=") and "python@" in a for a in uv_calls[0])
    assert "--no-python-downloads" in uv_calls[0]
    assert "--no-config" in uv_calls[1]
    assert "--no-python-downloads" in uv_calls[1]
    assert "--offline" in uv_calls[1]


def test_npm_and_bun_graph_resolvers_isolate_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node_bin = tmp_path / "node" / "bin" / "node"
    node_bin.parent.mkdir(parents=True)
    node_bin.write_text("", encoding="utf-8")
    npm_cli_js = (
        tmp_path / "node" / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
    )
    npm_cli_js.parent.mkdir(parents=True)
    npm_cli_js.write_text("", encoding="utf-8")

    seen_envs: list[dict[str, str]] = []

    def fake_npm(argv: list[str], cwd: Path, env: dict[str, str]) -> int:
        _ = argv
        seen_envs.append(dict(env))
        (cwd / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
        return 0

    monkeypatch.setattr(_graph, "run_resolver", fake_npm)
    graph, why = resolve_npm_graph("cspell", "2.0.0", node=node_bin, node_version="22")
    assert why == "" and graph is not None and graph.format == "npm-lock"
    assert seen_envs[0]["NPM_CONFIG_UPDATE_NOTIFIER"] == "false"
    assert seen_envs[0]["NPM_CONFIG_USERCONFIG"].endswith(".npmrc.user")
    assert seen_envs[0]["NPM_CONFIG_GLOBALCONFIG"].endswith(".npmrc.global")
    assert (
        seen_envs[0]["NPM_CONFIG_USERCONFIG"] != seen_envs[0]["NPM_CONFIG_GLOBALCONFIG"]
    )

    bun_bin = tmp_path / "bun"
    bun_bin.write_text("", encoding="utf-8")

    def fake_bun(argv: list[str], cwd: Path, env: dict[str, str]) -> int:
        _ = argv
        seen_envs.append(dict(env))
        (cwd / "bun.lock").write_text('{"lockfileVersion": 1}\n')
        return 0

    monkeypatch.setattr(_graph, "run_resolver", fake_bun)
    bun_graph, why = resolve_npm_graph(
        "cspell", "2.0.0", runtime="bun", bun=bun_bin, bun_version="1.2.0"
    )
    assert why == "" and bun_graph is not None and bun_graph.format == "bun-lock"

    uv_seen: list[list[str]] = []

    def fake_uv(argv: list[str], cwd: Path, env: dict[str, str]) -> int:
        _ = (cwd, env)
        uv_seen.append(argv)
        out = next(a.split("=", 1)[1] for a in argv if a.startswith("--output-file="))
        Path(out).write_text('lock-version = "1.0"\n')
        return 0

    monkeypatch.setattr(_graph, "run_resolver", fake_uv)
    py_graph, why = resolve_pypi_graph("ruff", "0.16.0", uv_version="0.6.0")
    assert why == "" and py_graph is not None
    assert "--no-config" in uv_seen[0]
    assert "--no-python-downloads" in uv_seen[0]


def test_phase3_branch_edges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    from livery.toolroom import (
        Layout,
        Store,
        StoreError,
        SupplyRequest,
        _record,
        with_graphs,
    )

    # _record._option_fault edges
    assert _record._option_fault("nope") == "is not an object"
    assert "unknown keys bogus" in _record._option_fault({"flags": ["-x"], "bogus": 1})
    assert (
        _record._option_fault({"flags": ["-x"], "optional_value": "yes"})
        == "optional_value is not a boolean"
    )

    # _engine._filtered_path and _probe_candidates edges
    orig_resolve = Path.resolve

    def _boom_resolve(self: Path, strict: bool = False) -> Path:
        if "boom" in str(self):
            raise OSError("cannot resolve")
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _boom_resolve)
    monkeypatch.setenv("PATH", f"{os.pathsep}/boom/entry{os.pathsep}/ok/entry")
    filtered = _engine._filtered_path((Path("/boom/exclude"),))
    assert "/ok/entry" in filtered
    assert _engine._probe_candidates("a_b", package="a-b") == ["a_b", "a-b"]
    # _engine.npm_isolation_env false branch when .npmrc.user/.global already exist
    npm_twice = tmp_path / "npm_twice"
    _engine.npm_isolation_env(npm_twice)
    _engine.npm_isolation_env(npm_twice)
    monkeypatch.setattr(Path, "resolve", orig_resolve)

    # _engine.Store.supply missing runtime_exe for pypi and _probe_delegated unknown
    store = Store(Home(tmp_path / "h"), host=HERE, offline=True)
    assert store._probe_delegated("x", "unknown", "1.0.0") is None
    with pytest.raises(StoreError, match="needs python"):
        store.supply("ruff", "pypi", "0.16.0", None, installer_exe=Path("uv"))

    # _engine.supply_many with pre-supplied runtime_exe / installer_exe
    seen_supply: list[str] = []

    def _fake_supply(
        self: Store,
        name: str,
        kind: str,
        version: str,
        deployment: Any,
        **_kw: Any,
    ) -> Any:
        _ = (self, kind, deployment)
        seen_supply.append(name)
        return _engine.Ensured(
            name, version, False, tmp_path / name, _engine._system_deployment(()), None
        )

    monkeypatch.setattr(Store, "supply", _fake_supply)
    py_exe = tmp_path / "py"
    uv_exe = tmp_path / "uv"
    node_exe = tmp_path / "node"
    dn_exe = tmp_path / "dotnet"
    store.supply_many(
        [
            SupplyRequest("python", "download", "3.14.0", None),
            SupplyRequest("uv", "download", "0.6.0", None),
            SupplyRequest(
                "ruff", "pypi", "0.16.0", None, runtime_exe=py_exe, installer_exe=uv_exe
            ),
            SupplyRequest("ruff_rt", "pypi", "0.16.0", None, runtime_exe=py_exe),
            SupplyRequest("ruff_in", "pypi", "0.16.0", None, installer_exe=uv_exe),
            SupplyRequest("cspell", "npm", "2.0.0", None, runtime_exe=node_exe),
            SupplyRequest("dotool", "dotnet", "1.0.0", None, runtime_exe=dn_exe),
            SupplyRequest("other", "download", "1.0.0", None),
        ]
    )
    assert set(seen_supply) == {
        "python",
        "uv",
        "ruff",
        "ruff_rt",
        "ruff_in",
        "cspell",
        "dotool",
        "other",
    }

    # _graph._run_resolver with env, _call_resolver signature error, runtime_exe, bun err
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout="", stderr=""),
    )
    assert _graph._run_resolver(["true"], tmp_path, env={"FOO": "bar"}) == (0, "")

    def _sig_boom(_fn: Any) -> Any:
        raise ValueError("no sig")

    orig_sig = inspect.signature
    monkeypatch.setattr(inspect, "signature", _sig_boom)
    monkeypatch.setattr(_graph, "run_resolver", lambda argv, cwd, env: 0)
    assert _graph._call_resolver(["true"], tmp_path, {"A": "1"}) == (0, "")
    monkeypatch.setattr(_graph, "run_resolver", lambda argv, cwd, env: (2, "err line"))
    assert _graph._call_resolver(["true"], tmp_path, {"A": "1"}) == (2, "err line")
    monkeypatch.setattr(inspect, "signature", orig_sig)
    py_argv: list[list[str]] = []

    def _fake_py_rt(argv: list[str], cwd: Path, env: dict[str, str]) -> int:
        _ = (cwd, env)
        py_argv.append(argv)
        out = next(a.split("=", 1)[1] for a in argv if a.startswith("--output-file="))
        Path(out).write_text('lock-version = "1.0"\n')
        return 0

    monkeypatch.setattr(_graph, "run_resolver", _fake_py_rt)
    g, why = resolve_pypi_graph("ruff", "0.16.0", runtime_exe=py_exe, uv_version="1.0")
    assert g is not None and why == "" and f"--python={py_exe}" in py_argv[0]

    monkeypatch.setattr(_graph, "run_resolver", lambda *_a: 2)
    bg, bwhy = resolve_npm_graph(
        "cspell", "2.0.0", runtime="bun", bun=tmp_path / "bun", bun_version="1.0"
    )
    assert bg is None and "exit 2" in bwhy

    # _graph.with_graphs forwarding runtime_exe, bun, bun_version
    rec_dir = tmp_path / "rec_g"
    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(1, "0.16.0", "2026-01-01", surface=Surface(("Linux",), 1, "R")),
        ),
    ).save(rec_dir)
    Record(
        "black",
        kind="pypi",
        deltas=(
            RecordDelta(1, "25.0.0", "2026-01-01", surface=Surface(("Linux",), 1, "B")),
        ),
    ).save(rec_dir)
    Record(
        "python",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=("bin/python3",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1, "3.14.0", "2026-01-01", {HERE: Artifact("https://x/p.zip", SHA_A)}
            ),
        ),
    ).save(rec_dir)
    Record(
        "uv",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=("bin/uv",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1, "0.6.0", "2026-01-01", {HERE: Artifact("https://x/u.zip", SHA_B)}
            ),
        ),
    ).save(rec_dir)
    cat_g = Catalogue.of_records(rec_dir)
    # _lock.with_runtimes dedupes duplicate python/uv for unscoped and scoped pypi
    expanded = with_runtimes([Requirement("ruff"), Requirement("black")], cat_g)
    assert [r.name for r in expanded] == ["ruff", "black", "python", "uv"]
    expanded_scoped = with_runtimes(
        [
            Requirement.parse("ruff@linux-x64"),
            Requirement.parse("black@linux-x64"),
        ],
        cat_g,
    )
    assert [r.name for r in expanded_scoped] == ["ruff", "black", "python", "uv"]

    seen_kwargs: list[dict[str, Any]] = []

    def _cap_resolver(_pkg: str, _ver: str, **kw: Any) -> tuple[None, str]:
        seen_kwargs.append(kw)
        return None, "skip"

    with_graphs(
        Lock((HERE,), {"ruff": Locked("0.16.0")}),
        cat_g,
        runtime_exe=py_exe,
        bun=tmp_path / "bun",
        bun_version="1.2.0",
        resolver=_cap_resolver,
    )
    assert seen_kwargs[0]["runtime_exe"] == py_exe
    assert seen_kwargs[0]["bun"] == tmp_path / "bun"
    assert seen_kwargs[0]["bun_version"] == "1.2.0"

    # _env.py lines 656-657: host_allowed download tool at missing version
    env_h = Env(tmp_path / ".tr_h")
    monkeypatch.setattr(
        Store,
        "supply",
        lambda self, name, kind, version, dep, **_kw: _engine.Ensured(
            name,
            version,
            False,
            tmp_path / "sys",
            _engine._system_deployment(("python3",)),
            None,
            "9.9.9",
        ),
    )
    (tmp_path / "sys").mkdir(exist_ok=True)
    env_h.create(
        Lock((HERE,), {"python": Locked("9.9.9", allow_host=True)}),
        cat_g,
        home=Home(tmp_path / "h_empty"),
        strict=False,
        offline=True,
    )


def test_windows_make_link_always_uses_trampoline_not_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.toolroom import _engine, read_trampoline

    target = tmp_path / "real" / "git.exe"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"MZ")
    link = tmp_path / "bin" / "git.exe"
    link.parent.mkdir(parents=True)

    def forbid_symlink(_t: Path, _l: Path) -> None:
        raise AssertionError("os.symlink must not be attempted on win32")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_engine, "symlink", forbid_symlink)
    placed = _engine._make_link(target, link)
    assert placed == link
    parsed = read_trampoline(placed)
    assert parsed is not None
    assert parsed[0] == str(target)

    # Suffixless entry points resolve to `.exe`/`.cmd` trampolines on win32.
    from livery.toolroom import ToolReceipt, receipt_gap

    rec = ToolReceipt(
        "git", "2.40.0", "windows-x64", "system", "link", entry_points=("git",)
    )
    assert receipt_gap("git", rec, link.parent) == ""
    bat = link.parent / "helper.cmd"
    bat.write_text("@echo off\r\n", encoding="utf-8")
    rec_cmd = ToolReceipt(
        "helper", "1.0.0", "windows-x64", "system", "link", entry_points=("helper",)
    )
    assert receipt_gap("helper", rec_cmd, link.parent) == ""
    rec_miss = ToolReceipt(
        "absent_exe",
        "1.0.0",
        "windows-x64",
        "system",
        "link",
        entry_points=("absent_exe",),
    )
    monkeypatch.setattr("shutil.which", lambda _cmd: None)
    assert receipt_gap("absent_exe", rec_miss, link.parent).startswith("MISSING")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink exec bit")
def test_symlink_entry_point_preserves_target_executable_bit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-tree symlink targets for declared entry points stay executable."""
    import tarfile

    buf = BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        real_bytes = b"#!/bin/sh\necho ok-symlink\n"
        real_info = tarfile.TarInfo("pkg/bin/tool-3.14")
        real_info.size = len(real_bytes)
        real_info.mode = 0o755
        tf.addfile(real_info, BytesIO(real_bytes))

        link_info = tarfile.TarInfo("pkg/bin/tool")
        link_info.type = tarfile.SYMTYPE
        link_info.linkname = "tool-3.14"
        tf.addfile(link_info)

    archive = buf.getvalue()
    url = "https://origin.test/tool/1.0.0/tool.tar.gz"
    rec = Record(
        "tool",
        kind="download",
        hosts=(HERE,),
        layout=Layout(
            root="pkg",
            entry_points=("bin/tool",),
            paths=("bin",),
        ),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {HERE: Artifact(url, digest_of(archive).encoded)},
            ),
        ),
    )
    monkeypatch.setattr(_engine, "download", lambda asked: archive)
    ensured = _engine.Store(Home(tmp_path / "home"), host=HERE).ensure(rec, "1.0.0")
    real_bin = ensured.tool_dir / "bin" / "tool-3.14"
    link_bin = ensured.tool_dir / "bin" / "tool"
    assert real_bin.stat().st_mode & 0o111 != 0
    ran = subprocess.run([str(link_bin)], capture_output=True, text=True, check=False)
    assert ran.returncode == 0
    assert ran.stdout.strip() == "ok-symlink"
    # Direct _resolved_executables call ignores escaping symlinks outside base.
    esc_root = tmp_path / "esc_tree"
    (esc_root / "bin").mkdir(parents=True)
    (esc_root / "bin" / "out").symlink_to("/bin/sh")
    esc_dep = resolve(
        Record(
            "esc",
            kind="download",
            hosts=(HERE,),
            layout=Layout(entry_points=("bin/out",), paths=("bin",)),
            deltas=(
                RecordDelta(1, "1.0.0", "2026-01-01", {HERE: Artifact(url, SHA_A)}),
            ),
        ),
        "1.0.0",
        HERE,
    )
    assert esc_dep is not None
    assert _engine._resolved_executables(esc_dep, esc_root) == ("bin/out",)


def test_newest_reports_exclude_newer_over_empty_artifact_deltas(
    tmp_path: Path,
) -> None:
    from livery.toolroom import Layout

    rec = Record(
        "demo",
        kind="download",
        hosts=("macos-arm64",),
        layout=Layout(entry_points=("demo",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-06-01",
                artifacts={},
                surface=Surface(("Linux",), 1, "Demo."),
                published_at="",
            ),
            RecordDelta(
                2,
                "1.1.0",
                "2026-12-15",
                artifacts={
                    "macos-arm64": Artifact("https://example.com/t.tar.gz", "a" * 64)
                },
                published_at="2026-12-15T00:00:00Z",
            ),
        ),
    )
    rec.save(tmp_path)
    cat = Catalogue.of_records(tmp_path)
    with pytest.raises(LockError) as raised:
        resolve_lock(
            cat,
            (Requirement.parse("demo"),),
            hosts=("macos-arm64",),
            exclude_newer="2026-11-30T00:00:00Z",
        )
    assert raised.value.code == "constraint_unsatisfied"
    assert "excluded by exclude-newer" in str(raised.value)
    # Genuine missing_host still surfaces when no matching version resolves even without cutoff.
    with pytest.raises(LockError) as missing:
        resolve_lock(
            cat,
            (Requirement.parse("demo"),),
            hosts=("windows-arm64",),
            exclude_newer="2026-11-30T00:00:00Z",
        )
    assert missing.value.code == "missing_host"


def test_supply_many_cancels_in_flight_on_policy_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import concurrent.futures
    import threading

    from livery.toolroom import PolicyDenied, StoreError, SupplyRequest

    started = threading.Event()
    release = threading.Event()
    store = _engine.Store(Home(tmp_path / "home"), host=HERE)

    def _fake_supply(name: str, *_args: Any, **_kwargs: Any) -> Any:
        if name == "deny":
            started.wait(timeout=30)
            raise PolicyDenied("HTTP 403", status=403)
        started.set()
        release.wait(timeout=30)
        raise StoreError("released", code="released")

    cancel = concurrent.futures.Future.cancel

    asked: list[bool] = []

    def _cancel(future: concurrent.futures.Future[Any]) -> bool:
        # A started supply runs to its end, so the slow one is let go here.
        asked.append(True)
        release.set()
        return cancel(future)

    monkeypatch.setattr(store, "supply", _fake_supply)
    monkeypatch.setattr(concurrent.futures.Future, "cancel", _cancel)
    try:
        with pytest.raises(PolicyDenied) as raised:
            store.supply_many(
                (
                    SupplyRequest("slow", "download", "1.0.0", None),
                    SupplyRequest("deny", "download", "1.0.0", None),
                ),
                max_workers=2,
            )
    finally:
        release.set()
    assert asked == [True]
    assert raised.value.code == "policy_denied"
