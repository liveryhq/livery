"""Tests for the zero-LOC Pages site-hosting destination extension."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop import load_contract
from livery.workshop._deploy_tasks import deploy_status
from livery.workshop._destinations import resolve_destinations
from livery.workshop.testing import CLAUSES, Clause, Subject


def _mount(root: Path) -> None:
    """Mount *root*'s extensions under an isolated footman registry capture."""
    from livery.footman import _registry as registry
    from livery.workshop._extensions import mount_extensions

    with registry.capture():
        mount_extensions(root)


def _write_workspace(
    tmp_path: Path,
    *,
    forge_kind: str = "github",
    extra_toml: str = "",
    ci_extra: str = "",
    extensions: tuple[str, ...] = ("pages",),
) -> Path:
    root = tmp_path / f"ws-{forge_kind}"
    root.mkdir(parents=True)
    ext_list = ", ".join(f'"{name}"' for name in extensions)
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        f"extensions = [{ext_list}]\n\n"
        f'[forge]\nkind = "{forge_kind}"\nowner = "acme"\n\n'
        f'[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n{ci_extra}'
        f"{extra_toml}",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    return root


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_pages_extension_conformance(clause: Clause, tmp_path: Path) -> None:
    root = _write_workspace(
        tmp_path / "conf", forge_kind="github", extensions=("pages",)
    )
    _mount(root)
    subject = Subject("livery.extensions.pages", steps=())
    assert clause.judge(subject) == []


def test_removed_pages_table_refuses_as_unknown_key(tmp_path: Path) -> None:
    removed_pages = _write_workspace(
        tmp_path / "removed-pages",
        extra_toml="\n[pages]\nenabled = true\n",
    )
    with pytest.raises(Failed, match="pages"):
        load_contract(removed_pages / "workshop.toml")


def test_pages_destination_resolution_and_deploy_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    explicit_pages = _write_workspace(
        tmp_path / "explicit-pages",
        forge_kind="github",
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\npath = "public"\n'
            'provider = "pages"\nenvironment = "custom-pages"\n'
            '[destinations.site.options]\nconcurrency-group = "site-deploy"\n'
        ),
    )
    (target,) = resolve_destinations(explicit_pages, kind="site")
    assert target.mode == "normal"
    assert target.effective_provider == "pages"
    assert target.provider_spec is not None
    assert target.provider_spec.host_native == "pages"
    assert target.path == "public"
    assert target.environment == "custom-pages"
    assert target.options["concurrency-group"] == "site-deploy"

    monkeypatch.chdir(explicit_pages)
    deploy_status(provider="pages")
    out = capsys.readouterr().out
    assert "Deploy policy: mode=normal (CI host: github-actions)" in out
    assert "site/docs: normal via pages (path: public)" in out
    assert "[env: custom-pages]" in out
    assert "[host-native: pages]" in out

    # Disabled destination resolves to skipped.
    off_root = _write_workspace(
        tmp_path / "off",
        forge_kind="github",
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\npath = "site"\n'
            'provider = "pages"\nenabled = false\n'
        ),
    )
    (off_target,) = resolve_destinations(off_root, kind="site")
    assert off_target.mode == "skipped"


def test_gitea_and_duplicate_pages_targets_refuse(tmp_path: Path) -> None:
    root_gitea = _write_workspace(
        tmp_path / "gt-explicit",
        forge_kind="gitea",
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\npath = "site"\n'
            'provider = "pages"\n'
        ),
    )
    with pytest.raises(Failed, match="not supported on CI host 'gitea-actions'"):
        resolve_destinations(root_gitea, kind="site")

    root_two = _write_workspace(
        tmp_path / "two-pages",
        forge_kind="github",
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\npath = "site"\n'
            'provider = "pages"\n'
            '[[destinations.site]]\nname = "web"\npath = "dist"\n'
            'provider = "pages"\n'
        ),
    )
    with pytest.raises(
        Failed,
        match=r"multiple active destinations resolve to host-native 'pages'.*docs, web",
    ):
        resolve_destinations(root_two, kind="site")


def test_pages_extension_declares_host_native_provider_with_zero_python_files() -> None:
    pkg_root = Path(__file__).resolve().parents[1]
    ext_toml = pkg_root / "src" / "livery" / "extensions" / "pages" / "extension.toml"
    data = tomllib.loads(ext_toml.read_text(encoding="utf-8"))
    provider = data["destinations"]["providers"]["pages"]
    assert provider["kind"] == "site"
    assert provider["host-native"] == "pages"
    assert provider["hosts"] == ["github-actions", "gitlab-ci"]
    assert provider["environment"] == "github-pages"
    assert "plugin" not in data["extension"]
    assert list((pkg_root / "src").rglob("*.py")) == []
