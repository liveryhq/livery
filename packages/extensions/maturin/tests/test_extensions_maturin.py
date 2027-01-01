"""Unit and conformance tests for ``livery-extensions-maturin``."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
import tomllib
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import livery.extensions.python as python
import livery.extensions.rust as rust
import livery.footman as footman
import livery.tools as tools
from extensions_maturin_host import _bind_maturin_sdk_host as _bind_maturin_sdk_host
from extensions_maturin_workspace import (
    maturin_jobs as _maturin_jobs,
)
from extensions_maturin_workspace import (
    seed_into,
)
from livery.extensions.maturin import _build, _ci, _container, _stamp, _stubtest, _tasks
from livery.footman import Context, Group
from livery.toolroom import Home
from livery.workshop import Package, discover_packages
from livery.workshop.testing import CLAUSES, Clause, Subject

#: Re-export fixture for pytest discovery.
maturin_jobs = _maturin_jobs


def _refusal(action: Callable[[], object]) -> str:
    with pytest.raises(BaseException) as caught:
        action()
    return str(caught.value)


def _ctx(**env: str) -> Context:
    return cast("Context", SimpleNamespace(env=dict(env)))


def _make_maturin_member(
    root: Path,
    name: str = "ext",
    *,
    pkg_dir_rel: str = "ext",
    wheel_platforms: str = '["ubuntu-latest"]',
    wheel_builder: str = "",
    wheels_abi: str = "",
    requires_python: str = ">=3.11",
    module_name: str = "acme.ext._native",
    maturin_features: list[str] | None = None,
    depends: list[tuple[str, str, str]] | None = None,
) -> Package:
    pkg_dir = root / "packages" / pkg_dir_rel
    src_pkg = pkg_dir / "src" / "acme" / "ext"
    src_pkg.mkdir(parents=True, exist_ok=True)
    extra_maturin = f'wheel-builder = "{wheel_builder}"\n' if wheel_builder else ""
    extra_wheels = f'\n[wheels]\nabi = "{wheels_abi}"\n' if wheels_abi else ""
    dep_blocks = "".join(
        f'\n[[depends]]\npath = "{p}"\nkind = "{k}"\nfloor = "{f}"\n'
        for p, k, f in (depends or ())
    )
    (pkg_dir / "workshop.toml").write_text(
        f"{dep_blocks}"
        f"\n[maturin]\n"
        f"wheel-platforms = {wheel_platforms}\n"
        f"{extra_maturin}"
        f"{extra_wheels}",
        encoding="utf-8",
    )
    feat_line = (
        f"features = {json.dumps(maturin_features)}\n"
        if maturin_features is not None
        else ""
    )
    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["maturin>=1.8,<2"]\nbuild-backend = "maturin"\n'
        f'[project]\nname = "{name}"\nversion = "0.2.0"\n'
        f'requires-python = "{requires_python}"\n'
        f'[tool.maturin]\nmodule-name = "{module_name}"\n{feat_line}',
        encoding="utf-8",
    )
    (pkg_dir / "Cargo.toml").write_text(
        f'[package]\nname = "{name.replace("-", "_")}_native"\n'
        'version = "0.1.0"\nedition = "2024"\npublish = false\n'
        '[lib]\ncrate-type = ["cdylib"]\n',
        encoding="utf-8",
    )
    (src_pkg / "__init__.py").write_text("from ._native import add\n", encoding="utf-8")
    return Package(
        directory=pkg_dir,
        path=f"packages/{pkg_dir_rel}",
        name=name,
        depends=(),
        extensions=("maturin",),
    )


def _write_wheel(dist: Path, filename: str, entries: dict[str, str]) -> Path:
    dist.mkdir(parents=True, exist_ok=True)
    wheel = dist / filename
    with zipfile.ZipFile(wheel, "w") as zf:
        for arcname, content in entries.items():
            zf.writestr(arcname, content)
    return wheel


# --- conformance & preset ---------------------------------------------------


def test_maturin_distribution_and_declaration_surface() -> None:
    """Distribution entry points and extension declaration match expectations."""
    from livery.workshop._extensions import declaration, shipping_distribution

    points = {
        ep.name: ep.value
        for ep in importlib.metadata.distribution(
            "livery-extensions-maturin"
        ).entry_points
        if ep.group == "workshop.extensions"
    }
    assert points == {"maturin": "livery.extensions.maturin"}
    task_points = {
        ep.name: ep.value
        for ep in importlib.metadata.distribution(
            "livery-extensions-maturin"
        ).entry_points
        if ep.group == "footman.tasks"
    }
    assert task_points == {
        "livery.extensions.maturin": "livery.extensions.maturin._tasks"
    }
    assert shipping_distribution("livery.extensions.maturin") is not None

    decl = declaration("maturin")
    assert decl is not None
    assert decl.requires == ("python", "rust")
    assert decl.plugin == "livery.extensions.maturin"
    assert decl.tools == ("abi3audit",)
    assert isinstance(_tasks.maturin, Group)
    assert str(decl.queries["job-built-members"]).endswith(":job_built_members")
    assert str(decl.queries["version-files"]).endswith(":version_files")
    assert decl.phases["sync"][0].before_venv is True
    assert decl.phases["build"][0].name == "build.maturin-editable"
    assert decl.phases["build"][0].before == ("test.pytest",)
    assert decl.phases["build"][1].name == "build.maturin"
    assert decl.phases["typecheck"][0].name == "typecheck.maturin-stubtest"
    assert decl.phases["typecheck"][0].after == ("build.maturin-editable",)
    assert {s.name for s in decl.additions.steps} == {
        "sync.maturin",
        "build.maturin-editable",
        "typecheck.maturin-stubtest",
    }


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_maturin_conforms(clause: Clause, tmp_path: Path) -> None:
    """Every workshop conformance clause holds for mounted ``maturin``."""
    from livery.workshop._extensions import mount_extensions
    from livery.workshop._steps import StepRecord, restore, snapshot, steps_by_name

    (tmp_path / "workshop.toml").write_text(
        "[workspace]\nextensions = []\n", encoding="utf-8"
    )
    _make_maturin_member(tmp_path, name="ext", wheel_platforms='["ubuntu-latest"]')
    state = snapshot()
    try:
        mount_extensions(tmp_path)
        steps: tuple[StepRecord, ...] = tuple(
            record
            for record in steps_by_name().values()
            if record.extension == "maturin"
        )
        subject = Subject(
            "livery.extensions.maturin", sets=(("maturin",),), steps=steps
        )
        assert clause.judge(subject) == []
    finally:
        restore(state)


def test_maturin_module_preset_creates_pep420_two_crate_shape(
    tmp_path: Path,
) -> None:
    """The ``maturin-module`` preset omits ``livery/__init__.py``."""
    dest = tmp_path / "packages" / "demo"
    seed_into(
        dest,
        "maturin-module",
        {
            "package_name": "livery-demo",
            "namespace_package": "livery",
            "project_name": "livery",
            "package_description": "Demo Rust extension.",
        },
    )
    assert not (dest / "src" / "livery" / "__init__.py").exists()
    assert (dest / "src" / "livery" / "demo" / "__init__.py").is_file()
    assert (dest / "src" / "livery" / "demo" / "_native.pyi").is_file()
    pyproject = tomllib.loads((dest / "pyproject.toml").read_text("utf-8"))
    assert pyproject["build-system"]["requires"] == ["maturin>=1.8,<2"]
    assert pyproject["build-system"]["build-backend"] == "maturin"
    assert pyproject["tool"]["maturin"]["module-name"] == "livery.demo._native"
    assert pyproject["tool"]["uv"]["cache-keys"] == [
        {"file": "pyproject.toml"},
        {"file": "Cargo.toml"},
        {"file": "src/**/*.rs"},
        {"file": "build.rs"},
    ]
    cargo = tomllib.loads((dest / "Cargo.toml").read_text("utf-8"))
    assert cargo["package"]["publish"] is False
    assert cargo["lib"]["name"] == "livery_demo_native"
    assert cargo["lib"]["crate-type"] == ["cdylib"]
    lib_rs = (dest / "src" / "lib.rs").read_text("utf-8")
    assert '#[pymodule(name = "_native", gil_used = false)]' in lib_rs


# --- _ci & _tasks -----------------------------------------------------------


def test_wheel_platforms_validation_runners_and_job_built_members(
    tmp_path: Path,
) -> None:
    """Validate ``[maturin]`` contract refusal cases and runner aggregation."""
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    plain = tmp_path / "packages" / "plain"
    (plain / "src").mkdir(parents=True)
    (plain / "workshop.toml").write_text(
        '[maturin]\nwheel-platforms = ["x"]\n',
        encoding="utf-8",
    )
    (plain / "pyproject.toml").write_text(
        '[project]\nname = "plain"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    assert "holds no maturin" in _refusal(lambda: _ci.wheel_runners(tmp_path))

    (plain / "workshop.toml").unlink()
    (plain / "pyproject.toml").write_text(
        '[project]\nname = "plain"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    assert _ci.declared_wheel_platforms(discover_packages(tmp_path)[0]) == []

    ext = tmp_path / "packages" / "ext"
    (ext / "src").mkdir(parents=True)
    (ext / "Cargo.toml").write_text(
        '[package]\nname = "ext"\nversion = "0.1.0"\n[lib]\ncrate-type = ["cdylib"]\n',
        encoding="utf-8",
    )
    (ext / "pyproject.toml").write_text(
        '[project]\nname = "ext"\nversion = "0.1.0"\n'
        '[build-system]\nrequires = ["maturin>=1.0"]\nbuild-backend = "maturin"\n',
        encoding="utf-8",
    )
    assert "is missing" in _refusal(lambda: _ci.wheel_runners(tmp_path))

    (ext / "workshop.toml").write_text(
        "[maturin]\nwheel-platforms = []\n",
        encoding="utf-8",
    )
    assert "non-empty list" in _refusal(lambda: _ci.wheel_runners(tmp_path))

    (ext / "workshop.toml").write_text(
        '[maturin]\nwheel-platforms = ["  "]\n',
        encoding="utf-8",
    )
    assert "not a runner label" in _refusal(lambda: _ci.wheel_runners(tmp_path))

    (ext / "workshop.toml").write_text(
        "[maturin]\n"
        'wheel-platforms = ["ubuntu-latest", "macos-latest", "ubuntu-latest"]\n'
        'wheel-builder = "host"\n',
        encoding="utf-8",
    )
    assert _ci.wheel_runners(tmp_path) == ["ubuntu-latest", "macos-latest"]
    assert _ci.has_wheel_runners(tmp_path) is True
    assert _ci.job_built_members(tmp_path) == {"packages/ext": "maturin-wheels"}
    ghost = Package(
        directory=tmp_path / "ghost",
        path="packages/ghost",
        name="ghost",
        depends=(),
        extensions=("maturin",),
    )
    assert _ci.declared_wheel_builder(ghost) == "cibuildwheel"
    ext_pkg = next(p for p in discover_packages(tmp_path) if p.name == "ext")
    assert _ci.declared_wheel_builder(ext_pkg) == "host"


@pytest.mark.usefixtures("maturin_jobs")
def test_ci_release_renders_maturin_wheels_job_only_when_runners_exist(
    tmp_path: Path,
) -> None:
    """``release.yml`` includes ``maturin-wheels`` only when labels exist."""
    from livery.workshop._ci_generate import _actions_workflow, _facts

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[ci]\nrunners = ["ubuntu-latest"]\nrequired-context = "gate"\n',
        encoding="utf-8",
    )
    facts_empty = _facts(tmp_path)
    without = _actions_workflow(facts_empty, "fm", "release.yml", forge="github")
    assert "maturin-wheels" not in without

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["maturin"]\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[ci]\nrunners = ["ubuntu-latest"]\nrequired-context = "gate"\n',
        encoding="utf-8",
    )
    _make_maturin_member(
        tmp_path, name="demo-ext", wheel_platforms='["ubuntu-latest", "macos-latest"]'
    )
    facts = _facts(tmp_path)
    rendered = _actions_workflow(facts, "fm", "release.yml", forge="github")
    assert "maturin-wheels" in rendered
    assert "--job=maturin-wheels" in rendered


def test_tasks_maturin_wheels_and_host_build_with_floor_legs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exercise ``maturin.wheels``, ``host_build``, ``.crate`` packing, and floors."""
    monkeypatch.setattr("livery.extensions.maturin._tasks.workspace_root", lambda: None)
    assert "no workspace" in _refusal(lambda: _tasks.maturin_wheels(_ctx()))

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n'
        '[forge]\nkind = "github"\n',
        encoding="utf-8",
    )
    core_dir = tmp_path / "packages" / "core"
    (core_dir / "src").mkdir(parents=True)
    (core_dir / "Cargo.toml").write_text(
        '[package]\nname = "acme_core"\nversion = "0.2.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    _make_maturin_member(
        tmp_path,
        name="acme-ext",
        depends=[("packages/core", "runtime", "0.1.0")],
    )
    plain_dir = tmp_path / "packages" / "plain"
    (plain_dir / "src").mkdir(parents=True)
    (plain_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-plain"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "-q", "--allow-empty", "-m", "init"], cwd=tmp_path, check=True
    )

    pkgs = {p.name: p for p in discover_packages(tmp_path)}
    monkeypatch.setattr(
        "livery.extensions.maturin._tasks.workspace_root", lambda: tmp_path
    )

    # 1. No maturin members in release -> clean no-op message.
    monkeypatch.setattr(
        "livery.workshop._publish.discover_release",
        lambda _r, _ref: ((pkgs["acme-plain"], "0.1.0"),),
    )
    ctx = _ctx()
    _tasks.maturin_wheels(ctx)
    assert "no maturin members in this release" in capsys.readouterr().out
    assert "CIBW_BUILD" in ctx.env
    assert "CIBW_SKIP" not in ctx.env

    # 2. Pre-existing dist/*.crate + release build + floor proof via one_host_wheel.
    (core_dir / "dist").mkdir()
    existing_crate = core_dir / "dist" / "acme_core-0.2.0.crate"
    existing_crate.write_text("crate", encoding="utf-8")

    monkeypatch.setattr(
        "livery.workshop._publish.discover_release",
        lambda _r, _ref: ((pkgs["acme_core"], "0.2.0"), (pkgs["acme-ext"], "0.2.0")),
    )
    dist_calls: list[dict[str, Any]] = []
    wheel_calls: list[dict[str, Any]] = []
    isolated_calls: list[str] = []

    def _fake_build_dist(
        pkg: Package,
        root: Path,
        *,
        epoch: int = 0,
        wave_crates: dict[str, Path] | None = None,
        **_kw: Any,
    ) -> Path:
        del root, epoch
        dist_calls.append({"pkg": pkg.name, "wave": dict(wave_crates or {})})
        d = pkg.directory / "dist"
        _write_wheel(d, "acme_ext-0.2.0-cp312-abi3-linux_x86_64.whl", {})
        return d

    def _fake_build_wheels(
        pkg: Package,
        root: Path,
        dist: Path,
        *,
        one_host_wheel: bool = False,
        pinned_floors: dict[str, str] | None = None,
        **_kw: Any,
    ) -> dict[str, str]:
        del root
        wheel_calls.append(
            {
                "pkg": pkg.name,
                "one_host_wheel": one_host_wheel,
                "pinned_floors": dict(pinned_floors or {}),
            }
        )
        _write_wheel(dist, "acme_ext-0.2.0-cp314-cp314-linux_x86_64.whl", {})
        return {}

    def _record_isolated(
        pkg: Package, _r: Path, *, resolution: str, wheels_dir: Path | None = None
    ) -> None:
        assert wheels_dir is not None and wheels_dir.is_dir()
        isolated_calls.append(f"{pkg.name}:{resolution}")

    monkeypatch.setattr(_build, "build_dist", _fake_build_dist)
    monkeypatch.setattr(_build, "build_wheels", _fake_build_wheels)
    monkeypatch.setattr(python, "run_isolated_test", _record_isolated)

    _tasks.maturin_wheels(_ctx())
    out = capsys.readouterr().out
    assert "acme-ext:" in out
    assert "proving floor acme_core = 0.1.0 with one host wheel" in out
    assert dist_calls == [{"pkg": "acme-ext", "wave": {"acme_core": existing_crate}}]
    assert wheel_calls == [
        {
            "pkg": "acme-ext",
            "one_host_wheel": True,
            "pinned_floors": {"acme_core": "0.1.0"},
        }
    ]
    assert isolated_calls == ["acme-ext:latest"]

    # 3. Same-version co-release skips separate floor build; cargo package packs .crate.
    existing_crate.unlink()
    monkeypatch.setattr(rust, "resolve_rust_tool", lambda _r, _t: Path("cargo"))
    monkeypatch.setattr(rust, "rust_env", lambda _r, **_kw: {})
    monkeypatch.setattr(
        footman,
        "run",
        lambda _argv, **_kw: SimpleNamespace(code=1, stdout="err", stderr="boom"),
    )
    assert "cargo package -p acme_core exited 1" in _refusal(
        lambda: _ci._package_wave_crate(tmp_path, pkgs["acme_core"], tmp_path / "st")
    )

    def _ok_package(argv: list[str], **_kw: Any) -> SimpleNamespace:
        assert "--exclude-lockfile" in argv
        td = Path(argv[argv.index("--target-dir") + 1])
        pkg_out = td / "package"
        pkg_out.mkdir(parents=True, exist_ok=True)
        (pkg_out / "acme_core-0.2.0.crate").write_text("ok", encoding="utf-8")
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", _ok_package)
    built_crate = _ci._package_wave_crate(tmp_path, pkgs["acme_core"], tmp_path / "st2")
    assert built_crate is not None and built_crate.name == "acme_core-0.2.0.crate"

    wheel_calls.clear()
    _ci.floor_legs(pkgs["acme-ext"], tmp_path, {"packages/core": "0.1.0"}, epoch=123)
    assert wheel_calls == []
    assert "already proved by the main build" in capsys.readouterr().out

    (core_dir / "Cargo.toml").write_text(
        '[package]\nname = "acme_core"\nversion = "0.2.0"\npublish = false\n',
        encoding="utf-8",
    )
    _ci.floor_legs(pkgs["acme-ext"], tmp_path, {"packages/core": "0.9.0"}, epoch=123)
    assert wheel_calls == []


# --- _build, ABI modes, wheel checks, _container ----------------------------


def test_abi3_features_pass_env_and_wheel_planning_modes(tmp_path: Path) -> None:
    """Verify ``abi3_cargo_feature``, pass env, and all 3 ``[wheels] abi`` modes."""
    assert _build.abi3_cargo_feature("cp38") == "pyo3/abi3-py38"
    assert _build.abi3_cargo_feature("cp315t") == "pyo3/abi3-py315"
    assert "invalid stable-ABI tag" in _refusal(
        lambda: _build.abi3_cargo_feature("py3")
    )

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    pkg = _make_maturin_member(
        tmp_path,
        requires_python=">=3.12",
        wheels_abi="mixed",
        maturin_features=["serde", "abi3-py38"],
    )
    bad = Package(
        directory=tmp_path / "missing",
        path="packages/missing",
        name="missing",
        depends=(),
        extensions=("maturin",),
    )
    assert _build._declared_maturin_features(bad) == []
    (tmp_path / "bad" / "pyproject.toml").parent.mkdir()
    (tmp_path / "bad" / "pyproject.toml").write_text("[invalid", encoding="utf-8")
    assert (
        _build._declared_maturin_features(
            Package(
                directory=tmp_path / "bad",
                path="packages/bad",
                name="bad",
                depends=(),
                extensions=("maturin",),
            )
        )
        == []
    )
    assert _build._declared_maturin_features(pkg) == ["serde"]

    abi3_pass = python.WheelPass("abi3", ("3.12", "3.13", "3.14"), "3.12", "cp312")
    env1 = _build._maturin_pass_env(pkg, abi3_pass, {"MATURIN_PEP517_ARGS": "--locked"})
    assert env1["MATURIN_PEP517_ARGS"] == "--locked --features serde,pyo3/abi3-py312"

    per_pass = python.WheelPass("per-interpreter", ("3.14t",), "3.14t", "")
    env2 = _build._maturin_pass_env(pkg, per_pass, {"MATURIN_PEP517_ARGS": "stale"})
    assert env2["MATURIN_PEP517_ARGS"] == "--features serde"

    plain_pkg = _make_maturin_member(
        tmp_path, name="ext2", pkg_dir_rel="ext2", requires_python=">=3.12"
    )
    assert "MATURIN_PEP517_ARGS" not in _build._maturin_pass_env(
        plain_pkg, per_pass, {"MATURIN_PEP517_ARGS": "stale"}
    )

    mixed = python.plan_wheel_passes(
        plain_pkg,
        tmp_path,
        abi3_min=_build.PYO3_ABI3_MIN,
        abi3t_min=_build.PYO3_ABI3T_MIN,
        pythons=("3.12", "3.13", "3.14", "3.14t"),
    )
    assert [p.kind for p in mixed] == ["abi3", "per-interpreter"]
    assert mixed[0].py_api == "cp312"
    assert mixed[1].pythons == ("3.14t",)

    low_pkg = _make_maturin_member(
        tmp_path,
        name="low",
        pkg_dir_rel="low",
        requires_python=">=3.7",
        wheels_abi="stable",
    )
    msg_gil = _refusal(
        lambda: python.plan_wheel_passes(
            low_pkg,
            tmp_path,
            abi3_min=_build.PYO3_ABI3_MIN,
            abi3t_min=_build.PYO3_ABI3T_MIN,
            pythons=("3.7", "3.12"),
        )
    )
    assert ">= 3.8" in msg_gil and "mixed" in msg_gil

    stable_pkg = _make_maturin_member(
        tmp_path,
        name="st",
        pkg_dir_rel="st",
        requires_python=">=3.11",
        wheels_abi="stable",
    )
    msg_ft = _refusal(
        lambda: python.plan_wheel_passes(
            stable_pkg,
            tmp_path,
            abi3_min=_build.PYO3_ABI3_MIN,
            abi3t_min=_build.PYO3_ABI3T_MIN,
            pythons=("3.12", "3.14t"),
        )
    )
    assert "3.15t" in msg_ft and "mixed" in msg_ft

    stable_ok = python.plan_wheel_passes(
        stable_pkg,
        tmp_path,
        abi3_min=_build.PYO3_ABI3_MIN,
        abi3t_min=_build.PYO3_ABI3T_MIN,
        pythons=("3.11", "3.12", "3.15t"),
    )
    assert [(p.kind, p.py_api) for p in stable_ok] == [
        ("abi3", "cp311"),
        ("abi3t", "cp315t"),
    ]


def test_assert_wheels_valid_refuses_pure_and_namespace_init(tmp_path: Path) -> None:
    """Built wheels refuse empty ``dist/``, ``none-any``, and ``__init__.py``."""
    pkg = _make_maturin_member(tmp_path, module_name="acme.ext._native")
    dist = pkg.directory / "dist"
    assert "produced no wheel" in _refusal(
        lambda: _build.assert_wheels_valid(pkg, dist)
    )

    _write_wheel(dist, "ext-0.2.0-py3-none-any.whl", {"acme/ext/_native.so": ""})
    assert "built a pure wheel" in _refusal(
        lambda: _build.assert_wheels_valid(pkg, dist)
    )

    dist_livery = pkg.directory / "dist-livery"
    _write_wheel(
        dist_livery,
        "ext-0.2.0-cp312-abi3-manylinux_2_28_x86_64.whl",
        {"livery/__init__.py": "", "livery/ext/_native.so": ""},
    )
    assert "livery/__init__.py" in _refusal(
        lambda: _build.assert_wheels_valid(pkg, dist_livery)
    )

    dist_parent = pkg.directory / "dist-parent"
    _write_wheel(
        dist_parent,
        "ext-0.2.0-cp312-abi3-manylinux_2_28_x86_64.whl",
        {"acme/__init__.py": "", "acme/ext/__init__.py": "", "acme/ext/_native.so": ""},
    )
    assert "acme/__init__.py" in _refusal(
        lambda: _build.assert_wheels_valid(pkg, dist_parent)
    )

    dist_ok = pkg.directory / "dist-ok"
    _write_wheel(
        dist_ok,
        "ext-0.2.0-cp312-abi3-manylinux_2_28_x86_64.whl",
        {"acme/ext/__init__.py": "", "acme/ext/_native.so": ""},
    )
    _build.assert_wheels_valid(pkg, dist_ok)


def test_build_wheels_build_dist_and_phase_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise ``build``, ``build_wheels`` (host/cibw/musl), and ``build_dist``."""
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    pkg = _make_maturin_member(tmp_path, wheel_builder="host", requires_python=">=3.11")
    monkeypatch.setattr(
        rust,
        "rust_toolchain_env",
        lambda _r: {"PATH": "/custom/bin", "RUSTC": "/custom/bin/rustc"},
    )

    captured_calls: list[dict[str, Any]] = []

    def _fake_run_passes(
        _pkg: Package,
        passes: tuple[python.WheelPass, ...],
        dist: Path,
        *,
        env: dict[str, str],
        builder: str,
        cibw_skip: str,
        one_host_wheel: bool,
        **_kw: Any,
    ) -> dict[str, str]:
        captured_calls.append(
            {
                "passes": passes,
                "builder": builder,
                "cibw_skip": cibw_skip,
                "one_host_wheel": one_host_wheel,
                "epoch": env.get("SOURCE_DATE_EPOCH"),
                "path": env.get("PATH"),
                "env_cibw_skip": env.get("CIBW_SKIP"),
            }
        )
        _write_wheel(
            dist,
            "ext-0.2.0-cp311-abi3-macosx_14_0_arm64.whl",
            {"acme/ext/__init__.py": "", "acme/ext/_native.so": ""},
        )
        return dict(env)

    audited: list[Path] = []
    sdist_code = [0]
    monkeypatch.setattr(python, "run_wheel_passes", _fake_run_passes)
    monkeypatch.setattr(
        python, "audit_stable_wheels", lambda _p, _r, d: audited.append(d)
    )
    monkeypatch.setattr(
        tools,
        "uv",
        SimpleNamespace(
            opts=lambda **_kw: (
                lambda *_args: SimpleNamespace(
                    code=sdist_code[0], stdout="out", stderr="err"
                )
            )
        ),
    )

    # Host build on non-musl skips musllinux; blank CIBW_SKIP is stripped so
    # run_wheel_passes applies cibw_skip while explicit overrides survive.
    from livery.workshop_sdk import PackageInfo, StepInput

    monkeypatch.setattr(_build, "host_is_musl", lambda: False)
    monkeypatch.setenv("CIBW_SKIP", "")
    build_res = _build.build(
        StepInput(
            target=pkg.path,
            config={
                "scoped_packages": [
                    PackageInfo(
                        path=pkg.path,
                        name=pkg.name,
                        version="0.1.0",
                        extensions=pkg.extensions,
                    ).to_data()
                ],
                "phase_inputs": {"epoch": 1700000000},
            },
        )
    )
    assert build_res.reads == {"provides": {"python-distributions": f"{pkg.path}/dist"}}
    assert captured_calls[-1]["cibw_skip"] == "*-musllinux_*"
    assert captured_calls[-1]["env_cibw_skip"] is None
    assert captured_calls[-1]["epoch"] == "1700000000"
    assert audited == [pkg.directory / "dist"]

    # Musl host skips manylinux; configured musl clears skip; cibuildwheel sets env.
    monkeypatch.setattr(_build, "host_is_musl", lambda: True)
    monkeypatch.setattr(
        _container,
        "rust_environment",
        lambda _r, **_kw: {"CARGO_HOME": str(tmp_path / "ch")},
    )
    monkeypatch.setenv("CIBW_SKIP", "pp*")
    _build.build_wheels(pkg, tmp_path, pkg.directory / "dist2", builder="cibuildwheel")
    assert captured_calls[-1]["cibw_skip"] == "*-manylinux_*"
    assert captured_calls[-1]["env_cibw_skip"] == "pp*"
    assert captured_calls[-1]["path"] == "/custom/bin"
    monkeypatch.delenv("CIBW_SKIP")

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n'
        '[toolchain.rust]\ntargets = ["x86_64-unknown-linux-musl"]\n',
        encoding="utf-8",
    )
    _build.build_wheels(pkg, tmp_path, pkg.directory / "dist3", builder="cibuildwheel")
    assert captured_calls[-1]["cibw_skip"] == ""

    sdist_code[0] = 2
    assert "uv build --sdist (ext) exited 2" in _refusal(
        lambda: _build.build_dist(pkg, tmp_path)
    )


def test_effective_wheel_builder_macos_desk_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fall back to host builder on non-CI macOS desks missing framework pythons."""
    abi3_pass = (
        python.WheelPass(
            kind="abi3", pythons=("3.11", "3.12"), build_python="3.11", py_api="cp311"
        ),
    )
    mixed_passes = (
        *abi3_pass,
        python.WheelPass(
            kind="per-interpreter", pythons=("3.14t",), build_python="3.14t"
        ),
    )

    assert (
        _build._effective_wheel_builder(
            "host", abi3_pass, platform="darwin", env={}, framework_versions=tmp_path
        )
        == "host"
    )
    assert (
        _build._effective_wheel_builder(
            "cibuildwheel",
            abi3_pass,
            platform="linux",
            env={},
            framework_versions=tmp_path,
        )
        == "cibuildwheel"
    )
    assert (
        _build._effective_wheel_builder(
            "cibuildwheel",
            abi3_pass,
            platform="darwin",
            env={"CI": "true"},
            framework_versions=tmp_path,
        )
        == "cibuildwheel"
    )
    assert (
        _build._effective_wheel_builder(
            "cibuildwheel",
            mixed_passes,
            platform="darwin",
            env={},
            framework_versions=tmp_path,
        )
        == "host"
    )
    (tmp_path / "3.11").mkdir()
    assert (
        _build._effective_wheel_builder(
            "cibuildwheel",
            mixed_passes,
            platform="darwin",
            env={},
            framework_versions=tmp_path,
        )
        == "host"
    )
    (tmp_path / "3.14").mkdir()
    assert (
        _build._effective_wheel_builder(
            "cibuildwheel",
            mixed_passes,
            platform="darwin",
            env={},
            framework_versions=tmp_path,
        )
        == "cibuildwheel"
    )

    # Also exercise builder=None resolution through build_wheels.
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    pkg = _make_maturin_member(
        ws, wheel_builder="cibuildwheel", requires_python=">=3.11"
    )
    monkeypatch.setattr(
        rust,
        "rust_toolchain_env",
        lambda _r: {"PATH": "/custom/bin", "RUSTC": "/custom/bin/rustc"},
    )
    seen_builders: list[str] = []

    def _fake_run(
        _pkg: Package,
        _passes: tuple[python.WheelPass, ...],
        dist: Path,
        *,
        env: dict[str, str],
        builder: str,
        **_kw: Any,
    ) -> dict[str, str]:
        seen_builders.append(builder)
        _write_wheel(
            dist,
            "ext-0.2.0-cp311-abi3-macosx_14_0_arm64.whl",
            {"acme/ext/__init__.py": "", "acme/ext/_native.so": ""},
        )
        return dict(env)

    monkeypatch.setattr(python, "run_wheel_passes", _fake_run)
    monkeypatch.setattr(python, "audit_stable_wheels", lambda _p, _r, _d: None)
    monkeypatch.setattr(_build, "_effective_wheel_builder", lambda _d, _p: "host")
    _build.build_wheels(pkg, ws, pkg.directory / "dist-auto", builder=None)
    assert seen_builders == ["host"]


def test_container_mounts_and_rust_environment_linux_and_darwin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify container mount deduplication, musl detection, and Linux/Darwin env."""
    root = tmp_path / "ws"
    root.mkdir()
    sub = root / "sub"
    sub.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    expected_mounts = (
        f"-v {root.as_posix()}:{root.as_posix()} "
        f"-v {other.as_posix()}:{other.as_posix()}"
    )
    assert _container.container_mounts([sub, root, other]) == expected_mounts
    assert _container.musl_target_configured(root) is False

    home = Home(tmp_path / "store")
    cargo_bin_dir = tmp_path / "rust-dir" / "bin"
    cargo_bin_dir.mkdir(parents=True)
    cargo_bin = cargo_bin_dir / "cargo"
    monkeypatch.setattr(_container, "store_home", lambda: home)
    monkeypatch.setattr(rust, "resolve_rust_tool", lambda _r, _t: cargo_bin)
    monkeypatch.setattr(
        _container,
        "tool_receipts",
        lambda _r: {"rust": SimpleNamespace(tool_dir=str(tmp_path / "rust-dir"))},
    )

    cargo_home = tmp_path / "cargo-home"
    monkeypatch.setenv("CARGO_HOME", str(cargo_home))
    monkeypatch.setattr(sys, "platform", "darwin")
    assert _container.rust_environment(root) == {
        "CARGO_HOME": str(cargo_home.resolve())
    }

    extra = tmp_path / "extra"
    extra.mkdir()
    monkeypatch.setattr(sys, "platform", "linux")
    linux_env = _container.rust_environment(
        root, extra_mounts=(extra,), pass_env_vars=("EXTRA_VAR",)
    )
    engine = linux_env["CIBW_CONTAINER_ENGINE"]
    assert engine.startswith("docker; create_args: ")
    assert f"-v {root.resolve().as_posix()}:{root.resolve().as_posix()}" in engine
    assert (
        f"-v {home.root.resolve().as_posix()}:{home.root.resolve().as_posix()}"
        in engine
    )
    assert (
        f"-v {cargo_home.resolve().as_posix()}:{cargo_home.resolve().as_posix()}"
        in engine
    )
    assert f"-v {extra.resolve().as_posix()}:{extra.resolve().as_posix()}" in engine
    assert cargo_bin_dir.resolve().as_posix() in linux_env["CIBW_ENVIRONMENT_LINUX"]
    assert linux_env["CIBW_ENVIRONMENT_PASS_LINUX"] == (
        "MATURIN_PEP517_ARGS CARGO_REGISTRIES_LIVERY_TOKEN EXTRA_VAR"
    )


# --- _stamp & _stubtest -----------------------------------------------------


def test_stamp_and_stubtest_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Cover ``_stamp`` delegation and all ``_stubtest.stubtest`` branches."""
    pkg = _make_maturin_member(tmp_path)
    assert _stamp.version_files(pkg) == (pkg.directory / "Cargo.toml",)

    calls: list[str] = []

    def _py_stamp(_m: Package, v: str, _f: object) -> list[str]:
        calls.append(f"py:{v}")
        return ["pyproject.toml"]

    def _rs_floors(_m: Package, _f: object) -> list[str]:
        calls.append("rs")
        return ["Cargo.toml"]

    from livery.workshop_sdk import PackageInfo, StepInput

    monkeypatch.setattr(python, "stamp", _py_stamp)
    monkeypatch.setattr(rust, "raise_floors", _rs_floors)
    step_in = StepInput(
        target=pkg.path,
        config={
            "scoped_packages": [
                PackageInfo(
                    path=pkg.path,
                    name=pkg.name,
                    version="0.1.0",
                    extensions=pkg.extensions,
                ).to_data()
            ],
            "phase_inputs": {
                "version": "0.3.0",
                "floors": {"packages/core": "0.2.0"},
            },
        },
    )
    stamp_res = _stamp.stamp(step_in)
    assert calls == ["py:0.3.0", "rs"]
    assert stamp_res.reads == {
        "provides": {"changed": ["pyproject.toml", "Cargo.toml"]}
    }

    monkeypatch.setenv("WORKSHOP_SKIP_NATIVE_SYNC", "1")
    _stubtest.stubtest(step_in)
    assert "WORKSHOP_SKIP_NATIVE_SYNC=1" in capsys.readouterr().out
    monkeypatch.delenv("WORKSHOP_SKIP_NATIVE_SYNC")

    _stubtest.stubtest(step_in)
    assert capsys.readouterr().out == ""

    (pkg.directory / "src" / "acme" / "ext" / "_native.pyi").write_text(
        "def add(a: int, b: int) -> int: ...\n", encoding="utf-8"
    )
    probe_code = [1]
    seen_envs: list[dict[str, str] | None] = []
    seen_cwds: list[object] = []
    verified: list[str] = []
    expected_cwd = tmp_path / ".workshop" / ".cache" / "stubtest" / pkg.path

    def _fake_run(_argv: list[str], **kw: object) -> SimpleNamespace:
        env = kw.get("env")
        seen_envs.append(env if isinstance(env, dict) else None)
        seen_cwds.append(kw.get("cwd"))
        return SimpleNamespace(code=probe_code[0], stdout="", stderr="")

    def _fake_verify(m: object, *_a: object, **kw: object) -> None:
        env = kw.get("env")
        seen_envs.append(env if isinstance(env, dict) else None)
        seen_cwds.append(kw.get("cwd"))
        verified.append(getattr(m, "name", ""))

    monkeypatch.setattr(footman, "run", _fake_run)
    monkeypatch.setattr(python, "verify_native_stubs", _fake_verify)
    _stubtest.stubtest(step_in)
    assert "native module or mypy unavailable" in capsys.readouterr().out
    assert verified == []
    assert expected_cwd.is_dir()
    assert seen_cwds == [expected_cwd]
    assert (
        seen_envs[-1] is not None and seen_envs[-1]["LLVM_PROFILE_FILE"] == os.devnull
    )

    probe_code[0] = 0
    _stubtest.stubtest(step_in)
    assert verified == ["ext"]
    assert seen_cwds == [expected_cwd, expected_cwd, expected_cwd]
    assert (
        seen_envs[-1] is not None and seen_envs[-1]["LLVM_PROFILE_FILE"] == os.devnull
    )


def test_real_stubtest_fails_when_native_pyi_drifts(tmp_path: Path) -> None:
    """Real ``mypy.stubtest`` fails loudly when ``_native.pyi`` drifts."""
    import shutil

    mypy_py: Path | None = None
    mypy_bin = shutil.which("mypy")
    if mypy_bin:
        first_line = Path(mypy_bin).read_text("utf-8", errors="ignore").splitlines()[0]
        if first_line.startswith("#!"):
            candidate = Path(first_line[2:].strip().split()[0])
            if candidate.is_file():
                mypy_py = candidate
    if mypy_py is None:
        pytest.skip("mypy python interpreter not present on PATH")

    src_pkg = tmp_path / "src" / "acme" / "mod"
    src_pkg.mkdir(parents=True)
    (src_pkg / "__init__.py").write_text("", encoding="utf-8")
    (src_pkg / "_native.py").write_text(
        "def greet(name: str) -> str:\n    return name\n", encoding="utf-8"
    )
    (src_pkg / "_native.pyi").write_text(
        "def missing_fn(x: int) -> int: ...\ndef greet(name: int) -> int: ...\n",
        encoding="utf-8",
    )
    pkg = Package(
        directory=tmp_path,
        path="packages/mod",
        name="mod",
        depends=(),
        extensions=("maturin",),
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "mod"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    msg = _refusal(
        lambda: python.verify_native_stubs(
            pkg,
            tmp_path,
            python_executable=mypy_py,
            cwd=tmp_path,
            env={
                **os.environ,
                "PYTHONPATH": str(tmp_path / "src"),
                "MYPYPATH": str(tmp_path / "src"),
            },
            install_mypy=False,
        )
    )
    assert "stubtest failed" in msg and "missing_fn" in msg


def test_maturin_isolated_test_delegates_and_supersedes_python_and_rust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``test.maturin`` provides ``resolved`` and supersedes python and rust."""
    from livery.workshop import _lifecycle
    from livery.workshop import _steps as registry
    from livery.workshop._extensions import declaration, register_declared

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n',
        encoding="utf-8",
    )
    pkg = _make_maturin_member(tmp_path)
    seen: dict[str, Any] = {}

    def _fake_run_isolated_test(
        package: Package,
        root: Path,
        *,
        release_dirs: tuple[Path, ...] = (),
        resolution: str = "head",
    ) -> dict[str, str]:
        seen["package"] = package
        seen["root"] = root
        seen["release_dirs"] = release_dirs
        seen["resolution"] = resolution
        return {"ext": "0.2.0"}

    state = registry.snapshot()
    try:
        for ext_name in ("python", "rust", "maturin"):
            found = declaration(ext_name)
            assert found is not None
            register_declared(ext_name, found.additions)
        monkeypatch.setattr(python, "run_isolated_test", _fake_run_isolated_test)
        assert _lifecycle.has_isolated_test(pkg) is True
        dist_dir = tmp_path / "dists"
        resolved = _lifecycle.isolated_test(
            pkg, tmp_path, resolution="floor", release_dirs=(dist_dir,)
        )
        assert resolved == {"ext": "0.2.0"}
        assert seen["package"].path == pkg.path
        assert seen["package"].directory == pkg.directory
        assert seen["root"] == tmp_path
        assert seen["release_dirs"] == (dist_dir,)
        assert seen["resolution"] == "floor"
    finally:
        registry.restore(state)
