"""Local check-leg scope marker and proved-branch lookup for coverage union.

Each check leg leaves its scope in ``fm-gate.json`` beside its trace
(``full``, ``affected``, ``nothing``, or ``verified``) so the leg's
entries after the gate, and its timing row, know which suites ran.
`verified_branch` reads the pull request branch whose proved rows cover
the checked-out tree on ``main``, so the coverage extension can carry
over that branch's parts before Phase B6 moves coverage beside the
proved row itself.
"""

from __future__ import annotations

import json
from pathlib import Path

from livery.workshop_sdk import LegScope as LegScope
from livery.workshop_sdk import VerifiedBranch as VerifiedBranch

#: The marker a check leg leaves beside its trace, naming the scope
#: its gate ran, for the leg's metrics row and coverage top-up.
MARKER = "fm-gate.json"

#: The scope names a leg records: the whole gate; the gate narrowed to
#: the affected packages; nothing, when no test suite ran; verified,
#: when every unit was proved green already.
FULL = "full"
AFFECTED = "affected"
NOTHING = "nothing"
VERIFIED = "verified"

#: The scopes a leg can leave; anything else means the leg said nothing.
KNOWN = (FULL, AFFECTED, NOTHING, VERIFIED)


def write_marker(
    root: Path,
    scope: str,
    packages: tuple[str, ...] = (),
    *,
    leg: str = "",
    base_tree: str = "",
    branch: str = "",
) -> None:
    """Leave the leg's scope, suites, label, and proving branch beside its trace."""
    payload: dict[str, object] = {
        "scope": scope,
        "packages": list(packages),
        "leg": leg,
        "base_tree": base_tree,
    }
    if branch:
        payload["branch"] = branch
    (root / MARKER).write_text(
        json.dumps(payload, sort_keys=True),
        encoding="utf-8",
    )


def leg_scope(root: Path) -> LegScope:
    """Read what the gate ran on this leg from the marker it left at *root*."""
    unknown = LegScope("unknown")
    path = root / MARKER
    if not path.is_file():
        return unknown
    try:
        loaded = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return unknown
    if not isinstance(loaded, dict):
        return unknown
    return LegScope(
        scope=str(loaded.get("scope", "unknown")),
        packages=tuple(str(p) for p in loaded.get("packages", []) or []),
        leg=str(loaded.get("leg", "") or ""),
        base_tree=str(loaded.get("base_tree", "") or ""),
        branch=str(loaded.get("branch", "") or ""),
    )


def verified_branch(root: Path) -> VerifiedBranch:
    """Read which pull request branch's proved rows cover the checkout at *root*."""
    from livery.workshop._proved import proving_branch

    marker = leg_scope(root)
    if marker.branch:
        return VerifiedBranch(marker.branch)
    branch, why = proving_branch(root)
    if why:
        return VerifiedBranch("", why)
    return VerifiedBranch(branch)
