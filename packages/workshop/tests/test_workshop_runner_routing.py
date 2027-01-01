"""Tests for portable runner-tier routing, optional runners, and per-package runners."""

from __future__ import annotations

import dataclasses
import zlib
from pathlib import Path
from typing import Any

import pytest
import yaml

from livery import git
from livery.ci import backend as ci_host
from livery.footman import Failed
from livery.git.testing import counting_spawns
from livery.workshop import (
    _ci_generate,
    _forge_config,
    _governance,
    _packages,
    _plan,
    _proved,
    _quality,
    _steps,
    _triggers,
    discover_packages,
    optional_runners,
    state_store,
)
from livery.workshop._ci_context import run_context
from livery.workshop._phases import PhaseContext
from livery.workshop._runners import (
    DEFAULT_PLATFORM_RUNNERS,
    RUNNER_VARIABLE,
    effective_package_runners,
    filter_packages_for_leg,
    package_runs_on_leg,
    platform_runners,
    resolve_runner_labels,
    suite_runs_on_leg,
)
from livery.workshop._steps import PACKAGE, StepRecord, register_step
from livery.workshop_sdk import RunContext, runner_of_leg
from workshop_plans import legs_of
from workshop_seeds import process_seed


def _build_repo(
    base: Path,
    *,
    root_ci: str = (
        'runners = ["linux", "windows", "macos"]\n'
        'optional-runners = ["linux-gpu"]\n'
        'python-versions = ["3.14"]\n'
        "[ci.platform-runners]\n"
        'linux-gpu = ["self-hosted", "linux", "gpu"]\n'
    ),
    packages: dict[str, str] | None = None,
    with_ws_tests: bool = True,
    with_owners: bool = False,
) -> None:
    bare = base / "origin.git"
    bare.mkdir()
    git.run(bare, "init", "--bare", "-b", "main")

    work = base / "work"
    work.mkdir()
    git.run(work, "init", "-b", "main")
    git.run(work, "config", "user.name", "Test User")
    git.run(work, "config", "user.email", "test@example.com")
    git.run(work, "config", "commit.gpgsign", "false")
    git.run(work, "remote", "add", "origin", str(bare))

    owners_block = ""
    if with_owners:
        owners_block = (
            '\n[forge]\nkind = "github"\nowner = "acme"\n'
            '\n[owners]\nusers = ["alice"]\n'
        )
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n'
        f"{owners_block}\n[ci]\n{root_ci}",
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )

    pkg_specs = (
        {
            "core": "",
            "cuda": '[ci]\nrunners = ["linux-gpu", "windows", "macos"]\n',
            "coreml": '[ci]\nrunners = ["macos"]\n',
        }
        if packages is None
        else packages
    )
    for name, extra_toml in pkg_specs.items():
        pkg = work / "packages" / name
        (pkg / "src").mkdir(parents=True)
        (pkg / "tests").mkdir(parents=True)
        (pkg / "workshop.toml").write_text(
            f'name = "demo-{name}"\n{extra_toml}',
            encoding="utf-8",
        )
        (pkg / "pyproject.toml").write_text(
            f'[project]\nname = "demo-{name}"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        (pkg / "src" / f"{name}.py").write_text(f"VAL = {name!r}\n", encoding="utf-8")
        (pkg / "tests" / f"test_{name}.py").write_text(
            f"def test_{name}() -> None:\n    assert True\n", encoding="utf-8"
        )

    if with_ws_tests:
        ws = work / "tests"
        ws.mkdir()
        (ws / "test_ws.py").write_text(
            "def test_ws() -> None:\n    assert True\n", encoding="utf-8"
        )

    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")


def _init_repo(tmp_path: Path, **options: Any) -> tuple[Path, git.StateStore]:
    """The workspace `_build_repo` makes with *options*, copied for this test."""
    process_seed(
        f"runner-routing-rig-{zlib.crc32(repr(options).encode()):08x}",
        lambda base: _build_repo(base, **options),
        tmp_path,
    )
    work = tmp_path / "work"
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


# --- Refusals first ----------------------------------------------------------


def test_platform_runners_refuses_invalid_entries() -> None:
    """Invalid [ci.platform-runners] shapes, empty values, and whitespace refuse."""
    with pytest.raises(Failed, match=r"\[ci\.platform-runners\]"):
        platform_runners({"ci": {"platform-runners": "not-a-table"}})
    with pytest.raises(Failed, match="invalid runner label"):
        platform_runners({"ci": {"platform-runners": {"linux": ""}}})
    with pytest.raises(Failed, match="invalid runner label"):
        platform_runners({"ci": {"platform-runners": {"linux": "ubuntu latest"}}})
    with pytest.raises(Failed, match="invalid runner label"):
        platform_runners({"ci": {"platform-runners": {"linux": "ubuntu\nlatest"}}})
    with pytest.raises(Failed, match="must not be empty"):
        platform_runners({"ci": {"platform-runners": {"linux-gpu": []}}})
    with pytest.raises(Failed, match="must be a non-empty string"):
        platform_runners({"ci": {"platform-runners": {"linux-gpu": [123]}}})
    with pytest.raises(Failed, match="must be a non-empty string or non-empty list"):
        platform_runners({"ci": {"platform-runners": {"linux-gpu": 42}}})


def test_optional_runners_refuses_duplicates_and_overlap_with_default() -> None:
    """[ci] optional-runners refuses non-lists, bad labels, duplicates, and overlap."""
    with pytest.raises(Failed, match="must be a list"):
        optional_runners({"runners": ["linux"], "optional-runners": "linux-gpu"})
    with pytest.raises(Failed, match="invalid runner label"):
        optional_runners({"runners": ["linux"], "optional-runners": ["linux gpu"]})
    with pytest.raises(Failed, match="more than once"):
        optional_runners(
            {"runners": ["linux"], "optional-runners": ["linux-gpu", "linux-gpu"]}
        )
    with pytest.raises(Failed, match="already listed in \\[ci\\] runners"):
        optional_runners({"runners": ["linux"], "optional-runners": ["linux"]})


def test_package_runners_refuses_empty_invalid_and_undeclared(tmp_path: Path) -> None:
    """Per-package [ci] runners refuses empty/bad values and undeclared runners."""
    work, _store = _init_repo(
        tmp_path,
        root_ci='runners = ["linux", "macos"]\noptional-runners = ["linux-gpu"]\n',
        packages={"rogue": '[ci]\nrunners = ["rogue-secret-runner"]\n'},
    )
    pkgs = discover_packages(work)
    root_ci = {"runners": ["linux", "macos"], "optional-runners": ["linux-gpu"]}
    with pytest.raises(
        Failed,
        match=(
            r"packages/rogue: \[ci\] runners names rogue-secret-runner,"
            r" which is not declared in root \[ci\] runners"
        ),
    ):
        effective_package_runners(pkgs[0], root_ci)

    # graph_problems also reports undeclared package runners cleanly.
    problems = _packages.graph_problems(work, pkgs)
    assert any("rogue-secret-runner" in line for line in problems)

    # Empty list and duplicate entries refuse at package discovery time.
    (work / "packages/rogue/workshop.toml").write_text(
        'name = "demo-rogue"\n[ci]\nrunners = []\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must be a non-empty list"):
        discover_packages(work)

    (work / "packages/rogue/workshop.toml").write_text(
        'name = "demo-rogue"\n[ci]\nrunners = ["linux", "linux"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="more than once"):
        discover_packages(work)

    (work / "packages/rogue/workshop.toml").write_text(
        'name = "demo-rogue"\n[ci]\nrunners = ["bad name"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid runner name"):
        discover_packages(work)


def test_shards_accept_optional_runners_and_refuse_unknown(tmp_path: Path) -> None:
    """[ci] shards allows optional-runners and refuses unknown."""
    work, _store = _init_repo(
        tmp_path,
        root_ci=(
            'runners = ["linux", "macos"]\n'
            'optional-runners = ["linux-gpu"]\n'
            'python-versions = ["3.14"]\n'
            "[ci.shards]\n"
            "linux = 2\n"
            "linux-gpu = 2\n"
        ),
        packages={"cuda": '[ci]\nrunners = ["linux-gpu"]\n'},
    )
    assert _triggers.check_shards(work) == [
        "test-linux-3.14-1of2",
        "test-linux-3.14-2of2",
        "test-macos-3.14",
    ]
    assert _triggers.optional_check_legs(work) == ["test-linux-gpu-3.14"]

    # Unknown runner still refuses clearly.
    (work / "workshop.toml").write_text(
        "[workspace]\nname = 'demo'\nextensions = []\n"
        '[ci]\nrunners = ["linux"]\noptional-runners = ["linux-gpu"]\n'
        "shards = { unknown = 2 }\n",
        encoding="utf-8",
    )
    with pytest.raises(Failed, match=r"\[ci\] shards names unknown"):
        _triggers.check_shards(work)


# --- Defaults, resolution, leg parsing, and workshop-config ------------------


def test_defaults_resolution_and_leg_parsing() -> None:
    """Built-in platform defaults, label resolution, and hyphenated leg parsing work."""
    assert DEFAULT_PLATFORM_RUNNERS == {
        "linux": ("ubuntu-latest",),
        "macos": ("macos-latest",),
        "windows": ("windows-latest",),
    }
    mapping = platform_runners(
        {
            "ci": {
                "platform-runners": {
                    "linux": "ubuntu-24.04",
                    "linux-gpu": ["self-hosted", "linux", "gpu"],
                }
            }
        }
    )
    assert resolve_runner_labels("linux", mapping) == ("ubuntu-24.04",)
    assert resolve_runner_labels("macos", mapping) == ("macos-latest",)
    assert resolve_runner_labels("linux-gpu", mapping) == (
        "self-hosted",
        "linux",
        "gpu",
    )
    assert resolve_runner_labels("custom-literal", mapping) == ("custom-literal",)

    assert runner_of_leg("test-linux-3.14") == "linux"
    assert runner_of_leg("test-linux-gpu-3.14") == "linux-gpu"
    assert runner_of_leg("test-linux-gpu-3.14-1of2") == "linux-gpu"
    assert runner_of_leg("test-ubuntu-latest-3.14t-2of4") == "ubuntu-latest"
    assert (
        runner_of_leg(
            "check-my-custom-v2-3.14-1of3",
            ("my-custom-v2", "linux"),
        )
        == "my-custom-v2"
    )
    assert runner_of_leg("suite-linux-gpu-3.14") == "linux-gpu"
    assert runner_of_leg("gate") == ""
    assert runner_of_leg("") == ""

    plat = _proved.current_platform("test-linux-gpu-3.14-1of2", environ={})
    assert plat.os == "linux-gpu"
    assert plat.os_family == "linux"


def test_workshop_config_defaults_and_enforced_platform_runners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """workshop-config [defaults] and [enforced] remap [ci.platform-runners]."""
    cache_dir = tmp_path / "wc-cache"
    monkeypatch.setenv(_forge_config.CACHE_DIR_ENV, str(cache_dir))

    work, _store = _init_repo(
        tmp_path,
        root_ci=(
            'runners = ["linux", "macos"]\n'
            'optional-runners = ["linux-gpu"]\n'
            'python-versions = ["3.14"]\n'
            "[ci.platform-runners]\n"
            'linux-gpu = ["repo-gpu"]\n'
        ),
        packages={"cuda": '[ci]\nrunners = ["linux-gpu"]\n'},
    )
    git.run(
        work, "remote", "set-url", "origin", "https://gitea.example.com/acme/demo.git"
    )

    wc_repo = cache_dir / "GITEA_EXAMPLE_COM" / "acme" / "workshop-config"
    wc_repo.mkdir(parents=True)
    (wc_repo / "config.toml").write_text(
        "[defaults.ci.platform-runners]\n"
        'linux = ["org-default", "linux"]\n'
        'linux-gpu = ["org-default-gpu"]\n'
        "\n"
        "[enforced.ci.platform-runners]\n"
        'macos = "org-enforced-mac"\n',
        encoding="utf-8",
    )

    from livery.workshop._contract import load_contract

    merged = load_contract(work / "workshop.toml")
    resolved = platform_runners(merged)
    # [defaults] supplies linux; repo wins for linux-gpu; [enforced] wins for macos.
    assert resolved["linux"] == ("org-default", "linux")
    assert resolved["linux-gpu"] == ("repo-gpu",)
    assert resolved["macos"] == ("org-enforced-mac",)

    # Rendered workflow reflects all three layers cleanly.
    facts = _ci_generate._facts(work)
    assert facts["runner_labels"]["linux"] == ("org-default", "linux")
    assert facts["runner_labels"]["linux-gpu"] == ("repo-gpu",)
    assert facts["runner_labels"]["macos"] == ("org-enforced-mac",)
    spec = _ci_generate.build_pipeline_spec(
        facts, "fm", _triggers.emitted_triggers(work), host_kind="github-actions"
    )
    wf = yaml.safe_load(
        ci_host("github-actions").render(spec)[".github/workflows/ci.yml"]
    )
    assert wf["jobs"]["gate"]["runs-on"] == ["org-default", "linux"]
    assert wf["jobs"]["legs"]["runs-on"] == "${{ matrix.runs_on }}"


# --- Dynamic ci.legs optional runner spawning & omission ---------------------


def _where(matrix: dict[str, Any]) -> list[tuple[Any, Any, Any]]:
    """The runner, its labels and the interpreter of each test leg."""
    return [(e["os"], e["runs_on"], e["python"]) for e in legs_of(matrix, "test")]


def test_plan_ci_omits_idle_optional_runner_and_spawns_when_affected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ci.legs omits linux-gpu on CPU-only PRs and spawns it when cuda pkg changes."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python")
    work, store = _init_repo(
        tmp_path,
        root_ci=(
            'runners = ["linux", "windows", "macos"]\n'
            'optional-runners = ["linux-gpu"]\n'
            'python-versions = ["3.14"]\n'
            "[ci.platform-runners]\n"
            'linux-gpu = ["self-hosted", "linux", "gpu"]\n'
        ),
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)

    # Branch 1: CPU-only PR editing packages/core -> linux-gpu MUST stay idle.
    git.run(work, "checkout", "-b", "feat/cpu-only")
    (work / "packages/core/src/core.py").write_text(
        "VAL = 'changed'\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "cpu change")
    pr_cpu = RunContext(
        "github",
        "101",
        "pull_request",
        "refs/pull/1/merge",
        git.head_sha(work),
        base_ref="main",
        head_ref="feat/cpu-only",
    )
    matrix_cpu, planned_cpu = _plan.plan_ci(work, run=pr_cpu, store=store)
    out_cpu = capsys.readouterr().out
    assert "test-linux-gpu-3.14" not in planned_cpu
    assert "omitted" in out_cpu
    assert _where(matrix_cpu) == [
        ("linux", "ubuntu-latest", "3.14"),
        ("windows", "windows-latest", "3.14"),
        ("macos", "macos-latest", "3.14"),
    ]

    # Branch 2: PR editing packages/cuda -> linux-gpu MUST spawn with runs_on list!
    git.run(work, "checkout", "main")
    git.run(work, "checkout", "-b", "feat/gpu-edit")
    (work / "packages/cuda/src/cuda.py").write_text("VAL = 'gpu'\n", encoding="utf-8")
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "gpu change")
    pr_gpu = RunContext(
        "github",
        "102",
        "pull_request",
        "refs/pull/2/merge",
        git.head_sha(work),
        base_ref="main",
        head_ref="feat/gpu-edit",
    )
    # The optional leg, the other legs and the base legs are all planned
    # from one listing of the files, one diff and one listing of the remote.
    with counting_spawns() as spawned:
        matrix_gpu, planned_gpu = _plan.plan_ci(work, run=pr_gpu, store=store)
    asked = [spawned[f"git {verb}"] for verb in ("ls-files", "status", "ls-remote")]
    assert asked == [1, 1, 1], spawned
    assert "test-linux-gpu-3.14" in planned_gpu
    assert _where(matrix_gpu) == [
        ("linux", "ubuntu-latest", "3.14"),
        ("windows", "windows-latest", "3.14"),
        ("macos", "macos-latest", "3.14"),
        ("linux-gpu", ["self-hosted", "linux", "gpu"], "3.14"),
    ]

    # Once all units of packages/cuda are proved green on test-linux-gpu-3.14,
    # even a subsequent run omits linux-gpu.
    monkeypatch.setattr(_steps, "_STEPS", {})
    pkg_step = StepRecord(
        "lint-gpu", "lint", lambda _ctx: None, scope=PACKAGE, extensions=("python",)
    )
    register_step(pkg_step)
    pkgs = discover_packages(work)
    cuda_pkg = next(p for p in pkgs if p.path == "packages/cuda")
    ctx = PhaseContext(root=work, packages=pkgs, subset=(cuda_pkg,))
    fp_cache = _proved.FingerprintContext.for_root(work, pkgs)
    fp = _proved.step_fingerprint(pkg_step, ctx, "packages/cuda", cache=fp_cache)
    plat = _proved.Platform(os="linux-gpu", image="self", python="3.14.6")
    obs = _proved.Observation(
        step=pkg_step.name,
        target="packages/cuda",
        verdict=_proved.GREEN,
        fingerprint=fp,
        platform=plat,
        run="102",
        sha=git.head_sha(work),
        branch="feat/gpu-edit",
    )
    assert (
        _proved.write_observations(
            work,
            [obs],
            base=git.slug("feat/gpu-edit"),
            leg=git.slug("test-linux-gpu-3.14"),
            store=store,
        )
        == ""
    )
    matrix_proved, planned_proved = _plan.plan_ci(work, run=pr_gpu, store=store)
    assert "test-linux-gpu-3.14" not in planned_proved
    assert [entry["os"] for entry in matrix_proved["include"]] == [
        "linux",
        "windows",
        "macos",
    ]

    # Manual workflow_dispatch always includes linux-gpu even when proved.
    dispatch_run = RunContext(
        "github", "103", "workflow_dispatch", "refs/heads/main", git.head_sha(work)
    )
    matrix_disp, planned_disp = _plan.plan_ci(work, run=dispatch_run, store=store)
    assert "test-linux-gpu-3.14" in planned_disp
    assert "linux-gpu" in [entry["os"] for entry in matrix_disp["include"]]


def test_plan_ci_omits_untargeted_optional_runner_and_respects_degrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unused optional runner is omitted; degraded optional runner skips on PR."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python")
    work, store = _init_repo(
        tmp_path,
        root_ci=(
            'runners = ["linux"]\n'
            'optional-runners = ["linux-gpu", "macos-coreml"]\n'
            'python-versions = ["3.14"]\n'
        ),
        packages={"cuda": '[ci]\nrunners = ["linux-gpu"]\n'},
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setenv("LIVERY_SKIP_RUNNERS", "linux-gpu@2099-01-01T00:00:00Z")
    pr_run = RunContext(
        "github",
        "201",
        "pull_request",
        "refs/pull/9/merge",
        git.head_sha(work),
        base_ref="",
        head_ref="feat/x",
    )
    _matrix, planned = _plan.plan_ci(work, run=pr_run, store=store)
    assert planned == {"test-linux-3.14": 1}


# --- Per-leg and local OS-family filtering -----------------------------------


def test_per_leg_and_local_os_family_package_filtering(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CI filters strictly by logical runner; local filters by OS family with notice."""
    work, _store = _init_repo(
        tmp_path,
        root_ci=(
            'runners = ["linux", "windows", "macos"]\n'
            'optional-runners = ["linux-gpu", "fpga-box", "mystery-box"]\n'
            'python-versions = ["3.14"]\n'
            "[ci.platform-runners]\n"
            'linux-gpu = ["self-hosted", "linux", "gpu"]\n'
            'fpga-box = ["self-hosted", "linux", "fpga"]\n'
        ),
        packages={
            "core": "",
            "cuda": '[ci]\nrunners = ["linux-gpu", "windows", "macos"]\n',
            "coreml": '[ci]\nrunners = ["macos"]\n',
            "fpga": '[ci]\nrunners = ["fpga-box"]\n',
            "mystery": '[ci]\nrunners = ["mystery-box"]\n',
        },
    )
    pkgs = discover_packages(work)

    # CI test-linux-3.14: runs core alone (cuda moved to linux-gpu; coreml macos-only).
    ci_linux = RunContext(
        "github", "1", "pull_request", "refs/pull/1/merge", leg="test-linux-3.14"
    )
    assert [p.path for p in filter_packages_for_leg(work, pkgs, run=ci_linux)] == [
        "packages/core"
    ]
    assert suite_runs_on_leg(work, run=ci_linux) is True

    # CI test-linux-gpu-3.14-1of2 (sharded hyphenated runner): runs cuda alone.
    ci_gpu = RunContext(
        "github",
        "1",
        "pull_request",
        "refs/pull/1/merge",
        leg="test-linux-gpu-3.14-1of2",
    )
    assert [p.path for p in filter_packages_for_leg(work, pkgs, run=ci_gpu)] == [
        "packages/cuda"
    ]
    assert suite_runs_on_leg(work, run=ci_gpu) is False

    # CI test-macos-3.14: runs core, coreml, and cuda!
    ci_mac = RunContext(
        "github", "1", "pull_request", "refs/pull/1/merge", leg="test-macos-3.14"
    )
    assert [p.path for p in filter_packages_for_leg(work, pkgs, run=ci_mac)] == [
        "packages/core",
        "packages/coreml",
        "packages/cuda",
    ]

    # Local Linux: core, cuda, fpga (mapped -> linux), mystery; skips coreml.
    kept_local_linux = filter_packages_for_leg(
        work, pkgs, run=None, local_os="linux", announce=True
    )
    out = capsys.readouterr().out
    assert [p.path for p in kept_local_linux] == [
        "packages/core",
        "packages/cuda",
        "packages/fpga",
        "packages/mystery",
    ]
    assert "skip: packages/coreml (requires macos; host is linux)" in out

    # Local macOS: skips fpga (linux-only), runs core, coreml, cuda, mystery!
    kept_local_mac = filter_packages_for_leg(
        work, pkgs, run=None, local_os="darwin", announce=True
    )
    out_mac = capsys.readouterr().out
    assert [p.path for p in kept_local_mac] == [
        "packages/core",
        "packages/coreml",
        "packages/cuda",
        "packages/mystery",
    ]
    assert "skip: packages/fpga (requires linux; host is macos)" in out_mac

    # Local Windows: skips coreml and fpga, runs core, cuda, mystery!
    kept_local_win = filter_packages_for_leg(work, pkgs, run=None, local_os="win32")
    assert [p.path for p in kept_local_win] == [
        "packages/core",
        "packages/cuda",
        "packages/mystery",
    ]

    # Direct package_runs_on_leg check with non-matrix CI leg (empty leg -> True).
    ci_gate = RunContext("github", "1", "pull_request", "refs/pull/1/merge", leg="gate")
    assert package_runs_on_leg(pkgs[0], {"runners": ["linux"]}, run=ci_gate) is True


def test_context_and_scoped_suite_respect_ci_leg_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_quality._context and _steps.scoped_suite scope packages and tests/ per leg."""
    work, _store = _init_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: work)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("WORKSHOP_LEG", "test-linux-gpu-3.14-1of2")

    ctx = _quality._context()
    assert [p.path for p in ctx.packages] == [
        "packages/core",
        "packages/coreml",
        "packages/cuda",
    ]
    assert [p.path for p in ctx.judged] == ["packages/cuda"]
    assert suite_runs_on_leg(work, run=run_context()) is False

    # On default runner test-linux-3.14, tests/ stays while cuda/coreml drop.
    monkeypatch.setenv("WORKSHOP_LEG", "test-linux-3.14")
    ctx_linux = _quality._context()
    assert [p.path for p in ctx_linux.judged] == ["packages/core", "tests"]


def test_run_point_exports_fm_ci_runner_and_runner_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_trigger exports FM_CI_RUNNER and [ci.runner-env.<logical>] to entries."""
    work, _store = _init_repo(
        tmp_path,
        root_ci=(
            'runners = ["linux"]\n'
            'optional-runners = ["linux-gpu"]\n'
            'python-versions = ["3.14"]\n'
            "timing = false\n"
            "[ci.runner-env.linux-gpu]\n"
            'CUDA_VISIBLE_DEVICES = "0"\n'
        ),
        packages={"cuda": '[ci]\nrunners = ["linux-gpu"]\n'},
    )
    seen_env: list[dict[str, str]] = []

    def fake_spawn(argv: list[str], env: dict[str, str]) -> int:
        del argv
        seen_env.append(dict(env))
        return 0

    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    _triggers.run_trigger(
        work,
        "pull-request",
        "test",
        os_label="linux-gpu",
        python="3.14",
        spawn=fake_spawn,
    )
    assert seen_env
    assert seen_env[0][RUNNER_VARIABLE] == "linux-gpu"
    assert seen_env[0]["CUDA_VISIBLE_DEVICES"] == "0"


# --- CODEOWNERS governance protection ----------------------------------------


def test_codeowners_protects_packages_declaring_ci_runners(tmp_path: Path) -> None:
    """Per-package [ci] runners project into guarded .workshop-governance.toml."""
    import tomllib

    from livery.workshop._templates import apply_generated, project_drift

    work, _store = _init_repo(tmp_path, with_owners=True)
    priv = _governance.privileged_paths(work)
    assert f"/{_governance.GOVERNANCE_MANIFEST}" in priv
    assert not any(
        p.startswith("/packages/") and p.endswith("/workshop.toml") for p in priv
    )

    co = _governance.codeowners_file(work)
    assert co is not None
    assert f"/{_governance.GOVERNANCE_MANIFEST} @alice" in co.content
    assert "/packages/cuda/workshop.toml" not in co.content
    assert "/packages/coreml/workshop.toml" not in co.content
    assert "/packages/core/workshop.toml" not in co.content

    manifest = _governance.governance_manifest_file(work)
    assert manifest is not None
    parsed = tomllib.loads(manifest)
    assert parsed["package-ci"] == {
        "packages/coreml": {"runners": ["macos"]},
        "packages/cuda": {"runners": ["linux-gpu", "windows", "macos"]},
    }
    apply_generated(work)
    assert project_drift(work) == []
    (work / "packages/cuda/workshop.toml").write_text(
        'name = "demo-cuda"\n[ci]\nrunners = ["linux"]\n',
        encoding="utf-8",
    )
    assert any(_governance.GOVERNANCE_MANIFEST in line for line in project_drift(work))

    # Workspace without per-package [ci] runners adds no package workshop.toml lines.
    plain_root = tmp_path / "plain"
    plain_root.mkdir()
    plain_work, _ = _init_repo(
        plain_root,
        root_ci='runners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n',
        packages={"core": ""},
        with_owners=True,
    )
    plain_priv = _governance.privileged_paths(plain_work)
    assert not any(
        p.startswith("/packages/") and p.endswith("/workshop.toml") for p in plain_priv
    )


def test_platform_neutral_leg_scoping_local_audit_pr_degrade_and_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Platform-neutral packages scope to primary in PR/check, all in suite/local."""
    from datetime import UTC, datetime, timedelta

    from livery.workshop import _packages
    from livery.workshop._runners import (
        filter_test_files_for_leg,
        package_runs_test_routes_only_on_leg,
        test_file_runs_on_leg,
    )

    work, _store = _init_repo(
        tmp_path,
        root_ci=(
            'runners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
            'python-versions = ["3.14"]\n'
            "timing = false\n"
        ),
        packages={
            "core": "",
            "neutral": "[ci]\nplatform-neutral = true\n",
            "routed": (
                "[ci]\nplatform-neutral = true\n"
                '[[ci.test-routes]]\npaths = ["tests/test_win.py"]\n'
                'runners = ["ubuntu-latest", "windows-latest"]\n'
            ),
            "primary-route": (
                "[ci]\nplatform-neutral = true\n"
                '[[ci.test-routes]]\npaths = ["tests/test_linux.py"]\n'
                'runners = ["ubuntu-latest"]\n'
            ),
            "maconly": '[ci]\nrunners = ["macos-latest"]\n',
        },
    )
    pkgs = discover_packages(work)
    by_path = {p.path: p for p in pkgs}
    ci = {
        "runners": ["ubuntu-latest", "macos-latest", "windows-latest"],
    }

    # is_platform_neutral accounts for non-primary test-routes and explicit runners.
    assert _packages.is_platform_neutral(by_path["packages/core"]) is False
    assert _packages.is_platform_neutral(by_path["packages/neutral"]) is True
    assert _packages.is_platform_neutral(by_path["packages/maconly"]) is False
    assert _packages.is_platform_neutral(by_path["packages/primary-route"]) is True
    assert _packages.is_platform_neutral(by_path["packages/routed"]) is False
    assert (
        _packages.is_platform_neutral(
            by_path["packages/routed"], ignore_test_routes=True
        )
        is True
    )

    # _classify_changes never drops routed non-primary runners on packages/routed,
    # while primary-only routes and pure platform-neutral packages still narrow.
    assert (
        _plan._classify_changes(work, pkgs, ["packages/routed/src/routed.py"]).tier
        == "full"
    )
    assert (
        _plan._classify_changes(
            work, pkgs, ["packages/primary-route/src/primary-route.py"]
        ).tier
        == "platform-neutral"
    )
    assert (
        _plan._classify_changes(work, pkgs, ["packages/neutral/src/neutral.py"]).tier
        == "platform-neutral"
    )

    # Outside CI: platform-neutral packages ALWAYS run on every local host OS!
    for host in ("linux", "darwin", "win32"):
        kept_local = filter_packages_for_leg(work, pkgs, run=None, local_os=host)
        kept_paths = [p.path for p in kept_local]
        assert "packages/neutral" in kept_paths
        assert "packages/routed" in kept_paths
        assert "packages/primary-route" in kept_paths
        assert ("packages/maconly" in kept_paths) == (host == "darwin")

    # PR / queue / check / test CI legs: neutral main suite runs ONLY on primary!
    for event, ref, prefix in (
        ("pull_request", "refs/pull/9/merge", "check"),
        ("push", "refs/heads/livery-queue/1", "check"),
        ("pull_request", "refs/pull/9/merge", "test"),
    ):
        run_u = RunContext(
            "github", "1", event, ref, leg=f"{prefix}-ubuntu-latest-3.14"
        )
        run_m = RunContext("github", "1", event, ref, leg=f"{prefix}-macos-latest-3.14")
        run_w = RunContext(
            "github", "1", event, ref, leg=f"{prefix}-windows-latest-3.14"
        )
        assert [p.path for p in filter_packages_for_leg(work, pkgs, run=run_u)] == [
            "packages/core",
            "packages/neutral",
            "packages/primary-route",
            "packages/routed",
        ]
        assert [p.path for p in filter_packages_for_leg(work, pkgs, run=run_m)] == [
            "packages/core",
            "packages/maconly",
        ]
        assert [p.path for p in filter_packages_for_leg(work, pkgs, run=run_w)] == [
            "packages/core",
        ]
        # include_test_routes=True brings in packages/routed ONLY on windows-latest.
        assert [
            p.path
            for p in filter_packages_for_leg(
                work, pkgs, run=run_w, include_test_routes=True
            )
        ] == ["packages/core", "packages/routed"]
        assert (
            package_runs_test_routes_only_on_leg(
                by_path["packages/routed"], ci, run=run_w
            )
            is True
        )
        assert (
            package_runs_test_routes_only_on_leg(
                by_path["packages/routed"], ci, run=run_m
            )
            is False
        )
        assert (
            test_file_runs_on_leg(
                by_path["packages/routed"], "tests/test_win.py", ci, run=run_w
            )
            is True
        )
        assert (
            test_file_runs_on_leg(
                by_path["packages/routed"], "tests/test_other.py", ci, run=run_w
            )
            is False
        )
        kept_files, skipped_files = filter_test_files_for_leg(
            work,
            by_path["packages/routed"],
            ("tests/test_win.py", "tests/test_other.py"),
            run=run_w,
        )
        assert kept_files == ("tests/test_win.py",)
        assert skipped_files == ("tests/test_other.py",)

    # Full-audit / suite / scheduled runs: platform-neutral runs on ALL root runners!
    for audit_run, audit_leg in (
        (
            RunContext(
                "github",
                "2",
                "schedule",
                "refs/heads/main",
                leg="suite-macos-latest-3.14",
            ),
            "",
        ),
        (
            RunContext(
                "github",
                "2",
                "workflow_dispatch",
                "refs/heads/main",
                leg="suite-windows-latest-3.14",
            ),
            "",
        ),
        (
            RunContext(
                "github",
                "2",
                "schedule",
                "refs/heads/main",
                leg="test-macos-latest-3.14",
            ),
            "",
        ),
        (None, "suite-windows-latest-3.14"),
    ):
        kept_audit = [
            p.path
            for p in filter_packages_for_leg(work, pkgs, run=audit_run, leg=audit_leg)
        ]
        assert "packages/neutral" in kept_audit
        assert "packages/routed" in kept_audit

    # WORKSHOP_TRIGGER=audit also runs across all runners.
    monkeypatch.setenv("WORKSHOP_TRIGGER", "audit")
    audit_env_run = RunContext(
        "github",
        "3",
        "workflow_dispatch",
        "refs/heads/main",
        leg="test-windows-latest-3.14",
    )
    assert "packages/neutral" in [
        p.path for p in filter_packages_for_leg(work, pkgs, run=audit_env_run)
    ]
    monkeypatch.delenv("WORKSHOP_TRIGGER", raising=False)

    # Degraded failover: when ubuntu-latest is skipped via LIVERY_SKIP_RUNNERS,
    # primary_ci_runner fails over to macos-latest automatically!
    future = (datetime.now(UTC) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv("LIVERY_SKIP_RUNNERS", f"ubuntu-latest@{future}")
    pr_mac = RunContext(
        "github",
        "4",
        "pull_request",
        "refs/pull/9/merge",
        leg="test-macos-latest-3.14",
    )
    pr_win = RunContext(
        "github",
        "4",
        "pull_request",
        "refs/pull/9/merge",
        leg="test-windows-latest-3.14",
    )
    assert "packages/neutral" in [
        p.path for p in filter_packages_for_leg(work, pkgs, run=pr_mac)
    ]
    assert "packages/neutral" not in [
        p.path for p in filter_packages_for_leg(work, pkgs, run=pr_win)
    ]
