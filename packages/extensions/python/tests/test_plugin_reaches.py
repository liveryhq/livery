"""What a change to a module pytest loads as a plugin reaches: every member pytest runs.

The fallbacks first: a change python's answer does not widen, and a
manifest it cannot read. Then each change it widens: a registered
module, a file under a registered package, a registered module the
change removed, and a ``pytest11`` table that changed.
"""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

from extensions_python_host import (
    _bind_python_sdk_host as _bind_python_sdk_host,
)
from extensions_python_workspace import skip_unless_installed
from livery.extensions.python._backend import plugin_reaches
from livery.git.testing import seeded
from livery.workshop._influence import Changes

#: The members pytest runs over in the workspace below: every python
#: member that keeps a pytest step on, in discovery order.
SUITES = ("packages/host", "packages/plain", "packages/tasks")

#: The host's two plugins: a module, and a package.
HOST_PLUGINS = (
    '[project.entry-points.pytest11]\nhost = "acme.host._plugin"\n'
    'deep = "acme.host._deep"\n'
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)


def _member(root: Path, name: str, *, extensions: str, project: str = "") -> Path:
    """The member ``packages/<name>`` listing *extensions*; its directory."""
    directory = root / "packages" / name
    directory.mkdir(parents=True)
    if extensions != "[]":
        (directory / "pyproject.toml").write_text(
            f'[project]\nname = "acme-{name}"\ndependencies = []\n\n{project}'
        )
    else:
        (directory / "workshop.toml").write_text(f'name = "acme-{name}"\n')
    return directory


def _write(directory: Path, *files: str) -> None:
    for relative in files:
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n")


def _build_work(base: Path) -> None:
    skip_unless_installed("pytest")
    root = base / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    host = _member(root, "host", extensions='["python"]', project=HOST_PLUGINS)
    _write(
        host,
        "src/acme/host/_plugin.py",
        "src/acme/host/_deep/__init__.py",
        "src/acme/host/_deep/fixtures.py",
        "src/acme/host/other.py",
        "tests/test_host.py",
    )
    tasks = _member(
        root,
        "tasks",
        extensions='["python"]',
        project='[project.entry-points."footman.tasks"]\ntasks = "acme.tasks._tasks"\n',
    )
    _write(tasks, "src/acme/tasks/_tasks.py")
    _write(_member(root, "plain", extensions='["python"]'), "src/acme/plain/mod.py")
    quiet = _member(root, "quiet", extensions='["python"]')
    with (quiet / "workshop.toml").open("a") as contract:
        contract.write(
            "\n[phases.test.pytest]\nenabled = false\n"
            "\n[phases.examples.pytest]\nenabled = false\n"
        )
    _member(root, "bare", extensions="[]")
    _git(root, "init", "-q", "--initial-branch=main")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "chore: seed")


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """A committed workspace whose ``host`` member names two pytest plugins.

    Beside it: ``tasks`` names a module under ``footman.tasks`` alone,
    ``plain`` names none, ``quiet`` turns both pytest steps off, and
    ``bare`` lists no extension.
    """
    seeded(_build_work, tmp_path)
    root = tmp_path / "ws"
    return root


def _reaches(root: Path, *paths: str) -> dict[str, tuple[str, tuple[str, ...]]]:
    return plugin_reaches(Changes(root, paths, "HEAD"))


def test_a_change_to_no_plugin_of_pytest_widens_nothing(work: Path) -> None:
    assert _reaches(work, "packages/plain/src/acme/plain/mod.py") == {}
    # A module the runner loads, and pytest does not.
    assert _reaches(work, "packages/tasks/src/acme/tasks/_tasks.py") == {}
    # A host's other module, its tests, and a file outside every member.
    assert _reaches(work, "packages/host/src/acme/host/other.py") == {}
    assert _reaches(work, "packages/host/tests/test_host.py") == {}
    assert _reaches(work, "tasks.py", "notes/plan.md") == {}
    # A name that starts like a plugin's is another module.
    assert _reaches(work, "packages/host/src/acme/host/_plugin_helpers.py") == {}


def test_a_manifest_change_outside_the_plugin_tables_widens_nothing(work: Path) -> None:
    manifest = work / "packages" / "host" / "pyproject.toml"
    manifest.write_text(
        manifest.read_text().replace("dependencies = []", 'dependencies = ["attrs"]')
    )
    assert _reaches(work, "packages/host/pyproject.toml") == {}
    tasks = work / "packages" / "tasks" / "pyproject.toml"
    tasks.write_text(tasks.read_text().replace("_tasks", "_more_tasks"))
    assert _reaches(work, "packages/tasks/pyproject.toml") == {}


def test_a_manifest_that_is_not_toml_raises(work: Path) -> None:
    # The affected engine runs everything on a raise, naming the error.
    (work / "packages" / "host" / "pyproject.toml").write_text("[project\n")
    with pytest.raises(tomllib.TOMLDecodeError):
        _reaches(work, "packages/host/pyproject.toml")


def test_a_registered_module_reaches_every_member_pytest_runs(work: Path) -> None:
    path = "packages/host/src/acme/host/_plugin.py"
    assert _reaches(work, path) == {path: ("pytest loads it as a plugin", SUITES)}


def test_a_file_under_a_registered_package_reaches_every_member_pytest_runs(
    work: Path,
) -> None:
    package = "packages/host/src/acme/host/_deep/__init__.py"
    module = "packages/host/src/acme/host/_deep/fixtures.py"
    found = _reaches(work, package, module, "packages/plain/src/acme/plain/mod.py")
    assert found == {
        package: ("pytest loads it as a plugin", SUITES),
        module: ("pytest loads it with the plugin acme.host._deep", SUITES),
    }


def test_a_registered_module_the_change_removed_reaches_every_member(
    work: Path,
) -> None:
    host = work / "packages" / "host"
    (host / "src/acme/host/_plugin.py").unlink()
    (host / "src/acme/host/_deep/fixtures.py").unlink()
    (host / "pyproject.toml").write_text(
        '[project]\nname = "acme-host"\ndependencies = []\n'
    )
    module = "packages/host/src/acme/host/_plugin.py"
    under = "packages/host/src/acme/host/_deep/fixtures.py"
    manifest = "packages/host/pyproject.toml"
    assert _reaches(work, module, under, manifest) == {
        module: ("pytest loaded it as a plugin", SUITES),
        under: ("pytest loaded it with the plugin acme.host._deep", SUITES),
        manifest: ("the plugins it names for pytest changed", SUITES),
    }
    # Without the earlier tree, a removed module is no plugin.
    assert plugin_reaches(Changes(work, (module,), "")) == {}


def test_a_plugin_table_that_moved_reaches_every_member_from_both_manifests(
    work: Path,
) -> None:
    host = work / "packages" / "host" / "pyproject.toml"
    plain = work / "packages" / "plain" / "pyproject.toml"
    host.write_text(host.read_text().replace(HOST_PLUGINS, ""))
    plain.write_text(plain.read_text() + HOST_PLUGINS.replace("host.", "plain."))
    why = "the plugins it names for pytest changed"
    assert _reaches(work, "packages/host/pyproject.toml") == {
        "packages/host/pyproject.toml": (why, SUITES)
    }
    assert _reaches(work, "packages/plain/pyproject.toml") == {
        "packages/plain/pyproject.toml": (why, SUITES)
    }


def test_manifest_edges_subtargets_and_part_rules_isolate_plugins(
    work: Path,
) -> None:
    """Entry-point autodetection isolates footman plugins and pytest11 harnesses."""
    from livery.extensions.python._backend import manifest_edges, part_rules, subtargets
    from livery.workshop import discover_packages
    from livery.workshop._graph import build_repository_graph

    footman = _member(
        work,
        "footman",
        extensions='["python"]',
        project="",
    )
    _write(footman, "src/livery/footman/__init__.py")
    tasks_pyproject = work / "packages" / "tasks" / "pyproject.toml"
    tasks_pyproject.write_text(
        tasks_pyproject.read_text(encoding="utf-8").replace(
            "dependencies = []",
            "dependencies = []\n\n[project.optional-dependencies]\n"
            'test = ["acme-footman>=0.1.0,<0.2.0a0"]\n',
        ),
        encoding="utf-8",
    )

    pkgs = {p.path: p for p in discover_packages(work)}
    task_pkg = pkgs["packages/tasks"]
    host_pkg = pkgs["packages/host"]

    rules = part_rules(host_pkg)
    assert any(rule.part == "test-harness" for rule in rules)
    assert any("src/acme/host/_plugin.py" in rule.patterns for rule in rules)

    subs = subtargets(task_pkg)
    assert [s.name for s in subs] == ["plugin:footman.tasks"]
    assert subs[0].directory == ""
    assert any("src/acme/tasks/_tasks.py" in r.patterns for r in subs[0].part_rules)

    m_edges = manifest_edges(task_pkg)
    assert any(
        e.target == "packages/footman" and e.kind == "test" and not e.source_subtarget
        for e in m_edges
    )

    graph = build_repository_graph(work, tuple(pkgs.values()))
    assert (
        graph.locate("packages/tasks/src/acme/tasks/_tasks.py")
        == "packages/tasks/plugin:footman.tasks:source"
    )
    assert (
        graph.locate("packages/host/src/acme/host/_plugin.py")
        == "packages/host:test-harness"
    )
    assert "packages/tasks:source" not in graph.readers(
        {"packages/footman:source"}, purpose="build"
    )


def test_python_manifest_edges_entry_points_and_test_dirs_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover edge-case branches in manifest_edges, subtargets, and test dirs."""
    from livery.extensions.python import _backend
    from livery.workshop_sdk import (
        Package,
    )

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\nextensions = ["python"]\n', encoding="utf-8"
    )
    bare = tmp_path / "packages" / "bare"
    bare.mkdir(parents=True)
    (bare / "workshop.toml").write_text("", encoding="utf-8")
    bare_pkg = Package(bare, "packages/bare", "acme-bare", (), extensions=("python",))
    assert _backend._python_entry_point_groups(bare_pkg) == {}
    assert _backend.manifest_edges(bare_pkg) == ()

    # Malformed pyproject, non-dict entry-points, and non-dict group entries.
    (bare / "pyproject.toml").write_text("[bad toml", encoding="utf-8")
    assert _backend._python_entry_point_groups(bare_pkg) == {}
    assert _backend._pyproject_sibling_deps(tmp_path, bare, {}, include_test=True) == []
    (bare / "pyproject.toml").write_text(
        '[project]\nname = "acme-bare"\nentry-points = "nope"\n', encoding="utf-8"
    )
    assert _backend._python_entry_point_groups(bare_pkg) == {}
    (bare / "pyproject.toml").write_text(
        '[project]\nname = "acme-bare"\n'
        '[project.entry-points]\n"footman.tasks" = "not-a-dict"\n',
        encoding="utf-8",
    )
    assert _backend._python_entry_point_groups(bare_pkg) == {}

    # Runner package itself returns () from subtargets.
    runner = tmp_path / "packages" / "footman"
    runner.mkdir(parents=True)
    (runner / "workshop.toml").write_text("", encoding="utf-8")
    (runner / "pyproject.toml").write_text(
        '[project]\nname = "livery-footman"\n'
        '[project.optional-dependencies]\ntest = ["acme-lib>=0.1.0"]\n',
        encoding="utf-8",
    )
    (runner / "tests").mkdir()
    runner_pkg = Package(
        runner, "packages/footman", "livery-footman", (), extensions=("python",)
    )
    assert _backend.subtargets(runner_pkg) == ()

    # Sibling with empty workshop name falls back to pyproject [project].name;
    # consumer exercises dependency-groups, non-list extras, non-str req, dedupe,
    # and plugin subtarget edge when runner sibling exists.
    lib = tmp_path / "packages" / "lib"
    lib.mkdir(parents=True)
    (lib / "workshop.toml").write_text("", encoding="utf-8")
    (lib / "pyproject.toml").write_text(
        '[project]\nname = "acme-lib"\n', encoding="utf-8"
    )
    (lib / "tests").mkdir()
    # Also add a sibling without workshop name so dependency_test_dirs falls back
    # to pyproject.toml [project].name.
    fb = tmp_path / "packages" / "fb"
    fb.mkdir(parents=True)
    (fb / "workshop.toml").write_text("", encoding="utf-8")
    (fb / "pyproject.toml").write_text(
        '[project]\nname = "acme-fb"\n', encoding="utf-8"
    )
    (fb / "tests").mkdir()
    (bare / "pyproject.toml").write_text(
        '[project]\nname = "acme-bare"\n'
        'dependencies = [123, "acme-lib>=0.1.0", "acme-lib>=0.1.0"]\n'
        "[project.optional-dependencies]\n"
        'bad = "not-a-list"\n'
        "[dependency-groups]\n"
        'bad = "not-a-list"\n'
        'dev = ["acme-lib>=0.1.0"]\n'
        '[project.entry-points."footman.tasks"]\n'
        'a = "acme.bare._t"\n'
        'b = "acme.bare._t"\n',
        encoding="utf-8",
    )
    edges = _backend.manifest_edges(bare_pkg)
    assert any(e.target == "packages/lib" and e.kind == "runtime" for e in edges)
    assert any(e.target == "packages/lib" and e.kind == "test" for e in edges)
    assert any(
        e.target == "packages/footman" and e.source_subtarget == "plugin:footman.tasks"
        for e in edges
    )
    subs = _backend.subtargets(bare_pkg)
    assert len(subs) == 1
    assert any(e.target == "packages/footman" for e in subs[0].edges)

    # dependency_test_dirs covers pyproject fallback name, corrupt fallback,
    # non-dict project, empty name, and non-str requirement in test extra.
    bad_fb = tmp_path / "packages" / "badfb"
    bad_fb.mkdir(parents=True)
    (bad_fb / "workshop.toml").write_text("", encoding="utf-8")
    (bad_fb / "pyproject.toml").write_text("[bad toml", encoding="utf-8")
    nondict_fb = tmp_path / "packages" / "nondictfb"
    nondict_fb.mkdir(parents=True)
    (nondict_fb / "workshop.toml").write_text("", encoding="utf-8")
    (nondict_fb / "pyproject.toml").write_text('project = "nope"\n', encoding="utf-8")
    empty_fb = tmp_path / "packages" / "emptyfb"
    empty_fb.mkdir(parents=True)
    (empty_fb / "workshop.toml").write_text("", encoding="utf-8")
    (empty_fb / "pyproject.toml").write_text('[project]\nname = ""\n', encoding="utf-8")
    (runner / "pyproject.toml").write_text(
        '[project]\nname = "livery-footman"\n'
        "[project.optional-dependencies]\n"
        'test = [123, "acme-lib>=0.1.0", "acme-fb>=0.1.0"]\n',
        encoding="utf-8",
    )
    found_dirs = _backend.dependency_test_dirs(tmp_path, runner)
    assert lib / "tests" in found_dirs
    assert fb / "tests" in found_dirs

    # manifest_edges without a [project] table and without root workshop.toml.
    no_proj = tmp_path / "packages" / "noproj"
    no_proj.mkdir(parents=True)
    (no_proj / "workshop.toml").write_text("", encoding="utf-8")
    (no_proj / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["acme-lib>=0.1.0"]\n', encoding="utf-8"
    )
    no_proj_pkg = Package(
        no_proj, "packages/noproj", "acme-noproj", (), extensions=("python",)
    )
    assert _backend.manifest_edges(no_proj_pkg)
    assert _backend.subtargets(no_proj_pkg) == ()

    # Duplicate plugin subtarget edge when test/extra already emitted it, and
    # subtargets when root has no workshop.toml.
    ws_no_root = tmp_path / "noroot"
    nr_pkg_dir = ws_no_root / "packages" / "nr"
    nr_pkg_dir.mkdir(parents=True)
    (nr_pkg_dir / "workshop.toml").write_text("", encoding="utf-8")
    (nr_pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-nr"\n'
        '[project.entry-points."footman.tasks"]\nt = "acme.nr._t"\n',
        encoding="utf-8",
    )
    nr_pkg = Package(nr_pkg_dir, "packages/nr", "acme-nr", (), extensions=("python",))
    assert len(_backend.subtargets(nr_pkg)) == 1
    assert (
        _backend._pyproject_sibling_deps(tmp_path, no_proj, {}, include_test=True) == []
    )

    # Sparse checkout read and OSError branches in manifest_edges.
    ghost = tmp_path / "packages" / "ghost"
    ghost.mkdir()
    ghost_pkg = Package(
        ghost, "packages/ghost", "acme-ghost", (), extensions=("python",)
    )
    monkeypatch.setattr("livery.workshop._packages.is_sparse_checkout", lambda _r: True)
    monkeypatch.setattr(
        "livery.workshop._packages.sparse_file_bytes", lambda _r, _p: None
    )
    assert _backend.manifest_edges(ghost_pkg) == ()
    monkeypatch.setattr(
        "livery.workshop._packages.sparse_file_bytes",
        lambda _r, _p: b'[project]\nname = "acme-ghost"\n',
    )
    assert _backend.manifest_edges(ghost_pkg) == ()

    real_read = Path.read_text

    def _boom(self: Path, *args: object, **kwargs: object) -> str:
        if self == bare / "pyproject.toml":
            raise OSError("denied")
        return real_read(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _boom)
    assert _backend._python_entry_point_groups(bare_pkg) == {}
    assert _backend.manifest_edges(bare_pkg) == ()
    monkeypatch.setattr(Path, "read_text", real_read)

    monkeypatch.setattr(
        "livery.workshop._packages.raw_packages",
        lambda _r: (_ for _ in ()).throw(ValueError("bad ws")),
    )
    assert _backend.manifest_edges(bare_pkg) == ()


def test_a_member_used_from_its_release_gets_no_edge_and_keeps_its_floor(
    work: Path,
) -> None:
    from livery.extensions.python._backend import manifest_edges, raise_floors
    from livery.workshop import discover_packages

    codec = _member(work, "codec", extensions='["python"]', project="")
    pyproject = work / "packages" / "tasks" / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace(
            "dependencies = []", 'dependencies = ["acme-codec>=0.1.0,<0.2.0a0"]'
        ),
        encoding="utf-8",
    )
    contract = codec / "workshop.toml"
    had = contract.read_text(encoding="utf-8") if contract.is_file() else ""

    def _tasks() -> Any:
        return {p.path: p for p in discover_packages(work)}["packages/tasks"]

    def _targets() -> list[str]:
        return [edge.target for edge in manifest_edges(_tasks())]

    assert "packages/codec" in _targets()
    contract.write_text(f"use-release = true\n{had}", encoding="utf-8")
    assert "packages/codec" not in _targets()
    # No index has 0.2.0 before the release that would write it here.
    assert raise_floors(_tasks(), {"packages/codec": "0.2.0"}) == []
    contract.write_text(had, encoding="utf-8")
    assert raise_floors(_tasks(), {"packages/codec": "0.2.0"}) == ["pyproject.toml"]
