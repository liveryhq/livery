"""Python's requirement writers, and the one parse its layering steps share.

The writers put a sibling's floor into a package's ``pyproject.toml``:
a runtime requirement into its dependencies, a test requirement into
its test extra. Each refuses a manifest with no ``[project]`` and
leaves a sibling of another ecosystem to that ecosystem's writer. The
layering phase parses each source once, whatever reads it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from extensions_python_host import (
    _bind_python_sdk_host as _bind_python_sdk_host,
)
from extensions_python_workspace import skip_unless_installed
from livery.extensions.python import _backend as _python
from livery.workshop._packages import verify_workspace
from livery.workshop_sdk import (
    Package,
)

_FAILURES = (BaseException,)


def _package(root: Path, name: str) -> None:
    directory = root / "packages" / name
    directory.mkdir(parents=True)
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "livery-{name}"\ndependencies = []\n'
    )


def _forge_stub(root: Path) -> None:
    # A member the graph's edges point at, with one clean source.
    ws_contract = root / "workshop.toml"
    if not ws_contract.exists():
        ws_contract.write_text('[workspace]\nextensions = ["python"]\n')
    src = root / "packages" / "forge" / "src"
    src.mkdir(parents=True)
    (src / "ok.py").write_text("import json\n")
    (root / "packages" / "forge" / "pyproject.toml").write_text(
        '[project]\nname = "livery-forge"\ndependencies = []\n'
    )


def _module(root: Path, package: str, name: str, body: str) -> Path:
    src = root / "packages" / package / "src"
    src.mkdir(parents=True, exist_ok=True)
    path = src / name
    path.write_text(body)
    return path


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


def test_python_s_writer_leaves_a_sibling_outside_its_ecosystem_alone(
    tmp_path: Path,
) -> None:
    # conan's own suite judges conan's writer the same way.
    skip_unless_installed("conan", "nanobind")
    echo, lib, native = _three_ecosystems(tmp_path)
    before = _tree(tmp_path)
    # Python's writer takes a sibling that holds python alone.
    assert _python.declare_requirement(echo, lib, "0.1.0") is None
    assert _tree(tmp_path) == before
    # It takes a sibling of its own ecosystem.
    assert _python.declare_requirement(native, echo, "0.1.0") == ["pyproject.toml"]


def _python_member(root: Path, name: str, pyproject: str, *listed: str) -> Package:
    """The package ``livery-<name>`` holding *listed*, its manifest *pyproject*."""
    directory = root / "packages" / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "pyproject.toml").write_text(pyproject)
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"livery-{name}",
        depends=(),
        extensions=listed,
    )


#: The comment a test extra the writer opens starts with.
OPENED = (
    "# The members this package's tests need beyond its dependencies, one\n"
    "# for each test edge of its workshop.toml, at the edge's floor.\n"
)


def test_the_python_test_requirement_refuses_without_project_and_skips_a_stranger(
    tmp_path: Path,
) -> None:
    low = _python_member(tmp_path, "low", '[project]\nname = "livery-low"\n', "python")
    native = _python_member(tmp_path, "native", "", "cmake")
    orphan = _python_member(tmp_path, "orphan", "[tool.uv]\npackage = false\n")
    with pytest.raises(_FAILURES, match="no \\[project\\] table"):
        _python.declare_test_requirement(orphan, low, "1.2.0")
    # A sibling that holds no python is another writer's.
    assert _python.declare_test_requirement(low, native, "1.2.0") is None
    assert (low.directory / "pyproject.toml").read_text() == (
        '[project]\nname = "livery-low"\n'
    )
    # An extra in a form the edit does not take refuses; nothing is written.
    odd = (
        '[project]\nname = "livery-odd"\n\n[project.optional-dependencies]\n'
        'test = ["pyyaml",\n    "livery-low"]\n'
    )
    taken = _python_member(tmp_path, "odd", odd, "python")
    with pytest.raises(
        _FAILURES,
        match=re.escape(
            "spells its test extra in a form this edit does not take; write"
            ' "livery-low>=1.2.0,<2.0.0a0" into it by hand'
        ),
    ):
        _python.declare_test_requirement(taken, low, "1.2.0")
    assert (taken.directory / "pyproject.toml").read_text() == odd


def test_the_python_test_requirement_opens_the_extra_joins_it_and_writes_the_floor(
    tmp_path: Path,
) -> None:
    low = _python_member(tmp_path, "low", '[project]\nname = "livery-low"\n', "python")
    urls = '\n[project.urls]\nRepository = "https://example.test"\n'
    # No extra at all: the table opens after [project], before the next.
    bare = _python_member(
        tmp_path, "bare", f'[project]\nname = "livery-bare"\n{urls}', "python"
    )
    assert _python.declare_test_requirement(bare, low, "1.2.0") == ["pyproject.toml"]
    assert (bare.directory / "pyproject.toml").read_text() == (
        '[project]\nname = "livery-bare"\n\n[project.optional-dependencies]\n'
        f'{OPENED}test = ["livery-low>=1.2.0,<2.0.0a0"]\n{urls}'
    )
    # Carried already: nothing to write.
    assert _python.declare_test_requirement(bare, low, "1.2.0") == []
    # A table without the extra: it gains the extra at its end.
    other = _python_member(
        tmp_path,
        "other",
        '[project]\nname = "livery-other"\n\n[project.optional-dependencies]\n'
        f'# Why.\ncli = ["click"]\n{urls}',
        "python",
    )
    _python.declare_test_requirement(other, low, "1.2.0")
    assert (other.directory / "pyproject.toml").read_text() == (
        '[project]\nname = "livery-other"\n\n[project.optional-dependencies]\n'
        f'# Why.\ncli = ["click"]\n{OPENED}'
        f'test = ["livery-low>=1.2.0,<2.0.0a0"]\n{urls}'
    )
    # A line at another floor is replaced where it stands, and a new one
    # joins the end while the extra fits on its line.
    inline = _python_member(
        tmp_path,
        "inline",
        '[project]\nname = "livery-inline"\n\n[project.optional-dependencies]\n'
        'test = ["livery-low>=1.0.0", "pyyaml"]  # kept\n',
        "python",
    )
    _python.declare_test_requirement(inline, low, "1.2.0")
    deep = _python_member(tmp_path, "d", '[project]\nname = "x"\n', "python")
    _python.declare_test_requirement(inline, deep, "1.0.0")
    assert (
        (inline.directory / "pyproject.toml")
        .read_text()
        .endswith(
            'test = ["livery-low>=1.2.0,<2.0.0a0", "pyyaml",'
            ' "livery-d>=1.0.0,<2.0.0a0"]  # kept\n'
        )
    )
    # Past 88 columns the extra spreads to a line each, comments kept.
    longer = _python_member(
        tmp_path,
        "another-sibling-with-a-long-name",
        '[project]\nname = "y"\n',
        "python",
    )
    _python.declare_test_requirement(inline, longer, "1.0.0")
    spread = (
        "test = [  # kept\n"
        '    "livery-low>=1.2.0,<2.0.0a0",\n'
        '    "pyyaml",\n'
        '    "livery-d>=1.0.0,<2.0.0a0",\n'
        '    "livery-another-sibling-with-a-long-name>=1.0.0,<2.0.0a0",\n'
        "]\n"
    )
    assert (inline.directory / "pyproject.toml").read_text().endswith(spread)
    # A spread extra: a line at another floor is replaced, its comments kept.
    _python.declare_test_requirement(inline, low, "2.0.0")
    assert (
        (inline.directory / "pyproject.toml")
        .read_text()
        .endswith(
            spread.replace("livery-low>=1.2.0,<2.0.0a0", "livery-low>=2.0.0,<3.0.0a0")
        )
    )
    # No floor: the name alone.
    plain = _python_member(
        tmp_path, "plain", '[project]\nname = "livery-plain"\n', "python"
    )
    _python.declare_test_requirement(plain, low, "")
    assert 'test = ["livery-low"]' in (plain.directory / "pyproject.toml").read_text()
    assert _python.declare_test_requirement(plain, low, "") == []


def test_a_test_extra_naming_the_sibling_twice_keeps_one_line_at_the_floor(
    tmp_path: Path,
) -> None:
    low = _python_member(tmp_path, "low", '[project]\nname = "livery-low"\n', "python")
    table = '[project]\nname = "livery-{0}"\n\n[project.optional-dependencies]\n{1}'
    # One requirement to a line: the first naming the sibling takes the
    # floor, and the later ones go.
    spread = _python_member(
        tmp_path,
        "spread",
        table.format(
            "spread",
            'test = [\n    "livery-low>=1.0",\n    "pyyaml",\n'
            '    "livery-low>=1.1",\n]\n',
        ),
        "python",
    )
    assert _python.declare_test_requirement(spread, low, "1.2.0") == ["pyproject.toml"]
    assert (
        (spread.directory / "pyproject.toml")
        .read_text()
        .endswith('test = [\n    "livery-low>=1.2.0,<2.0.0a0",\n    "pyyaml",\n]\n')
    )
    # On one line, the same.
    inline = _python_member(
        tmp_path,
        "inline",
        table.format(
            "inline", 'test = ["livery-low>=1.0", "livery-low>=1.1", "pyyaml"]\n'
        ),
        "python",
    )
    _python.declare_test_requirement(inline, low, "1.2.0")
    assert (
        (inline.directory / "pyproject.toml")
        .read_text()
        .endswith('test = ["livery-low>=1.2.0,<2.0.0a0", "pyyaml"]\n')
    )
    # A spread extra that does not name the sibling gains it at its end.
    other = _python_member(
        tmp_path,
        "other",
        table.format("other", 'test = [\n    "pyyaml",\n]\n'),
        "python",
    )
    _python.declare_test_requirement(other, low, "1.2.0")
    assert (
        (other.directory / "pyproject.toml")
        .read_text()
        .endswith('test = [\n    "pyyaml",\n    "livery-low>=1.2.0,<2.0.0a0",\n]\n')
    )


def test_the_python_requirement_joins_a_list_opens_one_or_refuses_without_project(
    tmp_path: Path,
) -> None:
    def member(name: str, pyproject: str) -> Package:
        directory = tmp_path / "packages" / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "pyproject.toml").write_text(pyproject)
        return Package(
            directory=directory,
            path=f"packages/{name}",
            name=f"livery-{name}",
            depends=(),
            extensions=("python",),
        )

    low = member("low", '[project]\nname = "livery-low"\n')
    listed = member(
        "listed",
        '[project]\nname = "livery-listed"\ndependencies = [\n    "pyyaml",\n]\n',
    )
    assert _python.declare_requirement(listed, low, "1.2.0") == ["pyproject.toml"]
    assert (listed.directory / "pyproject.toml").read_text() == (
        '[project]\nname = "livery-listed"\ndependencies = [\n'
        '    "pyyaml",\n    "livery-low>=1.2.0,<2.0.0a0",\n]\n'
    )
    inline = member("inline", '[project]\nname = "livery-inline"\ndependencies = []\n')
    _python.declare_requirement(inline, low, "1.2.0")
    assert (inline.directory / "pyproject.toml").read_text() == (
        '[project]\nname = "livery-inline"\ndependencies = [\n'
        '    "livery-low>=1.2.0,<2.0.0a0",\n]\n'
    )
    bare = member("bare", '[project]\nname = "livery-bare"\n')
    _python.declare_requirement(bare, low, "1.2.0")
    assert (
        '"livery-low>=1.2.0,<2.0.0a0"'
        in (bare.directory / "pyproject.toml").read_text()
    )
    # Already declared, at any constraint: nothing to write.
    assert _python.declare_requirement(bare, low, "9.9.9") == []
    orphan = member("orphan", "[tool.uv]\npackage = false\n")
    with pytest.raises(_FAILURES, match="no \\[project\\] table"):
        _python.declare_requirement(orphan, low, "1.2.0")


def test_python_caret_bound_covers_every_semver_form() -> None:
    assert _python.python_caret_bound("1.2.3") == ">=1.2.3,<2.0.0a0"
    assert _python.python_caret_bound("0.3.1") == ">=0.3.1,<0.4.0a0"
    assert _python.python_caret_bound("0.3.1.dev5") == ">=0.3.1.dev5,<0.4.0a0"
    assert _python.python_caret_bound("0.0.2") == ">=0.0.2,<0.0.3a0"
    assert _python.python_caret_bound("0.1") == ">=0.1"
    assert _python.python_caret_bound("0.1.x") == ">=0.1.x"


# The one parse, and the rules an extension registers into it.


def test_the_layering_phase_parses_each_source_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.python import _declared, _parse, _terminal
    from livery.extensions.python._parse import RuleContext
    from livery.extensions.python._reaches import scan
    from livery.workshop import _lifecycle

    _package(tmp_path, "tool")
    _module(tmp_path, "tool", "a.py", "import json\n")
    _module(tmp_path, "tool", "b.py", "import os\n")
    (tmp_path / "tasks.py").write_text("x = 1\n")
    _forge_stub(tmp_path)
    counted: list[Path] = []
    real = _parse._parse

    def counting(path: Path) -> _parse.Parsed | None:
        counted.append(path)
        return real(path)

    def gate() -> None:
        # The base's rules, the python extension's three steps, and each
        # package's references answer.
        packages = verify_workspace(tmp_path)
        modules = _parse.parsed_modules(tmp_path, packages)
        assert scan(modules, packages) == {}
        assert _terminal.problems(modules) == []
        assert _declared.problems(RuleContext(tmp_path, packages)) == []
        for package in packages:
            assert _lifecycle.references(package)

    monkeypatch.setattr(_parse, "_parse", counting)
    _parse._PARSED.clear()
    gate()
    assert sorted(p.name for p in counted) == ["a.py", "b.py", "ok.py", "tasks.py"]
    # The memo: a second gate over the same bytes parses nothing.
    gate()
    assert len(counted) == 4
    # An edited file parses again, once.
    _module(tmp_path, "tool", "a.py", "import json\nimport re\n")
    gate()
    assert [p.name for p in counted[4:]] == ["a.py"]


def test_two_steps_reading_one_source_at_once_parse_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The layering steps run on threads, and each walks the same files in order."""
    import threading

    from livery.extensions.python import _parse

    _package(tmp_path, "tool")
    source = _module(tmp_path, "tool", "a.py", "import json\n")
    _parse._PARSED.clear()
    counted: list[Path] = []
    answers: list[_parse.Parsed | None] = []
    real = _parse._parse

    def read() -> None:
        answers.append(_parse.parsed_source(source))

    second = threading.Thread(target=read)

    def parsing(path: Path) -> _parse.Parsed | None:
        counted.append(path)
        if len(counted) == 1:
            # The second reader arrives while the first still parses.
            second.start()
            second.join(0.05)
        return real(path)

    monkeypatch.setattr(_parse, "_parse", parsing)
    read()
    second.join()
    assert counted == [source]
    assert answers[0] is not None
    assert answers[0] is answers[1]


def test_a_rule_over_every_package_discovers_the_workspace_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A package with an optional extra needs every member to answer its references."""
    from livery.workshop import _packages

    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    for name in ("one", "two", "three"):
        _package(tmp_path, name)
        manifest = tmp_path / "packages" / name / "pyproject.toml"
        manifest.write_text(
            f'[project]\nname = "livery-{name}"\nversion = "0.1.0"\n'
            '[project.optional-dependencies]\nextra = ["elsewhere"]\n'
        )
        _module(tmp_path, name, "a.py", "import json\n")
    packages = _packages.discover_packages(tmp_path)
    assert len(packages) == 3
    derived: list[str] = []
    real = _packages._derive_package_extensions

    def deriving(member: str, *args: Any, **kwargs: Any) -> tuple[tuple[str, ...], str]:
        derived.append(member)
        return real(member, *args, **kwargs)

    monkeypatch.setattr(_packages, "_derive_package_extensions", deriving)
    for rule in _packages.RULES:
        derived.clear()
        assert _packages.rule_problems(rule, tmp_path, packages) == []
        assert sorted(derived) == ["one", "three", "two"]
    # So does the fix.
    derived.clear()
    assert _packages.write_edges(tmp_path) == []
    assert sorted(derived) == ["one", "three", "two"]


def test_a_source_that_does_not_parse_or_is_gone_is_left_out(tmp_path: Path) -> None:
    # The syntax gate names a broken file; the rules read what parses.
    from livery.extensions.python import _parse
    from livery.workshop import discover_packages

    _package(tmp_path, "tool")
    _module(tmp_path, "tool", "ok.py", "import json\n")
    broken = _module(tmp_path, "tool", "broken.py", "def broken(:\n")
    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    modules = _parse.parsed_modules(tmp_path, discover_packages(tmp_path))
    assert [module.relative for module in modules] == ["packages/tool/src/ok.py"]
    assert _parse.parsed_source(broken) is None
    # A file that is gone is no source to read.
    assert (
        _parse.parsed_source(tmp_path / "packages" / "tool" / "src" / "gone.py") is None
    )
    # A broken file is never kept as parsed: fixed, it is read.
    broken.write_text("import os\n\n\ndef fixed() -> None:\n    pass\n")
    parsed = _parse.parsed_source(broken)
    assert parsed is not None
    assert [reference.name for reference in parsed.references] == ["os"]


def test_declared_test_requirements_reads_dependency_groups(tmp_path: Path) -> None:
    """PEP 735 `[dependency-groups]` satisfies test edges without a `test` extra."""
    low = _python_member(tmp_path, "low", '[project]\nname = "livery-low"\n', "python")
    missing = Package(
        directory=tmp_path / "packages" / "missing",
        path="packages/missing",
        name="livery-missing",
        depends=(),
        extensions=("python",),
    )
    assert _python.declared_test_requirements(missing) == {}

    grouped = _python_member(
        tmp_path,
        "grouped",
        (
            '[project]\nname = "livery-grouped"\n'
            '\n[dependency-groups]\ntest = ["livery-low", {include-group = "other"}]\n'
            'other = ["pytest"]\n'
            'ignored = "not-a-list"\n'
        ),
        "python",
    )
    assert _python.declared_test_requirements(grouped) == {
        "livery-low": "",
        "pytest": "",
    }
    assert _python.declare_test_requirement(grouped, low, "") == []
    assert "optional-dependencies" not in (
        grouped.directory / "pyproject.toml"
    ).read_text(encoding="utf-8")

    # Optional extra wins on duplicate names.
    both = _python_member(
        tmp_path,
        "both",
        (
            '[project]\nname = "livery-both"\n'
            '\n[project.optional-dependencies]\ntest = ["livery-low>=2.0.0"]\n'
            '\n[dependency-groups]\ntest = ["livery-low>=1.0.0"]\n'
        ),
        "python",
    )
    assert _python.declared_test_requirements(both) == {"livery-low": ">=2.0.0"}


def test_declare_test_requirement_updates_dependency_groups_in_place(
    tmp_path: Path,
) -> None:
    """Updating a sibling floor in [dependency-groups] edits it in place."""
    low = _python_member(tmp_path, "low", '[project]\nname = "livery-low"\n', "python")

    # Last table in pyproject.toml: updated in place, no optional-dependencies added.
    tail = _python_member(
        tmp_path,
        "tail",
        (
            '[project]\nname = "livery-tail"\n\n'
            "[dependency-groups]\n"
            'test = ["livery-low>=1.0.0", "pytest"]\n'
        ),
        "python",
    )
    assert _python.declare_test_requirement(tail, low, "1.2.0") == ["pyproject.toml"]
    tail_text = (tail.directory / "pyproject.toml").read_text(encoding="utf-8")
    assert "optional-dependencies" not in tail_text
    assert 'test = ["livery-low>=1.2.0,<2.0.0a0", "pytest"]' in tail_text

    # Followed by another table: preserves the following table verbatim.
    mid = _python_member(
        tmp_path,
        "mid",
        (
            '[project]\nname = "livery-mid"\n\n'
            "[dependency-groups]\n"
            'test = [\n    "livery-low>=1.0.0",\n    "pytest",\n]\n\n'
            "[tool.ruff]\nline-length = 88\n"
        ),
        "python",
    )
    assert _python.declare_test_requirement(mid, low, "2.0.0") == ["pyproject.toml"]
    mid_text = (mid.directory / "pyproject.toml").read_text(encoding="utf-8")
    assert "optional-dependencies" not in mid_text
    assert '    "livery-low>=2.0.0,<3.0.0a0",\n' in mid_text
    assert "[tool.ruff]\nline-length = 88\n" in mid_text

    # Unsupported multiline spelling refuses cleanly without rewriting.
    odd_text = (
        '[project]\nname = "livery-odd-dg"\n\n'
        "[dependency-groups]\n"
        'test = ["pytest",\n    "livery-low>=1.0.0"]\n'
    )
    odd = _python_member(tmp_path, "odd-dg", odd_text, "python")
    with pytest.raises(
        _FAILURES,
        match=re.escape(
            "spells its [dependency-groups] test group in a form this edit does"
            ' not take; write "livery-low>=1.2.0,<2.0.0a0" into it by hand'
        ),
    ):
        _python.declare_test_requirement(odd, low, "1.2.0")
    assert (odd.directory / "pyproject.toml").read_text(encoding="utf-8") == odd_text

    # When [dependency-groups] does not name the sibling (or is unparseable),
    # fall back to [project.optional-dependencies] test.
    other = _python_member(
        tmp_path,
        "other-dg",
        (
            '[project]\nname = "livery-other-dg"\n\n'
            "[dependency-groups]\n"
            'test = ["pytest"]\n'
        ),
        "python",
    )
    assert _python.declare_test_requirement(other, low, "1.2.0") == ["pyproject.toml"]
    assert "[project.optional-dependencies]\n" in (
        other.directory / "pyproject.toml"
    ).read_text(encoding="utf-8")

    bad_dg = _python_member(
        tmp_path,
        "bad-dg",
        '[project]\nname = "livery-bad-dg"\n\n[dependency-groups]\ntest = [\n',
        "python",
    )
    assert _python._table_names_dependency("test = [\n", "test", "livery-low") is False
    assert _python.declare_test_requirement(bad_dg, low, "1.2.0") == ["pyproject.toml"]
    assert "[project.optional-dependencies]\n" in (
        bad_dg.directory / "pyproject.toml"
    ).read_text(encoding="utf-8")

    # When both tables name the sibling, [project.optional-dependencies] test wins.
    both = _python_member(
        tmp_path,
        "both-upd",
        (
            '[project]\nname = "livery-both-upd"\n\n'
            '[project.optional-dependencies]\ntest = ["livery-low>=1.0.0"]\n\n'
            '[dependency-groups]\ntest = ["livery-low>=1.0.0"]\n'
        ),
        "python",
    )
    assert _python.declare_test_requirement(both, low, "2.0.0") == ["pyproject.toml"]
    both_text = (both.directory / "pyproject.toml").read_text(encoding="utf-8")
    assert (
        '[project.optional-dependencies]\ntest = ["livery-low>=2.0.0,<3.0.0a0"]\n'
        in both_text
    )
    assert '[dependency-groups]\ntest = ["livery-low>=1.0.0"]\n' in both_text


def test_read_manifest_data_reads_sparse_head_and_handles_missing_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_read_manifest_data reads sparse HEAD blobs and returns {} on failures."""
    # Standalone package outside a workspace root.
    standalone = Package(
        directory=tmp_path / "orphan-dir",
        path="packages/orphan-dir",
        name="livery-orphan",
        depends=(),
    )
    assert _python.declared_test_requirements(standalone) == {}

    # Unreadable file (OSError) and malformed TOML both return {}.
    unreadable = _python_member(
        tmp_path, "unreadable", '[project]\nname = "livery-u"\n', "python"
    )
    orig_read = Path.read_text

    def _boom(self: Path, *args: object, **kwargs: object) -> str:
        if self == unreadable.directory / "pyproject.toml":
            raise OSError("denied")
        return orig_read(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _boom)
    assert _python._read_manifest_data(unreadable) == {}
    monkeypatch.undo()

    broken = _python_member(tmp_path, "broken", "[project\nname = ", "python")
    assert _python._read_manifest_data(broken) == {}

    # Active sparse checkout: unmaterialized pyproject.toml read from HEAD blob.
    ws = tmp_path / "ws"
    (ws / "packages" / "in-cone").mkdir(parents=True)
    (ws / "workshop.toml").write_text('[workspace]\nname = "ws"\n', encoding="utf-8")
    pkg_out = Package(
        directory=ws / "packages" / "out-of-cone",
        path="packages/out-of-cone",
        name="livery-out",
        depends=(),
        extensions=("python",),
    )
    pkg_absent = Package(
        directory=ws / "packages" / "absent",
        path="packages/absent",
        name="livery-absent",
        depends=(),
        extensions=("python",),
    )
    monkeypatch.setattr("livery.workshop._packages.is_sparse_checkout", lambda _r: True)
    monkeypatch.setattr(
        "livery.workshop._packages.sparse_file_bytes",
        lambda _r, rel: (
            b'[project]\nname = "livery-out"\n'
            b'[project.optional-dependencies]\ntest = ["livery-low>=2.0.0"]\n'
            b'[dependency-groups]\ntest = ["livery-low>=1.0.0", "livery-mid"]\n'
            if rel == "packages/out-of-cone/pyproject.toml"
            else None
        ),
    )
    assert _python.declared_test_requirements(pkg_out) == {
        "livery-low": ">=2.0.0",
        "livery-mid": "",
    }
    assert _python.declared_test_requirements(pkg_absent) == {}


def test_the_collector_is_off_while_sources_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every kept tree is alive, so a collection visits each and frees nothing."""
    import gc

    from livery.extensions.python import _parse
    from livery.workshop import discover_packages

    _package(tmp_path, "tool")
    _module(tmp_path, "tool", "ok.py", "import json\n")
    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    packages = discover_packages(tmp_path)
    on: list[bool] = []
    frozen: list[bool] = []
    real = _parse._parse

    def watching(path: Path) -> _parse.Parsed | None:
        on.append(gc.isenabled())
        return real(path)

    monkeypatch.setattr(_parse, "_parse", watching)
    monkeypatch.setattr(gc, "freeze", lambda: frozen.append(gc.isenabled()))

    # A process that turned the collector off keeps it off, and keeps its
    # own say over what the collector looks at.
    _parse._PARSED.clear()
    gc.disable()
    try:
        _parse.parsed_modules(tmp_path, packages)
        assert not gc.isenabled()
    finally:
        gc.enable()
    assert (on, frozen) == ([False], [])

    # A read that fails turns it on again.
    with pytest.raises(OSError, match="gone"), _parse.many_sources():
        raise OSError("gone")
    assert gc.isenabled()
    assert frozen == []

    # The trees move out of the collector's reach before it is on again.
    _parse._PARSED.clear()
    with _parse.many_sources():
        _parse.parsed_modules(tmp_path, packages)
        assert not gc.isenabled()
        assert frozen == []
    assert gc.isenabled()
    assert (on, frozen) == ([False, False], [False])

    # Everything was in the memo: nothing new to move.
    _parse.parsed_modules(tmp_path, packages)
    assert frozen == [False]
