"""The affected engine: seeds, closures, and the everything fallback."""

from __future__ import annotations

import importlib
import subprocess
from pathlib import Path

import pytest

from livery.workshop._graph import (
    PART_CONFIG,
    PART_DOCS,
    PART_INTERFACE,
    PART_SOURCE,
    PART_TEST_HARNESS,
    PART_TESTS,
    ManifestEdge,
    PartRule,
    RepositoryGraph,
    SubTarget,
    affected_from_paths,
    affected_packages,
    build_repository_graph,
    dependents_closure,
    node_id,
)
from livery.workshop._influence import Changes
from livery.workshop._packages import Edge, Package, discover_packages
from workshop_extension_fakes import fake_extensions, fake_steps
from workshop_installed import skip_unless_installed
from workshop_seeds import Seeds, _seed_home, pushed, seed_copier  # noqa: F401


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def _packages(root: Path) -> None:
    """Four packages: a chain of three, and one beside it."""
    (root / "workshop.toml").write_text("[workspace]\n")
    for name, extra in (
        ("core", ""),
        ("mid", '[[depends]]\npath = "packages/core"\nkind = "build"\n'),
        ("top", '[[depends]]\npath = "packages/mid"\nkind = "build"\n'),
        ("aside", ""),
    ):
        directory = root / "packages" / name
        directory.mkdir(parents=True)
        (directory / "workshop.toml").write_text(
            f'extensions = ["python"]\nname = "livery-{name}"\n{extra}'
        )
        (directory / "pyproject.toml").write_text(
            f'[project]\nname = "livery-{name}"\ndependencies = []\n'
        )
        (directory / "thing.py").write_text("x = 1\n")


def _build(base: Path) -> None:
    root = pushed(base, clone="ws", fill=_packages)
    _git(root, "checkout", "-b", "feat/change")


def _workspace(seeds: Seeds) -> Path:
    """The four-package workspace on a feature branch, copied for this test."""
    return seeds("graph", _build) / "ws"


def test_the_closure_follows_reversed_edges(seeds: Seeds) -> None:
    root = _workspace(seeds)
    packages = discover_packages(root)
    closure = dependents_closure(packages, {"packages/core"})
    assert [p.path for p in closure] == [
        "packages/core",
        "packages/mid",
        "packages/top",
    ]
    assert [p.path for p in dependents_closure(packages, {"packages/top"})] == [
        "packages/top"
    ]


def test_a_leaf_change_affects_only_its_closure(seeds: Seeds) -> None:
    root = _workspace(seeds)
    (root / "packages" / "mid" / "thing.py").write_text("x = 2\n")
    affected = affected_packages(root)
    assert affected is not None
    assert [p.path for p in affected] == ["packages/mid", "packages/top"]


def test_a_workspace_tests_change_affects_that_unit_alone(
    seeds: Seeds, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _workspace(seeds)
    # Refusals first: the directory changed and gone is a root change,
    # since the unit cannot run.
    (root / "tests").mkdir()
    (root / "tests" / "test_all.py").write_text("def test_it():\n    pass\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "test: the workspace tests")
    _git(root, "push", "origin", "feat/change:main")
    _git(root, "fetch", "origin")
    (root / "tests" / "test_all.py").unlink()
    (root / "tests").rmdir()
    assert affected_packages(root) is None
    assert "tests/: changed and gone; everything runs" in capsys.readouterr().out
    # A change under the directory affects the workspace tests alone,
    # answered as a package of their own.
    (root / "tests").mkdir()
    (root / "tests" / "test_all.py").write_text("def test_it():\n    assert True\n")
    affected = affected_packages(root)
    assert affected is not None
    assert [p.path for p in affected] == ["tests"]
    assert affected[0].name == "workspace-tests"
    # With a package change the closure comes first and the unit last.
    (root / "packages" / "mid" / "thing.py").write_text("x = 2\n")
    affected = affected_packages(root)
    assert affected is not None
    assert [p.path for p in affected] == ["packages/mid", "packages/top", "tests"]
    # A root file beside it still widens to everything.
    (root / "tasks.py").write_text("# touched\n")
    assert affected_packages(root) is None


def test_a_root_change_affects_everything(seeds: Seeds) -> None:
    root = _workspace(seeds)
    (root / "workshop.toml").write_text("[workspace]\n# touched\n")
    assert affected_packages(root) is None


def test_no_change_affects_nothing(seeds: Seeds) -> None:
    root = _workspace(seeds)
    affected = affected_packages(root)
    assert affected == ()


def test_committed_and_uncommitted_changes_both_count(seeds: Seeds) -> None:
    root = _workspace(seeds)
    (root / "packages" / "aside" / "thing.py").write_text("x = 3\n")
    _git(root, "commit", "-am", "feat: aside moves")
    (root / "packages" / "core" / "thing.py").write_text("x = 4\n")
    affected = affected_packages(root)
    assert affected is not None
    assert {p.path for p in affected} == {
        "packages/aside",
        "packages/core",
        "packages/mid",
        "packages/top",
    }


# --- prose affects no package ----------------------------------------------------


def test_a_prose_only_change_affects_nothing(seeds: Seeds) -> None:
    from livery.workshop._graph import is_prose

    root = _workspace(seeds)
    (root / "notes").mkdir()
    (root / "notes" / "plan.md").write_text("# a plan\n")
    (root / "README.md").write_text("# the readme\n")
    (root / "packages" / "core" / "docs").mkdir(parents=True)
    (root / "packages" / "core" / "docs" / "index.md").write_text("# core\n")
    assert affected_packages(root) == ()
    assert is_prose("notes/anything.txt") and is_prose("packages/core/README.md")
    assert not is_prose("packages/core/thing.py") and not is_prose("tests/notes.py")


def test_a_mixed_change_narrows_to_its_packages_and_a_root_file_still_widens(
    seeds: Seeds,
) -> None:
    root = _workspace(seeds)
    (root / "notes").mkdir()
    (root / "notes" / "plan.md").write_text("# a plan\n")
    (root / "packages" / "mid" / "thing.py").write_text("x = 2\n")
    affected = affected_packages(root)
    assert affected is not None
    assert [p.path for p in affected] == ["packages/mid", "packages/top"]
    (root / "tasks.py").write_text("# touched\n")
    assert affected_packages(root) is None


# --- the site's own files affect no package ------------------------------------


def test_a_site_only_change_affects_nothing(
    seeds: Seeds, capsys: pytest.CaptureFixture[str]
) -> None:
    # Refusals first: another root file still widens to everything,
    # and the reason names the file, so a widened gate is never silent.
    from livery.workshop._graph import is_site

    root = _workspace(seeds)
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    assert affected_packages(root) is None
    assert "pyproject.toml: outside the packages" in capsys.readouterr().out
    (root / "pyproject.toml").unlink()
    # The site's configuration and the root docs tree reach no gate:
    # the site build judges them, on every run.
    (root / "zensical.toml").write_text("site_name = 'x'\n")
    (root / "docs" / "assets").mkdir(parents=True)
    (root / "docs" / "assets" / "logo.svg").write_text("<svg/>\n")
    assert affected_packages(root) == ()
    assert is_site("zensical.toml") and is_site("docs/assets/logo.svg")
    # A package's own docs file is the package's; the workspace tests
    # and a nested zensical.toml are not the site's.
    assert not is_site("packages/core/docs/nav.toml")
    assert not is_site("tests/docs/thing.py") and not is_site("packages/zensical.toml")
    # Beside a package change the site files change nothing: the
    # legs narrow to the package.
    (root / "packages" / "mid" / "thing.py").write_text("x = 2\n")
    affected = affected_packages(root)
    assert affected is not None
    assert [p.path for p in affected] == ["packages/mid", "packages/top"]


# --- what a change reaches, by the kind's classification -------------------------


def _paths(root: Path, *paths: str) -> None:
    for path in paths:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n")


def test_the_python_kind_classifies_tests_support_source_and_configuration() -> None:
    from livery.workshop._categories import (
        CONFIGURATION,
        SOURCE,
        TEST,
        TEST_SUPPORT,
        category_of,
    )

    skip_unless_installed("python")
    package = Package(
        Path("packages/x"),
        "packages/x",
        "livery-x",
        (),
        extensions=("python",),
    )

    def category(path: str) -> str:
        return category_of(package, path).name

    assert category("tests/test_a.py") == TEST
    assert category("tests/deep/a_test.py") == TEST
    assert category("tests/conftest.py") == TEST_SUPPORT
    assert category("tests/x_seeds.py") == TEST_SUPPORT
    assert category("tests/data/test_a.json") == TEST_SUPPORT
    assert category("src/livery/x/mod.py") == SOURCE
    assert category("pyproject.toml") == CONFIGURATION
    assert category("workshop.toml") == CONFIGURATION
    # The registry names who answered, by its pattern: the python
    # extension's table for a source file, the base's for the rest.
    assert category_of(package, "src/livery/x/mod.py").supplier == "python"
    assert category_of(package, "src/livery/x/mod.py").pattern == "src/**"
    assert category_of(package, "pyproject.toml").supplier == "livery.workshop"


def test_a_test_file_reaches_its_package_alone_and_runs_its_whole_suite(
    seeds: Seeds,
) -> None:
    """Ruled 2026-10-01: a package's tests run whole when any of them changed."""
    skip_unless_installed("python")
    root = _workspace(seeds)
    _paths(
        root,
        "packages/mid/tests/test_a.py",
        "packages/top/tests/test_a.py",
        "packages/aside/tests/test_z.py",
    )
    packages = discover_packages(root)
    scope = affected_from_paths(root, packages, ["packages/mid/tests/test_a.py"])
    assert scope is not None
    # The package's whole suite, not the changed file, and no dependent.
    assert [p.path for p in scope.packages] == ["packages/mid"]
    assert scope.tests == {}
    # Test support and configuration widen to the suite and the dependents.
    for path in ("packages/mid/tests/conftest.py", "packages/mid/pyproject.toml"):
        scope = affected_from_paths(root, packages, [path])
        assert scope is not None and scope.tests == {}
        assert [p.path for p in scope.packages] == ["packages/mid", "packages/top"]
    # A test beside a source change of its package runs the suite.
    scope = affected_from_paths(
        root, packages, ["packages/mid/tests/test_a.py", "packages/mid/thing.py"]
    )
    assert scope is not None and scope.tests == {}
    assert [p.path for p in scope.packages] == ["packages/mid", "packages/top"]
    # A dependency's source change reaches the dependent's suite over its
    # own test selection.
    scope = affected_from_paths(
        root, packages, ["packages/core/thing.py", "packages/top/tests/test_a.py"]
    )
    assert scope is not None and scope.tests == {}
    assert [p.path for p in scope.packages] == [
        "packages/core",
        "packages/mid",
        "packages/top",
    ]
    # Two packages' tests alone: each runs its own whole suite.
    scope = affected_from_paths(
        root,
        packages,
        ["packages/aside/tests/test_z.py", "packages/mid/tests/test_a.py"],
    )
    assert scope is not None
    assert [p.path for p in scope.packages] == ["packages/aside", "packages/mid"]
    assert scope.tests == {}


def test_a_deleted_test_file_runs_its_packages_suite(seeds: Seeds) -> None:
    skip_unless_installed("python")
    # The fallback first: a test file the change removed is still a
    # changed path, and it cannot be run. Its package proves less than
    # it did, so the package's suite runs whole; nothing imports a
    # test, so no dependent's suite runs.
    root = _workspace(seeds)
    # A workspace suite that exists, so the question is one file, not
    # the whole unit disappearing.
    _paths(root, "tests/test_all.py")
    packages = discover_packages(root)
    scope = affected_from_paths(root, packages, ["packages/mid/tests/test_gone.py"])
    assert scope is not None and scope.tests == {}
    assert [p.path for p in scope.packages] == ["packages/mid"]
    # The workspace suite the same way: the unit runs whole.
    scope = affected_from_paths(root, packages, ["tests/test_gone.py"])
    assert scope is not None and scope.tests == {}
    assert [p.path for p in scope.packages] == ["tests"]


def test_the_workspace_tests_unit_runs_whole_when_any_of_it_changed(
    seeds: Seeds,
) -> None:
    root = _workspace(seeds)
    _paths(root, "tests/test_all.py")
    packages = discover_packages(root)
    scope = affected_from_paths(root, packages, ["tests/test_all.py"])
    assert scope is not None
    assert [p.path for p in scope.packages] == ["tests"]
    assert scope.tests == {}
    scope = affected_from_paths(
        root, packages, ["tests/conftest.py", "tests/test_all.py"]
    )
    assert scope is not None and scope.tests == {}
    assert [p.path for p in scope.packages] == ["tests"]


def test_a_docs_page_reaches_nothing_and_an_example_its_packages_examples(
    seeds: Seeds,
) -> None:
    """Contract: a page is the site's; an example runs its package's examples alone."""
    from livery.workshop._graph import docs_page

    root = _workspace(seeds)
    (root / "packages/mid/docs/examples").mkdir(parents=True, exist_ok=True)
    (root / "packages/mid/docs/guide.md").write_text("# guide\n")
    (root / "packages/mid/docs/examples/guide.py").write_text("x = 1\n")
    packages = discover_packages(root)
    mid = next(p for p in packages if p.path == "packages/mid")
    assert docs_page(packages, "packages/mid/docs/guide.md") is mid
    assert docs_page(packages, "packages/mid/docs/_generated/api.md") is None
    assert docs_page(packages, "docs/index.md") is None
    # A prose-only page edit reaches no test: the site build reads it.
    scope = affected_from_paths(root, packages, ["packages/mid/docs/guide.md"])
    assert scope is not None
    assert scope.packages == () and scope.tests == {} and scope.examples == ()
    # An example file reaches its package's examples alone, and no suite.
    scope = affected_from_paths(root, packages, ["packages/mid/docs/examples/guide.py"])
    assert scope is not None
    assert [p.path for p in scope.packages] == ["packages/mid"]
    assert scope.tests == {} and scope.examples == ("packages/mid",)
    # Beside a source change of its package, the suite runs as well.
    scope = affected_from_paths(
        root, packages, ["packages/mid/docs/examples/guide.py", "packages/mid/thing.py"]
    )
    assert scope is not None
    assert scope.examples == ()
    assert "packages/mid" in [p.path for p in scope.packages]


# --- what a listed extension says a change reaches -------------------------------

#: A fake's declaration answering ``reaches`` with its ``_steps.reaches``.
REACHES = '[extension]\n\n[queries]\nreaches = "{package}._steps:reaches"\n'


def _reaching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> tuple[Path, tuple[Package, ...]]:
    """The four packages, under a root listing a fake whose ``_steps`` is *source*."""
    fake_extensions(tmp_path, monkeypatch, reach=REACHES)
    fake_steps(tmp_path, "reach", source)
    root = tmp_path / "ws"
    root.mkdir()
    _packages(root)
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["acme.reach"]\n')
    return root, discover_packages(root)


def test_an_answer_to_reaches_that_raises_runs_everything_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, packages = _reaching(
        tmp_path,
        monkeypatch,
        """
        def reaches(root):
            return (widen,)

        def widen(changes):
            raise ValueError("the manifest is unreadable")
        """,
    )
    assert affected_from_paths(root, packages, ["packages/core/thing.py"]) is None
    out = capsys.readouterr().out
    assert "acme.reach" in out and "the manifest is unreadable" in out


def test_an_extension_that_cannot_answer_reaches_runs_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, packages = _reaching(
        tmp_path,
        monkeypatch,
        """
        def reaches(root):
            raise RuntimeError("no listing to read")
        """,
    )
    assert affected_from_paths(root, packages, ["packages/core/thing.py"]) is None
    assert "no listing to read" in capsys.readouterr().out


def test_an_answer_naming_no_member_runs_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, packages = _reaching(
        tmp_path,
        monkeypatch,
        """
        def reaches(root):
            return (widen,)

        def widen(changes):
            return {"packages/core/thing.py": ("why", ("packages/nowhere",))}
        """,
    )
    assert affected_from_paths(root, packages, ["packages/core/thing.py"]) is None
    out = capsys.readouterr().out
    assert "packages/core/thing.py" in out and "packages/nowhere" in out


def test_reaches_is_asked_only_while_a_changed_path_lies_inside_a_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An answer that raises would run everything, so a change it is not
    # asked about keeps its narrow scope.
    root, packages = _reaching(
        tmp_path,
        monkeypatch,
        """
        def reaches(root):
            raise RuntimeError("asked")
        """,
    )
    paths = ["notes/plan.md", "docs/index.md", "zensical.toml", "LICENSE"]
    scope = affected_from_paths(root, packages, paths)
    assert scope is not None and scope.packages == ()
    _paths(root, "tests/test_all.py")
    scope = affected_from_paths(root, packages, ["tests/test_all.py"])
    assert scope is not None
    assert [p.path for p in scope.packages] == ["tests"]


def test_the_earlier_tree_is_asked_once_and_only_while_an_extension_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def before() -> str:
        asked.append("asked")
        return "abc123"

    # Nobody answers: the change reaches its package's dependents and
    # the earlier tree is never resolved.
    root = tmp_path / "plain"
    root.mkdir()
    _packages(root)
    scope = affected_from_paths(
        root, discover_packages(root), ["packages/mid/thing.py"], before=before
    )
    assert scope is not None
    assert [p.path for p in scope.packages] == ["packages/mid", "packages/top"]
    assert asked == []
    # An answer receives the change with the tree resolved, once.
    root, packages = _reaching(
        tmp_path,
        monkeypatch,
        """
        seen = []

        def reaches(root):
            return (widen,)

        def widen(changes):
            seen.append(changes)
            return {}
        """,
    )
    steps = importlib.import_module("acme.reach._steps")
    paths = ["packages/mid/thing.py", "notes/plan.md"]
    scope = affected_from_paths(root, packages, paths, before=before)
    assert scope is not None
    assert [p.path for p in scope.packages] == ["packages/mid", "packages/top"]
    assert asked == ["asked"]
    assert steps.seen == [Changes(root, tuple(paths), "abc123")]


def test_a_path_an_answer_widens_runs_the_members_it_names_and_their_dependents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, packages = _reaching(
        tmp_path,
        monkeypatch,
        """
        def reaches(root):
            return (widen,)

        def widen(changes):
            return {
                path: ("it is loaded everywhere", ("packages/core",))
                for path in changes.paths
                if path == "packages/aside/thing.py"
            }
        """,
    )
    # A path the answer does not widen reaches its package's dependents.
    scope = affected_from_paths(root, packages, ["packages/mid/thing.py"])
    assert scope is not None
    assert [p.path for p in scope.packages] == ["packages/mid", "packages/top"]
    assert capsys.readouterr().out == ""
    # One it widens reaches the members it names, and their dependents.
    scope = affected_from_paths(root, packages, ["packages/aside/thing.py"])
    assert scope is not None
    assert [p.path for p in scope.packages] == [
        "packages/aside",
        "packages/core",
        "packages/mid",
        "packages/top",
    ]
    out = capsys.readouterr().out
    assert "packages/aside/thing.py: it is loaded everywhere" in out


def test_repository_graph_locate_partition_cycles_and_reach(tmp_path: Path) -> None:
    """RepositoryGraph partitions paths, checks cycles, and walks reach/readers."""
    for name in ("base", "app", "test_only", "cycle_a", "cycle_b"):
        pkg_dir = tmp_path / "packages" / name
        (pkg_dir / "src").mkdir(parents=True)
        (pkg_dir / "tests").mkdir(parents=True)
        (pkg_dir / "docs").mkdir(parents=True)
        (pkg_dir / "src" / "lib.py").write_text("x = 1\n")
        (pkg_dir / "tests" / "test_lib.py").write_text("def test_ok(): pass\n")
        (pkg_dir / "docs" / "guide.md").write_text("# guide\n")

    packages = (
        Package(tmp_path / "packages" / "base", "packages/base", "pkg-base", ()),
        Package(
            tmp_path / "packages" / "app",
            "packages/app",
            "pkg-app",
            (Edge("packages/base", "runtime", ""),),
        ),
        Package(
            tmp_path / "packages" / "test_only",
            "packages/test_only",
            "pkg-test-only",
            (Edge("packages/app", "test", ""),),
        ),
        Package(
            tmp_path / "packages" / "cycle_a",
            "packages/cycle_a",
            "pkg-a",
            (Edge("packages/cycle_b", "build", ""),),
        ),
        Package(
            tmp_path / "packages" / "cycle_b",
            "packages/cycle_b",
            "pkg-b",
            (Edge("packages/cycle_a", "runtime", ""),),
        ),
    )
    colocated_rules = (
        PartRule(
            part=PART_TESTS,
            directories=("tests",),
            patterns=("**/*_test.go", "**/*.test.ts", "**/*.spec.ts"),
            precedence=50,
        ),
        PartRule(
            part=PART_TEST_HARNESS,
            patterns=("**/conftest.py",),
            precedence=60,
        ),
        PartRule(part=PART_SOURCE, directories=("src", ""), precedence=10),
        PartRule(part=PART_DOCS, directories=("docs",), precedence=10),
    )
    graph = build_repository_graph(
        tmp_path,
        packages,
        part_rules={"packages/base": colocated_rules},
        subtargets={
            "packages/base": (
                SubTarget(
                    name="plugin",
                    directory="src/plugin",
                    edges=(ManifestEdge(target="packages/app", kind="test"),),
                ),
            ),
        },
        manifest_edges={
            "packages/app": (
                ManifestEdge(target="packages/base", kind="test"),
                ManifestEdge(target="pkg-base", kind="runtime"),
            ),
        },
        interface_owners=("packages/base",),
        harness_map={"packages/app": ("packages/base",)},
    )

    assert graph.locate("packages/base/src/lib.py") == node_id(
        "packages/base", PART_SOURCE
    )
    assert graph.locate("packages/base/src/new_test.go") == node_id(
        "packages/base", PART_TESTS
    )
    assert graph.locate("packages/base/src/foo.test.ts") == node_id(
        "packages/base", PART_TESTS
    )
    assert graph.locate("packages/base/tests/conftest.py") == node_id(
        "packages/base", PART_TEST_HARNESS
    )
    assert graph.locate("packages/base/src/plugin/mod.py") == node_id(
        "packages/base/plugin", PART_CONFIG
    )
    assert graph.locate("packages/base/workshop.toml") == node_id(
        "packages/base", PART_CONFIG
    )
    assert graph.locate("notes/plan.md") is None
    assert graph.locate("workshop.toml") == node_id(".", PART_CONFIG)

    part = graph.partition(
        {
            "packages/base/src/new_test.go": "added",
            "packages/base/docs/guide.md": "modified",
            "notes/plan.md": "modified",
        }
    )
    assert part.by_node == {
        node_id("packages/base", PART_DOCS): ("packages/base/docs/guide.md",),
        node_id("packages/base", PART_TESTS): ("packages/base/src/new_test.go",),
    }
    assert part.changes_by_node == {
        node_id("packages/base", PART_DOCS): (
            ("packages/base/docs/guide.md", "modified"),
        ),
        node_id("packages/base", PART_TESTS): (
            ("packages/base/src/new_test.go", "added"),
        ),
    }
    assert part.outside == ("notes/plan.md",)

    # Reach and readers respect purpose and interface boundaries.
    assert node_id("packages/base", PART_INTERFACE) in graph.reach(
        node_id("packages/app", PART_SOURCE), purpose="static"
    )
    assert node_id("packages/base", PART_SOURCE) not in graph.reach(
        node_id("packages/app", PART_SOURCE), purpose="static"
    )
    assert node_id("packages/base", PART_SOURCE) in graph.reach(
        node_id("packages/app", PART_SOURCE), purpose="build"
    )
    assert node_id("packages/base", PART_TEST_HARNESS) in graph.reach(
        node_id("packages/app", PART_TESTS), purpose="test"
    )
    assert node_id("packages/app", PART_SOURCE) in graph.readers(
        {node_id("packages/base", PART_INTERFACE)}, purpose="static"
    )
    assert node_id("packages/app", PART_SOURCE) in graph.readers(
        {node_id("packages/base", PART_SOURCE)}, purpose="release"
    )
    assert node_id("packages/test_only", PART_TESTS) in graph.readers(
        {node_id("packages/app", PART_SOURCE)}, purpose="test"
    )

    # Cycles detect cycle_a <-> cycle_b, while pkg:tests -> dep:source is acyclic.
    found_cycles = graph.cycles()
    assert found_cycles == (
        (
            node_id("packages/cycle_a", PART_SOURCE),
            node_id("packages/cycle_b", PART_SOURCE),
        ),
    )
    # Pure test-edge graph (app:tests -> base:source, base:tests -> app:source).
    acyclic = build_repository_graph(
        tmp_path,
        (
            Package(
                tmp_path / "packages" / "base",
                "packages/base",
                "pkg-base",
                (Edge("packages/app", "test", ""),),
            ),
            Package(
                tmp_path / "packages" / "app",
                "packages/app",
                "pkg-app",
                (Edge("packages/base", "test", ""),),
            ),
        ),
    )
    assert acyclic.cycles() == ()
    assert RepositoryGraph(owners=(), edges=()).locate("outside.txt") is None
    assert graph.partition(["", "packages/base/src/lib.py"]).by_node == {
        node_id("packages/base", PART_SOURCE): ("packages/base/src/lib.py",)
    }
    dup = node_id("packages/base", PART_SOURCE)
    assert dup in graph.reach([dup, dup], purpose="build")
    assert graph.readers(()) == frozenset()


def test_test_harness_node_isolates_from_source_and_downstream(tmp_path: Path) -> None:
    """test-harness files reach :tests without tainting :source or downstream builds."""
    harness_pkg = Package(
        tmp_path / "packages" / "guard",
        "packages/guard",
        "pkg-guard",
        (),
    )
    app_pkg = Package(
        tmp_path / "packages" / "app",
        "packages/app",
        "pkg-app",
        (Edge("packages/guard", "runtime", ""),),
    )
    graph = build_repository_graph(
        tmp_path,
        (harness_pkg, app_pkg),
        part_rules={
            "packages/guard": (
                PartRule(
                    part=PART_TEST_HARNESS,
                    patterns=("src/guard/_hook.py",),
                    precedence=25,
                ),
            )
        },
        harness_map=None,
    )
    assert graph.locate("packages/guard/src/guard/_hook.py") == node_id(
        "packages/guard", PART_TEST_HARNESS
    )
    harness_nid = node_id("packages/guard", PART_TEST_HARNESS)
    assert node_id("packages/guard", PART_TESTS) in graph.readers(
        [harness_nid], purpose="test"
    )
    assert node_id("packages/app", PART_TESTS) in graph.readers(
        [harness_nid], purpose="test"
    )
    assert node_id("packages/guard", PART_SOURCE) not in graph.readers(
        [harness_nid], purpose="build"
    )
    assert node_id("packages/app", PART_SOURCE) not in graph.readers(
        [harness_nid], purpose="build"
    )


def test_cold_narrow_package_tests_narrows_and_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cold_narrow_package_tests selects only tests importing tainted module roots."""
    from types import SimpleNamespace

    from livery.workshop import _queries
    from livery.workshop._graph import cold_narrow_package_tests

    root = tmp_path / "ws"
    dep_dir = root / "packages" / "dep"
    app_dir = root / "packages" / "app"
    tests_dir = app_dir / "tests"
    tests_dir.mkdir(parents=True)
    dep_dir.mkdir(parents=True)
    (tests_dir / "test_uses.py").write_text("import acme.dep\n", encoding="utf-8")
    (tests_dir / "test_via_helper.py").write_text(
        "import app_helper\n", encoding="utf-8"
    )
    (tests_dir / "app_helper.py").write_text(
        "from acme.dep import x\n", encoding="utf-8"
    )
    (tests_dir / "test_clean.py").write_text("def test_ok(): pass\n", encoding="utf-8")

    pkg_dep = Package(dep_dir, "packages/dep", "acme-dep", ())
    pkg_app = Package(
        app_dir,
        "packages/app",
        "acme-app",
        (Edge("packages/dep", "test", ""),),
    )
    refs = (
        SimpleNamespace(
            path="packages/app/tests/test_uses.py",
            module="",
            references=(SimpleNamespace(name="acme.dep"),),
        ),
        SimpleNamespace(
            path="packages/app/tests/test_via_helper.py",
            module="",
            references=(SimpleNamespace(name="app_helper"),),
        ),
        SimpleNamespace(
            path="packages/app/tests/app_helper.py",
            module="",
            references=(SimpleNamespace(name="acme.dep.x"),),
        ),
        SimpleNamespace(
            path="packages/app/tests/test_clean.py",
            module="",
            references=(),
        ),
    )

    def _fake_answer(target: object, query: object) -> object:
        if query is _queries.MODULE_ROOTS:
            return ("acme.dep",)
        if query is _queries.REFERENCES:
            return refs
        return ()

    monkeypatch.setattr(_queries, "answer", _fake_answer)
    assert cold_narrow_package_tests(
        root, pkg_app, (pkg_dep, pkg_app), {"packages/dep"}
    ) == (
        "packages/app/tests/test_uses.py",
        "packages/app/tests/test_via_helper.py",
    )
    assert cold_narrow_package_tests(root, pkg_app, (pkg_dep, pkg_app), set()) == ()

    # Missing reference fails open to None.
    monkeypatch.setattr(
        _queries,
        "answer",
        lambda _t, q: ("acme.dep",) if q is _queries.MODULE_ROOTS else refs[:1],
    )
    assert (
        cold_narrow_package_tests(root, pkg_app, (pkg_dep, pkg_app), {"packages/dep"})
        is None
    )


def test_affected_from_paths_interface_packages_narrowing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Private source edits omit downstream consumers from Scope.interface_packages."""
    from livery.workshop import _footprint, _steps

    root = tmp_path / "repo"
    root.mkdir()
    _packages(root)
    (root / "packages" / "core" / "mod.iface").write_text(
        "API=1\nIMPL=1\n", encoding="utf-8"
    )
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")

    def _iface_digester(_r: Path, _p: str, _k: str, content: bytes) -> str:
        api = [ln for ln in content.splitlines() if ln.startswith(b"API=")]
        return b"\n".join(api).hex()

    monkeypatch.setattr(
        _footprint,
        "workspace_piece_digesters",
        lambda _r: {".iface": _iface_digester},
    )
    fake_rec = _steps.StepRecord(
        step="tc",
        phase="typecheck",
        run=lambda _c: None,
        extension="fake",
        dependency_surface="interface",
    )
    monkeypatch.setattr(_steps, "steps_by_name", lambda: {"typecheck.tc": fake_rec})

    # Private implementation change keeps interface digest identical -> narrowed.
    (root / "packages" / "core" / "mod.iface").write_text(
        "API=1\nIMPL=2\n", encoding="utf-8"
    )
    scope = affected_from_paths(
        root, discover_packages(root), ["packages/core/mod.iface"], before="HEAD"
    )
    assert scope is not None
    assert [p.path for p in scope.packages] == [
        "packages/core",
        "packages/mid",
        "packages/top",
    ]
    assert scope.interface_packages is not None
    assert [p.path for p in scope.interface_packages] == ["packages/core"]

    # Public API change moves interface digest -> full closure.
    (root / "packages" / "core" / "mod.iface").write_text(
        "API=2\nIMPL=2\n", encoding="utf-8"
    )
    scope_pub = affected_from_paths(
        root, discover_packages(root), ["packages/core/mod.iface"], before="HEAD"
    )
    assert scope_pub is not None
    assert scope_pub.interface_packages is None


def test_part_interface_rule_auto_enables_transitive_static_interface_reach(
    tmp_path: Path,
) -> None:
    pkgs = (
        Package(tmp_path / "packages" / "core", "packages/core", "core", ()),
        Package(
            tmp_path / "packages" / "mid",
            "packages/mid",
            "mid",
            (Edge("packages/core", "runtime", ""),),
        ),
        Package(
            tmp_path / "packages" / "top",
            "packages/top",
            "top",
            (Edge("packages/mid", "runtime", ""),),
        ),
    )
    iface_rule = (
        PartRule(part=PART_INTERFACE, directories=("include",), precedence=15),
    )
    sub_iface = (
        SubTarget(
            name="sub",
            directory="crates/sub",
            part_rules=iface_rule,
        ),
    )
    graph = build_repository_graph(
        tmp_path,
        pkgs,
        part_rules={
            "packages/core": iface_rule,
            "packages/mid": iface_rule,
            "packages/top": iface_rule,
        },
        subtargets={"packages/top": sub_iface},
    )
    static_reach = graph.reach(node_id("packages/top", PART_SOURCE), purpose="static")
    assert node_id("packages/mid", PART_INTERFACE) in static_reach
    assert node_id("packages/core", PART_INTERFACE) in static_reach
    assert node_id("packages/mid", PART_SOURCE) not in static_reach
    assert node_id("packages/core", PART_SOURCE) not in static_reach
    assert node_id("packages/top/sub", PART_INTERFACE) in graph.nodes
