"""The mypy extension: unlisted it does nothing; listed, it checks every platform."""

from __future__ import annotations

import configparser
import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

import livery.tools as tools
from livery.workshop import Package, PhaseContext, Query, answer
from livery.workshop import _steps as registry

CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
)


@pytest.fixture
def registered() -> Iterator[None]:
    """Mypy's step registered, as the mount registers a listed extension's."""
    from livery.workshop._extensions import declaration, register_declared

    state = registry.snapshot()
    found = declaration("mypy")
    assert found is not None
    register_declared("mypy", found.additions)
    try:
        yield
    finally:
        registry.restore(state)


def _workspace(root: Path, extensions: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(CONTRACT + f"extensions = {extensions}\n")
    return root


def _member(root: Path, name: str) -> Package:
    directory = root / "packages" / name
    (directory / "src").mkdir(parents=True)
    (directory / "tests").mkdir()
    # A file in each: a step never names a directory with none to judge.
    (directory / "src" / f"{name}.py").write_text("")
    (directory / "tests" / f"test_{name}.py").write_text("")
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"acme-{name}",
        depends=(),
        extensions=("python",),
    )


#: The dev group's lines, a query the listed extensions answer.
DEV_GROUP: Query[tuple[str, ...]] = Query("python.dev-group")


def _dev_group(root: Path) -> list[str]:
    """The dev group's lines, as the extensions listed at *root* answer them."""
    return list(answer(root, DEV_GROUP))


def _read(path: Path) -> configparser.ConfigParser:
    written = configparser.ConfigParser()
    written.read_string(path.read_text())
    return written


# The refusals first: unlisted, the extension does nothing; a platform
# that fails fails the call.


def test_unlisted_it_registers_no_step_requires_no_tool_and_writes_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _registry as footman_registry
    from livery.workshop._extensions import mount_extensions
    from livery.workshop._shipped_files import deliver
    from livery.workshop._steps import steps_by_name, tools_for

    root = _workspace(tmp_path / "ws", "[]")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    state = registry.snapshot()
    try:
        with footman_registry.capture():
            assert mount_extensions(root) == ()
        assert "typecheck.mypy" not in steps_by_name()
        assert "mypy" not in {tool for tool, _ in tools_for(("python",))}
        assert "mypy>=1.14" not in _dev_group(root)
        deliver(root)
        assert not (root / "mypy.ini").exists()
        # Listed, the mount registers the step under the listed name,
        # the tool joins the profile, mypy stays out of the dev group by
        # default (standalone from toolroom), and the sync writes the file.
        (root / "workshop.toml").write_text(CONTRACT + 'extensions = ["mypy"]\n')
        with footman_registry.capture():
            assert mount_extensions(root) == ("mypy",)
        assert steps_by_name()["typecheck.mypy"].extension == "mypy"
        assert "mypy" in {tool for tool, _ in tools_for(("python",))}
        assert "mypy>=1.14" not in _dev_group(root)
        deliver(root)
        cache = _read(root / "mypy.ini")["mypy"]["cache_dir"]
        assert cache == ".workshop/.cache/mypy/linux"
        # Opting into in-venv = true adds mypy>=1.14 back to python.dev-group.
        (root / "workshop.toml").write_text(
            CONTRACT
            + 'extensions = ["mypy"]\n\n'
            + "[phases.typecheck.mypy]\nin-venv = true\n"
        )
        assert "mypy>=1.14" in _dev_group(root)
    finally:
        registry.restore(state)


def test_a_platform_that_fails_fails_the_call_and_the_others_still_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    from livery.footman import fail

    ran: list[str] = []

    def mypy(*argv: str) -> None:
        platform = next(
            arg.removeprefix("--platform=")
            for arg in argv
            if arg.startswith("--platform=")
        )
        ran.append(platform)
        if platform == "win32":
            fail("mypy --platform win32 exited with code 1")

    monkeypatch.setattr(tools, "mypy", mypy)
    one = _member(tmp_path, "one")
    record = registry.step_for("typecheck.mypy")
    with pytest.raises(BaseException, match="win32"):
        record.run(PhaseContext(root=tmp_path, packages=(one,)))
    assert sorted(ran) == ["darwin", "linux", "win32"]


# The step: mypy's words, a call per platform over the paths a run reaches.


def _calls(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, ...]]:
    """Mypy's handle, standing in: each call's words, in the order they came."""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(tools, "mypy", lambda *argv: calls.append(argv))
    return calls


def _venv_python_arg() -> str:
    """Expected ``--python-executable=...`` word pointing at ``.venv``."""
    rel = ".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python"
    return f"--python-executable={rel}"


def _platforms(*tail: str) -> list[tuple[str, ...]]:
    """Each platform's call, sorted as the calls are compared."""
    py_arg = _venv_python_arg()
    return sorted(
        (py_arg, f"--platform={p}", f"--cache-dir=.workshop/.cache/mypy/{p}", *tail)
        for p in ("linux", "darwin", "win32")
    )


def test_every_call_checks_each_platform_with_a_cache_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    calls = _calls(monkeypatch)
    one = _member(tmp_path, "one")
    two = _member(tmp_path, "two")
    record = registry.step_for("typecheck.mypy")
    record.run(PhaseContext(root=tmp_path, packages=(one, two), subset=(one,)))
    assert sorted(calls) == _platforms("packages/one/src", "packages/one/tests")
    # The words after -- on the step's own verb reach every platform's call.
    calls.clear()
    record.run(
        PhaseContext(
            root=tmp_path, packages=(one, two), subset=(one,), arguments=("--strict",)
        )
    )
    assert sorted(calls) == _platforms(
        "--strict", "packages/one/src", "packages/one/tests"
    )


def test_the_whole_is_a_call_with_no_path_and_a_narrowed_run_names_its_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    calls = _calls(monkeypatch)
    one = _member(tmp_path, "one")
    two = _member(tmp_path, "two")
    record = registry.step_for("typecheck.mypy")
    # Every member reached: mypy reads the files mypy.ini names.
    record.run(PhaseContext(root=tmp_path, packages=(one, two)))
    assert sorted(calls) == _platforms()
    calls.clear()
    record.run(PhaseContext(root=tmp_path, packages=(one, two), subset=(one,)))
    assert sorted(calls) == _platforms("packages/one/src", "packages/one/tests")


# The file: the workshop writes it, and a bare mypy reads what the gate reads.


def test_the_file_names_the_root_tests_only_while_they_exist(tmp_path: Path) -> None:
    from livery.workshop._shipped_files import deliver

    bare = _workspace(tmp_path / "bare", '["mypy"]')
    deliver(bare)
    written = _read(bare / "mypy.ini")
    assert written["mypy"]["files"].split() == ["tasks.py"]
    assert written["mypy"]["mypy_path"].split() == ["typings"]
    tested = _workspace(tmp_path / "tested", '["mypy"]')
    (tested / "tests").mkdir()
    deliver(tested)
    written = _read(tested / "mypy.ini")
    assert written["mypy"]["files"].split() == ["tests,", "tasks.py"]
    assert written["mypy-acme.*"]["disallow_untyped_defs"] == "True"


def test_the_file_names_a_member_s_directory_only_while_it_holds_python(
    tmp_path: Path,
) -> None:
    # A whole run hands mypy no path, so it reads `files`, and mypy
    # refuses a named directory with no python file in it: an
    # extension's src may hold data alone.
    from livery.workshop._shipped_files import deliver

    root = _workspace(tmp_path / "ws", '["mypy", "python"]')
    for name, source in (("data", ""), ("thing", "thing.py")):
        directory = root / "packages" / name
        (directory / "src" / "acme" / name).mkdir(parents=True)
        (directory / "tests").mkdir()
        (directory / "pyproject.toml").write_text(f'[project]\nname = "acme-{name}"\n')
        (directory / "src" / "acme" / name / (source or "extension.toml")).write_text(
            ""
        )
        (directory / "tests" / f"test_{name}.py").write_text("")
        if not source:
            # Record python's starter __init__.py as already delivered so sync
            # respects this member's data-only src directory.
            (directory / ".workshop-rendered").write_text(
                f'{{"$once": ["src/acme/{name}/__init__.py"]}}\n'
            )
    deliver(root)
    written = _read(root / "mypy.ini")
    assert written["mypy"]["files"].split() == [
        "packages/data/tests,",
        "packages/thing/src,",
        "packages/thing/tests,",
        "tasks.py",
    ]
    # A base with nothing in it costs mypy nothing, so the bases stay.
    assert "packages/data/src," in written["mypy"]["mypy_path"].split()
    # Turning check-tests off at root drops all */tests from files and mypy_path.
    (root / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["mypy", "python"]\n\n'
        + "[phases.typecheck.mypy]\ncheck-tests = false\n"
    )
    deliver(root)
    no_tests = _read(root / "mypy.ini")
    assert no_tests["mypy"]["files"].split() == [
        "packages/thing/src,",
        "tasks.py",
    ]
    assert "packages/thing/tests," not in no_tests["mypy"]["mypy_path"].split()


def test_sparse_checkout_narrows_to_materialized_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    calls = _calls(monkeypatch)
    one = _member(tmp_path, "one")
    src_only_dir = tmp_path / "packages" / "src_only"
    (src_only_dir / "src").mkdir(parents=True)
    (src_only_dir / "src" / "only.py").write_text("x: int = 1\n")
    src_only = Package(
        directory=src_only_dir,
        path="packages/src_only",
        name="acme-src-only",
        depends=(),
        extensions=("python",),
    )
    missing = Package(
        directory=tmp_path / "packages" / "missing",
        path="packages/missing",
        name="acme-missing",
        depends=(),
        extensions=("python",),
    )
    record = registry.step_for("typecheck.mypy")
    # Whole-workspace PhaseContext while `missing` is unmaterialized:
    # mypy receives explicit materialized paths without missing/.
    record.run(PhaseContext(root=tmp_path, packages=(one, src_only, missing)))
    assert sorted(calls) == _platforms(
        "packages/one/src",
        "packages/one/tests",
        "packages/src_only/src",
    )

    # When no materialized directory holds python files, mypy is not spawned.
    empty_dir = tmp_path / "packages" / "empty"
    empty_dir.mkdir(parents=True)
    empty = Package(
        directory=empty_dir,
        path="packages/empty",
        name="acme-empty",
        depends=(),
        extensions=("python",),
    )
    calls.clear()
    record.run(PhaseContext(root=tmp_path, packages=(empty, missing)))
    assert calls == []


def test_in_venv_option_controls_dev_group_and_toolroom_env_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``in-venv`` defaults to false and switches mypy to env mode when true."""
    from livery.extensions.mypy import _options
    from livery.workshop import _tools

    # Missing contract or absent/non-table phases/typecheck returns False.
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert _options.in_venv(empty_dir) is False
    assert _options.dev_group(empty_dir) == ()

    root = _workspace(tmp_path / "ws", '["mypy"]')
    assert _options.in_venv(root) is False
    assert _options.dev_group(root) == ()

    # Non-dict phases / typecheck or phase-level in-venv option.
    (root / "workshop.toml").write_text(CONTRACT + 'extensions = ["mypy"]\n[phases]\n')
    assert _options.in_venv(root) is False

    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["mypy"]\n[phases.typecheck]\nin-venv = true\n'
    )
    assert _options.in_venv(root) is True
    assert _options.dev_group(root) == ("mypy>=1.14",)

    # Step-level in-venv overrides phase-level setting.
    (root / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["mypy"]\n'
        + "[phases.typecheck]\nin-venv = true\n"
        + "[phases.typecheck.mypy]\nin-venv = false\n"
    )
    assert _options.in_venv(root) is False
    assert _options.dev_group(root) == ()

    # Tooling integration: in-venv = false keeps mypy out of env_tools;
    # in-venv = true automatically switches mypy into env_tools at uv.lock version.
    records_dir = root / "records"
    records_dir.mkdir(parents=True, exist_ok=True)
    record_lines = [
        {
            "name": "mypy",
            "description": "",
            "kind": "pypi",
            "min_version": "",
            "hosts": [],
        },
        {
            "version": "2.4.1",
            "date": "",
            "artifacts": {},
            "read": {
                "platforms": ["Linux"],
                "extractor": 1,
                "help": "A type checker.",
            },
        },
        {
            "verb": "",
            "help": "",
            "wraps": False,
            "positional": "any",
            "lead": "",
        },
    ]
    (records_dir / "mypy.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in record_lines),
        encoding="utf-8",
    )
    default_hosts = (
        "linux-arm64",
        "linux-x64",
        "macos-arm64",
        "macos-x64",
        "windows-arm64",
        "windows-x64",
    )
    for rt_name in ("python", "uv"):
        rt_lines = [
            {
                "name": rt_name,
                "description": "",
                "kind": "download",
                "mode": "none",
                "min_version": "",
                "hosts": list(default_hosts),
                "layout": {"env": {"RUNTIME_DIR": "$package"}},
            },
            {
                "version": "1.0.0",
                "date": "",
                "artifacts": {
                    h: {"url": f"https://x.test/{rt_name}/{h}.tgz", "sha256": "0" * 64}
                    for h in default_hosts
                },
            },
        ]
        (records_dir / f"{rt_name}.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in rt_lines),
            encoding="utf-8",
        )
    (root / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "mypy"\nversion = "2.4.1"\n',
        encoding="utf-8",
    )
    (root / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["mypy"]\n\n'
        + '[toolroom]\nindex = "records"\nrequires = ["mypy"]\n'
    )
    monkeypatch.setattr("livery.workshop._tools.base_requirements", tuple)
    monkeypatch.setattr(
        "livery.workshop._tools.resolve_graph",
        lambda *args, **kwargs: (None, "no graphs in unit test"),
    )
    listing = _tools.catalogue(root)
    assert _tools.env_tools(root, listing) == {}
    lock_standalone = _tools.write_lock(root)
    assert lock_standalone.tools["mypy"].env is False

    (root / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["mypy"]\n\n'
        + '[toolroom]\nindex = "records"\nrequires = ["mypy"]\n\n'
        + "[phases.typecheck.mypy]\nin-venv = true\n"
    )
    assert _tools.env_tools(root, listing) == {"mypy": "2.4.1"}
    lock_env = _tools.write_lock(root)
    assert lock_env.tools["mypy"].env is True
    assert lock_env.tools["mypy"].version == "2.4.1"
    assert lock_env.tools["mypy"].graph is None


def test_mypy_path_follows_toolroom_stubs_config(tmp_path: Path) -> None:
    from livery.workshop._shipped_files import deliver

    bare = _workspace(tmp_path / "bare", '["mypy"]')
    deliver(bare)
    assert _read(bare / "mypy.ini")["mypy"]["mypy_path"].split() == ["typings"]

    (bare / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["mypy"]\n\n[toolroom.stubs]\npython = "custom/stubs"\n'
    )
    deliver(bare)
    assert _read(bare / "mypy.ini")["mypy"]["mypy_path"].split() == ["custom/stubs"]

    (bare / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["mypy"]\n\n[toolroom.stubs]\npython = ""\n'
    )
    deliver(bare)
    assert "mypy_path" not in _read(bare / "mypy.ini")["mypy"]

    pkg = _workspace(tmp_path / "pkg", '["mypy", "python"]')
    (pkg / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["mypy", "python"]\n\n[toolroom.stubs]\npython = ""\n'
    )
    member = pkg / "packages" / "thing"
    (member / "src" / "acme" / "thing").mkdir(parents=True)
    (member / "tests").mkdir()
    (member / "pyproject.toml").write_text('[project]\nname = "acme-thing"\n')
    (member / "src" / "acme" / "thing" / "__init__.py").write_text("")
    (member / "tests" / "test_thing.py").write_text("")
    deliver(pkg)
    assert _read(pkg / "mypy.ini")["mypy"]["mypy_path"].split() == [
        "packages/thing/src,",
        "packages/thing/tests",
    ]
