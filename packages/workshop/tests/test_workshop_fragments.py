"""Configuration fragments: refusals first, then what the records render."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from livery.workshop import _steps
from livery.workshop._fragments import (
    Fragment,
    compose_package,
    compose_project,
    package_fragment,
)
from livery.workshop._phases import PhaseContext
from livery.workshop._queries import EDITOR_EXTENSIONS, answer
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


def _this_checkout_or_skip(root: Path) -> None:
    """Skip unless the workshop under test is this checkout's, with its dev group.

    The release train's isolated leg installs the workshop's wheel alone,
    beside no extension, so a test that answers this workspace's listed
    extensions has nothing to answer there.
    """
    import livery.workshop

    if not Path(livery.workshop.__file__).resolve().is_relative_to(root):
        pytest.skip("the test reads this checkout's listed extensions")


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
    (root / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    (member / "workshop.toml").write_text(
        'extensions = ["cmake", "conan"]\nname = "acme-native"\n'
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


def test_this_workspace_composes_no_tool_table_from_the_base_s_records() -> None:
    from livery.workshop._identity import project_facts
    from livery.workshop._templates import render_injections

    skip_unless_installed("docs")

    root = Path(__file__).resolve().parents[3]
    injected = render_injections(root, project_facts(root))
    # Each tool's configuration is a file of its extension's own, and no
    # extension is mounted here: the base's records add no table to the
    # project file. The recommendations are the listed extensions'
    # answers, read from their declarations, mounted or not.
    assert injected["fragments"]["pyproject.toml"] == ""
    assert injected["extensions"] == list(answer(root, EDITOR_EXTENSIONS))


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


def test_the_extension_ids_come_from_the_listed_extensions_and_are_well_formed() -> (
    None
):
    import re

    root = Path(__file__).resolve().parents[3]
    _this_checkout_or_skip(root)
    ids = answer(root, EDITOR_EXTENSIONS)
    assert ids, "this workspace lists extensions that recommend one"
    assert all(re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+", name) for name in ids)
    rendered = (root / ".vscode" / "extensions.json").read_text()
    assert all(f'"{name}",' in rendered for name in ids)
    assert json.dumps(list(ids))  # what the rendered list carries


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
    (root / "packages" / "alpha" / "workshop.toml").write_text(
        'extensions = ["cmake", "conan"]\nname = "acme-alpha"\n'
    )
    (root / "packages" / "beta" / "workshop.toml").write_text(
        'extensions = ["cmake", "conan"]\nname = "acme-beta"\n'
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

    # Remove cmake from alpha alone while beta still lists it: alpha's
    # kept .gitignore is removed cleanly, beta's stays, and alpha's
    # written-once user files (README.md) are untouched.
    (root / "packages" / "alpha" / "workshop.toml").write_text(
        'extensions = ["conan"]\nname = "acme-alpha"\n'
    )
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
