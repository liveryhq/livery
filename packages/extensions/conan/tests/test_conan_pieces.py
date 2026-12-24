"""Tests for Conan ``conan.lock`` piece digester."""

from __future__ import annotations

import json
from pathlib import Path

from livery.extensions.conan import _answers
from livery.workshop import digest_piece


def test_conan_lock_piece_digester(tmp_path: Path) -> None:
    dig = _answers.piece_digesters(tmp_path)
    assert set(dig) == {"conan.lock"}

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
