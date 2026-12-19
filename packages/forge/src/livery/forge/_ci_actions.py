"""GitHub Actions and Gitea Actions CI-host backends and action pin tables.

Both hosts speak the Actions YAML dialect while differing in capabilities,
action pin majors, environment scoping, OIDC support, caches, and Pages
deployment. All action references are pinned to immutable commit SHAs.

Standard library only at import time.
"""

from __future__ import annotations

import hashlib
import json
import textwrap
from collections.abc import Mapping, Sequence

from livery.forge._ci_types import (
    ArtifactCollect,
    ArtifactPublish,
    CICapability,
    CIHostKind,
    CIJobSpec,
    CITriggerSpec,
    CIWorkspaceSpec,
    ConcurrencySpec,
    HostStepSpec,
)
from livery.forge._errors import Unsupported


def _pinned(repo: str, commit: str, version: str) -> str:
    """One ``uses:`` value: *repo* at *commit*, with the *version* the commit is."""
    return f"{repo}@{commit} # {version}"


#: Pinned action SHAs for GitHub Actions.
GITHUB_ACTIONS_PINS: dict[str, str] = {
    "checkout": _pinned(
        "actions/checkout", "3d3c42e5aac5ba805825da76410c181273ba90b1", "v7.0.1"
    ),
    "upload": _pinned(
        "actions/upload-artifact",
        "043fb46d1a93c77aae656e7c1c64a875d1fc6a0a",
        "v7.0.1",
    ),
    "download": _pinned(
        "actions/download-artifact",
        "3e5f45b2cfb9172054b4087a40e8e0b5a5461e7c",
        "v8.0.1",
    ),
    "setup-uv": _pinned(
        "astral-sh/setup-uv", "20cfd1bf945f4377ade1205e4dbc17946fc9a30d", "v10.0.1"
    ),
    "cache": _pinned(
        "actions/cache", "55cc8345863c7cc4c66a329aec7e433d2d1c52a9", "v6.1.0"
    ),
    "cache-restore": _pinned(
        "actions/cache/restore", "55cc8345863c7cc4c66a329aec7e433d2d1c52a9", "v6.1.0"
    ),
    "cache-save": _pinned(
        "actions/cache/save", "55cc8345863c7cc4c66a329aec7e433d2d1c52a9", "v6.1.0"
    ),
}

#: Pinned action SHAs for Gitea Actions (proven on the v4 line).
GITEA_ACTIONS_PINS: dict[str, str] = {
    "checkout": _pinned(
        "actions/checkout", "11d5960a326750d5838078e36cf38b85af677262", "v4.4.0"
    ),
    "upload": _pinned(
        "actions/upload-artifact",
        "ea165f8d65b6e75b540449e92b4886f43607fa02",
        "v4.6.2",
    ),
    "download": _pinned(
        "actions/download-artifact",
        "d3f86a106a0bac45b974a628896c90dbdf5c8093",
        "v4.3.0",
    ),
}

#: Action pin tables keyed by CI-host kind.
ACTION_PINS: dict[CIHostKind, dict[str, str]] = {
    "github-actions": GITHUB_ACTIONS_PINS,
    "gitea-actions": GITEA_ACTIONS_PINS,
}

#: The tool store's home on a GitHub Actions runner.
STORE_HOME = "${{ runner.temp }}/footman/toolroom"

#: The uv wheel cache directory on a GitHub Actions runner.
UV_CACHE_HOME = "${{ runner.temp }}/uv-cache"

#: Conan's home on a GitHub Actions runner.
CONAN_HOME = "${{ runner.temp }}/conan"

#: Environment variable telling ``fm sync`` to skip compiling native members
#: in control-plane and pure-Python CI jobs.
_SKIP_NATIVE_SYNC_VAR = "WORKSHOP_SKIP_NATIVE_SYNC"

#: Environment variable telling ``fm sync`` and per-command reconcile to
#: skip external toolroom sync on zero-tool control-plane CI jobs.
_SKIP_TOOLS_VAR = "WORKSHOP_SKIP_TOOLS"

#: Environment variable carrying a comma-separated tool subset for non-check
#: CI jobs so ``setup.sh`` passes ``--tools=...`` to ``fm sync --locked``.
_SYNC_TOOLS_VAR = "WORKSHOP_SYNC_TOOLS"

#: Non-matrix CI jobs that do not execute native package suites.
_NO_NATIVE_JOBS: frozenset[str] = frozenset(
    {"legs", "due", "docs", "gate", "release-dispatch"}
)

#: Canonical Actions event ordering when rendering ``on:``.
_EVENT_ORDER: tuple[str, ...] = (
    "pull_request",
    "pull_request_target",
    "push",
    "schedule",
    "workflow_run",
    "workflow_dispatch",
)

#: Actions expression matching a push to the default branch (never a queue branch).
_MAIN_PUSH = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
_NOT_MAIN_PUSH = "(github.event_name != 'push' || github.ref != 'refs/heads/main')"
_DOCS_NOT_SKIPPED = "needs.legs.outputs.skip_docs != 'true'"


def _comment(text: str, indent: str = "") -> str:
    """Wrap *text* as YAML comment lines under *indent*; empty for empty."""
    if not text:
        return ""
    width = max(40, 72 - len(indent))
    return "".join(f"{indent}# {line}\n" for line in textwrap.wrap(text, width=width))


def _csv(values: Sequence[str], *, quoted: bool = False) -> str:
    return ", ".join(f'"{v}"' if quoted else v for v in values)


def _if_line(condition: str, *, indent: str = "        ") -> str:
    return f"{indent}if: {condition}\n" if condition else ""


def _shards(counts: Mapping[str, int], runners: Sequence[str]) -> dict[str, int]:
    return {runner: counts.get(runner, 1) for runner in runners}


def _split(counts: Mapping[str, int]) -> bool:
    return any(count > 1 for count in counts.values())


_EMPTY_LABELS: Mapping[str, tuple[str, ...]] = {}


def _yaml_scalar(value: str) -> str:
    """Render *value* as a plain YAML scalar when safe, else JSON-quoted."""
    if not value or any(
        ch in value for ch in (":", "#", ",", "[", "]", "{", "}", '"', "'", " ", "\t")
    ):
        return json.dumps(value)
    return value


def _resolve_labels(
    logical: str, runner_labels: Mapping[str, tuple[str, ...]]
) -> tuple[str, ...]:
    labels = runner_labels.get(logical)
    if labels:
        return tuple(labels)
    return (logical,)


def _runs_on_yaml(logical: str, runner_labels: Mapping[str, tuple[str, ...]]) -> str:
    """Render a YAML ``runs-on`` value for *logical* (scalar or inline list)."""
    labels = _resolve_labels(logical, runner_labels)
    if len(labels) == 1:
        return _yaml_scalar(labels[0])
    return "[" + ", ".join(_yaml_scalar(label) for label in labels) + "]"


def _runs_on_json_value(
    logical: str, runner_labels: Mapping[str, tuple[str, ...]]
) -> str | list[str]:
    """JSON-serialisable ``runs_on`` matrix value for *logical*."""
    labels = _resolve_labels(logical, runner_labels)
    if len(labels) == 1:
        return labels[0]
    return list(labels)


def _needs_runs_on_remapping(
    runners: Sequence[str], runner_labels: Mapping[str, tuple[str, ...]]
) -> bool:
    """Whether any runner in *runners* maps to a different or multi-label value."""
    return any(
        _resolve_labels(runner, runner_labels) != (runner,) for runner in runners
    )


def _carries_shards(spec: CIWorkspaceSpec) -> bool:
    all_runners = (*spec.runners, *spec.optional_runners)
    pr_runners = (*spec.pull_request_runners, *spec.optional_runners)
    return _split(_shards(spec.shards, all_runners)) or _split(
        _shards(spec.pull_request_shards, pr_runners)
    )


def _narrows(spec: CIWorkspaceSpec) -> bool:
    if tuple(spec.pull_request_runners) != tuple(spec.runners):
        return True
    full = _shards(spec.shards, spec.runners)
    pull = _shards(spec.pull_request_shards, spec.pull_request_runners)
    return pull != {runner: full[runner] for runner in spec.pull_request_runners}


def _matrix_entries(
    runners: Sequence[str],
    pythons: Sequence[str],
    counts: Mapping[str, int],
) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for runner in runners:
        count = counts.get(runner, 1)
        for python in pythons:
            if count == 1:
                entries.append((runner, python, ""))
                continue
            for index in range(1, count + 1):
                entries.append((runner, python, f"{index}of{count}"))
    return entries


def _matrix_literal(
    runners: Sequence[str],
    pythons: Sequence[str],
    counts: Mapping[str, int],
    *,
    sharded: bool,
    runner_labels: Mapping[str, tuple[str, ...]] = _EMPTY_LABELS,
    include_runs_on: bool = False,
) -> str:
    if sharded or include_runs_on:
        payload: dict[str, object] = {
            "include": [
                {
                    "os": os_label,
                    **(
                        {"runs_on": _runs_on_json_value(os_label, runner_labels)}
                        if include_runs_on
                        else {}
                    ),
                    "python": python,
                    **({"shard": shard} if shard else {}),
                }
                for os_label, python, shard in _matrix_entries(runners, pythons, counts)
            ]
        }
    else:
        payload = {"os": list(runners), "python": list(pythons)}
    return json.dumps(payload, separators=(",", ":"))


def _has_hidden_path(paths: Sequence[str]) -> bool:
    return any(
        part.startswith(".") and part not in (".", "..")
        for path in paths
        for part in path.split("/")
    )


def _artifact_name(base: str, *, matrix: str, sharded: bool) -> str:
    if matrix == "legs":
        suffix = "-${{ matrix.os }}-${{ matrix.python }}"
        if sharded:
            suffix += "-${{ matrix.shard }}"
        return base + suffix
    if matrix == "pythons":
        return base + "-${{ matrix.python }}"
    if matrix == "declared":
        return base + "-${{ matrix.os }}-${{ matrix.python }}"
    if matrix:
        return base + "-${{ matrix.os }}"
    return base


def _render_concurrency(spec: ConcurrencySpec, *, indent: str) -> str:
    cancel = "true" if spec.cancel_in_progress else "false"
    return (
        f"{indent}concurrency:\n"
        f"{indent}  group: {spec.group}\n"
        f"{indent}  cancel-in-progress: {cancel}\n"
    )


def _has_top_level_or(expr: str) -> bool:
    """Whether *expr* contains ``||`` at parenthesis depth 0 outside quotes."""
    depth = 0
    in_quote = False
    i = 0
    length = len(expr)
    while i < length:
        ch = expr[i]
        if in_quote:
            if ch == "'":
                if i + 1 < length and expr[i + 1] == "'":
                    i += 2
                    continue
                in_quote = False
            i += 1
            continue
        if ch == "'":
            in_quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and ch == "|" and i + 1 < length and expr[i + 1] == "|":
            return True
        i += 1
    return False


def _join_if_conditions(conditions: Sequence[str]) -> str:
    """Join GitHub Actions ``if:`` clauses with ``&&``, preserving precedence."""
    if len(conditions) == 1:
        return conditions[0]
    wrapped = [f"({cond})" if _has_top_level_or(cond) else cond for cond in conditions]
    return " && ".join(wrapped)


def _render_host_step(step: HostStepSpec, *, narrows_merge: bool = False) -> str:
    lines: list[str] = []
    first_prefix = "      - "
    cont_prefix = "        "

    def emit(body: str) -> None:
        nonlocal first_prefix
        lines.append(f"{first_prefix}{body}\n")
        first_prefix = cont_prefix

    if step.step_id:
        emit(f"id: {step.step_id}")
    if step.name:
        emit(f"name: {step.name}")
    if step.uses:
        emit(f"uses: {step.uses}")
    if_cond = step.if_condition
    if narrows_merge and step.gated_by == "docs":
        if_cond = (
            _join_if_conditions([if_cond, _DOCS_NOT_SKIPPED])
            if if_cond
            else _DOCS_NOT_SKIPPED
        )
    if if_cond:
        emit(f"if: {if_cond}")
    if step.with_inputs:
        emit("with:")
        for key, value in step.with_inputs:
            lines.append(f"{cont_prefix}  {key}: {value}\n")
    if step.env:
        emit("env:")
        for key, value in step.env:
            lines.append(f"{cont_prefix}  {key}: {value}\n")
    if step.run:
        emit(f"run: {step.run}")
    return "".join(lines)


def _default_python(spec: CIWorkspaceSpec) -> str:
    """Default Python version for single-runner CI jobs (aligned with gate)."""
    if spec.gate_pythons:
        return spec.gate_pythons[0]
    if spec.python_versions:
        return spec.python_versions[-1]
    return ""


def _store_cache_paths(spec: CIWorkspaceSpec) -> tuple[str, ...]:
    """Toolroom cache archive paths (excluding re-materialisable ``tools/``)."""
    dirs = spec.tool_store_cache_dirs
    if not dirs:
        return (STORE_HOME,)
    return tuple(f"{STORE_HOME}/{name}" for name in dirs)


def _format_cache_paths(paths: Sequence[str]) -> str:
    """Format one or more cache ``path:`` entries at 10-space step indentation."""
    if len(paths) == 1:
        return f"          path: {paths[0]}\n"
    return "          path: |\n" + "".join(f"            {path}\n" for path in paths)


def _subset_tag(names: Sequence[str]) -> str:
    """Deterministic short cache-key segment identifying a tool subset."""
    ordered = sorted(dict.fromkeys(names))
    joined = "-".join(ordered)
    if (
        joined
        and len(joined) <= 40
        and all(ch.isalnum() or ch in ("-", "_") for ch in joined)
    ):
        return joined
    return hashlib.sha256(",".join(ordered).encode("utf-8")).hexdigest()[:12]


def _store_cache_key(
    spec: CIWorkspaceSpec, job: CIJobSpec | None = None
) -> tuple[str, str]:
    """Primary cache key and fallback restore prefix for *spec* and *job*."""
    version = spec.tool_store_cache_version
    if job is not None and job.tool_cache == "subset" and job.tool_subset:
        prefix = f"tools-{version}-sub-{_subset_tag(job.tool_subset)}"
        hash_seg = job.tool_subset_hash or "${{ hashFiles('toolroom.lock') }}"
        return (
            f"{prefix}-${{{{ runner.os }}}}-${{{{ runner.arch }}}}-{hash_seg}",
            f"{prefix}-${{{{ runner.os }}}}-${{{{ runner.arch }}}}-",
        )
    prefix = f"tools-{version}"
    return (
        f"{prefix}-${{{{ runner.os }}}}-${{{{ runner.arch }}}}"
        "-${{ hashFiles('toolroom.lock') }}",
        f"{prefix}-${{{{ runner.os }}}}-${{{{ runner.arch }}}}-",
    )


def _uv_cache_key(spec: CIWorkspaceSpec, *, matrix_python: bool) -> tuple[str, str]:
    """Primary cache key and fallback restore prefix for ``UV_CACHE_DIR``."""
    py_seg = "${{ matrix.python }}" if matrix_python else _default_python(spec)
    prefix = (
        f"uv-${{{{ runner.os }}}}-${{{{ runner.arch }}}}-{py_seg}"
        if py_seg
        else "uv-${{ runner.os }}-${{ runner.arch }}"
    )
    return f"{prefix}-${{{{ hashFiles('uv.lock') }}}}", f"{prefix}-"


def _step_uses(action: str, *, step_id: str = "") -> str:
    if step_id:
        return f"      - id: {step_id}\n        uses: {action}\n"
    return f"      - uses: {action}\n"


def _job_can_run_on_windows(spec: CIWorkspaceSpec, job: CIJobSpec) -> bool:
    """Whether *job* can land on a Windows runner (by name or label map)."""
    if job.matrix == "legs":
        candidates: tuple[str, ...] = (*spec.runners, *spec.optional_runners)
    elif job.matrix in ("runners", "declared"):
        candidates = job.runners
    else:
        candidates = (spec.runners[0],)
    for label in candidates:
        if "windows" in label.lower():
            return True
        mapped = spec.runner_labels.get(label)
        if mapped is not None and any("windows" in item.lower() for item in mapped):
            return True
    return False


class _ActionsHostBase:
    """Shared Actions workflow renderer for GitHub Actions and Gitea Actions."""

    _kind: CIHostKind
    _dir_prefix: str
    _capabilities: frozenset[CICapability]
    _pins: Mapping[str, str]

    @property
    def kind(self) -> CIHostKind:
        return self._kind

    @property
    def capabilities(self) -> frozenset[CICapability]:
        return self._capabilities

    def supports(self, capability: CICapability) -> bool:
        return capability in self._capabilities

    def require(self, capability: CICapability, *, reason: str = "") -> None:
        if capability not in self._capabilities:
            tail = f" ({reason})" if reason else ""
            raise Unsupported(f"{self._kind} does not support {capability}{tail}")

    def workflow_paths(self, spec: CIWorkspaceSpec) -> tuple[str, ...]:
        workflows = sorted({trigger.workflow for trigger in spec.triggers})
        return tuple(f"{self._dir_prefix}/{workflow}" for workflow in workflows)

    def render(self, spec: CIWorkspaceSpec) -> dict[str, str]:
        self._validate_spec(spec)
        workflows = sorted({trigger.workflow for trigger in spec.triggers})
        return {
            f"{self._dir_prefix}/{workflow}": spec.header
            + self._render_workflow(spec, workflow)
            for workflow in workflows
        }

    def _validate_spec(self, spec: CIWorkspaceSpec) -> None:
        for trigger in spec.triggers:
            for job in trigger.jobs:
                if job.hosts and self._kind not in job.hosts:
                    raise Unsupported(
                        f"{self._kind} is not among supported hosts"
                        f" ({', '.join(job.hosts)}) for job {job.name!r}"
                    )

    def _var_lines(self, spec: CIWorkspaceSpec) -> list[str]:
        return [
            f"{spec.rung_prefix}{key}: ${{{{ vars.{key} }}}}" for key in spec.env_keys
        ]

    def _setup_uv_step(self, spec: CIWorkspaceSpec, *, condition: str = "") -> str:
        if not self.supports("action_caches"):
            return ""
        lines = [f"      - uses: {self._pins['setup-uv']}"]
        if condition:
            lines.append(f"        if: {condition}")
        lines.append("        with:")
        if spec.uv_pin:
            lines.append(f'          version: "{spec.uv_pin}"')
        lines.append("          enable-cache: false")
        return "\n".join(lines) + "\n"

    def _store_cache_step(
        self,
        spec: CIWorkspaceSpec,
        job: CIJobSpec | None = None,
        *,
        step_id: str = "",
        condition: str = "",
        lookup_only: bool = False,
    ) -> str:
        if not self.supports("action_caches"):
            return ""
        if job is not None and job.tool_cache == "none":
            return ""
        key, restore_key = _store_cache_key(spec, job)
        tail = (
            "          lookup-only: true\n"
            if lookup_only
            else f"          restore-keys: {restore_key}\n"
        )
        return (
            _step_uses(self._pins["cache-restore"], step_id=step_id)
            + _if_line(condition)
            + "        with:\n"
            + _format_cache_paths(_store_cache_paths(spec))
            + f"          key: {key}\n"
            + tail
        )

    def _store_cache_save_step(
        self,
        spec: CIWorkspaceSpec,
        job: CIJobSpec | None = None,
        *,
        condition: str = "",
    ) -> str:
        if not self.supports("action_caches"):
            return ""
        if job is not None and job.tool_cache == "none":
            return ""
        key, _restore_key = _store_cache_key(spec, job)
        return (
            f"      - uses: {self._pins['cache-save']}\n"
            + _if_line(condition)
            + "        with:\n"
            + _format_cache_paths(_store_cache_paths(spec))
            + f"          key: {key}\n"
        )

    def _uv_cache_restore_step(
        self,
        spec: CIWorkspaceSpec,
        *,
        matrix_python: bool = False,
        step_id: str = "",
        condition: str = "",
        lookup_only: bool = False,
    ) -> str:
        if not self.supports("action_caches"):
            return ""
        key, restore_key = _uv_cache_key(spec, matrix_python=matrix_python)
        tail = (
            "          lookup-only: true\n"
            if lookup_only
            else f"          restore-keys: {restore_key}\n"
        )
        return (
            _step_uses(self._pins["cache-restore"], step_id=step_id)
            + _if_line(condition)
            + "        with:\n"
            + f"          path: {UV_CACHE_HOME}\n"
            + f"          key: {key}\n"
            + tail
        )

    def _uv_cache_save_step(
        self,
        spec: CIWorkspaceSpec,
        *,
        matrix_python: bool = False,
        condition: str = "",
    ) -> str:
        if not self.supports("action_caches"):
            return ""
        key, _restore_key = _uv_cache_key(spec, matrix_python=matrix_python)
        return (
            f"      - uses: {self._pins['cache-save']}\n"
            + _if_line(condition)
            + "        with:\n"
            + f"          path: {UV_CACHE_HOME}\n"
            + f"          key: {key}\n"
        )

    def _conan_cache_step(self, spec: CIWorkspaceSpec, *, step_id: str = "") -> str:
        if not self.supports("action_caches"):
            return ""
        recipes = ", ".join(f"'{glob}'" for glob in spec.conan_recipe_globs)
        return (
            _step_uses(self._pins["cache-restore"], step_id=step_id)
            + "        with:\n"
            + f"          path: {CONAN_HOME}\n"
            + "          key: conan-${{ runner.os }}-${{ runner.arch }}"
            + f"-${{{{ hashFiles({recipes}) }}}}\n"
            + "          restore-keys: conan-${{ runner.os }}-${{ runner.arch }}-\n"
        )

    def _conan_cache_save_step(
        self, spec: CIWorkspaceSpec, *, condition: str = ""
    ) -> str:
        if not self.supports("action_caches"):
            return ""
        recipes = ", ".join(f"'{glob}'" for glob in spec.conan_recipe_globs)
        return (
            f"      - uses: {self._pins['cache-save']}\n"
            + _if_line(condition)
            + "        with:\n"
            + f"          path: {CONAN_HOME}\n"
            + "          key: conan-${{ runner.os }}-${{ runner.arch }}"
            + f"-${{{{ hashFiles({recipes}) }}}}\n"
        )

    def cache_step(self, job_name: str, cache_dir: str, *, step_id: str = "") -> str:
        """Render the read-only Actions cache restore step for *job_name*."""
        if not self.supports("action_caches") or not cache_dir:
            return ""
        base_prefix = f"{job_name}-${{{{ runner.os }}}}-${{{{ runner.arch }}}}"
        key = f"{base_prefix}-${{{{ hashFiles('uv.lock') }}}}"
        return (
            _step_uses(self._pins["cache-restore"], step_id=step_id)
            + "        with:\n"
            + f"          path: {cache_dir}\n"
            + f"          key: {key}\n"
            + f"          restore-keys: {base_prefix}-\n"
        )

    def cache_save_step(
        self, job_name: str, cache_dir: str, *, condition: str = ""
    ) -> str:
        """Render the Actions cache save step for *job_name* caching *cache_dir*."""
        if not self.supports("action_caches") or not cache_dir:
            return ""
        base_prefix = f"{job_name}-${{{{ runner.os }}}}-${{{{ runner.arch }}}}"
        key = f"{base_prefix}-${{{{ hashFiles('uv.lock') }}}}"
        return (
            f"      - uses: {self._pins['cache-save']}\n"
            + _if_line(condition)
            + "        with:\n"
            + f"          path: {cache_dir}\n"
            + f"          key: {key}\n"
        )

    def _job_cache_step(self, job: CIJobSpec, *, step_id: str = "") -> str:
        return self.cache_step(job.name, job.cache_dir, step_id=step_id)

    def _windows_bash_step(
        self, spec: CIWorkspaceSpec, job: CIJobSpec, *, condition: str = ""
    ) -> str:
        r"""Prepend Git Bash to ``GITHUB_PATH`` on Windows runners when absent.

        Stock Git for Windows puts ``Git\cmd`` (not ``Git\bin``) on the
        system ``PATH``, so self-hosted Windows runners fail ``shell: bash``
        and ``bash setup.sh github`` unless ``Git\bin`` is added first.
        """
        if not _job_can_run_on_windows(spec, job):
            return ""
        effective_if = (
            _join_if_conditions(["runner.os == 'Windows'", condition])
            if condition
            else "runner.os == 'Windows'"
        )
        return (
            "      - name: Ensure bash on PATH (Windows)\n"
            f"        if: {effective_if}\n"
            "        run: |\n"
            "          if (-not (Get-Command bash -ErrorAction SilentlyContinue)) {\n"
            "            $git = (Get-Command git"
            " -ErrorAction SilentlyContinue).Source\n"
            "            if ($git) {\n"
            "              $root = Split-Path (Split-Path $git)\n"
            "              foreach ($sub in 'bin', 'usr\\bin') {\n"
            "                $dir = Join-Path $root $sub\n"
            "                if (Test-Path (Join-Path $dir 'bash.exe')) {\n"
            "                  [System.IO.File]::AppendAllLines("
            "$env:GITHUB_PATH, [string[]]@($dir))\n"
            "                  break\n"
            "                }\n"
            "              }\n"
            "            }\n"
            "          }\n"
        )

    def _enter_step(
        self,
        spec: CIWorkspaceSpec,
        *,
        matrix_python: bool = False,
        skip_native: bool = False,
        skip_tools: bool = False,
        skip_tools_expr: str = "",
        sync_tools: Sequence[str] = (),
        condition: str = "",
    ) -> str:
        lines: list[str] = []
        if matrix_python:
            lines.append("UV_PYTHON: ${{ matrix.python }}")
        elif self.supports("action_caches") and (default_py := _default_python(spec)):
            lines.append(f'UV_PYTHON: "{default_py}"')
        if skip_native:
            lines.append(f'{_SKIP_NATIVE_SYNC_VAR}: "1"')
        if skip_tools:
            lines.append(f'{_SKIP_TOOLS_VAR}: "1"')
        elif skip_tools_expr:
            lines.append(f"{_SKIP_TOOLS_VAR}: {skip_tools_expr}")
        if sync_tools:
            lines.append(f"{_SYNC_TOOLS_VAR}: {','.join(sync_tools)}")
        lines.extend(self._var_lines(spec))
        env = "        env:\n" + "".join(f"          {line}\n" for line in lines)
        return (
            "      - name: Enter the workspace\n"
            + _if_line(condition)
            + (env if lines else "")
            + "        run: bash setup.sh github\n"
        )

    def _checkout_step(
        self,
        spec: CIWorkspaceSpec,
        trigger: CITriggerSpec,
        job: CIJobSpec,
    ) -> str:
        action = self._pins["checkout"]
        with_lines = [
            f"          {name}: {value}" for name, value in spec.checkout_inputs.items()
        ]
        if trigger.ref_input:
            with_lines.append(f"          ref: ${{{{ inputs.{trigger.ref_input} }}}}")
        if job.fetch == "full":
            with_lines.append("          fetch-depth: 0")
            # actions/checkout runs `git lfs fetch` before checkout when
            # `lfs: true` is set; combining it with `filter: blob:none`
            # breaks git-lfs pointer scanning (`Could not scan for Git LFS files`).
            if (
                "filter" not in spec.checkout_inputs
                and spec.checkout_inputs.get("lfs", "").strip().lower() != "true"
            ):
                with_lines.append("          filter: blob:none")
        elif job.fetch == "tags":
            with_lines.append("          fetch-tags: true")
        elif job.fetch:
            with_lines.append(f"          fetch-depth: {job.fetch}")
        if (
            "persist-credentials" not in spec.checkout_inputs
            and bool(job.isolated_command)
            and not job.pushes
            and not job.writes
            and not trigger.ref_input
        ):
            with_lines.append("          persist-credentials: false")
        if job.pushes and job.token != "job":
            secret = job.token_secret or "FORGE_TOKEN"
            if job.token_var and job.token_var != "FORGE_TOKEN":
                token = "${{ github.token }}" if self._kind == "github-actions" else ""
            else:
                token = (
                    f"${{{{ secrets.{secret} || github.token }}}}"
                    if self._kind == "github-actions"
                    else f"${{{{ secrets.{secret} }}}}"
                )
            if token:
                with_lines.append(f"          token: {token}")
        lines = [f"      - uses: {action}\n"]
        if with_lines:
            lines.append("        with:\n")
            lines.extend(line + "\n" for line in with_lines)
        return "".join(lines)

    def _workshop_config_step(
        self, spec: CIWorkspaceSpec, job: CIJobSpec, *, condition: str = ""
    ) -> str:
        if not spec.workshop_config_repo:
            return ""
        repo = spec.workshop_config_repo
        token_expr = (
            "${{ secrets.FORGE_TOKEN || github.token }}"
            if job.access in ("write", "admin")
            else "${{ github.token }}"
        )
        return (
            "      - name: Fetch workshop-config\n"
            + _if_line(condition)
            + "        shell: bash\n"
            "        env:\n"
            "          WORKSHOP_CONFIG_CACHE_DIR: ${{ runner.temp }}/workshop-config\n"
            f"          _WC_TOKEN: {token_expr}\n"
            "        run: |\n"
            "          _qual=$(printf '%s' \"$GITHUB_SERVER_URL\""
            " | sed -E 's|^https?://||; s|/$||; s|_|__U|g; s|-|__H|g;"
            " s|[^A-Za-z0-9_]|_|g'"
            " | tr '[:lower:]' '[:upper:]')\n"
            f'          _dest="$WORKSHOP_CONFIG_CACHE_DIR/$_qual/{repo}"\n'
            '          mkdir -p "$(dirname "$_dest")"\n'
            f'          _url="${{GITHUB_SERVER_URL%/}}/{repo}.git"\n'
            "          _origin=$(printf '%s' \"$GITHUB_SERVER_URL\""
            " | sed -E 's|^(https?://[^/]+).*|\\1|')\n"
            '          if [ ! -d "$_dest/.git" ]; then\n'
            '            if [ -n "${_WC_TOKEN:-}" ]; then\n'
            "              _b64=$(printf 'oauth2:%s' \"$_WC_TOKEN\""
            " | base64 | tr -d '\\r\\n')\n"
            "              GIT_CONFIG_COUNT=1 \\\n"
            '              GIT_CONFIG_KEY_0="http.${_origin}.extraHeader" \\\n'
            '              GIT_CONFIG_VALUE_0="AUTHORIZATION: Basic ${_b64}" \\\n'
            "              git -c credential.helper= clone --depth=1"
            ' "$_url" "$_dest" || true\n'
            "            else\n"
            "              git -c credential.helper= clone --depth=1"
            ' "$_url" "$_dest" || true\n'
            "            fi\n"
            "          fi\n"
            '          echo "WORKSHOP_CONFIG_CACHE_DIR=$WORKSHOP_CONFIG_CACHE_DIR"'
            ' >> "$GITHUB_ENV"\n'
        )

    def _verify_ref_step(self, spec: CIWorkspaceSpec, trigger: CITriggerSpec) -> str:
        if not trigger.ref_input:
            return ""
        branch = spec.default_branch or "main"
        return (
            "      - name: Verify ref is on default branch\n"
            "        shell: bash\n"
            "        env:\n"
            f"          TARGET_REF: ${{{{ inputs.{trigger.ref_input} }}}}\n"
            "        run: >-\n"
            f'          git fetch --no-tags origin "{branch}" &&\n'
            "          git merge-base --is-ancestor HEAD FETCH_HEAD ||\n"
            f'          (echo "refused: $TARGET_REF is not an ancestor of'
            f' {branch}" >&2; exit 1)\n'
        )

    def _collect_step(
        self, collect: ArtifactCollect, *, narrows_merge: bool = False
    ) -> str:
        action = self._pins["download"]
        tolerant = "        continue-on-error: true\n" if collect.tolerant else ""
        cond = collect.condition
        if narrows_merge and collect.publisher == "docs":
            cond = (
                _join_if_conditions([cond, _DOCS_NOT_SKIPPED])
                if cond
                else _DOCS_NOT_SKIPPED
            )
        return (
            f"      - uses: {action}\n" + _if_line(cond) + tolerant + "        with:\n"
            f"          pattern: {collect.name}*\n"
            f"          path: {collect.path}\n"
            "          merge-multiple: true\n"
        )

    def _publish_step(
        self,
        publish: ArtifactPublish,
        *,
        matrix: str = "",
        sharded: bool = False,
    ) -> str:
        action = self._pins["upload"]
        name = _artifact_name(publish.name, matrix=matrix, sharded=sharded)
        effective_if = publish.condition
        if publish.always:
            effective_if = (
                f"always() && ({effective_if})" if effective_if else "always()"
            )
        hidden = (
            "          include-hidden-files: true\n"
            if _has_hidden_path(publish.paths)
            else ""
        )
        retention = (
            f"          retention-days: {publish.retention_days}\n"
            if publish.retention_days
            else ""
        )
        return (
            f"      - uses: {action}\n" + _if_line(effective_if) + "        with:\n"
            f"          name: {name}\n"
            "          path: |\n"
            + "".join(f"            {path}\n" for path in publish.paths)
            + "          if-no-files-found: ignore\n"
            + hidden
            + retention
        )

    def _installs_step(self, packages: tuple[str, ...]) -> str:
        if not packages:
            return ""
        return (
            "      - name: System packages\n"
            "        run: sudo apt-get update -q && sudo apt-get install"
            f" -y -q {' '.join(packages)}\n"
        )

    def _driver_step(self, prog: str, trigger: CITriggerSpec) -> str:
        if not any(item.name == "workshop" for item in trigger.inputs):
            return ""
        return (
            "      - name: Pin the driver\n"
            "        shell: bash\n"
            "        env:\n"
            "          WORKSHOP_DRIVER: ${{ inputs.workshop }}\n"
            f'        run: {prog} release.driver --workshop="$WORKSHOP_DRIVER"\n'
        )

    def _grants(self, job: CIJobSpec) -> str:
        if self._kind != "github-actions":
            return ""
        perms: list[tuple[str, str]] = []
        seen: set[str] = set()

        def add(key: str, value: str) -> None:
            if key not in seen:
                seen.add(key)
                perms.append((key, value))

        if not job.host_only:
            if job.publishes_index or (job.access == "write" and job.oidc_audiences):
                add("id-token", "write")
            if job.writes:
                add("contents", "write")
            if job.dispatches:
                add("actions", "write")
        for key, value in job.host_permissions:
            add(key, value)
        if "contents" not in seen:
            perms.insert(0, ("contents", "read"))
            seen.add("contents")
        return "    permissions:\n" + "".join(
            f"      {key}: {value}\n" for key, value in perms
        )

    def _credential_env_lines(
        self,
        trigger: CITriggerSpec,
        job: CIJobSpec,
        *,
        isolated: bool,
        prog: str = "fm",
    ) -> list[str]:
        lines: list[str] = []
        seen_vars: set[str] = set()

        def add_env(var: str, value: str) -> None:
            if var not in seen_vars:
                seen_vars.add(var)
                lines.append(f"{var}: {value}")

        if job.token == "job":
            add_env("FORGE_TOKEN", "${{ secrets.GITHUB_TOKEN }}")
        elif job.token == "repository":
            var = job.token_var or "FORGE_TOKEN"
            secret = job.token_secret or "FORGE_TOKEN"
            if job.token_var and job.token_var != "FORGE_TOKEN":
                add_env(var, f"${{{{ secrets.{secret} }}}}")
            else:
                add_env(
                    var,
                    f"${{{{ secrets.{secret} || secrets.GITHUB_TOKEN }}}}",
                )
        elif job.token == "secret":
            var = job.token_var or "FORGE_TOKEN"
            secret = job.token_secret or "FORGE_TOKEN"
            add_env(var, f"${{{{ secrets.{secret} }}}}")
        elif job.token == "admin":
            var = job.token_var or "FORGE_ADMIN_TOKEN"
            secret = job.token_secret or "FORGE_ADMIN_TOKEN"
            add_env(var, f"${{{{ secrets.{secret} }}}}")

        if job.publishes_index:
            secret = (
                "PYPI_TOKEN" if self._kind == "github-actions" else "UV_PUBLISH_TOKEN"
            )
            add_env("UV_PUBLISH_TOKEN", f"${{{{ secrets.{secret} }}}}")

        for cred in job.credentials:
            add_env(cred.env_var, f"${{{{ secrets.{cred.secret_name} }}}}")

        for var_name in job.vars:
            add_env(var_name, f"${{{{ vars.{var_name} }}}}")

        if isolated:
            if trigger.ref_input:
                add_env("TARGET_REF", f"${{{{ inputs.{trigger.ref_input} }}}}")
            if job.isolated_override_env:
                add_env(job.isolated_override_env, "${{ inputs.workshop }}")
            if job.pushes:
                ident = prog or "fm"
                add_env("GIT_COMMITTER_NAME", ident)
                add_env("GIT_COMMITTER_EMAIL", f"{ident}@{ident}.invalid")
        return lines

    def _env_block(self, lines: Sequence[str]) -> str:
        if not lines:
            return ""
        return "        env:\n" + "".join(f"          {line}\n" for line in lines)

    def _needs_due(self, trigger: CITriggerSpec, spec: CIWorkspaceSpec) -> bool:
        return "schedule" in trigger.events and trigger.name in spec.due_triggers

    def _narrows_trigger(self, trigger: CITriggerSpec, spec: CIWorkspaceSpec) -> bool:
        return "pull_request" in trigger.events and _narrows(spec)

    def _dynamic_shards(self, trigger: CITriggerSpec, spec: CIWorkspaceSpec) -> bool:
        return (
            self.supports("matrix_dynamic")
            and "pull_request" in trigger.events
            and (
                (
                    _carries_shards(spec)
                    and (spec.selection_enabled or spec.affected_legs)
                )
                or bool(spec.optional_runners)
            )
        )

    def _uses_legs_job(self, trigger: CITriggerSpec, spec: CIWorkspaceSpec) -> bool:
        return self.supports("matrix_dynamic") and (
            self._narrows_trigger(trigger, spec) or self._dynamic_shards(trigger, spec)
        )

    def _static_pr_narrow(self, trigger: CITriggerSpec, spec: CIWorkspaceSpec) -> bool:
        return (not self.supports("matrix_dynamic")) and self._narrows_trigger(
            trigger, spec
        )

    def _skip_main_check(self, trigger: CITriggerSpec, spec: CIWorkspaceSpec) -> bool:
        return spec.main_check == "never" and any(
            other.inherits == trigger.name and "push" in other.events
            for other in spec.triggers
        )

    def _narrows_merge(self, trigger: CITriggerSpec, spec: CIWorkspaceSpec) -> bool:
        return (
            self._dynamic_shards(trigger, spec)
            and spec.affected_legs
            and any(
                other.inherits == trigger.name and "push" in other.events
                for other in spec.triggers
            )
        )

    def _legs_job(self, spec: CIWorkspaceSpec, *, skip_push: bool = False) -> str:
        runners = list(spec.runners)
        narrowed = list(spec.pull_request_runners)
        pythons = list(spec.gate_pythons)
        sharded = _carries_shards(spec)
        remapped = _needs_runs_on_remapping(
            (*spec.runners, *spec.optional_runners), spec.runner_labels
        )
        full = _matrix_literal(
            runners,
            pythons,
            _shards(spec.shards, runners),
            sharded=sharded,
            runner_labels=spec.runner_labels,
            include_runs_on=remapped,
        )
        pull = _matrix_literal(
            narrowed,
            pythons,
            _shards(spec.pull_request_shards, narrowed),
            sharded=sharded,
            runner_labels=spec.runner_labels,
            include_runs_on=remapped,
        )
        narrowed_event = (
            "github.event_name == 'pull_request' && !contains("
            f"github.event.pull_request.labels.*.name, '{spec.every_runner_label}')"
        )
        push_guard = f"    if: {_NOT_MAIN_PUSH}\n" if skip_push else ""
        perms = (
            "    permissions:\n      contents: read\n"
            if self._kind == "github-actions"
            else ""
        )
        first_runs_on = _runs_on_yaml(runners[0], spec.runner_labels)
        return (
            _comment(
                "The check legs' matrix, two literals: a pull request's runners"
                f" and every runner. A pull request without the"
                f" {spec.every_runner_label} label takes the first, every other"
                " run the second, and the check job reads the pick from this"
                " job's output.",
                "  ",
            )
            + "  legs:\n"
            + push_guard
            + perms
            + f"    runs-on: {first_runs_on}\n"
            + (
                f"    timeout-minutes: {spec.timeout_minutes}\n"
                if spec.timeout_minutes is not None
                else ""
            )
            + "    outputs:\n"
            + "      matrix: ${{ steps.legs.outputs.matrix }}\n"
            + "    steps:\n"
            + "      - id: legs\n"
            + "        env:\n"
            + f"          LEGS: ${{{{ {narrowed_event} && '{pull}' || '{full}' }}}}\n"
            + '        run: echo "matrix=$LEGS" >> "$GITHUB_OUTPUT"\n'
        )

    def _dynamic_legs_job(
        self,
        spec: CIWorkspaceSpec,
        trigger: CITriggerSpec,
        *,
        skip_push: bool = False,
        narrows_merge: bool = False,
    ) -> str:
        first = _runs_on_yaml(spec.runners[0], spec.runner_labels)
        lines = [
            _comment(
                "Decide each check leg's shard count from its selected test items."
                " A leg whose selected items fit in fewer shards than [ci] shards"
                " starts only the shards it needs; the planned counts are written"
                " on the run's plan ref for the gate job's fold.",
                "  ",
            ),
            "  legs:\n",
        ]
        if skip_push:
            lines.append(f"    if: {_NOT_MAIN_PUSH}\n")
        if self._kind == "github-actions":
            lines.append("    permissions:\n      contents: write\n")
        lines.extend(
            [
                f"    runs-on: {first}\n",
                *(
                    [f"    timeout-minutes: {spec.timeout_minutes}\n"]
                    if spec.timeout_minutes is not None
                    else []
                ),
                "    outputs:\n",
                "      matrix: ${{ steps.legs.outputs.matrix }}\n",
                "      skip_check: ${{ steps.legs.outputs.skip_check }}\n",
                "      skip_docs: ${{ steps.legs.outputs.skip_docs }}\n",
                *(
                    ["      skip_merge: ${{ steps.legs.outputs.skip_merge }}\n"]
                    if narrows_merge
                    else []
                ),
                "    steps:\n",
                self._checkout_step(
                    spec,
                    trigger,
                    CIJobSpec(name="legs", trigger=trigger.name, fetch="full"),
                ),
            ]
        )
        lines.append(
            self._workshop_config_step(
                spec, CIJobSpec(name="legs", trigger=trigger.name)
            )
        )
        lines.append(self._setup_uv_step(spec))
        lines.append(self._uv_cache_restore_step(spec, matrix_python=False))
        lines.append(
            self._enter_step(
                spec, matrix_python=False, skip_native=True, skip_tools=True
            )
        )
        lines.extend(
            [
                "      - id: legs\n",
                "        name: Plan check legs\n",
                "        env:\n",
                "          LIVERY_SKIP_RUNNERS: ${{ vars.LIVERY_SKIP_RUNNERS }}\n",
                f"        run: {spec.prog} ci.legs --trigger={trigger.name}"
                ' --output="$GITHUB_OUTPUT"\n',
            ]
        )
        return "".join(lines)

    def _due_job(self, spec: CIWorkspaceSpec, trigger: CITriggerSpec) -> str:
        first = _runs_on_yaml(spec.runners[0], spec.runner_labels)
        targets = [job.name for job in trigger.jobs]
        lines = [
            _comment(
                "Decide which scheduled jobs are due on this run. A job whose"
                " tasks are off cadence or whose if-changed head has not moved"
                " since the last verdict does not start; a dispatch by hand runs"
                " regardless.",
                "  ",
            ),
            "  due:\n",
            *(
                ["    permissions:\n      contents: read\n"]
                if self._kind == "github-actions"
                else []
            ),
            f"    runs-on: {first}\n",
            *(
                [f"    timeout-minutes: {spec.timeout_minutes}\n"]
                if spec.timeout_minutes is not None
                else []
            ),
            "    outputs:\n",
            *(
                f"      {name}: ${{{{ steps.due.outputs.{name} }}}}\n"
                for name in targets
            ),
            "    steps:\n",
            self._checkout_step(
                spec, trigger, CIJobSpec(name="due", trigger=trigger.name)
            ),
        ]
        lines.append(
            self._workshop_config_step(
                spec, CIJobSpec(name="due", trigger=trigger.name)
            )
        )
        lines.append(self._setup_uv_step(spec))
        lines.append(self._uv_cache_restore_step(spec, matrix_python=False))
        lines.append(
            self._enter_step(
                spec, matrix_python=False, skip_native=True, skip_tools=True
            )
        )
        lines.extend(
            [
                "      - id: due\n",
                "        name: Check due tasks\n",
                f"        run: {spec.prog} ci.due --trigger={trigger.name}"
                ' --output="$GITHUB_OUTPUT"\n',
            ]
        )
        return "".join(lines)

    def _call_step(
        self, prog: str, trigger: CITriggerSpec, job: CIJobSpec, *, shard: bool
    ) -> str:
        call = f"{prog} ci.run --trigger={trigger.name} --job={job.name}"
        if job.matrix in ("legs", "declared"):
            passed = '          --shard="${{ matrix.shard }}"\n' if shard else ""
            return (
                "        run: >-\n"
                f"          {call}\n"
                '          --os="${{ matrix.os }}" --python="${{ matrix.python }}"\n'
                + passed
            )
        if job.matrix == "pythons":
            return (
                f"        run: >-\n          {call}\n"
                '          --python="${{ matrix.python }}"\n'
            )
        return f"        run: {call}\n"

    def _isolated_run_line(self, spec: CIWorkspaceSpec, job: CIJobSpec) -> str:
        has_override = bool(job.isolated_override_env and job.isolated_override_command)
        if has_override:
            var = job.isolated_override_env
            cmd = (
                f'if [ -n "${{{var}:-}}" ]; then '
                f"{job.isolated_override_command}; else "
                f"{job.isolated_command}; fi"
            )
        else:
            cmd = job.isolated_command
        if self.supports("action_caches"):
            needs_bash = has_override or " && " in cmd or "$_t1" in cmd
            shell = "        shell: bash\n" if needs_bash else ""
            if ": " in cmd or "\n" in cmd:
                indented = "\n".join(f"          {line}" for line in cmd.splitlines())
                return f"{shell}        run: |\n{indented}\n"
            return f"{shell}        run: {cmd}\n"
        # Self-hosted / Gitea runners skip setup-uv and Tier-1 isolated jobs
        # never source setup.sh; bootstrap uv at the locked pin inline so each
        # job keeps one run step and works on bare runners.
        pin = spec.uv_pin
        installer = (
            f"https://astral.sh/uv/{pin}/install.sh"
            if pin
            else "https://astral.sh/uv/install.sh"
        )
        uv_dir = "${FOOTMAN_DATA_DIR:-$HOME/.local/share/footman}/uv/" + (pin or "any")
        return (
            "        shell: bash\n"
            "        run: |\n"
            "          if ! command -v uv >/dev/null 2>&1; then\n"
            f'            _uv_dir="{uv_dir}"\n'
            '            if [ ! -x "$_uv_dir/uv" ]; then\n'
            f"              curl -LsSf {installer} |\n"
            '                env UV_UNMANAGED_INSTALL="$_uv_dir" sh >&2\n'
            "            fi\n"
            '            export PATH="$_uv_dir:$PATH"\n'
            "          fi\n"
            f"          {cmd}\n"
        )

    def _warm_cache_job(
        self,
        spec: CIWorkspaceSpec,
        trigger: CITriggerSpec,
        *,
        narrows_merge: bool = False,
    ) -> str:
        """Render the lightweight ``main``-only cache warming job."""
        if not self.supports("action_caches") or not spec.runners:
            return ""
        runners = tuple(spec.runners)
        default_py = _default_python(spec)
        warm_pythons = tuple(spec.gate_pythons) or ((default_py,) if default_py else ())
        matrix_python = bool(warm_pythons)
        remapped = _needs_runs_on_remapping(runners, spec.runner_labels)
        tool_miss = "steps.tool-cache-check.outputs.cache-hit != 'true'"
        uv_miss = "steps.uv-cache-check.outputs.cache-hit != 'true'"
        any_miss = f"{tool_miss} || {uv_miss}"
        warm_job = CIJobSpec(
            name="warm-cache",
            trigger=trigger.name,
            matrix="declared" if matrix_python else "runners",
            runners=runners,
            pythons=warm_pythons,
        )
        warm_if = (
            f"{_MAIN_PUSH} && !contains(needs.legs.outputs.skip_merge, ',warm-cache,')"
            if narrows_merge
            else _MAIN_PUSH
        )
        lines = [
            _comment(
                "Keep main's toolroom and uv caches warm across every [ci]"
                " runner so pull requests and queue runs restore read-only"
                " without cache misses. Exits after lookup-only checks when"
                " both primary keys already hit.",
                "  ",
            ),
            "  warm-cache:\n",
            f"    if: {warm_if}\n",
            *(["    needs: [legs]\n"] if narrows_merge else []),
            "    permissions:\n      contents: read\n",
            "    strategy:\n      fail-fast: false\n      matrix:\n",
        ]
        if remapped:
            lines.append("        include:\n")
            for os_label in runners:
                runs_on_val = _runs_on_yaml(os_label, spec.runner_labels)
                if warm_pythons:
                    for python in warm_pythons:
                        lines.append(
                            f"          - {{os: {os_label}, runs_on: {runs_on_val},"
                            f' python: "{python}"}}\n'
                        )
                else:
                    lines.append(
                        f"          - {{os: {os_label}, runs_on: {runs_on_val}}}\n"
                    )
            lines.append("    runs-on: ${{ matrix.runs_on }}\n")
        else:
            lines.append(f"        os: [{_csv(runners)}]\n")
            if warm_pythons:
                lines.append(f"        python: [{_csv(warm_pythons, quoted=True)}]\n")
            lines.append("    runs-on: ${{ matrix.os }}\n")
        if spec.timeout_minutes is not None:
            lines.append(f"    timeout-minutes: {spec.timeout_minutes}\n")
        lines.append("    steps:\n")
        lines.append(self._checkout_step(spec, trigger, warm_job))
        lines.append(
            self._store_cache_step(spec, step_id="tool-cache-check", lookup_only=True)
        )
        lines.append(
            self._uv_cache_restore_step(
                spec,
                matrix_python=matrix_python,
                step_id="uv-cache-check",
                lookup_only=True,
            )
        )
        lines.append(self._windows_bash_step(spec, warm_job, condition=any_miss))
        lines.append(self._workshop_config_step(spec, warm_job, condition=any_miss))
        lines.append(self._setup_uv_step(spec, condition=any_miss))
        lines.append(self._store_cache_step(spec, condition=tool_miss))
        lines.append(
            self._uv_cache_restore_step(
                spec, matrix_python=matrix_python, condition=any_miss
            )
        )
        lines.append(
            self._enter_step(
                spec,
                matrix_python=matrix_python,
                skip_native=True,
                skip_tools_expr=(
                    "${{ steps.tool-cache-check.outputs.cache-hit == 'true'"
                    " && '1' || '' }}"
                ),
                condition=any_miss,
            )
        )
        lines.extend(
            [
                "      - name: Prepare caches for save\n",
                f"        if: {any_miss}\n",
                f"        run: {spec.prog} ci.cache.prepare\n",
            ]
        )
        lines.append(self._store_cache_save_step(spec, condition=tool_miss))
        lines.append(
            self._uv_cache_save_step(
                spec, matrix_python=matrix_python, condition=uv_miss
            )
        )
        return "".join(lines)

    def _render_job(
        self,
        spec: CIWorkspaceSpec,
        trigger: CITriggerSpec,
        job: CIJobSpec,
        *,
        always_jobs: frozenset[str] = frozenset(),
        cache_save_condition: str = "",
        narrows_merge: bool = False,
    ) -> str:
        runners = list(spec.runners)
        first = _runs_on_yaml(runners[0], spec.runner_labels)
        lines = [_comment(job.note, "  "), f"  {job.name}:\n"]

        needs = list(job.needs)
        if self._needs_due(trigger, spec):
            needs = ["due", *needs]
        if job.matrix == "legs" and self._uses_legs_job(trigger, spec):
            needs = ["legs", *needs]
        if (
            job.name == "docs"
            and self._dynamic_shards(trigger, spec)
            and "legs" not in needs
        ):
            needs = ["legs", *needs]
        if (
            job.always
            and self._dynamic_shards(trigger, spec)
            and "check" in needs
            and "legs" not in needs
        ):
            needs = ["legs", *needs]
        merge_narrowed = narrows_merge and job.event_filter == _MAIN_PUSH
        if merge_narrowed and "legs" not in needs:
            needs = ["legs", *needs]

        conditions: list[str] = []
        if job.always:
            conditions.append("always()")
        elif any(need in always_jobs for need in needs):
            if "always()" not in job.if_condition:
                conditions.append("always()")
            for need in needs:
                if f"needs.{need}.result" not in job.if_condition:
                    conditions.append(f"needs.{need}.result == 'success'")
        if job.if_condition:
            conditions.append(job.if_condition)
        if job.event_filter:
            conditions.append(job.event_filter)
        if merge_narrowed:
            conditions.append(
                f"!contains(needs.legs.outputs.skip_merge, ',{job.name},')"
            )
        if self._needs_due(trigger, spec):
            conditions.append(f"needs.due.outputs.{job.name} == 'true'")
        if job.matrix == "legs" and self._skip_main_check(trigger, spec):
            conditions.append(_NOT_MAIN_PUSH)
        if job.matrix == "legs" and self._static_pr_narrow(trigger, spec):
            conditions.append(
                "(github.event_name != 'pull_request'"
                " || contains(github.event.pull_request.labels.*.name,"
                f" '{spec.every_runner_label}')"
                " || matrix.pr_runner == true)"
            )
        if job.matrix == "legs" and self._dynamic_shards(trigger, spec):
            conditions.append("needs.legs.outputs.skip_check != 'true'")
        if job.name == "docs" and self._dynamic_shards(trigger, spec):
            if self._skip_main_check(trigger, spec) and not narrows_merge:
                conditions.append(
                    f"always() && !cancelled() && (({_MAIN_PUSH})"
                    " || (needs.legs.result == 'success'"
                    f" && {_DOCS_NOT_SKIPPED}))"
                )
            else:
                conditions.append(_DOCS_NOT_SKIPPED)
        if conditions:
            lines.append(f"    if: {_join_if_conditions(conditions)}\n")

        if needs:
            lines.append(f"    needs: [{', '.join(needs)}]\n")

        lines.append(self._grants(job))
        if self.supports("environments") and job.environment:
            env_name = spec.environments.get(job.environment, job.environment)
            if job.environment_url:
                lines.append(
                    "    environment:\n"
                    f"      name: {env_name}\n"
                    f"      url: {job.environment_url}\n"
                )
            else:
                lines.append(f"    environment: {env_name}\n")
        if job.concurrency is not None and self.supports("concurrency"):
            lines.append(_render_concurrency(job.concurrency, indent="    "))

        if job.matrix == "legs":
            gate = list(spec.gate_pythons)
            static_pr_narrow = self._static_pr_narrow(trigger, spec)
            if self._uses_legs_job(trigger, spec):
                remapped = _needs_runs_on_remapping(
                    (*spec.runners, *spec.optional_runners), spec.runner_labels
                )
                runs_on_expr = (
                    "${{ matrix.runs_on }}" if remapped else "${{ matrix.os }}"
                )
                lines.append(
                    "    strategy:\n      fail-fast: false\n"
                    "      matrix: ${{ fromJSON(needs.legs.outputs.matrix) }}\n"
                    f"    runs-on: {runs_on_expr}\n"
                )
            elif (
                _carries_shards(spec)
                or _needs_runs_on_remapping(runners, spec.runner_labels)
                or static_pr_narrow
            ):
                remapped = _needs_runs_on_remapping(runners, spec.runner_labels)
                pr_set = set(spec.pull_request_runners)
                lines.append("    strategy:\n      fail-fast: false\n      matrix:\n")
                lines.append("        include:\n")
                counts = _shards(spec.shards, runners)
                for os_label, python, shard in _matrix_entries(runners, gate, counts):
                    runs_on_part = (
                        f", runs_on: {_runs_on_yaml(os_label, spec.runner_labels)}"
                        if remapped
                        else ""
                    )
                    pr_part = (
                        f", pr_runner: {'true' if os_label in pr_set else 'false'}"
                        if static_pr_narrow
                        else ""
                    )
                    tail = f", shard: {shard}" if shard else ""
                    lines.append(
                        f"          - {{os: {os_label}{runs_on_part},"
                        f' python: "{python}"{pr_part}{tail}}}\n'
                    )
                runs_on_expr = (
                    "${{ matrix.runs_on }}" if remapped else "${{ matrix.os }}"
                )
                lines.append(f"    runs-on: {runs_on_expr}\n")
            else:
                lines.append(
                    "    strategy:\n      fail-fast: false\n      matrix:\n"
                    f"        os: [{_csv(runners)}]\n"
                    f"        python: [{_csv(gate, quoted=True)}]\n"
                    "    runs-on: ${{ matrix.os }}\n"
                )
        elif job.matrix == "pythons":
            pythons = _csv(list(spec.python_versions), quoted=True)
            lines.append(
                "    strategy:\n      fail-fast: false\n      matrix:\n"
                f"        python: [{pythons}]\n    runs-on: {first}\n"
            )
        elif job.matrix == "runners":
            if _needs_runs_on_remapping(job.runners, spec.runner_labels):
                lines.append("    strategy:\n      fail-fast: false\n      matrix:\n")
                lines.append("        include:\n")
                for os_label in job.runners:
                    runs_on_val = _runs_on_yaml(os_label, spec.runner_labels)
                    lines.append(
                        f"          - {{os: {os_label}, runs_on: {runs_on_val}}}\n"
                    )
                lines.append("    runs-on: ${{ matrix.runs_on }}\n")
            else:
                lines.append(
                    "    strategy:\n      fail-fast: false\n      matrix:\n"
                    f"        os: [{_csv(job.runners)}]\n"
                    "    runs-on: ${{ matrix.os }}\n"
                )
        elif job.matrix == "declared":
            if _needs_runs_on_remapping(job.runners, spec.runner_labels):
                lines.append("    strategy:\n      fail-fast: false\n      matrix:\n")
                lines.append("        include:\n")
                for os_label in job.runners:
                    runs_on_val = _runs_on_yaml(os_label, spec.runner_labels)
                    for python in job.pythons:
                        lines.append(
                            f"          - {{os: {os_label}, runs_on: {runs_on_val},"
                            f' python: "{python}"}}\n'
                        )
                lines.append("    runs-on: ${{ matrix.runs_on }}\n")
            else:
                lines.append(
                    "    strategy:\n      fail-fast: false\n      matrix:\n"
                    f"        os: [{_csv(job.runners)}]\n"
                    f"        python: [{_csv(job.pythons, quoted=True)}]\n"
                    "    runs-on: ${{ matrix.os }}\n"
                )
        else:
            lines.append(f"    runs-on: {first}\n")

        if spec.timeout_minutes is not None:
            lines.append(f"    timeout-minutes: {spec.timeout_minutes}\n")
        if job.outputs:
            lines.append("    outputs:\n")
            for out_key, out_val in job.outputs:
                lines.append(f"      {out_key}: {out_val}\n")
        lines.append("    steps:\n")
        if job.host_only:
            for host_step in job.host_steps:
                lines.append(_render_host_step(host_step, narrows_merge=narrows_merge))
            return "".join(lines)

        lines.append(self._checkout_step(spec, trigger, job))
        lines.append(self._windows_bash_step(spec, job))
        lines.append(self._workshop_config_step(spec, job))
        lines.append(self._verify_ref_step(spec, trigger))
        lines.append(self._setup_uv_step(spec))
        for collect in job.collects:
            lines.append(self._collect_step(collect, narrows_merge=narrows_merge))

        if job.isolated_command:
            if job.step_id:
                lines.append(f"      - id: {job.step_id}\n")
                lines.append(f"        name: {job.step or job.name.capitalize()}\n")
            else:
                lines.append(f"      - name: {job.step or job.name.capitalize()}\n")
            lines.append(
                self._env_block(
                    self._credential_env_lines(
                        trigger, job, isolated=True, prog=spec.prog
                    )
                )
            )
            lines.append(self._isolated_run_line(spec, job))
            for host_step in job.host_steps:
                lines.append(_render_host_step(host_step, narrows_merge=narrows_merge))
            return "".join(lines)

        lines.append(self._installs_step(job.installs))
        matrix_python = job.matrix in ("legs", "pythons", "declared")
        save_subset = (
            bool(cache_save_condition)
            and job.tool_cache == "subset"
            and bool(job.tool_subset)
        )
        save_conan = bool(cache_save_condition) and job.conan_cache
        save_job_cache = bool(cache_save_condition) and bool(job.cache_dir)
        lines.append(self._uv_cache_restore_step(spec, matrix_python=matrix_python))
        lines.append(
            self._store_cache_step(
                spec, job, step_id="tool-cache" if save_subset else ""
            )
        )
        if job.conan_cache:
            lines.append(
                self._conan_cache_step(
                    spec, step_id="conan-cache" if save_conan else ""
                )
            )
        if job.cache_dir:
            lines.append(
                self._job_cache_step(
                    job, step_id=f"{job.name}-cache" if save_job_cache else ""
                )
            )
        skip_native = (
            job.skip_native_sync
            if job.skip_native_sync is not None
            else (
                job.name in _NO_NATIVE_JOBS and not job.conan_cache and not job.matrix
            )
        )
        lines.append(
            self._enter_step(
                spec,
                matrix_python=matrix_python,
                skip_native=skip_native,
                skip_tools=job.tool_cache == "none",
                sync_tools=job.tool_subset if job.tool_cache == "subset" else (),
            )
        )
        lines.append(self._driver_step(spec.prog, trigger))
        if job.step_id:
            lines.append(f"      - id: {job.step_id}\n")
            lines.append(f"        name: {job.step or job.name.capitalize()}\n")
        else:
            lines.append(f"      - name: {job.step or job.name.capitalize()}\n")
        lines.append(
            self._env_block(self._credential_env_lines(trigger, job, isolated=False))
        )
        sharded = job.matrix == "legs" and _carries_shards(spec)
        lines.append(self._call_step(spec.prog, trigger, job, shard=sharded))
        if save_subset:
            lines.append(
                self._store_cache_save_step(
                    spec,
                    job,
                    condition=(
                        f"{cache_save_condition}"
                        " && steps.tool-cache.outputs.cache-hit != 'true'"
                    ),
                )
            )
        if save_conan:
            lines.append(
                self._conan_cache_save_step(
                    spec,
                    condition=(
                        f"{cache_save_condition}"
                        " && steps.conan-cache.outputs.cache-hit != 'true'"
                    ),
                )
            )
        if save_job_cache:
            lines.append(
                self.cache_save_step(
                    job.name,
                    job.cache_dir,
                    condition=(
                        f"{cache_save_condition}"
                        f" && steps.{job.name}-cache.outputs.cache-hit != 'true'"
                    ),
                )
            )
        for publish in job.publishes:
            lines.append(
                self._publish_step(publish, matrix=job.matrix, sharded=sharded)
            )
        for host_step in job.host_steps:
            lines.append(_render_host_step(host_step, narrows_merge=narrows_merge))
        return "".join(lines)

    def _render_workflow(self, spec: CIWorkspaceSpec, workflow: str) -> str:
        owners_all = tuple(
            trigger for trigger in spec.triggers if trigger.workflow == workflow
        )
        lines = [f"name: {workflow.removesuffix('.yml')}\n\n"]
        for trigger in owners_all:
            lines.append(_comment(trigger.note))
        lines.append("on:\n")
        for event in _EVENT_ORDER:
            owners = [trigger for trigger in owners_all if event in trigger.events]
            if not owners:
                continue
            if event == "pull_request":
                types = _csv(owners[0].pull_request_types)
                lines.append(f"  pull_request:\n    types: [{types}]\n")
            elif event == "pull_request_target":
                types = _csv(owners[0].pull_request_types)
                lines.append(f"  pull_request_target:\n    types: [{types}]\n")
            elif event == "push":
                if spec.queue_batch_branches and any(
                    trigger.trust == "untrusted" for trigger in owners_all
                ):
                    lines.append("  push:\n    branches: [main, 'livery-queue/**']\n")
                else:
                    lines.append("  push:\n    branches: [main]\n")
                push_paths = tuple(
                    dict.fromkeys(path for owner in owners for path in owner.push_paths)
                )
                if push_paths:
                    lines.append("    paths:\n")
                    for pattern in push_paths:
                        lines.append(f'      - "{pattern}"\n')
            elif event == "schedule":
                lines.append(f'  schedule:\n    - cron: "{owners[0].cron}"\n')
            elif event == "workflow_run":
                self.require("workflow_run", reason=f"workflow {workflow}")
                wf_filter = owners[0].workflow_run
                if wf_filter is None:
                    raise Unsupported(
                        f"workflow {workflow} declares workflow_run without a filter"
                    )
                wf_names = _csv(wf_filter.workflows, quoted=True)
                wf_types = _csv(wf_filter.types)
                lines.append(
                    f"  workflow_run:\n"
                    f"    workflows: [{wf_names}]\n"
                    f"    types: [{wf_types}]\n"
                )
                if wf_filter.branches:
                    lines.append(f"    branches: [{_csv(wf_filter.branches)}]\n")
            else:
                inputs = owners[0].inputs
                if not inputs:
                    lines.append("  workflow_dispatch:\n")
                    continue
                lines.append("  workflow_dispatch:\n    inputs:\n")
                for item in inputs:
                    lines.append(f"      {item.name}:\n")
                    lines.append(f"        description: {item.description}\n")
                    lines.append(
                        f"        required: {'true' if item.required else 'false'}\n"
                    )
                    if not item.required:
                        lines.append(f'        default: "{item.default}"\n')

        wf_events = frozenset(
            event for trigger in owners_all for event in trigger.events
        )
        wf_concurrency = next(
            (
                trigger.concurrency
                for trigger in owners_all
                if trigger.concurrency is not None
            ),
            None,
        )
        if (
            wf_concurrency is None
            and "pull_request" in wf_events
            and self.supports("concurrency")
        ):
            wf_concurrency = ConcurrencySpec(
                group=(
                    "${{ github.workflow }}-"
                    "${{ github.event.pull_request.number || github.run_id }}"
                ),
                cancel_in_progress=True,
            )
        if wf_concurrency is not None and self.supports("concurrency"):
            lines.append("\n" + _render_concurrency(wf_concurrency, indent=""))

        if "push" in wf_events:
            cache_save_condition = _MAIN_PUSH
        elif "schedule" in wf_events and "pull_request" not in wf_events:
            cache_save_condition = "github.event_name == 'schedule'"
        else:
            cache_save_condition = ""

        always_jobs = frozenset(
            item.name for owner in owners_all for item in owner.jobs if item.always
        )
        narrows_merge = any(self._narrows_merge(owner, spec) for owner in owners_all)
        lines.append("\njobs:\n")
        for trigger in owners_all:
            if self._needs_due(trigger, spec):
                lines.append(self._due_job(spec, trigger))
            for job in trigger.jobs:
                if job.matrix == "legs" and self._uses_legs_job(trigger, spec):
                    skip_push = self._skip_main_check(trigger, spec)
                    if self._dynamic_shards(trigger, spec):
                        lines.append(
                            self._dynamic_legs_job(
                                spec,
                                trigger,
                                skip_push=skip_push and not narrows_merge,
                                narrows_merge=narrows_merge,
                            )
                        )
                    else:
                        lines.append(self._legs_job(spec, skip_push=skip_push))
                lines.append(
                    self._render_job(
                        spec,
                        trigger,
                        job,
                        always_jobs=always_jobs,
                        cache_save_condition=cache_save_condition,
                        narrows_merge=narrows_merge,
                    )
                )
        has_workspace_job = any(
            not job.host_only and not job.isolated_command
            for trigger in owners_all
            for job in trigger.jobs
        )
        if (
            self.supports("action_caches")
            and "push" in wf_events
            and "pull_request" in wf_events
            and has_workspace_job
        ):
            push_trigger = next(
                (t for t in owners_all if "push" in t.events), owners_all[0]
            )
            lines.append(
                self._warm_cache_job(spec, push_trigger, narrows_merge=narrows_merge)
            )
        return "".join(lines)


class GithubActionsHost(_ActionsHostBase):
    """GitHub Actions CI-host backend."""

    _kind: CIHostKind = "github-actions"
    _dir_prefix: str = ".github/workflows"
    _capabilities: frozenset[CICapability] = frozenset(
        {
            "environments",
            "oidc",
            "workflow_run",
            "concurrency",
            "matrix_dynamic",
            "action_caches",
            "pages_deploy",
            "scoped_secrets",
        }
    )
    _pins: Mapping[str, str] = GITHUB_ACTIONS_PINS

    def secret_scope_kind(self) -> str:
        return "environment"

    def default_token_source(self) -> str:
        return "GITHUB_TOKEN"


class GiteaActionsHost(_ActionsHostBase):
    """Gitea Actions CI-host backend."""

    _kind: CIHostKind = "gitea-actions"
    _dir_prefix: str = ".gitea/workflows"
    _capabilities: frozenset[CICapability] = frozenset(
        {
            "workflow_run",
            "concurrency",
        }
    )
    _pins: Mapping[str, str] = GITEA_ACTIONS_PINS

    def secret_scope_kind(self) -> str:
        return "repository"

    def default_token_source(self) -> str:
        return "GITEA_TOKEN"
