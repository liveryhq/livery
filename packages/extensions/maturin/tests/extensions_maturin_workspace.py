"""Workspace, preset-seeding, and tool-provisioning helpers for maturin tests."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from livery.toolroom.env import Home, Record, Store, StoreError, resolve
from livery.workshop import store_home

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


def provision_tool(
    root: Path, tool_name: str, version: str, *, offline: bool = True
) -> bool:
    """Materialize a toolroom receipt into *root* if *tool_name* is in the store."""
    home: Home = store_home()
    store = Store(home, offline=offline)
    record_file = (
        REPO_ROOT / "packages" / "toolroom-registry" / "records" / f"{tool_name}.jsonl"
    )
    if not record_file.is_file():
        return False
    record = Record.load(record_file)
    deployment = resolve(record, version, store.host)
    if deployment is None:
        return False
    try:
        ensured = store.supply(tool_name, record.kind, version, deployment)
    except (StoreError, OSError):
        return False
    receipt_dir = root / ".toolenv" / "receipts"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": 1,
        "tool": tool_name,
        "version": version,
        "host": store.host,
        "kind": record.kind,
        "mode": "path",
        "deployment": str(deployment.digest()),
        "tool_dir": str(ensured.tool_dir),
        "paths": [str(p) for p in ensured.paths],
        "env": dict(ensured.env),
        "entry_points": list(deployment.entry_points),
        "source": "store",
        "answered": "",
        "stamp": {},
    }
    (receipt_dir / f"{tool_name}.json").write_text(
        json.dumps(receipt, indent=2), encoding="utf-8"
    )
    return True
