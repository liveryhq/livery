"""GitLab CI backend for GitLab 18.2 Free/CE or later.

Compiles a [livery.ci.PipelineSpec][] into `.gitlab-ci.yml` with typed
`spec: inputs:` bound exclusively into `variables:`, interruptible
auto-cancellation, guarded `rules: changes:` compacted to at most 50
patterns, single-job `pages: { publish: }`, native caches, `id_tokens:`,
`resource_group:`, and `strategy: mirror` child pipeline triggers.
[livery.ci.GitlabCI.render_child][] emits dynamic child pipeline YAML.
"""

from __future__ import annotations

import json
import re

from livery.ci._errors import CIError, ExpressionError, Unsupported
from livery.ci._expr import (
    Always,
    And,
    Coalesce,
    Condition,
    Contains,
    DefaultToken,
    EnvRef,
    Eq,
    EventRef,
    ExprValue,
    FormatExpr,
    HashFiles,
    IfElse,
    In,
    InputRef,
    LiteralVal,
    MatrixRef,
    Ne,
    NeedResultRef,
    Not,
    Or,
    OutputRef,
    RunnerRef,
    SecretRef,
    StepOutputRef,
    VarRef,
)
from livery.ci._ir import (
    ArtifactUploadSpec,
    CacheSpec,
    CheckoutSpec,
    JobSpec,
    PagesDeploySpec,
    PipelineSpec,
    StepSpec,
    TriggerSpec,
    WorkflowInputSpec,
    WorkflowSpec,
    ZeroCheckoutRefCheckSpec,
)
from livery.ci._yaml import (
    compact_path_globs,
    yaml_comment,
    yaml_scalar,
    yaml_string,
)

_EVENT_VARS: dict[str, str] = {
    "name": "$CI_PIPELINE_SOURCE",
    "ref": "$CI_COMMIT_REF_NAME",
    "sha": "$CI_COMMIT_SHA",
    "action": "$CI_MERGE_REQUEST_EVENT_TYPE",
    "label": "$CI_MERGE_REQUEST_LABELS",
    "pr_number": "$CI_MERGE_REQUEST_IID",
    "run_id": "$CI_PIPELINE_ID",
    "workflow": "$CI_PIPELINE_NAME",
    "default_branch": "$CI_DEFAULT_BRANCH",
}

_RUNNER_VALUES: dict[str, str] = {
    "os": "linux",
    "arch": "$CI_RUNNER_EXECUTABLE_ARCH",
    "temp": "/tmp",
}


def _input_var_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", name).upper()
    return f"CI_INPUT_{cleaned}"


def _branch_rule_clause(branch: str) -> str:
    """Render a GitLab `rules: if:` clause matching branch or glob *branch*."""
    if branch.endswith("/**"):
        prefix = re.escape(branch[:-3]) + r"\/"
        return f"$CI_COMMIT_BRANCH =~ /^{prefix}/"
    if branch.endswith("/*"):
        prefix = re.escape(branch[:-2]) + r"\/"
        return f"$CI_COMMIT_BRANCH =~ /^{prefix}/"
    return f'$CI_COMMIT_BRANCH == "{branch}"'


def _gitlab_str_literal(value: str) -> str:
    return json.dumps(value)


def _expr_to_gitlab_var(
    node: ExprValue, *, allow_input_interpolation: bool = True
) -> str:
    """Compile a value expression for a GitLab `variables:` or scalar slot."""
    if isinstance(node, bool):
        return "true" if node else "false"
    if isinstance(node, int):
        return str(node)
    if isinstance(node, str):
        return node
    if isinstance(node, LiteralVal):
        return _expr_to_gitlab_var(
            node.value, allow_input_interpolation=allow_input_interpolation
        )
    if isinstance(node, InputRef):
        if allow_input_interpolation:
            return f"$[[ inputs.{node.name} ]]"
        return f"${_input_var_name(node.name)}"
    if isinstance(node, SecretRef):
        return f"${node.name}"
    if isinstance(node, VarRef):
        return f"${node.name}"
    if isinstance(node, EnvRef):
        return f"${node.name}"
    if isinstance(node, MatrixRef):
        return f"${node.key}"
    if isinstance(node, RunnerRef):
        return _RUNNER_VALUES[node.field]
    if isinstance(node, EventRef):
        return _EVENT_VARS[node.field]
    if isinstance(node, DefaultToken):
        return "$CI_JOB_TOKEN"
    if isinstance(node, OutputRef):
        return f"${node.job.upper()}_{node.output.upper()}"
    if isinstance(node, StepOutputRef):
        return f"${node.step_id.upper()}_{node.output.upper()}"
    if isinstance(node, NeedResultRef):
        return f"${node.job.upper()}_RESULT"
    if isinstance(node, HashFiles):
        return "-".join(re.sub(r"[^A-Za-z0-9_.-]", "_", p) for p in node.patterns)
    if isinstance(node, FormatExpr):
        return "".join(
            _expr_to_gitlab_var(p, allow_input_interpolation=allow_input_interpolation)
            for p in node.parts
        )
    if isinstance(node, Coalesce):
        return _expr_to_gitlab_var(
            node.values[0], allow_input_interpolation=allow_input_interpolation
        )
    if isinstance(node, IfElse):
        return _expr_to_gitlab_var(
            node.if_true, allow_input_interpolation=allow_input_interpolation
        )
    raise CIError(
        f"unsupported expression node {type(node).__name__}"
    )  # pragma: no cover


def _expr_to_gitlab_rule(node: ExprValue) -> str:
    """Compile a value expression for a GitLab `rules: if:` expression."""
    if isinstance(node, bool):
        return '"true"' if node else '"false"'
    if isinstance(node, int):
        return f'"{node}"'
    if isinstance(node, str):
        return _gitlab_str_literal(node)
    if isinstance(node, LiteralVal):
        return _expr_to_gitlab_rule(node.value)
    if isinstance(node, InputRef):
        return f"${_input_var_name(node.name)}"
    if isinstance(node, SecretRef):
        return f"${node.name}"
    if isinstance(node, VarRef):
        return f"${node.name}"
    if isinstance(node, EnvRef):
        return f"${node.name}"
    if isinstance(node, MatrixRef):
        return f"${node.key}"
    if isinstance(node, RunnerRef):
        val = _RUNNER_VALUES[node.field]
        return val if val.startswith("$") else _gitlab_str_literal(val)
    if isinstance(node, EventRef):
        return _EVENT_VARS[node.field]
    if isinstance(node, DefaultToken):
        return "$CI_JOB_TOKEN"
    if isinstance(node, OutputRef):
        return f"${node.job.upper()}_{node.output.upper()}"
    if isinstance(node, StepOutputRef):
        return f"${node.step_id.upper()}_{node.output.upper()}"
    if isinstance(node, NeedResultRef):
        return f"${node.job.upper()}_RESULT"
    return _gitlab_str_literal(
        _expr_to_gitlab_var(node, allow_input_interpolation=False)
    )


def _cond_to_gitlab_rule(cond: Condition) -> str:
    """Compile a condition AST node into a GitLab `rules: if:` expression."""
    if isinstance(cond, Always):
        return "$CI_PIPELINE_ID"
    if isinstance(cond, Eq):
        return (
            f"{_expr_to_gitlab_rule(cond.left)} == {_expr_to_gitlab_rule(cond.right)}"
        )
    if isinstance(cond, Ne):
        return (
            f"{_expr_to_gitlab_rule(cond.left)} != {_expr_to_gitlab_rule(cond.right)}"
        )
    if isinstance(cond, Contains):
        left = _expr_to_gitlab_rule(cond.haystack)
        needle = _expr_to_gitlab_var(cond.needle, allow_input_interpolation=False)
        escaped = re.escape(needle).replace("/", r"\/")
        return f"{left} =~ /{escaped}/"
    if isinstance(cond, In):
        left = _expr_to_gitlab_rule(cond.item)
        clauses = [f"{left} == {_expr_to_gitlab_rule(v)}" for v in cond.values]
        return "(" + " || ".join(clauses) + ")"
    if isinstance(cond, And):
        parts: list[str] = []
        for term in cond.terms:
            rendered = _cond_to_gitlab_rule(term)
            if isinstance(term, Or):
                rendered = f"({rendered})"
            parts.append(rendered)
        return " && ".join(parts)
    if isinstance(cond, Or):
        parts = []
        for term in cond.terms:
            rendered = _cond_to_gitlab_rule(term)
            if isinstance(term, And):
                rendered = f"({rendered})"
            parts.append(rendered)
        return " || ".join(parts)
    if isinstance(cond, Not):
        if isinstance(cond.term, Eq):
            return _cond_to_gitlab_rule(Ne(cond.term.left, cond.term.right))
        if isinstance(cond.term, Ne):
            return _cond_to_gitlab_rule(Eq(cond.term.left, cond.term.right))
        return f"!({_cond_to_gitlab_rule(cond.term)})"
    raise CIError(
        f"unsupported condition node {type(cond).__name__}"
    )  # pragma: no cover


#: GitLab enforces at most 4 cache entries per job and at most 2 key files each.
MAX_GITLAB_CACHES = 4
MAX_GITLAB_CACHE_KEY_FILES = 2


def _extract_cache_files_and_prefix(
    cache: CacheSpec,
) -> tuple[tuple[str, ...], str]:
    """Extract `(files, prefix)` for GitLab `cache: key: files:` when applicable."""
    if cache.key_files:
        prefix = _expr_to_gitlab_var(cache.key, allow_input_interpolation=False)
        return cache.key_files[:MAX_GITLAB_CACHE_KEY_FILES], prefix
    if isinstance(cache.key, HashFiles):
        return cache.key.patterns[:MAX_GITLAB_CACHE_KEY_FILES], ""
    if isinstance(cache.key, FormatExpr):
        files: list[str] = []
        prefix_parts: list[str] = []
        for part in cache.key.parts:
            if isinstance(part, HashFiles):
                files.extend(part.patterns)
            else:
                prefix_parts.append(
                    _expr_to_gitlab_var(part, allow_input_interpolation=False)
                )
        if files:
            prefix = "".join(prefix_parts).rstrip("-")
            return tuple(dict.fromkeys(files))[:MAX_GITLAB_CACHE_KEY_FILES], prefix
    return (), ""


def _cap_gitlab_caches(caches: tuple[CacheSpec, ...]) -> tuple[CacheSpec, ...]:
    """Keep at most `MAX_GITLAB_CACHES` entries, preserving writable caches."""
    if len(caches) <= MAX_GITLAB_CACHES:
        return caches
    writable_idx = [
        i for i, c in enumerate(caches) if c.mode in ("restore-save", "save")
    ]
    readonly_idx = [
        i for i, c in enumerate(caches) if c.mode not in ("restore-save", "save")
    ]
    if len(writable_idx) <= MAX_GITLAB_CACHES:
        kept = set(writable_idx) | set(
            readonly_idx[: MAX_GITLAB_CACHES - len(writable_idx)]
        )
        return tuple(c for i, c in enumerate(caches) if i in kept)
    head = [caches[i] for i in writable_idx[: MAX_GITLAB_CACHES - 1]]
    tail = [caches[i] for i in writable_idx[MAX_GITLAB_CACHES - 1 :]]
    merged = CacheSpec(
        paths=tuple(dict.fromkeys(p for c in tail for p in c.paths)),
        key=tail[0].key,
        restore_keys=tail[0].restore_keys,
        mode="restore-save" if any(c.mode == "restore-save" for c in tail) else "save",
        key_files=tail[0].key_files[:MAX_GITLAB_CACHE_KEY_FILES],
        name=tail[0].name,
    )
    return (*head, merged)


def _matrix_scalar(value: str | int | bool | tuple[str, ...]) -> str:
    if isinstance(value, bool):
        return '"true"' if value else '"false"'
    if isinstance(value, int):
        return f'"{value}"'
    if isinstance(value, tuple):
        return yaml_string(",".join(value))
    return yaml_string(value)


def _format_var_value(raw: str) -> str:
    if "$[[" in raw:
        return yaml_string(raw)
    if raw.startswith("$") and " " not in raw and ":" not in raw:
        return raw
    return yaml_scalar(raw)


def _collect_inputs(
    pipeline: PipelineSpec,
) -> tuple[tuple[WorkflowInputSpec, ...], bool]:
    """Return `(all_inputs, needs_workflow_selector)` for root `spec: inputs:`."""
    multi_routed = len(pipeline.workflows) > 1 and any(
        wf.triggers is not None
        and (
            wf.triggers.workflow_dispatch is not None
            or wf.triggers.schedule is not None
        )
        for wf in pipeline.workflows
    )
    by_name: dict[str, WorkflowInputSpec] = {}
    if multi_routed:
        wf_names = tuple(wf.name for wf in pipeline.workflows)
        by_name["workflow"] = WorkflowInputSpec(
            name="workflow",
            description="Target workflow to execute",
            default=wf_names[0],
            options=wf_names,
            input_type="choice",
        )
    for wf in pipeline.workflows:
        if wf.triggers is None or wf.triggers.workflow_dispatch is None:
            continue
        for item in wf.triggers.workflow_dispatch.inputs:
            existing = by_name.get(item.name)
            if existing is None:
                by_name[item.name] = item
            elif existing != item:
                if existing.input_type != item.input_type:
                    raise CIError(
                        f"conflicting types for GitLab input {item.name!r}:"
                        f" {existing.input_type!r} vs {item.input_type!r}"
                    )
                merged_opts = tuple(dict.fromkeys((*existing.options, *item.options)))
                by_name[item.name] = WorkflowInputSpec(
                    name=item.name,
                    description=existing.description or item.description,
                    required=existing.required and item.required,
                    default=existing.default or item.default,
                    options=merged_opts,
                    regex=existing.regex or item.regex,
                    input_type=existing.input_type,
                )
    return tuple(by_name.values()), multi_routed


def _order_stages(workflows: tuple[WorkflowSpec, ...]) -> tuple[str, ...]:
    """Topologically order stages so every ``need`` precedes or shares its stage."""
    raw = tuple(dict.fromkeys(job.stage for wf in workflows for job in wf.jobs))
    if len(raw) <= 1:
        return raw
    rank = {stage: idx for idx, stage in enumerate(raw)}
    edges: dict[str, set[str]] = {stage: set() for stage in raw}
    indegree: dict[str, int] = dict.fromkeys(raw, 0)
    for wf in workflows:
        job_stage = {job.name: job.stage for job in wf.jobs}
        for job in wf.jobs:
            dst = job.stage
            for need in job.needs:
                src = job_stage[need]
                if src != dst and dst not in edges[src]:
                    edges[src].add(dst)
                    indegree[dst] += 1
    ready = [stage for stage in raw if indegree[stage] == 0]
    ordered: list[str] = []
    while ready:
        ready.sort(key=lambda s: rank[s])
        cur = ready.pop(0)
        ordered.append(cur)
        for nxt in sorted(edges[cur], key=lambda s: rank[s]):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
    if len(ordered) != len(raw):
        raise CIError("cyclic stage dependencies across GitLab jobs")
    return tuple(ordered)


class GitlabCI:
    """GitLab CI backend targeting GitLab 18.2 Free/CE or later."""

    _kind: str = "gitlab-ci"
    _capabilities: frozenset[str] = frozenset(
        {
            "oidc",
            "scoped_secrets",
            "pages_deploy",
            "concurrency",
            "child_pipelines",
            "typed_inputs",
            "auto_cancel",
        }
    )

    @property
    def kind(self) -> str:
        """Canonical backend identifier (`gitlab-ci`)."""
        return self._kind

    @property
    def capabilities(self) -> frozenset[str]:
        """Set of capabilities supported by GitLab 18.2 Free/CE."""
        return self._capabilities

    def supports(self, capability: str) -> bool:
        """Return whether this backend supports *capability*."""
        return capability in self._capabilities

    def require(self, capability: str, *, reason: str = "") -> None:
        """Raise [livery.ci.Unsupported][] when *capability* is absent."""
        if capability not in self._capabilities:
            tail = f" ({reason})" if reason else ""
            raise Unsupported(f"{self._kind} does not support {capability}{tail}")

    def render(self, pipeline: PipelineSpec) -> dict[str, str]:
        """Compile *pipeline* into `{'.gitlab-ci.yml': yaml_text}`."""
        return {".gitlab-ci.yml": pipeline.header + self._render_root(pipeline)}

    def render_child(self, workflow: WorkflowSpec) -> str:
        """Compile a dynamic child pipeline *workflow* into standalone YAML."""
        lines: list[str] = []
        if workflow.header:
            lines.append(workflow.header)
        lines.append("workflow:\n  rules:\n    - when: always\n\n")
        stages = _order_stages((workflow,))
        lines.append(f"stages: [{', '.join(stages)}]\n\n")
        for job in workflow.jobs:
            lines.append(
                self._render_job(
                    workflow,
                    job,
                    job_key=job.name,
                    need_map={j.name: j.name for j in workflow.jobs},
                    default_branch=workflow.default_branch,
                    multi_routed=False,
                    is_child=True,
                )
            )
        return "".join(lines)

    def _render_spec_header(self, inputs: tuple[WorkflowInputSpec, ...]) -> str:
        if not inputs:
            return ""
        lines = ["spec:\n", "  inputs:\n"]
        for item in inputs:
            lines.append(f"    {item.name}:\n")
            gl_type = "boolean" if item.input_type == "boolean" else "string"
            lines.append(f"      type: {gl_type}\n")
            if item.description:
                lines.append(f"      description: {yaml_scalar(item.description)}\n")
            if item.options:
                lines.append("      options:\n")
                for opt in item.options:
                    lines.append(f"        - {yaml_string(opt)}\n")
            if item.regex:
                lines.append(f"      regex: {yaml_string(item.regex)}\n")
            if not item.required:
                if gl_type == "boolean":
                    default_b = "true" if item.default.lower() == "true" else "false"
                    lines.append(f"      default: {default_b}\n")
                else:
                    lines.append(f"      default: {yaml_string(item.default)}\n")
        lines.append("---\n\n")
        return "".join(lines)

    def _render_workflow_header(
        self,
        pipeline: PipelineSpec,
        *,
        multi_routed: bool,
    ) -> str:
        lines = ["workflow:\n"]
        if multi_routed:
            lines.append('  name: "$[[ inputs.workflow ]]"\n')
        if pipeline.auto_cancel:
            lines.append("  auto_cancel:\n")
            lines.append("    on_new_commit: interruptible\n")
        lines.append("  rules:\n")
        lines.append("    - if: $CI_COMMIT_TAG\n      when: never\n")
        lines.append('    - if: $CI_PIPELINE_SOURCE == "merge_request_event"\n')
        extra_branches: list[str] = []
        seen_branches: set[str] = {pipeline.default_branch}
        for wf in pipeline.workflows:
            if wf.triggers and wf.triggers.push:
                for br in wf.triggers.push.branches:
                    if br not in seen_branches:
                        seen_branches.add(br)
                        extra_branches.append(br)
        lines.append(
            f'    - if: \'$CI_COMMIT_BRANCH == "{pipeline.default_branch}"'
            ' && $CI_PIPELINE_SOURCE == "push"\'\n'
        )
        for br in extra_branches:
            clause = _branch_rule_clause(br)
            lines.append(f"    - if: '{clause} && $CI_PIPELINE_SOURCE == \"push\"'\n")
        lines.append('    - if: $CI_PIPELINE_SOURCE == "schedule"\n')
        lines.append(
            '    - if: \'$CI_PIPELINE_SOURCE == "web" ||'
            ' $CI_PIPELINE_SOURCE == "api" ||'
            ' $CI_PIPELINE_SOURCE == "trigger"\'\n'
        )
        return "".join(lines)

    def _render_cache(self, caches: tuple[CacheSpec, ...]) -> str:
        lines = ["  cache:\n"]
        for cache in _cap_gitlab_caches(caches):
            files, prefix = _extract_cache_files_and_prefix(cache)
            if files:
                lines.append("    - key:\n")
                if prefix:
                    lines.append(f"        prefix: {yaml_scalar(prefix)}\n")
                lines.append("        files:\n")
                for path in files:
                    lines.append(f"          - {yaml_string(path)}\n")
            else:
                key_val = _expr_to_gitlab_var(
                    cache.key, allow_input_interpolation=False
                )
                lines.append(f"    - key: {yaml_scalar(key_val)}\n")
            lines.append("      paths:\n")
            for p in cache.paths:
                p_val = _expr_to_gitlab_var(p, allow_input_interpolation=False)
                lines.append(f"        - {yaml_string(p_val)}\n")
            if cache.mode == "save":
                policy = "push"
            elif cache.mode == "restore-save":
                policy = "pull-push"
            else:
                policy = "pull"
            lines.append(f"      policy: {policy}\n")
            if cache.restore_keys:
                lines.append("      fallback_keys:\n")
                for rk in cache.restore_keys:
                    rk_val = _expr_to_gitlab_var(rk, allow_input_interpolation=False)
                    lines.append(f"        - {yaml_scalar(rk_val)}\n")
        return "".join(lines)

    def _render_rules(
        self,
        workflow: WorkflowSpec,
        job: JobSpec,
        *,
        default_branch: str,
        multi_routed: bool,
    ) -> str:
        triggers: TriggerSpec | None = workflow.triggers
        if triggers is None:
            if job.condition is None and not job.always:
                return ""
            lines = ["  rules:\n"]
            if job.condition is not None:
                cond_s = _cond_to_gitlab_rule(job.condition)
                if job.always:
                    lines.append(f"    - if: '{cond_s}'\n      when: always\n")
                else:
                    lines.append(f"    - if: '{cond_s}'\n")
            else:
                lines.append("    - when: always\n")
            return "".join(lines)

        has_supported = any(
            x is not None
            for x in (
                triggers.pull_request,
                triggers.push,
                triggers.schedule,
                triggers.workflow_dispatch,
            )
        )
        if triggers.workflow_run is not None and not has_supported:
            self.require(
                "workflow_run",
                reason=f"workflow {workflow.name!r} triggers only on workflow_run",
            )

        extra_cond = (
            _cond_to_gitlab_rule(job.condition) if job.condition is not None else ""
        )
        when_tail = "      when: always\n" if job.always else ""

        def _combine(base: str) -> str:
            if not extra_cond:
                return base
            return f"({base}) && ({extra_cond})"

        lines = ["  rules:\n", "    - if: $CI_COMMIT_TAG\n      when: never\n"]
        if triggers.pull_request is not None:
            pr = triggers.pull_request
            cond = '$CI_PIPELINE_SOURCE == "merge_request_event"'
            if pr.label_filter:
                escaped = re.escape(pr.label_filter).replace("/", r"\/")
                cond += f" && $CI_MERGE_REQUEST_LABELS =~ /{escaped}/"
            lines.append(f"    - if: '{_combine(cond)}'\n{when_tail}")

        if triggers.push is not None:
            push = triggers.push
            compacted = compact_path_globs(push.paths) if push.paths else ()
            for branch in push.branches:
                branch_clause = _branch_rule_clause(branch)
                # Always gate `changes:` on branch AND push source so
                # schedules/dispatches with zero BEFORE_SHA never misfire.
                cond = f'{branch_clause} && $CI_PIPELINE_SOURCE == "push"'
                lines.append(f"    - if: '{_combine(cond)}'\n")
                if compacted:
                    lines.append("      changes:\n")
                    for pat in compacted:
                        lines.append(f"        - {yaml_string(pat)}\n")
                if when_tail:
                    lines.append(when_tail)

        if triggers.schedule is not None:
            cond = '$CI_PIPELINE_SOURCE == "schedule"'
            if multi_routed:
                cond += f' && $CI_INPUT_WORKFLOW == "{workflow.name}"'
            lines.append(f"    - if: '{_combine(cond)}'\n{when_tail}")

        if triggers.workflow_dispatch is not None:
            cond = (
                '($CI_PIPELINE_SOURCE == "web" ||'
                ' $CI_PIPELINE_SOURCE == "api" ||'
                ' $CI_PIPELINE_SOURCE == "trigger")'
            )
            if multi_routed:
                cond += f' && $CI_INPUT_WORKFLOW == "{workflow.name}"'
            lines.append(f"    - if: '{_combine(cond)}'\n{when_tail}")

        del default_branch
        return "".join(lines)

    def _render_ref_check_script(self, step: ZeroCheckoutRefCheckSpec) -> list[str]:
        primary = json.dumps(step.primary_ref)
        compare = json.dumps(step.compare_ref)
        out_var = f"{step.id.upper()}_{step.output_name.upper()}"
        token_var = (
            _expr_to_gitlab_var(step.token, allow_input_interpolation=False)
            if step.token is not None
            else "$CI_JOB_TOKEN"
        )
        cmd = (
            '_origin=$(printf "%s" "$CI_SERVER_URL"'
            ' | sed -E "s|^(https?://[^/]+).*|\\1|"); '
            '_url="${CI_SERVER_URL%/}/${CI_PROJECT_PATH}.git"; '
            f'_b64=$(printf "gitlab-ci-token:%s" "{token_var}"'
            ' | base64 | tr -d "\\r\\n"); '
            "_refs=$(GIT_CONFIG_COUNT=1 "
            'GIT_CONFIG_KEY_0="http.${_origin}.extraHeader" '
            'GIT_CONFIG_VALUE_0="AUTHORIZATION: Basic ${_b64}" '
            f'git -c credential.helper= ls-remote "$_url" {primary}'
            + (f" {compare}" if step.compare_ref else "")
            + "); "
            f'_primary=$(printf "%s\\n" "$_refs"'
            f" | awk -v r={primary} '$2 == r {{print $1; exit}}'); "
        )
        if step.compare_ref:
            cmd += (
                f'_compare=$(printf "%s\\n" "$_refs"'
                f" | awk -v r={compare} '$2 == r {{print $1; exit}}'); "
                'if [ -n "$_primary" ] && [ "$_primary" = "$_compare" ]; then '
                f"export {out_var}=false; else export {out_var}=true; fi"
            )
        else:
            cmd += (
                'if [ -n "$_primary" ]; then '
                f"export {out_var}=true; else export {out_var}=false; fi"
            )
        return [cmd]

    def _render_job(
        self,
        workflow: WorkflowSpec,
        job: JobSpec,
        *,
        job_key: str,
        need_map: dict[str, str],
        default_branch: str,
        multi_routed: bool,
        is_child: bool,
    ) -> str:
        if job.matrix is not None and job.matrix.dynamic is not None:
            self.require(
                "matrix_dynamic",
                reason=(
                    f"job {job.name!r} uses dynamic matrix; use child_trigger"
                    " with render_child on GitLab CI"
                ),
            )

        lines: list[str] = []
        if job.note:
            lines.append(yaml_comment(job.note))
        lines.append(f"{yaml_scalar(job_key)}:\n")
        lines.append(f"  stage: {job.stage}\n")

        if job.image is not None and job.child_trigger is None:
            img = _expr_to_gitlab_var(job.image, allow_input_interpolation=False)
            lines.append(f"  image: {yaml_scalar(img)}\n")

        if job.tags and job.child_trigger is None:
            tags_s = ", ".join(yaml_scalar(t) for t in dict.fromkeys(job.tags))
            lines.append(f"  tags: [{tags_s}]\n")

        if job.timeout_minutes is not None and job.child_trigger is None:
            lines.append(f"  timeout: {job.timeout_minutes}m\n")

        interruptible = job.interruptible
        if interruptible is None:
            interruptible = (
                job.pages is None
                and not job.environment
                and job.access == "minimal"
                and job.child_trigger is None
            )
        if interruptible and job.child_trigger is None:
            lines.append("  interruptible: true\n")

        concurrency = job.concurrency or workflow.concurrency
        if (
            concurrency is not None
            and not concurrency.cancel_in_progress
            and job.child_trigger is None
        ):
            grp = _expr_to_gitlab_var(
                concurrency.group, allow_input_interpolation=False
            )
            lines.append(f"  resource_group: {yaml_scalar(grp)}\n")

        if job.parent_needs:
            lines.append("  needs:\n")
            for pipe_var, parent_job in job.parent_needs:
                ref_var = pipe_var if pipe_var.startswith("$") else f"${pipe_var}"
                lines.append(f"    - pipeline: {yaml_scalar(ref_var)}\n")
                lines.append(f"      job: {yaml_scalar(parent_job)}\n")
            for n in job.needs:
                lines.append(f"    - job: {yaml_scalar(need_map[n])}\n")
        elif job.needs:
            mapped = [yaml_scalar(need_map[n]) for n in job.needs]
            lines.append(f"  needs: [{', '.join(mapped)}]\n")

        if job.matrix is not None:
            lines.append("  parallel:\n    matrix:\n")
            if job.matrix.axes:
                first = True
                for axis, vals in job.matrix.axes:
                    prefix = "      - " if first else "        "
                    first = False
                    rendered_vals = ", ".join(_matrix_scalar(v) for v in vals)
                    lines.append(f"{prefix}{axis}: [{rendered_vals}]\n")
            for entry in job.matrix.include:
                first = True
                for k, v in entry:
                    prefix = "      - " if first else "        "
                    first = False
                    lines.append(f"{prefix}{k}: {_matrix_scalar(v)}\n")

        if job.oidc:
            lines.append("  id_tokens:\n")
            for oidc in job.oidc:
                lines.append(f"    {oidc.reads_as}:\n")
                lines.append(f"      aud: {yaml_scalar(oidc.audience)}\n")

        variables: list[tuple[str, str]] = []
        seen_vars: set[str] = set()

        def _add_var(key: str, raw: str) -> None:
            if key not in seen_vars:
                seen_vars.add(key)
                variables.append((key, raw))

        # Extract checkout variables, caches, artifacts, pages, and script lines.
        all_caches: list[CacheSpec] = list(job.caches)
        artifact_paths: list[str] = []
        artifact_always = False
        artifact_retention = 0
        pages_spec: PagesDeploySpec | None = job.pages
        script_lines: list[str] = []

        for step in job.steps:
            if isinstance(step, CheckoutSpec):
                if step.fetch_depth is not None:
                    _add_var("GIT_DEPTH", str(step.fetch_depth))
                if step.lfs:
                    _add_var("GIT_LFS_SKIP_SMUDGE", "0")
                if step.fetch_tags:
                    script_lines.append("git fetch --tags")
                if step.ref is not None:
                    ref_s = _expr_to_gitlab_var(
                        step.ref, allow_input_interpolation=False
                    )
                    script_lines.append(f'git checkout --quiet "{ref_s}"')
            elif isinstance(step, CacheSpec):
                all_caches.append(step)
            elif isinstance(step, ArtifactUploadSpec):
                for p in step.paths:
                    if p not in artifact_paths:
                        artifact_paths.append(p)
                if step.always:
                    artifact_always = True
                if step.retention_days and not artifact_retention:
                    artifact_retention = step.retention_days
            elif isinstance(step, PagesDeploySpec):
                pages_spec = step
            elif isinstance(step, ZeroCheckoutRefCheckSpec):
                script_lines.extend(self._render_ref_check_script(step))
            elif isinstance(step, StepSpec):
                step_exports: list[str] = []
                for env_k, env_v in step.env:
                    if isinstance(env_v, InputRef):
                        # Inputs must bind strictly in `variables:`, never script.
                        _add_var(
                            env_k,
                            _expr_to_gitlab_var(
                                env_v,
                                allow_input_interpolation=not is_child,
                            ),
                        )
                    elif isinstance(env_v, (SecretRef, VarRef)) and env_k == env_v.name:
                        continue
                    else:
                        val = _expr_to_gitlab_var(
                            env_v, allow_input_interpolation=False
                        )
                        step_exports.append(f'export {env_k}="{val}"')
                cmd = step.run
                if step.working_directory:
                    cmd = f'cd "{step.working_directory}" && {cmd}'
                if step_exports:
                    cmd = "; ".join([*step_exports, cmd])
                if step.continue_on_error:
                    cmd = f"({cmd}) || true"
                script_lines.append(cmd)

        for env_key, env_val in workflow.env:
            if isinstance(env_val, (SecretRef, VarRef)) and env_key == env_val.name:
                continue
            _add_var(
                env_key,
                _expr_to_gitlab_var(env_val, allow_input_interpolation=not is_child),
            )
        for env_key, env_val in job.env:
            if isinstance(env_val, (SecretRef, VarRef)) and env_key == env_val.name:
                continue
            _add_var(
                env_key,
                _expr_to_gitlab_var(env_val, allow_input_interpolation=not is_child),
            )
        for cred in job.credentials:
            # Self-referential `FOO: $FOO` shadows GitLab CI/CD variables with a
            # literal string; emit only when aliasing env_var != secret_name.
            if cred.env_var != cred.secret_name:
                _add_var(cred.env_var, f"${cred.secret_name}")
        if job.child_trigger is not None:
            for env_key, env_val in job.child_trigger.parent_vars:
                _add_var(
                    env_key,
                    _expr_to_gitlab_var(
                        env_val, allow_input_interpolation=not is_child
                    ),
                )

        if variables:
            lines.append("  variables:\n")
            for k, raw in variables:
                lines.append(f"    {k}: {_format_var_value(raw)}\n")

        if all_caches and job.child_trigger is None:
            lines.append(self._render_cache(tuple(all_caches)))

        rules_block = self._render_rules(
            workflow,
            job,
            default_branch=default_branch,
            multi_routed=multi_routed,
        )
        if rules_block:
            lines.append(rules_block)

        if job.child_trigger is not None:
            ct = job.child_trigger
            art_job = need_map.get(ct.artifact_job, ct.artifact_job)
            lines.append("  trigger:\n")
            lines.append("    include:\n")
            lines.append(f"      - artifact: {yaml_scalar(ct.artifact_path)}\n")
            lines.append(f"        job: {yaml_scalar(art_job)}\n")
            lines.append(f"    strategy: {ct.strategy}\n")
            return "".join(lines) + "\n"

        if pages_spec is not None:
            lines.append("  pages:\n")
            lines.append(f"    publish: {yaml_scalar(pages_spec.path)}\n")

        if not script_lines:
            script_lines.append("true")

        lines.append("  script:\n")
        for s_line in script_lines:
            if "$[[" in s_line:
                raise ExpressionError(
                    "GitLab input interpolation '$[[ ... ]]' is forbidden inside"
                    " script lines"
                )
            lines.append(f"    - {yaml_scalar(s_line)}\n")

        if artifact_paths:
            lines.append("  artifacts:\n")
            lines.append("    paths:\n")
            for p in artifact_paths:
                lines.append(f"      - {yaml_string(p)}\n")
            if artifact_always:
                lines.append("    when: always\n")
            if artifact_retention:
                unit = "day" if artifact_retention == 1 else "days"
                lines.append(f"    expire_in: {artifact_retention} {unit}\n")

        return "".join(lines) + "\n"

    def _render_root(self, pipeline: PipelineSpec) -> str:
        inputs, multi_routed = _collect_inputs(pipeline)
        parts: list[str] = []
        spec_hdr = self._render_spec_header(inputs)
        if spec_hdr:
            parts.append(spec_hdr)

        parts.append(self._render_workflow_header(pipeline, multi_routed=multi_routed))
        parts.append("\n")

        if inputs:
            parts.append("variables:\n")
            for item in inputs:
                var_name = _input_var_name(item.name)
                parts.append(f'  {var_name}: "$[[ inputs.{item.name} ]]"\n')
            parts.append("\n")

        stages = _order_stages(pipeline.workflows)
        parts.append(f"stages: [{', '.join(stages)}]\n\n")

        # Detect cross-workflow job name collisions so single-file GitLab YAML
        # never drops a duplicate top-level job key.
        counts: dict[str, int] = {}
        for wf in pipeline.workflows:
            for job in wf.jobs:
                counts[job.name] = counts.get(job.name, 0) + 1

        for wf in pipeline.workflows:
            need_map = {
                job.name: (
                    f"{wf.name}:{job.name}" if counts[job.name] > 1 else job.name
                )
                for job in wf.jobs
            }
            for job in wf.jobs:
                parts.append(
                    self._render_job(
                        wf,
                        job,
                        job_key=need_map[job.name],
                        need_map=need_map,
                        default_branch=pipeline.default_branch,
                        multi_routed=multi_routed,
                        is_child=False,
                    )
                )
        return "".join(parts)


__all__ = ["GitlabCI"]
