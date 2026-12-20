"""Tests for the Pages site-hosting destination extension."""

from __future__ import annotations

from pathlib import Path

import pytest

import livery.extensions.pages as pages_pkg
from livery.extensions.pages import (
    DEFAULT_CONCURRENCY_GROUP,
    DEFAULT_ENVIRONMENT,
    DEFAULT_PATH,
    PagesConfig,
    pages_enabled,
    read_pages_config,
)
from livery.footman import Failed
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


def test_public_surface_and_lazy_getattr() -> None:
    for name in pages_pkg.__all__:
        assert hasattr(pages_pkg, name), name
    with pytest.raises(AttributeError, match="no_such_attr"):
        pages_pkg.no_such_attr  # noqa: B018
    assert "PAGES_ACTIONS_PINS" not in pages_pkg.__all__


def test_removed_pages_table_refuses_as_unknown_key(
    tmp_path: Path,
) -> None:
    removed_pages = _write_workspace(
        tmp_path / "removed-pages",
        extra_toml="\n[pages]\nenabled = true\n",
    )
    with pytest.raises(Failed, match="pages"):
        read_pages_config(removed_pages)


def test_read_pages_config_defaults_and_overrides(tmp_path: Path) -> None:
    gh_root = _write_workspace(tmp_path, forge_kind="github")
    assert read_pages_config(gh_root) == PagesConfig(
        enabled=True,
        path=DEFAULT_PATH,
        environment=DEFAULT_ENVIRONMENT,
        concurrency_group=DEFAULT_CONCURRENCY_GROUP,
        ci_host="github-actions",
        supported=True,
    )
    assert pages_enabled(gh_root) is True

    gl_root = _write_workspace(tmp_path, forge_kind="gitlab")
    assert read_pages_config(gl_root).enabled is True
    assert read_pages_config(gl_root).ci_host == "gitlab-ci"

    # Gitea defaults to inactive when no [[destinations.site]] requests pages.
    gt_root = _write_workspace(tmp_path, forge_kind="gitea")
    gt_cfg = read_pages_config(gt_root)
    assert gt_cfg.enabled is False
    assert gt_cfg.supported is False
    assert gt_cfg.ci_host == "gitea-actions"

    # Explicit opt-out via enabled = false or another site provider.
    off_root = _write_workspace(
        tmp_path / "off",
        forge_kind="github",
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\npath = "site"\n'
            'provider = "pages"\nenabled = false\n'
        ),
    )
    assert read_pages_config(off_root).enabled is False

    local_root = _write_workspace(
        tmp_path / "local",
        forge_kind="github",
        extra_toml=(
            '\n[deploy]\nmode = "local"\nlocal-root = "/tmp/deploys"\n'
            '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "pages"\n'
        ),
    )
    assert read_pages_config(local_root).enabled is False

    # Workspace without [ci] table defaults to forge kind's CI host.
    no_ci = tmp_path / "no-ci"
    no_ci.mkdir()
    (no_ci / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["pages"]\n'
        '[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    assert read_pages_config(no_ci).ci_host == "github-actions"

    # Explicit [[destinations.site]] with provider = "pages" & options.
    explicit_pages = _write_workspace(
        tmp_path / "explicit-pages",
        forge_kind="github",
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\npath = "public"\n'
            'provider = "pages"\nenvironment = "custom-pages"\n'
            '[destinations.site.options]\nconcurrency-group = "site-deploy"\n'
        ),
    )
    cfg = read_pages_config(explicit_pages)
    assert cfg.enabled is True
    assert cfg.path == "public"
    assert cfg.environment == "custom-pages"
    assert cfg.concurrency_group == "site-deploy"


def test_gitea_refuses_explicit_pages_requests(tmp_path: Path) -> None:
    root_gitea = _write_workspace(
        tmp_path / "gt-explicit",
        forge_kind="gitea",
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\npath = "site"\n'
            'provider = "pages"\n'
        ),
    )
    with pytest.raises(Failed, match="not supported on CI host 'gitea-actions'"):
        read_pages_config(root_gitea)

    # [ci] host override to gitea-actions on a github repo also refuses.
    root_ci_override = _write_workspace(
        tmp_path / "gh-gitea-ci",
        forge_kind="github",
        ci_extra='host = "gitea-actions"\n',
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\npath = "site"\n'
            'provider = "pages"\n'
        ),
    )
    with pytest.raises(Failed, match="not supported on CI host 'gitea-actions'"):
        read_pages_config(root_ci_override)


def test_pages_extension_declares_host_native_provider_without_legacy_merge_jobs() -> (
    None
):
    """``pages/extension.toml`` declares host-native Pages and no legacy merge jobs."""
    import tomllib

    ext_toml = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "livery"
        / "extensions"
        / "pages"
        / "extension.toml"
    )
    data = tomllib.loads(ext_toml.read_text(encoding="utf-8"))
    provider = data["destinations"]["providers"]["pages"]
    assert provider["kind"] == "site"
    assert provider["host-native"] == "pages"
    assert provider["hosts"] == ["github-actions", "gitlab-ci"]
    assert provider["environment"] == "github-pages"
    assert "ci" not in data


def test_more_than_one_active_pages_target_refuses(tmp_path: Path) -> None:
    """More than one active ``provider = 'pages'`` target refuses cleanly."""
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
        read_pages_config(root_two)

    # Disabling one of the two targets allows resolution cleanly.
    root_one_disabled = _write_workspace(
        tmp_path / "one-disabled-pages",
        forge_kind="github",
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\npath = "site"\n'
            'provider = "pages"\n'
            '[[destinations.site]]\nname = "web"\npath = "dist"\n'
            'provider = "pages"\nenabled = false\n'
        ),
    )
    cfg = read_pages_config(root_one_disabled)
    assert cfg.enabled is True
    assert cfg.path == "site"


def test_pages_status_task_reports_and_refuses_outside_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.footman import _registry as registry

    with registry.capture():
        from livery.extensions.pages._tasks import pages_status

    root = _write_workspace(tmp_path / "status-gh", forge_kind="github")
    monkeypatch.setattr("livery.extensions.pages._tasks.workspace_root", lambda: root)
    pages_status()
    out = capsys.readouterr().out
    assert "Pages destination: enabled" in out
    assert "github-actions" in out
    assert "github-pages" in out

    monkeypatch.setattr("livery.extensions.pages._tasks.workspace_root", lambda: None)
    with pytest.raises(Failed, match="no workspace"):
        pages_status()


def test_pages_stays_enabled_when_other_site_provider_is_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skipped non-pages site targets do not suppress default GitHub/GitLab Pages."""
    from livery.workshop import _destinations as dest_mod
    from livery.workshop._destinations import (
        DestinationProviderSpec,
        register_destination_provider,
    )

    saved = dest_mod.snapshot()
    try:
        register_destination_provider(
            DestinationProviderSpec(
                name="alt-ssh",
                kind="site",
                extension="altssh",
            )
        )
        root = _write_workspace(
            tmp_path / "skipped-alt",
            forge_kind="github",
            extra_toml=(
                "\n[altssh]\nenabled = false\n"
                '[[destinations.site]]\nname = "docs"\npath = "site"\n'
                'provider = "alt-ssh"\n'
            ),
        )
        monkeypatch.setattr(
            "livery.workshop._contract_keys.judge", lambda *_a, **_k: ()
        )
        monkeypatch.setattr(
            "livery.workshop._forge_config.resolve_forge_config", lambda *_a, **_k: None
        )
        assert read_pages_config(root).enabled is True

        # Active non-pages target still suppresses Pages.
        active_root = _write_workspace(
            tmp_path / "active-alt",
            forge_kind="github",
            extra_toml=(
                '\n[[destinations.site]]\nname = "docs"\npath = "site"\n'
                'provider = "alt-ssh"\n'
            ),
        )
        assert read_pages_config(active_root).enabled is False
    finally:
        dest_mod.restore(saved)
