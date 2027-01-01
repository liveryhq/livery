"""Security verification for admin-secret isolation and privilege boundaries.

Provides offline and live checks for ``fm security.check``, the automatic
offline ``security.check`` gate step in ``fm check``, and the ``fm doctor``
security section, plus the three-tier secret exposure summary. Every check
derives its expectations dynamically from ``all_credentials(root)``,
``emitted_triggers(root)``, ``privileged_paths(root)``, and ``uv.lock`` /
``toolroom.lock`` using only the Python standard library.
"""

from __future__ import annotations

import ast
import inspect
import re
import textwrap
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import livery.footman as footman
from livery.footman import Failed, Finding, doc, fail, group
from livery.forge import Forge, ForgeError, Repository
from livery.workshop._contract import load_contract
from livery.workshop._extensions import workspace_root
from livery.workshop._governance import (
    ci_environments,
    codeowners_file,
    contract_config,
    governance_config,
    owners_of,
    preserved_environments,
    privileged_paths,
)
from livery.workshop._toml import TOMLDecodeError, read_toml_section

security = group(
    "security",
    help="Verify admin-secret isolation and privilege boundaries",
)

#: Canonical forge identity role names (``default`` is the implicit ephemeral
#: job token in CI and everyday token at the desk; ``automation`` is the
#: protected ``FORGE_TOKEN`` environment; ``admin`` is ``FORGE_ADMIN_TOKEN``;
#: ``org`` is the organization-level role).
IDENTITY_ROLES: tuple[str, ...] = ("default", "automation", "admin", "org")

_RUNG_SECRET_RE = re.compile(r"RUNG_[A-Z0-9_]+\s*:\s*\$\{\{\s*secrets(?:\.|\[)")
_SECRET_DOT_RE = re.compile(r"\bsecrets\.([A-Za-z0-9_]+)\b")
_SECRET_BRACKET_RE = re.compile(r"\bsecrets\[\s*['\"]([A-Za-z0-9_]+)['\"]\s*\]")
_INPUTS_EXPR_RE = re.compile(r"\$\{\{[^}]*\binputs\.")
_PRIVILEGED_PR_PERMS: tuple[tuple[str, str], ...] = (
    ("actions", "write"),
    ("id-token", "write"),
    ("packages", "write"),
    ("pages", "write"),
    ("security-events", "write"),
)
_PEP503_NORM_RE = re.compile(r"[-_.]+")
_REQ_SPLIT_RE = re.compile(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*(.*)$")
_SPEC_CLAUSE_RE = re.compile(
    r"^(===|==|~=|!=|<=|>=|<|>)\s*([0-9]+(?:\.[0-9]+)*(?:\.\*)?)$"
)
_VERSION_PARTS_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)*)")

_SHUTIL_MUTATORS = frozenset(
    {
        "chown",
        "copy",
        "copy2",
        "copyfile",
        "copymode",
        "copystat",
        "copytree",
        "move",
        "rmtree",
    }
)
_OS_MUTATORS = frozenset(
    {
        "chmod",
        "chown",
        "link",
        "makedirs",
        "mkdir",
        "popen",
        "remove",
        "removedirs",
        "rename",
        "renames",
        "replace",
        "rmdir",
        "symlink",
        "system",
        "truncate",
        "unlink",
    }
)
_PATH_MUTATOR_METHODS = frozenset(
    {
        "hardlink_to",
        "mkdir",
        "rmdir",
        "symlink_to",
        "touch",
        "unlink",
        "write_bytes",
        "write_text",
    }
)
_SUBPROCESS_MUTATORS = frozenset({"Popen", "call", "check_call", "check_output", "run"})
_MUTATOR_MODULES = {
    "shutil": _SHUTIL_MUTATORS,
    "os": _OS_MUTATORS,
    "subprocess": _SUBPROCESS_MUTATORS,
}
_WRITE_OPEN_FLAGS = ("w", "a", "x", "+")


@dataclass(frozen=True)
class TierEntry:
    """One row in the three-tier CI secret exposure summary.

    Attributes:
        tier: Exposure tier (1 = isolated privileged, 2 = trusted-branch
            workspace, 3 = PR-reachable / repository-scoped).
        secret: Credential name or mechanism.
        scope: Where the credential is scoped (environment or branch rule).
        jobs: CI jobs receiving the credential.
        exposure: Plain statement of who can read or exfiltrate it.
    """

    tier: int
    secret: str
    scope: str
    jobs: str
    exposure: str


def _extract_secret_names(text: str) -> set[str]:
    """Extract all non-``GITHUB_TOKEN`` secret names from dot or bracket syntax."""
    names = set(_SECRET_DOT_RE.findall(text)) | set(_SECRET_BRACKET_RE.findall(text))
    names.discard("GITHUB_TOKEN")
    return names


def secret_environment_map(root: Path) -> dict[str, str]:
    """Derive ``secret_name -> target_environment`` from declarations and triggers."""
    from livery.workshop._credentials import all_credentials
    from livery.workshop._release_store import RELEASE_SIGNING_KEY_ENV
    from livery.workshop._triggers import emitted_triggers

    contract = load_contract(root / "workshop.toml")
    envs = ci_environments(contract)
    mapping: dict[str, str] = {
        "PYPI_TOKEN": envs["publish"],
        "UV_PUBLISH_TOKEN": envs["publish"],
        RELEASE_SIGNING_KEY_ENV: envs["publish"],
        "GITLAB_PUSH_TOKEN": envs["automation"],
    }
    try:
        creds = all_credentials(root)
    except Exception:
        creds = ()
    for cred in creds:
        if cred.secret and cred.environment:
            mapping[cred.secret] = cred.environment
    try:
        triggers = emitted_triggers(root)
    except Exception:
        triggers = ()
    for point in triggers:
        for job in point.jobs:
            if not job.environment or not job.credentials:
                continue
            resolved_env = envs.get(job.environment, job.environment)
            for spec in job.credentials:
                if spec.secret_name and spec.secret_name not in mapping:
                    mapping[spec.secret_name] = resolved_env
    return mapping


def declared_privileged_secrets(root: Path) -> frozenset[str]:
    """All secret names requiring scoping/protection, derived from declarations."""
    from livery.workshop._tokens import all_identity_configs

    names: set[str] = set(secret_environment_map(root))
    contract = load_contract(root / "workshop.toml")
    try:
        identities = all_identity_configs(contract)
    except BaseException:
        return frozenset(names)
    for cfg in identities.values():
        if cfg.effective_secret:
            names.add(cfg.effective_secret)
        if cfg.deploy_key_secret:
            names.add(cfg.deploy_key_secret)
    return frozenset(names)


def secret_tiers(root: Path) -> tuple[TierEntry, ...]:
    """Classify the workspace's declared CI credentials into Tiers 1, 2, and 3."""
    from livery.workshop._release_store import (
        RELEASE_SIGNING_KEY_ENV,
        release_sign_mode,
    )
    from livery.workshop._tokens import all_identity_configs

    contract = load_contract(root / "workshop.toml")
    kind = str((contract.get("forge") or {}).get("kind", ""))
    envs = ci_environments(contract)
    try:
        identities = all_identity_configs(contract)
    except BaseException:
        identities = None

    admin_label = "FORGE_ADMIN_TOKEN"
    auto_label = "FORGE_TOKEN (and any in-workspace extension credentials)"
    if identities is not None:
        admin_cfg = identities["admin"]
        if admin_cfg.source == "app":
            admin_label = (
                f"{admin_cfg.effective_secret} (GitHub App #{admin_cfg.app_id})"
            )
        elif admin_cfg.secret:
            admin_label = admin_cfg.effective_secret
        auto_cfg = identities["automation"]
        if auto_cfg.source == "app":
            auto_label = (
                f"{auto_cfg.effective_secret} (GitHub App #{auto_cfg.app_id};"
                " plus any in-workspace extension credentials)"
            )
        elif auto_cfg.secret:
            auto_label = (
                f"{auto_cfg.effective_secret} (and any in-workspace extension"
                " credentials)"
            )

    if kind == "gitlab":
        govern_scope = "protected CI variable (main only)"
        automation_scope = "protected CI variable (main only)"
        publish_scope = "protected CI variable (main only)"
    elif kind == "gitea":
        govern_scope = "unscoped (Gitea Actions lacks branch-scoped secrets)"
        automation_scope = "unscoped (Gitea Actions lacks branch-scoped secrets)"
        publish_scope = "unscoped (Gitea Actions lacks branch-scoped secrets)"
    else:
        govern_scope = f"environment {envs['govern']!r} (protected branches)"
        automation_scope = f"environment {envs['automation']!r} (protected branches)"
        publish_scope = f"environment {envs['publish']!r} (protected branches)"

    publish_secret_label = (
        f"PYPI_TOKEN / OIDC / {RELEASE_SIGNING_KEY_ENV}"
        if release_sign_mode(root) in ("ssh", "both")
        else "PYPI_TOKEN / OIDC"
    )
    entries: list[TierEntry] = [
        TierEntry(
            tier=1,
            secret=admin_label,
            scope=govern_scope,
            jobs="govern (isolated python -I)",
            exposure=(
                "protected from unmerged PRs and merged packages/*/ code"
                if kind != "gitea"
                else "exposed on same-repo branches; restrict contributors to"
                " forks (fork PRs withhold secrets and run read-only CI) or"
                " keep desk-only"
            ),
        ),
        TierEntry(
            tier=1,
            secret=publish_secret_label,
            scope=publish_scope,
            jobs="publish (isolated python -I)",
            exposure=(
                "protected from unmerged PRs and merged packages/*/ code"
                if kind != "gitea"
                else "exposed on same-repo branches; restrict contributors to"
                " forks (fork PRs withhold secrets and run read-only CI)"
            ),
        ),
        TierEntry(
            tier=2,
            secret=auto_label,
            scope=automation_scope,
            jobs="scheduled / workspace jobs on main",
            exposure=(
                "protected from unmerged PRs, NOT from merged packages/*/ code:"
                " any contributor who can merge package code can read Tier 2"
                " secrets"
            ),
        ),
    ]
    if identities is not None and identities["org"].declared:
        org_cfg = identities["org"]
        org_label = (
            f"{org_cfg.effective_secret} (GitHub App #{org_cfg.app_id})"
            if org_cfg.source == "app"
            else org_cfg.effective_secret
        )
        entries.append(
            TierEntry(
                tier=1,
                secret=org_label,
                scope=govern_scope,
                jobs=f"org role (owner: {org_cfg.owner or 'default'})",
                exposure=(
                    "organisation-scoped credential; never shared with PR jobs"
                    " or mixed with other stored roles"
                ),
            )
        )
    entries.append(
        TierEntry(
            tier=3,
            secret="PR-wired or repo-scoped secrets",
            scope="pull_request jobs or GitHub repo secrets",
            jobs="disallowed",
            exposure=(
                "exfiltrable without merging; any repo-scoped secret on GitHub"
                " or PR-wired secret is a failure"
            ),
        )
    )
    return tuple(entries)


def _normalize_owners(owners: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted(o if o.startswith("@") else f"@{o}" for o in owners))


def _pattern_matches(pattern: str, target: str) -> bool:
    """Whether CODEOWNERS *pattern* matches root-relative *target*."""
    if pattern == "*":
        return True
    norm_pat = pattern if pattern.startswith("/") else f"/{pattern}"
    norm_tgt = target if target.startswith("/") else f"/{target}"
    if norm_pat == norm_tgt:
        return True
    if norm_pat.endswith("/"):
        return norm_tgt.startswith(norm_pat)
    if "*" in norm_pat:
        escaped = re.escape(norm_pat).replace(r"\*", "[^/]*")
        return re.fullmatch(escaped, norm_tgt) is not None
    return False


def _parse_codeowners_rules(
    text: str,
) -> list[tuple[str, str, tuple[str, ...]]]:
    """Return ``(section, pattern, owners)`` tuples from CODEOWNERS *text*."""
    section = ""
    rules: list[tuple[str, str, tuple[str, ...]]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sec_match = re.match(r"^\^?\[([^\]]+)\](?:\[\d+\])?$", line)
        if sec_match:
            section = sec_match.group(1).strip()
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        pattern = parts[0]
        owners = tuple(part for part in parts[1:] if part.startswith("@"))
        if owners:
            rules.append((section, pattern, owners))
    return rules


def _check_codeowners(root: Path) -> list[Finding]:
    """Verify every privileged path is owned by root owners without shadowing."""
    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    kind = str(forge_table.get("kind", ""))
    owner = str(forge_table.get("owner", ""))
    root_users, root_teams, _approvals = owners_of(contract)
    if not kind or not (root_users or root_teams):
        return []
    expected = codeowners_file(root)
    if expected is None:
        return []
    codeowners_path = root / expected.path
    if not codeowners_path.is_file():
        return [
            Finding(
                "security: codeowners",
                f"{expected.path} is missing",
                f"run `{footman.prog()} sync` to generate {expected.path}",
            )
        ]
    qualified_root = _normalize_owners(
        root_users + tuple(f"{owner}/{team}" for team in root_teams)
    )
    rules = _parse_codeowners_rules(codeowners_path.read_text("utf-8"))
    priv = privileged_paths(root)
    findings: list[Finding] = []
    if kind == "gitlab":
        gov_rules = [(pat, own) for sec, pat, own in rules if sec == "governance"]
        for path in priv:
            matched = [
                (pat, own) for pat, own in gov_rules if _pattern_matches(pat, path)
            ]
            if not matched:
                findings.append(
                    Finding(
                        "security: codeowners",
                        f"{path} is not guarded in [governance] of {expected.path}",
                        f"run `{footman.prog()} sync` to regenerate {expected.path}",
                    )
                )
            elif _normalize_owners(matched[-1][1]) != qualified_root:
                findings.append(
                    Finding(
                        "security: codeowners",
                        f"{path} in [governance] is owned by"
                        f" {' '.join(matched[-1][1])}, not root owners",
                        f"run `{footman.prog()} sync` to regenerate {expected.path}",
                    )
                )
    else:
        for path in priv:
            matched = [
                (pat, own) for _sec, pat, own in rules if _pattern_matches(pat, path)
            ]
            if not matched:
                findings.append(
                    Finding(
                        "security: codeowners",
                        f"{path} is not matched in {expected.path}",
                        f"run `{footman.prog()} sync` to regenerate {expected.path}",
                    )
                )
            else:
                last_pat, last_owners = matched[-1]
                if _normalize_owners(last_owners) != qualified_root:
                    findings.append(
                        Finding(
                            "security: codeowners",
                            f"{path} is shadowed by later rule {last_pat!r}"
                            f" ({' '.join(last_owners)}) in {expected.path}",
                            f"keep governance rules last in {expected.path}"
                            f" (`{footman.prog()} sync`)",
                        )
                    )
    if not findings:
        findings.append(
            Finding(
                f"security: codeowners: all {len(priv)} privileged paths guarded"
                f" in {expected.path}"
            )
        )
    return findings


def _actions_jobs(text: str) -> list[tuple[str, str]]:
    """Return ``[(job_name, job_block), ...]`` from an Actions workflow YAML."""
    jobs_match = re.search(r"(?m)^jobs:\n", text)
    if jobs_match is None:
        return []
    jobs_text = text[jobs_match.end() :]
    headers = list(re.finditer(r"(?m)^  ([A-Za-z0-9_-]+):\n", jobs_text))
    result: list[tuple[str, str]] = []
    for idx, match in enumerate(headers):
        start = match.end()
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(jobs_text)
        result.append((match.group(1), jobs_text[start:end]))
    return result


def _actions_job_block(text: str, job_name: str) -> str:
    """Slice one top-level ``jobs.<job_name>`` block from Actions YAML text."""
    for name, block in _actions_jobs(text):
        if name == job_name:
            return block
    return ""


def _gitlab_job_block(text: str, job_name: str, *, workflow: str = "") -> str:
    """Slice one top-level job block from ``.gitlab-ci.yml`` text."""
    candidates = [job_name]
    if workflow:
        candidates.extend((f'"{workflow}:{job_name}"', f"{workflow}:{job_name}"))
    candidates.append(f'"{job_name}"')
    rest = ""
    for name in candidates:
        marker = f"\n{name}:\n"
        start = text.find(marker)
        if start != -1:
            rest = text[start + len(marker) :]
            break
        if text.startswith(f"{name}:\n"):
            rest = text[len(f"{name}:\n") :]
            break
    if not rest:
        return ""
    next_job = re.search(r'\n(?:"[^"\n]+"|[A-Za-z0-9_.-]+):\n', rest)
    return rest[: next_job.start()] if next_job else rest


def _isolated_block_ok(block: str, module: str, *, has_uv_lock: bool = False) -> bool:
    """Whether rendered job *block* runs *module* via strict Tier 1 isolation."""
    has_hash_pinned = (
        "uv venv --no-config" in block
        and "uv pip install --no-config" in block
        and "--no-deps" in block
        and ("--require-hashes" in block or "--no-index" in block)
    )
    has_uv_isolated = "uv run --no-config --isolated --no-project" in block
    install_ok = (
        has_hash_pinned if has_uv_lock else (has_hash_pinned or has_uv_isolated)
    )
    return (
        module in block
        and install_ok
        and ("python -I" in block or "python3 -I" in block)
        and "setup.sh" not in block
        and "tomllib" not in block
    )


def _branch_pattern_matches_queue(pattern: str) -> bool:
    """Whether an Actions ``branches:`` glob *pattern* matches a queue branch."""
    cleaned = pattern.strip().strip("'\"")
    if not cleaned or cleaned.startswith("!"):
        return False
    probe = "livery-queue/batch-1"
    if cleaned in ("*", "**", "livery-queue/**", "livery-queue/*"):
        return True
    if cleaned.endswith("/**"):
        return probe.startswith(cleaned[:-2])
    escaped = re.escape(cleaned).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
    return re.fullmatch(escaped, probe) is not None


def _actions_on_block(text: str) -> str:
    """Slice the top-level ``on:`` block (or inline value) from Actions YAML."""
    inline_match = re.search(r"(?m)^on:[ \t]+(.+)$", text)
    if inline_match is not None:
        return inline_match.group(1)
    on_match = re.search(r"(?m)^on:[ \t]*\n", text)
    if on_match is None:
        return ""
    rest = text[on_match.end() :]
    end_match = re.search(r"(?m)^[A-Za-z0-9_-]+:", rest)
    return rest[: end_match.start()] if end_match else rest


def _actions_workflow_triggers_pr(text: str) -> bool:
    """Whether an Actions workflow triggers on pull_request or pull_request_target."""
    on_block = _actions_on_block(text)
    if not on_block:
        return False
    return bool(re.search(r"(?m)(?:^  |[\[\s,])pull_request(?:_target)?\b", on_block))


def _actions_push_triggers_queue_branch(text: str) -> bool:
    """Whether an Actions ``on: push:`` trigger can match ``livery-queue/**``."""
    on_block = _actions_on_block(text)
    if not on_block:
        return False
    push_match = re.search(r"(?m)^  push:[ \t]*\n?", on_block)
    if push_match is None:
        return False
    push_rest = on_block[push_match.end() :]
    next_event = re.search(r"(?m)^  [A-Za-z0-9_-]+:", push_rest)
    push_block = push_rest[: next_event.start()] if next_event else push_rest
    branches_match = re.search(r"(?m)^    branches:[ \t]*(.*)$", push_block)
    if branches_match is None:
        # Bare `push:` with no `branches:` filter triggers on every branch.
        return True
    inline = branches_match.group(1).strip()
    patterns: list[str] = []
    if inline.startswith("[") and inline.endswith("]"):
        patterns = [item.strip() for item in inline[1:-1].split(",") if item.strip()]
    else:
        after = push_block[branches_match.end() :]
        for line in after.splitlines():
            if not line.strip():
                continue
            if not line.startswith("      "):
                break
            stripped = line.strip()
            if stripped.startswith("- "):
                patterns.append(stripped[2:].strip())
    return any(_branch_pattern_matches_queue(pat) for pat in patterns)


def _actions_expr_guards_main_ref(expr: str) -> bool:
    """Whether Actions ``if:`` *expr* blocks runs on ``livery-queue/**`` pushes."""
    cleaned = expr.strip()
    if not cleaned:
        return False
    # Every top-level `||` branch must either pin refs/heads/main or exclude push.
    for branch in cleaned.split("||"):
        part = branch.strip()
        pins_main = (
            "github.ref == 'refs/heads/main'" in part
            or 'github.ref == "refs/heads/main"' in part
        )
        excludes_push = (
            "github.event_name != 'push'" in part
            or 'github.event_name != "push"' in part
            or (
                "github.event_name ==" in part
                and "github.event_name == 'push'" not in part
                and 'github.event_name == "push"' not in part
            )
        )
        if not (pins_main or excludes_push):
            return False
    return True


def _actions_expr_excludes_pr(expr: str) -> bool:
    """Whether Actions ``if:`` *expr* prevents execution on PR events."""
    cleaned = expr.strip()
    if not cleaned:
        return False
    for branch in cleaned.split("||"):
        part = branch.strip()
        eq_events = re.findall(r"""github\.event_name\s*==\s*['"]([^'"]+)['"]""", part)
        if eq_events and all(
            ev not in ("pull_request", "pull_request_target") for ev in eq_events
        ):
            continue
        excludes_pr = (
            "github.event_name != 'pull_request'" in part
            or 'github.event_name != "pull_request"' in part
        )
        excludes_prt = (
            "github.event_name != 'pull_request_target'" in part
            or 'github.event_name != "pull_request_target"' in part
        )
        if excludes_pr and excludes_prt:
            continue
        return False
    return True


def _actions_run_bodies(block: str) -> list[str]:
    """Extract every ``run:`` command string (single or multiline) from a job block."""
    bodies: list[str] = []
    lines = block.splitlines()
    idx = 0
    while idx < len(lines):
        match = re.match(r"^(\s*(?:-\s+)?)run:[ \t]*(.*)$", lines[idx])
        if match is None:
            idx += 1
            continue
        key_indent = len(match.group(1))
        rest = match.group(2).strip()
        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            chunk: list[str] = []
            idx += 1
            while idx < len(lines):
                line = lines[idx]
                if not line.strip():
                    chunk.append("")
                    idx += 1
                    continue
                indent = len(line) - len(line.lstrip(" "))
                if indent <= key_indent:
                    break
                chunk.append(line)
                idx += 1
            bodies.append("\n".join(chunk))
        else:
            bodies.append(rest)
            idx += 1
    return bodies


def _actions_block_privileges(block: str) -> list[str]:
    """Privilege markers present in an Actions job or step *block*."""
    reasons: list[str] = []
    if re.search(r"(?m)^    environment:", block):
        reasons.append("environment")
    secrets = sorted(_extract_secret_names(block))
    if secrets:
        reasons.append(f"secrets({', '.join(secrets)})")
    if (
        "actions/deploy-pages" in block
        or "actions/upload-pages-artifact" in block
        or re.search(r"(?m)^      pages:\s*write\b", block)
    ):
        reasons.append("pages deploy")
    return reasons


def _check_actions_queue_branch_isolation(
    root: Path, wf: Path, text: str
) -> list[Finding]:
    """Fail if any privileged job or step in *wf* can run on ``livery-queue/**``."""
    if not _actions_push_triggers_queue_branch(text):
        return []
    findings: list[Finding] = []
    rel = wf.relative_to(root).as_posix()
    for job_name, block in _actions_jobs(text):
        if_match = re.search(r"(?m)^    if:\s*(.+)$", block)
        job_if = if_match.group(1).strip() if if_match else ""
        job_guarded = _actions_expr_guards_main_ref(job_if)

        steps_match = re.search(r"(?m)^    steps:\n", block)
        header_block = block[: steps_match.start()] if steps_match else block
        steps_block = block[steps_match.end() :] if steps_match else ""
        job_reasons = _actions_block_privileges(header_block)
        if job_reasons and not job_guarded:
            findings.append(
                Finding(
                    "security: workflows",
                    f"privileged job {job_name!r} in {rel}"
                    f" ({', '.join(job_reasons)}) can trigger on livery-queue/**",
                    "guard push triggers with github.ref == 'refs/heads/main'"
                    " or remove 'livery-queue/**' from push branches",
                )
            )
            continue

        if job_guarded or not steps_block:
            continue
        for step_chunk in re.split(r"(?m)^      - ", steps_block)[1:]:
            step_reasons = _actions_block_privileges(step_chunk)
            if not step_reasons:
                continue
            step_if_match = re.search(r"(?m)^(?:        )?if:\s*(.+)$", step_chunk)
            step_if = step_if_match.group(1).strip() if step_if_match else ""
            if not _actions_expr_guards_main_ref(step_if):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"privileged step in job {job_name!r} of {rel}"
                        f" ({', '.join(step_reasons)}) can trigger on livery-queue/**",
                        "guard the step or job with github.event_name == 'push'"
                        " && github.ref == 'refs/heads/main'",
                    )
                )
                break
    return findings


def _check_actions_pr_and_run_invariants(
    root: Path, wf: Path, text: str
) -> list[Finding]:
    """Check every Actions workflow for ``inputs.*`` in ``run:`` and PR invariants."""
    findings: list[Finding] = []
    rel = wf.relative_to(root).as_posix()
    prog = footman.prog()
    triggers_pr = _actions_workflow_triggers_pr(text)

    for job_name, block in _actions_jobs(text):
        # 1. Never expand untrusted `${{ inputs.* }}` directly inside any `run:` block.
        for run_body in _actions_run_bodies(block):
            if _INPUTS_EXPR_RE.search(run_body):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"job {job_name!r} in {rel} expands untrusted inputs.*"
                        " directly inside run:",
                        "pass inputs.* through step env: and reference the quoted"
                        " shell variable",
                    )
                )
                break

        if not triggers_pr:
            continue

        if_match = re.search(r"(?m)^    if:\s*(.+)$", block)
        job_if = if_match.group(1).strip() if if_match else ""
        if _actions_expr_excludes_pr(job_if):
            continue

        # 2. PR-reachable job: check forbidden write perms and non-GITHUB_TOKEN secrets.
        steps_match = re.search(r"(?m)^    steps:\n", block)
        header_block = block[: steps_match.start()] if steps_match else block
        steps_block = block[steps_match.end() :] if steps_match else ""

        for perm_key, perm_val in _PRIVILEGED_PR_PERMS:
            if re.search(
                rf"(?m)^      {re.escape(perm_key)}:\s*{perm_val}\b", header_block
            ):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"PR-reachable job {job_name!r} in {rel} requests"
                        f" {perm_key}: {perm_val}",
                        f"move {perm_key}: {perm_val} to a merge-only job or"
                        f" run `{prog} sync`",
                    )
                )

        if job_name in ("plan", "static", "test") and re.search(
            r"(?m)^      contents:\s*write\b", header_block
        ):
            findings.append(
                Finding(
                    "security: workflows",
                    f"{job_name} job in {rel} requests contents: write"
                    " (fork PRs require read-only check legs)",
                    f"run `{prog} sync` to regenerate workflows",
                )
            )

        pr_secrets: set[str] = set(_extract_secret_names(header_block))
        if steps_block:
            for step_chunk in re.split(r"(?m)^      - ", steps_block)[1:]:
                step_if_match = re.search(r"(?m)^(?:        )?if:\s*(.+)$", step_chunk)
                step_if = step_if_match.group(1).strip() if step_if_match else ""
                if _actions_expr_excludes_pr(step_if):
                    continue
                pr_secrets.update(_extract_secret_names(step_chunk))
        if pr_secrets:
            findings.append(
                Finding(
                    "security: workflows",
                    f"PR-reachable job {job_name!r} in {rel}"
                    f" references secret(s): {', '.join(sorted(pr_secrets))}",
                    "remove secrets from PR-reachable jobs",
                )
            )
    return findings


_GITLAB_RESERVED_KEYS: frozenset[str] = frozenset(
    {
        "workflow",
        "stages",
        "default",
        "variables",
        "include",
        "image",
        "services",
        "before_script",
        "after_script",
        "cache",
    }
)


def _check_gitlab_queue_branch_isolation(
    root: Path, text: str, isolated_job_names: set[str]
) -> list[Finding]:
    """Fail if any privileged GitLab job can trigger on ``livery-queue/**``."""
    if "livery-queue" not in text:
        return []
    privileged_secrets = declared_privileged_secrets(root)
    headers = list(re.finditer(r'(?m)^(?:"([^"\n]+)"|([A-Za-z0-9_.-]+)):\n', text))
    findings: list[Finding] = []
    for idx, match in enumerate(headers):
        job_name = match.group(1) or match.group(2)
        if job_name in _GITLAB_RESERVED_KEYS or job_name.startswith("."):
            continue
        start = match.end()
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(text)
        block = text[start:end]
        reasons: list[str] = []
        if re.search(r"(?m)^  environment:", block):
            reasons.append("environment")
        if job_name == "pages":
            reasons.append("pages deploy")
        for secret in sorted(privileged_secrets):
            if job_name == "gate" and secret == "GITLAB_PUSH_TOKEN":
                continue
            if f"${secret}" in block or f"${{{secret}}}" in block:
                reasons.append(secret)
        if job_name in isolated_job_names and not reasons:
            reasons.append(f"{job_name} privileged job")
        if not reasons:
            continue
        rules_match = re.search(r"(?m)^  rules:\n", block)
        if rules_match is None:
            findings.append(
                Finding(
                    "security: workflows",
                    f"privileged job {job_name!r} in .gitlab-ci.yml"
                    f" ({', '.join(reasons)}) lacks rules excluding livery-queue/**",
                    "restrict privileged GitLab jobs to"
                    ' $CI_COMMIT_BRANCH == "main" && $CI_PIPELINE_SOURCE == "push"',
                )
            )
            continue
        rules_rest = block[rules_match.end() :]
        next_key = re.search(r"(?m)^  [A-Za-z0-9_-]+:", rules_rest)
        rules_block = rules_rest[: next_key.start()] if next_key else rules_rest
        for cond in re.findall(r"(?m)^\s*(?:-\s+)?if:\s*(.+)$", rules_block):
            expr = cond.strip().strip("'\"")
            if "livery-queue" in expr or (
                'CI_PIPELINE_SOURCE == "push"' in expr
                and 'CI_COMMIT_BRANCH == "main"' not in expr
            ):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"privileged job {job_name!r} in .gitlab-ci.yml"
                        f" ({', '.join(reasons)}) can trigger on livery-queue/**",
                        "restrict privileged GitLab jobs to"
                        ' $CI_COMMIT_BRANCH == "main" && $CI_PIPELINE_SOURCE == "push"',
                    )
                )
                break
    return findings


@dataclass(frozen=True)
class _ExpectedJob:
    """One expected workflow job derived from ``emitted_triggers(root)``."""

    workflow: str
    job_name: str
    trigger_name: str
    isolated: str
    environment: str
    unprivileged_release_build: bool = False
    required: bool = True


def _expected_jobs(root: Path, host_kind: str) -> list[_ExpectedJob]:
    """Derive expected isolated, env-bearing, and release jobs from triggers."""
    from livery.workshop._triggers import emitted_triggers, queue_enabled

    found: list[_ExpectedJob] = []
    seen: set[tuple[str, str]] = set()
    try:
        all_triggers = emitted_triggers(root)
    except Exception:
        all_triggers = ()
    for point in all_triggers:
        if point.hosts and host_kind not in point.hosts:
            continue
        if point.pages_path and host_kind == "gitea-actions":
            continue
        for job in point.jobs:
            if job.joins:
                continue
            if job.only_hosts and host_kind not in job.only_hosts:
                continue
            if job.when is not None:
                try:
                    if not job.when(root):
                        continue
                except Exception:
                    continue
            key = (point.workflow, job.name)
            if key in seen:
                continue
            seen.add(key)
            found.append(
                _ExpectedJob(
                    workflow=point.workflow,
                    job_name=job.name,
                    trigger_name=point.name,
                    isolated=job.isolated,
                    environment=job.environment,
                    unprivileged_release_build=(
                        point.name == "release" and job.name == "build"
                    ),
                )
            )
    if queue_enabled(root) and ("queue.yml", "queue") not in seen:
        found.append(
            _ExpectedJob(
                workflow="queue.yml",
                job_name="queue",
                trigger_name="queue",
                isolated="livery.extensions.queue._entry",
                environment="automation",
                required=False,
            )
        )
    return found


def _parse_version_tuple(raw: str) -> tuple[int, ...] | None:
    match = _VERSION_PARTS_RE.match(raw.strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _pad_versions(
    a: tuple[int, ...], b: tuple[int, ...]
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    size = max(len(a), len(b))
    return a + (0,) * (size - len(a)), b + (0,) * (size - len(b))


def _version_satisfies_specifiers(version: tuple[int, ...], spec_str: str) -> bool:
    """Evaluate a comma-separated PEP 440 version specifier string against *version*."""
    cleaned = spec_str.split(";", 1)[0].strip()
    if not cleaned:
        return True
    for raw_clause in cleaned.split(","):
        clause = raw_clause.strip()
        if not clause:
            continue
        match = _SPEC_CLAUSE_RE.match(clause)
        if match is None:
            continue
        op, raw_rhs = match.group(1), match.group(2)
        wildcard = raw_rhs.endswith(".*")
        rhs_text = raw_rhs[:-2] if wildcard else raw_rhs
        rhs = _parse_version_tuple(rhs_text)
        if rhs is None:
            continue
        if op in ("==", "===") and wildcard:
            lhs_prefix, rhs_pad = _pad_versions(version[: len(rhs)], rhs)
            if lhs_prefix != rhs_pad:
                return False
            continue
        if op == "!=" and wildcard:
            lhs_prefix, rhs_pad = _pad_versions(version[: len(rhs)], rhs)
            if lhs_prefix == rhs_pad:
                return False
            continue
        lhs_p, rhs_p = _pad_versions(version, rhs)
        if op in ("==", "===") and lhs_p != rhs_p:
            return False
        if op == "!=" and lhs_p == rhs_p:
            return False
        if op == "<" and not (lhs_p < rhs_p):
            return False
        if op == "<=" and not (lhs_p <= rhs_p):
            return False
        if op == ">" and not (lhs_p > rhs_p):
            return False
        if op == ">=" and not (lhs_p >= rhs_p):
            return False
        if op == "~=":
            if lhs_p < rhs_p:
                return False
            if len(rhs) >= 2:
                upper = (*rhs[:-2], rhs[-2] + 1)
                lhs_u, upper_p = _pad_versions(version, upper)
                if not (lhs_u < upper_p):
                    return False
    return True


def _check_uv_build_ranges(root: Path) -> list[Finding]:
    """Flag workspace package ``uv_build`` constraints unsatisfied by pinned ``uv``."""
    from livery.workshop._entry import locked_uv_version
    from livery.workshop._packages import _RUNTIME_MANIFEST, discover_packages

    uv_ver = locked_uv_version(root)
    if not uv_ver:
        return []
    uv_tuple = _parse_version_tuple(uv_ver)
    if uv_tuple is None:
        return []
    try:
        packages = discover_packages(root)
    except Exception:
        return []

    findings: list[Finding] = []
    for pkg in packages:
        manifest = pkg.directory / _RUNTIME_MANIFEST
        if not manifest.is_file():
            continue
        try:
            requires = read_toml_section(manifest, "build-system.requires")
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(requires, list):
            continue
        for req in requires:
            if not isinstance(req, str):
                continue
            m = _REQ_SPLIT_RE.match(req.strip())
            if m is None:
                continue
            pkg_name = _PEP503_NORM_RE.sub("-", m.group(1)).lower()
            if pkg_name != "uv-build":
                continue
            spec = m.group(2)
            if not _version_satisfies_specifiers(uv_tuple, spec):
                rel = manifest.relative_to(root).as_posix()
                findings.append(
                    Finding(
                        "security: build-backend",
                        f"{rel} declares {req!r}, which excludes pinned uv {uv_ver}",
                        f"align the uv_build upper bound in {rel} to include"
                        f" {uv_ver} so isolated jobs use uv's built-in backend",
                    )
                )
    return findings


def _check_workflows(root: Path) -> list[Finding]:
    """Verify generated workflows isolate Tier 1 jobs and never wire secrets to PRs."""
    from livery.ci import default_backend

    contract = load_contract(root / "workshop.toml")
    kind = str((contract.get("forge") or {}).get("kind", ""))
    ci = contract.get("ci") or {}
    host_override = str(ci.get("host") or "").strip()
    if not kind and not host_override:
        return []
    host_kind = host_override or default_backend(kind).kind
    envs = ci_environments(contract)
    has_uv_lock = (root / "uv.lock").is_file()
    expected = _expected_jobs(root, host_kind)
    findings: list[Finding] = []
    prog = footman.prog()

    if host_kind == "gitlab-ci":
        gitlab_file = root / ".gitlab-ci.yml"
        if not gitlab_file.is_file():
            return []
        text = gitlab_file.read_text("utf-8")
        if _RUNG_SECRET_RE.search(text):
            findings.append(
                Finding(
                    "security: workflows",
                    ".gitlab-ci.yml maps .repo.env keys to secrets.*",
                    f"run `{prog} sync` so .repo.env maps to non-secret vars",
                )
            )
        isolated_names = {
            name
            for spec in expected
            if spec.isolated
            for name in (spec.job_name, f"{spec.workflow}:{spec.job_name}")
        }
        for spec in expected:
            if not spec.isolated:
                continue
            block = _gitlab_job_block(text, spec.job_name, workflow=spec.workflow)
            if not block:
                if spec.required:
                    findings.append(
                        Finding(
                            "security: workflows",
                            f"expected Tier 1 job {spec.job_name!r} is missing from"
                            " .gitlab-ci.yml",
                            f"run `{prog} sync` to regenerate .gitlab-ci.yml",
                        )
                    )
                continue
            if spec.trigger_name == "release" and (
                "git merge-base --is-ancestor" not in block
                and "CI_DEFAULT_BRANCH" not in block
            ):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"{spec.job_name} job in .gitlab-ci.yml lacks ref"
                        " ancestry check",
                        f"run `{prog} sync` to regenerate .gitlab-ci.yml",
                    )
                )
            if not _isolated_block_ok(block, spec.isolated, has_uv_lock=has_uv_lock):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"{spec.job_name} job in .gitlab-ci.yml is not isolated"
                        " under python3 -I",
                        f"run `{prog} sync` to regenerate .gitlab-ci.yml",
                    )
                )
        findings.extend(
            _check_gitlab_queue_branch_isolation(root, text, isolated_names)
        )
        if not findings:
            findings.append(
                Finding(
                    "security: workflows: .gitlab-ci.yml isolates govern and"
                    " publish and verifies release ref ancestry"
                )
            )
        return findings

    actions_dir = ".github" if host_kind == "github-actions" else ".gitea"
    wf_dir = root / actions_dir / "workflows"
    if not wf_dir.is_dir():
        return []

    workflow_files = sorted(wf_dir.glob("*.yml"), key=lambda p: p.as_posix())
    wf_texts: dict[str, str] = {}
    for wf in workflow_files:
        text = wf.read_text("utf-8")
        wf_texts[wf.name] = text
        if _RUNG_SECRET_RE.search(text):
            findings.append(
                Finding(
                    "security: workflows",
                    f"{wf.relative_to(root)} wires .repo.env keys via secrets.*",
                    f"run `{prog} sync` so .repo.env uses vars.*",
                )
            )
        findings.extend(_check_actions_queue_branch_isolation(root, wf, text))
        findings.extend(_check_actions_pr_and_run_invariants(root, wf, text))

    # Derive expected isolated, environment-bearing, and release jobs from triggers.
    for spec in expected:
        wf_path = wf_dir / spec.workflow
        rel = wf_path.relative_to(root).as_posix()
        wf_text = wf_texts.get(spec.workflow)
        if wf_text is None:
            if spec.isolated and spec.required:
                findings.append(
                    Finding(
                        "security: workflows",
                        f"expected Tier 1 workflow {rel} (for job"
                        f" {spec.job_name!r}) is missing",
                        f"run `{prog} sync` to regenerate workflows",
                    )
                )
            continue
        block = _actions_job_block(wf_text, spec.job_name)
        if not block:
            if spec.isolated and spec.required:
                findings.append(
                    Finding(
                        "security: workflows",
                        f"expected Tier 1 job {spec.job_name!r} is missing from {rel}",
                        f"run `{prog} sync` to regenerate workflows",
                    )
                )
            continue
        if spec.unprivileged_release_build:
            bad_build = sorted(_extract_secret_names(block))
            if bad_build:
                findings.append(
                    Finding(
                        "security: workflows",
                        f"unprivileged build job in {rel}"
                        f" references secret(s): {', '.join(bad_build)}",
                        "remove secrets from the unprivileged release build job",
                    )
                )
        if host_kind == "github-actions" and spec.environment:
            resolved_env = envs.get(spec.environment, spec.environment)
            has_env = (
                f"    environment: {resolved_env}\n" in block
                or f"    environment:\n      name: {resolved_env}\n" in block
            )
            if not has_env:
                findings.append(
                    Finding(
                        "security: workflows",
                        f"{spec.job_name} job in {rel} does not"
                        f" declare environment: {resolved_env}",
                        f"run `{prog} sync` to regenerate workflows",
                    )
                )
        if (
            spec.trigger_name == "release"
            and spec.isolated
            and "git merge-base --is-ancestor" not in block
        ):
            findings.append(
                Finding(
                    "security: workflows",
                    f"{spec.job_name} job in {rel} lacks"
                    " inputs.ref ancestry verification",
                    f"run `{prog} sync` to regenerate workflows",
                )
            )
        if spec.isolated and not _isolated_block_ok(
            block, spec.isolated, has_uv_lock=has_uv_lock
        ):
            findings.append(
                Finding(
                    "security: workflows",
                    f"{spec.job_name} job in {rel} is not isolated under python3 -I",
                    f"run `{prog} sync` to regenerate workflows",
                )
            )

    if not findings:
        findings.append(
            Finding(
                "security: workflows: .repo.env uses vars.*, Tier 1 jobs run"
                " isolated, and release verifies ref ancestry"
            )
        )
    return findings


def _check_identities(root: Path) -> list[Finding]:
    """Validate ``[forge.identity.*]`` declarations in ``workshop.toml``."""
    from livery.workshop._tokens import all_identity_configs

    contract = load_contract(root / "workshop.toml")
    identities_raw = (contract.get("forge") or {}).get("identity")
    if not identities_raw:
        return []
    try:
        configs = all_identity_configs(contract)
    except Failed as error:
        return [
            Finding(
                "security: identities",
                str(error),
                "fix [forge.identity.*] in workshop.toml",
            )
        ]
    declared = [
        f"{role}={cfg.source}({cfg.effective_secret})"
        for role, cfg in configs.items()
        if cfg.declared
    ]
    if not declared:
        return []
    return [Finding(f"security: identities: {', '.join(declared)}")]


def _collect_import_aliases(
    node: ast.AST,
    mod_aliases: dict[str, str],
    fn_aliases: dict[str, tuple[str, str]],
) -> None:
    """Record module and function import aliases for mutator modules under *node*."""
    for stmt in ast.walk(node):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name in _MUTATOR_MODULES:
                    mod_aliases[alias.asname or alias.name] = alias.name
        elif isinstance(stmt, ast.ImportFrom) and stmt.module in _MUTATOR_MODULES:
            for alias in stmt.names:
                if alias.name in _MUTATOR_MODULES[stmt.module]:
                    fn_aliases[alias.asname or alias.name] = (stmt.module, alias.name)


def _open_write_mode(call: ast.Call, *, mode_pos: int) -> str | None:
    """Return the string literal write mode of an ``open`` call, or ``None``."""
    mode_node: ast.expr | None = None
    if len(call.args) > mode_pos:
        mode_node = call.args[mode_pos]
    for kw in call.keywords:
        if kw.arg == "mode":
            mode_node = kw.value
    if (
        isinstance(mode_node, ast.Constant)
        and isinstance(mode_node.value, str)
        and any(flag in mode_node.value for flag in _WRITE_OPEN_FLAGS)
    ):
        return mode_node.value
    return None


def _direct_mutator_calls(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    mod_aliases: Mapping[str, str],
    fn_aliases: Mapping[str, tuple[str, str]],
) -> list[tuple[int, str]]:
    """Return ``(lineno, call_description)`` for direct mutator calls in *fn_node*."""
    local_mods = dict(mod_aliases)
    local_fns = dict(fn_aliases)
    _collect_import_aliases(fn_node, local_mods, local_fns)
    hits: list[tuple[int, str]] = []
    for node in ast.walk(fn_node):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            attr = func.attr
            if isinstance(func.value, ast.Name):
                target_mod = local_mods.get(func.value.id)
                if target_mod is not None and attr in _MUTATOR_MODULES[target_mod]:
                    hits.append((node.lineno, f"{target_mod}.{attr}()"))
                    continue
            if attr in _PATH_MUTATOR_METHODS:
                hits.append((node.lineno, f"Path.{attr}()"))
                continue
            if attr == "open":
                mode = _open_write_mode(node, mode_pos=0)
                if mode is not None:
                    hits.append((node.lineno, f"Path.open(mode={mode!r})"))
        elif isinstance(func, ast.Name):
            name = func.id
            if name == "open":
                mode = _open_write_mode(node, mode_pos=1)
                if mode is not None:
                    hits.append((node.lineno, f"open(..., {mode!r})"))
            elif name in local_fns:
                mod_name, orig = local_fns[name]
                hits.append((node.lineno, f"{mod_name}.{orig}()"))
    return sorted(hits)


def _references_dry_run(node: ast.AST) -> bool:
    """Whether *node* mentions ``dry_run`` anywhere in its AST."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id == "dry_run":
            return True
        if isinstance(sub, ast.Attribute) and sub.attr == "dry_run":
            return True
        if isinstance(sub, ast.keyword) and sub.arg == "dry_run":
            return True
    return False


def _locate_function_ast(
    fn: object,
    module_cache: dict[
        str, tuple[ast.Module, dict[str, str], dict[str, tuple[str, str]]]
    ],
) -> (
    tuple[
        ast.FunctionDef | ast.AsyncFunctionDef,
        dict[str, str],
        dict[str, tuple[str, str]],
        str,
    ]
    | None
):
    """Locate the parsed AST node and import aliases for callable *fn*."""
    if not callable(fn):
        return None
    target = inspect.unwrap(fn)
    fn_name = getattr(target, "__name__", "")
    try:
        src_file = inspect.getsourcefile(target)
        _lines, first_line = inspect.getsourcelines(target)
    except (OSError, TypeError):
        return None
    if src_file:
        cached = module_cache.get(src_file)
        if cached is None:
            try:
                tree = ast.parse(Path(src_file).read_text(encoding="utf-8"))
            except (OSError, SyntaxError, UnicodeDecodeError):
                tree = None
            if tree is not None:
                m_aliases: dict[str, str] = {}
                f_aliases: dict[str, tuple[str, str]] = {}
                for stmt in tree.body:
                    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                        _collect_import_aliases(stmt, m_aliases, f_aliases)
                cached = (tree, m_aliases, f_aliases)
                module_cache[src_file] = cached
        if cached is not None:
            tree, m_aliases, f_aliases = cached
            for node in ast.walk(tree):
                if (
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == fn_name
                    and (
                        node.lineno == first_line
                        or any(d.lineno == first_line for d in node.decorator_list)
                    )
                ):
                    return node, m_aliases, f_aliases, f"{src_file}:{node.lineno}"
    try:
        snippet = textwrap.dedent(inspect.getsource(target))
        parsed = ast.parse(snippet)
    except (OSError, TypeError, SyntaxError):
        return None
    for stmt in parsed.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return stmt, {}, {}, f"{src_file or '<memory>'}:{first_line}"
    return None


_ACTIVE_TASKS: footman.Tasks | None = None


def set_active_tasks(tasks: footman.Tasks | None) -> None:
    """Store the running invocation's composed ``footman.Tasks`` view."""
    global _ACTIVE_TASKS
    _ACTIVE_TASKS = tasks


def _tree_policies(tree: Mapping[str, object]) -> dict[str, tuple[str, bool]]:
    """Map task address -> ``(effect, rehearse)`` from ``footman.task_tree()``."""
    out: dict[str, tuple[str, bool]] = {}

    def _walk_node(node: Mapping[str, object], prefix: str) -> None:
        tasks = node.get("tasks")
        if isinstance(tasks, Mapping):
            for name, spec in tasks.items():
                if not isinstance(name, str) or not isinstance(spec, Mapping):
                    continue
                addr = f"{prefix}.{name}" if prefix else name
                eff = str(spec.get("effect") or "action")
                reh = bool(spec.get("rehearse", False))
                out[addr] = (eff, reh)
        groups = node.get("groups")
        if isinstance(groups, Mapping):
            for name, sub in groups.items():
                if not isinstance(name, str) or not isinstance(sub, Mapping):
                    continue
                sub_prefix = f"{prefix}.{name}" if prefix else name
                if sub.get("default") is not None and isinstance(
                    sub.get("default"), Mapping
                ):
                    dspec = sub["default"]
                    out[sub_prefix] = (
                        str(dspec.get("effect") or "action"),
                        bool(dspec.get("rehearse", False)),
                    )
                _walk_node(sub, sub_prefix)

    _walk_node(tree, "")
    return out


def task_effect_findings(root_group: footman.Group | None = None) -> list[Finding]:
    """AST disprover over registered ``effect='query'`` and ``rehearse=True`` tasks.

    Flags ``effect="query"`` tasks whose body directly invokes filesystem or
    subprocess mutators, and flags ``rehearse=True`` tasks directly invoking
    those non-Footman mutators without referencing ``dry_run``.
    """
    module_cache: dict[
        str, tuple[ast.Module, dict[str, str], dict[str, tuple[str, str]]]
    ] = {}
    candidates: list[tuple[str, object, str, bool]] = []

    if root_group is None and _ACTIVE_TASKS is not None:
        policies = _tree_policies(footman.task_tree())
        for view in _ACTIVE_TASKS:
            addr = view.address
            fn = view.fn
            if addr in policies:
                t_eff, t_reh = policies[addr]
            else:
                grp_eff = view.group.effect if view.group is not None else None
                grp_reh = view.group.rehearse if view.group is not None else None
                t_eff = getattr(fn, "_footman_effect", None) or grp_eff or "action"
                raw_reh = getattr(fn, "_footman_rehearse", None)
                t_reh = bool(grp_reh) if raw_reh is None else bool(raw_reh)
            candidates.append((addr, fn, t_eff, t_reh))
    else:
        tree = footman.root_group if root_group is None else root_group

        def _walk(
            grp: footman.Group,
            prefix: str,
            parent_effect: str,
            parent_rehearse: bool,
        ) -> None:
            eff = grp.effect if grp.effect is not None else parent_effect
            reh = grp.rehearse if grp.rehearse is not None else parent_rehearse
            for name, task_fn in sorted(grp.tasks.items()):
                full_name = (
                    prefix
                    if name == "default" and prefix
                    else (f"{prefix}.{name}" if prefix else name)
                )
                t_eff = getattr(task_fn, "_footman_effect", None) or eff
                raw_reh = getattr(task_fn, "_footman_rehearse", None)
                t_reh = reh if raw_reh is None else bool(raw_reh)
                candidates.append((full_name, task_fn, t_eff, t_reh))
            for name, sub in sorted(grp.groups.items()):
                sub_prefix = f"{prefix}.{name}" if prefix else name
                _walk(sub, sub_prefix, eff, reh)

        _walk(tree, "", "action", False)

    findings: list[Finding] = []
    checked = 0
    for full_name, task_fn, t_eff, t_reh in candidates:
        if t_eff != "query" and not t_reh:
            continue
        located = _locate_function_ast(task_fn, module_cache)
        if located is None:
            continue
        checked += 1
        fn_node, m_aliases, f_aliases, location = located
        hits = _direct_mutator_calls(fn_node, m_aliases, f_aliases)
        if not hits:
            continue
        calls_text = ", ".join(f"{desc} (line {ln})" for ln, desc in hits)
        if t_eff == "query":
            findings.append(
                Finding(
                    "security: task-effects",
                    f"query task {full_name!r} ({location}) directly calls"
                    f" mutator(s): {calls_text}",
                    "change effect to 'action' or move the mutation out of"
                    " the query task",
                )
            )
        elif not _references_dry_run(fn_node):
            findings.append(
                Finding(
                    "security: task-effects",
                    f"rehearse=True task {full_name!r} ({location}) calls"
                    f" non-Footman mutator(s) without checking dry_run:"
                    f" {calls_text}",
                    "gate the mutation behind footman.dry_run() or remove"
                    " rehearse=True",
                )
            )

    if findings:
        return findings
    if checked > 0:
        return [
            Finding(
                f"security: task-effects: verified {checked} query/rehearsal task(s)"
            )
        ]
    return []


def offline_security_findings(root: Path) -> list[Finding]:
    """Run all offline admin-secret isolation checks against *root*."""
    from livery.workshop._packages import discover_packages_cache

    contract = load_contract(root / "workshop.toml")
    root_users, root_teams, root_approvals = owners_of(contract)
    findings: list[Finding] = []
    prog = footman.prog()

    if not (root_users or root_teams):
        findings.append(
            Finding(
                "security: owners",
                "no root [owners] declared; privileged paths are unguarded",
                "add [owners] users/teams and approvals >= 1 to workshop.toml,"
                f" then run `{prog} sync`",
            )
        )
    elif root_approvals == 0:
        findings.append(
            Finding(
                "security: owners: solo/unprotected mode (approvals = 0;"
                " admin-secret isolation requires approvals >= 1)"
            )
        )
    else:
        findings.append(
            Finding(
                f"security: owners: root [owners] requires {root_approvals} approval(s)"
            )
        )

    with discover_packages_cache():
        findings.extend(_check_identities(root))
        findings.extend(_check_codeowners(root))
        findings.extend(_check_workflows(root))
        findings.extend(_check_uv_build_ranges(root))
    findings.extend(task_effect_findings())
    return findings


def gate_security_findings(root: Path) -> list[Finding]:
    """Offline structural security findings enforced by the ``fm check`` gate.

    Keeps solo-mode ``approvals = 0`` advisory and omits the missing-``[owners]``
    failure on workspaces that have not declared ``[owners]`` yet, while failing
    on every workflow, ``CODEOWNERS``, identity, and ``uv_build`` violation.
    """
    if not (root / "workshop.toml").is_file():
        return []
    findings = offline_security_findings(root)
    return [
        finding
        for finding in findings
        if not (
            finding.what == "security: owners"
            and "no root [owners] declared" in finding.found
        )
    ]


def live_security_findings(root: Path, forge: Forge, repo: Repository) -> list[Finding]:
    """Run live forge checks for protection, environments, and secret scopes."""
    from livery.workshop._governance import required_context_string

    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    kind = str(forge_table.get("kind", ""))
    ci_table = contract.get("ci") or {}
    context = str(ci_table.get("required-context") or "gate")
    expected_ctx = required_context_string(kind, context)
    gov = governance_config(root)
    highest = gov.min_approvals or 0
    prog = footman.prog()
    findings: list[Finding] = []

    protection = repo.protection("main")
    if protection is None:
        findings.append(
            Finding(
                "security: protection",
                "default branch 'main' has no branch protection",
                f"run `{prog} workflow.configure`",
            )
        )
    else:
        if (
            forge.supports("required_contexts")
            and expected_ctx not in protection.required_contexts
        ):
            findings.append(
                Finding(
                    "security: protection",
                    f"default branch protection does not require {expected_ctx!r}",
                    f"run `{prog} workflow.configure`",
                )
            )
        if highest >= 1:
            if forge.supports("min_approvals"):
                if protection.required_approvals < highest:
                    findings.append(
                        Finding(
                            "security: protection",
                            f"required_approvals is {protection.required_approvals},"
                            f" expected >= {highest}",
                            f"run `{prog} workflow.configure`",
                        )
                    )
                if protection.require_codeowner_review is not True:
                    findings.append(
                        Finding(
                            "security: protection",
                            "require_codeowner_review is not enabled on default branch",
                            f"run `{prog} workflow.configure`",
                        )
                    )
            if (
                forge.supports("dismiss_stale_reviews")
                and not protection.dismiss_stale_reviews
            ):
                findings.append(
                    Finding(
                        "security: protection",
                        "dismiss_stale_reviews is disabled on default branch",
                        f"run `{prog} workflow.configure`",
                    )
                )

    if kind == "github":
        try:
            default_perm = repo.default_workflow_permissions()
        except ForgeError:
            default_perm = ""
        if default_perm == "write":
            findings.append(
                Finding(
                    "security: workflow-permissions",
                    "repository default GITHUB_TOKEN permission is 'write'",
                    "set Actions default workflow permissions to 'read'"
                    " in repository settings",
                )
            )

        existing_envs: dict[str, object] | None = None
        try:
            existing_envs = {env.name: env for env in repo.environments()}
        except ForgeError as error:
            findings.append(
                Finding(
                    "security: environments",
                    f"cannot read GitHub environments ({error})",
                    "authenticate with an admin credential that can read"
                    " repository environments",
                )
            )

        if existing_envs is not None:
            cfg = contract_config(root)
            declared_managed = cfg.environments or ()
            managed_by_name = {env.name: env for env in declared_managed}
            for env_name, env_cfg in managed_by_name.items():
                info = existing_envs.get(env_name)
                if info is None:
                    findings.append(
                        Finding(
                            "security: environments",
                            f"GitHub environment {env_name!r} is missing",
                            f"run `{prog} workflow.configure` to create and lock it",
                        )
                    )
                elif env_cfg.protected_branches_only and not getattr(
                    info, "protected_branches_only", False
                ):
                    findings.append(
                        Finding(
                            "security: environments",
                            f"GitHub environment {env_name!r} is not restricted to"
                            " protected branches",
                            f"run `{prog} workflow.configure` to lock {env_name!r}",
                        )
                    )
                else:
                    try:
                        env_secrets = [
                            s.name for s in repo.secret_names(environment=env_name)
                        ]
                    except ForgeError as error:
                        findings.append(
                            Finding(
                                "security: secrets",
                                f"cannot read secrets for environment {env_name!r}"
                                f" ({error})",
                                "authenticate with an admin credential that can"
                                " read Actions environment secrets",
                            )
                        )
                    else:
                        listed = ", ".join(env_secrets) if env_secrets else "none"
                        findings.append(
                            Finding(
                                f"security: environment {env_name}: protected"
                                f" branches only (secrets: {listed})"
                            )
                        )
            known_envs = set(managed_by_name) | preserved_environments(root)
            from livery.workshop._triggers import emitted_triggers

            if any(
                job.name == "pages" and (job.when is None or job.when(root))
                for point in emitted_triggers(root)
                for job in point.jobs
                if not job.joins
            ):
                known_envs.add("github-pages")
            for extra_name in sorted(set(existing_envs) - known_envs):
                findings.append(
                    Finding(
                        "security: environments",
                        f"GitHub environment {extra_name!r} is not declared in the"
                        " contract",
                        f"run `{prog} workflow.configure` to remove stale environments",
                    )
                )

        try:
            repo_secrets = repo.secret_names()
        except ForgeError as error:
            findings.append(
                Finding(
                    "security: secrets",
                    f"cannot read repository-scoped secrets ({error})",
                    "authenticate with an admin credential that can read"
                    " repository Actions secrets",
                )
            )
        else:
            for secret in repo_secrets:
                findings.append(
                    Finding(
                        "security: secrets",
                        f"repository-scoped secret {secret.name} is readable by any"
                        " same-repo branch on GitHub",
                        f"move it with `{prog} workflow.secret.set {secret.name}`"
                        " and delete the repository-level secret",
                    )
                )
    elif kind == "gitlab":
        try:
            variables = repo.secret_names()
        except ForgeError as error:
            findings.append(
                Finding(
                    "security: secrets",
                    f"cannot read GitLab CI variables ({error})",
                    "authenticate with a Maintainer token to inspect CI variable"
                    " protection flags",
                )
            )
        else:
            privileged = declared_privileged_secrets(root)
            for var in variables:
                if var.name in privileged and not var.protected:
                    findings.append(
                        Finding(
                            "security: secrets",
                            f"CI variable {var.name} is unprotected (protected=False)",
                            f"run `{prog} workflow.secret.set {var.name}` to mark it"
                            " protected",
                        )
                    )
        if not forge.supports("min_approvals"):
            findings.append(
                Finding(
                    "security: gitlab-free: CODEOWNERS enforcement and"
                    " reset_approvals_on_push are licence-gated on GitLab"
                    " Free/CE; isolation relies on Maintainer-only merge to main"
                )
            )
    elif kind == "gitea":
        findings.append(
            Finding(
                "security: gitea: Gitea Actions lacks branch-scoped secrets;"
                " restrict contributors to fork-only PRs (fork PRs withhold"
                " Actions secrets, run read-only CI via ephemeral leg"
                f" artifacts, and submit cleanly with `{prog} submit` once"
                " first-time fork runs are approved) or keep FORGE_ADMIN_TOKEN"
                f" off CI and run `{prog} workflow.configure` from a"
                " maintainer's desk"
            )
        )

    if not any(f.found for f in findings):
        findings.append(
            Finding("security: live: forge protection and secret scopes verified")
        )
    return findings


_NO_ADMIN_CI_FINDING = (
    "security: live checks skipped (no admin credential in CI;"
    " verified by govern or a maintainer's desk)"
)


def security_findings(
    root: Path,
    *,
    forge: Forge | None = None,
    repo: Repository | None = None,
    offline: bool = False,
) -> list[Finding]:
    """Combined offline and (when authenticated) live security findings."""
    findings = offline_security_findings(root)
    if offline:
        return findings
    contract = load_contract(root / "workshop.toml")
    kind = str((contract.get("forge") or {}).get("kind", ""))
    if not kind:
        return findings
    ci = False
    connected = forge is not None and repo is not None
    try:
        if forge is None or repo is None:
            from livery.workshop._forge_lane import admin_forge, admin_repository
            from livery.workshop._tokens import in_ci

            ci = in_ci()
            armed_var = ""
            if forge is None:
                forge, armed_var = admin_forge(root)
                if ci and not armed_var:
                    findings.append(Finding(_NO_ADMIN_CI_FINDING))
                    return findings
            if repo is None:
                repo, repo_armed_var = admin_repository(root)
                if ci and not (armed_var or repo_armed_var):
                    findings.append(Finding(_NO_ADMIN_CI_FINDING))
                    return findings
            connected = True
        findings.extend(live_security_findings(root, forge, repo))
    except ForgeError as error:
        if connected or error.status in (401, 403, 429):
            findings.append(
                Finding(
                    "security: live",
                    f"live forge security check refused ({error})",
                    "verify the admin credential has read access to branch"
                    " protection, environments, and secrets",
                )
            )
        else:
            findings.append(Finding(f"security: live checks skipped ({error})"))
    except Exception as error:
        if (
            ci
            and isinstance(error, Failed)
            and "missing admin credential" in str(error)
        ):
            findings.append(Finding(_NO_ADMIN_CI_FINDING))
        else:
            findings.append(Finding(f"security: live checks skipped ({error})"))
    return findings


def format_tier_summary(root: Path) -> str:
    """Render the human-readable three-tier CI secret exposure summary."""
    lines = ["Secret exposure tiers:"]
    for entry in secret_tiers(root):
        lines.append(
            f"  Tier {entry.tier} | {entry.secret} | {entry.scope} | {entry.jobs}"
        )
        lines.append(f"         {entry.exposure}")
    return "\n".join(lines)


@security.task(name="check", effect="query")
def security_check(
    offline: Annotated[bool, doc("skip live forge API checks")] = False,
) -> None:
    """Verify admin-secret isolation, CODEOWNERS boundaries, and secret scopes.

    Runs offline checks against ``workshop.toml``, ``CODEOWNERS``, and
    generated workflows, then queries the forge for branch protection,
    protected environments, and misplaced repository-level secrets
    unless ``--offline`` is passed. Prints the three-tier secret
    exposure summary and fails if any standing security issue is found.
    """
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    findings = security_findings(root, offline=offline)
    failures: list[Finding] = []
    for finding in findings:
        if finding.found:
            failures.append(finding)
            print(f"  FAIL  {finding.what}: {finding.found}")
            if finding.fix:
                print(f"        fix: {finding.fix}")
        elif (
            "solo/unprotected" in finding.what
            or "gitlab-free" in finding.what
            or "gitea:" in finding.what
            or "skipped" in finding.what
        ):
            print(f"  WARN  {finding.what}")
        else:
            print(f"  ok    {finding.what}")
    print()
    print(format_tier_summary(root))
    if failures:
        fail(f"security.check found {len(failures)} standing issue(s)")
