"""Lodge lifecycle and environment-entry tests for ``fm ci.e2e``."""

from __future__ import annotations

import getpass
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.lodge as lodge_mod
from livery.footman import Failed
from livery.lodge import _host as lodge_host
from livery.lodge import _proc as lodge_proc
from livery.workshop_e2e import _e2e
from workshop_e2e_rig import Machine, machine_fixture, modes_bind, rig_fixture  # noqa: F401
from workshop_installed import skip_unless_installed

_FAILURES = (BaseException,)


def _registry(port: int) -> str:
    """The forge's own conan registry, for a forge on *port*."""
    return f"http://localhost:{port}/api/packages/{_e2e.E2E_OWNER}/conan"


def _point_the_remote(url: str, cwd: Path) -> None:
    """Point conan's ``workshop`` remote at *url*, as a release does first."""
    from livery.toolroom.tools import conan

    added = conan.opts(cwd=cwd, env=dict(os.environ), nofail=True, recorded=False)(
        "remote", "add", "workshop", url, "--force"
    )
    assert added.code == 0, added.stderr


def _remotes(home: Path, cwd: Path) -> dict[str, str]:
    """The remotes conan lists in *home*, name to URL, read from its JSON."""
    from livery.toolroom.tools import conan

    listed = conan.opts(
        cwd=cwd,
        env={**os.environ, "CONAN_HOME": str(home)},
        nofail=True,
        recorded=False,
    )("remote", "list", "--format=json")
    assert listed.code == 0, listed.stderr
    entries = json.loads(listed.stdout)
    return {str(entry["name"]): str(entry["url"]) for entry in entries}


@pytest.fixture
def pass_environment(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """What entering an environment writes, put back after the test; the task's env."""
    names = (
        "GITEA_URL",
        "GITEA_TOKEN",
        "FORGE_TOKEN",
        "FORGE_ADMIN_TOKEN",
        "CONAN_HOME",
    )
    for name in names:
        monkeypatch.setenv(name, "from-the-job")
    monkeypatch.setattr(_e2e, "CURRENT", _e2e.Current())
    task_env: dict[str, str] = {}
    monkeypatch.setattr("livery.footman.current", lambda: SimpleNamespace(env=task_env))
    return task_env


def test_the_runner_probe_refuses_a_missing_runner_and_a_missing_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import livery.toolroom.tools as tools

    answer = {"code": 1, "stdout": ""}
    seen: list[tuple[str, ...]] = []

    def _opts(**kwargs: object) -> object:
        def _run(*args: str) -> object:
            seen.append(args)
            return SimpleNamespace(code=answer["code"], stdout=answer["stdout"])

        return _run

    monkeypatch.setattr(tools, "docker", SimpleNamespace(opts=_opts))
    with pytest.raises(_FAILURES, match=r"gitlab-runner-1\) is not up"):
        _e2e._require_runner_docker("gitlab")  # pyright: ignore[reportPrivateUsage]
    assert seen[-1][-1] == "livery-lodge-dev-gitlab-runner-1"
    answer.update(code=0, stdout='[{"Destination": "/etc/gitlab-runner"}]')
    with pytest.raises(_FAILURES, match=r"lodge\.up.*--forge=gitlab.*--with-docker"):
        _e2e._require_runner_docker("gitlab")  # pyright: ignore[reportPrivateUsage]
    answer.update(stdout="not json")
    with pytest.raises(_FAILURES, match="has no docker socket"):
        _e2e._require_runner_docker("gitea")  # pyright: ignore[reportPrivateUsage]
    assert seen[-1][-1] == "livery-lodge-dev-act_runner-1"
    answer.update(stdout='[{"Destination": "/var/run/docker.sock", "Type": "bind"}]')
    _e2e._require_runner_docker("gitea")  # pyright: ignore[reportPrivateUsage]


def test_gitlab_enters_docker_mode_without_starting_gitea_host_lodge(
    rig: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("conan")
    task_env: dict[str, str] = {}
    monkeypatch.setattr("livery.footman.current", lambda: SimpleNamespace(env=task_env))
    monkeypatch.setattr(
        _e2e,
        "CURRENT",
        _e2e.Current("e2e", "host", "http://localhost:43210", "tok", "e2e-macos-01"),
    )
    entered = _e2e.enter_environment("e2e", ("conan",), fresh=True, forge="gitlab")
    assert entered.name == "e2e"
    assert (_e2e.CURRENT.name, _e2e.CURRENT.mode, _e2e.CURRENT.url) == (
        "e2e",
        "docker",
        "",
    )
    assert _e2e.CURRENT.label == "ubuntu-latest"
    assert Path(task_env["CONAN_HOME"]) == entered.directory / "conan"


def test_a_host_pass_hands_its_children_the_environments_own_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_e2e, "CURRENT", _e2e.Current())
    monkeypatch.setenv("GITEA_URL", "http://localhost:1")
    monkeypatch.setenv("GITEA_TOKEN", "stale")
    monkeypatch.setenv("FORGE_TOKEN", "github-job-token")
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "github-admin-token")
    target = lodge_mod.Lodge("scratch", tmp_path / "scratch")
    target.write_meta(
        {
            "mode": "host",
            "forge": "gitea",
            "url": "http://localhost:43210",
            "labels": ["scratch-macos-arm-01", "macos"],
        }
    )
    target.write_secrets({"FORGE_TOKEN": "token-abc"})
    _e2e._enter_host(target)  # pyright: ignore[reportPrivateUsage]
    assert (os.environ["GITEA_URL"], os.environ["GITEA_TOKEN"]) == (
        "http://localhost:43210",
        "token-abc",
    )
    assert (os.environ["FORGE_TOKEN"], os.environ["FORGE_ADMIN_TOKEN"]) == (
        "token-abc",
        "token-abc",
    )
    assert (
        _e2e.Current(
            "scratch",
            "host",
            "http://localhost:43210",
            "token-abc",
            "scratch-macos-arm-01",
        )
        == _e2e.CURRENT
    )


@modes_bind
def test_a_fresh_pass_stops_at_a_home_it_may_not_empty_and_changes_nothing(
    rig: Path,
    machine: Machine,
    pass_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ports = iter((47615, 57713))
    monkeypatch.setattr(lodge_host, "free_port", lambda: next(ports))
    first = _e2e.enter_environment("e2e", ())
    held = (
        first.directory / "conan" / "p" / "fmt80a1ffe0392cb" / "s" / "src" / "support"
    )
    held.mkdir(parents=True)
    (held / "build.gradle").write_text("written by root\n")
    held.chmod(0o555)
    try:
        with pytest.raises(Failed) as refused:
            _e2e.enter_environment("e2e", (), fresh=True)
        said = str(refused.value)
        assert f"e2e: {held} belongs to {getpass.getuser()}" in said
        assert "nothing was stopped or removed" in said
        assert f"sudo chown -R {getpass.getuser()} {first.directory}" in said
        assert machine.stopped == []
        assert lodge_mod.lodge("e2e").url == "http://localhost:47615"
    finally:
        held.chmod(0o755)
    second = _e2e.enter_environment("e2e", (), fresh=True)
    assert second.url == "http://localhost:57713"
    assert not held.exists()


def test_a_fresh_pass_finishes_a_removal_an_earlier_one_could_not(
    rig: Path,
    machine: Machine,
    pass_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ports = iter((47615, 57713))
    monkeypatch.setattr(lodge_host, "free_port", lambda: next(ports))
    first = _e2e.enter_environment("e2e", ())
    held = first.directory / "conan" / "p" / "fmt80a1ffe0392cb" / "s" / "build.gradle"
    held.parent.mkdir(parents=True)
    held.write_text("held\n")

    def refusing(path: str) -> None:
        if Path(path) == held:
            raise PermissionError(1, "Operation not permitted", path)
        os.unlink(path)

    monkeypatch.setattr(lodge_proc, "UNLINK", refusing)
    with pytest.raises(Failed, match=r"is not removed whole"):
        _e2e.enter_environment("e2e", (), fresh=True)
    assert held.is_file() and not first.meta_file.exists()
    with pytest.raises(Failed, match=r"holds leftover files"):
        _e2e.enter_environment("e2e", ())
    monkeypatch.setattr(lodge_proc, "UNLINK", os.unlink)
    second = _e2e.enter_environment("e2e", (), fresh=True)
    assert second.url == "http://localhost:57713"
    assert not held.exists()


def test_a_pass_after_another_never_reaches_the_earlier_forge_through_conan(
    rig: Path,
    machine: Machine,
    pass_environment: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    skip_unless_installed("python", "conan")
    ports = iter((47615, 57713))
    monkeypatch.setattr(lodge_host, "free_port", lambda: next(ports))
    job_home = tmp_path / "job-conan"
    monkeypatch.setenv("CONAN_HOME", str(job_home))
    first = _e2e.enter_environment("e2e", ("conan",))
    assert first.url == "http://localhost:47615"
    _point_the_remote(_registry(47615), tmp_path)
    assert "CONAN_HOME" not in (first.runner_dir(1) / "config.yaml").read_text()
    first_home = Path(os.environ["CONAN_HOME"])
    assert _remotes(first_home, tmp_path)["workshop"] == _registry(47615)
    second = _e2e.enter_environment("e2e", ("conan",), fresh=True)
    assert second.url == "http://localhost:57713"
    pass_home = Path(os.environ["CONAN_HOME"])
    assert not [url for url in _remotes(pass_home, tmp_path).values() if "47615" in url]
    _point_the_remote(_registry(57713), tmp_path)
    assert _remotes(pass_home, tmp_path)["workshop"] == _registry(57713)
    assert first_home == pass_home == second.directory / "conan"
    assert Path(pass_environment["CONAN_HOME"]) == second.directory / "conan"
    assert "CONAN_HOME" not in (second.runner_dir(1) / "config.yaml").read_text()
    assert "workshop" not in _remotes(job_home, tmp_path)
    third = _e2e.enter_environment("e2e", ("conan",))
    assert third.url == "http://localhost:57713"
    assert _remotes(third.directory / "conan", tmp_path)["workshop"] == _registry(57713)


def test_a_docker_pass_runs_conan_with_the_docker_environment_s_own_home(
    rig: Path, pass_environment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("conan")
    monkeypatch.setenv("CONAN_HOME", str(rig / "person-conan"))
    docker = lodge_mod.lodge("dev")
    docker.write_meta(
        {"mode": "docker", "forge": "gitea", "url": "http://localhost:3000"}
    )
    entered = _e2e.enter_environment("dev", ("conan",), fresh=True)
    assert entered.directory == docker.directory and docker.meta_file.is_file()
    assert (_e2e.CURRENT.name, _e2e.CURRENT.mode) == ("dev", "docker")
    assert Path(os.environ["CONAN_HOME"]) == docker.directory / "conan"
    assert Path(pass_environment["CONAN_HOME"]) == docker.directory / "conan"


def test_docker_gitlab_lane_uses_host_docker_internal_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker GitLab lodges on ``host.docker.internal`` need no /etc/hosts alias."""
    monkeypatch.setattr(
        _e2e,
        "CURRENT",
        _e2e.Current("gl", "docker", "http://host.docker.internal:62897", "tok"),
    )
    lane = _e2e._lane("gitlab")  # pyright: ignore[reportPrivateUsage]
    assert lane.alias == "http://host.docker.internal:62897"
