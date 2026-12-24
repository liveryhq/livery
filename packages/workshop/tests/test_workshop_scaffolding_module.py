"""Multi-root scaffolding and --module / --dist-name decoupling, refusals first."""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import livery.footman as footman
from livery.workshop._packages import discover_packages
from livery.workshop._templates import render_member
from workshop_installed import skip_unless_installed

_FAILURES = (BaseException,)

_MULTI_ROOT_CONTRACT = """\
[workspace]
name = "acme"
description = "The acme monorepo (virtual root)."
namespace = "acme"
authors = [{ name = "A", email = "a@example.com" }]
copyright-year = "2026"
package-roots = ["apps", "libs"]
extensions = ["python"]

[forge]
kind = "github"
owner = "acme"

[ci]
runners = ["ubuntu-latest"]
required-context = "gate"
"""


@pytest.fixture(autouse=True)
def _as_fm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run under the runner ``fm`` regardless of the invoking process."""
    monkeypatch.setattr(footman, "prog", lambda: "fm")


def _multi_root(tmp_path: Path, *extra_extensions: str) -> Path:
    root = tmp_path / "acme"
    root.mkdir(parents=True)
    exts = ["python", *extra_extensions]
    spelled = ", ".join(f'"{ext}"' for ext in exts)
    (root / "workshop.toml").write_text(
        _MULTI_ROOT_CONTRACT.replace(
            'extensions = ["python"]', f"extensions = [{spelled}]"
        ),
        encoding="utf-8",
    )
    return root


def _single_root(tmp_path: Path, *, explicit: bool = False) -> Path:
    root = tmp_path / "acme"
    root.mkdir(parents=True)
    roots_line = 'package-roots = ["packages"]\n' if explicit else ""
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'description = "The acme monorepo (virtual root)."\n'
        'namespace = "acme"\n'
        'authors = [{ name = "A", email = "a@example.com" }]\n'
        'copyright-year = "2026"\n'
        f"{roots_line}"
        'extensions = ["python"]\n'
        '\n[forge]\nkind = "github"\nowner = "acme"\n'
        '\n[ci]\nrunners = ["ubuntu-latest"]\nrequired-context = "gate"\n',
        encoding="utf-8",
    )
    return root


# --- Refusals first --------------------------------------------------------------


def test_refuses_unknown_package_root_when_package_roots_configured(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    root = _multi_root(tmp_path)
    with pytest.raises(_FAILURES, match=r"package-roots.*apps, libs"):
        render_member(root, "unknown-root/foo", "python-library")
    assert not (root / "unknown-root").exists()
    assert not (root / "apps").exists()

    # Explicit single-root declaration also refuses unknown roots.
    explicit = _single_root(tmp_path / "explicit", explicit=True)
    with pytest.raises(_FAILURES, match=r"package-roots.*packages"):
        render_member(explicit, "unknown-root/foo", "python-library")
    assert not (explicit / "unknown-root").exists()


@pytest.mark.parametrize(
    "bad_target",
    [
        "",
        "/apps/foo",
        "apps/foo/",
        "apps//foo",
        "apps\\foo",
        "../foo",
        "apps/../foo",
        "apps/BadName",
        "apps/has_underscore",
        "123bad",
    ],
)
def test_refuses_invalid_target_path_segments(tmp_path: Path, bad_target: str) -> None:
    skip_unless_installed("python")
    root = _multi_root(tmp_path)
    with pytest.raises(_FAILURES, match="package name"):
        render_member(root, bad_target, "python-library")


def test_refuses_nested_package_inside_existing_package_at_arbitrary_depth(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    root = _multi_root(tmp_path)
    render_member(root, "apps/web/checkout", "python-library")
    with pytest.raises(
        _FAILURES, match=r"is a package: a group directory has no workshop\.toml"
    ):
        render_member(root, "apps/web/checkout/sub/api", "python-library")
    assert not (root / "apps" / "web" / "checkout" / "sub").exists()


@pytest.mark.parametrize(
    "bad_module",
    [
        "bad-hyphen",
        "123bad",
        ".leading",
        "trailing.",
        "acme..api",
        "acme/api",
        "acme.class",
        "BadCase",
    ],
)
def test_refuses_invalid_module_option(tmp_path: Path, bad_module: str) -> None:
    skip_unless_installed("python")
    root = _multi_root(tmp_path)
    with pytest.raises(_FAILURES, match="invalid --module"):
        render_member(
            root,
            "apps/web/checkout/api",
            "python-library",
            {"module": bad_module},
        )
    assert not (root / "apps" / "web" / "checkout" / "api").exists()


@pytest.mark.parametrize(
    "bad_dist",
    [
        "BadCase",
        "bad_under",
        "123bad",
        "-leading",
        "bad/slash",
    ],
)
def test_refuses_invalid_dist_name_option(tmp_path: Path, bad_dist: str) -> None:
    skip_unless_installed("python")
    root = _multi_root(tmp_path)
    with pytest.raises(_FAILURES, match="invalid --dist-name"):
        render_member(
            root,
            "apps/web/checkout/api",
            "python-library",
            {"dist_name": bad_dist},
        )
    assert not (root / "apps" / "web" / "checkout" / "api").exists()


def test_wire_member_and_set_answer_refuse_missing_or_unknown_root(
    tmp_path: Path,
) -> None:
    from livery.workshop._new_project import set_answer, wire_member

    root = _multi_root(tmp_path)
    with pytest.raises(_FAILURES, match="apps/ghost holds no package"):
        wire_member(root, "apps/ghost")
    with pytest.raises(_FAILURES, match="package-roots"):
        wire_member(root, "unknown-root/ghost")
    with pytest.raises(_FAILURES, match="apps/ghost holds no package"):
        set_answer(root, "flag", "true", package="apps/ghost")


# --- Happy paths -----------------------------------------------------------------


def test_bare_name_defaults_to_first_configured_package_root(tmp_path: Path) -> None:
    skip_unless_installed("python")
    root = _multi_root(tmp_path)
    import_path = render_member(root, "portal", "python-library")
    assert (root / "apps" / "portal" / "pyproject.toml").is_file()
    assert not (root / "apps" / "portal" / "workshop.toml").exists()
    assert import_path == "acme.apps.portal"
    assert [p.path for p in discover_packages(root)] == ["apps/portal"]


def test_multi_root_deep_package_with_module_and_dist_name(tmp_path: Path) -> None:
    from livery.workshop._fragment_engine import read_answers
    from livery.workshop._shipped_files import (
        deliver,
        package_option_answers,
        shipped_drift,
    )
    from livery.workshop._templates import apply_project, project_drift

    skip_unless_installed("python")
    root = _multi_root(tmp_path)
    import_path = render_member(
        root,
        "apps/web/checkout/api",
        "python-library",
        {"module": "acme.checkout_api"},
    )
    pkg_dir = root / "apps" / "web" / "checkout" / "api"
    assert import_path == "acme.checkout_api"
    assert (pkg_dir / "src" / "acme" / "checkout_api" / "__init__.py").is_file()
    assert (pkg_dir / "src" / "acme" / "checkout_api" / "py.typed").is_file()
    assert (pkg_dir / "tests" / "test_checkout_api_package.py").is_file()

    pyproject = tomllib.loads((pkg_dir / "pyproject.toml").read_text("utf-8"))
    assert pyproject["project"]["name"] == "acme-apps-web-checkout-api"
    assert (
        pyproject["tool"]["uv"]["build-backend"]["module-name"] == "acme.checkout_api"
    )
    # Both options have `read` tracebacks so .workshop-rendered stays clean.
    assert read_answers(pkg_dir) == {}
    traced = package_option_answers(pkg_dir, ("python",))
    assert traced["module"] == "acme.checkout_api"
    assert traced["dist_name"] == "acme-apps-web-checkout-api"

    # Second package with top-level --module (no dot) and explicit --dist-name.
    worker_import = render_member(
        root,
        "libs/settlement/worker",
        "python-library",
        {"module": "checkout_worker", "dist_name": "acme-checkout-worker"},
    )
    worker_dir = root / "libs" / "settlement" / "worker"
    assert worker_import == "checkout_worker"
    assert (worker_dir / "src" / "checkout_worker" / "__init__.py").is_file()
    assert (worker_dir / "tests" / "test_checkout_worker_package.py").is_file()
    assert not (worker_dir / "workshop.toml").exists()
    worker_pyproject = tomllib.loads((worker_dir / "pyproject.toml").read_text("utf-8"))
    assert worker_pyproject["project"]["name"] == "acme-checkout-worker"
    assert (
        worker_pyproject["tool"]["uv"]["build-backend"]["module-name"]
        == "checkout_worker"
    )
    assert read_answers(worker_dir) == {}

    # Third package with --dist-name only (derives module from dist-name).
    billing_import = render_member(
        root,
        "libs/billing/core",
        "python-library",
        {"dist_name": "acme-billing-core"},
    )
    assert billing_import == "acme.billing.core"
    assert (
        root
        / "libs"
        / "billing"
        / "core"
        / "src"
        / "acme"
        / "billing"
        / "core"
        / "__init__.py"
    ).is_file()

    # Compose root files; verify zero drift and exact workspace members.
    apply_project(root)
    assert shipped_drift(root) == []
    assert project_drift(root) == []
    root_pyproject = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))
    assert root_pyproject["tool"]["uv"]["workspace"]["members"] == [
        "apps/web/checkout/api",
        "libs/billing/core",
        "libs/settlement/worker",
    ]
    assert deliver(root) == []

    # Build the decoupled wheel offline with uv_build, unpack it, and verify
    # import + metadata + pytest green.
    import zipfile

    import livery.toolroom.tools as tools

    dist_dir = tmp_path / "dist"
    built = tools.uv.opts(cwd=pkg_dir, nofail=True)(
        "build", "--wheel", "--offline", "--out-dir", str(dist_dir)
    )
    assert built.code == 0, built.stdout + built.stderr
    (wheel,) = list(dist_dir.glob("*.whl"))
    unpacked = tmp_path / "site"
    with zipfile.ZipFile(wheel) as zf:
        zf.extractall(unpacked)
    assert (unpacked / "acme" / "checkout_api" / "__init__.py").is_file()

    env = {**os.environ, "PYTHONPATH": str(unpacked)}
    imported = subprocess.run(
        [sys.executable, "-c", "import acme.checkout_api as m; print(m.hello())"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert imported.returncode == 0
    assert "acme-apps-web-checkout-api" in imported.stdout

    tested = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(pkg_dir / "tests")],
        capture_output=True,
        text=True,
        check=False,
        env={**env, "LIVERY_PYTEST": "1"},
    )
    assert tested.returncode == 0, tested.stdout + tested.stderr


def test_module_option_with_command_has_zero_drift_on_redelivery(
    tmp_path: Path,
) -> None:
    from livery.workshop._shipped_files import deliver, shipped_drift

    skip_unless_installed("python")
    root = _multi_root(tmp_path)
    render_member(
        root,
        "apps/web/checkout/cli",
        "python-library",
        {"module": "acme.checkout_cli", "command": "checkout"},
    )
    pkg_dir = root / "apps" / "web" / "checkout" / "cli"
    assert (pkg_dir / "src" / "acme" / "checkout_cli" / "__main__.py").is_file()
    assert (pkg_dir / "tests" / "test_checkout_cli_cli.py").is_file()
    # Re-delivering must not write duplicate path-derived __main__.py files.
    assert deliver(root) == []
    assert shipped_drift(root) == []
    assert not (pkg_dir / "src" / "acme" / "apps").exists()


def test_nanobind_module_respects_module_and_dist_name(tmp_path: Path) -> None:
    skip_unless_installed("nanobind")
    root = _multi_root(tmp_path, "nanobind")
    import_path = render_member(
        root,
        "libs/native/kernel",
        "nanobind-module",
        {"module": "fast_kernel", "dist_name": "acme-fast-kernel"},
    )
    pkg_dir = root / "libs" / "native" / "kernel"
    assert import_path == "fast_kernel"
    pyproject = tomllib.loads((pkg_dir / "pyproject.toml").read_text("utf-8"))
    assert pyproject["project"]["name"] == "acme-fast-kernel"
    assert pyproject["tool"]["scikit-build"]["wheel"]["packages"] == ["src/fast_kernel"]
    cmake = (pkg_dir / "CMakeLists.txt").read_text("utf-8")
    assert "src/fast_kernel/_native.cpp" in cmake
    assert "DESTINATION fast_kernel" in cmake
    assert (pkg_dir / "src" / "fast_kernel" / "__init__.py").is_file()


def test_default_single_root_preserves_legacy_group_and_explicit_packages_prefix(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    root = _single_root(tmp_path)
    assert render_member(root, "extensions/widgets", "python-library") == (
        "acme.extensions.widgets"
    )
    assert (root / "packages" / "extensions" / "widgets" / "pyproject.toml").is_file()
    assert not (root / "packages" / "extensions" / "widgets" / "workshop.toml").exists()
    assert render_member(root, "packages/deep/nested/pkg", "python-library") == (
        "acme.deep.nested.pkg"
    )
    assert (root / "packages" / "deep" / "nested" / "pkg" / "pyproject.toml").is_file()
    assert not (
        root / "packages" / "deep" / "nested" / "pkg" / "workshop.toml"
    ).exists()


def test_wire_member_works_on_multi_root_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._new_project import wire_member

    skip_unless_installed("python")
    root = _multi_root(tmp_path)
    render_member(root, "apps/web/api", "python-library", {"module": "acme.web_api"})
    calls: list[str] = []
    monkeypatch.setattr(
        "livery.workshop._uv.run_uv", lambda *args, root: calls.append(str(args[0]))
    )
    monkeypatch.setattr(
        "livery.workshop._tool_tasks.sync_tools",
        lambda root, **kwargs: calls.append("tools"),
    )
    wire_member(root, "apps/web/api")
    assert calls == ["lock", "sync", "tools"]
    assert '"apps/web/api"' in (root / "pyproject.toml").read_text("utf-8")
