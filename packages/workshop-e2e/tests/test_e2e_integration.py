"""Integration tests for workshop-e2e helpers: loop stack, judge_runs, devenv, sweep."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from livery.forge import Repository
from livery.forge.testing import FakeForge
from livery.workshop import _extensions
from livery.workshop_e2e import _devenv, _e2e, _scale, _sweep

OWNER, NAME = "acme", "thing"
A, B = "a" * 40, "b" * 40
ROOT = Path(__file__).resolve().parents[3]


def _refusal(action: Callable[[], object]) -> str:
    with pytest.raises(BaseException) as caught:
        action()
    return str(caught.value)


def test_the_loop_sweeper_reports_loop_workspace_size(tmp_path: Path) -> None:
    assert _sweep.report_loop(tmp_path / "missing") == []
    home = tmp_path / _sweep.LOOP
    home.mkdir()
    (home / "data.bin").write_bytes(b"x" * 2048)
    lines = _sweep.sweep(
        data_dir=tmp_path,
        config_dir=tmp_path,
        dry_run=False,
        now=datetime.now(UTC),
    )
    assert len(lines) == 1
    assert "loop workspace:" in lines[0]
    assert "ci.e2e" in lines[0]


def test_a_workspace_listing_coverage_without_docs_mounts(tmp_path: Path) -> None:
    import livery.workshop
    from livery.footman import _registry as registry

    if not Path(livery.workshop.__file__).resolve().is_relative_to(ROOT):
        pytest.skip("the plain pass's stack names extensions this checkout installs")
    stack = _e2e.loop_stack()
    assert "coverage" in stack and "docs" not in stack
    listed = "[" + ", ".join(f'"{name}"' for name in stack) + "]"
    (tmp_path / "workshop.toml").write_text(
        f'[workspace]\nname = "demo"\nextensions = {listed}\n',
        encoding="utf-8",
    )
    assert _extensions.dormancy(tmp_path) == {}
    assert _extensions.resolved_targets(tmp_path)["coverage"] == ("python",)
    with registry.capture():
        assert _extensions.mount_extensions(tmp_path) == _extensions.installed_set(
            tmp_path
        )
    assert set(stack) < set(_extensions.installed_set(tmp_path))


def test_the_watcher_fails_a_cancellation_nobody_took_over() -> None:
    fake = FakeForge()
    repo = fake.create_repo(OWNER, NAME, private=False)
    fake.push(OWNER, NAME, "feat/x", sha=A)
    (run,) = repo.checks.runs()
    repo.checks.cancel_run(run.id)
    message = _refusal(lambda: _e2e.judge_runs(repo, repo.checks.runs()))
    assert "red runs on the loop: ci.yml" in message


def test_the_watcher_reports_a_green_twin_and_fails_a_red_one() -> None:
    fake = FakeForge()
    repo = fake.create_repo(OWNER, NAME, private=False)
    fake.push(OWNER, NAME, "feat/x", sha=A)
    fake.push(OWNER, NAME, "feat/x", sha=A)
    older, newer = sorted(repo.checks.runs(), key=lambda run: run.id)
    repo.checks.cancel_run(older.id)
    fake.settle(OWNER, NAME, A)
    lines = _e2e.judge_runs(repo, repo.checks.runs(head_sha=A))
    assert any(
        f"superseded by run {newer.id} for the same head (success)" in line
        for line in lines
    )
    fake.push(OWNER, NAME, "feat/y", sha=B, outcome="failure")
    fake.push(OWNER, NAME, "feat/y", sha=B, outcome="failure")
    first, _second = sorted(repo.checks.runs(head_sha=B), key=lambda run: run.id)
    repo.checks.cancel_run(first.id)
    fake.settle(OWNER, NAME, B)
    assert "red runs on the loop" in _refusal(
        lambda: _e2e.judge_runs(repo, repo.checks.runs(head_sha=B))
    )


def test_the_watcher_fails_when_the_watched_head_moved() -> None:
    fake = FakeForge()
    repo: Repository = fake.create_repo(OWNER, NAME, private=False)
    fake.push(OWNER, NAME, "feat/x", sha=A)
    repo.pr.open("feat/x", "main", "a change")
    (old,) = repo.checks.runs(head_sha=A)
    repo.checks.cancel_run(old.id)
    fake.push(OWNER, NAME, "feat/x", sha=B)
    fake.settle(OWNER, NAME, B)
    message = _refusal(
        lambda: _e2e.judge_runs(repo, repo.checks.runs(head_sha=A), branch="feat/x")
    )
    assert "red runs on the loop" in message


def test_devenv_and_scale_place_declared_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from workshop_extension_fakes import fake_extensions

    declaring = (
        "[extension]\n"
        'description = "cache"\n'
        "api-version = 1\n"
        "[env.ACME_HOME]\n"
        'value = "{place}/acme"\n'
        "always = true\n"
        'doc = "acme cache"\n'
    )
    fake_extensions(tmp_path / "fakes", monkeypatch, cache=declaring)
    place = _devenv.Environment("e2e", "host", tmp_path / "envs" / "e2e")
    assert place.variables(("acme.cache",), {"ACME_HOME": "/person/acme"}) == {
        "ACME_HOME": f"{place.directory}/acme"
    }
    assert place.variables((), {}) == {}

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\nextensions = ["acme.cache"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ACME_HOME", "/person/acme")
    monkeypatch.setenv("VIRTUAL_ENV", "/elsewhere/.venv")
    env = _scale._environment(root)  # pyright: ignore[reportPrivateUsage]
    assert env["ACME_HOME"] == f"{root.parent}/acme"
    assert "VIRTUAL_ENV" not in env


def test_the_loop_s_dev_wheels_hold_conan_cpp_nanobind_and_python() -> None:
    from livery.workshop._composition import closure
    from livery.workshop._extensions import installed_declaration, installed_set
    from workshop_installed import skip_unless_installed

    skip_unless_installed("cmake", "conan", "nanobind", *installed_set(ROOT))
    templates = {member.name: member.template for member in _e2e.LOOP_MEMBERS}
    assert templates["loop-echo"] == "python-library"
    assert templates["loop-cpp"] == "cpp-package"
    assert templates["loop-native"] == "nanobind-module"

    stack = _e2e.loop_stack()
    closed = closure(stack, installed_declaration)
    assert "nanobind" in stack
    assert "cpp" not in stack
    assert {"conan", "cpp", "python", "nanobind"} <= set(closed)

    devs = _e2e.dev_members(ROOT, stack)
    for member_path in (
        "extensions/conan",
        "extensions/cpp",
        "extensions/nanobind",
        "extensions/python",
    ):
        assert member_path in devs


def test_the_loop_probes_its_conan_member_through_conan_s_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The loop's conan member is probed at the conan target, by its exact name."""
    from livery.extensions.conan import _package
    from livery.workshop._registries import RegistryTarget

    remote = "http://gitea:3000/conan"
    asked: list[str] = []
    built: list[str] = []

    class _Conan:
        def __init__(self, target: RegistryTarget, *, root: Path) -> None:
            built.append(f"{target.url} {root.name}")

        def versions(self, name: str) -> tuple[str, ...]:
            asked.append(name)
            return ()

    monkeypatch.setattr(_package, "ConanRegistry", _Conan)
    monkeypatch.setenv("CONAN_REMOTE_URL", remote)
    root = tmp_path / "loop"
    member = root / "packages" / "loop-cpp"
    member.mkdir(parents=True)
    (root / "workshop.toml").write_text("[workspace]\n")
    (member / "workshop.toml").write_text(
        'extensions = ["cmake", "conan"]\nname = "ci_e2e_loop-loop-cpp"\n'
    )
    (member / "conanfile.py").write_text(
        'class L:\n    name = "ci_e2e_loop-loop-cpp"\n    version = "0.1.0"\n'
    )
    served = _e2e._serving_probe(root)  # pyright: ignore[reportPrivateUsage]
    assert served("loop-cpp") == ()
    assert served("loop-cpp") == ()
    assert asked == ["ci_e2e_loop-loop-cpp", "ci_e2e_loop-loop-cpp"]
    assert built == [f"{remote} loop"]
