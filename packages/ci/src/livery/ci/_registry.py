"""Open CI backend registry and forge-kind default mapping.

Built-in backends (`github-actions`, `gitea-actions`, `gitlab-ci`) are
registered lazily so importing the registry never loads renderer modules
until requested. Callers may add custom backends with
[livery.ci.register_backend][].
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeAlias

from livery.ci._errors import CIError
from livery.ci._protocol import Backend

#: Factory callable constructing a fresh [livery.ci.Backend][] instance.
BackendFactory: TypeAlias = Callable[[], Backend]
"""Zero-argument factory callable returning a [livery.ci.Backend][]."""

#: Default CI backend identifier paired with each repository forge kind.
DEFAULT_BACKENDS: dict[str, str] = {
    "github": "github-actions",
    "gitea": "gitea-actions",
    "gitlab": "gitlab-ci",
}
"""Mapping from repository forge kind (`github`, `gitea`, `gitlab`) to backend kind."""


def _make_github_actions() -> Backend:
    from livery.ci._actions import GithubActions

    return GithubActions()


def _make_gitea_actions() -> Backend:
    from livery.ci._actions import GiteaActions

    return GiteaActions()


def _make_gitlab_ci() -> Backend:
    from livery.ci._gitlab import GitlabCI

    return GitlabCI()


_BUILTINS: dict[str, BackendFactory] = {
    "github-actions": _make_github_actions,
    "gitea-actions": _make_gitea_actions,
    "gitlab-ci": _make_gitlab_ci,
}

_REGISTRY: dict[str, BackendFactory] = dict(_BUILTINS)


def register_backend(
    kind: str, factory: BackendFactory, *, replace: bool = False
) -> None:
    """Register a CI backend *factory* under *kind*.

    Args:
        kind: Non-empty backend identifier (for example `jenkins`).
        factory: Zero-argument callable returning a [livery.ci.Backend][].
        replace: Whether to overwrite an existing registration for *kind*.

    Raises:
        CIError: When *kind* is empty or already registered with `replace=False`.
    """
    cleaned = kind.strip()
    if not cleaned:
        raise CIError("backend kind must be non-empty")
    if cleaned in _REGISTRY and not replace:
        raise CIError(
            f"CI backend {cleaned!r} is already registered; pass replace=True"
            " to override"
        )
    _REGISTRY[cleaned] = factory


def unregister_backend(kind: str) -> None:
    """Remove a custom CI backend registration for *kind*.

    Args:
        kind: Registered backend identifier to remove.

    Raises:
        CIError: When *kind* is a built-in backend or is not registered.
    """
    if kind in _BUILTINS:
        raise CIError(f"cannot unregister built-in CI backend {kind!r}")
    if kind not in _REGISTRY:
        raise CIError(f"CI backend {kind!r} is not registered")
    del _REGISTRY[kind]


def registered_backends() -> tuple[str, ...]:
    """Return sorted identifiers of all currently registered CI backends."""
    return tuple(sorted(_REGISTRY))


def backend(kind: str) -> Backend:
    """Construct the registered [livery.ci.Backend][] for *kind*.

    Args:
        kind: Registered backend identifier.

    Returns:
        A fresh [livery.ci.Backend][] instance.

    Raises:
        CIError: When *kind* is not registered.
    """
    factory = _REGISTRY.get(kind)
    if factory is None:
        known = ", ".join(registered_backends())
        raise CIError(f"unknown CI backend {kind!r}; expected one of {known}")
    return factory()


def default_backend(forge_kind: str) -> Backend:
    """Construct the default [livery.ci.Backend][] for repository *forge_kind*.

    Args:
        forge_kind: Repository forge identifier (`github`, `gitea`, or `gitlab`).

    Returns:
        The default [livery.ci.Backend][] paired with *forge_kind*.

    Raises:
        CIError: When *forge_kind* has no default backend mapping.
    """
    kind = DEFAULT_BACKENDS.get(forge_kind)
    if kind is None:
        known = ", ".join(sorted(DEFAULT_BACKENDS))
        raise CIError(
            f"unknown repository forge kind {forge_kind!r}; expected one of {known}"
        )
    return backend(kind)
