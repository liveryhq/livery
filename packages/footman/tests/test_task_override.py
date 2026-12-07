"""Task-level `@task(override=True)` composition and `inherited()` call-through."""

from __future__ import annotations

import importlib
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from livery.footman import _compose as compose
from livery.footman import _discover, _entries
from livery.footman import _registry as registry
from livery.footman._application import App
from livery.footman._registry import Group, RegistrationError
from livery.footman.testing import Runner


def _install_plugins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    modules: dict[str, str],
    *,
    as_builtins: bool = False,
) -> Path:
    """Write *modules* on `sys.path` and advertise them as `footman.tasks` entry points."""
    site = tmp_path / "site"
    site.mkdir(exist_ok=True)
    for mod_name, source in modules.items():
        (site / f"{mod_name}.py").write_text(textwrap.dedent(source), encoding="utf-8")
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(compose, "_module_trees", {})

    class FakeEP:
        def __init__(self, name: str, group: str) -> None:
            self.name = name
            self.value = name
            self.group = group
            self.dist = SimpleNamespace(
                name=name.replace("_", "-"), metadata=None, version="1.0"
            )

        def load(self) -> object:
            return importlib.import_module(self.name)

    groups = (
        (compose.ENTRY_POINT_GROUP, "footman.builtin")
        if as_builtins
        else (compose.ENTRY_POINT_GROUP,)
    )
    fakes = [FakeEP(name, grp) for name in modules for grp in groups]
    monkeypatch.setattr(_entries, "_SCAN", (*_entries.installed_entry_points(), *fakes))
    monkeypatch.setenv("FOOTMAN_CONFIG", str(tmp_path / "user.toml"))
    monkeypatch.setenv("FOOTMAN_CONFIG_DIR", str(tmp_path / "cfgdir"))
    monkeypatch.setenv("FOOTMAN_CACHE_DIR", str(tmp_path / "cache"))
    return site


def _make_project(
    tmp_path: Path, *, name: str = "proj", pyproject: str = "", tasks: str = ""
) -> Path:
    project = tmp_path / name
    project.mkdir(parents=True, exist_ok=True)
    (project / "pyproject.toml").write_text(
        pyproject or '[project]\nname = "demo"\n', encoding="utf-8"
    )
    if tasks:
        (project / "tasks.py").write_text(textwrap.dedent(tasks), encoding="utf-8")
    return project


# --- core replacement & call-through -----------------------------------------


def test_task_override_replaces_earlier_mounted_task_without_mount_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "base_kit": """
                from livery.footman import task

                @task
                def build(target: str = "all") -> str:
                    \"\"\"Base build.\"\"\"
                    print(f"base:{target}")
                    return f"base:{target}"

                @task
                def clean() -> None:
                    \"\"\"Base clean.\"\"\"
                    print("base:clean")
            """,
            "ext_kit": """
                from livery.footman import inherited, task

                @task(override=True)
                def build(target: str = "all", extra: bool = False) -> str:
                    \"\"\"Extended build.\"\"\"
                    print(f"ext-before:{target}")
                    prior = inherited()(target=target)
                    print(f"ext-after:{prior}:extra={extra}")
                    return f"{prior}+ext({extra})"
            """,
        },
    )
    project = _make_project(
        tmp_path,
        tasks="""
            from livery.footman import plugin

            plugin("base_kit")
            plugin("ext_kit")
        """,
    )
    result = Runner().invoke("build --target=web --extra", cwd=project)
    assert result.ok, result.stderr
    assert result.stdout.index("ext-before:web") < result.stdout.index("base:web")
    assert result.stdout.index("base:web") < result.stdout.index(
        "ext-after:base:web:extra=True"
    )
    assert result.results[0].returned == "base:web+ext(True)"

    # Non-overridden sibling task from base_kit survives untouched.
    clean = Runner().invoke("clean", cwd=project)
    assert clean.ok, clean.stderr
    assert "base:clean" in clean.stdout


def test_inherited_injects_context_for_replaced_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "ctx_base": """
                from livery.footman import Context, task

                @task
                def inspect_ctx(ctx: Context, tag: str = "v1") -> str:
                    \"\"\"Base task reading ctx.\"\"\"
                    return f"{ctx.task}:{tag}"
            """,
            "ctx_ext": """
                from livery.footman import inherited, task

                @task(override=True)
                def inspect_ctx(tag: str = "v1") -> str:
                    \"\"\"Override forwarding only task params.\"\"\"
                    return f"wrapped({inherited()(tag=tag)})"
            """,
        },
    )
    project = _make_project(
        tmp_path,
        tasks="""
            from livery.footman import plugin

            plugin("ctx_base")
            plugin("ctx_ext")
        """,
    )
    result = Runner().invoke("inspect-ctx --tag=v2", cwd=project)
    assert result.ok, result.stderr
    assert result.results[0].returned == "wrapped(inspect-ctx:v2)"


def test_chained_overrides_call_through_in_order_and_report_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "chain_base": """
                from livery.footman import task

                @task
                def check(mode: str = "fast") -> list[str]:
                    \"\"\"Base check.\"\"\"
                    print(f"A:{mode}")
                    return [f"A:{mode}"]
            """,
            "chain_a": """
                from livery.footman import inherited, task

                @task(override=True)
                def check(mode: str = "fast") -> list[str]:
                    \"\"\"Extension A check.\"\"\"
                    seen = inherited()(mode=mode)
                    print(f"B:{mode}")
                    return [*seen, f"B:{mode}"]
            """,
            "chain_b": """
                from livery.footman import inherited, task

                @task(override=True)
                def check(mode: str = "fast", strict: bool = False) -> list[str]:
                    \"\"\"Extension B check.\"\"\"
                    seen = inherited()(mode=mode)
                    print(f"C:{mode}:strict={strict}")
                    return [*seen, f"C:{mode}:{strict}"]
            """,
        },
    )
    project = _make_project(
        tmp_path,
        tasks="""
            from livery.footman import plugin

            plugin("chain_base")
            plugin("chain_a")
            plugin("chain_b")
        """,
    )
    result = Runner().invoke("check --mode=full --strict", cwd=project)
    assert result.ok, result.stderr
    assert result.stdout.index("A:full") < result.stdout.index("B:full")
    assert result.stdout.index("B:full") < result.stdout.index("C:full:strict=True")
    assert result.results[0].returned == ["A:full", "B:full", "C:full:True"]

    # --where lists all three layers in order, winner first.
    where = Runner().invoke("--where=check", cwd=project)
    assert where.ok, where.stderr
    lines = where.stdout.strip().splitlines()
    assert len(lines) == 3
    assert "chain_b.py" in lines[0] and "(shadowed)" not in lines[0]
    assert "chain_a.py" in lines[1] and "(shadowed)" in lines[1]
    assert "chain_base.py" in lines[2] and "(shadowed)" in lines[2]

    # --help shows the shadowed task and inherited() hint.
    helped = Runner().invoke("--help check", cwd=project)
    assert helped.ok, helped.stderr
    assert "shadows" in helped.stdout and "inherited() calls it" in helped.stdout
    assert "chain_a.py" in helped.stdout

    # TaskView exposes override flag and the full shadow chain.
    with registry.capture() as tree:
        compose.plugin("chain_base")
        compose.plugin("chain_a")
        compose.plugin("chain_b")
    view = registry.Tasks(tree)["check"]
    assert view.override is True
    assert view.shadowed is not None
    assert len(view.shadow_chain) == 3


def test_nested_group_task_and_default_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "grp_base": """
                from livery.footman import group

                docs = group("docs", help="Docs")

                @docs.task
                def build(strict: bool = False) -> str:
                    \"\"\"Base docs build.\"\"\"
                    return f"base-docs:{strict}"

                @docs.default
                def docs_default() -> str:
                    \"\"\"Base docs default.\"\"\"
                    return "base-default"
            """,
            "grp_ext": """
                from livery.footman import group, inherited

                docs = group("docs")

                @docs.task(override=True)
                def build(strict: bool = False) -> str:
                    \"\"\"Extended docs build.\"\"\"
                    return f"{inherited()(strict=strict)}+ext"

                @docs.default(override=True)
                def docs_default() -> str:
                    \"\"\"Extended docs default.\"\"\"
                    return f"{inherited()()}+ext"
            """,
        },
    )
    project = _make_project(
        tmp_path,
        tasks="""
            from livery.footman import plugin

            plugin("grp_base")
            plugin("grp_ext")
        """,
    )
    built = Runner().invoke("docs.build --strict", cwd=project)
    assert built.ok, built.stderr
    assert built.results[0].returned == "base-docs:True+ext"

    defaulted = Runner().invoke("docs", cwd=project)
    assert defaulted.ok, defaulted.stderr
    assert defaulted.results[0].returned == "base-default+ext"


# --- collision refusal & boundaries ------------------------------------------


def test_colliding_task_without_override_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "clash_a": """
                from livery.footman import task

                @task
                def build() -> None:
                    \"\"\"A's build.\"\"\"
            """,
            "clash_b": """
                from livery.footman import task

                @task
                def build() -> None:
                    \"\"\"B's build (no override=True).\"\"\"
            """,
        },
    )
    with registry.capture():
        compose.plugin("clash_a")
        with pytest.raises(RegistrationError) as excinfo:
            compose.plugin("clash_b")
    msg = str(excinfo.value)
    assert "'build' claimed by both" in msg
    assert "clash_a" in msg and "clash_b" in msg


def test_task_override_does_not_clobber_a_mounted_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "grp_owner": """
                from livery.footman import group

                lint = group("lint")

                @lint.task
                def ruff() -> None:
                    \"\"\"Ruff.\"\"\"
            """,
            "task_rival": """
                from livery.footman import task

                @task(override=True)
                def lint() -> None:
                    \"\"\"A task trying to clobber a group.\"\"\"
            """,
        },
    )
    with registry.capture():
        compose.plugin("grp_owner")
        with pytest.raises(RegistrationError, match="'lint' claimed by both"):
            compose.plugin("task_rival")


# --- workspace tasks.py precedence & project built-ins -----------------------


def test_workspace_tasks_wins_over_extension_overrides_in_project_builtins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "bi_base": """
                from livery.footman import task

                @task
                def ship() -> list[str]:
                    \"\"\"Base ship.\"\"\"
                    return ["base"]
            """,
            "bi_ext": """
                from livery.footman import inherited, task

                @task(override=True)
                def ship() -> list[str]:
                    \"\"\"Extension ship.\"\"\"
                    return [*inherited()(), "ext"]
            """,
        },
        as_builtins=True,
    )
    project = _make_project(
        tmp_path,
        pyproject="""
            [project]
            name = "demo"
            dependencies = ["bi-base", "bi-ext"]
        """,
        tasks="""
            from livery.footman import inherited, task

            @task
            def ship() -> list[str]:
                \"\"\"Workspace ship.\"\"\"
                return [*inherited()(), "workspace"]
        """,
    )
    app_runner = Runner(App(dist="footman", builtin=("footman.self",)))
    result = app_runner.invoke("ship", cwd=project)
    assert result.ok, result.stderr
    assert result.results[0].returned == ["base", "ext", "workspace"]


def test_workspace_tasks_wins_regardless_of_plugin_order_in_same_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "ord_base": """
                from livery.footman import task

                @task
                def deploy() -> list[str]:
                    \"\"\"Base deploy.\"\"\"
                    return ["base"]
            """,
            "ord_ext": """
                from livery.footman import inherited, task

                @task(override=True)
                def deploy() -> list[str]:
                    \"\"\"Ext deploy.\"\"\"
                    return [*inherited()(), "ext"]
            """,
        },
    )
    # Local definition AFTER plugins.
    proj_after = _make_project(
        tmp_path,
        name="proj_after",
        tasks="""
            from livery.footman import inherited, plugin, task

            plugin("ord_base")
            plugin("ord_ext")

            @task
            def deploy() -> list[str]:
                \"\"\"Workspace deploy.\"\"\"
                return [*inherited()(), "local"]
        """,
    )
    after = Runner().invoke("deploy", cwd=proj_after)
    assert after.ok, after.stderr
    assert after.results[0].returned == ["base", "ext", "local"]

    # Local definition BEFORE plugins — local still wins and shadows the same chain.
    proj_before = _make_project(
        tmp_path,
        name="proj_before",
        tasks="""
            from livery.footman import inherited, plugin, task

            @task
            def deploy() -> list[str]:
                \"\"\"Workspace deploy.\"\"\"
                return [*inherited()(), "local"]

            plugin("ord_base")
            plugin("ord_ext")
        """,
    )
    before = Runner().invoke("deploy", cwd=proj_before)
    assert before.ok, before.stderr
    assert before.results[0].returned == ["base", "ext", "local"]


# --- no-op override & in-process isolation -----------------------------------


def test_override_true_replaces_nothing_as_noop_and_inherited_teaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "solo_ext": """
                from livery.footman import inherited, task

                @task(override=True)
                def standalone(call_prev: bool = False) -> str:
                    \"\"\"Override that may mount standalone.\"\"\"
                    if call_prev:
                        inherited()()
                    return "solo"
            """,
        },
    )
    project = _make_project(
        tmp_path,
        tasks="""
            from livery.footman import plugin

            plugin("solo_ext")
        """,
    )
    ok = Runner().invoke("standalone", cwd=project)
    assert ok.ok, ok.stderr
    assert ok.results[0].returned == "solo"

    err = Runner().invoke("standalone --call-prev", cwd=project)
    assert not err.ok
    assert "does not shadow an inherited task" in err.stderr


def test_in_process_remounts_do_not_leak_shadow_links_or_form_cycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "iso_base": """
                from livery.footman import group, task

                @task
                def run_it() -> list[str]:
                    \"\"\"Base.\"\"\"
                    return ["base"]

                sub = group("sub")

                @sub.task
                def step() -> list[str]:
                    \"\"\"Base step.\"\"\"
                    return ["base-step"]
            """,
            "iso_a": """
                from livery.footman import group, inherited, task

                @task(override=True)
                def run_it() -> list[str]:
                    \"\"\"A.\"\"\"
                    return [*inherited()(), "a"]

                sub = group("sub")

                @sub.task(override=True)
                def step() -> list[str]:
                    \"\"\"A step.\"\"\"
                    return [*inherited()(), "a-step"]
            """,
            "iso_b": """
                from livery.footman import inherited, task

                @task(override=True)
                def run_it() -> list[str]:
                    \"\"\"B.\"\"\"
                    return [*inherited()(), "b"]
            """,
        },
    )

    # Mount 1: base -> a -> b
    with registry.capture() as t1:
        compose.plugin("iso_base")
        compose.plugin("iso_a")
        compose.plugin("iso_b")
    res1 = Runner().invoke("run-it", tasks=t1)
    assert res1.ok and res1.results[0].returned == ["base", "a", "b"]
    res1_sub = Runner().invoke("sub.step", tasks=t1)
    assert res1_sub.ok and res1_sub.results[0].returned == ["base-step", "a-step"]

    # Mount 2 (same process): iso_a standalone — stale shadow links must be gone.
    with registry.capture() as t2:
        compose.plugin("iso_a")
    assert _discover.shadowed(t2.tasks["run-it"]) is None
    assert _discover.shadowed(t2.groups["sub"].tasks["step"]) is None

    # Mount 3 (same process): reversed order (base -> b -> a) — no cycle!
    with registry.capture() as t3:
        compose.plugin("iso_base")
        compose.plugin("iso_b")
        compose.plugin("iso_a")
    assert len(_discover.shadow_chain(t3.tasks["run-it"])) == 3
    res3 = Runner().invoke("run-it", tasks=t3)
    assert res3.ok and res3.results[0].returned == ["base", "b", "a"]


# --- direct Group.task / Group.default override ------------------------------


def test_direct_group_task_and_default_override() -> None:
    from livery.footman import inherited

    reg = Group("root")

    @reg.task
    def greet(who: str = "world") -> str:
        """Original greet."""
        return f"hello {who}"

    # Duplicate without override=True still refuses.
    with pytest.raises(RegistrationError, match="already has a task named 'greet'"):

        @reg.task(name="greet")
        def duplicate() -> str:
            return "nope"

    @reg.task(name="greet", override=True)
    def greet_v2(who: str = "world") -> str:
        """Overridden greet."""
        return f"{inherited()(who=who)}!"

    assert registry.is_override(greet_v2) is True
    assert registry.is_override(greet) is False
    result = Runner().invoke("greet --who=livery", tasks=reg)
    assert result.ok, result.stderr
    assert result.results[0].returned == "hello livery!"

    # Same for Group.default.
    sub = reg.group("sub")

    @sub.default
    def sub_d1() -> str:
        """First default."""
        return "d1"

    @sub.default(override=True)
    def sub_d2() -> str:
        """Second default."""
        return f"{inherited()()}+d2"

    d_result = Runner().invoke("sub", tasks=reg)
    assert d_result.ok, d_result.stderr
    assert d_result.results[0].returned == "d1+d2"


def test_nested_plugin_override_replaces_outer_plugin_tasks_while_workspace_still_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An extension mounted by an outer plugin can override the outer plugin's tasks."""
    _install_plugins(
        tmp_path,
        monkeypatch,
        {
            "inner_ext": """
                from livery.footman import group, inherited, task

                @task(override=True)
                def start(ref: str = "", extra: str = "") -> str:
                    \"\"\"Inner start.\"\"\"
                    base = inherited()(ref=ref)
                    return f"{base}+inner({extra})"

                submit = group("submit", help="Submit")

                @submit.default(override=True)
                def submit_default(closes: int = 0) -> str:
                    \"\"\"Inner submit.\"\"\"
                    base = inherited()()
                    return f"{base}+closes({closes})"
            """,
            "outer_kit": """
                from livery.footman import group, plugin, task

                @task
                def start(ref: str = "") -> str:
                    \"\"\"Outer start.\"\"\"
                    return f"outer-start:{ref}"

                submit = group("submit", help="Submit")

                @submit.default
                def submit_default() -> str:
                    \"\"\"Outer submit.\"\"\"
                    return "outer-submit"

                @submit.task
                def arm() -> str:
                    \"\"\"Outer submit.arm.\"\"\"
                    return "outer-arm"

                plugin("inner_ext")
            """,
        },
    )
    project = _make_project(
        tmp_path,
        tasks="""
            from livery.footman import plugin

            plugin("outer_kit")
        """,
    )
    started = Runner().invoke("start --ref=feat/a --extra=issue", cwd=project)
    assert started.ok, started.stderr
    assert started.results[0].returned == "outer-start:feat/a+inner(issue)"

    submitted = Runner().invoke("submit --closes=42", cwd=project)
    assert submitted.ok, submitted.stderr
    assert submitted.results[0].returned == "outer-submit+closes(42)"

    armed = Runner().invoke("submit.arm", cwd=project)
    assert armed.ok, armed.stderr
    assert armed.results[0].returned == "outer-arm"

    # Workspace tasks.py still wins over both outer_kit and inner_ext.
    custom = _make_project(
        tmp_path,
        name="custom",
        tasks="""
            from livery.footman import inherited, plugin, task

            plugin("outer_kit")

            @task
            def start(ref: str = "") -> str:
                \"\"\"Workspace start.\"\"\"
                return f"{inherited()(ref=ref, extra='ws')}+ws"
        """,
    )
    ws_started = Runner().invoke("start --ref=feat/b", cwd=custom)
    assert ws_started.ok, ws_started.stderr
    assert ws_started.results[0].returned == "outer-start:feat/b+inner(ws)+ws"
