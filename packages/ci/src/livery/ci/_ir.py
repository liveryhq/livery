"""Generic, host-neutral CI intermediate representation (IR).

Callers construct a [livery.ci.PipelineSpec][] containing one or more
[livery.ci.WorkflowSpec][] definitions, each composed of typed triggers,
jobs, steps, matrices, caches, artifacts, credentials, and structured
expressions. Backends compile that model into host-specific files.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypeAlias

from livery.ci._errors import CIError
from livery.ci._expr import Condition, ExprValue, OutputRef, reject_foreign_syntax

#: Named capabilities that CI backends declare and callers may probe.
Capability: TypeAlias = Literal[
    "environments",
    "oidc",
    "workflow_run",
    "concurrency",
    "matrix_dynamic",
    "action_caches",
    "pages_deploy",
    "scoped_secrets",
    "child_pipelines",
    "typed_inputs",
    "auto_cancel",
]
"""Named capabilities that a [livery.ci.Backend][] declares."""

#: All canonical capability names defined by the IR.
ALL_CAPABILITIES: frozenset[Capability] = frozenset(
    {
        "environments",
        "oidc",
        "workflow_run",
        "concurrency",
        "matrix_dynamic",
        "action_caches",
        "pages_deploy",
        "scoped_secrets",
        "child_pipelines",
        "typed_inputs",
        "auto_cancel",
    }
)
"""Canonical set of all declared [livery.ci.Capability][] values."""

#: Access levels a CI job may request.
AccessLevel: TypeAlias = Literal["minimal", "write", "admin"]
"""Privilege tier for a CI job (`minimal`, `write`, or `admin`)."""

#: Trust boundary of a CI trigger.
TrustLevel: TypeAlias = Literal["untrusted", "trusted"]
"""Trust level of the code executing under a trigger."""

#: Cache step operational modes.
CacheMode: TypeAlias = Literal["restore", "save", "restore-save", "lookup-only"]
"""Mode controlling how a [livery.ci.CacheSpec][] interacts with host cache."""

#: Input value types for workflow dispatch and pipeline inputs.
InputType: TypeAlias = Literal["string", "boolean", "choice"]
"""Declared value type of a [livery.ci.WorkflowInputSpec][]."""

#: Artifact behavior when no files match upload paths.
MissingFilesBehavior: TypeAlias = Literal["warn", "error", "ignore"]
"""Action taken when [livery.ci.ArtifactUploadSpec][] matches zero files."""

#: Child pipeline trigger dependency strategy.
ChildStrategy: TypeAlias = Literal["depend", "mirror"]
"""Propagation strategy for [livery.ci.ChildTriggerSpec][]."""

_ACCESS_LEVELS: frozenset[str] = frozenset({"minimal", "write", "admin"})
_TRUST_LEVELS: frozenset[str] = frozenset({"untrusted", "trusted"})
_CACHE_MODES: frozenset[str] = frozenset(
    {"restore", "save", "restore-save", "lookup-only"}
)
_INPUT_TYPES: frozenset[str] = frozenset({"string", "boolean", "choice"})
_MISSING_FILES_MODES: frozenset[str] = frozenset({"warn", "error", "ignore"})
_CHILD_STRATEGIES: frozenset[str] = frozenset({"depend", "mirror"})


def _check_str(value: str, *, context: str, allow_empty: bool = False) -> None:
    reject_foreign_syntax(value, context=context)
    if not allow_empty and not value.strip():
        raise CIError(f"{context} must be non-empty")


def _check_expr(value: ExprValue, *, context: str) -> None:
    if isinstance(value, str):
        reject_foreign_syntax(value, context=context)


def _check_kv_exprs(pairs: tuple[tuple[str, ExprValue], ...], *, context: str) -> None:
    for key, val in pairs:
        _check_str(key, context=f"{context} key")
        _check_expr(val, context=f"{context}[{key!r}]")


@dataclass(frozen=True)
class CredentialSpec:
    """One secret credential bound into a privileged CI job.

    Attributes:
        name: Logical credential identifier.
        access: Minimum job access level (`write` or `admin`).
        reads_as: Environment variable name exposed to the job.
        secret: Secret identifier stored on the CI host.
        optional: Whether the credential may be omitted.
        doc: Human-readable description of the credential.
    """

    name: str
    access: AccessLevel = "write"
    reads_as: str = ""
    secret: str = ""
    optional: bool = False
    doc: str = ""

    def __post_init__(self) -> None:
        """Validate credential names and access tier."""
        _check_str(self.name, context="CredentialSpec.name")
        if self.access not in _ACCESS_LEVELS:
            raise CIError(f"invalid CredentialSpec.access {self.access!r}")
        if self.access == "minimal":
            raise CIError("CredentialSpec.access must be 'write' or 'admin'")
        _check_str(self.reads_as, context="CredentialSpec.reads_as", allow_empty=True)
        _check_str(self.secret, context="CredentialSpec.secret", allow_empty=True)
        _check_str(self.doc, context="CredentialSpec.doc", allow_empty=True)

    @property
    def env_var(self) -> str:
        """Return the environment variable name exposed to the job."""
        return self.reads_as or self.secret or self.name

    @property
    def secret_name(self) -> str:
        """Return the secret identifier stored on the CI host."""
        return self.secret or self.reads_as or self.name


@dataclass(frozen=True)
class OidcAudience:
    """An OIDC identity token audience requested by a privileged job.

    Attributes:
        audience: Target token audience string.
        reads_as: Environment variable receiving the minted JWT where hosts
            expose tokens by variable.
    """

    audience: str
    reads_as: str

    def __post_init__(self) -> None:
        """Validate audience and variable names."""
        _check_str(self.audience, context="OidcAudience.audience")
        _check_str(self.reads_as, context="OidcAudience.reads_as")


@dataclass(frozen=True)
class ConcurrencySpec:
    """Workflow- or job-level concurrency serialization rule.

    Attributes:
        group: Group key expression serializing overlapping runs.
        cancel_in_progress: Whether a newer run cancels an active one.
    """

    group: ExprValue
    cancel_in_progress: bool = False

    def __post_init__(self) -> None:
        """Validate group expression."""
        _check_expr(self.group, context="ConcurrencySpec.group")
        if isinstance(self.group, str) and not self.group.strip():
            raise CIError("ConcurrencySpec.group must be non-empty")


@dataclass(frozen=True)
class WorkflowInputSpec:
    """Typed parameter accepted by manual dispatch or scheduled pipelines.

    Attributes:
        name: Parameter name.
        description: Human-readable prompt description.
        required: Whether callers must provide a value.
        default: Default value when optional and omitted.
        options: Allowed values constraining the input.
        regex: Regular expression constraining string values.
        input_type: Declared value type (`string`, `boolean`, or `choice`).
    """

    name: str
    description: str = ""
    required: bool = False
    default: str = ""
    options: tuple[str, ...] = ()
    regex: str = ""
    input_type: InputType = "string"

    def __post_init__(self) -> None:
        """Validate input metadata, options, and regex."""
        _check_str(self.name, context="WorkflowInputSpec.name")
        _check_str(
            self.description,
            context="WorkflowInputSpec.description",
            allow_empty=True,
        )
        _check_str(self.default, context="WorkflowInputSpec.default", allow_empty=True)
        _check_str(self.regex, context="WorkflowInputSpec.regex", allow_empty=True)
        if self.input_type not in _INPUT_TYPES:
            raise CIError(f"invalid WorkflowInputSpec.input_type {self.input_type!r}")
        for option in self.options:
            _check_str(option, context="WorkflowInputSpec.options entry")
        if self.input_type == "choice" and not self.options:
            raise CIError("choice WorkflowInputSpec requires non-empty options")


@dataclass(frozen=True)
class WorkflowRunFilter:
    """Trigger filter matching completed upstream workflow runs.

    Attributes:
        workflows: Non-empty tuple of upstream workflow names.
        types: Activity types to trigger on.
        branches: Optional branch filter.
    """

    workflows: tuple[str, ...]
    types: tuple[str, ...] = ("completed",)
    branches: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Validate upstream workflow names and filters."""
        if not self.workflows:
            raise CIError("WorkflowRunFilter.workflows must be non-empty")
        for wf in self.workflows:
            _check_str(wf, context="WorkflowRunFilter.workflows entry")
        if not self.types:
            raise CIError("WorkflowRunFilter.types must be non-empty")
        for kind in self.types:
            _check_str(kind, context="WorkflowRunFilter.types entry")
        for branch in self.branches:
            _check_str(branch, context="WorkflowRunFilter.branches entry")


@dataclass(frozen=True)
class PullRequestTrigger:
    """Trigger firing on pull request or merge request events.

    Attributes:
        types: Activity types to trigger on.
        branches: Optional target branch filters.
        label_filter: Optional label name restricting `labeled` runs.
    """

    types: tuple[str, ...] = ("opened", "synchronize", "reopened", "labeled")
    branches: tuple[str, ...] = ()
    label_filter: str = ""

    def __post_init__(self) -> None:
        """Validate activity types, branches, and label filter."""
        if not self.types:
            raise CIError("PullRequestTrigger.types must be non-empty")
        for kind in self.types:
            _check_str(kind, context="PullRequestTrigger.types entry")
        for branch in self.branches:
            _check_str(branch, context="PullRequestTrigger.branches entry")
        _check_str(
            self.label_filter,
            context="PullRequestTrigger.label_filter",
            allow_empty=True,
        )


@dataclass(frozen=True)
class PushTrigger:
    """Trigger firing on branch pushes, optionally filtered by changed paths.

    Attributes:
        branches: Non-empty tuple of branch patterns.
        paths: Optional path glob patterns restricting runs.
    """

    branches: tuple[str, ...] = ("main",)
    paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Validate branches and path globs."""
        if not self.branches:
            raise CIError("PushTrigger.branches must be non-empty")
        for branch in self.branches:
            _check_str(branch, context="PushTrigger.branches entry")
        for path in self.paths:
            _check_str(path, context="PushTrigger.paths entry")


@dataclass(frozen=True)
class ScheduleTrigger:
    """Trigger firing on one or more 5-field UTC cron schedules.

    Attributes:
        crons: Non-empty tuple of 5-field cron expressions.
    """

    crons: tuple[str, ...]

    def __post_init__(self) -> None:
        """Validate non-empty cron list."""
        if not self.crons:
            raise CIError("ScheduleTrigger.crons must be non-empty")
        for expr in self.crons:
            _check_str(expr, context="ScheduleTrigger.crons entry")


@dataclass(frozen=True)
class DispatchTrigger:
    """Trigger firing on manual or API workflow dispatch.

    Attributes:
        inputs: Optional typed inputs accepted at dispatch time.
    """

    inputs: tuple[WorkflowInputSpec, ...] = ()

    def __post_init__(self) -> None:
        """Validate input names are unique."""
        seen: set[str] = set()
        for item in self.inputs:
            if item.name in seen:
                raise CIError(f"duplicate dispatch input {item.name!r}")
            seen.add(item.name)


@dataclass(frozen=True)
class TriggerSpec:
    """Set of events that start a [livery.ci.WorkflowSpec][].

    Attributes:
        pull_request: Pull request / merge request trigger, if enabled.
        push: Branch push trigger, if enabled.
        schedule: Cron schedule trigger, if enabled.
        workflow_dispatch: Manual dispatch trigger, if enabled.
        workflow_run: Upstream workflow completion trigger, if enabled.
        trust: Trust boundary (`untrusted` or `trusted`).
    """

    pull_request: PullRequestTrigger | None = None
    push: PushTrigger | None = None
    schedule: ScheduleTrigger | None = None
    workflow_dispatch: DispatchTrigger | None = None
    workflow_run: WorkflowRunFilter | None = None
    trust: TrustLevel = "trusted"

    def __post_init__(self) -> None:
        """Validate at least one trigger event is declared."""
        if self.trust not in _TRUST_LEVELS:
            raise CIError(f"invalid TriggerSpec.trust {self.trust!r}")
        if (
            self.pull_request is None
            and self.push is None
            and self.schedule is None
            and self.workflow_dispatch is None
            and self.workflow_run is None
        ):
            raise CIError("TriggerSpec requires at least one event trigger")


@dataclass(frozen=True)
class CheckoutSpec:
    """Repository checkout step specification.

    Attributes:
        fetch_depth: Git fetch depth (`0` for full history, `None` for host default).
        blobless: Whether to request a blobless partial clone (`filter: blob:none`).
            Backends automatically omit blobless filtering when `lfs` is true.
        lfs: Whether to fetch Git LFS objects.
        fetch_tags: Whether to fetch all tags.
        ref: Optional branch, tag, or commit expression to check out.
        persist_credentials: Whether to keep checkout credentials in git config.
        token: Optional authentication token expression.
        condition: Optional step condition.
        name: Optional display name.
    """

    fetch_depth: int | None = None
    blobless: bool = False
    lfs: bool = False
    fetch_tags: bool = False
    ref: ExprValue | None = None
    persist_credentials: bool | None = None
    token: ExprValue | None = None
    condition: Condition | None = None
    name: str = ""

    def __post_init__(self) -> None:
        """Validate fetch depth, expressions, and step name."""
        if self.fetch_depth is not None and self.fetch_depth < 0:
            raise CIError(
                f"CheckoutSpec.fetch_depth must be >= 0, got {self.fetch_depth}"
            )
        if self.ref is not None:
            _check_expr(self.ref, context="CheckoutSpec.ref")
        if self.token is not None:
            _check_expr(self.token, context="CheckoutSpec.token")
        _check_str(self.name, context="CheckoutSpec.name", allow_empty=True)


@dataclass(frozen=True)
class CacheSpec:
    """Build or dependency cache specification.

    Attributes:
        paths: Non-empty tuple of paths or path expressions to cache.
        key: Primary cache key expression.
        id: Optional step identifier (used to read `cache-hit` output).
        name: Optional display name.
        restore_keys: Ordered fallback prefix expressions.
        mode: Cache action mode (`restore`, `save`, `restore-save`, or `lookup-only`).
        condition: Optional step condition.
        key_files: Explicit file paths for file-based cache keys.
    """

    paths: tuple[ExprValue, ...]
    key: ExprValue
    id: str = ""
    name: str = ""
    restore_keys: tuple[ExprValue, ...] = ()
    mode: CacheMode = "restore-save"
    condition: Condition | None = None
    key_files: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Validate paths, key expression, and mode."""
        if not self.paths:
            raise CIError("CacheSpec.paths must be non-empty")
        for path in self.paths:
            _check_expr(path, context="CacheSpec.paths entry")
            if isinstance(path, str) and not path.strip():
                raise CIError("CacheSpec.paths entry must be non-empty")
        _check_expr(self.key, context="CacheSpec.key")
        if isinstance(self.key, str) and not self.key.strip():
            raise CIError("CacheSpec.key must be non-empty")
        _check_str(self.id, context="CacheSpec.id", allow_empty=True)
        _check_str(self.name, context="CacheSpec.name", allow_empty=True)
        for rk in self.restore_keys:
            _check_expr(rk, context="CacheSpec.restore_keys entry")
        if self.mode not in _CACHE_MODES:
            raise CIError(f"invalid CacheSpec.mode {self.mode!r}")
        for kf in self.key_files:
            _check_str(kf, context="CacheSpec.key_files entry")


@dataclass(frozen=True)
class ArtifactUploadSpec:
    """Artifact upload step specification.

    Attributes:
        name: Artifact name expression.
        paths: Non-empty tuple of file or directory globs to upload.
        retention_days: Retention days (`0` uses host default).
        always: Whether to upload even after a prior step failure.
        include_hidden_files: Whether hidden dotfiles are included.
        if_no_files_found: Behavior when zero files match (`warn`, `error`, `ignore`).
        condition: Optional step condition.
        step_name: Optional display name.
    """

    name: ExprValue
    paths: tuple[str, ...]
    retention_days: int = 0
    always: bool = False
    include_hidden_files: bool = False
    if_no_files_found: MissingFilesBehavior = "warn"
    condition: Condition | None = None
    step_name: str = ""

    def __post_init__(self) -> None:
        """Validate artifact name, paths, and retention."""
        _check_expr(self.name, context="ArtifactUploadSpec.name")
        if isinstance(self.name, str) and not self.name.strip():
            raise CIError("ArtifactUploadSpec.name must be non-empty")
        if not self.paths:
            raise CIError("ArtifactUploadSpec.paths must be non-empty")
        for path in self.paths:
            _check_str(path, context="ArtifactUploadSpec.paths entry")
        if self.retention_days < 0:
            raise CIError("ArtifactUploadSpec.retention_days must be >= 0")
        if self.if_no_files_found not in _MISSING_FILES_MODES:
            raise CIError(
                "invalid ArtifactUploadSpec.if_no_files_found"
                f" {self.if_no_files_found!r}"
            )
        _check_str(
            self.step_name, context="ArtifactUploadSpec.step_name", allow_empty=True
        )


@dataclass(frozen=True)
class ArtifactDownloadSpec:
    """Artifact download step specification.

    Attributes:
        name: Artifact name expression (empty when using *pattern*).
        path: Destination directory relative to the workspace.
        pattern: Optional glob pattern matching multiple artifacts.
        merge_multiple: Whether matched artifacts unpack into the same directory.
        continue_on_error: Whether missing artifacts are tolerated.
        condition: Optional step condition.
        step_name: Optional display name.
    """

    name: ExprValue = ""
    path: str = ""
    pattern: ExprValue | None = None
    merge_multiple: bool = False
    continue_on_error: bool = False
    condition: Condition | None = None
    step_name: str = ""

    def __post_init__(self) -> None:
        """Validate artifact selection and destination path."""
        _check_expr(self.name, context="ArtifactDownloadSpec.name")
        if self.pattern is not None:
            _check_expr(self.pattern, context="ArtifactDownloadSpec.pattern")
        has_name = not (isinstance(self.name, str) and not self.name.strip())
        if not has_name and self.pattern is None:
            raise CIError("ArtifactDownloadSpec requires either name or pattern")
        _check_str(self.path, context="ArtifactDownloadSpec.path", allow_empty=True)
        _check_str(
            self.step_name, context="ArtifactDownloadSpec.step_name", allow_empty=True
        )


@dataclass(frozen=True)
class PagesDeploySpec:
    """Static site Pages deployment specification.

    Attributes:
        path: Built site directory to publish.
        environment: Deployment environment name on hosts that use one.
        url_output: Output key carrying the deployed site URL.
        step_id: Step identifier assigned to the deploy step on Actions hosts.
        condition: Optional step condition.
    """

    path: str
    environment: str = "github-pages"
    url_output: str = "page_url"
    step_id: str = "deployment"
    condition: Condition | None = None

    def __post_init__(self) -> None:
        """Validate Pages path and identifiers."""
        _check_str(self.path, context="PagesDeploySpec.path")
        _check_str(self.environment, context="PagesDeploySpec.environment")
        _check_str(self.url_output, context="PagesDeploySpec.url_output")
        _check_str(self.step_id, context="PagesDeploySpec.step_id")


@dataclass(frozen=True)
class ChildTriggerSpec:
    """Dynamic child pipeline trigger referencing an upstream artifact file.

    Attributes:
        artifact_job: Upstream job name that produced *artifact_path*.
        artifact_path: Repository-relative path of the generated child YAML file.
        strategy: Status propagation strategy (`depend` or `mirror`).
        parent_vars: Variables forwarded from the parent into the child pipeline.
    """

    artifact_job: str
    artifact_path: str
    strategy: ChildStrategy = "mirror"
    parent_vars: tuple[tuple[str, ExprValue], ...] = ()

    def __post_init__(self) -> None:
        """Validate upstream job, artifact path, strategy, and parent variables."""
        _check_str(self.artifact_job, context="ChildTriggerSpec.artifact_job")
        _check_str(self.artifact_path, context="ChildTriggerSpec.artifact_path")
        if self.strategy not in _CHILD_STRATEGIES:
            raise CIError(f"invalid ChildTriggerSpec.strategy {self.strategy!r}")
        _check_kv_exprs(self.parent_vars, context="ChildTriggerSpec.parent_vars")


@dataclass(frozen=True)
class ZeroCheckoutRefCheckSpec:
    """Authenticated zero-checkout `git ls-remote` ref comparison step.

    Compares *primary_ref* against *compare_ref* (when set) using an HTTP
    Basic authorization header passed via `GIT_CONFIG_*` environment
    variables so credentials never appear in command arguments or URLs.

    Attributes:
        name: Display name for the step.
        id: Step identifier exporting *output_name*.
        primary_ref: Primary Git ref to inspect (for example `refs/heads/main`).
        compare_ref: Optional second ref to compare against *primary_ref*.
        output_name: Output name set to `"true"` when changed or `"false"` when equal.
        token: Optional authentication token expression; defaults to the host token.
        condition: Optional step condition.
    """

    name: str = "Check remote ref"
    id: str = "ref_check"
    primary_ref: str = "refs/heads/main"
    compare_ref: str = ""
    output_name: str = "changed"
    token: ExprValue | None = None
    condition: Condition | None = None

    def __post_init__(self) -> None:
        """Validate refs, identifiers, and optional token expression."""
        _check_str(self.name, context="ZeroCheckoutRefCheckSpec.name")
        _check_str(self.id, context="ZeroCheckoutRefCheckSpec.id")
        _check_str(self.primary_ref, context="ZeroCheckoutRefCheckSpec.primary_ref")
        _check_str(
            self.compare_ref,
            context="ZeroCheckoutRefCheckSpec.compare_ref",
            allow_empty=True,
        )
        _check_str(self.output_name, context="ZeroCheckoutRefCheckSpec.output_name")
        if self.token is not None:
            _check_expr(self.token, context="ZeroCheckoutRefCheckSpec.token")


@dataclass(frozen=True)
class MatrixSpec:
    """Static or dynamic job matrix expansion specification.

    Provide either static *axes* / *include* entries, or a *dynamic*
    [livery.ci.OutputRef][] pointing to a JSON matrix payload produced by an
    upstream job.

    Attributes:
        axes: Static matrix axis definitions as `(axis_name, values)` pairs.
        include: Explicit matrix include entries as tuples of `(key, value)` pairs.
        dynamic: Upstream job output expression returning a JSON matrix object.
        fail_fast: Whether one matrix leg failure cancels sibling legs.
    """

    axes: tuple[tuple[str, tuple[str | int | bool, ...]], ...] = ()
    include: tuple[tuple[tuple[str, str | int | bool | tuple[str, ...]], ...], ...] = ()
    dynamic: OutputRef | None = None
    fail_fast: bool = False

    def __post_init__(self) -> None:
        """Validate static vs dynamic mutual exclusion and clean values."""
        has_static = bool(self.axes or self.include)
        if self.dynamic is not None and has_static:
            raise CIError("MatrixSpec cannot set both dynamic and static axes/include")
        if self.dynamic is None and not has_static:
            raise CIError("MatrixSpec requires either dynamic or static axes/include")
        for axis, values in self.axes:
            _check_str(axis, context="MatrixSpec.axes key")
            if not values:
                raise CIError(f"MatrixSpec axis {axis!r} must have at least one value")
            for val in values:
                if isinstance(val, str):
                    reject_foreign_syntax(val, context=f"MatrixSpec.axes[{axis!r}]")
        for entry in self.include:
            if not entry:
                raise CIError("MatrixSpec.include entry must be non-empty")
            for key, inc_val in entry:
                _check_str(key, context="MatrixSpec.include key")
                if isinstance(inc_val, str):
                    reject_foreign_syntax(
                        inc_val, context=f"MatrixSpec.include[{key!r}]"
                    )
                elif isinstance(inc_val, tuple):
                    if not inc_val:
                        raise CIError(f"MatrixSpec.include[{key!r}] must be non-empty")
                    for item in inc_val:
                        _check_str(item, context=f"MatrixSpec.include[{key!r}] entry")


@dataclass(frozen=True)
class StepSpec:
    """Shell command step inside a [livery.ci.JobSpec][].

    Attributes:
        run: Shell command or script executed by this step.
        name: Optional display name.
        id: Optional step identifier for referencing outputs.
        env: Ordered `(name, value)` step environment bindings.
        condition: Optional step condition.
        shell: Optional shell override (for example `bash`).
        working_directory: Optional relative working directory.
        continue_on_error: Whether step failure is ignored.
    """

    run: str
    name: str = ""
    id: str = ""
    env: tuple[tuple[str, ExprValue], ...] = ()
    condition: Condition | None = None
    shell: str = ""
    working_directory: str = ""
    continue_on_error: bool = False

    def __post_init__(self) -> None:
        """Validate command, identifiers, and environment bindings."""
        _check_str(self.run, context="StepSpec.run")
        _check_str(self.name, context="StepSpec.name", allow_empty=True)
        _check_str(self.id, context="StepSpec.id", allow_empty=True)
        _check_kv_exprs(self.env, context="StepSpec.env")
        _check_str(self.shell, context="StepSpec.shell", allow_empty=True)
        _check_str(
            self.working_directory,
            context="StepSpec.working_directory",
            allow_empty=True,
        )


@dataclass(frozen=True)
class SetupUvSpec:
    """Install a pinned `uv` toolchain on hosts that provide a native setup action.

    Attributes:
        version: Optional pinned `uv` version string (for example `0.13.12`).
        enable_cache: Whether the setup action's built-in cache is enabled.
        condition: Optional step condition.
    """

    version: str = ""
    enable_cache: bool = False
    condition: Condition | None = None

    def __post_init__(self) -> None:
        """Validate optional version string."""
        _check_str(self.version, context="SetupUvSpec.version", allow_empty=True)


#: Union of all typed step specifications accepted in [livery.ci.JobSpec][].
Step: TypeAlias = (
    StepSpec
    | CheckoutSpec
    | SetupUvSpec
    | CacheSpec
    | ArtifactUploadSpec
    | ArtifactDownloadSpec
    | PagesDeploySpec
    | ZeroCheckoutRefCheckSpec
)
"""Union of shell and built-in typed step specifications."""


@dataclass(frozen=True)
class JobSpec:
    """One CI job within a [livery.ci.WorkflowSpec][].

    Attributes:
        name: Unique job identifier within its workflow.
        display_name: Optional human-readable display name expression rendered
            as `name:` on Actions backends.
        runs_on: Runner label, expression, or tuple of runner labels.
        image: Optional container image expression for container-based backends.
        tags: Optional runner selection tags (for example on GitLab CI).
        needs: Upstream job names that must complete before this job.
        parent_needs: Upstream `(pipeline_var, job_name)` pairs from a parent
            pipeline (used by dynamic child pipeline jobs such as `gate` to
            fetch parent-pipeline `plan` artifacts on GitLab CI).
        condition: Optional job-level execution condition.
        always: Whether the job runs even if upstream needed jobs failed or skipped.
        access: Privilege tier (`minimal`, `write`, or `admin`).
        permissions: Explicit fine-grained token permissions as `(scope, level)` pairs.
        environment: Optional deployment environment name.
        environment_url: Optional expression for the deployed environment URL.
        concurrency: Optional job-level concurrency serialization rule.
        timeout_minutes: Optional job timeout in minutes.
        outputs: Exported job outputs as `(name, expression)` pairs.
        matrix: Optional static or dynamic matrix expansion.
        fail_fast: Optional override for matrix fail-fast behavior.
        credentials: Secret credentials exposed to `write` or `admin` jobs.
        oidc: OIDC identity token audiences requested by `write` or `admin` jobs.
        env: Job-level environment variable bindings.
        caches: Job-level cache definitions.
        steps: Ordered executable steps in the job.
        pages: Optional native Pages deployment configuration for this job.
        child_trigger: Optional dynamic child pipeline trigger configuration.
        interruptible: Explicit override for whether newer runs may cancel this job.
        stage: Pipeline stage name for stage-ordered backends.
        note: Optional explanatory comment rendered above the job.
    """

    name: str
    display_name: ExprValue | None = None
    runs_on: ExprValue | tuple[str, ...] = "ubuntu-latest"
    image: ExprValue | None = None
    tags: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    parent_needs: tuple[tuple[str, str], ...] = ()
    condition: Condition | None = None
    always: bool = False
    access: AccessLevel = "minimal"
    permissions: tuple[tuple[str, str], ...] = ()
    environment: str = ""
    environment_url: ExprValue | None = None
    concurrency: ConcurrencySpec | None = None
    timeout_minutes: int | None = None
    outputs: tuple[tuple[str, ExprValue], ...] = ()
    matrix: MatrixSpec | None = None
    fail_fast: bool | None = None
    credentials: tuple[CredentialSpec, ...] = ()
    oidc: tuple[OidcAudience, ...] = ()
    env: tuple[tuple[str, ExprValue], ...] = ()
    caches: tuple[CacheSpec, ...] = ()
    steps: tuple[Step, ...] = ()
    pages: PagesDeploySpec | None = None
    child_trigger: ChildTriggerSpec | None = None
    interruptible: bool | None = None
    stage: str = "check"
    note: str = ""

    def __post_init__(self) -> None:
        """Validate job structure, privilege boundaries, and clean expressions."""
        _check_str(self.name, context="JobSpec.name")
        if self.display_name is not None:
            _check_expr(self.display_name, context="JobSpec.display_name")
        if isinstance(self.runs_on, tuple):
            if not self.runs_on:
                raise CIError("JobSpec.runs_on label tuple must be non-empty")
            for label in self.runs_on:
                _check_str(label, context="JobSpec.runs_on label")
        else:
            _check_expr(self.runs_on, context="JobSpec.runs_on")
            if isinstance(self.runs_on, str) and not self.runs_on.strip():
                raise CIError("JobSpec.runs_on must be non-empty")
        if self.image is not None:
            _check_expr(self.image, context="JobSpec.image")
        for tag in self.tags:
            _check_str(tag, context="JobSpec.tags entry")
        for need in self.needs:
            _check_str(need, context="JobSpec.needs entry")
        for pipe_var, parent_job in self.parent_needs:
            _check_str(pipe_var, context="JobSpec.parent_needs pipeline_var")
            _check_str(parent_job, context="JobSpec.parent_needs job_name")
        if self.access not in _ACCESS_LEVELS:
            raise CIError(f"invalid JobSpec.access {self.access!r}")
        if self.access == "minimal" and (self.credentials or self.oidc):
            raise CIError(
                f"job {self.name!r} has minimal access and cannot declare"
                " credentials or oidc audiences"
            )
        for scope, level in self.permissions:
            _check_str(scope, context="JobSpec.permissions scope")
            _check_str(level, context="JobSpec.permissions level")
        _check_str(self.environment, context="JobSpec.environment", allow_empty=True)
        if self.environment_url is not None:
            _check_expr(self.environment_url, context="JobSpec.environment_url")
        if self.timeout_minutes is not None and self.timeout_minutes < 1:
            raise CIError("JobSpec.timeout_minutes must be >= 1")
        _check_kv_exprs(self.outputs, context="JobSpec.outputs")
        _check_kv_exprs(self.env, context="JobSpec.env")
        if self.child_trigger is not None and (self.steps or self.pages is not None):
            raise CIError(
                f"job {self.name!r} with child_trigger cannot also declare steps"
                " or pages"
            )
        _check_str(self.stage, context="JobSpec.stage")
        _check_str(self.note, context="JobSpec.note", allow_empty=True)


def _check_job_dag(jobs: tuple[JobSpec, ...]) -> None:
    """Ensure job names are unique, needs exist, and dependencies are acyclic."""
    by_name: dict[str, JobSpec] = {}
    for job in jobs:
        if job.name in by_name:
            raise CIError(f"duplicate job name {job.name!r}")
        by_name[job.name] = job
    for job in jobs:
        for need in job.needs:
            if need not in by_name:
                raise CIError(f"job {job.name!r} depends on unknown job {need!r}")
    visiting: set[str] = set()
    visited: set[str] = set()

    def _visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise CIError(f"cyclic job dependency involving {name!r}")
        visiting.add(name)
        for dep in by_name[name].needs:
            _visit(dep)
        visiting.remove(name)
        visited.add(name)

    for job in jobs:
        _visit(job.name)


@dataclass(frozen=True)
class WorkflowSpec:
    """One logical workflow composed of triggers and an acyclic job graph.

    Attributes:
        name: Logical workflow name (used for file naming and workflow routing).
        jobs: Non-empty tuple of jobs in this workflow.
        triggers: Optional top-level trigger configuration (omitted on child pipelines).
        concurrency: Optional workflow-level concurrency rule.
        permissions: Optional workflow-level default permissions.
        env: Optional workflow-level environment bindings.
        default_branch: Repository default branch name.
        filename: Optional explicit filename (defaults to `<name>.yml`).
        header: Optional comment header prepended to the rendered file.
        note: Optional comment rendered above the triggers block.
    """

    name: str
    jobs: tuple[JobSpec, ...]
    triggers: TriggerSpec | None = None
    concurrency: ConcurrencySpec | None = None
    permissions: tuple[tuple[str, str], ...] = ()
    env: tuple[tuple[str, ExprValue], ...] = ()
    default_branch: str = "main"
    filename: str = ""
    header: str = ""
    note: str = ""

    def __post_init__(self) -> None:
        """Validate workflow metadata, permissions, and job graph."""
        _check_str(self.name, context="WorkflowSpec.name")
        if not self.jobs:
            raise CIError(f"workflow {self.name!r} must declare at least one job")
        _check_job_dag(self.jobs)
        for scope, level in self.permissions:
            _check_str(scope, context="WorkflowSpec.permissions scope")
            _check_str(level, context="WorkflowSpec.permissions level")
        _check_kv_exprs(self.env, context="WorkflowSpec.env")
        _check_str(self.default_branch, context="WorkflowSpec.default_branch")
        _check_str(self.filename, context="WorkflowSpec.filename", allow_empty=True)
        _check_str(self.header, context="WorkflowSpec.header", allow_empty=True)
        _check_str(self.note, context="WorkflowSpec.note", allow_empty=True)

    @property
    def resolved_filename(self) -> str:
        """Return the filename for this workflow (`<name>.yml` when unset)."""
        return self.filename or f"{self.name}.yml"


@dataclass(frozen=True)
class PipelineSpec:
    """Complete repository CI specification rendered by a [livery.ci.Backend][].

    Attributes:
        workflows: Non-empty tuple of workflows in the repository.
        default_branch: Repository default branch name.
        header: Optional comment header prepended to every rendered file.
        auto_cancel: Whether interruptible jobs cancel on new commits.
    """

    workflows: tuple[WorkflowSpec, ...]
    default_branch: str = "main"
    header: str = ""
    auto_cancel: bool = True

    def __post_init__(self) -> None:
        """Validate non-empty unique workflows and header text."""
        if not self.workflows:
            raise CIError("PipelineSpec.workflows must be non-empty")
        seen_names: set[str] = set()
        seen_files: set[str] = set()
        for wf in self.workflows:
            if wf.name in seen_names:
                raise CIError(f"duplicate workflow name {wf.name!r}")
            seen_names.add(wf.name)
            fname = wf.resolved_filename
            if fname in seen_files:
                raise CIError(f"duplicate workflow filename {fname!r}")
            seen_files.add(fname)
        _check_str(self.default_branch, context="PipelineSpec.default_branch")
        _check_str(self.header, context="PipelineSpec.header", allow_empty=True)
