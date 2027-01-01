"""Conformance tests `GitProvedBackend` and `StrongroomProvedBackend` both pass."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from livery import git
from livery.git.testing import seeded
from livery.workshop import _local_strongroom, _proved
from livery.workshop._footprint import Footprint
from livery.workshop._proved_backend import (
    GitProvedBackend,
    PartEnvelope,
    ProvedBackend,
    StrongroomProvedBackend,
    decode_part_cbor,
    encode_part_cbor,
    select_proved_backend,
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _build_repo_with_origin(base: Path) -> None:
    origin = base / "origin.git"
    origin.mkdir(parents=True, exist_ok=True)
    _git(origin, "init", "-q", "--bare", "--initial-branch=main")
    repo = base / "repo"
    _git(base, "clone", "-q", str(origin), str(repo))
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.invalid")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "push", "-q", "-u", "origin", "main")


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, git.StateStore]:
    seeded(_build_repo_with_origin, tmp_path)
    repo = tmp_path / "repo"
    store = git.StateStore(
        repo,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )
    return repo, store


@pytest.fixture(params=["git", "strongroom"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> ProvedBackend:
    repo, store = _init_repo_with_origin(tmp_path / str(request.param))
    if request.param == "git":
        return GitProvedBackend(repo, store=store)
    return StrongroomProvedBackend.for_checkout(repo)


def test_coverage_store_special_casing_is_retired() -> None:
    assert not hasattr(_local_strongroom, "CoverageStore")


def test_backend_conforms_to_protocol_and_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, store = _init_repo_with_origin(tmp_path)
    git_b = GitProvedBackend(repo, store=store)
    sr_b = StrongroomProvedBackend.for_checkout(repo)
    assert isinstance(git_b, ProvedBackend)
    assert isinstance(sr_b, ProvedBackend)

    assert isinstance(select_proved_backend(repo, store=store), GitProvedBackend)
    assert isinstance(select_proved_backend(repo, local=False), GitProvedBackend)
    assert isinstance(select_proved_backend(repo, local=True), StrongroomProvedBackend)

    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: None)
    assert isinstance(select_proved_backend(repo), StrongroomProvedBackend)

    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: object())
    assert isinstance(select_proved_backend(repo), GitProvedBackend)


def test_cbor_part_codec_roundtrip() -> None:
    payload = {"lines": [1, 2, 4, 8], "measurer": "coverage.py", "branches": [[2, 4]]}
    raw = encode_part_cbor(payload)
    assert isinstance(raw, bytes)
    assert encode_part_cbor(raw) == raw
    assert decode_part_cbor(raw) == payload
    assert decode_part_cbor(payload) == payload
    assert decode_part_cbor(b'{"json_fallback": [1, 2]}') == {"json_fallback": [1, 2]}


def test_conformance_observations_footprints_and_hermetic_ring(
    backend: ProvedBackend,
) -> None:
    plat = _proved.Platform(os="linux", image="ubuntu:24", python="3.14.6")
    fp1 = Footprint(files={"src/a.py": "11" * 32}, absent=("src/opt.py",))
    fp2 = Footprint(files={"src/a.py": "22" * 32}, dirs={"tests": "33" * 32})
    desc1 = _proved.HermeticDescriptor(platform=plat, dists={"httpx": "0.27.0"})
    desc2 = _proved.HermeticDescriptor(platform=plat, dists={"httpx": "0.28.1"})

    t1 = "2026-12-30T10:00:00Z"
    t2 = "2026-12-30T11:00:00Z"
    obs1 = _proved.Observation(
        step="test.suite",
        target="packages/alpha/tests/test_a.py",
        verdict=_proved.GREEN,
        fingerprint=fp1.fingerprint(),
        platform=plat,
        run="101",
        sha="aa" * 20,
        branch="main",
        when=t1,
        read_set=fp1,
        hermetic_descriptor=desc1,
    )
    obs2 = _proved.Observation(
        step="test.suite",
        target="packages/alpha/tests/test_a.py",
        verdict=_proved.GREEN,
        fingerprint=fp2.fingerprint(),
        platform=plat,
        run="102",
        sha="bb" * 20,
        branch="main",
        when=t2,
        read_set=fp2,
        hermetic_descriptor=desc2,
    )

    assert backend.write_observations([obs1], base="main", leg="linux-3.14") == ""
    assert backend.write_observations([obs2], base="main", leg="linux-3.14") == ""

    rows = backend.read_unit_rows(base="main", leg="linux-3.14")
    assert len(rows) == 1
    row = rows[0]
    assert row.unit == "test.suite@packages/alpha/tests/test_a.py"
    assert [e.fingerprint for e in row.entries] == [
        fp2.fingerprint(),
        fp1.fingerprint(),
    ]

    assert (
        backend.get_footprint(fp1.fingerprint(), base="main", leg="linux-3.14") == fp1
    )
    assert (
        backend.get_footprint(fp2.fingerprint(), base="main", leg="linux-3.14") == fp2
    )
    assert (
        backend.get_hermetic_descriptor(
            desc1.hermetic_fp, base="main", leg="linux-3.14"
        )
        == desc1
    )
    assert (
        backend.get_hermetic_descriptor(
            desc2.hermetic_fp, base="main", leg="linux-3.14"
        )
        == desc2
    )

    # Standalone put_footprints round-trip
    fp_extra = Footprint(files={"src/extra.py": "44" * 32})
    assert (
        backend.put_footprints(
            {fp_extra.fingerprint(): fp_extra}, base="main", leg="linux-3.14"
        )
        == ""
    )
    assert (
        backend.get_footprint(fp_extra.fingerprint(), base="main", leg="linux-3.14")
        == fp_extra
    )

    # Checkout-time `before` bound filters out newer entries
    uid = "test.suite@packages/alpha/tests/test_a.py"
    bounded = backend.lookup_unit_rows(
        {uid},
        bases=("main",),
        leg="linux-3.14",
        before=datetime(2026, 12, 30, 10, 30, 0, tzinfo=UTC),
    )
    assert len(bounded[uid]) == 1
    b_row, b_fps = bounded[uid][0]
    assert [e.fingerprint for e in b_row.entries] == [fp1.fingerprint()]
    assert b_fps[fp1.fingerprint()] == fp1

    # 100-entry HermeticDescriptor ring bounds descriptor retention identically
    many_descs = [
        _proved.HermeticDescriptor(platform=plat, dists={"httpx": f"1.0.{i}"})
        for i in range(_proved.HERMETIC_RING_LIMIT + 4)
    ]
    churn = [
        _proved.Observation(
            step="test.suite",
            target=f"packages/alpha/tests/test_ring_{i}.py",
            verdict=_proved.GREEN,
            fingerprint=fp1.fingerprint(),
            platform=plat,
            run=str(200 + i),
            when=f"2026-12-30T12:{i // 60:02d}:{i % 60:02d}Z",
            read_set=fp1,
            hermetic_descriptor=many_descs[i],
        )
        for i in range(len(many_descs))
    ]
    assert backend.write_observations(churn, base="main", leg="linux-3.14") == ""
    assert (
        backend.get_hermetic_descriptor(
            many_descs[0].hermetic_fp, base="main", leg="linux-3.14"
        )
        is None
    )
    assert (
        backend.get_hermetic_descriptor(
            many_descs[-1].hermetic_fp, base="main", leg="linux-3.14"
        )
        == many_descs[-1]
    )


def test_conformance_durations_lookback_and_bounds(backend: ProvedBackend) -> None:
    leg = "test-ubuntu-latest-3.14"
    t0 = datetime(2026, 12, 30, 8, 0, 0, tzinfo=UTC)
    assert (
        backend.write_durations(
            leg,
            {"a": 2.0, "b": 10.0},
            head=4.0,
            scope="full",
            run_id="001",
            when=t0,
        )
        == ""
    )
    assert (
        backend.write_durations(
            leg,
            {"a": 6.0},
            head=8.0,
            scope="full",
            run_id="002",
            when=t0 + timedelta(minutes=10),
        )
        == ""
    )
    assert (
        backend.write_durations(
            leg,
            {"a": 100.0},
            head=50.0,
            scope="affected",
            run_id="003",
            when=t0 + timedelta(minutes=20),
        )
        == ""
    )

    # Bound before run 003 ignores the in-flight row
    medians, head, used = backend.read_durations(
        leg, before=t0 + timedelta(minutes=15), scope="full"
    )
    assert medians == {"a": 4.0, "b": 10.0}
    assert head == 6.0
    assert len(used) == 2

    # Affected scope filters head to affected rows only
    aff_meds, aff_head, _ = backend.read_durations(
        leg, before=t0 + timedelta(minutes=30), scope="affected"
    )
    assert aff_head == 50.0
    assert aff_meds["b"] == 10.0


def test_conformance_namespaced_parts_kept_promotion_and_prune(
    backend: ProvedBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = datetime(2026, 12, 30, 9, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=15)
    t2 = t0 + timedelta(minutes=30)

    blob_bytes_1 = encode_part_cbor({"file": "src/a.py", "executable": [1, 2, 3]})
    blob_bytes_2 = encode_part_cbor({"file": "src/dead.py", "executable": [9]})

    p_v1 = PartEnvelope(
        namespace="coverage",
        unit="packages/alpha",
        key="key-v1",
        payload={"lines": [1, 2]},
        blob_refs=("fact-1",),
        run="10",
        sha="11" * 20,
        since=t0.isoformat(),
    )
    p_dead = PartEnvelope(
        namespace="coverage",
        unit="packages/retired",
        key="key-ret",
        payload={"lines": [9]},
        blob_refs=("fact-dead",),
        run="10",
        sha="11" * 20,
        since=t0.isoformat(),
    )
    assert (
        backend.put_parts(
            "coverage",
            [p_v1, p_dead],
            blobs={"fact-1": blob_bytes_1, "fact-dead": blob_bytes_2},
            base="main",
            leg="linux",
            now=t0,
        )
        == ""
    )

    assert backend.has_part("coverage", "packages/alpha", key="key-v1", leg="linux")
    assert not backend.has_part("coverage", "packages/alpha", key="other", leg="linux")
    # Whether a part is there never depends on a copy of what it holds.
    with monkeypatch.context() as patched:
        patched.setattr(PartEnvelope, "to_record_dict", lambda _self: pytest.fail())
        assert backend.has_part("coverage", "packages/alpha", key="key-v1", leg="linux")
    got_v1 = backend.get_part("coverage", "packages/alpha", key="key-v1", leg="linux")
    assert got_v1 is not None and got_v1.payload == {"lines": [1, 2]}
    assert backend.get_part_blobs("coverage", ["fact-1"], leg="linux") == {
        "fact-1": blob_bytes_1
    }

    # Replacing packages/alpha at key-v2 demotes key-v1 into `kept` so concurrent
    # runs looking up key-v1 still hit!
    p_v2 = PartEnvelope(
        namespace="coverage",
        unit="packages/alpha",
        key="key-v2",
        payload={"lines": [1, 2, 3]},
        blob_refs=("fact-1",),
        run="11",
        sha="22" * 20,
        since=t1.isoformat(),
    )
    assert (
        backend.put_parts(
            "coverage",
            [p_v2],
            base="main",
            leg="linux",
            now=t1,
        )
        == ""
    )
    assert backend.has_part("coverage", "packages/alpha", key="key-v2", leg="linux")
    assert backend.has_part("coverage", "packages/alpha", key="key-v1", leg="linux")
    kept_hit = backend.get_part("coverage", "packages/alpha", key="key-v1", leg="linux")
    assert kept_hit is not None and kept_hit.payload == {"lines": [1, 2]}

    # Branch write + promotion stamps `since` with promotion time (Issue #2536)
    p_branch = PartEnvelope(
        namespace="coverage",
        unit="packages/alpha",
        key="key-v3",
        payload={"lines": [1, 3]},
        blob_refs=("fact-1",),
        run="12",
        sha="33" * 20,
        since=(t0 - timedelta(minutes=5)).isoformat(),
    )
    assert (
        backend.put_parts(
            "coverage",
            [p_branch],
            base="feat-branch",
            leg="linux",
            now=t1,
        )
        == ""
    )
    assert (
        backend.promote_parts(
            "coverage",
            source_bases=("feat-branch",),
            target_base="main",
            legs=("linux",),
            valid_units_by_leg={"linux": ("packages/alpha",)},
            now=t2,
        )
        == ""
    )
    # In-flight run bounded before t2 does NOT see key-v3 promoted at t2
    assert not backend.has_part(
        "coverage",
        "packages/alpha",
        key="key-v3",
        bases=("main",),
        leg="linux",
        before=t2 - timedelta(seconds=1),
    )
    # Run after t2 sees promoted key-v3
    assert backend.has_part(
        "coverage",
        "packages/alpha",
        key="key-v3",
        bases=("main",),
        leg="linux",
        before=t2 + timedelta(seconds=1),
    )

    # Prune drops retired unit, expired kept parts (>1 day), and orphaned part blobs
    summary = backend.prune(
        valid_part_units={("coverage", "linux"): ("packages/alpha",)},
        now=t2 + timedelta(days=2),
    )
    assert summary["part_blobs"] >= 1
    assert backend.get_part_blobs("coverage", ["fact-dead"], leg="linux") == {}
    assert backend.get_part_blobs("coverage", ["fact-1"], leg="linux") == {
        "fact-1": blob_bytes_1
    }
