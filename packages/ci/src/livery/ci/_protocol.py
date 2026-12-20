"""Protocol implemented by every CI backend.

Reach for [livery.ci.Backend][] when typing code that accepts any built-in
or registered CI renderer.
"""

from __future__ import annotations

from typing import Protocol

from livery.ci._ir import PipelineSpec, WorkflowSpec


class Backend(Protocol):
    """One CI renderer: its declared capabilities and file-rendering verbs."""

    @property
    def kind(self) -> str:
        """Canonical backend identifier (for example `github-actions`)."""
        ...

    @property
    def capabilities(self) -> frozenset[str]:
        """Set of named capabilities this backend supports."""
        ...

    def supports(self, capability: str) -> bool:
        """Return whether this backend supports *capability*."""
        ...

    def require(self, capability: str, *, reason: str = "") -> None:
        """Raise [livery.ci.Unsupported][] when *capability* is absent."""
        ...

    def render(self, pipeline: PipelineSpec) -> dict[str, str]:
        """Compile *pipeline* into `{relative_path: file_content}`."""
        ...

    def render_child(self, workflow: WorkflowSpec) -> str:
        """Compile a dynamic child pipeline *workflow* into YAML text.

        Raises:
            Unsupported: When this backend lacks the `child_pipelines`
                capability.
        """
        ...
