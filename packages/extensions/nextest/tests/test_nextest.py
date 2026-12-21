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
import livery.footman as footman
from livery.extensions.nextest import _steps
from livery.footman import Failed
from livery.toolroom.env import Home, Record, Store, StoreError, resolve
from livery.workshop import Package, PhaseContext, Shard, store_home
from livery.workshop import _steps as registry
from livery.workshop._ci_context import RunContext
from livery.workshop._ci_generate import leg_tool_subset, static_tool_subset
from livery.workshop._extensions import (
    declaration,
    mount_extensions,
    register_declared,
    shipping_distribution,
)
from livery.workshop._legs import plan_ci
from livery.workshop._quality import walk
from livery.workshop._shipped_files import deliver, shipped_drift
from livery.workshop._steps import StepRecord, steps_by_name, tools_for
from livery.workshop.testing import CLAUSES, Clause, Subject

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


def _provision_tool(root: Path, tool_name: str, version: str) -> bool:
    home: Home = store_home()
    store = Store(home, offline=False)
    record = Record.load(
        REPO_ROOT / "packages" / "toolroom-registry" / "records" / f"{tool_name}.jsonl"
    )
    deployment = resolve(record, version, store.host)
    assert deployment is not None
    try:
        ensured = store.supply(tool_name, record.kind, version, deployment)
    except (StoreError, OSError):
        return False
    receipt_dir = root / ".toolenv" / "receipts"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": 1,
        "tool": tool_name,
        "version": version,
        "host": store.host,
        "kind": "download",
        "mode": "path",
        "deployment": str(deployment.digest()),
        "tool_dir": str(ensured.tool_dir),
        "paths": [str(p) for p in ensured.paths],
        "env": ensured.env,
        "entry_points": list(deployment.entry_points),
        "source": "store",
        "answered": "",
        "stamp": {},
    }
    (receipt_dir / f"{tool_name}.json").write_text(
        json.dumps(receipt), encoding="utf-8"
    )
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
    exts_toml = ", ".join(f'"{e}"' for e in extensions)
    (pkg_dir / "workshop.toml").write_text(
        f'extensions = [{exts_toml}]\nname = "{name}"\n',
        encoding="utf-8",
    )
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
        CONTRACT + "extensions = []\n", encoding="utf-8"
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
            CONTRACT + 'extensions = ["nextest"]\n', encoding="utf-8"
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
    tool_dir = tmp_path / "nextest-dir"
    tool_dir.mkdir()
    exe = tool_dir / "cargo-nextest"
    exe.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        _steps,
        "tool_receipts",
        lambda root: {
            "cargo_nextest": SimpleNamespace(
                paths=(str(tool_dir),), tool_dir=str(tool_dir)
            )
        },
    )
    assert _steps._resolve_cargo_nextest(tmp_path) == exe.resolve()  # pyright: ignore[reportPrivateUsage]

    exe_win = tool_dir / "cargo-nextest.exe"
    exe_win.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "win32")
    assert _steps._resolve_cargo_nextest(tmp_path) == exe_win.resolve()  # pyright: ignore[reportPrivateUsage]

    # Receipt present without binary -> falls through to PATH
    empty_dir = tmp_path / "empty-tool-dir"
    empty_dir.mkdir()
    monkeypatch.setattr(
        _steps,
        "tool_receipts",
        lambda root: {
            "cargo_nextest": SimpleNamespace(
                paths=(str(empty_dir),), tool_dir=str(empty_dir)
            )
        },
    )
    monkeypatch.setattr(shutil, "which", lambda name: str(exe))
    assert _steps._resolve_cargo_nextest(tmp_path) == exe.resolve()  # pyright: ignore[reportPrivateUsage]

    # Corrupted receipt raises ValueError -> falls back to PATH -> undeployed if missing
    def broken_receipts(root: Path) -> dict[str, object]:
        del root
        raise ValueError("bad receipt")

    monkeypatch.setattr(_steps, "tool_receipts", broken_receipts)
    monkeypatch.setattr(shutil, "which", lambda name: str(exe))
    assert _steps._resolve_cargo_nextest(tmp_path) == exe.resolve()  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(Failed, match="cargo_nextest is not on PATH"):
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


def test_run_nextest_mocked_sharding_crates_ci_spool_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["nextest"]\n', encoding="utf-8"
    )
    _steps.run_nextest(PhaseContext(root=root, packages=()))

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
    monkeypatch.setattr(rust, "rust_env", lambda r: {"PATH": ""})

    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(_steps, "ci_run", lambda: object())
    spooled: list[tuple[str, dict[str, object]]] = []

    def fake_leave(r: Path, name: str, data: Mapping[str, object]) -> Path:
        spooled.append((name, dict(data)))
        return r / name

    monkeypatch.setattr(_steps, "leave_leg_file", fake_leave)

    def ok_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        raw_env = kwargs.get("env")
        env = (
            {str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, Mapping)
            else {}
        )
        calls.append((list(argv), env))
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", ok_run)
    junit = root / _steps.JUNIT_REL
    junit.parent.mkdir(parents=True, exist_ok=True)
    junit.write_text(
        '<testsuite><testcase name="u" classname="c" time="0.1"/></testsuite>',
        encoding="utf-8",
    )

    # Shard 1 runs nextest and runs --doc ONLY on lib-c (skipping bin-d).
    _steps.run_nextest(
        PhaseContext(
            root=root, packages=(pkg,), shard=Shard(1, 2), arguments=("--retries", "1")
        )
    )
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
    monkeypatch.setattr(rust, "rust_env", lambda r: {"PATH": str(nextest_bin.parent)})
    _steps.run_nextest(PhaseContext(root=root, packages=(pkg,), shard=Shard(2, 2)))
    assert len(calls) == 1
    assert "--partition" in calls[0][0] and "hash:2/2" in calls[0][0]

    # Top-level lib crate + binary-only crate outside CI without junit.xml
    calls.clear()
    junit.unlink()
    monkeypatch.setattr(_steps, "ci_run", lambda: None)
    top_lib = _write_rust_pkg(root, "top-lib", lib_rs="pub fn f() {}\n")
    top_bin = _write_rust_pkg(root, "top-bin", main_rs="fn main() {}\n")
    _steps.run_nextest(PhaseContext(root=root, packages=(top_lib,)))
    assert calls[-1][0] == [str(cargo), "test", "--doc", "--locked", "-p", "top-lib"]
    calls.clear()
    _steps.run_nextest(PhaseContext(root=root, packages=(top_bin,)))
    assert len(calls) == 1

    # Refusals: nextest fails, then doctest fails.
    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **kwargs: SimpleNamespace(code=1, stdout="", stderr="failed test"),
    )
    with pytest.raises(Failed, match="cargo nextest run exited 1"):
        _steps.run_nextest(PhaseContext(root=root, packages=(pkg,)))

    def doc_fails(argv: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        return SimpleNamespace(
            code=101 if "--doc" in argv else 0, stdout="", stderr="bad doc"
        )

    monkeypatch.setattr(footman, "run", doc_fails)
    with pytest.raises(Failed, match="cargo test --doc exited 101"):
        _steps.run_nextest(PhaseContext(root=root, packages=(pkg,)))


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
    (py_dir / "workshop.toml").write_text(
        'extensions = ["python", "pytest"]\nname = "py-only"\n', encoding="utf-8"
    )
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

        subprocess.run(
            [str(rust.resolve_rust_tool(root, "cargo")), "generate-lockfile"],
            cwd=root,
            env=rust.rust_env(root),
            check=True,
        )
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

        # Verify static tool subset includes rust (from format.rustfmt)
        # and pure-Python legs exclude rust / cargo_nextest!
        static_mode, static_tools, _hash = static_tool_subset(root)
        assert static_mode == "subset"
        assert "rust" in static_tools

        py_tools, skip_native = leg_tool_subset(root, ("packages/py-only",))
        assert "rust" not in py_tools
        assert "cargo_nextest" not in py_tools
        assert skip_native is True

        rust_tools, _skip_rust_native = leg_tool_subset(root, ("packages/core-rs",))
        assert {"rust", "cargo_nextest"} <= set(rust_tools)

        # Verify plan_ci writes plan.json, schedules format.rustfmt in static
        # (platform_independent=True -> static_tool_subset includes rust),
        # and includes rust/cargo_nextest on full-workspace runs while excluding
        # them on pure-Python PR legs!
        assert steps_by_name()["format.rustfmt"].platform_independent is True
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
        plan_file = root / ".workshop" / "plan-meta" / "plan.json"
        assert plan_file.is_file()
        plan_data = json.loads(plan_file.read_text("utf-8"))
        assert plan_data["run_static"] is True
        assert plan_data["run_test"] is True
        assert matrix["include"]
        assert "rust" in matrix["include"][0]["sync_tools"].split(",")
        assert "cargo_nextest" in matrix["include"][0]["sync_tools"].split(",")

        monkeypatch.setattr(
            "livery.workshop._legs._pr_affected_package_paths",
            lambda r, pkgs, active_run: frozenset({"packages/py-only"}),
        )
        py_matrix, _ = plan_ci(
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
        py_leg_tools = {
            t for t in py_matrix["include"][0]["sync_tools"].split(",") if t
        }
        assert "rust" not in py_leg_tools
        assert "cargo_nextest" not in py_leg_tools
        assert py_matrix["include"][0]["skip_native_sync"] == "1"
    finally:
        registry.restore(state)
