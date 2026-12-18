"""Phase D3 contract tests: Footman refuses task options shadowing run-mode globals."""

from __future__ import annotations

from typing import Annotated

import pytest

from livery.footman import Arg, Group, ask
from livery.footman._registry import RegistrationError


@pytest.mark.parametrize(
    "param_name",
    [
        "dry_run",
        "yes",
        "no_input",
        "keep_going",
        "fail_fast",
        "quiet",
        "verbose",
        "sequential",
        "jobs",
        "plan",
        "json",
    ],
)
def test_task_option_shadowing_run_mode_global_raises_registration_error(
    param_name: str,
) -> None:
    reg = Group("root")
    ns: dict[str, object] = {}
    exec(f"def bad({param_name}: bool = False) -> None:\n    pass\n", ns)
    fn = ns["bad"]
    assert callable(fn)
    with pytest.raises(RegistrationError, match="shadows a footman run-mode global"):
        reg.task(fn)
    assert "bad" not in reg.tasks

    # Also refused on @group.default.
    sub = reg.group("sub")
    with pytest.raises(RegistrationError, match="shadows a footman run-mode global"):
        sub.default(fn)
    assert "default" not in sub.tasks


def test_keyword_only_and_required_bool_shadowing_options_are_refused() -> None:
    reg = Group("root")

    with pytest.raises(RegistrationError, match="--dry-run"):

        @reg.task
        def kw_only(*, dry_run: bool) -> None:
            pass

    with pytest.raises(RegistrationError, match="--yes"):

        @reg.task
        def req_bool(yes: bool) -> None:
            pass

    with pytest.raises(RegistrationError, match="--json"):

        @reg.task
        def asked_opt(json: Annotated[str, ask()]) -> None:
            pass


def test_domain_names_and_positionals_remain_legal() -> None:
    reg = Group("root")

    @reg.task
    def clean(all: bool = False, version: str = "", config: str = "") -> None:
        pass

    @reg.task
    def show(plan: str, *jobs: str) -> None:
        pass

    @reg.task
    def inspect_plan(plan: Annotated[Arg[str], ...] = "") -> None:
        pass

    assert set(reg.tasks) == {"clean", "show", "inspect-plan"}
