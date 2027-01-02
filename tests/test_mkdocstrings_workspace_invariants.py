"""Checkout-wide workspace invariants for the mkdocstrings extension."""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from livery.extensions.docs._site import (
    named_package,
    scoped_config,
    zensical_config,
)
from livery.workshop import _extensions
from livery.workshop._sdk_host import bind_workshop_host

#: This repository's root, which the tests named for this workspace read.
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


def _handlers(config: str) -> dict[str, Any]:
    """The handler tables of an assembled config, by handler; empty without."""
    project: dict[str, Any] = tomllib.loads(config)["project"]
    plugins: dict[str, Any] = project.get("plugins", {})
    handlers: dict[str, Any] = plugins.get("mkdocstrings", {}).get("handlers", {})
    return handlers


@pytest.fixture
def no_development_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """Assemble this repository's site config without its development section.

    The development section renders the verbs fragment through this
    repository's own fm, which syncs a checkout that never synced: a
    release leg's fresh clone, whose links would then point into the
    leg's scratch venv. The tests that take this read the handler,
    never the development section.
    """
    monkeypatch.setattr(
        "livery.extensions.docs._site.development_nav_lines", lambda root: []
    )


#: The python handler's options as this repository's site renders them.
_HANDLER_OPTIONS = {
    "docstring_style": "google",
    "show_if_no_docstring": True,
    "show_root_heading": True,
    "show_root_full_path": True,
    "separate_signature": True,
    "show_signature_annotations": True,
    "signature_crossrefs": True,
    "members_order": "source",
    "merge_init_into_class": True,
    "summary": True,
    "heading_level": 2,
}

#: The inventory every python reference here resolves against.
_PYTHON_INVENTORY = "https://docs.python.org/3/objects.inv"


def test_this_workspaces_handler_reads_the_documented_members_and_tools_stubs(
    no_development_section: None,
) -> None:
    """The handler of this repository's site, and of tools' preview.

    A path for each member that ships python modules, in the packages'
    order, with tools' rendered stubs after its sources. footman
    declines its reference, and the members that ship no module give
    no path: clang-format, mypy, pyrefly, ruff and ty. No extension here
    answers the members policy, so the options carry no filter.
    """
    from livery.workshop._extensions import installed_set

    # The site is read from this checkout's packages, whose contracts
    # read right only beside every extension the workspace mounts.
    _skip_unless_installed(*installed_set(ROOT))
    assert _handlers(zensical_config(ROOT)) == {
        "python": {
            "paths": [
                *(["packages/ci/src"] if (ROOT / "packages" / "ci").is_dir() else []),
                "packages/extensions/benchmarks/src",
                "packages/extensions/cloudflare/src",
                "packages/extensions/conan/src",
                "packages/extensions/coverage/src",
                "packages/extensions/cpp/src",
                "packages/extensions/docs/src",
                "packages/extensions/issues/src",
                "packages/extensions/maturin/src",
                "packages/extensions/observatory/src",
                "packages/extensions/python/src",
                "packages/extensions/queue/src",
                "packages/extensions/rust/src",
                "packages/extensions/ssh/src",
                "packages/extensions/workflow/src",
                "packages/forge/src",
                "packages/git/src",
                "packages/lodge/src",
                "packages/python/cbor/src",
                "packages/python/os/src",
                "packages/python/strongroom/src",
                "packages/strongroom/src",
                "packages/toolroom/src",
                "packages/toolroom-registry/src",
                "packages/tools/src",
                "packages/tools/docs/_generated/stubs",
                "packages/workshop/src",
                "packages/workshop-e2e/src",
                "packages/workshop-sdk/src",
            ],
            "inventories": [_PYTHON_INVENTORY],
            "options": _HANDLER_OPTIONS,
        }
    }
    # The preview reads the same paths from two levels down, and
    # resolves the rest of the site through its published inventory.
    preview = scoped_config(ROOT, named_package(ROOT, "tools"))
    assert _handlers(preview) == {
        "python": {
            "paths": [
                "../../packages/tools/src",
                "../../packages/tools/docs/_generated/stubs",
            ],
            "inventories": [
                _PYTHON_INVENTORY,
                "https://docs.livery.sh/objects.inv",
            ],
            "options": _HANDLER_OPTIONS,
        }
    }
