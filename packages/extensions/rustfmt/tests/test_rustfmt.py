"""Tests and conformance suite for the ``rustfmt`` extension."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator, Mapping
from importlib.metadata import distribution
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.extensions.rust as rust
import livery.footman as footman
from livery.extensions.rustfmt import _steps
from livery.footman import Failed
from livery.toolroom.env import Home, Record, Store, StoreError, resolve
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
    """Register ``rustfmt`` declared steps and restore the registry afterward."""
    state = registry.snapshot()
    found = declaration("rustfmt")
    assert found is not None
    register_declared("rustfmt", found.additions)
    try:
        yield tuple(
            record
            for record in steps_by_name().values()
            if record.extension == "rustfmt"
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
    receipt_dir = root / ".toolenv" / "receipts"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": 1,
        "tool": "rust",
        "version": "1.100.1",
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
    (receipt_dir / "rust.json").write_text(json.dumps(receipt), encoding="utf-8")
    monkeypatch.setenv("CARGO_HOME", str(root / ".cargo-home"))
    return True


def _rust_member(root: Path, name: str = "core-rs") -> Package:
    pkg_dir = root / "packages" / name
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "workshop.toml").write_text(
        f'extensions = ["rust"]\nname = "{name}"\n', encoding="utf-8"
    )
    (pkg_dir / "Cargo.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (pkg_dir / "src" / "lib.rs").write_text(
        "pub fn ok() -> i32 {\n    1\n}\n", encoding="utf-8"
    )
    return Package(pkg_dir, f"packages/{name}", name, (), extensions=("rust",))


# --- Refusals and conformance first ---------------------------------------------------


def test_distribution_metadata_and_conformance_surface() -> None:
    found = {
        entry.name: entry.value
        for entry in distribution("livery-extensions-rustfmt").entry_points
        if entry.group == "workshop.extensions"
    }
    assert found == {"rustfmt": "livery.extensions.rustfmt"}
    shipped = shipping_distribution("livery.extensions.rustfmt")
    assert shipped is not None and shipped.name == "livery-extensions-rustfmt"
    decl = declaration("rustfmt")
    assert decl is not None and decl.requires == ("rust",)


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_rustfmt_conforms(clause: Clause, registered: tuple[StepRecord, ...]) -> None:
    assert {record.name for record in registered} == {"format.rustfmt"}
    subject = Subject(
        "livery.extensions.rustfmt",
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
        assert "format.rustfmt" not in steps_by_name()
        deliver(root)
        assert not (root / "rustfmt.toml").exists()

        (root / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["rustfmt"]\n', encoding="utf-8"
        )
        with footman_registry.capture():
            assert mount_extensions(root) == ("cpp", "rust", "rustfmt")
        record = steps_by_name()["format.rustfmt"]
        assert record.extension == "rustfmt"
        assert record.platform_independent is True
        assert record.reads_dependencies is False
        assert "rust" in {t for t, _ in tools_for(("rust",))}

        deliver(root)
        cfg = root / "rustfmt.toml"
        assert cfg.is_file()
        assert 'edition = "2024"' in cfg.read_text("utf-8")

        edited = cfg.read_text("utf-8").replace(
            "# -- workshop: end rules --\n",
            "max_width = 100\n# -- workshop: end rules --\n",
        )
        cfg.write_text(edited, encoding="utf-8")
        deliver(root)
        assert "max_width = 100" in cfg.read_text("utf-8")
        assert shipped_drift(root) == []
    finally:
        registry.restore(state)


def test_format_check_and_fix_unit_paths_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["rustfmt"]\n', encoding="utf-8"
    )
    pkg1 = _rust_member(root, "core-rs")
    pkg2 = _rust_member(root, "cli-rs")

    # Empty scoped packages skips cleanly.
    _steps.format_check(PhaseContext(root=root, packages=()))

    bin_dir = tmp_path / "rust-bin"
    bin_dir.mkdir()
    cargo = bin_dir / "cargo"
    rustfmt_bin = bin_dir / "rustfmt"
    monkeypatch.setattr(
        rust,
        "resolve_rust_tool",
        lambda r, b: cargo if b == "cargo" else rustfmt_bin,
    )
    monkeypatch.setattr(rust, "rust_toolchain_env", lambda r: {"PATH": ""})

    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        raw_env = kwargs.get("env")
        env = (
            {str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, Mapping)
            else {}
        )
        calls.append((list(argv), env))
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", fake_run)

    # All workspace crates in scope with Cargo.toml present -> --all
    (root / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["packages/core-rs", "packages/cli-rs"]\n',
        encoding="utf-8",
    )
    _steps.format_check(
        PhaseContext(root=root, packages=(pkg1, pkg2), arguments=("--color=always",))
    )
    assert calls[-1][0] == [
        str(cargo),
        "fmt",
        "--all",
        "--check",
        "--",
        "--color=always",
    ]
    assert str(rustfmt_bin.parent) in calls[-1][1]["PATH"].split(os.pathsep)

    # Already on PATH + scoped subset -> -p core-rs and --fix omits --check
    monkeypatch.setattr(
        rust, "rust_toolchain_env", lambda r: {"PATH": str(rustfmt_bin.parent)}
    )
    _steps.format_fix(PhaseContext(root=root, packages=(pkg1, pkg2), subset=(pkg1,)))
    assert calls[-1][0] == [str(cargo), "fmt", "-p", "core-rs"]

    # Named files bypass --all even when root Cargo.toml exists
    _steps.format_check(
        PhaseContext(
            root=root,
            packages=(pkg1, pkg2),
            files=("packages/core-rs/src/lib.rs",),
            catalogue={"packages/core-rs": (("src/lib.rs", "source"),)},
        )
    )
    assert calls[-1][0] == [
        str(cargo),
        "fmt",
        "-p",
        "core-rs",
        "--check",
    ]

    # Non-zero exit refuses cleanly
    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **kwargs: SimpleNamespace(
            code=1, stdout="Diff in lib.rs\n", stderr=""
        ),
    )
    with pytest.raises(Failed, match="cargo fmt exited 1"):
        _steps.format_check(PhaseContext(root=root, packages=(pkg1, pkg2)))


def test_live_rustfmt_refuses_unformatted_and_fix_rewrites_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    root = tmp_path / "ws"
    if not _try_provision_rust(root, monkeypatch):
        pytest.skip("rust 1.100.1 is not cached in the offline toolroom store")

    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["rustfmt"]\n', encoding="utf-8"
    )
    pkg = _rust_member(root, "core-rs")
    deliver(root)
    (root / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\nmembers = ["packages/core-rs"]\n',
        encoding="utf-8",
    )
    lib_rs = pkg.directory / "src" / "lib.rs"
    lib_rs.write_text("pub fn   add( a:i32,b : i32)->i32{a+b}\n", encoding="utf-8")

    ctx = PhaseContext(root=root, packages=(pkg,))
    with pytest.raises(Failed, match="cargo fmt exited"):
        _steps.format_check(ctx)

    _steps.format_fix(ctx)
    _steps.format_check(ctx)
    assert "pub fn add(a: i32, b: i32) -> i32 {" in lib_rs.read_text("utf-8")
