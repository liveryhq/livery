"""Tests for ``[extension] tags``, origin classification, and ``fm extensions``."""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery.footman import Failed
from livery.workshop import _extensions, _tasks
from livery.workshop._declaration import (
    TAG_PATTERN,
    DeclarationError,
    declaration_meta,
    read,
)

CORE_TAGS: frozenset[str] = frozenset(
    {
        "python",
        "cpp",
        "rust",
        "web",
        "markdown",
        "linter",
        "formatter",
        "typechecker",
        "testing",
        "coverage",
        "build",
        "packaging",
        "bindings",
        "docs",
        "deploy",
        "workflow",
        "git",
        "ai",
        "dx",
    }
)


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """An importable package ``tag_test_ext`` for declaration tests."""
    directory = tmp_path / "site" / "tag_test_ext"
    directory.mkdir(parents=True)
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    importlib.invalidate_caches()
    yield directory
    sys.modules.pop("tag_test_ext", None)


def test_valid_core_and_custom_tags_parse_in_order(package: Path) -> None:
    (package / "extension.toml").write_text(
        "[extension]\n"
        'description = "Rust checks."\n'
        'tags = ["rust", "linter", "unreal-engine"]\n'
        "api-version = 1\n",
        encoding="utf-8",
    )
    decl = read("rust", "tag_test_ext")
    assert decl is not None
    assert decl.tags == ("rust", "linter", "unreal-engine")

    meta = declaration_meta("rust", "tag_test_ext")
    assert meta is not None
    assert meta.tags == ("rust", "linter", "unreal-engine")
    assert meta.description == "Rust checks."


@pytest.mark.parametrize(
    "bad_tag",
    ["Python", "my_tag", "has space", "-leading", "trailing-", "double--dash", ""],
)
def test_invalid_tag_syntax_refused(package: Path, bad_tag: str) -> None:
    (package / "extension.toml").write_text(
        f'[extension]\ntags = ["{bad_tag}"]\napi-version = 1\n',
        encoding="utf-8",
    )
    with pytest.raises(DeclarationError, match="lowercase kebab-case"):
        read("bad", "tag_test_ext")
    with pytest.raises(DeclarationError, match="lowercase kebab-case"):
        declaration_meta("bad", "tag_test_ext")


def test_duplicate_tags_refused(package: Path) -> None:
    (package / "extension.toml").write_text(
        '[extension]\ntags = ["python", "linter", "python"]\napi-version = 1\n',
        encoding="utf-8",
    )
    with pytest.raises(DeclarationError, match="more than once"):
        read("dup", "tag_test_ext")
    with pytest.raises(DeclarationError, match="more than once"):
        declaration_meta("dup", "tag_test_ext")


def test_all_official_extensions_have_valid_core_tags() -> None:
    import tomllib

    repo_root = Path(__file__).resolve().parents[3]
    files = sorted((repo_root / "packages/extensions").glob("*/src/**/extension.toml"))
    assert len(files) >= 30
    for path in files:
        data = tomllib.loads(path.read_text("utf-8"))
        tags = data.get("extension", {}).get("tags", [])
        assert tags, f"{path} must declare non-empty [extension] tags"
        assert len(tags) == len(set(tags)), f"{path} has duplicate tags"
        for tag in tags:
            assert TAG_PATTERN.match(tag), f"{path} has invalid tag {tag!r}"
            assert tag in CORE_TAGS, (
                f"official extension {path} uses non-core tag {tag!r}"
            )


def _fake_entry(name: str, module: str, dist_name: str) -> Any:
    return SimpleNamespace(
        name=name,
        value=module,
        group=_extensions.GROUP,
        dist=SimpleNamespace(name=dist_name),
    )


def test_extension_origin_and_query_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["ruff", "local-lint"]\n',
        encoding="utf-8",
    )

    site_dir = tmp_path / "site"
    local_dir = root / "packages" / "local-lint" / "src" / "local_lint_ext"
    ruff_dir = site_dir / "fake_ruff_ext"
    third_dir = site_dir / "acme_rust_ext"
    for directory in (local_dir, ruff_dir, third_dir):
        directory.mkdir(parents=True)

    (ruff_dir / "extension.toml").write_text(
        "[extension]\n"
        'description = "Ruff formatter and linter."\n'
        'tags = ["python", "linter", "formatter"]\n'
        "api-version = 1\n"
        "[toolroom]\n"
        'requires = ["ruff"]\n',
        encoding="utf-8",
    )
    (local_dir / "extension.toml").write_text(
        "[extension]\n"
        'description = "Internal lint rules."\n'
        'tags = ["linter", "dx"]\n'
        "api-version = 1\n",
        encoding="utf-8",
    )
    (third_dir / "extension.toml").write_text(
        "[extension]\n"
        'description = "Cargo clippy checks for Rust."\n'
        'tags = ["rust", "linter"]\n'
        "api-version = 1\n",
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(site_dir))
    monkeypatch.syspath_prepend(str(root / "packages" / "local-lint" / "src"))
    importlib.invalidate_caches()

    entries = {
        "ruff": _fake_entry("ruff", "fake_ruff_ext", "livery-extensions-ruff"),
        "local-lint": _fake_entry("local-lint", "local_lint_ext", "my-local-lint"),
        "acme.rust": _fake_entry("acme.rust", "acme_rust_ext", "acme-workshop-rust"),
    }
    monkeypatch.setattr(_extensions, "_declared", lambda: entries)

    assert _extensions.extension_origin("ruff", root=root) == "official"
    assert _extensions.extension_origin("local-lint", root=root) == "local"
    assert _extensions.extension_origin("acme.rust", root=root) == "third-party"

    listed = _extensions.query_extensions(root)
    assert [item.name for item in listed] == ["local-lint", "ruff"]
    assert all(item.listed for item in listed)

    all_items = _extensions.query_extensions(root, include_all=True)
    assert [item.name for item in all_items] == ["acme.rust", "local-lint", "ruff"]
    assert all_items[0].listed is False

    by_tag = _extensions.query_extensions(
        root, include_all=True, tag="python, formatter"
    )
    assert [item.name for item in by_tag] == ["ruff"]

    by_search = _extensions.query_extensions(root, include_all=True, search="clippy")
    assert [item.name for item in by_search] == ["acme.rust"]

    by_origin = _extensions.query_extensions(
        root, include_all=True, origin="third-party"
    )
    assert [item.name for item in by_origin] == ["acme.rust"]

    with pytest.raises(ValueError, match="unknown origin"):
        _extensions.query_extensions(root, origin="bogus")

    rendered_json = _extensions.format_extension_query(by_origin, as_json=True)
    parsed = json.loads("\n".join(rendered_json))
    assert parsed == [
        {
            "name": "acme.rust",
            "description": "Cargo clippy checks for Rust.",
            "tags": ["rust", "linter"],
            "origin": "third-party",
            "distribution": "acme-workshop-rust",
            "listed": False,
            "requires": [],
            "for_targets": [],
            "tools": [],
        }
    ]

    rendered_text = _extensions.format_extension_query(all_items)
    assert "  acme.rust [third-party] (available)" in rendered_text
    assert "    tags: rust, linter" in rendered_text
    assert _extensions.format_extension_query([]) == ["  (no matching extensions)"]


def test_extensions_task_cli_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["ruff"]\n',
        encoding="utf-8",
    )
    site_dir = tmp_path / "site"
    ruff_dir = site_dir / "cli_ruff_ext"
    ruff_dir.mkdir(parents=True)
    (ruff_dir / "extension.toml").write_text(
        "[extension]\n"
        'description = "Ruff checks."\n'
        'tags = ["python", "linter"]\n'
        "api-version = 1\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(site_dir))
    importlib.invalidate_caches()

    entries = {
        "ruff": _fake_entry("ruff", "cli_ruff_ext", "livery-extensions-ruff"),
    }
    monkeypatch.setattr(_extensions, "_declared", lambda: entries)
    monkeypatch.chdir(root)

    payload = _tasks.extensions(tag="python")
    out = capsys.readouterr().out
    assert "ruff [official]" in out
    assert len(payload) == 1
    assert payload[0]["name"] == "ruff"
    assert payload[0]["tags"] == ["python", "linter"]

    with pytest.raises(Failed, match="unknown origin"):
        _tasks.extensions(origin="invalid")
