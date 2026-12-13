"""Contract validation for package ``[tests] reads`` declarations (Phase C4)."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop._packages import _validate_test_reads, discover_packages


def _make_pkg(tmp_path: Path, extra_toml: str) -> Path:
    (tmp_path / "workshop.toml").write_text("[workspace]\n")
    pkg = tmp_path / "packages" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        f'extensions = []\nname = "acme-demo"\n{extra_toml}'
    )
    return tmp_path


# --- Refusals first ----------------------------------------------------------


def test_non_list_tests_reads_refuses_in_contract_schema(tmp_path: Path) -> None:
    """A scalar under [tests] reads fails schema validation."""
    root = _make_pkg(tmp_path, '[tests]\nreads = "fixtures/data.txt"\n')
    with pytest.raises(Failed, match="tests\\.reads"):
        discover_packages(root)


@pytest.mark.parametrize(
    "bad_pattern",
    [
        "",
        "   ",
        "/etc/passwd",
        "///etc/passwd",
        "//",
        "C:/Windows/win.ini",
        "../outside.txt",
        "sub/../../escape.txt",
        "//../outside.txt",
    ],
)
def test_invalid_tests_reads_patterns_refuse_naming_package(
    tmp_path: Path, bad_pattern: str
) -> None:
    """Empty, absolute, or parent-traversing [tests] reads patterns refuse."""
    root = _make_pkg(tmp_path, f'[tests]\nreads = ["{bad_pattern}"]\n')
    with pytest.raises(ValueError, match=r"demo: \[tests\] reads"):
        discover_packages(root)


def test_validate_test_reads_direct_type_refusals() -> None:
    """Direct validation refuses non-list and non-string entries."""
    with pytest.raises(ValueError, match=r"demo: \[tests\] reads must be a list"):
        _validate_test_reads("demo", "single.txt")
    with pytest.raises(ValueError, match=r"demo: \[tests\] reads contains an empty"):
        _validate_test_reads("demo", [123])


# --- Happy path --------------------------------------------------------------


def test_valid_tests_reads_parse_onto_package(tmp_path: Path) -> None:
    """Valid package-relative, glob, and //-root-relative patterns parse cleanly."""
    root = _make_pkg(
        tmp_path,
        '[tests]\nreads = ["fixtures/banner.txt", "data/**", "//workshop.toml"]\n',
    )
    packages = discover_packages(root)
    assert len(packages) == 1
    assert packages[0].test_reads == (
        "fixtures/banner.txt",
        "data/**",
        "//workshop.toml",
    )


def test_root_tests_selection_inherits_to_packages_and_allows_overrides(
    tmp_path: Path,
) -> None:
    """Packages inherit root [tests] selection and may override it individually."""
    # Refusal first: invalid root [tests] selection fails discovery.
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\n\n[tests]\nselection = "bad"\n'
    )
    pkg_a = tmp_path / "packages" / "alpha"
    pkg_a.mkdir(parents=True)
    (pkg_a / "workshop.toml").write_text('extensions = []\nname = "acme-alpha"\n')
    with pytest.raises(ValueError, match=r"\.: \[tests\] selection 'bad'"):
        discover_packages(tmp_path)

    # Without root [tests] selection, packages default to shadow.
    (tmp_path / "workshop.toml").write_text("[workspace]\n")
    assert discover_packages(tmp_path)[0].test_selection == "shadow"

    # With root [tests] selection = "on", packages inherit "on" unless overridden.
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\n\n[tests]\nselection = "on"\n'
    )
    pkg_b = tmp_path / "packages" / "beta"
    pkg_b.mkdir(parents=True)
    (pkg_b / "workshop.toml").write_text(
        'extensions = []\nname = "acme-beta"\n\n[tests]\nselection = "shadow"\n'
    )
    pkg_c = tmp_path / "packages" / "gamma"
    pkg_c.mkdir(parents=True)
    (pkg_c / "workshop.toml").write_text(
        'extensions = []\nname = "acme-gamma"\n\n[tests]\nselection = "off"\n'
    )
    by_name = {pkg.name: pkg.test_selection for pkg in discover_packages(tmp_path)}
    assert by_name == {
        "acme-alpha": "on",
        "acme-beta": "shadow",
        "acme-gamma": "off",
    }
