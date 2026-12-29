"""Unit tests for runner, test-route, and wheel-platform filtering under enforced CI."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop._forge_config import CACHE_DIR_ENV, CONFIG_FILE, repo_cache_dir
from livery.workshop._packages import Package, TestRoute
from livery.workshop._runners import (
    effective_package_runners,
    filter_enforced_job_runners,
    package_runs_on_leg,
    platform_runners,
    test_file_runs_on_leg,
    validate_package_test_routes,
)


def _seed_enforced_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    enforced_toml: str,
    committed_ci: str = (
        '[ci]\nrunners = ["linux", "macos", "windows"]\n'
        'optional-runners = ["linux-gpu"]\n'
    ),
) -> Path:
    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    (ws / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = http://localhost:51234/livery/demo.git\n',
        encoding="utf-8",
    )
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\n\n' + committed_ci,
        encoding="utf-8",
    )
    cache_root = tmp_path / "cache"
    monkeypatch.setenv(CACHE_DIR_ENV, str(cache_root))
    cfg_dir = repo_cache_dir("LOCALHOST_51234", "livery")
    cfg_dir.mkdir(parents=True)
    (cfg_dir / CONFIG_FILE).write_text(enforced_toml, encoding="utf-8")
    return ws


def test_filter_enforced_job_runners_without_config_is_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CACHE_DIR_ENV, str(tmp_path / "empty-cache"))
    labels = ("linux", "macos", "windows")
    assert filter_enforced_job_runners(tmp_path, labels) == labels
    assert filter_enforced_job_runners(None, labels) == labels


def test_filter_enforced_job_runners_narrows_to_lodge_platforms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _seed_enforced_workspace(
        tmp_path,
        monkeypatch,
        enforced_toml=(
            "[enforced.ci]\n"
            'runners = ["lodge-macos-arm64-01"]\n'
            "[enforced.ci.platform-runners]\n"
            'macos = "lodge-macos-arm64-01"\n'
        ),
    )
    assert filter_enforced_job_runners(ws, ("linux", "macos", "windows")) == ("macos",)
    assert filter_enforced_job_runners(
        ws, ("ubuntu-latest", "macos-latest", "windows-latest")
    ) == ("macos",)


def test_filter_enforced_job_runners_keeps_multi_os_and_exact_runners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _seed_enforced_workspace(
        tmp_path,
        monkeypatch,
        enforced_toml=(
            "[enforced.ci]\n"
            'runners = ["lodge-linux-arm64-01", "lodge-macos-arm64-01"]\n'
            "[enforced.ci.platform-runners]\n"
            'linux = "lodge-linux-arm64-01"\n'
            'macos = "lodge-macos-arm64-01"\n'
        ),
    )
    assert filter_enforced_job_runners(ws, ("linux", "macos", "windows")) == (
        "linux",
        "macos",
    )


def test_enforced_lodge_runners_accept_and_match_portable_packages_and_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _seed_enforced_workspace(
        tmp_path,
        monkeypatch,
        enforced_toml=(
            "[enforced.ci]\n"
            'runners = ["lodge-macos-arm64-01"]\n'
            "[enforced.ci.platform-runners]\n"
            'macos = "lodge-macos-arm64-01"\n'
        ),
    )
    enforced_contract = {
        "ci": {
            "runners": ["lodge-macos-arm64-01"],
            "platform-runners": {"macos": "lodge-macos-arm64-01"},
        }
    }
    enforced_ci = enforced_contract["ci"]
    mapping = platform_runners(enforced_contract)

    pkg_dir = ws / "packages" / "native"
    pkg_dir.mkdir(parents=True)
    pkg = Package(
        name="demo-native",
        path="packages/native",
        directory=pkg_dir,
        depends=(),
        runners=("linux", "macos"),
        test_routes=(
            TestRoute(paths=("tests/macos/**",), runners=("macos",)),
            TestRoute(paths=("tests/linux/**",), runners=("linux",)),
            TestRoute(paths=("tests/gpu/**",), runners=("linux-gpu",)),
        ),
    )
    assert effective_package_runners(pkg, enforced_ci) == ("linux", "macos")
    validate_package_test_routes(pkg, enforced_ci)

    leg = "check-lodge-macos-arm64-01-3.14"
    assert (
        package_runs_on_leg(pkg, enforced_ci, run=None, leg=leg, runner_mapping=mapping)
        is True
    )
    assert (
        test_file_runs_on_leg(
            pkg,
            "tests/macos/test_metal.py",
            enforced_ci,
            run=None,
            leg=leg,
            runner_mapping=mapping,
        )
        is True
    )
    assert (
        test_file_runs_on_leg(
            pkg,
            "tests/linux/test_cuda.py",
            enforced_ci,
            run=None,
            leg=leg,
            runner_mapping=mapping,
        )
        is False
    )
    assert (
        test_file_runs_on_leg(
            pkg,
            "tests/gpu/test_heavy.py",
            enforced_ci,
            run=None,
            leg=leg,
            runner_mapping=mapping,
        )
        is False
    )

    win_only = Package(
        name="demo-win",
        path="packages/win",
        directory=pkg_dir,
        depends=(),
        runners=("windows",),
    )
    assert (
        package_runs_on_leg(
            win_only, enforced_ci, run=None, leg=leg, runner_mapping=mapping
        )
        is False
    )

    # Genuine typos still fail validation even under enforced CI runners.
    typo_pkg = Package(
        name="demo-typo",
        path="packages/typo",
        directory=pkg_dir,
        depends=(),
        runners=("bogus-os",),
    )
    with pytest.raises(Failed, match="bogus-os"):
        effective_package_runners(typo_pkg, enforced_ci)


def test_release_workflow_filters_wheel_matrix_under_enforced_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Release wheel matrices narrow to enforced lodge runners on Actions hosts."""
    from livery.workshop._ci_generate import _compile_release_workflow
    from livery.workshop._triggers import Job, Trigger

    ws = _seed_enforced_workspace(
        tmp_path,
        monkeypatch,
        enforced_toml=(
            "[enforced.ci]\n"
            'runners = ["lodge-macos-arm64-01"]\n'
            "[enforced.ci.platform-runners]\n"
            'macos = "lodge-macos-arm64-01"\n'
        ),
    )
    wheel_job = Job(
        name="maturin-wheels",
        matrix="runners",
        publishes="wheels",
        paths=("packages/*/dist/*",),
        labels=lambda _root: ("linux", "macos", "windows"),
    )
    release_trig = Trigger(
        name="release",
        workflow="release.yml",
        events=("dispatch",),
        jobs=(wheel_job,),
    )
    facts = {
        "root": ws,
        "default_branch": "main",
        "runners": ["lodge-macos-arm64-01"],
        "runner_labels": {"macos": ("lodge-macos-arm64-01",)},
        "gate_pythons": ["3.14"],
        "job_runners": {("release", "maturin-wheels"): ("linux", "macos", "windows")},
    }
    wf = _compile_release_workflow(
        facts, "fm", release_trig, (release_trig,), host_kind="gitea-actions"
    )
    assert len(wf.jobs) == 1
    matrix = wf.jobs[0].matrix
    assert matrix is not None
    rendered_labels = [dict(row)["runs_on"] for row in matrix.include]
    assert rendered_labels == ["lodge-macos-arm64-01"]
    assert "ubuntu-latest" not in rendered_labels
    assert "windows-latest" not in rendered_labels
