"""What each guest function asks the bound host, and what it makes of the answer."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from livery import workshop_sdk as sdk
from livery.workshop_sdk import _ci, _host, _release, _steps, _tools, _workspace
from livery.workshop_sdk.testing import MemoryHost

WS = Path("/ws")
CORE = sdk.Package(WS / "packages" / "core", "packages/core", "acme-core", ())
#: A package whose directory does not end with its path, so it names no root.
LOOSE = sdk.Package(Path("/else/where"), "packages/loose", "loose", ())
STEP = sdk.StepInput(
    target="packages/core", config={"phase_inputs": {"wheel": "core.whl"}}
)
RUN = sdk.RunContext("github", "7", "push", "refs/heads/main")
TARGET = sdk.RegistryTarget(kind="python", url="https://index.example")
EDGE = sdk.ManifestEdge("packages/base", "runtime")
DESTINATION = sdk.Destination("site", "pages", "github", "normal")
STUBS = sdk.ToolStubs(out_dir="stubs", written=("git",))
GUIDANCE = sdk.Guidance("python", "python", "testing", "Run it.")
SCOPE = sdk.LegScope("full", leg="check-a")
PLAN = sdk.NarrowedPlan(tier="narrow", tree="t1")
VERIFIED = sdk.VerifiedPlan(tree="t1", branch="feat/x", run="7")
BRANCH = sdk.VerifiedBranch(branch="feat/x")
MEMBER = sdk.BatchMember(tree="t1", batch_tree="t2")
NEIGHBOURS = sdk.Neighbours(owners={"acme.core": CORE.path}, by_path={CORE.path: CORE})
NOW = datetime(2026, 1, 2, tzinfo=UTC)


class Case(NamedTuple):
    """One call of a guest function.

    Attributes:
        call: Calls the function.
        query: The question it asks, without the ``workshop.`` prefix.
        payload: What the question is asked with.
        answer: What the host answers.
        returns: What the function makes of the answer.
    """

    call: Callable[[], object]
    query: str
    payload: dict[str, Any]
    answer: Any
    returns: object


def _native(path: str) -> str:
    """Return *path* as this platform spells it, as a question carries it."""
    return str(Path(path))


def _about(what: str = "/ws", **rest: Any) -> dict[str, Any]:
    return {"root": _native(what), **rest}


CASES: tuple[Case, ...] = (
    # The workspace.
    Case(
        lambda: sdk.discover_packages(WS), "package-records", _about(), [CORE], (CORE,)
    ),
    Case(
        lambda: sdk.raw_packages(WS),
        "package-records",
        _about(manifests=False),
        [CORE],
        (CORE,),
    ),
    Case(
        lambda: sdk.package_directories(WS),
        "package-directories",
        _about(),
        [_native("/ws/packages/core")],
        (CORE.directory,),
    ),
    Case(
        lambda: sdk.package_roots(WS),
        "package-roots",
        _about(),
        ["packages"],
        ("packages",),
    ),
    Case(lambda: sdk.workspace_suite(WS), "own-suite", _about(), CORE, CORE),
    Case(lambda: sdk.workspace_suite(WS), "own-suite", _about(), None, None),
    Case(
        lambda: sdk.extension_set(CORE),
        "extension-set",
        _about(package=CORE),
        ["python"],
        ("python",),
    ),
    Case(
        lambda: sdk.extension_set(LOOSE),
        "extension-set",
        _about("/else/where", package=LOOSE),
        [],
        (),
    ),
    Case(
        lambda: sdk.platform_neutral_extensions({"b", "a"}),
        "platform-neutral-extensions",
        _about(".", names=["a", "b"]),
        ["a"],
        frozenset({"a"}),
    ),
    Case(
        lambda: sdk.extension_tools({"b", "a"}),
        "extension-tools",
        _about(".", names=["a", "b"]),
        ["git"],
        frozenset({"git"}),
    ),
    Case(
        lambda: sdk.contributions_for("docs", WS),
        "contributions",
        _about(target="docs"),
        {"rust": {"pages": ["a"]}},
        {"rust": {"pages": ["a"]}},
    ),
    Case(
        lambda: sdk.holds_runtime_language(CORE),
        "holds-runtime-language",
        _about(package=CORE),
        True,
        True,
    ),
    Case(
        lambda: sdk.is_platform_neutral(CORE),
        "is-platform-neutral",
        _about(package=CORE),
        False,
        False,
    ),
    Case(
        lambda: sdk.file_category(CORE, "src/a.py"),
        "file-category",
        _about(package=CORE, path="src/a.py"),
        "sources",
        "sources",
    ),
    Case(
        lambda: sdk.neighbours((CORE,)),
        "neighbours",
        _about(packages=(CORE,)),
        NEIGHBOURS,
        NEIGHBOURS,
    ),
    Case(
        lambda: sdk.neighbours(()),
        "neighbours",
        _about(".", packages=()),
        NEIGHBOURS,
        NEIGHBOURS,
    ),
    Case(
        lambda: sdk.read_contract(WS),
        "directory-contract",
        _about(),
        {"ci": {}},
        {"ci": {}},
    ),
    Case(
        lambda: sdk.load_contract_unjudged(WS / "workshop.toml"),
        "unjudged-contract",
        _about(file="workshop.toml"),
        {"odd": 1},
        {"odd": 1},
    ),
    Case(
        lambda: sdk.read_package_contract(CORE),
        "package-contract",
        _about(package=CORE),
        {"name": "x"},
        {"name": "x"},
    ),
    Case(
        lambda: sdk.effective_package_contract(WS, CORE, include_package=False),
        "effective-package-contract",
        _about(package=CORE, include_package=False, inherits=True),
        {},
        {},
    ),
    Case(
        lambda: sdk.effective_package_contract(None, CORE),
        "effective-package-contract",
        _about(package=CORE, include_package=True, inherits=False),
        {},
        {},
    ),
    Case(
        lambda: sdk.effective_package_contract(
            WS, CORE, root_contract={}, package_contract={"name": "x"}
        ),
        "effective-package-contract",
        _about(
            package=CORE,
            include_package=True,
            inherits=True,
            root_contract={},
            package_contract={"name": "x"},
        ),
        {"name": "x"},
        {"name": "x"},
    ),
    Case(
        lambda: sdk.package_file_bytes(WS, CORE.directory, "a.toml"),
        "package-file",
        _about(directory=_native("/ws/packages/core"), filename="a.toml"),
        b"x",
        b"x",
    ),
    Case(
        lambda: sdk.package_file_bytes(WS, CORE.directory, "a.toml"),
        "package-file",
        _about(directory=_native("/ws/packages/core"), filename="a.toml"),
        None,
        None,
    ),
    Case(
        lambda: sdk.is_sparse_checkout(WS), "is-sparse-checkout", _about(), True, True
    ),
    Case(
        lambda: sdk.sparse_file_bytes(WS, "a"),
        "sparse-file",
        _about(path="a"),
        b"x",
        b"x",
    ),
    Case(
        lambda: sdk.sparse_file_bytes(WS, "a"),
        "sparse-file",
        _about(path="a"),
        None,
        None,
    ),
    Case(
        lambda: sdk.sparse_head_blobs(WS, roots=("packages",), filenames={"b", "a"}),
        "sparse-files",
        _about(roots=["packages"], filenames=["a", "b"]),
        {"a": b"x"},
        {"a": b"x"},
    ),
    Case(
        lambda: sdk.tracked_repo_paths(WS),
        "tracked-paths",
        _about(),
        [["a/b"], ["a"]],
        (frozenset({"a/b"}), frozenset({"a"})),
    ),
    Case(
        lambda: sdk.dir_listing_digest(WS, "src"),
        "listing-digest",
        _about(directory="src"),
        "d1",
        "d1",
    ),
    Case(
        lambda: sdk.piece_digests(WS, [("b", "x"), ("a", "y"), ("b", "x")]),
        "piece-digests",
        _about(pieces=[("a", "y"), ("b", "x")]),
        ["d1", "d2"],
        {("a", "y"): "d1", ("b", "x"): "d2"},
    ),
    Case(
        lambda: sdk.rewrite_package_scalar(
            CORE.directory / "workshop.toml", "coverage", "floor", "90"
        ),
        "rewrite-package-scalar",
        _about(
            _native("/ws/packages/core"),
            file=_native("/ws/packages/core/workshop.toml"),
            section="coverage",
            key="floor",
            value="90",
        ),
        True,
        True,
    ),
    Case(
        lambda: sdk.graph_changed(WS, {"b", "a"}),
        "graph-changed",
        _about(changed=["a", "b"]),
        True,
        True,
    ),
    Case(
        lambda: sdk.shipped_content(WS),
        "content-directories",
        _about(),
        [["rust", _native("/x/rust")]],
        (("rust", Path("/x/rust")),),
    ),
    Case(
        lambda: sdk.human_guidance(WS),
        "human-guidance",
        _about(),
        [GUIDANCE],
        (GUIDANCE,),
    ),
    # The CI run.
    Case(sdk.ci_run, "ci-run", {}, RUN, RUN),
    Case(sdk.ci_run, "ci-run", {}, None, None),
    Case(lambda: sdk.python_matrix(WS), "python-matrix", _about(), ["3.14"], ["3.14"]),
    Case(lambda: sdk.check_legs(WS), "check-legs", _about(), ["a"], ["a"]),
    Case(
        lambda: sdk.optional_check_legs(WS),
        "check-legs",
        _about(optional=True),
        ["b"],
        ["b"],
    ),
    Case(lambda: sdk.default_runners(WS), "runners", _about(), ["linux"], ("linux",)),
    Case(
        lambda: sdk.allowed_runners(WS),
        "runners",
        _about(optional=True),
        ["linux"],
        ("linux",),
    ),
    Case(
        lambda: sdk.skipped_runners(WS),
        "skipped-runners",
        _about(),
        ["mac"],
        frozenset({"mac"}),
    ),
    Case(
        lambda: sdk.planned_skipped_runners(WS, "7", expected_tree="t1"),
        "planned-skipped-runners",
        _about(run_id="7", expected_tree="t1"),
        [["mac"], "why"],
        (("mac",), "why"),
    ),
    Case(
        lambda: sdk.main_check_policy(WS),
        "main-check-policy",
        _about(),
        "always",
        "always",
    ),
    Case(lambda: sdk.leg_scope(WS), "leg-scope", _about(), SCOPE, SCOPE),
    Case(
        lambda: sdk.filter_test_files_for_leg(WS, CORE, ("a", "b"), run=RUN, leg="l"),
        "leg-test-files",
        _about(package=CORE, files=["a", "b"], run=RUN, leg="l"),
        [["a"], ["b"]],
        (("a",), ("b",)),
    ),
    Case(
        lambda: sdk.read_verified_plan(WS, "7"),
        "verified-plan",
        _about(run_id="7"),
        [VERIFIED, ""],
        (VERIFIED, ""),
    ),
    Case(
        lambda: sdk.read_verified_plan(WS, "7"),
        "verified-plan",
        _about(run_id="7"),
        [None, "no plan"],
        (None, "no plan"),
    ),
    Case(
        lambda: sdk.read_narrowed_plan(WS, "7"),
        "narrowed-plan",
        _about(run_id="7"),
        [PLAN, ""],
        (PLAN, ""),
    ),
    Case(
        lambda: sdk.read_narrowed_plan(WS, "7"),
        "narrowed-plan",
        _about(run_id="7"),
        [None, "no plan"],
        (None, "no plan"),
    ),
    Case(lambda: sdk.head_tree_id(WS), "head-tree", _about(), "t1", "t1"),
    Case(
        lambda: sdk.batch_member(WS, RUN),
        "batch-member",
        _about(run=RUN),
        MEMBER,
        MEMBER,
    ),
    Case(
        lambda: sdk.batch_member(WS, None),
        "batch-member",
        _about(run=None),
        None,
        None,
    ),
    Case(
        lambda: sdk.batch_record_bases(WS, "queue/b1"),
        "batch-record-bases",
        _about(branch="queue/b1"),
        ["main"],
        ("main",),
    ),
    Case(
        lambda: sdk.proved_tree_branch(WS, "t1"),
        "proved-tree-branch",
        _about(tree="t1"),
        "feat/x",
        "feat/x",
    ),
    Case(lambda: sdk.verified_branch(WS), "verified-branch", _about(), BRANCH, BRANCH),
    Case(
        lambda: sdk.leave_section(WS, "python", {"packages/core": 1.5}, unit="%"),
        "leave-section",
        _about(name="python", packages={"packages/core": 1.5}, unit="%"),
        "left",
        "left",
    ),
    Case(
        lambda: sdk.state_store_settings(WS),
        "state-store-settings",
        _about(),
        {"ref": "r"},
        {"ref": "r"},
    ),
    Case(lambda: sdk.forge_repository(WS), "forge-repository", _about(), "a/b", "a/b"),
    # The running step.
    Case(sdk.workspace_dir, "workspace-dir", {}, _native("/ws"), WS),
    Case(sdk.step_packages, "step-packages", {}, [CORE], (CORE,)),
    Case(sdk.scoped_packages, "step-packages", {"scoped": True}, [CORE], (CORE,)),
    Case(
        lambda: sdk.step_package(STEP), "step-packages", {"scoped": True}, [CORE], CORE
    ),
    Case(sdk.selected_files, "selected-files", {}, None, None),
    Case(sdk.selected_files, "selected-files", {}, ["a"], frozenset({"a"})),
    Case(
        lambda: sdk.claimed_files(CORE),
        "claimed-files",
        {"package": "packages/core"},
        [_native("/ws/packages/core/a.py")],
        (CORE.directory / "a.py",),
    ),
    Case(
        sdk.packages_reached_by_tests,
        "packages-reached-by-tests",
        {},
        ["packages/core"],
        frozenset({"packages/core"}),
    ),
    Case(
        lambda: sdk.record_target_verdicts({"a": "ok"}),
        "record-verdicts",
        {"verdicts": {"a": "ok"}},
        None,
        None,
    ),
    Case(sdk.mark_unit_skipped, "mark-skipped", {}, None, None),
    Case(
        lambda: sdk.step_option("test.pytest", CORE, "parallel"),
        "option-value",
        {"step": "test.pytest", "package": CORE, "option": "parallel"},
        True,
        True,
    ),
    Case(
        lambda: sdk.step_extensions("test.pytest"),
        "step-extensions:test.pytest",
        {},
        ["pytest"],
        ("pytest",),
    ),
    Case(
        lambda: sdk.run_phase(WS, "build", outputs=("a",)),
        "run-phase",
        _about(phase="build", outputs=["a"]),
        None,
        None,
    ),
    # Releases and destinations.
    Case(
        lambda: sdk.registry(WS, "python"),
        "registry-targets",
        _about(kind="python"),
        [TARGET],
        TARGET,
    ),
    Case(
        lambda: sdk.ReleaseRegistry(WS, target=TARGET).versions("acme-core"),
        "release-versions",
        _about(name="acme-core", target=TARGET),
        ["1.0.0"],
        ("1.0.0",),
    ),
    Case(
        lambda: sdk.upload_release_assets(
            WS, package=CORE, version="1.0.0", files=(Path("/a.whl"),)
        ),
        "attach-release-files",
        _about(
            package=CORE,
            version="1.0.0",
            files=[_native("/a.whl")],
            body="",
            content_types={},
        ),
        True,
        True,
    ),
    Case(
        lambda: sdk.restore_release_assets(
            WS, kind="python", package_name="c", version="1", dest=Path("/d")
        ),
        "restore-release-files",
        _about(
            kind="python",
            package_name="c",
            version="1",
            dest=_native("/d"),
            wanted_names=[],
            target=None,
        ),
        [_native("/d/a.whl")],
        (Path("/d/a.whl"),),
    ),
    Case(
        lambda: sdk.destinations(WS, "pages"),
        "publish-destinations",
        _about(kind="pages"),
        [DESTINATION],
        (DESTINATION,),
    ),
    Case(
        lambda: sdk.deploy_destination(WS, DESTINATION),
        "deploy-destination",
        _about(kind="pages", name="site"),
        None,
        None,
    ),
    # The locked tools.
    Case(
        lambda: sdk.tool_receipts(WS),
        "tool-receipts",
        _about(),
        {"git": {"version": "2"}},
        {"git": {"version": "2"}},
    ),
    Case(
        lambda: sdk.cooldown_cutoff(WS, now=NOW),
        "dependencies-cooldown-cutoff",
        _about(now=NOW.isoformat()),
        NOW.isoformat(),
        NOW,
    ),
    Case(
        lambda: sdk.cooldown_cutoff(WS),
        "dependencies-cooldown-cutoff",
        _about(now=""),
        None,
        None,
    ),
    Case(
        lambda: sdk.cooldown_exemptions(WS),
        "cooldown-exemptions",
        _about(),
        ["acme"],
        ("acme",),
    ),
    Case(
        lambda: sdk.try_deployed_tool(WS, "rust", "cargo"),
        "locked-program",
        _about(tool="rust", binary="cargo"),
        None,
        None,
    ),
    Case(
        lambda: sdk.try_deployed_tool(WS, "rust"),
        "locked-program",
        _about(tool="rust", binary=""),
        _native("/t/rustc"),
        Path("/t/rustc"),
    ),
    Case(
        lambda: sdk.deployed_tool(WS, "rust", undeployed_name="rustc"),
        "locked-program",
        _about(tool="rust", binary="", required=True, undeployed_name="rustc"),
        _native("/t/rustc"),
        Path("/t/rustc"),
    ),
    Case(
        lambda: sdk.tool_stub_directory(WS, "python", default="stubs"),
        "tool-stub-directory",
        _about(language="python", default="stubs"),
        "typings",
        "typings",
    ),
    Case(
        lambda: sdk.write_tool_stubs(WS, "python", default="stubs"),
        "write-tool-stubs",
        _about(language="python", default="stubs", banner="", offline=False),
        STUBS,
        STUBS,
    ),
    Case(
        lambda: sdk.check_tool_stubs(WS, "python", default="stubs"),
        "check-tool-stubs",
        _about(language="python", default="stubs"),
        [3, "stubs", ""],
        (3, "stubs", ""),
    ),
    Case(
        lambda: sdk.tool_stubs_current(WS, "python", default="stubs"),
        "tool-stubs-current",
        _about(language="python", default="stubs"),
        "git is stale",
        "git is stale",
    ),
    # What a change's tests reach.
    Case(
        lambda: sdk.tested_packages(WS, {"b", "a"}),
        "tested-packages",
        _about(starts=["a", "b"], packages=None, edges={}),
        {"a": ["a", "c"]},
        {"a": ("a", "c")},
    ),
    Case(
        lambda: sdk.tested_packages(WS, ("a",), packages=[CORE], edges={"a": [EDGE]}),
        "tested-packages",
        _about(starts=["a"], packages=(CORE,), edges={"a": (EDGE,)}),
        {},
        {},
    ),
    Case(
        lambda: sdk.harness_packages(WS),
        "harness-packages",
        _about(),
        ["packages/core"],
        frozenset({"packages/core"}),
    ),
    Case(
        lambda: sdk.reads_outside_reach(
            WS, "packages/core", sdk.Footprint(files={"a": "d"})
        ),
        "reads-outside-reach",
        _about(
            package="packages/core", footprint=sdk.Footprint(files={"a": "d"}).to_dict()
        ),
        [["a", "packages/base"]],
        {"a": "packages/base"},
    ),
)


def _asked_as_data(value: object) -> object:
    """*value* with every tuple as a list, as either crosses to the host."""
    if isinstance(value, dict):
        return {key: _asked_as_data(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_asked_as_data(item) for item in value]
    return value


# The refusals first.


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.query)
def test_a_guest_function_refuses_where_no_host_is_bound(case: Case) -> None:
    with pytest.raises(sdk.SdkError) as refused:
        case.call()
    assert refused.value.code == "unbound_host"


@pytest.mark.parametrize(
    ("call", "query"),
    [
        (lambda: sdk.neighbours((CORE,)), "neighbours"),
        (lambda: sdk.leg_scope(WS), "leg-scope"),
        (lambda: sdk.verified_branch(WS), "verified-branch"),
        (lambda: sdk.write_tool_stubs(WS, "python", default="s"), "write-tool-stubs"),
    ],
)
def test_an_answer_that_is_no_record_is_refused_by_its_type(
    call: Callable[[], object], query: str
) -> None:
    host = MemoryHost(answers={(f"workshop.{query}", "."): "text"})
    with host.bind(), pytest.raises(TypeError, match=r"the host answered.*str"):
        call()


def test_a_kind_the_workspace_does_not_publish_has_no_registry() -> None:
    host = MemoryHost(answers={("workshop.registry-targets", "."): []})
    with (
        host.bind(),
        pytest.raises(ValueError, match="the workspace publishes no cargo artifacts"),
    ):
        sdk.registry(WS, "cargo")


def test_a_target_that_is_no_package_of_the_step_is_refused() -> None:
    host = MemoryHost(answers={("workshop.step-packages", "."): [LOOSE]})
    with host.bind(), pytest.raises(sdk.SdkError, match="is no package of this step"):
        sdk.step_package(STEP)


@pytest.mark.parametrize("config", [{}, {"phase_inputs": {"other": 1}}])
def test_a_key_the_step_does_not_read_is_refused(config: dict[str, Any]) -> None:
    step = sdk.StepInput(target="packages/core", config=config)
    with pytest.raises(sdk.SdkError, match="the step reads no 'wheel'"):
        sdk.step_reads(step, "wheel")


def test_opening_a_host_refuses_where_none_is_bound_or_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_host, "entry_points", lambda *, group: ())
    with (
        pytest.raises(sdk.SdkError, match="none is installed") as refused,
        sdk.open_host(WS),
    ):
        pass
    assert refused.value.code == "unbound_host"


# Then what each asks and returns.


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.query)
def test_a_guest_function_asks_its_question_and_reads_the_answer(case: Case) -> None:
    host = MemoryHost(answers={(f"workshop.{case.query}", "."): case.answer})
    with host.bind():
        assert case.call() == case.returns
    wanted = [(f"workshop.{case.query}", case.payload)] if case.payload else []
    assert _asked_as_data(host.answer_payloads) == _asked_as_data(wanted)


def test_every_function_that_asks_the_host_has_a_case() -> None:
    """A guest function that no case above calls is named here."""
    exempt = {
        # Built on another guest function, or asked through a typed query.
        "resolve_registries",
        "release_notes",
        # Judged without a host.
        "judged",
        "provided",
        "step_reads",
    }
    modules = (_ci, _release, _steps, _tools, _workspace)
    named = {
        name
        for module in modules
        for name, value in vars(module).items()
        if callable(value)
        and getattr(value, "__module__", "") == module.__name__
        and not isinstance(value, type)
        and not name.startswith("_")
    }
    called = {name for case in CASES for name in _names(case.call)}
    assert named - called - exempt == set()


def _names(call: Callable[[], object]) -> tuple[str, ...]:
    code = getattr(call, "__code__", None)
    own = getattr(call, "__name__", "")
    return (own, *(code.co_names if code is not None else ()))


def test_the_notes_of_a_release_are_asked_through_their_query() -> None:
    host = MemoryHost()
    host.asked["release-notes"] = None
    with host.bind():
        assert sdk.release_notes(WS) is None
        assert sdk.ask(CORE, sdk.RELEASE_NOTES) is None


def test_a_step_reports_what_it_judged_and_what_it_provides() -> None:
    assert sdk.judged(STEP) == sdk.UnitResult(unit=STEP.target, status="ok")
    assert sdk.judged(STEP, "broken") == sdk.UnitResult(
        unit=STEP.target, status="failed", message="broken"
    )
    given = sdk.provided(STEP, {"wheel": "a"})
    assert given.status == "ok"
    assert given.reads == {"provides": {"wheel": "a"}}
    assert sdk.step_reads(STEP, "wheel") == "core.whl"


def test_opening_a_host_keeps_the_bound_one_and_otherwise_binds_the_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed = MemoryHost(answers={("workshop.workspace-dir", "."): _native("/ws")})
    opened: list[Path] = []

    @contextmanager
    def open_installed(root: Path) -> Generator[MemoryHost]:
        opened.append(root)
        with installed.bind() as bound:
            yield bound

    class Entry:
        def load(self) -> Callable[[Path], AbstractContextManager[MemoryHost]]:
            return open_installed

    monkeypatch.setattr(_host, "entry_points", lambda *, group: (Entry(),))
    assert sdk.bound_host() is None
    with sdk.open_host(WS):
        assert sdk.bound_host() is installed
        with sdk.open_host(Path("/other")):
            assert sdk.workspace_dir() == WS
    assert opened == [WS]
    assert sdk.bound_host() is None
