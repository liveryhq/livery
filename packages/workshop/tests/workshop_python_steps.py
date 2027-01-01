"""A python formatter, linter, type checker and test runner for the gate's tests.

The base registers no python formatter, linter, type checker or test
runner: listed extensions do (ruff, the type checkers and pytest, in
this repository). The gate's tests need such steps to walk, scope,
order and claim, so `python_steps` registers four with ruff's, mypy's
and pytest's shapes under the extension ``fake``, after the base's
steps as a mount would, and puts the registry back after the test; a
test module imports `python_steps_fixture` and names ``python_steps``
as a parameter. Each body calls this module's `run_format`, `run_lint`,
`run_typecheck` or `run_test`, which a test replaces to watch them.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from livery.workshop import _categories
from livery.workshop._categories import (
    SOURCE,
    TEST,
    TEST_SUPPORT,
    CategoryRule,
)
from livery.workshop._influence import InputEntry, Inputs
from livery.workshop._invoke import run_batched
from livery.workshop._packages import Package
from livery.workshop._phases import PhaseContext
from livery.workshop._shard import ONE, Shard
from livery.workshop._steps import (
    PACKAGES,
    PATHS,
    UNIT,
    Option,
    StepRecord,
    register_step,
    restore,
    scoped_packages,
    scoped_paths,
    scoped_suite,
    snapshot,
)

#: The suffixes the pair reads.
SUFFIXES = (".py", ".pyi")


def run_format(*, check: bool, safe_fix: bool = False, paths: tuple[str, ...]) -> None:
    """The formatter's call; a test replaces it to watch the calls."""
    del check, safe_fix, paths


def run_lint(*, fix: bool, safe_fix: bool = False, paths: tuple[str, ...]) -> None:
    """The linter's call; a test replaces it to watch the calls."""
    del fix, safe_fix, paths


def run_typecheck(*, paths: tuple[str, ...]) -> None:
    """The type checker's call; a test replaces it to watch the calls."""
    del paths


def run_test(
    *, packages: tuple[Package, ...], scoped: bool, trigger: str, shard: Shard = ONE
) -> None:
    """The test runner's call; a test replaces it to watch the calls."""
    del packages, scoped, trigger, shard


def _format_run(ctx: PhaseContext) -> None:
    run_batched(
        scoped_paths(ctx, "format.fake"),
        lambda batch: run_format(check=True, paths=batch),
    )


def _format_fix(ctx: PhaseContext) -> None:
    run_batched(
        scoped_paths(ctx, "format.fake"),
        lambda batch: run_format(check=False, safe_fix=ctx.safe, paths=batch),
    )


def _lint_run(ctx: PhaseContext) -> None:
    run_batched(
        scoped_paths(ctx, "lint.fake"),
        lambda batch: run_lint(fix=False, paths=batch),
    )


def _lint_fix(ctx: PhaseContext) -> None:
    run_batched(
        scoped_paths(ctx, "lint.fake"),
        lambda batch: run_lint(fix=not ctx.safe, safe_fix=ctx.safe, paths=batch),
    )


def _typecheck_run(ctx: PhaseContext) -> None:
    run_batched(
        scoped_paths(ctx, "typecheck.fake"),
        lambda batch: run_typecheck(paths=batch),
    )


def _test_run(ctx: PhaseContext) -> None:
    # The workspace's own tests ride every run that judges them, as
    # pytest's do.
    unit = scoped_suite(ctx, "test.fake")
    suites = scoped_packages(ctx, "test.fake") + ((unit,) if unit else ())
    if suites:
        run_test(
            packages=suites, scoped=ctx.scoped, trigger=ctx.trigger, shard=ctx.shard
        )


def records() -> tuple[StepRecord, ...]:
    """A formatter and a linter as ruff claims and judges, a type checker, tests."""
    extensions = ("python", "conan")
    example = ("D", "E", "I", "UP", "B", "SIM", "C4", "RUF", "F401", "F811", "F841")
    return (
        StepRecord(
            "fake",
            "format",
            _format_run,
            narrowing=PATHS,
            fix=_format_fix,
            extensions=extensions,
            tools=("fake",),
            extension="fake",
            inputs=Inputs(
                reads=tuple(
                    InputEntry(category=category, suffixes=SUFFIXES)
                    for category in ("source", "test", "test-support", "configuration")
                )
            ),
        ),
        StepRecord(
            "fake",
            "lint",
            _lint_run,
            narrowing=PATHS,
            fix=_lint_fix,
            extensions=extensions,
            tools=("fake",),
            extension="fake",
            inputs=Inputs(
                reads=(
                    InputEntry(category="source", suffixes=SUFFIXES),
                    InputEntry(category="test", ignore=("D1",), suffixes=SUFFIXES),
                    InputEntry(category="example", ignore=example, suffixes=SUFFIXES),
                    InputEntry(
                        category="test-support", ignore=("D1",), suffixes=SUFFIXES
                    ),
                    InputEntry(category="configuration", suffixes=SUFFIXES),
                )
            ),
        ),
        StepRecord(
            "fake",
            "typecheck",
            _typecheck_run,
            narrowing=PATHS,
            extensions=("python",),
            tools=("fake",),
            extension="fake",
            inputs=Inputs(
                reads=tuple(
                    InputEntry(category=category, suffixes=SUFFIXES)
                    for category in ("source", "test", "test-support")
                )
            ),
        ),
        StepRecord(
            "fake",
            "test",
            _test_run,
            scope=UNIT,
            units=lambda _suite: (),
            flags=("trigger",),
            narrowing=PACKAGES,
            extensions=("python",),
            tools=("fake",),
            extension="fake",
            inputs=Inputs(
                reads=(
                    InputEntry(category="test"),
                    InputEntry(category="test-support"),
                    InputEntry(category="source", suffixes=SUFFIXES),
                )
            ),
            options=(Option("parallel", "bool", True, "run the suite across cores"),),
        ),
    )


#: The category rules `livery-extensions-python` declares, used as a fallback
#: when `livery-workshop`'s isolated release suite runs without it installed.
_PYTHON_CATEGORIES: tuple[CategoryRule, ...] = tuple(
    CategoryRule("python", pattern, category, "python")
    for pattern, category in (
        ("tests/**/test_*.py", TEST),
        ("tests/**/*_test.py", TEST),
        ("tests/**", TEST_SUPPORT),
        ("src/**", SOURCE),
    )
)


@pytest.fixture(name="python_steps")
def python_steps_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[StepRecord, ...]]:
    """Register the four for the test; the registry is put back after it."""
    real_rules = _categories.extension_rules

    def _rules(extension: str) -> tuple[CategoryRule, ...]:
        found = real_rules(extension)
        if not found and extension == "python":
            return _PYTHON_CATEGORIES
        return found

    monkeypatch.setattr(_categories, "extension_rules", _rules)
    state = snapshot()
    pair = records()
    for record in pair:
        register_step(record)
    try:
        yield pair
    finally:
        restore(state)
