"""Tests for `Env`: create, idempotent refresh, emit, check, remove, and Home.envs."""

from __future__ import annotations

import io
import platform
import zipfile
from pathlib import Path

import pytest

from livery.strongroom import Store as ObjectStore
from livery.strongroom import digest_of
from livery.toolroom import (
    DEFAULT_ENV_DIR,
    ENV_META,
    LEGACY_ENV_DIR,
    LEGACY_ENV_META,
    STUBS_META,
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
    StoreError,
    Surface,
    ToolReceipt,
    _engine,
    host_key,
    mode_of,
    receipt_gap,
    source_mark,
    sources_from_table,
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

    # Create provisions .toolroom/bin and .toolroom/receipts and caches under Home.tools.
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
    assert (env.bin_dir / "tea").exists() or (env.bin_dir / "tea.exe").exists()
    assert (env.receipts_dir / "tea.json").is_file()
    assert env.metadata()["host"] == HERE
    assert env.metadata()["lock"] == str(lock_file.resolve())

    # Idempotent refresh does not rewrite receipts or re-install from store.
    mtime_before = (env.receipts_dir / "tea.json").stat().st_mtime_ns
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
    assert (env.receipts_dir / "tea.json").stat().st_mtime_ns == mtime_before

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
    with pytest.raises(EnvError, match=r"not in toolroom\.lock"):
        env.create(scoped_lock, cat, home=home, names=("ghost",))
    with pytest.raises(EnvError, match="not for this host"):
        env.create(scoped_lock, cat, home=home, names=("ruff",))
    with pytest.raises(EnvError, match="the modes are"):
        mode_of({"tea": "bogus"}, "tea", "download")

    # Path mode + stale receipt pruning + receipt_gap + check drift/mismatch.
    src = sources_from_table({"sources": ["mirror"]}, tmp_path)
    env.create(scoped_lock, cat, home=home, sources=src, offline=True)
    stale = ToolReceipt("old", "0.1.0", HERE, "pypi", "path")
    stale.save(env.receipts_dir / "old.json")
    env.refresh(scoped_lock, cat, home=home, sources=src, offline=True)
    assert not (env.receipts_dir / "old.json").exists()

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

    # receipt_gap checks missing path, missing entry point, missing abs env path, and host binary.
    assert "is not there" in receipt_gap(
        "x", ToolReceipt("x", "1", HERE, "download", "path", paths=("/no/such/path",))
    )
    assert "does not run" in receipt_gap(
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
    assert "not on PATH now" in receipt_gap(
        "no_such_host_tool_xyz",
        ToolReceipt("no_such_host_tool_xyz", "1", HERE, "system", "none"),
    )

    # Corrupt metadata file returns empty metadata dict cleanly.
    env.meta_path.write_text("{bad", encoding="utf-8")
    assert env.metadata() == {}
    env.meta_path.write_text('{"schema": 99}', encoding="utf-8")
    assert env.metadata() == {}

    # Corrupt receipt file refuses on ToolReceipt.load.
    bad_rec = tmp_path / "bad.json"
    bad_rec.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not a receipt"):
        ToolReceipt.load(bad_rec)
    bad_rec.write_text('{"schema": 9}', encoding="utf-8")
    with pytest.raises(ValueError, match="schema 1"):
        ToolReceipt.load(bad_rec)
    bad_rec.write_text('{"schema": 1, "tool": "x"}', encoding="utf-8")
    with pytest.raises(ValueError, match="not a receipt"):
        ToolReceipt.load(bad_rec)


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
        lambda self, **kw: (_ for _ in ()).throw(StoreError("locked")),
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

    assert _stamp(tmp_path / "missing") == {}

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
    monkeypatch.setattr("shutil.which", lambda n, path=None: None)
    assert "MISSING" in env.check(lock, required=("node",))["node"]

    node_exe.write_text("#!/bin/sh\necho v22.6.0-longer\n", encoding="utf-8")
    assert env._fresh_host_receipt("node") is None
    ToolReceipt("node", "22.0.0", HERE, "download", "none", source="store").save(
        env.receipts_dir / "node.json"
    )
    assert env._fresh_host_receipt("node") is None
    (env.receipts_dir / "node.json").write_text("{corrupt", encoding="utf-8")
    assert env._fresh_host_receipt("node") is None

    shared = tmp_path / "shared-bin"
    shared.mkdir()
    ToolReceipt("a", "1.0.0", HERE, "download", "path", paths=(str(shared),)).save(
        env.receipts_dir / "a.json"
    )
    ToolReceipt("b", "1.0.0", HERE, "download", "path", paths=(str(shared),)).save(
        env.receipts_dir / "b.json"
    )
    (env.receipts_dir / "node.json").unlink()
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
    env.receipts_dir.mkdir(parents=True)
    ToolReceipt(
        "ruff",
        "0.17.6",
        HERE,
        "download",
        "path",
        paths=(r"C:\Users\dev\.local\share\footman\toolroom\tools\ruff@0.17.6", "E:"),
    ).save(env.receipts_dir / "ruff.json")
    posix = env.emit("posix")
    assert "/c/Users/dev/.local/share/footman/toolroom/tools/ruff@0.17.6:/e" in posix
    win = env.emit("windows")
    assert r"C:\Users\dev\.local\share\footman\toolroom\tools\ruff@0.17.6;E:" in win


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
    assert first["ruff"].receipt.deployment == str(g1.digest)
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
    assert second["ruff"].receipt.deployment == str(g2.digest)
    assert second["ruff"].receipt.tool_dir != first["ruff"].receipt.tool_dir
    assert env.check(lock2, host=HERE)["ruff"] == ""


def test_env_legacy_dir_and_metadata_migration_and_stubs_removal(
    tmp_path: Path,
) -> None:
    """`Env` migrates legacy metadata/dirs, keeps user files, and deletes `stubs.json`."""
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

    # 1. `Env.metadata()` falls back to legacy metadata when `toolroom.json` is absent.
    proj_meta = tmp_path / "proj-meta"
    env_meta = Env.for_project(proj_meta)
    env_meta.directory.mkdir(parents=True)
    legacy_meta_file = env_meta.directory / LEGACY_ENV_META
    legacy_meta_file.write_text(
        f'{{"schema": 1, "host": "{HERE}", "lock": "/old/toolroom.lock"}}\n',
        encoding="utf-8",
    )
    assert env_meta.metadata()["lock"] == "/old/toolroom.lock"

    # Writing metadata replaces the legacy file with `toolroom.json`.
    env_meta.create(lock, cat, home=home, sources=sources, offline=True)
    assert (env_meta.directory / ENV_META).is_file()
    assert not legacy_meta_file.exists()

    # 2. `Env.remove()` removes `stubs.json`, `toolroom.json`, and legacy metadata.
    env_meta.stubs_meta_path.write_text('{"schema": 1, "targets": {}}\n', "utf-8")
    legacy_meta_file.write_text('{"schema": 1}\n', encoding="utf-8")
    assert env_meta.remove() is True
    assert not env_meta.directory.exists()

    # 3. `Env.create()` removes a managed legacy directory automatically.
    proj_clean = tmp_path / "proj-clean"
    legacy_clean = proj_clean / LEGACY_ENV_DIR
    (legacy_clean / "bin").mkdir(parents=True)
    (legacy_clean / "receipts").mkdir(parents=True)
    (legacy_clean / LEGACY_ENV_META).write_text('{"schema": 1}\n', encoding="utf-8")
    (legacy_clean / STUBS_META).write_text('{"schema": 1}\n', encoding="utf-8")
    env_clean = Env.for_project(proj_clean)
    env_clean.create(lock, cat, home=home, sources=sources, offline=True)
    assert env_clean.directory.is_dir()
    assert not legacy_clean.exists()

    # 4. Unrelated user files inside the legacy directory are preserved untouched.
    proj_keep = tmp_path / "proj-keep"
    legacy_keep = proj_keep / LEGACY_ENV_DIR
    (legacy_keep / "bin").mkdir(parents=True)
    (legacy_keep / LEGACY_ENV_META).write_text('{"schema": 1}\n', encoding="utf-8")
    note = legacy_keep / "notes.txt"
    note.write_text("user note\n", encoding="utf-8")
    Env.for_project(proj_keep).create(
        lock, cat, home=home, sources=sources, offline=True
    )
    assert not (legacy_keep / "bin").exists()
    assert not (legacy_keep / LEGACY_ENV_META).exists()
    assert note.read_text(encoding="utf-8") == "user note\n"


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
