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

from livery import git
from livery.footman import Failed
from livery.workshop import _lifecycle, discover_release
from livery.workshop._packages import Package, discover_packages
from livery.workshop._publish import (
    Receipt,
    changelog_at,
    floor_probe,
    mined_at,
    movement_check,
    probe_until_served,
    publish_release,
)
from workshop_installed import skip_unless_installed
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
    (directory / "workshop.toml").write_text(f'name = "livery-{name}"\n{depends}')
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "livery-{name}"\nversion = "0.3.0"\n'
        f"dependencies = [{requirements}]\n"
    )
    (directory / "CHANGELOG.md").write_text("# Changelog\n")
    (directory / "src" / "livery" / name / "__init__.py").write_text(
        '__version__ = "0.3.0"\n'
    )


def _member_list(root: Path, members: tuple[str, ...], version: str = "0.3.0") -> None:
    import json

    from livery.workshop._publish import release_manifest_path

    entries = [{"dir": m, "name": f"livery-{m}", "version": version} for m in members]
    target = root / release_manifest_path(members)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"schema": 1, "members": entries}) + "\n")


def _squash(
    root: Path,
    members: tuple[str, ...],
    *,
    mined_at: str = "",
    trailer: str = "Changelog-At",
    allow_empty: bool = False,
) -> str:
    listed = ", ".join(f"livery-{m} v0.3.0" for m in members)
    for member in members:
        (root / "packages" / member / "CHANGELOG.md").write_text(
            "# Changelog\n\n## [0.3.0]\n\n- x\n"
        )
    _member_list(root, members)
    _git(root, "add", "-A")
    point = mined_at or (
        subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    args = ["commit"]
    if allow_empty:
        args.append("--allow-empty")
    args += ["-m", f"chore(release): released {listed}"]
    if trailer:
        args += ["-m", f"{trailer}: {point}"]
    _git(root, *args)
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


def test_a_garbled_member_list_reads_as_none() -> None:
    # The fallback first: unreadable content answers None, which every
    # caller refuses or reports; nothing else records a release.
    from livery.workshop._publish import read_manifest

    assert read_manifest("not json") is None
    assert read_manifest("{}") is None
    assert read_manifest('{"members": []}') is None
    assert read_manifest('{"members": [{"dir": "core"}]}') is None


def test_the_manifest_names_the_set_the_diff_cannot() -> None:
    from livery.workshop._publish import read_manifest

    pairs = read_manifest(
        '{"schema": 1, "members": ['
        '{"dir": "core", "name": "livery-core", "version": "0.3.0"},'
        '{"dir": "tool", "name": "livery-tool", "version": "0.3.0"}]}'
    )
    assert pairs == (("core", "0.3.0"), ("tool", "0.3.0"))


def test_a_squash_without_a_member_list_refuses_naming_the_recovery(train) -> None:
    # The fallback first: a commit carrying no member list is not a
    # release squash, whatever its title or its changelogs say.
    root, _registry, _spans = train
    (root / "notes.txt").write_text("just notes\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore(release): released livery-base v0.3.0")
    (root / "packages" / "base" / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [0.3.0]\n\n- x\n"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore(release): released livery-base v0.3.0")
    with pytest.raises(_FAILURES) as caught:
        discover_release(root, git.head_sha(root))
    assert "not a release squash" in str(caught.value)
    assert "--ref=<squash sha>" in str(caught.value)


def test_a_member_list_naming_no_package_refuses(train) -> None:
    root, _registry, _spans = train
    _member_list(root, ("gone",))
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore(release): released livery-gone v0.3.0")
    with pytest.raises(_FAILURES) as caught:
        discover_release(root, git.head_sha(root))
    assert "packages/gone, which is not a workspace package" in str(caught.value)


def test_discovery_reads_members_from_the_squash_content(train) -> None:
    root, _registry, _spans = train
    sha = _squash(root, ("base", "left"))
    discovered = discover_release(root, sha)
    assert [(p.directory.name, v) for p, v in discovered] == [
        ("base", "0.3.0"),
        ("left", "0.3.0"),
    ]


def test_a_version_the_index_already_serves_is_walked_past_before_upload(
    train, capsys: pytest.CaptureFixture[str]
) -> None:
    skip_unless_installed("python")
    # The recovery first: a died receipt re-run must reach the tag
    # without repeating an upload it may not be able to make.
    root, registry, spans = train
    registry.serve("livery-base", "0.3.0")
    sha = _squash(root, ("base", "left"))
    receipts = publish_release(
        root, lambda _p: registry, ref=sha, index_url="https://idx.example/"
    )
    by_name = {r.package.directory.name: r for r in receipts}
    assert by_name["base"].published is False
    assert by_name["left"].published is True
    assert "base" not in spans  # no upload ran for it
    assert "livery-base v0.3.0: already served; walking past the upload" in (
        capsys.readouterr().out
    )
    tags = subprocess.run(
        ["git", "tag", "--list", "packages/*"], cwd=root, capture_output=True, text=True
    ).stdout.split()
    assert "packages/base/v0.3.0" in tags and "packages/left/v0.3.0" in tags


def test_discovery_ignores_rider_files_and_survives_a_wrong_title(train) -> None:
    # hse's shape: the title is presentation. A rider file in the
    # squash and a hand-mangled title change nothing about what the
    # member list states.
    root, _registry, _spans = train
    _member_list(root, ("base",))
    (root / "rider.txt").write_text("a rider\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore(release): the lock records something")
    discovered = discover_release(root, git.head_sha(root))
    assert [(p.directory.name, v) for p, v in discovered] == [("base", "0.3.0")]


def test_discovery_refuses_a_garbled_member_list(train) -> None:
    from livery.workshop._publish import (
        manifest_at,
        release_manifest_path,
    )

    with pytest.raises(ValueError, match="at least one member"):
        release_manifest_path(())

    root, _registry, _spans = train
    # A commit with neither a Release-Manifest trailer nor a .release-manifests/
    # file returns an empty manifest and is refused by discover_release, even if
    # an unrelated root file sits in the tree.
    (root / "unrelated.txt").write_text("x\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: not a release")
    assert manifest_at(root, git.head_sha(root)) == ("", "")
    with pytest.raises(_FAILURES) as caught:
        discover_release(root, git.head_sha(root))
    assert "no readable .release-manifests/<wave>.json" in str(caught.value)

    target = root / release_manifest_path(("base",))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"members": [{"dir": "base"}]}\n')
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: mangle")
    with pytest.raises(_FAILURES) as caught:
        discover_release(root, git.head_sha(root))
    assert "no readable .release-manifests/<wave>.json" in str(caught.value)


def test_a_registrys_new_project_limit_stops_at_the_first_new_project(
    train, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    root, registry, _spans = train
    sha = _squash(root, ("base", "left", "right"))
    # base's project exists already; the legs are new.
    registry.serve("livery-base", "0.2.0")
    attempted: list[str] = []

    def _limited(package: Package, _root: Path, **kwargs: object) -> bool:
        if package.name == "livery-base":
            registry.serve(package.name, "0.3.0")
            return True
        attempted.append(package.name)
        raise SystemExit(
            "uv publish exited 2: Server returned status code 429 Too Many"
            " Requests. Server says: 429 Too many new projects created"
        )

    monkeypatch.setattr("livery.workshop._lifecycle.publish", _limited)
    with pytest.raises(_FAILURES) as caught:
        publish_release(
            root, lambda _p: registry, ref=sha, probe_timeout=5, probe_poll=0.01
        )
    message = str(caught.value)
    assert "refuses more new projects for now" in message
    assert "livery-left, livery-right" in message
    assert "workflow.release.dispatch" in message
    # The new projects upload one at a time, and the one after a
    # refusal does not try.
    assert len(attempted) == 1


def test_new_projects_upload_one_at_a_time(
    train, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    root, registry, _spans = train
    sha = _squash(root, ("base", "left", "right"))
    registry.serve("livery-base", "0.2.0")
    uploads: dict[str, tuple[float, float]] = {}

    def _slow(package: Package, _root: Path, **kwargs: object) -> bool:
        start = time.monotonic()
        time.sleep(0.1)
        registry.serve(package.name, "0.3.0")
        uploads[package.name] = (start, time.monotonic())
        return True

    monkeypatch.setattr("livery.workshop._lifecycle.publish", _slow)
    publish_release(
        root, lambda _p: registry, ref=sha, probe_timeout=5, probe_poll=0.01
    )
    left, right = uploads["livery-left"], uploads["livery-right"]
    assert left[1] <= right[0] or right[1] <= left[0]


def test_the_wave_runs_independent_legs_abreast_and_the_apex_waits(
    train,
) -> None:
    skip_unless_installed("python")
    root, registry, spans = train
    sha = _squash(root, ("base", "left", "right", "apex"))
    # Projects the registry already knows: only a new project's first
    # upload waits for another's.
    for member in ("base", "left", "right", "apex"):
        registry.serve(f"livery-{member}", "0.2.0")
    receipts = publish_release(
        root,
        lambda _p: registry,
        ref=sha,
        probe_timeout=5,
        probe_poll=0.01,
    )
    assert [r.package.directory.name for r in receipts] == [
        "base",
        "left",
        "right",
        "apex",
    ]
    tags = git.tags(root)
    for member in ("base", "left", "right", "apex"):
        assert f"packages/{member}/v0.3.0" in tags
    # The two legs overlapped: each started before the other finished.
    left, right = spans["left"], spans["right"]
    assert left[0] < right[1] and right[0] < left[1]
    # The apex waited for both legs' receipts.
    assert spans["apex"][0] >= max(left[1], right[1]) - 0.01


def test_a_failed_member_stops_only_its_dependents(
    train, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    root, registry, spans = train
    sha = _squash(root, ("base", "left", "right", "apex"))

    real_serve = registry.serve

    def _left_dies(package: Package, _root: Path, **kwargs: object) -> bool:
        name = package.directory.name
        if name == "left":
            raise SystemExit("left's upload was rejected")
        real_serve(package.name, "0.3.0")
        spans[name] = (0.0, time.monotonic())
        return True

    monkeypatch.setattr("livery.workshop._lifecycle.publish", _left_dies)
    with pytest.raises(_FAILURES) as caught:
        publish_release(
            root,
            lambda _p: registry,
            ref=sha,
            probe_timeout=5,
            probe_poll=0.01,
        )
    message = str(caught.value)
    assert "left" in message and "walked past" in message
    tags = git.tags(root)
    # Siblings kept their receipts; the apex never started.
    assert "packages/base/v0.3.0" in tags
    assert "packages/right/v0.3.0" in tags
    assert "packages/left/v0.3.0" not in tags
    assert "packages/apex/v0.3.0" not in tags


def test_a_rerun_walks_past_the_receipts_already_cut(
    train, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python")
    root, registry, _spans = train
    sha = _squash(root, ("base", "left"))
    publish_release(
        root, lambda _p: registry, ref=sha, probe_timeout=5, probe_poll=0.01
    )
    republished: list[str] = []
    monkeypatch.setattr(
        "livery.workshop._lifecycle.publish",
        lambda package, _root, **kwargs: republished.append(package.name),
    )
    receipts = publish_release(
        root, lambda _p: registry, ref=sha, probe_timeout=5, probe_poll=0.01
    )
    assert republished == []  # everything tagged was walked past
    assert all(not receipt.published for receipt in receipts)


def test_movement_after_prepare_refuses_naming_the_commits(train) -> None:
    root, _registry, _spans = train
    packages = {p.directory.name: p for p in discover_packages(root)}
    # A commit touching base lands after the entry was stamped, before
    # the squash: the squash carries code the changelog never saw.
    mined_at = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    sneak = root / "packages" / "base" / "src" / "livery" / "base" / "sneak.py"
    sneak.write_text("x = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: the sneaked change")
    sha = _squash(root, ("base",), mined_at=mined_at)
    with pytest.raises(_FAILURES) as caught:
        movement_check(root, packages["base"], sha)
    message = str(caught.value)
    assert "sneaked" in message and "workflow.release" in message


def test_changelog_at_parses_primary_legacy_both_and_malformed_trailers() -> None:
    full = "a" * 40
    short = "1234567"
    other = "b" * 40
    # Primary trailer (LF and CRLF, full and abbreviated SHA).
    assert changelog_at(f"chore(release): released\n\nChangelog-At: {full}\n") == full
    assert (
        changelog_at(f"chore(release): released\r\n\r\nChangelog-At: {short}\r\n")
        == short
    )
    # Historical release squashes on main carrying legacy Mined-At still parse.
    assert changelog_at(f"chore(release): released\n\nMined-At: {full}\n") == full
    assert mined_at(f"chore(release): released\n\nMined-At: {short}\n") == short
    # When both appear in either order, Changelog-At deterministically wins.
    assert changelog_at(f"Mined-At: {other}\nChangelog-At: {full}\n") == full
    assert changelog_at(f"Changelog-At: {full}\nMined-At: {other}\n") == full
    # Malformed trailers are deterministically rejected.
    for bad in (
        "",
        "chore(release): released livery-base v0.3.0",
        "Changelog-At: not-a-sha",
        "Changelog-At: 123456",  # shorter than 7 hex chars
        f"Changelog-At: {'a' * 41}",  # longer than 40 hex chars
        "Changelog-At: ABCDEF1",  # uppercase hex
        f"Changelog-At: {short} trailing",
        f"  Changelog-At: {short}",  # indented
        "Mined-At: not-a-sha",
    ):
        assert changelog_at(bad) == ""
    # A malformed Changelog-At line falls back cleanly to a valid legacy Mined-At.
    assert changelog_at(f"Changelog-At: not-a-sha\nMined-At: {other}\n") == other


def test_movement_check_accepts_legacy_mined_at_and_refuses_missing_trailer(
    train,
) -> None:
    root, _registry, _spans = train
    packages = {p.directory.name: p for p in discover_packages(root)}
    # A historical release squash on main with legacy Mined-At passes when clean.
    clean_legacy = _squash(root, ("base",), trailer="Mined-At")
    movement_check(root, packages["base"], clean_legacy)
    # And still catches movement after the recorded Mined-At point.
    point = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    sneak = root / "packages" / "base" / "src" / "livery" / "base" / "legacy_sneak.py"
    sneak.write_text("y = 2\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "feat: sneaked past legacy trailer")
    moved_legacy = _squash(
        root, ("base",), mined_at=point, trailer="Mined-At", allow_empty=True
    )
    with pytest.raises(_FAILURES) as caught:
        movement_check(root, packages["base"], moved_legacy)
    assert "sneaked past legacy trailer" in str(caught.value)
    # A squash without either trailer is refused naming Changelog-At.
    missing = _squash(root, ("base",), trailer="", allow_empty=True)
    with pytest.raises(_FAILURES) as caught:
        movement_check(root, packages["base"], missing)
    assert "carries no Changelog-At line" in str(caught.value)


def test_the_floor_probe_refuses_an_unservable_floor(train) -> None:
    root, registry, _spans = train
    packages = {p.path: p for p in discover_packages(root)}
    registry.serve("livery-base", "0.1.0")  # below the 0.3.0 floor
    with pytest.raises(_FAILURES) as caught:
        floor_probe(packages["packages/left"], packages, lambda _p: registry)
    assert "strands every consumer" in str(caught.value)
    registry.serve("livery-base", "0.3.0")
    floor_probe(packages["packages/left"], packages, lambda _p: registry)


def test_the_probe_times_out_teaching_the_rerun() -> None:
    registry = LedgerRegistry()
    with pytest.raises(_FAILURES) as caught:
        probe_until_served(registry, "livery-ghost", "1.0.0", timeout=0.05, poll=0.01)
    assert "never served" in str(caught.value)
    assert "walked past" in str(caught.value)


def test_receipts_expose_the_ledger(train) -> None:
    skip_unless_installed("python")
    root, registry, _spans = train
    sha = _squash(root, ("base",))
    receipts = publish_release(
        root, lambda _p: registry, ref=sha, probe_timeout=5, probe_poll=0.01
    )
    assert receipts == (
        Receipt(
            package=receipts[0].package,
            version="0.3.0",
            tag="packages/base/v0.3.0",
            published=True,
        ),
    )


# --- a package that opts out of publishing --------------------------------


def _opt_out(root: Path, member: str) -> None:
    contract = root / "packages" / member / "workshop.toml"
    contract.write_text(contract.read_text() + "\n[release]\npublish = false\n")


def test_a_publish_key_that_is_not_a_boolean_refuses(tmp_path: Path) -> None:
    from livery.workshop._packages import discover_packages

    directory = tmp_path / "packages" / "tool"
    directory.mkdir(parents=True)
    (directory / "workshop.toml").write_text(
        'name = "livery-tool"\n\n[release]\npublish = "never"\n'
    )
    (directory / "pyproject.toml").write_text('[project]\nname = "livery-tool"\n')
    with pytest.raises(
        _FAILURES, match=r"release.publish is a string .*; it takes true or false"
    ):
        discover_packages(tmp_path)


def test_an_opted_out_member_is_built_and_tagged_and_never_uploaded(
    train, capsys: pytest.CaptureFixture[str]
) -> None:
    skip_unless_installed("python")
    root, registry, spans = train
    _opt_out(root, "left")
    sha = _squash(root, ("base", "left"))
    receipts = publish_release(
        root, lambda _p: registry, ref=sha, index_url="https://idx.example/"
    )
    by_name = {r.package.directory.name: r for r in receipts}
    assert by_name["base"].published is True
    assert by_name["left"].published is False
    assert "left" not in spans  # the publisher never ran for it
    assert registry.versions("livery-left") == ()
    out = capsys.readouterr().out
    assert (
        "livery-left v0.3.0: publish = false; the registry upload skips,"
        " the tag and the changelog stand" in out
    )
    tags = subprocess.run(
        ["git", "tag", "--list", "packages/*"], cwd=root, capture_output=True, text=True
    ).stdout.split()
    assert "packages/left/v0.3.0" in tags
    # A re-run walks past the tagged member without building or probing.
    again = publish_release(
        root, lambda _p: registry, ref=sha, index_url="https://idx.example/"
    )
    assert {r.package.directory.name: r.published for r in again}["left"] is False
    assert "livery-left v0.3.0: already tagged; publish = false, done" in (
        capsys.readouterr().out
    )


def test_an_opted_out_conan_member_is_built_and_tagged_and_asks_for_no_target(
    train, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The opt-out is the base kind's: a conan member obeys it the same way."""
    skip_unless_installed("conan")
    root, registry, _spans = train
    native = root / "packages" / "native"
    native.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["cmake", "conan", "python"]\n'
    )
    (native / "workshop.toml").write_text(
        'name = "livery-native"\n\n[release]\npublish = false\n'
    )
    (native / "CMakeLists.txt").write_text("project(native)\n")
    (native / "conanfile.py").write_text(
        'class Native:\n    name = "livery-native"\n    version = "0.3.0"\n'
    )
    (native / "CHANGELOG.md").write_text("# Changelog\n")
    built: list[str] = []
    python_build = _lifecycle.build_release

    def _fake_create(package: Package, root: Path, *, epoch: int = 0) -> Path:
        if "conan" not in package.extensions:
            return python_build(package, root, epoch=epoch)
        built.append(package.name)
        return package.directory

    monkeypatch.setattr("livery.workshop._lifecycle.build_release", _fake_create)
    sha = _squash(root, ("base", "native"))
    # No conan registry is declared anywhere: the wave resolves a conan
    # target only for members that publish, so this one asks for none.
    receipts = publish_release(
        root, lambda _p: registry, ref=sha, index_url="https://idx.example/"
    )
    by_name = {r.package.directory.name: r for r in receipts}
    assert built == ["livery-native"]
    assert by_name["native"].published is False
    assert by_name["base"].published is True
    assert registry.versions("livery-native") == ()
    out = capsys.readouterr().out
    assert "livery-native v0.3.0: publish = false; the registry upload skips" in out
    tags = subprocess.run(
        ["git", "tag", "--list", "packages/*"], cwd=root, capture_output=True, text=True
    ).stdout.split()
    assert "packages/native/v0.3.0" in tags


def test_new_projects_upload_in_descending_downstream_fanout_order(
    train, monkeypatch: pytest.MonkeyPatch
) -> None:
    """High-fan-out new projects always acquire the upload slot ahead of leaves."""
    skip_unless_installed("python")
    root, registry, _spans = train
    # Add an alphabetically-first leaf so discovery order puts it ahead of base.
    _member(root, "aaa_leaf")
    sha = _squash(root, ("aaa_leaf", "base", "left", "right", "apex"))

    # Make aaa_leaf finish building before base so it reaches the gate first.
    def _staggered_build(package: Package, _root: Path, *, epoch: int = 0) -> Path:
        if package.directory.name == "base":
            time.sleep(0.08)
        dist = package.directory / "dist"
        dist.mkdir(exist_ok=True)
        wheel = package.name.replace("-", "_")
        (dist / f"{wheel}-0.3.0-py3-none-any.whl").touch()
        return dist

    upload_order: list[str] = []

    def _record_upload(package: Package, _root: Path, **kwargs: object) -> bool:
        upload_order.append(package.name)
        registry.serve(package.name, "0.3.0")
        return True

    monkeypatch.setattr("livery.workshop._lifecycle.build_release", _staggered_build)
    monkeypatch.setattr("livery.workshop._lifecycle.publish", _record_upload)
    publish_release(
        root, lambda _p: registry, ref=sha, probe_timeout=5, probe_poll=0.01
    )
    # base (fanout 3) -> left/right (fanout 1) -> aaa_leaf/apex (fanout 0).
    assert upload_order[0] == "livery-base"
    assert upload_order.index("livery-left") < upload_order.index("livery-aaa_leaf")
    assert upload_order.index("livery-right") < upload_order.index("livery-aaa_leaf")


def test_new_project_gate_unblocks_leaves_when_hub_fails_before_upload(
    train, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hub failing during build releases the gate so unrelated leaves still finish."""
    skip_unless_installed("python")
    root, registry, _spans = train
    _member(root, "aaa_leaf")
    sha = _squash(root, ("aaa_leaf", "base", "left"))

    def _hub_build_fails(package: Package, _root: Path, *, epoch: int = 0) -> Path:
        if package.directory.name == "base":
            time.sleep(0.05)
            raise Failed("base build exploded")
        dist = package.directory / "dist"
        dist.mkdir(exist_ok=True)
        wheel = package.name.replace("-", "_")
        (dist / f"{wheel}-0.3.0-py3-none-any.whl").touch()
        return dist

    def _serve_upload(package: Package, _root: Path, **kwargs: object) -> bool:
        registry.serve(package.name, "0.3.0")
        return True

    monkeypatch.setattr("livery.workshop._lifecycle.build_release", _hub_build_fails)
    monkeypatch.setattr("livery.workshop._lifecycle.publish", _serve_upload)
    with pytest.raises(Failed) as caught:
        publish_release(
            root, lambda _p: registry, ref=sha, probe_timeout=5, probe_poll=0.01
        )
    message = str(caught.value)
    assert "the wave stopped:" in message
    assert "packages/base: base build exploded" in message
    assert "packages/left:" in message
    assert "receipts already cut: packages/aaa_leaf" in message


def test_wave_collects_all_failed_members_and_reraises_unexpected_errors(
    train, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multiple Failed members summarize together; unexpected errors re-raise."""
    skip_unless_installed("python")
    root, registry, _spans = train
    sha = _squash(root, ("base", "left", "right", "apex"))

    def _both_legs_fail(package: Package, _root: Path, **kwargs: object) -> bool:
        name = package.directory.name
        if name in ("left", "right"):
            raise Failed(f"{name} upload refused")
        registry.serve(package.name, "0.3.0")
        return True

    monkeypatch.setattr("livery.workshop._lifecycle.publish", _both_legs_fail)
    with pytest.raises(Failed) as caught:
        publish_release(
            root, lambda _p: registry, ref=sha, probe_timeout=5, probe_poll=0.01
        )
    message = str(caught.value)
    assert "the wave stopped:" in message
    assert "packages/left: left upload refused" in message
    assert "packages/right: right upload refused" in message
    assert "packages/apex:" in message
    assert "receipts already cut: packages/base" in message

    # An unexpected RuntimeError is not swallowed into the Failed summary.
    def _unexpected_bug(package: Package, _root: Path, **kwargs: object) -> bool:
        if package.directory.name == "left":
            raise RuntimeError("unexpected uploader bug")
        registry.serve(package.name, "0.3.0")
        return True

    monkeypatch.setattr("livery.workshop._lifecycle.publish", _unexpected_bug)
    with pytest.raises(RuntimeError, match="unexpected uploader bug"):
        publish_release(
            root, lambda _p: registry, ref=sha, probe_timeout=5, probe_poll=0.01
        )


def test_concurrent_disjoint_release_waves_keep_legacy_fallback(
    train,
) -> None:
    """Disjoint release branches use conflict-free per-wave manifests and trailers."""
    import json

    from livery.workshop._graph import reaches_no_package
    from livery.workshop._publish import (
        MANIFESTS_DIR,
        format_manifest_trailer,
        release_manifest_path,
    )

    root, _registry, _spans = train
    path_a = release_manifest_path(("base",))
    path_b = release_manifest_path(("right",))
    assert path_a != path_b
    assert path_a.startswith(f"{MANIFESTS_DIR}/")
    assert path_b.startswith(f"{MANIFESTS_DIR}/")
    assert reaches_no_package(path_a)
    assert reaches_no_package(path_b)
    base_sha = git.head_sha(root)

    # Branch A prepares packages/base on its own per-wave manifest.
    _git(root, "checkout", "-b", "workflow/release/base", base_sha)
    payload_a = {
        "schema": 1,
        "mined-at": base_sha,
        "members": [{"dir": "base", "name": "livery-base", "version": "0.3.0"}],
    }
    target_a = root / path_a
    target_a.parent.mkdir(parents=True, exist_ok=True)
    target_a.write_text(json.dumps(payload_a) + "\n", encoding="utf-8")
    (root / "packages" / "base" / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [0.3.0]\n\n- wave a\n", encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(
        root,
        "commit",
        "-m",
        "chore(release): released livery-base v0.3.0",
        "-m",
        f"Changelog-At: {base_sha}\n{format_manifest_trailer(payload_a)}",
    )
    wave_a_branch_tip = git.head_sha(root)

    # Concurrent Branch B from the exact same base prepares packages/right.
    _git(root, "checkout", "-b", "workflow/release/right", base_sha)
    payload_b = {
        "schema": 1,
        "mined-at": base_sha,
        "members": [{"dir": "right", "name": "livery-right", "version": "0.3.0"}],
    }
    target_b = root / path_b
    target_b.parent.mkdir(parents=True, exist_ok=True)
    target_b.write_text(json.dumps(payload_b) + "\n", encoding="utf-8")
    (root / "packages" / "right" / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [0.3.0]\n\n- wave b\n", encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(
        root,
        "commit",
        "-m",
        "chore(release): released livery-right v0.3.0",
        "-m",
        f"Changelog-At: {base_sha}\n{format_manifest_trailer(payload_b)}",
    )

    # Merging Branch A then Branch B produces zero manifest merge conflicts.
    _git(root, "checkout", "main")
    _git(root, "merge", "--ff-only", wave_a_branch_tip)
    wave_a_sha = git.head_sha(root)
    _git(root, "merge", "--squash", "workflow/release/right")
    _git(
        root,
        "commit",
        "-m",
        "chore(release): released livery-right v0.3.0",
        "-m",
        f"Changelog-At: {base_sha}\n{format_manifest_trailer(payload_b)}",
    )
    wave_b_sha = git.head_sha(root)

    # Both waves remain independently discoverable by their own squash SHAs.
    assert [(p.member, v) for p, v in discover_release(root, wave_a_sha)] == [
        ("base", "0.3.0")
    ]
    assert [(p.member, v) for p, v in discover_release(root, wave_b_sha)] == [
        ("right", "0.3.0")
    ]

    # A normal non-release commit after Wave B is still refused as not a release squash.
    (root / "README.md").write_text("unrelated change\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-m", "docs: update readme")
    with pytest.raises(_FAILURES, match="not a release squash"):
        discover_release(root, git.head_sha(root))


def test_isolated_publish_handles_non_runtime_manifest_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tier-1 publish uploads collected archives and tags non-runtime packages."""
    import json

    from livery.workshop._packages import Package, runtime_manifest_version
    from livery.workshop._publish import (
        format_manifest_trailer,
        isolated_publish_release,
    )

    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "mathlib"
    pkg_dir.mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["cmake", "conan"]\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[registries.conan]]\nstore = "releases"\n',
        encoding="utf-8",
    )
    (pkg_dir / "workshop.toml").write_text('name = "acme-mathlib"\n', encoding="utf-8")
    (pkg_dir / "CMakeLists.txt").write_text("project(mathlib)\n", encoding="utf-8")
    (pkg_dir / "conanfile.py").write_text(
        'class MathlibConan:\n    name = "acme-mathlib"\n    version = "0.1.0"\n',
        encoding="utf-8",
    )
    (pkg_dir / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [0.1.0]\n\n- Added\n", encoding="utf-8"
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@acme.test")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "feat: seed mathlib")
    base_sha = git.head_sha(root)

    pkg = Package(
        directory=pkg_dir,
        path="packages/mathlib",
        name="acme-mathlib",
        depends=(),
        extensions=("cmake", "conan"),
    )
    assert runtime_manifest_version(pkg) == ""

    from livery.workshop._publish import release_manifest_path

    payload = {
        "schema": 1,
        "mined-at": base_sha,
        "members": [{"dir": "mathlib", "name": "acme-mathlib", "version": "0.1.0"}],
    }
    manifest_target = root / release_manifest_path(("mathlib",))
    manifest_target.parent.mkdir(parents=True, exist_ok=True)
    manifest_target.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(
        root,
        "commit",
        "-qm",
        "chore(release): released acme-mathlib v0.1.0",
        "-m",
        f"Changelog-At: {base_sha}\n{format_manifest_trailer(payload)}",
    )
    squash_sha = git.head_sha(root)

    # Prebuilt conan archive collected in dist/ with verified SHA-256 manifest.
    import hashlib

    dist_dir = pkg_dir / "dist"
    dist_dir.mkdir()
    archive = dist_dir / "acme-mathlib-0.1.0-macos-arm64.tgz"
    archive.write_bytes(b"conan-archive-bytes")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (root / "packages" / ".release-dists.json").write_text(
        json.dumps(
            {
                "ref": squash_sha,
                "members": {
                    "packages/mathlib": {
                        "name": "acme-mathlib",
                        "version": "0.1.0",
                        "files": {
                            "acme-mathlib-0.1.0-macos-arm64.tgz": digest,
                        },
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    from livery.forge.testing import FakeForge

    fake = FakeForge()
    fake.create_repo("acme", "ws")
    repository = fake.repository("acme", "ws")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.forge_repository", lambda _r: "acme/ws"
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _r: repository
    )
    uploaded: list[tuple[str, str, list[str]]] = []

    from livery.workshop._release_store import upload_release_assets as real_upload

    def _fake_upload(
        _root: Path,
        *,
        package: Package,
        version: str,
        files: list[Path],
        commit: str,
    ) -> bool:
        tag = f"{package.path}/v{version}"
        fake.create_tag("acme", "ws", tag)
        did = real_upload(
            _root,
            package=package,
            version=version,
            files=files,
            commit=commit,
        )
        uploaded.append((package.name, version, [f.name for f in files]))
        return did

    cut_tags: list[tuple[str, str]] = []

    def _fake_cut_tag(r: Path, tag: str, ref: str) -> None:
        if (tag, ref) in cut_tags:
            return
        cut_tags.append((tag, ref))
        _git(r, "tag", tag, ref)

    monkeypatch.setattr(
        "livery.workshop._release_store.upload_release_assets", _fake_upload
    )
    monkeypatch.setattr("livery.workshop._publish.cut_tag", _fake_cut_tag)
    receipts = isolated_publish_release(
        root, ref=squash_sha, probe_timeout=5, probe_poll=0.01
    )
    assert len(receipts) == 1
    assert receipts[0].package.name == "acme-mathlib"
    assert receipts[0].version == "0.1.0"
    assert receipts[0].published is True
    assert cut_tags == [("packages/mathlib/v0.1.0", squash_sha)]
    assert uploaded == [
        ("acme-mathlib", "0.1.0", ["acme-mathlib-0.1.0-macos-arm64.tgz"])
    ]


def test_isolated_publish_strips_ambient_uv_publish_token_and_isolates_registries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strip UV_PUBLISH_* and isolate tokens across registries and OIDC."""
    import hashlib
    import json

    from livery.workshop._packages import Package
    from livery.workshop._publish import (
        _uv_publish_dists,
        format_manifest_trailer,
        isolated_publish_wave,
        release_manifest_path,
    )

    # 1. _uv_publish_dists strips ambient UV_PUBLISH_* from child env.
    pkg_dir = tmp_path / "pkg"
    dist_dir = pkg_dir / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "acme-0.1.0-py3-none-any.whl").write_bytes(b"whl")
    pkg = Package(
        path="packages/acme",
        name="acme",
        directory=pkg_dir,
        extensions=("python",),
        depends=(),
        publish=True,
    )
    seen_envs: list[dict[str, str]] = []
    seen_cmds: list[list[str]] = []

    def _fake_run(
        cmd: list[str], *, env: dict[str, str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        seen_envs.append(dict(env))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with monkeypatch.context() as mp:
        mp.setenv("UV_PUBLISH_TOKEN", "ambient-secret")
        mp.setenv("UV_PUBLISH_USERNAME", "ambient-user")
        mp.setenv("UV_PUBLISH_PASSWORD", "ambient-pass")
        mp.setattr(subprocess, "run", _fake_run)
        assert (
            _uv_publish_dists(
                pkg, index_url="https://idx.example/upload", token="", oidc=True
            )
            is True
        )
    assert "UV_PUBLISH_TOKEN" not in seen_envs[-1]
    assert "UV_PUBLISH_USERNAME" not in seen_envs[-1]
    assert "UV_PUBLISH_PASSWORD" not in seen_envs[-1]
    assert "--trusted-publishing" in seen_cmds[-1]
    assert "--token" not in seen_cmds[-1]

    # 2. Multi-registry and oidc=true targets never inherit ambient UV_PUBLISH_TOKEN.
    def _make_release_repo(name: str, registries_toml: str) -> tuple[Path, str]:
        repo = tmp_path / name
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")
        (repo / "workshop.toml").write_text(
            "[workspace]\nextensions = []\n\n"
            '[forge]\nkind = "github"\nowner = "acme"\n\n' + registries_toml,
            encoding="utf-8",
        )
        member = repo / "packages" / "demo"
        (member / "src" / "demo").mkdir(parents=True)
        (member / "workshop.toml").write_text('name = "acme-demo"\n', encoding="utf-8")
        (member / "pyproject.toml").write_text(
            '[project]\nname = "acme-demo"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        (member / "src" / "demo" / "__init__.py").write_text(
            '__version__ = "0.1.0"\n', encoding="utf-8"
        )
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "feat: seed demo")
        base_sha = git.head_sha(repo)
        payload = {
            "schema": 1,
            "mined-at": base_sha,
            "members": [{"dir": "demo", "name": "acme-demo", "version": "0.1.0"}],
        }
        mpath = repo / release_manifest_path(("demo",))
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(
            repo,
            "commit",
            "-qm",
            "chore(release): released acme-demo v0.1.0",
            "-m",
            f"Changelog-At: {base_sha}\n{format_manifest_trailer(payload)}",
        )
        sha = git.head_sha(repo)
        d = member / "dist"
        d.mkdir()
        whl = d / "acme_demo-0.1.0-py3-none-any.whl"
        whl.write_bytes(b"wheel-bytes")
        digest = hashlib.sha256(whl.read_bytes()).hexdigest()
        (repo / "packages" / ".release-dists.json").write_text(
            json.dumps(
                {
                    "ref": sha,
                    "members": {
                        "packages/demo": {
                            "name": "acme-demo",
                            "version": "0.1.0",
                            "files": {whl.name: digest},
                        }
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return repo, sha

    # 2a. Two HTTP registries: ambient token must not overwrite either target.
    multi_root, multi_sha = _make_release_repo(
        "multi-reg",
        '[[registries.python]]\nurl = "https://one.example/simple"\n'
        'publish = "https://one.example/upload"\n\n'
        '[[registries.python]]\nurl = "https://two.example/simple"\n'
        'publish = "https://two.example/upload"\ntoken-env = "SECOND_TOK"\n',
    )
    monkeypatch.setenv("SECOND_TOK", "second-secret")
    monkeypatch.setattr("livery.workshop._publish.cut_tag", lambda *_a, **_k: None)
    uploads: list[tuple[str, str]] = []

    class _InstantReg:
        def versions(self, name: str) -> tuple[str, ...]:
            del name
            return ("0.1.0",) if uploads else ()

    reg = _InstantReg()

    def _record_upload(_pkg: Package, url: str, tok: str) -> bool:
        uploads.append((url, tok))
        return True

    isolated_publish_wave(
        multi_root,
        ref=multi_sha,
        token="ambient-pypi-token",
        registry_for=lambda _p: reg,
        uploader=_record_upload,
        probe_poll=0.01,
    )
    assert uploads == [
        ("https://one.example/upload", ""),
        ("https://two.example/upload", "second-secret"),
    ]

    # 2b. Single oidc = true target must never receive ambient UV_PUBLISH_TOKEN.
    oidc_root, oidc_sha = _make_release_repo(
        "oidc-reg",
        '[[registries.python]]\nurl = "https://pypi.org/simple"\n'
        'publish = "https://upload.pypi.org/legacy/"\noidc = true\n',
    )
    uploads.clear()
    isolated_publish_wave(
        oidc_root,
        ref=oidc_sha,
        token="ambient-pypi-token",
        registry_for=lambda _p: reg,
        uploader=_record_upload,
        probe_poll=0.01,
    )
    assert uploads == [("https://upload.pypi.org/legacy/", "")]


def test_isolated_publish_defers_workflow_tag_refusal_and_receipts_only_verifies_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defer workflow-diff tag refusal to receipts; verify index before tagging."""
    import hashlib
    import json

    from livery.forge.testing import FakeForge
    from livery.workshop import _publish_entry
    from livery.workshop._publish import (
        _WorkflowTagPushRefused,
        format_manifest_trailer,
        isolated_publish_wave,
        release_manifest_path,
    )

    fake_forge = FakeForge()
    fake_forge.create_repo("acme", "demo", private=False, description="demo")
    fake_repo = fake_forge.repository("acme", "demo")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _r: fake_repo
    )
    monkeypatch.setattr(
        "livery.workshop._tokens.forge_token", lambda *_a, **_k: ("tok", "env")
    )

    repo = tmp_path / "ws"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[[registries.python]]\nurl = "https://pypi.org/simple"\n'
        'publish = "https://upload.pypi.org/legacy/"\n\n'
        '[[registries.python]]\nstore = "releases"\n',
        encoding="utf-8",
    )
    member = repo / "packages" / "demo"
    (member / "src" / "demo").mkdir(parents=True)
    (member / "workshop.toml").write_text('name = "acme-demo"\n', encoding="utf-8")
    (member / "pyproject.toml").write_text(
        '[project]\nname = "acme-demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (member / "src" / "demo" / "__init__.py").write_text(
        '__version__ = "0.1.0"\n', encoding="utf-8"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "feat: seed demo")
    base_sha = git.head_sha(repo)
    payload = {
        "schema": 1,
        "mined-at": base_sha,
        "members": [{"dir": "demo", "name": "acme-demo", "version": "0.1.0"}],
    }
    mpath = repo / release_manifest_path(("demo",))
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "commit",
        "-qm",
        "chore(release): released acme-demo v0.1.0",
        "-m",
        f"Changelog-At: {base_sha}\n{format_manifest_trailer(payload)}",
    )
    sha = git.head_sha(repo)

    dist_dir = member / "dist"
    dist_dir.mkdir()
    whl = dist_dir / "acme_demo-0.1.0-py3-none-any.whl"
    whl.write_bytes(b"wheel-bytes")
    digest = hashlib.sha256(whl.read_bytes()).hexdigest()
    (repo / "packages" / ".release-dists.json").write_text(
        json.dumps(
            {
                "ref": sha,
                "members": {
                    "packages/demo": {
                        "name": "acme-demo",
                        "version": "0.1.0",
                        "files": {whl.name: digest},
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    served_versions: set[str] = set()
    release_uploads: list[tuple[str, str, list[str]]] = []

    class _FakeIndex:
        def versions(self, name: str) -> tuple[str, ...]:
            del name
            return tuple(sorted(served_versions))

    def _fake_upload_release(
        _root: Path,
        *,
        package: Package,
        version: str,
        files: list[Path],
        commit: str,
    ) -> bool:
        del commit
        release_uploads.append((package.name, version, [f.name for f in files]))
        return True

    def _refuse_workflow_tag(_root: Path, tag: str, ref: str) -> None:
        raise _WorkflowTagPushRefused(
            tag, ref, "refusing to allow a GitHub App to create or update workflow"
        )

    monkeypatch.setattr(
        "livery.workshop._release_store.upload_release_assets", _fake_upload_release
    )
    monkeypatch.setattr("livery.workshop._publish.cut_tag", _refuse_workflow_tag)

    # 1. Publish job defers workflow-diff tag push refusal when enabled.
    def _upload_http(_pkg: Package, _url: str, _tok: str) -> bool:
        served_versions.add("0.1.0")
        return True

    outcome = isolated_publish_wave(
        repo,
        ref=sha,
        registry_for=lambda _p: _FakeIndex(),
        uploader=_upload_http,
        probe_poll=0.01,
        defer_workflow_tag_refusal=True,
    )
    assert outcome.deferred_receipts == ("packages/demo/v0.1.0",)

    # 1b. _publish_entry.main writes pending_receipts=true to GITHUB_OUTPUT.
    gh_out = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    monkeypatch.setenv("TARGET_REF", sha)
    monkeypatch.delenv("WORKSHOP_INPUT_REF", raising=False)
    monkeypatch.setattr(
        "livery.workshop._publish_entry.isolated_publish_wave",
        lambda *_a, **_k: outcome,
    )
    assert _publish_entry.main(["--root", str(repo)]) == 0
    assert "pending_receipts=true\n" in gh_out.read_text("utf-8")

    # 1c. WORKSHOP_INPUT_REF takes precedence when TARGET_REF is absent.
    seen_refs: list[str] = []

    def _capture_wave(*_a: object, **kwargs: object) -> object:
        seen_refs.append(str(kwargs.get("ref", "")))
        return outcome

    monkeypatch.delenv("TARGET_REF", raising=False)
    monkeypatch.setenv("WORKSHOP_INPUT_REF", sha)
    monkeypatch.setattr(
        "livery.workshop._publish_entry.isolated_publish_wave",
        _capture_wave,
    )
    assert _publish_entry.main(["--root", str(repo)]) == 0
    assert seen_refs == [sha]

    # 2. --receipts-only refuses if the package is not yet served on the HTTP index.
    served_versions.clear()
    cut_tags: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "livery.workshop._publish.cut_tag",
        lambda _r, tag, ref: cut_tags.append((tag, ref)),
    )
    with pytest.raises(Failed, match="not served on the index yet"):
        isolated_publish_wave(
            repo,
            ref=sha,
            registry_for=lambda _p: _FakeIndex(),
            receipts_only=True,
        )
    assert cut_tags == []

    # 3. Once served on the index, --receipts-only tags and uploads assets.
    served_versions.add("0.1.0")
    release_uploads.clear()
    receipts_outcome = isolated_publish_wave(
        repo,
        ref=sha,
        registry_for=lambda _p: _FakeIndex(),
        receipts_only=True,
    )
    assert cut_tags == [("packages/demo/v0.1.0", sha)]
    assert release_uploads == [("acme-demo", "0.1.0", [whl.name])]
    assert receipts_outcome.deferred_receipts == ()

    # 4. If receipts also lacks workflows scope, fail with local recovery commands.
    monkeypatch.setattr("livery.workshop._publish.cut_tag", _refuse_workflow_tag)
    with pytest.raises(Failed, match=r"git tag -a packages/demo/v0\.1\.0"):
        isolated_publish_wave(
            repo,
            ref=sha,
            registry_for=lambda _p: _FakeIndex(),
            receipts_only=True,
        )


def test_isolated_publish_wave_supports_ecosystem_open_isolated_publisher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``isolated_publish_wave`` routes custom ecosystems via ``ISOLATED_PUBLISH``."""
    import hashlib
    import json
    from typing import Any

    from livery.footman import fail
    from livery.workshop._publish import (
        format_manifest_trailer,
        isolated_publish_wave,
        release_manifest_path,
    )
    from livery.workshop._registries import RegistryKindSpec, register_registry_kind

    register_registry_kind(
        RegistryKindSpec(
            kind="hex",
            protocol="hex",
            credential_var="HEX_API_TOKEN",
            ecosystem_read="https://repo.hex.pm/",
            ecosystem_publish="https://hex.pm",
        )
    )

    repo = tmp_path / "ws"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n\n"
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[[registries.hex]]\nurl = "https://one.hex.example/"\n'
        'publish = "https://one.hex.example/api"\ntoken-env = "HEX_ONE_TOK"\n'
        '[[registries.hex]]\nurl = "https://two.hex.example/"\n'
        'publish = "https://two.hex.example/api"\ntoken-env = "HEX_TWO_TOK"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HEX_ONE_TOK", "tok-one")
    monkeypatch.setenv("HEX_TWO_TOK", "tok-two")

    pub_pkg = repo / "packages" / "pub_mod"
    priv_pkg = repo / "packages" / "priv_mod"
    pub_pkg.mkdir(parents=True)
    priv_pkg.mkdir(parents=True)
    (pub_pkg / "workshop.toml").write_text('name = "acme-pub"\n', encoding="utf-8")
    (priv_pkg / "workshop.toml").write_text('name = "acme-priv"\n', encoding="utf-8")
    from dataclasses import replace as _replace

    from livery.workshop import _packages as packages_mod

    orig_discover = packages_mod.discover_packages
    monkeypatch.setattr(
        packages_mod,
        "discover_packages",
        lambda ws: tuple(
            _replace(pkg, extensions=("hex",))
            if pkg.path in {"packages/pub_mod", "packages/priv_mod"}
            else pkg
            for pkg in orig_discover(ws)
        ),
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "feat: seed hex")
    base_sha = git.head_sha(repo)

    payload = {
        "schema": 1,
        "mined-at": base_sha,
        "members": [
            {"dir": "pub_mod", "name": "acme-pub", "version": "0.1.0"},
            {"dir": "priv_mod", "name": "acme-priv", "version": "0.1.0"},
        ],
    }
    mpath = repo / release_manifest_path(("pub_mod", "priv_mod"))
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "commit",
        "-qm",
        "chore(release): released acme-pub v0.1.0",
        "-m",
        f"Changelog-At: {base_sha}\n{format_manifest_trailer(payload)}",
    )
    sha = git.head_sha(repo)

    dist_dir = pub_pkg / "dist"
    dist_dir.mkdir()
    tarball = dist_dir / "acme-pub-0.1.0.tar"
    tarball.write_bytes(b"hex-tarball")
    good_digest = hashlib.sha256(b"hex-tarball").hexdigest()

    # 1. Pre-upload SHA-256 mismatch refuses before any validate_wave or upload.
    (repo / "packages" / ".release-dists.json").write_text(
        json.dumps(
            {
                "ref": sha,
                "members": {
                    "packages/pub_mod": {
                        "name": "acme-pub",
                        "version": "0.1.0",
                        "files": {tarball.name: "0" * 64},
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    served_by_target: dict[str, set[str]] = {
        "https://one.hex.example/": set(),
        "https://two.hex.example/": set(),
    }
    uploads: list[tuple[str, str, str]] = []
    pre_wave_blocked = {"flag": False}

    class _HexProbe:
        def __init__(self, url: str) -> None:
            self._url = url

        def versions(self, name: str) -> tuple[str, ...]:
            del name
            return tuple(sorted(served_by_target[self._url]))

    from livery.workshop._release_store import CompositeRegistry

    class _HexPublisher:
        ecosystem = "hex"

        def is_publishable(self, package: Any) -> bool:
            return bool(package.name != "acme-priv")

        def registry_for(
            self, _root: Path, _package: Any, targets: tuple[Any, ...]
        ) -> Any:
            return CompositeRegistry([_HexProbe(t.url) for t in targets])

        def validate_wave(
            self,
            _root: Path,
            packages: tuple[Any, ...],
            _targets: tuple[Any, ...],
            _manifest: Any,
        ) -> None:
            if pre_wave_blocked["flag"]:
                fail(f"pre-wave bootstrap required for {packages[0].name}")

        def upload(
            self,
            package: Any,
            _root: Path,
            *,
            version: str,
            target: Any,
        ) -> bool:
            uploads.append((package.name, target.publish_url, target.token))
            served_by_target[target.url].add(version)
            return True

    publisher = _HexPublisher()
    monkeypatch.setattr(
        "livery.workshop._publish._isolated_publisher", lambda _pkg: publisher
    )
    monkeypatch.setattr("livery.workshop._publish.cut_tag", lambda *_a, **_k: None)

    with pytest.raises(Failed, match="digest mismatch"):
        isolated_publish_wave(repo, ref=sha, probe_poll=0.01)
    assert uploads == []

    # Fix digest, then verify pre-wave validation refuses before any upload.
    (repo / "packages" / ".release-dists.json").write_text(
        json.dumps(
            {
                "ref": sha,
                "members": {
                    "packages/pub_mod": {
                        "name": "acme-pub",
                        "version": "0.1.0",
                        "files": {tarball.name: good_digest},
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    pre_wave_blocked["flag"] = True
    with pytest.raises(Failed, match="pre-wave bootstrap required for acme-pub"):
        isolated_publish_wave(repo, ref=sha, probe_poll=0.01)
    assert uploads == []

    # 3. Happy path: uploads publishable crate to both targets and skips private one.
    pre_wave_blocked["flag"] = False
    outcome = isolated_publish_wave(repo, ref=sha, probe_poll=0.01)
    assert uploads == [
        ("acme-pub", "https://one.hex.example/api", "tok-one"),
        ("acme-pub", "https://two.hex.example/api", "tok-two"),
    ]
    by_name = {r.package.name: r for r in outcome.receipts}
    assert by_name["acme-pub"].published is True
    assert by_name["acme-priv"].published is False


def test_tier1_unjudged_contractless_and_dual_manifest_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tier-1 publish handles unmounted contractless members and dist-bearing skips."""
    import hashlib
    import json
    from types import SimpleNamespace
    from typing import Any

    from livery.forge.testing import FakeForge
    from livery.workshop import _forge_lane, _publish
    from livery.workshop._contract import unjudged
    from livery.workshop._publish import (
        _read_manifest_entries,
        _resolve_unjudged_member_dir,
        dist_manifest_path,
        isolated_publish_wave,
        verify_release,
    )

    assert _read_manifest_entries("{bad") is None
    assert _resolve_unjudged_member_dir(tmp_path, "/") is None
    assert _resolve_unjudged_member_dir(tmp_path, "missing") is None

    bare = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    git.run(tmp_path, "init", "--bare", "-q", str(bare))
    git.run(tmp_path, "clone", "-q", str(bare), str(repo))
    git.run(repo, "checkout", "-q", "-b", "main")
    git.run(repo, "config", "user.name", "Test")
    git.run(repo, "config", "user.email", "test@example.invalid")
    git.run(repo, "config", "commit.gpgsign", "false")
    git.run(repo, "config", "tag.gpgsign", "false")

    (repo / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["unmounted-ext"]\n'
        'package-roots = ["packages", "libs"]\n'
        '[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    # 1. Contractless member under packages/ (no workshop.toml, no pyproject.toml)
    native = repo / "packages" / "native-lib"
    native.mkdir(parents=True)
    (native / "recipe.txt").write_text("name = acme-native\n", encoding="utf-8")
    # 2. Contractless member under custom package root libs/
    custom = repo / "libs" / "custom-lib"
    custom.mkdir(parents=True)
    (custom / "recipe.txt").write_text("name = acme-custom\n", encoding="utf-8")
    # 3. Contracted member with empty name (manifest supplies stated_name)
    nameless = repo / "packages" / "nameless"
    nameless.mkdir(parents=True)
    (nameless / "workshop.toml").write_text(
        "[release]\npublish = true\n", encoding="utf-8"
    )
    # 4. Dual-manifest member: Tier-1 publisher skips, yet dist/ holds artifacts
    dual = repo / "packages" / "dual"
    dual.mkdir(parents=True)
    (dual / "workshop.toml").write_text('name = "acme-dual"\n', encoding="utf-8")

    git.run(repo, "add", "-A")
    git.run(repo, "commit", "-q", "-m", "chore: base")
    base_sha = git.head_sha(repo)

    manifest_path = repo / ".release-manifests" / "wave.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(
        json.dumps(
            {
                "members": [
                    {
                        "dir": "native-lib",
                        "name": "acme-native",
                        "version": "0.1.0",
                    },
                    {
                        "dir": "libs/custom-lib",
                        "name": "acme-custom",
                        "version": "0.1.0",
                    },
                    {
                        "dir": "nameless",
                        "name": "acme-nameless",
                        "version": "0.1.0",
                    },
                    {
                        "dir": "dual",
                        "name": "acme-dual",
                        "version": "0.1.0",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    git.run(repo, "add", "-A")
    git.run(
        repo, "commit", "-q", "-m", f"chore(release): wave\n\nChangelog-At: {base_sha}"
    )
    sha = git.head_sha(repo)
    git.run(repo, "push", "-q", "-u", "origin", "main")

    # Prebuilt artifacts for native-lib and dual
    dists_members: dict[str, Any] = {}
    for rel, pkg_name, fname in (
        ("packages/native-lib", "acme-native", "acme_native-0.1.0.tgz"),
        ("packages/dual", "acme-dual", "acme_dual-0.1.0.tgz"),
    ):
        dist = repo / rel / "dist"
        dist.mkdir(parents=True)
        blob = f"{pkg_name}-bytes".encode()
        (dist / fname).write_bytes(blob)
        dists_members[rel] = {
            "name": pkg_name,
            "version": "0.1.0",
            "files": {fname: hashlib.sha256(blob).hexdigest()},
        }
    manifest_out = repo / dist_manifest_path(repo)
    manifest_out.parent.mkdir(parents=True, exist_ok=True)
    manifest_out.write_text(
        json.dumps({"ref": sha, "members": dists_members}),
        encoding="utf-8",
    )

    class _DualSkipPublisher:
        ecosystem = "hex"

        def is_publishable(self, package: Any) -> bool:
            return bool(package.name != "acme-dual")

        def validate_wave(self, *_a: Any, **_k: Any) -> None:
            return None

        def registry_for(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(versions=lambda _n: ())

        def upload(self, *_a: Any, **_k: Any) -> bool:
            return False

    fake = FakeForge()
    fake.create_repo("acme", "ws", private=True, description="ws")
    fake_repo = fake.repository("acme", "ws")
    monkeypatch.setattr(_forge_lane, "this_repository", lambda _r: fake_repo)
    monkeypatch.setattr(_forge_lane, "this_forge", lambda _r: fake)
    monkeypatch.setattr(
        _publish,
        "_isolated_publisher",
        lambda pkg: _DualSkipPublisher() if pkg.name == "acme-dual" else None,
    )
    monkeypatch.setattr(
        _publish,
        "cut_tag",
        lambda _r, tag, _ref: fake.create_tag("acme", "ws", tag),
    )

    with unjudged(live=True):
        assert _resolve_unjudged_member_dir(repo, "native-lib") == (
            native,
            "packages/native-lib",
        )
        assert _resolve_unjudged_member_dir(repo, "libs/custom-lib") == (
            custom,
            "libs/custom-lib",
        )
        found = discover_release(repo, sha)
        assert {p.name for p, _v in found} == {
            "acme-native",
            "acme-custom",
            "acme-nameless",
            "acme-dual",
        }
        plan = verify_release(repo, "packages/native-lib/v0.1.0", isolated=True)
        assert plan.package.path == "packages/native-lib"
        with pytest.raises(Failed, match="not a workspace package"):
            verify_release(repo, "packages/absent-lib/v0.1.0", isolated=True)

    outcome = isolated_publish_wave(repo, ref=sha, probe_poll=0.01)
    by_name = {r.package.name: r for r in outcome.receipts}
    assert by_name["acme-native"].published is True
    assert by_name["acme-dual"].published is True
    assert by_name["acme-custom"].published is False
    assert by_name["acme-nameless"].published is False
    assert "acme_native-0.1.0.tgz" in {
        a.name for a in fake_repo.release.assets("packages/native-lib/v0.1.0")
    }
    assert "acme_dual-0.1.0.tgz" in {
        a.name for a in fake_repo.release.assets("packages/dual/v0.1.0")
    }


def test_manifest_paths_in_commit_reads_two_parent_merge_commit(
    tmp_path: Path,
) -> None:
    """GitLab's default 2-parent merge commit still exposes .release-manifests/."""
    from livery.workshop._publish import manifest_paths_in_commit

    repo = tmp_path / "merge-repo"
    repo.mkdir()
    git.run(repo, "init", "-b", "main")
    git.run(repo, "config", "user.email", "t@example.com")
    git.run(repo, "config", "user.name", "Test")
    git.run(repo, "config", "commit.gpgsign", "false")
    (repo / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    git.run(repo, "add", "-A")
    git.run(repo, "commit", "-q", "-m", "base")

    git.run(repo, "checkout", "-q", "-b", "rel")
    manifest = repo / ".release-manifests" / "wave.json"
    manifest.parent.mkdir()
    manifest.write_text('{"members": []}\n', encoding="utf-8")
    git.run(repo, "add", "-A")
    git.run(repo, "commit", "-q", "-m", "release")

    git.run(repo, "checkout", "-q", "main")
    git.run(repo, "merge", "--no-ff", "-q", "rel", "-m", "merge release")
    merge_sha = git.head_sha(repo)

    assert manifest_paths_in_commit(repo, merge_sha) == (
        ".release-manifests/wave.json",
    )


def test_tier1_isolated_publish_discovers_transitive_ecosystem_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tier-1 publish discovers installed ecosystem extensions via wrapper roots."""
    import hashlib
    import json

    from livery.workshop import _extensions
    from livery.workshop._contract import unjudged
    from livery.workshop._packages import _root_declared_manifests
    from livery.workshop._publish import dist_manifest_path, isolated_publish_wave

    monkeypatch.setenv(
        _extensions.HIDDEN_DISTS_VARIABLE,
        "livery-extensions-clippy,livery-extensions-nextest,livery-extensions-rustfmt",
    )
    if not _extensions.ships_declaration("rust"):
        pytest.skip("livery-extensions-rust not installed")
    assert not _extensions.ships_declaration("clippy")

    from livery.extensions.rust import _cargo_registry
    from livery.extensions.rust import _publish as rust_publish

    bare = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    git.run(tmp_path, "init", "--bare", "-q", str(bare))
    git.run(tmp_path, "clone", "-q", str(bare), str(repo))
    git.run(repo, "checkout", "-q", "-b", "main")
    git.run(repo, "config", "user.name", "Test")
    git.run(repo, "config", "user.email", "test@example.invalid")
    git.run(repo, "config", "commit.gpgsign", "false")
    git.run(repo, "config", "tag.gpgsign", "false")

    (repo / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["clippy"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[[registries.cargo]]\nurl = "https://index.crates.example/"\n'
        'publish = "https://crates.example"\ntoken-env = "TEST_CARGO_TOKEN"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_CARGO_TOKEN", "cargo-tok")

    crate_dir = repo / "packages" / "rust" / "cbor"
    (crate_dir / "src").mkdir(parents=True)
    (crate_dir / "Cargo.toml").write_text(
        '[package]\nname = "acme-cbor"\nversion = "0.1.0"\n'
        'edition = "2024"\ndescription = "test"\n',
        encoding="utf-8",
    )
    (crate_dir / "src" / "lib.rs").write_text("pub fn f() {}\n", encoding="utf-8")
    (crate_dir / "workshop.toml").write_text("[tests]\nreads = []\n", encoding="utf-8")

    git.run(repo, "add", "-A")
    git.run(repo, "commit", "-q", "-m", "feat: add crate")
    base_sha = git.head_sha(repo)

    manifest_path = repo / ".release-manifests" / "wave.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(
        json.dumps(
            {
                "members": [
                    {
                        "dir": "rust/cbor",
                        "name": "acme-cbor",
                        "version": "0.1.0",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    git.run(repo, "add", "-A")
    git.run(
        repo,
        "commit",
        "-q",
        "-m",
        f"chore(release): released acme-cbor v0.1.0\n\nChangelog-At: {base_sha}",
    )
    sha = git.head_sha(repo)
    git.run(repo, "push", "-q", "-u", "origin", "main")
    git.run(repo, "tag", "-a", "packages/rust/cbor/v0.1.0", sha, "-m", "v0.1.0")
    git.run(repo, "push", "-q", "origin", "packages/rust/cbor/v0.1.0")

    dist_dir = crate_dir / "dist"
    dist_dir.mkdir()
    crate_bytes = b"crate-tarball"
    meta_bytes = b'{"name":"acme-cbor","vers":"0.1.0"}'
    crate_file = dist_dir / "acme-cbor-0.1.0.crate"
    meta_file = dist_dir / "acme-cbor-0.1.0.cargo-publish.json"
    crate_file.write_bytes(crate_bytes)
    meta_file.write_bytes(meta_bytes)
    dists_manifest = repo / dist_manifest_path(repo)
    dists_manifest.parent.mkdir(parents=True, exist_ok=True)
    dists_manifest.write_text(
        json.dumps(
            {
                "ref": sha,
                "members": {
                    "packages/rust/cbor": {
                        "name": "acme-cbor",
                        "version": "0.1.0",
                        "files": {
                            crate_file.name: hashlib.sha256(crate_bytes).hexdigest(),
                            meta_file.name: hashlib.sha256(meta_bytes).hexdigest(),
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    with unjudged(live=True):
        assert "Cargo.toml" in _root_declared_manifests(repo)
        discovered = discover_packages(repo)
        assert len(discovered) == 1
        assert discovered[0].path == "packages/rust/cbor"
        assert discovered[0].extensions == ("rust",)
        assert discovered[0].name == "acme-cbor"

    uploads: list[tuple[str, str]] = []

    def _fake_versions(
        self: _cargo_registry.CargoSparseRegistry, name: str
    ) -> tuple[str, ...]:
        del self, name
        return ("0.1.0",) if uploads else ()

    def _fake_put(
        publish_url: str,
        *,
        metadata_bytes: bytes,
        crate_bytes: bytes,
        token: str,
        package_name: str,
    ) -> bool:
        del metadata_bytes, crate_bytes, token
        uploads.append((package_name, publish_url))
        return True

    monkeypatch.setattr(_cargo_registry.CargoSparseRegistry, "versions", _fake_versions)
    monkeypatch.setattr(rust_publish, "put_crate_new", _fake_put)

    outcome = isolated_publish_wave(repo, ref=sha, probe_poll=0.01)
    assert uploads == [("acme-cbor", "https://crates.example")]
    assert len(outcome.receipts) == 1
    assert outcome.receipts[0].published is True
