"""Repository governance from the contracts: owners, the file, the config.

Each package's ``workshop.toml`` names who reviews it (``[owners]``
with ``users``, ``teams``, and ``approvals``); the root contract's
own ``[owners]`` guard the governance declarations themselves, so
raising a reviewer count is a reviewed merge like any change. This
module turns those declarations into the forge's CODEOWNERS file (a
managed generated artifact the drift gate compares offline), into
the repository settings ``configure`` asserts, and into the
generated post-merge workflow that applies them, so nobody carries
forge-specific knowledge in their head.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, cast

from livery.footman import fail
from livery.forge import (
    Codeowners,
    CodeownersEntry,
    EnvironmentConfig,
    Forge,
    Label,
    RepoConfig,
    Repository,
)
from livery.workshop._contract import load_contract
from livery.workshop._shipped_files import PROJECT_FILE
from livery.workshop._toml import (
    TOMLDecodeError,
    open_toml,
    parse_toml_text,
    read_toml_section,
)

#: Committed, drift-checked static governance snapshot emitted by ``fm sync``
#: when listed extensions declare ``[governance]`` requirements. Isolated
#: ``govern`` reads this file directly as pure TOML without installing or
#: importing extension packages.
GOVERNANCE_MANIFEST = ".workshop-governance.toml"

#: Label applied to pull requests touching security-sensitive governance,
#: workflow, environment, or supply-chain boundaries.
SECURITY_SENSITIVE_LABEL = "security:sensitive"

#: HTML comment markers framing the idempotent security warning banner placed
#: at the top of pull request bodies when privileged paths are modified.
SECURITY_WARNING_MARKER = "<!-- workshop:security-warning -->"
SECURITY_WARNING_END = "<!-- /workshop:security-warning -->"

_SECURITY_WARNING_BLOCK_RE = re.compile(
    rf"{re.escape(SECURITY_WARNING_MARKER)}.*?{re.escape(SECURITY_WARNING_END)}\s*",
    re.DOTALL,
)

_WORKFLOW_ENV_INLINE_RE = re.compile(
    r"^\s*environment:\s*['\"]?([A-Za-z0-9_./-]+)['\"]?\s*(?:#.*)?$"
)
_WORKFLOW_ENV_HEADER_RE = re.compile(r"^(\s*)environment:\s*(?:#.*)?$")
_WORKFLOW_ENV_NAME_RE = re.compile(
    r"^(\s*)name:\s*['\"]?([A-Za-z0-9_./-]+)['\"]?\s*(?:#.*)?$"
)
_WORKFLOW_PERMS_RE = re.compile(r"^\s*permissions\s*:", re.M)
_CODEOWNERS_PATHS: frozenset[str] = frozenset(
    {
        "CODEOWNERS",
        ".github/CODEOWNERS",
        ".gitea/CODEOWNERS",
        ".gitlab/CODEOWNERS",
    }
)
_CODEOWNERS_APPROVALS_RE = re.compile(r"#\s*approvals:\s*(\d+)")

_HEX_COLOR_RE = re.compile(r"^[0-9a-fA-F]{6}$")


@dataclass(frozen=True)
class DeclaredLabel:
    """One static label an extension requests on the repository.

    Attributes:
        name: Default label name (e.g. ``"ci:queued"``).
        color: Six-character hex colour without leading ``#``.
        description: Optional human-readable label description.
        name_from: Optional dotted key path in root ``workshop.toml`` whose
            non-empty string value overrides ``name`` (e.g. ``"queue.label"``).
    """

    name: str
    color: str
    description: str = ""
    name_from: str = ""


@dataclass(frozen=True)
class DeclaredEnvironment:
    """One static deployment environment an extension declares.

    Attributes:
        name: Default environment name (e.g. ``"cloudflare"``).
        protected_branches_only: Whether deployments are restricted to
            protected branches (default True).
        managed: Whether governance creates/locks this environment (True) or
            only recognises it as known so stale-environment pruning leaves
            it to the forge (False, e.g. ``github-pages``).
        name_from: Optional dotted key path in root ``workshop.toml`` whose
            non-empty string value overrides ``name`` (e.g.
            ``"cloudflare.environment"``).
    """

    name: str
    protected_branches_only: bool = True
    managed: bool = True
    name_from: str = ""


@dataclass(frozen=True)
class StrictCondition:
    """Data-only rule resolving ``[governance.protection] strict`` at sync time.

    Attributes:
        key: Dotted key path in root ``workshop.toml`` (e.g. ``"queue.mode"``).
        values: Contract values for which ``strict`` evaluates to ``True``;
            any other value evaluates to ``False``.
        default: Value used when *key* is absent from root ``workshop.toml``.
    """

    key: str
    values: tuple[str, ...]
    default: str = ""


@dataclass(frozen=True)
class DeclaredProtection:
    """Static default-branch protection requirements declared by an extension.

    Attributes:
        required_contexts: Additional required check context names.
        min_approvals: Minimum approving reviews required, or None.
        require_codeowner_review: Whether codeowner review is required, or None.
        dismiss_stale_reviews: Whether new pushes dismiss approvals, or None.
        require_pipeline_success: Whether green pipelines are required, or None.
        strict: Whether branches must be up to date with base before merge,
            or None.
        strict_when: Optional data-only condition resolving ``strict`` against
            root ``workshop.toml`` during ``fm sync``.
    """

    required_contexts: tuple[str, ...] = ()
    min_approvals: int | None = None
    require_codeowner_review: bool | None = None
    dismiss_stale_reviews: bool | None = None
    require_pipeline_success: bool | None = None
    strict: bool | None = None
    strict_when: StrictCondition | None = None

    @property
    def is_empty(self) -> bool:
        """Whether no protection requirement is declared."""
        return (
            not self.required_contexts
            and self.min_approvals is None
            and self.require_codeowner_review is None
            and self.dismiss_stale_reviews is None
            and self.require_pipeline_success is None
            and self.strict is None
            and self.strict_when is None
        )


@dataclass(frozen=True)
class DeclaredFeatures:
    """Static repository feature toggles declared by an extension.

    Attributes:
        issues: Whether the repository enables issues, or None to leave
            untouched.
    """

    issues: bool | None = None

    @property
    def is_empty(self) -> bool:
        """Whether no repository feature flag is declared."""
        return self.issues is None


@dataclass(frozen=True)
class GovernanceContribution:
    """Pure static repository governance settings declared by extension data.

    Attributes:
        labels: Repository labels required by listed extensions.
        environments: Deployment environments required or recognised by listed
            extensions.
        protection: Default-branch protection requirements.
        features: Repository feature toggles (such as issues).
        squash_only: Optional squash-only merge requirement.
        delete_branch_on_merge: Optional auto-delete branch requirement.
        allow_auto_merge: Optional allow-auto-merge requirement.
        protected_tag_patterns: Additional protected tag globs.
    """

    labels: tuple[DeclaredLabel, ...] = ()
    environments: tuple[DeclaredEnvironment, ...] = ()
    protection: DeclaredProtection = DeclaredProtection()
    features: DeclaredFeatures = DeclaredFeatures()
    squash_only: bool | None = None
    delete_branch_on_merge: bool | None = None
    allow_auto_merge: bool | None = None
    protected_tag_patterns: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        """Whether this contribution declares no governance setting at all."""
        return (
            not self.labels
            and not self.environments
            and self.protection.is_empty
            and self.features.is_empty
            and self.squash_only is None
            and self.delete_branch_on_merge is None
            and self.allow_auto_merge is None
            and not self.protected_tag_patterns
        )


#: Default deployment environment names for privileged CI jobs.
DEFAULT_ENVIRONMENTS: dict[str, str] = {
    "govern": "govern",
    "automation": "automation",
    "publish": "publish",
}


def ci_environments(contract: dict[str, Any]) -> dict[str, str]:
    """Resolved deployment environment names from ``[ci.environments]``."""
    ci = contract.get("ci") or {}
    overrides = ci.get("environments") or {}
    resolved = dict(DEFAULT_ENVIRONMENTS)
    for role, default in DEFAULT_ENVIRONMENTS.items():
        value = str(overrides.get(role) or "").strip()
        resolved[role] = value or default
    for role, raw in overrides.items():
        if role in DEFAULT_ENVIRONMENTS:
            continue
        value = str(raw or "").strip()
        if value:
            resolved[str(role)] = value
    return resolved


def _owners_table(contract: dict[str, Any]) -> dict[str, Any]:
    return dict(contract.get("owners") or {})


def owners_of(contract: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...], int]:
    """A contract's ``(users, teams, approvals)`` owner declaration.

    Approvals default to zero: declared owners document and route
    review without gating the merge until a count is asked for,
    which is what a solo maintainer needs (a forge that forbids
    self-approval deadlocks a solo repo on any required review).
    """
    table = _owners_table(contract)
    users = tuple(str(name) for name in table.get("users", []) if str(name).strip())
    teams = tuple(str(name) for name in table.get("teams", []) if str(name).strip())
    approvals = int(table.get("approvals", 0))
    return users, teams, approvals


class _OfflineOpener:
    """Network-refusing opener so `offline_forge` never builds an SSL context."""

    def open(self, request: Any, /, *, timeout: float = 30.0) -> Any:
        """Refuse any unexpected network request from an offline forge."""
        del timeout
        fail(f"offline_forge attempted a network call: {request.full_url}")


_OFFLINE_OPENER = _OfflineOpener()


def offline_forge(root: Path) -> Forge:
    """The contract's forge backend with no credential attached.

    The codeowners rendering is pure string building, so the drift
    gate may hold a backend offline; nothing built here may be used
    for a network call.
    """
    from livery.forge import GiteaForge, GithubForge, GitlabForge

    contract = load_contract(root / "workshop.toml")
    table = contract.get("forge") or {}
    kind = str(table.get("kind", ""))
    url = str(table.get("url", ""))
    if kind == "github":
        return GithubForge.connect(url=url, token="", opener=_OFFLINE_OPENER)
    if kind == "gitea":
        return GiteaForge.connect(
            url=url or "http://offline.invalid", token="", opener=_OFFLINE_OPENER
        )
    if kind == "gitlab":
        return GitlabForge.connect(
            url=url or "http://offline.invalid", token="", opener=_OFFLINE_OPENER
        )
    fail(f"unknown forge kind {kind!r}: use github, gitea, or gitlab")


#: The distribution name of the workshop itself; when a workspace
#: builds it as a member (self-hosting / dogfooding), the workshop and
#: its transitive workspace dependencies execute in privileged jobs and
#: belong in the governance guard.
_DRIVER_DIST = "livery-workshop"

#: Root-relative paths that can alter CI execution, tool resolution,
#: environment defaults, or governance rules on any forge.
_PRIVILEGED_WORKFLOW_PATHS: tuple[str, ...] = (
    "/.github/workflows/",
    "/.gitea/workflows/",
    "/.gitlab-ci.yml",
    "/.gitlab/",
)

_PRIVILEGED_ROOT_PATHS: tuple[str, ...] = (
    "/setup.sh",
    "/tasks.py",
    f"/{PROJECT_FILE}",
    "/uv.toml",
    "/uv.lock",
    "/toolroom.lock",
    "/.repo.env",
    f"/{GOVERNANCE_MANIFEST}",
    "/.workshop-pins/",
)


def _repo_dir_pattern(raw: str) -> str:
    """Normalise a root-relative directory to ``/<path>/``, or empty if external."""
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned or "://" in cleaned or cleaned.startswith("/"):
        return ""
    parts = [part for part in PurePosixPath(cleaned).parts if part not in ("", ".")]
    if not parts or ".." in parts:
        return ""
    return f"/{'/'.join(parts)}/"


def _isolated_closure_paths(root: Path) -> tuple[str, ...]:
    """Workspace package paths in the transitive closure of every isolated job.

    Empty in a consumer repository where every isolated job installs an
    external pinned package from ``uv.lock``; in a self-hosting workspace
    or any workspace running an isolated job backed by a local editable
    member under ``packages/``, every editable package in the union of
    those jobs' ``--with`` closures is guarded under root ``[owners]``.
    """
    from livery.workshop._isolated import (
        isolated_editable_paths,
        resolve_isolated_package,
    )
    from livery.workshop._triggers import emitted_triggers, triggers

    try:
        all_triggers = emitted_triggers(root)
    except Exception:
        all_triggers = triggers(None)

    packages: list[str] = [_DRIVER_DIST]
    for trigger in all_triggers:
        for job in trigger.jobs:
            if job.joins or not job.isolated:
                continue
            pkg = resolve_isolated_package(root, job.isolated, job.isolated_package)
            for dist_name in (pkg, *job.isolated_with):
                if dist_name not in packages:
                    packages.append(dist_name)

    patterns: list[str] = []
    for pkg in packages:
        for rel_path in isolated_editable_paths(root, pkg):
            pattern = _repo_dir_pattern(rel_path)
            if pattern and pattern not in patterns:
                patterns.append(pattern)
    return tuple(patterns)


def _governance_extension_paths(root: Path) -> tuple[str, ...]:
    """Root-relative ``extension.toml`` paths declaring ``[governance]``."""
    from livery.workshop._packages import discover_packages

    try:
        packages = discover_packages(root)
    except Exception:
        return ()
    patterns: list[str] = []
    for pkg in packages:
        src_root = pkg.directory / "src"
        search_root = src_root if src_root.is_dir() else pkg.directory
        decl_files = sorted(
            search_root.rglob("extension.toml"), key=lambda path: path.as_posix()
        )
        for decl in decl_files:
            try:
                gov = read_toml_section(decl, "governance")
            except (OSError, TOMLDecodeError, UnicodeDecodeError):
                continue
            if isinstance(gov, dict) and gov:
                rel_decl = decl.relative_to(root).as_posix()
                pattern = f"/{rel_decl}"
                if pattern not in patterns:
                    patterns.append(pattern)
    return tuple(patterns)


def privileged_paths(root: Path) -> tuple[str, ...]:
    """The authoritative root-relative paths guarded by root ``[owners]``.

    Every path that can alter CI execution, CI credentials, tool
    resolution, root environment defaults, or governance rules comes
    from this one function; CODEOWNERS generation, drift checking, and
    security checks all read it. Per-package ``workshop.toml`` files
    are intentionally omitted: edits to ``[owners]`` force a CODEOWNERS
    diff (including ``# approvals: <n>``), edits to per-package CI
    runner-scoping keys (``runners``, ``test-routes``,
    ``platform-neutral``) force a diff in guarded
    ``.workshop-governance.toml``, and edits to extensions,
    dependencies, package names, or new CI triggers force diffs in
    guarded root files via ``drift.check``.
    """
    return _privileged_parts(root)[0]


def _privileged_parts(
    root: Path,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """`privileged_paths`, with the isolated closures and the extension files in it.

    Both parts and the triggers ask which packages the workspace has, and
    one discovery answers all of them.
    """
    from livery.workshop._packages import discover_packages_cache

    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    toolroom_table = contract.get("toolroom") or {}
    paths: list[str] = ["/workshop.toml"]
    if (root / "toolroom.toml").is_file():
        paths.append("/toolroom.toml")
    if str(forge_table.get("kind", "")):
        rendered_path = offline_forge(root).codeowners(()).path
        paths.append(f"/{rendered_path}")
    paths.extend(_PRIVILEGED_WORKFLOW_PATHS)
    paths.extend(_PRIVILEGED_ROOT_PATHS)
    for key in ("records", "index"):
        pattern = _repo_dir_pattern(str(toolroom_table.get(key, "")))
        if pattern:
            paths.append(pattern)
    with discover_packages_cache():
        isolated = _isolated_closure_paths(root)
        declared = _governance_extension_paths(root)
    paths.extend(isolated)
    for ext_pat in declared:
        if not any(_path_matches_privileged(ext_pat, iso_pat) for iso_pat in isolated):
            paths.append(ext_pat)
    return tuple(dict.fromkeys(paths)), isolated, declared


def governance_entries(root: Path) -> tuple[CodeownersEntry, ...]:
    """The neutral ownership declarations, subtrees and packages first, root guard last.

    Subtree ``[subtrees."<prefix>".owners]`` declarations emit one
    ``/<prefix>/**`` rule each (shallowest to deepest); packages under that
    subtree without their own ``[owners]`` inherit it without adding per-package
    lines. Each package declaring distinct ``[owners]`` overrides its subtree
    with ``/<package.path>/``; the root contract's owners guard every pattern
    from `privileged_paths` under the ``governance`` section last so
    last-match-wins dialects (GitHub and Gitea) never let a subtree or package
    rule shadow a privileged path, and GitLab renders the governance entries in
    their own additive ``[governance]`` section. A workspace with no owner
    declarations anywhere answers empty, and no file is generated.
    """
    from livery.workshop._packages import (
        enclosing_subtrees,
        is_sparse_checkout,
        load_subtrees,
        package_directories,
        raw_package_roots,
        sparse_head_snapshot,
    )

    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    owner = str(forge_table.get("owner", ""))
    if not str(forge_table.get("kind", "")):
        # No forge declared: nothing to render a dialect for, and a
        # bare rig must not be forced to invent one.
        return ()

    def _qualified(users: tuple[str, ...], teams: tuple[str, ...]) -> tuple[str, ...]:
        return users + tuple(f"{owner}/{team}" for team in teams)

    root_users, root_teams, root_approvals = owners_of(contract)
    guard = _qualified(root_users, root_teams) if (root_users or root_teams) else ()
    priv_paths = privileged_paths(root) if guard else ()
    priv_set = set(priv_paths)
    subtrees = load_subtrees(root, contract=contract)
    entries: list[CodeownersEntry] = []
    owned_subtrees = sorted(
        (cfg for cfg in subtrees.values() if cfg.has_owners),
        key=lambda cfg: (cfg.prefix.count("/"), cfg.prefix),
    )
    for cfg in owned_subtrees:
        st_users, st_teams, st_approvals = cfg.owners
        entries.append(
            CodeownersEntry(
                path=f"/{cfg.prefix}/**",
                owners=_qualified(st_users, st_teams),
                min_approvals=st_approvals,
            )
        )
    roots = raw_package_roots(root)
    pkg_contracts: dict[str, Path] = {}
    for directory in package_directories(root, roots=roots):
        contract_file = directory / "workshop.toml"
        if contract_file.is_file():
            pkg_contracts[directory.relative_to(root).as_posix()] = contract_file
    if is_sparse_checkout(root):
        sparse_contracts, _manifests, _nested = sparse_head_snapshot(root, roots)
        for rel_path in sparse_contracts:
            pkg_contracts.setdefault(rel_path, root / rel_path / "workshop.toml")
    for rel_path in sorted(pkg_contracts):
        contract_file = pkg_contracts[rel_path]
        users, teams, approvals = owners_of(load_contract(contract_file))
        if not (users or teams):
            continue
        pkg_path = f"/{rel_path}/"
        pkg_owners = _qualified(users, teams)
        if pkg_path in priv_set and pkg_owners == guard and approvals == root_approvals:
            continue
        enclosing_owned = [
            cfg for cfg in enclosing_subtrees(rel_path, subtrees) if cfg.has_owners
        ]
        if enclosing_owned:
            st_users, st_teams, st_approvals = enclosing_owned[-1].owners
            if (
                pkg_owners == _qualified(st_users, st_teams)
                and approvals == st_approvals
            ):
                continue
        entries.append(
            CodeownersEntry(
                path=pkg_path,
                owners=pkg_owners,
                min_approvals=approvals,
            )
        )
    if guard:
        for path in priv_paths:
            entries.append(
                CodeownersEntry(
                    path=path,
                    owners=guard,
                    min_approvals=root_approvals,
                    section="governance",
                )
            )
    return tuple(entries)


def codeowners_file(root: Path) -> Codeowners | None:
    """The rendered codeowners artifact, or None with no declarations."""
    entries = governance_entries(root)
    if not entries:
        return None
    return offline_forge(root).codeowners(entries)


def governance_paths(root: Path) -> tuple[str, ...]:
    """The paths whose change means governance may need re-applying.

    Package ``workshop.toml`` files are intentionally excluded: governed
    package keys (``[owners]``, ``[ci] runners``, ``test-routes``,
    ``platform-neutral``) project into ``CODEOWNERS`` and
    ``.workshop-governance.toml`` via drift checking.
    """
    paths = ["workshop.toml"]
    rendered = codeowners_file(root)
    if rendered is not None:
        paths.append(rendered.path)
    if (root / GOVERNANCE_MANIFEST).is_file() or governance_manifest_file(
        root
    ) is not None:
        paths.append(GOVERNANCE_MANIFEST)
    paths.append(".workshop-pins/*")
    return tuple(dict.fromkeys(paths))


def _opt_bool(table: Mapping[str, Any], key: str, where: str) -> bool | None:
    if key not in table:
        return None
    value = table[key]
    if not isinstance(value, bool):
        raise ValueError(f"{where}: {key} must be a boolean")
    return value


def _opt_nonneg_int(table: Mapping[str, Any], key: str, where: str) -> int | None:
    if key not in table:
        return None
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{where}: {key} must be a non-negative integer")
    return value


def _opt_strs(table: Mapping[str, Any], key: str, where: str) -> tuple[str, ...]:
    if key not in table:
        return ()
    raw = table[key]
    if not isinstance(raw, list) or not all(
        isinstance(item, str) and item.strip() for item in cast("list[object]", raw)
    ):
        raise ValueError(f"{where}: {key} must be a list of non-empty strings")
    return tuple(dict.fromkeys(item.strip() for item in cast("list[str]", raw)))


def _parse_label(item: Any, *, where: str) -> DeclaredLabel:
    if not isinstance(item, Mapping):
        raise ValueError(f"{where}: each label entry must be a table")
    entry = cast("Mapping[str, Any]", item)
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{where}: label requires a non-empty string 'name'")
    color = entry.get("color")
    if not isinstance(color, str) or not _HEX_COLOR_RE.fullmatch(color.strip()):
        raise ValueError(
            f"{where}: label {name!r} requires a 6-character hex 'color'"
            " (without leading '#')"
        )
    description = entry.get("description", "")
    if not isinstance(description, str):
        raise ValueError(f"{where}: label {name!r} 'description' must be a string")
    name_from = entry.get("name-from", "")
    if not isinstance(name_from, str):
        raise ValueError(f"{where}: label {name!r} 'name-from' must be a string")
    return DeclaredLabel(
        name=name.strip(),
        color=color.strip().lower(),
        description=description.strip(),
        name_from=name_from.strip(),
    )


def _parse_environment(item: Any, *, where: str) -> DeclaredEnvironment:
    if not isinstance(item, Mapping):
        raise ValueError(f"{where}: each environment entry must be a table")
    entry = cast("Mapping[str, Any]", item)
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{where}: environment requires a non-empty string 'name'")
    name_from = entry.get("name-from", "")
    if not isinstance(name_from, str):
        raise ValueError(f"{where}: environment {name!r} 'name-from' must be a string")
    protected = entry.get("protected-branches-only", True)
    if not isinstance(protected, bool):
        raise ValueError(
            f"{where}: environment {name!r} 'protected-branches-only' must be a bool"
        )
    managed = entry.get("managed", True)
    if not isinstance(managed, bool):
        raise ValueError(f"{where}: environment {name!r} 'managed' must be a bool")
    return DeclaredEnvironment(
        name=name.strip(),
        protected_branches_only=protected,
        managed=managed,
        name_from=name_from.strip(),
    )


def _parse_strict_when(raw: Any, *, where: str) -> StrictCondition | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where}: strict-when must be a table")
    table = cast("Mapping[str, Any]", raw)
    key = table.get("key")
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"{where}.strict-when: key must be a non-empty string")
    default = table.get("default", "")
    if not isinstance(default, str):
        raise ValueError(f"{where}.strict-when: default must be a string")
    values = _opt_strs(table, "values", f"{where}.strict-when")
    if not values:
        raise ValueError(
            f"{where}.strict-when: values must be a non-empty list of strings"
        )
    return StrictCondition(key=key.strip(), values=values, default=default.strip())


def parse_governance(
    table: Mapping[str, Any] | None, *, where: str = "governance"
) -> GovernanceContribution:
    """Parse a static ``[governance]`` TOML table into a `GovernanceContribution`.

    Pure data validation: imports nothing and evaluates no code.

    Raises:
        ValueError: when any declared governance field is malformed.
    """
    if not table:
        return GovernanceContribution()
    raw_labels = table.get("labels", [])
    if not isinstance(raw_labels, list):
        raise ValueError(f"{where}: labels must be a list of tables")
    labels = tuple(
        _parse_label(item, where=f"{where}.labels[{idx}]")
        for idx, item in enumerate(cast("list[object]", raw_labels))
    )

    raw_envs = table.get("environments", [])
    if not isinstance(raw_envs, list):
        raise ValueError(f"{where}: environments must be a list of tables")
    environments = tuple(
        _parse_environment(item, where=f"{where}.environments[{idx}]")
        for idx, item in enumerate(cast("list[object]", raw_envs))
    )

    raw_prot = table.get("protection")
    if raw_prot is None:
        protection = DeclaredProtection()
    else:
        if not isinstance(raw_prot, Mapping):
            raise ValueError(f"{where}: protection must be a table")
        prot_map = cast("Mapping[str, Any]", raw_prot)
        prot_where = f"{where}.protection"
        strict_val = _opt_bool(prot_map, "strict", prot_where)
        strict_when = _parse_strict_when(prot_map.get("strict-when"), where=prot_where)
        if strict_val is not None and strict_when is not None:
            raise ValueError(
                f"{prot_where}: cannot declare both 'strict' and 'strict-when'"
            )
        protection = DeclaredProtection(
            required_contexts=_opt_strs(prot_map, "required-contexts", prot_where),
            min_approvals=_opt_nonneg_int(prot_map, "min-approvals", prot_where),
            require_codeowner_review=_opt_bool(
                prot_map, "require-codeowner-review", prot_where
            ),
            dismiss_stale_reviews=_opt_bool(
                prot_map, "dismiss-stale-reviews", prot_where
            ),
            require_pipeline_success=_opt_bool(
                prot_map, "require-pipeline-success", prot_where
            ),
            strict=strict_val,
            strict_when=strict_when,
        )

    raw_features = table.get("features")
    if raw_features is None:
        features = DeclaredFeatures()
    else:
        if not isinstance(raw_features, Mapping):
            raise ValueError(f"{where}: features must be a table")
        feat_map = cast("Mapping[str, Any]", raw_features)
        features = DeclaredFeatures(
            issues=_opt_bool(feat_map, "issues", f"{where}.features")
        )

    return GovernanceContribution(
        labels=labels,
        environments=environments,
        protection=protection,
        features=features,
        squash_only=_opt_bool(table, "squash-only", where),
        delete_branch_on_merge=_opt_bool(table, "delete-branch-on-merge", where),
        allow_auto_merge=_opt_bool(table, "allow-auto-merge", where),
        protected_tag_patterns=_opt_strs(table, "protected-tag-patterns", where),
    )


def _merge_bool_or(values: Sequence[bool | None]) -> bool | None:
    non_none = [v for v in values if v is not None]
    if not non_none:
        return None
    return any(non_none)


def _merge_bool_agreed(values: Sequence[bool | None], *, field: str) -> bool | None:
    non_none = {v for v in values if v is not None}
    if not non_none:
        return None
    if len(non_none) > 1:
        raise ValueError(
            f"conflicting governance contributions for {field!r}: both true and false"
        )
    return next(iter(non_none))


def merge_governance_contributions(
    contributions: Sequence[GovernanceContribution],
) -> GovernanceContribution:
    """Merge multiple static `GovernanceContribution` records deterministically."""
    labels_by_key: dict[tuple[str, str], DeclaredLabel] = {}
    for contrib in contributions:
        for label in contrib.labels:
            key = (label.name, label.name_from)
            existing = labels_by_key.get(key)
            if existing is not None and existing != label:
                raise ValueError(
                    f"conflicting governance label declarations for {label.name!r}:"
                    f" {existing} vs {label}"
                )
            labels_by_key[key] = label

    envs_by_key: dict[tuple[str, str], DeclaredEnvironment] = {}
    for contrib in contributions:
        for env in contrib.environments:
            key = (env.name, env.name_from)
            existing_env = envs_by_key.get(key)
            if existing_env is not None and existing_env != env:
                raise ValueError(
                    f"conflicting governance environment declarations for"
                    f" {env.name!r}: {existing_env} vs {env}"
                )
            envs_by_key[key] = env

    required_contexts: list[str] = []
    min_approvals_vals: list[int] = []
    tag_patterns: list[str] = []
    for contrib in contributions:
        required_contexts.extend(contrib.protection.required_contexts)
        if contrib.protection.min_approvals is not None:
            min_approvals_vals.append(contrib.protection.min_approvals)
        tag_patterns.extend(contrib.protected_tag_patterns)

    protection = DeclaredProtection(
        required_contexts=tuple(dict.fromkeys(required_contexts)),
        min_approvals=max(min_approvals_vals) if min_approvals_vals else None,
        require_codeowner_review=_merge_bool_or(
            [c.protection.require_codeowner_review for c in contributions]
        ),
        dismiss_stale_reviews=_merge_bool_or(
            [c.protection.dismiss_stale_reviews for c in contributions]
        ),
        require_pipeline_success=_merge_bool_or(
            [c.protection.require_pipeline_success for c in contributions]
        ),
        strict=_merge_bool_or([c.protection.strict for c in contributions]),
    )
    features = DeclaredFeatures(
        issues=_merge_bool_agreed(
            [c.features.issues for c in contributions], field="features.issues"
        )
    )
    return GovernanceContribution(
        labels=tuple(labels_by_key.values()),
        environments=tuple(envs_by_key.values()),
        protection=protection,
        features=features,
        squash_only=_merge_bool_agreed(
            [c.squash_only for c in contributions], field="squash-only"
        ),
        delete_branch_on_merge=_merge_bool_agreed(
            [c.delete_branch_on_merge for c in contributions],
            field="delete-branch-on-merge",
        ),
        allow_auto_merge=_merge_bool_agreed(
            [c.allow_auto_merge for c in contributions], field="allow-auto-merge"
        ),
        protected_tag_patterns=tuple(dict.fromkeys(tag_patterns)),
    )


def _raw_listed_extensions(root: Path) -> tuple[str, ...]:
    """Raw extension names listed in root ``workshop.toml``.

    Parsed strictly via `read_toml_section` so no contract judging or extension
    importing runs.
    """
    names: list[str] = []
    root_contract = root / "workshop.toml"
    if root_contract.is_file():
        raw_ext = read_toml_section(root_contract, "workspace.extensions")
        if isinstance(raw_ext, list):
            for item in cast("list[object]", raw_ext):
                if isinstance(item, str) and item.strip():
                    names.append(item.strip())
                elif isinstance(item, Mapping):
                    entry_name = cast("Mapping[str, Any]", item).get("name")
                    if isinstance(entry_name, str) and entry_name.strip():
                        names.append(entry_name.strip())
    return tuple(dict.fromkeys(names))


def collect_extension_governance(root: Path) -> GovernanceContribution:
    """Collect static ``[governance]`` tables from listed extensions' declarations.

    Reads ``extension.toml`` files purely as TOML data without importing any
    extension Python module. Follows ``[extension] requires`` transitively and
    honours ``[for.<target>.governance]`` when both extensions are listed.
    """
    from livery.footman import installed_entry_points
    from livery.workshop._declaration import declaration_file

    listed = _raw_listed_extensions(root)
    if not listed:
        return GovernanceContribution()

    entry_points = {
        ep.name: ep.value.partition(":")[0]
        for ep in installed_entry_points("workshop.extensions")
    }
    raw_docs: dict[str, Mapping[str, Any]] = {}
    queue_walk = list(listed)
    visited: list[str] = []
    seen: set[str] = set()
    while queue_walk:
        ext = queue_walk.pop(0)
        if ext in seen:
            continue
        seen.add(ext)
        visited.append(ext)
        package = entry_points.get(ext)
        if package is None:
            continue
        path = declaration_file(package)
        if path is None or not path.is_file():
            continue
        parsed = open_toml(path)
        raw_docs[ext] = parsed
        requires = parsed.section("extension.requires")
        if isinstance(requires, list):
            for req in cast("list[object]", requires):
                if isinstance(req, str) and req not in seen:
                    queue_walk.append(req)

    active = set(visited)
    contributions: list[GovernanceContribution] = []
    for ext in sorted(raw_docs):
        doc = raw_docs[ext]
        gov = doc.get("governance")
        if isinstance(gov, Mapping):
            contributions.append(
                resolve_governance_rules(
                    root,
                    parse_governance(
                        cast("Mapping[str, Any]", gov), where=f"{ext}:governance"
                    ),
                )
            )
        for_table = doc.get("for")
        if isinstance(for_table, Mapping):
            for target, sub in sorted(cast("Mapping[str, Any]", for_table).items()):
                if target in active and isinstance(sub, Mapping):
                    sub_gov = cast("Mapping[str, Any]", sub).get("governance")
                    if isinstance(sub_gov, Mapping):
                        contributions.append(
                            resolve_governance_rules(
                                root,
                                parse_governance(
                                    cast("Mapping[str, Any]", sub_gov),
                                    where=f"{ext}:for.{target}.governance",
                                ),
                            )
                        )
    return merge_governance_contributions(contributions)


@dataclass(frozen=True)
class PackageCIScope:
    """Projected per-package CI runner-scoping keys for ``.workshop-governance.toml``.

    Attributes:
        path: Root-relative POSIX package path (e.g. ``packages/agents``).
        platform_neutral: Explicit ``[ci] platform-neutral`` boolean, or None.
        runners: Explicit ``[ci] runners`` list (empty when absent).
        test_routes: Explicit ``[[ci.test-routes]]`` ``(paths, runners)`` pairs.
    """

    path: str
    platform_neutral: bool | None = None
    runners: tuple[str, ...] = ()
    test_routes: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = ()


def _parse_package_ci_scope(
    pkg_path: str, data: Mapping[str, Any]
) -> PackageCIScope | None:
    """Extract CI runner-scoping keys from parsed package contract *data*."""
    ci = data.get("ci")
    if not isinstance(ci, Mapping):
        return None
    ci_map = cast("Mapping[str, Any]", ci)
    raw_neutral = ci_map.get("platform-neutral")
    platform_neutral = raw_neutral if isinstance(raw_neutral, bool) else None
    raw_runners = ci_map.get("runners")
    runners = (
        tuple(
            item.strip()
            for item in cast("list[object]", raw_runners)
            if isinstance(item, str) and item.strip()
        )
        if isinstance(raw_runners, list)
        else ()
    )
    raw_routes = ci_map.get("test-routes")
    routes: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    if isinstance(raw_routes, list):
        for raw_entry in cast("list[object]", raw_routes):
            if not isinstance(raw_entry, Mapping):
                continue
            entry = cast("Mapping[str, Any]", raw_entry)
            r_paths = entry.get("paths")
            r_runners = entry.get("runners")
            if isinstance(r_paths, list) and isinstance(r_runners, list):
                clean_paths = tuple(
                    p.strip()
                    for p in cast("list[object]", r_paths)
                    if isinstance(p, str) and p.strip()
                )
                clean_runners = tuple(
                    r.strip()
                    for r in cast("list[object]", r_runners)
                    if isinstance(r, str) and r.strip()
                )
                if clean_paths and clean_runners:
                    routes.append((clean_paths, clean_runners))
    if platform_neutral is None and not runners and not routes:
        return None
    return PackageCIScope(
        path=pkg_path,
        platform_neutral=platform_neutral,
        runners=runners,
        test_routes=tuple(routes),
    )


def collect_package_ci_scopes(root: Path) -> tuple[PackageCIScope, ...]:
    """Collect per-package CI runner-scoping declarations without judging."""
    from livery.workshop._packages import (
        is_sparse_checkout,
        package_directories,
        raw_package_roots,
        sparse_head_snapshot,
    )

    roots = raw_package_roots(root)
    scopes: dict[str, PackageCIScope] = {}
    seen_pkgs: set[str] = set()
    for directory in package_directories(root, roots=roots):
        contract_path = directory / "workshop.toml"
        if not contract_path.is_file():
            continue
        pkg_path = directory.relative_to(root).as_posix()
        seen_pkgs.add(pkg_path)
        try:
            data: Mapping[str, Any] = open_toml(contract_path)
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            continue
        scope = _parse_package_ci_scope(pkg_path, data)
        if scope is not None:
            scopes[pkg_path] = scope
    if is_sparse_checkout(root):
        sparse_contracts, _manifests, _nested = sparse_head_snapshot(root, roots)
        for pkg_path in sorted(sparse_contracts):
            if pkg_path in seen_pkgs:
                continue
            try:
                data = parse_toml_text(sparse_contracts[pkg_path].decode("utf-8"))
            except (TOMLDecodeError, UnicodeDecodeError):
                continue
            scope = _parse_package_ci_scope(pkg_path, data)
            if scope is not None:
                scopes[pkg_path] = scope
    return tuple(scopes[key] for key in sorted(scopes))


def _toml_str(value: str) -> str:
    return json.dumps(value)


def _toml_bool(value: bool) -> str:
    return "true" if value else "false"


def _toml_strs(values: Sequence[str]) -> str:
    return "[" + ", ".join(_toml_str(v) for v in values) + "]"


def render_governance_manifest(
    contribution: GovernanceContribution,
    package_ci: Sequence[PackageCIScope] = (),
) -> str | None:
    """Serialize *contribution* and *package_ci* into deterministic TOML, or None."""
    if contribution.is_empty and not package_ci:
        return None
    lines: list[str] = []
    if not contribution.is_empty:
        lines.append("[governance]")
        if contribution.squash_only is not None:
            lines.append(f"squash-only = {_toml_bool(contribution.squash_only)}")
        if contribution.delete_branch_on_merge is not None:
            val = _toml_bool(contribution.delete_branch_on_merge)
            lines.append(f"delete-branch-on-merge = {val}")
        if contribution.allow_auto_merge is not None:
            lines.append(
                f"allow-auto-merge = {_toml_bool(contribution.allow_auto_merge)}"
            )
        if contribution.protected_tag_patterns:
            tags = _toml_strs(contribution.protected_tag_patterns)
            lines.append(f"protected-tag-patterns = {tags}")

        for label in contribution.labels:
            lines.append("")
            lines.append("[[governance.labels]]")
            lines.append(f"name = {_toml_str(label.name)}")
            if label.name_from:
                lines.append(f"name-from = {_toml_str(label.name_from)}")
            lines.append(f"color = {_toml_str(label.color)}")
            if label.description:
                lines.append(f"description = {_toml_str(label.description)}")

        for env in contribution.environments:
            lines.append("")
            lines.append("[[governance.environments]]")
            lines.append(f"name = {_toml_str(env.name)}")
            if env.name_from:
                lines.append(f"name-from = {_toml_str(env.name_from)}")
            if not env.protected_branches_only:
                lines.append("protected-branches-only = false")
            if not env.managed:
                lines.append("managed = false")

        prot = contribution.protection
        if not prot.is_empty:
            lines.append("")
            lines.append("[governance.protection]")
            if prot.required_contexts:
                lines.append(
                    f"required-contexts = {_toml_strs(prot.required_contexts)}"
                )
            if prot.min_approvals is not None:
                lines.append(f"min-approvals = {prot.min_approvals}")
            if prot.require_codeowner_review is not None:
                val = _toml_bool(prot.require_codeowner_review)
                lines.append(f"require-codeowner-review = {val}")
            if prot.dismiss_stale_reviews is not None:
                lines.append(
                    f"dismiss-stale-reviews = {_toml_bool(prot.dismiss_stale_reviews)}"
                )
            if prot.require_pipeline_success is not None:
                val = _toml_bool(prot.require_pipeline_success)
                lines.append(f"require-pipeline-success = {val}")
            if prot.strict is not None:
                lines.append(f"strict = {_toml_bool(prot.strict)}")

        if not contribution.features.is_empty:
            lines.append("")
            lines.append("[governance.features]")
            if contribution.features.issues is not None:
                lines.append(f"issues = {_toml_bool(contribution.features.issues)}")

    for scope in sorted(package_ci, key=lambda item: item.path):
        key = _toml_str(scope.path)
        if scope.platform_neutral is not None or scope.runners:
            if lines:
                lines.append("")
            lines.append(f"[package-ci.{key}]")
            if scope.platform_neutral is not None:
                lines.append(f"platform-neutral = {_toml_bool(scope.platform_neutral)}")
            if scope.runners:
                lines.append(f"runners = {_toml_strs(scope.runners)}")
        for route_paths, route_runners in scope.test_routes:
            if lines:
                lines.append("")
            lines.append(f"[[package-ci.{key}.test-routes]]")
            lines.append(f"paths = {_toml_strs(route_paths)}")
            lines.append(f"runners = {_toml_strs(route_runners)}")

    return "\n".join(lines) + "\n"


def governance_manifest_file(root: Path) -> str | None:
    """The rendered ``.workshop-governance.toml`` body, or None when empty."""
    return render_governance_manifest(
        collect_extension_governance(root),
        collect_package_ci_scopes(root),
    )


def read_governance_manifest(root: Path) -> GovernanceContribution | None:
    """Read committed ``.workshop-governance.toml`` as pure static data, or None."""
    path = root / GOVERNANCE_MANIFEST
    if not path.is_file():
        return None
    gov = read_toml_section(path, "governance")
    if gov is None:
        return GovernanceContribution()
    if not isinstance(gov, Mapping):
        raise ValueError(f"{path}: [governance] must be a table")
    return parse_governance(cast("Mapping[str, Any]", gov), where=str(path))


def _lookup_dotted(data: Mapping[str, Any], dotted: str) -> object:
    current: object = data
    for part in dotted.split("."):
        if not isinstance(current, Mapping):
            return None
        current = cast("Mapping[str, Any]", current).get(part)
    return current


def resolve_governance_rules(
    root: Path, contribution: GovernanceContribution
) -> GovernanceContribution:
    """Resolve data-only conditional rules (such as ``strict-when``) against *root*.

    Reads root ``workshop.toml`` via `read_toml_section` so no contract
    judging or extension Python imports run.
    """
    cond = contribution.protection.strict_when
    if cond is None:
        return contribution
    contract_path = root / "workshop.toml"
    found = (
        read_toml_section(contract_path, cond.key) if contract_path.is_file() else None
    )
    effective = (
        found.strip() if isinstance(found, str) and found.strip() else cond.default
    )
    return replace(
        contribution,
        protection=replace(
            contribution.protection,
            strict=effective in cond.values,
            strict_when=None,
        ),
    )


def _resolve_contract_names(
    root: Path, contribution: GovernanceContribution
) -> GovernanceContribution:
    """Resolve ``name_from`` names and conditional rules against ``workshop.toml``."""
    contribution = resolve_governance_rules(root, contribution)
    has_label_ref = any(label.name_from for label in contribution.labels)
    has_env_ref = any(env.name_from for env in contribution.environments)
    if not has_label_ref and not has_env_ref:
        return contribution
    contract_path = root / "workshop.toml"
    has_contract = contract_path.is_file()
    resolved_labels: list[DeclaredLabel] = []
    for label in contribution.labels:
        if label.name_from:
            override = (
                read_toml_section(contract_path, label.name_from)
                if has_contract
                else None
            )
            if isinstance(override, str) and override.strip():
                resolved_labels.append(replace(label, name=override.strip()))
                continue
        resolved_labels.append(label)
    resolved_envs: list[DeclaredEnvironment] = []
    for env in contribution.environments:
        if env.name_from:
            override = (
                read_toml_section(contract_path, env.name_from)
                if has_contract
                else None
            )
            if isinstance(override, str) and override.strip():
                resolved_envs.append(replace(env, name=override.strip()))
                continue
        resolved_envs.append(env)
    return replace(
        contribution,
        labels=tuple(resolved_labels),
        environments=tuple(resolved_envs),
    )


def extension_governance(root: Path) -> GovernanceContribution:
    """Resolved static governance contributions for *root* without importing extensions.

    Prefers committed ``.workshop-governance.toml`` when present (so isolated
    ``govern`` reconciles extension governance without installing extension
    packages), falling back to reading installed extensions' ``extension.toml``
    files strictly as TOML when no manifest exists.
    """
    manifest = read_governance_manifest(root)
    raw = manifest if manifest is not None else collect_extension_governance(root)
    return _resolve_contract_names(root, raw)


def merge_repo_config(
    base: RepoConfig,
    contribution: GovernanceContribution,
    *,
    forge_kind: str = "",
    required_context_override: str = "",
) -> RepoConfig:
    """Merge static *contribution* into *base* ``RepoConfig``."""
    if contribution.is_empty:
        return base

    labels_by_name: dict[str, Label] = {
        label.name: label for label in (base.labels or ())
    }
    for declared in contribution.labels:
        labels_by_name.setdefault(
            declared.name,
            Label(
                name=declared.name,
                color=declared.color,
                description=declared.description,
            ),
        )
    merged_labels: tuple[Label, ...] | None = (
        tuple(labels_by_name.values())
        if (base.labels is not None or contribution.labels)
        else None
    )

    managed_envs = [env for env in contribution.environments if env.managed]
    envs_by_name: dict[str, EnvironmentConfig] = {
        env.name: env for env in (base.environments or ())
    }
    for declared_env in managed_envs:
        envs_by_name.setdefault(
            declared_env.name,
            EnvironmentConfig(
                name=declared_env.name,
                protected_branches_only=declared_env.protected_branches_only,
            ),
        )
    merged_environments: tuple[EnvironmentConfig, ...] | None = (
        tuple(envs_by_name.values())
        if (base.environments is not None or managed_envs)
        else None
    )

    prot = contribution.protection
    merged_contexts = base.required_contexts
    if prot.required_contexts:
        existing_contexts = list(base.required_contexts or ())
        for ctx in prot.required_contexts:
            effective = (
                required_context_override
                if ctx == "gate" and required_context_override
                else ctx
            )
            spelled = required_context_string(forge_kind, effective)
            if spelled not in existing_contexts:
                existing_contexts.append(spelled)
        merged_contexts = tuple(existing_contexts)

    merged_min_approvals = base.min_approvals
    if prot.min_approvals is not None:
        merged_min_approvals = (
            max(base.min_approvals, prot.min_approvals)
            if base.min_approvals is not None
            else prot.min_approvals
        )

    merged_codeowner = base.require_codeowner_review
    if prot.require_codeowner_review is not None:
        merged_codeowner = bool(base.require_codeowner_review) or (
            prot.require_codeowner_review
        )

    merged_dismiss = base.dismiss_stale_reviews
    if prot.dismiss_stale_reviews is not None:
        merged_dismiss = bool(base.dismiss_stale_reviews) or prot.dismiss_stale_reviews

    merged_pipeline = base.require_pipeline_success
    if prot.require_pipeline_success is not None:
        merged_pipeline = (
            bool(base.require_pipeline_success) or prot.require_pipeline_success
        )

    merged_block_on_outdated = base.block_on_outdated
    if prot.strict is not None:
        merged_block_on_outdated = bool(base.block_on_outdated) or prot.strict

    merged_tags = base.protected_tag_patterns
    if contribution.protected_tag_patterns:
        merged_tags = tuple(
            dict.fromkeys(
                [
                    *(base.protected_tag_patterns or ()),
                    *contribution.protected_tag_patterns,
                ]
            )
        )

    return replace(
        base,
        squash_only=(
            contribution.squash_only
            if contribution.squash_only is not None
            else base.squash_only
        ),
        delete_branch_on_merge=(
            contribution.delete_branch_on_merge
            if contribution.delete_branch_on_merge is not None
            else base.delete_branch_on_merge
        ),
        allow_auto_merge=(
            contribution.allow_auto_merge
            if contribution.allow_auto_merge is not None
            else base.allow_auto_merge
        ),
        required_contexts=merged_contexts,
        protected_tag_patterns=merged_tags,
        require_pipeline_success=merged_pipeline,
        min_approvals=merged_min_approvals,
        require_codeowner_review=merged_codeowner,
        dismiss_stale_reviews=merged_dismiss,
        block_on_outdated=merged_block_on_outdated,
        environments=merged_environments,
        labels=merged_labels,
    )


def preserved_environments(root: Path) -> frozenset[str]:
    """Environment names declared unmanaged (kept during stale cleanup)."""
    return frozenset(
        env.name for env in extension_governance(root).environments if not env.managed
    )


def governance_config(root: Path) -> RepoConfig:
    """The approvals half of the repository settings.

    The repo-wide count is the highest any declaration asks, because
    GitHub and Gitea express one count through protection; GitLab's
    per-path sections carry the rest, where a paid tier enforces
    them. No declarations anywhere means no approval requirement.
    """
    entries = governance_entries(root)
    if not entries:
        return RepoConfig()
    highest = max(entry.min_approvals for entry in entries)
    # A count of zero asserts zero and requires no codeowner review
    # either: on a forge that forbids self-approval, a codeowner
    # requirement alone still deadlocks a solo repo, and ownership
    # stays documented in the file.
    return RepoConfig(
        min_approvals=highest,
        require_codeowner_review=highest > 0,
        dismiss_stale_reviews=highest > 0,
    )


def unknown_owners(root: Path, forge: Forge, owner: str) -> tuple[str, ...]:
    """Declared owners the forge does not know, for configure's check.

    Users are checked against ``members(owner)``, teams against
    ``teams(owner)``; the answers are live listings, so this runs
    only where the forge is already being spoken to, never on the
    merge path.
    """
    members = set(forge.members(owner))
    teams = set(forge.teams(owner))
    missing: list[str] = []
    for entry in governance_entries(root):
        where = "/workshop.toml" if entry.section == "governance" else entry.path
        for name in entry.owners:
            _, slash, team = name.partition("/")
            if slash:
                if team not in teams and name not in teams:
                    missing.append(f"team {name} (declared on {where})")
            elif name not in members:
                missing.append(f"user {name} (declared on {where})")
    return tuple(dict.fromkeys(missing))


def required_context_string(forge_kind: str, context: str) -> str:
    """The status context string protection must require, per forge.

    The name in the contract is the gate job's; forges report it
    differently. GitHub reports the job name itself. Gitea reports
    Actions statuses as ``<workflow name> / <job> (<event>)``, so a
    bare job name never matches and the required check can never
    pass; the workflow's emitted name is ``ci``, and the merge-
    deciding event is the pull request's. GitLab has no required
    contexts (the capability probe drops the half), so its spelling
    never reaches a forge.
    """
    if forge_kind == "gitea":
        return f"ci / {context} (pull_request)"
    return context


def contract_config(root: Path) -> RepoConfig:
    """The repository settings the workspace contract and static extensions state.

    Core supplies only neutral repository settings: deployment environments
    from ``[ci.environments]``, owner-derived approval counts from
    `governance_config`, and an explicit ``[ci] required-context`` if set in
    the contract. Workflow-specific rules (such as squash-only merges,
    auto-merge, protected receipt tags, and
    default ``gate`` protection) arrive purely as static ``[governance]`` data
    via `extension_governance` / `.workshop-governance.toml`.
    """
    contract = load_contract(root / "workshop.toml")
    ci = contract.get("ci") or {}
    explicit_context = str(ci.get("required-context") or "").strip()
    forge_kind = str((contract.get("forge") or {}).get("kind", ""))
    approvals = governance_config(root)
    env_names = tuple(dict.fromkeys(ci_environments(contract).values()))
    base = RepoConfig(
        required_contexts=(
            (required_context_string(forge_kind, explicit_context),)
            if explicit_context
            else None
        ),
        min_approvals=approvals.min_approvals,
        require_codeowner_review=approvals.require_codeowner_review,
        dismiss_stale_reviews=approvals.dismiss_stale_reviews,
        environments=tuple(
            EnvironmentConfig(name=name, protected_branches_only=True)
            for name in env_names
        ),
    )
    return merge_repo_config(
        base,
        extension_governance(root),
        forge_kind=forge_kind,
        required_context_override=explicit_context,
    )


#: The paths whose change means the repository's settings may have
#: moved: the contracts, the static governance snapshot, and the owners
#: file, on every forge's spelling.
GOVERNED_PATHS = (
    "workshop.toml",
    ".workshop-governance.toml",
    "CODEOWNERS",
    ".gitea/CODEOWNERS",
    ".github/CODEOWNERS",
    ".gitlab/CODEOWNERS",
)


def _body_has_skip_ci(message: str) -> bool:
    """Whether *message*'s commit body (after the subject) carries ``[skip ci]``."""
    _, sep, body = message.partition("\n")
    return bool(sep) and "[skip ci]" in body.lower()


def governed_paths_in(root: Path, paths: Sequence[str]) -> tuple[str, ...]:
    """Filter *paths* to governed root contracts, snapshots, pins, and owners files.

    Benign ``packages/*/workshop.toml`` edits are intentionally excluded:
    governed per-package keys (``[owners]`` and ``[ci]`` runner scoping)
    already project into ``CODEOWNERS`` and ``.workshop-governance.toml``.
    """
    del root
    return tuple(
        path
        for path in paths
        if path in GOVERNED_PATHS or path.startswith(".workshop-pins/")
    )


def contract_changed(root: Path) -> tuple[str, ...]:
    """The governed paths changed since the commit before any ``[skip ci]`` batch.

    On a single normal squash commit, inspects ``HEAD~1..HEAD`` (matching
    ``HEAD``'s own commit). When batched landing appended ``[skip ci]`` to the
    body of immediately preceding intermediate commits ``M_{K-1}..M_1``, walks
    back to ``M_0`` (the commit preceding ``M_1``) and diffs ``M_0..HEAD`` so
    governance edits in any batch member reconcile on ``M_K``.
    """
    from livery import git

    head = git.sha_of(root, "HEAD")
    if not head:
        return ()
    walked: list[str] = [head]
    parent = git.sha_of(root, f"{head}~1")
    base_sha = ""
    while parent:
        if _body_has_skip_ci(git.commit_message(root, parent)):
            walked.append(parent)
            parent = git.sha_of(root, f"{parent}~1")
        else:
            base_sha = parent
            break

    if base_sha:
        changed = git.changed_between(root, base_sha, head, ("*",))
    else:
        seen: dict[str, None] = {}
        for sha in walked:
            for path in git.files_in_commit(root, sha):
                seen.setdefault(path, None)
        changed = list(seen)

    return governed_paths_in(root, changed)


#: How the reconcile names the schedules it owns; any other schedule
#: on the repository is a person's and is never touched.
SCHEDULE_PREFIX = "workshop: "


def reconcile_schedules(
    repo: Repository,
    forge: Forge,
    root: Path | None = None,
) -> list[str]:
    """Make the forge's clock match the triggers that run on it; what was done.

    A forge whose clock is in the workflow file (GitHub, Gitea) has
    nothing to reconcile and says so. On a forge with pipeline
    schedules (GitLab) every emitted trigger (or declared trigger when
    *root* is omitted) whose events include ``schedule`` gets one
    schedule on ``main``, named ``workshop: <trigger>``, at the
    trigger's cron, starting its pipeline with typed input ``workflow``
    set to the trigger's workflow file so the document routes it; a
    schedule the reconcile named for a trigger no longer emitted is
    deleted.
    """
    from livery.workshop._triggers import DECLARED, emitted_triggers

    if not forge.supports("pipeline_schedules"):
        return ["  schedules: the clock is in the workflow file; nothing to reconcile"]
    source_triggers = emitted_triggers(root) if root is not None else DECLARED
    wanted = {
        f"{SCHEDULE_PREFIX}{trigger.name}": trigger
        for trigger in source_triggers
        if "schedule" in trigger.events and trigger.cron
    }
    lines: list[str] = []
    for description, trigger in wanted.items():
        schedule = repo.schedule.ensure(
            description,
            ref="main",
            cron=trigger.cron,
            inputs={"workflow": trigger.workflow},
        )
        lines.append(
            f"  schedule {description!r}: {schedule.cron} on {schedule.ref},"
            f" workflow={trigger.workflow}"
        )
    for schedule in repo.schedule.list():
        if (
            schedule.description.startswith(SCHEDULE_PREFIX)
            and schedule.description not in wanted
        ):
            repo.schedule.delete(schedule.description)
            lines.append(
                f"  schedule {schedule.description!r}: deleted, no such trigger"
            )
    return lines


def assert_configuration(root: Path) -> None:
    """Assert repository configuration from *root*'s contract and static governance."""
    import livery.footman as footman
    from livery.forge import ForgeError, Unsupported
    from livery.workshop._forge_lane import admin_forge, admin_repository

    repo, admin_var = admin_repository(root)
    forge, _ = admin_forge(root)
    contract = load_contract(root / "workshop.toml")
    owner = str((contract.get("forge") or {}).get("owner", ""))
    missing = unknown_owners(root, forge, owner)
    if missing:
        listed = "\n".join(f"    {entry}" for entry in missing)
        fail(
            "the owner declarations name people or teams this forge does"
            f" not know:\n{listed}\n  Fix the declarations (or the org"
            " membership) and re-run."
        )

    config = contract_config(root)
    if (
        str((contract.get("forge") or {}).get("kind", "")) == "gitea"
        and config.protected_tag_patterns
    ):
        from livery.workshop._forge_lane import this_forge
        from livery.workshop._tokens import forge_token

        owner_users = owners_of(contract)[0]
        extra_tag_users = list(owner_users)
        forge_table = contract.get("forge") or {}
        tok, _ = forge_token("gitea", str(forge_table.get("url", "")))
        if tok:
            with contextlib.suppress(Exception):
                auto_user = this_forge(root).whoami()
                if auto_user:
                    extra_tag_users.append(auto_user)
        if extra_tag_users:
            config = replace(
                config,
                protected_tag_users=tuple(dict.fromkeys(extra_tag_users)),
            )
    if config.min_approvals is not None and not forge.supports("min_approvals"):
        print(
            "  note: this instance cannot enforce approval counts"
            " (capability: min_approvals); the codeowners file still"
            " names the reviewers"
        )
        config = replace(
            config,
            min_approvals=None,
            require_codeowner_review=None,
            dismiss_stale_reviews=None,
        )
    if config.dismiss_stale_reviews is not None and not forge.supports(
        "dismiss_stale_reviews"
    ):
        print(
            "  note: this instance cannot dismiss stale approving reviews"
            " (capability: dismiss_stale_reviews)"
        )
        config = replace(config, dismiss_stale_reviews=None)
    if config.required_contexts is not None and not forge.supports("required_contexts"):
        print(
            "  note: this forge cannot name required check contexts"
            " (capability: required_contexts); the pipeline-success"
            " block enforces green-before-merge instead, the forge"
            " UI included"
        )
        config = replace(config, required_contexts=None)
    if (
        config.environments is not None or config.environment_secrets is not None
    ) and not forge.supports("scoped_secrets"):
        print(
            "  note: this forge cannot scope CI secrets to protected"
            " branches (capability: scoped_secrets)"
        )
        config = replace(config, environments=None, environment_secrets=None)
    try:
        repo.configure(config)
    except Unsupported as error:
        fail(
            f"the forge declined part of the configuration:\n{error}\n"
            f"  `{footman.prog()} doctor` says what this forge grants."
        )
    except ForgeError as error:
        used = admin_var or "the everyday token"
        fail(
            f"the forge refused the configuration using {used}:\n{error}\n"
            "  An administrator's token applies it: set FORGE_ADMIN_TOKEN"
            " (host-qualified FORGE_ADMIN_TOKEN__<HOST> where one machine"
            f" serves several forges) and re-run"
            f" `{footman.prog()} workflow.configure`."
        )
    from livery.workshop._triggers import emitted_triggers

    pages_active = any(
        job.name == "pages" and (job.when is None or job.when(root))
        for trigger in emitted_triggers(root)
        for job in trigger.jobs
        if not job.joins
    )
    if pages_active and forge.supports("pages_config"):
        repo.ensure_pages(build_type="workflow")
        print("  pages hosting asserted (workflow build type)")
    if config.environments is not None and forge.supports("scoped_secrets"):
        known_envs = {env.name for env in config.environments} | preserved_environments(
            root
        )
        if pages_active:
            known_envs = known_envs | {"github-pages"}
        for existing in sorted(repo.environments(), key=lambda item: item.name):
            if existing.name not in known_envs:
                repo.delete_environment(existing.name)
                print(f"  environment {existing.name!r}: deleted, no longer declared")
    for line in reconcile_schedules(repo, forge, root=root):
        print(line)
    print("  repository configuration asserted from the contract")


def place_secret(
    root: Path,
    name: str,
    value: str,
    *,
    environment: str = "",
    repo_scope: bool = False,
    forge: Forge | None = None,
    repo: Repository | None = None,
) -> str:
    """Write CI secret *name* into its protected or repository scope on the forge.

    On GitHub, ensures the target deployment environment exists with
    ``protected_branches_only=True`` and stores *value* in that
    environment unless *repo_scope* is explicitly True. On GitLab,
    stores *value* as a ``protected: true`` project CI variable unless
    *repo_scope* is True. On forges lacking ``scoped_secrets`` (such as
    Gitea), refuses plainly with guidance unless *repo_scope* is passed.

    Returns:
        A human-readable summary of where *name* was placed (never
        containing *value*).
    """
    import livery.footman as footman
    from livery.forge import ForgeError, Unsupported
    from livery.workshop._security import secret_environment_map

    cleaned = name.strip()
    if not cleaned:
        fail("secret name must be non-empty")
    if not value:
        fail(f"refusing to write an empty value for {cleaned}")
    if repo_scope and environment.strip():
        fail("pass either --environment or --repo, not both")

    contract = load_contract(root / "workshop.toml")
    kind = str((contract.get("forge") or {}).get("kind", ""))
    envs = ci_environments(contract)
    target_env = environment.strip()
    if not target_env:
        target_env = secret_environment_map(root).get(cleaned, "")

    used_default_admin = forge is None and repo is None
    if forge is None or repo is None:
        from livery.workshop._forge_lane import admin_forge, admin_repository

        resolved_repo, _var = admin_repository(root)
        resolved_forge, _fvar = admin_forge(root)
        repo = repo or resolved_repo
        forge = forge or resolved_forge

    def _configure_with_desk_fallback(config_obj: RepoConfig, label: str) -> None:
        from livery.workshop._tokens import in_ci

        assert repo is not None and forge is not None
        try:
            repo.configure(config_obj)
            return
        except (Unsupported, ForgeError) as error:
            is_pat_403 = (
                isinstance(error, ForgeError)
                and error.status == 403
                and "Resource not accessible by personal access token" in str(error)
            )
            if used_default_admin and kind == "github" and is_pat_403 and not in_ci():
                from livery.forge import GithubForge
                from livery.workshop._forge_lane import forge_repository

                forge_tbl = contract.get("forge") or {}
                owner_name = str(forge_tbl.get("owner", "")).strip()
                url_val = str(forge_tbl.get("url", "")).strip()
                saved_gh_tok = os.environ.pop("GITHUB_TOKEN", None)
                try:
                    cli_forge = GithubForge.connect(url=url_val)
                except ForgeError:
                    cli_forge = None
                finally:
                    if saved_gh_tok is not None:
                        os.environ["GITHUB_TOKEN"] = saved_gh_tok
                if (
                    cli_forge is not None
                    and owner_name
                    and cli_forge.token
                    and cli_forge.token != getattr(forge, "token", "")
                ):
                    try:
                        cli_repo = cli_forge.repository(
                            owner_name, forge_repository(root)
                        )
                        cli_repo.configure(config_obj)
                        print(
                            "  note: FORGE_ADMIN_TOKEN lacked Secrets/Environments"
                            " permission; stored secret via `gh auth token`"
                        )
                        return
                    except (Unsupported, ForgeError):
                        pass
                fail(
                    f"failed to store {label}:\n{error}\n"
                    "  hint: grant 'Secrets: Read and write' and"
                    " 'Environments: Read and write' on FORGE_ADMIN_TOKEN, or"
                    " sign in with `gh auth login`"
                )
            fail(f"failed to store {label}:\n{error}")

    if repo_scope:
        _configure_with_desk_fallback(
            RepoConfig(secrets={cleaned: value}), f"secret {cleaned}"
        )
        return f"{cleaned}: stored at repository scope"

    if not forge.supports("scoped_secrets"):
        fail(
            f"{kind or 'this forge'} lacks branch-scoped CI secrets"
            " (capability: scoped_secrets). Require fork-only contributions,"
            " pass --repo to store at repository scope explicitly, or keep"
            " FORGE_ADMIN_TOKEN off CI and run"
            f" `{footman.prog()} workflow.configure` from a maintainer's desk."
        )

    if kind == "github" and not target_env:
        configured = [env.name for env in (contract_config(root).environments or ())]
        known = ", ".join(sorted(dict.fromkeys((*envs.values(), *configured))))
        fail(
            f"{cleaned} has no default GitHub environment: pass"
            f" --environment=<name> (configured environments: {known});"
            " refusing to place a secret at repository scope"
        )

    env_key = target_env or "protected"
    cfg = RepoConfig(
        environments=(EnvironmentConfig(name=env_key, protected_branches_only=True),),
        environment_secrets={env_key: {cleaned: value}},
    )
    _configure_with_desk_fallback(cfg, f"scoped secret {cleaned}")

    if kind == "gitlab":
        return f"{cleaned}: stored as protected CI variable (protected=True)"
    return (
        f"{cleaned}: stored in protected environment {target_env!r}"
        " (protected_branches_only=True)"
    )


def remove_secret(
    root: Path,
    name: str,
    *,
    environment: str = "",
    repo_scope: bool = False,
    forge: Forge | None = None,
    repo: Repository | None = None,
) -> str:
    """Delete CI secret *name* from its protected environment or repository scope.

    When *repo_scope* is True, deletes *name* at repository/project scope
    (for removing repository-scoped secrets). Otherwise
    resolves the target environment from *environment* or the secret's
    role in ``[ci.environments]`` (refusing on GitHub when neither an
    explicit environment nor a default role exists and *repo_scope* is
    False). Idempotent: deleting an absent secret succeeds quietly.

    Returns:
        A human-readable summary of where *name* was deleted from.
    """
    from livery.forge import ForgeError, Unsupported
    from livery.workshop._security import secret_environment_map

    cleaned = name.strip()
    if not cleaned:
        fail("secret name must be non-empty")
    if repo_scope and environment.strip():
        fail("pass either --environment or --repo, not both")

    contract = load_contract(root / "workshop.toml")
    kind = str((contract.get("forge") or {}).get("kind", ""))
    envs = ci_environments(contract)
    target_env = ""
    if not repo_scope:
        target_env = environment.strip()
        if not target_env:
            target_env = secret_environment_map(root).get(cleaned, "")

    if forge is None or repo is None:
        from livery.workshop._forge_lane import admin_forge, admin_repository

        resolved_repo, _var = admin_repository(root)
        resolved_forge, _fvar = admin_forge(root)
        repo = repo or resolved_repo
        forge = forge or resolved_forge

    if not repo_scope and kind == "github" and not target_env:
        configured = [env.name for env in (contract_config(root).environments or ())]
        known = ", ".join(sorted(dict.fromkeys((*envs.values(), *configured))))
        fail(
            f"{cleaned} has no default GitHub environment: pass"
            f" --environment=<name> (configured environments: {known}) or"
            " --repo to delete from repository scope"
        )

    if not repo_scope and target_env and not forge.supports("scoped_secrets"):
        fail(
            f"{kind or 'this forge'} lacks branch-scoped CI secrets"
            " (capability: scoped_secrets); pass --repo to delete from"
            " repository scope"
        )

    env_arg = (
        "" if repo_scope else (target_env or ("protected" if kind == "gitlab" else ""))
    )
    try:
        repo.delete_secret(cleaned, environment=env_arg)
    except (Unsupported, ForgeError) as error:
        fail(f"failed to delete secret {cleaned}:\n{error}")

    if repo_scope:
        return f"{cleaned}: deleted from repository scope"
    if kind == "gitlab":
        return f"{cleaned}: deleted from project CI variables"
    return f"{cleaned}: deleted from environment {target_env!r}"


_NON_RUNTIME_PACKAGE_DIRS: tuple[str, ...] = ("tests/", "docs/")
_NON_RUNTIME_PACKAGE_FILES: frozenset[str] = frozenset({"CHANGELOG.md", "README.md"})


def _is_non_runtime_package_path(rel_path: str, pkg_dir: str) -> bool:
    """Whether *rel_path* inside *pkg_dir* is test or docs content not in the wheel."""
    prefix = f"{pkg_dir.strip().strip('/')}/"
    inner = rel_path.strip().lstrip("/").removeprefix(prefix)
    return inner in _NON_RUNTIME_PACKAGE_FILES or inner.startswith(
        _NON_RUNTIME_PACKAGE_DIRS
    )


def _path_matches_privileged(rel_path: str, pattern: str) -> bool:
    """Whether root-relative POSIX *rel_path* matches privileged *pattern*."""
    cleaned = rel_path.strip().lstrip("/")
    pat = pattern.strip().lstrip("/")
    if not cleaned or not pat:
        return False
    if pat.endswith("/"):
        return cleaned.startswith(pat)
    return cleaned == pat


def _git_changed_files(root: Path, base_ref: str, head_ref: str) -> tuple[str, ...]:
    """Changed root-relative POSIX file paths between *base_ref* and *head_ref*."""
    from livery import git

    for spec in (f"{base_ref}...{head_ref}", f"{base_ref}..{head_ref}"):
        try:
            out = git.run(root, "diff", "--name-only", spec)
        except git.GitError:
            continue
        return tuple(
            sorted(
                dict.fromkeys(line.strip() for line in out.splitlines() if line.strip())
            )
        )
    return ()


def _git_merge_base(root: Path, base_ref: str, head_ref: str) -> str:
    """Merge-base SHA of *base_ref* and *head_ref*, falling back to *base_ref*."""
    from livery import git

    try:
        sha = git.run(root, "merge-base", base_ref, head_ref).strip()
    except git.GitError:
        return base_ref
    return sha or base_ref


def _parse_toml_or_empty(text: str) -> dict[str, Any]:
    """Parse TOML *text* into a dict, returning ``{}`` when empty or invalid."""
    if not text or not text.strip():
        return {}
    try:
        parsed = parse_toml_text(text)
    except TOMLDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _fmt_toml_val(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(str(v) for v in cast("list[object]", value)) + "]"
    return str(value)


def _explain_governance_manifest_delta(before_text: str, after_text: str) -> list[str]:
    """Explain exact security boundary deltas in ``.workshop-governance.toml``."""
    before = _parse_toml_or_empty(before_text)
    after = _parse_toml_or_empty(after_text)
    reasons: list[str] = []

    raw_b_gov = before.get("governance")
    b_gov: dict[str, Any] = raw_b_gov if isinstance(raw_b_gov, dict) else {}
    raw_a_gov = after.get("governance")
    a_gov: dict[str, Any] = raw_a_gov if isinstance(raw_a_gov, dict) else {}
    raw_b_prot = b_gov.get("protection")
    b_prot: dict[str, Any] = raw_b_prot if isinstance(raw_b_prot, dict) else {}
    raw_a_prot = a_gov.get("protection")
    a_prot: dict[str, Any] = raw_a_prot if isinstance(raw_a_prot, dict) else {}

    # Required approvals & branch protection rules.
    b_app = b_prot.get("min-approvals")
    a_app = a_prot.get("min-approvals")
    if b_app != a_app:
        if isinstance(b_app, int) and isinstance(a_app, int) and a_app < b_app:
            reasons.append(
                f"`{GOVERNANCE_MANIFEST}`: required approvals lowered"
                f" (`{b_app}` -> `{a_app}`)"
            )
        else:
            reasons.append(
                f"`{GOVERNANCE_MANIFEST}`: required approvals changed"
                f" (`{b_app}` -> `{a_app}`)"
            )

    for key, label in (
        ("require-codeowner-review", "codeowner review requirement"),
        ("dismiss-stale-reviews", "stale review dismissal"),
        ("require-pipeline-success", "required pipeline success"),
        ("strict", "strict up-to-date branch protection"),
    ):
        bv = b_prot.get(key)
        av = a_prot.get(key)
        if bv != av:
            verb = "weakened" if bv is True and av is not True else "changed"
            reasons.append(
                f"`{GOVERNANCE_MANIFEST}`: {label} {verb}"
                f" (`{_fmt_toml_val(bv)}` -> `{_fmt_toml_val(av)}`)"
            )

    b_ctx = list(b_prot.get("required-contexts") or ())
    a_ctx = list(a_prot.get("required-contexts") or ())
    if b_ctx != a_ctx:
        removed = [c for c in b_ctx if c not in a_ctx]
        added = [c for c in a_ctx if c not in b_ctx]
        parts: list[str] = []
        if removed:
            parts.append(f"removed {', '.join(str(c) for c in removed)}")
        if added:
            parts.append(f"added {', '.join(str(c) for c in added)}")
        detail = "; ".join(parts) or "reordered"
        reasons.append(
            f"`{GOVERNANCE_MANIFEST}`: required check contexts changed ({detail})"
        )

    # Top-level branch/tag protection settings.
    for key, label in (
        ("squash-only", "squash-only merge policy"),
        ("delete-branch-on-merge", "delete-branch-on-merge setting"),
        ("allow-auto-merge", "allow-auto-merge setting"),
    ):
        bv = b_gov.get(key)
        av = a_gov.get(key)
        if bv != av:
            verb = "weakened" if bv is True and av is not True else "changed"
            reasons.append(
                f"`{GOVERNANCE_MANIFEST}`: {label} {verb}"
                f" (`{_fmt_toml_val(bv)}` -> `{_fmt_toml_val(av)}`)"
            )

    b_tags = list(b_gov.get("protected-tag-patterns") or ())
    a_tags = list(a_gov.get("protected-tag-patterns") or ())
    if b_tags != a_tags:
        removed_t = [t for t in b_tags if t not in a_tags]
        added_t = [t for t in a_tags if t not in b_tags]
        parts_t: list[str] = []
        if removed_t:
            parts_t.append(f"removed {', '.join(str(t) for t in removed_t)}")
        if added_t:
            parts_t.append(f"added {', '.join(str(t) for t in added_t)}")
        verb_t = "weakened" if removed_t else "changed"
        reasons.append(
            f"`{GOVERNANCE_MANIFEST}`: protected tag patterns {verb_t}"
            f" ({'; '.join(parts_t) or 'reordered'})"
        )

    # Protected deployment environments.
    def _env_map(gov: dict[str, Any]) -> dict[str, dict[str, Any]]:
        raw = gov.get("environments")
        if not isinstance(raw, list):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for item in cast("list[object]", raw):
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                out[item["name"]] = item
        return out

    b_envs = _env_map(b_gov)
    a_envs = _env_map(a_gov)
    for name in sorted(set(b_envs) | set(a_envs)):
        if name not in b_envs:
            reasons.append(
                f"`{GOVERNANCE_MANIFEST}`: protected environment `{name}` added"
            )
        elif name not in a_envs:
            reasons.append(
                f"`{GOVERNANCE_MANIFEST}`: protected environment `{name}` removed"
            )
        elif b_envs[name] != a_envs[name]:
            reasons.append(
                f"`{GOVERNANCE_MANIFEST}`: protected environment `{name}`"
                " policy modified"
            )

    # Per-package CI runner-scoping projections ([package-ci."<pkg>"]).
    raw_b_pci = before.get("package-ci")
    raw_a_pci = after.get("package-ci")
    b_pci: dict[str, Any] = raw_b_pci if isinstance(raw_b_pci, dict) else {}
    a_pci: dict[str, Any] = raw_a_pci if isinstance(raw_a_pci, dict) else {}
    for pkg in sorted(set(b_pci) | set(a_pci)):
        raw_b_entry = b_pci.get(pkg)
        raw_a_entry = a_pci.get(pkg)
        b_entry: dict[str, Any] = raw_b_entry if isinstance(raw_b_entry, dict) else {}
        a_entry: dict[str, Any] = raw_a_entry if isinstance(raw_a_entry, dict) else {}
        if b_entry == a_entry:
            continue
        deltas: list[str] = []
        b_pn = bool(b_entry.get("platform-neutral", False))
        a_pn = bool(a_entry.get("platform-neutral", False))
        if b_pn != a_pn:
            if a_pn and not b_pn:
                deltas.append(
                    "runner scope narrowed (`platform-neutral: false -> true`)"
                )
            else:
                deltas.append("`platform-neutral: true -> false`")
        b_run = list(b_entry.get("runners") or ())
        a_run = list(a_entry.get("runners") or ())
        if b_run != a_run:
            rem_r = [r for r in b_run if r not in a_run]
            add_r = [r for r in a_run if r not in b_run]
            if rem_r and not add_r:
                deltas.append(
                    f"removed runner(s) `[{', '.join(str(r) for r in rem_r)}]`"
                )
            else:
                deltas.append(
                    f"`runners: {_fmt_toml_val(b_run)} -> {_fmt_toml_val(a_run)}`"
                )
        b_rt = b_entry.get("test-routes") or []
        a_rt = a_entry.get("test-routes") or []
        if b_rt != a_rt:
            deltas.append("changed `test-routes`")
        detail = "; ".join(deltas) if deltas else "runner scope modified"
        reasons.append(f'`{GOVERNANCE_MANIFEST}` (`[package-ci."{pkg}"]`): {detail}')

    if not reasons:
        reasons.append(
            f"`{GOVERNANCE_MANIFEST}`: static repository governance snapshot modified"
        )
    return reasons


def _explain_root_contract_delta(before_text: str, after_text: str) -> list[str]:
    """Explain exact security boundary deltas in root ``workshop.toml``."""
    before = _parse_toml_or_empty(before_text)
    after = _parse_toml_or_empty(after_text)
    reasons: list[str] = []

    b_own = before.get("owners") if isinstance(before.get("owners"), dict) else {}
    a_own = after.get("owners") if isinstance(after.get("owners"), dict) else {}
    if b_own != a_own:
        b_app = int(b_own.get("approvals", 0)) if b_own else 0
        a_app = int(a_own.get("approvals", 0)) if a_own else 0
        if a_app < b_app:
            reasons.append(
                f"`workshop.toml`: root `[owners]` required approvals lowered"
                f" (`{b_app}` -> `{a_app}`)"
            )
        elif a_app != b_app:
            reasons.append(
                f"`workshop.toml`: root `[owners]` required approvals changed"
                f" (`{b_app}` -> `{a_app}`)"
            )
        else:
            reasons.append(
                "`workshop.toml`: root `[owners]` reviewer declarations modified"
            )

    raw_b_ci = before.get("ci")
    raw_a_ci = after.get("ci")
    b_ci: dict[str, Any] = raw_b_ci if isinstance(raw_b_ci, dict) else {}
    a_ci: dict[str, Any] = raw_a_ci if isinstance(raw_a_ci, dict) else {}
    raw_b_envs = b_ci.get("environments")
    raw_a_envs = a_ci.get("environments")
    b_envs: dict[str, Any] = raw_b_envs if isinstance(raw_b_envs, dict) else {}
    a_envs: dict[str, Any] = raw_a_envs if isinstance(raw_a_envs, dict) else {}
    if b_envs != a_envs:
        changed_roles = sorted(
            role
            for role in set(b_envs) | set(a_envs)
            if b_envs.get(role) != a_envs.get(role)
        )
        reasons.append(
            "`workshop.toml`: `[ci.environments]` protected environment mapping"
            f" modified ({', '.join(f'`{r}`' for r in changed_roles)})"
        )
    other_ci_keys = sorted(
        key
        for key in (set(b_ci) | set(a_ci)) - {"environments"}
        if b_ci.get(key) != a_ci.get(key)
    )
    if other_ci_keys:
        reasons.append(
            "`workshop.toml`: `[ci]` contract settings modified"
            f" ({', '.join(f'`{k}`' for k in other_ci_keys)})"
        )

    other_sections = sorted(
        sec
        for sec in (set(before) | set(after)) - {"owners", "ci"}
        if before.get(sec) != after.get(sec)
    )
    if other_sections:
        reasons.append(
            "`workshop.toml`: root workspace contract modified"
            f" ({', '.join(f'`[{s}]`' for s in other_sections)})"
        )
    if not reasons:
        reasons.append("`workshop.toml`: root workspace contract modified")
    return reasons


def _extract_workflow_environments(text: str) -> tuple[str, ...]:
    """Extract deployment ``environment:`` names referenced in workflow YAML *text*."""
    envs: list[str] = []
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        inline = _WORKFLOW_ENV_INLINE_RE.match(line)
        if inline is not None:
            envs.append(inline.group(1))
            idx += 1
            continue
        header = _WORKFLOW_ENV_HEADER_RE.match(line)
        if header is not None:
            base_indent = len(header.group(1))
            idx += 1
            while idx < len(lines):
                sub = lines[idx]
                if not sub.strip() or sub.lstrip().startswith("#"):
                    idx += 1
                    continue
                sub_indent = len(sub) - len(sub.lstrip())
                if sub_indent <= base_indent:
                    break
                name_match = _WORKFLOW_ENV_NAME_RE.match(sub)
                if name_match is not None:
                    envs.append(name_match.group(2))
                    break
                idx += 1
            continue
        idx += 1
    return tuple(dict.fromkeys(envs))


def _explain_workflow_delta(path: str, before_text: str, after_text: str) -> str:
    """Explain a CI workflow change, naming referenced environments and permissions."""
    b_envs = _extract_workflow_environments(before_text)
    a_envs = _extract_workflow_environments(after_text)
    all_envs = tuple(dict.fromkeys((*a_envs, *b_envs)))
    b_perms = _WORKFLOW_PERMS_RE.findall(before_text)
    a_perms = _WORKFLOW_PERMS_RE.findall(after_text)
    details: list[str] = []
    if all_envs:
        listed = ", ".join(f"`{env}`" for env in all_envs)
        details.append(f"references protected environment(s): {listed}")
    if (
        b_perms != a_perms
        or ("permissions:" in after_text and before_text != after_text)
    ) and ("permissions:" in before_text or "permissions:" in after_text):
        details.append("touches job permissions")
    if not before_text and after_text:
        action = "CI workflow added"
    elif before_text and not after_text:
        action = "CI workflow removed"
    else:
        action = "CI workflow definition modified"
    suffix = f" ({'; '.join(details)})" if details else ""
    return f"`{path}`: {action}{suffix}"


def _privileged_paths_unjudged(
    root: Path,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return ``(privileged, isolated_closures, governance_extensions)`` unjudged."""
    from livery.workshop._contract import unjudged

    with unjudged():
        if (root / "workshop.toml").is_file():
            priv, isolated, gov_ext = _privileged_parts(root)
        else:
            priv = (
                "/workshop.toml",
                *_PRIVILEGED_WORKFLOW_PATHS,
                *_PRIVILEGED_ROOT_PATHS,
            )
            isolated = ()
            gov_ext = ()
    extra_codeowners = tuple(f"/{path}" for path in sorted(_CODEOWNERS_PATHS))
    return tuple(dict.fromkeys((*priv, *extra_codeowners))), isolated, gov_ext


def explain_privileged_diff(
    root: Path,
    base_ref: str,
    *,
    head_ref: str = "HEAD",
) -> tuple[str, ...]:
    """Explain security-sensitive boundaries modified between *base_ref* and *head_ref*.

    Runs unconditionally — even when ``[owners]`` is unconfigured or
    ``approvals = 0`` — and parses contracts unjudged so both developer
    machines and Tier-1 isolated CI runners can call it safely.

    Returns:
        Deterministic tuple of human-readable bullet explanations naming the
        exact security boundaries touched, or ``()`` when no privileged path
        changed.
    """
    from livery import git

    changed = _git_changed_files(root, base_ref, head_ref)
    if not changed:
        return ()

    priv_patterns, isolated_patterns, gov_ext_patterns = _privileged_paths_unjudged(
        root
    )
    matched = [
        path
        for path in changed
        if any(_path_matches_privileged(path, pat) for pat in priv_patterns)
    ]
    if not matched:
        return ()

    before_ref = _git_merge_base(root, base_ref, head_ref)
    reasons: list[str] = []
    pin_files: list[str] = []
    isolated_hits: dict[str, list[str]] = {}
    toolroom_dir_hits: dict[str, list[str]] = {}

    toolroom_dirs: list[str] = []
    contract_path = root / "workshop.toml"
    if contract_path.is_file():
        raw_contract = _parse_toml_or_empty(contract_path.read_text("utf-8"))
        tr_table = raw_contract.get("toolroom")
        if isinstance(tr_table, dict):
            for key in ("records", "index"):
                pat = _repo_dir_pattern(str(tr_table.get(key, "")))
                if pat:
                    toolroom_dirs.append(pat.lstrip("/"))

    for path in matched:
        if path == GOVERNANCE_MANIFEST:
            before_text = git.file_at(root, before_ref, path)
            after_text = git.file_at(root, head_ref, path)
            reasons.extend(_explain_governance_manifest_delta(before_text, after_text))
            continue
        if path == "workshop.toml":
            before_text = git.file_at(root, before_ref, path)
            after_text = git.file_at(root, head_ref, path)
            reasons.extend(_explain_root_contract_delta(before_text, after_text))
            continue
        if path in _CODEOWNERS_PATHS:
            before_text = git.file_at(root, before_ref, path)
            after_text = git.file_at(root, head_ref, path)
            b_counts = _CODEOWNERS_APPROVALS_RE.findall(before_text)
            a_counts = _CODEOWNERS_APPROVALS_RE.findall(after_text)
            if b_counts != a_counts:
                reasons.append(
                    f"`{path}`: code ownership and required approval"
                    " annotations modified"
                )
            else:
                reasons.append(f"`{path}`: code ownership rules modified")
            continue
        if any(
            _path_matches_privileged(path, wf_pat)
            for wf_pat in _PRIVILEGED_WORKFLOW_PATHS
        ):
            before_text = git.file_at(root, before_ref, path)
            after_text = git.file_at(root, head_ref, path)
            reasons.append(_explain_workflow_delta(path, before_text, after_text))
            continue
        if path.startswith(".workshop-pins/"):
            pin_files.append(path.removeprefix(".workshop-pins/"))
            continue
        iso_match = next(
            (
                pat.lstrip("/")
                for pat in isolated_patterns
                if _path_matches_privileged(path, pat)
            ),
            "",
        )
        if iso_match:
            if not _is_non_runtime_package_path(path, iso_match):
                isolated_hits.setdefault(iso_match, []).append(path)
            continue
        gov_match = next(
            (
                pat.lstrip("/")
                for pat in gov_ext_patterns
                if _path_matches_privileged(path, pat)
            ),
            "",
        )
        if gov_match:
            before_ext = _parse_toml_or_empty(git.file_at(root, before_ref, path))
            after_ext = _parse_toml_or_empty(git.file_at(root, head_ref, path))
            if before_ext.get("governance") != after_ext.get("governance"):
                reasons.append(
                    f"`{path}`: extension `[governance]` declaration modified"
                )
            else:
                reasons.append(
                    f"`{path}`: governance-declaring `extension.toml` modified"
                )
            continue
        tr_match = next((d for d in toolroom_dirs if path.startswith(d)), "")
        if tr_match:
            toolroom_dir_hits.setdefault(tr_match, []).append(path)
            continue
        if path == "setup.sh":
            reasons.append("`setup.sh`: CI bootstrap script modified")
        elif path in ("toolroom.lock", "toolroom.toml"):
            reasons.append(f"`{path}`: toolroom binary supply-chain pins modified")
        elif path in ("uv.lock", "uv.toml", PROJECT_FILE):
            reasons.append(
                f"`{path}`: root dependency lockfile or project manifest modified"
            )
        elif path == "tasks.py":
            reasons.append("`tasks.py`: root task entry script modified")
        elif path == ".repo.env":
            reasons.append("`.repo.env`: root repository environment defaults modified")
        else:
            reasons.append(f"`{path}`: privileged governance or CI path modified")

    if pin_files:
        listed = ", ".join(f"`{name}`" for name in sorted(pin_files))
        reasons.append(
            f"`.workshop-pins/`: Tier-1 isolated dependency pin hashes"
            f" modified ({listed})"
        )
    for iso_dir in sorted(isolated_hits):
        count = len(isolated_hits[iso_dir])
        noun = "file" if count == 1 else "files"
        reasons.append(
            f"`{iso_dir}`: Tier-1 isolated runtime package closure modified"
            f" ({count} {noun})"
        )
    for tr_dir in sorted(toolroom_dir_hits):
        count = len(toolroom_dir_hits[tr_dir])
        noun = "file" if count == 1 else "files"
        reasons.append(
            f"`{tr_dir}`: toolroom supply-chain records modified ({count} {noun})"
        )

    return tuple(dict.fromkeys(reasons))


def render_security_warning_banner(reasons: Sequence[str]) -> str:
    """Render a ``> [!CAUTION]`` alert block listing security-sensitive *reasons*."""
    cleaned = [reason.strip() for reason in reasons if reason and reason.strip()]
    if not cleaned:
        return ""
    bullets = "\n".join(f"> - {reason}" for reason in cleaned)
    return (
        f"{SECURITY_WARNING_MARKER}\n"
        "> [!CAUTION]\n"
        "> **Security-sensitive changes detected** — this pull request modifies"
        " privileged governance, workflow, environment, or supply-chain boundaries:\n"
        ">\n"
        f"{bullets}\n"
        f"{SECURITY_WARNING_END}"
    )


def strip_security_warning_banner(body: str) -> str:
    """Remove any security warning banner block and leading blank lines from *body*."""
    original = body or ""
    if not original or SECURITY_WARNING_MARKER not in original:
        return original
    return _SECURITY_WARNING_BLOCK_RE.sub("", original).lstrip("\n")


def apply_security_warning_banner(body: str, reasons: Sequence[str]) -> str:
    """Idempotently prepend, update, or strip the security warning banner on *body*."""
    original = body or ""
    banner = render_security_warning_banner(reasons)
    stripped = strip_security_warning_banner(original)
    if not banner:
        return stripped
    if not stripped:
        return banner
    return f"{banner}\n\n{stripped}"
