"""Edge-case tests for ``_build``, ``_cargo_deps``, ``_editable``, and ``_coverage``."""

from __future__ import annotations

import importlib.metadata
import io
import json
import os
import shutil
import sys
import sysconfig
import tarfile
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import livery.extensions.coverage as coverage
import livery.extensions.rust as rust
import livery.footman as footman
import livery.tools as tools
from extensions_maturin_host import _bind_maturin_sdk_host as _bind_maturin_sdk_host
from livery.extensions.maturin import (
    _build,
    _cargo_deps,
    _ci,
    _container,
    _coverage,
    _editable,
)
from livery.footman import Failed
from livery.workshop import Package, discover_packages


def _pkg(
    root: Path,
    rel: str = "ext",
    name: str = "ext",
    *,
    exts: tuple[str, ...] = ("maturin",),
) -> Package:
    d = root / "packages" / rel
    d.mkdir(parents=True, exist_ok=True)
    return Package(
        directory=d, path=f"packages/{rel}", name=name, depends=(), extensions=exts
    )


def test_build_and_container_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise remaining feature, namespace, musl, and container receipt branches."""
    pkg = _pkg(tmp_path)
    # Non-list features returns [].
    (pkg.directory / "pyproject.toml").write_text(
        '[project]\nname = "ext"\nversion = "0.1.0"\n'
        '[tool.maturin]\nmodule-name = "acme.ext._native"\nfeatures = "bad"\n',
        encoding="utf-8",
    )
    assert _build._declared_maturin_features(pkg) == []
    # Malformed pyproject -> default ["livery"] prefix; missing pyproject -> ["livery"].
    (pkg.directory / "pyproject.toml").write_text("[broken", encoding="utf-8")
    assert _build._namespace_prefixes(pkg) == ("livery",)
    (pkg.directory / "pyproject.toml").unlink()
    assert _build._namespace_prefixes(pkg) == ("livery",)

    # host_is_musl via sysconfig var and via loader fallback + real Path("/lib").glob.
    monkeypatch.setattr(sysconfig, "get_config_var", lambda _k: "x86_64-linux-musl")
    assert _build.host_is_musl() is True
    monkeypatch.setattr(sysconfig, "get_config_var", lambda _k: "")
    assert isinstance(_build.host_is_musl(), bool)
    monkeypatch.setattr(_build, "_musl_loader_present", lambda: True)
    assert _build.host_is_musl() is True

    # _container without rust receipt -> still works on Linux.
    cargo_bin = tmp_path / "r" / "bin" / "cargo"
    cargo_bin.parent.mkdir(parents=True)
    cargo_bin.write_text("", encoding="utf-8")
    monkeypatch.setattr(rust, "resolve_rust_tool", lambda _r, _t: cargo_bin)
    monkeypatch.setattr(_container, "tool_receipts", lambda _r: {})
    monkeypatch.setattr(
        _container,
        "store_home",
        lambda: SimpleNamespace(root=tmp_path / "store"),
    )
    monkeypatch.setattr(sys, "platform", "linux")
    env = _container.rust_environment(tmp_path)
    assert "CIBW_CONTAINER_ENGINE" in env


def test_ci_edge_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cover ``_package_wave_crate`` empty build and ``floor_legs`` skips."""
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    # _package_wave_crate when dist/ missing and cargo builds nothing -> None.
    core = _pkg(tmp_path, rel="core", name="acme-core", exts=("rust",))
    (core.directory / "Cargo.toml").write_text(
        '[package]\nname = "acme_core"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(rust, "resolve_rust_tool", lambda _r, _t: Path("cargo"))
    monkeypatch.setattr(rust, "rust_env", lambda _r, **_kw: {})
    monkeypatch.setattr(
        footman,
        "run",
        lambda _argv, **_kw: SimpleNamespace(code=0, stdout="", stderr=""),
    )
    assert _ci._package_wave_crate(tmp_path, core, tmp_path / "st") is None

    # floor_legs skips non-rust, tool edge, blank floor, and maturin dep.
    py_dep_dir = tmp_path / "packages" / "pydep"
    (py_dep_dir / "src").mkdir(parents=True)
    (py_dep_dir / "pyproject.toml").write_text(
        '[project]\nname = "pydep"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    if (core.directory / "workshop.toml").exists():
        (core.directory / "workshop.toml").unlink()
    ext_dir = tmp_path / "packages" / "ext"
    (ext_dir / "src").mkdir(parents=True)
    (ext_dir / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/pydep"\nkind = "runtime"\nfloor = "0.1.0"\n'
        '[[depends]]\npath = "packages/core"\nkind = "tool"\nfloor = "0.1.0"\n'
        '[maturin]\nwheel-platforms = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (ext_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-ext"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    ext = next(p for p in discover_packages(tmp_path) if p.name == "acme-ext")
    _ci.floor_legs(ext, tmp_path, {}, epoch=1)

    # host_build with non-publishable rust member does not pack wave crate.
    (core.directory / "workshop.toml").write_text(
        "[release]\npublish = false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("livery.git.head_sha", lambda _r: "0" * 40)
    monkeypatch.setattr("livery.git.run", lambda _r, *_a: "1700000000")
    monkeypatch.setattr(
        "livery.workshop._publish.discover_release",
        lambda _r, _ref: ((core, "0.1.0"), (ext, "0.1.0")),
    )
    monkeypatch.setattr(_build, "build_dist", lambda p, _r, **_kw: p.directory / "dist")
    (ext.directory / "dist").mkdir()
    _ci.host_build(tmp_path)


def test_cargo_deps_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover every defensive branch in ``_cargo_deps``."""
    # Isolated ghost pkg outside packages/, plus workspace with helper and raw crate.
    ghost = Package(
        directory=tmp_path / "ghost-ws" / "packages" / "ghost",
        path="packages/ghost",
        name="ghost",
        depends=(),
        extensions=("rust",),
    )
    ghost.directory.mkdir(parents=True, exist_ok=True)
    assert _cargo_deps.is_cargo_publishable(ghost) is True
    (ghost.directory / "Cargo.toml").write_text("just a line\n", encoding="utf-8")
    assert _cargo_deps.is_cargo_publishable(ghost) is True
    (ghost.directory / "Cargo.toml").write_text("[broken", encoding="utf-8")
    assert _cargo_deps.is_cargo_publishable(ghost) is True
    (ghost.directory / "Cargo.toml").write_text('package = "bad"\n', encoding="utf-8")
    assert _cargo_deps.is_cargo_publishable(ghost) is True
    (ghost.directory / "Cargo.toml").write_text(
        '[package]\nname = "g"\nversion = "0.1.0"\npublish = []\n', encoding="utf-8"
    )
    assert (
        _cargo_deps.is_cargo_publishable(ghost) is False
    )  # publish = [] means unpublishable.

    # Root workspace deps + target cfg + diamond + missing dep + no [tool.uv].
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    (tmp_path / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["packages/sub"]\n'
        '[workspace.dependencies]\nhelper = { path = "packages/helper" }\n',
        encoding="utf-8",
    )
    helper_dir = tmp_path / "packages" / "helper"
    (helper_dir / "src").mkdir(parents=True)
    (helper_dir / "Cargo.toml").write_text(
        '[package]\nname = "helper"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    raw_crate = tmp_path / "extra-crates" / "raw"
    (raw_crate / "src").mkdir(parents=True)
    (raw_crate / "Cargo.toml").write_text(
        '[package]\nname = "raw"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    sub_dir = tmp_path / "packages" / "sub"
    (sub_dir / "src").mkdir(parents=True)
    (sub_dir / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/missing"\nkind = "runtime"\nfloor = "0.1.0"\n'
        '[maturin]\nwheel-platforms = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (sub_dir / "Cargo.toml").write_text(
        '[package]\nname = "sub"\nversion = "0.1.0"\n'
        "[dependencies]\nhelper = { workspace = true }\n"
        'plain = "1.0"\n'
        'blank = { path = " " }\n'
        'raw = { path = "../../extra-crates/raw" }\n'
        '[target."cfg(unix)".dependencies]\nhelper2 = { path = "../helper" }\n',
        encoding="utf-8",
    )
    # Pyproject without [tool.uv] appends table, then updates [tool.uv] without key.
    (sub_dir / "pyproject.toml").write_text(
        '[project]\nname = "sub"\nversion = "0.1.0"\n'
        '[build-system]\nrequires = ["maturin"]\nbuild-backend = "maturin"\n',
        encoding="utf-8",
    )
    pkgs = {p.name: p for p in discover_packages(tmp_path)}
    sub = pkgs["sub"]
    assert _cargo_deps.render_uv_cache_keys(tmp_path, sub) is True
    (sub_dir / "pyproject.toml").write_text(
        '[project]\nname = "sub"\nversion = "0.1.0"\n[tool.uv]\nmanaged = true\n'
        '[build-system]\nrequires = ["maturin"]\nbuild-backend = "maturin"\n',
        encoding="utf-8",
    )
    assert _cargo_deps.render_uv_cache_keys(tmp_path, sub) is True

    # Missing / corrupt pyproject, and corrupt root/crate Cargo.toml.
    no_pp = Package(
        directory=tmp_path / "nop-ws" / "packages" / "nop",
        path="packages/nop",
        name="nop",
        depends=(),
        extensions=("maturin",),
    )
    no_pp.directory.mkdir(parents=True)
    assert _cargo_deps.render_uv_cache_keys(tmp_path, no_pp) is False
    (no_pp.directory / "pyproject.toml").write_text("[bad", encoding="utf-8")
    assert _cargo_deps.render_uv_cache_keys(tmp_path, no_pp) is False
    assert _cargo_deps.cargo_closure_dirs(tmp_path, no_pp) == ()
    assert _cargo_deps._sibling_deps(tmp_path, no_pp) == []
    (no_pp.directory / "Cargo.toml").write_text("[bad", encoding="utf-8")
    assert _cargo_deps._cargo_path_targets(tmp_path, no_pp.directory) == ()

    # _sibling_deps resolves helper (and skips unowned raw crate & diamond).
    sibs = _cargo_deps._sibling_deps(tmp_path, sub)
    assert [s.crate_name for s in sibs] == ["helper"]

    # Outside file fallback in closure_input_files, and corrupt workspace Cargo.toml.
    outside = tmp_path / "outside.toml"
    outside.write_text("[workspace]\n", encoding="utf-8")
    (tmp_path / "Cargo.toml").write_text("[bad", encoding="utf-8")
    assert _cargo_deps._workspace_deps(tmp_path) == {}

    # cargo_registries: resolve_registries vs contract fallback.
    monkeypatch.delenv("CARGO_REGISTRY_INDEX", raising=False)
    monkeypatch.setattr(
        "livery.workshop._registries.resolve_registries",
        lambda _r, _k: (SimpleNamespace(url="https://idx.one/sparse", token="t1"),),
    )
    assert _cargo_deps.cargo_registries(tmp_path) == [
        {"url": "https://idx.one/sparse", "token": "t1"}
    ]

    def _boom(_r: Path, _k: str) -> tuple[object, ...]:
        raise RuntimeError("offline")

    monkeypatch.setattr("livery.workshop._registries.resolve_registries", _boom)
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n'
        '[[registries.cargo]]\nurl = "https://idx.two/sparse"\ntoken-env = "MY_TOK"\n'
        '[[registries.cargo]]\nurl = ""\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("MY_TOK", "tok2")
    assert _cargo_deps.cargo_registries(tmp_path) == [
        {"url": "https://idx.two/sparse", "token": "tok2"}
    ]
    assert _cargo_deps.cargo_registries(tmp_path / "nonexistent") == []

    # _strip_path_from_manifest unchanged vs _drop_workspace_members branches.
    plain_cargo = tmp_path / "plain-c.toml"
    plain_cargo.write_text('[dependencies]\nserde = "1"\n', encoding="utf-8")
    assert (
        _cargo_deps._strip_path_from_manifest(plain_cargo, {"helper": "0.1.0"}) is None
    )
    root_c = tmp_path / "Cargo.toml"
    assert (
        _cargo_deps._drop_workspace_members(
            tmp_path / "missing-c.toml", set(), tmp_path
        )
        is None
    )
    root_c.write_text("[bad", encoding="utf-8")
    assert _cargo_deps._drop_workspace_members(root_c, set(), tmp_path) is None
    root_c.write_text('[workspace]\nmembers = ["packages/helper"]\n', encoding="utf-8")
    assert _cargo_deps._drop_workspace_members(root_c, set(), tmp_path) is None
    prev = _cargo_deps._drop_workspace_members(root_c, {helper_dir}, tmp_path)
    assert prev is not None and "members = []" in root_c.read_text("utf-8")

    # _unpack_crate failing when tarball lacks Cargo.toml.
    bad_tar = tmp_path / "empty.crate"
    with tarfile.open(bad_tar, "w:gz") as tar:
        info = tarfile.TarInfo("x/README.md")
        data = b"hi"
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(Failed, match=r"contains no Cargo\.toml"):
        _cargo_deps._unpack_crate(bad_tar, tmp_path / "unpacked")

    # cargo_paths_aside auto-picks dist/*.crate and removes new Cargo.lock in finally.
    (helper_dir / "dist").mkdir()
    good_tar = helper_dir / "dist" / "helper-0.1.0.crate"
    with tarfile.open(good_tar, "w:gz") as tar:
        cbytes = b'[package]\nname = "helper"\nversion = "0.1.0"\n'
        cinfo = tarfile.TarInfo("helper-0.1.0/Cargo.toml")
        cinfo.size = len(cbytes)
        tar.addfile(cinfo, io.BytesIO(cbytes))
    assert not (tmp_path / "Cargo.lock").exists()
    with _cargo_deps.cargo_paths_aside(sub, tmp_path) as _ov:
        (tmp_path / "Cargo.lock").write_text(
            "# generated during build\n", encoding="utf-8"
        )
    assert not (tmp_path / "Cargo.lock").exists()


def test_a_crate_that_needs_a_set_aside_crate_by_path_leaves_the_workspace(
    tmp_path: Path,
) -> None:
    """Cargo refuses a crate beside the release's own copy of it."""

    def crate(name: str, body: str) -> Path:
        where = tmp_path / "packages" / name
        where.mkdir(parents=True)
        (where / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\n{body}', encoding="utf-8"
        )
        return where

    helper = crate("helper", "")
    module = crate("module", '[dependencies]\nhelper = { path = "../helper" }\n')
    crate("store", '[dependencies]\nhelper = { path = "../helper" }\n')
    crate("tool", '[target."cfg(unix)".dependencies]\nstore = { path = "../store" }\n')
    crate("apart", '[dependencies]\nserde = "1"\n')
    broken = crate("broken", "")
    (broken / "Cargo.toml").write_text("[bad", encoding="utf-8")
    names = ("apart", "broken", "helper", "module", "store", "tool", "unwritten")
    listed = ", ".join(f'"packages/{name}"' for name in names)
    root_cargo = tmp_path / "Cargo.toml"
    root_cargo.write_text(f"[workspace]\nmembers = [{listed}]\n", encoding="utf-8")

    _cargo_deps._drop_workspace_members(root_cargo, {helper}, tmp_path, built=(module,))

    # store needs helper, and tool needs store; module is what is built.
    kept = tomllib.loads(root_cargo.read_text("utf-8"))["workspace"]["members"]
    assert kept == [
        "packages/apart",
        "packages/broken",
        "packages/module",
        "packages/unwritten",
    ]


def test_editable_and_coverage_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover ``_editable`` and ``_coverage`` error, fallback, and cache branches."""
    # _editable without root workshop.toml.
    assert _editable._coverage_active(tmp_path) is False
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    pkg = _pkg(tmp_path, rel="ext", name="acme-ext")
    (pkg.directory / "workshop.toml").write_text(
        '[maturin]\nwheel-platforms = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (pkg.directory / "pyproject.toml").write_text(
        '[project]\nname = "acme-ext"\nversion = "0.1.0"\n'
        '[build-system]\nrequires = ["maturin"]\nbuild-backend = "maturin"\n',
        encoding="utf-8",
    )
    (pkg.directory / "Cargo.toml").write_text(
        '[package]\nname = "acme_ext"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (pkg.directory / "src" / "acme" / "ext").mkdir(parents=True)
    (pkg.directory / "src" / "lib.rs").write_text("pub fn x() {}\n", encoding="utf-8")
    # Also plant ignored dir & non-so file so compiled_extensions skips them.
    (pkg.directory / "target").mkdir()
    (pkg.directory / "target" / "ignored.so").write_bytes(b"NO")
    (pkg.directory / "src" / "readme.txt").write_text("txt", encoding="utf-8")

    # _read_stamp invalid cases.
    stamp = _editable._stamp_path(tmp_path, pkg)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("{bad", encoding="utf-8")
    assert _editable._read_stamp(stamp) is None
    stamp.write_text("[]", encoding="utf-8")
    assert _editable._read_stamp(stamp) is None
    stamp.write_text('{"python": 123, "inputs": {}}', encoding="utf-8")
    assert _editable._read_stamp(stamp) is None

    # Mock importlib.metadata.distribution returning a compiled file.
    fake_so = tmp_path / "site" / "_native.abi3.so"
    fake_so.parent.mkdir()
    fake_so.write_bytes(b"SO")
    fake_entry = SimpleNamespace(suffix=".so")
    real_distribution = importlib.metadata.distribution
    with monkeypatch.context() as mp:
        mp.setattr(
            importlib.metadata,
            "distribution",
            lambda _n: SimpleNamespace(
                files=[fake_entry], locate_file=lambda _e: fake_so
            ),
        )
        assert fake_so in _editable.compiled_extensions(pkg)

    def _missing_test_pkg(name: str) -> importlib.metadata.Distribution:
        if name in {pkg.name, "m", "p"}:
            raise importlib.metadata.PackageNotFoundError(name)
        return real_distribution(name)

    monkeypatch.setattr(importlib.metadata, "distribution", _missing_test_pkg)

    # stale_reasons without stamp: no binary -> cov requested -> .rs newer than .so.
    reasons, _ = _editable.stale_reasons(tmp_path, pkg, instrument_coverage=False)
    assert reasons == ("no compiled extension binary found",)

    local_so = pkg.directory / "src" / "acme" / "ext" / "_native.so"
    local_so.write_bytes(b"SO")
    reasons_cov, _ = _editable.stale_reasons(tmp_path, pkg, instrument_coverage=True)
    assert reasons_cov == ("coverage instrumentation requested",)

    old = time.time() - 100.0
    os.utime(local_so, (old, old))
    reasons_newer, _ = _editable.stale_reasons(tmp_path, pkg, instrument_coverage=False)
    assert any("newer than compiled binary" in r for r in reasons_newer)

    # stale_reasons WITH stamp: interpreter mismatch, missing binary, removed input.
    stamp.write_text(
        json.dumps(
            {
                "python": "/other/python",
                "instrument_coverage": False,
                "inputs": {"packages/ext/removed.rs": "deadbeef"},
            }
        ),
        encoding="utf-8",
    )
    local_so.unlink()
    reasons_s, _ = _editable.stale_reasons(tmp_path, pkg, instrument_coverage=False)
    assert "active Python interpreter changed" in reasons_s
    assert "no compiled extension binary found" in reasons_s
    assert "packages/ext/removed.rs removed" in reasons_s

    # Binary digest invalidation when uv sync replaces an instrumented .so.
    local_so.write_bytes(b"INSTRUMENTED")
    cur_inputs = _editable.native_fingerprint(tmp_path, pkg)
    _editable.write_stamp(tmp_path, pkg, cur_inputs, instrument_coverage=True)
    assert _editable.stale_reasons(tmp_path, pkg, instrument_coverage=True)[0] == ()
    local_so.write_bytes(b"UNINSTRUMENTED")
    reasons_bin, _ = _editable.stale_reasons(tmp_path, pkg, instrument_coverage=True)
    assert "compiled extension binary changed" in reasons_bin

    # Legacy stamp lacking "binaries" invalidates when coverage is wanted.
    stamp.write_text(
        json.dumps(
            {
                "python": sys.executable,
                "instrument_coverage": True,
                "inputs": cur_inputs,
            }
        ),
        encoding="utf-8",
    )
    reasons_legacy, _ = _editable.stale_reasons(tmp_path, pkg, instrument_coverage=True)
    assert "compiled extension binary changed" in reasons_legacy

    # Malformed "binaries" field invalidates stamp parsing cleanly.
    stamp.write_text(
        json.dumps(
            {
                "python": sys.executable,
                "instrument_coverage": True,
                "inputs": cur_inputs,
                "binaries": "bad",
            }
        ),
        encoding="utf-8",
    )
    assert _editable._read_stamp(stamp) is None

    # rebuild_editable without .venv or uv.lock, and silences profraw when instrumented.
    seen_envs: list[dict[str, str]] = []
    monkeypatch.setattr(rust, "rust_env", lambda _r, **_kw: {})

    def _capture_uv(**kw: Any) -> Any:
        seen_envs.append(dict(kw.get("env") or {}))
        return lambda *_a: SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(tools, "uv", SimpleNamespace(opts=_capture_uv))
    _editable.rebuild_editable(tmp_path, pkg, instrument_coverage=True)
    assert seen_envs[-1]["LLVM_PROFILE_FILE"] == os.devnull

    # ensure_fresh skips non-maturin package cleanly.
    from livery.workshop_sdk import PackageInfo, StepInput

    _editable.ensure_fresh(
        StepInput(
            target="packages/p",
            config={
                "scoped_packages": [
                    PackageInfo(
                        path="packages/p",
                        name="p",
                        version="0.1.0",
                        extensions=("python",),
                    ).to_data()
                ]
            },
        )
    )

    # _coverage edge cases.
    empty_ws = tmp_path / "empty-cov"
    empty_ws.mkdir()
    assert _coverage._maturin_binaries(empty_ws) == {}
    assert _coverage.MaturinLlvm().left(empty_ws) == []

    (empty_ws / "workshop.toml").write_text(
        '[workspace]\nname = "e"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    (empty_ws / "packages" / "p" / "src").mkdir(parents=True)
    (empty_ws / "packages" / "p" / "pyproject.toml").write_text(
        '[project]\nname = "p"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (empty_ws / "packages" / "m" / "src").mkdir(parents=True)
    (empty_ws / "packages" / "m" / "workshop.toml").write_text(
        '[maturin]\nwheel-platforms = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (empty_ws / "packages" / "m" / "pyproject.toml").write_text(
        '[project]\nname = "m"\nversion = "0.1.0"\n'
        '[build-system]\nrequires = ["maturin>=1.0"]\nbuild-backend = "maturin"\n',
        encoding="utf-8",
    )
    # Maturin package without binaries yet -> _maturin_binaries skips it.
    assert _coverage._maturin_binaries(empty_ws) == {}

    # With binary but no profraws -> left returns [].
    so_m = empty_ws / "packages" / "m" / "src" / "_n.so"
    so_m.write_bytes(b"ELF")
    assert _coverage.MaturinLlvm().left(empty_ws) == []

    # _resolve_llvm_tool ValueError never falls back to PATH.
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda _r: (_ for _ in ()).throw(ValueError("bad")),
    )
    monkeypatch.setattr(shutil, "which", lambda _b: sys.executable)
    assert (
        _coverage._resolve_llvm_tool(empty_ws, "llvm-cxxfilt", required=False) is None
    )
    with pytest.raises(Failed, match="llvm_tools"):
        _coverage._resolve_llvm_tool(empty_ws, "llvm-cov", required=True)

    # _run_cxxfilt failure returns original names; _merge_and_export empty returns {}.
    monkeypatch.setattr(
        footman,
        "run",
        lambda _argv, **_kw: SimpleNamespace(code=1, stdout="", stderr="err"),
    )
    assert _coverage._run_cxxfilt(Path("filt"), ["sym1"]) == ["sym1"]
    assert (
        _coverage._merge_and_export(empty_ws, Path("pd"), Path("cov"), None, (), ())
        == {}
    )

    # llvm-cov export failure raises Failed.
    call_n = [0]

    def _merge_ok_export_fail(_argv: list[str], **_kw: Any) -> SimpleNamespace:
        call_n[0] += 1
        if call_n[0] == 1:
            return SimpleNamespace(code=0, stdout="", stderr="")
        return SimpleNamespace(code=4, stdout="", stderr="export boom")

    monkeypatch.setattr(footman, "run", _merge_ok_export_fail)
    raw_f = empty_ws / "t.profraw"
    raw_f.write_bytes(b"RAW")
    with pytest.raises(Failed, match="llvm-cov export exited 4"):
        _coverage._merge_and_export(
            empty_ws, Path("pd"), Path("cov"), None, [raw_f], [so_m]
        )

    # Uninstrumented binary (e.g. rebuilt by uv sync without -C instrument-coverage)
    # reporting "no coverage data found" is skipped cleanly rather than crashing.
    no_cov_n = [0]

    def _merge_ok_no_cov(_argv: list[str], **_kw: Any) -> SimpleNamespace:
        no_cov_n[0] += 1
        if no_cov_n[0] == 1:
            return SimpleNamespace(code=0, stdout="", stderr="")
        return SimpleNamespace(
            code=1,
            stdout="",
            stderr="error: failed to load coverage: 'x.so': no coverage data found",
        )

    monkeypatch.setattr(footman, "run", _merge_ok_no_cov)
    assert (
        _coverage._merge_and_export(
            empty_ws, Path("pd"), Path("cov"), None, [raw_f], [so_m]
        )
        == {}
    )

    # leg using per-item slug match & left using item_groups alone (no flat_raws).
    item_d = empty_ws / _coverage.ITEM_COVERAGE_ROOT / "packages-m"
    item_d.mkdir(parents=True)
    (item_d / "rust-1.profraw").write_bytes(b"RAW")
    bin_d = empty_ws / "b"
    bin_d.mkdir()
    for tname in ("llvm-profdata", "llvm-cov"):
        (bin_d / (f"{tname}.exe" if sys.platform == "win32" else tname)).write_text(
            "", encoding="utf-8"
        )
    monkeypatch.setattr(
        _coverage,
        "_resolve_llvm_tool",
        lambda _r, n, required=True: bin_d / n if n != "llvm-cxxfilt" else None,
    )

    def _cov_ok(argv: list[str], **_kw: Any) -> SimpleNamespace:
        if Path(argv[0]).stem == "llvm-profdata":
            Path(argv[argv.index("-o") + 1]).write_bytes(b"P")
            return SimpleNamespace(code=0, stdout="", stderr="")
        return SimpleNamespace(code=0, stdout='{"data":[]}', stderr="")

    monkeypatch.setattr(footman, "run", _cov_ok)
    monkeypatch.setattr(coverage, "from_llvm_json", lambda _s: {})
    monkeypatch.setattr(coverage, "demangle", lambda *_a: None)
    monkeypatch.setattr(coverage, "relativise", lambda r, _root: r)
    parts = _coverage.MaturinLlvm().leg(empty_ws, [{"unit": "packages/m"}])
    assert len(parts) == 1
    assert len(_coverage.MaturinLlvm().left(empty_ws)) == 1


def test_remaining_branch_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover final guards in ``_cargo_deps``, ``_editable``, and ``_coverage``."""
    # is_cargo_publishable when Cargo.toml is missing under an existing crate_dir.
    missing_cargo = Package(
        directory=tmp_path / "ws" / "packages" / "mc",
        path="packages/mc",
        name="mc",
        depends=(),
        extensions=("rust",),
    )
    missing_cargo.directory.mkdir(parents=True)
    with monkeypatch.context() as mp:
        mp.setattr(rust, "primary_cargo_dir", lambda _p: missing_cargo.directory)
        assert _cargo_deps.is_cargo_publishable(missing_cargo) is True
    assert _cargo_deps._cargo_path_targets(tmp_path, missing_cargo.directory) == ()

    # Diamond Cargo graph + workshop.toml depends edge without Cargo path.
    ws = tmp_path / "diamond"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "d"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    for name, pub in (("shared", True), ("a", False), ("b", False), ("side", True)):
        p = ws / "packages" / name
        (p / "src").mkdir(parents=True)
        deps_txt = ""
        if name in ("a", "b"):
            deps_txt = '[dependencies]\nshared = { path = "../shared" }\n'
        (p / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\n'
            + ("" if pub else "publish = false\n")
            + deps_txt,
            encoding="utf-8",
        )
    top_dir = ws / "packages" / "top"
    (top_dir / "src").mkdir(parents=True)
    (top_dir / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/side"\nkind = "runtime"\nfloor = "0.1.0"\n'
        '[maturin]\nwheel-platforms = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (top_dir / "pyproject.toml").write_text(
        '[project]\nname = "top"\nversion = "0.1.0"\n'
        '[build-system]\nrequires = ["maturin"]\nbuild-backend = "maturin"\n',
        encoding="utf-8",
    )
    (top_dir / "Cargo.toml").write_text(
        '[package]\nname = "top"\nversion = "0.1.0"\n'
        '[dependencies]\na = { path = "../a" }\nb = { path = "../b" }\n',
        encoding="utf-8",
    )
    top_pkg = next(p for p in discover_packages(ws) if p.name == "top")
    closure_dirs = _cargo_deps.cargo_closure_dirs(ws, top_pkg)
    assert len(closure_dirs) == 5
    sibs = _cargo_deps._sibling_deps(ws, top_pkg)
    assert sorted(s.crate_name for s in sibs) == ["a", "b", "shared"]

    # _strip_path_from_manifest inserting version where Cargo dep lacked version.
    unver = ws / "unver.toml"
    unver.write_text('[dependencies]\na = { path = "../a" }\n', encoding="utf-8")
    assert _cargo_deps._strip_path_from_manifest(unver, {"a": "0.2.0"}) is not None
    assert 'version = "0.2.0"' in unver.read_text("utf-8")

    # closure_input_files fallback when package directory lies outside root_resolved.
    ext_root = tmp_path / "other-root"
    ext_root.mkdir()
    outside_pp = Package(
        directory=tmp_path / "outside-pkg" / "packages" / "op",
        path="packages/op",
        name="op",
        depends=(),
        extensions=("maturin",),
    )
    outside_pp.directory.mkdir(parents=True)
    (outside_pp.directory / "pyproject.toml").write_text(
        '[project]\nname = "op"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    assert _cargo_deps.closure_input_files(ext_root, outside_pp) == (
        outside_pp.directory / "pyproject.toml",
    )

    # cargo_registries edge cases + _write_cargo_home_overlay multi-registry & bare URL.
    monkeypatch.delenv("CARGO_REGISTRY_INDEX", raising=False)
    monkeypatch.setattr(
        "livery.workshop._registries.resolve_registries", lambda _r, _k: ()
    )
    (ws / "workshop.toml").write_text("[broken", encoding="utf-8")
    assert _cargo_deps.cargo_registries(ws) == []
    (ws / "workshop.toml").write_text('[registries]\ncargo = "bad"\n', encoding="utf-8")
    assert _cargo_deps.cargo_registries(ws) == []
    (ws / "workshop.toml").write_text(
        '[registries]\ncargo = ["bad"]\n', encoding="utf-8"
    )
    assert _cargo_deps.cargo_registries(ws) == []

    ch = tmp_path / "ch-multi"
    _cargo_deps._write_cargo_home_overlay(
        ch,
        patched_crates={},
        registries=[
            {"url": f"local-registry://{ws.as_posix()}", "token": ""},
            {"url": "custom.example/idx", "token": ""},
        ],
        registry_name="",
    )
    _cargo_deps._write_cargo_home_overlay(
        tmp_path / "ch-sparse",
        patched_crates={},
        registries=[
            {"url": "sparse+https://idx.example/", "token": ""},
            {"url": "https://ignored.example/", "token": ""},
        ],
        registry_name="livery",
    )
    _cargo_deps._write_cargo_home_overlay(
        tmp_path / "ch-custom",
        patched_crates={},
        registries=[{"url": "custom.example/idx", "token": ""}],
        registry_name="livery",
    )

    # _drop_workspace_members non-list and unreplaced text.
    nl = tmp_path / "nl.toml"
    nl.write_text('[workspace]\nmembers = "x"\n', encoding="utf-8")
    assert _cargo_deps._drop_workspace_members(nl, set(), tmp_path) is None
    unm = tmp_path / "unm.toml"
    unm.write_text('workspace.members = ["packages/a"]\n', encoding="utf-8")
    assert _cargo_deps._drop_workspace_members(unm, {ws / "packages" / "a"}, ws) is None

    # _editable: _coverage_active, compiled_extensions edge cases, rebuild.
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "d"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    assert _editable._coverage_active(ws) is False
    missing_dir_pkg = Package(
        directory=tmp_path / "nowhere" / "packages" / "nd",
        path="packages/nd",
        name="nd",
        depends=(),
        extensions=("maturin",),
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            importlib.metadata,
            "distribution",
            lambda _n: SimpleNamespace(
                files=[SimpleNamespace(suffix=".py"), SimpleNamespace(suffix=".so")],
                locate_file=lambda _e: tmp_path / "missing.so",
            ),
        )
        assert _editable.compiled_extensions(missing_dir_pkg) == ()

    # rebuild_editable with .venv missing python, uv.lock present, and RUSTFLAGS set.
    (ws / ".venv").mkdir()
    (ws / "uv.lock").write_text("# lock\n", encoding="utf-8")
    monkeypatch.setenv("RUSTFLAGS", "-C instrument-coverage")
    monkeypatch.setattr(
        rust, "rust_env", lambda _r, **_kw: {"RUSTFLAGS": "-C instrument-coverage"}
    )
    monkeypatch.setattr(
        tools,
        "uv",
        SimpleNamespace(
            opts=lambda **_kw: lambda *_a: SimpleNamespace(code=0, stdout="", stderr="")
        ),
    )
    _editable.rebuild_editable(ws, top_pkg, instrument_coverage=True)

    # _coverage: receipt without matching file -> PATH; empty item dir -> zeros.
    from livery.toolroom import Env, ToolReceipt

    Env.for_project(ws).write_receipts(
        {
            "llvm_tools": ToolReceipt(
                tool="llvm_tools",
                version="1.0.0",
                host="macos-arm64",
                kind="download",
                mode="path",
                digest="sha256:" + "0" * 64,
                tool_dir=str(tmp_path / "empty-tool"),
                paths=(str(tmp_path / "empty-path"),),
                env={},
                entry_points=(),
                source="store",
                answered="",
                stamp=None,
            )
        },
        host="macos-arm64",
    )
    monkeypatch.setattr(shutil, "which", lambda _b: sys.executable)
    with pytest.raises(Failed, match="llvm_tools is not on PATH"):
        _coverage._resolve_llvm_tool(ws, "llvm-profdata")
    (ws / _coverage.ITEM_COVERAGE_ROOT).mkdir(parents=True)
    parts = _coverage.MaturinLlvm().leg(ws, [{"unit": "packages/top"}])
    assert len(parts) == 1
    assert parts[0]["unit"] == "packages/top"
    assert parts[0]["measurer"]["name"] == "llvm-cov"
    assert parts[0]["files"] == {}


def test_final_branch_permutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover remaining target, empty-src, non-rust edge, and overlay branches."""
    ws = tmp_path / "perm"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "p"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    py_only = ws / "packages" / "pyonly"
    (py_only / "src").mkdir(parents=True)
    (py_only / "pyproject.toml").write_text(
        '[project]\nname = "pyonly"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    nosrc_rs = ws / "packages" / "nosrc"
    nosrc_rs.mkdir(parents=True)
    (nosrc_rs / "Cargo.toml").write_text(
        '[package]\nname = "nosrc"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (nosrc_rs / "dist").mkdir()

    ext_dir = ws / "packages" / "ext"
    (ext_dir / "src").mkdir(parents=True)
    (ext_dir / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/pyonly"\nkind = "runtime"\nfloor = "0.1.0"\n'
        '[[depends]]\npath = "packages/missing"\nkind = "runtime"\nfloor = "0.1.0"\n'
        '[maturin]\nwheel-platforms = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (ext_dir / "pyproject.toml").write_text(
        '[project]\nname = "ext"\nversion = "0.1.0"\n'
        '[build-system]\nrequires = ["maturin"]\nbuild-backend = "maturin"\n',
        encoding="utf-8",
    )
    (ext_dir / "Cargo.toml").write_text(
        '[package]\nname = "ext"\nversion = "0.1.0"\n'
        '[dependencies]\nnosrc = { path = "../nosrc" }\n'
        '[target]\nnon_table = "x"\n',
        encoding="utf-8",
    )
    ext = next(p for p in discover_packages(ws) if p.name == "ext")
    assert [p.name for p in _editable.dependency_closure(ws, ext)] == [
        "ext",
        "nosrc",
        "pyonly",
    ]
    assert len(_cargo_deps.closure_input_files(ws, ext)) >= 2

    # cargo_paths_aside with empty dist/ and no Cargo.lock created in body.
    with _cargo_deps.cargo_paths_aside(ext, ws) as ov:
        assert "CARGO_HOME" in ov.env
    assert not (ws / "Cargo.lock").exists()

    # _write_cargo_home_overlay with empty registries and 2 local registries.
    _cargo_deps._write_cargo_home_overlay(
        tmp_path / "ch-empty",
        patched_crates={},
        registries=[],
        registry_name="",
    )
    _cargo_deps._write_cargo_home_overlay(
        tmp_path / "ch-two-local",
        patched_crates={},
        registries=[
            {"url": f"local-registry://{ws}", "token": ""},
            {"url": f"local-registry://{tmp_path}", "token": ""},
        ],
        registry_name="",
    )

    # MaturinLlvm.leg when ITEM_COVERAGE_ROOT does not exist.
    assert len(_coverage.MaturinLlvm().leg(ws, [{"unit": "packages/ext"}])) == 1

    # _link_cargo_caches handles registry/ present, git/ missing, & existing symlink.
    fake_ch = tmp_path / "fake-cargo-home"
    (fake_ch / "registry").mkdir(parents=True)
    overlay_ch = tmp_path / "overlay-cargo-home"
    overlay_ch.mkdir()
    prev_ch = os.environ.get("CARGO_HOME")
    os.environ["CARGO_HOME"] = str(fake_ch)
    try:
        mounts1 = _cargo_deps._link_cargo_caches(overlay_ch)
        assert mounts1 == ((fake_ch / "registry").resolve(),)
        # Re-running when dst symlink already exists skips without error.
        assert _cargo_deps._link_cargo_caches(overlay_ch) == ()
    finally:
        if prev_ch is None:
            os.environ.pop("CARGO_HOME", None)
        else:
            os.environ["CARGO_HOME"] = prev_ch

    # cargo_paths_aside with root Cargo.toml lacking any changes keeps it untouched.
    pub_core = ws / "packages" / "pubcore"
    (pub_core / "src").mkdir(parents=True)
    (pub_core / "Cargo.toml").write_text(
        '[package]\nname = "pubcore"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (ws / "Cargo.toml").write_text('[workspace]\nmembers = ["packages/ext"]\n', "utf-8")
    (ext_dir / "Cargo.toml").write_text(
        '[package]\nname = "ext"\nversion = "0.1.0"\n'
        '[dependencies]\npubcore = { path = "../pubcore" }\n',
        encoding="utf-8",
    )
    ext_pub = next(p for p in discover_packages(ws) if p.name == "ext")
    with _cargo_deps.cargo_paths_aside(ext_pub, ws, wave_crates={}):
        assert '"packages/ext"' in (ws / "Cargo.toml").read_text("utf-8")

    # Exercise _container.store_home, tool_receipts, _tasks.workspace_root, and closure.
    from livery.extensions.maturin import _tasks
    from livery.workshop_sdk import Edge, bind_host
    from livery.workshop_sdk.testing import MemoryHost

    assert isinstance(_tasks.workspace_root(), (Path, type(None)))
    assert isinstance(_container.store_home().root, Path)
    assert isinstance(_container.tool_receipts(ws), dict)
    non_map_host = MemoryHost(
        answers={
            ("workshop.workspace-dir", "."): str(ws),
            ("workshop.tool-receipts", "."): "not-a-map",
        }
    )
    with bind_host(non_map_host):
        assert _container.tool_receipts(ws) == {}
    rec_host = MemoryHost(
        answers={
            ("workshop.workspace-dir", "."): str(ws),
            ("workshop.tool-receipts", "."): {"rust": {"version": "1.85.0"}},
            ("workshop.packages", "."): [
                {
                    "path": "packages/mid",
                    "name": "mid",
                    "version": "0.1.0",
                    "metadata": {
                        "directory": str(ws / "packages" / "mid"),
                        "depends": [
                            {"path": "packages/pubcore", "kind": "runtime"},
                            {"path": "packages/testonly", "kind": "test"},
                        ],
                    },
                },
                {
                    "path": "packages/pubcore",
                    "name": "pubcore",
                    "version": "0.1.0",
                    "metadata": {"directory": str(ws / "packages" / "pubcore")},
                },
            ],
        }
    )
    seed_pkg = Package(
        directory=ext_dir,
        path="packages/ext",
        name="ext",
        depends=(
            Edge(path="packages/mid", kind="runtime", floor=""),
            Edge(path="packages/pubcore", kind="runtime", floor=""),
        ),
    )
    with bind_host(rec_host):
        assert _container.tool_receipts(ws)["rust"].version == "1.85.0"
        closure = _editable.dependency_closure(ws, seed_pkg)
        assert [m.path for m in closure] == [
            "packages/ext",
            "packages/mid",
            "packages/pubcore",
        ]
        (env_cb,) = _coverage.test_env_provider(ws)
        (reads_cb,) = _editable.extra_test_reads_provider(ws)
        meas = _coverage.measurers(ws)["maturin"]
        assert env_cb(ws, (), False) == {}
        assert reads_cb(ws, seed_pkg) == ()

    # Exercise saved_ctx fallback when invoked outside a bound host.
    import contextvars

    def _run_unbound() -> None:
        assert env_cb(ws, (), False) == {}
        assert reads_cb(ws, seed_pkg) == ()
        assert meas.leg(ws, []) == []
        assert meas.left(ws) == []

    contextvars.Context().run(_run_unbound)

    # Exercise host_build when _package_wave_crate returns None.
    hb_host = MemoryHost(
        answers={
            ("workshop.workspace-dir", "."): str(ws),
            ("workshop.git-head-epoch", "."): {"sha": "abc", "epoch": 0},
            ("workshop.release-plan:abc", "."): [
                {
                    "package": {
                        "path": "packages/pubcore",
                        "name": "pubcore",
                        "version": "0.1.0",
                        "extensions": ["rust"],
                        "metadata": {"directory": str(pub_core)},
                    },
                    "version": "0.1.0",
                },
                {
                    "package": {
                        "path": "packages/ext",
                        "name": "ext",
                        "version": "0.1.0",
                        "extensions": ["maturin"],
                        "metadata": {"directory": str(ext_dir)},
                    },
                    "version": "0.1.0",
                },
            ],
            ("job-built-members", "."): {"packages/ext": _ci.JOB},
        }
    )
    monkeypatch.setattr(_ci, "_package_wave_crate", lambda _r, _p, _s: None)
    monkeypatch.setattr(
        "livery.extensions.maturin._build.build_dist",
        lambda _p, _r, *, epoch=None, wave_crates=None: ext_dir,
    )
    monkeypatch.setattr(_ci, "floor_legs", lambda *_a, **_kw: None)
    with bind_host(hb_host):
        _ci.host_build(ws)
