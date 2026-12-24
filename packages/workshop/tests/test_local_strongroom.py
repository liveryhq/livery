"""Tests for local `.workshop/strongroom/` `ProofStore` and `CoverageStore`."""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from livery import git
from livery.workshop import (
    CoverageStore,
    ProofStore,
    _proved,
    resolve_local_strongroom,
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


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "init")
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


def test_readonly_dot_git_warm_seeds_and_writes_proofs_and_coverage(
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
        proofs = ProofStore.for_checkout(repo)
        seeded_proofs = proofs.warm_seed_from_git()
        assert seeded_proofs == 1
        assert any(
            r.unit == "lint.ruff@packages/alpha" for r in proofs.read_unit_rows()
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
        assert proofs.get_read_set(rs_local.fingerprint()) == rs_local.to_dict()

        _primary, branch_rows, reason = _proved.lookup_proved_rows_for_decision(
            repo, run=None, platform=plat
        )
        assert reason == ""
        assert "lint.ruff@packages/alpha" in branch_rows
        assert "test.pytest@packages/alpha/tests/test_a.py" in branch_rows

        hits, why = _proved.affected_recorded_items(repo, ["README.md"], local=True)
        assert why == ""
        assert "packages/alpha/tests/test_a.py" in hits.get("test.pytest", ())

        cov = CoverageStore.for_checkout(repo)
        seeded_cov = cov.warm_seed_from_git()
        assert seeded_cov == 1
        assert cov.get_part("packages/alpha", row_key="closure-1") == {
            "lines": [1, 2, 3]
        }
        assert cov.get_fact("fact1") == json.dumps({"a.py": [1, 2, 3]})

        assert (
            _proved.put_proved_part(
                repo,
                extension="coverage",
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
            extension="coverage",
            base=_proved.MAIN,
            leg="linux",
            unit="packages/beta",
            row_key="closure-2",
            local=True,
        ) == {"lines": [4, 5]}
        assert (
            _proved.read_proved_part(
                repo,
                extension="coverage",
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

    def _write_cov(wt: Path, tag: str, idx: int) -> None:
        CoverageStore.for_checkout(wt).put_part(
            f"packages/{tag}-{idx}",
            f"k-{idx}",
            {"lines": [idx]},
            facts={f"{tag}-f-{idx}": f'{{"l": [{idx}]}}'},
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = []
        for i in range(12):
            futs.append(pool.submit(_write_proof, wt1, i))
            futs.append(pool.submit(_write_proof, wt2, 100 + i))
            futs.append(pool.submit(_write_cov, wt1, "w1", i))
            futs.append(pool.submit(_write_cov, wt2, "w2", i))
        for fut in futs:
            fut.result()

    rows1 = {r.unit for r in ProofStore.for_checkout(wt1).read_unit_rows()}
    rows2 = {r.unit for r in ProofStore.for_checkout(wt2).read_unit_rows()}
    assert rows1 == {f"test.pytest@packages/p{i}/tests/test_x.py" for i in range(12)}
    assert rows2 == {
        f"test.pytest@packages/p{100 + i}/tests/test_x.py" for i in range(12)
    }

    # Sweeping from wt1 must preserve wt2's live proofs and coverage parts.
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
    assert CoverageStore.for_checkout(wt2).get_part("packages/w2-5", row_key="k-5") == {
        "lines": [5]
    }
    assert _object_files(repo / ".git") == before_objs


def test_prune_reclaims_deleted_units_and_orphan_reads_and_facts(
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

    cs = CoverageStore.for_checkout(repo)
    cs.put_part("pkg-a", "k1", {"lines": [1]}, facts={"fa": "1", "fb": "2"})
    cs.put_part("pkg-b", "k2", {"lines": [2]})
    assert cs.prune(valid_units={"pkg-a"}, referenced_facts={"fa"}, dry_run=True) == (
        1,
        1,
    )
    assert cs.prune(valid_units={"pkg-a"}, referenced_facts={"fa"}) == (1, 1)
    assert set(cs.list_parts()) == {"pkg-a"}
    assert cs.get_fact("fa") == "1"
    assert cs.get_fact("fb") is None
