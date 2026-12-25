"""Workspace, preset-seeding, and tool-provisioning helpers for maturin tests."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

#: Root of this livery checkout, for locating toolroom records in guarded live tests.
REPO_ROOT = Path(__file__).resolve().parents[4]

#: Scratch workspace `[workspace]` table matching this repository's identity.
IDENTITY = (
    'name = "livery"\n'
    'description = "The livery ecosystem monorepo (virtual root)."\n'
    'namespace = "livery"\n'
    'authors = [{ name = "Willem Kokke", email = "mail@willem.net" }]\n'
    'copyright-year = "2026"\n'
)

#: Seed data defaults passed to `create_package` when tests omit fields.
SEED_DEFAULTS: dict[str, Any] = {
    "project_name": "livery",
    "project_description": "The livery ecosystem monorepo (virtual root).",
    "namespace_package": "livery",
    "author_name": "Willem Kokke",
    "author_email": "mail@willem.net",
    "copyright_year": "2026",
    "runner_prog": "fm",
    "python_floor": "3.11",
    "forge_kind": "github",
    "forge_owner": "",
    "forge_url": "",
}


def seed_into(destination: Path, template: str, data: Mapping[str, Any]) -> Path:
    """Write starter files from *template* into *destination*."""
    from livery.workshop._identity import default_description
    from livery.workshop._scaffolding import (
        available_templates,
        chain_needs,
        create_package,
        derived,
        template_chain,
    )

    full = {**SEED_DEFAULTS, **data}
    full.setdefault(
        "package_description",
        default_description(full["package_name"], full["project_name"]),
    )
    full.update(derived(full))
    templates = available_templates(within=("maturin", "rust", "python", "cpp"))
    listed = ", ".join(
        f'"{name}"' for name in chain_needs(template_chain(template, templates))
    )
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        (root / "workshop.toml").write_text(
            "[workspace]\n" + IDENTITY + f"extensions = [{listed}]\n",
            encoding="utf-8",
        )
        create_package(root, destination, template, full)
    return destination


@contextmanager
def jobs_restored() -> Iterator[None]:
    """Restore contributed trigger jobs after the block."""
    from livery.workshop import _triggers

    state = _triggers.snapshot()
    try:
        yield
    finally:
        _triggers.restore(state)


@pytest.fixture
def maturin_jobs() -> Iterator[None]:
    """Register ``maturin``'s trigger jobs for the duration of one test."""
    from livery.workshop._extensions import declaration, register_jobs

    found = declaration("maturin")
    assert found is not None
    with jobs_restored():
        register_jobs("maturin", found.additions.jobs)
        yield
