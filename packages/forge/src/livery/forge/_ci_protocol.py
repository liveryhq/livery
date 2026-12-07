"""Protocol for CI-host backends (GitHub Actions, GitLab CI, Gitea Actions).

`livery.forge` separates two backend axes:
- Repository host (`Forge` / `Repository`): code, pull requests, branch
  protection, releases, and site hosting.
- CI host (`CIHost`): how runs start, how workflow files are rendered,
  what capabilities the runner platform provides, how secrets are scoped,
  and where the default job token comes from.

Standard library only at import time.
"""

from __future__ import annotations

from typing import Protocol

from livery.forge._ci_types import CICapability, CIHostKind, CIWorkspaceSpec


class CIHost(Protocol):
    """One CI execution host: its capabilities and its workflow renderer."""

    @property
    def kind(self) -> CIHostKind:
        """The canonical CI-host identifier (for example ``github-actions``)."""
        ...

    @property
    def capabilities(self) -> frozenset[CICapability]:
        """The set of capabilities this CI host supports."""
        ...

    def supports(self, capability: CICapability) -> bool:
        """Whether this CI host supports *capability*."""
        ...

    def require(self, capability: CICapability, *, reason: str = "") -> None:
        """Refuse with `Unsupported` when this CI host lacks *capability*."""
        ...

    def secret_scope_kind(self) -> str:
        """How CI secrets are scoped on this host.

        Returns ``"environment"`` (GitHub Actions), ``"protected_variable"``
        (GitLab CI), or ``"repository"`` (Gitea Actions).
        """
        ...

    def default_token_source(self) -> str:
        """Name of the ephemeral job token supplied automatically on runs."""
        ...

    def workflow_paths(self, spec: CIWorkspaceSpec) -> tuple[str, ...]:
        """Repository-relative paths of every workflow file *spec* renders."""
        ...

    def render(self, spec: CIWorkspaceSpec) -> dict[str, str]:
        """Render *spec* into ``{relative_path: file_content}``."""
        ...
