"""Neutral CI workflow specification types shared across all CI-host backends.

The workshop builds a `CIWorkspaceSpec` from ``workshop.toml`` and its
mounted extensions; each `CIHost` backend renders that neutral model into
its own workflow files (GitHub Actions, Gitea Actions, GitLab CI).

Standard library only at import time.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

#: Default Conan recipe glob patterns for a single-root ``packages/`` layout.
DEFAULT_CONAN_RECIPE_GLOBS: tuple[str, ...] = (
    "packages/*/conanfile.py",
    "packages/*/*/conanfile.py",
)

#: Default cache-key version segment for the toolroom store layout.
DEFAULT_TOOL_STORE_CACHE_VERSION: str = "v2"

#: Default subdirectories archived under the toolroom store home (excluding
#: re-materialisable ``tools/`` views, ``locks/``, and ``envs/``).
DEFAULT_TOOL_STORE_CACHE_DIRS: tuple[str, ...] = (
    "store",
    "uv",
    "npm",
    "dotnet",
    "graphs",
    "indexes",
)

CIHostKind: TypeAlias = Literal["github-actions", "gitlab-ci", "gitea-actions"]
"""Canonical CI-host backend identifiers."""

CICapability: TypeAlias = Literal[
    "environments",
    "oidc",
    "workflow_run",
    "concurrency",
    "matrix_dynamic",
    "action_caches",
    "pages_deploy",
    "scoped_secrets",
]
"""Named capabilities that CI-host backends declare and callers may probe."""

AccessLevel: TypeAlias = Literal["minimal", "write", "admin"]
"""Access levels a CI task or job may request."""

TrustLevel: TypeAlias = Literal["untrusted", "trusted"]
"""Trust boundary of a CI trigger (untrusted proposed code vs trusted ref)."""

TriggerEvent: TypeAlias = Literal[
    "pull_request",
    "pull_request_target",
    "push",
    "schedule",
    "workflow_dispatch",
    "workflow_run",
]
"""Events that can trigger a CI workflow."""


@dataclass(frozen=True)
class CredentialSpec:
    """One CI credential declared by the core or an extension.

    Attributes:
        name: Logical credential name (for example ``package-index``).
        access: Access level that receives this credential (``write`` or
            ``admin``; ``minimal`` jobs never receive secrets).
        reads_as: Environment variable name the tool reads in CI.
        secret: Secret name stored on the CI host; defaults to ``reads_as``.
        optional: Whether the credential may be omitted when extension
            settings (such as OIDC trusted publishing) make it unnecessary.
        doc: Human-readable purpose of the credential.
        create: URL where a maintainer creates or rotates the token.
        extension: Declaring extension name, or empty for core credentials.
    """

    name: str
    access: AccessLevel = "write"
    reads_as: str = ""
    secret: str = ""
    optional: bool = False
    doc: str = ""
    create: str = ""
    extension: str = ""

    @property
    def env_var(self) -> str:
        """Environment variable exposed to the job."""
        return self.reads_as or self.secret or self.name

    @property
    def secret_name(self) -> str:
        """Secret identifier looked up on the CI host."""
        return self.secret or self.reads_as or self.name


@dataclass(frozen=True)
class OidcAudience:
    """An OIDC identity token audience declared for a ``write`` job.

    On GitHub Actions, declaring any audience grants ``id-token: write``;
    on GitLab CI, each audience renders an entry under ``id_tokens:``.

    Attributes:
        audience: Token audience (for example ``pypi``).
        reads_as: Environment variable carrying the minted JWT on hosts
            that pass OIDC tokens by variable (for example ``PYPI_ID_TOKEN``).
        extension: Declaring extension name, or empty for core declarations.
    """

    audience: str
    reads_as: str
    extension: str = ""


@dataclass(frozen=True)
class WorkflowRunFilter:
    """Filter for a ``workflow_run`` trigger event.

    Attributes:
        workflows: Upstream workflow names whose runs trigger this workflow.
        types: Activity types to trigger on (typically ``("completed",)``).
        branches: Optional branch filter; empty triggers on any branch.
    """

    workflows: tuple[str, ...]
    types: tuple[str, ...] = ("completed",)
    branches: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConcurrencySpec:
    """Workflow- or job-level concurrency serialization.

    Attributes:
        group: Concurrency group key (for example ``merge-queue``).
        cancel_in_progress: Whether a newer run cancels an in-progress one.
    """

    group: str
    cancel_in_progress: bool = False


@dataclass(frozen=True)
class WorkflowInputSpec:
    """One input accepted by a ``workflow_dispatch`` trigger.

    Attributes:
        name: Input parameter name.
        description: Human-readable prompt description.
        required: Whether callers must supply a value.
        default: Default value when optional and omitted.
    """

    name: str
    description: str
    required: bool = False
    default: str = ""


@dataclass(frozen=True)
class ArtifactCollect:
    """An artifact download step performed before a job runs.

    Attributes:
        name: Artifact name pattern prefix.
        path: Destination directory relative to the checkout root.
        condition: Optional host expression gating this download.
        tolerant: Whether a missing artifact is ignored (continue-on-error).
    """

    name: str
    path: str
    condition: str = ""
    tolerant: bool = False
    publisher: str = ""


@dataclass(frozen=True)
class ArtifactPublish:
    """An artifact upload step performed after a job runs.

    Attributes:
        name: Artifact base name (matrix axes are appended by the host).
        paths: Glob paths included in the artifact.
        condition: Optional host expression gating this upload.
        always: Whether to upload even when a previous step failed.
        retention_days: Retention period in days (0 uses the host default).
    """

    name: str
    paths: tuple[str, ...]
    condition: str = ""
    always: bool = False
    retention_days: int = 0


@dataclass(frozen=True)
class HostStepSpec:
    """A host-keyed step contributed for a specific CI host and access level.

    Attributes:
        name: Optional display name for the step.
        step_id: Optional step id.
        uses: Optional pinned action reference (for Actions hosts).
        run: Optional shell command.
        with_inputs: Action ``with:`` inputs as ordered key-value pairs.
        env: Step environment variables as ordered key-value pairs.
        if_condition: Optional step condition expression.
    """

    name: str = ""
    step_id: str = ""
    uses: str = ""
    run: str = ""
    with_inputs: tuple[tuple[str, str], ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    if_condition: str = ""
    gated_by: str = ""


@dataclass(frozen=True)
class CIJobSpec:
    """Neutral description of one CI job rendered by a `CIHost` backend.

    All workspace-specific decisions (such as resolving static isolated
    ``uv run --isolated --no-project`` commands, system packages, runner
    labels, and artifact target paths) are resolved before constructing a
    `CIJobSpec`, so CI-host backends stay pure, stdlib-only renderers.
    """

    name: str
    trigger: str
    access: AccessLevel = "minimal"
    matrix: str = ""
    runners: tuple[str, ...] = ()
    pythons: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    always: bool = False
    fetch: str = ""
    token: str = ""
    token_var: str = ""
    token_secret: str = ""
    writes: bool = False
    pushes: bool = False
    publishes_index: bool = False
    installs: tuple[str, ...] = ()
    conan_cache: bool = False
    cache_dir: str = ""
    tool_cache: Literal["full", "subset", "none"] = "full"
    tool_subset: tuple[str, ...] = ()
    tool_subset_hash: str = ""
    skip_native_sync: bool | None = None
    collects: tuple[ArtifactCollect, ...] = ()
    publishes: tuple[ArtifactPublish, ...] = ()
    environment: str = ""
    environment_url: str = ""
    if_condition: str = ""
    host_only: bool = False
    isolated_command: str = ""
    isolated_override_env: str = ""
    isolated_override_command: str = ""
    dispatches: bool = False
    credentials: tuple[CredentialSpec, ...] = ()
    vars: tuple[str, ...] = ()
    oidc_audiences: tuple[OidcAudience, ...] = ()
    concurrency: ConcurrencySpec | None = None
    hosts: tuple[CIHostKind, ...] = ()
    host_steps: tuple[HostStepSpec, ...] = ()
    host_permissions: tuple[tuple[str, str], ...] = ()
    step: str = ""
    step_id: str = ""
    outputs: tuple[tuple[str, str], ...] = ()
    note: str = ""
    event_filter: str = ""
    gitlab_stage: str = "check"
    gitlab_artifact_paths: tuple[str, ...] = ()
    gitlab_joined_artifact_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class CITriggerSpec:
    """Neutral description of one trigger within a CI workflow."""

    name: str
    workflow: str
    events: tuple[str, ...]
    trust: TrustLevel = "trusted"
    jobs: tuple[CIJobSpec, ...] = ()
    inherits: str = ""
    inputs: tuple[WorkflowInputSpec, ...] = ()
    ref_input: str = ""
    cron: str = ""
    workflow_run: WorkflowRunFilter | None = None
    pull_request_types: tuple[str, ...] = (
        "opened",
        "synchronize",
        "reopened",
        "labeled",
    )
    push_paths: tuple[str, ...] = ()
    concurrency: ConcurrencySpec | None = None
    note: str = ""


@dataclass(frozen=True)
class CIWorkspaceSpec:
    """Complete neutral CI description of a workspace for a `CIHost` renderer."""

    prog: str
    triggers: tuple[CITriggerSpec, ...]
    runners: tuple[str, ...] = ("ubuntu-latest",)
    pull_request_runners: tuple[str, ...] = ("ubuntu-latest",)
    optional_runners: tuple[str, ...] = ()
    runner_labels: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    shards: Mapping[str, int] = field(default_factory=dict)
    pull_request_shards: Mapping[str, int] = field(default_factory=dict)
    python_versions: tuple[str, ...] = ("3.11",)
    gate_pythons: tuple[str, ...] = ("3.11",)
    uv_pin: str = ""
    checkout_inputs: Mapping[str, str] = field(default_factory=dict)
    env_keys: tuple[str, ...] = ()
    environments: Mapping[str, str] = field(default_factory=dict)
    affected_legs: bool = False
    selection_enabled: bool = False
    due_triggers: tuple[str, ...] = ()
    main_check: Literal["always", "if-unproved", "never"] = "if-unproved"
    timeout_minutes: int | None = None
    queue_batch_branches: bool = False
    every_runner_label: str = "ci:every-runner"
    rung_prefix: str = "RUNG_"
    workshop_config_repo: str = ""
    default_branch: str = "main"
    conan_recipe_globs: tuple[str, ...] = DEFAULT_CONAN_RECIPE_GLOBS
    tool_store_cache_version: str = DEFAULT_TOOL_STORE_CACHE_VERSION
    tool_store_cache_dirs: tuple[str, ...] = DEFAULT_TOOL_STORE_CACHE_DIRS
    header: str = ""

    @staticmethod
    def default_conan_recipe_globs(
        package_roots: Sequence[str], *, deep: bool = False
    ) -> tuple[str, ...]:
        """Derive Conan recipe cache-key globs from configured *package_roots*.

        Emits the two-level ``packages/*/conanfile.py`` and
        ``packages/*/*/conanfile.py`` globs for default single-root
        workspaces without deeper packages, and emits recursive
        ``<root>/**/conanfile.py`` globs otherwise.
        """
        roots = tuple(package_roots) or ("packages",)
        if roots == ("packages",) and not deep:
            return DEFAULT_CONAN_RECIPE_GLOBS
        return tuple(f"{root}/**/conanfile.py" for root in roots)
