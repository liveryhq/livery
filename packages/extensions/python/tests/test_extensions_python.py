"""The python extension: its distribution, its declaration, its answers and its steps.

Its own distribution first: what it declares and requires, the kit,
and the loop's dev wheels. Then the build's refusal of a platform
wheel, the answers a python package gives, the stamp, the publish and
the verification, and the package docs its wheel carries beside the
module it ships.
"""

from __future__ import annotations

import importlib.metadata
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from extensions_python_workspace import (
    package_contract,
    root_contract,
    skip_unless_installed,
)
from livery.extensions.python._backend import (
    materialise_module_docs,
    module_docs,
    module_docs_dir,
)
from livery.footman import Failed
from livery.workshop import discover_packages, venv_python
from livery.workshop.testing import CLAUSES, Clause

_FAILURES = (SystemExit, Failed)


def _mount(root: Path) -> tuple[str, ...]:
    """Mount what *root*'s lists hold, as a verb there would; the names mounted."""
    from livery.footman import _registry as registry
    from livery.workshop._extensions import mount_extensions

    with registry.capture():
        return mount_extensions(root)


# --- its own distribution -----------------------------------------------------


def _floor_cut(requirement: str) -> str:
    """*requirement* with its caret range written ``>=<floor>``.

    A release raises a floor on a member released beside it to that
    member's new version, so the value is the release's to move. The
    name, the caret bound's presence and the marker stay as the wheel
    wrote them.
    """
    return re.sub(r">=\s*\d[^\s,;]*,\s*<\s*\d[^\s,;]*", ">=<floor>", requirement)


def test_the_surface_is_declared() -> None:
    import livery.extensions.python as python_module

    assert python_module.__all__ == [
        "WheelPass",
        "__version__",
        "audit_stable_wheels",
        "cibw_build_set",
        "declared_wheel_abi",
        "module_docs",
        "parse_cibw_pythons",
        "plan_wheel_passes",
        "run_isolated_test",
        "run_wheel_passes",
        "stamp",
        "stubtest_modules",
        "verify_free_threaded_import",
        "verify_native_stubs",
    ]


def test_its_own_distribution_ships_python_and_the_workshop_wheel_none() -> None:
    from livery.workshop._extensions import declaration, shipping_distribution

    ours = {
        (entry.group, entry.name, entry.value)
        for entry in importlib.metadata.distribution(
            "livery-extensions-python"
        ).entry_points
    }
    assert ours == {("workshop.extensions", "python", "livery.extensions.python")}
    theirs = importlib.metadata.distribution("livery-workshop").entry_points
    assert [entry for entry in theirs if entry.group == "workshop.extensions"] == []
    shipped = shipping_distribution("livery.extensions.python")
    assert shipped is not None and shipped.name == "livery-extensions-python"
    # At runtime it requires the base, footman, the forge's index probe
    # and the toolroom's tools, and nothing else, each at a floor.
    required = [
        line
        for line in (importlib.metadata.requires("livery-extensions-python") or [])
        if "; extra ==" not in line
    ]
    assert sorted(_floor_cut(line) for line in required) == [
        "livery-footman>=<floor>",
        "livery-forge>=<floor>",
        "livery-toolroom-env>=<floor>",
        "livery-toolroom>=<floor>",
        "livery-workshop>=<floor>",
    ]
    declared = declaration("python")
    assert declared is not None
    assert declared.requires == ()
    assert declared.plugin == ""


def test_a_package_listing_python_mounts_it(tmp_path: Path) -> None:
    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    assert _mount(tmp_path) == ("python",)


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_python_conforms(clause: Clause, tmp_path: Path) -> None:
    from livery.workshop._steps import StepRecord, steps_by_name
    from livery.workshop.testing import Subject

    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    _mount(tmp_path)
    # python registers the layering phase's three steps in the gate; its
    # stamp, build, publish, test, verify and run steps run in a release
    # or a verb, and none of them reaches the gate.
    steps: tuple[StepRecord, ...] = tuple(
        record for record in steps_by_name().values() if record.extension == "python"
    )
    assert sorted(record.name for record in steps) == [
        "layering.declared-imports",
        "layering.private-reaches",
        "layering.runner-terminal",
        "lint.no-kill-zero",
        "lint.path-sort",
        "lint.platform-scoping",
    ]
    subject = Subject("livery.extensions.python", sets=(("python",),), steps=steps)
    assert clause.judge(subject) == []


# --- the build ------------------------------------------------------------------


def test_python_s_build_refuses_a_platform_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A platform tag is compiled code no leg built for any other platform."""
    from types import SimpleNamespace

    import livery.toolroom.tools as toolroom
    from livery.extensions.python import _backend
    from livery.footman import Failed
    from livery.workshop._packages import Package

    directory = tmp_path / "packages" / "core"
    directory.mkdir(parents=True)
    package = Package(
        directory=directory,
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )
    # What uv build writes into the directory it is handed, by file name.
    wrote = ["acme_core-1.0.0-cp314-cp314-macosx_11_0_arm64.whl"]

    def _opts(**_kwargs: object) -> object:
        def _run(*args: str) -> object:
            out = Path(args[args.index("--out-dir") + 1])
            out.mkdir(parents=True, exist_ok=True)
            for name in wrote:
                (out / name).write_bytes(b"")
            return SimpleNamespace(code=0, stdout="", stderr="")

        return _run

    monkeypatch.setattr(toolroom, "uv", SimpleNamespace(opts=_opts))
    with pytest.raises(Failed) as refused:
        _backend.build(package, tmp_path)
    assert str(refused.value) == (
        "acme-core: the build produced a wheel tagged for a platform,"
        " acme_core-1.0.0-cp314-cp314-macosx_11_0_arm64.whl; python's build ships"
        " a pure wheel, tagged none-any, so a package with compiled code lists the"
        " extension that builds its platform wheels"
    )
    # A pure wheel beside the sdist is the build's answer.
    wrote[:] = ["acme_core-1.0.0-py3-none-any.whl", "acme_core-1.0.0.tar.gz"]
    assert _backend.build(package, tmp_path) == directory / "dist"


def test_python_answers_its_runners_while_pytest_is_listed_and_a_package_holds_it(
    tmp_path: Path,
) -> None:
    """Pytest's steps ask for the functions that run the suites and the examples."""
    from livery.extensions.python import _backend
    from livery.workshop import Query, answer

    skip_unless_installed("pytest")

    suites: Query[object] = Query("python.test.runner")
    examples: Query[object] = Query("python.examples.runner")
    # The fallbacks first: no package holds python, then a package holds
    # it and pytest is not listed, and nothing answers either way.
    root_contract(tmp_path, '["pytest"]')
    package_contract(tmp_path, "lib", '["cmake"]')
    assert answer(tmp_path, suites) is None
    assert answer(tmp_path, examples) is None
    package_contract(tmp_path, "core", '["python"]')
    root_contract(tmp_path, "[]")
    assert answer(tmp_path, suites) is None
    assert answer(tmp_path, examples) is None
    # Listed beside a package that holds python, pytest is answered.
    root_contract(tmp_path, '["pytest"]')
    assert answer(tmp_path, suites) is _backend.run_test
    assert answer(tmp_path, examples) is _backend.run_examples


def test_the_answer_marks_each_reference_lazy_guarded_or_made_at_import_time(
    tmp_path: Path,
) -> None:
    from livery.extensions.python._backend import references
    from livery.workshop import ReferencedName, SourceReferences
    from livery.workshop._packages import Package

    directory = tmp_path / "packages" / "core"
    source = directory / "src" / "acme" / "core" / "__init__.py"
    source.parent.mkdir(parents=True)
    (directory / "pyproject.toml").write_text('[project]\nname = "acme-core"\n')
    source.write_text(
        "import json\n"
        "from typing import TYPE_CHECKING\n\n"
        "if TYPE_CHECKING:\n"
        "    from acme.shapes import Shape\n\n"
        "try:\n"
        "    import yaml\n"
        "except ImportError:\n"
        "    yaml = None\n\n\n"
        "def load() -> object:\n"
        "    import tomllib\n\n"
        "    return tomllib\n\n\n"
        "class Loader:\n"
        "    def read(self) -> object:\n"
        "        from acme.lazy import helper\n\n"
        "        return helper\n"
    )
    package = Package(
        directory=directory,
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )
    (record,) = references(package)
    assert isinstance(record, SourceReferences)
    assert record.path == "packages/core/src/acme/core/__init__.py"
    assert record.module == "acme.core"
    # Guarded and lazy first: a type checker's import, one the source
    # runs without, and one inside a function and a method.
    guarded = [ref for ref in record.references if ref.type_checking or ref.optional]
    assert guarded == [
        ReferencedName("acme.shapes", type_checking=True),
        ReferencedName("acme.shapes.Shape", type_checking=True),
        ReferencedName("yaml", optional=True),
    ]
    assert [ref for ref in record.references if ref.lazy] == [
        ReferencedName("tomllib", lazy=True),
        ReferencedName("acme.lazy", lazy=True),
        ReferencedName("acme.lazy.helper", lazy=True),
    ]
    # Then the module level, made at import time.
    assert [
        ref for ref in record.references if ref not in guarded and not ref.lazy
    ] == [
        ReferencedName("json"),
        ReferencedName("typing"),
        ReferencedName("typing.TYPE_CHECKING"),
    ]
    assert record.accounted == ()


def test_a_package_without_a_manifest_requires_nothing_and_its_sources_answer(
    tmp_path: Path,
) -> None:
    from livery.extensions.python import _backend
    from livery.workshop import ReferencedName
    from livery.workshop._packages import Package

    directory = tmp_path / "packages" / "core"
    module = directory / "src" / "acme" / "core"
    module.mkdir(parents=True)
    (module / "__init__.py").write_text("import json\n")
    (module / "broken.py").write_text("def broken(:\n")
    package = Package(
        directory=directory,
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )
    assert _backend.declared_requirements(package) == {}
    assert _backend.declared_test_requirements(package) == {}
    assert _backend.scripts(package) == ()
    # A source that does not parse is left out: the syntax gate names it.
    (record,) = _backend.references(package)
    assert record.path == "packages/core/src/acme/core/__init__.py"
    assert record.references == (ReferencedName("json"),)
    assert record.accounted == ()


def test_python_s_stamp_raises_a_co_member_s_floor_and_reports_the_file(
    tmp_path: Path,
) -> None:
    from livery.workshop import _lifecycle

    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    for name, requirement in (("core", ""), ("app", '"acme-core>=0.1.0"')):
        directory = tmp_path / "packages" / name
        directory.mkdir(parents=True)
        (directory / "workshop.toml").write_text(
            f'extensions = ["python"]\nname = "acme-{name}"\n'
        )
        (directory / "pyproject.toml").write_text(
            f'[project]\nname = "acme-{name}"\nversion = "0.2.0"\n'
            f"dependencies = [{requirement}]\n"
            "[project.optional-dependencies]\n"
            f"test = [{requirement}]\n"
        )
    app = {p.name: p for p in discover_packages(tmp_path)}["acme-app"]
    pyproject = app.directory / "pyproject.toml"
    # Released alone, the stamp moves no floor.
    assert _lifecycle.stamp(app, tmp_path, "0.2.0") == []
    # With its co-member's version as a floor, every requirement on it
    # takes the version, the dependencies and the extras alike.
    changed = _lifecycle.stamp(
        app, tmp_path, "0.3.0", floors={"packages/core": "0.3.0"}
    )
    assert changed == ["pyproject.toml"]
    text = pyproject.read_text()
    assert text.count('"acme-core>=0.3.0,<0.4.0a0"') == 2
    assert 'version = "0.3.0"' in text
    # A floor on a member the pyproject does not name moves nothing.
    assert (
        _lifecycle.stamp(app, tmp_path, "0.3.0", floors={"packages/other": "9.0.0"})
        == []
    )


def test_the_python_steps_stamp_and_publish_as_its_code_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One package through the extension's steps, its twin through its code."""
    from dataclasses import replace

    from livery.extensions.python import _backend
    from livery.workshop import _lifecycle
    from livery.workshop._packages import Package
    from livery.workshop._registries import RegistryTarget

    def _member(name: str) -> Path:
        directory = tmp_path / name
        module = directory / "src" / "acme" / "core"
        module.mkdir(parents=True)
        (directory / "pyproject.toml").write_text(
            '[project]\nname = "acme-core"\nversion = "1.0.0"\n'
        )
        (module / "__init__.py").write_text('__version__ = "1.0.0"\n')
        return directory

    listing = Package(
        directory=_member("listing"),
        path="packages/listing",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )
    plain = replace(
        listing, directory=_member("plain"), path="packages/plain", extensions=()
    )
    stamped = _lifecycle.stamp(listing, tmp_path, "2.0.0")
    assert stamped == _backend.stamp_version(plain).stamp("2.0.0")
    assert stamped
    for name in ("pyproject.toml", "src/acme/core/__init__.py"):
        assert (listing.directory / name).read_text() == (
            plain.directory / name
        ).read_text()
    uploads: list[tuple[str, str, str]] = []

    def _upload(package: Package, *, index_url: str, token: str) -> bool:
        uploads.append((package.name, index_url, token))
        return True

    monkeypatch.setattr("livery.extensions.python._backend.publish_wheels", _upload)
    target = RegistryTarget(
        kind="python",
        url="https://idx.example/simple",
        publish_url="https://idx.example/",
        token="t",
    )
    assert _lifecycle.publish(listing, tmp_path, version="2.0.0", target=target)
    assert uploads == [("acme-core", "https://idx.example/", "t")]


def test_the_stamp_refuses_a_manifest_without_a_version_and_rewrites_no_current_file(
    tmp_path: Path,
) -> None:
    from livery.workshop import _lifecycle
    from livery.workshop._packages import Package

    directory = tmp_path / "packages" / "core"
    module = directory / "src" / "acme" / "core"
    (module / "shapes").mkdir(parents=True)
    (module / "__init__.py").write_text('__version__ = "1.0.0"\n')
    (module / "shapes" / "__init__.py").write_text("SIDES = 4\n")
    pyproject = directory / "pyproject.toml"
    package = Package(
        directory=directory,
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )
    # The refusal first: a manifest without a version line names itself,
    # and nothing is written.
    pyproject.write_text('[project]\nname = "acme-core"\ndynamic = ["version"]\n')
    with pytest.raises(
        Failed, match=re.escape("pyproject.toml has no version line to stamp")
    ):
        _lifecycle.stamp(package, tmp_path, "2.0.0")
    assert (module / "__init__.py").read_text() == '__version__ = "1.0.0"\n'
    # At the version already, no file is rewritten.
    pyproject.write_text('[project]\nname = "acme-core"\nversion = "1.0.0"\n')
    assert _lifecycle.stamp(package, tmp_path, "1.0.0") == []
    # A new version rewrites the manifest and each __version__, and a
    # module that carries none is left as it is.
    changed = _lifecycle.stamp(package, tmp_path, "2.0.0")
    assert changed == ["pyproject.toml", "src/acme/core/__init__.py"]
    assert (module / "__init__.py").read_text() == '__version__ = "2.0.0"\n'
    assert (module / "shapes" / "__init__.py").read_text() == "SIDES = 4\n"


def test_the_stamp_names_a_module_with_forward_slashes_from_a_windows_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The names are the release commit's paths, written with forward
    # slashes on every platform. Windows spells a module's path with
    # backslashes; each module here reads its path back as Windows does.
    from pathlib import PureWindowsPath

    from livery.extensions.python import _backend
    from livery.workshop._packages import Package

    directory = tmp_path / "packages" / "core"
    module = directory / "src" / "acme" / "core"
    module.mkdir(parents=True)
    (module / "__init__.py").write_text('__version__ = "1.0.0"\n')
    (directory / "pyproject.toml").write_text(
        '[project]\nname = "acme-core"\nversion = "1.0.0"\n'
    )
    package = Package(
        directory=directory,
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )

    class _WindowsModule:
        """A module's file whose path from the package reads as Windows spells it."""

        def __init__(self, path: Path) -> None:
            self.path = path

        def read_text(self, encoding: str) -> str:
            return self.path.read_text(encoding)

        def write_text(self, text: str, *, encoding: str) -> int:
            return self.path.write_text(text, encoding=encoding)

        def relative_to(self, other: Path) -> PureWindowsPath:
            return PureWindowsPath(*self.path.relative_to(other).parts)

    stamper = _backend.stamp_version(package)
    manifest, *modules = stamper.homes()
    spelled = [_WindowsModule(path) for path in modules]
    monkeypatch.setattr(stamper, "homes", lambda: [manifest, *spelled])
    assert [str(path.relative_to(directory)) for path in spelled] == [
        "src\\acme\\core\\__init__.py"
    ]
    assert stamper.stamp("2.0.0") == ["pyproject.toml", "src/acme/core/__init__.py"]
    assert (module / "__init__.py").read_text() == '__version__ = "2.0.0"\n'


def test_publish_refuses_without_an_upload_address(tmp_path: Path) -> None:
    # The refusal first: uv's silent default is PyPI, so an empty
    # publish address must die loudly before any upload, teaching
    # the declaration that fixes it.
    from livery.extensions.python._backend import publish_wheels
    from livery.workshop._packages import Package

    package = Package(
        directory=tmp_path,
        path="packages/thing",
        name="thing",
        depends=(),
        extensions=("python",),
    )
    with pytest.raises(_FAILURES) as caught:
        publish_wheels(package, index_url="", token="t")
    message = str(caught.value)
    assert "never defaulted" in message
    assert "[[registries.python]] publish" in message


def test_an_empty_publish_token_variable_never_reaches_uv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fallback first: CI renders UV_PUBLISH_TOKEN from a secret that
    # may be absent, which arrives as an empty string, and uv treats a
    # set but empty token as a credential, skipping trusted publishing.
    # The empty variable is dropped from the child; a carried value and
    # an explicit token both stay.
    from types import SimpleNamespace
    from typing import cast

    import livery.toolroom.tools as tools
    from livery.extensions.python._backend import publish_wheels
    from livery.workshop._packages import Package

    package = Package(
        directory=tmp_path,
        path="packages/thing",
        name="thing",
        depends=(),
        extensions=("python",),
    )
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "thing-0.1.0-py3-none-any.whl").write_bytes(b"")
    seen: list[tuple[object, tuple[str, ...]]] = []

    def _opts(**kwargs: object) -> object:
        def _run(*args: str) -> object:
            seen.append((kwargs.get("env"), args))
            return SimpleNamespace(code=0, stdout="", stderr="")

        return _run

    monkeypatch.setattr(tools, "uv", SimpleNamespace(opts=_opts))
    monkeypatch.setenv("UV_PUBLISH_TOKEN", "")
    monkeypatch.setenv("UV_PUBLISH_USERNAME", "")
    monkeypatch.setenv("UV_PUBLISH_PASSWORD", "")
    assert publish_wheels(package, index_url="https://index.test/upload") is True
    env = cast("dict[str, str]", seen[-1][0])
    assert "UV_PUBLISH_TOKEN" not in env
    assert "UV_PUBLISH_USERNAME" not in env
    assert "UV_PUBLISH_PASSWORD" not in env
    assert "--token" not in seen[-1][1]
    monkeypatch.setenv("UV_PUBLISH_USERNAME", "ci-bot")
    monkeypatch.setenv("UV_PUBLISH_PASSWORD", "secret-pw")
    publish_wheels(package, index_url="https://index.test/upload")
    env = cast("dict[str, str]", seen[-1][0])
    assert env["UV_PUBLISH_USERNAME"] == "ci-bot"
    assert env["UV_PUBLISH_PASSWORD"] == "secret-pw"
    monkeypatch.setenv("UV_PUBLISH_TOKEN", "carried")
    publish_wheels(package, index_url="https://index.test/upload")
    env = cast("dict[str, str]", seen[-1][0])
    assert env["UV_PUBLISH_TOKEN"] == "carried"
    publish_wheels(package, index_url="https://index.test/upload", token="given")
    env = cast("dict[str, str]", seen[-1][0])
    args = seen[-1][1]
    assert args[args.index("--token") + 1] == "given"
    assert "UV_PUBLISH_USERNAME" not in env
    assert "UV_PUBLISH_PASSWORD" not in env


def test_every_index_wording_of_a_duplicate_upload_is_walked_past(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fallback first: a re-run must walk past what an earlier
    # attempt landed, and each index refuses the duplicate in its own
    # words. Gitea says the version already exists, GitLab's registry
    # says the file name has already been taken; any other refusal
    # surfaces verbatim.
    from types import SimpleNamespace

    import livery.toolroom.tools as tools
    from livery.extensions.python._backend import publish_wheels
    from livery.workshop._packages import Package

    package = Package(
        directory=tmp_path,
        path="packages/thing",
        name="thing",
        depends=(),
        extensions=("python",),
    )
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "thing-0.1.0-py3-none-any.whl").write_bytes(b"")
    refusal = {"text": ""}

    def _opts(**kwargs: object) -> object:
        def _run(*args: str) -> object:
            return SimpleNamespace(code=2, stdout="", stderr=refusal["text"])

        return _run

    monkeypatch.setattr(tools, "uv", SimpleNamespace(opts=_opts))
    refusal["text"] = (
        'Server returned status code 400 Bad Request. Server says: {"message":'
        '"400 Bad request - Validation failed: File name has already been taken"}'
    )
    assert publish_wheels(package, index_url="https://index.test/upload") is False
    refusal["text"] = "409 Conflict: package version already exists"
    assert publish_wheels(package, index_url="https://index.test/upload") is False
    refusal["text"] = "403 Forbidden: bad credentials"
    with pytest.raises(_FAILURES) as caught:
        publish_wheels(package, index_url="https://index.test/upload")
    assert "bad credentials" in str(caught.value)


def test_the_python_isolated_test_runs_the_release_leg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One package through the test phase's isolated side: the extension's step."""
    from livery.workshop import _lifecycle, _steps
    from livery.workshop._packages import Package

    legs: list[tuple[str, str, tuple[Path, ...]]] = []

    def _leg(
        package: Package,
        root: Path,
        *,
        release_dirs: tuple[Path, ...],
        resolution: str,
    ) -> dict[str, str]:
        legs.append((package.path, resolution, release_dirs))
        return {"acme-core": "1.0.0"}

    monkeypatch.setattr("livery.extensions.python._backend.run_isolated_test", _leg)
    listing = Package(
        directory=tmp_path / "listing",
        path="packages/listing",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )
    dirs = (tmp_path / "dist",)
    assert _lifecycle.has_isolated_test(listing)
    resolved = _lifecycle.isolated_test(
        listing, tmp_path, resolution="head", release_dirs=dirs
    )
    assert resolved == {"acme-core": "1.0.0"}
    assert legs == [("packages/listing", "head", dirs)]
    # The listing package's leg is the extension's step in the walk; the
    # gate, which runs the tree side, registers no step for it.
    assert "test.python: packages/listing runs (a python package)" in (
        capsys.readouterr().out
    )
    assert "test.python" not in _steps.steps_by_name()


def _verified_package(directory: Path) -> object:
    from livery.workshop._packages import Package

    return Package(
        directory=directory,
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )


def test_a_tree_without_a_package_refuses_to_verify(tmp_path: Path) -> None:
    from livery.extensions.python import _verify
    from livery.workshop._packages import Package

    (tmp_path / "src" / "empty").mkdir(parents=True)
    package = _verified_package(tmp_path)
    assert isinstance(package, Package)
    with pytest.raises(BaseException, match="holds no package directory"):
        _verify.import_name(package)


def test_a_namespace_rooted_package_verifies_the_module_it_declares(
    tmp_path: Path,
) -> None:
    # Three levels of namespace and no __init__.py: what an extension's
    # wheel ships, named by its build backend's module-name.
    from livery.extensions.python import _verify
    from livery.workshop._packages import Package

    (tmp_path / "src" / "acme" / "extensions" / "lint").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "acme-extensions-lint"\n\n'
        '[tool.uv.build-backend]\nmodule-name = "acme.extensions.lint"\n'
        "namespace = true\n"
    )
    package = _verified_package(tmp_path)
    assert isinstance(package, Package)
    assert _verify.import_name(package) == "acme.extensions.lint"


def test_a_red_verification_install_runs_no_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.python import _verify
    from livery.workshop._packages import Package

    tree = tmp_path / "scratch" / "tree"
    (tree / "packages" / "core" / "src" / "acme").mkdir(parents=True)
    (tree / "packages" / "core" / "src" / "acme" / "__init__.py").write_text("")
    installs: list[tuple[Path, str, str, str]] = []
    tested: list[str] = []

    def _install(venv: Path, python: str, requirement: str, index: str) -> int:
        installs.append((venv, python, requirement, index))
        return 1

    def _test(venv: Path, tree: Path, member: str, module: str) -> int:
        tested.append(module)
        return 0

    monkeypatch.setattr(_verify, "install", _install)
    monkeypatch.setattr(_verify, "run_tests", _test)
    package = Package(
        directory=tree / "packages" / "core",
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )
    code = _verify.verify(
        package, tree=tree, version="1.2.0", python="3.14", index="idx", extras="x"
    )
    assert code == 1
    assert installs == [
        (tmp_path / "scratch" / ".verify", "3.14", "acme-core[x]==1.2.0", "idx")
    ]
    assert tested == []


def test_a_module_outside_site_packages_runs_no_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The fallback first: the probe finds the module somewhere other than
    # site-packages, so the tests would prove the workspace, and none runs.
    from types import SimpleNamespace

    import livery.footman
    from livery.extensions.python import _verify

    ran: list[tuple[list[str], dict[str, object]]] = []
    codes = [1]

    def _run(argv: list[str], **kwargs: object) -> object:
        ran.append((argv, kwargs))
        return SimpleNamespace(code=codes[0])

    monkeypatch.setattr(livery.footman, "run", _run)
    venv = tmp_path / ".verify"
    code = _verify.run_tests(venv, tmp_path / "tree", "packages/core", "acme.core")
    assert code == 1
    assert len(ran) == 1
    assert ran[0][0][0] == str(venv_python(venv))
    assert "site-packages" in ran[0][0][2]
    assert "acme.core does not import from site-packages" in capsys.readouterr().out
    # Imported from site-packages, the member's tests run at the tree.
    ran.clear()
    codes[0] = 0
    assert _verify.run_tests(venv, tmp_path / "tree", "packages/core", "acme.core") == 0
    assert ran[1][0] == [
        str(venv_python(venv)),
        "-m",
        "pytest",
        "packages/core/tests",
        "-m",
        "not scheduled and not release",
        "-p",
        "no:cacheprovider",
    ]
    # Multi-root package path resolves directly without prepending packages/.
    (tmp_path / "tree" / "apps" / "billing" / "tests").mkdir(parents=True)
    ran.clear()
    assert (
        _verify.run_tests(venv, tmp_path / "tree", "apps/billing", "acme.billing") == 0
    )
    assert ran[1][0][3] == "apps/billing/tests"
    env = ran[1][1]["env"]
    assert isinstance(env, dict) and env["LIVERY_PYTEST"] == "1"
    assert (
        str((tmp_path / "tree" / "apps" / "billing" / "tests").resolve())
        in env["PYTHONPATH"]
    )


def test_the_released_version_installs_alone_into_a_plain_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A plain venv from uv, then the released requirement from the index
    # with the test runner: no lock, no workspace member, so the package
    # can come from the index alone.
    from types import SimpleNamespace

    import livery.toolroom.tools as toolroom
    from livery.extensions.python import _verify

    commands: list[tuple[str, ...]] = []

    def _opts(**_kwargs: object) -> object:
        def _run(*args: str) -> object:
            commands.append(args)
            return SimpleNamespace(code=0)

        return _run

    monkeypatch.setattr(toolroom, "uv", SimpleNamespace(opts=_opts))
    venv = tmp_path / ".verify"
    assert _verify.install(venv, "3.14", "acme-core[x]==1.2.0", "idx") == 0
    assert commands == [
        ("venv", str(venv), "--python", "3.14"),
        (
            "pip",
            "install",
            "--python",
            str(venv_python(venv)),
            "--index",
            "idx",
            "acme-core[x]==1.2.0",
            "pytest",
            "pytest-xdist",
        ),
    ]


def test_a_red_plain_environment_installs_nothing_and_no_index_names_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    import livery.toolroom.tools as toolroom
    from livery.extensions.python import _verify

    commands: list[tuple[str, ...]] = []
    codes = {"venv": 4}

    def _opts(**_kwargs: object) -> object:
        def _run(*args: str) -> object:
            commands.append(args)
            return SimpleNamespace(code=codes.get(args[0], 0))

        return _run

    monkeypatch.setattr(toolroom, "uv", SimpleNamespace(opts=_opts))
    venv = tmp_path / ".verify"
    # The refusal first: an environment uv cannot make installs nothing,
    # and its code is the verification's.
    assert _verify.install(venv, "3.14", "acme-core==1.2.0", "") == 4
    assert commands == [("venv", str(venv), "--python", "3.14")]
    # Without an index the install resolves from uv's own default.
    codes.clear()
    commands.clear()
    assert _verify.install(venv, "3.14", "acme-core==1.2.0", "") == 0
    assert commands[1] == (
        "pip",
        "install",
        "--python",
        str(venv_python(venv)),
        "acme-core==1.2.0",
        "pytest",
        "pytest-xdist",
    )


def test_the_verify_phase_finds_the_interpreter_where_a_windows_venv_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Windows venv keeps its interpreter as Scripts\python.exe, where
    # the workshop's venv_python names it; the install and both runs
    # of the tests reach it there.
    from types import SimpleNamespace

    import livery.footman
    import livery.toolroom.tools as toolroom
    from livery.extensions.python import _verify
    from livery.workshop import _pythons

    monkeypatch.setattr(_pythons, "sys", SimpleNamespace(platform="win32"))
    commands: list[tuple[str, ...]] = []

    def _opts(**_kwargs: object) -> object:
        def _run(*args: str) -> object:
            commands.append(args)
            return SimpleNamespace(code=0)

        return _run

    ran: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: object) -> object:
        ran.append(argv)
        return SimpleNamespace(code=0)

    monkeypatch.setattr(toolroom, "uv", SimpleNamespace(opts=_opts))
    monkeypatch.setattr(livery.footman, "run", _run)
    venv = tmp_path / ".verify"
    interpreter = str(venv / "Scripts" / "python.exe")
    assert _verify.install(venv, "3.14", "acme-core==1.2.0", "") == 0
    assert commands[1][:4] == ("pip", "install", "--python", interpreter)
    assert _verify.run_tests(venv, tmp_path / "tree", "packages/core", "acme.core") == 0
    assert [argv[0] for argv in ran] == [interpreter, interpreter]


# A package's docs/ rides in its wheel: the python extension copies it
# beside the module it ships. The refusals and fallbacks first.


def _docs_workspace(tmp_path: Path) -> Path:
    """Members core, with pages under docs/, and bare, with none.

    Each member is the package ``acme.<name>``.
    """
    root = tmp_path / "ws"
    for name, pages in (("core", ("index.md", "guide.md")), ("bare", ())):
        member = root / "packages" / name
        (member / "src" / "acme" / name).mkdir(parents=True)
        (member / "src" / "acme" / name / "__init__.py").write_text("")
        (member / "workshop.toml").write_text(
            f'extensions = ["python"]\nname = "acme-{name}"\n'
        )
        (member / "pyproject.toml").write_text(f'[project]\nname = "acme-{name}"\n')
        if pages:
            (member / "docs").mkdir()
            for page in pages:
                (member / "docs" / page).write_text(f"# {page}\n")
    (root / "workshop.toml").write_text('[workspace]\nname = "acme"\nextensions = []\n')
    return root


def test_a_docsless_package_gets_its_stale_wheel_copy_removed(
    tmp_path: Path,
) -> None:
    root = _docs_workspace(tmp_path)
    bare = next(p for p in discover_packages(root) if p.directory.name == "bare")
    target = module_docs_dir(bare)
    assert target is not None
    target.mkdir(parents=True)
    (target / "stale.md").write_text("stale\n")
    assert materialise_module_docs(bare) is None
    assert not target.exists()


def test_a_root_with_no_public_names_keeps_its_docs_where_the_wheel_ships(
    tmp_path: Path,
) -> None:
    # No __init__.py marks the root, so nothing is found until the build
    # names the module it ships.
    root = _docs_workspace(tmp_path)
    core = next(p for p in discover_packages(root) if p.directory.name == "core")
    module = core.directory / "src" / "acme" / "core"
    (module / "__init__.py").unlink()
    (module / "_extension.py").write_text("API_VERSION = 1\n")
    assert module_docs_dir(core) is None
    # With nowhere to go, no copy is made, and a build carries none.
    assert materialise_module_docs(core) is None
    with module_docs(core) as copied:
        assert copied is None
    assert not list(core.directory.rglob("_docs"))
    (core.directory / "pyproject.toml").write_text(
        '[project]\nname = "acme-core"\n\n'
        '[tool.uv.build-backend]\nmodule-name = "acme.core"\n'
    )
    assert module_docs_dir(core) == module / "_docs"


def test_a_builds_docs_copy_is_gone_after_the_build_failed_or_not(
    tmp_path: Path,
) -> None:
    # Left in the source tree, the docs' example files read as the
    # package's own code to every checker that walks it.
    root = _docs_workspace(tmp_path)
    core = next(p for p in discover_packages(root) if p.directory.name == "core")
    target = module_docs_dir(core)
    assert target is not None
    with pytest.raises(RuntimeError, match="the build failed"), module_docs(core):
        assert (target / "guide.md").is_file()
        raise RuntimeError("the build failed")
    assert not target.exists()
    with module_docs(core) as copied:
        assert copied == target and (target / "guide.md").is_file()
    assert not target.exists()


def test_the_wheel_side_docs_refresh_whole(tmp_path: Path) -> None:
    root = _docs_workspace(tmp_path)
    core = next(p for p in discover_packages(root) if p.directory.name == "core")
    target = materialise_module_docs(core)
    assert target is not None and (target / "guide.md").is_file()
    (target / "stale.md").write_text("stale\n")
    (core.directory / "docs" / "guide.md").write_text("# edited\n")
    target = materialise_module_docs(core)
    assert target is not None
    assert not (target / "stale.md").exists()
    assert (target / "guide.md").read_text() == "# edited\n"


# The suites inside CI: one pytest call, its words printed on a red exit.


def test_a_red_suite_inside_ci_prints_its_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from types import SimpleNamespace
    from typing import Any

    import livery.workshop._ci_context as ci_context
    from livery.extensions.python import _backend
    from livery.workshop._packages import Package

    directory = tmp_path / "packages" / "core"
    (directory / "tests").mkdir(parents=True)
    package = Package(
        directory=directory,
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    def _opts(**kwargs: Any) -> object:
        def _run(*args: str) -> object:
            calls.append((args, kwargs))
            return SimpleNamespace(
                code=1, stdout="FAILED tests/test_core.py\n", stderr="crashed\n"
            )

        return _run

    monkeypatch.setattr(_backend, "pytest", SimpleNamespace(opts=_opts))
    monkeypatch.setattr(ci_context, "ci_run", lambda: SimpleNamespace(leg=""))
    with pytest.raises(Failed, match="pytest exited 1"):
        _backend.run_test(packages=(package,), root=tmp_path, measured=True)
    out = capsys.readouterr().out
    # The job's log is the run's evidence: the red test's words.
    assert "FAILED tests/test_core.py\n" in out
    assert "crashed\n" in out
    ((args, kwargs),) = calls
    assert args == (
        "packages/core/tests",
        "-m",
        _backend.TRIGGER_MARKERS["pull-request"],
    )
    # Measured inside CI, every python the tests start runs the meter.
    assert kwargs["env"][_backend.METER] == str(tmp_path / _backend.COVERAGE_CONFIG)


def test_run_test_omits_default_dirs_when_pytest_args_name_explicit_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from livery.extensions.python import _backend
    from livery.workshop import _ci_context as ci_context
    from livery.workshop._packages import Package

    directory = tmp_path / "packages" / "core"
    test_file = directory / "tests" / "test_one.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_ok() -> None:\n    assert True\n")
    (tmp_path / "pytest.toml").write_text("[pytest]\n")
    package = Package(
        directory=directory,
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
    )
    calls: list[tuple[str, ...]] = []

    def _opts(**kwargs: object) -> object:
        def _run(*args: str) -> object:
            calls.append(args)
            return SimpleNamespace(code=0, stdout="", stderr="")

        return _run

    monkeypatch.setattr(_backend, "pytest", SimpleNamespace(opts=_opts))
    monkeypatch.setattr(ci_context, "ci_run", lambda: None)

    # Options (including space-separated path options like `-c pytest.toml`
    # and `-k test_ok`) keep the package directory.
    _backend.run_test(
        "--as-livery",
        "-c",
        "pytest.toml",
        "-k",
        "test_ok",
        "-v",
        "::empty",
        "not_a_path",
        packages=(package,),
        root=tmp_path,
        measured=False,
    )
    assert calls[-1][0] == "packages/core/tests"

    # An explicit test file after `--` replaces the package directory.
    calls.clear()
    _backend.run_test(
        "--as-livery",
        "packages/core/tests/test_one.py",
        packages=(package,),
        root=tmp_path,
        measured=False,
    )
    assert calls == [
        (
            "--as-livery",
            "packages/core/tests/test_one.py",
            "-m",
            _backend.TRIGGER_MARKERS["pull-request"],
        )
    ]

    # A node id (`file::test_fn`) replaces the package directory too.
    calls.clear()
    _backend.run_test(
        "--as-livery",
        "packages/core/tests/test_one.py::test_ok",
        packages=(package,),
        root=tmp_path,
        measured=False,
    )
    assert calls == [
        (
            "--as-livery",
            "packages/core/tests/test_one.py::test_ok",
            "-m",
            _backend.TRIGGER_MARKERS["pull-request"],
        )
    ]


# The venv's meter: coverage.py's own startup hook, armed by the runner.


def _python_of_the_venv(env: dict[str, str], code: str, cwd: Path) -> str:
    """Run *code* in a fresh interpreter of this venv; what it printed."""
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _unarmed() -> dict[str, str]:
    """This process's environment without the variables that arm a meter."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COVERAGE_", "COV_CORE_"))
    }


def test_an_unarmed_python_of_the_venv_imports_no_coverage(tmp_path: Path) -> None:
    # Every fm start, test worker and subprocess pays for what the
    # venv's startup hooks import. Coverage's own hook imports coverage
    # only when the runner arms it; a hook that imported it anyway cost
    # most of a bare interpreter start.
    found = _python_of_the_venv(
        _unarmed(), "import sys; print('coverage' in sys.modules)", tmp_path
    )
    assert found == "False"


def test_an_armed_python_of_the_venv_meters_through_coverages_own_hook(
    tmp_path: Path,
) -> None:
    pytest.importorskip("coverage")
    config = tmp_path / "coverage.ini"
    config.write_text(
        f"[run]\nparallel = true\ndata_file = {(tmp_path / '.coverage').as_posix()}\n"
    )
    env = {**_unarmed(), "COVERAGE_PROCESS_START": str(config)}
    _python_of_the_venv(env, "x = 1", tmp_path)
    assert list(tmp_path.glob(".coverage.*"))


def test_the_python_entry_module_refuses_a_name_it_does_not_export() -> None:
    import livery.extensions.python as python_module

    # The refused name is a function of the module that defines the
    # exported ones: only the declared names are served.
    with pytest.raises(
        AttributeError,
        match=re.escape(
            "module 'livery.extensions.python' has no attribute"
            " 'materialise_module_docs'"
        ),
    ):
        python_module.materialise_module_docs  # noqa: B018  # pyright: ignore[reportAttributeAccessIssue]


def test_an_entry_module_serves_what_the_defining_module_holds_at_each_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import livery.extensions.python as python_module
    from livery.extensions.python import _backend

    # A test patches the defining module, and a reader of the entry
    # module sees the patch.
    tested = object()
    monkeypatch.setattr(_backend, "run_isolated_test", tested)
    assert python_module.run_isolated_test is tested
    monkeypatch.undo()
    assert python_module.run_isolated_test is _backend.run_isolated_test


def test_run_test_delegates_to_item_runner_in_ci_and_reports_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In CI without filter flags, run_test calls python.test.item-runner."""
    from types import SimpleNamespace

    from livery.extensions.python import _backend
    from livery.workshop import _ci_context as ci_context
    from livery.workshop._packages import Package

    assert _backend._wants_single_session(("-k", "foo"))
    assert _backend._wants_single_session(("-m=slow",))
    assert not _backend._wants_single_session(("--as-livery", "-n", "0"))
    assert _backend._is_serial_args(("-n0",))
    assert _backend._is_serial_args(("-n", "0"))
    assert not _backend._is_serial_args(("-n", "auto"))

    member = tmp_path / "packages" / "core"
    (member / "tests").mkdir(parents=True)
    package = Package(
        directory=member,
        path="packages/core",
        name="livery-core",
        depends=(),
        extensions=("python",),
    )
    seen: list[dict[str, object]] = []
    results: list[list[str]] = [[], ["packages/core/tests/test_bad.py (exit 1)"]]

    def _fake_item_runner(*args: str, **kwargs: object) -> list[str]:
        seen.append({"args": args, **kwargs})
        return results.pop(0)

    monkeypatch.setattr(ci_context, "ci_run", lambda: SimpleNamespace(leg=""))
    monkeypatch.setattr("livery.workshop.answer", lambda root, query: _fake_item_runner)

    # Passing item run completes cleanly.
    _backend.run_test("-n", "0", packages=(package,), root=tmp_path, measured=False)
    assert len(seen) == 1 and seen[0]["serial"] is True

    # Failing item run calls fail() naming the failed item(s).
    with pytest.raises(Failed, match="pytest failed in 1 item"):
        _backend.run_test(packages=(package,), root=tmp_path, measured=False)


def test_run_test_delegates_to_item_runner_on_desk_when_selection_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a desk, packages with [tests] selection='on' route through item-runner."""
    from livery.extensions.python import _backend
    from livery.workshop import _ci_context as ci_context
    from livery.workshop._packages import Package

    member = tmp_path / "packages" / "core"
    (member / "tests").mkdir(parents=True)
    package = Package(
        directory=member,
        path="packages/core",
        name="livery-core",
        depends=(),
        extensions=("python",),
        test_selection="on",
    )
    seen: list[dict[str, object]] = []
    results: list[list[str]] = [[], ["packages/core/tests/test_bad.py (exit 1)"]]

    def _fake_item_runner(*args: str, **kwargs: object) -> list[str]:
        seen.append({"args": args, **kwargs})
        return results.pop(0)

    monkeypatch.setattr(ci_context, "ci_run", lambda: None)
    monkeypatch.setattr("livery.workshop.answer", lambda root, query: _fake_item_runner)

    _backend.run_test(packages=(package,), root=tmp_path, measured=False)
    assert len(seen) == 1

    with pytest.raises(Failed, match="pytest failed in 1 item"):
        _backend.run_test(packages=(package,), root=tmp_path, measured=False)


def test_run_test_routes_selection_off_packages_to_single_session_in_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In CI, [tests] selection='off' bypasses item-runner and uses session-config."""
    from types import SimpleNamespace

    from livery.extensions.python import _backend
    from livery.workshop import _ci_context as ci_context
    from livery.workshop._packages import Package

    gui = tmp_path / "packages" / "gui"
    (gui / "tests").mkdir(parents=True)
    gui_pkg = Package(
        directory=gui,
        path="packages/gui",
        name="demo-gui",
        depends=(),
        extensions=("python",),
        test_selection="off",
    )
    core = tmp_path / "packages" / "core"
    (core / "tests").mkdir(parents=True)
    core_pkg = Package(
        directory=core,
        path="packages/core",
        name="demo-core",
        depends=(),
        extensions=("python",),
        test_selection="on",
    )

    item_calls: list[tuple[str, ...]] = []
    session_calls: list[tuple[tuple[str, ...], dict[str, str]]] = []
    session_rc = 0
    item_fail_list: list[str] = []

    def _fake_item_runner(*args: str, **kwargs: object) -> list[str]:
        dirs_arg = kwargs["dirs"]
        assert isinstance(dirs_arg, tuple)
        item_calls.append(dirs_arg)
        return list(item_fail_list)

    def _fake_session_config(
        env: dict[str, str], args: tuple[str, ...]
    ) -> tuple[dict[str, str], tuple[str, ...]]:
        return {**env, "OMP_NUM_THREADS": "1"}, (*args, "-n", "2")

    def _fake_answer(root: Path, query: object) -> object:
        if query == _backend.ITEM_RUNNER:
            return _fake_item_runner
        if query == _backend.SESSION_CONFIG:
            return _fake_session_config
        return None

    class _FakePytest:
        def opts(self, **opts: object) -> object:
            env = opts.get("env")
            assert isinstance(env, dict)

            def _call(*args: str) -> SimpleNamespace:
                session_calls.append((args, env))
                return SimpleNamespace(code=session_rc, stdout="out\n", stderr="err\n")

            return _call

    monkeypatch.setattr(ci_context, "ci_run", lambda: SimpleNamespace(leg=""))
    monkeypatch.setattr("livery.workshop.answer", _fake_answer)
    monkeypatch.setattr(_backend, "pytest", _FakePytest())

    # 1. Pure selection="off": item-runner is skipped; session-config applies.
    _backend.run_test(packages=(gui_pkg,), root=tmp_path, measured=False)
    assert item_calls == []
    assert len(session_calls) == 1
    assert session_calls[0][0] == (
        "packages/gui/tests",
        "-m",
        _backend.TRIGGER_MARKERS["pull-request"],
        "-n",
        "2",
    )
    assert session_calls[0][1]["OMP_NUM_THREADS"] == "1"

    # 1b. Pure selection="off" failure raises Failed.
    session_rc = 1
    with pytest.raises(Failed, match="pytest exited 1"):
        _backend.run_test(packages=(gui_pkg,), root=tmp_path, measured=False)
    session_rc = 0

    # 2. Mixed batch (core=on + gui=off): core uses item-runner, gui single-session.
    session_calls.clear()
    _backend.run_test(packages=(core_pkg, gui_pkg), root=tmp_path, measured=False)
    assert item_calls == [("packages/core/tests",)]
    assert len(session_calls) == 1
    assert session_calls[0][0] == (
        "packages/gui/tests",
        "-m",
        _backend.TRIGGER_MARKERS["pull-request"],
        "-n",
        "2",
    )

    # 3. Failure in session half of mixed batch raises Failed.
    session_rc = 1
    with pytest.raises(Failed, match="pytest exited 1"):
        _backend.run_test(packages=(core_pkg, gui_pkg), root=tmp_path, measured=False)

    # 4. Failure in item half of mixed batch raises Failed naming items.
    session_rc = 0
    item_fail_list[:] = ["packages/core/tests/test_x.py (exit 1)"]
    with pytest.raises(Failed, match="pytest failed in 1 item"):
        _backend.run_test(packages=(core_pkg, gui_pkg), root=tmp_path, measured=False)

    # 5. Desk run with mixed selection="on" + "off" splits item_dirs and session_dirs.
    item_calls.clear()
    session_calls.clear()
    item_fail_list.clear()
    monkeypatch.setattr(ci_context, "ci_run", lambda: None)
    _backend.run_test(packages=(core_pkg, gui_pkg), root=tmp_path, measured=False)
    assert item_calls == [("packages/core/tests",)]
    assert len(session_calls) == 1
    assert session_calls[0][0] == (
        "packages/gui/tests",
        "-m",
        _backend.TRIGGER_MARKERS["pull-request"],
        "-n",
        "2",
    )
    assert session_calls[0][1]["OMP_NUM_THREADS"] == "1"

    # 7. Desk run with no SESSION_CONFIG answer leaves env/args untouched.
    monkeypatch.setattr("livery.workshop.answer", lambda root, query: None)
    e_out, a_out = _backend._apply_session_config(tmp_path, {"A": "1"}, ("-q",))
    assert e_out == {"A": "1"} and a_out == ("-q",)


def test_birth_option_readers_cover_pyproject_and_src_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.python._answers import (
        command_option,
        dist_name_option,
        module_option,
    )

    # Missing pyproject.toml and no src/.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert command_option(empty) == ""
    assert module_option(empty) == ""
    assert dist_name_option(empty) == ""

    # Invalid TOML in pyproject.toml.
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "pyproject.toml").write_text("not valid = [toml", encoding="utf-8")
    assert command_option(broken) == ""
    assert module_option(broken) == ""
    assert dist_name_option(broken) == ""

    # Explicit module-name, scripts, and project.name in pyproject.toml.
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    (explicit / "pyproject.toml").write_text(
        '[project]\nname = "acme-checkout"\n'
        '[project.scripts]\nother = "acme.other:run"\n'
        'cli = "acme.checkout_api.__main__:main"\n'
        '[tool.uv.build-backend]\nmodule-name = "acme.checkout_api"\n',
        encoding="utf-8",
    )
    assert command_option(explicit) == "cli"
    assert module_option(explicit) == "acme.checkout_api"
    assert dist_name_option(explicit) == "acme-checkout"

    # Scripts table without a __main__:main entry returns empty string.
    no_cli = tmp_path / "no_cli"
    no_cli.mkdir()
    (no_cli / "pyproject.toml").write_text(
        '[project]\nname = "acme-other"\n[project.scripts]\nother = "acme.other:run"\n',
        encoding="utf-8",
    )
    assert command_option(no_cli) == ""

    # Fallback to src/ discovery when module-name is absent (e.g. scikit-build).
    src_only = tmp_path / "src_only"
    (src_only / "src" / "acme" / "fast_kernel").mkdir(parents=True)
    (src_only / "src" / "acme" / "fast_kernel" / "__init__.py").write_text(
        "", encoding="utf-8"
    )
    (src_only / "pyproject.toml").write_text(
        '[project]\nname = "acme-fast"\n[tool]\nuv = "not-a-table"\n',
        encoding="utf-8",
    )
    assert module_option(src_only) == "acme.fast_kernel"

    # Empty src/ directory without any __init__.py returns empty string.
    no_init = tmp_path / "no_init"
    (no_init / "src").mkdir(parents=True)
    assert module_option(no_init) == ""

    # Unmaterialized directory inside an active sparse checkout reads HEAD blobs.
    from livery.workshop import _packages as ws_packages

    ws = tmp_path / "sparse_ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text('[workspace]\nname = "acme"\n', encoding="utf-8")
    unmat = ws / "packages" / "ghost"
    monkeypatch.setattr(ws_packages, "is_sparse_checkout", lambda _r: True)
    monkeypatch.setattr(
        ws_packages,
        "sparse_head_blobs",
        lambda _r, *, roots=(), filenames=(): (
            {"packages/ghost/pyproject.toml": b'[project]\nname = "acme-ghost"\n'}
            if "pyproject.toml" in filenames
            else {"packages/ghost/src/acme_ghost/__init__.py": b""}
        ),
    )
    assert dist_name_option(unmat) == "acme-ghost"
    assert module_option(unmat) == "acme_ghost"

    # Sparse checkout when HEAD holds neither pyproject.toml nor src/__init__.py
    # (or src/ root marker with empty relative parts).
    monkeypatch.setattr(
        ws_packages,
        "sparse_head_blobs",
        lambda _r, *, roots=(), filenames=(): (
            {}
            if "pyproject.toml" in filenames
            else {"packages/ghost/src/py.typed": b""}
        ),
    )
    assert dist_name_option(unmat) == ""
    assert module_option(unmat) == ""
    monkeypatch.setattr(
        ws_packages, "sparse_head_blobs", lambda _r, *, roots=(), filenames=(): {}
    )
    assert module_option(unmat) == ""
    monkeypatch.setattr(ws_packages, "is_sparse_checkout", lambda _r: False)
    assert module_option(unmat) == ""


def test_routed_test_ignores_and_verify_skip_other_runner_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated wheel tests and post-publish verify honour ``[[ci.test-routes]]``."""
    from types import SimpleNamespace

    import livery.footman
    from livery.extensions.python import _verify
    from livery.extensions.python._backend import _routed_test_ignores
    from livery.workshop import LOCAL_RUNNER_VARIABLE, Package, TestRoute

    root = tmp_path / "ws"
    pkg_dir = root / "packages" / "core"
    tests_dir = pkg_dir / "tests"
    (tests_dir / "linux").mkdir(parents=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python"]\n'
        '[ci]\nrunners = ["linux", "macos"]\n',
        encoding="utf-8",
    )
    (pkg_dir / "workshop.toml").write_text(
        'name = "acme-core"\nextensions = ["python"]\n'
        '[[ci.test-routes]]\npaths = ["tests/linux/**"]\nrunners = ["linux"]\n',
        encoding="utf-8",
    )
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-core"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    route = TestRoute(paths=("tests/linux/**",), runners=("linux",))
    pkg = Package(
        directory=pkg_dir,
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
        test_routes=(route,),
    )
    # Empty tests directory returns no ignores and keeps running.
    assert _routed_test_ignores(root, pkg) == ([], True)

    linux_test = tests_dir / "linux" / "test_gpu.py"
    linux_test.write_text("def test_gpu() -> None:\n    pass\n", encoding="utf-8")
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    monkeypatch.setenv(LOCAL_RUNNER_VARIABLE, "macos")
    # Only the Linux-routed test exists -> skipped, any_kept is False.
    ignores, any_kept = _routed_test_ignores(root, pkg)
    assert ignores == [f"--ignore={linux_test}"]
    assert any_kept is False

    # _verify.run_tests skips pytest completely when every test is routed away.
    ran: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: object) -> object:
        ran.append(argv)
        return SimpleNamespace(code=0)

    monkeypatch.setattr(livery.footman, "run", _run)
    assert _verify.run_tests(tmp_path / ".v", root, "packages/core", "acme.core") == 0
    assert len(ran) == 1  # only the site-packages import probe ran

    # Add a common test -> pytest runs with --ignore for the Linux-routed file.
    (tests_dir / "test_common.py").write_text(
        "def test_ok() -> None:\n    pass\n", encoding="utf-8"
    )
    ran.clear()
    ignores2, any_kept2 = _routed_test_ignores(root, pkg)
    assert ignores2 == [f"--ignore={linux_test}"]
    assert any_kept2 is True
    assert _verify.run_tests(tmp_path / ".v", root, "packages/core", "acme.core") == 0
    assert len(ran) == 2
    assert f"--ignore={linux_test}" in ran[1]


def test_desk_item_runner_arms_meter_and_passes_partial_to_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Desk measured runs arm COVERAGE_PROCESS_START and report partial."""
    from types import SimpleNamespace

    from livery.extensions.python import _backend
    from livery.workshop._packages import Package

    core_dir = tmp_path / "packages" / "core"
    (core_dir / "tests").mkdir(parents=True)
    gui_dir = tmp_path / "packages" / "gui"
    (gui_dir / "tests").mkdir(parents=True)
    (tmp_path / ".coveragerc").write_text("[run]\nbranch = true\n", encoding="utf-8")
    stale_cov = tmp_path / ".coverage"
    stale_cov.write_text("stale", encoding="utf-8")

    core_pkg = Package(
        directory=core_dir,
        path="packages/core",
        name="acme-core",
        depends=(),
        extensions=("python",),
        test_selection="on",
    )
    gui_pkg = Package(
        directory=gui_dir,
        path="packages/gui",
        name="acme-gui",
        depends=(),
        extensions=("python",),
        test_selection="off",
    )

    seen_envs: list[dict[str, str]] = []
    preview_calls: list[tuple[Path, list[str], bool | None]] = []

    def _fake_item_runner(
        *_args: str,
        dirs: tuple[str, ...],
        root: Path,
        env: dict[str, str],
        **_kw: object,
    ) -> list[str]:
        assert dirs and root == tmp_path
        seen_envs.append(dict(env))
        return []

    def _preview_with_partial(
        root: Path, packages: tuple[Package, ...], *, partial: bool = False
    ) -> None:
        preview_calls.append((root, [p.path for p in packages], partial))

    def _legacy_preview(root: Path, packages: tuple[Package, ...]) -> None:
        preview_calls.append((root, [p.path for p in packages], None))

    active_preview: object = _preview_with_partial

    def _fake_answer(_root: Path, query: object) -> object:
        if query == _backend.ITEM_RUNNER:
            return _fake_item_runner
        if query == _backend.PREVIEW:
            return active_preview
        return None

    class _FakePytest:
        def opts(self, **_opts: object) -> object:
            return lambda *_args: SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr("livery.workshop.ci_run", lambda: None)
    monkeypatch.setattr("livery.workshop.answer", _fake_answer)
    monkeypatch.setattr(_backend, "pytest", _FakePytest())

    # 1. Item-only measured run unlinks stale .coverage, arms METER, partial=False.
    _backend.run_test(packages=(core_pkg,), root=tmp_path, measured=True)
    assert not stale_cov.exists()
    assert seen_envs[-1][_backend.METER] == str(tmp_path / ".coveragerc")
    assert preview_calls[-1] == (tmp_path, ["packages/core"], False)

    # 2. Mixed item + session measured run arms METER and passes partial=True.
    _backend.run_test(
        packages=(core_pkg, gui_pkg),
        root=tmp_path,
        trigger="scheduled",
        measured=True,
    )
    assert seen_envs[-1][_backend.METER] == str(tmp_path / ".coveragerc")
    assert preview_calls[-1] == (tmp_path, ["packages/core", "packages/gui"], True)

    # 3. Legacy 2-argument preview callback continues to work without partial=.
    active_preview = _legacy_preview
    _backend.run_test(packages=(core_pkg,), root=tmp_path, measured=True)
    none_partial: bool | None = None
    assert preview_calls[-1] == (tmp_path, ["packages/core"], none_partial)


def test_trigger_marker_selection_exit_5_and_pp1_single_session_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Trigger `-m` selection, exit-5 on release alone, and PP1 item-mode bypass."""
    from types import SimpleNamespace

    from livery.extensions.python import _backend
    from livery.workshop import _ci_context as ci_context
    from livery.workshop._packages import Package

    # 1. Marker combination handles -m expr, -m=expr, -mexpr, and unknown triggers.
    assert _backend._apply_trigger_marker(("-q",), "pull-request") == (
        "-q",
        "-m",
        "not merge and not scheduled and not release",
    )
    assert _backend._apply_trigger_marker(("-m", "slow"), "merge") == (
        "-m",
        "((not scheduled and not release) or merge) and (slow)",
    )
    assert _backend._apply_trigger_marker(
        ("-m=fast", "-msmoke", "-m="), "scheduled"
    ) == (
        "-m",
        "((not release or scheduled) and (fast)) and (smoke)",
    )
    assert _backend._apply_trigger_marker(("-q",), "audit") == (
        "-q",
        "-m",
        "not release or scheduled",
    )
    assert _backend._resolve_trigger("", {"WORKSHOP_TRIGGER": "audit"}) == "audit"
    assert _backend._apply_trigger_marker(("-m",), "release") == ("-m", "-m", "release")
    with pytest.raises(Failed, match="'nightly' is not a CI trigger"):
        _backend._resolve_trigger("nightly", {})

    # 2. PP1: filtering and dry-run flags bypass item mode.
    for flag_args in (
        ("--setup-plan",),
        ("--setup-only",),
        ("--deselect", "tests/test_a.py::test_1"),
        ("--deselect=tests/test_a.py::test_1",),
        ("--sw",),
        ("--stepwise",),
        ("-k", "foo"),
        ("-kfoo",),
        ("-m", "slow"),
        ("-mslow",),
    ):
        assert _backend._wants_single_session(flag_args), flag_args
    assert not _backend._wants_single_session(("-q", "-v", "--maxfail=1"))

    # 3. `--trigger=release` bypasses item-runner (0 proved rows) and accepts exit 5
    #    both in CI and on a desk; non-release exit 5 and release exit 1 still fail.
    core = tmp_path / "packages" / "core"
    (core / "tests").mkdir(parents=True)
    core_pkg = Package(
        directory=core,
        path="packages/core",
        name="demo-core",
        depends=(),
        extensions=("python",),
        test_selection="on",
    )
    item_called: list[bool] = []
    seen_args: list[tuple[str, ...]] = []
    exit_code = 5

    def _never_item_runner(*_args: str, **_kwargs: object) -> list[str]:
        item_called.append(True)
        return []

    class _FakePytest:
        def opts(self, **_opts: object) -> object:
            def _run(*args: str) -> SimpleNamespace:
                seen_args.append(args)
                return SimpleNamespace(code=exit_code, stdout="out\n", stderr="err\n")

            return _run

    def _fake_answer(_root: Path, query: object) -> object:
        if query == _backend.ITEM_RUNNER:
            return _never_item_runner
        return None

    monkeypatch.setattr("livery.workshop.answer", _fake_answer)
    monkeypatch.setattr(_backend, "pytest", _FakePytest())

    # CI release exit 5 -> green, item-runner never invoked.
    monkeypatch.setattr("livery.workshop.ci_run", lambda: SimpleNamespace(leg=""))
    monkeypatch.setattr(ci_context, "ci_run", lambda: SimpleNamespace(leg=""))
    _backend.run_test(
        packages=(core_pkg,), root=tmp_path, trigger="release", measured=False
    )
    assert not item_called
    assert seen_args[-1] == ("packages/core/tests", "-m", "release")
    assert "no test declares the release trigger" in capsys.readouterr().out

    # Desk release exit 5 -> green, item-runner never invoked.
    monkeypatch.setattr("livery.workshop.ci_run", lambda: None)
    monkeypatch.setattr(ci_context, "ci_run", lambda: None)
    _backend.run_test(
        packages=(core_pkg,), root=tmp_path, trigger="release", measured=False
    )
    assert not item_called
    assert "no test declares the release trigger" in capsys.readouterr().out

    # Desk release exit 0 -> green.
    exit_code = 0
    _backend.run_test(
        packages=(core_pkg,), root=tmp_path, trigger="release", measured=False
    )

    # Desk release exit 1 -> still fails.
    exit_code = 1
    with pytest.raises(Failed, match="pytest exited 1"):
        _backend.run_test(
            packages=(core_pkg,), root=tmp_path, trigger="release", measured=False
        )

    # CI pull-request with `--setup-plan` bypasses item-runner; exit 5 still fails.
    exit_code = 5
    monkeypatch.setattr("livery.workshop.ci_run", lambda: SimpleNamespace(leg=""))
    monkeypatch.setattr(ci_context, "ci_run", lambda: SimpleNamespace(leg=""))
    with pytest.raises(Failed, match="pytest exited 5"):
        _backend.run_test(
            "--setup-plan",
            packages=(core_pkg,),
            root=tmp_path,
            trigger="pull-request",
            measured=False,
        )
    assert not item_called


def test_isolated_marker_skips_scheduled_without_workshop_plugins(
    tmp_path: Path,
) -> None:
    """Plain `pytest -m` with pytest.toml markers skips @pytest.mark.scheduled."""
    from livery.extensions.python import _backend

    (tmp_path / "pytest.toml").write_text(
        "[pytest]\n"
        "strict_markers = true\n"
        "markers = [\n"
        '  "merge: merge",\n'
        '  "scheduled: scheduled",\n'
        '  "release: release",\n'
        "]\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "test_sample.py"
    test_file.write_text(
        "import pytest\n\n"
        "def test_default():\n"
        "    assert True\n\n"
        "@pytest.mark.merge\n"
        "def test_merge():\n"
        "    assert True\n\n"
        "@pytest.mark.scheduled\n"
        "def test_scheduled():\n"
        "    raise AssertionError('must not run in isolated leg')\n\n"
        "@pytest.mark.release\n"
        "def test_release():\n"
        "    raise AssertionError('must not run in isolated leg')\n",
        encoding="utf-8",
    )
    # Run plain pytest without workshop triggers plugins; only default +
    # merge tests execute.
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(test_file),
            "-m",
            _backend.ISOLATED_TEST_MARKER,
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "-v",
        ],
        cwd=tmp_path,
        env={**os.environ, "LIVERY_PYTEST": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "test_default PASSED" in completed.stdout
    assert "test_merge PASSED" in completed.stdout
    assert "test_scheduled" not in completed.stdout
    assert "test_release" not in completed.stdout
    assert "2 passed, 2 deselected" in completed.stdout
