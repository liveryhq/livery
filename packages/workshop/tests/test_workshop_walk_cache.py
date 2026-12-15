"""Tests for in-process walk caches (entry points, TOML contracts, category regexes)."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest

from livery.footman import _entries
from livery.workshop import _categories, _contract, _test_guard
from livery.workshop._packages import Package


def test_contract_cache_propagates_missing_file_error(tmp_path: Path) -> None:
    """Refusal first: missing contract file raises FileNotFoundError."""
    _contract.forget_contracts()
    with pytest.raises(FileNotFoundError):
        _contract.load_contract(tmp_path / "workshop.toml")
    with pytest.raises(FileNotFoundError):
        _contract.load_contract(tmp_path / "workshop.toml", raw=True)


def test_contract_cache_returns_isolated_deep_copy_and_invalidates_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutating a returned contract dict never corrupts cache; edits invalidate."""
    _contract.forget_contracts()
    contract_path = tmp_path / "workshop.toml"
    contract_path.write_text(
        '[workspace]\nname = "demo"\nextensions = []\n', encoding="utf-8"
    )

    real_loads = tomllib.loads
    parse_calls = 0

    def counting_loads(text: str) -> dict[str, object]:
        nonlocal parse_calls
        parse_calls += 1
        return real_loads(text)

    monkeypatch.setattr(tomllib, "loads", counting_loads)

    first = _contract.load_contract(contract_path)
    calls_after_first = parse_calls
    assert calls_after_first >= 1
    first["workspace"]["name"] = "MUTATED"
    first["injected"] = {"bad": True}

    second = _contract.load_contract(contract_path)
    assert second["workspace"]["name"] == "demo"
    assert "injected" not in second
    assert parse_calls == calls_after_first

    # Raw mode also caches and isolates mutations.
    raw_first = _contract.load_contract(contract_path, raw=True)
    raw_first["workspace"]["name"] = "MUTATED-RAW"
    raw_second = _contract.load_contract(contract_path, raw=True)
    assert raw_second["workspace"]["name"] == "demo"
    assert parse_calls == calls_after_first

    # Editing the file invalidates both caches immediately.
    contract_path.write_text(
        '[workspace]\nname = "demo-updated"\nextensions = []\n', encoding="utf-8"
    )
    st = contract_path.stat()
    os.utime(contract_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    third = _contract.load_contract(contract_path)
    assert third["workspace"]["name"] == "demo-updated"
    assert parse_calls > calls_after_first


def test_category_regex_and_rule_caches_preserve_refusals_and_cache_hits(
    tmp_path: Path,
) -> None:
    """`_regex` and `specificity` reuse cached values; ambiguous rules still refuse."""
    _categories.clear_category_caches()

    p1 = _categories._regex("tests/**/test_*.py")  # pyright: ignore[reportPrivateUsage]
    p2 = _categories._regex("tests/**/test_*.py")  # pyright: ignore[reportPrivateUsage]
    assert p1 is p2
    info = _categories._regex.cache_info()  # pyright: ignore[reportPrivateUsage]
    assert info.hits >= 1
    assert info.misses == 1

    s1 = _categories.specificity("tests/**/test_*.py")
    s2 = _categories.specificity("tests/**/test_*.py")
    assert s1 == s2
    assert _categories.specificity.cache_info().hits >= 1

    # Workspace rules and package exceptions still classify identically.
    pkg = Package(
        directory=tmp_path / "packages" / "demo",
        path="packages/demo",
        name="demo",
        depends=(),
        extensions=(),
        categories=(("vendored", ("docs/vendor/**",)),),
    )
    assert _categories.category_of(pkg, "docs/vendor/a.md").name == "vendored"
    assert _categories.category_of(pkg, "docs/guide.md").name == "prose"
    assert _categories.category_of(pkg, "unknown.toml").name == "configuration"


def test_test_guard_clears_walk_caches_on_exit(tmp_path: Path) -> None:
    """Exiting `mount_state_stays` clears entry-point, contract, and category caches."""
    contract_path = tmp_path / "workshop.toml"
    contract_path.write_text("[workspace]\nextensions = []\n", encoding="utf-8")

    with _test_guard.mount_state_stays():
        _entries.installed_entry_points("footman.plugins")
        _contract.load_contract(contract_path)
        _categories._regex("src/**/*.py")  # pyright: ignore[reportPrivateUsage]
        assert _entries._SCAN is not None  # pyright: ignore[reportPrivateUsage]
        assert len(_contract._CONTRACTS) > 0  # pyright: ignore[reportPrivateUsage]
        assert _categories._regex.cache_info().currsize > 0  # pyright: ignore[reportPrivateUsage]

    assert _entries._SCAN is None  # pyright: ignore[reportPrivateUsage]
    assert len(_contract._CONTRACTS) == 0  # pyright: ignore[reportPrivateUsage]
    assert len(_contract._PARSED_TOML) == 0  # pyright: ignore[reportPrivateUsage]
    assert _categories._regex.cache_info().currsize == 0  # pyright: ignore[reportPrivateUsage]
