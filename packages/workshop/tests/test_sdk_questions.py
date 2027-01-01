"""The host's answers to the SDK's questions, and how often it discovers packages."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple, NoReturn

import pytest

import livery.workshop_sdk as sdk
from livery import git
from livery.footman import Failed
from livery.workshop import (
    _composition,
    _contract,
    _declaration,
    _dependencies,
    _extensions,
    _footprint,
    _graph,
    _packages,
    _phases,
    _prose,
    _roots,
    _sdk_host,
    _sdk_questions,
    _steps,
)
from livery.workshop._phases import PhaseContext
from livery.workshop._sdk_host import bind_workshop_host
from livery.workshop._steps import StepRecord

TARGET = sdk.RegistryTarget(kind="python", url="https://index.example")
RUN = sdk.RunContext("github", "7", "push", "refs/heads/main")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _workspace(tmp_path: Path) -> Path:
    """A committed workspace: ``alpha`` tests with ``beta``, which runs on ``core``."""
    root = tmp_path / "ws"
    _write(
        root / "workshop.toml",
        '[workspace]\nname = "demo"\nextensions = []\n[forge]\nkind = "github"\n'
        'owner = "acme"\n[ci]\nrunners = ["linux", "mac"]\n'
        '[tests]\nselection = "off"\n',
    )
    _write(
        root / "packages/alpha/workshop.toml",
        'name = "alpha"\n[[depends]]\npath = "packages/beta"\nkind = "test"\n'
        'floor = "0.1.0"\n[tests]\nreads = ["a.txt"]\n',
    )
    _write(
        root / "packages/beta/workshop.toml",
        'name = "beta"\n[[depends]]\npath = "packages/core"\nkind = "runtime"\n'
        'floor = "0.1.0"\n',
    )
    _write(root / "packages/core/workshop.toml", 'name = "core"\n')
    _write(root / "packages/core/src/a.txt", "a\n")
    git.run(root, "init", "-b", "main")
    git.run(root, "add", ".")
    git.run(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "init",
    )
    return root


def _package(root: Path, name: str) -> sdk.Package:
    return next(p for p in _packages.discover_packages(root) if p.name == name)


def _count_walks(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Record each walk of the package roots, which every discovery makes once."""
    walks: list[Path] = []
    walk = _roots.package_directories

    def counted(root: Path, *args: Any, **kwargs: Any) -> Any:
        walks.append(root)
        return walk(root, *args, **kwargs)

    monkeypatch.setattr(_roots, "package_directories", counted)
    return walks


# The refusals first.


@pytest.mark.parametrize(
    "ask",
    [
        sdk.step_packages,
        sdk.scoped_packages,
        sdk.selected_files,
        sdk.packages_reached_by_tests,
    ],
)
def test_a_question_about_the_running_step_refuses_where_none_runs(
    tmp_path: Path, ask: Callable[[], object]
) -> None:
    with (
        bind_workshop_host(tmp_path),
        pytest.raises(sdk.SdkError, match="and none runs here") as refused,
    ):
        ask()
    assert refused.value.code == "invalid_payload"


def test_stubs_that_cannot_be_written_fail_with_the_reason(tmp_path: Path) -> None:
    _write(tmp_path / "workshop.toml", "[toolroom]\nrequires = 7\n")
    with bind_workshop_host(tmp_path), pytest.raises(Failed):
        sdk.write_tool_stubs(tmp_path, "python", default="stubs")


def test_a_table_that_does_not_read_leaves_the_stubs_where_they_go_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery import toolroom

    def refuse(_root: Path) -> NoReturn:
        raise toolroom.TableError("broken", code="invalid_toml")

    monkeypatch.setattr(toolroom, "read_table", refuse)
    with bind_workshop_host(tmp_path):
        assert sdk.tool_stub_directory(tmp_path, "python", default="stubs") == "stubs"


# How often a host discovers.


def test_a_bound_host_discovers_packages_once_for_every_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    walks = _count_walks(monkeypatch)
    with bind_workshop_host(root):
        first = sdk.discover_packages(root)
        assert [package.name for package in first] == ["alpha", "beta", "core"]
        for package in first:
            sdk.read_package_contract(package)
            sdk.extension_set(package)
            sdk.answer("workshop.package", package.path)
        sdk.raw_packages(root)
        sdk.tested_packages(root, [package.path for package in first])
        sdk.harness_packages(root)
        sdk.reads_outside_reach(root, "packages/alpha", sdk.Footprint())
        assert sdk.discover_packages(root) == first
    assert len(walks) == 1


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda root: _write(root / "packages/new/workshop.toml", 'name = "new"\n'),
            id="a package is added",
        ),
        pytest.param(
            lambda root: _write(
                root / "packages/core/workshop.toml", 'name = "renamed"\n'
            ),
            id="a contract is edited",
        ),
        pytest.param(
            lambda root: (root / "packages/alpha/workshop.toml").rename(
                root / "packages/alpha/gone.txt"
            ),
            id="a contract is gone",
        ),
    ],
)
def test_a_host_discovers_again_once_the_packages_files_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Callable[[Path], object]
) -> None:
    root = _workspace(tmp_path)
    (root / "packages" / "alpha" / "src").mkdir()

    def names() -> list[str] | str:
        try:
            return [package.name for package in sdk.discover_packages(root)]
        except ValueError as refused:
            return str(refused)

    walks = _count_walks(monkeypatch)
    with bind_workshop_host(root) as host:
        before = names()
        graph = host.graph(root) if isinstance(before, list) else None
        walks.clear()
        assert names() == before
        change(root)
        after = names()
        assert after != before
        assert len(walks) >= 1
        walks.clear()
        if isinstance(after, list):
            assert names() == after
            assert walks == []
            assert host.graph(root) is not graph
    assert after == _names_now(root)


def _names_now(root: Path) -> list[str] | str:
    try:
        return [package.name for package in _packages.discover_packages(root)]
    except ValueError as refused:
        return str(refused)


def test_a_host_sees_a_directory_become_a_package(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    (root / "packages" / "new").mkdir()
    with bind_workshop_host(root):
        with pytest.raises(ValueError, match=r"new: no workshop\.toml"):
            sdk.discover_packages(root)
        _write(root / "packages/new/workshop.toml", 'name = "new"\n')
        assert len(sdk.discover_packages(root)) == 4


def test_a_file_a_package_holds_below_its_top_starts_no_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    with bind_workshop_host(root):
        sdk.discover_packages(root)
        walks = _count_walks(monkeypatch)
        _write(root / "packages/core/src/b.txt", "b\n")
        _write(root / ".hidden", "x\n")
        sdk.discover_packages(root)
    assert walks == []


def test_the_graph_and_a_suite_s_reach_are_made_once(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    with bind_workshop_host(root) as host, host._packages_once():
        assert host.graph(root) is host.graph(root)
        assert host.graph(root) is not host.graph(root, harnesses=False)
        reach = host.test_reach(root, "packages/alpha")
        assert host.test_reach(root, "packages/alpha") is reach
        assert host.test_reach(root, "tests") == host.graph(root).nodes


# The answers a workspace gives.


def test_the_workspace_s_answers_are_the_workshop_s_own(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    alpha = _package(root, "alpha")
    with bind_workshop_host(root):
        assert sdk.discover_packages(root) == _packages.discover_packages(root)
        assert sdk.raw_packages(root) == _packages.raw_packages(root)
        assert sdk.package_directories(root) == _packages.package_directories(root)
        assert sdk.package_roots(root) == ("packages",)
        assert sdk.workspace_suite(root) == _packages.workspace_suite(root)
        assert sdk.extension_set(alpha) == _composition.extension_set(alpha)
        assert sdk.contributions_for("docs", root) == {}
        assert sdk.holds_runtime_language(alpha) is False
        assert sdk.is_platform_neutral(alpha) is _packages.is_platform_neutral(alpha)
        assert sdk.file_category(alpha, "packages/alpha/src/a.py")
        assert sdk.neighbours((alpha,)) == _packages.neighbours((alpha,))
        assert sdk.read_contract(root) == _contract.read_contract(root)
        assert sdk.load_contract_unjudged(root / "workshop.toml")["ci"] == {
            "runners": ["linux", "mac"]
        }
        assert sdk.read_package_contract(alpha)["name"] == "alpha"
        merged = sdk.effective_package_contract(root, alpha)
        assert merged["tests"] == {"selection": "off", "reads": ["a.txt"]}
        assert sdk.effective_package_contract(
            root, alpha, include_package=False
        ) == _contract.effective_package_contract(root, alpha, include_package=False)
        assert sdk.effective_package_contract(
            None, alpha
        ) == _contract.effective_package_contract(None, alpha)
        # A contract the caller has read already stands in for the file.
        given = sdk.effective_package_contract(
            root,
            alpha,
            root_contract={"tests": {"selection": "on"}},
            package_contract={"name": "alpha"},
        )
        assert given == _contract.effective_package_contract(
            root,
            alpha,
            root_contract={"tests": {"selection": "on"}},
            package_contract={"name": "alpha"},
        )
        assert given != merged
        contract = sdk.package_file_bytes(root, alpha.directory, "workshop.toml")
        assert contract is not None and contract.startswith(b'name = "alpha"')
        assert sdk.is_sparse_checkout(root) is False
        assert sdk.sparse_file_bytes(root, "nothing.txt") is None
        assert sdk.sparse_head_blobs(
            root, roots=("packages/core",), filenames=("workshop.toml",)
        ) == _packages.sparse_head_blobs(
            root, roots=("packages/core",), filenames=("workshop.toml",)
        )
        files, directories = sdk.tracked_repo_paths(root)
        assert "packages/core/src/a.txt" in files
        assert "packages/core/src" in directories
        assert sdk.dir_listing_digest(
            root, "packages/core/src"
        ) == _footprint.dir_listing_digest(root, "packages/core/src")
        found = sdk.piece_digests(root, [("workshop.toml", "ci")])
        assert set(found) == {("workshop.toml", "ci")}
        assert sdk.graph_changed(root, ["packages/core/workshop.toml"]) is True
        assert sdk.graph_changed(root, ["packages/core/src/a.txt"]) is False
        assert dict(sdk.shipped_content(root)) == dict(
            _extensions.shipped_content(root)
        )
        assert sdk.default_runners(root) == ("linux", "mac")
        assert sdk.allowed_runners(root) == ("linux", "mac")
        assert (
            sdk.head_tree_id(root) == git.run(root, "rev-parse", "HEAD^{tree}").strip()
        )
        assert sdk.cooldown_exemptions(
            root
        ) == _dependencies.dependencies_exclude_newer_allow(root)
        assert [
            (prose.extension, prose.name, prose.section, prose.text)
            for prose in sdk.human_guidance(root)
        ] == [
            (prose.extension, prose.name, prose.section, prose.text(root, _prose.HUMAN))
            for prose in _prose.guidance(root, _prose.HUMAN)
        ]
        assert sdk.destinations(root, "pages") == ()


def test_a_scalar_of_a_package_s_contract_is_rewritten(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    contract = root / "packages/alpha/workshop.toml"
    with bind_workshop_host(root):
        assert sdk.rewrite_package_scalar(contract, "tests", "selection", '"on"')
        assert _contract.load_contract(contract)["tests"]["selection"] == "on"
        assert sdk.rewrite_package_scalar(contract, "tests", "selection", None)
    assert "selection" not in _contract.load_contract(contract)["tests"]


def test_a_host_reads_one_section_of_a_toml_file(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    contract = "packages/alpha/workshop.toml"
    with bind_workshop_host(root) as host:
        assert host.read_toml_section(contract, "name") == "alpha"
        assert host.read_toml_section(contract, "gone", default=3) == 3
        assert host.read_toml_section(contract)["name"] == "alpha"
        assert host.read_toml_section("packages/gone.toml", "name") is None


def test_what_a_suite_is_tested_with_follows_the_graph(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    with bind_workshop_host(root):
        tested = sdk.tested_packages(root, ["packages/alpha", "packages/core"])
        assert tested["packages/alpha"] == (
            "packages/alpha",
            "packages/beta",
            "packages/core",
        )
        assert tested["packages/core"] == ("packages/core",)
        # A caller that knows its own packages and edges is answered from those.
        core = _package(root, "core")
        named = replace(core, depends=())
        assert sdk.tested_packages(
            root, ["packages/core"], packages=[named], edges={"packages/core": ()}
        ) == {"packages/core": ("packages/core",)}
        outside = sdk.reads_outside_reach(
            root,
            "packages/core",
            sdk.Footprint(
                files={"packages/alpha/workshop.toml": "1", "packages/core/a.txt": "2"}
            ),
        )
        assert set(outside) == {"packages/alpha/workshop.toml"}
        assert outside["packages/alpha/workshop.toml"].startswith("packages/alpha:")
        assert sdk.harness_packages(root) == frozenset()


def test_a_harness_s_owner_is_named_where_another_suite_uses_it() -> None:
    core = _graph.node_id("packages/core", _graph.PART_TEST_HARNESS)
    graph = SimpleNamespace(
        edges=(SimpleNamespace(target=core), SimpleNamespace(target="x:source"))
    )
    assert _graph.harness_owners(graph) == {"packages/core"}  # type: ignore[arg-type]
    assert _graph._owning_package("packages/core/part", {"packages/core"}) == (
        "packages/core"
    )
    assert _graph._owning_package("packages/other", {"packages/core"}) == ""


def test_the_tools_of_an_extension_are_those_of_all_it_requires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def declared(**given: Any) -> Any:
        plain: dict[str, Any] = {
            "requires": (),
            "tools": (),
            "phases": {},
            "target_tools": {},
            "platform_neutral": False,
        }
        return SimpleNamespace(**{**plain, **given})

    installed = {
        "a": declared(requires=("b", "gone"), tools=("one",), platform_neutral=True),
        "b": declared(
            requires=("a",),
            phases={"lint": (SimpleNamespace(tools=("two",)),)},
            target_tools={"docs": ("three",)},
        ),
    }
    monkeypatch.setattr(_extensions, "installed_declaration", installed.get)
    with bind_workshop_host(tmp_path):
        assert sdk.extension_tools(["a"]) == {"one", "two", "three"}
        assert sdk.platform_neutral_extensions(["a", "b", "gone"]) == {"a"}


# The answers a running step gives.


def _step(root: Path, **given: Any) -> tuple[PhaseContext, StepRecord]:
    record = StepRecord(phase="lint", step="demo", run=lambda _ctx: None)
    core = _package(root, "core")
    view = PhaseContext(
        root=root,
        packages=(core, _package(root, "beta")),
        package=core,
        phase="lint",
        step="lint.demo",
        _steps={"lint.demo": record},
        **given,
    )
    return view, record


def test_a_running_step_asks_about_its_own_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    chosen: list[frozenset[str] | None] = [None]
    monkeypatch.setattr(_steps, "selected_files", lambda _view: chosen[0])
    seen: list[object] = []

    def whole(step: sdk.StepInput) -> sdk.UnitResult:
        core = sdk.step_package(step)
        seen.append([package.name for package in sdk.step_packages()])
        seen.append(sdk.selected_files())
        seen.append(sdk.claimed_files(core))
        seen.append(sdk.packages_reached_by_tests())
        return sdk.judged(step)

    view, record = _step(root)
    _sdk_host.invoke_step_body(view, record, whole)
    assert seen == [["core", "beta"], None, (), frozenset()]

    seen.clear()
    chosen[0] = frozenset({"packages/core/src/a.txt"})
    claimed = root / "packages/core/src/a.txt"
    monkeypatch.setattr(
        _steps, "claimed_files", lambda _rec, _view, _path: (str(claimed),)
    )
    view, record = _step(
        root,
        files=("packages/core/src/a.txt",),
        subset=(_package(root, "core"),),
        tests={"packages/core": (), "packages/beta": ()},
        examples=("packages/beta",),
    )
    _sdk_host.invoke_step_body(view, record, whole)
    assert seen[1:] == [chosen[0], (claimed,), frozenset({"packages/core"})]


# The answers that reach a forge, a store or an index: each is handed on whole.


class Handed(NamedTuple):
    """One question handed on to a function of the workshop.

    Attributes:
        call: Asks it, given the workspace and a package.
        function: The function that answers it, by its module and name.
        gives: What that function returns.
        returns: What the guest receives.
        given: The keyword arguments the function must be called with.
    """

    call: Callable[[Path, sdk.Package], object]
    function: str
    gives: object
    returns: object
    given: Mapping[str, object] = {}


MEMBER = SimpleNamespace(tree="t1", batch_tree="t2")
STUBS = sdk.ToolStubs(out_dir="stubs", written=("git",))
SCOPE = sdk.LegScope("full")
PLAN = sdk.NarrowedPlan(tier="narrow", tree="t1")
VERIFIED = sdk.VerifiedPlan(tree="t1", branch="feat/x", run="7")
BRANCH = sdk.VerifiedBranch(branch="feat/x")

HANDED: dict[str, Handed] = {
    "ci run": Handed(lambda _r, _p: sdk.ci_run(), "_ci_context.ci_run", RUN, RUN),
    "check legs": Handed(
        lambda r, _p: sdk.check_legs(r), "_triggers.check_legs", ["a"], ["a"]
    ),
    "optional legs": Handed(
        lambda r, _p: sdk.optional_check_legs(r),
        "_triggers.optional_check_legs",
        ["b"],
        ["b"],
    ),
    "skipped runners": Handed(
        lambda r, _p: sdk.skipped_runners(r),
        "_degrade.active_degraded_runners",
        (SimpleNamespace(runner="mac"), SimpleNamespace(runner="mac")),
        frozenset({"mac"}),
    ),
    "planned skips": Handed(
        lambda r, _p: sdk.planned_skipped_runners(r, "7", expected_tree="t1"),
        "_shard.read_degraded_runners",
        (("mac",), ""),
        (("mac",), ""),
        {"expected_tree": "t1"},
    ),
    "main policy": Handed(
        lambda r, _p: sdk.main_check_policy(r),
        "_triggers.main_check_policy",
        "never",
        "never",
    ),
    "leg scope": Handed(
        lambda r, _p: sdk.leg_scope(r), "_scope.leg_scope", SCOPE, SCOPE
    ),
    "leg files": Handed(
        lambda r, p: sdk.filter_test_files_for_leg(r, p, ("a", "b"), run=RUN, leg="l"),
        "_runners.filter_test_files_for_leg",
        (("a",), ("b",)),
        (("a",), ("b",)),
        {"run": RUN, "leg": "l"},
    ),
    "verified plan": Handed(
        lambda r, _p: sdk.read_verified_plan(r, "7"),
        "_shard.read_verified_plan",
        (VERIFIED, ""),
        (VERIFIED, ""),
    ),
    "narrowed plan": Handed(
        lambda r, _p: sdk.read_narrowed_plan(r, "7"),
        "_shard.read_narrowed_plan",
        (PLAN, ""),
        (PLAN, ""),
    ),
    "no batch member": Handed(
        lambda r, _p: sdk.batch_member(r, None),
        "_proved.is_superseded_batch_member",
        (None, False),
        None,
        {"run": None},
    ),
    "batch member": Handed(
        lambda r, _p: sdk.batch_member(r, RUN),
        "_proved.is_superseded_batch_member",
        (MEMBER, True),
        sdk.BatchMember(tree="t1", batch_tree="t2", superseded=True),
        {"run": RUN},
    ),
    "verified branch": Handed(
        lambda r, _p: sdk.verified_branch(r), "_scope.verified_branch", BRANCH, BRANCH
    ),
    "section": Handed(
        lambda r, _p: sdk.leave_section(r, "python", {"packages/core": 1.0}, unit="%"),
        "_metrics.leave_section",
        "left",
        "left",
        {"unit": "%"},
    ),
    "repository": Handed(
        lambda r, _p: sdk.forge_repository(r),
        "_forge_lane.forge_repository",
        "acme/demo",
        "acme/demo",
    ),
    "registries": Handed(
        lambda r, _p: sdk.resolve_registries(r, "python"),
        "_registries.resolve_registries",
        (TARGET,),
        (TARGET,),
    ),
    "upload": Handed(
        lambda r, p: sdk.upload_release_assets(
            r, package=p, version="1", files=(Path("/a.whl"),), body="notes"
        ),
        "_release_store.upload_release_assets",
        True,
        True,
        {"version": "1", "files": [Path("/a.whl")], "body": "notes"},
    ),
    "restore": Handed(
        lambda r, _p: sdk.restore_release_assets(
            r,
            kind="python",
            package_name="core",
            version="1",
            dest=Path("/d"),
            target=TARGET,
        ),
        "_release_store.restore_release_assets",
        [Path("/d/a.whl")],
        (Path("/d/a.whl"),),
        {"target": TARGET, "dest": Path("/d"), "wanted_names": ()},
    ),
    "deploy": Handed(
        lambda r, _p: sdk.deploy_destination(
            r, sdk.Destination("site", "pages", "github", "normal")
        ),
        "_destinations.deploy_destinations",
        None,
        None,
        {"target": "site", "kind": "pages"},
    ),
    "phase": Handed(
        lambda r, _p: sdk.run_phase(r, "docs", outputs=("site/",)),
        "_phases.run_phase",
        None,
        None,
        {"outputs": ("site/",)},
    ),
    "option": Handed(
        lambda _r, p: sdk.step_option("test.pytest", p, "parallel"),
        "_steps.step_option",
        True,
        True,
    ),
}


@pytest.mark.parametrize("name", HANDED)
def test_a_question_is_handed_on_with_its_arguments(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed = HANDED[name]
    root = _workspace(tmp_path)
    called: list[dict[str, object]] = []

    def function(*_args: object, **given: object) -> object:
        called.append(given)
        return handed.gives

    monkeypatch.setattr(f"livery.workshop.{handed.function}", function)
    with bind_workshop_host(root):
        assert handed.call(root, _package(root, "core")) == handed.returns
    assert len(called) == 1
    assert {key: called[0][key] for key in handed.given} == dict(handed.given)


def test_what_a_step_judged_and_skipped_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[object] = []
    monkeypatch.setattr(_phases, "record_target_verdicts", recorded.append)
    monkeypatch.setattr(_phases, "mark_unit_skipped", lambda: recorded.append("skip"))
    with bind_workshop_host(tmp_path):
        sdk.record_target_verdicts({"packages/core": "ok"})
        sdk.mark_unit_skipped()
    assert recorded == [{"packages/core": "ok"}, "skip"]


def test_a_destination_says_whether_this_run_publishes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def item(mode: str, spec: object) -> SimpleNamespace:
        return SimpleNamespace(
            name="site",
            kind="pages",
            effective_provider="p",
            mode=mode,
            skip_reason="",
            provider_spec=spec,
        )

    found = [
        item("local", None),
        item("normal", None),
        item("normal", SimpleNamespace(main="m:f", isolated=False)),
        item("normal", SimpleNamespace(main="m:f", isolated=True)),
    ]
    monkeypatch.setattr(
        "livery.workshop._destinations.resolve_destinations", lambda _r, kind: found
    )
    with bind_workshop_host(tmp_path):
        here = [one.published_here for one in sdk.destinations(tmp_path, "pages")]
    assert here == [True, False, True, False]


def test_a_release_s_versions_are_read_from_the_target_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets: list[object] = []

    class Registry:
        def __init__(self, _root: Path, *, target: object) -> None:
            targets.append(target)

        def versions(self, name: str) -> tuple[str, ...]:
            return (name,)

    monkeypatch.setattr("livery.workshop._release_store.ReleaseRegistry", Registry)
    with bind_workshop_host(tmp_path):
        assert sdk.ReleaseRegistry(tmp_path, target=TARGET).versions("a") == ("a",)
    assert targets == [TARGET]


def test_the_state_store_s_records_answer_by_branch_and_by_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    batch = SimpleNamespace(lookup_bases=lambda: ("main", "feat/x"))
    found: list[tuple[object, str]] = [(None, "nothing recorded")]
    monkeypatch.setattr(
        "livery.workshop._proved.read_batch_provenance", lambda _r, _b: found[0]
    )
    monkeypatch.setattr(
        "livery.workshop._proved.read_proved_tree", lambda _r, _t, store: found[0]
    )
    with bind_workshop_host(root):
        assert sdk.batch_record_bases(root, "queue/b") == ()
        assert sdk.proved_tree_branch(root, "t1") == ""
        found[0] = (batch, "")
        assert sdk.batch_record_bases(root, "queue/b") == ("main", "feat/x")
        found[0] = (SimpleNamespace(branch="feat/x"), "")
        assert sdk.proved_tree_branch(root, "t1") == "feat/x"
        assert sdk.proved_tree_branch(root, "") == ""
        assert set(sdk.state_store_settings(root)) == {
            "in_ci",
            "identity",
            "snapshot_variable",
            "prog",
        }


def test_a_locked_program_is_found_and_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = tmp_path / "rustc"
    where: list[Path | None] = [None]
    monkeypatch.setattr(
        "livery.workshop._tools.try_deployed_tool", lambda _r, _t, _b: where[0]
    )
    monkeypatch.setattr(
        "livery.workshop._tools.deployed_tool",
        lambda _r, _t, _b, undeployed_name: program,
    )
    monkeypatch.setattr(
        "livery.workshop._tools.locked_tool_versions", lambda _r: {"rust": "1.0"}
    )
    with bind_workshop_host(tmp_path) as host:
        assert sdk.try_deployed_tool(tmp_path, "rust") is None
        assert host.recorder.native_tool_versions == {}
        where[0] = program
        assert sdk.try_deployed_tool(tmp_path, "rust") == program
        assert sdk.deployed_tool(tmp_path, "rust", undeployed_name="rustc") == program
        assert host.recorder.native_tool_versions == {"rust": "1.0"}


def test_the_stubs_of_the_locked_tools_are_written_and_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[dict[str, object]] = []

    def write(_root: Path, _language: str, **options: object) -> sdk.ToolStubs:
        given.append(options)
        return STUBS

    monkeypatch.setattr("livery.toolroom.write_target_stubs", write)
    monkeypatch.setattr(
        "livery.toolroom.check_target_stubs", lambda _r, _l, default_dir: (1, "s", "")
    )
    monkeypatch.setattr(
        "livery.toolroom.target_stubs_current", lambda _r, _l, default_dir: "stale"
    )
    with bind_workshop_host(tmp_path):
        assert (
            sdk.write_tool_stubs(
                tmp_path, "python", default="stubs", banner="# b", offline=True
            )
            == STUBS
        )
        assert sdk.check_tool_stubs(tmp_path, "python", default="stubs") == (1, "s", "")
        assert sdk.tool_stubs_current(tmp_path, "python", default="stubs") == "stale"
        assert sdk.tool_stub_directory(tmp_path, "python", default="stubs") == "stubs"
    assert given[0]["default_dir"] == "stubs"
    assert (given[0]["offline"], given[0]["banner"]) == (True, "# b")


def test_every_question_the_sdk_asks_has_an_answer() -> None:
    """Each ``ask_workspace`` name in the SDK is a question the host knows."""
    source = Path(sdk.__file__).parent
    import re

    asked = {
        name
        for path in source.glob("*.py")
        for name in re.findall(
            r'ask_workspace\(\s*"([a-z-]+)"', path.read_text(encoding="utf-8")
        )
    }
    host = Path(_sdk_host.__file__).read_text(encoding="utf-8")
    unknown = {
        name
        for name in asked
        if f"workshop.{name}" not in _sdk_questions.QUESTIONS
        and f'"workshop.{name}"' not in host
    }
    assert asked
    assert unknown == set()


# The functions an extension's answer holds.


@dataclass(frozen=True)
class Answered:
    """An answer that holds a function beside data."""

    name: str
    run: Callable[[], str]


def test_a_function_in_an_answer_runs_with_a_host_bound(tmp_path: Path) -> None:
    def where() -> str:
        return str(sdk.workspace_dir())

    bound = _sdk_host.bound_answer(
        {"a": (where, 1), "b": Answered("n", where)}, root=tmp_path, extension=""
    )
    assert sdk.bound_host() is None
    assert bound["a"][0]() == str(tmp_path)
    assert bound["a"][1] == 1
    assert (bound["b"].name, bound["b"].run()) == ("n", str(tmp_path))
    call = bound["a"][0]
    assert (call.__wrapped__, call.__name__) == (where, "where")
    assert _sdk_host.bound_answer(call, root=tmp_path, extension="x") is call
    plain = {"x": [1, "y"]}
    assert _sdk_host.bound_answer(plain, root=tmp_path, extension="") is plain
    assert _sdk_host.bound_answer(Answered, root=tmp_path, extension="") is Answered
    kinds = (Answered, "text")
    assert _sdk_host.bound_answer(kinds, root=tmp_path, extension="") is kinds


def test_an_object_in_an_answer_keeps_its_methods_bound(tmp_path: Path) -> None:
    class Probe:
        def versions(self, _name: str) -> tuple[str, ...]:
            return (str(sdk.workspace_dir()),)

    class Notes:
        title = "notes"

        def registry(self) -> Probe:
            return Probe()

        def entry(self) -> str:
            return str(sdk.workspace_dir())

    inner = Notes()
    bound = _sdk_host._BoundObject(inner, tmp_path, "")
    assert bound.title == "notes"
    assert bound.entry() == str(tmp_path)
    assert bound.registry().versions("x") == (str(tmp_path),)
    again = _sdk_host._BoundObject(inner, tmp_path, "")
    assert bound == again and hash(bound) == hash(again)
    assert bound != inner


def test_a_declared_function_is_called_with_a_host_for_its_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    core = _package(root, "core")
    outside = tmp_path / "outside"
    outside.mkdir()

    def where(*_args: object) -> str:
        return str(sdk.workspace_dir()) if sdk.is_host_bound() else "unbound"

    reference = _declaration.Reference("acme.demo", "where")
    monkeypatch.setattr(_declaration.Reference, "resolve", lambda _self: where)
    monkeypatch.chdir(outside)
    assert reference() == "unbound"
    assert reference(root / "packages") == str(root)
    assert reference(core) == str(root)
    assert reference(SimpleNamespace(root=root)) == str(root)
    with bind_workshop_host(outside):
        assert reference(core) == str(outside)
    monkeypatch.chdir(root)
    assert reference() == str(root)
    assert reference("text") == str(root)
    assert _sdk_host.call_reference(where, root, 1) == str(root)


def test_a_step_named_for_another_extension_shares_the_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path)
    view, _record = _step(root)
    walks = _count_walks(monkeypatch)
    with bind_workshop_host(root, view=view, extension="a") as host:
        sdk.discover_packages(root)
        with _sdk_host._bind_for_extension(root, "a"):
            assert sdk.bound_host() is host
        with _sdk_host._bind_for_extension(root, "b"):
            other = sdk.bound_host()
            assert other is not host
            assert isinstance(other, _sdk_host.WorkshopSdkHost)
            assert (other.extension, other.recorder) == ("b", host.recorder)
            sdk.discover_packages(root)
    assert len(walks) == 1
    guest = sdk.testing.MemoryHost()
    with guest.bind(), _sdk_host._bind_for_extension(root, "b"):
        assert sdk.bound_host() is guest


def test_a_question_about_another_workspace_names_its_root(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    other = tmp_path / "other"
    _write(other / "workshop.toml", '[workspace]\nname = "o"\nextensions = []\n')
    _write(other / "packages/solo/workshop.toml", 'name = "solo"\n')
    with bind_workshop_host(other):
        assert [p.name for p in sdk.discover_packages(other)] == ["solo"]
        names = [p.name for p in sdk.discover_packages(root)]
        assert names == ["alpha", "beta", "core"]
        info = sdk.ask_workspace("parts:runner-info", root)
        assert set(info["package_runners"]) == {
            "packages/alpha",
            "packages/beta",
            "packages/core",
        }
