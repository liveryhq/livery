"""Contract: a release tag is an annotated train receipt.

The train owns versions, tags, and receipts. A hand-cut tag creates
a state the release derivation does not model, so every
``packages/*`` tag must be an annotated tag whose message the train
wrote. A checkout without the tags (CI's shallow clone) sees an
empty list and proves nothing; the developer gate is where this
bites.
"""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# The one pre-rule tag, hand-cut lightweight on a docs commit while
# claiming the name. Tags are immutable once pushed, so it stays as
# it is; nothing may join it.
GRANDFATHERED_LIGHTWEIGHT = {"packages/workshop/v0.0.2"}


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    )
    return result.stdout


def _working_tree_dist_name(package: str, cache: dict[str, str]) -> str:
    """Distribution name from the current working tree's contract, cached."""
    if package not in cache:
        contract = ROOT / "packages" / package / "workshop.toml"
        cache[package] = (
            str(tomllib.loads(contract.read_text("utf-8")).get("name", ""))
            if contract.is_file()
            else ""
        )
    return cache[package]


def _dist_name_at_tag(tag: str, package: str) -> str:
    """Distribution name the package's contract carried at *tag*, or empty."""
    shown = subprocess.run(
        ["git", "show", f"{tag}:packages/{package}/workshop.toml"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if shown.returncode == 0:
        return str(tomllib.loads(shown.stdout).get("name", ""))
    return ""


def test_every_release_tag_is_an_annotated_train_receipt() -> None:
    listed = _git(
        "for-each-ref",
        "--format=%(refname:short)\t%(objecttype)\t%(contents:lines=1)",
        "refs/tags/packages/",
    )
    tree_names: dict[str, str] = {}
    for line in listed.splitlines():
        if not line:
            continue
        tag, kind, first_line = line.split("\t", 2)
        first_line = first_line.strip()
        if tag in GRANDFATHERED_LIGHTWEIGHT:
            assert kind == "commit", f"{tag}: the grandfather list is stale"
            continue
        assert kind == "tag", f"{tag}: lightweight; the train cuts annotated tags"
        if first_line == tag:
            continue
        _, package, version = tag.rsplit("/", 2)
        bare_version = version.lstrip("v")
        tree_name = _working_tree_dist_name(package, tree_names)
        if tree_name and first_line == f"{tree_name} {bare_version}":
            continue
        historical_name = _dist_name_at_tag(tag, package)
        receipts = {tag} | (
            {f"{historical_name} {bare_version}"} if historical_name else set()
        )
        assert first_line in receipts, (
            f"{tag}: message {first_line!r} is not a train receipt"
        )
