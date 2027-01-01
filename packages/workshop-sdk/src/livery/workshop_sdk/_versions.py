"""SemVer caret ranges over ``major.minor.patch`` versions."""

from __future__ import annotations


def parse_semver(text: str) -> tuple[int, int, int] | None:
    """Parse bare ``major.minor.patch`` into a 3-int tuple, or None."""
    parts = text.strip().split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return None
    return (int(parts[0]), int(parts[1]), int(parts[2]))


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
    parsed_ver = parse_semver(version)
    parsed_floor = parse_semver(floor)
    if parsed_ver is None or parsed_floor is None:
        return False
    parsed_ceiling = parse_semver(semver_caret_ceiling(floor))
    if parsed_ceiling is None:  # pragma: no cover
        return False
    return parsed_floor <= parsed_ver < parsed_ceiling
