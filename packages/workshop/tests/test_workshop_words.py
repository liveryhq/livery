"""A step in words: the engine runs the tool's words over what the run reaches."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import livery.tools as tools
from livery.footman import Failed, RunFailed
from livery.workshop import Package, PhaseContext, _steps
from livery.workshop._declaration import Reference
from livery.workshop._steps import WHOLE, StepRecord, register_step
from livery.workshop._words import Command, Words, explained
from workshop_installed import skip_unless_installed


@pytest.fixture(autouse=True)
def restored() -> Iterator[None]:
    state = _steps.snapshot()
    yield
    _steps.restore(state)


class _Refused(RunFailed):
    """A non-zero exit, as a toolroom handle raises it."""

    def __init__(self, text: str) -> None:
        Exception.__init__(self, text)


class _Tool:
    """A toolroom handle's stand-in: each call recorded, the named ones refused."""

    def __init__(
        self,
        calls: list[tuple[tuple[str, ...], dict[str, object]]] | None = None,
        refusing: tuple[str, ...] = (),
        chosen: dict[str, object] | None = None,
    ) -> None:
        self.calls = [] if calls is None else calls
        self.refusing = refusing
        self.chosen = chosen or {}

    def opts(self, **chosen: object) -> _Tool:
        return _Tool(self.calls, self.refusing, chosen)

    def __call__(self, *argv: str) -> None:
        self.calls.append((argv, self.chosen))
        if any(word in self.refusing for word in argv):
            raise _Refused(f"`acme {' '.join(argv)}` exited with code 1")


def _step(
    words: Words,
    *,
    scope: str = "workspace",
    narrowing: str = "none",
    arguments: bool = False,
    extension: str = "acme",
    extensions: tuple[str, ...] = (),
) -> StepRecord:
    record = StepRecord(
        "acme",
        "lint",
        Command(words, "lint.acme"),
        scope=scope,
        narrowing=narrowing,
        fix=Command(words, "lint.acme", fixing=True) if words.fix else None,
        extension=extension,
        extensions=extensions,
        tools=("acme",),
        arguments=arguments,
        words=words,
    )
    register_step(record)
    return record


def _one_file(ctx: PhaseContext, name: str) -> tuple[Path, ...]:
    """The package's one C++ file, as the run's selection names it."""
    del name
    assert ctx.package is not None
    return (ctx.package.directory / "a.cpp",)


def _member(
    root: Path, name: str, extensions: tuple[str, ...] = ("python",)
) -> Package:
    directory = root / "packages" / name
    directory.mkdir(parents=True)
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"acme-{name}",
        depends=(),
        extensions=extensions,
    )


def _paths(monkeypatch: pytest.MonkeyPatch, chosen: tuple[str, ...]) -> None:
    monkeypatch.setattr(_steps, "scoped_paths", lambda ctx, name: chosen)


# The refusals first: a failed call, an unanswered word, a package's word
# outside a package, and a package with no database to read.


def test_a_call_that_exits_non_zero_refuses_and_every_other_call_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _Tool(refusing=("--platform=win32",))
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    words = Words(
        ("acme", "--platform={platform}"),
        matrix=(("platform", ("linux", "darwin", "win32")),),
    )
    record = _step(words)
    with pytest.raises(BaseException, match="win32"):
        record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))
    ran = sorted(argv[0] for argv, _chosen in tool.calls)
    assert ran == ["--platform=darwin", "--platform=linux", "--platform=win32"]


def test_a_refused_call_is_a_step_s_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "acme", _Tool(refusing=("--check",)), raising=False)
    record = _step(Words(("acme", "--check")))
    with pytest.raises(Failed, match=r"`acme --check` exited with code 1"):
        record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))


def test_a_placeholder_nothing_answers_refuses_naming_the_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "acme", _Tool(), raising=False)
    record = _step(Words(("acme", "--into={output}")))
    with pytest.raises(
        Failed,
        match=r"lint\.acme names \{output\}, which neither the engine nor its"
        r" matrix answers; the engine answers cache, package, compile-commands",
    ):
        record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))


def test_a_package_s_placeholder_in_a_workspace_call_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "acme", _Tool(), raising=False)
    record = _step(Words(("acme", "{package}")))
    with pytest.raises(
        Failed, match=r"lint\.acme names \{package\}, which only a call that judges"
    ):
        record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))


def test_paths_or_arguments_inside_a_word_refuses_naming_the_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    record = _step(Words(("acme", "--files={paths}")))
    with pytest.raises(Failed) as caught:
        record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))
    assert str(caught.value) == (
        "lint.acme names {paths} in '--files={paths}', which stands alone as one"
        " word of a step's main under [phases.<phase>.<step>], where the run's"
        " paths, or the words after --, go"
    )
    record = _step(Words(("acme", "--args={arguments}")))
    with pytest.raises(Failed, match=r"names \{arguments\} in '--args=\{arguments\}'"):
        record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))
    assert tool.calls == []


def test_a_package_without_a_compilation_database_is_not_run_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    monkeypatch.setattr(_steps, "scoped_files", _one_file)
    record = _step(
        Words(("acme", "-p", "{compile-commands}")),
        scope="package",
        extensions=("python", "cmake"),
    )
    # python answers no compilation database, and cmake answers one its
    # build has not written yet: neither package runs.
    for member in (
        _member(tmp_path, "one"),
        _member(tmp_path, "two", ("cmake",)),
    ):
        ctx = PhaseContext(root=tmp_path, packages=(member,), step=record.name)
        record.run(ctx.for_package(member))
    assert tool.calls == []
    out = capsys.readouterr().out
    assert "lint.acme: packages/one has no compilation database; not run" in out
    assert "lint.acme: packages/two has no compilation database; not run" in out


def test_a_run_that_reaches_nothing_the_step_reads_calls_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    record = _step(Words(("acme", "check")), narrowing="paths")
    _paths(monkeypatch, ())
    record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))
    assert tool.calls == []


def test_a_directory_with_no_file_the_claims_read_is_never_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._influence import InputEntry, Inputs

    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    words = Words(("acme", "check", "{paths}"))
    record = StepRecord(
        "acme",
        "lint",
        Command(words, "lint.acme"),
        narrowing="paths",
        extensions=("python",),
        tools=("acme",),
        inputs=Inputs(
            reads=(
                InputEntry(category="source", suffixes=(".py",)),
                InputEntry(category="test", suffixes=(".py",)),
            )
        ),
        words=words,
    )
    register_step(record)
    # One member ships data alone under src, its tests in python; the
    # other member keeps the run from reaching the whole.
    one = _member(tmp_path, "one")
    (one.directory / "src" / "acme").mkdir(parents=True)
    (one.directory / "src" / "acme" / "extension.toml").write_text("")
    (one.directory / "tests").mkdir()
    (one.directory / "tests" / "test_one.py").write_text("")
    two = _member(tmp_path, "two")
    ctx = PhaseContext(
        root=tmp_path, packages=(one, two), subset=(one,), step=record.name
    )
    record.run(ctx)
    assert tool.calls == [(("check", "packages/one/tests"), {})]
    # A member with nothing the step reads at all is not called.
    (one.directory / "tests" / "test_one.py").unlink()
    tool.calls.clear()
    record.run(ctx)
    assert tool.calls == []


# The calls: the paths and the words after -- where the template puts them.


def test_paths_and_arguments_land_where_the_template_puts_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop import _invoke

    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    record = _step(
        Words(("acme", "check", "{arguments}", "--strict", "{paths}", "--end")),
        narrowing="paths",
        arguments=True,
    )
    _paths(monkeypatch, ("packages/one/src", "packages/one/tests"))

    def one_path_per_batch(
        paths: tuple[str, ...], call: Callable[[tuple[str, ...]], None]
    ) -> None:
        for path in paths:
            call((path,))

    monkeypatch.setattr(_invoke, "run_batched", one_path_per_batch)
    record.run(
        PhaseContext(
            root=tmp_path, packages=(), step=record.name, arguments=("-v", "-x")
        )
    )
    # Each batch goes where {paths} stands, the words after -- where
    # {arguments} stands, and the words around them stay in place.
    assert [argv for argv, _chosen in tool.calls] == [
        ("check", "-v", "-x", "--strict", "packages/one/src", "--end"),
        ("check", "-v", "-x", "--strict", "packages/one/tests", "--end"),
    ]
    # No words after --: {arguments} stands for nothing.
    tool.calls.clear()
    record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))
    assert [argv for argv, _chosen in tool.calls] == [
        ("check", "--strict", "packages/one/src", "--end"),
        ("check", "--strict", "packages/one/tests", "--end"),
    ]
    # The whole is a call with no path where {paths} stands.
    tool.calls.clear()
    _paths(monkeypatch, WHOLE)
    record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))
    assert tool.calls == [(("check", "--strict", "--end"), {})]


def test_a_template_without_paths_runs_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    # A workspace step without {paths} narrows by nothing: one call, no
    # path, and the words after -- dropped without {arguments}.
    record = _step(Words(("acme", "check", "--all")))
    _paths(monkeypatch, ("packages/one/src",))
    record.run(
        PhaseContext(root=tmp_path, packages=(), step=record.name, arguments=("-v",))
    )
    assert tool.calls == [(("check", "--all"), {})]
    # A package step without {paths} runs once from the package, and
    # none of the files the run reaches is named.
    tool.calls.clear()
    record = _step(Words(("acme", "build")), scope="package", extensions=("acme",))
    monkeypatch.setattr(_steps, "scoped_files", _one_file)
    package = _member(tmp_path, "one")
    record.run(
        PhaseContext(
            root=tmp_path, packages=(package,), package=package, step=record.name
        )
    )
    assert tool.calls == [(("build",), {"cwd": package.directory})]


def test_a_package_step_calls_from_the_package_with_its_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("cmake")
    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    # cmake answers where its gate build writes the database.
    member = _member(tmp_path, "one", ("cmake",))
    database = member.directory / "build" / "gate" / "compile_commands.json"
    database.parent.mkdir(parents=True)
    database.write_text("[]\n")
    monkeypatch.setattr(_steps, "scoped_files", _one_file)
    record = _step(
        Words(("acme", "-p", "{compile-commands}", "--root={package}", "{paths}")),
        scope="package",
        extensions=("cmake",),
    )
    ctx = PhaseContext(root=tmp_path, packages=(member,), step=record.name)
    record.run(ctx.for_package(member))
    assert tool.calls == [
        (
            (
                "-p",
                str(database.parent),
                f"--root={member.directory}",
                str(member.directory / "a.cpp"),
            ),
            {"cwd": member.directory},
        )
    ]


def test_fix_runs_the_fix_words_and_safe_fix_its_own_or_the_fix_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    words = Words(
        ("acme", "--check"), fix=("acme", "--fix"), safe_fix=("acme", "--safe")
    )
    record = _step(words)
    assert record.fix is not None
    ctx = PhaseContext(root=tmp_path, packages=(), step=record.name)
    record.fix(ctx)
    record.fix(PhaseContext(root=tmp_path, packages=(), step=record.name, safe=True))
    plain = _step(Words(("acme", "--check"), fix=("acme", "--fix")))
    assert plain.fix is not None
    plain.fix(PhaseContext(root=tmp_path, packages=(), step=plain.name, safe=True))
    assert [argv for argv, _chosen in tool.calls] == [
        ("--fix",),
        ("--safe",),
        ("--fix",),
    ]


def test_env_reaches_the_call_over_the_run_s_own_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    monkeypatch.setenv("ACME_KEPT", "yes")
    record = _step(Words(("acme",), env=(("ACME_HOME", "{cache}"),)))
    record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))
    ((argv, chosen),) = tool.calls
    assert argv == ()
    env = chosen["env"]
    assert isinstance(env, dict)
    assert env["ACME_HOME"] == ".workshop/.cache/acme"
    assert env["ACME_KEPT"] == "yes"
    assert len(env) == len(os.environ) + 1


def test_the_matrix_calls_once_per_value_with_a_cache_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    words = Words(
        ("acme", "--platform={platform}", "--cache-dir={cache}/{platform}"),
        matrix=(("platform", ("linux", "win32")),),
    )
    record = _step(words)
    record.run(PhaseContext(root=tmp_path, packages=(), step=record.name))
    assert sorted(argv for argv, _chosen in tool.calls) == [
        ("--platform=linux", "--cache-dir=.workshop/.cache/acme/linux"),
        ("--platform=win32", "--cache-dir=.workshop/.cache/acme/win32"),
    ]


# What fm explain prints for a step.


def test_explain_shows_the_words_the_matrix_and_what_the_engine_places() -> None:
    words = Words(
        ("ruff", "check", "--force-exclude", "{arguments}", "{paths}"),
        fix=("ruff", "check", "--fix", "--force-exclude", "{arguments}", "{paths}"),
        matrix=(("platform", ("linux", "win32")),),
    )
    record = _step(words, narrowing="paths", arguments=True, extension="ruff")
    assert explained(record) == [
        "  lint.acme",
        "    extension: ruff",
        "    scope: the workspace, narrowed by paths",
        "    main: ruff check --force-exclude {arguments} {paths}",
        "    fix: ruff check --fix --force-exclude {arguments} {paths}",
        "    matrix: platform = linux, win32, one call each",
        "    {paths}: the paths the run reaches, a batch per call",
        "    {arguments}: the words after --",
    ]
    coded = StepRecord("acme", "test", Reference("acme._steps", "judge"))
    assert explained(coded)[2:] == [
        "    scope: the workspace, whole every run",
        "    main: acme._steps:judge (code)",
    ]


def test_package_name_units_query_extra_args_and_recorded_tool_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    import livery.footman as footman
    from livery.toolroom import Env, ToolReceipt
    from livery.workshop._queries import PUBLIC_MODULES
    from livery.workshop._words import recorded_tool_receipts

    # 1. {package-name} expands to package.name in package/narrowed steps.
    tool = _Tool()
    monkeypatch.setattr(tools, "acme", tool, raising=False)
    monkeypatch.setattr(_steps, "scoped_files", _one_file)
    one = _member(tmp_path, "one")
    pkg_step = _step(
        Words(("acme", "--pkg={package-name}")),
        scope="package",
        extensions=("python",),
    )
    pkg_step.run(
        PhaseContext(root=tmp_path, packages=(one,), package=one, step=pkg_step.name)
    )
    assert tool.calls == [(("--pkg=acme-one",), {"cwd": one.directory})]

    # 2. Hermetic toolroom binary resolution + ToolReceipt digest recording.
    bin_dir = tmp_path / "hermetic-bin"
    bin_dir.mkdir()
    custom_bin = bin_dir / ("customtool.exe" if os.name == "nt" else "customtool")
    custom_bin.write_text("", encoding="utf-8")
    fake_digest = "sha256:" + "b" * 64
    receipt = ToolReceipt(
        tool="suite",
        version="2.0.0",
        host="linux-x64",
        kind="download",
        mode="path",
        digest=fake_digest,
        tool_dir=str(bin_dir),
        paths=(str(bin_dir),),
        env={"SUITE_FLAG": "1"},
        entry_points=(custom_bin.name,),
        source="store",
        answered="",
        stamp=None,
    )
    Env.for_project(tmp_path).write_receipts({"suite": receipt}, host="linux-x64")

    spawned: list[tuple[list[str], object]] = []

    def fake_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        spawned.append((list(argv), kwargs.get("env")))
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", fake_run)
    hermetic_words = Words(("customtool", "--version"))
    hermetic_record = StepRecord(
        "suite",
        "lint",
        Command(hermetic_words, "lint.suite"),
        tools=("suite",),
        words=hermetic_words,
    )
    register_step(hermetic_record)
    with recorded_tool_receipts() as recorded:
        hermetic_record.run(
            PhaseContext(root=tmp_path, packages=(), step=hermetic_record.name)
        )
    assert recorded == {"suite": fake_digest}
    assert spawned[0][0] == [str(custom_bin), "--version"]
    env_passed = spawned[0][1]
    assert isinstance(env_passed, dict)
    assert env_passed["SUITE_FLAG"] == "1"
    assert str(bin_dir) in str(env_passed["PATH"]).split(os.pathsep)

    # Non-zero exit from resolved toolroom binary refuses cleanly.
    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **kwargs: SimpleNamespace(code=2, stdout="", stderr="boom"),
    )
    with pytest.raises(Failed, match="customtool --version exited 2:\nboom"):
        hermetic_record.run(
            PhaseContext(root=tmp_path, packages=(), step=hermetic_record.name)
        )

    # Undeployed tool not on PATH refuses via deployed_tool.
    missing_words = Words(("nonexistent_tool_xyz", "--help"))
    missing_record = StepRecord(
        "missing",
        "lint",
        Command(missing_words, "lint.missing"),
        tools=("suite_missing",),
        words=missing_words,
    )
    register_step(missing_record)
    with pytest.raises(Failed, match="suite_missing"):
        missing_record.run(
            PhaseContext(root=tmp_path, packages=(), step=missing_record.name)
        )

    # 3. {unit} with units_query (per-unit and batch = true + trailing -- elision).
    skip_unless_installed("python")
    tool.calls.clear()
    (one.directory / "src" / "acme_one").mkdir(parents=True)
    (one.directory / "src" / "acme_one" / "__init__.py").write_text("X = 1\n")
    (one.directory / "src" / "acme_one" / "py.typed").write_text("")
    two = _member(tmp_path, "two")
    (two.directory / "src" / "acme_two").mkdir(parents=True)
    (two.directory / "src" / "acme_two" / "__init__.py").write_text("Y = 2\n")
    (two.directory / "src" / "acme_two" / "py.typed").write_text("")

    unit_words = Words(
        ("acme", "--verify={unit}", "--", "{arguments}"),
        units_query=PUBLIC_MODULES.name,
    )
    unit_step = _step(
        unit_words, narrowing="packages", arguments=True, extensions=("python",)
    )
    unit_step.run(PhaseContext(root=tmp_path, packages=(one, two), step=unit_step.name))
    assert sorted(argv for argv, _ in tool.calls) == [
        ("--verify=acme_one",),
        ("--verify=acme_two",),
    ]

    tool.calls.clear()
    batch_words = Words(
        ("acme", "check", "-p", "{unit}", "--", "{arguments}"),
        units_query=PUBLIC_MODULES.name,
        units_batch=True,
    )
    batch_step = _step(
        batch_words, narrowing="packages", arguments=True, extensions=("python",)
    )
    batch_step.run(
        PhaseContext(
            root=tmp_path,
            packages=(one, two),
            step=batch_step.name,
            arguments=("--strict",),
        )
    )
    assert [argv for argv, _ in tool.calls] == [
        ("check", "-p", "acme_one", "-p", "acme_two", "--", "--strict")
    ]

    # Dotted query placeholder expansion & unanswered dotted query check.
    skip_unless_installed("cpp")
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["cpp"]\n',
        encoding="utf-8",
    )
    assert Words(("acme", "{cpp.clang-extra-args}")).unanswered() == ()
    assert Words(("acme", "{unknown.dotted}")).unanswered() == ("unknown.dotted",)
    tool.calls.clear()
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda target, q: (
            ("--extra-arg=-std=c++20",) if q.name == "cpp.clang-extra-args" else {}
        ),
    )
    dotted_ws_step = _step(Words(("acme", "{cpp.clang-extra-args}", "--check")))
    with pytest.raises(Failed, match="package-level query"):
        dotted_ws_step.run(
            PhaseContext(root=tmp_path, packages=(), step=dotted_ws_step.name)
        )
    dotted_pkg_step = _step(
        Words(("acme", "{cpp.clang-extra-args}", "--check")),
        scope="package",
        extensions=("python",),
    )
    dotted_pkg_step.run(
        PhaseContext(
            root=tmp_path, packages=(one,), package=one, step=dotted_pkg_step.name
        )
    )
    assert tool.calls == [
        (("--extra-arg=-std=c++20", "--check"), {"cwd": one.directory})
    ]
