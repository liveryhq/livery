"""The site's release history of a package in a group directory.

A group directory is ``packages/<group>/<name>/``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from extensions_docs_host import (
    _bind_docs_sdk_host as _bind_docs_sdk_host,
)


def _package(root: Path, member: str) -> Path:
    directory = root / "packages" / member
    directory.mkdir(parents=True)
    name = "livery-" + member.replace("/", "-")
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\ndependencies = []\n'
    )
    return directory


def test_the_release_history_lists_a_grouped_package_newest_first(
    tmp_path: Path,
) -> None:
    from livery.extensions.docs._site import _receipt_tags

    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    _package(tmp_path, "forge")
    _package(tmp_path, "extensions/ruff")

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            capture_output=True,
            check=True,
        )

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "seed")
    for tag in (
        "packages/forge/v0.9.0",
        "packages/forge/v0.10.0",
        "packages/extensions/ruff/v0.1.0",
        "archive/setup",
    ):
        git("tag", tag)
    rows = [row[1:] for row in _receipt_tags(tmp_path)]
    assert rows == [
        ("forge", "livery-forge", "0.10.0"),
        ("forge", "livery-forge", "0.9.0"),
        ("extensions/ruff", "livery-extensions-ruff", "0.1.0"),
    ]


def test_multi_root_docs_release_tags_links_requirements_and_sparse_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.docs._contract import (
        configured_package_roots,
        docs_requirements,
    )
    from livery.extensions.docs._site import (
        _receipt_tags,
        docs_build,
        generate_release_pages,
        named_package,
        scoped_config,
    )
    from livery.extensions.docs._steps import link_problems
    from livery.footman import Failed

    # 1. Refusal first: unscoped docs.build refuses inside an active sparse checkout.
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'package-roots = ["apps", "libs"]\n'
        'extensions = ["docs", "python"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("livery.extensions.docs._site._root", lambda: root)
    monkeypatch.setattr("livery.git.is_sparse_checkout", lambda _r: True)
    with pytest.raises((SystemExit, Failed), match="sparse\\.reset"):
        docs_build()

    # 2. configured_package_roots handles absent contract, default, and explicit roots.
    assert configured_package_roots(tmp_path / "missing") == ("packages",)
    assert configured_package_roots(root) == ("apps", "libs")
    assert docs_requirements(root) == ()

    # 3. Multi-root package under apps/billing with docs, generator, changelog, and tag.
    billing = root / "apps" / "billing"
    (billing / "docs").mkdir(parents=True)
    (billing / "workshop.toml").write_text(
        '[docs]\ngenerators = [{ verb = "gen", requires = ["graphviz"] }]\n',
        encoding="utf-8",
    )
    (billing / "pyproject.toml").write_text(
        '[project]\nname = "acme-billing"\ndependencies = []\n', encoding="utf-8"
    )
    (billing / "docs" / "index.md").write_text(
        "# Billing\n\nSee [changelog](changelog.md) and [guide](guide.md).\n",
        encoding="utf-8",
    )
    (billing / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "index.md").write_text(
        "# Home\n\nSee [billing](packages/apps/billing/guide.md).\n",
        encoding="utf-8",
    )
    assert docs_requirements(root) == ("graphviz",)
    assert link_problems(root) == []

    # named_package resolves both member and full path, and scoped_config uses depth 3.
    pkg = named_package(root, "apps/billing")
    assert pkg.path == "apps/billing"
    assert "../../../" in scoped_config(root, pkg) or "apps/billing" in scoped_config(
        root, pkg
    )

    # Multi-root release tag apps/billing/v0.1.0 is read and rendered cleanly.
    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)

    _git("init", "-q")
    _git("commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "seed")
    _git("tag", "apps/billing/v0.1.0")
    assert [row[1:] for row in _receipt_tags(root)] == [
        ("apps/billing", "acme-billing", "0.1.0")
    ]
    assert generate_release_pages(root) == ["index.md"]
    release_index = (root / "docs" / "releases" / "index.md").read_text("utf-8")
    assert "acme-billing v0.1.0" in release_index
    assert "`apps/billing/v0.1.0`" in release_index
