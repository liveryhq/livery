"""The local lodges' credentials, for the suites that drive them."""

from __future__ import annotations

from livery.forge.testing import lodge_credentials


def rig_credentials(kind: str = "") -> dict[str, str]:
    """Read URLs and tokens for local forge suites from lodge records.

    When *kind* is ``"gitea"`` or ``"gitlab"``, looks up that backend's
    lodge record (respecting ``FORGE_CONFORMANCE_LODGE``). When empty,
    merges available Gitea and GitLab lodge credentials. Returns an
    empty dict when no matching lodge record exists, so live suites
    skip cleanly.
    """
    if kind:
        return lodge_credentials(kind)
    merged: dict[str, str] = {}
    for forge_kind in ("gitea", "gitlab"):
        merged.update(lodge_credentials(forge_kind))
    return merged
