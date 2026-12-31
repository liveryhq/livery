"""Tests and conformance suite for the zero-LOC ``clippy`` extension."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from importlib.metadata import distribution
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.extensions.rust as rust
import livery.footman as footman
from livery.footman import Failed
from livery.toolroom import Env, Home, Record, Store, StoreError, ToolReceipt, resolve
from livery.workshop import Package, PhaseContext, store_home
from livery.workshop import _steps as registry
from livery.workshop._extensions import (
    declaration,
    mount_extensions,
    register_declared,
    shipping_distribution,
)
from livery.workshop._shipped_files import deliver, shipped_drift
from livery.workshop._steps import StepRecord, steps_by_name, tools_for
from livery.workshop.testing import CLAUSES, Clause, Subject

REPO_ROOT = Path(__file__).resolve().parents[4]

CONTRACT = """\
[workspace]
name = "acme"
description = "Acme Rust workspace."
namespace = "acme"
authors = [{ name = "Acme", email = "dev@acme.test" }]
copyright-year = "2026"
"""


@pytest.fixture
def registered() -> Iterator[tuple[StepRecord, ...]]:
    """Register ``clippy`` declared steps and restore the registry afterward."""
    state = registry.snapshot()
    found = declaration("clippy")
    assert found is not None
    register_declared("clippy", found.additions)
    try:
        yield tuple(
            record
            for record in steps_by_name().values()
            if record.extension == "clippy"
        )
    finally:
        registry.restore(state)


def _try_provision_rust(root: Path, monkeypatch: pytest.MonkeyPatch) -> bool:
    home: Home = store_home()
    store = Store(home, offline=False)
    record = Record.load(
        REPO_ROOT / "packages" / "toolroom-registry" / "records" / "rust.jsonl"
    )
    deployment = resolve(record, "1.100.1", store.host)
    assert deployment is not None
    try:
        ensured = store.supply("rust", record.kind, "1.100.1", deployment)
    except (StoreError, OSError):
        return False

    receipt = ToolReceipt(
        tool="rust",
        version="1.100.1",
        host=store.host,
        kind="download",
        mode="path",
        digest=str(deployment.digest()),
        tool_dir=str(ensured.tool_dir),
        paths=tuple(str(p) for p in ensured.paths),
        env=ensured.env,
        entry_points=tuple(deployment.entry_points),
        source="store",
        answered="",
        stamp=None,
    )
    Env.for_project(root).write_receipts({"rust": receipt}, host=store.host)
    monkeypatch.setenv("CARGO_HOME", str(root / ".cargo-home"))
    return True


def _write_fake_rust_receipt(root: Path, bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    cargo = bin_dir / ("cargo.exe" if os.name == "nt" else "cargo")
    cargo.write_text("", encoding="utf-8")
    receipt = ToolReceipt(
        tool="rust",
        version="1.100.1",
        host="linux-x64",
        kind="download",
        mode="path",
        digest="sha256:" + "a" * 64,
        tool_dir=str(bin_dir),
        paths=(str(bin_dir),),
        env={},
        entry_points=(cargo.name,),
        source="store",
        answered="",
        stamp=None,
    )
    Env.for_project(root).write_receipts({"rust": receipt}, host="linux-x64")
    return cargo


def _rust_member(root: Path, name: str = "core-rs") -> Package:
    pkg_dir = root / "packages" / name
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "Cargo.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (pkg_dir / "src" / "lib.rs").write_text(
        "pub fn ok() -> i32 { 1 }\n", encoding="utf-8"
    )
    return Package(pkg_dir, f"packages/{name}", name, (), extensions=("rust",))


def test_distribution_metadata_and_conformance_surface() -> None:
    found = {
        entry.name: entry.value
        for entry in distribution("livery-extensions-clippy").entry_points
        if entry.group == "workshop.extensions"
    }
    assert found == {"clippy": "livery.extensions.clippy"}
    shipped = shipping_distribution("livery.extensions.clippy")
    assert shipped is not None and shipped.name == "livery-extensions-clippy"
    decl = declaration("clippy")
    assert decl is not None and decl.requires == ("rust",)


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_clippy_conforms(clause: Clause, registered: tuple[StepRecord, ...]) -> None:
    assert {record.name for record in registered} == {"lint.clippy"}
    subject = Subject(
        "livery.extensions.clippy",
        sets=(("rust",),),
        steps=registered,
    )
    assert clause.judge(subject) == []


def test_unlisted_does_nothing_and_listed_renders_with_preserved_region(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _registry as footman_registry

    root = tmp_path / "ws"
    _rust_member(root)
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
        assert "lint.clippy" not in steps_by_name()
        deliver(root)
        assert not (root / "clippy.toml").exists()

        (root / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["rust", "clippy"]\n', encoding="utf-8"
        )
        with footman_registry.capture():
            assert mount_extensions(root) == ("cpp", "rust", "clippy")
        record = steps_by_name()["lint.clippy"]
        assert record.extension == "clippy"
        assert "rust" in {t for t, _ in tools_for(("rust",))}

        deliver(root)
        cfg = root / "clippy.toml"
        assert cfg.is_file()
        edited = cfg.read_text("utf-8").replace(
            "# -- workshop: end rules --\n",
            "cognitive-complexity-threshold = 15\n# -- workshop: end rules --\n",
        )
        cfg.write_text(edited, encoding="utf-8")
        deliver(root)
        assert "cognitive-complexity-threshold = 15" in cfg.read_text("utf-8")
        assert "msrv =" not in cfg.read_text("utf-8")
        assert shipped_drift(root) == []

        # Configured [toolchain.rust] rust-version syncs to clippy.toml unless set.
        (root / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["rust", "clippy"]\n\n'
            '[toolchain.rust]\nrust-version = "1.100"\n',
            encoding="utf-8",
        )
        deliver(root)
        assert 'msrv = "1.100"\n' in cfg.read_text("utf-8")

        cfg.write_text(
            cfg.read_text("utf-8").replace(
                "# -- workshop: end rules --\n",
                'msrv = "1.85"\n# -- workshop: end rules --\n',
            ),
            encoding="utf-8",
        )
        deliver(root)
        overridden = cfg.read_text("utf-8")
        assert overridden.count("msrv =") == 1
        assert 'msrv = "1.85"' in overridden
        assert shipped_drift(root) == []
    finally:
        registry.restore(state)


def test_clippy_check_and_fix_unit_paths_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: tuple[StepRecord, ...]
) -> None:
    del registered
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["clippy"]\n', encoding="utf-8"
    )
    pkg = _rust_member(root, "core-rs")
    record = registry.step_for("lint.clippy")
    assert record.fix is not None

    record.run(PhaseContext(root=root, packages=()))

    fake_cargo = _write_fake_rust_receipt(root, tmp_path / "bin")
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        calls.append(list(argv))
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setenv("CXX", "c++")
    monkeypatch.setattr(footman, "run", fake_run)

    record.run(
        PhaseContext(root=root, packages=(pkg,), arguments=("-A", "clippy::all"))
    )
    assert calls[-1] == [
        str(fake_cargo),
        "clippy",
        "--locked",
        "--all-targets",
        "-p",
        "core-rs",
        "--",
        "-D",
        "warnings",
        "-A",
        "clippy::all",
    ]

    record.fix(PhaseContext(root=root, packages=(pkg,)))
    assert calls[-1] == [
        str(fake_cargo),
        "clippy",
        "--fix",
        "--allow-dirty",
        "--allow-staged",
        "--locked",
        "--all-targets",
        "-p",
        "core-rs",
        "--",
        "-D",
        "warnings",
    ]

    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **kwargs: SimpleNamespace(
            code=101, stdout="", stderr="warning: eq bool"
        ),
    )
    with pytest.raises(Failed, match="101"):
        record.run(PhaseContext(root=root, packages=(pkg,)))


def test_live_clippy_warning_fails_and_clean_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: tuple[StepRecord, ...]
) -> None:
    del registered
    root = tmp_path / "ws"
    if not _try_provision_rust(root, monkeypatch):
        pytest.skip("rust 1.100.1 is not cached in the offline toolroom store")

    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["clippy"]\n', encoding="utf-8"
    )
    pkg = _rust_member(root, "core-rs")
    deliver(root)
    (root / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\nmembers = ["packages/core-rs"]\n',
        encoding="utf-8",
    )
    subprocess.run(
        [str(rust.resolve_rust_tool(root, "cargo")), "generate-lockfile"],
        cwd=root,
        env=rust.rust_env(root),
        check=True,
    )

    lib_rs = pkg.directory / "src" / "lib.rs"
    lib_rs.write_text(
        "pub fn check(flag: bool) -> bool {\n"
        "    if flag == true { true } else { false }\n"
        "}\n",
        encoding="utf-8",
    )
    record = registry.step_for("lint.clippy")
    ctx = PhaseContext(root=root, packages=(pkg,))
    with pytest.raises(Failed, match="clippy"):
        record.run(ctx)

    lib_rs.write_text("pub fn check(flag: bool) -> bool { flag }\n", encoding="utf-8")
    record.run(ctx)
