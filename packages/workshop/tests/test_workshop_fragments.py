"""Configuration fragments: refusals first, then what the records render."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.workshop import _steps
from livery.workshop._fragment_engine import (
    compose_package,
    compose_project,
    package_fragment,
)
from livery.workshop._fragment_engine import (
    step_fragment as Fragment,
)
from livery.workshop._phases import PhaseContext
from livery.workshop._steps import (
    StepRecord,
    register_step,
    unregister_step,
)
from workshop_installed import skip_unless_installed

_FAILURES = (BaseException,)


@pytest.fixture
def restored_steps():
    state = _steps.snapshot()
    yield
    _steps.restore(state)


def _noop(ctx: PhaseContext) -> None:
    del ctx


def _data() -> dict[str, object]:
    return {
        "packages": [],
        "py": [],
        "native": [],
        "python_floor": "3.14",
        "namespace_package": "livery",
        "runner_prog": "fm",
        "project_name": "x",
        "kind": "",
    }


# The refusals first.


def test_a_fragment_for_a_file_the_render_does_not_write_refuses(
    restored_steps,
) -> None:
    with pytest.raises(
        _FAILURES, match="'Makefile' names a file the render does not write"
    ):
        register_step(
            StepRecord("acme", "lint", _noop, fragments=(Fragment("Makefile", "x"),))
        )
    with pytest.raises(
        _FAILURES, match="applies to the whole workspace and names no extension"
    ):
        register_step(
            StepRecord(
                "acme",
                "lint",
                _noop,
                fragments=(Fragment("pyproject.toml", "x", extensions=("python",)),),
            )
        )
    # A per-package file is one a fragment names extensions for; without
    # them, the file is no project file the render writes.
    with pytest.raises(_FAILURES, match="a fragment that names extensions is rendered"):
        register_step(
            StepRecord("acme", "lint", _noop, fragments=(Fragment(".clang-tidy", "x"),))
        )


def _native_style() -> StepRecord:
    """A base step carrying a per-package file for each C or C++ package."""
    record = StepRecord(
        "native-style",
        "lint",
        _noop,
        scope="package",
        extensions=("cpp",),
        fragments=(
            Fragment(
                ".native-style", "# for a C or C++ package\n", extensions=("cpp",)
            ),
        ),
    )
    register_step(record)
    return record


def test_a_withdrawn_steps_file_is_kept_when_edited_and_removed_when_unedited(
    tmp_path: Path, restored_steps, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._fragment_engine import read_rendered
    from livery.workshop._shipped_files import deliver, shipped_drift

    skip_unless_installed("conan")
    record = _native_style()
    root = tmp_path / "ws"
    member = root / "packages" / "native"
    member.mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["cmake", "conan"]\n'
    )
    (member / "workshop.toml").write_text('name = "acme-native"\n')
    (member / "CMakeLists.txt").write_text("project(native)\n")
    (member / "conanfile.py").write_text(
        "from conan import ConanFile\n"
        'class Native(ConanFile):\n    name = "acme-native"\n'
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    # The engine writes the file and its receipt in the package.
    assert "  wrote packages/native/.native-style" in deliver(root)
    assert ".native-style" in read_rendered(member)
    assert "C or C++" in (member / ".native-style").read_text()
    assert deliver(root) == []
    # The step withdrawn: the edited arm first, kept and named.
    unregister_step("lint.native-style")
    (member / ".native-style").write_text("mine\n")
    # The gate's prose follows the withdrawn step too; the package's
    # lines are the ones under test.
    assert [line for line in deliver(root) if "packages/" in line] == [
        "  kept packages/native/.native-style: no listed extension renders it,"
        " and it was edited here, so it stays as the repository's own"
    ]
    assert (member / ".native-style").is_file()
    assert ".native-style" not in read_rendered(member)
    # The unedited arm: removed by the next delivery, and no drift after.
    (member / ".native-style").unlink()
    register_step(record)
    deliver(root)
    unregister_step("lint.native-style")
    assert [line for line in deliver(root) if "packages/" in line] == [
        "  removed packages/native/.native-style: no listed extension renders it"
    ]
    assert not (member / ".native-style").is_file()
    assert shipped_drift(root) == []


def test_an_unreceipted_copy_is_adopted_when_equal_and_kept_when_not(
    tmp_path: Path, restored_steps: None
) -> None:
    from livery.workshop._fragment_engine import read_rendered
    from livery.workshop._shipped_files import settle_package

    # A package file is any file a registered step's fragment for
    # extensions names: a native step's, and an extension's style beside it.
    _native_style()
    register_step(
        StepRecord(
            "acme-style",
            "format",
            _noop,
            scope="package",
            extensions=("cpp",),
            fragments=(Fragment(".acme-style", "acme style\n", extensions=("cpp",)),),
        )
    )
    member = tmp_path / "packages" / "native"
    member.mkdir(parents=True)
    held = ("cmake", "conan", "cpp")
    rendered = compose_package(held, ".acme-style", _data())
    assert rendered == "acme style\n"
    (member / ".acme-style").write_bytes(rendered.encode())
    other = member / ".native-style"
    other.write_text("mine\n")
    assert settle_package(member, held) == [
        "  kept .native-style: edited here, so it is not rewritten; delete it to"
        " take the rendered file"
    ]
    assert ".acme-style" in read_rendered(member)  # adopted
    assert other.read_text() == "mine\n"


# Then what the records render.


def test_unregistering_a_tools_steps_removes_every_trace(restored_steps) -> None:
    from livery.workshop._steps import tools_for

    register_step(
        StepRecord(
            "bystander",
            "lint",
            _noop,
            fragments=(Fragment("pyproject.toml", "[tool.bystander]\nx = 1\n"),),
        )
    )
    for phase in ("typecheck", "typecomplete"):
        register_step(
            StepRecord(
                "acme",
                phase,
                _noop,
                extensions=("python",),
                tools=("acme",),
                fragments=(Fragment("pyproject.toml", "[tool.acme]\nstrict = true\n"),)
                if phase == "typecheck"
                else (),
            )
        )
    composed = compose_project(_data())
    assert "[tool.acme]" in composed["pyproject.toml"]
    unregister_step("typecheck.acme")
    unregister_step("typecomplete.acme")
    composed = compose_project(_data())
    assert "[tool.acme" not in composed["pyproject.toml"]
    assert "acme" not in {tool for tool, _ in tools_for(("python",))}
    assert "[tool.bystander]" in composed["pyproject.toml"]


def test_a_package_fragment_resolves_by_the_extensions_a_package_holds(
    restored_steps,
) -> None:
    record = _native_style()
    data = _data()
    native = compose_package(("cmake", "conan", "cpp"), ".native-style", data)
    nano = compose_package(("python", "cpp"), ".native-style", data)
    assert native == nano == "# for a C or C++ package\n"
    assert package_fragment(("python",), ".native-style") is None
    # Two steps carrying one file for what one package holds: the first
    # by name renders it there, and the other wherever it alone applies.
    register_step(
        StepRecord(
            "acme-tidy",
            "lint",
            _noop,
            scope="package",
            extensions=("cmake",),
            extension="acme.brand",
            fragments=(
                Fragment(".native-style", "Checks: acme-*\n", extensions=("cmake",)),
            ),
        )
    )
    found = package_fragment(("cmake", "conan", "cpp"), ".native-style")
    assert found is not None and found[1] == "lint.acme-tidy"
    assert package_fragment(("python", "cpp"), ".native-style") == (
        record.fragments[0].text,
        "lint.native-style",
    )


def test_unmounting_extension_from_one_package_cleans_up_its_rendered_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #1309: removing an extension cleans up its rendered files cleanly."""
    from livery.workshop._fragment_engine import read_once, read_rendered
    from livery.workshop._shipped_files import deliver, shipped_drift

    skip_unless_installed("cmake", "conan")
    root = tmp_path / "ws"
    (root / "packages" / "alpha").mkdir(parents=True)
    (root / "packages" / "beta").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nnamespace = "acme"\n'
        'authors = [{ name = "A", email = "a@example.com" }]\n'
        'copyright-year = "2026"\n'
        'extensions = ["cmake", "conan"]\n'
    )
    (root / "packages" / "alpha" / "workshop.toml").write_text('name = "acme-alpha"\n')
    (root / "packages" / "alpha" / "CMakeLists.txt").write_text("project(alpha)\n")
    (root / "packages" / "alpha" / "conanfile.py").write_text(
        "from conan import ConanFile\n"
        'class Alpha(ConanFile):\n    name = "acme-alpha"\n'
    )
    (root / "packages" / "beta" / "workshop.toml").write_text('name = "acme-beta"\n')
    (root / "packages" / "beta" / "CMakeLists.txt").write_text("project(beta)\n")
    (root / "packages" / "beta" / "conanfile.py").write_text(
        'from conan import ConanFile\nclass Beta(ConanFile):\n    name = "acme-beta"\n'
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    deliver(root)
    # Both packages receive cmake's kept .gitignore and written-once starters.
    assert (root / "packages" / "alpha" / ".gitignore").is_file()
    assert (root / "packages" / "beta" / ".gitignore").is_file()
    assert ".gitignore" in read_rendered(root / "packages" / "alpha")
    assert "README.md" in read_once(root / "packages" / "alpha")
    assert shipped_drift(root) == []

    # Remove CMakeLists.txt from alpha alone while beta still has it: alpha's
    # kept .gitignore is removed cleanly, beta's stays, and alpha's
    # written-once user files (README.md) are untouched.
    (root / "packages" / "alpha" / "CMakeLists.txt").unlink()
    lines = deliver(root)
    assert (
        "  removed packages/alpha/.gitignore: no listed extension renders it" in lines
    )
    assert not (root / "packages" / "alpha" / ".gitignore").exists()
    assert ".gitignore" not in read_rendered(root / "packages" / "alpha")
    assert (root / "packages" / "beta" / ".gitignore").is_file()
    assert (root / "packages" / "alpha" / "README.md").is_file()
    assert shipped_drift(root) == []


def test_compose_project_and_package_fragment_respect_active_owners(
    restored_steps: None,
) -> None:
    """Issue #1309: unlisted extension step fragments do not leak into renders."""
    register_step(
        StepRecord(
            "kept-owner",
            "lint",
            _noop,
            extension="livery.workshop",
            fragments=(Fragment("pyproject.toml", "[tool.kept]\nx = 1\n"),),
        )
    )
    register_step(
        StepRecord(
            "removed-owner",
            "lint",
            _noop,
            extension="acme.removed",
            fragments=(
                Fragment("pyproject.toml", "[tool.removed]\ny = 2\n"),
                Fragment(".style", "removed\n", extensions=("cpp",)),
            ),
        )
    )
    composed = compose_project(_data(), owners=("livery.workshop",))
    assert "[tool.kept]" in composed["pyproject.toml"]
    assert "[tool.removed]" not in composed["pyproject.toml"]
    assert package_fragment(("cpp",), ".style", owners=("livery.workshop",)) is None
    assert package_fragment(("cpp",), ".style", owners=("acme.removed",)) == (
        "removed\n",
        "lint.removed-owner",
    )


def test_legacy_fragments_module_is_retired() -> None:
    import livery.workshop._fragment_engine as engine

    workshop_pkg_dir = Path(engine.__file__).resolve().parent
    assert not (workshop_pkg_dir / "_fragments.py").exists()


def test_evaluate_when_supports_subscripts_dicts_and_short_circuit_values() -> None:
    from livery.workshop._fragment_engine import _evaluate_when

    data = {
        "contract": {
            "launchers": {"platforms": ["windows", "linux"], "setup-ps1": False}
        },
        "step_enabled": {"lint.ruff": True, "typecomplete.basedpyright": False},
        "seq": ["alpha", "beta"],
    }
    assert _evaluate_when("step_enabled['lint.ruff']", data, "t:1") is True
    assert (
        _evaluate_when("step_enabled['typecomplete.basedpyright']", data, "t:2")
        is False
    )
    assert _evaluate_when("step_enabled['missing.step']", data, "t:3") is False
    assert (
        _evaluate_when(
            "'linux' in (contract['launchers']['platforms'] or ['macos'])",
            data,
            "t:4",
        )
        is True
    )
    assert (
        _evaluate_when(
            "'macos' in (contract['missing']['platforms'] or ['macos'])",
            data,
            "t:5",
        )
        is True
    )
    assert _evaluate_when("seq[0] == 'alpha' and seq[9] == None", data, "t:6") is True
    assert (
        _evaluate_when("'k' in {'k': 1} and 'z' not in {'k': 1}", data, "t:7") is True
    )


def test_when_guards_filter_queries_and_toolroom_contributions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._extensions import extension_tools
    from livery.workshop._queries import EDITOR_EXTENSIONS, answer
    from workshop_extension_fakes import fake_package_extensions

    fake_package_extensions(
        tmp_path / "ext",
        monkeypatch,
        guarded=(
            '[extension]\ndescription = "guarded"\n\n'
            '[queries.editor-extensions]\nvalue = ["acme.ext"]\n'
            "when = \"step_options['lint.acme']['flag']\"\n\n"
            '[toolroom]\nrequires = ["ruff"]\n'
            "when = \"step_options['lint.acme']['flag']\"\n"
        ),
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["acme.guarded"]\n',
        encoding="utf-8",
    )
    assert "acme.ext" not in answer(ws, EDITOR_EXTENSIONS)
    assert extension_tools(ws)["acme.guarded"] == ()

    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["acme.guarded"]\n\n'
        "[phases.lint.acme]\nflag = true\n",
        encoding="utf-8",
    )
    assert "acme.ext" in answer(ws, EDITOR_EXTENSIONS)
    assert extension_tools(ws)["acme.guarded"] == ("ruff",)
