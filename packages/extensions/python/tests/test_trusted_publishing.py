"""Tests for Python/Cargo OIDC trusted publishing and releases-store publishing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from extensions_python_host import (
    _bind_python_sdk_host as _bind_python_sdk_host,
)
from extensions_python_workspace import skip_unless_installed
from livery.extensions.python import _backend
from livery.footman import Failed
from livery.forge.testing import FakeForge
from livery.workshop._ci_generate import generate
from livery.workshop._registries import (
    trusted_publishing_audiences,
)
from livery.workshop_sdk import (
    Package,
    RegistryTarget,
    resolve_registries,
)


def _workspace(tmp_path: Path, toml_text: str) -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True)
    (root / "workshop.toml").write_text(toml_text, encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    return root


def test_python_and_conan_trusted_publishing_wire_oidc_and_refuse_on_gitea(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("conan")
    # Without a token in the environment, connecting to GitHub runs `gh`.
    monkeypatch.setenv("GITHUB_TOKEN", "unused")
    gh_root = _workspace(
        tmp_path / "gh",
        '[workspace]\nextensions = ["python", "conan"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        "[python]\ntrusted-publishing = true\n\n"
        '[[registries.conan]]\nurl = "https://conan.example/"\n'
        'oidc = true\naudience = "conan-remote"\n',
    )
    audiences = trusted_publishing_audiences(gh_root)
    assert {(a.audience, a.reads_as) for a in audiences} == {
        ("pypi", "PYPI_ID_TOKEN"),
        ("conan-remote", "CONAN_ID_TOKEN"),
    }
    py_target = resolve_registries(gh_root, "python")[0]
    assert py_target.oidc is True
    assert py_target.audience == "pypi"

    # GitLab CI renders id_tokens entries for both pypi and conan-remote.
    gl_root = _workspace(
        tmp_path / "gl",
        '[workspace]\nextensions = ["python", "conan"]\n\n'
        '[forge]\nkind = "gitlab"\nowner = "acme"\n\n'
        "[python]\ntrusted-publishing = true\n\n"
        '[[registries.conan]]\nurl = "https://conan.example/"\n'
        'oidc = true\naudience = "conan-remote"\n',
    )
    gl_doc = list(yaml.safe_load_all(generate(gl_root)[".gitlab-ci.yml"]))[-1]
    assert gl_doc["publish"]["id_tokens"] == {
        "PYPI_ID_TOKEN": {"aud": "pypi"},
        "CONAN_ID_TOKEN": {"aud": "conan-remote"},
    }

    # Gitea refuses OIDC trusted publishing for both Python and Conan entries.
    gt_py = _workspace(
        tmp_path / "gt-py",
        '[workspace]\nextensions = ["python"]\n\n'
        '[forge]\nkind = "gitea"\nowner = "acme"\n\n'
        "[python]\ntrusted-publishing = true\n",
    )
    with pytest.raises(Failed, match="OIDC trusted publishing is not supported"):
        trusted_publishing_audiences(gt_py)

    gt_conan = _workspace(
        tmp_path / "gt-conan",
        '[workspace]\nextensions = ["conan"]\n\n'
        '[forge]\nkind = "gitea"\nowner = "acme"\n\n'
        '[[registries.conan]]\nurl = "https://conan.example/"\noidc = true\n',
    )
    with pytest.raises(Failed, match="OIDC trusted publishing is not supported"):
        resolve_registries(gt_conan, "conan")


def test_publish_wheels_oidc_flag_and_releases_store_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "packages" / "demo"
    dist_dir = pkg_dir / "dist"
    dist_dir.mkdir(parents=True)
    whl = dist_dir / "demo-0.1.0-py3-none-any.whl"
    whl.write_bytes(b"wheel-bytes")

    pkg = Package(
        name="demo",
        path="packages/demo",
        directory=pkg_dir,
        depends=(),
        extensions=("python",),
    )

    captured_cmds: list[tuple[str, ...]] = []

    class _Result:
        code = 0
        stdout = ""
        stderr = ""

    class _FakeUv:
        def opts(self, **_kwargs: Any) -> Any:
            def _call(*args: Any) -> _Result:
                captured_cmds.append(tuple(str(a) for a in args))
                return _Result()

            return _call

    import livery.tools as tools

    monkeypatch.setattr(tools, "uv", _FakeUv())
    assert (
        _backend.publish_artifact(
            pkg,
            tmp_path,
            version="0.1.0",
            target=RegistryTarget(
                kind="python",
                url="https://pypi.org/simple",
                publish_url="https://upload.pypi.org/legacy/",
                oidc=True,
                audience="pypi",
            ),
        )
        is True
    )
    assert "--trusted-publishing" in captured_cmds[-1]
    assert "always" in captured_cmds[-1]

    # Plain token target omits --trusted-publishing.
    assert (
        _backend.publish_artifact(
            pkg,
            tmp_path,
            version="0.1.0",
            target=RegistryTarget(
                kind="python",
                url="https://pypi.org/simple",
                publish_url="https://upload.pypi.org/legacy/",
                token="tok-123",
            ),
        )
        is True
    )
    assert "--trusted-publishing" not in captured_cmds[-1]

    # Read-only target skips upload completely.
    assert (
        _backend.publish_artifact(
            pkg,
            tmp_path,
            version="0.1.0",
            target=RegistryTarget(
                kind="python",
                url="https://github.com/other/repo",
                releases=True,
                read_only=True,
                repository="other/repo",
            ),
        )
        is False
    )

    # Releases target attaches dist/* to the forge release and walks past duplicates.
    fake = FakeForge()
    fake.create_repo("acme", "ws", private=False, description="demo")
    fake.create_tag("acme", "ws", "packages/demo/v0.1.0")
    repo = fake.repository("acme", "ws")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: repo
    )
    releases_target = RegistryTarget(
        kind="python",
        url=repo.web_url(),
        releases=True,
    )
    assert (
        _backend.publish_artifact(
            pkg, tmp_path, version="0.1.0", target=releases_target
        )
        is True
    )
    from livery.extensions.python import _answers as py_answers
    from livery.workshop._release_store import RELEASE_MANIFEST_ASSET
    from livery.workshop_sdk import (
        CompositeRegistry,
        ReleaseRegistry,
    )

    release = repo.release.get("packages/demo/v0.1.0")
    assert release is not None
    assert [a.name for a in repo.release.assets("packages/demo/v0.1.0")] == [
        whl.name,
        RELEASE_MANIFEST_ASSET,
    ]

    # Re-running walks past the already-attached asset and manifest.
    assert (
        _backend.publish_artifact(
            pkg, tmp_path, version="0.1.0", target=releases_target
        )
        is False
    )

    # Consumer restore_from_releases verifies the manifest and downloads wheels.
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\ndescription = "demo"\nextensions = ["python"]\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[registries.python]]\nstore = "releases"\n',
        encoding="utf-8",
    )
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge", lambda _r, **_kw: fake
    )
    monkeypatch.setattr("livery.workshop._forge_lane.this_repository", lambda _r: repo)
    restored = _backend.restore_from_releases(
        tmp_path, "demo", "0.1.0", dest=tmp_path / "find-links"
    )
    assert [p.name for p in restored] == [whl.name]
    assert restored[0].read_bytes() == b"wheel-bytes"

    # python._answers.registry returns ReleaseRegistry for releases-only and
    # CompositeRegistry for multi-target python declarations.
    assert isinstance(py_answers.registry(pkg), ReleaseRegistry)
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\ndescription = "demo"\nextensions = ["python"]\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[registries.python]]\nurl = "https://idx.example/simple"\n'
        'publish = "https://idx.example/upload"\n'
        '[[registries.python]]\nstore = "releases"\n',
        encoding="utf-8",
    )
    assert isinstance(py_answers.registry(pkg), CompositeRegistry)

    # Dotfiles (such as uv build's dist/.gitignore) are ignored; empty dist/ refuses.
    whl.unlink()
    (whl.parent / ".gitignore").write_text("*\n", encoding="utf-8")
    with pytest.raises(Failed, match="no distributions"):
        _backend.publish_artifact(
            pkg, tmp_path, version="0.1.0", target=releases_target
        )
