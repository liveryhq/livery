"""Tests for extension-declared cache seams and runtime mixed-fleet persistence."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from livery.ci import CacheSpec, FormatExpr, RunnerRef, StepSpec
from livery.workshop import _ci_generate, _ci_tasks, _doctor, _entry, _env_tasks
from livery.workshop._declaration import DeclarationError, DeclaredVariable, read
from livery.workshop._variables import (
    RUNNER_CACHE_VAR,
    RUNNER_SLOT_VAR,
    effective_runner_slot,
    placed,
    runner_cache_value,
)


def _write_ext(
    base: Path, name: str, declaration: str, body: str = ""
) -> tuple[str, Path]:
    pkg = base / name
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "_cache.py").write_text(
        body
        or (
            "from pathlib import Path\n\n"
            "def prepare(path: Path) -> str:\n"
            '    return f"prepared {path.name}"\n\n'
            "def prune(path: Path) -> None:\n"
            "    (path / 'pruned').write_text('ok', encoding='utf-8')\n"
        ),
        encoding="utf-8",
    )
    (pkg / "extension.toml").write_text(declaration, encoding="utf-8")
    return name, pkg


def test_ci_cache_declaration_parses_new_fields_and_links_env_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[ci.cache] parses env, sharing, save-paths, prepare, and prune."""
    monkeypatch.syspath_prepend(str(tmp_path))
    spec, _ = _write_ext(
        tmp_path,
        "acme_cache_ok",
        """\
[extension]
api-version = 1

[env.ACME_CACHE]
value = "{place}/acme"
always = true
doc = "acme cache directory"

[ci.cache]
key-prefix = "acme"
env = "ACME_CACHE"
sharing = "shared"
path = "{place}/acme"
hash-files = ["acme.lock"]
save-paths = ["index", "db", "index"]
prepare = "acme_cache_ok._cache:prepare"
prune = "acme_cache_ok._cache:prune"
""",
    )
    decl = read("acme-cache-ok", spec)
    assert decl is not None
    assert decl.ci_cache is not None
    assert decl.ci_cache.env == "ACME_CACHE"
    assert decl.ci_cache.sharing == "shared"
    assert decl.ci_cache.save_paths == ("index", "db")
    assert decl.ci_cache.prepare is not None
    assert decl.ci_cache.prune is not None
    (var,) = decl.env
    assert var.name == "ACME_CACHE"
    assert var.sharing == "shared"
    assert var.cache_key == "acme"


@pytest.mark.parametrize(
    ("name", "declaration", "match"),
    [
        (
            "acme_bad_env_name",
            """\
[extension]
api-version = 1

[ci.cache]
key-prefix = "acme"
env = "123BAD"
path = "{place}/acme"
""",
            "not a valid shell variable name",
        ),
        (
            "acme_undeclared_env",
            """\
[extension]
api-version = 1

[ci.cache]
key-prefix = "acme"
env = "ACME_MISSING"
path = "{place}/acme"
""",
            "must match a declared",
        ),
        (
            "acme_bad_sharing",
            """\
[extension]
api-version = 1

[ci.cache]
key-prefix = "acme"
sharing = "cluster"
path = "{place}/acme"
""",
            "takes one of",
        ),
        (
            "acme_bad_save_path_abs",
            """\
[extension]
api-version = 1

[ci.cache]
key-prefix = "acme"
path = "{place}/acme"
save-paths = ["/etc/passwd"]
""",
            "relative subpath",
        ),
        (
            "acme_bad_save_path_traversal",
            """\
[extension]
api-version = 1

[ci.cache]
key-prefix = "acme"
path = "{place}/acme"
save-paths = ["sub/../escape"]
""",
            "relative subpath",
        ),
    ],
)
def test_ci_cache_declaration_refuses_invalid_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    declaration: str,
    match: str,
) -> None:
    """Invalid env, sharing, or save-paths refuse with DeclarationError."""
    monkeypatch.syspath_prepend(str(tmp_path))
    spec, _ = _write_ext(tmp_path, name, declaration)
    with pytest.raises(DeclarationError, match=match):
        read(name, spec)


def test_runtime_runner_cache_placement_and_slot_validation(tmp_path: Path) -> None:
    """Shared and slot variables resolve against LIVERY_RUNNER_CACHE_DIR safely."""
    shared_var = DeclaredVariable(
        "SHARED_HOME",
        "{place}/shared",
        "shared cache",
        always=True,
        extension="acme",
        sharing="shared",
        cache_key="shared",
    )
    slot_var = DeclaredVariable(
        "SLOT_HOME",
        "{place}/slot",
        "slot cache",
        always=True,
        extension="acme",
        sharing="slot",
        cache_key="slot",
    )
    job_var = DeclaredVariable(
        "JOB_HOME",
        "{place}/job",
        "job cache",
        always=True,
        extension="acme",
        sharing="job",
        cache_key="job",
    )

    assert effective_runner_slot({}) == ""
    assert effective_runner_slot({RUNNER_SLOT_VAR: "../bad"}) == ""
    assert effective_runner_slot({RUNNER_SLOT_VAR: "a/b"}) == ""
    assert effective_runner_slot({RUNNER_SLOT_VAR: "r1"}) == "r1"
    assert (
        effective_runner_slot({RUNNER_SLOT_VAR: "r1", "CI_CONCURRENT_ID": "2"})
        == "r1-2"
    )
    assert (
        effective_runner_slot({RUNNER_SLOT_VAR: "r1", "CI_CONCURRENT_ID": "../x"})
        == "r1"
    )

    cache_root = str(tmp_path / "runner-cache")
    env = {
        RUNNER_CACHE_VAR: f"{cache_root}/",
        RUNNER_SLOT_VAR: "r1",
        "CI_CONCURRENT_ID": "0",
    }
    assert runner_cache_value(shared_var, env) == f"{cache_root}/shared"
    assert runner_cache_value(slot_var, env) == f"{cache_root}/slots/r1-0/slot"
    assert runner_cache_value(job_var, env) is None
    assert runner_cache_value(slot_var, {RUNNER_CACHE_VAR: cache_root}) is None

    # Default runner_cache=False keeps isolated fixture placements untouched.
    temp = str(tmp_path / "temp")
    assert placed((shared_var, slot_var, job_var), temp, env) == {
        "SHARED_HOME": f"{temp}/shared",
        "SLOT_HOME": f"{temp}/slot",
        "JOB_HOME": f"{temp}/job",
    }
    # runner_cache=True switches shared/slot to persistent paths even when place=None.
    assert placed(
        (shared_var, slot_var, job_var),
        None,
        env,
        forming=True,
        runner_cache=True,
    ) == {
        "SHARED_HOME": f"{cache_root}/shared",
        "SLOT_HOME": f"{cache_root}/slots/r1-0/slot",
    }
    # runner_placements works with LIVERY_RUNNER_CACHE_DIR even without RUNNER_TEMP.
    rp = _env_tasks.runner_placements(env, (shared_var, slot_var))
    assert rp["UV_CACHE_DIR"] == f"{cache_root}/uv"
    assert rp["FOOTMAN_DATA_DIR"] == f"{cache_root}/footman"
    assert rp["SHARED_HOME"] == f"{cache_root}/shared"
    assert rp["SLOT_HOME"] == f"{cache_root}/slots/r1-0/slot"


@pytest.mark.skipif(sys.platform == "win32", reason="setup.sh runs under POSIX sh")
def test_declared_lines_shell_resolves_shared_slot_and_job_modes(
    tmp_path: Path,
) -> None:
    """Generated _declared_lines resolves persistent, slot, and ephemeral paths."""
    variables = (
        DeclaredVariable(
            "ACME_SHARED",
            "{place}/shared",
            "shared",
            always=True,
            extension="acme",
            sharing="shared",
            cache_key="shared",
        ),
        DeclaredVariable(
            "ACME_SLOT",
            "{place}/slot",
            "slot",
            always=True,
            extension="acme",
            sharing="slot",
            cache_key="slot",
        ),
    )
    script = (
        '_place="$TEST_PLACE"\n'
        '_declared() { eval "$1=\\"\\$2\\""; export "$1"; }\n'
        + _entry._declared_lines(variables)
        + 'printf "%s|%s\\n" "${ACME_SHARED:-}" "${ACME_SLOT:-}"\n'
    )
    cache_root = tmp_path / "rc"
    place = tmp_path / "tmp"
    out_persistent = subprocess.run(
        ["sh", "-c", script],
        env={
            "PATH": "/usr/bin:/bin",
            "TEST_PLACE": str(place),
            RUNNER_CACHE_VAR: f"{cache_root}/",
            RUNNER_SLOT_VAR: "node1",
            "CI_CONCURRENT_ID": "3",
        },
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert out_persistent == (f"{cache_root}/shared|{cache_root}/slots/node1-3/slot")

    out_ephemeral = subprocess.run(
        ["sh", "-c", script],
        env={"PATH": "/usr/bin:/bin", "TEST_PLACE": str(place)},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert out_ephemeral == f"{place}/shared|{place}/slot"

    out_bad_slot = subprocess.run(
        ["sh", "-c", script],
        env={
            "PATH": "/usr/bin:/bin",
            "TEST_PLACE": str(place),
            RUNNER_CACHE_VAR: str(cache_root),
            RUNNER_SLOT_VAR: "../evil",
        },
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert out_bad_slot == f"{cache_root}/shared|{place}/slot"


def test_standard_and_extension_caches_emit_runtime_guard_and_save_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub cache steps guard on cache-mode output and expand save-paths."""
    monkeypatch.syspath_prepend(str(tmp_path))
    spec, _ = _write_ext(
        tmp_path,
        "acme_save_ext",
        """\
[extension]
api-version = 1

[env.ACME_SAVE]
value = "{place}/acme"
always = true
doc = "acme"

[ci.cache]
key-prefix = "acme"
env = "ACME_SAVE"
sharing = "shared"
path = "{place}/acme"
hash-files = ["acme.lock"]
save-paths = ["index", "db"]
""",
    )
    decl = read("acme-save", spec)
    assert decl is not None
    monkeypatch.setattr(
        "livery.workshop._extensions.installed_declaration",
        lambda name: decl if name == "acme-save" else None,
    )

    std = _ci_generate._standard_cache_steps("github-actions", tool_mode="full")
    cache_steps = [s for s in std if isinstance(s, CacheSpec)]
    assert cache_steps
    assert all(
        s.condition == _ci_generate.EPHEMERAL_CACHE_CONDITION for s in cache_steps
    )
    assert not any(isinstance(s, StepSpec) for s in std)

    gh_ext = _ci_generate._extension_caches(
        None, "github-actions", force_extensions=("acme-save",)
    )
    assert len(gh_ext) == 1
    assert gh_ext[0].condition == _ci_generate.EPHEMERAL_CACHE_CONDITION
    assert gh_ext[0].paths == (
        FormatExpr((RunnerRef("temp"), "/acme/index")),
        FormatExpr((RunnerRef("temp"), "/acme/db")),
    )

    gl_ext = _ci_generate._extension_caches(
        None, "gitlab-ci", force_extensions=("acme-save",)
    )
    assert len(gl_ext) == 1
    assert gl_ext[0].condition is None
    assert gl_ext[0].paths == (".workshop/cache/acme/index", ".workshop/cache/acme/db")

    # Gitea emits no CacheSpec steps at all.
    gitea_std = _ci_generate._standard_cache_steps("gitea-actions", tool_mode="full")
    assert not any(isinstance(s, CacheSpec) for s in gitea_std)


def test_sweep_tool_store_uses_runtime_placement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sweep_tool_store keeps persistent stores whole and sweeps temp stores."""
    from livery.strongroom import Subject
    from livery.toolroom.env import Home

    temp_root = tmp_path / "runner-temp"
    store_root = temp_root / "footman"
    store = Home(store_root / "toolroom").open_store()
    kept = store.land(b"kept").digest
    orphan = store.land(b"orphan").digest
    store.set_ref("tools", "x@1", kept, previous=None, by=Subject("person", "t"))
    monkeypatch.setenv("FOOTMAN_DATA_DIR", str(store_root))

    # LIVERY_RUNNER_CACHE_DIR keeps the store whole even on GitHub Actions.
    assert "kept whole" in _ci_tasks.sweep_tool_store(
        {
            "GITHUB_ACTIONS": "true",
            "RUNNER_TEMP": str(temp_root),
            "FOOTMAN_DATA_DIR": str(store_root),
            RUNNER_CACHE_VAR: str(tmp_path / "persistent"),
        }
    )
    # FOOTMAN_DATA_DIR outside RUNNER_TEMP keeps the store whole on GitHub Actions.
    assert "kept whole" in _ci_tasks.sweep_tool_store(
        {
            "GITHUB_ACTIONS": "true",
            "RUNNER_TEMP": str(temp_root),
            "FOOTMAN_DATA_DIR": str(tmp_path / "outside"),
        }
    )
    # FOOTMAN_DATA_DIR inside RUNNER_TEMP sweeps even when GITEA_ACTIONS is set.
    note = _ci_tasks.sweep_tool_store(
        {
            "GITHUB_ACTIONS": "true",
            "GITEA_ACTIONS": "true",
            "RUNNER_TEMP": str(temp_root),
            "FOOTMAN_DATA_DIR": str(store_root),
        }
    )
    assert "1 unreached object(s) swept" in note
    assert store.state(orphan) != "present"
    assert store.state(kept) == "present"


def test_prepare_extension_caches_and_doctor_prune_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prepare_extension_caches honours ephemeral_only; doctor calls prune."""
    monkeypatch.syspath_prepend(str(tmp_path))
    spec, _ = _write_ext(
        tmp_path,
        "acme_hook_ext",
        """\
[extension]
api-version = 1

[env.ACME_HOOK]
value = "{place}/acme"
always = true
doc = "acme"

[ci.cache]
key-prefix = "acme"
env = "ACME_HOOK"
sharing = "shared"
path = "{place}/acme"
prepare = "acme_hook_ext._cache:prepare"
prune = "acme_hook_ext._cache:prune"
""",
    )
    decl = read("acme-hook", spec)
    assert decl is not None
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nextensions = ["acme-hook"]\n', encoding="utf-8"
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.installed_set",
        lambda _root: ("acme-hook",),
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.installed_declaration",
        lambda name: decl if name == "acme-hook" else None,
    )

    # Persistent dir is skipped under ephemeral_only=True, prepared under False.
    persistent_cache = tmp_path / "persistent" / "acme"
    persistent_cache.mkdir(parents=True)
    assert (
        _ci_tasks.prepare_extension_caches(
            ws,
            {
                "ACME_HOOK": str(persistent_cache),
                RUNNER_CACHE_VAR: str(tmp_path / "persistent"),
            },
            ephemeral_only=True,
        )
        == []
    )
    assert _ci_tasks.prepare_extension_caches(
        ws,
        {"ACME_HOOK": str(persistent_cache)},
        ephemeral_only=False,
    ) == ["prepared acme"]

    # Ephemeral dir under RUNNER_TEMP runs under ephemeral_only=True.
    temp_root = tmp_path / "rt"
    eph_cache = temp_root / "acme"
    eph_cache.mkdir(parents=True)
    assert _ci_tasks.prepare_extension_caches(
        ws,
        {"ACME_HOOK": str(eph_cache), "RUNNER_TEMP": str(temp_root)},
        ephemeral_only=True,
    ) == ["prepared acme"]

    # Doctor checks size and attaches prune repair when over limit.
    (eph_cache / "blob").write_bytes(b"x" * 2048)
    monkeypatch.setattr(_doctor, "workspace_root", lambda: ws)
    monkeypatch.setenv("ACME_HOOK", str(eph_cache))
    (ws / "workshop.toml").write_text(
        '[workspace]\nextensions = ["acme-hook"]\nuv-cache-limit = "1K"\n',
        encoding="utf-8",
    )
    findings = _doctor.extension_caches()
    assert len(findings) == 1
    assert findings[0].repair is not None
    findings[0].repair()
    assert (eph_cache / "pruned").read_text("utf-8") == "ok"

    # Under limit reports healthy with no repair.
    (ws / "workshop.toml").write_text(
        '[workspace]\nextensions = ["acme-hook"]\nuv-cache-limit = "1M"\n',
        encoding="utf-8",
    )
    under: list[Any] = _doctor.extension_caches()
    assert len(under) == 1 and under[0].repair is None


def test_ci_cache_prepare_runs_extension_hooks_even_without_uv_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ci_cache_prepare routes uv and extensions through one handler list."""
    from livery.workshop import _ci_tasks
    from livery.workshop._declaration import Declaration, DeclaredCache

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nextensions = ["acme-hook"]\n', encoding="utf-8"
    )
    cache_dir = tmp_path / "acme"
    cache_dir.mkdir()
    seen: list[Path] = []

    def _prepare(path: Path) -> str:
        seen.append(path)
        return "acme prepared"

    decl = Declaration(
        extension="acme-hook",
        package="acme_hook",
        path=ws / "extension.toml",
        ci_cache=DeclaredCache(
            key_prefix="acme",
            path="{place}/acme",
            env="ACME_HOOK",
            sharing="shared",
            prepare=cast("Any", _prepare),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: ws)
    monkeypatch.setattr(
        "livery.workshop._extensions.installed_declaration",
        lambda name: decl if name == "acme-hook" else None,
    )
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.setenv("ACME_HOOK", str(cache_dir))

    handlers = _ci_tasks.cache_handlers(ws, include_uv=True)
    assert [h.key_prefix for h in handlers] == ["acme", "uv"]

    _ci_tasks.ci_cache_prepare(sweep_tools=False)
    out = capsys.readouterr().out
    assert seen == [cache_dir]
    assert "acme prepared" in out
    assert "uv-cache: UV_CACHE_DIR unset; nothing to prune" in out

    # Absent UV_CACHE_DIR path also reports clearly while keeping extension hooks.
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "no-such-uv"))
    _ci_tasks.ci_cache_prepare(sweep_tools=False)
    out2 = capsys.readouterr().out
    assert "absent; nothing to prune" in out2
    assert len(seen) == 2

    # Builtin uv prune helper delegates to tools.uv without --ci.
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    class _FakeUv:
        def opts(self, **kwargs: Any) -> Any:
            def _call(*args: str) -> None:
                calls.append((args, kwargs))

            return _call

    import livery.toolroom.tools as toolroom_tools

    monkeypatch.setattr(toolroom_tools, "uv", _FakeUv())
    uv_dir = tmp_path / "uv"
    uv_dir.mkdir()
    _ci_tasks._prune_uv_cache_dir(uv_dir)
    assert calls[0][0] == ("cache", "prune")
    assert calls[0][1]["env"]["UV_CACHE_DIR"] == str(uv_dir)
