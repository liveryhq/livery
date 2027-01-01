"""Unit tests for ``conan`` ``package.detect`` and ``package.identity``."""

from __future__ import annotations

from pathlib import Path

import pytest

from extensions_conan_host import _bind_conan_sdk_host as _bind_conan_sdk_host
from livery.extensions.conan import _answers, _package
from livery.workshop import Package
from livery.workshop._queries import PACKAGE_IDENTITY, answer
from livery.workshop._sdk_host import WorkshopSdkHost
from livery.workshop_sdk import ManifestIdentity


def test_conan_package_detect_and_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "lib"
    pkg_dir.mkdir(parents=True)
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["conan"]\n')
    detect = _answers.package_detect(root)
    assert detect(pkg_dir) is False

    # Syntax errors, non-ConanFile classes, and consumer recipes return None.
    assert _package.recipe_identity_from_text("class Broken(:\n") is None
    assert _package.recipe_identity_from_text("class Helper:\n    pass\n") is None
    assert (
        _package.recipe_identity_from_text(
            "from conan import ConanFile\nclass C(ConanFile):\n    requires = ()\n"
        )
        is None
    )
    assert _package.recipe_identity_from_text(
        "from conan import ConanFile\n"
        "class C(ConanFile):\n"
        '    name = "acme-lib"\n'
        '    version = "0.2.0"\n'
        '    description = "Native lib"\n'
    ) == {"name": "acme-lib", "description": "Native lib", "publish": True}
    assert _package.recipe_identity_from_text('name = "flat"\nversion = "0.1.0"\n') == {
        "name": "flat",
        "description": "",
        "publish": True,
    }

    # Detached missing recipe returns None cleanly.
    detached = Package(
        directory=tmp_path.parent / "detached-other",
        path="packages/other",
        name="",
        depends=(),
    )
    assert _package.recipe_identity(detached) is None

    # Sparse fallback returning None and returning bytes via VFS read_file.
    missing_pkg = Package(
        directory=pkg_dir,
        path="packages/lib",
        name="",
        depends=(),
        extensions=("conan",),
    )
    monkeypatch.setattr(WorkshopSdkHost, "read_file", lambda _self, _rel: None)
    assert _answers.package_identity(missing_pkg) is None  # type: ignore[arg-type]
    monkeypatch.setattr(
        WorkshopSdkHost,
        "read_file",
        lambda _self, _rel: b'name = "sparse"\nversion = "0.3.0"\n',
    )
    assert _answers.package_identity(missing_pkg) == {  # type: ignore[arg-type]
        "name": "sparse",
        "description": "",
        "publish": True,
    }
    assert answer(missing_pkg, PACKAGE_IDENTITY) == ManifestIdentity(
        name="sparse", description="", publish=True
    )

    (pkg_dir / "conanfile.py").write_text(
        'name = "disk"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    assert detect(pkg_dir) is True
    assert _answers.package_identity(missing_pkg) == {  # type: ignore[arg-type]
        "name": "disk",
        "description": "",
        "publish": True,
    }
    assert answer(missing_pkg, PACKAGE_IDENTITY) == ManifestIdentity(
        name="disk", description="", publish=True
    )
