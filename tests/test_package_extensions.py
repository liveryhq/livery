"""Every package of this workspace derives its extensions without contract keys.

Extensions live solely in root ``[workspace] extensions``, and native manifests
own package ``name`` and ``description``. Every discovered package must derive
a non-empty extension set, and no member ``workshop.toml`` may declare retired
``extensions`` or duplicate ``name``/``description``.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from livery.workshop import discover_packages

ROOT = Path(__file__).resolve().parents[1]


def test_every_package_here_derives_its_extensions_without_retired_keys() -> None:
    packages = discover_packages(ROOT)
    unlisted = [package.path for package in packages if not package.extensions]
    assert unlisted == [], (
        f"these packages derived no extensions from native manifests: {unlisted}"
    )
    forbidden: list[str] = []
    for package in packages:
        contract = package.directory / "workshop.toml"
        if not contract.is_file():
            continue
        data = tomllib.loads(contract.read_text("utf-8"))
        for key in ("extensions", "name", "description"):
            if key in data:
                forbidden.append(f"{package.path}/workshop.toml: {key}")
    assert forbidden == [], (
        f"member workshop.toml files carry retired/duplicate keys: {forbidden}"
    )
