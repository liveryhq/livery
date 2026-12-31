"""The publish wave, forced: refusals, receipts, overlap, the diamond.

Build and upload are stubbed at their seams; the wave's own edges,
eligibility by receipt, failure isolation, walk-past, the probes and
backstops, are what these force.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop._packages import Package, discover_packages
from workshop_seeds import Seeds, _seed_home, seed_copier  # noqa: F401

_FAILURES = (SystemExit, Failed)


class LedgerRegistry:
    """A registry whose answers and probe timing the test scripts."""

    def __init__(self) -> None:
        self.served: dict[str, set[str]] = {}
        self.probes: list[tuple[float, str]] = []
        self.delay = 0.0

    def serve(self, name: str, version: str) -> None:
        self.served.setdefault(name, set()).add(version)

    def versions(self, name: str) -> tuple[str, ...]:
        self.probes.append((time.monotonic(), name))
        if self.delay:
            time.sleep(self.delay)
        return tuple(sorted(self.served.get(name, set())))


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def _member(root: Path, name: str, *, floors_on: tuple[str, ...] = ()) -> None:
    directory = root / "packages" / name
    (directory / "src" / "livery" / name).mkdir(parents=True)
    depends = "".join(
        f'[[depends]]\npath = "packages/{dep}"\nkind = "build"\nfloor = "0.3.0"\n'
        for dep in floors_on
    )
    requirements = ", ".join(f'"livery-{dep}>=0.3.0"' for dep in floors_on)
    if depends:
        (directory / "workshop.toml").write_text(depends)
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "livery-{name}"\nversion = "0.3.0"\n'
        f"dependencies = [{requirements}]\n"
    )
    (directory / "CHANGELOG.md").write_text("# Changelog\n")
    (directory / "src" / "livery" / name / "__init__.py").write_text(
        '__version__ = "0.3.0"\n'
    )


def _member_list(
    root: Path, members: tuple[str, ...], version: str = "0.3.0", *, mined_at: str = ""
) -> dict[str, object]:
    import json

    from livery.workshop import release_manifest_path

    entries = [{"dir": m, "name": f"livery-{m}", "version": version} for m in members]
    payload: dict[str, object] = {"schema": 1, "members": entries}
    if mined_at:
        payload["mined-at"] = mined_at
    target = root / release_manifest_path(members)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload) + "\n")
    return payload


def _squash(root: Path, members: tuple[str, ...], *, mined_at: str = "") -> str:
    from livery.workshop import format_manifest_trailer

    listed = ", ".join(f"livery-{m} v0.3.0" for m in members)
    for member in members:
        (root / "packages" / member / "CHANGELOG.md").write_text(
            "# Changelog\n\n## [0.3.0]\n\n- x\n"
        )
    point = mined_at or (
        subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    payload = _member_list(root, members, mined_at=point)
    _git(root, "add", "-A")
    _git(
        root,
        "commit",
        "-m",
        f"chore(release): released {listed}",
        "-m",
        f"Changelog-At: {point}\n{format_manifest_trailer(payload)}",
    )
    # The squash lives on the base: the recovery walks origin/main.
    _git(root, "push", "-q", "origin", "HEAD:main")
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _seed(base: Path) -> None:
    """The diamond workspace, base, two legs, an apex, built once per session."""
    origin = base / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=main")
    root = base / "ws"
    _git(base, "clone", str(origin), "ws")
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    _member(root, "base")
    _member(root, "left", floors_on=("base",))
    _member(root, "right", floors_on=("base",))
    _member(root, "apex", floors_on=("left", "right"))
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: seed")
    _git(root, "push", "-u", "origin", "main")


@pytest.fixture
def train(seeds: Seeds, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A squashed release of a diamond: base, two legs, an apex."""
    root = seeds("publish", _seed) / "ws"
    registry = LedgerRegistry()
    starts: dict[str, float] = {}
    spans: dict[str, tuple[float, float]] = {}

    def _fake_build(package: Package, _root: Path, *, epoch: int = 0) -> Path:
        starts[package.directory.name] = time.monotonic()
        time.sleep(0.05)
        dist = package.directory / "dist"
        dist.mkdir(exist_ok=True)
        # The identity guard reads real filenames, so the stub
        # leaves a pure-tagged wheel where a python build would.
        wheel = package.name.replace("-", "_")
        (dist / f"{wheel}-0.3.0-py3-none-any.whl").touch()
        return dist

    def _fake_publish(package: Package, _root: Path, **kwargs: object) -> bool:
        name = package.directory.name
        registry.serve(package.name, "0.3.0")
        spans[name] = (starts[name], time.monotonic())
        return True

    monkeypatch.setattr("livery.workshop._lifecycle.build_release", _fake_build)
    monkeypatch.setattr("livery.workshop._lifecycle.publish", _fake_publish)
    monkeypatch.setattr("livery.workshop._publish.PROBE_POLL", 0.01, raising=False)
    return root, registry, spans


def test_pending_release_wave_sees_only_an_unwaved_squash(train) -> None:
    # The fallbacks first: plain history answers None, and a squash
    # whose receipts are all cut answers None; only missing receipts
    # name the recovery.
    from livery.extensions.workflow._release_driver import pending_release_wave

    root, _registry, _spans = train
    assert pending_release_wave(root) is None
    sha = _squash(root, ("base", "left"))
    pending = pending_release_wave(root)
    assert pending is not None
    found, missing = pending
    assert found == sha
    assert missing == ("packages/base/v0.3.0", "packages/left/v0.3.0")
    # A later release that is fully cut does not strand the older
    # died wave: the oldest squash with an uncut receipt answers.
    later = _squash(root, ("right",))
    _git(root, "tag", "-a", "packages/right/v0.3.0", "-m", "right", later)
    _git(root, "push", "origin", "--tags")
    pending = pending_release_wave(root)
    assert pending is not None and pending[0] == sha
    for tag in missing:
        _git(root, "tag", "-a", tag, "-m", tag, sha)
    _git(root, "push", "origin", "--tags")
    assert pending_release_wave(root) is None
    # A historical pre-migration release squash without a per-wave manifest or
    # Release-Manifest trailer is skipped cleanly rather than failing the scan.
    (root / ".release-manifest.json").write_text('{"members":[]}\n', encoding="utf-8")
    _git(root, "add", ".release-manifest.json")
    _git(root, "commit", "-m", "chore(release): released legacy v0.0.1")
    _git(root, "push", "origin", "main")
    assert pending_release_wave(root) is None


def test_abandon_refuses_without_a_died_wave_and_prepares_over_one(
    train, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.extensions.workflow import _release_driver
    from livery.extensions.workflow._release_driver import pending_release_waves

    root, _registry, _spans = train
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: object()
    )
    prepared: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        _release_driver,
        "ReleaseDriver",
        lambda _root, _repo, members, **_kw: prepared.append(
            tuple(m.directory.name for m in members)
        ),
    )
    monkeypatch.setattr(_release_driver, "run_workflow", lambda *_a: None)
    # The refusal first: nothing died, so there is nothing to abandon.
    with pytest.raises(_FAILURES, match="no release squash has an uncut receipt"):
        _release_driver.workflow_release("base", abandon=True)
    assert prepared == []
    # A died wave of the set: --abandon prepares a new release over it
    # and names what it takes over, where a plain run re-dispatches.
    older = _squash(root, ("base", "left"))
    _release_driver.workflow_release("base", "left", abandon=True)
    out = capsys.readouterr().out
    assert (
        f"release squash {older[:12]} abandoned; this release takes over its"
        " uncut receipts: packages/base/v0.3.0, packages/left/v0.3.0" in out
    )
    assert prepared == [("base", "left")]
    # Once the new release squash lands, the abandoned one is pending
    # for nothing it named; the new squash carries the receipts.
    (root / "packages" / "base" / "fixed.txt").write_text("the fix\n")
    newer = _squash(root, ("base", "left"))
    assert [sha for sha, _ in pending_release_waves(root)] == [newer]


def test_a_later_release_squash_takes_over_a_packages_uncut_receipt(train) -> None:
    from livery.extensions.workflow._release_driver import pending_release_waves

    root, _registry, _spans = train
    older = _squash(root, ("base", "left"))
    newer = _squash(root, ("left",))
    # The older squash keeps what no later squash names; the later one
    # carries the package they share.
    assert pending_release_waves(root) == (
        (older, ("packages/base/v0.3.0",)),
        (newer, ("packages/left/v0.3.0",)),
    )


def test_uncut_receipts_are_matched_to_the_requested_set(train) -> None:
    # The fallback first: an uncut receipt outside the set names no
    # recovery for it, so the requested release goes ahead.
    from livery.extensions.workflow._release_driver import uncut_in_set

    root = train[0]
    by_name = {p.directory.name: p for p in discover_packages(root)}
    missing = ("packages/base/v0.3.0", "packages/left/v0.3.0")
    assert uncut_in_set(missing, (by_name["right"],)) == ()
    assert uncut_in_set(missing, (by_name["left"], by_name["right"])) == (
        "packages/left/v0.3.0",
    )
    assert uncut_in_set((), (by_name["left"],)) == ()


def test_the_recovery_finds_the_requested_sets_own_uncut_squash(train) -> None:
    # Two uncut squashes at once, the older one another set's: the
    # set-blind selection answers the older, the set's own selection
    # answers the squash whose receipts touch the set, and a set with
    # no uncut receipt anywhere gets None while the others still
    # stand.
    from livery.extensions.workflow._release_driver import (
        pending_release_wave,
        pending_release_wave_for,
        pending_release_waves,
    )

    root, _registry, _spans = train
    by_name = {p.directory.name: p for p in discover_packages(root)}
    assert pending_release_wave_for(root, (by_name["base"],)) is None
    older = _squash(root, ("base",))
    newer = _squash(root, ("left", "right"))
    assert [sha for sha, _ in pending_release_waves(root)] == [older, newer]
    # From a release branch cut before the squashes, whose own history
    # lacks them, the recovery walks origin/main and still finds both.
    _git(root, "checkout", "-q", "-b", "workflow/release/probe", f"{older}~1")
    assert [sha for sha, _ in pending_release_waves(root)] == [older, newer]
    _git(root, "checkout", "-q", "main")
    assert pending_release_wave(root) == (older, ("packages/base/v0.3.0",))
    assert pending_release_wave_for(root, (by_name["left"],)) == (
        newer,
        ("packages/left/v0.3.0", "packages/right/v0.3.0"),
    )
    own = pending_release_wave_for(root, (by_name["base"],))
    assert own is not None and own[0] == older
    assert pending_release_wave_for(root, (by_name["apex"],)) is None


def test_the_member_pairs_name_each_member_from_its_contract_at_the_ref(
    train,
) -> None:
    from livery.extensions.workflow._release_driver import member_pairs_at

    root, _registry, _spans = train
    assert member_pairs_at(root, "HEAD") is None
    _member_list(root, ("base", "nowhere"))
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: list")
    # A directory with no contract at the ref keeps its directory name.
    assert member_pairs_at(root, "HEAD") == [
        ("livery-base", "0.3.0"),
        ("nowhere", "0.3.0"),
    ]


def test_abandon_keeps_unchanged_members_and_no_prove_skips_legs(
    train, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from types import SimpleNamespace

    from livery.extensions.workflow import _release, _release_driver
    from livery.extensions.workflow._release_driver import ReleaseDriver

    root, _registry, _spans = train
    older = _squash(root, ("base", "left"))
    # Touch only `left` after the abandoned squash so `base` is kept.
    (root / "packages" / "left" / "changed.txt").write_text("fix\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "fix(left): patch after died wave")
    _git(root, "push", "-q", "origin", "main")

    by_name = {p.directory.name: p for p in discover_packages(root)}
    members = (by_name["base"], by_name["left"])
    prepared: list[str] = []
    built: list[str] = []
    validated: list[str] = []

    def _prep(_r: Path, path: str, _v: str) -> list[str]:
        prepared.append(path)
        return []

    fake_repo: object = SimpleNamespace(branch_exists=lambda _b: False)

    monkeypatch.setattr(
        _release_driver, "require_verified_base", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(_release_driver, "prepare_release", _prep)
    monkeypatch.setattr(
        _release, "build_if_served", lambda pkg, _r: built.append(pkg.member)
    )
    monkeypatch.setattr(
        _release_driver,
        "validate_member",
        lambda _r, plan, _d: validated.append(plan.package.member),
    )

    driver = ReleaseDriver(
        root,
        fake_repo,  # type: ignore[arg-type]
        members,
        armed=False,
        force_unverified_base=True,
        abandoned_ref=older,
        prove=True,
    )
    sub = driver.prepare()
    assert sub is not None
    assert prepared == ["packages/left"]
    assert sorted(built) == ["base", "left"]
    assert validated == ["left"]
    assert "kept from abandoned wave" in capsys.readouterr().out

    # Switch back to main and verify --no-prove skips both build and validate.
    _git(root, "checkout", "-q", "main")
    _git(root, "branch", "-q", "-D", driver.branch)
    prepared.clear()
    built.clear()
    validated.clear()
    driver_fast = ReleaseDriver(
        root,
        fake_repo,  # type: ignore[arg-type]
        members,
        armed=False,
        force_unverified_base=True,
        abandoned_ref=older,
        prove=False,
    )
    sub_fast = driver_fast.prepare()
    assert sub_fast is not None
    assert prepared == ["packages/left"]
    assert built == []
    assert validated == []
    assert "local prove skipped (--no-prove)" in capsys.readouterr().out
