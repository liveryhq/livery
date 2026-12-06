"""Phase step adapters for the Astro workshop extension.

Each function adapts one lifecycle step to [livery.workshop.PhaseContext][],
delegating to ``_node`` and ``_links`` so unit tests can exercise both
the step boundary and the underlying operations directly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from livery.extensions.astro import _links, _node
from livery.footman import fail

if TYPE_CHECKING:
    from livery.workshop import PhaseContext


def sync(ctx: PhaseContext) -> None:
    """Install locked npm dependencies for the Astro package when changed."""
    _node.sync_package(ctx.member, ctx.root)


def typecheck(ctx: PhaseContext) -> None:
    """Run ``astro check`` over the Astro package."""
    _node.typecheck_package(ctx.member, ctx.arguments, root=ctx.root)


def build(ctx: PhaseContext) -> None:
    """Build the Astro static site and provide its output under ``astro-site``."""
    site_dir = _node.build_package(ctx.member, ctx.arguments, root=ctx.root)
    ctx.provide("astro-site", site_dir)


def lint_links(ctx: PhaseContext) -> None:
    """Verify every internal link, asset path, and anchor in the built site."""
    problems = _links.check_html_links(ctx.member.directory / _node.DIST_DIR)
    if problems:
        formatted = "\n  ".join(problems)
        fail(f"{ctx.member.path}: broken links in built Astro site:\n  {formatted}")


def clean(ctx: PhaseContext) -> None:
    """Remove generated ``dist/`` and ``.astro/`` directories."""
    _node.clean_package(ctx.member)


def run(ctx: PhaseContext) -> None:
    """Start ``astro dev`` or ``astro preview`` and record its exit code."""
    name = cast("str", ctx.read("executable"))
    ctx.exit(_node.run_executable(ctx.member, name, ctx.arguments, root=ctx.root))
