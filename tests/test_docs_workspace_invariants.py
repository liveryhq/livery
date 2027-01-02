"""Checkout-wide docs invariants for this repository."""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from livery.extensions.docs._packages_page import Node, package_tree
from livery.extensions.docs._site import zensical_config
from livery.extensions.docs._steps import link_problems
from livery.workshop import _extensions
from livery.workshop._extensions import installed_set
from livery.workshop._packages import discover_packages
from livery.workshop._sdk_host import bind_workshop_host

#: This repository's root, which the workspace-wide invariants read.
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _bound_host() -> Iterator[None]:
    """Bind a host at this checkout, as a verb or a query of an extension has one."""
    with bind_workshop_host(ROOT):
        yield


def _skip_unless_installed(*extensions: str) -> None:
    missing = [
        name
        for name in dict.fromkeys(extensions)
        if not _extensions.ships_declaration(name)
    ]
    if missing:
        named = ", ".join(
            f"{name} ({_extensions.distribution_of(name)})" for name in missing
        )
        pytest.skip(f"not installed here: {named}")


def _package_entries(nav: Any) -> list[Any]:
    """Every entry under the nav's one Packages entry, shallowest first."""
    (packages,) = [e for e in nav if isinstance(e, dict) and "Packages" in e]
    found: list[Any] = []
    level: list[Any] = list(packages["Packages"])
    while level:
        nested: list[Any] = []
        for entry in level:
            if isinstance(entry, dict):
                found.append(entry)
                nested += [
                    v
                    for value in entry.values()
                    if isinstance(value, list)
                    for v in value
                ]
        level = nested
    return found


def _package_entry(nav: Any, name: str) -> Any:
    """The shallowest section labelled *name* under the nav's Packages entry."""
    return next(entry for entry in _package_entries(nav) if name in entry)


def _nav_labels(config: str, name: str) -> list[str]:
    parsed = tomllib.loads(config)
    section = _package_entry(parsed["project"]["nav"], name)
    return [next(iter(part)) for part in section[name]]


@pytest.fixture
def no_development_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """Assemble this repository's site config without its development section.

    The development section renders the verbs fragment through this
    repository's own fm, which syncs a checkout that never synced: a
    release leg's fresh clone, whose links would then point into the
    leg's scratch venv. The tests that take this read the packages'
    sections and the handler, never the development section.
    """
    monkeypatch.setattr(
        "livery.extensions.docs._site.development_nav_lines", lambda root: []
    )


def test_this_workspaces_sidebars_read_changelog_then_tasks_then_api(
    no_development_section: None,
) -> None:
    """The order holds among the sections a checkout has.

    The tasks block is emitted by its generator, so a fresh checkout
    may not carry it yet.
    """
    # The site is read from this checkout's packages, whose contracts
    # read right only beside every extension the workspace mounts.
    _skip_unless_installed(*installed_set(ROOT))
    config = zensical_config(ROOT)
    for name in ("footman", "workshop", "forge"):
        labels = _nav_labels(config, name)
        present = [label for label in ("Changelog", "Tasks", "API") if label in labels]
        assert "Changelog" in present, (name, labels)
        assert [labels.index(label) for label in present] == sorted(
            labels.index(label) for label in present
        ), (name, labels)


def test_this_workspaces_packages_tree_places_every_member_where_it_sits() -> None:
    """Each member at its place in the Packages tree, a golden for this repository.

    A python package sits at its import path less the shared
    ``livery``; each extension package names its place inside the
    workshop's entry. A member added here, or moved, moves this golden
    in the same change.
    """
    found: dict[str, str] = {}

    def walk(node: Node, place: tuple[str, ...]) -> None:
        for child in node.ordered():
            here = (*place, child.label)
            if child.package is not None:
                found[child.package.member] = ".".join(here)
            walk(child, here)

    walk(package_tree(discover_packages(ROOT)), ())
    assert found == {
        "ci": "ci",
        "extensions-site": "extensions-site",
        "footman": "footman",
        "forge": "forge",
        "git": "git",
        "lodge": "lodge",
        "strongroom": "strongroom",
        "toolroom": "toolroom",
        "toolroom-registry": "toolroom.registry",
        "tools": "tools",
        "tools-site": "tools-site",
        "website": "website",
        "workshop": "workshop",
        "workshop-e2e": "workshop.e2e",
        "workshop-sdk": "workshop.sdk",
        "extensions/agents": "workshop.extensions.agents",
        "extensions/astro": "workshop.extensions.astro",
        "extensions/basedpyright": "workshop.extensions.basedpyright",
        "extensions/benchmarks": "workshop.extensions.benchmarks",
        "extensions/changelog": "workshop.extensions.changelog",
        "extensions/clang-format": "workshop.extensions.clang-format",
        "extensions/clang-tidy": "workshop.extensions.clang-tidy",
        "extensions/clippy": "workshop.extensions.clippy",
        "extensions/cloudflare": "workshop.extensions.cloudflare",
        "extensions/cmake": "workshop.extensions.cmake",
        "extensions/conan": "workshop.extensions.conan",
        "extensions/coverage": "workshop.extensions.coverage",
        "extensions/cpp": "workshop.extensions.cpp",
        "extensions/criterion": "workshop.extensions.criterion",
        "extensions/docs": "workshop.extensions.docs",
        "extensions/issues": "workshop.extensions.issues",
        "extensions/kani": "workshop.extensions.kani",
        "extensions/launchers": "workshop.extensions.launchers",
        "extensions/lfs": "workshop.extensions.lfs",
        "extensions/maturin": "workshop.extensions.maturin",
        "extensions/mkdocstrings": "workshop.extensions.mkdocstrings",
        "extensions/mypy": "workshop.extensions.mypy",
        "extensions/nanobind": "workshop.extensions.nanobind",
        "extensions/nextest": "workshop.extensions.nextest",
        "extensions/observatory": "workshop.extensions.observatory",
        "extensions/pages": "workshop.extensions.pages",
        "extensions/pyrefly": "workshop.extensions.pyrefly",
        "extensions/pytest": "workshop.extensions.pytest",
        "extensions/python": "workshop.extensions.python",
        "extensions/queue": "workshop.extensions.queue",
        "extensions/ruff": "workshop.extensions.ruff",
        "extensions/rumdl": "workshop.extensions.rumdl",
        "extensions/rust": "workshop.extensions.rust",
        "extensions/rustfmt": "workshop.extensions.rustfmt",
        "extensions/scikit-build-core": "workshop.extensions.scikit-build-core",
        "extensions/ssh": "workshop.extensions.ssh",
        "extensions/ty": "workshop.extensions.ty",
        "extensions/typos": "workshop.extensions.typos",
        "extensions/workflow": "workshop.extensions.workflow",
        "python/cbor": "python.cbor",
        "python/os": "python.os",
        "python/strongroom": "python.strongroom",
        "rust/cbor": "rust.cbor",
        "rust/os": "rust.os",
        "rust/strongroom": "rust.strongroom",
    }


def test_this_workspaces_links_resolve() -> None:
    assert link_problems(ROOT) == []
