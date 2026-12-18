"""The distribution contract the workspace pins on this package.

The suite it joined already pins the public surface; this file pins
what the packaging must keep true.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any


def _pyproject() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    return tomllib.loads(path.read_text("utf-8"))


def test_zero_runtime_dependencies() -> None:
    # The completion hot path is stdlib-only, and the first runtime
    # dependency this ecosystem takes is reserved for strongroom.
    assert _pyproject()["project"]["dependencies"] == []


def test_the_console_scripts_are_this_packages() -> None:
    scripts = _pyproject()["project"]["scripts"]
    assert scripts == {
        "footman": "livery.footman:main",
        "fm": "livery.footman:main",
    }


def test_the_entry_names_keep_their_ecosystem_spelling() -> None:
    # Entry-point names are identities tasks files mount by; only the
    # targets moved under the livery namespace. The stock `new` builtin
    # is deliberately gone.
    points = _pyproject()["project"]["entry-points"]
    tasks = points["footman.tasks"]
    assert set(tasks) == {
        "footman.docs",
        "footman.env_files",
        "footman.self",
        "footman.janitor",
        "footman.doctor",
        "footman.profile",
        "livery.footman",
    }
    assert all(target.startswith("livery.footman") for target in tasks.values())
    assert "footman.new" not in tasks


def test_the_stock_builtins_are_self_janitor_and_doctor() -> None:
    import livery.footman as footman

    assert footman.BUILTIN == ("footman.self", "footman.janitor", "footman.doctor")


def test_the_surface_is_declared() -> None:
    import livery.footman as footman

    assert footman.__all__ == [
        "App",
        "Arg",
        "Argv",
        "AuditEntry",
        "Brand",
        "CommandView",
        "Context",
        "Effect",
        "Exists",
        "Failed",
        "FetchError",
        "Finding",
        "Forward",
        "GlobalOption",
        "Group",
        "Hidden",
        "Host",
        "Invocation",
        "IsDir",
        "IsFile",
        "Lane",
        "Many",
        "NoSplit",
        "Result",
        "ResultView",
        "RunFailed",
        "RunTimeout",
        "Runner",
        "Secret",
        "Section",
        "Stdin",
        "Stdout",
        "Stream",
        "TaskView",
        "Tasks",
        "TimedOut",
        "__version__",
        "alive",
        "ask",
        "attended",
        "bare",
        "between",
        "builtins",
        "cache_dir",
        "capture",
        "chdir",
        "check",
        "colored",
        "config_dir",
        "config_file",
        "config_section",
        "confirm",
        "console_lane",
        "current",
        "cwd",
        "cwd_lane",
        "data_dir",
        "default",
        "directory_variable",
        "dist",
        "doc",
        "docs",
        "docstrings",
        "dry_run",
        "env",
        "exists",
        "expose",
        "fail",
        "fetch",
        "forward",
        "given",
        "group",
        "handing_off",
        "hidden",
        "host",
        "include",
        "inherited",
        "installed_entry_points",
        "isdir",
        "isfile",
        "keep_going",
        "lane",
        "main",
        "mark",
        "markdown",
        "matching",
        "nosplit",
        "parallel",
        "passthrough",
        "plugin",
        "post_task",
        "post_tasks",
        "pre_bind",
        "pre_record",
        "pre_reexec",
        "pre_task",
        "pre_tasks",
        "profile",
        "prog",
        "progress",
        "project_builtins",
        "project_root",
        "prompt",
        "real_stderr",
        "recording",
        "refresh_completion",
        "requires",
        "requires_dep",
        "requires_env",
        "requires_tool",
        "rescan_entry_points",
        "root_group",
        "run",
        "scratch_dir",
        "section",
        "select",
        "stdin",
        "stdout",
        "step",
        "stream",
        "styled",
        "suggest",
        "task",
        "task_tree",
        "tasks_file_name",
        "testing",
        "track",
        "tty",
        "use_context",
        "user_tasks_file",
        "wants_color",
        "wrap_bind",
        "wrap_task",
    ]
