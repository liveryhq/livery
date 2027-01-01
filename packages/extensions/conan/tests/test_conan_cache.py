"""Unit tests for Conan's ``[ci.cache]`` declaration and cache hooks."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import livery.tools as toolroom_tools
from extensions_conan_host import _bind_conan_sdk_host as _bind_conan_sdk_host
from livery.extensions.conan import _cache
from livery.workshop._extensions import installed_declaration

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


class _FakeConan:
    def __init__(self, *, code: int = 0, error: OSError | None = None) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
        self._code = code
        self._error = error

    def opts(self, **kwargs: Any) -> Any:
        def _invoke(*args: str) -> SimpleNamespace:
            self.calls.append((args, kwargs))
            if self._error is not None:
                raise self._error
            return SimpleNamespace(code=self._code)

        return _invoke


def test_conan_declares_slot_cache_with_hooks() -> None:
    decl = installed_declaration("conan")
    assert decl is not None
    meta = decl.ci_cache
    assert meta is not None
    assert meta.key_prefix == "conan"
    assert meta.env == "CONAN_HOME"
    assert meta.sharing == "slot"
    assert meta.path == "{place}/conan"
    assert meta.hash_files == ("packages/**/conanfile.py", "conanws.yml")
    assert meta.prepare is not None
    assert meta.prune is not None


def test_prepare_conan_cache_removes_credentials_and_keeps_binaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeConan()
    monkeypatch.setattr(toolroom_tools, "conan", fake)

    assert _cache.prepare_conan_cache(tmp_path / "missing") == ""

    conan_home = tmp_path / "conan"
    pkg_bin = conan_home / "p" / "b" / "acme123" / "p" / "libacme.a"
    pkg_bin.parent.mkdir(parents=True)
    pkg_bin.write_bytes(b"archive")
    (conan_home / "remotes.json").write_text("{}", encoding="utf-8")
    (conan_home / "credentials.json").write_text("secret", encoding="utf-8")

    note = _cache.prepare_conan_cache(conan_home)
    assert note == "conan cache: removed credentials; cleaned scratch"
    assert not (conan_home / "credentials.json").exists()
    assert (conan_home / "remotes.json").is_file()
    assert pkg_bin.read_bytes() == b"archive"
    assert [args for args, _ in fake.calls] == [
        ("remote", "logout", "*"),
        ("cache", "clean", "*", "-b", "-s", "-d"),
    ]
    assert all(
        kwargs["env"]["CONAN_HOME"] == str(conan_home) for _, kwargs in fake.calls
    )


def test_prepare_and_prune_conan_cache_handle_missing_tool_and_no_creds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeConan(error=FileNotFoundError("conan missing"))
    monkeypatch.setattr(toolroom_tools, "conan", fake)

    _cache.prune_conan_cache(tmp_path / "missing")
    conan_home = tmp_path / "conan"
    conan_home.mkdir()

    note = _cache.prepare_conan_cache(conan_home)
    assert note == "conan cache: no credentials; clean skipped"

    _cache.prune_conan_cache(conan_home)
    assert [args for args, _ in fake.calls] == [
        ("remote", "logout", "*"),
        ("cache", "clean", "*", "-b", "-s", "-d"),
        ("cache", "clean", "*", "-b", "-s", "-d"),
    ]


def test_conan_home_places_under_runner_temp_on_ci(tmp_path: Path) -> None:
    from livery.workshop._env_tasks import runner_placements

    decl = installed_declaration("conan")
    assert decl is not None
    conan_vars = [v for v in decl.env if v.name == "CONAN_HOME"]
    assert len(conan_vars) == 1
    assert conan_vars[0].value == "{place}/conan"
    assert conan_vars[0].always is True
    runner_temp = tmp_path / "d_refs_temp"
    runner_temp.mkdir()
    placed = runner_placements(
        {
            "GITHUB_ACTIONS": "true",
            "RUNNER_TEMP": str(runner_temp),
            "CONAN_HOME": r"C:\Users\runneradmin\.conan2",
        },
        conan_vars,
    )
    assert placed["CONAN_HOME"] == f"{runner_temp}/conan"
