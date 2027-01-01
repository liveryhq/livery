"""Tests for Astro ``package.json`` and ``package-lock.json`` piece digesters."""

from __future__ import annotations

import json
from pathlib import Path

from livery.extensions.astro import _answers
from livery.workshop._footprint import digest_piece


def test_package_json_and_lock_piece_digesters(tmp_path: Path) -> None:
    dig = _answers.piece_digesters(tmp_path)
    assert set(dig) == {"package.json", "package-lock.json"}

    pkg_v1 = json.dumps(
        {
            "name": "@acme/site",
            "version": "0.1.0",
            "dependencies": {"astro": "^5.0.0"},
            "devDependencies": {"typescript": "^5.6.0"},
        }
    ).encode()
    pkg_v2 = json.dumps(
        {
            "name": "@acme/site",
            "version": "0.2.0",
            "dependencies": {"astro": "^5.1.0"},
            "devDependencies": {"typescript": "^5.7.0"},
        }
    ).encode()
    pkg_v3 = json.dumps(
        {
            "name": "@acme/site",
            "version": "0.2.0",
            "dependencies": {"astro": "^5.1.0", "zod": "^3.0.0"},
            "devDependencies": {"typescript": "^5.7.0"},
        }
    ).encode()

    assert digest_piece(
        tmp_path, "package.json", "dependency-names", content=pkg_v1, digesters=dig
    ) == digest_piece(
        tmp_path, "package.json", "dependency-names", content=pkg_v2, digesters=dig
    )
    assert digest_piece(
        tmp_path, "package.json", "dependency-names", content=pkg_v2, digesters=dig
    ) != digest_piece(
        tmp_path, "package.json", "dependency-names", content=pkg_v3, digesters=dig
    )
    assert digest_piece(
        tmp_path, "package.json", "name", content=pkg_v1, digesters=dig
    ) == digest_piece(tmp_path, "package.json", "name", content=pkg_v2, digesters=dig)
    assert digest_piece(
        tmp_path, "package.json", "absent-key", content=pkg_v1, digesters=dig
    ) != digest_piece(tmp_path, "package.json", "name", content=pkg_v1, digesters=dig)
    assert digest_piece(
        tmp_path, "package.json", "dependency-names", content=b"{bad", digesters=dig
    ) == digest_piece(tmp_path, "package.json", "", content=b"{bad", digesters=dig)
    assert digest_piece(
        tmp_path, "package.json", "dependency-names", content=b"[]", digesters=dig
    ) == digest_piece(tmp_path, "package.json", "", content=b"[]", digesters=dig)

    lock_v1 = json.dumps(
        {
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "ws", "version": "0.1.0"},
                "packages/site": {
                    "name": "site",
                    "version": "0.1.0",
                    "dependencies": {"astro": "5.0.0"},
                },
                "node_modules/site-link": {
                    "link": True,
                    "resolved": "packages/site",
                },
                "node_modules/astro": {"version": "5.0.0"},
                "node_modules/other": {"version": "1.0.0"},
            },
        }
    ).encode()
    lock_v2 = json.dumps(
        {
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "ws", "version": "0.2.0"},
                "packages/site": {
                    "name": "site",
                    "version": "0.2.0",
                    "dependencies": {"astro": "5.0.0"},
                },
                "node_modules/site-link": {
                    "link": True,
                    "resolved": "packages/site",
                },
                "node_modules/astro": {"version": "5.0.0"},
                "node_modules/other": {"version": "9.0.0"},
            },
        }
    ).encode()
    lock_v3 = json.dumps(
        {
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "ws", "version": "0.2.0"},
                "packages/site": {
                    "name": "site",
                    "version": "0.2.0",
                    "dependencies": {"astro": "5.1.0"},
                },
                "node_modules/site-link": {
                    "link": True,
                    "resolved": "packages/site",
                },
                "node_modules/astro": {"version": "5.1.0"},
                "node_modules/other": {"version": "9.0.0"},
            },
        }
    ).encode()

    assert digest_piece(
        tmp_path, "package-lock.json", "packages/site", content=lock_v1, digesters=dig
    ) == digest_piece(
        tmp_path, "package-lock.json", "site", content=lock_v2, digesters=dig
    )
    assert digest_piece(
        tmp_path, "package-lock.json", "packages/site", content=lock_v2, digesters=dig
    ) != digest_piece(
        tmp_path, "package-lock.json", "packages/site", content=lock_v3, digesters=dig
    )
    assert digest_piece(
        tmp_path, "package-lock.json", "site-link", content=lock_v1, digesters=dig
    )
    assert digest_piece(
        tmp_path, "package-lock.json", "missing", content=lock_v1, digesters=dig
    ) != digest_piece(
        tmp_path, "package-lock.json", "site", content=lock_v1, digesters=dig
    )
    assert digest_piece(
        tmp_path, "package-lock.json", "site", content=b"{bad", digesters=dig
    ) == digest_piece(tmp_path, "package-lock.json", "", content=b"{bad", digesters=dig)
    assert digest_piece(
        tmp_path, "package-lock.json", "site", content=b"[]", digesters=dig
    ) == digest_piece(tmp_path, "package-lock.json", "", content=b"[]", digesters=dig)

    # Lockfile v1 fallback.
    lock_v1_legacy = json.dumps(
        {
            "lockfileVersion": 1,
            "dependencies": {
                "astro": {
                    "version": "5.0.0",
                    "requires": {"zod": "3.0.0", "ghost": "1.0.0"},
                },
                "zod": {"version": "3.0.0", "requires": {"astro": "5.0.0"}},
                "noreq": {"version": "1.0.0"},
                "leaf": "1.0.0",
            },
        }
    ).encode()
    assert digest_piece(
        tmp_path, "package-lock.json", "astro", content=lock_v1_legacy, digesters=dig
    ) != digest_piece(
        tmp_path, "package-lock.json", "missing", content=lock_v1_legacy, digesters=dig
    )
    assert digest_piece(
        tmp_path, "package-lock.json", "leaf", content=lock_v1_legacy, digesters=dig
    )
    assert digest_piece(
        tmp_path, "package-lock.json", "noreq", content=lock_v1_legacy, digesters=dig
    )

    # Edge cases: name-scan fallback, non-Mapping entry, cycles, nested/missing deps.
    lock_edges = json.dumps(
        {
            "lockfileVersion": 3,
            "packages": {
                "custom/app": {
                    "name": "my-app",
                    "version": "1.0.0",
                    "dependencies": {
                        "nested-dep": "1.0.0",
                        "absent-dep": "1.0.0",
                    },
                },
                "custom/app/node_modules/nested-dep": {
                    "version": "1.0.0",
                    "link": True,
                    "resolved": "missing-target",
                },
                "bad-entry": "not-a-mapping",
            },
        }
    ).encode()
    assert digest_piece(
        tmp_path, "package-lock.json", "my-app", content=lock_edges, digesters=dig
    ) != digest_piece(
        tmp_path, "package-lock.json", "missing", content=lock_edges, digesters=dig
    )
    assert digest_piece(
        tmp_path, "package-lock.json", "bad-entry", content=lock_edges, digesters=dig
    )
