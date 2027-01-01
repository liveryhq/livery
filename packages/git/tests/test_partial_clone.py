"""Partial-clone (`--filter=blob:none` / `--filter=tree:0`) promisor support."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from dulwich.objects import ObjectID

from livery import git
from livery.git import _objects
from livery.git.testing import counting_spawns, seeded


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _build_origin_with_history(base: Path) -> None:
    origin = base / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "--initial-branch=main")
    _git(origin, "config", "user.name", "tester")
    _git(origin, "config", "user.email", "tester@example.invalid")
    _git(origin, "config", "commit.gpgsign", "false")
    _git(origin, "config", "uploadpack.allowFilter", "true")

    (origin / "workshop.toml").write_text('[workspace]\nname = "v1"\n', "utf-8")
    for idx in range(12):
        pkg_dir = origin / "packages" / f"p{idx:02d}"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "workshop.toml").write_text(f'name = "p{idx:02d}-v1"\n', "utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "chore: initial")

    (origin / "workshop.toml").write_text('[workspace]\nname = "v2"\n', "utf-8")
    for idx in range(12):
        (origin / "packages" / f"p{idx:02d}" / "workshop.toml").write_text(
            f'name = "p{idx:02d}-v2"\n', "utf-8"
        )
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "feat: second")


def _init_origin_with_history(tmp_path: Path) -> tuple[Path, str, str, str]:
    """Create a filter-enabled origin with two commits and a historical blob."""
    origin = seeded(_build_origin_with_history, tmp_path) / "origin"
    named = ("HEAD~1", "HEAD", "HEAD~1:workshop.toml")
    c1, c2, old_blob = _git(origin, "rev-parse", *named).split()
    return origin, c1, c2, old_blob


def test_partial_clone_faults_in_historical_blobs_and_trees(tmp_path: Path) -> None:
    """In-process readers fault missing objects from a partial clone's promisor."""
    origin, c1, _c2, old_blob = _init_origin_with_history(tmp_path)

    blobless = tmp_path / "blobless"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(blobless),
    )
    with _objects.opened(blobless) as repo:
        assert _objects.is_partial_clone(repo) is True
        assert not _objects.holds(repo, old_blob.encode())
        # Calling fault_in on an already-local commit SHA spawns nothing.
        with counting_spawns() as local_spawns:
            _objects.fault_in(repo, (c1.encode(),))
        assert local_spawns["git"] == 0
        # `fault_in` feeds raw LF-terminated bytes (never text-mode str, which
        # Windows translates to CRLF and `git fetch --stdin` rejects as `<oid>\r`).
        from livery.tools.testing import answers

        with answers() as recorded_calls:
            _objects.fault_in(repo, (old_blob.encode(),))
        assert isinstance(recorded_calls[0].opts["input"], bytes)
        assert recorded_calls[0].opts["input"] == old_blob.encode() + b"\n"
        assert (
            _objects._get_raw(repo, ObjectID(old_blob.encode()))
            == b'[workspace]\nname = "v1"\n'
        )

    # Fresh blobless clone so `tree_files` exercises batch promisor fault-in.
    blobless_tree = tmp_path / "blobless-tree"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(blobless_tree),
    )
    with _objects.opened(blobless_tree) as tree_repo:
        tree_blobs, tree_paths = _objects.tree_files(
            tree_repo, c1.encode(), wanted=lambda p: p == "workshop.toml"
        )
    assert tree_blobs == {"workshop.toml": b'[workspace]\nname = "v1"\n'}
    assert len(tree_paths) == 13

    # Fresh blobless clone so `file_at` exercises `_get_object` promisor fault-in.
    blobless_file = tmp_path / "blobless-file"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(blobless_file),
    )
    assert (
        git.file_at(blobless_file, c1, "workshop.toml") == '[workspace]\nname = "v1"\n'
    )

    # Fresh blobless clone for `blob_at`, `tracks`, `object_id`, and `tree_glob_blobs`.
    blobless2 = tmp_path / "blobless2"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(blobless2),
    )
    bogus = "a" * 40
    assert git.blob_at(blobless2, bogus) == ""
    assert git.tracks(blobless2, bogus) is False
    assert git.tracks(blobless2, old_blob) is True
    assert git.object_id(blobless2, old_blob) == old_blob
    assert git.blob_at(blobless2, old_blob) == '[workspace]\nname = "v1"\n'

    blobless3 = tmp_path / "blobless3"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(blobless3),
    )
    _git(blobless3, "config", "remote.backup.promisor", "false")
    pack_dir = blobless3 / ".git" / "objects" / "pack"
    packs_before = len(list(pack_dir.glob("*.pack")))
    with counting_spawns() as batch_spawns:
        blobs = git.tree_glob_blobs(blobless3, c1, filenames=("workshop.toml",))
    packs_after = len(list(pack_dir.glob("*.pack")))
    assert len(blobs) == 13
    assert blobs["workshop.toml"] == b'[workspace]\nname = "v1"\n'
    assert blobs["packages/p00/workshop.toml"] == b'name = "p00-v1"\n'
    # Batch promisor fetch runs a single `git fetch --stdin`, never 1 pack per blob.
    assert batch_spawns["git"] == 1
    assert packs_after <= packs_before + 1

    # Fresh blobless clone for `blobs_at` batch fetch and mixed-bogus fallback.
    p00_blob = _git(origin, "rev-parse", f"{c1}:packages/p00/workshop.toml").strip()
    blobless4 = tmp_path / "blobless4"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(blobless4),
    )
    pack_dir4 = blobless4 / ".git" / "objects" / "pack"
    packs4_before = len(list(pack_dir4.glob("*.pack")))
    with counting_spawns() as blobs_spawns:
        got = git.blobs_at(blobless4, (old_blob, p00_blob))
    packs4_after = len(list(pack_dir4.glob("*.pack")))
    assert got == {
        old_blob: '[workspace]\nname = "v1"\n',
        p00_blob: 'name = "p00-v1"\n',
    }
    assert blobs_spawns["git"] == 1
    assert packs4_after <= packs4_before + 1

    blobless5 = tmp_path / "blobless5"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(blobless5),
    )
    got_mixed = git.blobs_at(blobless5, (bogus, old_blob, p00_blob))
    assert got_mixed == {
        bogus: "",
        old_blob: '[workspace]\nname = "v1"\n',
        p00_blob: 'name = "p00-v1"\n',
    }

    # Treeless partial clone (`--filter=tree:0 --no-checkout`) faults missing trees.
    treeless = tmp_path / "treeless"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=tree:0",
        "--no-checkout",
        origin.as_uri(),
        str(treeless),
    )
    treeless_blobs = git.tree_glob_blobs(treeless, c1, filenames=("workshop.toml",))
    assert len(treeless_blobs) == 13
    assert treeless_blobs["packages/p11/workshop.toml"] == b'name = "p11-v1"\n'
    with _objects.opened(origin) as origin_repo:
        assert _objects.is_partial_clone(origin_repo) is False


def test_partial_clone_state_store_reads_merges_and_mirrors_offline(
    tmp_path: Path,
) -> None:
    """StateStore faults selected rows and mirrors store blobs in partial clones."""
    origin, _c1, _c2, old_blob = _init_origin_with_history(tmp_path)
    with _objects.opened(origin) as repo:
        commit_sha = _objects.root_commit(
            repo,
            {
                f"row-{idx}.json": (
                    f'{{"schema":1,"idx":{idx},"when":"2026-12-15T00:00:0{idx}Z"}}\n'
                ).encode()
                for idx in range(4)
            },
            "seed rows",
            identity=("tester", "tester@example.invalid"),
            when=datetime.now(UTC),
        )
        _objects.point(repo, b"refs/workshop/metrics", commit_sha)

    clone = tmp_path / "clone"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(clone),
    )
    store = git.StateStore(
        root=clone,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="TEST_SNAPSHOT",
    )
    series = git.Series("metrics")

    # Direct read and `remote_snapshot` fetch state-store blobs with `--no-filter`
    # up front so reading rows inside a snapshot spawns 0 promisor fetches.
    found = series.rows(store, only=lambda name: name in {"row-0.json", "row-3.json"})
    assert not found.failed
    assert [row.name for row in found.rows] == ["row-3.json", "row-0.json"]
    assert set(found.unread) == {"row-1.json", "row-2.json"}

    snap_clone = tmp_path / "snap-clone"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(snap_clone),
    )
    snap_store = git.StateStore(
        root=snap_clone,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="TEST_SNAPSHOT",
    )
    with (
        git.remote_snapshot(snap_store, fetch=("metrics",)),
        counting_spawns() as snap_read_spawns,
    ):
        snap_rows = series.rows(snap_store)
    assert not snap_rows.failed
    assert len(snap_rows.rows) == 4
    assert snap_read_spawns["git"] == 0

    not_repo_root = tmp_path / "not-a-repo"
    not_repo_root.mkdir()
    not_repo_store = git.StateStore(
        root=not_repo_root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="TEST_SNAPSHOT",
    )
    assert git.read(not_repo_store, "refs/workshop/metrics").failed

    # `merge_refs` callback `read_text` faults unmaterialized row blobs on demand.
    seen_texts: list[str] = []

    def _merge(
        dst_entries: dict[str, bytes],
        _src_entries: dict[str, bytes],
        read_text: object,
    ) -> tuple[dict[str, bytes], dict[str, str]]:
        assert callable(read_text)
        seen_texts.append(str(read_text(dst_entries["row-1.json"])))
        return dst_entries, {"row-4.json": '{"schema":1,"idx":4}\n'}

    assert (
        git.merge_refs(
            store,
            [
                git.RefMerge(
                    source="",
                    target="refs/workshop/metrics",
                    message="append row-4",
                    merge=_merge,
                )
            ],
        )
        == ""
    )
    assert '"idx":1' in seen_texts[0]

    # `fetch_store` mirrors state-store blobs with `--no-filter` while leaving
    # historical code blobs unfetched, so `fetched_snapshot` reads with 0 spawns.
    clone_mirror = tmp_path / "clone-mirror"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(clone_mirror),
    )
    mirror_store = git.StateStore(
        root=clone_mirror,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="TEST_SNAPSHOT",
    )
    fetched = git.fetch_store(mirror_store, series=("metrics",), branches=False)
    assert fetched.why == ""
    fetched_with_branches = git.fetch_store(
        mirror_store, series=("metrics",), branches=True
    )
    assert fetched_with_branches.why == ""
    with _objects.opened(clone_mirror) as repo:
        assert not _objects.holds(repo, old_blob.encode())

    with counting_spawns() as offline_spawns, git.fetched_snapshot(mirror_store):
        mirrored_rows = series.rows(mirror_store)
    assert not mirrored_rows.failed
    assert len(mirrored_rows.rows) == 5
    assert offline_spawns["git"] == 0


def test_partial_clone_promisor_fetch_failure_carries_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed promisor fetches attach exit code and stderr to missing-object errors."""
    from livery.tools import Result
    from livery.tools.testing import answers

    origin, c1, _c2, old_blob = _init_origin_with_history(tmp_path)
    missing_origin = tmp_path / "missing-origin"

    broken = tmp_path / "broken"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--filter=blob:none",
        origin.as_uri(),
        str(broken),
    )
    _git(broken, "remote", "set-url", "origin", missing_origin.as_uri())

    with pytest.raises(git.GitError) as file_err:
        git.file_at(broken, c1, "workshop.toml")
    file_msg = str(file_err.value)
    assert "promisor fetch exited" in file_msg
    assert "missing-origin" in file_msg

    with _objects.opened(broken) as repo:
        with pytest.raises(KeyError) as obj_err:
            _objects._get_object(repo, old_blob.encode())
        assert old_blob in str(obj_err.value)
        assert "promisor fetch exited" in str(obj_err.value)
        assert "missing-origin" in str(obj_err.value)

        with pytest.raises(KeyError) as raw_err:
            _objects._get_raw(repo, ObjectID(old_blob.encode()))
        assert old_blob in str(raw_err.value)
        assert "promisor fetch exited" in str(raw_err.value)
        assert "missing-origin" in str(raw_err.value)

        with pytest.raises(KeyError) as tree_err:
            _objects.tree_files(
                repo, c1.encode(), wanted=lambda p: p == "workshop.toml"
            )
        assert "promisor fetch exited" in str(tree_err.value)
        assert "missing-origin" in str(tree_err.value)

        with pytest.raises(KeyError) as glob_err:
            _objects.tree_glob_blobs(repo, c1.encode(), filenames=("workshop.toml",))
        assert "promisor fetch exited" in str(glob_err.value)
        assert "missing-origin" in str(glob_err.value)

        # Empty stderr/stdout on non-zero exit still reports the exit code cleanly.
        with answers({"git": Result(128)}):
            assert _objects.fault_in(repo, (old_blob.encode(),)) == (
                "promisor fetch exited 128"
            )

        # Stdout-only failure output is surfaced when stderr is empty.
        with answers({"git": Result(128, stdout="remote unavailable\n")}):
            assert _objects.fault_in(repo, (old_blob.encode(),)) == (
                "promisor fetch exited 128: remote unavailable"
            )

        # Non-zero exit when all requested objects end up materialized returns "".
        seen_holds = 0
        real_holds = _objects.holds

        def _materialized_after_fetch(r: object, sha: bytes) -> bool:
            nonlocal seen_holds
            seen_holds += 1
            if seen_holds == 1:
                return real_holds(repo, sha)
            return True

        monkeypatch.setattr(_objects, "holds", _materialized_after_fetch)
        with answers({"git": Result(1, stderr="warning only\n")}):
            assert _objects.fault_in(repo, (old_blob.encode(),)) == ""
        monkeypatch.undo()

    # Absence-tolerant callers still return empty/False on nonexistent OIDs.
    bogus = "a" * 40
    assert git.blob_at(broken, bogus) == ""
    assert git.tracks(broken, bogus) is False

    # Non-partial repositories raise plain KeyError without promisor diagnostics.
    with _objects.opened(origin) as origin_repo:
        with pytest.raises(KeyError) as plain_obj_err:
            _objects._get_object(origin_repo, bogus.encode())
        assert "promisor fetch exited" not in str(plain_obj_err.value)

        with pytest.raises(KeyError) as plain_raw_err:
            _objects._get_raw(origin_repo, ObjectID(bogus.encode()))
        assert "promisor fetch exited" not in str(plain_raw_err.value)
