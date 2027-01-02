"""Tests for editable freshness, Cargo closure, ``extra-reads``, and ``path``-aside."""

from __future__ import annotations

import io
import os
import tarfile
import time
import tomllib
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import livery.extensions.rust as rust
import livery.tools as tools
from extensions_maturin_host import _bind_maturin_sdk_host as _bind_maturin_sdk_host
from livery.extensions.maturin import _cargo_deps, _editable
from livery.workshop import Package, discover_packages


def _write_two_crate_workspace(
    root: Path,
    *,
    core_publish: bool = True,
    with_root_workspace: bool = True,
    floor: str = "0.1.0",
) -> tuple[Package, Package]:
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["maturin"]\n', encoding="utf-8"
    )
    core_dir = root / "packages" / "core"
    (core_dir / "src").mkdir(parents=True)
    if not core_publish:
        (core_dir / "workshop.toml").write_text(
            "[release]\npublish = false\n",
            encoding="utf-8",
        )
    (core_dir / "Cargo.toml").write_text(
        '[package]\nname = "acme_core"\nversion = "0.2.0"\nedition = "2024"\n'
        + ("" if core_publish else "publish = false\n"),
        encoding="utf-8",
    )
    (core_dir / "src" / "lib.rs").write_text(
        "pub fn add(a: i32, b: i32) -> i32 { a + b }\n", encoding="utf-8"
    )

    ext_dir = root / "packages" / "ext"
    (ext_dir / "src" / "acme" / "ext").mkdir(parents=True)
    (ext_dir / "workshop.toml").write_text(
        f'[[depends]]\npath = "packages/core"\nkind = "runtime"\nfloor = "{floor}"\n'
        '\n[maturin]\nwheel-platforms = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (ext_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["maturin>=1.8,<2"]\nbuild-backend = "maturin"\n'
        '[project]\nname = "acme-ext"\nversion = "0.2.0"\n'
        '[tool.maturin]\nmodule-name = "acme.ext._native"\n',
        encoding="utf-8",
    )
    (ext_dir / "Cargo.toml").write_text(
        '[package]\nname = "acme_ext_native"\n'
        'version = "0.1.0"\nedition = "2024"\npublish = false\n'
        '[lib]\ncrate-type = ["cdylib"]\n'
        '[dependencies]\nacme_core = { path = "../core", version = "0.2.0" }\n',
        encoding="utf-8",
    )
    (ext_dir / "src" / "lib.rs").write_text(
        "pub fn call() -> i32 { acme_core::add(1, 2) }\n", encoding="utf-8"
    )
    (ext_dir / "src" / "acme" / "ext" / "__init__.py").write_text(
        "pass\n", encoding="utf-8"
    )
    if with_root_workspace:
        (root / "Cargo.toml").write_text(
            '[workspace]\nresolver = "2"\nmembers = [\n'
            '    "packages/core",\n    "packages/ext",\n]\n',
            encoding="utf-8",
        )
        (root / "Cargo.lock").write_text("# lock\n", encoding="utf-8")
    pkgs = {p.name: p for p in discover_packages(root)}
    return pkgs["acme_core"], pkgs["acme-ext"]


def _make_tar_crate(dest: Path, crate_name: str, version: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    root_name = f"{crate_name}-{version}"
    with tarfile.open(dest, "w:gz") as tar:
        cargo_bytes = (
            f'[package]\nname = "{crate_name}"\n'
            f'version = "{version}"\nedition = "2024"\n'
        ).encode()
        info = tarfile.TarInfo(f"{root_name}/Cargo.toml")
        info.size = len(cargo_bytes)
        tar.addfile(info, io.BytesIO(cargo_bytes))
    return dest


# --- cache-keys, extra-reads, editable freshness ----------------------------


def test_uv_cache_keys_and_sync_render_from_cargo_closure(tmp_path: Path) -> None:
    """``sync.maturin`` renders Cargo path closure into ``[tool.uv] cache-keys``."""
    _core, ext = _write_two_crate_workspace(tmp_path)
    plain_dir = tmp_path / "packages" / "plain"
    (plain_dir / "src").mkdir(parents=True)
    (plain_dir / "pyproject.toml").write_text(
        '[project]\nname = "plain"\nversion = "0.1.0"\n', encoding="utf-8"
    )

    from livery.workshop_sdk import StepInput

    pkgs = discover_packages(tmp_path)
    del pkgs
    _editable.sync_cache_keys(StepInput(target="."))
    data = tomllib.loads((ext.directory / "pyproject.toml").read_text("utf-8"))
    keys = [entry["file"] for entry in data["tool"]["uv"]["cache-keys"]]
    assert keys == [
        "pyproject.toml",
        "Cargo.toml",
        "src/**/*.rs",
        "build.rs",
        "../core/Cargo.toml",
        "../core/src/**/*.rs",
        "../core/build.rs",
        "../../Cargo.lock",
    ]
    assert _cargo_deps.render_uv_cache_keys(tmp_path, ext) is False
    pp = ext.directory / "pyproject.toml"
    pp.write_text(
        pp.read_text("utf-8").replace("../core/src/**/*.rs", "stale"),
        encoding="utf-8",
    )
    assert _cargo_deps.render_uv_cache_keys(tmp_path, ext) is True


def test_built_files_are_the_closures_compiled_modules_in_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A module outside the root has no path from it, so the answer leaves it out."""
    root = tmp_path / "ws"
    root.mkdir()
    core, ext = _write_two_crate_workspace(root)
    (provider,) = _editable.built_test_files_provider(root)
    assert provider(root, ext) == {}

    built = ext.directory / "src" / "acme" / "ext" / "_native.abi3.so"
    built.write_bytes(b"ELF")
    outside = tmp_path / "site-packages" / "_native.abi3.so"
    outside.parent.mkdir()
    outside.write_bytes(b"ELF")
    monkeypatch.setattr(_editable, "compiled_extensions", lambda _p: (built, outside))
    expected = {"packages/ext/src/acme/ext/_native.abi3.so": ("rust",)}
    assert provider(root, ext) == expected
    assert provider(root, core) == {}
    # A worker thread starts without the host, and the answer brings it along.
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(provider, root, ext).result() == expected


def test_editing_core_crate_invalidates_editable_and_pytest_extra_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Sibling ``.rs`` edit triggers ``ensure_fresh`` and enters ``extra-reads``."""
    core, ext = _write_two_crate_workspace(tmp_path)
    app_dir = tmp_path / "packages" / "app"
    (app_dir / "src" / "app").mkdir(parents=True)
    (app_dir / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/ext"\nkind = "runtime"\nfloor = "0.2.0"\n',
        encoding="utf-8",
    )
    (app_dir / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    pkgs = {p.name: p for p in discover_packages(tmp_path)}

    (provider,) = _editable.extra_test_reads_provider(tmp_path)
    ext_reads = provider(tmp_path, pkgs["acme-ext"])
    app_reads = _editable.extra_test_reads(tmp_path, pkgs["app"])
    assert "//packages/core/src/lib.rs" in ext_reads
    assert "//packages/ext/src/lib.rs" in ext_reads
    assert "//packages/ext/Cargo.toml" in ext_reads
    assert "//Cargo.lock" in ext_reads
    assert app_reads == ext_reads
    assert _editable.extra_test_reads(tmp_path, core) == ()

    py_exe = tmp_path / ".venv" / "bin" / "python"
    py_exe.parent.mkdir(parents=True)
    py_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(_editable, "venv_python", lambda _v: py_exe)

    so_path = ext.directory / "src" / "acme" / "ext" / "_native.abi3-x86_64.so"
    now = time.time() + 10.0
    so_path.write_bytes(b"ELF")
    os.utime(so_path, (now, now))

    from livery.workshop_sdk import PackageInfo, StepInput

    ext_step_in = StepInput(
        target=ext.path,
        config={
            "scoped_packages": [
                PackageInfo(
                    path=ext.path,
                    name=ext.name,
                    version="0.2.0",
                    extensions=ext.extensions,
                ).to_data()
            ]
        },
    )
    monkeypatch.setattr(_editable, "_coverage_active", lambda _r: False)
    monkeypatch.setattr(_editable, "step_option", lambda _s, _p, _k: True)
    _editable.ensure_fresh(ext_step_in)
    assert capsys.readouterr().out == ""

    # Editing core .rs invalidates stamp -> rebuild_editable sets PYO3_PYTHON.
    sync_calls: list[tuple[tuple[str, ...], dict[str, str]]] = []
    seen_env_pkgs: list[object] = []

    def _fake_rust_env(_r: Path, *, packages: object = None) -> dict[str, str]:
        seen_env_pkgs.append(packages)
        return {"CARGO_HOME": str(tmp_path / "ch")}

    monkeypatch.setattr(rust, "rust_env", _fake_rust_env)

    def _uv_ok(**kw: Any) -> Callable[..., SimpleNamespace]:
        raw_env = kw.get("env")
        env: dict[str, str] = dict(raw_env) if isinstance(raw_env, Mapping) else {}

        def _call(*args: str) -> SimpleNamespace:
            sync_calls.append((args, env))
            return SimpleNamespace(code=0, stdout="", stderr="")

        return _call

    monkeypatch.setattr(tools, "uv", SimpleNamespace(opts=_uv_ok))
    (core.directory / "src" / "lib.rs").write_text(
        "pub fn add(a: i32, b: i32) -> i32 { a + b + 1 }\n", encoding="utf-8"
    )
    from collections.abc import Sequence
    from typing import cast

    _editable.ensure_fresh(ext_step_in)
    assert len(seen_env_pkgs) == 1
    first_pkgs = cast("Sequence[Any]", seen_env_pkgs[0])
    assert [getattr(p, "path", "") for p in first_pkgs] == [ext.path]
    assert "rebuilding acme-ext (packages/core/src/lib.rs changed)" in (
        capsys.readouterr().out
    )
    assert len(sync_calls) == 1
    args, env = sync_calls[0]
    assert "--reinstall-package" in args and "acme-ext" in args
    assert env["PYO3_PYTHON"] == str(py_exe)
    assert "-C instrument-coverage" not in env.get("RUSTFLAGS", "")

    sync_calls.clear()
    monkeypatch.setattr(_editable, "_coverage_active", lambda _r: True)
    _editable.ensure_fresh(ext_step_in)
    assert "-C instrument-coverage" in sync_calls[0][1]["RUSTFLAGS"]

    (core.directory / "src" / "lib.rs").write_text(
        "pub fn add(a: i32, b: i32) -> i32 { a + b + 2 }\n", encoding="utf-8"
    )
    monkeypatch.setattr(_editable, "step_option", lambda _s, _p, _k: False)
    with pytest.raises(BaseException, match="editable maturin extension is stale"):
        _editable.ensure_fresh(ext_step_in)

    monkeypatch.setenv("WORKSHOP_SKIP_NATIVE_SYNC", "1")
    _editable.ensure_fresh(ext_step_in)
    monkeypatch.delenv("WORKSHOP_SKIP_NATIVE_SYNC")

    monkeypatch.setattr(
        tools,
        "uv",
        SimpleNamespace(
            opts=lambda **_kw: (
                lambda *_args: SimpleNamespace(code=9, stdout="bad", stderr="fail")
            )
        ),
    )
    with pytest.raises(BaseException, match="exited 9"):
        _editable.rebuild_editable(tmp_path, ext, instrument_coverage=True)


# --- publish = true vs publish = false sibling Cargo path handling ----------


def test_cargo_paths_aside_handles_publish_true_wave_crate_and_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``publish = true`` sets ``path`` aside to ``.crate``/registry and restores."""
    core, ext = _write_two_crate_workspace(tmp_path, core_publish=True, floor="0.1.0")
    assert _cargo_deps.is_cargo_publishable(core) is True
    assert _cargo_deps.is_cargo_publishable(ext) is False

    # Case 1: wave .crate patches crates-io & drops core from root workspace members.
    wave_crate = _make_tar_crate(
        tmp_path / "staging" / "acme_core-0.2.0.crate", "acme_core", "0.2.0"
    )
    orig_ext_cargo = (ext.directory / "Cargo.toml").read_text("utf-8")
    orig_root_cargo = (tmp_path / "Cargo.toml").read_text("utf-8")
    orig_lock = (tmp_path / "Cargo.lock").read_bytes()

    with _cargo_deps.cargo_paths_aside(
        ext, tmp_path, wave_crates={"acme_core": wave_crate}
    ) as overlay:
        stripped = (ext.directory / "Cargo.toml").read_text("utf-8")
        assert "path =" not in stripped
        assert 'version = "0.1.0"' in stripped
        root_during = (tmp_path / "Cargo.toml").read_text("utf-8")
        assert '"packages/core"' not in root_during
        assert '"packages/ext"' in root_during
        cfg = (Path(overlay.env["CARGO_HOME"]) / "config.toml").read_text("utf-8")
        assert "[patch.crates-io]" in cfg
        assert "acme_core = { path = " in cfg

    assert (ext.directory / "Cargo.toml").read_text("utf-8") == orig_ext_cargo
    assert (tmp_path / "Cargo.toml").read_text("utf-8") == orig_root_cargo
    assert (tmp_path / "Cargo.lock").read_bytes() == orig_lock

    local_reg = tmp_path / "local-reg"
    local_reg.mkdir()
    monkeypatch.setenv("CARGO_REGISTRY_INDEX", "https://forge.example/cargo/index/")
    monkeypatch.setenv("CARGO_REGISTRY_TOKEN", "secret-tok")
    with _cargo_deps.cargo_paths_aside(
        ext, tmp_path, pinned_floors={"acme_core": "0.1.0"}
    ) as overlay2:
        stripped2 = (ext.directory / "Cargo.toml").read_text("utf-8")
        assert 'version = "=0.1.0"' in stripped2
        assert 'registry = "livery"' in stripped2
        assert overlay2.env["CARGO_REGISTRIES_LIVERY_TOKEN"] == "secret-tok"
        cfg2 = (Path(overlay2.env["CARGO_HOME"]) / "config.toml").read_text("utf-8")
        assert "[registries.livery]" in cfg2
        assert "sparse+https://forge.example/cargo/index/" in cfg2

    monkeypatch.delenv("CARGO_REGISTRY_TOKEN")
    monkeypatch.setenv("CARGO_REGISTRY_INDEX", f"local-registry://{local_reg}")
    with _cargo_deps.cargo_paths_aside(ext, tmp_path) as overlay3:
        cfg3 = (Path(overlay3.env["CARGO_HOME"]) / "config.toml").read_text("utf-8")
        assert 'replace-with = "livery-local"' in cfg3


def test_cargo_paths_aside_preserves_publish_false_path_for_sdist(
    tmp_path: Path,
) -> None:
    """``publish = false`` Rust sibling stays on its ``path`` for sdist bundling."""
    core, ext = _write_two_crate_workspace(tmp_path, core_publish=False)
    assert _cargo_deps.is_cargo_publishable(core) is False
    orig = (ext.directory / "Cargo.toml").read_text("utf-8")
    with _cargo_deps.cargo_paths_aside(ext, tmp_path) as overlay:
        assert overlay.env == {}
        assert (ext.directory / "Cargo.toml").read_text("utf-8") == orig


def test_a_package_used_from_its_release_is_built_in_place_and_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.metadata

    _write_two_crate_workspace(tmp_path)
    contract = tmp_path / "packages" / "ext" / "workshop.toml"
    had = contract.read_text(encoding="utf-8")
    installed = tmp_path / "site" / "_native.abi3.so"
    installed.parent.mkdir()
    installed.write_bytes(b"release")
    monkeypatch.setattr(
        importlib.metadata,
        "distribution",
        lambda _name: SimpleNamespace(
            files=[SimpleNamespace(suffix=".so")],
            locate_file=lambda _entry: installed,
        ),
    )
    ran: list[tuple[tuple[str, ...], str, str]] = []

    def _exec(request: Any) -> Any:
        ran.append(
            (tuple(request.argv), request.cwd, request.env.get("VIRTUAL_ENV", ""))
        )
        return SimpleNamespace(exit_code=0, stdout_text="", stderr_text="")

    monkeypatch.setattr(_editable, "exec_tool", _exec)
    monkeypatch.setattr(rust, "rust_env", lambda *_a, **_k: {})

    def _ext() -> Package:
        return {p.path: p for p in discover_packages(tmp_path)}["packages/ext"]

    # Installed from its source, the environment's copy is this package's.
    assert installed in _editable.compiled_extensions(_ext())
    _editable.rebuild_editable(tmp_path, _ext())
    assert ran[0][0][:2] == ("uv", "sync")

    contract.write_text(f"use-release = true\n{had}", encoding="utf-8")
    assert _editable.compiled_extensions(_ext()) == ()
    built = tmp_path / "packages" / "ext" / "src" / "acme" / "ext" / "_native.so"
    built.write_bytes(b"source")
    assert _editable.compiled_extensions(_ext()) == (built,)
    _editable.rebuild_editable(tmp_path, _ext())
    argv, cwd, environment = ran[1]
    assert argv[1:] == ("-m", "maturin", "develop", "--skip-install")
    assert cwd == "packages/ext"
    assert environment == str(tmp_path / ".venv")
