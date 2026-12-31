"""Phase 9 acceptance tests: ABI modes, abi3audit, free-threaded GIL, stubtest."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import cast

import pytest

import livery.extensions.python as python
import livery.tools as tools
from extensions_nanobind_host import _bind_nanobind_sdk_host as _bind_nanobind_sdk_host
from extensions_nanobind_workspace import seed_into, skip_unless_installed
from livery.extensions.nanobind import _container
from livery.footman import Failed
from livery.workshop import Package, discover_packages
from livery.workshop._shipped_files import deliver

_FAILURES = (BaseException,)


def _has_python(version: str) -> bool:
    result = tools.uv.opts(nofail=True, recorded=False)("python", "find", version)
    return result.code == 0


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


REPO_ROOT = Path(__file__).resolve().parents[4]


def _host_rig_gap(tmp_path: Path) -> str:
    missing = [t for t in ("cc", "c++") if shutil.which(t) is None]
    if missing:
        return f"host toolchain incomplete: {', '.join(missing)} missing"
    if not (REPO_ROOT / "toolroom.lock").is_file():
        return "toolroom.lock missing at repo root"
    for interp in ("3.12", "3.13", "3.14", "3.14t"):
        if not _has_python(interp):
            return f"uv Python {interp} unavailable"
    from livery.workshop.testing import materialise_test_env

    try:
        materialise_test_env(
            tmp_path,
            REPO_ROOT,
            ("cmake", "ninja", "conan", "cmake_conan", "abi3audit"),
            offline=True,
        )
    except Exception as error:
        return f"toolroom env unavailable offline: {error}"
    if gap := _container.conan_tools(tmp_path)[2]:
        return gap
    return ""


@pytest.fixture
def host_abi_rig(tmp_path: Path) -> None:
    """Skip unless native host build, Python matrix, and abi3audit are ready."""
    if sys.platform == "win32":
        pytest.skip("MSVC arming on this runner is unverified")
    if gap := _host_rig_gap(tmp_path):
        pytest.skip(gap)


def _make_package(directory: Path, name: str = "acme-ext") -> Package:
    return Package(
        directory=directory,
        path=f"packages/{directory.name}",
        name=name,
        depends=(),
        extensions=("nanobind",),
    )


# --- Acceptance Item 1: Refusals FIRST ----------------------------------------


def test_stable_abi_refuses_below_nanobind_floor_naming_mixed(tmp_path: Path) -> None:
    """``stable`` below Python 3.12 or with ``3.14t`` refuses naming ``mixed``."""
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\nextensions = ["nanobind"]\n', encoding="utf-8"
    )
    pkg_dir = root / "packages" / "ext"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "workshop.toml").write_text(
        '[nanobind]\nwheel-platforms = ["macos-latest"]\n[wheels]\nabi = "stable"\n',
        encoding="utf-8",
    )
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-ext"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
        '[build-system]\nrequires = ["nanobind"]\n',
        encoding="utf-8",
    )
    pkg = _make_package(pkg_dir)

    with pytest.raises(Failed, match=r'\[wheels\] abi = "mixed"'):
        python.plan_wheel_passes(pkg, root, abi3_min=(3, 12), pythons=["3.12"])

    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-ext"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match=r'3\.14t.*\[wheels\] abi = "mixed"'):
        python.plan_wheel_passes(pkg, root, abi3_min=(3, 12), pythons=["3.12", "3.14t"])


def _pack_wheel(
    dist: Path,
    *,
    name: str,
    version: str,
    tag: str,
    files: dict[str, bytes],
) -> Path:
    """Create a minimal valid PEP 427 ``.whl`` archive in *dist*."""
    dist.mkdir(parents=True, exist_ok=True)
    dist_slug = name.replace("-", "_")
    wheel_path = dist / f"{dist_slug}-{version}-{tag}.whl"
    dist_info = f"{dist_slug}-{version}.dist-info"
    all_files = {
        **files,
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        ).encode(),
        f"{dist_info}/WHEEL": (
            f"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: false\nTag: {tag}\n"
        ).encode(),
    }
    records: list[str] = []
    with zipfile.ZipFile(wheel_path, "w") as zf:
        for rel, data in all_files.items():
            zf.writestr(rel, data)
            digest = hashlib.sha256(data).hexdigest()
            records.append(f"{rel},sha256={digest},{len(data)}")
        records.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", "\n".join(records) + "\n")
    return wheel_path


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX cc shared object compilation"
)
def test_non_limited_symbol_in_abi3_wheel_fails_real_abi3audit(
    tmp_path: Path,
) -> None:
    """A ``cp312-abi3`` wheel referencing ``PyRun_SimpleString`` fails ``abi3audit``."""
    if shutil.which("cc") is None or shutil.which("abi3audit") is None:
        pytest.skip("cc or abi3audit unavailable")
    find_py = tools.uv.opts(nofail=True, recorded=False)("python", "find", "3.12")
    if find_py.code != 0:
        pytest.skip("Python 3.12 unavailable")
    py_exe = find_py.stdout.strip()
    inc_run = subprocess.run(
        [py_exe, "-c", "import sysconfig; print(sysconfig.get_path('include'))"],
        capture_output=True,
        text=True,
        check=True,
    )
    include_dir = inc_run.stdout.strip()

    c_src = tmp_path / "_bad_abi3.c"
    c_src.write_text(
        "#include <Python.h>\n"
        "static PyObject* run_bad(PyObject* self, PyObject* arg) {\n"
        "    (void)self; (void)arg;\n"
        '    return PyLong_FromLong(PyRun_SimpleString("1"));\n'
        "}\n"
        "static PyMethodDef methods[] = {\n"
        '    {"run_bad", run_bad, METH_NOARGS, ""},\n'
        "    {NULL, NULL, 0, NULL}\n"
        "};\n"
        "static struct PyModuleDef mod = {\n"
        '    PyModuleDef_HEAD_INIT, "_bad", NULL, -1, methods\n'
        "};\n"
        "PyMODINIT_FUNC PyInit__bad(void) { return PyModule_Create(&mod); }\n",
        encoding="utf-8",
    )
    so_out = tmp_path / "_bad.abi3.so"
    cc_cmd = [
        "cc",
        "-shared",
        "-fPIC",
        f"-I{include_dir}",
        str(c_src),
        "-o",
        str(so_out),
    ]
    if sys.platform == "darwin":
        cc_cmd.insert(2, "-undefined")
        cc_cmd.insert(3, "dynamic_lookup")
    subprocess.run(cc_cmd, check=True, capture_output=True, text=True)

    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "bad"
    pkg_dir.mkdir(parents=True)
    from livery.workshop.testing import materialise_test_env

    try:
        materialise_test_env(root, REPO_ROOT, ("abi3audit",), offline=True)
    except Exception as error:
        pytest.skip(f"abi3audit unavailable offline: {error}")
    pkg = _make_package(pkg_dir, name="bad-abi3")
    dist = pkg_dir / "dist"
    plat = "macosx_14_0_arm64" if sys.platform == "darwin" else "manylinux_2_28_x86_64"
    _pack_wheel(
        dist,
        name="bad-abi3",
        version="0.1.0",
        tag=f"cp312-abi3-{plat}",
        files={
            "bad_abi3/__init__.py": b"",
            "bad_abi3/_bad.abi3.so": so_out.read_bytes(),
        },
    )
    with pytest.raises(Failed, match="abi3audit --strict failed"):
        python.audit_stable_wheels(pkg, root, dist)


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX cc shared object compilation"
)
def test_free_threaded_import_without_gil_not_used_fails(tmp_path: Path) -> None:
    """A ``3.14t`` C extension lacking ``Py_MOD_GIL_NOT_USED`` fails on import."""
    if shutil.which("cc") is None:
        pytest.skip("cc unavailable")
    find_ft = tools.uv.opts(nofail=True, recorded=False)("python", "find", "3.14t")
    if find_ft.code != 0:
        pytest.skip("Python 3.14t unavailable")
    py_ft = find_ft.stdout.strip()
    info = subprocess.run(
        [
            py_ft,
            "-c",
            "import json, sysconfig; print(json.dumps("
            "[sysconfig.get_path('include'), sysconfig.get_config_var('EXT_SUFFIX')]))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    import json

    include_dir, ext_suffix = cast("tuple[str, str]", tuple(json.loads(info.stdout)))

    site = tmp_path / "site"
    pkg_dir = site / "bad_gil"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("from bad_gil import _bad\n", encoding="utf-8")
    c_src = tmp_path / "_bad_gil.c"
    c_src.write_text(
        "#include <Python.h>\n"
        "static struct PyModuleDef mod = {\n"
        '    PyModuleDef_HEAD_INIT, "_bad", NULL, -1, NULL\n'
        "};\n"
        "PyMODINIT_FUNC PyInit__bad(void) { return PyModule_Create(&mod); }\n",
        encoding="utf-8",
    )
    so_out = pkg_dir / f"_bad{ext_suffix}"
    cc_cmd = [
        "cc",
        "-shared",
        "-fPIC",
        f"-I{include_dir}",
        str(c_src),
        "-o",
        str(so_out),
    ]
    if sys.platform == "darwin":
        cc_cmd.insert(2, "-undefined")
        cc_cmd.insert(3, "dynamic_lookup")
    subprocess.run(cc_cmd, check=True, capture_output=True, text=True)

    with pytest.raises(Failed, match="GIL was re-enabled after importing"):
        python.verify_free_threaded_import(
            py_ft,
            ("bad_gil",),
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(site)},
        )


def test_stubtest_fails_on_native_stub_signature_mismatch(tmp_path: Path) -> None:
    """A ``_native.pyi`` signature mismatch fails ``python -m mypy.stubtest``."""
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "ext"
    src_pkg = pkg_dir / "src" / "bad_stub"
    src_pkg.mkdir(parents=True)
    (src_pkg / "__init__.py").write_text("", encoding="utf-8")
    (src_pkg / "_native.py").write_text(
        'def native_hello() -> str:\n    return "hi"\n', encoding="utf-8"
    )
    # Intentionally mismatched parameter count and return annotation.
    (src_pkg / "_native.pyi").write_text(
        "def native_hello(unexpected_arg: int) -> int: ...\n", encoding="utf-8"
    )
    pkg = _make_package(pkg_dir, name="bad-stub")

    with pytest.raises(Failed, match=r"mypy\.stubtest failed"):
        python.verify_native_stubs(
            pkg,
            root,
            python_executable=sys.executable,
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(pkg_dir / "src")},
            install_mypy=False,
        )


# --- Acceptance Item 2: Armed local_release in all three ABI modes ------------


def _build_local_release_fixture(
    tmp_path: Path,
    *,
    abi: str | None,
    python_versions: list[str],
) -> tuple[Path, Package]:
    """Create a git-committed ``nanobind-module`` workspace for ``local_release``."""
    root = tmp_path / "ws"
    root.mkdir()
    versions_toml = ", ".join(f'"{v}"' for v in python_versions)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\ndescription = "Demo."\n'
        'namespace = "acme"\n'
        'authors = [{ name = "Willem Kokke", email = "mail@willem.net" }]\n'
        'copyright-year = "2026"\n'
        'extensions = ["nanobind"]\n\n'
        "[ci]\n"
        f"python-versions = [{versions_toml}]\n",
        encoding="utf-8",
    )
    dest = root / "packages" / "ext"
    seed_into(
        dest,
        "nanobind-module",
        {
            "package_name": "acme-ext",
            "package_description": "A native extension.",
            "namespace_package": "acme",
            "author_name": "Willem Kokke",
            "author_email": "mail@willem.net",
            "copyright_year": "2026",
            "project_name": "acme",
            "python_floor": "3.12",
        },
    )
    # Drop the third-party Conan Center fmt dependency so ABI release checks
    # run deterministically offline without downloading/compiling fmt.
    recipe = dest / "conanfile.py"
    recipe.write_text(
        recipe.read_text("utf-8").replace(
            'requires = ("fmt/[>=11.0]",)', "requires = ()"
        ),
        encoding="utf-8",
    )
    cmake = dest / "CMakeLists.txt"
    cmake.write_text(
        cmake.read_text("utf-8")
        .replace("find_package(fmt REQUIRED)\n", "")
        .replace("target_link_libraries(_native PRIVATE fmt::fmt)\n", ""),
        encoding="utf-8",
    )
    native = dest / "src" / "acme" / "ext" / "_native.cpp"
    native.write_text(
        native.read_text("utf-8")
        .replace("#include <fmt/format.h>\n", "")
        .replace(
            'fmt::format("native hello from {}", kPackage)',
            'std::string("native hello from ") + kPackage',
        ),
        encoding="utf-8",
    )
    contract = dest / "workshop.toml"
    contract_text = contract.read_text("utf-8") + '\nwheel-builder = "host"\n'
    if abi is not None:
        contract_text += f'\n[wheels]\nabi = "{abi}"\n'
    contract.write_text(contract_text, encoding="utf-8")
    deliver(root)

    _git(root, "init", "-q", "--initial-branch=main")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "chore: seed")
    readme = dest / "README.md"
    readme.write_text(
        readme.read_text("utf-8") + "\nRelease feature.\n", encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "feat: add release note")

    (member,) = discover_packages(root)
    return root, member


@pytest.mark.parametrize(
    ("abi", "python_versions", "expected_wheel_tags"),
    [
        (
            "per-interpreter",
            ["3.12", "3.14t"],
            {"cp312-cp312", "cp314-cp314t"},
        ),
        (
            "stable",
            ["3.12", "3.14"],
            {"cp312-abi3"},
        ),
        (
            None,  # defaults to "mixed"
            ["3.12", "3.14t"],
            {"cp312-abi3", "cp314-cp314t"},
        ),
    ],
)
def test_local_release_builds_and_validates_all_abi_modes(
    host_abi_rig: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    abi: str | None,
    python_versions: list[str],
    expected_wheel_tags: set[str],
) -> None:
    """``local_release`` builds, audits, and tests ``nanobind-module`` across ABIs."""
    skip_unless_installed("nanobind", "workflow")
    from livery.extensions.workflow._release_driver import local_release

    monkeypatch.setenv("CONAN_HOME", str(tmp_path / "conan-home"))
    for key in ("CIBW_BUILD", "CIBW_SKIP", "CIBW_ARCHS"):
        monkeypatch.delenv(key, raising=False)

    root, member = _build_local_release_fixture(
        tmp_path, abi=abi, python_versions=python_versions
    )
    from livery.workshop.testing import materialise_test_env

    materialise_test_env(
        root,
        REPO_ROOT,
        ("cmake", "ninja", "conan", "cmake_conan", "abi3audit"),
        offline=True,
    )

    local_release(root, (member,))

    dist = member.directory / "dist"
    wheels = sorted(dist.glob("*.whl"))
    tags = {"-".join(w.stem.split("-")[-3:-1]) for w in wheels}
    assert tags == expected_wheel_tags
    assert list(dist.glob("*.tar.gz"))
    out = capsys.readouterr().out
    for interp in python_versions:
        assert f"acme-ext latest leg ({interp}):" in out
