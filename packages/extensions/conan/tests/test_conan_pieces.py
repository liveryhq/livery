"""Tests for Conan ``conan.lock`` piece digester."""

from __future__ import annotations

import json
from pathlib import Path

from extensions_conan_host import _bind_conan_sdk_host as _bind_conan_sdk_host
from livery.extensions.conan import _answers
from livery.workshop._footprint import digest_piece


def test_conan_lock_piece_digester(tmp_path: Path) -> None:
    dig = _answers.piece_digesters(tmp_path)
    assert set(dig) == {"conan.lock", "conanfile.py"}

    # Conan 2 graph_lock format.
    graph_v1 = json.dumps(
        {
            "graph_lock": {
                "nodes": {
                    "0": {
                        "ref": "app/0.1.0#rev1",
                        "path": "packages/app/conanfile.py",
                        "requires": ["1"],
                    },
                    "1": {"ref": "fmt/10.2.1#abc"},
                    "2": {"ref": "zlib/1.3.1#def"},
                }
            }
        }
    ).encode()
    graph_v2 = json.dumps(
        {
            "graph_lock": {
                "nodes": {
                    "0": {
                        "ref": "app/0.2.0#rev1",
                        "path": "packages/app/conanfile.py",
                        "requires": ["1"],
                    },
                    "1": {"ref": "fmt/10.2.1#abc"},
                    "2": {"ref": "zlib/9.9.9#xyz"},
                }
            }
        }
    ).encode()
    graph_v3 = json.dumps(
        {
            "graph_lock": {
                "nodes": {
                    "0": {
                        "ref": "app/0.2.0#rev1",
                        "path": "packages/app/conanfile.py",
                        "requires": ["1"],
                    },
                    "1": {"ref": "fmt/11.0.0#new"},
                    "2": {"ref": "zlib/9.9.9#xyz"},
                }
            }
        }
    ).encode()

    assert digest_piece(
        tmp_path, "conan.lock", "app", content=graph_v1, digesters=dig
    ) == digest_piece(tmp_path, "conan.lock", "app", content=graph_v2, digesters=dig)
    assert digest_piece(
        tmp_path, "conan.lock", "app", content=graph_v2, digesters=dig
    ) != digest_piece(tmp_path, "conan.lock", "app", content=graph_v3, digesters=dig)
    assert digest_piece(
        tmp_path, "conan.lock", "missing", content=graph_v1, digesters=dig
    ) != digest_piece(tmp_path, "conan.lock", "app", content=graph_v1, digesters=dig)

    # Conan 2 flat lockfile list format + key fallback + invalid JSON.
    flat = json.dumps(
        {
            "version": "0.5",
            "requires": ["fmt/10.2.1#abc", "zlib/1.3.1#def"],
            "build_requires": ["cmake/3.30.0#111"],
        }
    ).encode()
    assert digest_piece(
        tmp_path, "conan.lock", "fmt", content=flat, digesters=dig
    ) != digest_piece(tmp_path, "conan.lock", "missing", content=flat, digesters=dig)
    assert digest_piece(
        tmp_path, "conan.lock", "version", content=flat, digesters=dig
    ) != digest_piece(tmp_path, "conan.lock", "missing", content=flat, digesters=dig)
    assert digest_piece(
        tmp_path, "conan.lock", "fmt", content=b"{bad", digesters=dig
    ) == digest_piece(tmp_path, "conan.lock", "", content=b"{bad", digesters=dig)
    assert digest_piece(
        tmp_path, "conan.lock", "fmt", content=b"[]", digesters=dig
    ) == digest_piece(tmp_path, "conan.lock", "", content=b"[]", digesters=dig)

    # Edge cases: non-Mapping node, cycle/missing dep, local refs without #rev or /.
    graph_edges = json.dumps(
        {
            "graph_lock": {
                "nodes": {
                    "0": {
                        "ref": "norev/1.0.0",
                        "path": "packages/norev/conanfile.py",
                        "requires": ["0", "1", "99", "bad"],
                    },
                    "1": {
                        "ref": "barepkg",
                        "path": "packages/barepkg/conanfile.py",
                    },
                    "bad": "not-a-mapping",
                }
            }
        }
    ).encode()
    assert digest_piece(
        tmp_path, "conan.lock", "norev", content=graph_edges, digesters=dig
    ) != digest_piece(
        tmp_path, "conan.lock", "missing", content=graph_edges, digesters=dig
    )
    assert digest_piece(
        tmp_path, "conan.lock", "barepkg", content=graph_edges, digesters=dig
    ) != digest_piece(
        tmp_path, "conan.lock", "missing", content=graph_edges, digesters=dig
    )


def test_conanfile_interface_piece_strips_versions_and_ranges(tmp_path: Path) -> None:
    dig = _answers.piece_digesters(tmp_path)
    r_v1 = (
        b"class Pkg:\n"
        b'    name = "pkg"\n'
        b'    version = "0.1.0"\n'
        b'    requires = ["fmt/10.2.1", "bare"]\n'
        b"    def requirements(self):\n"
        b'        self.requires("zlib/[>=1.2 <2]")\n'
        b"        self.requires(123)\n"
        b"        self.other('keep')\n"
        b"        self.requires()\n"
        b"    tag = 123\n"
    )
    r_v2 = (
        b"class Pkg:\n"
        b'    name = "pkg"\n'
        b'    version = "0.9.0"\n'
        b'    requires = ["fmt/11.0.0", "bare"]\n'
        b"    def requirements(self):\n"
        b'        self.requires("zlib/[>=1.3 <2]")\n'
        b"        self.requires(123)\n"
        b"        self.other('keep')\n"
        b"        self.requires()\n"
        b"    tag = 123\n"
    )
    r_changed = r_v1.replace(b"fmt/10.2.1", b"spdlog/1.14.0")
    assert digest_piece(
        tmp_path, "conanfile.py", "interface", content=r_v1, digesters=dig
    ) == digest_piece(
        tmp_path, "conanfile.py", "interface", content=r_v2, digesters=dig
    )
    assert digest_piece(
        tmp_path, "conanfile.py", "interface", content=r_v1, digesters=dig
    ) != digest_piece(
        tmp_path, "conanfile.py", "interface", content=r_changed, digesters=dig
    )
    assert digest_piece(
        tmp_path, "conanfile.py", "source", content=r_v1, digesters=dig
    ) != digest_piece(tmp_path, "conanfile.py", "source", content=r_v2, digesters=dig)
    assert digest_piece(
        tmp_path, "conanfile.py", "interface", content=b"def broken(:\n", digesters=dig
    ) == digest_piece(
        tmp_path, "conanfile.py", "source", content=b"def broken(:\n", digesters=dig
    )
