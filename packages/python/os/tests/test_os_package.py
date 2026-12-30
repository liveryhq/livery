"""Standing package, import, and free-threaded GIL contracts for ``livery.os``."""

from __future__ import annotations

import ast
import importlib.metadata
import subprocess
import sys
from pathlib import Path

import livery.os as los

PACKAGE = Path(__file__).resolve().parents[1]
SOURCE = PACKAGE / "src" / "livery" / "os"


def test_version_and_constants() -> None:
    assert los.__version__ == importlib.metadata.version("livery-os")
    assert len(los.ALL_HOSTS) == 8
    assert len(los.DEFAULT_HOSTS) == 6
    assert los.MAX_LOCK_TOKEN_LEN == 256
    assert los.REFS_MAX_CHUNK_BYTES == 1 << 30
    assert issubclass(los.OsError, OSError)


def test_public_surface_is_pinned() -> None:
    assert set(los.__all__) == {
        "ALL_HOSTS",
        "DEFAULT_HOSTS",
        "MAX_LOCK_TOKEN_LEN",
        "REFS_MAX_CHUNK_BYTES",
        "ArchName",
        "AtomicDir",
        "AtomicFile",
        "CloneCache",
        "Durability",
        "ErrorCode",
        "Host",
        "HostKey",
        "LinuxLibcName",
        "LockFile",
        "MadeRung",
        "OsError",
        "PathLike",
        "PlatformName",
        "ReadableBuffer",
        "SharedFile",
        "WriteableBuffer",
        "atomic_write",
        "atomic_write_if_absent",
        "clone_file",
        "clone_tree",
        "current_host",
        "open_readonly_shared",
        "process_alive",
        "process_start_time",
        "read_bytes_retry",
        "remove_sealed_all",
        "replace_atomic",
        "resolve_platform_data_dir",
        "resolve_xdg_cache_dir",
        "resolve_xdg_config_dir",
        "resolve_xdg_data_dir",
        "seal_readonly",
        "set_background_qos",
        "unlink_retry",
    }
    for name in los.__all__:
        assert hasattr(los, name), name
    modules = sorted(p.stem for p in SOURCE.glob("*.py") if p.stem != "__init__")
    assert all(name.startswith("_") for name in modules), modules


def test_python_layer_has_no_third_party_imports_and_no_namespace_init() -> None:
    assert not (PACKAGE / "src" / "livery" / "__init__.py").exists()
    allowed = set(sys.stdlib_module_names)
    offending: list[str] = []
    for source in sorted(SOURCE.rglob("*.py")):
        tree = ast.parse(source.read_text("utf-8"), filename=str(source))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                if name.split(".")[0] in allowed or name.startswith("livery.os"):
                    continue
                offending.append(f"{source.relative_to(PACKAGE)}: {name}")
    assert offending == []


def test_import_keeps_gil_disabled_on_free_threaded_builds() -> None:
    script = (
        "import sys, sysconfig, livery.os\n"
        "if sysconfig.get_config_var('Py_GIL_DISABLED') == 1:\n"
        "    assert not sys._is_gil_enabled()\n"
        "print('ok')\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", script], check=True, capture_output=True, text=True
    )
    assert res.stdout.strip() == "ok"
