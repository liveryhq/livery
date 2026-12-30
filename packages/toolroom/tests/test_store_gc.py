"""Tests for root lease files, Home.gc(), _sweep.sweep(), Env lease lifecycle, and CLI gc."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import Store as StrongroomStore
from livery.strongroom import Subject, cbor, digest_of
from livery.toolroom import (
    Catalogue,
    Home,
    Lock,
    ToolReceipt,
    _cli,
    _sweep,
)
from livery.toolroom._env import Env
from livery.toolroom._home import ROOT_LEASE_SCHEMA, GcReport


def _make_receipt(
    name: str,
    version: str,
    *,
    host: str = "linux-x64",
    kind: str = "archive",
    mode: str = "link",
    digest: str = "",
    tree: str = "",
) -> ToolReceipt:
    return ToolReceipt(
        tool=name,
        version=version,
        host=host,
        kind=kind,
        mode=mode,
        digest=digest,
        tree=tree,
    )


def _write_state(env_dir: Path) -> None:
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "state.cbor").write_bytes(cbor.encode({"schema": 1}))


def _put_tree(store: StrongroomStore, tmp_dir: Path, name: str, payload: bytes) -> str:
    """Collect a single file directory into strongroom and return its tree digest."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    target = tmp_dir / name
    target.write_bytes(payload)
    os.chmod(target, 0o755)
    tree = store.collect(tmp_dir)
    return str(tree.digest())


def test_root_lease_write_read_and_remove(tmp_path: Path) -> None:
    home = Home(tmp_path / "home")
    env_dir = tmp_path / "project" / ".toolroom"
    env_dir.mkdir(parents=True)
    expected_hash = hashlib.sha256(str(env_dir.resolve()).encode("utf-8")).hexdigest()
    assert home.roots == home.root / "roots"
    assert home.root_lease_path(env_dir) == home.roots / f"{expected_hash}.cbor"

    dep_hex = "ab" * 32
    tree_hex = "cd" * 32
    receipts = {
        "zeta": _make_receipt("zeta", "2.0.0", kind="system", mode="none"),
        "alpha": _make_receipt(
            "alpha",
            "1.2.3",
            digest=f"sha256:{dep_hex}",
            tree=f"sha256:{tree_hex}",
        ),
    }

    before = int(time.time())
    lease_path = home.write_root_lease(env_dir, "linux-x64", receipts)
    after = int(time.time())
    assert lease_path == home.root_lease_path(env_dir)
    assert lease_path.is_file()

    decoded = cbor.decode(lease_path.read_bytes())
    assert isinstance(decoded, dict)
    assert decoded["schema"] == ROOT_LEASE_SCHEMA == 1
    assert decoded["env_dir"] == str(env_dir.resolve())
    assert decoded["host"] == "linux-x64"
    assert before <= decoded["updated_at"] <= after
    assert list(decoded["tools"].keys()) == ["zeta", "alpha"]
    assert decoded["tools"]["alpha"] == {
        "digest": bytes.fromhex(dep_hex),
        "kind": "archive",
        "tree": bytes.fromhex(tree_hex),
        "version": "1.2.3",
    }
    assert decoded["tools"]["zeta"] == {"kind": "system", "version": "2.0.0"}

    # No leftover sibling temp files after atomic write.
    assert [p.name for p in home.roots.iterdir()] == [lease_path.name]

    assert home.remove_root_lease(env_dir) is True
    assert not lease_path.exists()
    assert home.remove_root_lease(env_dir) is False


def test_gc_retains_extra_roots_after_view_deletion_and_sweeps_orphans(
    tmp_path: Path,
) -> None:
    home = Home(tmp_path / "home")
    env_dir = tmp_path / "proj" / ".toolroom"
    _write_state(env_dir)

    store = home.open_store()
    try:
        live_tree_str = _put_tree(
            store, tmp_path / "src_live", "live-bin", b"live-content" * 8
        )
        orphan_tree_str = _put_tree(
            store, tmp_path / "src_orphan", "orphan-bin", b"orphan-content" * 8
        )
        store.seal()
    finally:
        store.close()

    dep_hex = "11" * 32
    home.write_root_lease(
        env_dir,
        "linux-x64",
        {
            "live": _make_receipt(
                "live",
                "1.0.0",
                digest=f"sha256:{dep_hex}",
                tree=live_tree_str,
            )
        },
    )

    # Confirm views directory does not exist (simulating deleted <home>/tools/*).
    assert not home.tools.exists()

    # Dry run sees orphan objects but leaves them intact.
    dry = home.gc(dry_run=True)
    assert isinstance(dry, GcReport)
    assert dry.kept_leases == 1
    assert dry.pruned_leases == 0
    assert dry.swept_objects >= 1
    assert dry.bytes_reclaimed > 0
    assert dry.compacted_packs == 0

    store = home.open_store()
    try:
        assert store.state(digest_of(b"orphan-content" * 8)) == "present"
        assert store.state(digest_of(b"live-content" * 8)) == "present"
    finally:
        store.close()

    # Live gc sweeps orphan objects while retaining the leased tree + blob.
    report = home.gc()
    assert report.kept_leases == 1
    assert report.pruned_leases == 0
    assert report.swept_objects >= 1
    assert report.bytes_reclaimed > 0

    store = home.open_store()
    try:
        assert store.state(digest_of(b"live-content" * 8)) == "present"
        assert store.state(digest_of(b"orphan-content" * 8)) == "absent"
        assert live_tree_str
        assert orphan_tree_str
    finally:
        store.close()


def test_gc_prunes_stale_malformed_and_expired_leases_and_cleans_dirs(
    tmp_path: Path,
) -> None:
    home = Home(tmp_path / "home")
    home.roots.mkdir(parents=True)

    # Live env keeping one unqualified view, one qualified view, and delegated tools.
    live_env = tmp_path / "live" / ".toolroom"
    _write_state(live_env)
    dep_hex = "aa" * 32
    short = dep_hex[:12]
    home.write_root_lease(
        live_env,
        "linux-x64",
        {
            "kept": _make_receipt("kept", "1.0.0", digest=f"sha256:{dep_hex}"),
            "pytool": _make_receipt("pytool", "2.0.0", kind="pypi"),
            "nodetool": _make_receipt("nodetool", "3.0.0", kind="npm"),
            "nettool": _make_receipt("nettool", "4.0.0", kind="dotnet"),
        },
    )

    # Missing state.cbor lease.
    missing_env = tmp_path / "gone" / ".toolroom"
    missing_lease = home.write_root_lease(
        missing_env, "linux-x64", {"old": _make_receipt("old", "0.1.0")}
    )

    # Malformed CBOR lease, non-dict lease, wrong schema, bool schema, bad fields.
    corrupt_lease = home.roots / "01_corrupt.cbor"
    corrupt_lease.write_bytes(b"\xff\xfe\xfd")
    list_lease = home.roots / "02_list.cbor"
    list_lease.write_bytes(cbor.encode([1, 2, 3]))
    wrong_schema = home.roots / "03_schema.cbor"
    wrong_schema.write_bytes(
        cbor.encode(
            {
                "env_dir": str(live_env),
                "host": "linux-x64",
                "schema": 99,
                "tools": {},
                "updated_at": int(time.time()),
            }
        )
    )
    bool_schema = home.roots / "04_bool.cbor"
    bool_schema.write_bytes(
        cbor.encode(
            {
                "env_dir": str(live_env),
                "host": "linux-x64",
                "schema": True,
                "tools": {},
                "updated_at": int(time.time()),
            }
        )
    )
    bad_tools = home.roots / "05_bad_tools.cbor"
    bad_tools.write_bytes(
        cbor.encode(
            {
                "env_dir": str(live_env),
                "host": "linux-x64",
                "schema": ROOT_LEASE_SCHEMA,
                "tools": "nope",
                "updated_at": int(time.time()),
            }
        )
    )

    # Expired lease (state.cbor exists, but updated_at is 10 days old).
    old_env = tmp_path / "old" / ".toolroom"
    _write_state(old_env)
    expired_lease = home.roots / "06_expired.cbor"
    expired_lease.write_bytes(
        cbor.encode(
            {
                "env_dir": str(old_env.resolve()),
                "host": "linux-x64",
                "schema": ROOT_LEASE_SCHEMA,
                "tools": {
                    "expired-tool": {"kind": "archive", "version": "0.9.0"},
                },
                "updated_at": int(time.time()) - 10 * 86400,
            }
        )
    )

    # Fresh lease with a non-dict tool entry (should keep lease, skip bad entry).
    partial_env = tmp_path / "partial" / ".toolroom"
    _write_state(partial_env)
    partial_lease = home.roots / "07_partial.cbor"
    partial_lease.write_bytes(
        cbor.encode(
            {
                "env_dir": str(partial_env.resolve()),
                "host": "linux-x64",
                "schema": ROOT_LEASE_SCHEMA,
                "tools": {
                    "bad-entry": "skip-me",
                    "no-version": {"kind": "archive"},
                },
                "updated_at": int(time.time()),
            }
        )
    )

    # Populate <home>/tools/* including kept, staging .build-*, plain file, read-only, symlink.
    (home.tools / "kept@1.0.0").mkdir(parents=True)
    (home.tools / f"kept@1.0.0-{short}").mkdir(parents=True)
    (home.tools / ".build-in-progress").mkdir(parents=True)
    (home.tools / "stray-file").write_text("keep", encoding="utf-8")

    dead_view = home.tools / "dead@1.0.0"
    dead_view.mkdir(parents=True)
    ro_file = dead_view / "readonly.bin"
    ro_file.write_bytes(b"x" * 64)
    os.chmod(ro_file, stat.S_IREAD)
    os.chmod(dead_view, stat.S_IREAD | stat.S_IEXEC)

    # Also test symlink inside an unreferenced view directory.
    dead_sym_view = home.tools / "deadsym@1.0.0"
    dead_sym_view.mkdir(parents=True)
    (dead_sym_view / "real").write_bytes(b"y" * 16)
    (dead_sym_view / "link").symlink_to(dead_sym_view / "real")

    # Populate delegated tool directories under uv/npm/dotnet.
    for root, keep_name, dead_name in (
        (home.uv / "tools", "pytool@2.0.0", "oldpy@0.1.0"),
        (home.npm / "tools", "nodetool@3.0.0", "oldnpm@0.1.0"),
        (home.dotnet / "tools", "nettool@4.0.0", "oldnet@0.1.0"),
    ):
        (root / keep_name).mkdir(parents=True)
        (root / "note.txt").write_text("ignore", encoding="utf-8")
        dead_dir = root / dead_name
        dead_dir.mkdir(parents=True)
        (dead_dir / "bin").write_bytes(b"z" * 32)

    # Symlink directory under uv/tools pointing to a dead directory.
    sym_target = tmp_path / "sym-target"
    sym_target.mkdir()
    (sym_target / "file").write_bytes(b"w" * 12)
    sym_delegated = home.uv / "tools" / "symdead@0.1.0"
    sym_delegated.symlink_to(sym_target)

    # Negative max_age_days is rejected.
    with pytest.raises(ValueError, match="max_age_days"):
        home.gc(max_age_days=-1)

    # Dry run leaves everything untouched.
    dry = home.gc(dry_run=True, max_age_days=7)
    assert dry.pruned_leases == 7
    assert dry.kept_leases == 2
    assert dry.removed_views == 2
    assert dry.removed_delegated == 4
    assert dry.bytes_reclaimed >= 64 + 16 + 32 * 3
    assert missing_lease.is_file()
    assert corrupt_lease.is_file()
    assert expired_lease.is_file()
    assert dead_view.is_dir()
    assert sym_delegated.is_symlink()

    # Live gc removes stale leases, dead views, and dead delegated dirs.
    report = home.gc(max_age_days=7)
    assert report.pruned_leases == 7
    assert report.kept_leases == 2
    assert report.removed_views == 2
    assert report.removed_delegated == 4
    assert report.bytes_reclaimed >= 64 + 16 + 32 * 3

    assert not missing_lease.exists()
    assert not corrupt_lease.exists()
    assert not list_lease.exists()
    assert not wrong_schema.exists()
    assert not bool_schema.exists()
    assert not bad_tools.exists()
    assert not expired_lease.exists()
    assert partial_lease.is_file()
    assert home.root_lease_path(live_env).is_file()

    assert (home.tools / "kept@1.0.0").is_dir()
    assert (home.tools / f"kept@1.0.0-{short}").is_dir()
    assert (home.tools / ".build-in-progress").is_dir()
    assert (home.tools / "stray-file").is_file()
    assert not dead_view.exists()
    assert not dead_sym_view.exists()

    assert (home.uv / "tools" / "pytool@2.0.0").is_dir()
    assert (home.npm / "tools" / "nodetool@3.0.0").is_dir()
    assert (home.dotnet / "tools" / "nettool@4.0.0").is_dir()
    assert not (home.uv / "tools" / "oldpy@0.1.0").exists()
    assert not (home.npm / "tools" / "oldnpm@0.1.0").exists()
    assert not (home.dotnet / "tools" / "oldnet@0.1.0").exists()
    assert not sym_delegated.exists()
    assert sym_target.is_dir()  # target outside home is never deleted


def test_gc_compacts_multiple_packs(tmp_path: Path) -> None:
    home = Home(tmp_path / "home")
    store = home.open_store()
    try:
        d1 = store.put(b"pack-one-" * 20)
        store.seal()
        d2 = store.put(b"pack-two-" * 20)
        store.seal()
        # Root both objects via refs so sweep retains them across compaction.
        store.set_ref("tools", "t1", d1, by=Subject("person", "tester"))
        store.set_ref("tools", "t2", d2, by=Subject("person", "tester"))
        store.seal()
        packs_before = list((home.store / "objects" / "pack").glob("*.pack"))
        assert len(packs_before) >= 2
    finally:
        store.close()

    report = home.gc()
    packs_after = list((home.store / "objects" / "pack").glob("*.pack"))
    assert len(packs_after) == 1
    assert report.compacted_packs == len(packs_before) - report.swept_objects - 1
    assert report.compacted_packs >= 1


def test_sweep_entrypoint_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    assert _sweep.sweep(data_dir=data) == ["store: no tool store here; nothing swept"]

    home = Home.under(data)
    home.roots.mkdir(parents=True)
    dry_lines = _sweep.sweep(data_dir=data, dry_run=True, max_age_days=5)
    assert len(dry_lines) == 1
    assert "would reclaim" in dry_lines[0]
    assert "leases pruned=0 kept=0" in dry_lines[0]

    home.open_store().close()
    live_lines = _sweep.sweep(data_dir=data)
    assert len(live_lines) == 1
    assert "reclaimed" in live_lines[0]

    def _boom(self: Home, **kwargs: Any) -> GcReport:
        raise OSError("disk full")

    monkeypatch.setattr(Home, "gc", _boom)
    assert _sweep.sweep(data_dir=data) == ["store: sweep skipped (disk full)"]


def test_env_lease_lifecycle_and_strict_sources_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = Home(tmp_path / "home")
    env = Env.for_project(tmp_path / "proj")

    seen_strict: list[bool] = []
    import livery.toolroom as toolroom_pkg

    class _FakeStore:
        def __init__(
            self,
            _home: Home,
            *,
            host: str = "",
            sources: Any = (),
            offline: bool = False,
            strict_sources: bool = False,
            progress: Any = None,
        ) -> None:
            _ = (_home, sources, offline, progress)
            self.host = host or "linux-x64"
            seen_strict.append(strict_sources)

        def supply_many(self, requests: Any) -> list[Any]:
            assert list(requests) == []
            return []

    monkeypatch.setattr(toolroom_pkg, "Store", _FakeStore)
    lock = Lock(hosts=("linux-x64",), tools={})
    catalogue = Catalogue(tools={})

    env.create(lock, catalogue, home=home, host="linux-x64", strict_sources=True)
    assert seen_strict == [True]
    lease = home.root_lease_path(env.directory)
    assert lease.is_file()
    doc = cbor.decode(lease.read_bytes())
    assert isinstance(doc, dict)
    assert doc["schema"] == ROOT_LEASE_SCHEMA
    assert doc["env_dir"] == str(env.directory.resolve())

    env.refresh(lock, catalogue, home=home, host="linux-x64", strict_sources=False)
    assert seen_strict == [True, False]
    assert lease.is_file()

    assert env.remove(home=home) is True
    assert not lease.exists()
    assert env.remove(home=home) is False


def test_cli_gc_remove_and_create_strict_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_dir = tmp_path / "home"
    home = Home(home_dir)
    (home.tools / "orphan@0.1.0").mkdir(parents=True)
    (home.tools / "orphan@0.1.0" / "bin").write_bytes(b"hello")

    # Invalid --max-age exits non-zero.
    assert _cli.main(["--home", str(home_dir), "gc", "--max-age=-1"]) == 1
    assert "--max-age must be >= 0" in capsys.readouterr().err

    # Dry run reports without deleting.
    assert _cli.main(["--home", str(home_dir), "gc", "--dry-run", "--max-age=7"]) == 0
    out_dry = capsys.readouterr().out
    assert "views removed=1" in out_dry
    assert "would reclaim" in out_dry
    assert (home.tools / "orphan@0.1.0").is_dir()

    # Live gc removes orphan view.
    assert _cli.main(["--home", str(home_dir), "gc"]) == 0
    out_live = capsys.readouterr().out
    assert "views removed=1" in out_live
    assert "reclaimed" in out_live
    assert not (home.tools / "orphan@0.1.0").exists()

    # toolroom remove deletes lease.
    env_dir = tmp_path / "proj" / ".toolroom"
    _write_state(env_dir)
    lease = home.write_root_lease(env_dir, "linux-x64", {})
    assert lease.is_file()
    assert _cli.main(["--home", str(home_dir), "remove", str(env_dir)]) == 0
    assert not lease.exists()

    # toolroom create forwards strict-sources from config TOML.
    proj = tmp_path / "strict_proj"
    proj.mkdir()
    cfg = proj / "toolroom.toml"
    cfg.write_text("[toolroom]\nstrict-sources = true\n", encoding="utf-8")
    lock_file = proj / "toolroom.lock"
    lock_file.write_text(
        Lock(hosts=("linux-x64",), tools={}).to_toml(), encoding="utf-8"
    )

    captured: dict[str, Any] = {}

    def _fake_create(self: Env, *args: Any, **kwargs: Any) -> tuple[Any, ...]:
        captured.update(kwargs)
        return ()

    monkeypatch.setattr(
        Catalogue,
        "from_table",
        classmethod(lambda cls, *args, **kwargs: Catalogue({})),
    )
    monkeypatch.setattr(Env, "create", _fake_create)
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "--host",
                "linux-x64",
                "create",
                str(proj / ".toolroom"),
                "--config",
                str(cfg),
                "--lock",
                str(lock_file),
            ]
        )
        == 0
    )
    assert captured["strict_sources"] is True


def test_home_helpers_and_atomic_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.toolroom._home import _remove_path, _tree_bytes

    # _remove_path handles absent paths and nested dirs + symlink dirs cleanly.
    _remove_path(tmp_path / "does-not-exist")
    nested = tmp_path / "nested"
    (nested / "sub").mkdir(parents=True)
    (nested / "sub" / "f").write_bytes(b"data")
    (nested / "sublink").symlink_to(nested / "sub")
    _remove_path(nested)
    assert not nested.exists()

    # _tree_bytes ignores OSError from lstat on both single file/symlink and walk entries.
    sample_file = tmp_path / "sample"
    sample_file.write_bytes(b"abc")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "item").write_bytes(b"def")

    orig_lstat = Path.lstat

    def _fail_lstat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self in (sample_file, tree / "item"):
            raise OSError("vanished")
        return orig_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", _fail_lstat)
    assert _tree_bytes(sample_file) == 0
    assert _tree_bytes(tree) == 0

    # write_root_lease unlinks sibling temp file when os.replace fails.
    home = Home(tmp_path / "home")
    env_dir = tmp_path / "env"
    env_dir.mkdir()

    def _fail_replace(src: Any, dst: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        home.write_root_lease(env_dir, "linux-x64", {})
    assert list(home.roots.iterdir()) == []


def test_gc_sweeps_stale_staging_orphaned_view_records_and_graphs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.strongroom import Digest, ViewRecord

    home = Home(tmp_path / "home")
    home.roots.mkdir(parents=True)
    home.tools.mkdir(parents=True)
    home.graphs.mkdir(parents=True)

    live_env = tmp_path / "live" / ".toolroom"
    _write_state(live_env)
    live_hex = "ab" * 32
    dead_hex = "cd" * 32
    home.write_root_lease(
        live_env,
        "linux-x64",
        {"kept": _make_receipt("kept", "1.0.0", digest=f"sha256:{live_hex}")},
    )

    old_ts = time.time() - 7200
    # Recent staging entry is kept; stale .build-*/.viewing-* dirs and files are swept.
    recent_stage = home.tools / ".build-recent"
    recent_stage.mkdir()
    stale_stage_dir = home.tools / ".viewing-stale-dir"
    stale_stage_dir.mkdir()
    (stale_stage_dir / "payload").write_bytes(b"1234")
    os.utime(stale_stage_dir, (old_ts, old_ts))
    stale_stage_file = home.tools / ".build-stale-file"
    stale_stage_file.write_bytes(b"5678")
    os.utime(stale_stage_file, (old_ts, old_ts))
    vanish_stage = home.tools / ".build-vanish"
    vanish_stage.mkdir()

    # Unreferenced view dir plus orphaned, kept, and corrupt index/views/*.cbor records.
    dead_view = home.tools / "dead@1.0.0"
    dead_view.mkdir()
    (dead_view / "bin").write_bytes(b"dead")
    kept_view = home.tools / "kept@1.0.0"
    kept_view.mkdir()
    views_dir = home.store / "index" / "views"
    views_dir.mkdir(parents=True)
    dead_rec_path = views_dir / "dead.cbor"
    dead_rec_path.write_bytes(
        ViewRecord("dead", str(dead_view), Digest("sha256", dead_hex), False).encode()
    )
    kept_rec_path = views_dir / "kept.cbor"
    kept_rec_path.write_bytes(
        ViewRecord("kept", str(kept_view), Digest("sha256", live_hex), False).encode()
    )
    corrupt_rec_path = views_dir / "corrupt.cbor"
    corrupt_rec_path.write_bytes(b"\xff\xfe")

    # Graphs: subdir ignored, live graph kept, dead graph removed, recent/stale/vanishing dotfiles.
    (home.graphs / "nested").mkdir()
    live_graph = home.graphs / f"npm-{live_hex}.json"
    live_graph.write_text("{}", encoding="utf-8")
    dead_graph = home.graphs / f"bun-{dead_hex}.lock"
    dead_graph.write_text("{}", encoding="utf-8")
    recent_dot = home.graphs / ".tmp-recent"
    recent_dot.write_text("x", encoding="utf-8")
    stale_dot = home.graphs / ".tmp-stale"
    stale_dot.write_text("stale", encoding="utf-8")
    os.utime(stale_dot, (old_ts, old_ts))
    vanish_dot = home.graphs / ".tmp-vanish"
    vanish_dot.write_text("v", encoding="utf-8")

    orig_lstat = Path.lstat

    def _fail_vanish(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self in (vanish_stage, vanish_dot):
            raise OSError("vanished")
        return orig_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", _fail_vanish)

    dry = home.gc(dry_run=True)
    assert dry.removed_views == 2
    assert stale_stage_dir.exists()
    assert stale_stage_file.exists()
    assert dead_graph.exists()
    assert stale_dot.exists()
    assert dead_rec_path.exists()

    report = home.gc()
    assert report.removed_views == 2
    assert recent_stage.is_dir()
    assert not stale_stage_dir.exists()
    assert not stale_stage_file.exists()
    assert not dead_view.exists()
    assert not dead_rec_path.exists()
    assert kept_rec_path.is_file()
    assert corrupt_rec_path.is_file()
    assert live_graph.is_file()
    assert not dead_graph.exists()
    assert recent_dot.is_file()
    assert not stale_dot.exists()


def test_sweep_home_resolution_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_roots: list[Path] = []
    orig_gc = Home.gc

    def _capture_gc(self: Home, **kwargs: Any) -> GcReport:
        seen_roots.append(self.root)
        return orig_gc(self, **kwargs)

    monkeypatch.setattr(Home, "gc", _capture_gc)

    # 1. TOOLROOM_HOME overrides everything.
    th = tmp_path / "th"
    th_home = Home(th)
    th_home.roots.mkdir(parents=True)
    monkeypatch.setenv("TOOLROOM_HOME", str(th))
    monkeypatch.delenv("FOOTMAN_DATA_DIR", raising=False)
    _sweep.sweep(data_dir=tmp_path / "footman")
    assert seen_roots[-1] == th.resolve()

    # 2. FOOTMAN_DATA_DIR uses Home.under(data_dir.resolve()).
    monkeypatch.delenv("TOOLROOM_HOME", raising=False)
    fm_data = tmp_path / "fm_custom" / "footman"
    Home.under(fm_data).roots.mkdir(parents=True)
    monkeypatch.setenv("FOOTMAN_DATA_DIR", str(fm_data))
    _sweep.sweep(data_dir=fm_data)
    assert seen_roots[-1] == (fm_data.resolve() / "toolroom")

    # 3. Non-"footman" data_dir uses Home.under(data_dir.resolve()).
    monkeypatch.delenv("FOOTMAN_DATA_DIR", raising=False)
    other_data = tmp_path / "custom-data"
    Home.under(other_data).roots.mkdir(parents=True)
    _sweep.sweep(data_dir=other_data)
    assert seen_roots[-1] == (other_data.resolve() / "toolroom")

    # 4. Default "footman" data_dir with no env overrides falls back to default_home().
    xdg = tmp_path / "xdg"
    (xdg / "toolroom" / "roots").mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    monkeypatch.setenv("LOCALAPPDATA", str(xdg))
    _sweep.sweep(data_dir=tmp_path / "footman")
    assert seen_roots[-1] == (xdg / "toolroom").resolve()
