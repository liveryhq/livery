"""Unit tests for livery.extensions.observatory."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import livery.footman as footman
from livery import git
from livery.extensions.observatory._contract import (
    DEFAULT_OUTPUT,
    DEFAULT_WINDOW,
    ObservatoryConfig,
    ObservatoryRates,
    read_observatory_config,
)
from livery.extensions.observatory._render import (
    build_observatory_site,
    render_observatory_html,
    render_observatory_worker_js,
)
from livery.extensions.observatory._snapshot import (
    _QUEUE_STATE,
    INDEX_FILENAME,
    OBSERVATORY_INDEX,
    _extract_base_leg,
    ceil_minutes,
    collect_observatory_snapshot,
    store_series,
    update_observatory_index,
)
from livery.extensions.observatory._tasks import (
    observatory_build,
    observatory_index,
    observatory_serve,
    observatory_status,
)
from livery.footman import Failed
from livery.workshop import METRICS_SERIES, state_store
from livery.workshop._proved import QUEUE_BATCHES
from livery.workshop._sdk_host import bind_workshop_host
from livery.workshop_sdk import SdkError, bind_host
from livery.workshop_sdk.testing import MemoryHost

_STUB_EXTENSION_TOMLS: dict[str, tuple[str, str]] = {
    "python": (
        "python_stub",
        '[extension]\ndescription = "python stub"\napi-version = 1\n'
        "[phases.build.python]\n"
        'main = "acme_obs_stub.python_stub._steps:noop"\n'
        'scope = "package"\n',
    ),
    "coverage": (
        "coverage_stub",
        '[extension]\ndescription = "coverage stub"\napi-version = 1\n'
        '[contract.root.coverage]\ntypes = ["table"]\ndoc = "coverage"\n'
        '[contract.root.coverage.floor]\ntypes = ["number", "str"]\ndoc = "floor"\n'
        '[contract.package.coverage]\ntypes = ["table"]\ndoc = "coverage"\n'
        '[contract.package.coverage.floor]\ntypes = ["number", "str"]\ndoc = "floor"\n',
    ),
    "queue": (
        "queue_stub",
        '[extension]\ndescription = "queue stub"\napi-version = 1\n'
        '[contract.root.queue]\ntypes = ["table"]\ndoc = "queue"\n'
        '[contract.root.queue.mode]\ntypes = ["str"]\ndoc = "mode"\n'
        '[contract.root.queue.max-batch-size]\ntypes = ["int"]\ndoc = "max"\n'
        '[contract.root.queue.batch-window-seconds]\ntypes = ["int"]\ndoc = "win"\n',
    ),
    "toolroom-registry": (
        "toolroom_registry_stub",
        '[extension]\ndescription = "toolroom-registry stub"\napi-version = 1\n'
        '[contract.root.toolroom-publish]\ntypes = ["table"]\ndoc = "publish"\n'
        '[contract.root.toolroom-publish.bucket]\ntypes = ["str"]\ndoc = "b"\n'
        '[contract.root.toolroom-publish.account-id]\ntypes = ["str"]\ndoc = "a"\n'
        '[contract.root.toolroom-publish.keys]\ntypes = ["str"]\ndoc = "k"\n'
        '[contract.root.toolroom-publish.index-url]\ntypes = ["str"]\ndoc = "u"\n',
    ),
}


@pytest.fixture(autouse=True)
def _stub_missing_extensions(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Register minimal fake declarations in isolated wheel runs lacking siblings."""
    import functools
    import importlib
    from importlib.metadata import EntryPoint

    from livery.footman import (
        _entries,  # pyright: ignore[reportPrivateUsage]
        installed_entry_points,
    )
    from livery.workshop import _contract_keys, _extensions, _phases, _queries
    from livery.workshop._contract import forget_contracts

    missing = [
        ext for ext in _STUB_EXTENSION_TOMLS if not _extensions.ships_declaration(ext)
    ]
    if not missing:
        return
    site = tmp_path_factory.mktemp("obs_ext_stubs")
    (site / "acme_obs_stub").mkdir(parents=True, exist_ok=True)
    fakes: list[EntryPoint] = []
    for ext in missing:
        mod_name, toml_text = _STUB_EXTENSION_TOMLS[ext]
        pkg_dir = site / "acme_obs_stub" / mod_name
        pkg_dir.mkdir(exist_ok=True)
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        (pkg_dir / "_steps.py").write_text(
            "def noop(ctx):\n    del ctx\n", encoding="utf-8"
        )
        (pkg_dir / "extension.toml").write_text(toml_text, encoding="utf-8")
        fakes.append(EntryPoint(ext, f"acme_obs_stub.{mod_name}", _extensions.GROUP))
    monkeypatch.syspath_prepend(str(site))
    importlib.invalidate_caches()
    scanned = tuple(installed_entry_points())
    monkeypatch.setattr(_entries, "_scan", lambda: (*scanned, *fakes))
    monkeypatch.setattr(_entries, "_SCAN", None)
    for module, attr in (
        (_contract_keys, "declarations"),
        (_phases, "declared_phases"),
        (_queries, "declared_queries"),
    ):
        monkeypatch.setattr(
            module, attr, functools.cache(getattr(module, attr).__wrapped__)
        )
    forget_contracts()


def _make_workspace(
    tmp_path: Path,
    *,
    extensions: str = '"python", "coverage", "observatory"',
    root_extra: str = "",
    with_packages: bool = True,
) -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    git.run(root, "init")
    (root / "workshop.toml").write_text(
        f'[workspace]\nname = "demo-ws"\nextensions = [{extensions}]\n' + root_extra,
        encoding="utf-8",
    )
    if with_packages:
        pkg_a = root / "packages" / "alpha"
        (pkg_a / "tests").mkdir(parents=True)
        (pkg_a / "pyproject.toml").write_text(
            '[project]\nname = "demo-alpha"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        (pkg_a / "workshop.toml").write_text(
            "[coverage]\nfloor = 100\n"
            "[ci]\nplatform-neutral = true\n"
            '[[ci.trigger]]\nname = "tool-hosts"\ntask = "check"\nevery = "1w"\n'
            '[[ci.trigger]]\nname = "custom-trig"\ntask = "check"\n'
            '[[ci.trigger]]\nname = ""\ntask = "check"\n',
            encoding="utf-8",
        )
        pkg_b = root / "packages" / "beta"
        (pkg_b / "tests").mkdir(parents=True)
        (pkg_b / "pyproject.toml").write_text(
            '[project]\nname = "demo-beta"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        (pkg_b / "workshop.toml").write_text(
            "[coverage]\nfloor = 90\n",
            encoding="utf-8",
        )
        pkg_notests = root / "packages" / "notests"
        pkg_notests.mkdir(parents=True)
        (pkg_notests / "pyproject.toml").write_text(
            '[project]\nname = "demo-notests"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
    return root


def _sample_metrics() -> list[dict[str, Any]]:
    return [
        {
            "run": "9004",
            "workflow": ".github/workflows/audit.yml",
            "jobs": {"suite": {"wall_ms": 1000}},
        },
        {
            "run": "9003",
            "workflow": ".github/workflows/ci.yml",
            "jobs": {},
        },
        {
            "run": "9002",
            "entry": 102,
            "event": "pull_request",
            "ref": "refs/pull/102/merge",
            "sha": "abcdef1234567890",
            "verdict": "green",
            "run_wall_ms": 620000.0,
            "created_at": "2026-12-20T21:16:34Z",
            "workflow": ".github/workflows/ci.yml",
            "sections": {
                "coverage": {
                    "packages": {
                        "packages/alpha": 100.0,
                        "packages/beta": 94.5,
                        "packages/flag": True,
                    }
                }
            },
            "jobs": {
                "not-a-map": "ignored",
                "plan": {
                    "complete": True,
                    "conclusion": "success",
                    "queued_ms": 1000.0,
                    "wall_ms": 25000.0,
                    "steps": [
                        {"name": "Plan", "ms": 20000.0},
                        {"name": "Zero", "ms": 0.0},
                    ],
                    "task_steps": [{"name": "ci.plan", "ms": 15000.0}],
                },
                "base": {
                    "complete": True,
                    "conclusion": "success",
                    "wall_ms": 55000.0,
                    "steps": [{"name": "Run the leg", "ms": 50000.0}],
                    "task_steps": [{"name": "ruff", "ms": 12000.0}],
                },
                "test (ubuntu-latest, 3.14)": {
                    "complete": True,
                    "conclusion": "success",
                    "wall_ms": 180000.0,
                    "packages": {
                        "_total": {"tests_ms": 150000.0},
                        "bad": "skip",
                        "packages/zero": {"tests_ms": 0.0},
                        "packages/alpha": {"tests_ms": 95000.0, "tests": 42},
                        "packages/beta": {"tests_ms": 55000.0, "tests": 18},
                    },
                    "steps": [{"name": "Run tests", "ms": 170000.0}],
                    "task_steps": [{"name": "pytest", "ms": 160000.0}],
                },
                "test (macos-latest, 3.14)": {
                    "complete": True,
                    "conclusion": "success",
                    "wall_ms": 590000.0,
                    "shard": {
                        "count": 2,
                        "shards": [
                            "not-a-dict",
                            {"shard": "1of2", "items": 120, "total_ms": 580000.0},
                            {"shard": "2of2", "items": 118, "total_ms": 540000.0},
                        ],
                    },
                },
                "test (macos-latest, 3.14, 1of2)": {
                    "complete": True,
                    "conclusion": "success",
                    "wall_ms": 590000.0,
                    "steps": [{"name": "Test leg", "ms": 530000.0}],
                },
                "test (macos-latest, 3.14, 2of2)": {
                    "complete": True,
                    "conclusion": "success",
                    "wall_ms": 545000.0,
                },
                "test (windows-latest, 3.14, 1of2)": {
                    "complete": True,
                    "conclusion": "success",
                    "wall_ms": 310000.0,
                    "steps": [{"name": "Test leg", "ms": 270000.0}],
                },
                "test (windows-latest, 3.14, 2of2)": {
                    "complete": True,
                    "conclusion": "success",
                    "wall_ms": 295000.0,
                },
                "gate": {
                    "complete": True,
                    "conclusion": "",
                    "wall_ms": 20000.0,
                },
            },
        },
        {
            "run": "9001",
            "event": "pull_request",
            "ref": "refs/pull/101/merge",
            "sha": "1111222233334444",
            "verdict": "green",
            "run_wall_ms": 0.0,
            "when": "2026-12-20T20:00:00+00:00",
            "workflow": "ci",
            "jobs": {
                "plan": {"complete": True, "conclusion": "success", "wall_ms": 18000.0},
                "base": {"conclusion": "skipped", "wall_ms": 0.0},
                "test (ubuntu-latest, 3.14)": {"conclusion": "skipped", "wall_ms": 0.0},
                "gate": {"complete": True, "conclusion": "success", "wall_ms": 12000.0},
            },
        },
        {
            "run": "9000",
            "event": "push",
            "ref": "refs/heads/livery-queue/batch-1",
            "sha": "9999888877776666",
            "verdict": "red",
            "run_wall_ms": 140000.0,
            "workflow": ".github/workflows/ci.yml",
            "jobs": {
                "plan": {"complete": True, "conclusion": "success", "wall_ms": 15000.0},
                "test (ubuntu-latest, 3.14)": {
                    "complete": True,
                    "conclusion": "failure",
                    "wall_ms": 110000.0,
                },
                "test (macos-latest, 3.14)": {
                    "complete": False,
                    "conclusion": "",
                    "wall_ms": 0.0,
                },
                "gate": {"complete": True, "conclusion": "failure", "wall_ms": 15000.0},
            },
        },
        {
            "run": "8999",
            "event": "push",
            "ref": "refs/heads/main",
            "sha": "aaaa0000bbbb1111",
            "verdict": "green",
            "run_wall_ms": 95000.0,
            "workflow": ".github/workflows/ci.yml",
            "jobs": {
                "plan": {"complete": True, "conclusion": "success", "wall_ms": 15000.0},
                "test (ubuntu-latest, 3.14)": {
                    "complete": True,
                    "conclusion": "success",
                    "wall_ms": 65000.0,
                },
                "test (macos-latest, 3.14)": {
                    "complete": True,
                    "conclusion": "success",
                    "wall_ms": 70000.0,
                },
                "test (windows-latest, 3.14)": {
                    "complete": True,
                    "conclusion": "success",
                    "wall_ms": 60000.0,
                },
                "gate": {"complete": True, "conclusion": "success", "wall_ms": 10000.0},
            },
        },
    ]


def test_read_observatory_config_defaults_and_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "c"
    root.mkdir()
    monkeypatch.setattr(
        "livery.extensions.observatory._contract.read_contract",
        lambda _r: {},
    )
    cfg = read_observatory_config(root)
    assert cfg == ObservatoryConfig(
        enabled=True,
        output=DEFAULT_OUTPUT,
        window=DEFAULT_WINDOW,
        title="",
        oauth_client_id="",
        rates=ObservatoryRates(),
    )

    monkeypatch.setattr(
        "livery.extensions.observatory._contract.read_contract",
        lambda _r: {
            "observatory": {
                "enabled": False,
                "output": " custom/out ",
                "window": 10,
                "title": " Demo ",
                "oauth-client-id": " Iv1.abc ",
                "rates": {"linux": 0.008, "macos": 0},
            }
        },
    )
    cfg2 = read_observatory_config(root)
    assert cfg2.enabled is False
    assert cfg2.output == "custom/out"
    assert cfg2.window == 10
    assert cfg2.title == "Demo"
    assert cfg2.oauth_client_id == "Iv1.abc"
    assert cfg2.rates == ObservatoryRates(linux=0.008, windows=0.010, macos=0.0)

    monkeypatch.setattr(
        "livery.extensions.observatory._contract.read_contract",
        lambda _r: {"observatory": {"window": 12}},
    )
    assert read_observatory_config(root).rates == ObservatoryRates()


@pytest.mark.parametrize(
    ("table", "match"),
    [
        ({"enabled": "yes"}, "enabled"),
        ({"output": "   "}, "output"),
        ({"output": 12}, "output"),
        ({"window": True}, "window"),
        ({"window": 0}, "window"),
        ({"title": 99}, "title"),
        ({"oauth-client-id": 99}, "oauth-client-id"),
        ({"rates": "flat"}, "rates: expected a table"),
        ({"rates": {"linux": True}}, "rates\\] linux"),
        ({"rates": {"windows": "bad"}}, "rates\\] windows"),
        ({"rates": {"macos": -0.01}}, "must be >= 0"),
    ],
)
def test_read_observatory_config_refuses_bad_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    table: dict[str, Any],
    match: str,
) -> None:
    monkeypatch.setattr(
        "livery.extensions.observatory._contract.read_contract",
        lambda _r: {"observatory": table},
    )
    with pytest.raises(Failed, match=match):
        read_observatory_config(tmp_path)


def test_ceil_minutes_and_store_series(tmp_path: Path) -> None:
    assert store_series(tmp_path) == (OBSERVATORY_INDEX,)
    assert ceil_minutes(0) == 0
    assert ceil_minutes(-100) == 0
    assert ceil_minutes(500) == 1
    assert ceil_minutes(60000) == 1
    assert ceil_minutes(60001) == 2


def _no_forge_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer no pull request title, so a live collection asks no forge."""
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot._fetch_pr_titles",
        lambda _kind, _url, _slug: {},
    )


def test_collect_snapshot_transforms_metrics_batches_and_topology(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_forge_titles(monkeypatch)
    root = _make_workspace(
        tmp_path,
        extensions='"python", "observatory", "coverage", "queue", "toolroom-registry"',
        root_extra=(
            "[coverage]\nfloor = 100\n"
            '[queue]\nmode = "batched"\nmax-batch-size = 8\nbatch-window-seconds = 15\n'
            "[toolroom-publish]\n"
            'bucket = "b"\naccount-id = "a"\nkeys = "k"\nindex-url = "https://x"\n'
            '[[ci.tasks]]\nname = "balance"\ntask = "ci.balance"\nevery = "1w"\n'
            '[[ci.tasks]]\nname = "balance"\ntask = "ci.balance"\nevery = "1w"\n'
            '[[ci.tasks]]\nname = "custom-job"\ntask = "doctor"\nevery = "1d"\n'
            '[[ci.tasks]]\ntrigger = "merge"\ntask = "doctor"\n'
            '[[ci.tasks]]\nname = "no-every"\ntask = "doctor"\n'
            '[[ci.tasks]]\nevery = "1d"\n'
        ),
    )

    class _FakeDest:
        def __init__(self, name: str, mode: str, provider: str) -> None:
            self.name = name
            self.mode = mode
            self.effective_provider = provider

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.resolve_destinations",
        lambda _r: [
            _FakeDest("docs", "normal", "pages"),
            _FakeDest("observatory", "normal", "cloudflare-workers"),
            _FakeDest("local-preview", "local", "local-folder"),
            _FakeDest("off-site", "skipped", "pages"),
        ],
    )
    raw_read = read_contract_real = __import__(
        "livery.workshop", fromlist=["read_contract"]
    ).read_contract

    def _patched_contract(p: Path) -> dict[str, Any]:
        data = dict(raw_read(p))
        if p == root:
            ci_t = dict(data.get("ci") or {})
            tasks_list = list(ci_t.get("tasks") or [])
            tasks_list.append("not-a-dict")
            ci_t["tasks"] = tasks_list
            data["ci"] = ci_t
        return data

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.read_contract",
        _patched_contract,
    )
    assert read_contract_real is not None

    # Exercise edge branches in _discover_schedules for packages lacking [ci]/trigger
    class _ExtraPkg:
        def __init__(self, path: str, directory: Path) -> None:
            self.path = path
            self.directory = directory

    real_discover = __import__(
        "livery.workshop", fromlist=["discover_packages"]
    ).discover_packages

    ghost_dir = tmp_path / "ghost-pkg"
    ghost_dir.mkdir()
    bad_trig_dir = tmp_path / "bad-trig-pkg"
    bad_trig_dir.mkdir()
    (bad_trig_dir / "workshop.toml").write_text(
        "[ci]\nplatform-neutral = true\n",
        encoding="utf-8",
    )
    nonmap_trig_dir = tmp_path / "nonmap-trig-pkg"
    (nonmap_trig_dir / "tests").mkdir(parents=True)

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.discover_packages",
        lambda r: [
            *real_discover(r),
            _ExtraPkg("packages/ghost", ghost_dir),
            _ExtraPkg("packages/bad-trig", bad_trig_dir),
            _ExtraPkg("packages/nonmap", nonmap_trig_dir),
        ],
    )

    batches: list[dict[str, Any]] = [
        {
            "batch_id": "deadbeef1234",
            "branch": "livery-queue/batch-1",
            "members": [98, 99],
            "member_bases": ["main", "batch"],
            "when": "2026-12-20T19:55:00Z",
        },
        {"batch_id": "emptybr", "branch": "", "members": []},
    ]
    snap = collect_observatory_snapshot(
        root,
        config=ObservatoryConfig(window=3, title="Custom Title"),
        repo_slug="liveryhq/livery",
        metrics_rows=_sample_metrics(),
        batches_rows=batches,
        queue_state={"slots": [{"id": "s1"}], "evictions": [{"pr": 77}]},
    )

    assert snap["repo"] == "liveryhq/livery"
    assert snap["title"] == "Custom Title"
    assert len(snap["runs"]) == 3
    assert snap["runs"][0]["number"] == 102
    assert len(snap["runs"][0]["ci"]["macos"]["shards"]) == 2
    assert len(snap["runs"][0]["ci"]["windows"]["shards"]) == 2
    assert snap["runs"][1]["number"] == 101
    assert snap["runs"][2]["is_batch"] is True
    assert snap["runs"][2]["is_red"] is True
    assert snap["runs"][2]["batch_members"] == [98, 99]
    assert snap["queue_overview"]["active_slots"] == 1
    assert snap["queue_overview"]["max_batch_size"] == 8
    assert "max 8 PRs/batch" in snap["queue_overview"]["mode"]
    assert "15s window" in snap["queue_overview"]["mode"]
    assert snap["health"]["packages_at_100"] == 2
    assert snap["health"]["platform_neutral_packages"] == 1
    wf_files = {w["file"] for w in snap["main_workflows"]}
    assert {
        "tools-publish.yml",
        "pages.yml",
        "deploy-observatory.yml",
        "deploy-local-preview.yml",
    } <= wf_files


def test_slug_fallbacks_and_disabled_schedules_and_store_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_forge_titles(monkeypatch)
    root = _make_workspace(
        tmp_path,
        root_extra='[ci]\naudit-every = "off"\nmaintenance-every = "off"\n',
        with_packages=False,
    )
    remote_dir = tmp_path / "origin.git"
    git.run(tmp_path, "init", "--bare", str(remote_dir))
    git.run(root, "remote", "add", "origin", str(remote_dir))

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.forge_repository",
        lambda _r: "acme/rocket",
    )
    store = git.StateStore(
        root=root,
        in_ci=True,
        identity=("test", "test@example.invalid"),
        snapshot_variable="TEST_SNAP",
    )
    with git.remote_snapshot(
        store, fetch=(METRICS_SERIES.name, QUEUE_BATCHES.name, _QUEUE_STATE.name)
    ):
        for idx, row in enumerate(_sample_metrics()):
            assert (
                METRICS_SERIES.put(store, {f"{idx:06d}.json": row}, message="m") == ""
            )
        assert (
            QUEUE_BATCHES.put(
                store,
                {
                    "b1.json": {
                        "batch_id": "1234",
                        "branch": "livery-queue/batch-1",
                        "members": "not-a-list",
                    }
                },
                message="b",
            )
            == ""
        )
        queue_series = git.Series(_QUEUE_STATE.name, window=50, ci_only=False)
        assert (
            queue_series.put(
                store,
                {"state.json": {"slots": "bad", "evictions": "bad"}},
                message="q",
            )
            == ""
        )

    with bind_workshop_host(root, extension="observatory", offline=False):
        snap = collect_observatory_snapshot(root, offline=False)
    assert snap["repo"] == "acme/rocket"

    # SSH or HTTPS forge remote URL resolves full owner/name directly
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot._remote_url",
        lambda _r: "git@github.com:liveryhq/livery.git",
    )
    assert (
        collect_observatory_snapshot(
            root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
        )["repo"]
        == "liveryhq/livery"
    )
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot._remote_url",
        lambda _r: str(remote_dir),
    )
    assert snap["health"]["schedules"] == []
    assert snap["queue_overview"]["active_slots"] == 0
    assert snap["queue_overview"]["evictions"] == []

    with bind_workshop_host(root, extension="observatory", offline=True):
        snap_off = collect_observatory_snapshot(root, offline=True)
    assert snap_off["runs"] == []

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.forge_repository",
        lambda _r: "",
    )
    snap2 = collect_observatory_snapshot(root, offline=True, metrics_rows=[])
    assert snap2["repo"] == "demo-ws"
    assert snap2["cost_summary"]["saved_pct"] == 0.0

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.read_contract",
        lambda _r: {"workspace": {"name": "   "}, "ci": "not-a-map"},
    )
    snap3 = collect_observatory_snapshot(
        root,
        offline=True,
        metrics_rows=[
            {
                "run": "1",
                "verdict": "red",
                "run_wall_ms": 0,
                "workflow": "ci",
                "jobs": {"plan": {"complete": True, "wall_ms": 0}},
            }
        ],
        batches_rows=[],
        queue_state={},
    )
    assert snap3["repo"] == "ws"

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.read_contract",
        lambda _r: {
            "ci": "not-a-map",
            "queue": {"mode": "speculative", "max-speculative": 3, "max-batch-size": 6},
        },
    )
    snap_spec = collect_observatory_snapshot(
        root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
    )
    assert snap_spec["repo"] == "ws"
    assert "3 parallel batches" in snap_spec["queue_overview"]["mode"]
    assert "max 6 PRs/batch" in snap_spec["queue_overview"]["mode"]

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.read_contract",
        lambda _r: {"queue": {"mode": "serial"}},
    )
    assert (
        "Serial Merge Queue"
        in (
            collect_observatory_snapshot(
                root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
            )["queue_overview"]["mode"]
        )
    )

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.main_check_policy",
        lambda _r: "never",
    )
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.read_contract",
        lambda _r: {},
    )
    assert (
        "max 5 PRs/batch"
        in (
            collect_observatory_snapshot(
                root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
            )["queue_overview"]["mode"]
        )
    )

    err_host = MemoryHost(
        answers={("workshop.workspace-dir", "."): str(root)},
    )
    # Without store_read granted on bind_host, read_series raises capability_denied
    # and _read_store_inputs fails open returning empty runs.
    with bind_host(err_host):
        assert collect_observatory_snapshot(root, offline=True)["runs"] == []

    class _EdgePkg:
        def __init__(self, path: str, directory: Path) -> None:
            self.path = path
            self.directory = directory

    edge_a = tmp_path / "edge-a"
    edge_a.mkdir()
    (edge_a / "workshop.toml").write_text(
        '[ci]\ntrigger = "not-a-list"\n', encoding="utf-8"
    )
    edge_b = tmp_path / "edge-b"
    edge_b.mkdir()
    (edge_b / "workshop.toml").write_text(
        '[ci]\ntrigger = ["not-a-dict"]\n', encoding="utf-8"
    )
    monkeypatch.undo()
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.discover_packages",
        lambda _r: [_EdgePkg("packages/ea", edge_a), _EdgePkg("packages/eb", edge_b)],
    )
    snap4 = collect_observatory_snapshot(
        root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
    )
    assert snap4["runs"] == []


def test_cross_forge_detection_and_self_hosted_rates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_workspace(tmp_path, with_packages=False)

    # 1. Missing remote URL (GitError) -> defaults to GitHub Cloud
    snap_default = collect_observatory_snapshot(
        root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
    )
    assert snap_default["forge_kind"] == "github"
    assert snap_default["forge_url"] == "https://github.com"
    assert snap_default["self_hosted"] is False
    assert snap_default["cost_summary"]["rates"]["linux"] > 0.0

    # 2. Localhost / Gitea remote -> inferred gitea + self_hosted ($0/min default)
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot._remote_url",
        lambda _r: "http://127.0.0.1:3000/acme/demo.git",
    )
    snap_gitea = collect_observatory_snapshot(
        root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
    )
    assert snap_gitea["forge_kind"] == "gitea"
    assert snap_gitea["forge_url"] == "http://127.0.0.1:3000"
    assert snap_gitea["self_hosted"] is True
    assert snap_gitea["cost_summary"]["rates"] == {
        "linux": 0.0,
        "windows": 0.0,
        "macos": 0.0,
    }

    # 3. GitLab Cloud (gitlab.com) -> gitlab + cloud rates
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot._remote_url",
        lambda _r: "git@gitlab.com:acme/demo.git",
    )
    snap_gl_cloud = collect_observatory_snapshot(
        root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
    )
    assert snap_gl_cloud["forge_kind"] == "gitlab"
    assert snap_gl_cloud["forge_url"] == "https://gitlab.com"
    assert snap_gl_cloud["self_hosted"] is False
    assert snap_gl_cloud["cost_summary"]["rates"]["macos"] > 0.0

    # 4. Self-hosted GitLab with explicit [observatory.rates] override
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot._remote_url",
        lambda _r: "https://gitlab.internal.example/acme/demo.git",
    )
    explicit_cfg = ObservatoryConfig(
        rates=ObservatoryRates(linux=0.01, windows=0.02, macos=0.05),
        rates_explicit=True,
    )
    snap_gl_self = collect_observatory_snapshot(
        root,
        config=explicit_cfg,
        offline=True,
        metrics_rows=[],
        batches_rows=[],
        queue_state={},
    )
    assert snap_gl_self["forge_kind"] == "gitlab"
    assert snap_gl_self["forge_url"] == "https://gitlab.internal.example"
    assert snap_gl_self["self_hosted"] is True
    assert snap_gl_self["cost_summary"]["rates"]["linux"] == 0.01

    # 5. Explicit [forge] kind + url override in workshop.toml
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.read_contract",
        lambda _r: {"forge": {"kind": "gitea", "url": "https://code.example.org/"}},
    )
    snap_explicit_forge = collect_observatory_snapshot(
        root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
    )
    assert snap_explicit_forge["forge_kind"] == "gitea"
    assert snap_explicit_forge["forge_url"] == "https://code.example.org"
    assert snap_explicit_forge["self_hosted"] is True

    # 6. PR title fetching across GitHub / Gitea / GitLab + batch formatting
    from livery.extensions.observatory._snapshot import _fetch_pr_titles

    assert _fetch_pr_titles("github", "https://github.com", "noslash") == {}

    seen_urls: list[tuple[str, dict[str, str]]] = []
    next_payload: Any = [
        "not-a-dict",
        {"number": 0, "title": "bad"},
        {"number": 102, "title": "feat: " + ("x" * 70)},
        {"number": 91, "title": "fix: batch item a"},
        {"number": 92, "title": "chore: batch item b"},
        {"iid": 77, "title": "feat: gitlab mr"},
    ]

    class _FakeResp:
        def __init__(self, body: Any) -> None:
            self._raw = json.dumps(body).encode("utf-8")

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def read(self) -> bytes:
            return self._raw

    def _fake_urlopen(req: Any, timeout: float = 4.0) -> _FakeResp:
        assert timeout > 0
        seen_urls.append((req.full_url, dict(req.header_items())))
        if "raise.example" in req.full_url:
            raise OSError("offline")
        return _FakeResp(next_payload)

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.urllib.request.urlopen",
        _fake_urlopen,
    )
    monkeypatch.setenv("FORGE_TOKEN", "tok-123")
    gh_titles = _fetch_pr_titles("github", "https://github.com", "liveryhq/livery")
    assert 102 in gh_titles
    gh_ent = _fetch_pr_titles("github", "https://ghe.example.com", "liveryhq/livery")
    assert 91 in gh_ent
    gt_titles = _fetch_pr_titles("gitea", "http://127.0.0.1:3000", "acme/demo")
    assert 92 in gt_titles
    gl_titles = _fetch_pr_titles("gitlab", "https://gitlab.com", "acme/demo")
    assert gl_titles == {77: "feat: gitlab mr"}

    monkeypatch.delenv("FORGE_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    assert _fetch_pr_titles("gitea", "http://127.0.0.1:3000", "acme/demo")[91]
    assert _fetch_pr_titles("gitlab", "https://gitlab.com", "acme/demo")[77]
    assert _fetch_pr_titles("github", "https://raise.example", "acme/demo") == {}
    next_payload = {"not": "a-list"}
    assert _fetch_pr_titles("github", "https://github.com", "acme/demo") == {}

    titled_snap = collect_observatory_snapshot(
        root,
        offline=True,
        metrics_rows=[
            *_sample_metrics(),
            {
                "run": "9999",
                "title": "chore: explicit row title",
                "verdict": "green",
                "workflow": "ci",
                "jobs": {"plan": {"complete": True, "wall_ms": 5000.0}},
            },
        ],
        batches_rows=[
            {
                "batch_id": "b1",
                "branch": "livery-queue/batch-1",
                "members": [91, 92],
            }
        ],
        queue_state={},
        pr_titles=gh_titles,
    )
    r_single = next(r for r in titled_snap["runs"] if r["number"] == 102)
    assert r_single["pr_title"].startswith("feat: xxxx")
    assert "…" in r_single["label"]
    r_batch = next(r for r in titled_snap["runs"] if r["is_batch"])
    assert r_batch["pr_title"] == "#91 fix: batch item a; #92 chore: batch item b"


def test_online_remote_snapshot_and_update_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_workspace(tmp_path, with_packages=False)
    assert update_observatory_index(root, offline=False) is None
    assert update_observatory_index(root, offline=True) is None

    remote_dir = tmp_path / "origin.git"
    git.run(tmp_path, "init", "--bare", str(remote_dir))
    git.run(root, "remote", "add", "origin", str(remote_dir))

    with bind_workshop_host(root, extension="observatory", offline=False):
        snap = collect_observatory_snapshot(root, offline=False)
        assert snap["runs"] == []

        out_online = update_observatory_index(root, offline=False)
        assert out_online is not None
    store = state_store(root)
    idx_series = git.Series(OBSERVATORY_INDEX.name, window=1, ci_only=False)
    with git.remote_snapshot(store, fetch=(idx_series.name,)):
        rows = idx_series.rows(store).rows
    assert len(rows) == 1
    assert rows[0].name == INDEX_FILENAME

    monkeypatch.setattr(
        git.Series,
        "put",
        lambda *_a, **_kw: "refused by remote",
    )
    with bind_workshop_host(root, extension="observatory", offline=False):
        assert update_observatory_index(root, offline=False) is None
    monkeypatch.undo()

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.read_observatory_config",
        lambda _r: ObservatoryConfig(enabled=False),
    )
    with bind_workshop_host(root, extension="observatory", offline=False):
        assert update_observatory_index(root, offline=False) is None

    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.read_observatory_config",
        lambda _r: ObservatoryConfig(enabled=True),
    )
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot.write_series",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            SdkError("read-only token", code="exec_failed")
        ),
    )
    with bind_workshop_host(root, extension="observatory", offline=False):
        assert update_observatory_index(root, offline=False) is None


def test_render_html_and_build_site(tmp_path: Path) -> None:
    root = _make_workspace(tmp_path)
    snap = collect_observatory_snapshot(
        root,
        metrics_rows=_sample_metrics(),
        batches_rows=[],
        queue_state={},
    )
    snap["xss_check"] = "</script><script>alert(1)</script>"
    html_text = render_observatory_html(snap)
    assert "Workflows &amp; Shards" in html_text
    assert "Lifecycle Flow" in html_text
    assert 'id="diagramSplit"' in html_text
    assert "Dock: Below" in html_text
    assert "</script><script>alert(1)" not in html_text
    assert "<\\/script>" in html_text
    for jargon in ("StepOutputRef", "PipelineSpec", "WorkflowSpec", "JobSpec"):
        assert jargon not in html_text

    # Default relative output
    snap["oauth_client_id"] = "Iv23liTestClient"
    dest1 = build_observatory_site(root, offline=True, snapshot=snap)
    assert (dest1 / "index.html").is_file()
    worker_text = (dest1 / "_worker.js").read_text(encoding="utf-8")
    assert 'const DEFAULT_CLIENT_ID = "Iv23liTestClient";' in worker_text
    assert 'url.pathname !== "/api/oauth/token"' in worker_text
    assert "GITHUB_OAUTH_CLIENT_SECRET" in worker_text
    assert "env.ASSETS.fetch(request)" in worker_text
    assert 'const DEFAULT_CLIENT_ID = "";' in render_observatory_worker_js()
    assert json.loads((dest1 / "observatory-data.json").read_text(encoding="utf-8"))[
        "repo"
    ]

    # Explicit output without pre-built snapshot emits a zero-telemetry shell
    # and removes any stale observatory-data.json left behind by older builds.
    ext_out = tmp_path / "custom-site"
    ext_out.mkdir(parents=True, exist_ok=True)
    stale_data = ext_out / "observatory-data.json"
    stale_data.write_text('{"stale": true}\n', encoding="utf-8")
    dest2 = build_observatory_site(root, output=ext_out, offline=True)
    shell_html = (dest2 / "index.html").read_text(encoding="utf-8")
    assert '"shell_only":true' in shell_html
    assert not stale_data.exists()
    assert (dest2 / "_worker.js").is_file()

    # Re-building cleanly when no stale observatory-data.json exists works too.
    dest2_clean = build_observatory_site(root, output=ext_out, offline=True)
    assert not (dest2_clean / "observatory-data.json").exists()

    # Local preview mode (embed_snapshot=True) embeds full telemetry + JSON.
    preview_out = tmp_path / "local-preview"
    dest3 = build_observatory_site(
        root, output=preview_out, offline=True, embed_snapshot=True
    )
    assert (dest3 / "index.html").is_file()
    assert (dest3 / "observatory-data.json").is_file()
    preview_data = json.loads((dest3 / "observatory-data.json").read_text("utf-8"))
    assert "runs" in preview_data
    assert "shell_only" not in preview_data


def test_tasks_status_build_index_and_serve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Outside workspace
    monkeypatch.setattr(
        "livery.extensions.observatory._tasks.workspace_root",
        lambda: None,
    )
    observatory_index(offline=True)
    with pytest.raises(Failed, match="no workspace"):
        observatory_status()

    root = _make_workspace(tmp_path, with_packages=False)
    monkeypatch.setattr(
        "livery.extensions.observatory._tasks.workspace_root",
        lambda: root,
    )

    observatory_status()
    assert "Observatory: enabled" in capsys.readouterr().out

    observatory_build(offline=True)
    assert (root / DEFAULT_OUTPUT / "index.html").is_file()

    observatory_build(output="rel-out", offline=True)
    assert (root / "rel-out" / "index.html").is_file()

    abs_out = tmp_path / "outside-root"
    observatory_build(output=str(abs_out), offline=True)
    assert (abs_out / "index.html").is_file()

    observatory_index(offline=True)

    # Disabled build & status
    monkeypatch.setattr(
        "livery.extensions.observatory._tasks.read_observatory_config",
        lambda _r: ObservatoryConfig(enabled=False),
    )
    observatory_status()
    assert "Observatory: disabled" in capsys.readouterr().out
    observatory_build(offline=True)
    assert "disabled in [observatory]" in capsys.readouterr().out
    monkeypatch.setattr(
        "livery.extensions.observatory._tasks.read_observatory_config",
        read_observatory_config,
    )

    # Serve refuses when unattended
    monkeypatch.setattr(footman, "attended", lambda: False)
    with pytest.raises(Failed, match="interactive terminal"):
        observatory_serve(offline=True)

    # Serve runs when attended (both no_open=False and no_open=True)
    opened: list[str] = []
    served: list[int] = []

    class _FakeServer:
        def __init__(self, addr: tuple[str, int], _handler: Any) -> None:
            self.server_address = (addr[0], addr[1] or 18787)

        def __enter__(self) -> _FakeServer:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def serve_forever(self) -> None:
            served.append(self.server_address[1])

    monkeypatch.setattr(footman, "attended", lambda: True)
    monkeypatch.setattr(
        "livery.extensions.observatory._tasks._LoopbackServer",
        _FakeServer,
    )

    def _fake_open(url: str) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(
        "livery.extensions.observatory._tasks.webbrowser.open",
        _fake_open,
    )

    observatory_serve(port=0, offline=True, no_open=False)
    observatory_serve(port=18788, offline=True, no_open=True)
    assert served == [18787, 18788]
    assert opened == ["http://127.0.0.1:18787/"]


def test_the_dashboard_server_binds_without_a_name_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A bind that asks the resolver for a name can block for 35 seconds.
    import http.server

    from livery.extensions.observatory import _tasks

    monkeypatch.setattr(
        "socket.getfqdn", lambda name="": pytest.fail(f"looked up {name!r}")
    )
    with _tasks._LoopbackServer(
        ("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler
    ) as server:
        assert server.server_name == "127.0.0.1"
        assert server.server_port == server.server_address[1]


def test_snapshot_emits_runners_and_degraded_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Snapshot emits configured/optional runners and enforces degraded invariants."""
    from datetime import UTC, datetime

    from livery.extensions.observatory._snapshot import (
        _configured_runner_lists,
        _parse_degraded_snapshot,
    )

    # Default contract with no [ci] table falls back to ubuntu-latest.
    assert _configured_runner_lists({}) == (["ubuntu-latest"], [])
    assert _configured_runner_lists(
        {
            "ci": {
                "runners": ["ubuntu-latest", "", "ubuntu-latest", "macos-latest"],
                "optional-runners": ["linux-gpu", "ubuntu-latest", "linux-gpu", ""],
            }
        }
    ) == (["ubuntu-latest", "macos-latest"], ["linux-gpu"])

    # Direct parser branch coverage: empty, malformed, naive, expired, duplicates,
    # unknown runners, naive `now`, and "keep at least one default runner active".
    fixed_now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
    naive_now = datetime(2026, 12, 23, 12, 0, 0)
    assert _parse_degraded_snapshot("", configured=["ubuntu-latest"], optional=[]) == []
    parsed = _parse_degraded_snapshot(
        ",".join(
            [
                "",
                "no-at-sign",
                "unknown-os@2026-12-24T00:00:00Z",
                "macos-latest@not-a-timestamp",
                "macos-latest@2026-12-24T00:00:00",  # naive timestamp
                "windows-latest@2026-12-23T11:00:00Z",  # expired
                "macos-latest@2026-12-23T14:00:00Z",
                "macos-latest@2026-12-23T18:00:00Z",  # later expiry wins
                "macos-latest@2026-12-23T15:00:00Z",  # earlier does not overwrite
                "linux-gpu@2026-12-23T16:00:00Z",
            ]
        ),
        configured=["ubuntu-latest", "macos-latest", "windows-latest"],
        optional=["linux-gpu"],
        now=naive_now,
    )
    assert parsed == [
        {"runner": "linux-gpu", "expires_at": "2026-12-23T16:00:00Z"},
        {"runner": "macos-latest", "expires_at": "2026-12-23T18:00:00Z"},
    ]

    # Degrading all default runners preserves configured[0] active.
    kept_one = _parse_degraded_snapshot(
        "ubuntu-latest@2026-12-23T18:00:00Z,macos-latest@2026-12-23T18:00:00Z",
        configured=["ubuntu-latest", "macos-latest"],
        optional=[],
        now=fixed_now,
    )
    assert kept_one == [
        {"runner": "macos-latest", "expires_at": "2026-12-23T18:00:00Z"}
    ]

    # End-to-end snapshot + rendered HTML check.
    root = _make_workspace(
        tmp_path,
        root_extra=(
            '\n[ci]\nrunners = ["ubuntu-latest", "macos-latest", "windows-latest"]\n'
            'optional-runners = ["linux-gpu"]\n'
        ),
        with_packages=False,
    )
    monkeypatch.setenv("LIVERY_SKIP_RUNNERS", "macos-latest@2099-01-01T00:00:00Z")
    snap = collect_observatory_snapshot(
        root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
    )
    assert snap["health"]["configured_runners"] == [
        "ubuntu-latest",
        "macos-latest",
        "windows-latest",
    ]
    assert snap["health"]["optional_runners"] == ["linux-gpu"]
    assert snap["health"]["degraded"] == [
        {"runner": "macos-latest", "expires_at": "2099-01-01T00:00:00Z"}
    ]

    html = render_observatory_html(snap)
    assert 'id="degradedBanner"' in html
    assert "Runner Outage / Degrade CI" in html
    assert "LIVERY_SKIP_RUNNERS" in html
    assert "/actions/variables" in html
    assert "/api/v4/projects/" in html
    assert "/api/v1/repos/" in html
    assert "macos-latest@2099-01-01T00:00:00Z" in html or "macos-latest" in html


def test_rendered_html_supports_multiforge_oauth_pkce(tmp_path: Path) -> None:
    """Rendered HTML wires PKCE OAuth for GitLab/Gitea and Worker OAuth for GitHub."""
    root = _make_workspace(tmp_path, with_packages=False)
    snap = collect_observatory_snapshot(
        root, offline=True, metrics_rows=[], batches_rows=[], queue_state={}
    )
    snap["oauth_client_id"] = "pub-client-123"
    html = render_observatory_html(snap)
    for needle in (
        "function forgeAuthHeaders(",
        "async function generatePkcePair(",
        "function buildOAuthAuthorizeUrl(",
        "async function exchangeOAuthCode(",
        "/oauth/authorize?",
        "/oauth/token",
        "/login/oauth/authorize?",
        "/login/oauth/access_token",
        'q.set("code_challenge_method", "S256")',
        'grant_type: "authorization_code"',
        "livery_obs_oauth_verifier",
        "livery_obs_auth_kind",
    ):
        assert needle in html
    assert "https://github.com/login/oauth/authorize" not in html


def test_stateless_shell_and_private_or_unreachable_ui_hooks(tmp_path: Path) -> None:
    """Stateless shell omits telemetry and UI handles private/unreachable states."""
    from livery.extensions.observatory._snapshot import build_observatory_shell

    root = _make_workspace(tmp_path, with_packages=False)
    shell = build_observatory_shell(root)
    assert shell["shell_only"] is True
    assert "runs" not in shell
    assert "health" not in shell
    assert "queue_overview" not in shell

    html = render_observatory_html(shell)
    for needle in (
        'id="statePanel"',
        'id="statusBanner"',
        'id="repoStatusDot"',
        "function applyUrlOverrides(",
        "function forgeIndexRequest(",
        "function classifyIndexFailure(",
        "async function fetchWithTimeout(",
        "application/vnd.github.raw+json",
        "Sign in to view",
        "is not responding",
        "livery_obs_oauth_return_search",
    ):
        assert needle in html


def test_snapshot_indexes_trace_refs_and_perfetto_tab_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Snapshot groups refs/workshop-trace/run/* and HTML wires embedded Perfetto UI."""
    from livery.extensions.observatory._snapshot import (
        _group_trace_refs,
        _list_trace_refs,
        _trace_leg_sort_key,
    )

    # Sort priority: plan < base < test-* < other < gate
    assert sorted(
        ["gate", "custom", "test-macos-1of2", "base-1of2", "plan"],
        key=_trace_leg_sort_key,
    ) == ["plan", "base-1of2", "test-macos-1of2", "custom", "gate"]

    # Grouping filters malformed refs, sorts runs newest-first, enriches run metadata.
    grouped = _group_trace_refs(
        {
            "refs/heads/main": "aaa",
            "refs/workshop-trace/run/bad-no-leg": "bbb",
            "refs/workshop-trace/run/100/": "ccc",
            "refs/workshop-trace/run/900/gate": "d1",
            "refs/workshop-trace/run/900/plan": "d2",
            "refs/workshop-trace/run/900/test-ubuntu": "d3",
            "refs/workshop-trace/run/1000/base": "e1",
            "refs/workshop-trace/run/custom-abc/plan": "f1",
        },
        runs=[
            {
                "id": "900",
                "label": "PR #42: fast",
                "when": "2026-12-25 10:00",
                "sha": "abc1234",
                "event": "pull_request",
                "is_red": True,
            }
        ],
        limit=10,
    )
    assert [g["run_id"] for g in grouped] == ["1000", "900", "custom-abc"]
    assert [leg["leg"] for leg in grouped[1]["legs"]] == [
        "plan",
        "test-ubuntu",
        "gate",
    ]
    assert grouped[1]["label"] == "PR #42: fast"
    assert grouped[1]["is_red"] is True
    assert grouped[0]["label"] == "Run #1000"

    # _list_trace_refs: offline, no remote, happy path, empty, and fail-open error.
    root = _make_workspace(
        tmp_path,
        root_extra="\n[ci]\nprofile = true\n",
        with_packages=False,
    )
    assert _list_trace_refs(root, offline=True) == {}
    assert _list_trace_refs(root, offline=False) == {}
    monkeypatch.setattr(
        "livery.extensions.observatory._snapshot._has_origin_remote",
        lambda _r: True,
    )
    trace_host = MemoryHost(
        answers={
            ("workshop.workspace-dir", "."): str(root),
            ("workshop.trace-refs", "."): {
                "refs/workshop-trace/run/42/plan": "deadbeef"
            },
        }
    )
    with bind_host(trace_host):
        assert _list_trace_refs(root, offline=False) == {
            "refs/workshop-trace/run/42/plan": "deadbeef"
        }

    none_host = MemoryHost(
        answers={
            ("workshop.workspace-dir", "."): str(root),
            ("workshop.trace-refs", "."): None,
        }
    )
    with bind_host(none_host):
        assert _list_trace_refs(root, offline=False) == {}

    # Raising SdkError on answer("workshop.trace-refs") fails open returning {}.
    boom_host = MemoryHost(answers={("workshop.workspace-dir", "."): str(root)})
    boom_host.answers[("workshop.trace-refs", ".")] = object()
    with bind_host(boom_host):
        assert _list_trace_refs(root, offline=False) == {}

    # End-to-end snapshot + HTML assertions for Perfetto UI tab.
    snap = collect_observatory_snapshot(
        root,
        offline=True,
        metrics_rows=[],
        batches_rows=[],
        queue_state={},
        trace_refs={"refs/workshop-trace/run/777/plan": "abc"},
    )
    assert snap["profile_enabled"] is True
    assert snap["traces"][0]["run_id"] == "777"

    html = render_observatory_html(snap)
    for needle in (
        'data-tab="traces"',
        'id="tab-traces"',
        'id="perfettoFrame"',
        "https://ui.perfetto.dev/#!/?mode=embedded",
        "function forgeRefFileRequest(",
        "function assembleLegTraces(",
        "function sendTraceToPerfettoWindow(",
        "function mountFreshPerfettoFrame(",
        "function buildPerfettoEmbedUrl(",
        "dev.perfetto.ExpandTracksByRegex",
        "trace-viewer-fullscreen",
        "async function discoverLiveTraceRefs(",
        "originEpochUs",
        "Open in ui.perfetto.dev",
        "function parseHashState(",
        "function formatHashState(",
        "function applyHashState(",
        "function syncUrlHash(",
        'window.addEventListener("hashchange"',
        "livery_obs_oauth_return_hash",
        'id="runRollOffNotice"',
        'id="brandObservatoryLink"',
    ):
        assert needle in html


def test_observatory_standalone_fallbacks_contract_errors_and_workspace_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from types import SimpleNamespace

    from livery.extensions.observatory._contract import read_contract
    from livery.extensions.observatory._snapshot import (
        _merge_package_contract,
        _raw_package_contract,
        _remote_url,
        discover_packages,
        main_check_policy,
        resolve_destinations,
    )
    from livery.extensions.observatory._tasks import workspace_root

    empty = tmp_path / "empty_dir"
    empty.mkdir()
    assert workspace_root(empty) is None
    assert read_contract(empty) == {}

    bad_ws = tmp_path / "bad_ws"
    bad_ws.mkdir()
    (bad_ws / "workshop.toml").write_text("broken = [\n", encoding="utf-8")
    assert workspace_root(bad_ws) == bad_ws
    with pytest.raises(Failed):
        read_contract(bad_ws)

    # _remote_url error branches (bound SdkError and unbound OSError).
    err_exec_host = MemoryHost(
        answers={("workshop.workspace-dir", "."): str(empty)},
        allowed_tools=(),
    )
    with bind_host(err_exec_host):
        assert _remote_url(empty) == ""

    def _raise_oserror(*_a: object, **_kw: object) -> object:
        raise OSError("git missing")

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    assert _remote_url(empty) == ""

    # Unbound main_check_policy and resolve_destinations branches.
    pol_ws = tmp_path / "pol_ws"
    pol_ws.mkdir()
    (pol_ws / "workshop.toml").write_text(
        '[workspace]\nname = "p"\n[ci]\nmain-check = "always"\n', encoding="utf-8"
    )
    assert main_check_policy(pol_ws) == "always"

    q_ws = tmp_path / "q_ws"
    q_ws.mkdir()
    (q_ws / "workshop.toml").write_text(
        '[workspace]\nname = "q"\nextensions = ["queue"]\n'
        '[deploy]\nmode = "local"\n[deploy.providers]\nsite = "ssh"\n'
        "[destinations]\nbad = 123\n"
        'site = ["not-a-map", { name = "docs", path = "dist" }]\n',
        encoding="utf-8",
    )
    assert main_check_policy(q_ws) == "never"
    dests = resolve_destinations(q_ws)
    assert len(dests) == 1
    assert dests[0].name == "docs"
    assert dests[0].mode == "local"
    assert dests[0].effective_provider == "local-folder"

    # _raw_package_contract bound VFS + invalid TOML, and _merge_package_contract.
    pkg_dir = q_ws / "packages" / "a"
    pkg_dir.mkdir(parents=True)
    (q_ws / "packages" / "README.txt").write_text("note\n", encoding="utf-8")
    assert discover_packages(q_ws) == []
    pkg_ref = SimpleNamespace(path="packages/a", directory=pkg_dir)
    vfs_host = MemoryHost(
        answers={("workshop.workspace-dir", "."): str(q_ws)},
        files={"packages/a/workshop.toml": b"broken = [\n"},
    )
    with bind_host(vfs_host):
        assert _raw_package_contract(q_ws, pkg_ref) == {}

    merged = _merge_package_contract(
        {
            "subtrees": {
                "packages": {"cov": {"floor": 90}, "flag": True},
                "packages/a": {"cov": {"ratchet": True}, "flag": False},
            }
        },
        "packages/a",
        {"cov": {"floor": 100}, "name": "a"},
    )
    assert merged == {
        "cov": {"floor": 100, "ratchet": True},
        "flag": False,
        "name": "a",
    }


def test_base_legs_side_by_side_count_as_one_bar() -> None:
    def leg(wall: float, conclusion: str = "success") -> dict[str, object]:
        return {
            "conclusion": conclusion,
            "wall_ms": wall,
            "queued_ms": wall / 10,
            "steps": [{"name": f"step {wall:.0f}", "ms": wall}],
        }

    extract = _extract_base_leg
    assert extract({"plan": leg(1.0)}) is None
    skipped = extract({"base (1of2)": leg(0.0, "skipped")})
    assert skipped is not None and skipped["vms"] == 0
    # The folded row is the sum of the others, so it adds no runner.
    jobs = {"base": leg(900.0), "base (1of2)": leg(400.0, "failure")}
    both = extract({**jobs, "base (2of2)": leg(700.0)})
    assert both is not None
    assert (both["vms"], both["wall_ms"], both["queued_ms"]) == (2, 700, 70)
    assert both["conclusion"] == "failure"
    assert [step["name"] for step in both["steps"]] == ["step 700"]
