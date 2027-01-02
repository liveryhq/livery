"""Live Phase 10 acceptance tests: PyO3 editable, stubtest, GIL, deps, ABIs, LLVM."""

from __future__ import annotations

import faulthandler
import hashlib
import http.server
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

import livery.extensions.coverage as coverage
import livery.extensions.python as python
import livery.extensions.rust as rust
import livery.tools as tools
from extensions_maturin_host import _bind_maturin_sdk_host as _bind_maturin_sdk_host
from extensions_maturin_workspace import IDENTITY, REPO_ROOT, seed_into
from livery.extensions.coverage import _format as cov_format
from livery.extensions.coverage import _pages as cov_pages
from livery.extensions.maturin import _build, _ci, _coverage, _editable
from livery.footman import Failed
from livery.workshop import Package, discover_packages
from livery.workshop._shipped_files import deliver
from livery.workshop.testing import materialise_test_env


def _has_python(version: str) -> bool:
    result = tools.uv.opts(nofail=True, recorded=False)("python", "find", version)
    return result.code == 0


def _require_pythons(*versions: str) -> None:
    for interp in versions:
        if not _has_python(interp):
            pytest.skip(f"uv Python {interp} unavailable")


def _has_cached_pyo3() -> bool:
    cargo_home = Path(os.environ.get("CARGO_HOME") or (Path.home() / ".cargo"))
    return any((cargo_home / "registry" / "cache").glob("*/pyo3-0.27*.crate"))


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Willem Kokke",
            "GIT_AUTHOR_EMAIL": "mail@willem.net",
            "GIT_COMMITTER_NAME": "Willem Kokke",
            "GIT_COMMITTER_EMAIL": "mail@willem.net",
        },
    )


def _crates_io_reachable() -> bool:
    try:
        with urllib.request.urlopen("https://index.crates.io/config.json", timeout=3):
            return True
    except (OSError, urllib.error.URLError):
        return False


def _live_tools(*, need_llvm: bool = False) -> tuple[str, ...]:
    """The tools a wheel build runs here; Linux alone links with zig."""
    return (
        "rust",
        "abi3audit",
        *(("llvm_tools",) if need_llvm else ()),
        *(("zig",) if sys.platform.startswith("linux") else ()),
    )


def _provision_live_tools(root: Path, *, need_llvm: bool = False) -> str:
    wanted = _live_tools(need_llvm=need_llvm)
    try:
        materialise_test_env(root, REPO_ROOT, wanted, offline=True)
    except Failed as exc:
        return f"toolroom store unavailable offline: {exc}"
    if not _has_cached_pyo3() and not _crates_io_reachable():
        return "pyo3 0.27 crate not cached and crates.io unreachable"
    return ""


@pytest.fixture
def live_maturin_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provision ``rust``, ``abi3audit``, ``llvm_tools``, and Cargo offline mode."""
    if sys.platform == "win32":
        pytest.skip("POSIX live maturin rig runs on macOS/Linux hosts")
    # One live test compiles several wheels, and the runner repeats a changed
    # file concurrently, so on a three-core machine a healthy test outlasts
    # pytest's own watchdog. The package's `[tests] item-timeout` still ends
    # a hung file from outside.
    faulthandler.cancel_dump_traceback_later()
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    gap = _provision_live_tools(ws, need_llvm=True)
    if gap:
        pytest.skip(gap)
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "cargo-target"))
    if _has_cached_pyo3():
        monkeypatch.setenv("CARGO_NET_OFFLINE", "true")
    return ws


def _cargo_generate_lockfile(root: Path) -> None:
    cargo = rust.resolve_rust_tool(root, "cargo")
    env = rust.rust_toolchain_env(root)
    res = subprocess.run(
        [str(cargo), "generate-lockfile"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"cargo generate-lockfile failed:\n{res.stderr}"


def _write_two_crate_live_workspace(
    root: Path,
    *,
    core_publish: bool = True,
    core_version: str = "0.1.0",
    floor: str = "0.1.0",
    abi: str | None = None,
    python_floor: str = "3.11",
    python_versions: list[str] | None = None,
    gil_used: bool = False,
) -> tuple[Package, Package]:
    versions = python_versions or ["3.12", "3.13", "3.14"]
    versions_toml = ", ".join(f'"{v}"' for v in versions)
    (root / "workshop.toml").write_text(
        "[workspace]\n" + IDENTITY + 'extensions = ["maturin", "rust", "rustfmt", '
        '"clippy", "nextest", "coverage"]\n'
        + f"\n[ci]\npython-versions = [{versions_toml}]\n",
        encoding="utf-8",
    )

    core_dir = root / "packages" / "core"
    seed_into(
        core_dir,
        "rust-library",
        {
            "package_name": "acme-core",
            "package_description": "Pure-Rust core crate.",
        },
    )
    if not core_publish:
        (core_dir / "workshop.toml").write_text(
            "[release]\npublish = false\n", encoding="utf-8"
        )
    (core_dir / "Cargo.toml").write_text(
        '[package]\nname = "acme_core"\n'
        f'version = "{core_version}"\nedition = "2024"\n'
        + ("" if core_publish else "publish = false\n"),
        encoding="utf-8",
    )
    (core_dir / "src" / "lib.rs").write_text(
        "pub fn add(a: i32, b: i32) -> i32 {\n"
        "    if a > 0 {\n"
        "        a + b\n"
        "    } else {\n"
        "        b\n"
        "    }\n"
        "}\n\n"
        "pub fn magic() -> i32 { 42 }\n",
        encoding="utf-8",
    )

    ext_dir = root / "packages" / "demo-ext"
    seed_into(
        ext_dir,
        "maturin-module",
        {
            "package_name": "livery-demo-ext",
            "namespace_package": "livery",
            "project_name": "livery",
            "package_description": "Two-crate PyO3 demo.",
            "python_floor": python_floor,
        },
    )
    ext_ws = (
        f'[[depends]]\npath = "packages/core"\nkind = "runtime"\nfloor = "{floor}"\n'
        '\n[maturin]\nwheel-platforms = ["ubuntu-latest", "macos-latest"]\n'
    )
    if abi is not None:
        ext_ws += f'\n[wheels]\nabi = "{abi}"\n'
    (ext_dir / "workshop.toml").write_text(ext_ws, encoding="utf-8")
    (ext_dir / "Cargo.toml").write_text(
        '[package]\nname = "livery_demo_ext_native"\n'
        'version = "0.1.0"\nedition = "2024"\npublish = false\n'
        '[lib]\nname = "livery_demo_ext_native"\ncrate-type = ["cdylib"]\n'
        '[features]\nextension-module = ["pyo3/extension-module"]\n'
        '[dependencies]\npyo3 = "0.27"\n'
        f'acme_core = {{ path = "../core", version = "{floor}" }}\n',
        encoding="utf-8",
    )
    gil_attr = ", gil_used = false" if not gil_used else ", gil_used = true"
    (ext_dir / "src" / "lib.rs").write_text(
        "use pyo3::prelude::*;\n\n"
        "#[pyfunction]\n"
        "fn add(a: i32, b: i32) -> i32 { acme_core::add(a, b) }\n\n"
        "#[pyfunction]\n"
        "fn magic() -> i32 { acme_core::magic() }\n\n"
        f'#[pymodule(name = "_native"{gil_attr})]\n'
        "fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        "    m.add_function(wrap_pyfunction!(add, m)?)?;\n"
        "    m.add_function(wrap_pyfunction!(magic, m)?)?;\n"
        "    Ok(())\n"
        "}\n",
        encoding="utf-8",
    )
    pkg_src = ext_dir / "src" / "livery" / "demo" / "ext"
    (pkg_src / "__init__.py").write_text(
        '"""Demo native package."""\n\n'
        "from __future__ import annotations\n\n"
        "from importlib.metadata import version as _distribution_version\n\n"
        "from livery.demo.ext._native import add, magic\n\n"
        '__all__ = ["__version__", "add", "call_add", "magic"]\n'
        '__version__: str = _distribution_version("livery-demo-ext")\n\n\n'
        "def call_add(a: int, b: int) -> int:\n"
        '    """Add two integers in Rust."""\n'
        "    return add(a, b)\n",
        encoding="utf-8",
    )
    (pkg_src / "_native.pyi").write_text(
        '"""Type stubs for ``livery.demo.ext._native``."""\n\n'
        '__all__ = ["add", "magic"]\n\n\n'
        "def add(a: int, b: int) -> int: ...\n"
        "def magic() -> int: ...\n",
        encoding="utf-8",
    )
    for seeded_test in (ext_dir / "tests").glob("*.py"):
        seeded_test.unlink()
    (ext_dir / "tests" / "test_livery_package.py").write_text(
        "from __future__ import annotations\n\n"
        "import livery.demo.ext as demo\n\n\n"
        "def test_add_and_magic() -> None:\n"
        "    assert demo.call_add(2, 3) == 5\n"
        "    assert demo.magic() == 42\n",
        encoding="utf-8",
    )
    (root / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\nmembers = [\n'
        '    "packages/core",\n    "packages/demo-ext",\n]\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "acme-workspace"\nversion = "0.0.0"\n'
        f'requires-python = ">={python_floor}"\n'
        'dependencies = ["livery-demo-ext"]\n'
        '[tool.uv.workspace]\nmembers = ["packages/demo-ext"]\n'
        "[tool.uv.sources]\nlivery-demo-ext = { workspace = true }\n"
        "[dependency-groups]\n"
        'dev = ["pytest", "mypy", "coverage", "maturin>=1.10,<2"]\n',
        encoding="utf-8",
    )
    _cargo_generate_lockfile(root)
    pkgs = {p.name: p for p in discover_packages(root)}
    return pkgs["acme_core"], pkgs["livery-demo-ext"]


def test_live_free_threaded_import_without_gil_used_false_fails_real_pyo3(
    live_maturin_rig: Path,
) -> None:
    """Real PyO3 ``3.14t`` build with ``gil_used = true`` fails the GIL check."""
    _require_pythons("3.14t")
    root = live_maturin_rig
    _core, ext = _write_two_crate_live_workspace(
        root,
        core_publish=False,
        abi="per-interpreter",
        python_floor="3.14",
        python_versions=["3.14t"],
        gil_used=True,
    )
    dist = ext.directory / "dist"
    _build.build_wheels(ext, root, dist)
    (wheel,) = dist.glob("*cp314t*.whl")
    site = root / "ft-site"
    with zipfile.ZipFile(wheel, "r") as zf:
        zf.extractall(site)
    py_ft = tools.uv.opts(nofail=True, recorded=False)(
        "python", "find", "3.14t"
    ).stdout.strip()
    with pytest.raises(Failed, match="GIL was re-enabled after importing"):
        python.verify_free_threaded_import(
            py_ft,
            ("livery.demo.ext",),
            cwd=root,
            env={**os.environ, "PYTHONPATH": str(site)},
        )


def test_live_editable_rebuild_stubtest_drift_and_combined_coverage(
    live_maturin_rig: Path,
) -> None:
    """Live proof: editable rebuild, stubtest drift, & combined LLVM coverage."""
    _require_pythons("3.14")
    root = live_maturin_rig
    core, ext = _write_two_crate_live_workspace(
        root, python_floor="3.14", python_versions=["3.14"]
    )
    # Sync minimal .venv containing editable maturin package, pytest, mypy, coverage.
    venv_dir = root / ".venv"
    py_main = tools.uv.opts(nofail=True, recorded=False)(
        "python", "find", "3.14"
    ).stdout.strip()
    subprocess.run(
        ["uv", "venv", "--python", py_main, str(venv_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    venv_py = venv_dir / "bin" / "python"
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(venv_py),
            "pytest",
            "mypy",
            "coverage",
            "maturin>=1.10,<2",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["uv", "lock", "--project", str(root)], check=True, capture_output=True
    )
    # Build initial editable install via rebuild_editable + stamp.
    _editable.rebuild_editable(root, ext, instrument_coverage=False)
    _editable.write_stamp(
        root,
        ext,
        _editable.native_fingerprint(root, ext),
        instrument_coverage=False,
    )
    no_prof_env = {**os.environ, "LLVM_PROFILE_FILE": os.devnull}
    out = subprocess.run(
        [str(venv_py), "-c", "import livery.demo.ext as d; print(d.call_add(2, 3))"],
        cwd=root,
        env=no_prof_env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out.stdout.strip() == "5"

    # Stubtest passes when _native.pyi matches, and fails when drifted.
    python.verify_native_stubs(
        ext,
        root,
        python_executable=venv_py,
        cwd=root,
        install_mypy=False,
    )
    pyi = ext.directory / "src" / "livery" / "demo" / "ext" / "_native.pyi"
    orig_pyi = pyi.read_text("utf-8")
    pyi.write_text(
        orig_pyi + "def drifted_missing(x: int) -> int: ...\n", encoding="utf-8"
    )
    with pytest.raises(Failed, match=r"mypy\.stubtest failed"):
        python.verify_native_stubs(
            ext,
            root,
            python_executable=venv_py,
            cwd=root,
            install_mypy=False,
        )
    pyi.write_text(orig_pyi, encoding="utf-8")

    # Editing core .rs invalidates extra-reads & triggers automatic rebuild.
    reads = _editable.extra_test_reads(root, ext)
    assert "//packages/core/src/lib.rs" in reads
    before_fp = _editable.native_fingerprint(root, ext)["packages/core/src/lib.rs"]
    (core.directory / "src" / "lib.rs").write_text(
        "pub fn add(a: i32, b: i32) -> i32 {\n"
        "    if a > 0 { a + b + 10 } else { b }\n"
        "}\n"
        "pub fn magic() -> i32 { 42 }\n",
        encoding="utf-8",
    )
    after_fp = _editable.native_fingerprint(root, ext)["packages/core/src/lib.rs"]
    assert after_fp != before_fp

    from livery.workshop._sdk_host import bind_workshop_host
    from livery.workshop_sdk import PackageInfo, StepInput

    with bind_workshop_host(root, extension="maturin"):
        _editable.ensure_fresh(
            StepInput(
                target=ext.path,
                config={
                    "scoped_packages": [
                        PackageInfo(
                            path=ext.path,
                            name=ext.name,
                            version="0.1.0",
                            extensions=ext.extensions,
                        ).to_data()
                    ]
                },
            )
        )
    out2 = subprocess.run(
        [str(venv_py), "-c", "import livery.demo.ext as d; print(d.call_add(2, 3))"],
        cwd=root,
        env=no_prof_env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out2.stdout.strip() == "15"

    # Verify coverage instrumentation + combined Python + Rust HTML coverage.
    (ext.directory / "tests" / "test_livery_package.py").write_text(
        "from __future__ import annotations\n\n"
        "import livery.demo.ext as demo\n\n\n"
        "def test_add_and_magic() -> None:\n"
        "    assert demo.call_add(2, 3) == 15\n"
        "    assert demo.magic() == 42\n",
        encoding="utf-8",
    )
    _editable.rebuild_editable(root, ext, instrument_coverage=True)
    _editable.write_stamp(
        root,
        ext,
        _editable.native_fingerprint(root, ext),
        instrument_coverage=True,
    )
    prof_env = {**os.environ, **_coverage.test_env(root, (ext,), measured=True)}
    py_cov_data = root / ".coverage-live-py"
    subprocess.run(
        [
            str(venv_py),
            "-m",
            "coverage",
            "run",
            f"--data-file={py_cov_data}",
            "--source",
            str(ext.directory / "src"),
            "-m",
            "pytest",
            str(ext.directory / "tests"),
        ],
        cwd=root,
        env=prof_env,
        check=True,
        capture_output=True,
        text=True,
    )
    # Build combined readings from python coverage + MaturinLlvm.left(root).
    import coverage as cov_py

    db = cov_py.CoverageData(basename=str(py_cov_data))
    db.read()
    py_readings: dict[str, coverage.Reading] = {}
    for fname in db.measured_files():
        rel = Path(fname).resolve().relative_to(root.resolve()).as_posix()
        lines = set(db.lines(fname) or ())
        py_readings[rel] = coverage.Reading(lines=dict.fromkeys(lines, 1))
    py_part = coverage.build_part(root, ext.path, py_readings, "coverage.py")
    part_dir = root / ".workshop" / "coverage" / "parts" / "coverage.py"
    part_dir.mkdir(parents=True, exist_ok=True)
    (part_dir / "demo-ext.json").write_text(json.dumps(py_part), encoding="utf-8")

    # Verify MaturinLlvm.left reads real .profraw & merges via render_coverage_pages.
    (llvm_part,) = _coverage.MaturinLlvm().left(root)
    decoded = [cov_format.decode(raw, source=ext.path) for raw in (py_part, llvm_part)]
    assert any(p.measurer.name == "llvm-cov" for p in decoded)

    from livery.workshop._extensions import mount_extensions
    from livery.workshop._steps import restore, snapshot

    state = snapshot()
    try:
        mount_extensions(root)
        drawn = cov_pages.render_coverage_pages(root, (ext,), merged=False)
    finally:
        restore(state)
    assert drawn == [ext.member]
    pkg_html = (ext.directory / "htmlcov" / "index.html").read_text("utf-8")
    assert "src/livery/demo/ext/__init__.py" in pkg_html
    assert "src/lib.rs" in pkg_html


@contextmanager
def _serve_sparse_cargo_registry(
    crate_file: Path, crate_name: str, version: str
) -> Iterator[str]:
    """Serve a minimal sparse Cargo HTTP registry with one ``.crate``."""
    raw = crate_file.read_bytes()
    cksum = hashlib.sha256(raw).hexdigest()
    with tempfile.TemporaryDirectory(prefix="livery-sparse-reg-") as srv_dir:
        srv = Path(srv_dir)
        pkg_dir = srv / crate_name
        pkg_dir.mkdir(parents=True)
        (pkg_dir / crate_file.name).write_bytes(raw)
        prefix = (
            "1"
            if len(crate_name) == 1
            else (
                "2"
                if len(crate_name) == 2
                else (
                    f"3/{crate_name[0]}"
                    if len(crate_name) == 3
                    else f"{crate_name[:2]}/{crate_name[2:4]}"
                )
            )
        )
        idx_file = srv / prefix / crate_name
        idx_file.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "name": crate_name,
            "vers": version,
            "deps": [],
            "cksum": cksum,
            "features": {},
            "yanked": False,
        }
        idx_file.write_text(json.dumps(entry) + "\n", encoding="utf-8")

        class _Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, directory=str(srv), **kwargs)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        base_url = f"http://127.0.0.1:{server.server_port}"
        (srv / "config.json").write_text(
            json.dumps({"dl": f"{base_url}/{crate_name}/{{crate}}-{{version}}.crate"}),
            encoding="utf-8",
        )
        thread = threading.Thread(
            target=server.serve_forever, args=(0.01,), daemon=True
        )
        thread.start()
        try:
            yield base_url
        finally:
            server.shutdown()
            server.server_close()


def test_live_publish_true_wave_and_floor_vs_publish_false_sdist(
    live_maturin_rig: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``publish = true`` uses ``.crate``/registry; ``publish = false`` bundles."""
    _require_pythons("3.14")
    root_pub = live_maturin_rig / "pub-ws"
    root_pub.mkdir()
    materialise_test_env(root_pub, REPO_ROOT, _live_tools(), offline=True)
    core, ext = _write_two_crate_live_workspace(
        root_pub,
        core_publish=True,
        core_version="0.1.0",
        floor="0.1.0",
        abi="per-interpreter",
        python_floor="3.14",
        python_versions=["3.14"],
    )
    # Package 0.1.0 .crate (where magic() == 42).
    crate_010 = _ci._package_wave_crate(root_pub, core, root_pub / "staging")
    assert crate_010 is not None
    # Now mutate untagged HEAD's core/src/lib.rs to return 999!
    (core.directory / "src" / "lib.rs").write_text(
        "pub fn add(a: i32, b: i32) -> i32 { a + b }\npub fn magic() -> i32 { 999 }\n",
        encoding="utf-8",
    )
    # Build wave release wheel setting path aside to crate_010 -> magic() MUST be 42!
    dist_wave = _build.build_dist(ext, root_pub, wave_crates={"acme_core": crate_010})
    (wave_wheel,) = dist_wave.glob("*.whl")
    site = root_pub / "wave-site"
    with zipfile.ZipFile(wave_wheel, "r") as zf:
        zf.extractall(site)
    py_main = tools.uv.opts(nofail=True, recorded=False)(
        "python", "find", "3.14"
    ).stdout.strip()
    check_wave = subprocess.run(
        [py_main, "-c", "import livery.demo.ext as d; print(d.magic())"],
        env={**os.environ, "PYTHONPATH": str(site)},
        check=True,
        capture_output=True,
        text=True,
    )
    assert check_wave.stdout.strip() == "42"

    # Floor proof against a real sparse Cargo registry serving acme_core 0.1.0:
    # bump core to 0.1.1 with floor = 0.1.0 so floor_legs runs one_host_wheel=True!
    (core.directory / "Cargo.toml").write_text(
        '[package]\nname = "acme_core"\nversion = "0.1.1"\nedition = "2024"\n',
        encoding="utf-8",
    )
    with _serve_sparse_cargo_registry(crate_010, "acme_core", "0.1.0") as reg_url:
        monkeypatch.delenv("CARGO_NET_OFFLINE", raising=False)
        monkeypatch.setenv("CARGO_REGISTRY_INDEX", reg_url)
        _ci.floor_legs(ext, root_pub, {core.path: "0.1.1"})
    monkeypatch.delenv("CARGO_REGISTRY_INDEX", raising=False)
    if _has_cached_pyo3():
        monkeypatch.setenv("CARGO_NET_OFFLINE", "true")

    # publish = false core bundles into .tar.gz sdist and builds from HEAD.
    root_priv = live_maturin_rig / "priv-ws"
    root_priv.mkdir()
    materialise_test_env(root_priv, REPO_ROOT, _live_tools(), offline=True)
    _core_priv, ext_priv = _write_two_crate_live_workspace(
        root_priv,
        core_publish=False,
        core_version="0.1.0",
        floor="0.1.0",
        abi="per-interpreter",
        python_floor="3.14",
        python_versions=["3.14"],
    )
    dist_priv = _build.build_dist(ext_priv, root_priv)
    (sdist,) = dist_priv.glob("*.tar.gz")
    with tarfile.open(sdist, "r:gz") as tar:
        names = tar.getnames()
    assert any("core" in n and n.endswith("lib.rs") for n in names), names


@pytest.mark.parametrize(
    ("abi", "python_floor", "python_versions", "expected_wheel_tags"),
    [
        (
            "per-interpreter",
            "3.12",
            ["3.12", "3.14", "3.14t"],
            {"cp312-cp312", "cp314-cp314", "cp314-cp314t"},
        ),
        (
            "stable",
            "3.11",
            ["3.11", "3.12", "3.14"],
            {"cp311-abi3"},
        ),
        (
            "stable",
            "3.11",
            ["3.14"],
            {"cp311-abi3"},
        ),
        (
            None,  # defaults to "mixed"
            "3.11",
            ["3.11", "3.14", "3.14t"],
            {"cp311-abi3", "cp314-cp314t"},
        ),
    ],
)
def test_live_local_release_builds_and_validates_all_abi_modes(
    live_maturin_rig: Path,
    capsys: pytest.CaptureFixture[str],
    abi: str | None,
    python_floor: str,
    python_versions: list[str],
    expected_wheel_tags: set[str],
) -> None:
    """``local_release`` builds, audits, and tests ``maturin-module`` across ABIs."""
    from livery.extensions.workflow._release_driver import local_release

    _require_pythons(*python_versions)
    root = live_maturin_rig / f"rel-{abi or 'mixed'}"
    root.mkdir()
    materialise_test_env(
        root,
        REPO_ROOT,
        _live_tools(need_llvm=True),
        offline=True,
    )
    _core, ext = _write_two_crate_live_workspace(
        root,
        core_publish=False,
        abi=abi,
        python_floor=python_floor,
        python_versions=python_versions,
    )
    ext_contract = ext.directory / "workshop.toml"
    ext_contract.write_text(
        ext_contract.read_text("utf-8") + '\n[release]\nprove = ["latest"]\n',
        encoding="utf-8",
    )
    ext = next(p for p in discover_packages(root) if p.path == ext.path)
    deliver(root)
    _git(root, "init", "-q", "--initial-branch=main")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "chore: seed")
    readme = ext.directory / "README.md"
    readme.write_text(
        readme.read_text("utf-8") + "\nRelease feature.\n", encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "feat: add release note")

    local_release(root, (ext,))

    dist = ext.directory / "dist"
    wheels = sorted(dist.glob("*.whl"))
    tags = {"-".join(w.stem.split("-")[-3:-1]) for w in wheels}
    assert tags == expected_wheel_tags
    if sys.platform.startswith("linux") and not _build.host_is_musl():
        assert all("manylinux_2_28" in w.name for w in wheels), wheels
    assert list(dist.glob("*.tar.gz"))
    out = capsys.readouterr().out
    for interp in python_versions:
        assert f"livery-demo-ext latest leg ({interp}):" in out
