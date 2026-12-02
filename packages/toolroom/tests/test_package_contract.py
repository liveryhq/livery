"""The imported package's standing contracts, pinned before anything else."""

from __future__ import annotations

import tomllib
from pathlib import Path


def test_the_distribution_stays_dependency_free() -> None:
    # Contract 5 of the migration plan: dependencies = [] today, and
    # the first runtime dependency stays reserved for strongroom.
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    parsed = tomllib.loads(pyproject.read_text("utf-8"))
    assert parsed["project"]["dependencies"] == []


def test_the_namespace_carries_no_init() -> None:
    # PEP 420: livery/ is a namespace directory, never a package.
    src = Path(__file__).resolve().parents[1] / "src"
    assert not (src / "livery" / "__init__.py").exists()


def test_the_surface_is_declared() -> None:
    from types import ModuleType

    import livery.toolroom.tools as tools

    # A tool handle is made on first use and kept on the module, and a
    # submodule is bound there by its first import, so which of either
    # exists depends on what ran before: the module's own names are the
    # surface.
    public = sorted(
        name
        for name, value in vars(tools).items()
        if not name.startswith("_")
        and not isinstance(value, tools.Tool)
        and not (
            isinstance(value, ModuleType)
            and value.__name__ == f"{tools.__name__}.{name}"
        )
    )
    assert public == [
        "Any",
        "Argv",
        "ArgvTool",
        "Flag",
        "Iterator",
        "NamedTuple",
        "Result",
        "Sequence",
        "Tool",
        "ToolError",
        "TypeAlias",
        "Value",
        "ValuedFlag",
        "annotations",
        "colour_controls",
        "console_script",
        "negations",
        "off",
        "read_version",
        "version_tuple",
        "wrappers",
    ]
