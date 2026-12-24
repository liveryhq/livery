"""Contractless member tests for workflow release driver helpers."""

from __future__ import annotations

import json
from pathlib import Path

from livery import git
from livery.extensions.workflow._release_driver import (
    DEFAULT_RESOLUTIONS,
    member_pairs_at,
    proved_resolutions,
)
from livery.workshop import discover_packages, release_manifest_path


def test_release_driver_reads_contractless_member_identity_and_prove(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "alpha"
    (pkg_dir / "src" / "alpha").mkdir(parents=True)
    (pkg_dir / "src" / "alpha" / "__init__.py").write_text("")
    (pkg_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["uv_build>=0.11"]\nbuild-backend = "uv_build"\n\n'
        '[project]\nname = "acme-alpha"\nversion = "0.2.0"\n'
        'requires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python", "workflow"]\n',
        encoding="utf-8",
    )
    manifest_file = root / release_manifest_path(["alpha"])
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_file.write_text(
        json.dumps({"members": [{"dir": "alpha", "version": "0.2.0"}]}),
        encoding="utf-8",
    )
    git.run(root, "init", "-b", "main")
    with (root / ".git" / "config").open("a", encoding="utf-8") as cfg:
        cfg.write(
            "[user]\n\tname = Test User\n\temail = test@acme.test\n"
            "[commit]\n\tgpgsign = false\n"
        )
    git.commit_all(root, "feat(alpha): release 0.2.0")
    (pkg,) = discover_packages(root)
    assert proved_resolutions(root, pkg) == (DEFAULT_RESOLUTIONS, "")
    assert member_pairs_at(root, "HEAD") == [("acme-alpha", "0.2.0")]
    # Root [release] prove applies cleanly when member has no workshop.toml.
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python", "workflow"]\n\n'
        '[release]\nprove = ["head"]\n',
        encoding="utf-8",
    )
    assert proved_resolutions(root, pkg) == (("head",), "workshop.toml")
    # Enclosing subtree [release] prove overrides root for contractless members.
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python", "workflow"]\n\n'
        '[release]\nprove = ["head"]\n\n'
        '[subtrees."packages".release]\nprove = ["latest"]\n',
        encoding="utf-8",
    )
    assert proved_resolutions(root, pkg) == (("latest",), "workshop.toml")
