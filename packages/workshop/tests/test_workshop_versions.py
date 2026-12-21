"""The next version, derived from the commits.

Each scenario builds a throwaway repository with one member, its
receipt tags and its commits, then asks the base's derivation. The
scenarios are the version rules: footman's practice, before 1.0 a
feature bumps the minor and a break rides along, after 1.0 a break
bumps the major.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery.workshop._packages import discover_packages
from livery.workshop._versions import (
    bump,
    derive_version,
    semver_caret_ceiling,
    within_semver_caret,
)

#: (name, baseline, [(tag before this commit or "", subject, body, path)], expected)
Step = tuple[str, str, str, str]
SCENARIOS: list[tuple[str, str, list[Step], str]] = [
    (
        "no tag yet: explicit baseline",
        "0.2.0",
        [("", "feat: start", "", "member")],
        "0.2.0",
    ),
    ("no tag and no baseline: 0.1.0", "", [("", "feat: start", "", "member")], "0.1.0"),
    (
        "tagged with nothing since: unchanged",
        "",
        [("", "feat: start", "", "member"), ("0.3.1", "", "", "")],
        "0.3.1",
    ),
    (
        "a commit outside the member: unchanged",
        "",
        [("0.3.1", "feat: start", "", "member"), ("", "feat: elsewhere", "", "other")],
        "0.3.1",
    ),
    (
        "a release commit alone: unchanged",
        "",
        [
            ("0.3.1", "feat: start", "", "member"),
            ("", "chore(release): x", "", "member"),
        ],
        "0.3.1",
    ),
    (
        "an unconventional subject: a patch",
        "",
        [("0.3.1", "feat: start", "", "member"), ("", "tidy things", "", "member")],
        "0.3.2",
    ),
    (
        "a fix before 1.0: a patch",
        "",
        [("0.3.1", "feat: start", "", "member"), ("", "fix: x", "", "member")],
        "0.3.2",
    ),
    (
        "a feature before 1.0: a patch",
        "",
        [("0.3.1", "feat(x): y", "", "member"), ("", "feat(x): z", "", "member")],
        "0.3.2",
    ),
    (
        "a break before 1.0: a minor",
        "",
        [("0.3.1", "feat: start", "", "member"), ("", "fix!: y", "", "member")],
        "0.4.0",
    ),
    (
        "a breaking footer before 1.0: a minor",
        "",
        [
            ("0.3.1", "feat: start", "", "member"),
            ("", "feat: y", "BREAKING CHANGE: incompatible API", "member"),
        ],
        "0.4.0",
    ),
    (
        "a fix after 1.0: a patch",
        "",
        [("1.2.3", "feat: start", "", "member"), ("", "fix: x", "", "member")],
        "1.2.4",
    ),
    (
        "a feature after 1.0: a minor",
        "",
        [("1.2.3", "feat: start", "", "member"), ("", "feat: x", "", "member")],
        "1.3.0",
    ),
    (
        "a break after 1.0: a major",
        "",
        [("1.2.3", "feat: start", "", "member"), ("", "refactor!: x", "", "member")],
        "2.0.0",
    ),
    (
        "a breaking footer after 1.0: a major",
        "",
        [
            ("1.2.3", "feat: start", "", "member"),
            ("", "fix: x", "BREAKING CHANGE: the flag went", "member"),
        ],
        "2.0.0",
    ),
    (
        "the strongest commit decides",
        "",
        [
            ("0.3.1", "feat: start", "", "member"),
            ("", "fix: a", "", "member"),
            ("", "feat!: b", "", "member"),
            ("", "docs: c", "", "member"),
        ],
        "0.4.0",
    ),
]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _repository(tmp_path: Path, baseline: str, steps: list[Step]) -> Path:
    root = tmp_path / "repo"
    member = root / "packages" / "member"
    member.mkdir(parents=True)
    other = root / "packages" / "other"
    other.mkdir(parents=True)
    (other / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "livery-other"\n', encoding="utf-8"
    )
    for name, directory in (("member", member), ("other", other)):
        (directory / "pyproject.toml").write_text(
            f'[project]\nname = "livery-{name}"\nversion = "0.0.0"\n',
            encoding="utf-8",
        )
    (root / "workshop.toml").write_text("[workspace]\n", encoding="utf-8")
    release = f'\n[release]\nbaseline = "{baseline}"\n' if baseline else ""
    (member / "workshop.toml").write_text(
        f'extensions = ["python"]\nname = "livery-member"\n{release}', encoding="utf-8"
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "commit.gpgsign", "false")
    for index, (tag, subject, body, where) in enumerate(steps):
        if subject:
            changed = root / "packages" / where / f"file{index}.txt"
            changed.write_text(str(index), encoding="utf-8")
            _git(root, "add", "-A")
            message = subject + (f"\n\n{body}" if body else "")
            _git(root, "commit", "-q", "-m", message)
        if tag:
            _git(root, "tag", f"packages/member/v{tag}")
    return root


@pytest.mark.parametrize(
    ("baseline", "steps", "expected"),
    [pytest.param(b, s, e, id=name) for name, b, s, e in SCENARIOS],
)
def test_the_derivation_follows_the_version_rules(
    tmp_path: Path, baseline: str, steps: list[Step], expected: str
) -> None:
    root = _repository(tmp_path, baseline, steps)
    (package,) = (p for p in discover_packages(root) if p.directory.name == "member")
    assert derive_version(root, package) == expected


def test_a_version_that_is_not_semver_refuses() -> None:
    with pytest.raises(ValueError):
        bump("1.2", [("fix: x", "")])
    with pytest.raises(ValueError):
        semver_caret_ceiling("1.2")
    with pytest.raises(ValueError):
        semver_caret_ceiling("0.1.x")
    assert not within_semver_caret("bad", "0.1.0")
    assert not within_semver_caret("0.1.0", "bad")


def test_semver_caret_ceiling_and_within_semver_caret() -> None:
    assert semver_caret_ceiling("0.0.0") == "0.0.1"
    assert semver_caret_ceiling("0.0.3") == "0.0.4"
    assert semver_caret_ceiling("0.3.1") == "0.4.0"
    assert semver_caret_ceiling("0.3.1.dev5") == "0.4.0"
    assert semver_caret_ceiling("1.2.3") == "2.0.0"

    assert within_semver_caret("0.3.1", "0.3.1")
    assert within_semver_caret("0.3.9", "0.3.1")
    assert not within_semver_caret("0.3.0", "0.3.1")
    assert not within_semver_caret("0.4.0", "0.3.1")
    assert within_semver_caret("1.9.0", "1.2.0")
    assert not within_semver_caret("2.0.0", "1.2.0")
    assert within_semver_caret("0.0.2", "0.0.2")
    assert not within_semver_caret("0.0.3", "0.0.2")


def test_a_given_receipt_skips_reading_the_tags(tmp_path: Path) -> None:
    root = _repository(
        tmp_path,
        "",
        [("0.3.1", "feat: start", "", "member"), ("", "fix: x", "", "member")],
    )
    (package,) = (p for p in discover_packages(root) if p.directory.name == "member")
    assert derive_version(root, package, released="0.3.1") == "0.3.2"


def test_release_exclude_omits_paths_from_version_derivation(tmp_path: Path) -> None:
    root = _repository(tmp_path, "", [("0.5.0", "feat: initial", "", "member")])
    member_dir = root / "packages" / "member"
    contract = member_dir / "workshop.toml"
    contract.write_text(
        contract.read_text(encoding="utf-8") + '\n[release]\nexclude = ["records"]\n',
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "chore: configure release exclude")
    _git(root, "tag", "packages/member/v0.5.1")

    # A commit touching only excluded records/ does not bump the package version.
    records = member_dir / "records"
    records.mkdir()
    (records / "ruff.jsonl").write_text("{}\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "feat: refresh ruff record")
    (package,) = (p for p in discover_packages(root) if p.directory.name == "member")
    assert derive_version(root, package) == "0.5.1"

    # A commit touching code outside records/ still earns its bump.
    (member_dir / "code.py").write_text("x = 1\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "fix: patch code")
    assert derive_version(root, package) == "0.5.2"


def test_untagged_package_respects_workspace_depends_floors(
    tmp_path: Path,
) -> None:
    root = _repository(tmp_path, "", [("", "feat: start", "", "member")])
    member_dir = root / "packages" / "member"
    other_dir = root / "packages" / "other"

    # With no baseline and no floor, an untagged package starts at 0.1.0.
    (package,) = (p for p in discover_packages(root) if p.directory.name == "member")
    assert derive_version(root, package) == "0.1.0"

    # A workspace [[depends]] floor raises the initial version automatically.
    (other_dir / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "livery-other"\n\n'
        '[[depends]]\npath = "packages/member"\nfloor = "0.6.0"\n',
        encoding="utf-8",
    )
    assert derive_version(root, package) == "0.6.0"

    # Explicit [release] baseline takes precedence over the floor.
    (member_dir / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "livery-member"\n\n'
        '[release]\nbaseline = "0.4.0"\n',
        encoding="utf-8",
    )
    assert derive_version(root, package) == "0.4.0"
