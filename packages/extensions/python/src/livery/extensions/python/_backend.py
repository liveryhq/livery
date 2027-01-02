"""Build, version, publish and test a python distribution: the python extension's code.

The python extension's answers and steps call the functions here, so a
package whose set holds python builds, stamps, publishes and runs its
tests through them. The suites of every package a run judges run in
one pytest call.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import livery.footman as footman
import livery.tools as tools
from livery.footman import fail
from livery.tools import pytest
from livery.workshop_sdk import (
    ChangeSet,
    Neighbours,
    Package,
    Query,
    SourceReferences,
    TOMLDecodeError,
    open_toml,
    parse_toml_text,
    read_toml_file,
)

if TYPE_CHECKING:
    from livery.workshop_sdk import ManifestEdge, PartRule, RegistryTarget, SubTarget

#: The name a package lists this extension by.
EXTENSION = "python"

#: How a pure wheel's file name ends: no ABI, any platform.
PURE_TAG = "-none-any.whl"


def public_modules(package: Package) -> tuple[str, ...]:
    """The modules that declare *package*'s public API.

    A root that is a regular package, or a single module, is its own
    declaration. A public package beneath a root keeps its own import
    path and is declared in the root's ``__init__`` as well, imported
    for the checkers alone and listed in ``__all__``: the verifier
    follows the declaration into it, reading the ``py.typed`` at the
    distribution's root. A namespace root, one with no ``__init__``,
    declares nothing; a package with no src tree is its distribution
    name's module.
    """
    src = package.directory / "src"
    if not src.is_dir():
        return (module_for(package),)
    modules: list[str] = []
    for root in module_roots(package) or (module_for(package),):
        directory = src.joinpath(*root.split("."))
        if (directory / "__init__.py").is_file() or directory.with_suffix(
            ".py"
        ).is_file():
            modules.append(root)
    return tuple(modules)


def module_for(package: Package) -> str:
    """The package's importable module, read from its src tree.

    The single-directory chain under ``src/`` down to the first
    directory carrying python files is the module
    (``src/livery/forge`` is ``livery.forge``). Deriving it from the
    distribution name guessed wrong the moment a member's own name
    carried a hyphen: ``loop-echo`` under a workspace prefix became
    ``loop.echo``, a module that does not exist. A package without a
    src tree, or whose ``src/`` holds no single directory to start the
    chain, falls back to the dist-name spelling, underscores for
    hyphens beyond the namespace dot.
    """
    src = package.directory / "src"
    if src.is_dir():
        parts: list[str] = []
        node = src
        while True:
            dirs = [d for d in node.iterdir() if d.is_dir() and d.name.isidentifier()]
            has_py = any(f.suffix == ".py" for f in node.iterdir() if f.is_file())
            if parts and (has_py or len(dirs) != 1):
                return ".".join(parts)
            if len(dirs) != 1:
                break
            node = dirs[0]
            parts.append(node.name)
    head, _, tail = package.name.partition("-")
    if not tail:
        return head
    return head + "." + tail.replace("-", "_")


def current_version(package: Package) -> str:
    """The version the package's ``pyproject.toml`` declares."""
    manifest = package.directory / "pyproject.toml"
    return str(open_toml(manifest).section("project.version", default="0.1.0"))


def python_caret_bound(version: str) -> str:
    """PEP 440 SemVer caret specifier ``>=<version>,<<ceiling>a0`` for *version*."""
    parts = version.strip().split(".")
    if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
        patch_digits = ""
        for ch in parts[2]:
            if ch.isdigit():
                patch_digits += ch
            else:
                break
        if patch_digits:
            major, minor, patch = int(parts[0]), int(parts[1]), int(patch_digits)
            if major >= 1:
                ceiling = f"{major + 1}.0.0"
            elif minor >= 1:
                ceiling = f"0.{minor + 1}.0"
            else:
                ceiling = f"0.0.{patch + 1}"
            return f">={version},<{ceiling}a0"
    return f">={version}"


def stamp_version(package: Package) -> _Stamper:
    """Where a Python package's version lives, ready to stamp."""
    return _Stamper(package)


class _Stamper:
    """Stamp a version into a Python package's places, idempotently."""

    def __init__(self, package: Package) -> None:
        self._package = package

    def homes(self) -> list[Path]:
        """``pyproject.toml``, the single native file where the version lives."""
        return [self._package.directory / "pyproject.toml"]

    def stamp(self, version: str) -> list[str]:
        """Write *version* into ``pyproject.toml`` alone; what changed."""
        import re as _re

        changed = []
        pyproject = self._package.directory / "pyproject.toml"
        text = pyproject.read_text("utf-8")
        stamped, count = _re.subn(
            r'^version = "[^"]+"$',
            f'version = "{version}"',
            text,
            count=1,
            flags=_re.M,
        )
        if count != 1:
            fail(f"{pyproject} has no version line to stamp")
        if stamped != text:
            pyproject.write_text(stamped, encoding="utf-8")
            changed.append("pyproject.toml")
        return changed


def stamp(package: Package, version: str, floors: Mapping[str, str]) -> list[str]:
    """Write *version* and raise *package*'s floors in ``pyproject.toml``.

    The version goes into ``pyproject.toml`` alone (`stamp_version`), never
    mutating Python source files, and each requirement on one of *floors*, the
    members released with *package*, takes that member's version
    (`raise_floors`). Each file once, relative to the package's directory.
    """
    changed = stamp_version(package).stamp(version)
    changed += raise_floors(package, floors)
    return list(dict.fromkeys(changed))


def raise_floors(package: Package, floors: Mapping[str, str]) -> list[str]:
    """Raise each requirement on a member released with *package*; the files changed.

    *floors* names each such member by its path, to the version it
    releases at. A requirement on its distribution in
    ``pyproject.toml``, ``"<name>>=<floor>"`` wherever the file
    declares it (its dependencies, its extras, its groups), takes that
    version. Empty for no floors, and for a pyproject that names none of
    them. A member the others use from its release keeps its floor: no
    registry has the new version before the release that raises it.
    """
    if not floors:
        return []
    from livery.workshop_sdk import discover_packages

    names = {
        member.name: floors[member.path]
        for member in discover_packages(package.root)
        if member.path in floors
        and member.path != package.path
        and not member.use_release
    }
    pyproject = package.directory / "pyproject.toml"
    text = original = pyproject.read_text("utf-8")
    for name, version in names.items():
        bound = python_caret_bound(version)
        text = re.sub(
            rf'("{re.escape(name)}(?:\[[^\]]+\])?)\s*>=\s*[0-9][^"]*(")',
            rf"\g<1>{bound}\g<2>",
            text,
        )
    if text == original:
        return []
    pyproject.write_text(text, encoding="utf-8")
    return ["pyproject.toml"]


def test(
    package: Package,
    root: Path,
    *,
    selection: tuple[str, ...] = (),
    arguments: tuple[str, ...] = (),
) -> None:
    """Run *package*'s tests: its suite, or the files in *selection* alone.

    *arguments* go to pytest after the workshop's own.
    """
    files = tuple(f"{package.path}/{path}" for path in selection)
    run_test(
        *arguments,
        packages=(package,),
        root=root,
        selection={package.path: files} if files else None,
    )


def examples_of(package: Package) -> list[Path]:
    """The example files *package* ships under ``docs/examples/``, sorted.

    A ``conftest.py`` there is the package's setup around them, never
    an example.
    """
    base = package.directory / "docs" / "examples"
    if not base.is_dir():
        return []
    return sorted(
        (path for path in base.rglob("*.py") if path.name != "conftest.py"),
        key=lambda p: p.as_posix(),
    )


def run_examples(
    package: Package,
    root: Path,
    files: tuple[str, ...] = (),
    arguments: tuple[str, ...] = (),
) -> None:
    """Run *package*'s documentation examples, one test per file; *arguments* to pytest.

    Pytest over the package's ``docs/examples/`` directory, or over
    *files* alone when every one of them is an example, whose files
    the pytest extension's examples plugin collects
    ([livery.workshop_sdk.is_example][]), from the workspace root so
    the workspace's pytest configuration applies. A named file that is
    no example, the examples' ``conftest.py``, is every example's
    setup, so the whole directory runs. Captured and printed on a red
    exit, so a runner's log carries the failing example's file and
    line; a package without examples says so and passes.
    """
    from livery.workshop_sdk import is_example, own_source_env

    if not examples_of(package):
        print(f"  examples: {package.path} has none")
        return
    named = tuple(name for name in files if is_example(Path(name)))
    targets = (
        named
        if files and len(named) == len(files)
        else (f"{package.path}/docs/examples",)
    )
    runner = pytest.opts(in_process=False, cwd=root, nofail=True)
    if package.use_release:
        runner = runner.opts(env=own_source_env(os.environ, (package,)))
    result = runner(*targets, *arguments)
    if result.code != 0:
        print(result.stdout, end="")
        print(result.stderr, end="")
        fail(f"examples of {package.path}: pytest exited {result.code}")


#: The variables that tell a test it runs on a forge's runner. A
#: machine's gate sets them, so a test that reads them fails here the
#: way it would fail on the runner, instead of one push later.
RUNNER_VARIABLES = ("CI", "GITHUB_ACTIONS")


def runner_shaped(env: Mapping[str, str]) -> dict[str, str]:
    """*env* with the runner's variables set, as the check legs see the suite."""
    return {**env, **dict.fromkeys(RUNNER_VARIABLES, "true")}


#: coverage.py's own configuration file, which the test step's
#: extension writes at the root while the suites are measured: the
#: meter armed in every process the tests start reads it, and the
#: coverage CLI finds it first.
COVERAGE_CONFIG = ".coveragerc"

#: coverage.py's own variable: set in pytest's environment to the
#: configuration's path, it starts the meter in every python the tests
#: start, from interpreter start.
METER = "COVERAGE_PROCESS_START"

#: Who prints a machine's coverage preview after its suites ran: the
#: function a listed extension answers with, given the workspace root
#: and the packages the run tested; None when no extension answers.
PREVIEW: Query[Callable[..., None] | None] = Query("python.test.preview")

#: Optional per-item CI test runner answered by a listed test extension
#: (such as pytest's process-per-file observer runner).
ITEM_RUNNER: Query[Callable[..., list[str]] | None] = Query("python.test.item-runner")

SESSION_CONFIG: Query[
    Callable[
        [Mapping[str, str], tuple[str, ...]],
        tuple[dict[str, str], tuple[str, ...]],
    ]
    | None
] = Query("python.test.session-config")

TEST_ENV_HOOKS: Query[
    tuple[Callable[[Path, tuple[Package, ...], bool], Mapping[str, str]], ...]
] = Query("python.test.env", owner="python")

#: Pytest exit code when no tests were collected.
EXIT_NO_TESTS = 5

#: Standard pytest ``-m`` marker expressions for each CI trigger.
TRIGGER_MARKERS: Mapping[str, str] = {
    "pull-request": "not merge and not scheduled and not release",
    "merge": "(not scheduled and not release) or merge",
    "audit": "not release or scheduled",
    "maintenance": "not release or scheduled",
    "scheduled": "not release or scheduled",
    "release": "release",
}

#: Marker expression used by isolated release/verify wheel-test legs.
ISOLATED_TEST_MARKER = "not scheduled and not release"

#: Pytest flags that indicate a narrowed or dry-run manual invocation rather
#: than a full item run suitable for per-item proved recording (PP1).
_ITEM_BYPASS_FLAGS: frozenset[str] = frozenset(
    {
        "-k",
        "-m",
        "--lf",
        "--last-failed",
        "--ff",
        "--failed-first",
        "--co",
        "--collect-only",
        "--deselect",
        "--setup-plan",
        "--setup-only",
        "--sw",
        "--stepwise",
        "--stepwise-skip",
        "--sw-skip",
        "--sw-reset",
    }
)


def _wants_single_session(args: tuple[str, ...]) -> bool:
    """Whether *args* asks for filtered/dry-run pytest flags over item mode."""
    return any(
        word in _ITEM_BYPASS_FLAGS
        or word.startswith("--deselect=")
        or (not word.startswith("--") and word.startswith(("-k", "-m")))
        for word in args
    )


def _resolve_trigger(trigger: str, env: Mapping[str, str]) -> str:
    """Resolve and validate the active CI trigger from *trigger* or *env*."""
    from livery.workshop_sdk import TRIGGER_VARIABLE

    resolved = trigger or env.get(TRIGGER_VARIABLE, "") or "pull-request"
    if resolved not in TRIGGER_MARKERS:
        valid = ", ".join(sorted(TRIGGER_MARKERS))
        fail(f"{resolved!r} is not a CI trigger; the triggers are {valid}")
    return resolved


def _apply_trigger_marker(args: tuple[str, ...], trigger: str) -> tuple[str, ...]:
    """Return *args* with *trigger*'s ``-m`` applied (combining any user ``-m``)."""
    expr = TRIGGER_MARKERS[trigger]
    user_exprs: list[str] = []
    cleaned: list[str] = []
    idx = 0
    while idx < len(args):
        word = args[idx]
        if word == "-m" and idx + 1 < len(args):
            user_exprs.append(args[idx + 1])
            idx += 2
            continue
        if word.startswith("-m="):
            user_exprs.append(word[3:])
            idx += 1
            continue
        if word.startswith("-m") and not word.startswith("--") and len(word) > 2:
            user_exprs.append(word[2:])
            idx += 1
            continue
        cleaned.append(word)
        idx += 1
    combined = expr
    for user in user_exprs:
        if user:
            combined = f"({combined}) and ({user})"
    return (*cleaned, "-m", combined)


def _is_serial_args(args: tuple[str, ...]) -> bool:
    """Whether *args* requests serial execution (``-n 0`` or ``-n0``)."""
    for idx, word in enumerate(args):
        if word in ("-n0", "-n=0", "--numprocesses=0"):
            return True
        if (
            word in ("-n", "--numprocesses")
            and idx + 1 < len(args)
            and args[idx + 1] == "0"
        ):
            return True
    return False


#: Pytest options that consume the next word as a value or path rather
#: than a test target when spelled with a space instead of ``=``.
_PYTEST_VALUE_OPTIONS = frozenset(
    {
        "-c",
        "-k",
        "-m",
        "-n",
        "-o",
        "-p",
        "-r",
        "-W",
        "--basetemp",
        "--capture",
        "--color",
        "--confcutdir",
        "--cov",
        "--cov-config",
        "--cov-report",
        "--deselect",
        "--durations",
        "--durations-min",
        "--ignore",
        "--ignore-glob",
        "--import-mode",
        "--junitxml",
        "--log-cli-level",
        "--log-level",
        "--maxfail",
        "--override-ini",
        "--rootdir",
        "--tb",
        "--verbosity",
    }
)


def _explicit_targets(root: Path, args: tuple[str, ...]) -> tuple[str, ...]:
    """The paths of the tests *args* already names under *root*."""
    found: list[str] = []
    skip = False
    for word in args:
        if skip:
            skip = False
            continue
        if word.startswith("-"):
            skip = "=" not in word and word in _PYTEST_VALUE_OPTIONS
            continue
        target = word.split("::", 1)[0]
        if target and (root / target).exists():
            found.append(target)
    return tuple(found)


def _apply_session_config(
    root: Path, env: Mapping[str, str], pytest_args: tuple[str, ...]
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Apply optional ``python.test.session-config`` hook to a single-session run."""
    from livery.workshop_sdk import ask

    hook = ask(root, SESSION_CONFIG)
    if hook is None:
        return dict(env), pytest_args
    return hook(env, pytest_args)


def _extra_test_env(
    root: Path, packages: tuple[Package, ...], *, measured: bool
) -> dict[str, str]:
    """Collect extra environment variables from ``python.test.env`` providers."""
    if not (root / "workshop.toml").is_file():
        return {}
    from livery.workshop_sdk import ask

    extra: dict[str, str] = {}
    for hook in ask(root, TEST_ENV_HOOKS):
        extra.update(hook(root, packages, measured))
    return extra


#: Environment variable pointing a pooled pytest session at a JSON file where
#: the controller records failing node ids for per-package failure attribution.
SESSION_FAILURES_VARIABLE = "LIVERY_SESSION_FAILURES"

_SUMMARY_FAIL_RE = re.compile(
    r"^(?:FAILED|ERROR)\s+(?:collecting\s+|at\s+\w+\s+of\s+)?([^\s:]+)",
    re.MULTILINE,
)
_WORKER_CRASH_RE = re.compile(r"crashed while running ['\"]([^'\":]+)")


def _nodeid_owner(raw: str, pkg_paths: Sequence[str]) -> str | None:
    """Return the longest package path in *pkg_paths* owning pytest node *raw*."""
    path_part = raw.partition("::")[0].replace("\\", "/").removeprefix("./")
    best: str | None = None
    for pkg in pkg_paths:
        if (path_part == pkg or path_part.startswith(f"{pkg}/")) and (
            best is None or len(pkg) > len(best)
        ):
            best = pkg
    return best


def _attribute_session_verdicts(
    pkg_paths: Sequence[str],
    *,
    code: int,
    failures_file: Path | None = None,
    stdout: str = "",
    stderr: str = "",
) -> dict[str, str]:
    """Attribute a pooled pytest session result to individual package paths."""
    if not pkg_paths:
        return {}
    if code == 0:
        return dict.fromkeys(pkg_paths, "green")
    if code == EXIT_NO_TESTS:
        return dict.fromkeys(pkg_paths, "skipped")
    candidates: list[str] = []
    if failures_file is not None:
        try:
            loaded = json.loads(failures_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict) and isinstance(loaded.get("failed"), list):
            candidates.extend(
                node for node in loaded["failed"] if isinstance(node, str)
            )
    combined = f"{stdout}\n{stderr}"
    candidates.extend(_SUMMARY_FAIL_RE.findall(combined))
    candidates.extend(_WORKER_CRASH_RE.findall(combined))
    red_pkgs: set[str] = set()
    for node in candidates:
        owner = _nodeid_owner(node, pkg_paths)
        if owner is not None:
            red_pkgs.add(owner)
    if red_pkgs:
        return {pkg: ("red" if pkg in red_pkgs else "unfinished") for pkg in pkg_paths}
    return dict.fromkeys(pkg_paths, "red")


@contextmanager
def _session_failures_file(
    env: Mapping[str, str],
) -> Generator[tuple[dict[str, str], Path]]:
    """Run a pooled pytest session with ``LIVERY_SESSION_FAILURES`` pointing to temp."""
    with tempfile.TemporaryDirectory(prefix="livery-pytest-session-") as tmp_dir:
        failures_file = Path(tmp_dir) / "failures.json"
        yield {**env, SESSION_FAILURES_VARIABLE: str(failures_file)}, failures_file


def run_test(
    *pytest_args: str,
    packages: tuple[Package, ...],
    root: Path,
    selection: Mapping[str, tuple[str, ...]] | None = None,
    trigger: str = "",
    measured: bool = False,
) -> None:
    """Run the suites of *packages* in one pytest call, *pytest_args* unchanged.

    The call collects each package's own test directory, the
    workspace's own tests when their unit is among *packages*, and
    nothing else, so a package a run leaves out is never collected;
    *selection* names, per package path, the test files that stand for
    the package's directory. When *pytest_args* already names an
    explicit test path or node id under *root*, those targets stand in
    for the package directories so pytest collects only what was named.
    *trigger* selects that CI trigger's tests through pytest's ``-m``
    marker selection (`TRIGGER_MARKERS`). A *measured* run measures
    coverage over the namespace the configuration names: inside CI the
    tests run metered for the gate job's union, and on a machine the
    run prints the preview a listed extension answers
    ``python.test.preview`` with
    ([livery.extensions.python._backend.PREVIEW][]), the coverage
    extension's figure beside each floor, or none. A run that is not
    measured runs no meter and prints no preview. A machine's run sets
    the runner's variables (`RUNNER_VARIABLES`), so the suite is judged
    the way the legs judge it. With no test directory among the
    packages no pytest starts, since one handed no path would collect
    the whole configuration.
    """
    from livery.workshop_sdk import (
        TRIGGER_VARIABLE,
        WORKSPACE_TESTS,
        mark_unit_skipped,
        own_source_env,
        record_target_verdicts,
    )

    env = dict(os.environ)
    effective_trigger = _resolve_trigger(trigger, env)
    if trigger:
        env[TRIGGER_VARIABLE] = effective_trigger
    single_session = (
        _wants_single_session(pytest_args) or effective_trigger == "release"
    )
    named = _explicit_targets(root, pytest_args)
    explicit = bool(named)
    released = tuple(package for package in packages if package.use_release)
    if explicit:
        # A named test of such a package decides for the one session.
        under = tuple(f"{package.path}/" for package in released)
        env = own_source_env(
            env,
            (
                package
                for package, prefix in zip(released, under, strict=True)
                if any(f"{path}/".startswith(prefix) for path in named)
            ),
        )
    elif single_session and released and len(packages) > 1:
        # One session imports one copy of a module, so a package the
        # others use from its release gets a session of its own.
        others = tuple(package for package in packages if not package.use_release)
        for group in (others, *((package,) for package in released)):
            if group:
                run_test(
                    *pytest_args,
                    packages=group,
                    root=root,
                    selection=selection,
                    trigger=trigger,
                    measured=measured,
                )
        return
    elif len(packages) == 1:
        env = own_source_env(env, packages)
    chosen = selection or {}
    picked: list[str] = []
    picked_pkgs: list[str] = []
    item_picked: list[str] = []
    session_picked: list[str] = []
    session_pkgs: list[str] = []
    for package in packages:
        # The workspace's own tests are a unit whose directory is its
        # own: the leg stores them keyed by the whole tree.
        unit = package.path == WORKSPACE_TESTS
        tests = package.directory if unit else package.directory / "tests"
        if tests.is_dir():
            own = package.path if unit else f"{package.path}/tests"
            if package.path in chosen:
                targets = chosen[package.path]
                if not targets:
                    record_target_verdicts({package.path: "skipped"})
                    continue
            else:
                targets = (own,)
            picked.extend(targets)
            picked_pkgs.append(package.path)
            if package.test_selection == "off" and not package.use_release:
                session_picked.extend(targets)
                session_pkgs.append(package.path)
            else:
                item_picked.extend(targets)
    dirs = () if explicit else tuple(picked)
    item_dirs = () if explicit else tuple(item_picked)
    session_dirs = () if explicit else tuple(session_picked)
    if not dirs and not explicit:
        names = ", ".join(package.path for package in packages)
        print(f"  tests: no test directory in {names}; nothing to collect")
        mark_unit_skipped()
        return
    pytest_args = _apply_trigger_marker(pytest_args, effective_trigger)
    from livery.workshop_sdk import ci_run

    extra_env = _extra_test_env(root, packages, measured=measured)
    if extra_env:
        env = {**env, **extra_env}

    run = ci_run()
    if run is not None:
        # Inside CI a measured run meters the tests, and only
        # them. Coverage's own subprocess variable is armed in
        # pytest's environment, never in the gate's own, so
        # every python the tests start inherits it (the xdist
        # workers, the runner's children a test spawns in a
        # fixture workspace) and the driver that decides what
        # to run records nothing: a line counts only when a
        # test reached it, whatever the gate ran around the
        # tests. The test extension's pytest plugin names each
        # test's context in that run, the leg splits the one
        # run's data per suite, and the floors are judged
        # once, on the union, in the gate job. Captured, and
        # printed on a red exit: the job's log is the run's
        # evidence and nothing else in a runner shows a red
        # test's words. Captured rather than streamed because a
        # captured child gets its own hidden console on Windows,
        # where a streamed one shares the runner's and a control
        # event a worker raises would interrupt the runner too.
        armed = {**env, METER: str(root / COVERAGE_CONFIG)} if measured else env
        from livery.workshop_sdk import ask

        item_runner = (
            ask(root, ITEM_RUNNER) if not explicit and not single_session else None
        )
        if item_runner is not None and item_dirs:
            if session_dirs:
                item_failures = item_runner(
                    *pytest_args,
                    dirs=item_dirs,
                    root=root,
                    env=armed,
                    serial=_is_serial_args(pytest_args),
                )
                sess_env, sess_args = _apply_session_config(
                    root,
                    armed,
                    pytest_args,
                )
                with _session_failures_file(sess_env) as (run_env, failures_file):
                    result = pytest.opts(in_process=False, env=run_env, nofail=True)(
                        *session_dirs, *sess_args
                    )
                    sess_verdicts = _attribute_session_verdicts(
                        session_pkgs,
                        code=result.code,
                        failures_file=failures_file,
                        stdout=result.stdout,
                        stderr=result.stderr,
                    )
                record_target_verdicts(sess_verdicts)
                if result.code != 0:
                    print(result.stdout, end="")
                    print(result.stderr, end="")
                if item_failures:
                    joined = ", ".join(item_failures)
                    fail(f"pytest failed in {len(item_failures)} item(s): {joined}")
                if result.code != 0:
                    fail(f"pytest exited {result.code}")
            else:
                failures = item_runner(
                    *pytest_args,
                    dirs=item_dirs,
                    root=root,
                    env=armed,
                    serial=_is_serial_args(pytest_args),
                )
                if failures:
                    joined = ", ".join(failures)
                    fail(f"pytest failed in {len(failures)} item(s): {joined}")
        else:
            target_dirs = (
                session_dirs
                if (not explicit and session_dirs and not item_dirs)
                else dirs
            )
            target_pkgs = (
                session_pkgs
                if (not explicit and session_dirs and not item_dirs)
                else picked_pkgs
            )
            sess_env, sess_args = _apply_session_config(root, armed, pytest_args)
            with _session_failures_file(sess_env) as (run_env, failures_file):
                result = pytest.opts(in_process=False, env=run_env, nofail=True)(
                    *target_dirs, *sess_args
                )
                if not explicit and effective_trigger != "release":
                    record_target_verdicts(
                        _attribute_session_verdicts(
                            target_pkgs,
                            code=result.code,
                            failures_file=failures_file,
                            stdout=result.stdout,
                            stderr=result.stderr,
                        )
                    )
            if result.code == EXIT_NO_TESTS and effective_trigger == "release":
                print(
                    "no test declares the release trigger: nothing to run there, green"
                )
            elif result.code != 0:
                print(result.stdout, end="")
                print(result.stderr, end="")
                fail(f"pytest exited {result.code}")
    else:
        from livery.workshop_sdk import ask

        desk_item_runner = (
            ask(root, ITEM_RUNNER)
            if not explicit
            and not single_session
            and any(p.test_selection == "on" or p.use_release for p in packages)
            else None
        )
        if desk_item_runner is not None and item_dirs:
            desk_env = runner_shaped(env)
            desk_armed = (
                {**desk_env, METER: str(root / COVERAGE_CONFIG)}
                if measured and (root / COVERAGE_CONFIG).is_file()
                else desk_env
            )
            if measured and not session_dirs:
                (root / ".coverage").unlink(missing_ok=True)
            if session_dirs:
                failures = desk_item_runner(
                    *pytest_args,
                    dirs=item_dirs,
                    root=root,
                    env=desk_armed,
                    serial=_is_serial_args(pytest_args),
                )
                metered = ("--cov", "--cov-report=") if measured else ()
                sess_env, sess_args = _apply_session_config(
                    root,
                    desk_env,
                    pytest_args,
                )
                with _session_failures_file(sess_env) as (run_env, failures_file):
                    try:
                        pytest.opts(in_process=False, env=run_env)(
                            *session_dirs, *metered, *sess_args
                        )
                    except BaseException:
                        record_target_verdicts(
                            _attribute_session_verdicts(
                                session_pkgs,
                                code=1,
                                failures_file=failures_file,
                            )
                        )
                        raise
                record_target_verdicts(dict.fromkeys(session_pkgs, "green"))
            else:
                failures = desk_item_runner(
                    *pytest_args,
                    dirs=item_dirs,
                    root=root,
                    env=desk_armed,
                    serial=_is_serial_args(pytest_args),
                )
            if failures:
                joined = ", ".join(failures)
                fail(f"pytest failed in {len(failures)} item(s): {joined}")
        else:
            # Bare --cov on a measured run: the measured source is
            # the configuration's `[run] source`, the namespace the
            # render derived, never a spelled module. The runner's
            # variables are set, so a test that reads them is
            # judged here as on the leg.
            metered = ("--cov", "--cov-report=") if measured else ()
            sess_env, sess_args = _apply_session_config(
                root, runner_shaped(env), pytest_args
            )
            if effective_trigger == "release":
                result = pytest.opts(in_process=False, env=sess_env, nofail=True)(
                    *dirs, *metered, *sess_args
                )
                if result.code == EXIT_NO_TESTS:
                    print(
                        "no test declares the release trigger:"
                        " nothing to run there, green"
                    )
                elif result.code != 0:
                    print(result.stdout, end="")
                    print(result.stderr, end="")
                    fail(f"pytest exited {result.code}")
            else:
                pytest.opts(in_process=False, env=sess_env)(*dirs, *metered, *sess_args)
    if run is None and measured:
        import inspect

        from livery.workshop_sdk import ask

        preview = ask(root, PREVIEW)
        if preview is not None:
            narrowed = bool(
                explicit
                or chosen
                or trigger not in ("", "pull-request")
                or single_session
            )
            if "partial" in inspect.signature(preview).parameters:
                preview(root, packages, partial=narrowed)
            else:
                preview(root, packages)


def module_roots(package: Package) -> tuple[str, ...]:
    """The import prefixes *package* owns.

    The build backend's ``module-name`` where the manifest declares
    one, since that is what the wheel ships. Otherwise each topmost
    directory under ``src`` holding an ``__init__.py`` on its branch,
    which finds nothing under a namespace root, one with no public
    names. Never derived
    from the distribution name: three distributions share the
    ``livery.toolroom`` namespace, so a transformed name would
    attribute two of them to the third. A package with no python
    source owns nothing.
    """
    src = package.directory / "src"
    if not src.is_dir():
        return ()
    declared = _declared_modules(package)
    if declared:
        return declared
    roots: list[str] = []
    for init in root_marks(src):
        dotted = ".".join(init.relative_to(src).parts[:-1])
        if not dotted:
            continue
        if any(dotted == root or dotted.startswith(root + ".") for root in roots):
            continue
        roots.append(dotted)
    return tuple(sorted(roots))


def root_marks(src: Path) -> list[Path]:
    """The files that mark an importable root under *src*, shallowest first.

    A root carries an ``__init__.py``; the topmost on a branch is that
    branch's root. A namespace, one with no ``__init__.py``, marks
    nothing.
    """
    return sorted(src.rglob("__init__.py"), key=lambda path: (len(path.parts), path))


def _declared_modules(package: Package) -> tuple[str, ...]:
    """The modules uv's build backend ships for *package*, sorted; empty if none."""
    pyproject = package.directory / "pyproject.toml"
    if not pyproject.is_file():
        return ()
    declared = read_toml_file(pyproject, "tool.uv.build-backend.module-name")
    if isinstance(declared, str):
        return (declared,)
    if isinstance(declared, list):
        return tuple(sorted(name for name in declared if isinstance(name, str)))
    return ()


#: The runner's distribution. Its own sources implement the answer to
#: whether a person is there, and it loads the modules a package names
#: under its entry-point groups.
RUNNER_DISTRIBUTION = "livery-footman"

#: The entry-point groups whose modules a program loads as plugins, each
#: to that program's distribution. A module named in one runs inside the
#: program alone, so what the program brings is present whenever the
#: module runs.
PLUGIN_GROUPS: Mapping[str, str] = {
    "footman.tasks": RUNNER_DISTRIBUTION,
    "footman.builtin": RUNNER_DISTRIBUTION,
    "pytest11": "pytest",
}


def scripts(package: Package) -> tuple[str, ...]:
    """The scripts *package*'s ``pyproject.toml`` names under ``[project.scripts]``.

    Each by the name its installation puts on PATH, in the file's
    order; empty for a package without the file or the table.
    """
    pyproject = package.directory / "pyproject.toml"
    if not pyproject.is_file():
        return ()
    scripts = read_toml_file(pyproject, "project.scripts", default={})
    return tuple(str(name) for name in scripts) if isinstance(scripts, Mapping) else ()


def run_script(
    package: Package, root: Path, name: str, arguments: tuple[str, ...]
) -> int:
    """Start the script *name* from the workspace's environment; its exit code.

    The script is the one ``fm sync`` installs into the ``.venv`` at
    *root*, started with *arguments* and the console shared.

    Raises:
        Failed: when the environment holds no script of that name,
            naming the directory and the verb that installs it.
    """
    from livery.workshop_sdk import scripts_dir

    directory = scripts_dir(root / ".venv")
    script = directory / (f"{name}.exe" if sys.platform == "win32" else name)
    if not script.is_file():
        fail(
            f"{package.path}: {directory} holds no script {name};"
            f" `{footman.prog()} sync` installs the workspace's packages there"
        )
    return footman.run([str(script), *arguments], capture=False, nofail=True).code


def plugin_hosts(package: Package) -> dict[str, frozenset[str]]:
    """Each module *package* names in a plugin group, to the programs that load it.

    Read from the ``[project.entry-points]`` tables of the package's
    ``pyproject.toml``, for the groups ``PLUGIN_GROUPS`` names, each
    program by its distribution. A module under one of these modules
    is loaded with it. Empty for a package that names none.
    """
    pyproject = package.directory / "pyproject.toml"
    if not pyproject.is_file():
        return {}
    return _hosts_in(pyproject.read_text("utf-8"))


def _hosts_in(text: str) -> dict[str, frozenset[str]]:
    """Each module the manifest *text* names in a plugin group, to its programs.

    Empty for an empty text.

    Raises:
        TOMLDecodeError: When *text* is not TOML.
    """
    groups = parse_toml_text(text).get("project", {}).get("entry-points", {})
    hosts: dict[str, set[str]] = {}
    for group, program in PLUGIN_GROUPS.items():
        for target in (groups.get(group) or {}).values():
            module = str(target).partition(":")[0].strip()
            hosts.setdefault(module, set()).add(program)
    return {module: frozenset(programs) for module, programs in hosts.items()}


#: The program whose plugins `plugin_reaches` follows, by its
#: distribution in `PLUGIN_GROUPS`.
PYTEST = "pytest"

#: The steps of the pytest extension that run pytest over a member: its
#: suite and its documentation examples.
PYTEST_STEPS = ("test.pytest", "examples.pytest")


def plugin_reaches(changes: ChangeSet) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Each changed path pytest loads as a plugin, to why, and every member pytest runs.

    pytest loads every module a member's ``pyproject.toml`` names in a
    group `PLUGIN_GROUPS` gives it into every session it starts, so a
    change to one reaches every member a step of `PYTEST_STEPS` runs
    pytest over. A changed path widens when it is such a module, or a
    file under such a package, as the working tree names them; when
    the change removed it and *changes*' earlier tree named it; and
    when it is a member's ``pyproject.toml`` whose plugins for pytest
    differ from the earlier tree's. Empty when no changed path widens.
    """
    from livery.extensions.python._parse import dotted_name
    from livery.workshop_sdk import discover_packages

    packages = discover_packages(changes.root)
    removed = frozenset(changes.removed())
    # Each manifest is read once, however many of its package's paths changed.
    named: dict[tuple[str, bool], frozenset[str]] = {}

    def plugins(package: Package, *, earlier: bool) -> frozenset[str]:
        key = (package.path, earlier)
        if key not in named:
            if earlier:
                text = changes.text_before(f"{package.path}/pyproject.toml")
            else:
                manifest = package.directory / "pyproject.toml"
                text = manifest.read_text("utf-8") if manifest.is_file() else ""
            named[key] = _pytest_plugins(text)
        return named[key]

    widened: dict[str, str] = {}
    for path in changes.paths:
        package = next((p for p in packages if path.startswith(f"{p.path}/")), None)
        if package is None:
            continue
        relative = path[len(package.path) + 1 :]
        if relative == "pyproject.toml":
            if plugins(package, earlier=True) != plugins(package, earlier=False):
                widened[path] = "the plugins it names for pytest changed"
            continue
        if not relative.startswith("src/"):
            continue
        module = dotted_name(Path(relative), Path("src"))
        held = _plugin_of(module, plugins(package, earlier=False))
        if held:
            widened[path] = _loaded(module, held, now=True)
            continue
        if path in removed:
            held = _plugin_of(module, plugins(package, earlier=True))
            if held:
                widened[path] = _loaded(module, held, now=False)
    if not widened:
        return {}
    suites = _pytest_members(packages)
    return {path: (why, suites) for path, why in widened.items()}


def _pytest_plugins(text: str) -> frozenset[str]:
    """The modules the ``pyproject.toml`` *text* names in a group pytest loads."""
    return frozenset(
        module for module, programs in _hosts_in(text).items() if PYTEST in programs
    )


def _plugin_of(module: str, plugins: frozenset[str]) -> str:
    """The plugin of *plugins* that is *module* or holds it; empty when none does."""
    for plugin in sorted(plugins):
        if module == plugin or module.startswith(f"{plugin}."):
            return plugin
    return ""


def _loaded(module: str, plugin: str, *, now: bool) -> str:
    """Why a change to *module*, *plugin* or a file under it, reaches pytest's runs."""
    if module == plugin:
        return "pytest loads it as a plugin" if now else "pytest loaded it as a plugin"
    verb = "loads" if now else "loaded"
    return f"pytest {verb} it with the plugin {plugin}"


def _pytest_members(packages: tuple[Package, ...]) -> tuple[str, ...]:
    """The paths of the *packages* a step of `PYTEST_STEPS` runs pytest over.

    A step runs over a member whose set holds an extension it names,
    or every member when it names none, unless the member turned it
    off.
    """
    from livery.workshop_sdk import extension_set, step_extensions, step_option

    named = {step: frozenset(step_extensions(step)) for step in PYTEST_STEPS}
    return tuple(
        package.path
        for package in packages
        if any(
            (not wanted or wanted & frozenset(extension_set(package)))
            and step_option(step, package, "enabled")
            for step, wanted in named.items()
        )
    )


def plugin_modules(package: Package) -> tuple[str, ...]:
    """The modules *package* declares as footman task entry points.

    A module the runner loads as a plugin has the runner present by
    construction, and whatever the extension stack mounts with it, so its
    imports of either are not dependencies of the distribution. The
    fact lives in the package's own metadata; nothing here needs to
    be told a second time.
    """
    return tuple(
        module
        for module, programs in plugin_hosts(package).items()
        if RUNNER_DISTRIBUTION in programs
    )


def _extra_distributions(package: Package) -> frozenset[str]:
    """The distribution names *package* declares in its optional extras.

    An extra is a declaration: the integration needs that package,
    and nothing installs it by default. A reference it covers is
    accounted for, and no ``[[depends]]`` edge follows, since the
    reverse check reads ``[project.dependencies]`` alone.
    """
    pyproject = package.directory / "pyproject.toml"
    if not pyproject.is_file():
        return frozenset()
    opt_deps = (
        read_toml_file(pyproject, "project.optional-dependencies", default={}) or {}
    )
    found = set()
    for requirements in opt_deps.values() if isinstance(opt_deps, Mapping) else ():
        for requirement in requirements:
            name = str(requirement)
            for cut in "[>=<!~; ":
                name = name.partition(cut)[0]
            found.add(name)
    return frozenset(found)


def references(
    package: Package,
    *,
    areas: tuple[str, ...] = ("src", "tests"),
    around: Neighbours | None = None,
) -> tuple[SourceReferences, ...]:
    """What each python source of *package* references, one record per file.

    Every ``.py`` file under *areas* (``src``, then ``tests`` by
    default), in path order, read through the layering phase's one
    parse, so a file another rule also reads is parsed once per gate; a
    file that does not parse is left out, since the syntax gate names
    it. A source under ``src`` is referenced by its dotted path, and a
    test by nothing. Two of python's conventions account for a name:
    each name a module the package declares as a footman task entry
    point references, since the runner that loads the module brings what
    it imports, and each name of a sibling one of its optional extras
    names, since an extra is a declaration of its own. *around* reuses
    an already-computed workspace neighbour map when given.
    """
    from livery.extensions.python._parse import many_sources

    with many_sources():
        return _references(package, areas, around)


def _references(
    package: Package, areas: tuple[str, ...], around: Neighbours | None
) -> tuple[SourceReferences, ...]:
    """The records `references` returns."""
    from livery.extensions.python._parse import dotted_name, parsed_source

    plugins = plugin_modules(package)
    resolved, named = _extra_siblings(package, around=around)
    records: list[SourceReferences] = []
    for area in areas:
        base = package.directory / area
        if not base.is_dir():
            continue
        for source in sorted(base.rglob("*.py"), key=lambda p: p.as_posix()):
            parsed = parsed_source(source)
            if parsed is None:
                continue
            module = dotted_name(source, base) if area == "src" else ""
            names = dict.fromkeys(reference.name for reference in parsed.references)
            loaded = bool(module) and any(
                module == plugin or module.startswith(plugin + ".")
                for plugin in plugins
            )
            accounted = tuple(
                name for name in names if loaded or resolved.owner_of(name) in named
            )
            relative = source.relative_to(package.directory).as_posix()
            records.append(
                SourceReferences(
                    path=f"{package.path}/{relative}",
                    module=module,
                    references=parsed.references,
                    accounted=accounted,
                )
            )
    return tuple(records)


def _extra_siblings(
    package: Package, *, around: Neighbours | None = None
) -> tuple[Neighbours, frozenset[str]]:
    """Who owns each name in the workspace, and the siblings *package*'s extras name.

    The siblings are the other members whose distribution an optional
    extra of the package names, by path; a name is theirs when the
    longest member prefix it matches is one of their roots. Empty for a
    package that declares no extra, which then reads no other member.
    *around* avoids rediscovering the workspace when the caller already
    computed its neighbour map.
    """
    from livery.workshop_sdk import discover_packages, neighbours

    extras = _extra_distributions(package)
    if not extras:
        return Neighbours(owners={}, by_path={}), frozenset()
    resolved = neighbours(discover_packages(package.root)) if around is None else around
    named = frozenset(
        path
        for path, member in resolved.by_path.items()
        if member.name in extras and path != package.path
    )
    return resolved, named


def declared_requirements(package: Package) -> dict[str, str]:
    """The package's declared dependencies, name to constraint text.

    Read from ``[project.dependencies]``; the layering lint compares
    these against the contract's build and runtime edges.
    """
    project = _project_table(package)
    return _constraints(project.get("dependencies", []))


#: The optional extra that holds what a package's tests require beyond
#: its dependencies: one line for each test edge of its contract.
TEST_EXTRA = "test"


def _read_manifest_data(package: Package) -> Mapping[str, Any]:
    """Parse *package*'s ``pyproject.toml`` from disk or a sparse ``HEAD`` cone."""
    from livery.workshop_sdk import is_sparse_checkout, sparse_file_bytes

    pyproject = package.directory / "pyproject.toml"
    if pyproject.is_file():
        try:
            return open_toml(pyproject)
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            return {}
    text: str | None = None
    try:
        ws_root = package.root
    except ValueError:
        ws_root = None
    if (
        ws_root is not None
        and (ws_root / "workshop.toml").is_file()
        and is_sparse_checkout(ws_root)
    ):
        raw = sparse_file_bytes(ws_root, f"{package.path}/pyproject.toml")
        if raw is not None:
            text = raw.decode("utf-8", errors="replace")
    if not text:
        return {}
    try:
        return parse_toml_text(text)
    except TOMLDecodeError:
        return {}


def declared_test_requirements(package: Package) -> dict[str, str]:
    """The package's ``test`` extra and ``[dependency-groups]`` entries.

    Reads PEP 735 ``[dependency-groups]`` first and ``[project.optional-dependencies]
    test`` second so the optional extra wins on duplicate names. Reads an
    unmaterialized ``pyproject.toml`` from ``HEAD`` inside a sparse cone. The
    layering lint compares these against the contract's test edges. Empty for a
    package that declares neither.
    """
    data = _read_manifest_data(package)
    entries: list[object] = []
    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, Mapping):
        for reqs in dep_groups.values():
            if isinstance(reqs, list):
                entries.extend(reqs)
    project = data.get("project")
    extras = (
        project.get("optional-dependencies") if isinstance(project, Mapping) else None
    )
    if isinstance(extras, Mapping):
        test_reqs = extras.get(TEST_EXTRA)
        if isinstance(test_reqs, list):
            entries.extend(test_reqs)
    return _constraints(item for item in entries if isinstance(item, str))


def _project_table(package: Package) -> dict[str, Any]:
    """The ``[project]`` table of *package*'s ``pyproject.toml``; empty without one."""
    pyproject = package.directory / "pyproject.toml"
    if not pyproject.is_file():
        return {}
    project = read_toml_file(pyproject, "project", default={})
    return cast("dict[str, Any]", project) if isinstance(project, dict) else {}


def _constraints(requirements: Iterable[object]) -> dict[str, str]:
    """Each requirement of *requirements* by its name, to its constraint text."""
    entries: dict[str, str] = {}
    for requirement in requirements:
        text = str(requirement)
        name = _named(text)
        entries[name] = text[len(name) :].split(";")[0].replace("]", "")
    return entries


def _named(requirement: str) -> str:
    """The distribution name *requirement* starts with, as it spells it."""
    name = requirement
    for cut in "[>=<!~; ":
        name = name.partition(cut)[0]
    return name


def declare_requirement(
    package: Package, dependency: Package, floor: str
) -> list[str] | None:
    """Add ``<dependency>>=<floor>`` to the project's dependencies; the files changed.

    The python extension's requirement writer, its answer to the
    ``requirement-writers`` query. It takes a sibling whose set holds
    python, which the pyproject names as a distribution, and returns
    None for any other sibling, which it leaves to another writer of
    the package's set. A text edit that keeps the manifest's
    formatting: the entry joins the existing list, one per line, or
    opens the list when the project declares none. Already declared,
    whatever the constraint, means nothing to write. A manifest without
    a ``[project]`` table refuses naming it.
    """
    import re as _re

    from livery.workshop_sdk import extension_set

    if EXTENSION not in extension_set(dependency):
        return None
    pyproject = package.directory / "pyproject.toml"
    if dependency.name in declared_requirements(package):
        return []
    text = pyproject.read_text("utf-8")
    spec = f"{dependency.name}{python_caret_bound(floor)}" if floor else dependency.name
    entry = f'    "{spec}",\n'
    listed = _re.search(r"^dependencies = \[(.*?)^\]", text, flags=_re.M | _re.S)
    inline = _re.search(r"^dependencies = \[(.*)\]$", text, flags=_re.M)
    if listed is not None:
        head, tail = text[: listed.end() - 1], text[listed.end() - 1 :]
        text = head + entry + tail
    elif inline is not None:
        parsed = cast("list[str]", parse_toml_text(f"x = [{inline.group(1)}]")["x"])
        lines = "".join(f'    "{item}",\n' for item in parsed) + entry
        text = (
            text[: inline.start()]
            + f"dependencies = [\n{lines}]"
            + text[inline.end() :]
        )
    else:
        header = _re.search(r"^\[project\]\n", text, flags=_re.M)
        if header is None:
            fail(f"{pyproject} has no [project] table to declare a dependency in")
        text = (
            text[: header.end()]
            + f"dependencies = [\n{entry}]\n"
            + text[header.end() :]
        )
    pyproject.write_text(text, encoding="utf-8")
    return ["pyproject.toml"]


#: A table header in a TOML file: where the table before it ends.
_HEADER = re.compile(r"^\[", flags=re.M)

#: The comment a test extra opens with when the writer adds it.
_TEST_COMMENT = (
    "# The members this package's tests need beyond its dependencies, one\n"
    "# for each test edge of its workshop.toml, at the edge's floor.\n"
)

#: The column a one-line test extra fits in; a longer one spreads one
#: requirement to a line.
_WIDTH = 88


def declare_test_requirement(
    package: Package, dependency: Package, floor: str
) -> list[str] | None:
    """Write ``<dependency>>=<floor>`` into the ``test`` extra; the files changed.

    The python extension's writer of a test requirement, its answer to
    the ``test-requirement-writers`` query. It takes a sibling whose set
    holds python, and returns None for any other sibling. The line
    carries the edge's floor: one that names the sibling at another
    constraint is replaced, and one that carries the floor already
    means nothing to write. An empty *floor* writes the name alone. A
    text edit that keeps the manifest's formatting and comments: the
    line joins the extra, kept on one line while it fits in 88 columns
    and one requirement to a line beyond; the extra opens, after a
    comment saying what it holds, at the end of
    ``[project.optional-dependencies]``; and that table opens after the
    ``[project]`` table when the project declares none.

    Raises:
        Failed: when the manifest has no ``[project]`` table, and when
            its test extra is spelled in a form the edit does not take,
            naming the manifest.
    """
    from livery.workshop_sdk import extension_set

    if EXTENSION not in extension_set(dependency):
        return None
    held = declared_test_requirements(package).get(dependency.name)
    expected = python_caret_bound(floor) if floor else ""
    if held is not None and (not floor or held.replace(" ", "") == expected):
        return []
    pyproject = package.directory / "pyproject.toml"
    line = f"{dependency.name}{expected}" if floor else dependency.name
    text = _with_test_line(pyproject, dependency.name, line)
    pyproject.write_text(text, encoding="utf-8")
    return ["pyproject.toml"]


def _table_names_dependency(body: str, key: str, name: str) -> bool:
    """Whether TOML section *body*'s *key* list already names *name*."""
    try:
        parsed = parse_toml_text(body)
    except TOMLDecodeError:
        return False
    items = parsed.get(key)
    return isinstance(items, list) and any(
        isinstance(item, str) and _named(item) == name for item in items
    )


def _with_test_line(pyproject: Path, name: str, line: str) -> str:
    """*pyproject*'s text with *line* in its test extra or dependency group.

    Updates ``[dependency-groups] test`` in place when it already names
    *name* and ``[project.optional-dependencies] test`` does not, keeping
    PEP 735 test requirements out of wheel metadata.

    Raises:
        Failed: when the manifest has no ``[project]`` table, and when
            its test extra or group is spelled in a form the edit does not take.
    """
    text = pyproject.read_text("utf-8")
    table = re.search(r"^\[project\.optional-dependencies\]\n", text, flags=re.M)
    opt_body = ""
    if table is not None:
        following = _HEADER.search(text, table.end())
        opt_end = following.start() if following else len(text)
        opt_body = text[table.end() : opt_end]
    if not _table_names_dependency(opt_body, TEST_EXTRA, name):
        dg_table = re.search(r"^\[dependency-groups\]\n", text, flags=re.M)
        if dg_table is not None:
            dg_following = _HEADER.search(text, dg_table.end())
            dg_end = dg_following.start() if dg_following else len(text)
            dg_body = text[dg_table.end() : dg_end]
            if _table_names_dependency(dg_body, TEST_EXTRA, name):
                edited = _with_line_in(dg_body, name, line)
                if edited is None:
                    fail(
                        f"{pyproject} spells its [dependency-groups] {TEST_EXTRA}"
                        f' group in a form this edit does not take; write "{line}"'
                        " into it by hand"
                    )
                return text[: dg_table.end()] + edited + text[dg_end:]
    if table is None:
        project = re.search(r"^\[project\]\n", text, flags=re.M)
        if project is None:
            fail(f"{pyproject} has no [project] table to declare a test requirement in")
        following = _HEADER.search(text, project.end())
        opened = (
            f"[project.optional-dependencies]\n{_TEST_COMMENT}"
            f'{TEST_EXTRA} = ["{line}"]\n'
        )
        if following is None:
            return text.rstrip("\n") + "\n\n" + opened
        start = following.start()
        return text[:start] + opened + "\n" + text[start:]
    following = _HEADER.search(text, table.end())
    end = following.start() if following else len(text)
    body = text[table.end() : end]
    edited = _with_line_in(body, name, line)
    if edited is None:
        fail(
            f"{pyproject} spells its {TEST_EXTRA} extra in a form this edit does not"
            f' take; write "{line}" into it by hand'
        )
    return text[: table.end()] + edited + text[end:]


def _with_line_in(body: str, name: str, line: str) -> str | None:
    """The body of ``[project.optional-dependencies]`` with *line* in its test extra.

    The extra is one line, or one requirement to a line with the
    bracket closing on a line of its own; None for any other spelling.
    """
    inline = re.search(rf"^{TEST_EXTRA} = \[([^\n]*)\]([^\n]*)\n", body, flags=re.M)
    if inline is not None:
        listed = cast("list[str]", parse_toml_text(f"x = [{inline.group(1)}]")["x"])
        items = _placed(listed, name, line)
        spelled = ", ".join(f'"{item}"' for item in items)
        rendered = f"{TEST_EXTRA} = [{spelled}]{inline.group(2)}\n"
        if len(rendered) > _WIDTH + 1:
            each = "".join(f'    "{item}",\n' for item in items)
            rendered = f"{TEST_EXTRA} = [{inline.group(2)}\n{each}]\n"
        return body[: inline.start()] + rendered + body[inline.end() :]
    spread = re.search(
        rf"^{TEST_EXTRA} = \[[ \t]*(?:#[^\n]*)?\n(.*?)^\]", body, flags=re.M | re.S
    )
    if spread is not None:
        lines = spread.group(1).splitlines(keepends=True)
        naming = [
            index
            for index, held in enumerate(lines)
            if (quoted := re.match(r'\s*"([^"]*)"', held)) is not None
            and _named(quoted.group(1)) == name
        ]
        entry = f'    "{line}",\n'
        for index in reversed(naming[1:]):
            del lines[index]
        if naming:
            lines[naming[0]] = entry
        else:
            lines.append(entry)
        return body[: spread.start(1)] + "".join(lines) + body[spread.end(1) :]
    if re.search(rf"^{TEST_EXTRA}\s*=", body, flags=re.M):
        return None
    kept = body.rstrip("\n")
    # The blank lines that end the table stay after the extra it gains.
    tail = body[len(kept) + 1 :] if kept else body
    lead = f"{kept}\n" if kept else ""
    return f'{lead}{_TEST_COMMENT}{TEST_EXTRA} = ["{line}"]\n{tail}'


def _placed(items: list[str], name: str, line: str) -> list[str]:
    """*items* with *line* in place of the first naming *name*, or after the last."""
    placed: list[str] = []
    for item in items:
        if _named(item) != name:
            placed.append(item)
        elif line not in placed:
            placed.append(line)
    if line not in placed:
        placed.append(line)
    return placed


def module_docs_dir(package: Package) -> Path | None:
    """Where *package*'s wheel-embedded ``_docs`` lives; None without a module.

    In the shallowest of the package's module roots (`module_roots`)
    whose directory exists under ``src``, the importable package the
    wheel ships. Of two roots with as many parts, the one answered
    first.
    """
    src = package.directory / "src"
    directories = [src.joinpath(*root.split(".")) for root in module_roots(package)]
    present = [directory for directory in directories if directory.is_dir()]
    if not present:
        return None
    return min(present, key=lambda directory: len(directory.parts)) / "_docs"


def materialise_module_docs(package: Package) -> Path | None:
    """Copy the package's ``docs/`` into its wheel-embedded ``_docs``, whole.

    The copy is rebuilt from scratch, so the wheel never carries docs
    older than the tree it is built from, and a package without
    ``docs/`` loses its old copy instead of shipping it.

    Returns:
        The copy's path; None when the package has no module to carry
        it, or no ``docs/`` to copy.
    """
    target = module_docs_dir(package)
    if target is None:
        return None
    shutil.rmtree(target, ignore_errors=True)
    docs = package.directory / "docs"
    if not docs.is_dir():
        return None
    shutil.copytree(docs, target)
    return target


@contextmanager
def module_docs(package: Package) -> Generator[Path | None]:
    """The wheel-embedded ``_docs``, in the source tree for one build alone.

    On entry the package's ``docs/`` is copied whole to ``_docs`` in
    the shallowest of its module roots, the importable package its
    wheel ships, replacing any older copy. On exit the copy is
    removed, after a failed build too. A copy left behind puts the
    docs' example files under the package's source, where every
    checker that walks the tree judges them as the package's own code.

    Yields:
        The copy's path; None when the package has no module to carry
        it, or no ``docs/`` to copy.
    """
    target = materialise_module_docs(package)
    try:
        yield target
    finally:
        if target is not None:
            shutil.rmtree(target, ignore_errors=True)


def build(package: Package, root: Path, *, epoch: int = 0) -> Path:
    """Build *package*'s wheel and sdist into its ``dist/``; the dist dir.

    Always from a clean ``dist/``: reusing an artifact from an
    earlier build installs stale code under current tests, a silent
    footgun bought off for seconds of build. *epoch* (a commit's
    timestamp) rides ``SOURCE_DATE_EPOCH`` so a pure-Python rebuild
    at the same ref is byte-identical.

    Raises:
        Failed: when ``[wheels]`` is declared on a pure-Python package,
            when ``uv build`` exits non-zero, when it writes no wheel,
            and when it writes a wheel tagged for a platform.
            Python's build ships a pure wheel, tagged ``none-any``; a
            platform tag means compiled code built for this machine
            alone, and a package with compiled code lists the extension
            that builds a wheel for each platform.
    """
    from livery.workshop_sdk import read_package_contract

    if "wheels" in read_package_contract(package):
        fail(
            f"{package.name}: [wheels] abi applies only to native extension"
            " wheel builders (such as nanobind or scikit-build-core), not"
            " pure-Python packages"
        )
    dist = package.directory / "dist"
    shutil.rmtree(dist, ignore_errors=True)
    env = dict(os.environ)
    if epoch:
        env["SOURCE_DATE_EPOCH"] = str(epoch)
    # The wheel embeds the docs copied whole from packages/<name>/docs
    # for this build, so it never carries docs older than its tree.
    with module_docs(package):
        result = tools.uv.opts(
            cwd=package.directory, nofail=True, recorded=False, env=env
        )("build", "--out-dir", str(dist))
    if result.code != 0:
        fail(
            f"uv build ({package.name}) exited {result.code}:\n"
            f"{result.stdout}{result.stderr}"
        )
    wheels = sorted(dist.glob("*.whl"))
    if not wheels:
        fail(f"{package.name}: the build produced no wheel in {dist}")
    tagged = [wheel.name for wheel in wheels if not wheel.name.endswith(PURE_TAG)]
    if tagged:
        fail(
            f"{package.name}: the build produced a wheel tagged for a platform,"
            f" {', '.join(tagged)}; python's build ships a pure wheel, tagged"
            " none-any, so a package with compiled code lists the extension that"
            " builds its platform wheels"
        )
    return dist


def publish_to_releases(package: Package, root: Path, *, version: str) -> bool:
    """Attach ``dist/*`` and a sealed release manifest to *package*'s forge release."""
    from livery.workshop_sdk import upload_release_assets

    dists = sorted(
        path
        for path in (package.directory / "dist").iterdir()
        if path.is_file() and not path.name.startswith(".")
    )
    if not dists:
        fail(f"{package.name}: no distributions under {package.directory / 'dist'}")
    return upload_release_assets(root, package=package, version=version, files=dists)


def restore_from_releases(
    root: Path, name: str, version: str, *, dest: Path
) -> tuple[Path, ...]:
    """Download and verify *name* at *version* from a python release store into *dest*.

    The verified files land directly in *dest* so callers can install them with
    ``uv pip install --find-links <dest> <name>==<version>`` without an HTTP index.
    """
    from livery.workshop_sdk import restore_release_assets

    return restore_release_assets(
        root,
        kind="python",
        package_name=name,
        version=version,
        dest=dest,
    )


def publish_artifact(
    package: Package, root: Path, *, version: str, target: RegistryTarget
) -> bool:
    """Upload ``dist/*`` to *target* (HTTP index or forge releases store)."""
    if target.read_only:
        return False
    if target.releases:
        return publish_to_releases(package, root, version=version)
    if target.oidc:
        return publish_wheels(
            package,
            index_url=target.publish_url,
            token=target.token,
            oidc=True,
        )
    return publish_wheels(
        package,
        index_url=target.publish_url,
        token=target.token,
    )


def publish_wheels(
    package: Package,
    *,
    index_url: str = "",
    token: str = "",
    oidc: bool = False,
) -> bool:
    """Upload ``dist/*``; False when everything was already published.

    ``uv publish``, with the already-published duplicate the one
    tolerated failure: a re-run must walk past what an earlier
    attempt landed. Anything else, a rejected credential, an
    unreachable index, surfaces verbatim.

    The upload address is required: without ``--publish-url`` uv
    silently defaults to PyPI, and an undeclared endpoint must
    refuse rather than surprise. A deliberate PyPI publish arrives
    here as the ecosystem rung's explicit URL.
    """
    if not index_url:
        fail(
            f"{package.name}: no publish address given, and an upload"
            " endpoint is never defaulted (uv's silent default is"
            " PyPI). Declare [[registries.python]] publish in"
            " workshop.toml, or set PYTHON_PUBLISH_INDEX."
        )
    command = ["publish", "--publish-url", index_url]
    if oidc and not token:
        command += ["--trusted-publishing", "always"]
    if token:
        # A Secret, so a profile trace and every other place the
        # command line is shown carry *** in its place and uv alone
        # receives the value; recorded=False keeps the call out of
        # receipts, --json, and recordings as well.
        command += ["--token", footman.Secret(token)]
    command += [
        str(path)
        for path in sorted((package.directory / "dist").iterdir())
        if path.is_file() and not path.name.startswith(".")
    ]
    # CI renders UV_PUBLISH_* from secrets that may be absent, and an
    # absent secret arrives as an empty string. uv treats a set but
    # empty credential variable as present rather than absent, skipping
    # trusted publishing or failing auth. When an explicit --token is
    # passed, also drop UV_PUBLISH_USERNAME/PASSWORD because uv refuses
    # combining --token with username/password.
    auth_vars = ("UV_PUBLISH_TOKEN", "UV_PUBLISH_USERNAME", "UV_PUBLISH_PASSWORD")
    env = {
        k: v
        for k, v in os.environ.items()
        if (k not in auth_vars or v)
        and not (token and k in ("UV_PUBLISH_USERNAME", "UV_PUBLISH_PASSWORD"))
    }
    result = tools.uv.opts(cwd=package.directory, nofail=True, recorded=False, env=env)(
        *command
    )
    if result.code == 0:
        return True
    output = f"{result.stdout}{result.stderr}"
    if _is_duplicate(output):
        print(f"  {package.name}: already published; walking past")
        return False
    fail(f"uv publish ({package.name}) exited {result.code}:\n{output}")


#: How each index refuses a file it already serves. Gitea and PyPI
#: say the version already exists, twine-style indexes say duplicate,
#: GitLab's package registry says the file name is taken.
_DUPLICATE_PHRASES = ("already exists", "duplicate", "file name has already been taken")


def _is_duplicate(output: str) -> bool:
    """Whether *output*, an upload's refusal, means the file is already served."""
    lowered = output.lower()
    return any(phrase in lowered for phrase in _DUPLICATE_PHRASES)


def _index_args(root: Path) -> tuple[str, ...]:
    """The repo's ``[[tool.uv.index]]`` entries as install flags.

    The isolated venv is bare and reads no project config, so without
    this it resolves only from PyPI plus the local wheels, and a
    custom index's already-published packages cannot resolve the way
    a real consumer's do.
    """
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return ()
    indexes = read_toml_file(pyproject, "tool.uv.index", default=[])
    args: list[str] = []
    for entry in (indexes if isinstance(indexes, list) else []) or []:
        url = str(entry.get("url") or "")
        if not url:
            continue
        name = str(entry.get("name") or "").strip()
        value = f"{name}={url}" if name else url
        args.append("--default-index" if entry.get("default") else "--index")
        args.append(value)
    return tuple(args)


def _exported(root: Path, pins: Path, *selection: str) -> Path | None:
    """The workspace lock's *selection* as exact pins in *pins*; None without a lock.

    ``uv export`` reads the lock offline. Workspace members are left
    out: they export as workspace-relative paths a scratch venv cannot
    resolve, and the leg installs the built wheel and finds a sibling's
    in the co-released set's ``dist/`` directories alone. A workspace
    without a lock (a bare rig, a consumer checkout) answers None.
    """
    result = tools.uv.opts(cwd=root, nofail=True, recorded=False)(
        "export",
        "--format",
        "requirements-txt",
        *selection,
        "--no-emit-workspace",
        "--no-hashes",
        "-o",
        str(pins),
    )
    if result.code != 0 or not pins.is_file():
        return None
    # A path-sourced entry (a checkout standing in for a wheel)
    # exports as a local reference the scratch venv can neither
    # reach nor parse; the pins we want are the index-resolvable
    # lines, so the local ones are dropped.
    lines = [
        line
        for line in pins.read_text("utf-8").splitlines()
        if "file://" not in line and not line.startswith(("-e ", "./", "/"))
    ]
    pins.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return pins


def _dev_pins(root: Path, scratch: Path) -> Path | None:
    """The lock's dev-group resolution as exact pins; None without one.

    The isolated venv's toolchain arrives at the versions the gate
    itself tested with. Workspace members stay out: the leg already
    installed the built wheel at its resolution, and reinstalling them
    would clobber the starved resolution the movement guard protects.
    A workspace without a lock or a dev group answers None and the leg
    falls back to a bare pytest install.
    """
    return _exported(
        root, scratch / "dev-pins.txt", "--only-group", "dev", "--no-emit-project"
    )


def _lock_pins(root: Path, scratch: Path) -> Path | None:
    """Every version the workspace lock pins, as it stands; None without a lock.

    The head leg's constraints: every package, group and extra the
    lock resolves, read with ``--frozen``, so the export never locks
    again and the leg installs at the pins the gate tested.
    """
    return _exported(
        root,
        scratch / "lock-pins.txt",
        "--frozen",
        "--all-packages",
        "--all-groups",
        "--all-extras",
    )


def _pins_without(pins: Path, resolved: dict[str, str]) -> Path:
    """Rewrite *pins* without the distributions the leg already resolved.

    The dev group's export carries every member's dependencies at the
    locked version; installed over a leg, those would move the floor
    or the latest the leg resolved and the two legs would prove one
    set. The toolchain the tests need is what remains: pytest, its
    plugins, and whatever else the leg did not resolve, each pinned
    from the lock. The movement guard stays behind this as the
    backstop for a tool that genuinely shares a dependency with the
    member and needs another version of it.
    """
    taken = {name.lower().replace("_", "-") for name in resolved}
    kept: list[str] = []
    for line in pins.read_text("utf-8").splitlines():
        head = line.strip().split(";", 1)[0]
        name = re.split(r"[\s=<>!~\[]", head, maxsplit=1)[0].lower().replace("_", "-")
        if name and name in taken:
            continue
        kept.append(line)
    pins.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return pins


def _direct_requirements(package: Package) -> tuple[str, ...]:
    """The requirement strings *package*'s ``[project]`` declares.

    The isolated install lists them explicitly beside the wheel: to
    the resolver a wheel file's own dependencies are transitive, so
    ``--resolution=lowest-direct`` would leave them at highest and
    the floor leg would starve nothing. Named on the command line
    they are direct, and the starvation lands where the leg aims it.
    """
    pyproject = package.directory / "pyproject.toml"
    if not pyproject.is_file():
        return ()
    deps = read_toml_file(pyproject, "project.dependencies", default=[])
    return tuple(
        str(requirement)
        for requirement in (deps if isinstance(deps, list) else []) or []
    )


def _norm_dist(name: str) -> str:
    """Normalize a distribution name to lowercase-hyphen form."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _extract_pep508_floor(requirement: str) -> tuple[str, str]:
    """Return ``(normalized_dist_name, semver_floor)`` from a PEP 508 string."""
    raw = requirement.split(";", 1)[0].strip()
    name = _named(raw)
    rest = raw[len(name) :].strip()
    if rest.startswith("["):
        end_bracket = rest.find("]")
        rest = rest[end_bracket + 1 :].strip() if end_bracket != -1 else ""
    floor = ""
    match = re.search(r"(?:>=|==|~=)\s*(\d+(?:\.\d+)*)", rest)
    if match:
        floor = match.group(1)
    return _norm_dist(name), floor


def _python_entry_point_groups(package: Package) -> dict[str, tuple[str, ...]]:
    """Map plugin entry-point group names to distinct submodule dotted names."""
    pyproject = package.directory / "pyproject.toml"
    if not pyproject.is_file():
        return {}
    try:
        ep_groups = read_toml_file(pyproject, "project.entry-points", default={})
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return {}
    if not isinstance(ep_groups, dict):
        return {}
    roots = set(module_roots(package))
    found: dict[str, tuple[str, ...]] = {}
    for group_name, entries in ep_groups.items():
        if not isinstance(entries, dict):
            continue
        mods: list[str] = []
        for target in entries.values():
            mod = str(target).partition(":")[0].strip()
            if not mod or mod in roots:
                continue
            if mod not in mods:
                mods.append(mod)
        if mods:
            found[str(group_name)] = tuple(mods)
    return found


def manifest_edges(package: Package) -> tuple[ManifestEdge, ...]:
    """Extract sibling dependency edges from *package*'s ``pyproject.toml``."""
    from livery.workshop_sdk import ManifestEdge, holds_runtime_language, raw_packages

    data = _read_manifest_data(package)
    if not data:
        return ()

    try:
        siblings = raw_packages(package.root)
    except ValueError:
        return ()
    by_norm = {
        _norm_dist(sib.name): sib
        for sib in siblings
        if sib.path != package.path
        and holds_runtime_language(sib)
        and not sib.use_release
    }

    edges: list[ManifestEdge] = []
    seen: set[tuple[str, str, str, str]] = set()

    def _emit(req: object, kind: str, source_subtarget: str = "") -> None:
        if not isinstance(req, str):
            return
        dist_norm, floor = _extract_pep508_floor(req)
        sib = by_norm.get(dist_norm)
        if sib is None:
            return
        key = (sib.path, kind, floor, source_subtarget)
        if key not in seen:
            seen.add(key)
            edges.append(
                ManifestEdge(
                    target=sib.path,
                    kind=kind,
                    floor=floor,
                    source_subtarget=source_subtarget,
                )
            )

    build_sys = data.get("build-system")
    if isinstance(build_sys, Mapping):
        for req in build_sys.get("requires") or []:
            _emit(req, "build")

    project = data.get("project")
    if isinstance(project, Mapping):
        for req in project.get("dependencies") or []:
            _emit(req, "runtime")
        extras = project.get("optional-dependencies")
        if isinstance(extras, Mapping):
            for extra_name, reqs in extras.items():
                if not isinstance(reqs, list):
                    continue
                kind = (
                    TEST_EXTRA
                    if str(extra_name) == TEST_EXTRA
                    else f"extra:{extra_name}"
                )
                for req in reqs:
                    _emit(req, kind)

    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, Mapping):
        for reqs in dep_groups.values():
            if not isinstance(reqs, list):
                continue
            for req in reqs:
                _emit(req, TEST_EXTRA)

    # Autodetect plugin sub-target edges on footman host.
    if _norm_dist(package.name) != _norm_dist(RUNNER_DISTRIBUTION):
        runner_sib = by_norm.get(_norm_dist(RUNNER_DISTRIBUTION))
        if runner_sib is not None:
            ep_groups = _python_entry_point_groups(package)
            for group_name in ("footman.tasks", "footman.builtin"):
                if group_name in ep_groups:
                    edges.append(
                        ManifestEdge(
                            target=runner_sib.path,
                            kind="runtime",
                            floor="",
                            source_subtarget=f"plugin:{group_name}",
                        )
                    )
    return tuple(edges)


def subtargets(package: Package) -> tuple[SubTarget, ...]:
    """Autodetect plugin sub-targets from ``[project.entry-points]``."""
    from livery.workshop_sdk import (
        ManifestEdge,
        PartRule,
        SubTarget,
        holds_runtime_language,
        raw_packages,
    )

    if _norm_dist(package.name) == _norm_dist(RUNNER_DISTRIBUTION):
        return ()
    ep_groups = _python_entry_point_groups(package)
    runner_sib = None
    if (package.root / "workshop.toml").is_file():
        runner_sib = next(
            (
                sib
                for sib in raw_packages(package.root)
                if sib.path != package.path
                and holds_runtime_language(sib)
                and _norm_dist(sib.name) == _norm_dist(RUNNER_DISTRIBUTION)
            ),
            None,
        )
    found: list[SubTarget] = []
    for idx, group_name in enumerate(("footman.tasks", "footman.builtin")):
        mods = ep_groups.get(group_name)
        if not mods:
            continue
        patterns: list[str] = []
        for mod in mods:
            rel_base = "/".join(mod.split("."))
            patterns.append(f"src/{rel_base}.py")
            patterns.append(f"src/{rel_base}/**")
        sub_edges: list[ManifestEdge] = [
            ManifestEdge(target=package.path, kind="runtime")
        ]
        if runner_sib is not None:
            sub_edges.append(ManifestEdge(target=runner_sib.path, kind="runtime"))
        found.append(
            SubTarget(
                name=f"plugin:{group_name}",
                directory="",
                part_rules=(
                    PartRule(
                        part="source",
                        patterns=tuple(patterns),
                        precedence=20 - idx,
                    ),
                ),
                edges=tuple(sub_edges),
            )
        )
    return tuple(found)


def part_rules(package: Package) -> tuple[PartRule, ...]:
    """Autodetect ``test-harness`` file ownership from ``pytest11`` entry points."""
    from livery.workshop_sdk import PartRule

    ep_groups = _python_entry_point_groups(package)
    patterns: list[str] = []
    for group_name in ("pytest11", "footman.test_guards", "livery.test_harness"):
        for mod in ep_groups.get(group_name, ()):
            rel_base = "/".join(mod.split("."))
            patterns.append(f"src/{rel_base}.py")
            patterns.append(f"src/{rel_base}/**")
    if not patterns:
        return ()
    return (
        PartRule(
            part="test-harness",
            patterns=tuple(dict.fromkeys(patterns)),
            precedence=25,
        ),
    )


def _pyproject_sibling_deps(
    root: Path,
    package_dir: Path,
    by_norm: Mapping[str, Path],
    *,
    include_test: bool,
) -> list[Path]:
    """Resolve sibling package dirs referenced by *package_dir*'s pyproject."""
    pyproject = package_dir / "pyproject.toml"
    if not pyproject.is_file():
        return []
    try:
        data = open_toml(pyproject)
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return []
    reqs: list[object] = []
    build_sys = data.get("build-system")
    if isinstance(build_sys, Mapping):
        reqs.extend(build_sys.get("requires") or [])
    project = data.get("project")
    if isinstance(project, Mapping):
        reqs.extend(project.get("dependencies") or [])
        if include_test:
            extras = project.get("optional-dependencies")
            if isinstance(extras, Mapping):
                reqs.extend(extras.get(TEST_EXTRA) or [])
    found: list[Path] = []
    for req in reqs:
        if not isinstance(req, str):
            continue
        dist_norm, _floor = _extract_pep508_floor(req)
        dep_dir = by_norm.get(dist_norm)
        if dep_dir is not None and dep_dir != package_dir:
            found.append(dep_dir)
    return found


def dependency_test_dirs(root: Path, package_dir: Path) -> tuple[Path, ...]:
    """Return existing ``tests/`` directories for *package_dir* and its dependencies.

    Mirrors ``livery.extensions.pytest._layout`` when running isolated wheel
    or post-release verification legs in plain environments without the
    workspace's pytest layout plugin installed. Resolves both ``workshop.toml``
    ``[[depends]]`` and ``pyproject.toml`` sibling requirements (with ``test``
    extra followed 1 hop from the lead package).
    """
    from livery.workshop_sdk import package_directories

    resolved_root = root.resolve()
    lead = package_dir.resolve()
    by_norm: dict[str, Path] = {}
    for pkg_dir in package_directories(resolved_root):
        wt = pkg_dir / "workshop.toml"
        pkg_name = ""
        if wt.is_file():
            try:
                raw_name = read_toml_file(wt, "name")
            except (OSError, TOMLDecodeError, UnicodeDecodeError):
                raw_name = None
            if isinstance(raw_name, str) and raw_name:
                pkg_name = raw_name
        if not pkg_name:
            py = pkg_dir / "pyproject.toml"
            if py.is_file():
                try:
                    raw_py_name = read_toml_file(py, "project.name")
                except (OSError, TOMLDecodeError, UnicodeDecodeError):
                    raw_py_name = None
                if isinstance(raw_py_name, str) and raw_py_name:
                    pkg_name = raw_py_name
        if pkg_name:
            by_norm[_norm_dist(pkg_name)] = pkg_dir.resolve()
    seen: set[Path] = set()
    queue: list[tuple[Path, bool]] = [(lead, True)]
    while queue:
        current, is_seed = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        contract_file = current / "workshop.toml"
        if contract_file.is_file():
            try:
                depends = read_toml_file(contract_file, "depends")
            except (OSError, TOMLDecodeError, UnicodeDecodeError):
                depends = None
            if isinstance(depends, list):
                for edge in depends:
                    if not isinstance(edge, dict):
                        continue
                    dep_rel = edge.get("path")
                    if not isinstance(dep_rel, str) or not dep_rel:
                        continue
                    dep_dir = (resolved_root / dep_rel).resolve()
                    if dep_dir.is_dir() and dep_dir not in seen:
                        queue.append((dep_dir, False))
        for dep_dir in _pyproject_sibling_deps(
            resolved_root, current, by_norm, include_test=is_seed
        ):
            if dep_dir.is_dir() and dep_dir not in seen:
                queue.append((dep_dir, False))

    ordered: list[Path] = []
    if (lead / "tests").is_dir():
        ordered.append(lead / "tests")
    for member in sorted(seen, key=lambda path: path.as_posix()):
        tests_dir = member / "tests"
        if member != lead and tests_dir.is_dir():
            ordered.append(tests_dir)
    root_tests = resolved_root / "tests"
    if root_tests.is_dir() and root_tests not in ordered:
        ordered.append(root_tests)
    return tuple(ordered)


def _leg_env(
    root: Path, venv: Path, *, package: Package | None = None
) -> dict[str, str]:
    """The isolated leg's process environment, scrubbed of the workspace.

    The leg's own venv leads PATH and the workspace venv's entries
    drop out, so a tool probe answers for what the leg installed
    rather than what the workspace happens to carry (a click tool
    found on the workspace PATH but absent from the leg's python
    extracts a different spec). VIRTUAL_ENV points at the leg, and
    the ambient coverage variables go, as every read of measured data
    scrubs them: a metered gate must not re-point the leg's children.
    """
    workspace_venv = str(root / ".venv")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COVERAGE_", "COV_CORE_"))
    }
    kept = [
        entry
        for entry in env.get("PATH", "").split(os.pathsep)
        if entry
        and entry != workspace_venv
        and not entry.startswith(workspace_venv + os.sep)
    ]
    from livery.workshop_sdk import scripts_dir

    env["PATH"] = os.pathsep.join([str(scripts_dir(venv)), *kept])
    env["VIRTUAL_ENV"] = str(venv)
    # Admit pytest runs inside isolated proof legs when the package under
    # proof installs the pytest extension's guard plugin.
    env["LIVERY_PYTEST"] = "1"
    if package is not None:
        test_dirs = [
            str(path) for path in dependency_test_dirs(root, package.directory)
        ]
        if test_dirs:
            prior = [
                item for item in env.get("PYTHONPATH", "").split(os.pathsep) if item
            ]
            env["PYTHONPATH"] = os.pathsep.join([*test_dirs, *prior])
    return env


def _install_target(package: Package, wheel: Path) -> str:
    """The leg's install spelling for the wheel under test.

    A package may declare a ``test`` extra naming what its suite needs
    beyond its runtime dependencies (an optional host it drives, the
    editor-intelligence libraries a doc probe imports). The leg runs
    that suite, so it installs the wheel with the extra; without one
    the wheel installs plain.
    """
    pyproject = package.directory / "pyproject.toml"
    if pyproject.is_file():
        extras = (
            read_toml_file(pyproject, "project.optional-dependencies", default={}) or {}
        )
        if isinstance(extras, Mapping) and "test" in extras:
            return f"{package.name}[test] @ {wheel.resolve().as_uri()}"
    return str(wheel)


def _direct_versions(package: Package, resolved: dict[str, str]) -> dict[str, str]:
    """The resolved versions of *package*'s own direct dependencies."""
    import re

    names = []
    for requirement in _direct_requirements(package):
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
        if match:
            names.append(match.group(1).lower().replace("_", "-"))
    return {
        name: version
        for name, version in resolved.items()
        if name.lower().replace("_", "-") in names
    }


def _refresh_args(release_dirs: tuple[Path, ...]) -> list[str]:
    """The ``--refresh-package`` flags for every wheel in *release_dirs*.

    uv keys its wheel cache on the distribution's filename, and a
    co-released member rebuilt at the same version keeps the same
    filename: without a refresh the leg installs the first build the
    cache saw, and every later source fix tests as if it did nothing.
    One flag per distribution named by a wheel in the set's ``dist/``
    directories, sorted; empty without any.
    """
    names = {
        wheel.name.split("-", 1)[0].replace("_", "-").lower()
        for directory in release_dirs
        for wheel in directory.glob("*.whl")
    }
    return [f"--refresh-package={name}" for name in sorted(names)]


#: The resolutions the isolated test takes, each to uv's resolution
#: strategy and whether the workspace lock's pins constrain the install.
RESOLUTIONS: dict[str, tuple[str, bool]] = {
    "floor": ("lowest-direct", False),
    "latest": ("highest", False),
    "head": ("highest", True),
}


def isolated_test(
    package: Package, root: Path, *, release_dirs: tuple[Path, ...], resolution: str
) -> dict[str, str]:
    """Test *package*'s built wheel in a fresh venv at *resolution*; what it got.

    [livery.extensions.python.run_isolated_test][] runs it.
    """
    return run_isolated_test(
        package, root, release_dirs=release_dirs, resolution=resolution
    )


def verify(
    package: Package, *, tree: Path, version: str, python: str, index: str, extras: str
) -> int:
    """Install *package*'s released *version* alone and run its tests at *tree*.

    The exit code; [livery.extensions.python._verify.verify][] runs it.
    """
    from livery.extensions.python import _verify

    return _verify.verify(
        package, tree=tree, version=version, python=python, index=index, extras=extras
    )


def run_isolated_test(
    package: Package,
    root: Path,
    *,
    release_dirs: tuple[Path, ...] = (),
    resolution: str = "latest",
    wheels_dir: Path | None = None,
) -> dict[str, str]:
    """Install the built wheel into a fresh venv and test the installed copy.

    One leg of the release's isolated test, at *resolution*: ``floor``
    puts every direct dependency at its declared floor, so a floor
    lying about compatibility fails here; ``latest`` resolves the
    newest, the world a fresh consumer gets; ``head`` installs at the
    versions the workspace lock pins, read as it stands, and refuses
    in a workspace without a lock.

    ``--find-links`` is limited to *release_dirs*, the co-released
    set's ``dist/`` directories: a leftover wheel from a non-released
    package must never mask that the release needs an unpublished
    dependency version. Everything else resolves from the repo's
    configured indexes, like a real consumer.
    Each distribution those directories carry is refreshed in uv's
    cache, so a member rebuilt at the same version installs the wheel
    just built and never an earlier build of the same filename.

    The toolchain installs after the wheel, at the lock's dev-group
    pins where a lock exists (bare pytest otherwise), and a probe
    then re-reads the package's own direct dependencies: the second
    install is pip-shaped and moves versions without erroring, so a
    toolchain pin that overlaps a floored dependency would silently
    undo the starvation. Movement is a taught refusal.

    Args:
        package: The member whose wheel is installed and tested.
        root: The workspace root, whose lock and indexes the install
            reads.
        release_dirs: The co-released set's ``dist/`` directories, the
            only places a wheel resolves from beside the indexes.
        resolution: ``floor``, ``latest`` or ``head``.
        wheels_dir: Where the wheel to install is, for a leg that built
            one outside the collected ``dist/``; None takes the
            package's own ``dist/``.

    Returns:
        The resolved version per distribution, the report's raw
        material ("floor leg: livery-forge 0.1.0").

    Raises:
        Failed: when *resolution* is none of the three, when no wheel
            is there to install, when the head leg finds no lock, when
            an install fails, when the toolchain install moves a direct
            dependency the leg resolved, and when the tests fail.
    """
    if resolution not in RESOLUTIONS:
        fail(
            f"{package.name}: the isolated test resolves at"
            f" {', '.join(RESOLUTIONS)}, not {resolution!r}"
        )
    strategy, locked = RESOLUTIONS[resolution]

    # Sorted for determinism: with several wheels in dist a glob's
    # filesystem order once handed the leg a musllinux wheel the
    # venv could not install.
    built = wheels_dir if wheels_dir is not None else package.directory / "dist"
    wheels = sorted(built.glob("*.whl"))
    if not wheels:
        fail(f"{package.name}: no wheel in {built} to validate; build first")

    if all(wheel.name.endswith(PURE_TAG) for wheel in wheels):
        return _run_isolated_leg(
            package,
            root,
            wheel=wheels[0],
            interp=f"{sys.version_info.major}.{sys.version_info.minor}",
            release_dirs=release_dirs,
            resolution=resolution,
            strategy=strategy,
            locked=locked,
            check_native=False,
        )

    from livery.extensions.python import _wheels

    pairs = _wheels.match_wheel_interpreters(
        package, root, wheels, wheels_dir=wheels_dir
    )
    last_listing: dict[str, str] = {}
    for interp, wheel in pairs:
        print(f"  {package.name} {resolution} leg ({interp}): {wheel.name}")
        last_listing = _run_isolated_leg(
            package,
            root,
            wheel=wheel,
            interp=interp,
            release_dirs=release_dirs,
            resolution=resolution,
            strategy=strategy,
            locked=locked,
            check_native=True,
        )
    return last_listing


def _run_isolated_leg(
    package: Package,
    root: Path,
    *,
    wheel: Path,
    interp: str,
    release_dirs: tuple[Path, ...],
    resolution: str,
    strategy: str,
    locked: bool,
    check_native: bool,
) -> dict[str, str]:
    """Install *wheel* into a fresh *interp* venv and execute isolated validation."""
    import json
    import tempfile

    from livery.extensions.python import _wheels

    with tempfile.TemporaryDirectory() as scratch:
        from livery.workshop_sdk import venv_python

        venv = Path(scratch) / "venv"
        python = venv_python(venv)

        def _run_install(*args: str) -> None:
            result = tools.uv.opts(cwd=scratch, nofail=True, recorded=False)(*args)
            if result.code != 0:
                fail(
                    f"{package.name} isolated install ({resolution}) exited"
                    f" {result.code}:\n{result.stdout}{result.stderr}"
                )

        def _listing() -> dict[str, str]:
            listing = tools.uv.opts(cwd=scratch, nofail=True, recorded=False)(
                "pip", "list", "--python", str(python), "--format", "json"
            )
            versions: dict[str, str] = {}
            if listing.code == 0:
                for row in json.loads(listing.stdout or "[]"):
                    versions[str(row.get("name", ""))] = str(row.get("version", ""))
            return versions

        constraints: tuple[str, ...] = ()
        if locked:
            pins = _lock_pins(root, Path(scratch))
            if pins is None:
                fail(
                    f"{package.name}: the head leg installs at the versions the"
                    f" workspace lock pins, and uv export read no lock in {root};"
                    " lock the workspace, or list floor or latest in"
                    " [release] prove"
                )
            constraints = ("--constraint", str(pins))
        # The leg's own interpreter version, explicitly: bare `uv
        # venv` takes uv's default python, and a platform wheel
        # built for the running interpreter (cp311) cannot install
        # into a venv of another (cp314). Pure wheels never noticed.
        _run_install(
            "venv",
            "--python",
            interp,
            str(venv),
        )
        _run_install(
            "pip",
            "install",
            "--python",
            str(python),
            f"--resolution={strategy}",
            *[f"--find-links={d}" for d in release_dirs],
            *_refresh_args(release_dirs),
            *_index_args(root),
            *constraints,
            _install_target(package, wheel),
            # The declared dependencies ride the command line so
            # the resolution strategy treats them as direct; see
            # _direct_requirements.
            *_direct_requirements(package),
        )
        resolved = _listing()
        before = _direct_versions(package, resolved)
        # The toolchain never rides the starved install: lowest-direct
        # aimed at it once dragged pytest back a decade. Locked pins
        # where the workspace has them, minus what the leg resolved,
        # so the leg keeps its floor or its latest; pytest is a no-op
        # re-request when the pins already hold it.
        # The toolchain resolves from the same indexes as the wheel:
        # the lock's pins name whatever versions the workspace's own
        # index serves, and a bare-PyPI install cannot see those.
        pins = _dev_pins(root, Path(scratch))
        if pins is not None:
            pins = _pins_without(pins, resolved)
            _run_install(
                "pip",
                "install",
                "--python",
                str(python),
                *_index_args(root),
                "-r",
                str(pins),
            )
        _run_install(
            "pip", "install", "--python", str(python), *_index_args(root), "pytest"
        )
        after = _direct_versions(package, _listing())
        moved = {
            name: (before[name], version)
            for name, version in after.items()
            if name in before and before[name] != version
        }
        if moved:
            listed = ", ".join(
                f"{name} {was} -> {now}" for name, (was, now) in sorted(moved.items())
            )
            fail(
                f"{package.name}: the toolchain install moved direct"
                f" dependencies the {resolution} leg had resolved: {listed}."
                " The starvation must stay honest: a toolchain tool needs"
                " another version of a dependency the member declares, so"
                " pin that tool where the two agree, or widen the member's"
                " floor."
            )
        leg_env = _leg_env(root, venv, package=package)
        if check_native and interp.endswith("t"):
            _wheels.verify_free_threaded_import(
                python,
                public_modules(package),
                dist_name=package.name,
                cwd=Path(scratch),
                env=leg_env,
            )
        tests = package.directory / "tests"
        if tests.is_dir():
            ignores, any_kept = _routed_test_ignores(root, package)
            if any_kept:
                result = footman.run(
                    [
                        str(python),
                        "-m",
                        "pytest",
                        str(tests),
                        *ignores,
                        "-q",
                        "-m",
                        ISOLATED_TEST_MARKER,
                        "-p",
                        "no:cacheprovider",
                        # pytest derives its rootdir from the test paths and
                        # finds the workspace's configuration, whose addopts
                        # would hand the leg xdist workers and coverage flags;
                        # the leg is serial and unmetered by design.
                        "-o",
                        "addopts=",
                    ],
                    cwd=scratch,
                    env=leg_env,
                    nofail=True,
                    recorded=False,
                )
                if result.code != 0:
                    fail(
                        f"{package.name} isolated tests ({resolution}) failed:\n"
                        f"{result.stdout[-4000:]}{result.stderr[-2000:]}"
                    )
        if check_native and _wheels.stubtest_modules(package):
            _wheels.verify_native_stubs(
                package,
                root,
                python_executable=python,
                cwd=Path(scratch),
                env=leg_env,
                install_mypy=True,
            )
        return _listing()


def _routed_test_ignores(root: Path, package: Package) -> tuple[list[str], bool]:
    """Return ``(ignore_args, any_kept)`` for *package*'s ``tests/`` routes."""
    tests = package.directory / "tests"
    if not package.test_routes or not tests.is_dir():
        return [], True
    from livery.workshop_sdk import ci_run, filter_test_files_for_leg

    candidates = tuple(
        sorted(
            {
                path.relative_to(root).as_posix()
                for pattern in ("test_*.py", "*_test.py")
                for path in tests.rglob(pattern)
                if path.is_file()
            }
        )
    )
    if not candidates:
        return [], True
    kept, skipped = filter_test_files_for_leg(root, package, candidates, run=ci_run())
    return [f"--ignore={root / rel}" for rel in skipped], bool(kept)
