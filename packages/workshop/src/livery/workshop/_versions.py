"""The next version a package's unreleased commits earn.

The release train's version comes from the commit convention the
base already enforces (livery.workshop._conventional): the commits
since the package's newest receipt tag that touch its directory,
each read for a break and a feature. Before 1.0 a break bumps the minor
version and anything else (features included) the patch; from 1.0 a
break bumps the major, a feature the minor, anything else the patch. A
release commit (``chore(release)``)
earns nothing, and a commit whose subject follows no convention counts
as a patch.

A package with no receipt tag yet releases at its explicit ``[release]
baseline`` when declared, else at the highest of ``0.1.0`` and any
workspace ``[[depends]]`` floor targeting it: the first release is the
starting point, never a downgrade below what sibling packages already
require.
"""

from __future__ import annotations

import re
from pathlib import Path

from livery import git
from livery.footman import Failed
from livery.workshop._packages import Package, discover_packages, release_tag


def latest_released(tags: tuple[str, ...]) -> dict[str, str]:
    """The newest released version per package path, from *tags*."""
    latest: dict[str, tuple[int, int, int]] = {}
    for tag in tags:
        found = release_tag(tag)
        if found is None:
            continue
        path, text = found
        major, minor, patch = (int(part) for part in text.split("."))
        version = (major, minor, patch)
        if version > latest.get(path, (-1, -1, -1)):
            latest[path] = version
    return {path: ".".join(map(str, v)) for path, v in latest.items()}


#: A subject that marks a break: ``!`` before the colon.
_BREAK_SUBJECT_RE = re.compile(r"^[A-Za-z]+(\([^)]*\))?!:")
#: A footer that marks a break.
_BREAK_FOOTER_RE = re.compile(r"^BREAKING[ -]CHANGE:", re.MULTILINE)
#: A feature's subject.
_FEATURE_RE = re.compile(r"^feat(\([^)]*\))?!?:")
#: A release commit's subject, which earns no bump.
_RELEASE_RE = re.compile(r"^chore\(release\)")

#: The separators of one commit in the log read below.
_FIELD = "\x1f"
_RECORD = "\x1e"


def _parse_semver(text: str) -> tuple[int, int, int] | None:
    """Parse bare ``major.minor.patch`` into a 3-int tuple, or None."""
    parts = text.strip().split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return None
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def _declared_baseline(package: Package) -> str:
    """Explicit ``[release] baseline`` in *package*'s contract, or empty."""
    from livery.workshop._contract import read_package_contract

    contract = read_package_contract(package)
    release = contract.get("release") or {}
    declared = release.get("baseline", "") if isinstance(release, dict) else ""
    return str(declared).strip()


def _workspace_floor_candidates(
    root: Path, package: Package
) -> list[tuple[int, int, int]]:
    """Parsed semver floors declared on *package* by other workspace members."""
    try:
        members = discover_packages(root)
    except (Failed, OSError, KeyError, ValueError):
        return []
    found: list[tuple[int, int, int]] = []
    for member in members:
        for dep in member.depends:
            if (
                dep.kind in ("runtime", "build")
                and dep.path == package.path
                and dep.floor
            ):
                parsed = _parse_semver(dep.floor)
                if parsed is not None:
                    found.append(parsed)
    return found


def _leading_semver(text: str) -> tuple[int, int, int] | None:
    """Parse leading ``major.minor.patch`` digits (ignoring dev/prerelease tails)."""
    parts = text.strip().split(".")
    if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    patch_digits = ""
    for ch in parts[2]:
        if ch.isdigit():
            patch_digits += ch
        else:
            break
    if not patch_digits:
        return None
    return (int(parts[0]), int(parts[1]), int(patch_digits))


def semver_caret_ceiling(version: str) -> str:
    """Exclusive upper SemVer bound for a caret range starting at *version*.

    Follows Cargo SemVer caret rules:
    - ``major >= 1``: ``(major + 1).0.0``
    - ``major == 0, minor >= 1``: ``0.(minor + 1).0``
    - ``major == 0, minor == 0``: ``0.0.(patch + 1)``

    Raises:
        ValueError: when *version* does not begin with ``major.minor.patch``.
    """
    parsed = _leading_semver(version)
    if parsed is None:
        raise ValueError(f"{version!r} does not start with major.minor.patch")
    major, minor, patch = parsed
    if major >= 1:
        return f"{major + 1}.0.0"
    if minor >= 1:
        return f"0.{minor + 1}.0"
    return f"0.0.{patch + 1}"


def within_semver_caret(version: str, floor: str) -> bool:
    """Whether *version* satisfies the SemVer caret range ``^floor``."""
    parsed_ver = _parse_semver(version)
    parsed_floor = _parse_semver(floor)
    if parsed_ver is None or parsed_floor is None:
        return False
    parsed_ceiling = _parse_semver(semver_caret_ceiling(floor))
    if parsed_ceiling is None:  # pragma: no cover
        return False
    return parsed_floor <= parsed_ver < parsed_ceiling


def baseline(package: Package, *, root: Path | None = None) -> str:
    """The version *package* first releases at.

    Explicit ``[release] baseline`` wins when declared; otherwise the
    highest of ``0.1.0`` and (when *root* is given) the highest
    workspace ``[[depends]]`` floor targeting *package*.
    """
    declared = _declared_baseline(package)
    if declared:
        return declared
    candidates: list[tuple[int, int, int]] = [(0, 1, 0)]
    if root is not None:
        candidates.extend(_workspace_floor_candidates(root, package))
    return ".".join(map(str, max(candidates)))


def release_exclude(package: Package) -> tuple[str, ...]:
    """Package-relative paths *package*'s ``[release] exclude`` omits from releases."""
    from livery.workshop._contract import read_package_contract

    contract = read_package_contract(package)
    release = contract.get("release") or {}
    raw = release.get("exclude", []) if isinstance(release, dict) else []
    if not isinstance(raw, list):
        return ()
    return tuple(str(path).strip("/") for path in raw if str(path).strip("/"))


def release_pathspecs(package: Package) -> tuple[str, ...]:
    """Git pathspecs covering *package*'s releasable files, honoring ``exclude``."""
    return (
        package.path,
        *(f":(exclude){package.path}/{sub}" for sub in release_exclude(package)),
    )


def bump(version: str, messages: list[tuple[str, str]]) -> str:
    """*version* bumped by the (subject, body) pairs *messages*, or unchanged.

    Raises:
        ValueError: when *version* is not ``major.minor.patch``.
    """
    major, minor, patch = (int(part) for part in version.split("."))
    counted = [m for m in messages if not _RELEASE_RE.match(m[0])]
    if not counted:
        return version
    breaking = any(
        _BREAK_SUBJECT_RE.match(subject) or _BREAK_FOOTER_RE.search(body)
        for subject, body in counted
    )
    feature = any(_FEATURE_RE.match(subject) for subject, _body in counted)
    if breaking:
        if major >= 1:
            return f"{major + 1}.0.0"
        return f"0.{minor + 1}.0"
    if major >= 1 and feature:
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def derive_version(root: Path, package: Package, *, released: str = "") -> str:
    """The version *package*'s unreleased commits earn, bare semver.

    *released* is the newest receipt's version, read from the tags
    when empty. With no receipt the answer is the baseline. With one,
    an answer equal to it means nothing unreleased touches the
    package, which the caller reports.
    """
    if not released:
        released = latest_released(git.tags(root)).get(package.path, "")
    if not released:
        return baseline(package, root=root)
    tag = f"{package.path}/v{released}"
    log = git.run(
        root,
        "log",
        f"--format=%s{_FIELD}%b{_RECORD}",
        f"{tag}..HEAD",
        "--",
        *release_pathspecs(package),
    )
    messages: list[tuple[str, str]] = []
    for record in log.split(_RECORD):
        if not record.strip():
            continue
        subject, _, body = record.strip("\n").partition(_FIELD)
        messages.append((subject, body))
    return bump(released, messages)
