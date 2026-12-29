"""Tests for `Env`: create, idempotent refresh, emit, check, remove, and Home.envs."""

from __future__ import annotations

import io
import platform
import zipfile
from pathlib import Path

import pytest

from livery.strongroom import Store as ObjectStore
from livery.strongroom import cbor, digest_of
from livery.toolroom import (
    DEFAULT_ENV_DIR,
    ENV_STATE,
    STATE_SCHEMA,
    Artifact,
    Catalogue,
    Env,
    EnvError,
    Graph,
    Home,
    Layout,
    Lock,
    Locked,
    Record,
    RecordDelta,
    Stamp,
    StoreError,
    Surface,
    ToolReceipt,
    _engine,
    host_key,
    mode_of,
    receipt_gap,
    source_mark,
    sources_from_table,
    system_base_paths,
)

HERE = host_key(platform.system(), platform.machine())


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _tea_record(payload: bytes, *, mode: str = "link") -> Record:
    sha = digest_of(payload).encoded
    return Record(
        "tea",
        kind="download",
        mode=mode,
        hosts=(HERE,),
        layout=Layout(
            entry_points=("tea",),
            paths=(".",),
            env={"TEA_HOME": "{package}/share"},
        ),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {HERE: Artifact("https://example.invalid/tea.zip", sha)},
                surface=Surface(("Linux",), 1, "Tea.", {}),
            ),
        ),
    )


def test_env_create_refresh_emit_check_and_remove_preserves_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _zip({"tea": b"#!/bin/sh\necho tea\n", "share/cfg": b"ok\n"})
    mirror_dir = tmp_path / "mirror"
    mirror = ObjectStore.create(mirror_dir)
    mirror.put(payload)

    records_dir = tmp_path / "records"
    _tea_record(payload, mode="link").save(records_dir)
    cat = Catalogue.of_records(records_dir)
    dep_digest = cat.deployment("tea", "1.0.0", HERE).digest()
    lock = Lock((HERE,), {"tea": Locked("1.0.0", {HERE: dep_digest})})
    lock_file = tmp_path / "toolroom.lock"
    lock.save(lock_file)

    home = Home(tmp_path / "home")
    env = Env.for_project(tmp_path)
    assert env.directory == tmp_path / DEFAULT_ENV_DIR
    assert env.receipts() == {}
    assert env.metadata() == {}
    assert env.emit("posix") == ""
    assert env.emit("windows") == ""
    assert env.remove() is False

    # Create provisions .toolroom/bin and .toolroom/state.cbor and caches under Home.tools.
    sources = sources_from_table(
        {"sources": ["mirror", "https://mirror.invalid"]}, tmp_path
    )
    assert len(sources) == 2
    first = env.create(
        lock,
        cat,
        home=home,
        sources=(sources[0],),
        offline=True,
        lock_path=lock_file,
        config_path=tmp_path / "toolroom.toml",
    )
    assert len(first) == 1 and first[0].installed is True
    assert first[0].receipt is not None and first[0].receipt.mode == "link"
    assert first[0].receipt.tree.startswith("sha256:")
    assert (env.bin_dir / "tea").exists() or (env.bin_dir / "tea.exe").exists()
    assert env.state_path == env.directory / ENV_STATE
    assert env.state_path.is_file()
    state = env.state()
    assert state["schema"] == STATE_SCHEMA
    assert isinstance(state["fp"], bytes) and len(state["fp"]) == 32
    assert isinstance(state["lock_sha"], bytes) and len(state["lock_sha"]) == 32
    assert env.fingerprint() == state["fp"]
    assert env.metadata()["host"] == HERE
    assert env.metadata()["lock"] == str(lock_file.resolve())
    assert env.metadata()["lock_sha"].startswith("sha256:")
    # RFC 8949 length-first hot header precedes "receipts".
    keys = list(state.keys())
    assert keys.index("fp") < keys.index("receipts")
    assert keys.index("lock_sha") < keys.index("receipts")

    # Idempotent refresh does not rewrite state.cbor or re-install from store.
    mtime_before = env.state_path.stat().st_mtime_ns
    second = env.refresh(
        lock,
        cat,
        home=home,
        sources=(sources[0],),
        offline=True,
        lock_path=lock_file,
        config_path=tmp_path / "toolroom.toml",
    )
    assert second[0].installed is False
    assert env.state_path.stat().st_mtime_ns == mtime_before

    # Shell emission (POSIX and Windows) names .toolroom/bin and env vars.
    from livery.toolroom._env import _posix_path_entry

    posix = env.emit("posix")
    assert _posix_path_entry(str(env.bin_dir)) in posix and "export TEA_HOME=" in posix
    win = env.emit("windows")
    assert str(env.bin_dir) in win and "$env:TEA_HOME =" in win

    # Check verifies receipts against lock and disk.
    assert env.check(lock, host=HERE) == {"tea": ""}
    assert env.check(lock, host=HERE, required=("missing",)) == {
        "missing": "not locked in toolroom.lock"
    }

    # Remove deletes .toolroom/ links, receipts, and metadata while leaving Home.tools intact.
    cached_view = home.tool_dir("tea", "1.0.0", dep_digest)
    assert cached_view.is_dir()
    assert env.remove() is True
    assert not env.directory.exists()
    assert cached_view.is_dir()


def test_env_named_path_mode_pruning_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _zip({"tea": b"#!/bin/sh\necho tea\n", "share/cfg": b"ok\n"})
    mirror = ObjectStore.create(tmp_path / "mirror")
    mirror.put(payload)

    records_dir = tmp_path / "records"
    _tea_record(payload, mode="path").save(records_dir)
    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "0.16.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Ruff.", {}),
            ),
        ),
    ).save(records_dir)
    cat = Catalogue.of_records(records_dir)
    home = Home(tmp_path / "home")
    env = Env.named(home, "alt")
    assert env.directory == home.envs / "alt"

    # Refusals: missing tool, tool locked for other host, invalid mode.
    dep = cat.deployment("tea", "1.0.0", HERE).digest()
    other = "windows-x64" if HERE != "windows-x64" else "linux-x64"
    scoped_lock = Lock(
        (HERE, other),
        {
            "tea": Locked("1.0.0", {HERE: dep}, on=(HERE,)),
            "ruff": Locked("0.16.0", on=(other,)),
        },
    )
    with pytest.raises(EnvError) as err_missing:
        env.create(scoped_lock, cat, home=home, names=("ghost",))
    assert err_missing.value.code == "missing_lock_entry"
    with pytest.raises(EnvError) as err_host:
        env.create(scoped_lock, cat, home=home, names=("ruff",))
    assert err_host.value.code == "missing_lock_entry"
    with pytest.raises(EnvError) as err_mode:
        mode_of({"tea": "bogus"}, "tea", "download")
    assert err_mode.value.code == "invalid_mode"

    # Path mode + stale receipt pruning + receipt_gap + check drift/mismatch.
    src = sources_from_table({"sources": ["mirror"]}, tmp_path)
    env.create(scoped_lock, cat, home=home, sources=src, offline=True)
    stale = ToolReceipt("old", "0.1.0", HERE, "pypi", "path")
    held = env.receipts()
    held["old"] = stale
    env.write_receipts(held, host=HERE)
    assert "old" in env.receipts()
    env.refresh(scoped_lock, cat, home=home, sources=src, offline=True)
    assert "old" not in env.receipts()

    # Check detects version mismatch, digest drift, missing receipt, and receipt gaps.
    bumped = Lock((HERE,), {"tea": Locked("2.0.0", {HERE: dep})})
    assert "receipt 1.0.0, lock 2.0.0" in env.check(bumped, host=HERE)["tea"]
    drifted = Lock(
        (HERE,),
        {"tea": Locked("1.0.0", {HERE: digest_of(b"different")})},
    )
    assert env.check(drifted, host=HERE)["tea"].startswith("DRIFT:")
    missing_rec = Lock((HERE,), {"ruff": Locked("0.16.0")})
    assert "no receipt" in env.check(missing_rec, host=HERE)["ruff"]

    # Mode-exact receipt_gap checks missing path, missing link bin, missing abs env path, and no PATH fallback.
    assert "is not there" in receipt_gap(
        "x", ToolReceipt("x", "1", HERE, "download", "path", paths=("/no/such/path",))
    )
    assert "does not run in bin" in receipt_gap(
        "x",
        ToolReceipt(
            "x", "1", HERE, "download", "link", entry_points=("no_such_bin_xyz",)
        ),
        tmp_path,
    )
    missing_file = str(tmp_path / "no-such-file")
    assert f"names {missing_file}" in receipt_gap(
        "x",
        ToolReceipt("x", "1", HERE, "download", "none", env={"CFG": missing_file}),
    )
    # mode == "none" with existing tool_dir passes without requiring entry_points in bin or PATH.
    tool_dir = tmp_path / "tool-none"
    tool_dir.mkdir()
    assert (
        receipt_gap(
            "no_such_host_tool_xyz",
            ToolReceipt(
                "no_such_host_tool_xyz",
                "1",
                HERE,
                "system",
                "none",
                tool_dir=str(tool_dir),
                entry_points=("no_such_host_tool_xyz",),
            ),
        )
        == ""
    )

    # Corrupt state.cbor and wrong schema raise EnvError(code="invalid_state").
    env.state_path.write_bytes(b"\xff\xfe{bad")
    with pytest.raises(EnvError) as err_corrupt:
        env.state()
    assert err_corrupt.value.code == "invalid_state"
    env.state_path.write_bytes(cbor.encode({"schema": 99}))
    with pytest.raises(EnvError) as err_schema:
        env.state()
    assert err_schema.value.code == "invalid_state"
    with pytest.raises(EnvError) as err_stamp:
        Stamp.from_cbor({"path": "/a", "size": -1, "mtime_ns": 0})
    assert err_stamp.value.code == "invalid_state"
    with pytest.raises(EnvError) as err_rec:
        ToolReceipt.from_cbor({"tool": "x"})
    assert err_rec.value.code == "invalid_state"


def test_env_allow_host_stat_caching_delegated_graph_and_home_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records_dir = tmp_path / "records"
    Record(
        "git",
        kind="system",
        min_version="2.0",
        deltas=(
            RecordDelta(
                1,
                "2.40.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Git.", {}),
            ),
        ),
    ).save(records_dir)
    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "0.16.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Ruff.", {}),
            ),
        ),
    ).save(records_dir)
    cat = Catalogue.of_records(records_dir)
    home = Home(tmp_path / "home")
    env = Env.for_project(tmp_path)

    # Create fake host binary for allow-host stat caching test.
    fake_bin = tmp_path / "hostbin"
    fake_bin.mkdir()
    exe_name = "git.exe" if platform.system() == "Windows" else "git"
    git_exe = fake_bin / exe_name
    git_exe.write_text("#!/bin/sh\necho git version 2.45.0\n", encoding="utf-8")

    monkeypatch.setattr(
        "shutil.which",
        lambda name, path=None: str(git_exe) if name == "git" else None,
    )
    monkeypatch.setattr(_engine, "read_version", lambda argv: "git version 2.45.0")

    lock = Lock(
        (HERE,),
        {
            "git": Locked("2.40.0", allow_host=True),
        },
    )
    first = env.create(lock, cat, home=home, floors={"git": ("2.30", "workshop.toml")})
    assert first[0].receipt is not None
    assert first[0].receipt.source == "host"
    assert first[0].receipt.answered == "2.45.0"

    # Second refresh hits stat cache without calling read_version again.
    monkeypatch.setattr(
        _engine,
        "read_version",
        lambda argv: (_ for _ in ()).throw(AssertionError("should not probe")),
    )
    second = env.refresh(lock, cat, home=home)
    assert second[0].receipt == first[0].receipt

    # Floor failure on system-check includes site name under strict=True and reports under strict=False.
    monkeypatch.setattr(_engine, "read_version", lambda argv: "git version 1.0.0")
    strict_lock = Lock((HERE,), {"git": Locked("2.40.0", allow_host=False)})
    with pytest.raises(EnvError, match=r"workshop\.toml requires git>=2\.30"):
        env.create(
            strict_lock, cat, home=home, floors={"git": ("2.30", "workshop.toml")}
        )
    soft = env.create(
        strict_lock,
        cat,
        home=home,
        strict=False,
        floors={"git": ("2.30", "workshop.toml")},
    )
    assert (
        soft[0].receipt is None
        and "workshop.toml requires git>=2.30" in soft[0].failure
    )

    # allow-host fallback when host probe fails falls back to store with a note.
    monkeypatch.setattr("shutil.which", lambda name, path=None: None)
    pylock = 'lock-version = "1.0"\n'
    ruff_graph = Graph("pylock", digest_of(pylock.encode()), pylock, by="uv 0.13")
    fallback_lock = Lock(
        (HERE,),
        {"ruff": Locked("0.16.0", graph=ruff_graph, allow_host=True)},
    )
    monkeypatch.setattr(_engine, "run_installer", lambda argv, env_: 1)
    fallback = env.create(fallback_lock, cat, home=home, strict=False)
    assert fallback[0].receipt is None and fallback[0].failure

    # Home.sweep succeeds cleanly and handles errors cleanly.
    removed, err = home.sweep()
    assert err == "" and removed >= 0
    monkeypatch.setattr(
        Home,
        "open_store",
        lambda self, **kw: (_ for _ in ()).throw(
            StoreError("locked", code="view_conflict")
        ),
    )
    # Use a fresh Home subclass / patch on Home.open_store to exercise error path.
    monkeypatch.setattr(
        Home,
        "open_store",
        lambda self, **kw: (_ for _ in ()).throw(OSError("boom")),
    )
    removed2, err2 = home.sweep()
    assert removed2 == 0 and "boom" in err2

    # source_mark works on both records directories and index pointers.
    from livery.toolroom import encode_envelope, encode_pointer_payload

    assert source_mark(str(records_dir))
    idx = tmp_path / "idx"
    idx.mkdir()
    (idx / "pointer.cbor").write_bytes(
        encode_envelope(encode_pointer_payload(tools={}, version=1))
    )
    assert source_mark(str(idx)).startswith("sha256:")


def test_env_runtimes_receipt_branches_check_gaps_and_nonempty_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise runtime ordering, host-runtime caching, check gaps, and remove edges."""
    from livery.toolroom._env import _runtimes_first, _stamp

    assert _stamp(tmp_path / "missing") is None

    records_dir = tmp_path / "records"
    Record(
        "node",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=("node",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "22.0.0",
                "2026-01-01",
                {HERE: Artifact("https://origin.test/node.zip", "0" * 64)},
            ),
        ),
    ).save(records_dir)
    Record(
        "biome",
        kind="npm",
        runtime="node",
        deltas=(
            RecordDelta(
                1, "1.0.0", "2026-01-01", {}, surface=Surface(("Linux",), 1, "B.", {})
            ),
        ),
    ).save(records_dir)
    cat = Catalogue.of_records(records_dir)
    lock = Lock(
        (HERE,),
        {"biome": Locked("1.0.0"), "node": Locked("22.0.0", allow_host=True)},
    )
    assert _runtimes_first(("biome", "node"), lock, cat) == ("node", "biome")

    fake_bin = tmp_path / "nodebin"
    fake_bin.mkdir()
    exe_name = "node.exe" if platform.system() == "Windows" else "node"
    node_exe = fake_bin / exe_name
    node_exe.write_text("#!/bin/sh\necho v22.5.0\n", encoding="utf-8")
    monkeypatch.setattr(
        "shutil.which",
        lambda n, path=None: str(node_exe) if n == "node" else None,
    )
    monkeypatch.setattr(_engine, "read_version", lambda argv: "v22.5.0")

    home = Home(tmp_path / "home")
    env = Env.for_project(tmp_path)
    first = env.create(lock, cat, home=home, names=("node",), modes={"node": "none"})
    assert first[0].receipt is not None and first[0].receipt.source == "host"
    second = env.create(lock, cat, home=home, names=("node",), modes={"node": "none"})
    assert second[0].receipt == first[0].receipt
    assert env.check(lock, required=("node",)) == {"node": ""}
    node_exe.unlink()
    assert "MISSING" in env.check(lock, required=("node",))["node"]

    node_exe.write_text("#!/bin/sh\necho v22.6.0-longer\n", encoding="utf-8")
    assert env._fresh_host_receipt("node") is None
    env.write_receipts(
        {
            "node": ToolReceipt(
                "node", "22.0.0", HERE, "download", "none", source="store"
            )
        },
        host=HERE,
    )
    assert env._fresh_host_receipt("node") is None
    env.state_path.write_bytes(b"\xff\xfe{corrupt")
    assert env._fresh_host_receipt("node") is None

    shared = tmp_path / "shared-bin"
    shared.mkdir()
    env.write_receipts(
        {
            "a": ToolReceipt(
                "a", "1.0.0", HERE, "download", "path", paths=(str(shared),)
            ),
            "b": ToolReceipt(
                "b", "1.0.0", HERE, "download", "path", paths=(str(shared),)
            ),
        },
        host=HERE,
    )
    paths, _ = env.emission()
    assert paths == (str(shared),)
    assert (
        receipt_gap(
            "a",
            ToolReceipt("a", "1.0.0", HERE, "download", "path", paths=(str(shared),)),
        )
        == ""
    )

    missing_lock = Lock((HERE,), {"node": Locked("9.9.9")})
    with pytest.raises(EnvError, match=r"not locked for"):
        env.create(missing_lock, cat, home=home)
    soft = env.create(missing_lock, cat, home=home, strict=False)
    assert soft[0].receipt is None and "not locked for" in soft[0].failure

    (env.directory / "user-note.txt").write_text("keep\n", encoding="utf-8")
    assert env.remove() is True
    assert (env.directory / "user-note.txt").is_file()

    from livery.toolroom import encode_envelope, encode_pointer_payload

    index = tmp_path / "idx"
    ObjectStore.create(index)
    (index / "pointer.cbor").write_bytes(
        encode_envelope(encode_pointer_payload(tools={}, version=1))
    )
    assert Catalogue.at(str(index), home=home).tools == {}


def test_env_emit_posix_converts_windows_drive_paths(tmp_path: Path) -> None:
    env = Env.for_project(tmp_path)
    env.write_receipts(
        {
            "ruff": ToolReceipt(
                "ruff",
                "0.17.6",
                "windows-x64",
                "download",
                "path",
                paths=(
                    r"C:\Users\dev\.local\share\footman\toolroom\tools\ruff@0.17.6",
                    "E:",
                ),
            )
        },
        host="windows-x64",
    )
    posix = env.emit("posix")
    assert "/c/Users/dev/.local/share/footman/toolroom/tools/ruff@0.17.6:/e" in posix
    win = env.emit("windows")
    assert r"C:\Users\dev\.local\share\footman\toolroom\tools\ruff@0.17.6;E:" in win

    # Isolated emission replaces ambient PATH with toolroom paths + system_base_paths.
    iso_posix = env.emit("posix", isolated=True, environ={"SystemRoot": r"C:\Windows"})
    assert (
        "/c/Users/dev/.local/share/footman/toolroom/tools/ruff@0.17.6:/e:"
        "/c/Windows/System32:/c/Windows:/c/Windows/System32/Wbem:"
        "/c/Windows/System32/WindowsPowerShell/v1.0"
    ) in iso_posix
    assert '"$PATH"' not in iso_posix
    iso_win = env.emit("windows", isolated=True, environ={"SystemRoot": r"D:\Win"})
    assert (
        r"D:\Win\System32;D:\Win;D:\Win\System32\Wbem;D:\Win\System32\WindowsPowerShell\v1.0"
        in iso_win
    )
    assert "$env:PATH = " in iso_win and '+ ";" + $env:PATH' not in iso_win


def test_env_create_refuses_deployment_digest_mismatch_before_supplying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Env.create` refuses when the catalogue deployment disagrees with the lock."""
    payload = _zip({"tea": b"#!/bin/sh\necho tea\n"})
    records_dir = tmp_path / "records"
    _tea_record(payload).save(records_dir)
    cat = Catalogue.of_records(records_dir)
    actual_digest = cat.deployment("tea", "1.0.0", HERE).digest()
    pinned_digest = digest_of(b"different-deployment")

    def must_not_supply(*_a: object, **_k: object) -> object:
        raise AssertionError("Store.supply must not run on a digest mismatch")

    monkeypatch.setattr(_engine.Store, "supply", must_not_supply)
    home = Home(tmp_path / "home")
    env = Env.for_project(tmp_path)

    mismatched = Lock((HERE,), {"tea": Locked("1.0.0", {HERE: pinned_digest})})
    with pytest.raises(EnvError) as exc_info:
        env.create(mismatched, cat, home=home, offline=True)
    message = str(exc_info.value)
    assert "tea 1.0.0" in message
    assert str(actual_digest) in message
    assert str(pinned_digest) in message
    assert "toolroom lock" in message

    soft = env.create(mismatched, cat, home=home, offline=True, strict=False)
    assert soft[0].receipt is None and str(pinned_digest) in soft[0].failure

    # Missing host digest in lock is also refused before supplying.
    unpinned = Lock((HERE,), {"tea": Locked("1.0.0", {})})
    with pytest.raises(EnvError, match=r"pins no deployment digest"):
        env.create(unpinned, cat, home=home, offline=True)
    soft_unpinned = env.create(unpinned, cat, home=home, offline=True, strict=False)
    assert (
        soft_unpinned[0].receipt is None
        and "pins no deployment digest" in soft_unpinned[0].failure
    )


def test_two_checkouts_with_different_deployments_of_same_version_coexist(
    tmp_path: Path,
) -> None:
    """Two checkouts pinning different deployments of `tea@1.0.0` never clobber each other."""
    payload_a = _zip({"tea": b"#!/bin/sh\necho variant-a\n"})
    payload_b = _zip({"tea": b"#!/bin/sh\necho variant-b\n"})
    mirror = ObjectStore.create(tmp_path / "mirror")
    mirror.put(payload_a)
    mirror.put(payload_b)
    src = sources_from_table({"sources": ["mirror"]}, tmp_path)
    home = Home(tmp_path / "home")

    rec_a = tmp_path / "records-a"
    _tea_record(payload_a, mode="path").save(rec_a)
    cat_a = Catalogue.of_records(rec_a)
    dep_a = cat_a.deployment("tea", "1.0.0", HERE).digest()
    lock_a = Lock((HERE,), {"tea": Locked("1.0.0", {HERE: dep_a})})

    rec_b = tmp_path / "records-b"
    _tea_record(payload_b, mode="path").save(rec_b)
    cat_b = Catalogue.of_records(rec_b)
    dep_b = cat_b.deployment("tea", "1.0.0", HERE).digest()
    lock_b = Lock((HERE,), {"tea": Locked("1.0.0", {HERE: dep_b})})
    assert dep_a != dep_b

    env_a = Env.for_project(tmp_path / "proj-a")
    env_b = Env.for_project(tmp_path / "proj-b")
    res_a = env_a.create(lock_a, cat_a, home=home, sources=src, offline=True)
    res_b = env_b.create(lock_b, cat_b, home=home, sources=src, offline=True)
    assert res_a[0].receipt is not None and res_b[0].receipt is not None
    dir_a = Path(res_a[0].receipt.tool_dir)
    dir_b = Path(res_b[0].receipt.tool_dir)
    assert dir_a != dir_b
    assert (dir_a / "tea").read_bytes() == b"#!/bin/sh\necho variant-a\n"
    assert (dir_b / "tea").read_bytes() == b"#!/bin/sh\necho variant-b\n"
    assert env_a.check(lock_a, host=HERE) == {"tea": ""}
    assert env_b.check(lock_b, host=HERE) == {"tea": ""}


def test_env_records_and_checks_delegated_graph_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delegated tool receipts pin `locked.graph.digest`, detect drift, and re-supply."""
    import sys

    exe = ".exe" if sys.platform == "win32" else ""
    py_payload = _zip({f"bin/python{exe}": b"#!/bin/sh\necho Python 3.14.0\n"})
    uv_payload = _zip({f"bin/uv{exe}": b"#!/bin/sh\necho uv 0.6.0\n"})
    mirror_dir = tmp_path / "mirror"
    mirror = ObjectStore.create(mirror_dir)
    py_sha = mirror.put(py_payload).encoded
    uv_sha = mirror.put(uv_payload).encoded
    src = sources_from_table({"sources": ["mirror"]}, tmp_path)

    records_dir = tmp_path / "records"
    Record(
        "python",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=(f"bin/python{exe}",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "3.14.0",
                "2026-01-01",
                {HERE: Artifact("https://origin.test/python.zip", py_sha)},
            ),
        ),
    ).save(records_dir)
    Record(
        "uv",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=(f"bin/uv{exe}",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "0.6.0",
                "2026-01-01",
                {HERE: Artifact("https://origin.test/uv.zip", uv_sha)},
            ),
        ),
    ).save(records_dir)
    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "0.16.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Ruff.", {}),
            ),
        ),
    ).save(records_dir)
    cat = Catalogue.of_records(records_dir)
    home = Home(tmp_path / "home")
    env = Env.for_project(tmp_path)

    def fake_install(argv: list[str], env_: dict[str, str]) -> int:
        _ = env_
        if argv[1] == "venv":
            made = _engine._venv_bin(Path(argv[-1]))
            made.mkdir(parents=True, exist_ok=True)
            (made / f"ruff{exe}").write_text("#!/bin/sh\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer", fake_install)
    monkeypatch.setattr(_engine, "read_version", lambda argv: f'["ruff{exe}"]')

    py_dep = cat.deployment("python", "3.14.0", HERE).digest()
    uv_dep = cat.deployment("uv", "0.6.0", HERE).digest()
    g1_text = 'lock-version = "1.0"\n# graph 1\n'
    g2_text = 'lock-version = "1.0"\n# graph 2\n'
    g1 = Graph("pylock", digest_of(g1_text.encode()), g1_text, by="uv 0.13")
    g2 = Graph("pylock", digest_of(g2_text.encode()), g2_text, by="uv 0.13")
    base_tools = {
        "python": Locked("3.14.0", {HERE: py_dep}),
        "uv": Locked("0.6.0", {HERE: uv_dep}),
    }
    lock1 = Lock((HERE,), {**base_tools, "ruff": Locked("0.16.0", graph=g1)})
    lock2 = Lock((HERE,), {**base_tools, "ruff": Locked("0.16.0", graph=g2)})

    first = {
        item.receipt.tool: item
        for item in env.create(lock1, cat, home=home, sources=src, offline=True)
        if item.receipt is not None
    }
    assert first["ruff"].installed and first["ruff"].receipt is not None
    assert first["ruff"].receipt.digest == str(g1.digest)
    assert env.check(lock1, host=HERE)["ruff"] == ""

    # When the lock's graph moves, check reports DRIFT naming receipt vs lock digests.
    drifted = env.check(lock2, host=HERE)["ruff"]
    assert drifted.startswith("DRIFT: the graph of 0.16.0")
    assert f"receipt {str(g1.digest)[:19]}..." in drifted
    assert f"lock {str(g2.digest)[:19]}..." in drifted

    # Refresh re-supplies under the new graph and updates the receipt.
    second = {
        item.receipt.tool: item
        for item in env.refresh(lock2, cat, home=home, sources=src, offline=True)
        if item.receipt is not None
    }
    assert second["ruff"].installed and second["ruff"].receipt is not None
    assert second["ruff"].receipt.digest == str(g2.digest)
    assert second["ruff"].receipt.tool_dir != first["ruff"].receipt.tool_dir
    assert env.check(lock2, host=HERE)["ruff"] == ""


def test_env_legacy_files_self_cleanup_on_write_and_remove(
    tmp_path: Path,
) -> None:
    """`Env` self-cleans leftover legacy JSON/manifest/receipts files on write and remove."""
    payload = _zip({"tea": b"#!/bin/sh\necho tea\n", "share/cfg": b"ok\n"})
    mirror_dir = tmp_path / "mirror"
    ObjectStore.create(mirror_dir).put(payload)
    records_dir = tmp_path / "records"
    _tea_record(payload, mode="link").save(records_dir)
    cat = Catalogue.of_records(records_dir)
    dep = cat.deployment("tea", "1.0.0", HERE).digest()
    lock = Lock((HERE,), {"tea": Locked("1.0.0", {HERE: dep})})
    sources = sources_from_table({"sources": ["mirror"]}, tmp_path)
    home = Home(tmp_path / "home")

    proj = tmp_path / "proj"
    env = Env.for_project(proj)
    env.bin_dir.mkdir(parents=True)
    (env.directory / "receipts").mkdir(parents=True)
    (env.directory / "receipts" / "tea.json").write_text("{}", encoding="utf-8")
    (env.directory / "toolroom.json").write_text("{}", encoding="utf-8")
    (env.directory / "stubs.json").write_text("{}", encoding="utf-8")
    (env.bin_dir / ".links.json").write_text("[]", encoding="utf-8")

    env.create(lock, cat, home=home, sources=sources, offline=True)
    assert env.state_path.is_file()
    assert not (env.directory / "toolroom.json").exists()
    assert not (env.directory / "stubs.json").exists()
    assert not (env.directory / "receipts").exists()
    assert not (env.bin_dir / ".links.json").exists()

    # Re-seed legacy artifacts and verify Env.remove() cleans them too.
    (env.directory / "toolroom.json").write_text("{}", encoding="utf-8")
    (env.directory / "stubs.json").write_text("{}", encoding="utf-8")
    (env.directory / "receipts").mkdir(parents=True)
    (env.bin_dir / ".links.json").write_text("[]", encoding="utf-8")
    assert env.remove() is True
    assert not env.directory.exists()


def test_state_cbor_determinism_fingerprint_system_cache_and_mode_exact_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify deterministic state.cbor bytes, cross-worktree fp, system caching, and gaps."""
    # 1. Identical state.cbor bytes regardless of input receipt order.
    shared_a = tmp_path / "a-bin"
    shared_b = tmp_path / "b-bin"
    shared_a.mkdir()
    shared_b.mkdir()
    r_alpha = ToolReceipt(
        "alpha",
        "1.0.0",
        HERE,
        "download",
        "path",
        digest="sha256:" + "aa" * 32,
        paths=(str(shared_a),),
        env={"SHARED": "from-alpha", "A_ONLY": "1"},
        entry_points=("z_bin", "a_bin", "a_bin"),
    )
    r_beta = ToolReceipt(
        "beta",
        "2.0.0",
        HERE,
        "download",
        "path",
        digest="sha256:" + "bb" * 32,
        paths=(str(shared_b), str(shared_a)),
        env={"SHARED": "from-beta"},
        entry_points=("b_bin",),
    )
    env_1 = Env.for_project(tmp_path / "ord1")
    env_2 = Env.for_project(tmp_path / "ord2")
    env_1.write_receipts([r_beta, r_alpha], host=HERE, lock_sha=b"\x11" * 32)
    env_2.write_receipts([r_alpha, r_beta], host=HERE, lock_sha=b"\x11" * 32)
    assert env_1.state_path.read_bytes() == env_2.state_path.read_bytes()
    assert env_1.emission() == (
        (str(shared_a), str(shared_b)),
        {"A_ONLY": "1", "SHARED": "from-beta"},
    )
    assert env_1.receipts()["alpha"].entry_points == ("a_bin", "z_bin")

    # 2. Cross-worktree identical fingerprint despite different paths and mtime_ns.
    wt1 = Env.for_project(tmp_path / "wt1")
    wt2 = Env.for_project(tmp_path / "wt2")
    wt1.write_receipts(
        {
            "git": ToolReceipt(
                "git",
                "2.45.0",
                HERE,
                "system",
                "link",
                tool_dir="/opt/wt1/git",
                answered="2.45.0",
                entry_points=("git",),
                stamp=Stamp("/opt/wt1/git/git", 100, 11111),
            )
        },
        host=HERE,
    )
    wt2.write_receipts(
        {
            "git": ToolReceipt(
                "git",
                "2.45.0",
                HERE,
                "system",
                "link",
                tool_dir="/other/wt2/git",
                answered="2.45.0",
                entry_points=("git",),
                stamp=Stamp("/other/wt2/git/git", 100, 99999),
            )
        },
        host=HERE,
    )
    assert wt1.fingerprint() is not None
    assert wt1.fingerprint() == wt2.fingerprint()

    # 3. Mode-exact receipt_gap has zero shutil.which fallback.
    monkeypatch.setattr("shutil.which", lambda *_a, **_k: "/usr/bin/fake")
    assert "does not run in bin" in receipt_gap(
        "fake",
        ToolReceipt("fake", "1.0.0", HERE, "system", "link", entry_points=("fake",)),
        tmp_path / "empty-bin",
    )
    assert "does not run in paths" in receipt_gap(
        "fake",
        ToolReceipt(
            "fake",
            "1.0.0",
            HERE,
            "download",
            "path",
            paths=(str(shared_a),),
            entry_points=("fake",),
        ),
    )

    # 4. Warm kind=="system" receipt reuses stat stamp without spawning version probe.
    records_dir = tmp_path / "sys-records"
    Record(
        "git",
        kind="system",
        min_version="2.0",
        deltas=(
            RecordDelta(
                1,
                "2.45.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Git.", {}),
            ),
        ),
    ).save(records_dir)
    cat = Catalogue.of_records(records_dir)
    sys_bin = tmp_path / "sys-bin"
    sys_bin.mkdir()
    git_exe = sys_bin / ("git.exe" if platform.system() == "Windows" else "git")
    git_exe.write_text("#!/bin/sh\necho git 2.45.0\n", encoding="utf-8")
    monkeypatch.setattr(
        "shutil.which", lambda name, path=None: str(git_exe) if name == "git" else None
    )
    monkeypatch.setattr(_engine, "read_version", lambda argv: "git version 2.45.0")
    lock = Lock((HERE,), {"git": Locked("2.45.0")})
    home = Home(tmp_path / "sys-home")
    sys_env = Env.for_project(tmp_path / "sys-proj")
    first = sys_env.create(lock, cat, home=home)
    assert first[0].receipt is not None and first[0].receipt.stamp is not None
    assert first[0].receipt.source == "store"
    monkeypatch.setattr(
        _engine,
        "read_version",
        lambda argv: (_ for _ in ()).throw(AssertionError("should reuse stamp")),
    )
    second = sys_env.refresh(lock, cat, home=home)
    assert second[0].receipt == first[0].receipt

    # 5. system_base_paths covers POSIX, Windows, and refuses unknown hosts.
    assert system_base_paths("linux-x64") == ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
    assert system_base_paths("macos-arm64") == (
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    )
    assert system_base_paths("windows-x64", {"SystemRoot": r"C:\Win"}) == (
        r"C:\Win\System32",
        r"C:\Win",
        r"C:\Win\System32\Wbem",
        r"C:\Win\System32\WindowsPowerShell\v1.0",
    )
    with pytest.raises(EnvError) as err_host:
        system_base_paths("plan9-sparc")
    assert err_host.value.code == "unsupported_host"


def test_env_create_enforces_requirements_constraints_on_host_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Env.create` enforces full constraints on host, system-check, and env probes."""
    from livery.toolroom import Requirement, _engine

    records_dir = tmp_path / "records"
    Record(
        "git",
        kind="system",
        deltas=(
            RecordDelta(
                1,
                "2.40.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Git.", {}),
            ),
        ),
    ).save(records_dir)
    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "0.16.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Ruff.", {}),
            ),
        ),
    ).save(records_dir)
    cat = Catalogue.of_records(records_dir)
    home = Home(tmp_path / "home")
    env = Env.for_project(tmp_path / "proj")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    exe_name = "git.exe" if platform.system() == "Windows" else "git"
    git_exe = fake_bin / exe_name
    git_exe.write_text("#!/bin/sh\necho git version 2.40\n", encoding="utf-8")
    ruff_name = "ruff.exe" if platform.system() == "Windows" else "ruff"
    ruff_exe = fake_bin / ruff_name
    ruff_exe.write_text("#!/bin/sh\necho ruff 0.16.0\n", encoding="utf-8")

    monkeypatch.setattr(
        "shutil.which",
        lambda name, path=None: str(git_exe) if name == "git" else None,
    )
    monkeypatch.setattr(
        _engine,
        "read_version",
        lambda argv: "git version 2.40" if "git" in argv[0] else "ruff 0.16.0",
    )

    # 2-part reported "2.40" satisfies ">=2.40.0".
    from livery.toolroom import Constraint

    lock = Lock((HERE,), {"git": Locked("2.40.0", allow_host=True)})
    made = env.create(
        lock,
        cat,
        home=home,
        floors={"git": ("2.40.0", "workshop.toml")},
        requirements=(Requirement.parse("git>=2.40.0"),),
    )
    assert made[0].receipt is not None and made[0].receipt.source == "host"
    assert (
        env._fresh_host_receipt(
            "git", min_version="2.40.0", constraints=(Constraint(">=", "2.40"),)
        )
        is not None
    )
    assert env._fresh_host_receipt("git", min_version="2.45.0") is None
    assert (
        env._fresh_host_receipt("git", constraints=(Constraint("<", "2.40.0"),)) is None
    )

    # Tightening an upper bound invalidates the cached host receipt and triggers re-probe.
    strict_lock = Lock((HERE,), {"git": Locked("2.40.0", allow_host=False)})
    with pytest.raises(
        EnvError,
        match=r"does not satisfy <2\.40\.0; required by git<2\.40\.0 \(workshop\.toml\)",
    ):
        env.create(
            strict_lock,
            cat,
            home=home,
            requirements=(Requirement.parse("git<2.40.0", site="workshop.toml"),),
        )

    # Env receipt is also invalidated when a tightened constraint excludes answered version.
    env_lock = Lock((HERE,), {"ruff": Locked("0.16.0", env=True)})
    ok_env = env.create(
        env_lock,
        cat,
        home=home,
        env_bin=fake_bin,
        requirements=(Requirement.parse("ruff>=0.16,<0.17", site="workshop.toml"),),
    )
    assert ok_env[0].receipt is not None and ok_env[0].receipt.source == "env"
    assert (
        env._fresh_env_receipt(
            "ruff", "0.16.0", fake_bin, "0.16", (Constraint("<", "0.17"),)
        )
        is not None
    )
    with pytest.raises(EnvError, match=r"does not satisfy !=0\.16\.0"):
        env.create(
            env_lock,
            cat,
            home=home,
            env_bin=fake_bin,
            requirements=(Requirement.parse("ruff!=0.16.0", site="workshop.toml"),),
        )
    assert env._fresh_env_receipt("ruff", "0.16.0", fake_bin, "0.17.0") is None


def test_env_cbor_validation_display_atomic_write_and_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover digest/stamp/receipt/state CBOR validation, display, and edge branches."""
    import os

    from livery.toolroom._env import (
        _atomic_write_bytes,
        _bytes_to_digest,
        _digest_to_bytes,
        _validate_stubs_map,
    )

    # _digest_to_bytes and _bytes_to_digest edge and error paths.
    assert _digest_to_bytes("") == b""
    for bad_digest in (
        "md5:" + "aa" * 16,
        "sha256:" + "zz" * 32,
        "sha256:  " + "aa" * 31,
    ):
        with pytest.raises(EnvError) as err_dig:
            _digest_to_bytes(bad_digest)
        assert err_dig.value.code == "invalid_state"
    for bad_bytes in (b"short", "not-bytes"):
        with pytest.raises(EnvError) as err_b:
            _bytes_to_digest(bad_bytes)
        assert err_b.value.code == "invalid_state"

    # Stamp.to_display and Stamp.from_cbor error paths.
    stamp = Stamp("/bin/git", 42, 999)
    assert stamp.to_display() == {"path": "/bin/git", "size": 42, "mtime_ns": 999}
    for bad_stamp in (
        "not-a-dict",
        {"path": "/bin/git"},
        {"path": "", "size": 1, "mtime_ns": 1},
        {"path": "/bin/git", "size": True, "mtime_ns": 1},
        {"path": "/bin/git", "size": 1, "mtime_ns": -1},
    ):
        with pytest.raises(EnvError) as err_st:
            Stamp.from_cbor(bad_stamp)
        assert err_st.value.code == "invalid_state"

    # ToolReceipt.to_display (full and minimal).
    full_rec = ToolReceipt(
        "tea",
        "1.0.0",
        HERE,
        "download",
        "path",
        digest="sha256:" + "aa" * 32,
        tool_dir="/store/tea",
        paths=("/store/tea/bin",),
        env={"B": "2", "A": "1"},
        entry_points=("b", "a"),
        source="host",
        answered="1.0.0",
        stamp=stamp,
        tree="sha256:" + "bb" * 32,
    )
    assert full_rec.to_display() == {
        "tool": "tea",
        "version": "1.0.0",
        "host": HERE,
        "kind": "download",
        "mode": "path",
        "source": "host",
        "digest": "sha256:" + "aa" * 32,
        "tree": "sha256:" + "bb" * 32,
        "tool_dir": "/store/tea",
        "paths": ["/store/tea/bin"],
        "env": {"A": "1", "B": "2"},
        "entry_points": ["a", "b"],
        "answered": "1.0.0",
        "stamp": {"path": "/bin/git", "size": 42, "mtime_ns": 999},
    }
    min_rec = ToolReceipt("tea", "1.0.0", HERE, "download", "link")
    assert min_rec.to_display() == {
        "tool": "tea",
        "version": "1.0.0",
        "host": HERE,
        "kind": "download",
        "mode": "link",
        "source": "store",
    }

    # ToolReceipt.from_cbor validation errors.
    base_map: dict[str, object] = {
        "tool": "tea",
        "version": "1.0.0",
        "host": HERE,
        "kind": "download",
        "mode": "link",
    }
    bad_receipts: list[object] = [
        "not-a-dict",
        {k: v for k, v in base_map.items() if k != "tool"},
        {**base_map, "tool_dir": 123},
        {**base_map, "paths": "nope"},
        {**base_map, "env": {"K": 1}},
        {**base_map, "entry_points": [1]},
        {**base_map, "source": ""},
        {**base_map, "answered": 123},
    ]
    for bad_rec in bad_receipts:
        with pytest.raises(EnvError) as err_rec:
            ToolReceipt.from_cbor(bad_rec)
        assert err_rec.value.code == "invalid_state"

    # receipt_gap reports changed stamped binary for both env and host sources.
    exe = tmp_path / "prog"
    exe.write_bytes(b"1234")
    stale_stamp = Stamp(str(exe), 9999, 0)
    assert "env binary" in receipt_gap(
        "prog",
        ToolReceipt(
            "prog", "1.0", HERE, "pypi", "none", source="env", stamp=stale_stamp
        ),
    )
    assert "stamped binary" in receipt_gap(
        "prog",
        ToolReceipt(
            "prog", "1.0", HERE, "system", "none", source="host", stamp=stale_stamp
        ),
    )

    # _atomic_write_bytes cleans up temp file when os.replace fails.
    target = tmp_path / "atomic.cbor"

    def boom_replace(src: object, dst: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", boom_replace)
    with pytest.raises(OSError, match="replace failed"):
        _atomic_write_bytes(target, b"payload")
    monkeypatch.undo()
    assert not list(tmp_path.glob(".atomic.cbor.*.tmp"))

    # _validate_stubs_map validation errors.
    bad_stubs_cases: tuple[object, ...] = (
        "not-a-dict",
        {"digest": b"short"},
        {"targets": []},
    )
    for bad_stubs in bad_stubs_cases:
        with pytest.raises(EnvError) as err_stubs:
            _validate_stubs_map(bad_stubs, where="stubs")
        assert err_stubs.value.code == "invalid_state"

    # Env.state validation errors for every field.
    env = Env.for_project(tmp_path / "state-proj")
    env.directory.mkdir(parents=True)
    bad_state_cases: tuple[cbor.Value, ...] = (
        [],
        {"schema": 1, "fp": b"short"},
        {"schema": 1, "lock_sha": b"short"},
        {"schema": 1, "receipts": []},
        {"schema": 1, "links": [1]},
        {"schema": 1, "paths": [1]},
        {"schema": 1, "env": {"K": 1}},
    )
    for bad_state in bad_state_cases:
        env.state_path.write_bytes(cbor.encode(bad_state))
        with pytest.raises(EnvError) as err_state:
            env.state()
        assert err_state.value.code == "invalid_state"

    # Env.fingerprint returns None when fp is absent; Env.metadata skips empty host.
    env.state_path.write_bytes(cbor.encode({"schema": 1}))
    assert env.fingerprint() is None
    assert env.metadata() == {}

    # Env.write_stubs_state clears stubs key when receipts exist and targets are empty.
    env.write_receipts({"tea": min_rec}, host=HERE)
    env.write_stubs_state({"targets": {"python": {"dir": "typings"}}})
    assert "stubs" in env.state()
    env.write_stubs_state({"targets": {}})
    assert "stubs" not in env.state()
    assert "tea" in env.receipts()

    # Env.write_receipts refuses bad lock_sha length.
    with pytest.raises(EnvError) as err_lock_sha:
        env.write_receipts({}, host=HERE, lock_sha=b"short")
    assert err_lock_sha.value.code == "invalid_state"

    # _fresh_cached_receipt rejects mode mismatch.
    stamped_rec = ToolReceipt(
        "tea",
        "1.0.0",
        HERE,
        "system",
        "path",
        source="host",
        stamp=Stamp(str(exe), exe.stat().st_size, exe.stat().st_mtime_ns),
    )
    env.write_receipts({"tea": stamped_rec}, host=HERE)
    assert (
        env._fresh_cached_receipt("tea", expected_source="host", expected_mode="link")
        is None
    )

    # Env.check reports changed stamped binary for non-env source.
    changed_rec = ToolReceipt(
        "git",
        "2.45.0",
        HERE,
        "system",
        "none",
        source="host",
        stamp=Stamp(str(exe), exe.stat().st_size + 1, exe.stat().st_mtime_ns),
    )
    env.write_receipts({"git": changed_rec}, host=HERE)
    check_lock = Lock((HERE,), {"git": Locked("2.45.0", allow_host=True)})
    assert "stamped binary" in env.check(check_lock, host=HERE)["git"]

    # Env.remove tolerates missing link entry inside bin_dir.
    env.bin_dir.mkdir(parents=True)
    env.write_receipts({"git": changed_rec}, host=HERE, links=("already-gone",))
    assert env.remove() is True

    # Warm kind=="system" receipt with mode=="none" skips relinking branch.
    sys_records = tmp_path / "sys-none-records"
    Record(
        "git",
        kind="system",
        mode="none",
        min_version="2.0",
        deltas=(
            RecordDelta(
                1,
                "2.45.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Git.", {}),
            ),
        ),
    ).save(sys_records)
    sys_cat = Catalogue.of_records(sys_records)
    git_name = "git.exe" if platform.system() == "Windows" else "git"
    git_bin = tmp_path / "sys-none-bin"
    git_bin.mkdir()
    git_exe = git_bin / git_name
    git_exe.write_text("#!/bin/sh\necho git 2.45.0\n", encoding="utf-8")
    monkeypatch.setattr(
        "shutil.which", lambda name, path=None: str(git_exe) if name == "git" else None
    )
    monkeypatch.setattr(_engine, "read_version", lambda argv: "git version 2.45.0")
    sys_home = Home(tmp_path / "sys-none-home")
    sys_env = Env.for_project(tmp_path / "sys-none-proj")
    sys_lock = Lock((HERE,), {"git": Locked("2.45.0")})
    first_sys = sys_env.create(sys_lock, sys_cat, home=sys_home)
    assert first_sys[0].receipt is not None and first_sys[0].receipt.mode == "none"
    monkeypatch.setattr(
        _engine,
        "read_version",
        lambda argv: (_ for _ in ()).throw(AssertionError("should reuse stamp")),
    )
    second_sys = sys_env.refresh(sys_lock, sys_cat, home=sys_home)
    assert second_sys[0].receipt == first_sys[0].receipt


def test_make_link_and_launcher_never_follow_existing_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replacing an existing symlink never writes through it into the target."""
    if platform.system() == "Windows":
        pytest.skip("POSIX symlink replacement test")
    target = tmp_path / "real-tool"
    original = b"#!/bin/sh\necho ORIGINAL\n"
    target.write_bytes(original)
    target.chmod(0o755)
    link = tmp_path / "bin" / "tool"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    placed = _engine._make_link(target, link)
    assert placed == link
    assert link.is_symlink()
    assert target.read_bytes() == original

    # When symlink() raises OSError, _launcher replaces the symlink cleanly
    # instead of overwriting target through it.
    def _refuse(_target: Path, _link: Path) -> None:
        raise OSError("symlinks refused")

    monkeypatch.setattr(_engine, "symlink", _refuse)
    placed_wrapper = _engine._make_link(target, link)
    assert placed_wrapper == link
    assert not link.is_symlink()
    assert link.is_file()
    assert f'exec "{target}" "$@"' in link.read_text(encoding="utf-8")
    assert target.read_bytes() == original

    # Calling _launcher directly on an existing symlink also unlinks first.
    direct_link = tmp_path / "bin" / "direct-tool"
    direct_link.symlink_to(target)
    placed_direct = _engine._launcher(target, direct_link)
    assert placed_direct == direct_link
    assert not direct_link.is_symlink()
    assert target.read_bytes() == original


def test_env_upgrade_prunes_legacy_links_json_without_mutating_target(
    tmp_path: Path,
) -> None:
    """Upgrading a pre-state.cbor env prunes stale legacy links and refreshes active ones."""
    if platform.system() == "Windows":
        pytest.skip("POSIX symlink upgrade test")
    payload = _zip({"tea": b"#!/bin/sh\necho tea\n"})
    mirror_dir = tmp_path / "mirror"
    ObjectStore.create(mirror_dir).put(payload)
    records_dir = tmp_path / "records"
    _tea_record(payload, mode="link").save(records_dir)
    cat = Catalogue.of_records(records_dir)
    dep = cat.deployment("tea", "1.0.0", HERE).digest()
    lock = Lock((HERE,), {"tea": Locked("1.0.0", {HERE: dep})})
    sources = sources_from_table({"sources": ["mirror"]}, tmp_path)
    home = Home(tmp_path / "home")

    proj = tmp_path / "proj"
    env = Env.for_project(proj)
    env.bin_dir.mkdir(parents=True)
    existing_target = tmp_path / "existing-tea"
    existing_bytes = b"#!/bin/sh\necho KEEP\n"
    existing_target.write_bytes(existing_bytes)
    existing_target.chmod(0o755)
    (env.bin_dir / "tea").symlink_to(existing_target)
    (env.bin_dir / "stale-bin").symlink_to(existing_target)
    (env.bin_dir / ".links.json").write_text('["tea", "stale-bin"]', encoding="utf-8")

    env.create(lock, cat, home=home, sources=sources, offline=True)
    assert not (env.bin_dir / "stale-bin").exists()
    assert (env.bin_dir / "tea").is_symlink()
    assert existing_target.read_bytes() == existing_bytes
    assert not (env.bin_dir / ".links.json").exists()

    # Corrupt legacy .links.json falls back cleanly to ().
    corrupt_dir = tmp_path / "corrupt-bin"
    corrupt_dir.mkdir()
    (corrupt_dir / ".links.json").write_text("{bad", encoding="utf-8")
    from livery.toolroom._env import _legacy_previous_links

    assert _legacy_previous_links(corrupt_dir) == ()
    (corrupt_dir / ".links.json").write_text('{"a": 1}', encoding="utf-8")
    assert _legacy_previous_links(corrupt_dir) == ()
