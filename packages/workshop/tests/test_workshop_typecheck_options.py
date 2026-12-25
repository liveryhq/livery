"""Root ``[phases]`` step options, cascade, validation, and typecheck narrowing."""

from __future__ import annotations

import configparser
import json
import re
import tomllib
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop import PhaseContext
from livery.workshop import _steps as registry
from livery.workshop._extensions import enabled_problems, mount_extensions
from livery.workshop._packages import discover_packages, package_paths, workspace_suite
from livery.workshop._shipped_files import deliver
from livery.workshop._steps import (
    Option,
    StepRecord,
    option_problems,
    option_value,
    register_step,
    root_option_value,
    scoped_paths,
    step_for,
)
from workshop_installed import skip_unless_installed

CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
)


def _write_member(
    root: Path,
    name: str,
    *,
    extra_contract: str = "",
    extensions: str = '["python"]',
) -> Path:
    directory = root / "packages" / name
    (directory / "src" / "acme" / name).mkdir(parents=True, exist_ok=True)
    (directory / "tests").mkdir(exist_ok=True)
    (directory / "src" / "acme" / name / "__init__.py").write_text("VALUE = 1\n")
    (directory / "tests" / f"test_{name}.py").write_text("def test_ok(): pass\n")
    (directory / "workshop.toml").write_text(f'name = "acme-{name}"\n{extra_contract}')
    if '"python"' in extensions:
        (directory / "pyproject.toml").write_text(f'[project]\nname = "acme-{name}"\n')
    return directory


def _jsonc(text: str) -> dict[str, object]:
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("//")]
    loaded: dict[str, object] = json.loads(
        re.sub(r",(\s*[}\]])", r"\1", "\n".join(lines))
    )
    return loaded


# Refusals first: unknown options, wrong types, and enabled = true on already-on steps.


def test_root_phase_option_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("ty", "pyrefly")
    from livery.footman import _registry as footman_registry

    state = registry.snapshot()
    try:
        (tmp_path / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["ty", "pyrefly"]\n'
        )
        monkeypatch.setattr(
            "livery.workshop._extensions.workspace_root", lambda start=None: tmp_path
        )
        with footman_registry.capture():
            mount_extensions(tmp_path)

        # Unknown option on a registered step refuses.
        (tmp_path / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["ty"]\n\n[phases.typecheck.ty]\nbogus = true\n'
        )
        (problem,) = option_problems((), root=tmp_path)
        assert "workshop.toml: [phases.typecheck.ty] sets 'bogus'" in problem

        # Wrong type on root step option refuses in both option_problems and lookup.
        (tmp_path / "workshop.toml").write_text(
            CONTRACT
            + 'extensions = ["ty"]\n\n[phases.typecheck.ty]\ncheck-tests = "no"\n'
        )
        (problem,) = option_problems((), root=tmp_path)
        assert (
            problem
            == "workshop.toml: [phases.typecheck.ty] check-tests is bool, not 'no'"
        )
        with pytest.raises(Failed, match=r"check-tests is bool, not 'no'"):
            root_option_value(step_for("typecheck.ty"), tmp_path, "check-tests")

        # Unknown phase or unregistered step at root refuses.
        (tmp_path / "workshop.toml").write_text(
            CONTRACT
            + 'extensions = ["ty"]\n\n[phases.typecheck.ghost]\ncheck-tests = false\n'
        )
        (problem,) = option_problems((), root=tmp_path)
        assert (
            "workshop.toml: [phases.typecheck.ghost] reaches no registered step"
            in problem
        )

        # Setting check-tests = false without enabled = true is not flagged
        # by enabled_problems, while enabled = true on an already-on step is.
        (tmp_path / "workshop.toml").write_text(
            CONTRACT
            + 'extensions = ["ty"]\n\n[phases.typecheck.ty]\ncheck-tests = false\n'
        )
        assert enabled_problems(tmp_path) == []
        assert option_problems((), root=tmp_path) == []

        (tmp_path / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["ty"]\n\n[phases.typecheck.ty]\nenabled = true\n'
        )
        (problem,) = enabled_problems(tmp_path)
        assert "[phases.typecheck.ty] turns on typecheck.ty" in problem
    finally:
        registry.restore(state)


def test_option_cascade_from_root_phase_to_package_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("basedpyright", "mypy", "ty", "pyrefly")
    from livery.footman import _registry as footman_registry

    state = registry.snapshot()
    try:
        (tmp_path / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["basedpyright", "mypy", "ty", "pyrefly"]\n\n'
            "[phases.typecheck]\ncheck-tests = false\n\n"
            "[phases.typecheck.mypy]\ncheck-tests = true\n"
        )
        _write_member(tmp_path, "inherited")
        _write_member(
            tmp_path,
            "phase-override",
            extra_contract="[phases.typecheck]\ncheck-tests = true\n",
        )
        _write_member(
            tmp_path,
            "step-override",
            extra_contract=(
                "[phases.typecheck]\ncheck-tests = true\n"
                "[phases.typecheck.ty]\ncheck-tests = false\n"
            ),
        )
        monkeypatch.setattr(
            "livery.workshop._extensions.workspace_root", lambda start=None: tmp_path
        )
        with footman_registry.capture():
            mount_extensions(tmp_path)

        packages = {p.name: p for p in discover_packages(tmp_path)}
        assert option_problems(tuple(packages.values()), root=tmp_path) == []

        ty_rec = step_for("typecheck.ty")
        mypy_rec = step_for("typecheck.mypy")
        bp_rec = step_for("typecheck.basedpyright")

        # Root phase default applies to ty and basedpyright; root step overrides mypy.
        assert root_option_value(ty_rec, tmp_path, "check-tests") is False
        assert root_option_value(bp_rec, tmp_path, "check-tests") is False
        assert root_option_value(mypy_rec, tmp_path, "check-tests") is True

        # Package with no overrides inherits root cascade.
        inh = packages["acme-inherited"]
        assert option_value(ty_rec, inh, "check-tests") is False
        assert option_value(mypy_rec, inh, "check-tests") is True

        # Package phase overrides root phase and step.
        phase_ov = packages["acme-phase-override"]
        assert option_value(ty_rec, phase_ov, "check-tests") is True
        assert option_value(bp_rec, phase_ov, "check-tests") is True

        # Package step overrides package phase.
        step_ov = packages["acme-step-override"]
        assert option_value(ty_rec, step_ov, "check-tests") is False
        assert option_value(bp_rec, step_ov, "check-tests") is True
    finally:
        registry.restore(state)


def test_scoped_paths_and_package_paths_honor_check_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("python", "ty", "pyrefly", "basedpyright")
    from livery.footman import _registry as footman_registry

    state = registry.snapshot()
    try:
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_root.py").write_text("def test_root(): pass\n")
        (tmp_path / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["python", "ty", "pyrefly", "basedpyright"]\n\n'
            "[phases.typecheck.pyrefly]\ncheck-tests = false\n"
        )
        _write_member(tmp_path, "one")
        _write_member(
            tmp_path,
            "two",
            extra_contract="[phases.typecheck.pyrefly]\ncheck-tests = true\n",
        )
        monkeypatch.setattr(
            "livery.workshop._extensions.workspace_root", lambda start=None: tmp_path
        )
        with footman_registry.capture():
            mount_extensions(tmp_path)

        pkgs = discover_packages(tmp_path)
        one, two = pkgs
        suite = workspace_suite(tmp_path)
        assert suite is not None

        # package_paths filters source/tests cleanly.
        assert package_paths((one, suite), include_tests=False) == ("packages/one/src",)
        assert package_paths((one, suite), include_source=False) == (
            "packages/one/tests",
            "tests",
        )

        # Narrowed package run with check-tests = false emits only src.
        ctx_one = PhaseContext(root=tmp_path, packages=(one, two), subset=(one,))
        assert scoped_paths(ctx_one, "typecheck.pyrefly") == ("packages/one/src",)
        # Narrowed package run with per-package check-tests = true includes tests.
        ctx_two = PhaseContext(root=tmp_path, packages=(one, two), subset=(two,))
        assert scoped_paths(ctx_two, "typecheck.pyrefly") == (
            "packages/two/src",
            "packages/two/tests",
        )

        # Test-only edit via ctx.tests narrows to () when check-tests = false.
        ctx_test_only = PhaseContext(
            root=tmp_path,
            packages=(one, two),
            subset=(one,),
            tests={"packages/one": ("packages/one/tests/test_one.py",)},
        )
        assert scoped_paths(ctx_test_only, "typecheck.pyrefly") == ()
        # Same test-only edit for basedpyright (check-tests = true) checks one.
        assert scoped_paths(ctx_test_only, "typecheck.basedpyright") == (
            "packages/one/src",
            "packages/one/tests",
        )

        # Test-only edit via ctx.files narrows to () when check-tests = false.
        ctx_files = PhaseContext(
            root=tmp_path,
            packages=(one, two),
            files=("packages/one/tests/test_one.py",),
            catalogue={"packages/one": (("tests/test_one.py", "test"),)},
        )
        assert scoped_paths(ctx_files, "typecheck.pyrefly") == ()
        assert scoped_paths(ctx_files, "typecheck.basedpyright") == (
            str(tmp_path / "packages/one/tests/test_one.py"),
        )

        # Root tests unit alone narrows to () when root check-tests = false.
        ctx_suite = PhaseContext(
            root=tmp_path, packages=(one, two, suite), subset=(suite,)
        )
        assert scoped_paths(ctx_suite, "typecheck.pyrefly") == ()
        assert scoped_paths(ctx_suite, "typecheck.basedpyright") == ("tests",)
    finally:
        registry.restore(state)


def test_all_four_typecheck_configs_reflect_check_tests_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("basedpyright", "mypy", "ty", "pyrefly")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_root.py").write_text("")
    _write_member(tmp_path, "one")
    _write_member(
        tmp_path,
        "two",
        extra_contract="[phases.typecheck.ty]\ncheck-tests = true\n"
        "[phases.typecheck.pyrefly]\ncheck-tests = true\n"
        "[phases.typecheck.basedpyright]\ncheck-tests = true\n"
        "[phases.typecheck.mypy]\ncheck-tests = true\n",
    )
    (tmp_path / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["basedpyright", "mypy", "pyrefly", "python", "ty"]\n\n'
        "[phases.typecheck]\ncheck-tests = false\n"
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: tmp_path
    )
    deliver(tmp_path)

    # basedpyright: src glob + per-package override for two/tests; root tests omitted.
    bp = _jsonc((tmp_path / "pyrightconfig.json").read_text())
    assert bp["include"] == ["packages/**/src", "packages/two/tests", "tasks.py"]

    # ty: src glob + per-package override for two/tests; root tests omitted.
    ty = tomllib.loads((tmp_path / "ty.toml").read_text())
    assert ty["src"]["include"] == ["packages/**/src", "packages/two/tests"]

    # pyrefly: src glob + per-package override for two/tests; root tests omitted.
    pf = tomllib.loads((tmp_path / "pyrefly.toml").read_text())
    assert pf["project-includes"] == ["packages/**/src", "packages/two/tests"]

    # mypy: only src for one, src + tests for two; root tests omitted.
    mp = configparser.ConfigParser()
    mp.read_string((tmp_path / "mypy.ini").read_text())
    files = [item.rstrip(",") for item in mp["mypy"]["files"].split()]
    assert "packages/one/src" in files
    assert "packages/one/tests" not in files
    assert "packages/two/src" in files
    assert "packages/two/tests" in files
    assert "tests" not in files


def test_step_with_no_test_category_never_includes_tests(tmp_path: Path) -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python")
    from livery.workshop._influence import InputEntry, Inputs

    state = registry.snapshot()
    try:
        register_step(
            StepRecord(
                "src-only",
                "typecheck",
                lambda ctx: None,
                narrowing="paths",
                extensions=("python",),
                options=(Option("check-tests", "bool", True, "unused"),),
                inputs=Inputs(
                    reads=(InputEntry(category="source", suffixes=(".py",)),)
                ),
            )
        )
        (tmp_path / "workshop.toml").write_text(
            '[workspace]\nextensions = ["python"]\n'
        )
        _write_member(tmp_path, "alpha")
        _write_member(tmp_path, "beta")
        alpha, beta = discover_packages(tmp_path)
        ctx = PhaseContext(root=tmp_path, packages=(alpha, beta), subset=(alpha,))
        assert scoped_paths(ctx, "typecheck.src-only") == ("packages/alpha/src",)
    finally:
        registry.restore(state)
