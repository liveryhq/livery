"""The layering lint refuses each violation by name, on synthetic trees."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from livery.workshop import discover_packages
from livery.workshop._packages import RULES, Package, verify_workspace, write_edges
from workshop_installed import skip_unless_installed

_FAILURES = (BaseException,)


def _package(
    root: Path,
    name: str,
    *,
    contract_extra: str = "",
    dependencies: tuple[str, ...] = (),
) -> None:
    ws = root / "workshop.toml"
    if not ws.is_file():
        ws.write_text('[workspace]\nextensions = ["python"]\n')
    directory = root / "packages" / name
    directory.mkdir(parents=True)
    (directory / "workshop.toml").write_text(contract_extra)
    deps = ", ".join(f'"{d}"' for d in dependencies)
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "livery-{name}"\ndependencies = [{deps}]\n'
    )


def _forge_stub(root: Path) -> None:
    ws = root / "workshop.toml"
    if not ws.is_file():
        ws.write_text('[workspace]\nextensions = ["python"]\n')
    # A member the graph's edges point at, with one clean source.
    src = root / "packages" / "forge" / "src"
    src.mkdir(parents=True)
    (src / "ok.py").write_text("import json\n")
    (root / "packages" / "forge" / "workshop.toml").write_text("")
    (root / "packages" / "forge" / "pyproject.toml").write_text(
        '[project]\nname = "livery-forge"\ndependencies = []\n'
    )


def test_a_contractless_package_is_refused(tmp_path: Path) -> None:
    (tmp_path / "packages" / "stray").mkdir(parents=True)
    with pytest.raises(ValueError, match=re.escape("stray: no workshop.toml")):
        discover_packages(tmp_path)


def test_an_undeclared_native_dependency_is_refused(tmp_path: Path) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    # Native-manifest-first: pyproject.toml alone supplies the sibling edge;
    # unbounded >=0.1.0 without SemVer caret ceiling is still refused.
    _package(tmp_path, "tool", dependencies=("livery-forge>=0.1.0,<0.2.0a0",))
    packages = {p.name: p for p in verify_workspace(tmp_path)}
    assert [(e.path, e.kind, e.floor) for e in packages["livery-tool"].depends] == [
        ("packages/forge", "runtime", "0.1.0")
    ]


def test_a_declared_edge_missing_natively_is_refused(tmp_path: Path) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(
        tmp_path,
        "tool",
        contract_extra=(
            '[[depends]]\npath = "packages/forge"\nkind = "build"\nfloor = "0.1.0"\n'
        ),
    )
    with pytest.raises(ValueError, match=r"redundant \[\[depends\]\] build edge"):
        verify_workspace(tmp_path)


def test_a_floor_disagreement_is_refused(tmp_path: Path) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(
        tmp_path,
        "tool",
        contract_extra=(
            '[[depends]]\npath = "packages/forge"\nkind = "build"\nfloor = "0.2.0"\n'
        ),
        dependencies=("livery-forge>=0.1.0,<0.2.0a0",),
    )
    with pytest.raises(ValueError, match=r"redundant \[\[depends\]\] build edge"):
        verify_workspace(tmp_path)


def test_unbounded_or_stale_ceiling_sibling_requirement_is_refused(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    # Unbounded >=0.2.0 without SemVer caret ceiling is refused.
    _package(
        tmp_path,
        "unbounded",
        dependencies=("livery-forge>=0.2.0",),
    )
    with pytest.raises(ValueError, match=re.escape("floors at 0.2.0")):
        verify_workspace(tmp_path)

    # Stale/wider ceiling (<0.5.0a0 instead of <0.3.0a0) is also refused.
    (tmp_path / "packages" / "unbounded" / "pyproject.toml").write_text(
        '[project]\nname = "livery-unbounded"\n'
        'dependencies = ["livery-forge>=0.2.0,<0.5.0a0"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=re.escape("floors at 0.2.0")):
        verify_workspace(tmp_path)

    # Exact SemVer caret bound passes cleanly.
    (tmp_path / "packages" / "unbounded" / "pyproject.toml").write_text(
        '[project]\nname = "livery-unbounded"\n'
        'dependencies = ["livery-forge>=0.2.0,<0.3.0a0"]\n',
        encoding="utf-8",
    )
    verify_workspace(tmp_path)


def test_a_cycle_is_refused(tmp_path: Path) -> None:
    _forge_stub(tmp_path)
    _package(
        tmp_path,
        "a",
        contract_extra='[[depends]]\npath = "packages/b"\nkind = "build"\n',
        dependencies=("livery-b",),
    )
    _package(
        tmp_path,
        "b",
        contract_extra='[[depends]]\npath = "packages/a"\nkind = "build"\n',
        dependencies=("livery-a",),
    )
    with pytest.raises(ValueError, match="dependency cycle"):
        verify_workspace(tmp_path)


def _module(root: Path, package: str, name: str, body: str) -> Path:
    src = root / "packages" / package / "src"
    src.mkdir(parents=True, exist_ok=True)
    path = src / name
    path.write_text(body)
    return path


def test_a_clean_tree_passes(tmp_path: Path) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(
        tmp_path,
        "tool",
        dependencies=("livery-forge>=0.1.0,<0.2.0a0",),
    )
    packages = verify_workspace(tmp_path)
    assert [p.name for p in packages] == ["livery-forge", "livery-tool"]


def test_the_task_tree_imports_no_pytest() -> None:
    """A CLI built from this extension runs where pytest is not installed.

    A brand's tool venv carries the extension and its runtime dependencies,
    never the test toolchain. One import of a pytest plugin module on
    the path a verb takes turns every command on that CLI into a
    ModuleNotFoundError, which is how it was found: the descendant
    chain's brand tool refused `new.project` on a pre-task that
    reached the points module.
    """
    import subprocess
    import sys

    probe = (
        "import sys\n"
        "class Refuse:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'pytest' or name.startswith('pytest.'):\n"
        "            raise ImportError('a brand tool has no pytest')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Refuse())\n"
        "import livery.workshop._tasks\n"
        "import livery.workshop._triggers\n"
        "import livery.workshop._ci_tasks\n"
        "print('imported')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    assert "imported" in done.stdout


def test_the_verbs_import_no_optional_plugin() -> None:
    """An optional plugin is imported where it is used, never on the way in.

    The profile plugin is mounted by a workspace that wants traces and is
    inert otherwise. A module-level import of it anywhere a verb's own path
    reaches makes every run of every verb pay for it, and makes a run that
    mounted nothing carry its global option too. The submit reaches the
    traces module for one function, which is how this was found.
    """
    import subprocess
    import sys

    probe = (
        "import sys\n"
        "import livery.workshop._traces\n"
        "import livery.workshop._ci_tasks\n"
        "rode = [n for n in sys.modules if n.endswith('footman.profile')]\n"
        "print('rode:', rode)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    assert "rode: []" in done.stdout, done.stdout


#: A call of `run` whose first argument is a list, comments and line breaks
#: before the list allowed: what every offender holds, so most files need no
#: parse.
_RUNS_A_LIST = re.compile(r"\brun\s*\((?:\s|#.*)*\[")


def _spawned_by_name(source: Path) -> list[str]:
    """Every `run([...])` under *source* whose program is a literal."""
    import ast

    offenders = []
    for path in sorted(source.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if not _RUNS_A_LIST.search(text):
            continue
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            called = node.func
            name = called.attr if isinstance(called, ast.Attribute) else ""
            if name != "run" and getattr(called, "id", "") != "run":
                continue
            argv = node.args[0]
            if not isinstance(argv, ast.List) or not argv.elts:
                continue
            head = argv.elts[0]
            if isinstance(head, ast.Constant):
                offenders.append(
                    f"{path.relative_to(source)}:{node.lineno}: {head.value!r}"
                )
    return offenders


def test_a_literal_program_name_is_caught(tmp_path: Path) -> None:
    """The walk sees a planted spawn, and passes what a handle writes.

    The refusal first: a check that cannot fail proves nothing, and
    this one only ever runs against a tree that already passes.
    """
    (tmp_path / "bad.py").write_text(
        "import livery.footman as footman\n\n"
        "def go() -> None:\n"
        '    footman.run(["git", "status"], nofail=True)\n'
    )
    assert _spawned_by_name(tmp_path) == ["bad.py:4: 'git'"]
    (tmp_path / "bad.py").write_text(
        "from livery.footman import run\n\n"
        "run(  # the list follows\n"
        "    # two comments\n"
        '    ["git", "status"]\n'
        ")\n"
    )
    assert _spawned_by_name(tmp_path) == ["bad.py:3: 'git'"]
    # A handle call, a variable program, and a shell string all pass:
    # none of them names a program this tree could have resolved.
    (tmp_path / "bad.py").write_text(
        "import sys\nimport livery.footman as footman\n"
        "import livery.tools as tools\n\n"
        "def go() -> None:\n"
        '    tools.git.opts(nofail=True)("status")\n'
        '    footman.run([sys.executable, "-c", "pass"])\n'
        '    footman.run("tar -cf - . | ssh host tar -xf -", shell=True)\n'
    )
    assert _spawned_by_name(tmp_path) == []


def test_no_tool_is_spawned_under_a_literal_program_name() -> None:
    """Every tool the workshop runs reaches it through a toolroom handle.

    An argv list whose first element is a string literal names a
    program on PATH and steps around the store: the version is
    whatever the machine happens to hold, the run is unrecorded, and
    the flags check against nothing. A handle answers all three, and
    `tools.<name>` reaches a tool with no generated stub just as
    well, so a missing stub is never the reason to spawn by name.

    Two spellings stay and neither is a literal. The runner is
    `footman.prog()`, since a branded instance is not called `fm`.
    The interpreter of a venv under test is `sys.executable` or a
    path, since that interpreter is the subject, not a tool.
    """
    source = Path(__file__).resolve().parents[1] / "src" / "livery" / "workshop"
    offenders = _spawned_by_name(source)
    assert not offenders, "spawned by name instead of by handle:\n" + "\n".join(
        offenders
    )


# --- references the sources make, and what accounts for each ----------------


def _sourced(root: Path, package: str, relative: str, body: str) -> None:
    """Write *body* at *relative* under a package's src, tree and all."""
    path = root / "packages" / package / "src" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _tested(root: Path, package: str, relative: str, body: str) -> None:
    """Write *body* at *relative* under a package's tests."""
    path = root / "packages" / package / "tests" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _edge(path: str, kind: str, floor: str) -> str:
    return f'[[depends]]\npath = "{path}"\nkind = "{kind}"\nfloor = "{floor}"\n'


def test_a_reference_nothing_reaches_is_refused(tmp_path: Path) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(tmp_path, "high")
    _sourced(tmp_path, "high", "livery/high/__init__.py", "import livery.low\n")
    with pytest.raises(ValueError, match="this one is a new dependency"):
        verify_workspace(tmp_path)


def test_a_reference_the_graph_reaches_names_the_edge_and_the_floor(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(
        tmp_path,
        "mid",
        contract_extra=_edge("packages/low", "runtime", "1.2.0"),
        dependencies=("livery-low>=1.2.0",),
    )
    _sourced(tmp_path, "mid", "livery/mid/__init__.py", "")
    _package(
        tmp_path,
        "high",
        contract_extra=_edge("packages/mid", "runtime", "0.1.0"),
        dependencies=("livery-mid>=0.1.0",),
    )
    _sourced(tmp_path, "high", "livery/high/__init__.py", "import livery.low\n")
    with pytest.raises(
        ValueError, match=re.escape("Declare the runtime edge at floor 1.2.0")
    ):
        verify_workspace(tmp_path)


def test_the_inherited_floor_is_the_highest_the_reachable_set_carries(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    for name, floor in (("mid", "1.2.0"), ("other", "2.5.1")):
        ceil = f"{int(floor.split('.')[0]) + 1}.0.0"
        _package(
            tmp_path,
            name,
            contract_extra=_edge("packages/low", "runtime", floor),
            dependencies=(f"livery-low>={floor},<{ceil}a0",),
        )
        _sourced(tmp_path, name, f"livery/{name}/__init__.py", "")
    _package(
        tmp_path,
        "high",
        contract_extra=(
            _edge("packages/mid", "runtime", "0.1.0")
            + _edge("packages/other", "runtime", "0.1.0")
        ),
        dependencies=(
            "livery-mid>=0.1.0,<0.2.0a0",
            "livery-other>=0.1.0,<0.2.0a0",
        ),
    )
    _sourced(tmp_path, "high", "livery/high/__init__.py", "import livery.low\n")
    with pytest.raises(ValueError, match=re.escape("at floor 2.5.1")):
        verify_workspace(tmp_path)


def test_a_reference_from_the_tests_alone_asks_for_a_test_edge(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(
        tmp_path,
        "mid",
        contract_extra=_edge("packages/low", "runtime", "1.2.0"),
        dependencies=("livery-low>=1.2.0",),
    )
    _sourced(tmp_path, "mid", "livery/mid/__init__.py", "")
    _package(
        tmp_path,
        "high",
        contract_extra=_edge("packages/mid", "runtime", "0.1.0"),
        dependencies=("livery-mid>=0.1.0",),
    )
    _sourced(tmp_path, "high", "livery/high/__init__.py", "")
    _tested(tmp_path, "high", "test_it.py", "import livery.low\n")
    with pytest.raises(ValueError, match=re.escape("Declare the test edge")):
        verify_workspace(tmp_path)


def test_a_reference_inside_a_declared_plugin_module_is_accounted_for(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(tmp_path, "high")
    (tmp_path / "packages" / "high" / "pyproject.toml").write_text(
        '[project]\nname = "livery-high"\ndependencies = []\n\n'
        '[project.entry-points."footman.tasks"]\n'
        '"livery.high" = "livery.high._dev"\n'
    )
    _sourced(tmp_path, "high", "livery/high/__init__.py", "")
    _sourced(tmp_path, "high", "livery/high/_dev.py", "import livery.low\n")
    verify_workspace(tmp_path)


def test_a_sibling_named_in_an_optional_extra_is_accounted_for(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(tmp_path, "high")
    (tmp_path / "packages" / "high" / "pyproject.toml").write_text(
        '[project]\nname = "livery-high"\ndependencies = []\n\n'
        "[project.optional-dependencies]\n"
        'test = ["livery-low>=1.0"]\n'
    )
    _sourced(tmp_path, "high", "livery/high/__init__.py", "import livery.low\n")
    verify_workspace(tmp_path)


def test_a_reference_guarded_by_try_except_is_accounted_for(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(tmp_path, "high")
    _sourced(
        tmp_path,
        "high",
        "livery/high/__init__.py",
        "try:\n    import livery.low\nexcept ImportError:\n    pass\n",
    )
    verify_workspace(tmp_path)


def test_neighbours_own_no_name_for_a_member_whose_set_answers_no_root(
    tmp_path: Path,
) -> None:
    from livery.workshop._packages import neighbours
    from livery.workshop_sdk import Neighbours

    plain = Package(
        directory=tmp_path / "packages" / "plain",
        path="packages/plain",
        name="acme-plain",
        depends=(),
        extensions=(),
    )
    found = neighbours((plain,))
    assert found == Neighbours(owners={}, by_path={"packages/plain": plain})
    assert found.owner_of("acme.plain") == ""
    assert neighbours(()) == Neighbours(owners={}, by_path={})


def test_neighbours_give_a_name_to_the_member_with_the_longest_root(
    tmp_path: Path,
) -> None:
    from livery.workshop._packages import neighbours

    skip_unless_installed("python")
    _package(tmp_path, "space")
    _sourced(tmp_path, "space", "livery/space/__init__.py", "")
    _package(tmp_path, "inner")
    _sourced(tmp_path, "inner", "livery/space/inner/__init__.py", "")
    found = neighbours(discover_packages(tmp_path))
    assert dict(found.owners) == {
        "livery.space": "packages/space",
        "livery.space.inner": "packages/inner",
    }
    # Nobody's first: a name beside a root, and the standard library.
    assert found.owner_of("livery.spaces") == ""
    assert found.owner_of("json") == ""
    assert found.owner_of("livery.space.other") == "packages/space"
    assert found.owner_of("livery.space.inner.deep") == "packages/inner"
    assert sorted(found.by_path) == ["packages/inner", "packages/space"]


def test_a_source_record_takes_no_module_no_reference_and_nothing_accounted() -> None:
    from livery.workshop_sdk import ReferencedName, SourceReferences

    record = SourceReferences("packages/core/tests/test_x.py")
    assert (record.module, record.references, record.accounted) == ("", (), ())
    name = ReferencedName("json")
    assert (name.lazy, name.type_checking, name.optional) == (False, False, False)


def test_the_longest_prefix_decides_which_package_owns_a_module(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "space")
    _sourced(tmp_path, "space", "livery/space/__init__.py", "")
    _package(tmp_path, "inner")
    # A PEP 420 namespace: this distribution owns livery.space.inner,
    # and the shorter prefix belongs to its neighbour.
    _sourced(tmp_path, "inner", "livery/space/inner/__init__.py", "")
    _package(tmp_path, "high")
    _sourced(tmp_path, "high", "livery/high/__init__.py", "import livery.space.inner\n")
    with pytest.raises(ValueError, match="livery-inner"):
        verify_workspace(tmp_path)


def test_a_runtime_edges_floor_must_match_its_requirement(tmp_path: Path) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _package(
        tmp_path,
        "high",
        dependencies=("livery-low>=2.0.0",),
    )
    with pytest.raises(ValueError, match=re.escape("floors at 2.0.0")):
        verify_workspace(tmp_path)


def test_a_contract_naming_the_kind_under_type_is_refused_with_the_migration(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "packages" / "old"
    directory.mkdir(parents=True)
    (directory / "workshop.toml").write_text('type = "python"\nname = "livery-old"\n')
    (directory / "pyproject.toml").write_text('[project]\nname = "livery-old"\n')
    with pytest.raises(
        BaseException, match="the top level has no key 'type': it takes categories"
    ):
        discover_packages(tmp_path)


# --- the fix mode: the edge the graph already reaches is written -----------


def _recipe(name: str) -> str:
    """A conan package's recipe, which names its reference, for ``acme-<name>``."""
    return (
        "from conan import ConanFile\n\n\n"
        f"class {name.title()}(ConanFile):\n"
        f'    """The {name} library."""\n\n'
        f'    name = "acme-{name}"\n'
        '    version = "0.1.0"\n\n'
        "    def build(self):\n"
        "        pass\n"
    )


#: A consumer's recipe: requirements alone, and no reference of its own.
CONSUMER_RECIPE = (
    "from conan import ConanFile\n\n\n"
    "class Consumer(ConanFile):\n"
    '    generators = "CMakeDeps"\n'
    '    requires = ("fmt/[>=11.0]",)\n'
)


def _member(
    root: Path,
    name: str,
    files: dict[str, str],
    extensions: tuple[str, ...] = (),
) -> Package:
    """The member ``acme-<name>`` at ``packages/<name>``, holding *files*."""
    ws = root / "workshop.toml"
    if not ws.is_file():
        ws.write_text('[workspace]\nextensions = ["python"]\n')
    directory = root / "packages" / name
    directory.mkdir(parents=True)
    (directory / "workshop.toml").write_text(f'name = "acme-{name}"\n')
    for relative, text in files.items():
        (directory / relative).write_text(text)
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"acme-{name}",
        depends=(),
        extensions=extensions,
    )


def _three_ecosystems(root: Path) -> tuple[Package, Package, Package]:
    """A python package, a C++ library with conan, and a nanobind module.

    Each lists its extensions; the nanobind module's set holds python
    and conan beside nanobind, conan through a consumer's recipe.
    """
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["cmake", "conan", "nanobind"]\n'
    )
    echo = _member(
        root,
        "echo",
        {"pyproject.toml": '[project]\nname = "acme-echo"\n'},
        ("python",),
    )
    lib = _member(root, "lib", {"conanfile.py": _recipe("lib")}, ("cmake", "conan"))
    native = _member(
        root,
        "native",
        {
            "pyproject.toml": '[project]\nname = "acme-native"\n',
            "conanfile.py": CONSUMER_RECIPE,
        },
        ("nanobind",),
    )
    return echo, lib, native


def _tree(root: Path) -> dict[str, str]:
    """Every file under *root*'s packages, by its path there, to its text."""
    return {
        path.relative_to(root).as_posix(): path.read_text()
        for path in sorted((root / "packages").rglob("*"))
        if path.is_file()
    }


def test_a_sibling_no_writer_of_the_set_takes_refuses_naming_the_sibling_s_set(
    tmp_path: Path,
) -> None:
    skip_unless_installed("cmake", "conan", "nanobind")
    from livery.footman import Failed
    from livery.workshop import _lifecycle
    from livery.workshop._packages import declare_edge

    echo, lib, native = _three_ecosystems(tmp_path)
    bare = _member(tmp_path, "bare", {"conanfile.py": _recipe("bare")})
    before = _tree(tmp_path)
    # The package's set holds python's writer alone, and the library
    # holds no python.
    with pytest.raises(Failed) as refused:
        _lifecycle.declare_requirement(echo, lib, "0.1.0")
    assert str(refused.value) == (
        "packages/echo holds python, and no writer of its set takes a requirement"
        " on packages/lib, which holds cmake, cpp, conan: a writer takes a sibling"
        " of its own ecosystem alone. List an extension whose manifest takes"
        " packages/lib, or drop the dependency"
    )
    # The edge refuses before its contract changes.
    with pytest.raises(Failed, match=re.escape("which holds cmake, cpp, conan")):
        declare_edge(echo, lib, kind="runtime", floor="0.1.0")
    # A package that lists nothing holds no writer at all.
    with pytest.raises(
        Failed,
        match=re.escape(
            "packages/bare holds no extension, and no writer of its set takes a"
            " requirement on packages/native, which holds cmake, cpp, conan, python,"
            " nanobind:"
        ),
    ):
        _lifecycle.declare_requirement(bare, native, "0.1.0")
    assert _tree(tmp_path) == before


def test_a_reference_nothing_reaches_is_not_written(tmp_path: Path) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(tmp_path, "high")
    _sourced(tmp_path, "high", "livery/high/__init__.py", "import livery.low\n")
    assert write_edges(tmp_path) == []
    assert (
        "[[depends]]"
        not in (tmp_path / "packages" / "high" / "workshop.toml").read_text()
    )
    with pytest.raises(ValueError, match="this one is a new dependency"):
        verify_workspace(tmp_path)


def test_a_reference_the_graph_reaches_is_written_at_the_inherited_floor(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(
        tmp_path,
        "mid",
        dependencies=("livery-low>=1.2.0,<2.0.0a0",),
    )
    _sourced(tmp_path, "mid", "livery/mid/__init__.py", "")
    _package(
        tmp_path,
        "high",
        dependencies=("livery-mid>=0.1.0,<0.2.0a0",),
    )
    _sourced(tmp_path, "high", "livery/high/__init__.py", "import livery.low\n")
    with pytest.raises(ValueError, match=re.escape("the gate's --fix writes both")):
        verify_workspace(tmp_path)
    written = write_edges(tmp_path)
    assert written == [
        "  layering: packages/high declares the runtime edge on packages/low at"
        " floor 1.2.0 (pyproject.toml)"
    ]
    contract = (tmp_path / "packages" / "high" / "workshop.toml").read_text()
    assert "[[depends]]" not in contract
    pyproject = (tmp_path / "packages" / "high" / "pyproject.toml").read_text()
    assert '"livery-low>=1.2.0,<2.0.0a0"' in pyproject
    # The lint is satisfied, and a second fix writes nothing.
    verify_workspace(tmp_path)
    assert write_edges(tmp_path) == []


def test_a_test_reference_writes_the_test_edge_and_its_test_requirement(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(
        tmp_path,
        "mid",
        dependencies=("livery-low>=1.2.0,<2.0.0a0",),
    )
    _sourced(tmp_path, "mid", "livery/mid/__init__.py", "")
    _package(
        tmp_path,
        "high",
        dependencies=("livery-mid>=0.1.0,<0.2.0a0",),
    )
    _sourced(tmp_path, "high", "livery/high/__init__.py", "")
    _tested(tmp_path, "high", "test_low.py", "import livery.low\n")
    written = write_edges(tmp_path)
    assert written == [
        "  layering: packages/high declares the test edge on packages/low at"
        " floor 1.2.0 (pyproject.toml)"
    ]
    # The requirement lands in the test extra, not the dependencies.
    pyproject = (tmp_path / "packages" / "high" / "pyproject.toml").read_text()
    assert tomllib.loads(pyproject)["project"] == {
        "name": "livery-high",
        "dependencies": ["livery-mid>=0.1.0,<0.2.0a0"],
        "optional-dependencies": {"test": ["livery-low>=1.2.0,<2.0.0a0"]},
    }
    verify_workspace(tmp_path)


# A test edge: its requirement is a line of the package's test
# requirements, the test extra for python.


def test_a_test_edge_whose_requirement_is_missing_is_named_and_the_fix_writes_it(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "tool", contract_extra=_edge("packages/forge", "test", "0.1.0"))
    with pytest.raises(ValueError) as refused:
        verify_workspace(tmp_path)
    assert (
        "packages/tool: redundant [[depends]] test edge on packages/forge;"
        " declare it in the native python manifest alone"
    ) in str(refused.value)


def test_a_test_requirement_at_another_floor_is_named_and_the_fix_writes_the_floor(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "tool")
    pyproject = tmp_path / "packages" / "tool" / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text() + "\n[project.optional-dependencies]\n"
        'test = ["livery-forge>=0.1.0", "pyyaml"]\n'
    )
    with pytest.raises(
        ValueError,
        match=re.escape(
            "packages/tool: the test edge on packages/forge floors at 0.1.0, and the"
            " declared test requirement says livery-forge>=0.1.0"
        ),
    ):
        verify_workspace(tmp_path)
    pyproject.write_text(
        '[project]\nname = "livery-tool"\ndependencies = []\n'
        "\n[project.optional-dependencies]\n"
        'test = ["livery-forge>=0.1.0,<0.2.0a0", "pyyaml"]\n'
    )
    verify_workspace(tmp_path)


def test_a_test_edge_with_no_home_and_a_tool_edge_are_not_judged(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    from livery.workshop._packages import write_test_requirements

    _forge_stub(tmp_path)
    # A set that answers no test requirements has no home for a test
    # edge, and a tool edge has none anywhere.
    bare = tmp_path / "packages" / "bare"
    bare.mkdir(parents=True)
    (bare / "workshop.toml").write_text(
        'name = "livery-bare"\n' + _edge("packages/forge", "test", "0.1.0")
    )
    _package(tmp_path, "tool", contract_extra=_edge("packages/forge", "tool", "0.1.0"))
    verify_workspace(tmp_path)
    assert write_test_requirements(tmp_path) == []
    assert not (bare / "pyproject.toml").exists()
    assert (
        "optional-dependencies"
        not in (tmp_path / "packages" / "tool" / "pyproject.toml").read_text()
    )


def test_a_test_edge_no_writer_takes_refuses_naming_both_sets(tmp_path: Path) -> None:
    skip_unless_installed("cmake", "conan")
    from livery.footman import Failed
    from livery.workshop import _lifecycle

    echo, lib, _native = _three_ecosystems(tmp_path)
    before = _tree(tmp_path)
    with pytest.raises(Failed) as refused:
        _lifecycle.declare_requirement(echo, lib, "0.1.0", kind="test")
    assert str(refused.value).startswith(
        "packages/echo holds python, and no writer of its set takes a test"
        " requirement on packages/lib, which holds cmake, cpp, conan:"
    )
    assert _tree(tmp_path) == before


def test_the_graph_fix_writes_the_test_requirements_then_locks_then_judges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop import _extensions, _packages
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import step_for

    order: list[str] = []

    def extensions(root: Path) -> list[str]:
        order.append(f"extensions at {root.name}")
        return []

    def requirements(root: Path) -> list[str]:
        order.append(f"test requirements at {root.name}")
        return [
            "  layering: packages/tool requires livery-forge at floor 1 for its"
            " tests (pyproject.toml)"
        ]

    def judged(root: Path) -> tuple[Package, ...]:
        order.append(f"judge at {root.name}")
        return ()

    def locked(*args: str, root: Path) -> None:
        order.append(f"uv {' '.join(args)} at {root.name}")

    monkeypatch.setattr(_extensions, "write_extensions", extensions)
    monkeypatch.setattr(_packages, "write_test_requirements", requirements)
    monkeypatch.setattr(_packages, "verify_graph", judged)
    monkeypatch.setattr("livery.workshop._uv.run_uv", locked)
    record = step_for("layering.graph")
    assert record.fix is not None
    record.fix(PhaseContext(root=tmp_path, packages=(), fix=True))
    name = tmp_path.name
    assert order == [
        f"extensions at {name}",
        f"test requirements at {name}",
        f"uv lock at {name}",
        f"judge at {name}",
    ]


# The one parse, and the rules an extension registers into it.


def test_each_base_rule_is_a_step_of_the_layering_phase_over_the_sources() -> None:
    from livery.workshop._influence import InputEntry
    from livery.workshop._steps import BASE_EXTENSION, step_for

    for step in RULES:
        record = step_for(f"layering.{step}")
        assert record.extension == BASE_EXTENSION
        assert record.inputs is not None
        assert record.inputs.reads == (
            InputEntry(category="source", suffixes=(".py",)),
            InputEntry(category="test", suffixes=(".py",)),
            InputEntry(category="test-support", suffixes=(".py",)),
            InputEntry(set="tasks"),
        )
        assert record.inputs.widens == (InputEntry(set="graph"),)
        # The sibling step's fix is the one rewrite among them.
        assert (record.fix is not None) == (step == "sibling-references")


def test_a_base_step_refuses_with_its_rules_findings_and_the_others_hold(
    tmp_path: Path,
) -> None:
    from livery.footman import Failed
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import step_for

    skip_unless_installed("python")
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(tmp_path, "high")
    _sourced(tmp_path, "high", "livery/high/__init__.py", "import livery.low\n")
    ctx = PhaseContext(root=tmp_path, packages=discover_packages(tmp_path))
    with pytest.raises(Failed) as raised:
        step_for("layering.sibling-references").run(ctx)
    assert str(raised.value).startswith("the workspace breaks its layering:\n  ")
    assert "packages/high: uses livery-low, and nothing it depends on" in str(
        raised.value
    )
    assert set(RULES) == {"base-imports-no-extension", "sibling-references"}
    step_for("layering.base-imports-no-extension").run(ctx)


def test_the_sibling_fix_rewrites_then_locks_a_moved_manifest_then_judges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop import _packages
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import step_for

    order: list[str] = []

    def written(root: Path) -> list[str]:
        order.append(f"fix at {root.name}")
        return [
            "  layering: packages/tool declares the build edge on packages/forge"
            " at floor 1 (pyproject.toml)"
        ]

    def judged(
        step: str, root: Path, packages: object, files: object = None
    ) -> list[str]:
        del root, packages, files
        order.append(f"judge {step}")
        return []

    def locked(*args: str, root: Path) -> None:
        order.append(f"uv {' '.join(args)} at {root.name}")

    monkeypatch.setattr(_packages, "write_edges", written)
    monkeypatch.setattr(_packages, "rule_problems", judged)
    monkeypatch.setattr("livery.workshop._uv.run_uv", locked)
    record = step_for("layering.sibling-references")
    assert record.fix is not None
    record.fix(PhaseContext(root=tmp_path, packages=(), fix=True))
    # The rewrite, the lock the moved manifest asks for, then the judge.
    assert order == [
        f"fix at {tmp_path.name}",
        f"uv lock at {tmp_path.name}",
        "judge sibling-references",
    ]


def test_the_sibling_fix_judges_the_contracts_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import step_for

    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(
        tmp_path,
        "mid",
        dependencies=("livery-low>=1.2.0,<2.0.0a0",),
    )
    _sourced(tmp_path, "mid", "livery/mid/__init__.py", "")
    _package(
        tmp_path,
        "high",
        dependencies=("livery-mid>=0.1.0,<0.2.0a0",),
    )
    _sourced(tmp_path, "high", "livery/high/__init__.py", "import livery.low\n")
    locked: list[str] = []

    def lock(*args: str, root: Path) -> None:
        locked.append(f"uv {' '.join(args)} at {root.name}")

    monkeypatch.setattr("livery.workshop._uv.run_uv", lock)
    record = step_for("layering.sibling-references")
    assert record.fix is not None
    # The run's packages are read before the fix writes: the judge that
    # follows the fix takes the edge it wrote.
    record.fix(
        PhaseContext(root=tmp_path, packages=discover_packages(tmp_path), fix=True)
    )
    pyproject = (tmp_path / "packages" / "high" / "pyproject.toml").read_text()
    assert '"livery-low>=1.2.0,<2.0.0a0"' in pyproject
    contract = (tmp_path / "packages" / "high" / "workshop.toml").read_text()
    assert "[[depends]]" not in contract
    assert locked == [f"uv lock at {tmp_path.name}"]


def test_a_src_at_the_workspace_root_refuses_naming_the_move(tmp_path: Path) -> None:
    _package(tmp_path, "tool")
    _forge_stub(tmp_path)
    (tmp_path / "src").mkdir()
    with pytest.raises(ValueError, match="src/ at the workspace root is not a member"):
        verify_workspace(tmp_path)


def test_models_test_edges_without_cycles_and_accepts_manifestless(
    tmp_path: Path,
) -> None:
    """Test/tool edges stay acyclic in the graph and manifestless packages pass."""
    from livery.workshop._graph import build_repository_graph, order_topologically
    from livery.workshop._packages import Edge

    # Manifestless package with [[depends]] test/tool edges is accepted cleanly.
    for name, body in (
        ("base", 'name = "acme-base"\n'),
        (
            "leaf",
            'name = "acme-leaf"\n'
            '[[depends]]\npath = "packages/base"\nkind = "tool"\nfloor = "0.1.0"\n'
            '[[depends]]\npath = "packages/base"\nkind = "test"\nfloor = "0.1.0"\n',
        ),
    ):
        d = tmp_path / "packages" / name
        d.mkdir(parents=True)
        (d / "workshop.toml").write_text(body, encoding="utf-8")
    verify_workspace(tmp_path)
    syn_pkgs = discover_packages(tmp_path)
    assert build_repository_graph(tmp_path, syn_pkgs).cycles() == ()

    # Topological order uses runtime/build edges alone (ignoring mutual test edge).
    a = Package(
        directory=tmp_path / "packages" / "a",
        path="packages/a",
        name="acme-a",
        depends=(Edge("packages/b", "test", "0.1.0"),),
    )
    b = Package(
        directory=tmp_path / "packages" / "b",
        path="packages/b",
        name="acme-b",
        depends=(Edge("packages/a", "runtime", "0.1.0"),),
    )
    assert [p.path for p in order_topologically((b, a))] == [
        "packages/a",
        "packages/b",
    ]


def test_pep735_dependency_groups_in_sparse_fallback_and_write_test_requirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sparse reads, fallback edges, and test writes honour PEP 735 groups."""
    from livery.workshop import _lifecycle
    from livery.workshop._packages import (
        Edge,
        _runtime_manifest_fallback_edges,
        _sparse_manifest_requirements,
        write_test_requirements,
    )

    # _sparse_manifest_requirements: [dependency-groups] without [project] table,
    # non-list group values, and optional-dependencies.test winning on duplicates.
    no_proj = (
        b"[dependency-groups]\n"
        b'meta = "not-a-list"\n'
        b'test = ["acme-a>=0.1.0", { include-group = "base" }]\n'
    )
    assert _sparse_manifest_requirements(no_proj) == ({}, {"acme-a": ">=0.1.0"})

    both = (
        b"[project]\n"
        b'name = "acme-b"\n'
        b'dependencies = ["acme-c>=0.2.0"]\n'
        b"[project.optional-dependencies]\n"
        b'test = ["acme-a>=0.3.0,<0.4.0a0"]\n'
        b"[dependency-groups]\n"
        b'test = ["acme-a>=0.1.0", "acme-d>=0.5.0"]\n'
        b'extra = ["acme-e"]\n'
    )
    assert _sparse_manifest_requirements(both) == (
        {"acme-c": ">=0.2.0"},
        {"acme-a": ">=0.3.0,<0.4.0a0", "acme-d": ">=0.5.0", "acme-e": ""},
    )

    # _runtime_manifest_fallback_edges collects PEP 735 [dependency-groups] as test.
    pkg_dir = tmp_path / "packages" / "leaf"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-leaf"\n\n'
        "[dependency-groups]\n"
        'test = ["acme-dep>=0.2.0,<0.3.0a0"]\n'
        'ignored = "not-a-list"\n',
        encoding="utf-8",
    )
    leaf = Package(
        directory=pkg_dir, path="packages/leaf", name="acme-leaf", depends=()
    )
    assert _runtime_manifest_fallback_edges(
        leaf, {"acme-leaf": "packages/leaf", "acme-dep": "packages/dep"}
    ) == [Edge(path="packages/dep", kind="test", floor="0.2.0")]

    # write_test_requirements skips unmaterialized package directories cleanly.
    ghost = Package(
        directory=tmp_path / "packages" / "ghost",
        path="packages/ghost",
        name="acme-ghost",
        depends=(Edge(path="packages/dep", kind="test", floor="0.2.0"),),
    )
    dep_dir = tmp_path / "packages" / "dep"
    dep_dir.mkdir(parents=True)
    dep = Package(
        directory=dep_dir,
        path="packages/dep",
        name="acme-dep",
        depends=(),
    )
    monkeypatch.setattr(
        "livery.workshop._packages.discover_packages", lambda _r: (ghost, dep)
    )
    called: list[str] = []

    def _declared(pkg: Package) -> dict[str, str]:
        called.append(pkg.path)
        return {}

    monkeypatch.setattr(_lifecycle, "declared_test_requirements", _declared)
    assert write_test_requirements(tmp_path) == []
    assert called == ["packages/dep"]


def test_a_member_used_from_its_release_is_no_sibling_of_the_others(
    tmp_path: Path,
) -> None:
    from livery.workshop._packages import neighbours

    skip_unless_installed("python")
    _forge_stub(tmp_path)
    _package(tmp_path, "low")
    _sourced(tmp_path, "low", "livery/low/__init__.py", "")
    _package(tmp_path, "high")
    _sourced(tmp_path, "high", "livery/high/__init__.py", "import livery.low\n")
    pyproject = tmp_path / "packages" / "high" / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace(
            "dependencies = []", 'dependencies = ["livery-low>=0.1.0"]'
        )
    )
    high = next(p for p in discover_packages(tmp_path) if p.path == "packages/high")
    assert [edge.path for edge in high.depends] == ["packages/low"]

    contract = tmp_path / "packages" / "low" / "workshop.toml"
    had = contract.read_text() if contract.is_file() else ""
    contract.write_text(f"use-release = true\n{had}")
    packages = discover_packages(tmp_path)
    high = next(p for p in packages if p.path == "packages/high")
    assert high.depends == ()
    assert neighbours(packages).owner_of("livery.low") == ""
    assert neighbours(packages).owner_of("livery.high") == "packages/high"
