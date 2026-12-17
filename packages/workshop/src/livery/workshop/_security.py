"""Security verification for admin-secret isolation and privilege boundaries.

Provides offline and live checks for ``fm security.check`` and the
``fm doctor`` security section, plus the three-tier secret exposure
summary. Reads contracts, ``CODEOWNERS``, and generated workflow files
strictly with the standard library so it stays free of dev-only extras.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import livery.footman as footman
from livery.footman import Failed, Finding, doc, fail, group
from livery.forge import Forge, Repository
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

security = group(
    "security",
    help="Verify admin-secret isolation and privilege boundaries",
)

#: Secret names that must never live at repository scope on GitHub or
#: remain unprotected on GitLab.
PRIVILEGED_SECRETS: tuple[str, ...] = (
    "FORGE_ADMIN_TOKEN",
    "FORGE_TOKEN",
    "PYPI_TOKEN",
    "UV_PUBLISH_TOKEN",
    "GITLAB_PUSH_TOKEN",
    "RELEASE_SIGNING_KEY",
)

#: Canonical forge identity role names (``default`` is the implicit ephemeral
#: job token in CI and everyday token at the desk; ``automation`` is the
#: protected ``FORGE_TOKEN`` environment; ``admin`` is ``FORGE_ADMIN_TOKEN``;
#: ``org`` is the organization-level role).
IDENTITY_ROLES: tuple[str, ...] = ("default", "automation", "admin", "org")

#: Default environment role for each standard CI credential name.
SECRET_ROLES: dict[str, str] = {
    "FORGE_ADMIN_TOKEN": "govern",
    "FORGE_TOKEN": "automation",
    "PYPI_TOKEN": "publish",
    "UV_PUBLISH_TOKEN": "publish",
    "RELEASE_SIGNING_KEY": "publish",
}

_RUNG_SECRET_RE = re.compile(r"RUNG_[A-Z0-9_]+\s*:\s*\$\{\{\s*secrets\.")
_SECRET_REF_RE = re.compile(r"\$\{\{\s*secrets\.([A-Za-z0-9_]+)\s*\}\}")
_ANY_SECRET_EXPR_RE = re.compile(r"\bsecrets\.([A-Za-z0-9_]+)\b")
_QUEUE_PRIVILEGED_SECRETS: frozenset[str] = frozenset(
    {
        "FORGE_ADMIN_TOKEN",
        "FORGE_TOKEN",
        "PYPI_TOKEN",
        "UV_PUBLISH_TOKEN",
        "RELEASE_SIGNING_KEY",
    }
)
_PR_JOBS = ("legs", "check", "docs", "gate")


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


def _configured_privileged_secrets(root: Path) -> set[str]:
    """All secret names requiring scoping/protection, including identities."""
    from livery.workshop._tokens import all_identity_configs

    names = set(PRIVILEGED_SECRETS)
    contract = load_contract(root / "workshop.toml")
    try:
        identities = all_identity_configs(contract)
    except BaseException:
        return names
    for cfg in identities.values():
        names.add(cfg.effective_secret)
        if cfg.deploy_key_secret:
            names.add(cfg.deploy_key_secret)
    return names


def secret_tiers(root: Path) -> tuple[TierEntry, ...]:
    """Classify the workspace's declared CI credentials into Tiers 1, 2, and 3."""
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
        pypi_scope = "protected CI variable (main only)"
    elif kind == "gitea":
        govern_scope = "unscoped (Gitea Actions lacks branch-scoped secrets)"
        automation_scope = "unscoped (Gitea Actions lacks branch-scoped secrets)"
        pypi_scope = "unscoped (Gitea Actions lacks branch-scoped secrets)"
    else:
        govern_scope = f"environment {envs['govern']!r} (protected branches)"
        automation_scope = f"environment {envs['automation']!r} (protected branches)"
        pypi_scope = f"environment {envs['publish']!r} (protected branches)"
    from livery.workshop._release_store import (
        RELEASE_SIGNING_KEY_ENV,
        release_sign_mode,
    )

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
            jobs="govern (isolated python3 -I)",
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
            scope=pypi_scope,
            jobs="publish (isolated python3 -I)",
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


def _actions_job_block(text: str, job_name: str) -> str:
    """Slice one top-level ``jobs.<job_name>`` block from Actions YAML text."""
    marker = f"\n  {job_name}:\n"
    start = text.find(marker)
    if start == -1:
        return ""
    rest = text[start + len(marker) :]
    next_job = re.search(r"\n  [A-Za-z0-9_-]+:\n", rest)
    return rest[: next_job.start()] if next_job else rest


def _gitlab_job_block(text: str, job_name: str) -> str:
    """Slice one top-level job block from ``.gitlab-ci.yml`` text."""
    marker = f"\n{job_name}:\n"
    start = text.find(marker)
    if start == -1:
        if text.startswith(f"{job_name}:\n"):
            rest = text[len(f"{job_name}:\n") :]
        else:
            return ""
    else:
        rest = text[start + len(marker) :]
    next_job = re.search(r"\n[A-Za-z0-9_.-]+:\n", rest)
    return rest[: next_job.start()] if next_job else rest


def _isolated_block_ok(block: str, module: str) -> bool:
    """Whether rendered job *block* runs *module* via static Tier 1 isolation."""
    has_hash_pinned = (
        "uv venv --no-config" in block
        and "uv pip install --no-config" in block
        and "--no-deps" in block
        and ("--require-hashes" in block or "--no-index" in block)
    )
    has_uv_isolated = (
        "uv run --no-config --isolated --no-project" in block
        or "uv run --isolated --no-project" in block
    )
    return (
        module in block
        and (has_hash_pinned or has_uv_isolated)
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


def _actions_push_triggers_queue_branch(text: str) -> bool:
    """Whether an Actions ``on: push:`` trigger can match ``livery-queue/**``."""
    on_match = re.search(r"(?m)^on:\n", text)
    if on_match is None:
        return False
    rest = text[on_match.end() :]
    end_match = re.search(r"(?m)^[A-Za-z0-9_-]+:", rest)
    on_block = rest[: end_match.start()] if end_match else rest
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


def _actions_block_privileges(block: str) -> list[str]:
    """Privilege markers present in an Actions job or step *block*."""
    reasons: list[str] = []
    if re.search(r"(?m)^    environment:", block):
        reasons.append("environment")
    secrets = sorted(
        {s for s in _ANY_SECRET_EXPR_RE.findall(block) if s != "GITHUB_TOKEN"}
    )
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
    jobs_match = re.search(r"(?m)^jobs:\n", text)
    if jobs_match is None:
        return []
    jobs_text = text[jobs_match.end() :]
    headers = list(re.finditer(r"(?m)^  ([A-Za-z0-9_-]+):\n", jobs_text))
    findings: list[Finding] = []
    rel = wf.relative_to(root).as_posix()
    for idx, match in enumerate(headers):
        job_name = match.group(1)
        start = match.end()
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(jobs_text)
        block = jobs_text[start:end]
        if_match = re.search(r"(?m)^    if:\s*(.+)$", block)
        job_if = if_match.group(1).strip() if if_match else ""
        job_guarded = _actions_expr_guards_main_ref(job_if)

        # Job-level privilege markers (environment, permissions: pages: write,
        # deploy-pages, or non-GITHUB_TOKEN secrets outside guarded steps).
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


def _check_gitlab_queue_branch_isolation(text: str) -> list[Finding]:
    """Fail if any privileged GitLab job can trigger on ``livery-queue/**``."""
    if "livery-queue" not in text:
        return []
    headers = list(re.finditer(r"(?m)^([A-Za-z0-9_.-]+):\n", text))
    findings: list[Finding] = []
    for idx, match in enumerate(headers):
        job_name = match.group(1)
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
        for secret in sorted(_QUEUE_PRIVILEGED_SECRETS):
            if f"${secret}" in block or f"${{{secret}}}" in block:
                reasons.append(secret)
        if job_name in ("govern", "publish", "queue") and not reasons:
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


def _extra_isolated_jobs(root: Path) -> list[tuple[str, str, str, str]]:
    """Non-builtin isolated Tier 1 jobs: ``(workflow, job, module, environment)``."""
    from livery.workshop._triggers import emitted_triggers, queue_enabled

    builtin = {("ci.yml", "govern"), ("release.yml", "publish")}
    found: list[tuple[str, str, str, str]] = []
    seen: set[tuple[str, str]] = set(builtin)
    try:
        all_triggers = emitted_triggers(root)
    except Exception:
        all_triggers = ()
    for point in all_triggers:
        for job in point.jobs:
            if job.joins or not job.isolated:
                continue
            key = (point.workflow, job.name)
            if key in seen:
                continue
            seen.add(key)
            found.append((point.workflow, job.name, job.isolated, job.environment))
    if queue_enabled(root) and ("queue.yml", "queue") not in seen:
        found.append(
            ("queue.yml", "queue", "livery.extensions.queue._entry", "automation")
        )
    return found


def _check_workflows(root: Path) -> list[Finding]:
    """Verify generated workflows isolate Tier 1 jobs and never wire secrets to PRs."""
    from livery.forge import default_ci_host

    contract = load_contract(root / "workshop.toml")
    kind = str((contract.get("forge") or {}).get("kind", ""))
    ci = contract.get("ci") or {}
    host_override = str(ci.get("host") or "").strip()
    if not kind and not host_override:
        return []
    host_kind = host_override or default_ci_host(kind)
    envs = ci_environments(contract)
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
        govern = _gitlab_job_block(text, "govern")
        if govern and not _isolated_block_ok(govern, "livery.workshop._govern_entry"):
            findings.append(
                Finding(
                    "security: workflows",
                    "govern job in .gitlab-ci.yml is not isolated under python3 -I",
                    f"run `{prog} sync` to regenerate .gitlab-ci.yml",
                )
            )
        publish = _gitlab_job_block(text, "publish")
        if publish:
            if "git merge-base --is-ancestor" not in publish:
                findings.append(
                    Finding(
                        "security: workflows",
                        "publish job in .gitlab-ci.yml lacks ref ancestry check",
                        f"run `{prog} sync` to regenerate .gitlab-ci.yml",
                    )
                )
            if not _isolated_block_ok(publish, "livery.workshop._publish_entry"):
                findings.append(
                    Finding(
                        "security: workflows",
                        "publish job in .gitlab-ci.yml is not isolated under"
                        " python3 -I",
                        f"run `{prog} sync` to regenerate .gitlab-ci.yml",
                    )
                )
        for _wf, job_name, module, _job_env in _extra_isolated_jobs(root):
            block = _gitlab_job_block(text, job_name)
            if block and not _isolated_block_ok(block, module):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"{job_name} job in .gitlab-ci.yml is not isolated"
                        " under python3 -I",
                        f"run `{prog} sync` to regenerate .gitlab-ci.yml",
                    )
                )
        findings.extend(_check_gitlab_queue_branch_isolation(text))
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

    workflow_files = sorted(wf_dir.glob("*.yml"))
    for wf in workflow_files:
        text = wf.read_text("utf-8")
        if _RUNG_SECRET_RE.search(text):
            findings.append(
                Finding(
                    "security: workflows",
                    f"{wf.relative_to(root)} wires .repo.env keys via secrets.*",
                    f"run `{prog} sync` so .repo.env uses vars.*",
                )
            )
        findings.extend(_check_actions_queue_branch_isolation(root, wf, text))

    ci_path = wf_dir / "ci.yml"
    if ci_path.is_file():
        ci_text = ci_path.read_text("utf-8")
        for pr_job in _PR_JOBS:
            block = _actions_job_block(ci_text, pr_job)
            bad = sorted(
                {s for s in _SECRET_REF_RE.findall(block) if s != "GITHUB_TOKEN"}
            )
            if bad:
                findings.append(
                    Finding(
                        "security: workflows",
                        f"PR-reachable job {pr_job!r} in {ci_path.relative_to(root)}"
                        f" references secret(s): {', '.join(bad)}",
                        "remove secrets from PR-reachable jobs",
                    )
                )
        check_job = _actions_job_block(ci_text, "check")
        if check_job and "contents: write" in check_job:
            findings.append(
                Finding(
                    "security: workflows",
                    f"check job in {ci_path.relative_to(root)} requests"
                    " contents: write (fork PRs require read-only check legs)",
                    f"run `{prog} sync` to regenerate workflows",
                )
            )
        govern = _actions_job_block(ci_text, "govern")
        if govern:
            if (
                host_kind == "github-actions"
                and f"    environment: {envs['govern']}\n" not in govern
            ):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"govern job in {ci_path.relative_to(root)} does not"
                        f" declare environment: {envs['govern']}",
                        f"run `{prog} sync` to regenerate workflows",
                    )
                )
            if not _isolated_block_ok(govern, "livery.workshop._govern_entry"):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"govern job in {ci_path.relative_to(root)} is not"
                        " isolated under python3 -I",
                        f"run `{prog} sync` to regenerate workflows",
                    )
                )

    scheduled_path = wf_dir / "scheduled.yml"
    if scheduled_path.is_file() and host_kind == "github-actions":
        scheduled_text = scheduled_path.read_text("utf-8")
        scheduled_job = _actions_job_block(scheduled_text, "scheduled")
        if (
            scheduled_job
            and f"    environment: {envs['automation']}\n" not in scheduled_job
        ):
            findings.append(
                Finding(
                    "security: workflows",
                    f"scheduled job in {scheduled_path.relative_to(root)} does not"
                    f" declare environment: {envs['automation']}",
                    f"run `{prog} sync` to regenerate workflows",
                )
            )

    release_path = wf_dir / "release.yml"
    if release_path.is_file():
        rel_text = release_path.read_text("utf-8")
        build_job = _actions_job_block(rel_text, "build")
        if build_job:
            bad_build = sorted(
                {s for s in _SECRET_REF_RE.findall(build_job) if s != "GITHUB_TOKEN"}
            )
            if bad_build:
                findings.append(
                    Finding(
                        "security: workflows",
                        f"unprivileged build job in {release_path.relative_to(root)}"
                        f" references secret(s): {', '.join(bad_build)}",
                        "remove secrets from the unprivileged release build job",
                    )
                )
        publish = _actions_job_block(rel_text, "publish")
        if publish:
            if (
                host_kind == "github-actions"
                and f"    environment: {envs['publish']}\n" not in publish
            ):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"publish job in {release_path.relative_to(root)} does"
                        f" not declare environment: {envs['publish']}",
                        f"run `{prog} sync` to regenerate workflows",
                    )
                )
            if "git merge-base --is-ancestor" not in publish:
                findings.append(
                    Finding(
                        "security: workflows",
                        f"publish job in {release_path.relative_to(root)} lacks"
                        " inputs.ref ancestry verification",
                        f"run `{prog} sync` to regenerate workflows",
                    )
                )
            if not _isolated_block_ok(publish, "livery.workshop._publish_entry"):
                findings.append(
                    Finding(
                        "security: workflows",
                        f"publish job in {release_path.relative_to(root)} is"
                        " not isolated under python3 -I",
                        f"run `{prog} sync` to regenerate workflows",
                    )
                )

    for wf_name, job_name, module, job_env in _extra_isolated_jobs(root):
        wf_path = wf_dir / wf_name
        if not wf_path.is_file():
            continue
        block = _actions_job_block(wf_path.read_text("utf-8"), job_name)
        if not block:
            continue
        if host_kind == "github-actions" and job_env:
            resolved_env = envs.get(job_env, job_env)
            if f"    environment: {resolved_env}\n" not in block:
                findings.append(
                    Finding(
                        "security: workflows",
                        f"{job_name} job in {wf_path.relative_to(root)} does not"
                        f" declare environment: {resolved_env}",
                        f"run `{prog} sync` to regenerate workflows",
                    )
                )
        if not _isolated_block_ok(block, module):
            findings.append(
                Finding(
                    "security: workflows",
                    f"{job_name} job in {wf_path.relative_to(root)} is not"
                    " isolated under python3 -I",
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
    from livery.footman import Failed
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


def offline_security_findings(root: Path) -> list[Finding]:
    """Run all offline admin-secret isolation checks against *root*."""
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

    findings.extend(_check_identities(root))
    findings.extend(_check_codeowners(root))
    findings.extend(_check_workflows(root))
    return findings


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
        existing_envs = {env.name: env for env in repo.environments()}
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
            elif env_cfg.protected_branches_only and not info.protected_branches_only:
                findings.append(
                    Finding(
                        "security: environments",
                        f"GitHub environment {env_name!r} is not restricted to"
                        " protected branches",
                        f"run `{prog} workflow.configure` to lock {env_name!r}",
                    )
                )
            else:
                env_secrets = [s.name for s in repo.secret_names(environment=env_name)]
                listed = ", ".join(env_secrets) if env_secrets else "none"
                findings.append(
                    Finding(
                        f"security: environment {env_name}: protected branches"
                        f" only (secrets: {listed})"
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
        for secret in repo.secret_names():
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
        variables = repo.secret_names()
        privileged = _configured_privileged_secrets(root)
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
        findings.extend(live_security_findings(root, forge, repo))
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


@security.task(name="check")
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
