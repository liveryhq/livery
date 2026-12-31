"""The python handler's tables in the site's config, the members policy applied."""

from __future__ import annotations

import contextvars
from pathlib import Path
from typing import TYPE_CHECKING

from livery.extensions.docs import ALL_MEMBERS, MEMBERS, Scope
from livery.extensions.mkdocstrings._pages import (
    INVENTORIES,
    OPTIONS,
    documented,
    sources,
)
from livery.workshop_sdk import answer

if TYPE_CHECKING:
    from livery.extensions.docs import Writer

#: The mkdocstrings handler the pages' directives are rendered with.
HANDLER = "python"

#: The inventory a site publishes beside its pages, which a preview's
#: references to the rest of the site resolve against.
SITE_INVENTORY = "objects.inv"


def writer(root: Path) -> Writer:
    """Answer ``docs.config`` with the function that writes the handler's tables."""
    del root
    bound_ctx = contextvars.copy_context()

    def _run(scope: Scope) -> str:
        return bound_ctx.run(handler_tables, scope)

    return _run


def options(root: Path) -> dict[str, object]:
    """The handler's options as the site's config writes them, by name."""
    del root
    found = dict(OPTIONS)
    if answer(MEMBERS.name) == ALL_MEMBERS:
        found["filters"] = []
    return found


def toml_value(value: object) -> str:
    """*value* as a TOML literal: a bool, a number, a string, or a list of those."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        items: list[object] = list(value)
        return "[" + ", ".join(toml_value(item) for item in items) + "]"
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def handler_tables(scope: Scope) -> str:
    """The python handler's tables for the config *scope* describes, as TOML."""
    paths = [
        scope.anchor + path
        for package in scope.packages
        if documented(package)
        for path in sources(package)
    ]
    if not paths:
        return ""
    inventories = [*INVENTORIES]
    if scope.published:
        inventories.append(f"{scope.published.rstrip('/')}/{SITE_INVENTORY}")
    table = f"project.plugins.mkdocstrings.handlers.{HANDLER}"
    lines = [
        f"[{table}]",
        f"paths = {toml_value(paths)}",
        f"inventories = {toml_value(inventories)}",
        "",
        f"[{table}.options]",
    ]
    lines += [
        f"{key} = {toml_value(value)}" for key, value in options(scope.root).items()
    ]
    return "\n".join(lines) + "\n"
