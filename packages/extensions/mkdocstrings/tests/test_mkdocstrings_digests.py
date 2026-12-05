"""Tests for mkdocstrings per-package content-addressed source digests."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from livery.extensions.mkdocstrings._digests import digester
from livery.workshop import Package


def _pkg(
    root: Path, member: str, *, dist: str = "", deps: Sequence[str] = ()
) -> Package:
    directory = root / "packages" / member
    directory.mkdir(parents=True, exist_ok=True)
    if dist:
        dep_lines = ", ".join(f'"{d}"' for d in deps)
        (directory / "pyproject.toml").write_text(
            f'[project]\nname = "{dist}"\ndependencies = [{dep_lines}]\n',
            encoding="utf-8",
        )
    return Package(
        directory=directory,
        path=f"packages/{member}",
        name=dist or f"acme-{member}",
        depends=(),
    )


def test_digester_tracks_own_and_transitive_sources_and_ignores_unrelated(
    tmp_path: Path,
) -> None:
    base = _pkg(tmp_path, "base", dist="acme-base")
    (base.directory / "src" / "acme").mkdir(parents=True)
    (base.directory / "src" / "acme" / "base.py").write_text("A = 1\n")
    (base.directory / "src" / "acme" / "notes.txt").write_text("ignored\n")
    (base.directory / "src" / "acme" / "__pycache__").mkdir()
    (base.directory / "src" / "acme" / "__pycache__" / "base.py").write_text("x\n")

    mid = _pkg(
        tmp_path,
        "mid",
        dist="acme-mid",
        deps=["acme_base>=1.0", "external-lib>=2.0", "!!!invalid"],
    )
    (mid.directory / "src" / "acme").mkdir(parents=True)
    (mid.directory / "src" / "acme" / "mid.py").write_text("B = 1\n")

    leaf = _pkg(tmp_path, "leaf", dist="acme-leaf", deps=["acme-base", "acme-mid"])
    (leaf.directory / "src" / "acme").mkdir(parents=True)
    (leaf.directory / "src" / "acme" / "leaf.py").write_text("C = 1\n")

    other = _pkg(tmp_path, "other", dist="acme-other")
    (other.directory / "src" / "acme").mkdir(parents=True)
    (other.directory / "src" / "acme" / "other.py").write_text("D = 1\n")

    bare = _pkg(tmp_path, "bare")  # no pyproject.toml
    empty_toml = _pkg(tmp_path, "empty")
    (empty_toml.directory / "pyproject.toml").write_text("[tool.x]\na = 1\n")
    non_str = _pkg(tmp_path, "nonstr")
    (non_str.directory / "pyproject.toml").write_text("[project]\nname = 123\n")

    packages = (base, mid, leaf, other, bare, empty_toml, non_str)
    factory = digester(tmp_path)
    page_digest = factory(tmp_path, packages)

    # Plain prose has no mkdocstrings directive -> empty digest.
    assert page_digest(leaf, "# Hello\n") == ""

    d_leaf_1 = page_digest(leaf, "# Leaf\n\n::: acme.leaf\n")
    d_other_1 = page_digest(other, "# Other\n\n::: acme.other\n")
    assert d_leaf_1
    assert d_other_1
    # Cached package state returns identical digest on repeat call.
    assert page_digest(leaf, "# Leaf\n\n::: acme.leaf\n") == d_leaf_1

    # Editing base moves leaf's transitive digest, NOT other's.
    (base.directory / "src" / "acme" / "base.py").write_text("A = 2\n")
    page_digest_2 = factory(tmp_path, packages)
    assert page_digest_2(leaf, "::: acme.leaf\n") != d_leaf_1
    assert page_digest_2(other, "::: acme.other\n") == d_other_1


def test_digester_scopes_extra_path_stub_targets_per_file(tmp_path: Path) -> None:
    directory = tmp_path / "packages" / "tools"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "pyproject.toml").write_text(
        '[project]\nname = "acme-tools"\ndependencies = []\n',
        encoding="utf-8",
    )
    tools = Package(
        directory=directory,
        path="packages/tools",
        name="acme-tools",
        depends=(),
        step_options=(
            ("phases.docs.mkdocstrings", (("paths", ["stubs", "missing"]),)),
        ),
    )
    (tools.directory / "src" / "acme").mkdir(parents=True)
    (tools.directory / "src" / "acme" / "tools.py").write_text("X = 1\n")
    stubs = tools.directory / "stubs" / "tool_stubs"
    stubs.mkdir(parents=True)
    (stubs / "alpha.pyi").write_text("class Alpha: ...\n")
    (stubs / "beta.py").write_text("class Beta: ...\n")

    factory = digester(tmp_path)
    d1 = factory(tmp_path, (tools,))
    alpha_1 = d1(tools, "::: tool_stubs.alpha.Alpha\n")
    beta_1 = d1(tools, "::: tool_stubs.beta.Beta\n")
    fallback_1 = d1(tools, "::: acme.tools\n")

    # Editing alpha.pyi invalidates alpha and fallback, NOT beta!
    (stubs / "alpha.pyi").write_text("class Alpha:\n    '''updated'''\n")
    d2 = factory(tmp_path, (tools,))
    assert d2(tools, "::: tool_stubs.alpha.Alpha\n") != alpha_1
    assert d2(tools, "::: tool_stubs.beta.Beta\n") == beta_1
    assert d2(tools, "::: acme.tools\n") != fallback_1
