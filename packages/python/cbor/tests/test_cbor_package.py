"""Standing package, import, and free-threaded GIL contracts for ``livery.cbor``."""

from __future__ import annotations

import ast
import importlib.metadata
import subprocess
import sys
from pathlib import Path

import livery.cbor as cbor

PACKAGE = Path(__file__).resolve().parents[1]
SOURCE = PACKAGE / "src" / "livery" / "cbor"


def test_version_and_constants() -> None:
    assert cbor.__version__ == importlib.metadata.version("livery-cbor")
    assert cbor.MAX_DEPTH == 512
    assert cbor.INT_MIN == -(2**64)
    assert cbor.INT_MAX == 2**64 - 1
    assert cbor.CANONICAL_NAN == b"\xf9\x7e\x00"


def test_public_surface_is_pinned() -> None:
    assert set(cbor.__all__) == {
        "CANONICAL_NAN",
        "INT_MAX",
        "INT_MIN",
        "MAX_DEPTH",
        "ArrayReader",
        "ArrayWriter",
        "CodecError",
        "Encodable",
        "ErrorCode",
        "ItemKind",
        "MapReader",
        "MapWriter",
        "Raw",
        "ReadableBuffer",
        "Reader",
        "Value",
        "WriteableBuffer",
        "Writer",
        "canonical_key_cmp",
        "canonical_sort_keys",
        "decode",
        "encode",
        "encode_into",
        "encoded_len",
        "is_canonical_key_order",
        "validate",
    }
    for name in cbor.__all__:
        assert hasattr(cbor, name), name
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
                if name.split(".")[0] in allowed or name.startswith("livery.cbor"):
                    continue
                offending.append(f"{source.relative_to(PACKAGE)}: {name}")
    assert offending == []


def test_import_keeps_gil_disabled_on_free_threaded_builds() -> None:
    script = (
        "import sys, sysconfig, livery.cbor\n"
        "if sysconfig.get_config_var('Py_GIL_DISABLED') == 1:\n"
        "    assert not sys._is_gil_enabled()\n"
        "print('ok')\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", script], check=True, capture_output=True, text=True
    )
    assert res.stdout.strip() == "ok"
