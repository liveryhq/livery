"""GitHub Actions and Gitea Actions CI backends and commit-SHA action pins.

Both backends emit Actions YAML workflows while declaring their distinct
capabilities honestly. [livery.ci.GithubActions][] targets GitHub Actions
and [livery.ci.GiteaActions][] targets Gitea 28.0 or later with native
dynamic `fromJSON` matrix expansion.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from livery.ci._errors import CIError, Unsupported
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
    ArtifactDownloadSpec,
    ArtifactUploadSpec,
    CacheSpec,
    CheckoutSpec,
    ConcurrencySpec,
    JobSpec,
    MatrixSpec,
    PagesDeploySpec,
    PipelineSpec,
    PullRequestTrigger,
    SetupUvSpec,
    Step,
    StepSpec,
    TriggerSpec,
    WorkflowSpec,
    ZeroCheckoutRefCheckSpec,
)
from livery.ci._yaml import (
    compact_path_globs,
    yaml_comment,
    yaml_scalar,
    yaml_string,
)


def _pinned(repo: str, commit: str, version: str) -> str:
    return f"{repo}@{commit} # {version}"


#: Commit-SHA-pinned actions used by [livery.ci.GithubActions][].
GITHUB_ACTIONS_PINS: dict[str, str] = {
    "checkout": _pinned(
        "actions/checkout",
        "3d3c42e5aac5ba805825da76410c181273ba90b1",
        "v7.0.1",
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
        "astral-sh/setup-uv",
        "20cfd1bf945f4377ade1205e4dbc17946fc9a30d",
        "v10.0.1",
    ),
    "cache": _pinned(
        "actions/cache",
        "55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
        "v6.1.0",
    ),
    "cache-restore": _pinned(
        "actions/cache/restore",
        "55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
        "v6.1.0",
    ),
    "cache-save": _pinned(
        "actions/cache/save",
        "55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
        "v6.1.0",
    ),
    "upload-pages-artifact": _pinned(
        "actions/upload-pages-artifact",
        "fc324d3547104276b827a68afc52ff2a11cc49c9",
        "v5.0.0",
    ),
    "deploy-pages": _pinned(
        "actions/deploy-pages",
        "368f82528645a54fb793d4d04e342629a3f51346",
        "v5.0.1",
    ),
}
"""Commit-SHA action pins used by [livery.ci.GithubActions][]."""

#: Commit-SHA-pinned v4 actions used by [livery.ci.GiteaActions][].
GITEA_ACTIONS_PINS: dict[str, str] = {
    "checkout": _pinned(
        "actions/checkout",
        "11d5960a326750d5838078e36cf38b85af677262",
        "v4.4.0",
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
"""Commit-SHA v4 action pins used by [livery.ci.GiteaActions][]."""

#: Action pin tables keyed by Actions backend kind.
ACTION_PINS: dict[str, dict[str, str]] = {
    "github-actions": GITHUB_ACTIONS_PINS,
    "gitea-actions": GITEA_ACTIONS_PINS,
}
"""Mapping from Actions backend kind to its commit-SHA action pin table."""

_EVENT_MAP: dict[str, str] = {
    "name": "github.event_name",
    "ref": "github.ref",
    "sha": "github.sha",
    "action": "github.event.action",
    "label": "github.event.label.name",
    "pr_number": "github.event.pull_request.number",
    "run_id": "github.run_id",
    "workflow": "github.workflow",
    "default_branch": "github.event.repository.default_branch",
}


def _actions_str(value: str) -> str:
    escaped = value.replace("'", "''")
    return f"'{escaped}'"


def _expr_to_actions(node: ExprValue) -> str:
    """Compile a value expression into an Actions expression fragment."""
    if isinstance(node, bool):
        return "true" if node else "false"
    if isinstance(node, int):
        return str(node)
    if isinstance(node, str):
        return _actions_str(node)
    if isinstance(node, LiteralVal):
        return _expr_to_actions(node.value)
    if isinstance(node, OutputRef):
        return f"needs.{node.job}.outputs.{node.output}"
    if isinstance(node, StepOutputRef):
        return f"steps.{node.step_id}.outputs.{node.output}"
    if isinstance(node, MatrixRef):
        return f"matrix.{node.key}"
    if isinstance(node, InputRef):
        return f"inputs.{node.name}"
    if isinstance(node, SecretRef):
        return f"secrets.{node.name}"
    if isinstance(node, VarRef):
        return f"vars.{node.name}"
    if isinstance(node, EnvRef):
        return f"env.{node.name}"
    if isinstance(node, RunnerRef):
        return f"runner.{node.field}"
    if isinstance(node, EventRef):
        return _EVENT_MAP[node.field]
    if isinstance(node, NeedResultRef):
        return f"needs.{node.job}.result"
    if isinstance(node, HashFiles):
        args = ", ".join(_actions_str(pat) for pat in node.patterns)
        return f"hashFiles({args})"
    if isinstance(node, DefaultToken):
        return "github.token"
    if isinstance(node, FormatExpr):
        template_parts: list[str] = []
        args_list: list[str] = []
        for part in node.parts:
            if isinstance(part, str):
                template_parts.append(part.replace("{", "{{").replace("}", "}}"))
            elif isinstance(part, LiteralVal) and isinstance(part.value, str):
                template_parts.append(part.value.replace("{", "{{").replace("}", "}}"))
            else:
                idx = len(args_list)
                template_parts.append(f"{{{idx}}}")
                args_list.append(_expr_to_actions(part))
        template = _actions_str("".join(template_parts))
        if not args_list:
            return template
        return f"format({template}, {', '.join(args_list)})"
    if isinstance(node, Coalesce):
        return "(" + " || ".join(_expr_to_actions(v) for v in node.values) + ")"
    if isinstance(node, IfElse):
        cond_s = _cond_to_actions(node.condition)
        true_s = _expr_to_actions(node.if_true)
        false_s = _expr_to_actions(node.if_false)
        return f"(({cond_s}) && {true_s} || {false_s})"
    raise CIError(
        f"unsupported expression node {type(node).__name__}"
    )  # pragma: no cover


def _cond_to_actions(cond: Condition) -> str:
    """Compile a condition AST node into an Actions `if:` expression."""
    if isinstance(cond, Always):
        return "always()"
    if isinstance(cond, Eq):
        return f"{_expr_to_actions(cond.left)} == {_expr_to_actions(cond.right)}"
    if isinstance(cond, Ne):
        return f"{_expr_to_actions(cond.left)} != {_expr_to_actions(cond.right)}"
    if isinstance(cond, Contains):
        return (
            f"contains({_expr_to_actions(cond.haystack)},"
            f" {_expr_to_actions(cond.needle)})"
        )
    if isinstance(cond, In):
        item_s = _expr_to_actions(cond.item)
        clauses = [f"{item_s} == {_expr_to_actions(v)}" for v in cond.values]
        return "(" + " || ".join(clauses) + ")"
    if isinstance(cond, And):
        parts: list[str] = []
        for term in cond.terms:
            rendered = _cond_to_actions(term)
            if isinstance(term, Or):
                rendered = f"({rendered})"
            parts.append(rendered)
        return " && ".join(parts)
    if isinstance(cond, Or):
        parts = []
        for term in cond.terms:
            rendered = _cond_to_actions(term)
            if isinstance(term, And):
                rendered = f"({rendered})"
            parts.append(rendered)
        return " || ".join(parts)
    if isinstance(cond, Not):
        return f"!({_cond_to_actions(cond.term)})"
    raise CIError(
        f"unsupported condition node {type(cond).__name__}"
    )  # pragma: no cover


def _contains_always(cond: Condition) -> bool:
    if isinstance(cond, Always):
        return True
    if isinstance(cond, (And, Or)):
        return any(_contains_always(term) for term in cond.terms)
    if isinstance(cond, Not):
        return _contains_always(cond.term)
    return False


def _actions_yaml_value(node: ExprValue) -> str:
    """Render *node* for a YAML value slot (env, with, concurrency, outputs)."""
    if isinstance(node, bool):
        return "true" if node else "false"
    if isinstance(node, int):
        return str(node)
    if isinstance(node, str):
        return yaml_scalar(node)
    if isinstance(node, LiteralVal):
        return _actions_yaml_value(node.value)
    if isinstance(node, FormatExpr):
        chunks: list[str] = []
        for part in node.parts:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, LiteralVal) and isinstance(part.value, str):
                chunks.append(part.value)
            elif isinstance(part, (int, bool)):
                chunks.append(
                    "true" if part is True else "false" if part is False else str(part)
                )
            elif isinstance(part, LiteralVal):
                val = part.value
                chunks.append(
                    "true" if val is True else "false" if val is False else str(val)
                )
            else:
                chunks.append(f"${{{{ {_expr_to_actions(part)} }}}}")
        text = "".join(chunks)
        if ": " in text or "#" in text or "\n" in text:
            return yaml_string(text)
        return text
    expr = _expr_to_actions(node)
    if isinstance(node, Coalesce) and expr.startswith("(") and expr.endswith(")"):
        expr = expr[1:-1]
    return f"${{{{ {expr} }}}}"


def _actions_scalar_list(values: tuple[str, ...]) -> str:
    return "[" + ", ".join(yaml_scalar(v) for v in values) + "]"


def _matrix_yaml_value(value: str | int | bool | tuple[str, ...]) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, tuple):
        return _actions_scalar_list(value)
    return yaml_scalar(value)


def _label_filter_condition(pr: PullRequestTrigger) -> Condition | None:
    if not pr.label_filter or "labeled" not in pr.types:
        return None
    return Or(
        (
            Ne(EventRef("name"), "pull_request"),
            Ne(EventRef("action"), "labeled"),
            Eq(EventRef("label"), pr.label_filter),
        )
    )


class _ActionsBackendBase:
    """Shared Actions YAML compiler for GitHub Actions and Gitea Actions."""

    _kind: str
    _dir_prefix: str
    _capabilities: frozenset[str]
    _pins: Mapping[str, str]
    _emit_permissions: bool = False
    _default_posix_shell: str = ""

    @property
    def kind(self) -> str:
        """Canonical backend identifier."""
        return self._kind

    @property
    def capabilities(self) -> frozenset[str]:
        """Set of capabilities supported by this backend."""
        return self._capabilities

    def supports(self, capability: str) -> bool:
        """Return whether this backend supports *capability*."""
        return capability in self._capabilities

    def require(self, capability: str, *, reason: str = "") -> None:
        """Raise [livery.ci.Unsupported][] when *capability* is absent."""
        if capability not in self._capabilities:
            tail = f" ({reason})" if reason else ""
            raise Unsupported(f"{self._kind} does not support {capability}{tail}")

    def render_child(self, workflow: WorkflowSpec) -> str:
        """Refuse dynamic child pipeline rendering on Actions backends."""
        self.require(
            "child_pipelines",
            reason=f"cannot render child workflow {workflow.name!r}",
        )
        raise AssertionError("unreachable")  # pragma: no cover

    def render(self, pipeline: PipelineSpec) -> dict[str, str]:
        """Compile *pipeline* into `{<dir_prefix>/<file>: yaml_text}`."""
        rendered: dict[str, str] = {}
        for workflow in pipeline.workflows:
            rel_path = f"{self._dir_prefix}/{workflow.resolved_filename}"
            header = workflow.header or pipeline.header
            rendered[rel_path] = header + self._render_workflow(workflow)
        return rendered

    def _render_triggers(self, triggers: TriggerSpec) -> str:
        lines: list[str] = ["on:\n"]
        if triggers.pull_request is not None:
            pr = triggers.pull_request
            lines.append("  pull_request:\n")
            lines.append(f"    types: {_actions_scalar_list(pr.types)}\n")
            if pr.branches:
                lines.append(f"    branches: {_actions_scalar_list(pr.branches)}\n")
        if triggers.push is not None:
            push = triggers.push
            lines.append("  push:\n")
            lines.append(f"    branches: {_actions_scalar_list(push.branches)}\n")
            if push.paths:
                compacted = compact_path_globs(push.paths)
                lines.append("    paths:\n")
                for pattern in compacted:
                    lines.append(f"      - {yaml_string(pattern)}\n")
        if triggers.schedule is not None:
            lines.append("  schedule:\n")
            for cron in triggers.schedule.crons:
                lines.append(f"    - cron: {yaml_string(cron)}\n")
        if triggers.workflow_run is not None:
            self.require("workflow_run", reason="workflow_run trigger")
            wf_run = triggers.workflow_run
            names = ", ".join(yaml_string(n) for n in wf_run.workflows)
            lines.append("  workflow_run:\n")
            lines.append(f"    workflows: [{names}]\n")
            lines.append(f"    types: {_actions_scalar_list(wf_run.types)}\n")
            if wf_run.branches:
                lines.append(f"    branches: {_actions_scalar_list(wf_run.branches)}\n")
        if triggers.workflow_dispatch is not None:
            inputs = triggers.workflow_dispatch.inputs
            if not inputs:
                lines.append("  workflow_dispatch:\n")
            else:
                lines.append("  workflow_dispatch:\n    inputs:\n")
                for item in inputs:
                    lines.append(f"      {item.name}:\n")
                    if item.description:
                        lines.append(
                            f"        description: {yaml_scalar(item.description)}\n"
                        )
                    lines.append(
                        f"        required: {'true' if item.required else 'false'}\n"
                    )
                    if not item.required and item.default:
                        lines.append(f"        default: {yaml_string(item.default)}\n")
                    if self.supports("typed_inputs"):
                        if item.options:
                            lines.append("        type: choice\n")
                            lines.append("        options:\n")
                            for opt in item.options:
                                lines.append(f"          - {yaml_scalar(opt)}\n")
                        elif item.input_type == "boolean":
                            lines.append("        type: boolean\n")
        return "".join(lines)

    def _render_concurrency(self, spec: ConcurrencySpec, *, indent: str) -> str:
        group = _actions_yaml_value(spec.group)
        cancel = "true" if spec.cancel_in_progress else "false"
        return (
            f"{indent}concurrency:\n"
            f"{indent}  group: {group}\n"
            f"{indent}  cancel-in-progress: {cancel}\n"
        )

    def _render_matrix(self, matrix: MatrixSpec, *, fail_fast: bool) -> str:
        ff = "true" if fail_fast else "false"
        lines = [
            "    strategy:\n",
            f"      fail-fast: {ff}\n",
        ]
        if matrix.dynamic is not None:
            self.require("matrix_dynamic", reason="dynamic matrix expansion")
            expr = _expr_to_actions(matrix.dynamic)
            lines.append(f"      matrix: ${{{{ fromJSON({expr}) }}}}\n")
            return "".join(lines)
        lines.append("      matrix:\n")
        for axis, values in matrix.axes:
            rendered_vals = ", ".join(_matrix_yaml_value(v) for v in values)
            lines.append(f"        {axis}: [{rendered_vals}]\n")
        if matrix.include:
            lines.append("        include:\n")
            for entry in matrix.include:
                first_k, first_v = entry[0]
                lines.append(f"          - {first_k}: {_matrix_yaml_value(first_v)}\n")
                for key, val in entry[1:]:
                    lines.append(f"            {key}: {_matrix_yaml_value(val)}\n")
        return "".join(lines)

    def _render_checkout(self, step: CheckoutSpec) -> str:
        lines: list[str] = []
        if step.name:
            lines.append(f"      - name: {yaml_scalar(step.name)}\n")
            lines.append(f"        uses: {self._pins['checkout']}\n")
        else:
            lines.append(f"      - uses: {self._pins['checkout']}\n")
        if step.condition is not None:
            lines.append(f"        if: {_cond_to_actions(step.condition)}\n")
        with_lines: list[str] = []
        if step.ref is not None:
            with_lines.append(f"          ref: {_actions_yaml_value(step.ref)}\n")
        if step.fetch_depth is not None:
            with_lines.append(f"          fetch-depth: {step.fetch_depth}\n")
        if step.lfs:
            with_lines.append("          lfs: true\n")
        elif step.blobless:
            # Blobless partial clones conflict with git-lfs pointer scanning,
            # so filter: blob:none is emitted only when lfs is false.
            with_lines.append("          filter: blob:none\n")
        if step.fetch_tags:
            with_lines.append("          fetch-tags: true\n")
        if step.persist_credentials is not None:
            val = "true" if step.persist_credentials else "false"
            with_lines.append(f"          persist-credentials: {val}\n")
        if step.token is not None:
            with_lines.append(f"          token: {_actions_yaml_value(step.token)}\n")
        if with_lines:
            lines.append("        with:\n")
            lines.extend(with_lines)
        return "".join(lines)

    def _render_cache(self, step: CacheSpec) -> str:
        if not self.supports("action_caches"):
            return ""
        if step.mode == "restore-save":
            pin = self._pins["cache"]
        elif step.mode == "save":
            pin = self._pins["cache-save"]
        else:
            pin = self._pins["cache-restore"]
        lines: list[str] = []
        if step.name:
            lines.append(f"      - name: {yaml_scalar(step.name)}\n")
            lines.append(f"        uses: {pin}\n")
        else:
            lines.append(f"      - uses: {pin}\n")
        if step.id:
            lines.append(f"        id: {step.id}\n")
        if step.condition is not None:
            lines.append(f"        if: {_cond_to_actions(step.condition)}\n")
        lines.append("        with:\n")
        if len(step.paths) == 1:
            lines.append(f"          path: {_actions_yaml_value(step.paths[0])}\n")
        else:
            lines.append("          path: |\n")
            for p in step.paths:
                lines.append(f"            {_actions_yaml_value(p)}\n")
        lines.append(f"          key: {_actions_yaml_value(step.key)}\n")
        if step.mode != "save" and step.restore_keys:
            if len(step.restore_keys) == 1:
                rk = _actions_yaml_value(step.restore_keys[0])
                lines.append(f"          restore-keys: {rk}\n")
            else:
                lines.append("          restore-keys: |\n")
                for rk_expr in step.restore_keys:
                    lines.append(f"            {_actions_yaml_value(rk_expr)}\n")
        if step.mode == "lookup-only":
            lines.append("          lookup-only: true\n")
        return "".join(lines)

    def _render_upload(self, step: ArtifactUploadSpec) -> str:
        lines: list[str] = []
        if step.step_name:
            lines.append(f"      - name: {yaml_scalar(step.step_name)}\n")
            lines.append(f"        uses: {self._pins['upload']}\n")
        else:
            lines.append(f"      - uses: {self._pins['upload']}\n")
        eff_cond = step.condition
        if step.always:
            if eff_cond is None:
                eff_cond = Always()
            elif not _contains_always(eff_cond):
                eff_cond = And((Always(), eff_cond))
        if eff_cond is not None:
            lines.append(f"        if: {_cond_to_actions(eff_cond)}\n")
        lines.append("        with:\n")
        lines.append(f"          name: {_actions_yaml_value(step.name)}\n")
        if len(step.paths) == 1:
            lines.append(f"          path: {yaml_scalar(step.paths[0])}\n")
        else:
            lines.append("          path: |\n")
            for p in step.paths:
                lines.append(f"            {p}\n")
        if step.retention_days:
            lines.append(f"          retention-days: {step.retention_days}\n")
        if step.include_hidden_files:
            lines.append("          include-hidden-files: true\n")
        if step.if_no_files_found != "warn":
            lines.append(f"          if-no-files-found: {step.if_no_files_found}\n")
        return "".join(lines)

    def _render_download(self, step: ArtifactDownloadSpec) -> str:
        lines: list[str] = []
        if step.step_name:
            lines.append(f"      - name: {yaml_scalar(step.step_name)}\n")
            lines.append(f"        uses: {self._pins['download']}\n")
        else:
            lines.append(f"      - uses: {self._pins['download']}\n")
        if step.condition is not None:
            lines.append(f"        if: {_cond_to_actions(step.condition)}\n")
        if step.continue_on_error:
            lines.append("        continue-on-error: true\n")
        lines.append("        with:\n")
        if step.pattern is not None:
            lines.append(f"          pattern: {_actions_yaml_value(step.pattern)}\n")
        else:
            lines.append(f"          name: {_actions_yaml_value(step.name)}\n")
        if step.path:
            lines.append(f"          path: {yaml_scalar(step.path)}\n")
        if step.merge_multiple:
            lines.append("          merge-multiple: true\n")
        return "".join(lines)

    def _render_pages_steps(self, pages: PagesDeploySpec) -> str:
        self.require("pages_deploy", reason="Pages deployment")
        if_line = (
            f"        if: {_cond_to_actions(pages.condition)}\n"
            if pages.condition is not None
            else ""
        )
        upload = (
            f"      - uses: {self._pins['upload-pages-artifact']}\n"
            + if_line
            + "        with:\n"
            + f"          path: {yaml_scalar(pages.path)}\n"
        )
        deploy = (
            f"      - id: {pages.step_id}\n"
            + f"        uses: {self._pins['deploy-pages']}\n"
            + if_line
        )
        return upload + deploy

    def _render_ref_check(self, step: ZeroCheckoutRefCheckSpec) -> str:
        token_expr = (
            _actions_yaml_value(step.token)
            if step.token is not None
            else "${{ github.token }}"
        )
        primary = json.dumps(step.primary_ref)
        compare = json.dumps(step.compare_ref)
        out_key = step.output_name
        lines = [
            f"      - name: {yaml_scalar(step.name)}\n",
            f"        id: {step.id}\n",
        ]
        if step.condition is not None:
            lines.append(f"        if: {_cond_to_actions(step.condition)}\n")
        lines.append("        shell: bash\n")
        lines.append("        env:\n")
        lines.append(f"          _REF_CHECK_TOKEN: {token_expr}\n")
        lines.append("        run: |\n")
        lines.append("          set -euo pipefail\n")
        lines.append(
            "          _origin=$(printf '%s' \"$GITHUB_SERVER_URL\""
            " | sed -E 's|^(https?://[^/]+).*|\\1|')\n"
        )
        lines.append(
            '          _url="${GITHUB_SERVER_URL%/}/${GITHUB_REPOSITORY}.git"\n'
        )
        lines.append(
            "          _b64=$(printf 'x-access-token:%s' \"$_REF_CHECK_TOKEN\""
            " | base64 | tr -d '\\r\\n')\n"
        )
        lines.append(
            "          _refs=$(GIT_CONFIG_COUNT=1"
            ' GIT_CONFIG_KEY_0="http.${_origin}.extraHeader"'
            ' GIT_CONFIG_VALUE_0="AUTHORIZATION: Basic ${_b64}"'
            ' git -c credential.helper= ls-remote "$_url"'
            f" {primary}" + (f" {compare}" if step.compare_ref else "") + ")\n"
        )
        lines.append(
            f"          _primary=$(printf '%s\\n' \"$_refs\""
            f" | awk -v r={primary} '$2 == r {{print $1; exit}}')\n"
        )
        if step.compare_ref:
            lines.append(
                f"          _compare=$(printf '%s\\n' \"$_refs\""
                f" | awk -v r={compare} '$2 == r {{print $1; exit}}')\n"
            )
            lines.append(
                '          if [ -n "$_primary" ] && [ "$_primary" = "$_compare" ];'
                " then\n"
            )
            lines.append(f'            echo "{out_key}=false" >> "$GITHUB_OUTPUT"\n')
            lines.append("          else\n")
            lines.append(f'            echo "{out_key}=true" >> "$GITHUB_OUTPUT"\n')
            lines.append("          fi\n")
        else:
            lines.append('          if [ -n "$_primary" ]; then\n')
            lines.append(f'            echo "{out_key}=true" >> "$GITHUB_OUTPUT"\n')
            lines.append("          else\n")
            lines.append(f'            echo "{out_key}=false" >> "$GITHUB_OUTPUT"\n')
            lines.append("          fi\n")
        return "".join(lines)

    def _render_shell_step(self, step: StepSpec) -> str:
        lines: list[str] = []
        started = False
        if step.name:
            lines.append(f"      - name: {yaml_scalar(step.name)}\n")
            started = True
        if step.id:
            prefix = "        " if started else "      - "
            lines.append(f"{prefix}id: {step.id}\n")
            started = True
        if step.condition is not None:
            prefix = "        " if started else "      - "
            lines.append(f"{prefix}if: {_cond_to_actions(step.condition)}\n")
            started = True
        shell = step.shell or self._default_posix_shell
        if shell:
            prefix = "        " if started else "      - "
            lines.append(f"{prefix}shell: {yaml_scalar(shell)}\n")
            started = True
        if step.working_directory:
            prefix = "        " if started else "      - "
            lines.append(
                f"{prefix}working-directory: {yaml_scalar(step.working_directory)}\n"
            )
            started = True
        if step.continue_on_error:
            prefix = "        " if started else "      - "
            lines.append(f"{prefix}continue-on-error: true\n")
            started = True
        if step.env:
            prefix = "        " if started else "      - "
            lines.append(f"{prefix}env:\n")
            for k, v in step.env:
                lines.append(f"          {k}: {_actions_yaml_value(v)}\n")
            started = True
        run_indent = "        " if started else "      - "
        if "\n" not in step.run:
            lines.append(f"{run_indent}run: {yaml_scalar(step.run)}\n")
        else:
            lines.append(f"{run_indent}run: |\n")
            for raw_line in step.run.splitlines():
                lines.append(f"          {raw_line}\n" if raw_line else "\n")
        return "".join(lines)

    def _render_setup_uv(self, step: SetupUvSpec) -> str:
        pin = self._pins.get("setup-uv", "")
        if not pin:
            return ""
        lines = [f"      - uses: {pin}\n"]
        if step.condition is not None:
            lines.append(f"        if: {_cond_to_actions(step.condition)}\n")
        lines.append("        with:\n")
        if step.version:
            lines.append(f"          version: {yaml_string(step.version)}\n")
        enable = "true" if step.enable_cache else "false"
        lines.append(f"          enable-cache: {enable}\n")
        return "".join(lines)

    def _render_step(self, step: Step) -> str:
        if isinstance(step, CheckoutSpec):
            return self._render_checkout(step)
        if isinstance(step, SetupUvSpec):
            return self._render_setup_uv(step)
        if isinstance(step, CacheSpec):
            return self._render_cache(step)
        if isinstance(step, ArtifactUploadSpec):
            return self._render_upload(step)
        if isinstance(step, ArtifactDownloadSpec):
            return self._render_download(step)
        if isinstance(step, PagesDeploySpec):
            return self._render_pages_steps(step)
        if isinstance(step, ZeroCheckoutRefCheckSpec):
            return self._render_ref_check(step)
        return self._render_shell_step(step)

    def _effective_job_condition(
        self,
        job: JobSpec,
        *,
        always_jobs: frozenset[str],
        label_cond: Condition | None,
    ) -> Condition | None:
        terms: list[Condition] = []
        if job.always:
            # An always() job runs whatever its upstream did, so the label
            # filter must gate it too: on a `labeled` event for any other
            # label every upstream job skips, and a verdict job that still
            # ran would judge legs that never existed and go red.
            if job.condition is None:
                return Always() if label_cond is None else And((Always(), label_cond))
            if _contains_always(job.condition):
                if label_cond is None:
                    return job.condition
                return And((job.condition, label_cond))
            if label_cond is None:
                return And((Always(), job.condition))
            return And((Always(), job.condition, label_cond))

        always_needs = tuple(n for n in job.needs if n in always_jobs)
        if always_needs:
            # Actions' implicit success() walks transitively through an
            # always() fan-in job to skipped ancestors; guarding direct
            # always() needs preserves on-success behavior without running
            # on upstream failure.
            terms.append(Always())
            for need in always_needs:
                terms.append(Eq(NeedResultRef(need), "success"))

        if label_cond is not None and not job.needs:
            terms.append(label_cond)
        if job.condition is not None:
            terms.append(job.condition)
        if not terms:
            return None
        if len(terms) == 1:
            return terms[0]
        return And(tuple(terms))

    def _effective_permissions(self, job: JobSpec) -> tuple[tuple[str, str], ...]:
        if not self._emit_permissions:
            return ()
        perms: dict[str, str] = {}
        if job.access == "minimal":
            perms["contents"] = "read"
        else:
            perms["contents"] = "write"
        if job.oidc and self.supports("oidc"):
            perms["id-token"] = "write"
        if job.pages is not None:
            perms["contents"] = "read"
            perms["pages"] = "write"
            perms["id-token"] = "write"
        for scope, level in job.permissions:
            perms[scope] = level
        return tuple(perms.items())

    def _render_job(
        self,
        job: JobSpec,
        *,
        always_jobs: frozenset[str],
        label_cond: Condition | None,
    ) -> str:
        if job.child_trigger is not None:
            self.require(
                "child_pipelines",
                reason=f"job {job.name!r} triggers a child pipeline",
            )
        if job.pages is not None:
            self.require("pages_deploy", reason=f"job {job.name!r} deploys Pages")

        lines: list[str] = []
        if job.note:
            lines.append(yaml_comment(job.note, indent="  "))
        lines.append(f"  {job.name}:\n")
        if job.display_name is not None:
            lines.append(f"    name: {_actions_yaml_value(job.display_name)}\n")
        if isinstance(job.runs_on, tuple):
            runs_on_s = _actions_scalar_list(job.runs_on)
        else:
            runs_on_s = _actions_yaml_value(job.runs_on)
        lines.append(f"    runs-on: {runs_on_s}\n")

        if job.needs:
            if len(job.needs) == 1:
                lines.append(f"    needs: {job.needs[0]}\n")
            else:
                lines.append(f"    needs: [{', '.join(job.needs)}]\n")

        eff_cond = self._effective_job_condition(
            job, always_jobs=always_jobs, label_cond=label_cond
        )
        if eff_cond is not None:
            lines.append(f"    if: {_cond_to_actions(eff_cond)}\n")

        if job.timeout_minutes is not None:
            lines.append(f"    timeout-minutes: {job.timeout_minutes}\n")

        perms = self._effective_permissions(job)
        if perms:
            lines.append("    permissions:\n")
            for scope, level in perms:
                lines.append(f"      {scope}: {level}\n")

        if self.supports("environments"):
            env_name = job.environment or (
                job.pages.environment if job.pages is not None else ""
            )
            env_url = job.environment_url
            if env_url is None and job.pages is not None:
                env_url = StepOutputRef(job.pages.step_id, job.pages.url_output)
            if env_name:
                if env_url is not None:
                    lines.append("    environment:\n")
                    lines.append(f"      name: {yaml_scalar(env_name)}\n")
                    lines.append(f"      url: {_actions_yaml_value(env_url)}\n")
                else:
                    lines.append(f"    environment: {yaml_scalar(env_name)}\n")

        if job.concurrency is not None and self.supports("concurrency"):
            lines.append(self._render_concurrency(job.concurrency, indent="    "))

        if job.outputs:
            lines.append("    outputs:\n")
            for out_k, out_v in job.outputs:
                lines.append(f"      {out_k}: {_actions_yaml_value(out_v)}\n")

        if job.matrix is not None:
            ff = job.fail_fast if job.fail_fast is not None else job.matrix.fail_fast
            lines.append(self._render_matrix(job.matrix, fail_fast=ff))

        env_items: list[tuple[str, str]] = []
        seen_env: set[str] = set()
        for k, v in job.env:
            seen_env.add(k)
            env_items.append((k, _actions_yaml_value(v)))
        for cred in job.credentials:
            if cred.env_var not in seen_env:
                seen_env.add(cred.env_var)
                env_items.append(
                    (cred.env_var, _actions_yaml_value(SecretRef(cred.secret_name)))
                )
        if env_items:
            lines.append("    env:\n")
            for k, val in env_items:
                lines.append(f"      {k}: {val}\n")

        step_blocks: list[str] = []
        for cache in job.caches:
            rendered_cache = self._render_cache(cache)
            if rendered_cache:
                step_blocks.append(rendered_cache)
        for step in job.steps:
            rendered_step = self._render_step(step)
            if rendered_step:
                step_blocks.append(rendered_step)
        if job.pages is not None:
            step_blocks.append(self._render_pages_steps(job.pages))

        if step_blocks:
            lines.append("    steps:\n")
            lines.extend(step_blocks)
        return "".join(lines)

    def _render_workflow(self, workflow: WorkflowSpec) -> str:
        lines: list[str] = [f"name: {yaml_scalar(workflow.name)}\n\n"]
        if workflow.note:
            lines.append(yaml_comment(workflow.note))
        if workflow.triggers is None:
            raise CIError(
                f"workflow {workflow.name!r} requires triggers for {self._kind}"
            )
        lines.append(self._render_triggers(workflow.triggers))

        if self._emit_permissions and workflow.permissions:
            lines.append("\npermissions:\n")
            for scope, level in workflow.permissions:
                lines.append(f"  {scope}: {level}\n")

        if workflow.env:
            lines.append("\nenv:\n")
            for k, v in workflow.env:
                lines.append(f"  {k}: {_actions_yaml_value(v)}\n")

        if workflow.concurrency is not None and self.supports("concurrency"):
            lines.append(
                "\n" + self._render_concurrency(workflow.concurrency, indent="")
            )

        label_cond = (
            _label_filter_condition(workflow.triggers.pull_request)
            if workflow.triggers.pull_request is not None
            else None
        )
        always_jobs = frozenset(j.name for j in workflow.jobs if j.always)
        lines.append("\njobs:\n")
        for job in workflow.jobs:
            lines.append(
                self._render_job(job, always_jobs=always_jobs, label_cond=label_cond)
            )
        return "".join(lines)


class GithubActions(_ActionsBackendBase):
    """GitHub Actions backend emitting `.github/workflows/*.yml`."""

    _kind: str = "github-actions"
    _dir_prefix: str = ".github/workflows"
    _capabilities: frozenset[str] = frozenset(
        {
            "environments",
            "oidc",
            "workflow_run",
            "concurrency",
            "matrix_dynamic",
            "action_caches",
            "pages_deploy",
            "scoped_secrets",
            "typed_inputs",
            "auto_cancel",
        }
    )
    _pins: Mapping[str, str] = GITHUB_ACTIONS_PINS
    _emit_permissions: bool = True
    _default_posix_shell: str = ""


class GiteaActions(_ActionsBackendBase):
    """Gitea Actions backend for Gitea 28.0+ emitting `.gitea/workflows/*.yml`."""

    _kind: str = "gitea-actions"
    _dir_prefix: str = ".gitea/workflows"
    _capabilities: frozenset[str] = frozenset(
        {
            "workflow_run",
            "concurrency",
            "matrix_dynamic",
            "auto_cancel",
        }
    )
    _pins: Mapping[str, str] = GITEA_ACTIONS_PINS
    _emit_permissions: bool = False
    _default_posix_shell: str = "bash"


__all__ = [
    "ACTION_PINS",
    "GITEA_ACTIONS_PINS",
    "GITHUB_ACTIONS_PINS",
    "GiteaActions",
    "GithubActions",
]
