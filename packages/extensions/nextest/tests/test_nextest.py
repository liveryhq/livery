"""Tests and conformance for ``nextest`` and Rust + Python CI planning."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping
from importlib.metadata import distribution
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.extensions.rust as rust
from livery.extensions.nextest import _steps
from livery.footman import Failed
from livery.workshop import Package, PhaseContext
from livery.workshop import _steps as registry
from livery.workshop._ci_context import RunContext
from livery.workshop._ci_generate import base_tool_subset, leg_tool_subset
from livery.workshop._extensions import (
    declaration,
    mount_extensions,
    register_declared,
    shipping_distribution,
)
from livery.workshop._plan import plan_ci
from livery.workshop._quality import walk
from livery.workshop._sdk_host import bind_workshop_host, invoke_step_body
from livery.workshop._shipped_files import deliver, shipped_drift
from livery.workshop._steps import StepRecord, steps_by_name, tools_for
from livery.workshop.testing import (
    CLAUSES,
    Clause,
    Subject,
    materialise_test_env,
)
from livery.workshop_sdk import ExecResult, Shard, StepInput

REPO_ROOT = Path(__file__).resolve().parents[4]

CONTRACT = """\
[workspace]
name = "acme"
description = "Acme multi-crate Rust and Python workspace."
namespace = "acme"
authors = [{ name = "Acme", email = "dev@acme.test" }]
copyright-year = "2026"
"""


@pytest.fixture
def registered() -> Iterator[tuple[StepRecord, ...]]:
    """Register ``nextest`` declared steps and restore the registry afterward."""
    state = registry.snapshot()
    found = declaration("nextest")
    assert found is not None
    register_declared("nextest", found.additions)
    try:
        yield tuple(
            record
            for record in steps_by_name().values()
            if record.extension == "nextest"
        )
    finally:
        registry.restore(state)


def _provision_tool(root: Path, tool_name: str, _version: str) -> bool:
    root.mkdir(parents=True, exist_ok=True)
    try:
        materialise_test_env(root, REPO_ROOT, (tool_name,), offline=True)
    except Failed:
        return False
    return True


def _try_provision_rust_and_nextest(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> bool:
    if not _provision_tool(root, "rust", "1.100.1"):
        return False
    if not _provision_tool(root, "cargo_nextest", "0.9.154"):
        return False
    monkeypatch.setenv("CARGO_HOME", str(root / ".cargo-home"))
    return True


def _write_rust_pkg(
    root: Path,
    name: str,
    *,
    extensions: tuple[str, ...] = ("rust", "rustfmt", "clippy", "nextest"),
    lib_rs: str | None = None,
    main_rs: str | None = None,
    deps_toml: str = "",
) -> Package:
    pkg_dir = root / "packages" / name
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "Cargo.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2024"\n{deps_toml}',
        encoding="utf-8",
    )
    if lib_rs is not None:
        (pkg_dir / "src" / "lib.rs").write_text(lib_rs, encoding="utf-8")
    if main_rs is not None:
        (pkg_dir / "src" / "main.rs").write_text(main_rs, encoding="utf-8")
    return Package(pkg_dir, f"packages/{name}", name, (), extensions=extensions)


# --- Refusals and conformance first ---------------------------------------------------


@pytest.fixture(autouse=True)
def _bound_host(tmp_path: Path) -> Iterator[None]:
    """Bind a host, as a verb or a step of the extension has one."""
    with bind_workshop_host(tmp_path, extension="nextest"):
        yield


def _generate_lockfile(root: Path) -> None:
    """Write *root*'s ``Cargo.lock`` with the workspace's own cargo."""
    cargo, env = rust.resolve_rust_tool(root, "cargo"), rust.rust_env(root)
    subprocess.run([str(cargo), "generate-lockfile"], cwd=root, env=env, check=True)


def test_distribution_metadata_and_conformance_surface() -> None:
    found = {
        entry.name: entry.value
        for entry in distribution("livery-extensions-nextest").entry_points
        if entry.group == "workshop.extensions"
    }
    assert found == {"nextest": "livery.extensions.nextest"}
    shipped = shipping_distribution("livery.extensions.nextest")
    assert shipped is not None and shipped.name == "livery-extensions-nextest"
    decl = declaration("nextest")
    assert decl is not None and decl.requires == ("rust",)
    assert decl.tools == ("cargo_nextest",)


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_nextest_conforms(clause: Clause, registered: tuple[StepRecord, ...]) -> None:
    assert {record.name for record in registered} == {"test.nextest"}
    subject = Subject(
        "livery.extensions.nextest",
        sets=(("rust",),),
        steps=registered,
    )
    assert clause.judge(subject) == []


def test_unlisted_does_nothing_and_listed_renders_with_preserved_region(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _registry as footman_registry

    root = tmp_path / "ws"
    _write_rust_pkg(root, "core-rs", extensions=("rust",), lib_rs="pub fn ok() {}\n")
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["rust"]\n', encoding="utf-8"
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )

    state = registry.snapshot()
    try:
        with footman_registry.capture():
            assert mount_extensions(root) == ("cpp", "rust")
        assert "test.nextest" not in steps_by_name()
        assert "cargo_nextest" not in {t for t, _ in tools_for(("rust",))}
        deliver(root)
        assert not (root / ".config" / "nextest.toml").exists()

        (root / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["rust", "nextest"]\n', encoding="utf-8"
        )
        with footman_registry.capture():
            assert mount_extensions(root) == ("cpp", "rust", "nextest")
        record = steps_by_name()["test.nextest"]
        assert record.extension == "nextest"
        assert record.after == ("build.cargo",)
        assert "cargo_nextest" in {t for t, _ in tools_for(("rust",))}

        deliver(root)
        cfg = root / ".config" / "nextest.toml"
        assert cfg.is_file()
        assert '[profile.default.junit]\npath = "junit.xml"' in cfg.read_text("utf-8")

        edited = cfg.read_text("utf-8").replace(
            "# -- workshop: end config --\n",
            "fail-fast = false\n# -- workshop: end config --\n",
        )
        cfg.write_text(edited, encoding="utf-8")
        deliver(root)
        assert "fail-fast = false" in cfg.read_text("utf-8")
        assert shipped_drift(root) == []
    finally:
        registry.restore(state)


def test_resolve_cargo_nextest_receipt_which_and_undeployed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._tools import ToolReceipt

    tool_dir = tmp_path / "nextest-dir"
    tool_dir.mkdir()
    exe = tool_dir / "cargo-nextest"
    exe.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda root: {
            "cargo_nextest": ToolReceipt(
                tool="cargo_nextest",
                version="0.9.154",
                host="linux-x64",
                kind="download",
                mode="path",
                paths=(str(tool_dir),),
                tool_dir=str(tool_dir),
            )
        },
    )
    with bind_workshop_host(tmp_path, extension="nextest"):
        assert _steps._resolve_cargo_nextest(tmp_path) == exe.resolve()  # pyright: ignore[reportPrivateUsage]

    exe_win = tool_dir / "cargo-nextest.exe"
    exe_win.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "win32")
    with bind_workshop_host(tmp_path, extension="nextest"):
        assert _steps._resolve_cargo_nextest(tmp_path) == exe_win.resolve()  # pyright: ignore[reportPrivateUsage]

    # Receipt present without binary refuses strictly (never falls back to PATH).
    empty_dir = tmp_path / "empty-tool-dir"
    empty_dir.mkdir()
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda root: {
            "cargo_nextest": ToolReceipt(
                tool="cargo_nextest",
                version="0.9.154",
                host="linux-x64",
                kind="download",
                mode="path",
                paths=(str(empty_dir),),
                tool_dir=str(empty_dir),
            )
        },
    )
    monkeypatch.setattr(shutil, "which", lambda name: str(exe))
    with (
        bind_workshop_host(tmp_path, extension="nextest"),
        pytest.raises(Failed, match="cargo_nextest is not on PATH"),
    ):
        _steps._resolve_cargo_nextest(tmp_path)  # pyright: ignore[reportPrivateUsage]

    # Corrupted receipt raises ValueError -> undeployed (never falls back to PATH).
    def broken_receipts(root: Path) -> dict[str, object]:
        del root
        raise ValueError("bad receipt")

    monkeypatch.setattr("livery.workshop._tools.tool_receipts", broken_receipts)
    with (
        bind_workshop_host(tmp_path, extension="nextest"),
        pytest.raises(Failed, match="cargo_nextest is not on PATH"),
    ):
        _steps._resolve_cargo_nextest(tmp_path)  # pyright: ignore[reportPrivateUsage]


def test_junit_parsing_and_shard_fold() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        bad = base / "bad.xml"
        bad.write_text("<not-xml", encoding="utf-8")
        assert _steps._parse_junit_timings(bad) == {"total_seconds": 0.0, "tests": {}}  # pyright: ignore[reportPrivateUsage]

        good = base / "junit.xml"
        good.write_text(
            '<testsuites><testsuite name="core">'
            '<testcase name="" classname="a" time="0.1"/>'
            '<testcase name="t1" classname="core::tests" time="0.25"/>'
            '<testcase name="t1" classname="core::tests" time="0.25"/>'
            '<testcase name="t2" time="invalid"/>'
            "</testsuite></testsuites>",
            encoding="utf-8",
        )
        parsed = _steps._parse_junit_timings(good)  # pyright: ignore[reportPrivateUsage]
        assert parsed == {
            "total_seconds": 0.5,
            "tests": {"core::tests::t1": 0.5, "t2": 0.0},
        }

        folder = _steps.fold_outputs(base)["nextest-timings.json"]
        folded = folder(
            [
                {"tests": {"core::t1": 0.2, "bad": "skip"}},
                {"tests": {"core::t1": 0.3, "core::t2": 0.4}, "ignored": 1},
                {"tests": "not-a-dict"},
            ]
        )
        assert folded == {
            "total_seconds": 0.9,
            "tests": {"core::t1": 0.5, "core::t2": 0.4},
        }


def _invoke_nextest(ctx: PhaseContext) -> None:
    invoke_step_body(ctx, steps_by_name()["test.nextest"], _steps.run_nextest)


def test_only_packages_owning_a_crate_are_units(tmp_path: Path) -> None:
    # The workspace's own tests hold the root's extensions, rust among
    # them, and own no crate: cargo refuses a package it does not know.
    for directory in ("packages/one", "packages/many/crates/inner"):
        (tmp_path / directory).mkdir(parents=True)
        (tmp_path / directory / "Cargo.toml").write_text("[package]\n")
    (tmp_path / "tests").mkdir()
    step = StepInput(
        target=".",
        config={
            "scoped_packages": [
                {"path": path, "name": path, "extensions": ["rust"]}
                for path in ("packages/one", "packages/many", "tests")
            ]
        },
    )
    with bind_workshop_host(tmp_path, extension="nextest"):
        assert _steps.discover_nextest_units(step) == (
            "packages/one",
            "packages/many",
        )


def test_run_nextest_mocked_sharding_crates_ci_spool_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["nextest"]\n', encoding="utf-8"
    )
    _invoke_nextest(PhaseContext(root=root, packages=()))

    multi = root / "packages" / "multi"
    (multi / "crates" / "lib-c" / "src").mkdir(parents=True)
    (multi / "crates" / "lib-c" / "Cargo.toml").write_text(
        '[package]\nname = "lib-c"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (multi / "crates" / "lib-c" / "src" / "lib.rs").write_text(
        "pub fn c() {}\n", encoding="utf-8"
    )
    (multi / "crates" / "bin-d" / "src").mkdir(parents=True)
    (multi / "crates" / "bin-d" / "Cargo.toml").write_text(
        '[package]\nname = "bin-d"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (multi / "crates" / "bin-d" / "src" / "main.rs").write_text(
        "fn main() {}\n", encoding="utf-8"
    )
    (multi / "crates" / "not-a-crate").mkdir()
    pkg = Package(multi, "packages/multi", "multi", (), extensions=("rust",))

    cargo = tmp_path / "bin" / "cargo"
    nextest_bin = tmp_path / "nextest-bin" / "cargo-nextest"
    monkeypatch.setattr(rust, "resolve_rust_tool", lambda r, b: cargo)
    monkeypatch.setattr(_steps, "_resolve_cargo_nextest", lambda r: nextest_bin)
    seen_env_pkgs: list[object] = []

    def _fake_rust_env(_r: Path, *, packages: object = None) -> dict[str, str]:
        seen_env_pkgs.append(packages)
        return {"PATH": ""}

    monkeypatch.setattr(rust, "rust_env", _fake_rust_env)

    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(_steps, "_in_ci_run", lambda: True)
    spooled: list[tuple[str, dict[str, object]]] = []

    def fake_leave(r: Path, name: str, data: Mapping[str, object]) -> Path:
        spooled.append((name, dict(data)))
        return r / name

    monkeypatch.setattr("livery.workshop._metrics.leave_leg_file", fake_leave)

    def ok_exec(argv: object, **kwargs: object) -> ExecResult:
        raw_env = kwargs.get("env")
        env = (
            {str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, Mapping)
            else {}
        )
        assert isinstance(argv, (list, tuple))
        calls.append(([str(x) for x in argv], env))
        return ExecResult(0)

    monkeypatch.setattr(_steps, "_exec_cmd", ok_exec)
    junit = root / _steps.JUNIT_REL
    junit.parent.mkdir(parents=True, exist_ok=True)
    junit.write_text(
        '<testsuite><testcase name="u" classname="c" time="0.1"/></testsuite>',
        encoding="utf-8",
    )

    # Shard 1 runs nextest and runs --doc ONLY on lib-c (skipping bin-d).
    _invoke_nextest(
        PhaseContext(
            root=root, packages=(pkg,), shard=Shard(1, 2), arguments=("--retries", "1")
        )
    )
    assert isinstance(seen_env_pkgs[0], tuple) and len(seen_env_pkgs[0]) == 1
    assert seen_env_pkgs[0][0].path == "packages/multi"
    assert calls[0][0] == [
        str(cargo),
        "nextest",
        "run",
        "--locked",
        "--no-tests=pass",
        "-p",
        "bin-d",
        "-p",
        "lib-c",
        "--partition",
        "hash:1/2",
        "--retries",
        "1",
    ]
    assert str(nextest_bin.parent) in calls[0][1]["PATH"].split(os.pathsep)
    assert calls[1][0] == [str(cargo), "test", "--doc", "--locked", "-p", "lib-c"]
    assert spooled and spooled[-1][0] == _steps.LEG_TIMINGS_FILE
    assert json.loads((root / _steps.TIMINGS_REL).read_text("utf-8"))["tests"] == {
        "c::u": 0.1
    }

    # Shard 2 with nextest_bin already on PATH skips --doc cleanly.
    calls.clear()
    monkeypatch.setattr(
        rust, "rust_env", lambda r, **_kw: {"PATH": str(nextest_bin.parent)}
    )
    _invoke_nextest(PhaseContext(root=root, packages=(pkg,), shard=Shard(2, 2)))
    assert len(calls) == 1
    assert "--partition" in calls[0][0] and "hash:2/2" in calls[0][0]

    # Top-level lib crate + binary-only crate outside CI without junit.xml
    calls.clear()
    junit.unlink()
    monkeypatch.setattr(_steps, "_in_ci_run", lambda: False)
    top_lib = _write_rust_pkg(root, "top-lib", lib_rs="pub fn f() {}\n")
    top_bin = _write_rust_pkg(root, "top-bin", main_rs="fn main() {}\n")
    _invoke_nextest(PhaseContext(root=root, packages=(top_lib,)))
    assert calls[-1][0] == [str(cargo), "test", "--doc", "--locked", "-p", "top-lib"]
    calls.clear()
    _invoke_nextest(PhaseContext(root=root, packages=(top_bin,)))
    assert len(calls) == 1

    # Refusals: nextest fails, then doctest fails.
    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda argv, **kwargs: ExecResult(1, stderr=b"failed test"),
    )
    with pytest.raises(Failed, match="cargo nextest run exited 1"):
        _invoke_nextest(PhaseContext(root=root, packages=(pkg,)))

    def doc_fails(argv: object, **kwargs: object) -> ExecResult:
        del kwargs
        assert isinstance(argv, (list, tuple))
        return ExecResult(101 if "--doc" in argv else 0, stderr=b"bad doc")

    monkeypatch.setattr(_steps, "_exec_cmd", doc_fails)
    with pytest.raises(Failed, match="cargo test --doc exited 101"):
        _invoke_nextest(PhaseContext(root=root, packages=(pkg,)))


def test_live_multi_crate_gate_steps_and_ci_plan_tool_subsetting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    if not _try_provision_rust_and_nextest(root, monkeypatch):
        pytest.skip(
            "rust 1.100.1 and cargo_nextest 0.9.154 missing from toolroom store"
        )

    (root / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["rustfmt", "clippy", "nextest", "python", "pytest"]\n'
        + '[ci]\nrunners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    core_pkg = _write_rust_pkg(
        root,
        "core-rs",
        lib_rs=(
            "#![warn(missing_docs)]\n"
            "//! Core library.\n\n"
            "/// Add two integers.\n"
            "///\n"
            "/// ```\n"
            "/// assert_eq!(core_rs::add(2, 3), 5);\n"
            "/// ```\n"
            "pub fn add(a: i32, b: i32) -> i32 {\n"
            "    a + b\n"
            "}\n\n"
            "#[cfg(test)]\n"
            "mod tests {\n"
            "    #[test]\n"
            "    fn adds() {\n"
            "        assert_eq!(super::add(1, 2), 3);\n"
            "    }\n"
            "}\n"
        ),
    )
    cli_pkg = _write_rust_pkg(
        root,
        "cli-rs",
        main_rs=(
            "//! CLI binary.\n"
            "fn main() {\n"
            '    println!("{}", core_rs::add(1, 2));\n'
            "}\n\n"
            "#[cfg(test)]\n"
            "mod tests {\n"
            "    #[test]\n"
            "    fn cli_ok() {\n"
            "        assert_eq!(core_rs::add(2, 2), 4);\n"
            "    }\n"
            "}\n"
        ),
        deps_toml=(
            '[dependencies]\ncore-rs = { path = "../core-rs", version = "0.1.0" }\n'
        ),
    )
    py_dir = root / "packages" / "py-only"
    (py_dir / "src" / "py_only").mkdir(parents=True)
    (py_dir / "pyproject.toml").write_text(
        '[project]\nname = "py-only"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (py_dir / "src" / "py_only" / "__init__.py").write_text("", encoding="utf-8")
    (py_dir / "tests").mkdir()
    (py_dir / "tests" / "test_ok.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    py_pkg = Package(
        py_dir, "packages/py-only", "py-only", (), extensions=("python", "pytest")
    )

    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.email", "dev@acme.test"], cwd=root, check=True
    )
    subprocess.run(["git", "config", "user.name", "Acme"], cwd=root, check=True)

    state = registry.snapshot()
    try:
        mount_extensions(root)
        deliver(root)
        assert (root / "rustfmt.toml").is_file()
        assert (root / "clippy.toml").is_file()
        assert (root / ".config" / "nextest.toml").is_file()

        _generate_lockfile(root)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=root, check=True)

        # Failing doctest in core-rs/src/lib.rs fails test.nextest
        bad_doc = core_pkg.directory / "src" / "lib.rs"
        orig_lib = bad_doc.read_text("utf-8")
        bad_doc.write_text(
            orig_lib.replace(
                "assert_eq!(core_rs::add(2, 3), 5);",
                "assert_eq!(core_rs::add(2, 3), 99);",
            ),
            encoding="utf-8",
        )
        with pytest.raises(Failed, match="cargo test --doc exited"):
            walk(
                PhaseContext(root=root, packages=(core_pkg, cli_pkg, py_pkg)),
                only=frozenset({"build.cargo", "test.nextest"}),
            )

        # Restore green doctest and verify all 5 Rust gate steps pass green!
        bad_doc.write_text(orig_lib, encoding="utf-8")
        walk(
            PhaseContext(root=root, packages=(core_pkg, cli_pkg, py_pkg)),
            only=frozenset(
                {
                    "format.rustfmt",
                    "lint.clippy",
                    "build.cargo",
                    "test.nextest",
                    "lint.rustdoc",
                }
            ),
        )
        timings = json.loads((root / _steps.TIMINGS_REL).read_text("utf-8"))
        assert timings["total_seconds"] >= 0.0
        assert any("adds" in key for key in timings["tests"])
        assert any("cli_ok" in key for key in timings["tests"])

        # Verify the base tool subset includes rust (from format.rustfmt)
        # and pure-Python legs exclude rust / cargo_nextest!
        base_mode, base_tools, _hash = base_tool_subset(root)
        assert base_mode == "subset"
        assert "rust" in base_tools

        py_tools, skip_native = leg_tool_subset(root, ("packages/py-only",))
        assert "rust" not in py_tools
        assert "cargo_nextest" not in py_tools
        assert skip_native is True

        rust_tools, _skip_rust_native = leg_tool_subset(root, ("packages/core-rs",))
        assert {"rust", "cargo_nextest"} <= set(rust_tools)

        # Verify plan_ci writes run-plan.json, schedules format.rustfmt on a base leg
        # (variants=() -> that leg installs rust),
        # and includes rust/cargo_nextest on full-workspace runs while excluding
        # them on pure-Python PR legs!
        assert steps_by_name()["format.rustfmt"].variants == ()
        matrix, _planned = plan_ci(
            root,
            run=RunContext(
                forge="github",
                run_id="42",
                event="push",
                ref="refs/heads/main",
                head_sha="",
            ),
            record=True,
        )
        plan_file = root / ".workshop" / "plan-meta" / "run-plan.json"
        assert plan_file.is_file()
        plan_data = json.loads(plan_file.read_text("utf-8"))
        scheduled = {step for leg in plan_data["base"] for step in leg["steps"]}
        assert "format.rustfmt" in scheduled
        assert "test.nextest" not in scheduled
        base_entry, test_entry = (
            next(e for e in matrix["include"] if e["label"].startswith(job))
            for job in ("base", "test")
        )
        assert "rust" in base_entry["sync_tools"].split(",")
        test_tools = test_entry["sync_tools"].split(",")
        assert {"rust", "cargo_nextest"} <= set(test_tools)

        monkeypatch.setattr(
            "livery.workshop._plan._pr_affected_package_paths",
            lambda r, pkgs, active_run, **_known: frozenset({"packages/py-only"}),
        )
        # Without affected-legs or proved rows, check --role=test walks all
        # crates on the leg, so rust and cargo_nextest remain required.
        unproved_matrix, _ = plan_ci(
            root,
            run=RunContext(
                forge="github",
                run_id="43",
                event="pull_request",
                ref="refs/pull/43/merge",
                head_sha="",
            ),
            record=False,
        )
        unproved_tools = {
            tool
            for entry in unproved_matrix["include"]
            if entry["label"].startswith("test")
            for tool in entry["sync_tools"].split(",")
            if tool
        }
        assert {"rust", "cargo_nextest"} <= unproved_tools

        # With affected-legs enabled, the PR narrows to py-only and omits Rust tools.
        (root / "workshop.toml").write_text(
            CONTRACT
            + 'extensions = ["rustfmt", "clippy", "nextest", "python", "pytest"]\n'
            + '[ci]\nrunners = ["ubuntu-latest"]\naffected-legs = true\n',
            encoding="utf-8",
        )
        py_matrix, _ = plan_ci(
            root,
            run=RunContext(
                forge="github",
                run_id="44",
                event="pull_request",
                ref="refs/pull/44/merge",
                head_sha="",
            ),
            record=False,
        )
        (py_entry,) = (
            entry for entry in py_matrix["include"] if entry["label"].startswith("test")
        )
        py_leg_tools = {t for t in py_entry["sync_tools"].split(",") if t}
        assert "rust" not in py_leg_tools
        assert "cargo_nextest" not in py_leg_tools
        assert py_entry["skip_native_sync"] == "1"
    finally:
        registry.restore(state)


def test_live_rust_coverage_off_generics_contexts_floors_and_html_ranges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.coverage import _floors as coverage_floors
    from livery.extensions.coverage import _pages as coverage_pages
    from livery.extensions.coverage._parts import part_files, read_part

    root = tmp_path / "ws"
    if not _try_provision_rust_and_nextest(root, monkeypatch):
        pytest.skip(
            "rust 1.100.1 and cargo_nextest 0.9.154 missing from toolroom store"
        )
    if not _provision_tool(root, "llvm_tools", "1.100.1"):
        pytest.skip("llvm_tools 1.100.1 missing from toolroom store")

    (root / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["rustfmt", "clippy", "nextest", "coverage", "docs"]\n'
        + '[ci]\nrunners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    core_pkg = _write_rust_pkg(
        root,
        "core-rs",
        extensions=("rust", "rustfmt", "clippy", "nextest"),
        lib_rs=(
            "/// Adds two integers.\n"
            "///\n"
            "/// ```\n"
            "/// assert_eq!(core_rs::add(2, 3), 5);\n"
            "/// ```\n"
            "pub fn add(a: i32, b: i32) -> i32 {\n"
            "    a + b\n"
            "}\n\n"
            "pub fn scale<T: std::ops::Mul<Output = T> + Copy>(x: T, f: T) -> T {\n"
            "    x * f\n"
            "}\n\n"
            "pub fn pick(x: i32) -> i32 {\n"
            "    if x > 0 { x + 1 } else { x - 1 }\n"
            "}\n\n"
            "pub fn alpha_only() -> i32 {\n"
            "    10\n"
            "}\n\n"
            "pub fn beta_only() -> i32 {\n"
            "    20\n"
            "}\n\n"
            "#[cfg(test)]\n"
            "mod tests {\n"
            "    #[test]\n"
            "    fn unit_adds_and_scales_i32() {\n"
            "        assert_eq!(super::add(1, 2), 3);\n"
            "        assert_eq!(super::scale(3_i32, 4_i32), 12);\n"
            "    }\n"
            "}\n"
        ),
    )
    # Write workshop.toml with docs coverage + floor
    (core_pkg.directory / "workshop.toml").write_text(
        "[coverage]\nfloor = 50\n\n"
        '[docs]\ncoverage = [{ label = "Rust", path = "htmlcov" }]\n',
        encoding="utf-8",
    )
    tests_dir = core_pkg.directory / "tests"
    tests_dir.mkdir()
    (tests_dir / "alpha.rs").write_text(
        "#[test]\nfn runs_alpha() {\n"
        "    assert_eq!(core_rs::alpha_only(), 10);\n"
        "    assert_eq!(core_rs::pick(5), 6);\n"
        "    assert_eq!(core_rs::scale(2_i64, 5_i64), 10);\n"
        "}\n",
        encoding="utf-8",
    )
    (tests_dir / "beta.rs").write_text(
        "#[test]\nfn runs_beta() {\n    assert_eq!(core_rs::beta_only(), 20);\n}\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.email", "dev@acme.test"], cwd=root, check=True
    )
    subprocess.run(["git", "config", "user.name", "Acme"], cwd=root, check=True)

    state = registry.snapshot()
    try:
        mount_extensions(root)
        deliver(root)
        _generate_lockfile(root)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=root, check=True)

        walk(
            PhaseContext(root=root, packages=(core_pkg,)),
            only=frozenset({"build.cargo", "test.nextest"}),
        )

        (written,) = part_files(root)
        part = read_part(written, root)
        assert part.measurer.name == "llvm-cov"
        assert part.measurer.columns is True
        assert "tests/alpha" in part.contexts
        assert "tests/beta" in part.contexts

        entry = part.files["packages/core-rs/src/lib.rs"]
        # Unit test executed add() on line 7
        assert 7 in entry.executed
        # Generic scale<T> merged cleanly across i32 & i64 instantiations (line 11)
        assert 11 in entry.executed
        # tests/alpha and tests/beta recorded distinct reached contexts (lines 19, 23)
        alpha_idx = part.contexts.index("tests/alpha")
        beta_idx = part.contexts.index("tests/beta")
        assert alpha_idx in entry.reached[19] and beta_idx not in entry.reached[19]
        assert beta_idx in entry.reached[23] and alpha_idx not in entry.reached[23]
        # Demangled functions (no ::h<16-hex>)
        fn_names = {r.name for r in entry.regions}
        assert any("add" in n and "::h" not in n for n in fn_names)

        # Column ranges captured (else arm of pick on line 15 never ran)
        assert entry.ranges
        assert 15 in entry.partial

        # Floor check passes at floor=50, fails when raised to floor=101
        coverage_floors.enforce_coverage(root, (core_pkg,))
        (core_pkg.directory / "workshop.toml").write_text(
            "[coverage]\nfloor = 101\n\n"
            '[docs]\ncoverage = [{ label = "Rust", path = "htmlcov" }]\n',
            encoding="utf-8",
        )
        from livery.workshop._contract import forget_contracts

        forget_contracts()
        with pytest.raises(Failed, match="below the committed floor"):
            coverage_floors.enforce_coverage(root, (core_pkg,))

        # Coverage HTML page renders lines, functions, and column ranges
        assert coverage_pages.draw(root, merged=False) == ["core-rs"]
        htmlcov = core_pkg.directory / "htmlcov"
        assert (htmlcov / "index.html").is_file()
        assert (htmlcov / "function_index.html").is_file()
        page_files = list(htmlcov.glob("f_*_lib_rs.html"))
        assert len(page_files) == 1
        markup = page_files[0].read_text(encoding="utf-8")
        assert ' nr">' in markup or 'class="nr"' in markup

        # Two sharded runs (1of2 + 2of2) merge to cover both alpha_only and beta_only.
        from livery.extensions.coverage._format import merge as merge_parts

        shard_parts = []
        for idx in (1, 2):
            walk(
                PhaseContext(root=root, packages=(core_pkg,), shard=Shard(idx, 2)),
                only=frozenset({"build.cargo", "test.nextest"}),
            )
            (shard_file,) = part_files(root)
            shard_parts.append(read_part(shard_file, root))
        merged_shards = merge_parts(shard_parts)
        merged_entry = merged_shards.files["packages/core-rs/src/lib.rs"].entry
        assert 19 in merged_entry.counts
        assert 23 in merged_entry.counts
    finally:
        registry.restore(state)


def test_live_rust_coverage_off_attribute_unmapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.coverage._parts import part_files, read_part

    root = tmp_path / "ws"
    if not _try_provision_rust_and_nextest(root, monkeypatch):
        pytest.skip(
            "rust 1.100.1 and cargo_nextest 0.9.154 missing from toolroom store"
        )
    if not _provision_tool(root, "llvm_tools", "1.100.1"):
        pytest.skip("llvm_tools 1.100.1 missing from toolroom store")

    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["nextest", "coverage"]\n',
        encoding="utf-8",
    )
    off_pkg = _write_rust_pkg(
        root,
        "off-rs",
        extensions=("rust", "nextest"),
        lib_rs=(
            "#![feature(coverage_attribute)]\n\n"
            "pub fn counted(x: i32) -> i32 {\n"
            "    x + 1\n"
            "}\n\n"
            "#[coverage(off)]\n"
            "pub fn unmapped_secret(x: i32) -> i32 {\n"
            "    x * 7\n"
            "}\n\n"
            "#[cfg(test)]\n"
            "mod tests {\n"
            "    #[test]\n"
            "    fn checks_counted() {\n"
            "        assert_eq!(super::counted(1), 2);\n"
            "        assert_eq!(super::unmapped_secret(2), 14);\n"
            "    }\n"
            "}\n"
        ),
    )
    # rustc 1.100.1 still gates #[coverage(off)] behind #![feature(coverage_attribute)]
    monkeypatch.setenv("RUSTC_BOOTSTRAP", "1")
    monkeypatch.setenv("RUSTFLAGS", "-Zallow-features=coverage_attribute")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "user.email", "dev@acme.test"], cwd=root, check=True
    )
    subprocess.run(["git", "config", "user.name", "Acme"], cwd=root, check=True)

    state = registry.snapshot()
    try:
        mount_extensions(root)
        deliver(root)
        _generate_lockfile(root)
        walk(
            PhaseContext(root=root, packages=(off_pkg,)),
            only=frozenset({"test.nextest"}),
        )
        (written,) = part_files(root)
        part = read_part(written, root)
        entry = part.files["packages/off-rs/src/lib.rs"]
        assert 4 in entry.executed
        # #[coverage(off)] lines (8-10) stay unmapped (neither statements nor excluded)
        assert not (entry.statements & {8, 9, 10})
        assert not (entry.excluded & {8, 9, 10})
    finally:
        registry.restore(state)


def test_coverage_llvm_tool_resolution_and_mismatch_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Missing workshop.toml -> coverage inactive
    assert not _steps._coverage_active(tmp_path / "absent")  # pyright: ignore[reportPrivateUsage]

    # _resolve_llvm_tool across receipt, missing binary, ValueError, undeployed.
    from livery.workshop._tools import ToolReceipt

    tool_dir = tmp_path / "llvm-bin"
    tool_dir.mkdir()
    profdata = tool_dir / "llvm-profdata"
    profdata.write_text("", encoding="utf-8")
    profdata_exe = tool_dir / "llvm-profdata.exe"
    profdata_exe.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda root: {
            "llvm_tools": ToolReceipt(
                tool="llvm_tools",
                version="1.100.1",
                host="linux-x64",
                kind="download",
                mode="path",
                paths=(str(tool_dir),),
                tool_dir=str(tool_dir),
            )
        },
    )
    with bind_workshop_host(tmp_path, extension="nextest"):
        assert (
            _steps._resolve_llvm_tool(tmp_path, "llvm-profdata") == profdata.resolve()
        )  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(sys, "platform", "win32")
    with bind_workshop_host(tmp_path, extension="nextest"):
        assert (
            _steps._resolve_llvm_tool(tmp_path, "llvm-profdata")
            == profdata_exe.resolve()
        )  # pyright: ignore[reportPrivateUsage]

    empty_dir = tmp_path / "llvm-empty"
    empty_dir.mkdir()
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda root: {
            "llvm_tools": ToolReceipt(
                tool="llvm_tools",
                version="1.100.1",
                host="linux-x64",
                kind="download",
                mode="path",
                paths=(str(empty_dir),),
                tool_dir=str(empty_dir),
            )
        },
    )
    monkeypatch.setattr(shutil, "which", lambda name: str(profdata))
    with bind_workshop_host(tmp_path, extension="nextest"):
        assert (
            _steps._resolve_llvm_tool(tmp_path, "llvm-profdata", required=False) is None
        )  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(Failed, match="llvm_tools is not on PATH"):
            _steps._resolve_llvm_tool(tmp_path, "llvm-profdata", required=True)  # pyright: ignore[reportPrivateUsage]

    def bad_receipts(root: Path) -> dict[str, object]:
        del root
        raise ValueError("corrupt")

    monkeypatch.setattr("livery.workshop._tools.tool_receipts", bad_receipts)
    with bind_workshop_host(tmp_path, extension="nextest"):
        assert (
            _steps._resolve_llvm_tool(tmp_path, "llvm-cxxfilt", required=False) is None
        )  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(Failed, match="llvm_tools is not on PATH"):
            _steps._resolve_llvm_tool(tmp_path, "llvm-profdata", required=True)  # pyright: ignore[reportPrivateUsage]

    # _check_llvm_rust_compatibility refuses naming both rust and llvm_tools
    monkeypatch.setattr(
        _steps,
        "_tool_versions",
        lambda: {"rust": "1.100.1", "llvm_tools": "1.100.1"},
    )
    _steps._check_llvm_rust_compatibility(tmp_path)  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(
        _steps,
        "_tool_versions",
        lambda: {"rust": "1.100.1", "llvm_tools": "1.99.0"},
    )
    monkeypatch.setattr(
        rust,
        "read_toolchain_receipt",
        lambda root: SimpleNamespace(version="1.100.1", llvm_version="21.1"),
    )
    with pytest.raises(
        Failed,
        match=(
            r"rust toolchain is 1\.100\.1 \(LLVM 21\.1\) "
            r"while llvm_tools is 1\.99\.0"
        ),
    ):
        _steps._check_llvm_rust_compatibility(tmp_path)  # pyright: ignore[reportPrivateUsage]

    # _merge_profraws failure refuses naming both rust and llvm_tools
    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(0),
    )
    assert (
        _steps._merge_profraws(  # pyright: ignore[reportPrivateUsage]
            tmp_path, profdata, [tmp_path / "a.profraw"], tmp_path / "a.profdata"
        )
        == tmp_path / "a.profdata"
    )

    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(1, stderr=b"unsupported version 99"),
    )
    with pytest.raises(
        Failed,
        match=(
            r"llvm-profdata merge exited 1 .* "
            r"between rust 1\.100\.1 \(LLVM 21\.1\) and llvm_tools 1\.99\.0"
        ),
    ):
        _steps._merge_profraws(
            tmp_path, profdata, [tmp_path / "a.profraw"], tmp_path / "a.profdata"
        )  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(_steps, "_tool_versions", lambda: {})
    monkeypatch.setattr(rust, "read_toolchain_receipt", lambda root: None)
    with pytest.raises(
        Failed,
        match=r"between rust unknown and llvm_tools unknown",
    ):
        _steps._profdata_mismatch_refusal(tmp_path, 2, "bad")  # pyright: ignore[reportPrivateUsage]

    # [for.coverage.toolroom] requires llvm_tools only when coverage is mounted
    ws = tmp_path / "gate-ws"
    _write_rust_pkg(ws, "core-rs", lib_rs="pub fn f() {}\n")
    (ws / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["nextest"]\n', encoding="utf-8"
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: ws
    )
    from livery.workshop._extensions import extension_tools
    from livery.workshop._tools import tool_names

    state = registry.snapshot()
    try:
        mount_extensions(ws)
        assert "llvm_tools" not in extension_tools(ws)["nextest"]
        assert "llvm_tools" not in tool_names(ws)

        (ws / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["nextest", "coverage"]\n', encoding="utf-8"
        )
        mount_extensions(ws)
        assert "llvm_tools" in extension_tools(ws)["nextest"]
        assert "llvm_tools" in tool_names(ws)
    finally:
        registry.restore(state)


def test_coverage_collection_unit_edges_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    root = tmp_path / "ws"
    pkg = _write_rust_pkg(root, "core-rs", lib_rs="pub fn f() -> i32 { 1 }\n")
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["nextest", "coverage"]\n', encoding="utf-8"
    )
    cargo = tmp_path / "bin" / "cargo"
    nextest_bin = tmp_path / "bin" / "cargo-nextest"
    profdata_bin = tmp_path / "bin" / "llvm-profdata"
    cov_bin = tmp_path / "bin" / "llvm-cov"
    cxxfilt_bin = tmp_path / "bin" / "llvm-cxxfilt"
    lib_bin = tmp_path / "target" / "core_rs-unit"
    alpha_bin = tmp_path / "target" / "alpha-bin"
    for p in (
        cargo,
        nextest_bin,
        profdata_bin,
        cov_bin,
        cxxfilt_bin,
        lib_bin,
        alpha_bin,
    ):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("", encoding="utf-8")

    # _append_flag deduplicates
    env_flags: dict[str, str] = {"RUSTFLAGS": "-C instrument-coverage"}
    _steps._append_flag(env_flags, "RUSTFLAGS", "-C instrument-coverage")  # pyright: ignore[reportPrivateUsage]
    assert env_flags["RUSTFLAGS"] == "-C instrument-coverage"

    # _list_test_suites refusals & filtering
    crate_map = _steps._crate_to_package((pkg,))  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(2, stderr=b"err"),
    )
    with pytest.raises(Failed, match="cargo nextest list exited 2"):
        _steps._list_test_suites(root, cargo, ("-p", "core-rs"), {}, crate_map)  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(0, stdout=b"{bad"),
    )
    with pytest.raises(Failed, match="cargo nextest list printed invalid JSON"):
        _steps._list_test_suites(root, cargo, ("-p", "core-rs"), {}, crate_map)  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(0, stdout=b'{"rust-suites": []}'),
    )
    assert _steps._list_test_suites(root, cargo, (), {}, crate_map) == []  # pyright: ignore[reportPrivateUsage]

    listed_payload = {
        "rust-suites": {
            "bad": "skip",
            "unknown": {"package-name": "other", "binary-path": str(lib_bin)},
            "missing-bin": {
                "package-name": "core-rs",
                "binary-path": str(tmp_path / "gone"),
            },
            "valid": {
                "package-name": "core-rs",
                "kind": "lib",
                "binary-name": "core-rs",
                "binary-path": str(lib_bin),
                "testcases": "not-dict",
            },
        }
    }
    seen_cmds: list[list[str]] = []

    def capture_list(argv: object, **kw: object) -> ExecResult:
        del kw
        assert isinstance(argv, (list, tuple))
        seen_cmds.append([str(x) for x in argv])
        return ExecResult(0, stdout=json.dumps(listed_payload).encode("utf-8"))

    monkeypatch.setattr(_steps, "_exec_cmd", capture_list)
    suites = _steps._list_test_suites(
        root, cargo, (), {}, crate_map, ("--partition", "hash:2/2")
    )  # pyright: ignore[reportPrivateUsage]
    assert len(suites) == 1 and suites[0].testcases == ()
    assert seen_cmds[-1][-2:] == ["--partition", "hash:2/2"]

    listed_filtered = {
        "rust-suites": {
            "filtered": {
                "package-name": "core-rs",
                "kind": "lib",
                "binary-name": "core-rs",
                "binary-path": str(lib_bin),
                "testcases": {
                    "keep": {"ignored": False, "filter-match": {"status": "matches"}},
                    "skip_ign": {"ignored": True},
                    "skip_part": {"filter-match": {"status": "mismatch"}},
                },
            }
        }
    }
    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(
            0, stdout=json.dumps(listed_filtered).encode("utf-8")
        ),
    )
    filtered_suites = _steps._list_test_suites(
        root, cargo, (), {}, crate_map, ("--partition", "hash:1/2")
    )  # pyright: ignore[reportPrivateUsage]
    assert filtered_suites[0].testcases == ("keep",)

    assert _steps._testcase_selected("non-dict") is True  # pyright: ignore[reportPrivateUsage]
    assert _steps._testcase_selected({"ignored": True}) is False  # pyright: ignore[reportPrivateUsage]
    assert _steps._testcase_selected({"filter-match": {"status": "mismatch"}}) is False  # pyright: ignore[reportPrivateUsage]
    assert _steps._testcase_selected({"filter-match": {"status": "matches"}}) is True  # pyright: ignore[reportPrivateUsage]
    assert _steps._testcase_selected({"ignored": False}) is True  # pyright: ignore[reportPrivateUsage]

    # _profdata_functions & _match_profdatas_to_suites
    monkeypatch.setattr(_steps, "_exec_cmd", lambda *a, **kw: ExecResult(1))
    assert (
        _steps._profdata_functions(root, profdata_bin, tmp_path / "x.profdata") == set()
    )  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(
            0,
            stdout=(
                b"Counters:\n"
                b"  :\n"
                b"  file.rs:_ZN4core3add17h0123456789abcdefE:\n"
                b"  _RNvCs1_4core5scale:\n"
                b"  Hash: 0x1\n"
            ),
        ),
    )
    funcs = _steps._profdata_functions(root, profdata_bin, tmp_path / "x.profdata")  # pyright: ignore[reportPrivateUsage]
    assert funcs == {"core::add", "core::scale"}

    assert _steps._match_profdatas_to_suites(root, profdata_bin, [], suites) == []  # pyright: ignore[reportPrivateUsage]
    p1, p2 = tmp_path / "p1.profdata", tmp_path / "p2.profdata"
    assert _steps._match_profdatas_to_suites(root, profdata_bin, [p1], [suites[0]]) == [  # pyright: ignore[reportPrivateUsage]
        (suites[0], p1)
    ]

    # When 2 profdatas compete with 3 suites, highest score wins
    s_lib = _steps._TestSuite(pkg, "lib", "core-rs", lib_bin, ("t_lib",))
    s_alpha = _steps._TestSuite(pkg, "test", "alpha", alpha_bin, ("runs_alpha",))
    s_extra = _steps._TestSuite(pkg, "test", "beta", alpha_bin, ("runs_beta",))

    def fake_show(argv: object, **kw: object) -> ExecResult:
        del kw
        assert isinstance(argv, (list, tuple))
        if str(p1) in argv:
            return ExecResult(0, stdout=b"Counters:\n  alpha::runs_alpha:\n")
        return ExecResult(0, stdout=b"Counters:\n  core_rs::t_lib:\n")

    monkeypatch.setattr(_steps, "_exec_cmd", fake_show)
    paired = _steps._match_profdatas_to_suites(  # pyright: ignore[reportPrivateUsage]
        root, profdata_bin, [p1, p2], [s_lib, s_alpha, s_extra]
    )
    assert {s.binary_name: p for s, p in paired} == {"alpha": p1, "core-rs": p2}

    # _run_cxxfilt failure & success
    monkeypatch.setattr(_steps, "_exec_cmd", lambda *a, **kw: ExecResult(1))
    assert _steps._run_cxxfilt(cxxfilt_bin, ["_Z1fv"]) == ["_Z1fv"]  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(0, stdout=b"f()\n"),
    )
    assert _steps._run_cxxfilt(cxxfilt_bin, ["_Z1fv"]) == ["f()"]  # pyright: ignore[reportPrivateUsage]

    # _export_suite_readings failure & kind != "test"
    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(3, stderr=b"boom"),
    )
    with pytest.raises(Failed, match="llvm-cov export exited 3"):
        _steps._export_suite_readings(root, cov_bin, cxxfilt_bin, s_lib, p1)  # pyright: ignore[reportPrivateUsage]

    # _collect_rust_coverage: missing profraw refuses; empty writes empty part;
    # doc_raws merges both matched lib and unmatched lib
    profraw_dir = root / _steps.PROFRAW_REL
    doc_dir = profraw_dir / "doctests"
    profraw_dir.mkdir(parents=True, exist_ok=True)
    doc_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(_steps, "_list_test_suites", lambda *a: [s_lib])
    with pytest.raises(Failed, match=r"cargo nextest run left no \.profraw"):
        _steps._collect_rust_coverage(  # pyright: ignore[reportPrivateUsage]
            root,
            (pkg,),
            cargo,
            (),
            {},
            profraw_dir,
            doc_dir,
            profdata_bin,
            cov_bin,
            None,
        )

    s_empty = _steps._TestSuite(pkg, "lib", "core-rs", lib_bin, ())
    monkeypatch.setattr(_steps, "_list_test_suites", lambda *a: [s_empty])
    _steps._collect_rust_coverage(  # pyright: ignore[reportPrivateUsage]
        root, (pkg,), cargo, (), {}, profraw_dir, doc_dir, profdata_bin, cov_bin, None
    )
    assert (
        root / ".workshop" / "coverage" / "parts" / "llvm-cov" / "packages-core-rs.json"
    ).is_file()

    # Now with doc_raws + unmatched lib suite + matched alpha integration suite
    (doc_dir / "1-doc.profraw").write_text("", encoding="utf-8")
    (profraw_dir / "1-sig1.profraw").write_text("", encoding="utf-8")
    monkeypatch.setattr(_steps, "_list_test_suites", lambda *a: [s_lib, s_alpha])
    monkeypatch.setattr(_steps, "_merge_profraws", lambda r, pb, raws, out: out)
    monkeypatch.setattr(
        _steps,
        "_match_profdatas_to_suites",
        lambda r, pb, pds, suites_in: [(s_lib, p1), (s_alpha, p2)],
    )
    cov_json = json.dumps(
        {
            "data": [
                {
                    "files": [
                        {
                            "filename": str(
                                (pkg.directory / "src" / "lib.rs").resolve()
                            ),
                            "segments": [[1, 1, 1, True, True, False]],
                            "branches": [],
                        }
                    ],
                    "functions": [],
                }
            ]
        }
    )
    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(0, stdout=cov_json.encode("utf-8")),
    )
    _steps._collect_rust_coverage(  # pyright: ignore[reportPrivateUsage]
        root,
        (pkg,),
        cargo,
        (),
        {},
        profraw_dir,
        doc_dir,
        profdata_bin,
        cov_bin,
        cxxfilt_bin,
    )

    # Also cover doc_raws absent and unmatched lib with doc_raws
    monkeypatch.setattr(
        _steps,
        "_match_profdatas_to_suites",
        lambda r, pb, pds, suites_in: [(s_alpha, p1)],
    )
    _steps._collect_rust_coverage(  # pyright: ignore[reportPrivateUsage]
        root, (pkg,), cargo, (), {}, profraw_dir, doc_dir, profdata_bin, cov_bin, None
    )
    _steps._collect_rust_coverage(  # pyright: ignore[reportPrivateUsage]
        root,
        (pkg,),
        cargo,
        (),
        {},
        profraw_dir,
        profraw_dir / "no-doctests",
        profdata_bin,
        cov_bin,
        None,
    )

    # run_nextest: shard>1 skips doc, PATH deduplication, run failure, doc failure
    monkeypatch.setattr(rust, "resolve_rust_tool", lambda r, b: cargo)
    monkeypatch.setattr(_steps, "_resolve_cargo_nextest", lambda r: nextest_bin)
    monkeypatch.setattr(
        rust, "rust_env", lambda r, **_kw: {"PATH": str(nextest_bin.parent)}
    )
    monkeypatch.setattr(_steps, "_check_llvm_rust_compatibility", lambda r: None)
    monkeypatch.setattr(
        _steps,
        "_resolve_llvm_tool",
        lambda r, b, required=True: (
            profdata_bin
            if b == "llvm-profdata"
            else (cov_bin if b == "llvm-cov" else None)
        ),
    )
    monkeypatch.setattr(_steps, "_in_ci_run", lambda: False)
    monkeypatch.setattr(_steps, "_collect_rust_coverage", lambda *a: {})

    monkeypatch.setattr(_steps, "_exec_cmd", lambda *a, **kw: ExecResult(0))
    _invoke_nextest(PhaseContext(root=root, packages=(pkg,), shard=Shard(2, 2)))

    # nextest failure
    monkeypatch.setattr(
        _steps,
        "_exec_cmd",
        lambda *a, **kw: ExecResult(5, stderr=b"fail"),
    )
    with pytest.raises(Failed, match="cargo nextest run exited 5"):
        _invoke_nextest(PhaseContext(root=root, packages=(pkg,)))

    # doctest failure on shard 1 when measured=True
    def doc_fails(argv: object, **kw: object) -> ExecResult:
        del kw
        assert isinstance(argv, (list, tuple))
        if "--doc" in argv:
            return ExecResult(7, stderr=b"docfail")
        return ExecResult(0)

    monkeypatch.setattr(_steps, "_exec_cmd", doc_fails)
    with pytest.raises(Failed, match="cargo test --doc exited 7"):
        _invoke_nextest(PhaseContext(root=root, packages=(pkg,)))
