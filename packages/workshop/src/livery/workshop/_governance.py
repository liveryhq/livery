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

from pathlib import Path, PurePosixPath
from typing import Any

from livery.footman import fail
from livery.forge import Codeowners, CodeownersEntry, Forge, RepoConfig
from livery.workshop._contract import load_contract
from livery.workshop._shipped_files import PROJECT_FILE

#: Default deployment environment names for privileged CI jobs.
DEFAULT_ENVIRONMENTS: dict[str, str] = {
    "govern": "govern",
    "automation": "automation",
    "pypi": "pypi",
}


def ci_environments(contract: dict[str, Any]) -> dict[str, str]:
    """Resolved deployment environment names from ``[ci.environments]``."""
    ci = contract.get("ci") or {}
    overrides = ci.get("environments") or {}
    resolved = dict(DEFAULT_ENVIRONMENTS)
    for role, default in DEFAULT_ENVIRONMENTS.items():
        value = str(overrides.get(role) or "").strip()
        resolved[role] = value or default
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
        return GithubForge.connect(url=url, token="")
    if kind == "gitea":
        return GiteaForge.connect(url=url or "http://offline.invalid", token="")
    if kind == "gitlab":
        return GitlabForge.connect(url=url or "http://offline.invalid", token="")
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
    "/uv.lock",
    "/toolroom.lock",
    "/.repo.env",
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
    from livery.workshop._points import emitted_points, points

    try:
        all_points = emitted_points(root)
    except Exception:
        all_points = points(None)

    packages: list[str] = [_DRIVER_DIST]
    for point in all_points:
        for job in point.jobs:
            if job.joins or not job.isolated:
                continue
            pkg = resolve_isolated_package(root, job.isolated, job.isolated_package)
            if pkg not in packages:
                packages.append(pkg)

    patterns: list[str] = []
    for pkg in packages:
        for rel_path in isolated_editable_paths(root, pkg):
            pattern = _repo_dir_pattern(rel_path)
            if pattern and pattern not in patterns:
                patterns.append(pattern)
    return tuple(patterns)


def privileged_paths(root: Path) -> tuple[str, ...]:
    """The authoritative root-relative paths guarded by root ``[owners]``.

    Every path that can alter CI execution, CI credentials, tool
    resolution, root environment defaults, or governance rules comes
    from this one function; CODEOWNERS generation, drift checking, and
    security checks all read it. Per-package ``workshop.toml`` files
    are intentionally omitted: edits to ``[owners]`` force a CODEOWNERS
    diff (including ``# approvals: <n>``), and edits to extensions,
    dependencies, package names, or new CI points force diffs in
    guarded root files via ``drift.check``.
    """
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
    paths.extend(_isolated_closure_paths(root))
    return tuple(dict.fromkeys(paths))


def governance_entries(root: Path) -> tuple[CodeownersEntry, ...]:
    """The neutral ownership declarations, packages first and root guard last.

    Each package's owners guard its directory; the root contract's
    owners guard every pattern from `privileged_paths` under the
    ``governance`` section. Package entries come first and the
    governance section comes last so last-match-wins dialects (GitHub
    and Gitea) never let a package rule shadow a privileged path, and
    GitLab renders the governance entries in their own additive
    ``[governance]`` section. A workspace with no owner declarations
    anywhere answers empty, and no file is generated.
    """
    from livery.workshop._packages import discover_packages

    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    owner = str(forge_table.get("owner", ""))
    if not str(forge_table.get("kind", "")):
        # No forge declared: nothing to render a dialect for, and a
        # bare rig must not be forced to invent one.
        return ()

    def _qualified(users: tuple[str, ...], teams: tuple[str, ...]) -> tuple[str, ...]:
        return users + tuple(f"{owner}/{team}" for team in teams)

    entries: list[CodeownersEntry] = []
    if (root / "packages").is_dir():
        for package in discover_packages(root):
            contract_file = package.directory / "workshop.toml"
            users, teams, approvals = owners_of(load_contract(contract_file))
            if not (users or teams):
                continue
            entries.append(
                CodeownersEntry(
                    path=f"/{package.path}/",
                    owners=_qualified(users, teams),
                    min_approvals=approvals,
                )
            )
    root_users, root_teams, root_approvals = owners_of(contract)
    if root_users or root_teams:
        guard = _qualified(root_users, root_teams)
        for path in privileged_paths(root):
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
    """The paths whose change means governance may need re-applying."""
    paths = ["workshop.toml", "packages/*/workshop.toml"]
    rendered = codeowners_file(root)
    if rendered is not None:
        paths.append(rendered.path)
    return tuple(paths)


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
