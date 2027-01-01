"""Tests for the local `ProofStore` and `StrongroomProvedBackend`."""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from livery import git
from livery.git.testing import seeded
from livery.workshop import _proved
from livery.workshop._local_strongroom import (
    ProofStore,
    resolve_local_strongroom,
)
from livery.workshop._proved_backend import (
    PartEnvelope,
    StrongroomProvedBackend,
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _build_repo(base: Path) -> None:
    base.mkdir(parents=True, exist_ok=True)
    _git(base, "init", "-q", "-b", "main")
    _git(base, "config", "user.name", "Test User")
    _git(base, "config", "user.email", "test@example.com")
    _git(base, "config", "commit.gpgsign", "false")
    (base / "README.md").write_text("hello\n", encoding="utf-8")
    _git(base, "add", "README.md")
    _git(base, "commit", "-q", "-m", "init")


def _init_repo(path: Path) -> Path:
    seeded(_build_repo, path)
    return path


def _object_files(repo_git_dir: Path) -> set[str]:
    objects = repo_git_dir / "objects"
    if not objects.is_dir():
        return set()
    return {str(p.relative_to(objects)) for p in objects.rglob("*") if p.is_file()}


@contextmanager
def _readonly_dot_git(dot_git: Path) -> Iterator[None]:
    saved: list[tuple[Path, int]] = []
    dirs: list[Path] = []
    files: list[Path] = []
    for root_dir, _dirnames, filenames in os.walk(dot_git):
        root_p = Path(root_dir)
        dirs.append(root_p)
        saved.append((root_p, root_p.stat().st_mode))
        for fname in filenames:
            fp = root_p / fname
            files.append(fp)
            saved.append((fp, fp.stat().st_mode))
    try:
        for fp in files:
            os.chmod(fp, 0o444)
        for dp in reversed(dirs):
            os.chmod(dp, 0o555)
        yield
    finally:
        for dp in dirs:
            os.chmod(dp, 0o755)
        for path, mode in saved:
            os.chmod(path, mode)


def _state_store(root: Path, *, in_ci: bool = False) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=in_ci,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def test_readonly_dot_git_warm_seeds_and_writes_proofs_and_parts(
    tmp_path: Path,
) -> None:
    origin = tmp_path / "origin.git"
    origin.mkdir(parents=True, exist_ok=True)
    _git(origin, "init", "-q", "--bare")
    repo = _init_repo(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", str(origin))
    store = _state_store(repo, in_ci=True)
    plat = _proved.Platform(os="linux", image="ubuntu:24", python="3.14.6")
    rs_main = _proved.ItemReadSet(files={"README.md": "1" * 64})
    main_obs = _proved.Observation(
        step="lint.ruff",
        target="packages/alpha",
        verdict=_proved.GREEN,
        fingerprint=rs_main.fingerprint(),
        platform=plat,
        read_set=rs_main,
    )
    assert (
        _proved.write_observations(
            repo, [main_obs], base=_proved.MAIN, leg="linux", store=store
        )
        == ""
    )

    cov_series = _proved.PROVED_PARTS.at("coverage", _proved.MAIN, "linux")
    assert (
        cov_series.put(
            store,
            {
                "pkg-alpha.json": {
                    "unit": "packages/alpha",
                    "key": "closure-1",
                    "payload": {"lines": [1, 2, 3]},
                }
            },
            blobs={"blobs/facts/fact1.json": json.dumps({"a.py": [1, 2, 3]})},
            message="seed coverage",
        )
        == ""
    )

    before_objs = _object_files(repo / ".git")

    with _readonly_dot_git(repo / ".git"):
        backend = StrongroomProvedBackend.for_checkout(repo)
        seeded = backend.warm_seed_from_git()
        assert seeded == 2
        assert any(
            r.unit == "lint.ruff@packages/alpha"
            for r in backend.proof_store.read_unit_rows()
        )

        # Local write_observations and record_item_observations bypass .git/.
        rs_local = _proved.ItemReadSet(files={"README.md": "2" * 64})
        local_obs = _proved.Observation(
            step="test.pytest",
            target="packages/alpha/tests/test_a.py",
            verdict=_proved.GREEN,
            fingerprint=rs_local.fingerprint(),
            platform=plat,
            read_set=rs_local,
        )
        assert _proved.write_observations(repo, [local_obs], local=True) == ""
        assert (
            _proved.record_item_observations(
                repo,
                "test.pytest",
                [("packages/alpha/tests/test_b.py", _proved.GREEN, rs_local)],
                local=True,
            )
            == ""
        )
        assert (
            backend.proof_store.get_read_set(rs_local.fingerprint())
            == rs_local.to_dict()
        )

        _primary, branch_rows, reason = _proved.lookup_proved_rows_for_decision(
            repo, run=None, platform=plat
        )
        assert reason == ""
        assert "lint.ruff@packages/alpha" in branch_rows
        assert "test.pytest@packages/alpha/tests/test_a.py" in branch_rows

        hits, why = _proved.affected_recorded_items(repo, ["README.md"], local=True)
        assert why == ""
        assert "packages/alpha/tests/test_a.py" in hits.get("test.pytest", ())

        seeded_part = backend.get_part(
            "coverage", "packages/alpha", key="closure-1", bases=("main",), leg="linux"
        )
        assert seeded_part is not None and seeded_part.payload == {"lines": [1, 2, 3]}
        assert backend.get_part_blobs("coverage", ["fact1"]) == {
            "fact1": json.dumps({"a.py": [1, 2, 3]}).encode("utf-8")
        }

        # Generic namespaced part writes work for any namespace, not just coverage.
        assert (
            _proved.put_proved_part(
                repo,
                extension="custom-ext",
                base=_proved.MAIN,
                leg="linux",
                unit="packages/beta",
                row_key="closure-2",
                payload={"lines": [4, 5]},
                local=True,
            )
            == ""
        )
        assert _proved.read_proved_part(
            repo,
            extension="custom-ext",
            base=_proved.MAIN,
            leg="linux",
            unit="packages/beta",
            row_key="closure-2",
            local=True,
        ) == {"lines": [4, 5]}
        assert (
            _proved.read_proved_part(
                repo,
                extension="custom-ext",
                base=_proved.MAIN,
                leg="linux",
                unit="packages/beta",
                row_key="wrong-key",
                local=True,
            )
            is None
        )

    assert _object_files(repo / ".git") == before_objs
    assert (repo / ".workshop" / "strongroom" / "strongroom.cbor").is_file()


def test_linked_worktrees_share_pool_isolate_namespaces_and_preserve_sweep(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "main-repo")
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    _git(repo, "worktree", "add", "-q", str(wt1), "-b", "branch-1")
    _git(repo, "worktree", "add", "-q", str(wt2), "-b", "branch-2")

    pool1, slug1 = resolve_local_strongroom(wt1)
    pool2, slug2 = resolve_local_strongroom(wt2)
    expected_pool = (repo / ".workshop" / "strongroom").resolve()
    assert pool1.resolve() == expected_pool
    assert pool2.resolve() == expected_pool
    assert slug1 != slug2

    before_objs = _object_files(repo / ".git")
    plat = _proved.Platform(os="linux", image="ubuntu:24", python="3.14.6")

    def _write_proof(wt: Path, idx: int) -> None:
        rs = _proved.ItemReadSet(files={"README.md": f"{idx:064x}"})
        obs = _proved.Observation(
            step="test.pytest",
            target=f"packages/p{idx}/tests/test_x.py",
            verdict=_proved.GREEN,
            fingerprint=rs.fingerprint(),
            platform=plat,
            read_set=rs,
        )
        assert _proved.write_observations(wt, [obs], local=True) == ""

    def _write_part(wt: Path, tag: str, idx: int) -> None:
        StrongroomProvedBackend.for_checkout(wt).put_parts(
            "coverage",
            [
                PartEnvelope(
                    namespace="coverage",
                    unit=f"packages/{tag}-{idx}",
                    key=f"k-{idx}",
                    payload={"lines": [idx]},
                    blob_refs=(f"{tag}-f-{idx}",),
                )
            ],
            blobs={f"{tag}-f-{idx}": f'{{"l": [{idx}]}}'.encode()},
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = []
        for i in range(12):
            futs.append(pool.submit(_write_proof, wt1, i))
            futs.append(pool.submit(_write_proof, wt2, 100 + i))
            futs.append(pool.submit(_write_part, wt1, "w1", i))
            futs.append(pool.submit(_write_part, wt2, "w2", i))
        for fut in futs:
            fut.result()

    rows1 = {r.unit for r in ProofStore.for_checkout(wt1).read_unit_rows()}
    rows2 = {r.unit for r in ProofStore.for_checkout(wt2).read_unit_rows()}
    assert rows1 == {f"test.pytest@packages/p{i}/tests/test_x.py" for i in range(12)}
    assert rows2 == {
        f"test.pytest@packages/p{100 + i}/tests/test_x.py" for i in range(12)
    }

    # Sweeping from wt1 must preserve wt2's live proofs and parts.
    ProofStore.for_checkout(wt1).prune(
        drop_units={"test.pytest@packages/p0/tests/test_x.py"}
    )
    rows1_after = {
        r.unit for r in ProofStore.for_checkout(wt1).read_unit_rows(warm_seed=False)
    }
    rows2_after = {
        r.unit for r in ProofStore.for_checkout(wt2).read_unit_rows(warm_seed=False)
    }
    assert "test.pytest@packages/p0/tests/test_x.py" not in rows1_after
    assert len(rows1_after) == 11
    assert rows2_after == rows2
    got_wt2 = StrongroomProvedBackend.for_checkout(wt2).get_part(
        "coverage", "packages/w2-5", key="k-5"
    )
    assert got_wt2 is not None and got_wt2.payload == {"lines": [5]}
    assert _object_files(repo / ".git") == before_objs


def test_prune_reclaims_deleted_units_and_orphan_reads_and_part_blobs(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "prune-repo")
    plat = _proved.Platform(os="linux", image="ubuntu:24", python="3.14.6")
    ps = ProofStore.for_checkout(repo)

    live_rs = _proved.ItemReadSet(files={"a.py": "a" * 64})
    dead_rs = _proved.ItemReadSet(files={"b.py": "b" * 64})
    ps.write_observations(
        [
            _proved.Observation(
                step="test.pytest",
                target="packages/live/tests/test_live.py",
                verdict=_proved.GREEN,
                fingerprint=live_rs.fingerprint(),
                platform=plat,
                read_set=live_rs,
            ),
            _proved.Observation(
                step="test.pytest",
                target="packages/dead/tests/test_dead.py",
                verdict=_proved.GREEN,
                fingerprint=dead_rs.fingerprint(),
                platform=plat,
                read_set=dead_rs,
            ),
        ]
    )
    assert ps.prune(
        drop_units={"test.pytest@packages/dead/tests/test_dead.py"}, dry_run=True
    ) == (1, 1)
    assert ps.prune(drop_units={"test.pytest@packages/dead/tests/test_dead.py"}) == (
        1,
        1,
    )
    assert ps.get_read_set(live_rs.fingerprint()) is not None
    assert ps.get_read_set(dead_rs.fingerprint()) is None

    backend = StrongroomProvedBackend(ps)
    backend.put_parts(
        "coverage",
        [
            PartEnvelope("coverage", "pkg-a", "k1", {"lines": [1]}, blob_refs=("fa",)),
            PartEnvelope("coverage", "pkg-b", "k2", {"lines": [2]}, blob_refs=("fb",)),
        ],
        blobs={"fa": b"1", "fb": b"2"},
    )
    dry_res = backend.prune(
        valid_part_units={("coverage", "local"): ("pkg-a",)}, dry_run=True
    )
    assert dry_res["parts"] == 1 and dry_res["part_blobs"] == 1
    real_res = backend.prune(valid_part_units={("coverage", "local"): ("pkg-a",)})
    assert real_res["parts"] == 1 and real_res["part_blobs"] == 1
    assert set(backend.list_parts("coverage")) == {"pkg-a"}
    assert backend.get_part_blobs("coverage", ["fa", "fb"]) == {"fa": b"1"}


def test_local_strongroom_edge_cases_and_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.strongroom import ManifestError, RefConflict, Store
    from livery.workshop import _local_strongroom as ls

    class _Custom:
        def __str__(self) -> str:
            return "custom-val"

    assert ls.to_cbor_value({"a": (1, _Custom())}) == {"a": [1, "custom-val"]}

    fake_root = tmp_path / "fake"
    fake_root.mkdir()
    (fake_root / ".git").write_text("gitdir: .relgit\n", encoding="utf-8")
    relgit = fake_root / ".relgit"
    relgit.mkdir()
    common_git = tmp_path / "common" / ".git"
    common_git.mkdir(parents=True)
    rel_common = os.path.relpath(common_git, relgit)
    (relgit / "commondir").write_text(f"{rel_common}\n", encoding="utf-8")
    pool_dir, _slug = resolve_local_strongroom(fake_root)
    assert pool_dir == (common_git.parent / ls.POOL_SUBPATH).resolve()

    real_read_text = Path.read_text

    def _fail_dot_git_read(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == ".git":
            raise OSError("unreadable")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _fail_dot_git_read)
    p_local, _ = resolve_local_strongroom(fake_root)
    assert p_local == fake_root.resolve() / ls.POOL_SUBPATH

    def _fail_commondir_read(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == "commondir":
            raise OSError("unreadable")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _fail_commondir_read)
    p_cd, _ = resolve_local_strongroom(fake_root)
    assert p_cd == fake_root.resolve() / ls.POOL_SUBPATH
    monkeypatch.setattr(Path, "read_text", real_read_text)

    real_mkdir = Path.mkdir

    def _fail_pool_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        if self == common_git.parent / ls.POOL_SUBPATH:
            raise OSError("readonly")
        real_mkdir(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "mkdir", _fail_pool_mkdir)
    p_ro, _ = resolve_local_strongroom(fake_root)
    assert p_ro == fake_root.resolve() / ls.POOL_SUBPATH
    monkeypatch.setattr(Path, "mkdir", real_mkdir)

    repo = _init_repo(tmp_path / "edge-repo")
    ps = ProofStore.for_checkout(repo)
    orig_create = Store.create

    def _race_create(*args: object, **kwargs: object) -> Store:
        raise ManifestError("already exists")

    monkeypatch.setattr(Store, "create", _race_create)
    (ps.pool_dir / "strongroom.cbor").unlink()
    Store.create = orig_create  # type: ignore[method-assign]
    reopened = ls._open_pool(ps.pool_dir, [ls._ns_config(ps.namespace)])
    reopened.close()

    assert ps.write_observations([]) == ""
    assert ps.read_unit_rows(warm_seed=False) == ()
    assert ps.get_read_set("missing") is None
    assert ps.read_rows_with_blobs(warm_seed=False) == ((), {})
    ps._update_maps()
    assert ps.warm_seed_from_git(_state_store(repo)) == 0
    assert ps.warm_seed_from_git(_state_store(repo)) == 0

    plat = _proved.Platform(os="linux", image="ubuntu:24", python="3.14.6")
    rs1 = _proved.ItemReadSet(files={"a.py": "1" * 64})
    rs2 = _proved.ItemReadSet(files={"a.py": "2" * 64})
    obs1 = _proved.Observation(
        step="test.pytest",
        target="packages/x/tests/test_x.py",
        verdict=_proved.GREEN,
        fingerprint=rs1.fingerprint(),
        platform=plat,
        read_set=rs1,
    )
    obs2 = _proved.Observation(
        step="test.pytest",
        target="packages/x/tests/test_x.py",
        verdict=_proved.GREEN,
        fingerprint=rs2.fingerprint(),
        platform=plat,
        read_set=rs2,
    )
    ps.write_observations([obs1])
    ps.write_observations([obs2])
    rows, blobs = ps.read_rows_with_blobs(warm_seed=False)
    assert len(rows) == 1
    assert len(blobs) == 2

    real_set_refs = ps._store.ref_engine.set_refs
    attempts = 0

    def _flaky_set_refs(*args: object, **kwargs: object) -> bytes:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RefConflict("race")
        return real_set_refs(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ps._store.ref_engine, "set_refs", _flaky_set_refs)
    ps._update_maps(unit_updates={"k": {"unit": "k"}}, mark_seeded=True)
    assert attempts == 2
    attempts = 0
    ps.write_observations([obs1])
    assert attempts == 2
    attempts = 0
    ps.put_part_blobs("coverage", {"f1": b"{}"})
    assert attempts == 2
    monkeypatch.setattr(ps._store.ref_engine, "set_refs", real_set_refs)

    backend = StrongroomProvedBackend(ps)
    assert backend.get_part("coverage", "missing") is None
    assert backend.list_parts("coverage") == {}
    assert backend.get_part_blobs("coverage", ["missing"]) == {}
    assert backend.put_part_blobs("coverage", {}) == ""
    assert backend.get_part_blobs("coverage", ["f1"]) == {"f1": b"{}"}

    def _boom(*args: object, **kwargs: object) -> object:
        raise git.GitError("boom")

    ps2 = ProofStore(repo, tmp_path / "p2", "wt-p2")
    monkeypatch.setattr(git, "fetched_snapshot", _boom)
    assert ps2.warm_seed_from_git(_state_store(repo)) == 0

    with pytest.raises(ManifestError):
        Store.open(tmp_path / "no-such-store")


def test_proved_local_delegation_and_sweep_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.strongroom import RefConflict

    repo = _init_repo(tmp_path / "proved-int")
    (repo / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\ndescription = "d"\nnamespace = "demo"\n'
        'authors = [{ name = "A", email = "a@b.c" }]\ncopyright-year = "2026"\n'
        '\n[tests]\nselection = "off"\n',
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_live.py").write_text(
        "def test_ok(): pass\n", encoding="utf-8"
    )

    assert (
        _proved.put_proved_part(
            repo,
            extension="coverage",
            base="main",
            leg="linux",
            unit="",
            row_key="k",
            payload={},
            local=True,
        )
        != ""
    )
    assert (
        _proved.read_proved_part(
            repo,
            extension="coverage",
            base="main",
            leg="linux",
            unit="",
            row_key="k",
            local=True,
        )
        is None
    )

    plat = _proved.Platform(os="linux", image="ubuntu:24", python="3.14.6")
    rs_live = _proved.ItemReadSet(files={"README.md": "1" * 64})
    rs_missing = _proved.ItemReadSet(files={"README.md": "2" * 64})
    obs_live = _proved.Observation(
        step="test.pytest",
        target="tests/test_live.py",
        verdict=_proved.GREEN,
        fingerprint=rs_live.fingerprint(),
        platform=plat,
        read_set=rs_live,
    )
    obs_missing = _proved.Observation(
        step="test.pytest",
        target="packages/gone/tests/test_gone.py",
        verdict=_proved.GREEN,
        fingerprint=rs_missing.fingerprint(),
        platform=plat,
        read_set=rs_missing,
    )
    assert _proved.write_observations(repo, [obs_live, obs_missing], local=True) == ""

    local_rows, why = _proved.read_unit_rows(repo, local=True)
    assert why == ""
    assert len(local_rows) == 2

    monkeypatch.setattr(type(_proved.FAMILY), "listed", lambda _self, _s: [])
    details, d_why = _proved.item_read_details(repo, "tests/test_live.py")
    assert d_why == ""
    assert len(details) == 1
    assert details[0][4] is not None

    dry_lines = _proved.sweep_proved_store(repo, remote=False, dry_run=True)
    assert any("would drop" in ln for ln in dry_lines)
    real_lines = _proved.sweep_proved_store(repo, remote=False, dry_run=False)
    assert any("dropped" in ln for ln in real_lines)
    after_rows, _ = _proved.read_unit_rows(repo, local=True)
    assert after_rows == ()

    def _always_conflict(*_args: object, **_kwargs: object) -> bytes:
        raise RefConflict("always")

    ps = ProofStore.for_checkout(repo)
    monkeypatch.setattr(ps._store.ref_engine, "set_refs", _always_conflict)
    with pytest.raises(RefConflict):
        ps._update_maps(unit_updates={"u": {"unit": "u"}})
    with pytest.raises(RefConflict):
        ps.write_observations([obs_live])
    with pytest.raises(RefConflict):
        ps.put_part_blobs("coverage", {"b": b"x"})


def test_large_parts_pack_with_zstd_delta_and_legacy_generic_migrates(
    tmp_path: Path,
) -> None:
    from livery.strongroom import (
        SCHEMA_BLOB_MAP,
        SCHEMA_GENERIC,
        decode_prolly_node,
        prolly_build_from_sorted,
    )

    repo = _init_repo(tmp_path / "pack-repo")
    ps = ProofStore.for_checkout(repo)
    backend = StrongroomProvedBackend(ps)
    base_lines = list(range(20_000))
    for i in range(4):
        payload = {"lines": [*base_lines[:-1], 20_000 + i], "unit": f"pkg-{i}"}
        backend.put_parts(
            "coverage",
            [PartEnvelope("coverage", f"pkg-{i}", f"k-{i}", payload)],
        )

    plat = _proved.Platform(os="linux", image="ubuntu:24", python="3.14.6")
    big_files = {f"src/mod_{i:04d}.py": f"{i:064x}" for i in range(1800)}
    big_rs = _proved.ItemReadSet(files=big_files)
    ps.write_observations(
        [
            _proved.Observation(
                step="test.pytest",
                target="packages/big/tests/test_big.py",
                verdict=_proved.GREEN,
                fingerprint=big_rs.fingerprint(),
                platform=plat,
                read_set=big_rs,
            )
        ]
    )

    loose_dir = ps.pool_dir / "objects" / "sha256"
    loose_files = list(loose_dir.rglob("*")) if loose_dir.is_dir() else []
    assert [p for p in loose_files if p.is_file()] == []

    parts_root = ps._store.ref_engine.get_ref(ps.namespace, "parts")
    assert parts_root is not None
    parts_node = decode_prolly_node(ps._blocks.get_node(parts_root))
    assert parts_node.schema_id == SCHEMA_BLOB_MAP
    assert len(ps._blocks.get_node(parts_root)) < 8192

    pack_dir = ps.pool_dir / "objects" / "pack"
    before_bytes = sum(p.stat().st_size for p in pack_dir.glob("*.pack"))
    assert before_bytes > 0

    old_ts = time.time() - 3600
    for p in pack_dir.glob("*"):
        os.utime(p, (old_ts, old_ts))
    summary = backend.prune(
        valid_part_units={("coverage", "local"): ("pkg-0", "pkg-1", "pkg-2")}
    )
    assert summary["parts"] == 1
    after_bytes = sum(p.stat().st_size for p in pack_dir.glob("*.pack"))
    assert after_bytes < before_bytes
    for i in range(3):
        got = backend.get_part("coverage", f"pkg-{i}", key=f"k-{i}")
        assert got is not None
        assert got.payload == {
            "lines": [*base_lines[:-1], 20_000 + i],
            "unit": f"pkg-{i}",
        }
    assert backend.get_part("coverage", "pkg-3") is None
    assert ps.get_read_set(big_rs.fingerprint()) == big_rs.to_dict()

    legacy_repo = _init_repo(tmp_path / "legacy-repo")
    lps = ProofStore.for_checkout(legacy_repo)
    lbackend = StrongroomProvedBackend(lps)
    legacy_root = prolly_build_from_sorted(
        lps._blocks,
        [
            (
                b"coverage\x00main\x00local\x00old",
                {
                    "namespace": "coverage",
                    "unit": "old",
                    "key": "ok",
                    "payload": {"lines": [1, 2]},
                },
            )
        ],
        schema_id=SCHEMA_GENERIC,
    )
    lps._store.ref_engine.set_refs(lps.namespace, {"parts": legacy_root})
    old_hit = lbackend.get_part("coverage", "old", key="ok")
    assert old_hit is not None and old_hit.payload == {"lines": [1, 2]}
    assert lbackend.list_parts("coverage")["old"].key == "ok"
    lbackend.put_parts(
        "coverage", [PartEnvelope("coverage", "new", "nk", {"lines": [3]})]
    )
    migrated_root = lps._store.ref_engine.get_ref(lps.namespace, "parts")
    assert migrated_root is not None
    assert decode_prolly_node(lps._blocks.get_node(migrated_root)).schema_id == (
        SCHEMA_BLOB_MAP
    )
    assert lbackend.get_part("coverage", "old", key="ok") is not None
    assert lbackend.get_part("coverage", "new", key="nk") is not None


def test_open_pool_resets_legacy_hex_refs(tmp_path: Path) -> None:
    from livery.strongroom import Namespace
    from livery.workshop._local_strongroom import _has_legacy_hex_refs, _open_pool

    pool = tmp_path / "legacy-pool"
    ns = [
        Namespace("proved-wt", mutation="volatile", merge="map-union", history="none")
    ]
    st = _open_pool(pool, ns)
    st.close()
    assert _has_legacy_hex_refs(pool) is False

    refs_dir = pool / "refs"
    refs_dir.mkdir(parents=True, exist_ok=True)
    (refs_dir / ".hidden").write_bytes(b"ignore")
    (refs_dir / "proved-wt.lock").write_bytes(b"ignore")
    (refs_dir / "proved-wt").write_bytes(b"0" * 64 + b"\n")
    assert _has_legacy_hex_refs(pool) is True

    reopened = _open_pool(pool, ns)
    assert reopened.ref_engine.head_version_digest("proved-wt") is None
    reopened.close()
    assert _has_legacy_hex_refs(pool) is False
