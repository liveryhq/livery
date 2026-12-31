"""Monorepo-level rendered tool configuration and key delegation invariants."""

from __future__ import annotations

import configparser
import json
import re
import shutil
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest

import livery.tools as tools

ROOT = Path(__file__).resolve().parents[1]


def _jsonc(text: str) -> dict[str, object]:
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("//")]
    loaded: dict[str, object] = json.loads(
        re.sub(r",(\s*[}\]])", r"\1", "\n".join(lines))
    )
    return loaded


def test_this_repository_s_basedpyright_config() -> None:
    text = (ROOT / "pyrightconfig.json").read_text(encoding="utf-8")
    written = _jsonc(text)
    assert written["venv"] == ".venv"
    region = text.index("-- workshop: region settings")
    assert text.index('"executionEnvironments"') > region
    assert text.index('"typeCheckingMode"') < region
    assert "[tool.basedpyright]" not in (ROOT / "pyproject.toml").read_text("utf-8")


def test_this_repository_s_mypy_config() -> None:
    written = configparser.ConfigParser()
    written.read_string((ROOT / "mypy.ini").read_text(encoding="utf-8"))
    assert "packages/extensions/mypy/src," in written["mypy"]["mypy_path"].split()
    assert "[tool.mypy]" not in (ROOT / "pyproject.toml").read_text("utf-8")
    assert ".mypy_cache" not in (ROOT / ".gitignore").read_text("utf-8")


def test_this_repository_s_pyrefly_config() -> None:
    written = tomllib.loads((ROOT / "pyrefly.toml").read_text(encoding="utf-8"))
    assert written["project-includes"] == ["packages/**/src"]
    assert "packages/tools-site" in written["project-excludes"]
    assert "packages/website" in written["project-excludes"]
    assert written["search-path"] == ["typings"]
    assert "[tool.pyrefly]" not in (ROOT / "pyproject.toml").read_text("utf-8")


def test_this_repository_s_ty_config() -> None:
    written = tomllib.loads((ROOT / "ty.toml").read_text(encoding="utf-8"))
    assert written["src"]["include"] == ["packages/**/src"]
    assert "packages/tools-site" in written["src"]["exclude"]
    assert "packages/website" in written["src"]["exclude"]
    assert written["environment"]["extra-paths"] == ["typings"]
    assert "[tool.ty]" not in (ROOT / "pyproject.toml").read_text("utf-8")


def test_this_repository_s_ruff_config() -> None:
    written = (ROOT / "ruff.toml").read_text(encoding="utf-8")
    assert '"packages/**/tests/**" = ["D1"]' in written
    assert '"tests/**" = ["D1"]' in written
    assert "[lint.extend-per-file-ignores]" in written
    if shutil.which("ruff") is None:
        pytest.skip("no ruff on PATH to verify live --show-settings")

    def settings(path: str) -> str:
        shown = tools.ruff.opts(cwd=ROOT, nofail=True, recorded=False)(
            "check", "--show-settings", path
        )
        return shown.stdout

    root_file = settings("packages/workshop/src/livery/workshop/__init__.py")
    assert f'Settings path: "{ROOT / "ruff.toml"}"' in root_file
    cache = f'cache_dir = "{ROOT / ".workshop" / ".cache" / "ruff"}"'
    assert cache in root_file
    package_file = settings("packages/footman/src/livery/footman/__init__.py")
    assert f'Settings path: "{ROOT / "packages/footman/ruff.toml"}"' in package_file
    assert cache in package_file


def test_committed_toolroom_keys_verify_under_default_roots() -> None:
    from livery.toolroom import (
        DEFAULT_INDEX_KEYS,
        validate_public_key,
        verify_keys_document,
    )

    repo_keys = ROOT / "packages" / "toolroom-registry" / "keys.cbor"
    assert repo_keys.is_file()
    active = verify_keys_document(
        repo_keys.read_bytes(),
        DEFAULT_INDEX_KEYS,
        now=datetime(2026, 12, 1, tzinfo=UTC),
    )
    assert active
    for delegated_pub in active.values():
        validate_public_key(delegated_pub)


def test_committed_toolroom_records_match_schema_and_resolve() -> None:
    from livery.toolroom import Record, records_in, resolve, schema

    records_dir = ROOT / "packages" / "toolroom-registry" / "records"
    assert (
        json.loads((records_dir / "record.schema.json").read_text("utf-8")) == schema()
    )
    paths = records_in(records_dir)
    names = [path.stem for path in paths]
    assert {"bun", "eclint", "git", "prek", "tea", "ty", "uv"} <= set(names)
    for name, path in zip(names, paths, strict=True):
        record = Record.load(path)
        assert record.versions, name
        for version in record.versions:
            for host in record.hosts_of(version):
                deployment = resolve(record, version, host)
                assert deployment.url and deployment.sha256, (name, version, host)
                if record.extends:
                    assert record.extends in names, (name, record.extends)
                    assert (
                        not deployment.paths
                        and not deployment.entry_points
                        and not deployment.env
                    ), (name, version)
                    continue
                if record.kind == "download" and not deployment.entry_points:
                    assert deployment.env and not deployment.paths, (name, version)
                    continue
                assert deployment.paths, (name, version, host)
                if deployment.file:
                    assert deployment.file in deployment.entry_points, (
                        name,
                        version,
                        host,
                    )
