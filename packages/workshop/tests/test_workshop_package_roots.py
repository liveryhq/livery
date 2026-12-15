"""Configurable ``[workspace] package-roots``, arbitrary depth, and multi-root rules.

Refusals are tested first, then multi-root / deep layouts, then single-root
``packages/`` byte-for-byte invariance.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.forge import (
    CIJobSpec,
    CITriggerSpec,
    CIWorkspaceSpec,
    ci_host,
)
from livery.workshop import (
    discover_packages,
    package_directories,
    package_of,
    verify_workspace,
)
from livery.workshop._ci_generate import build_workspace_spec, generate
from livery.workshop._contract import contract_paths, forget_contracts, load_contract
from livery.workshop._identity import package_facts, python_dirs, roster
from livery.workshop._packages import (
    Package,
    graph_problems,
    is_workspace_unit,
    member_depth,
    member_of,
    package_roots,
    receipt_member,
    release_tag,
)
from livery.workshop._pytest_common import raw_package_roots
from livery.workshop._pytest_layout import offenders
from livery.workshop._shipped_files import outputs
from workshop_installed import skip_unless_installed


def _write_root(
    root: Path,
    *,
    package_roots_toml: str = "",
    extensions: tuple[str, ...] = ("python", "pytest", "coverage", "ruff", "mypy"),
    extra: str = "",
) -> None:
    ext_list = ", ".join(f'"{ext}"' for ext in extensions)
    lines = [
        "[workspace]",
        'name = "demo"',
        f"extensions = [{ext_list}]",
    ]
    if package_roots_toml:
        lines.append(f"package-roots = {package_roots_toml}")
    lines.extend(["", "[forge]", 'kind = "github"', 'owner = "acme"'])
    if extra:
        lines.extend(["", extra])
    (root / "workshop.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )


def _write_package(
    root: Path,
    rel_path: str,
    *,
    name: str | None = None,
    extensions: tuple[str, ...] = ("python",),
    with_src: bool = True,
    with_tests: bool = False,
    contract_extra: str = "",
) -> Path:
    directory = root / rel_path
    directory.mkdir(parents=True, exist_ok=True)
    dist_name = name or "demo-" + rel_path.replace("/", "-")
    ext_list = ", ".join(f'"{ext}"' for ext in extensions)
    (directory / "workshop.toml").write_text(
        f'extensions = [{ext_list}]\nname = "{dist_name}"\n{contract_extra}',
        encoding="utf-8",
    )
    if "python" in extensions:
        (directory / "pyproject.toml").write_text(
            f'[project]\nname = "{dist_name}"\nversion = "0.1.0"\ndependencies = []\n',
            encoding="utf-8",
        )
    if with_src:
        mod_dir = directory / "src" / dist_name.replace("-", "_")
        mod_dir.mkdir(parents=True, exist_ok=True)
        (mod_dir / "__init__.py").write_text('"""Demo package."""\n', encoding="utf-8")
    if with_tests:
        tests_dir = directory / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        (tests_dir / "test_smoke.py").write_text(
            "def test_ok() -> None:\n    assert True\n",
            encoding="utf-8",
        )
    return directory


# --- Refusals first ---


def test_refuses_overlapping_package_roots(tmp_path: Path) -> None:
    _write_root(tmp_path, package_roots_toml='["libs", "libs/python"]')
    with pytest.raises(ValueError, match=r"overlap"):
        package_roots(tmp_path)
    with pytest.raises(ValueError, match=r"overlap"):
        discover_packages(tmp_path)


def test_refuses_overlapping_package_roots_reverse_order(tmp_path: Path) -> None:
    _write_root(tmp_path, package_roots_toml='["libs/python", "libs"]')
    with pytest.raises(ValueError, match=r"overlap"):
        package_roots(tmp_path)


@pytest.mark.parametrize(
    "bad_root",
    ["tests", ".workshop", "docs", ".git", "notes", "typings", "src", ".hidden"],
)
def test_refuses_reserved_package_root(tmp_path: Path, bad_root: str) -> None:
    _write_root(tmp_path, package_roots_toml=f'["{bad_root}"]')
    with pytest.raises(ValueError, match=r"reserved|hidden"):
        package_roots(tmp_path)


@pytest.mark.parametrize(
    "bad_toml",
    [
        "[]",
        '[""]',
        '["../outside"]',
        '["libs/../other"]',
        '["/abs/path"]',
        '["apps", "apps"]',
        '["./apps"]',
        '["apps/"]',
    ],
)
def test_refuses_malformed_or_traversing_package_roots(
    tmp_path: Path, bad_toml: str
) -> None:
    _write_root(tmp_path, package_roots_toml=bad_toml)
    with pytest.raises(ValueError):
        package_roots(tmp_path)


def test_graph_problems_refuses_nested_workshop_toml_inside_package(
    tmp_path: Path,
) -> None:
    _write_root(tmp_path, package_roots_toml='["apps"]')
    _write_package(tmp_path, "apps/billing", name="demo-billing")
    _write_package(tmp_path, "apps/billing/sub", name="demo-billing-sub")

    # Stop-at-contract discovery stops at apps/billing.
    packages = discover_packages(tmp_path)
    assert [p.path for p in packages] == ["apps/billing"]

    # Layering graph refuses the nested contract explicitly.
    problems = graph_problems(tmp_path, packages)
    assert any(
        "apps/billing/sub" in problem and "apps/billing" in problem
        for problem in problems
    ), problems

    with pytest.raises(ValueError, match=r"apps/billing/sub"):
        verify_workspace(tmp_path)


def test_nested_fixture_workshop_toml_under_tests_is_allowed(tmp_path: Path) -> None:
    _write_root(tmp_path, package_roots_toml='["apps"]')
    pkg = _write_package(tmp_path, "apps/billing", name="demo-billing", with_tests=True)
    fixture = pkg / "tests" / "fixtures" / "sample"
    fixture.mkdir(parents=True)
    (fixture / "workshop.toml").write_text("[workspace]\n", encoding="utf-8")

    packages = discover_packages(tmp_path)
    assert [p.path for p in packages] == ["apps/billing"]
    problems = graph_problems(tmp_path, packages)
    assert not any("fixtures" in p for p in problems), problems


def test_multi_root_helper_prefix_refuses_ambiguous_names(tmp_path: Path) -> None:
    _write_root(tmp_path, package_roots_toml='["apps", "libs"]')
    apps_tests = _write_package(tmp_path, "apps/auth", with_tests=True) / "tests"
    libs_tests = _write_package(tmp_path, "libs/auth", with_tests=True) / "tests"
    (apps_tests / "auth_helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (libs_tests / "auth_helper.py").write_text("VALUE = 2\n", encoding="utf-8")

    bad = offenders(tmp_path)
    assert bad == [
        (apps_tests / "auth_helper.py", "apps_auth_auth_helper.py"),
        (libs_tests / "auth_helper.py", "libs_auth_auth_helper.py"),
    ]

    # Disambiguated helper names pass cleanly.
    (apps_tests / "auth_helper.py").rename(apps_tests / "apps_auth_helper.py")
    (libs_tests / "auth_helper.py").rename(libs_tests / "libs_auth_helper.py")
    assert offenders(tmp_path) == []


def test_contract_schema_accepts_package_roots_and_subtrees(tmp_path: Path) -> None:
    forget_contracts()
    _write_root(
        tmp_path,
        package_roots_toml='["apps", "libs"]',
        extensions=("python",),
        extra=(
            '[subtrees."libs"]\n'
            'forbid-imports-from = ["apps/**"]\n'
            'runners = ["ubuntu-latest"]\n'
            '[subtrees."libs".platform-runners]\n'
            'linux = "ubuntu-latest"\n'
            'gpu = ["self-hosted", "gpu"]\n'
            '[subtrees."libs".owners]\n'
            'users = ["alice"]\n'
            'teams = ["platform"]\n'
            "approvals = 1\n"
        ),
    )
    loaded = load_contract(tmp_path / "workshop.toml")
    assert loaded["workspace"]["package-roots"] == ["apps", "libs"]
    assert loaded["subtrees"]["libs"]["forbid-imports-from"] == ["apps/**"]


# --- Happy path: multi-root + 4-level depth ---


def test_multi_root_four_level_discovery_rendering_and_helpers(tmp_path: Path) -> None:
    skip_unless_installed("python", "pytest", "coverage", "ruff", "mypy")
    forget_contracts()
    _write_root(
        tmp_path,
        package_roots_toml='["apps", "libs", "services"]',
        extensions=("python", "pytest", "coverage", "ruff", "mypy"),
    )
    _write_package(
        tmp_path,
        "apps/billing/invoices/api",
        name="acme-invoices-api",
        with_src=True,
        with_tests=True,
    )
    _write_package(
        tmp_path,
        "libs/core",
        name="acme-core",
        with_src=True,
        with_tests=True,
    )
    _write_package(
        tmp_path,
        "services/payments/worker",
        name="acme-payments-worker",
        with_src=True,
        with_tests=False,
    )

    assert package_roots(tmp_path) == ("apps", "libs", "services")
    assert raw_package_roots(tmp_path) == ("apps", "libs", "services")

    dirs = package_directories(tmp_path)
    assert [d.relative_to(tmp_path).as_posix() for d in dirs] == [
        "apps/billing/invoices/api",
        "libs/core",
        "services/payments/worker",
    ]

    packages = discover_packages(tmp_path)
    assert [p.path for p in packages] == [
        "apps/billing/invoices/api",
        "libs/core",
        "services/payments/worker",
    ]
    assert packages[0].member == "apps/billing/invoices/api"
    assert packages[0].root == tmp_path
    assert not is_workspace_unit(packages[0])
    assert is_workspace_unit(
        Package(tmp_path / "tests", "tests", "workspace-tests", ())
    )

    # Arbitrary-depth contract paths, member_depth, member_of, package_of, release_tag.
    assert [p.relative_to(tmp_path).as_posix() for p in contract_paths(tmp_path)] == [
        "workshop.toml",
        "apps/billing/invoices/api/workshop.toml",
        "libs/core/workshop.toml",
        "services/payments/worker/workshop.toml",
    ]
    assert member_depth(tmp_path, Path("apps/billing/invoices/api/src/mod.py")) == 4
    assert member_depth(tmp_path, Path("apps/billing/invoices/api")) == 0
    assert (
        member_of(
            "apps/billing/invoices/api/src/mod.py",
            ("apps/billing", "apps/billing/invoices/api"),
        )
        == "apps/billing/invoices/api"
    )
    assert (
        package_of(
            "apps/billing/invoices/api/tests/test_x.py::test_y",
            roots=("apps", "libs", "services"),
        )
        == "apps/billing/invoices/api"
    )
    assert release_tag("apps/billing/invoices/api/v1.2.3") == (
        "apps/billing/invoices/api",
        "1.2.3",
    )
    assert (
        receipt_member("apps/billing/invoices/api/v1.2.3")
        == "apps/billing/invoices/api"
    )

    # Roster, package_facts, python_dirs.
    entries = roster(tmp_path)
    assert [e["dir"] for e in entries] == [
        "apps/billing/invoices/api",
        "libs/core",
        "services/payments/worker",
    ]
    assert python_dirs(tmp_path) == [
        "apps/billing/invoices/api/src",
        "apps/billing/invoices/api/tests",
        "libs/core/src",
        "libs/core/tests",
        "services/payments/worker/src",
    ]
    facts = package_facts(tmp_path, tmp_path / "apps/billing/invoices/api")
    assert facts["package_dir"] == "apps/billing/invoices/api"
    assert facts["package_path"] == "apps/billing/invoices/api"

    # Rendered .coveragerc carries multi-root [paths] entries.
    rendered = {out.path: out.body.decode("utf-8") for out in outputs(tmp_path)}
    coveragerc = rendered[".coveragerc"]
    for pkg_root in ("apps", "libs", "services"):
        assert f"{pkg_root} =\n    {pkg_root}/\n    {pkg_root}\\\n" in coveragerc

    # Rendered CI workflows carry multi-root Conan recipe globs.
    workflows = generate(tmp_path)
    scheduled = workflows[".github/workflows/scheduled.yml"]
    assert (
        "hashFiles('apps/**/conanfile.py', 'libs/**/conanfile.py', "
        "'services/**/conanfile.py')" in scheduled
    )


def test_conan_cache_step_renders_custom_recipe_globs() -> None:
    spec = CIWorkspaceSpec(
        prog="fm",
        conan_recipe_globs=("apps/**/conanfile.py", "libs/**/conanfile.py"),
        triggers=(
            CITriggerSpec(
                name="scheduled",
                workflow="scheduled.yml",
                events=("schedule",),
                cron="17 4 * * *",
                jobs=(
                    CIJobSpec(
                        name="suite",
                        trigger="scheduled",
                        conan_cache=True,
                    ),
                ),
            ),
        ),
    )
    rendered = ci_host("github-actions").render(spec)[".github/workflows/scheduled.yml"]
    assert "hashFiles('apps/**/conanfile.py', 'libs/**/conanfile.py')" in rendered


# --- Default single-root packages/ byte-for-byte invariance ---


def test_default_single_root_coveragerc_and_ci_globs_are_byte_identical(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python", "pytest", "coverage")
    forget_contracts()
    _write_root(
        tmp_path,
        extensions=("python", "pytest", "coverage"),
    )
    _write_package(tmp_path, "packages/alpha", name="demo-alpha", with_tests=True)
    _write_package(
        tmp_path, "packages/extensions/beta", name="demo-beta", with_tests=True
    )

    rendered = {out.path: out.body.decode("utf-8") for out in outputs(tmp_path)}
    coveragerc = rendered[".coveragerc"]
    expected_paths = (
        "[paths]\n"
        "# One identity for a file whichever separator wrote it, so Windows\n"
        "# and POSIX legs combine as one file set.\n"
        "packages =\n"
        "    packages/\n"
        "    packages\\\n"
        "\n"
        "# The repository's own sections, a `[report]` or `[html]` say.\n"
    )
    assert expected_paths in coveragerc

    workflows = generate(tmp_path)
    scheduled = workflows[".github/workflows/scheduled.yml"]
    assert (
        "hashFiles('packages/*/conanfile.py', 'packages/*/*/conanfile.py')" in scheduled
    )

    # Spec helper keeps legacy 2-level globs for default packages/ without deep
    # packages, and switches to recursive glob when a deeper package exists.
    assert CIWorkspaceSpec.default_conan_recipe_globs(("packages",), deep=False) == (
        "packages/*/conanfile.py",
        "packages/*/*/conanfile.py",
    )
    assert CIWorkspaceSpec.default_conan_recipe_globs(("packages",), deep=True) == (
        "packages/**/conanfile.py",
    )
    spec = build_workspace_spec(
        {"package_roots": ("packages",), "deep_packages": False},
        "fm",
        (),
        host_kind="github-actions",
    )
    assert spec.conan_recipe_globs == (
        "packages/*/conanfile.py",
        "packages/*/*/conanfile.py",
    )
