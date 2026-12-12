"""The live suites read lodge records, never the ambient env or shared env file."""

from __future__ import annotations

from pathlib import Path

import pytest

from forge_rig import rig_credentials
from livery.forge.testing import lodge_credentials


def _write_lodge(
    envs_dir: Path, name: str, *, forge: str, url: str, token: str
) -> None:
    target = envs_dir / name
    target.mkdir(parents=True, exist_ok=True)
    (target / "lodge.toml").write_text(
        f'name = "{name}"\nforge = "{forge}"\nmode = "host"\nurl = "{url}"\n',
        encoding="utf-8",
    )
    (target / "env").write_text(f"FORGE_TOKEN={token}\n", encoding="utf-8")


def test_the_live_suites_read_lodge_records_not_the_cascade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("FORGE_CONFORMANCE_LODGE", raising=False)
    # The refusal first: without a lodge record there is nothing to drive,
    # whatever the ambient environment names.
    monkeypatch.setenv("GITEA_URL", "http://localhost:64346")
    monkeypatch.setenv("GITEA_TOKEN", "ambient")
    assert rig_credentials("gitea") == {}
    assert rig_credentials() == {}

    envs = tmp_path / "footman" / "lodge" / "envs"
    _write_lodge(
        envs, "dev", forge="gitea", url="http://localhost:51000", token="dev-tok"
    )
    assert rig_credentials("gitea") == {
        "GITEA_URL": "http://localhost:51000",
        "GITEA_TOKEN": "dev-tok",
    }

    # Named conformance lodge takes priority over other lodges.
    _write_lodge(
        envs,
        "conformance",
        forge="gitea",
        url="http://localhost:52000",
        token="conf-tok",
    )
    assert rig_credentials("gitea") == {
        "GITEA_URL": "http://localhost:52000",
        "GITEA_TOKEN": "conf-tok",
    }

    # Explicit FORGE_CONFORMANCE_LODGE selects one lodge (refusing wrong kind).
    monkeypatch.setenv("FORGE_CONFORMANCE_LODGE", "dev")
    assert lodge_credentials("gitea") == {
        "GITEA_URL": "http://localhost:51000",
        "GITEA_TOKEN": "dev-tok",
    }
    assert lodge_credentials("gitlab") == {}

    # GitLab lodges resolve cleanly under GITLAB_URL / GITLAB_TOKEN.
    monkeypatch.delenv("FORGE_CONFORMANCE_LODGE", raising=False)
    _write_lodge(
        envs,
        "conformance-gitlab",
        forge="gitlab",
        url="http://localhost:58929",
        token="gl-tok",
    )
    assert rig_credentials() == {
        "GITEA_URL": "http://localhost:52000",
        "GITEA_TOKEN": "conf-tok",
        "GITLAB_URL": "http://localhost:58929",
        "GITLAB_TOKEN": "gl-tok",
    }
