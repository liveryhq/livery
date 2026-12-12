"""Refusal-first tests for ``fm forge.conformance`` and ``fm forge.fixtures.record``."""

from __future__ import annotations

import io
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

import livery.forge._dev as dev
from livery.footman import Failed

pytestmark = pytest.mark.skipif(
    not dev._FORGE_TESTS.is_dir(),
    reason="forge._dev conformance tasks mount only in a source checkout",
)


def _write_lodge(envs: Path, name: str, *, forge: str, url: str, token: str) -> None:
    target = envs / name
    target.mkdir(parents=True, exist_ok=True)
    (target / "lodge.toml").write_text(
        f'name = "{name}"\nforge = "{forge}"\nmode = "host"\nurl = "{url}"\n',
        encoding="utf-8",
    )
    (target / "env").write_text(f"FORGE_TOKEN={token}\n", encoding="utf-8")


def test_forge_dev_subgroup_is_removed() -> None:
    assert not hasattr(dev, "dev")
    assert hasattr(dev, "conformance")
    assert hasattr(dev, "fixtures_record")


def test_conformance_refuses_unknown_backend() -> None:
    with pytest.raises(Failed, match="unknown backend"):
        dev.conformance(backend="bitbucket")


def test_live_conformance_refuses_missing_or_unreachable_lodge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("FORGE_CONFORMANCE_LODGE", raising=False)

    with pytest.raises(Failed, match=r"lodge\.up --name=conformance --forge=gitea"):
        dev.conformance(backend="gitea", live=True)

    with pytest.raises(
        Failed,
        match=r"lodge\.up --name=conformance-gitlab --forge=gitlab --mode=docker",
    ):
        dev.conformance(backend="gitlab", live=True)

    envs = tmp_path / "footman" / "lodge" / "envs"
    _write_lodge(
        envs,
        "conformance",
        forge="gitea",
        url="http://localhost:59999",
        token="tok-1",
    )

    def _unreachable(*args: Any, **kwargs: Any) -> Any:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", _unreachable)
    with pytest.raises(Failed, match="not answering at http://localhost:59999"):
        dev.conformance(backend="gitea", live=True)

    with pytest.raises(Failed, match="has no gitea record"):
        dev.conformance(backend="gitea", live=True, lodge="nonexistent")


def test_live_conformance_and_record_pass_lodge_env_to_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    envs = tmp_path / "footman" / "lodge" / "envs"
    _write_lodge(
        envs,
        "my-gl",
        forge="gitlab",
        url="http://localhost:58929",
        token="gl-tok",
    )

    def _gitlab_401(url: str, timeout: int = 5) -> Any:
        raise urllib.error.HTTPError(url, 401, "Unauthorized", Message(), io.BytesIO())

    monkeypatch.setattr(urllib.request, "urlopen", _gitlab_401)
    calls: list[tuple[dict[str, str], tuple[str, ...]]] = []

    class _FakePytest:
        def opts(self, *, env: dict[str, str], **_kw: Any) -> Any:
            def _run(*args: str) -> None:
                calls.append((env, args))

            return _run

    import livery.toolroom.tools as tools

    monkeypatch.setattr(tools, "pytest", _FakePytest())
    dev.conformance(backend="gitlab", scenario="branches", live=True, lodge="my-gl")
    assert len(calls) == 1
    env, args = calls[0]
    assert env["FORGE_LIVE"] == "1"
    assert env["LIVERY_PYTEST"] == "1"
    assert env["FORGE_CONFORMANCE_LODGE"] == "my-gl"
    assert "-k" in args and "branches" in args

    dev.fixtures_record(backend="gitlab", lodge="my-gl")
    assert len(calls) == 2
    assert calls[1][0]["FORGE_RECORD"] == "1"
    assert calls[1][0]["FORGE_CONFORMANCE_LODGE"] == "my-gl"


def test_gitea_driver_cleanup_cancels_active_runs_before_delete() -> None:
    from forge_gitea_driver import GiteaConformanceDriver
    from livery.forge.testing import FakeForge

    fake = FakeForge()
    repo = fake.create_repo("livery", "conf-demo-1", private=False)
    fake.push("livery", "conf-demo-1", "main", sha="a" * 40)
    (run,) = repo.checks.runs()
    assert run.status in ("queued", "in_progress")

    order: list[str] = []
    real_cancel = repo.checks.cancel_run
    real_delete = fake.delete_repo

    def _spy_cancel(run: int, *, force: bool = False) -> None:
        order.append(f"cancel:{run}")
        real_cancel(run, force=force)

    def _spy_delete(owner: str, name: str) -> None:
        order.append(f"delete:{owner}/{name}")
        real_delete(owner, name)

    driver = GiteaConformanceDriver.__new__(GiteaConformanceDriver)
    driver._gitea = fake  # type: ignore[assignment]
    driver._created = [("livery", "conf-demo-1")]
    orig_repository = fake.repository

    def _spy_repository(owner: str, name: str) -> Any:
        found = orig_repository(owner, name)
        found.checks.cancel_run = _spy_cancel  # type: ignore[method-assign]
        return found

    fake.repository = _spy_repository  # type: ignore[method-assign]
    fake.delete_repo = _spy_delete  # type: ignore[method-assign]

    driver.cleanup()
    assert order == [f"cancel:{run.id}", "delete:livery/conf-demo-1"]


def test_lodge_envs_dir_matches_footman_data_dir_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``lodge_envs_dir`` uses XDG_DATA_HOME / ~/.local/share even on Windows."""
    from livery.forge.testing import lodge_envs_dir

    xdg = tmp_path / "xdg"
    local_app = tmp_path / "localappdata"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    assert lodge_envs_dir() == xdg / "footman" / "lodge" / "envs"
