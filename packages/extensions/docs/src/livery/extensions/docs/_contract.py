"""What the docs extension reads from a workspace's contracts.

The root contract's ``[docs]`` table, which the extension owns; and the
generators a package declares under ``[docs] generators``, with the
system packages each needs on a docs machine. The extension's
declaration file names `docs_requirements` as both jobs' ``installs``,
so the CI render asks it and reads no ``[docs]`` table itself.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple, TypeGuard

from livery.footman import fail
from livery.workshop import (
    Package,
    discover_packages,
    load_contract_unjudged,
    read_contract,
)


def docs_table(root: Path) -> dict[str, object]:
    """The root contract's ``[docs]`` table; empty when undeclared."""
    contract = read_contract(root)
    table = contract.get("docs") or {}
    return dict(table) if isinstance(table, dict) else {}


def project_name(root: Path) -> str:
    """The workspace's stable name for the site.

    The root project's name, never the directory's: a worktree's
    directory name would make the same contract render differently
    per checkout and turn the drift gate against itself.
    """
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        project = tomllib.loads(pyproject.read_text("utf-8")).get("project") or {}
        name = str(project.get("name", ""))
        if name:
            return name
    return root.resolve().name


class Generator(NamedTuple):
    """One generator a package lists under ``[docs] generators``.

    Attributes:
        verb: The verb, a footman task the package ships.
        requires: The system packages the verb needs on a docs machine.
        outputs: The paths the verb writes outside the generated
            trees, each relative to the root, a directory ending in
            ``/``, or ``package/<path>`` for the path in each package.
    """

    verb: str
    requires: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()


def package_generators(package: Package) -> list[Generator]:
    """The docs generators *package* declares, in its contract's order.

    A package's ``workshop.toml`` ``[docs]`` table lists them under
    ``generators``: a verb name (a footman task the package ships), or
    a table naming the verb, the system tools the generator needs on a
    docs machine and the paths it writes outside the generated trees
    (``{ verb = "...", requires = [...], outputs = [...] }``). Anything
    else refuses naming the file and the entry. Empty without a
    declaration.
    """
    contract_path = package.directory / "workshop.toml"
    contract = read_contract(package.directory)
    table = contract.get("docs") or {}
    declared = table.get("generators") if isinstance(table, dict) else None
    if declared is None:
        return []
    if not isinstance(declared, list):
        fail(f"{contract_path}: [docs] generators must be a list")
    generators: list[Generator] = []
    for entry in declared:
        if isinstance(entry, str) and entry:
            generators.append(Generator(entry))
            continue
        if isinstance(entry, dict) and isinstance(entry.get("verb"), str):
            requires = entry.get("requires", [])
            outputs = entry.get("outputs", [])
            if _strings(requires) and _strings(outputs):
                generators.append(
                    Generator(entry["verb"], tuple(requires), tuple(outputs))
                )
                continue
        fail(
            f"{contract_path}: [docs] generators entry {entry!r} is not a"
            ' verb name or a { verb = "...", requires = [...], outputs = [...] }'
            " table"
        )
    return generators


def _strings(value: object) -> TypeGuard[list[str]]:
    """Whether *value* is a list of strings."""
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def generator_outputs(root: Path) -> tuple[str, ...]:
    """The paths the generators every package lists write, each once, in order.

    What a generator declares under ``outputs``, which the docs phase's
    run removes once no listed generator declares it any more.
    """
    found: dict[str, None] = {}
    for package in discover_packages(root):
        for generator in package_generators(package):
            found.update(dict.fromkeys(generator.outputs))
    return tuple(found)


def configured_package_roots(root: Path) -> tuple[str, ...]:
    """Configured ``[workspace] package-roots``, defaulting to ``("packages",)``."""
    contract_file = root / "workshop.toml"
    if not contract_file.is_file():
        return ("packages",)
    workspace = load_contract_unjudged(contract_file).get("workspace")
    raw = workspace.get("package-roots") if isinstance(workspace, Mapping) else None
    if isinstance(raw, list) and raw:
        return tuple(str(entry).strip("/") for entry in raw)
    return ("packages",)


def docs_requirements(root: Path) -> tuple[str, ...]:
    """The union of every declared generator's system requirements, sorted.

    What the site's CI jobs install before they build. Empty for a
    workspace without any configured package root directory.
    """
    if not any(
        (root / pkg_root).is_dir() for pkg_root in configured_package_roots(root)
    ):
        return ()
    union: set[str] = set()
    for package in discover_packages(root):
        for generator in package_generators(package):
            union.update(generator.requires)
    return tuple(sorted(union))


def refuse_legacy_docs_publish(root: Path) -> None:
    """Refuse legacy ``[docs] publish`` with migration guidance."""
    raw = load_contract_unjudged(root / "workshop.toml")
    table = raw.get("docs")
    if isinstance(table, Mapping) and "publish" in table:
        fail(
            "[docs] publish has been replaced by [[destinations.site]]"
            ' (provider = "pages", "docs-container", or "docs-ssh");'
            " migrate your workshop.toml"
        )
