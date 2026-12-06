"""Python `.pyi` stub rendering for typed toolroom handles.

Turns a tool's CLI surface observation or [livery.toolroom.tools.stub.ToolSpec][]
into a `.pyi` stub module for type checkers and IDEs. Lives inside
`livery-toolroom` (zero runtime dependencies) so `livery-toolroom-env`
remains completely language-neutral.
"""

from __future__ import annotations

from livery.toolroom.tools.stub._render import (
    NameCollision,
    SurfaceObservation,
    class_name,
    platforms_phrase,
    render,
    render_observation,
    spec_from,
)
from livery.toolroom.tools.stub._spec import Option, ToolSpec, Verb

__all__ = [
    "NameCollision",
    "Option",
    "SurfaceObservation",
    "ToolSpec",
    "Verb",
    "class_name",
    "platforms_phrase",
    "render",
    "render_observation",
    "spec_from",
]
