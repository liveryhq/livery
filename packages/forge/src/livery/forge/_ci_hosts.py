"""CI-host backend factory and repository-host to CI-host default mapping.

Standard library only at import time.
"""

from __future__ import annotations

from livery.forge._ci_protocol import CIHost
from livery.forge._ci_types import CIHostKind
from livery.forge._errors import ForgeError

#: Default CI host paired with each repository-host forge kind.
DEFAULT_CI_HOSTS: dict[str, CIHostKind] = {
    "github": "github-actions",
    "gitlab": "gitlab-ci",
    "gitea": "gitea-actions",
}


def default_ci_host(forge_kind: str) -> CIHostKind:
    """Return the default `CIHostKind` for repository host *forge_kind*.

    Raises:
        ForgeError: when *forge_kind* is not a known repository host.
    """
    resolved = DEFAULT_CI_HOSTS.get(forge_kind)
    if resolved is None:
        known = ", ".join(sorted(DEFAULT_CI_HOSTS))
        raise ForgeError(
            f"unknown repository forge kind {forge_kind!r}; expected one of {known}"
        )
    return resolved


def ci_host(kind: str) -> CIHost:
    """Construct the `CIHost` backend for *kind*.

    Accepts canonical CI-host identifiers (``github-actions``,
    ``gitlab-ci``, ``gitea-actions``).

    Raises:
        ForgeError: when *kind* is not a supported CI host.
    """
    if kind == "github-actions":
        from livery.forge._ci_actions import GithubActionsHost

        return GithubActionsHost()
    if kind == "gitea-actions":
        from livery.forge._ci_actions import GiteaActionsHost

        return GiteaActionsHost()
    if kind == "gitlab-ci":
        from livery.forge._ci_gitlab import GitlabCIHost

        return GitlabCIHost()
    raise ForgeError(
        f"unknown CI host {kind!r}; expected github-actions, gitlab-ci,"
        " or gitea-actions"
    )
