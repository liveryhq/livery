"""Tier-1 isolated post-landing, uncut-release, and security-backfill helpers.

Imports exclusively from the standard library, ``livery.git``,
``livery.footman``, ``livery.forge``, and ``livery.workshop`` — never from
sibling workspace extensions (``workflow``, ``coverage``, etc.) — so the
isolated ``queue`` job runs inside its pinned Tier-1 closure.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from livery import git
from livery.footman import Failed
from livery.forge import ForgeError, PullRequest, Repository, Run, Unsupported
from livery.workshop import (
    MANIFESTS_DIR,
    PROVED_FAMILY,
    SECURITY_SENSITIVE_LABEL,
    SECURITY_WARNING_MARKER,
    ProvedTree,
    apply_security_warning_banner,
    changelog_at,
    explain_privileged_diff,
    gate_pythons_unjudged,
    load_contract_unjudged,
    manifest_at,
    manifest_paths_in_commit,
    optional_runners,
    package_roots,
    platform_leg,
    promote_proved_tree_to_main,
    read_manifest,
    read_proved_tree,
    record_about,
    root_runners,
    runs_about,
    state_store,
    unjudged,
)

#: Maximum recent release runs probed per uncut-release check.
_RECENT_RELEASE_RUNS = 50

#: Workflow basenames that trigger release waves.
_RELEASE_WORKFLOWS: frozenset[str] = frozenset({"release.yml", "release.yaml"})

#: Events that can start a release wave (direct push on manifests or dispatch).
_RELEASE_WAVE_EVENTS: frozenset[str] = frozenset({"push", "workflow_dispatch"})

#: Workflows excluded from batch-tip missed-path dispatch.
_EXCLUDED_TIP_WORKFLOWS: frozenset[str] = frozenset(
    {"ci.yml", "ci.yaml", "queue.yml", "queue.yaml"}
)

#: Workflow directories scanned at batch tip ``M_K``.
_WORKFLOW_DIRS: tuple[str, ...] = (".github/workflows", ".gitea/workflows")


def _has_git_checkout(root: Path | None) -> bool:
    """Whether *root* points to a readable git checkout."""
    return root is not None and (root / ".git").exists()


def _has_origin_remote(root: Path) -> bool:
    """Whether *root* has a configured ``origin`` git remote."""
    try:
        return bool(git.remote_url(root))
    except git.GitError:
        return False


def _member_path(root: Path, directory: str) -> str:
    """Resolve a release manifest member directory to its root-relative path."""
    cleaned = directory.strip().replace("\\", "/").strip("/")
    roots = package_roots(root)
    if any(
        cleaned == pkg_root or cleaned.startswith(f"{pkg_root}/") for pkg_root in roots
    ):
        return cleaned
    return f"packages/{cleaned}"


def backfill_security_sensitive_prs(
    repo: Repository,
    root: Path | None,
    prs: Sequence[PullRequest],
    *,
    base_branch: str,
) -> list[str]:
    """Backfill ``security:sensitive`` label and warning banner on queued same-repo PRs.

    Runs only when *root* is a git checkout. Skips fork PRs and PRs that
    already carry both the ``security:sensitive`` label and the warning marker.
    Best-effort: git or forge errors never abort a queue tick.
    """
    if not _has_git_checkout(root) or not prs:
        return []
    assert root is not None
    candidates = [
        pr
        for pr in prs
        if not pr.is_fork
        and pr.state == "open"
        and not pr.merged
        and not (
            SECURITY_SENSITIVE_LABEL in pr.labels and SECURITY_WARNING_MARKER in pr.body
        )
    ]
    if not candidates:
        return []

    base_ref = ""
    for candidate_ref in (f"origin/{base_branch}", base_branch):
        with contextlib.suppress(git.GitError):
            base_ref = git.sha_of(root, candidate_ref)
        if base_ref:
            break
    if not base_ref and _has_origin_remote(root):
        with contextlib.suppress(git.GitError):
            git.run(root, "fetch", "--no-tags", "origin", base_branch)
        with contextlib.suppress(git.GitError):
            base_ref = git.sha_of(root, f"origin/{base_branch}")
    if not base_ref:
        return []

    lines: list[str] = []
    for pr in candidates:
        head_ref = ""
        if pr.head_sha:
            with contextlib.suppress(git.GitError):
                if git.sha_of(root, pr.head_sha):
                    head_ref = pr.head_sha
        if not head_ref and _has_origin_remote(root):
            for remote_ref in (repo.pr.head_ref(pr.number), pr.head_branch):
                if not remote_ref:
                    continue
                try:
                    git.run(root, "fetch", "--no-tags", "origin", remote_ref)
                    fetched = git.sha_of(root, "FETCH_HEAD")
                except git.GitError:
                    continue
                if fetched:
                    head_ref = fetched
                    break
        if not head_ref:
            continue
        try:
            reasons = explain_privileged_diff(root, base_ref, head_ref=head_ref)
        except (git.GitError, OSError, Failed):
            continue
        if not reasons:
            continue

        updated_parts: list[str] = []
        if SECURITY_SENSITIVE_LABEL not in pr.labels:
            try:
                repo.pr.add_labels(pr.number, (SECURITY_SENSITIVE_LABEL,))
            except (ForgeError, Unsupported):
                pass
            else:
                updated_parts.append(f"added {SECURITY_SENSITIVE_LABEL}")
        if SECURITY_WARNING_MARKER not in pr.body:
            new_body = apply_security_warning_banner(pr.body, reasons)
            if new_body != pr.body:
                try:
                    repo.pr.update_body(pr.number, new_body)
                except (ForgeError, Unsupported):
                    pass
                else:
                    updated_parts.append("prepended security warning")
        if updated_parts:
            lines.append(
                f"  security: backfilled PR #{pr.number} ({', '.join(updated_parts)})"
            )
    return lines


#: What `_recent_release_candidate_shas` answered for each clone's base commit.
_CANDIDATES: dict[tuple[Path, str], list[str]] = {}


def _recent_release_candidate_shas(root: Path, base_sha: str) -> list[str]:
    """Recent commits up to *base_sha* touching release manifests or ``Changelog-At``.

    A watching queue asks at every tick, and a commit's history stands, so
    the answer is kept until the base moves. One git could not complete is
    asked again.
    """
    known = _CANDIDATES.get((root, base_sha))
    if known is not None:
        return list(known)
    ordered: list[str] = []
    seen: set[str] = set()
    whole = True
    for args in (
        ("log", "-n", "25", "--format=%H", base_sha, "--", MANIFESTS_DIR),
        ("log", "-n", "25", "--grep=Changelog-At:", "--format=%H", base_sha),
    ):
        try:
            out = git.run(root, *args)
        except git.GitError:
            whole = False
            continue
        for raw in out.splitlines():
            sha = raw.strip()
            if sha and sha not in seen:
                seen.add(sha)
                ordered.append(sha)
    if whole:
        _CANDIDATES.clear()
        _CANDIDATES[root, base_sha] = list(ordered)
    return ordered


def _release_wave_runs(repo: Repository) -> tuple[Run, ...]:
    """Recent ``release.yml`` runs across both ``push`` and ``workflow_dispatch``."""
    try:
        runs = repo.checks.runs(workflow="release.yml", limit=_RECENT_RELEASE_RUNS)
    except (ForgeError, Unsupported):
        return ()
    return tuple(
        run
        for run in runs
        if run.workflow.rsplit("/", 1)[-1] in _RELEASE_WORKFLOWS
        and (not run.event or run.event in _RELEASE_WAVE_EVENTS)
    )


def check_uncut_releases(
    repo: Repository,
    root: Path | None,
    *,
    base_branch: str,
    fetch: bool = True,
) -> tuple[str, ...]:
    """Fast start-of-tick check for landed release squashes with uncut receipt tags.

    Compares recent release squashes (``Changelog-At`` + ``.release-manifests/*.json``)
    on ``origin/<base_branch>`` against local ``git tag -l`` after a lightweight
    fetch. Dispatches ``release.yml`` with ``inputs={"ref": squash_sha}`` only
    when there are zero ``queued``/``in_progress`` release runs AND zero prior
    failed ``release.yml`` runs for that squash (across both ``push`` and
    ``workflow_dispatch``, preserving the no-infinite-retry invariant).
    """
    if not _has_git_checkout(root):
        return ()
    assert root is not None

    if fetch and _has_origin_remote(root):
        with contextlib.suppress(git.GitError):
            git.run(root, "fetch", "--tags", "origin", base_branch)

    base_ref = ""
    for candidate in (f"origin/{base_branch}", base_branch, "HEAD"):
        with contextlib.suppress(git.GitError):
            base_ref = git.sha_of(root, candidate)
        if base_ref:
            break
    if not base_ref:
        return ()

    candidate_shas = _recent_release_candidate_shas(root, base_ref)
    if not candidate_shas:
        return ()

    try:
        cut_tags = set(git.tags(root))
    except git.GitError:
        return ()

    pending: list[tuple[str, list[str]]] = []
    seen_dirs: set[str] = set()
    for sha in candidate_shas:
        try:
            message = git.commit_message(root, sha)
        except git.GitError:
            continue
        if not changelog_at(message):
            continue
        text, _src = manifest_at(root, sha)
        pairs = read_manifest(text) if text else None
        if not pairs:
            continue
        uncut = [
            f"{_member_path(root, directory)}/v{version}"
            for directory, version in pairs
            if directory not in seen_dirs
            and f"{_member_path(root, directory)}/v{version}" not in cut_tags
        ]
        seen_dirs.update(directory for directory, _version in pairs)
        if uncut:
            pending.append((sha, uncut))

    if not pending:
        return ()

    pending.reverse()  # Oldest uncut release first.
    release_runs = _release_wave_runs(repo)
    live = [
        run
        for run in release_runs
        if run.status in ("queued", "in_progress") or run.status != "completed"
    ]
    if live:
        return (
            f"  release: wave run {live[0].id} already {live[0].status};"
            " skipping uncut-release dispatch",
        )

    lines: list[str] = []
    for squash_sha, uncut_tags in pending:
        about_ids: set[str] = set()
        with unjudged():
            try:
                caused, _why = runs_about(root, repo, squash_sha)
            except (ForgeError, Unsupported, git.GitError, OSError, Failed):
                caused = ()
        for item in caused:
            if not item.event or item.event in _RELEASE_WAVE_EVENTS:
                about_ids.add(item.run_id)
        failed = [
            run
            for run in release_runs
            if (str(run.id) in about_ids or run.head_sha == squash_sha)
            and run.status == "completed"
            and run.conclusion == "failure"
        ]
        if failed:
            newest_failed = max(failed, key=lambda run: run.id)
            lines.append(
                f"  release: prior wave run {newest_failed.id} failed at"
                f" {squash_sha[:12]}; not retrying automatically"
                f" (uncut: {', '.join(uncut_tags)})"
            )
            continue

        try:
            dispatched_id = repo.checks.dispatch(
                "release.yml", ref=base_branch, inputs={"ref": squash_sha}
            )
        except (ForgeError, Unsupported) as exc:
            lines.append(
                f"  release: failed to dispatch release.yml for"
                f" {squash_sha[:12]} ({exc})"
            )
            break
        if dispatched_id is not None:
            with unjudged(), contextlib.suppress(git.GitError, OSError, Failed):
                record_about(
                    root,
                    squash_sha,
                    str(dispatched_id),
                    event="workflow_dispatch",
                    ref=base_branch,
                )
        run_note = f" (run {dispatched_id})" if dispatched_id is not None else ""
        lines.append(
            f"  release: dispatched release.yml for uncut squash"
            f" {squash_sha[:12]}{run_note}: {', '.join(uncut_tags)}"
        )
        break
    return tuple(lines)


def _strip_yaml_comment(line: str) -> str:
    """Strip an unquoted ``# ...`` YAML comment from *line*."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif (
            ch == "#"
            and not in_single
            and not in_double
            and (idx == 0 or line[idx - 1].isspace())
        ):
            return line[:idx]
    return line


def _unquote_yaml_scalar(raw: str) -> str:
    """Strip whitespace and matching single/double quotes from a YAML scalar."""
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _parse_yaml_list_value(
    rest: str,
    lines: list[tuple[int, str]],
    start_idx: int,
    key_indent: int,
) -> tuple[list[str], int]:
    """Parse either an inline ``[a, b]`` list or indented ``- item`` block list."""
    cleaned = rest.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        inner = cleaned[1:-1].strip()
        if not inner:
            return [], start_idx
        items = [_unquote_yaml_scalar(part) for part in inner.split(",")]
        return [item for item in items if item], start_idx
    items = []
    idx = start_idx
    while idx < len(lines):
        indent, text = lines[idx]
        if indent < key_indent or (indent == key_indent and not text.startswith("-")):
            break
        if text.startswith("-"):
            val = _unquote_yaml_scalar(text[1:])
            if val:
                items.append(val)
        idx += 1
    return items, idx


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a GitHub/Gitea workflow path/branch glob into a regex."""
    out: list[str] = ["^"]
    idx = 0
    length = len(pattern)
    while idx < length:
        if pattern.startswith("**/", idx):
            out.append("(?:.*/)?")
            idx += 3
        elif pattern.startswith("/**", idx) and idx + 3 == length:
            out.append("/.*")
            idx += 3
        elif pattern.startswith("**", idx):
            out.append(".*")
            idx += 2
        elif pattern[idx] == "*":
            out.append("[^/]*")
            idx += 1
        elif pattern[idx] == "?":
            out.append("[^/]")
            idx += 1
        else:
            out.append(re.escape(pattern[idx]))
            idx += 1
    out.append("$")
    return re.compile("".join(out))


def matches_workflow_patterns(path: str, patterns: Sequence[str]) -> bool:
    """Whether *path* matches Actions ``paths`` / ``branches`` *patterns*."""
    cleaned = path.strip().lstrip("/")
    if not cleaned or not patterns:
        return False
    matched = False
    for raw in patterns:
        pat = raw.strip()
        if not pat:
            continue
        negated = pat.startswith("!")
        body = pat[1:] if negated else pat
        body = body.lstrip("/")
        if not body:
            continue
        if _glob_to_regex(body).match(cleaned):
            matched = not negated
    return matched


def parse_workflow_push_paths(
    yaml_text: str,
    *,
    base_branch: str = "main",
) -> tuple[str, ...]:
    """Extract ``on.push.paths`` globs targeting *base_branch* from workflow YAML.

    Pure stdlib indentation-based parser so Tier-1 isolated ``queue`` inspects
    committed workflow files without importing PyYAML or workspace extensions.
    Returns ``()`` when the workflow has no ``on.push.paths`` filter or when
    ``on.push.branches`` excludes *base_branch*.
    """
    cleaned_lines: list[tuple[int, str]] = []
    for raw in yaml_text.splitlines():
        stripped_comment = _strip_yaml_comment(raw).rstrip()
        if not stripped_comment.strip():
            continue
        indent = len(stripped_comment) - len(stripped_comment.lstrip(" "))
        cleaned_lines.append((indent, stripped_comment.lstrip(" ")))

    # Locate top-level `on:` (or `"on":` / `'on':`).
    on_idx = -1
    for idx, (indent, text) in enumerate(cleaned_lines):
        if indent == 0 and text in ("on:", '"on":', "'on':"):
            on_idx = idx
            break
    if on_idx < 0:
        return ()

    # Collect lines inside `on:` block.
    on_block: list[tuple[int, str]] = []
    for indent, text in cleaned_lines[on_idx + 1 :]:
        if indent == 0:
            break
        on_block.append((indent, text))
    if not on_block:
        return ()

    # Find `push:` child inside `on:`.
    push_idx = -1
    push_indent = -1
    on_child_indent = min(indent for indent, _ in on_block)
    for idx, (indent, text) in enumerate(on_block):
        if indent == on_child_indent and (text == "push:" or text.startswith("push: ")):
            push_idx = idx
            push_indent = indent
            break
    if push_idx < 0:
        return ()

    push_block: list[tuple[int, str]] = []
    for indent, text in on_block[push_idx + 1 :]:
        if indent <= push_indent:
            break
        push_block.append((indent, text))
    if not push_block:
        return ()

    branches: list[str] = []
    paths: list[str] = []
    idx = 0
    while idx < len(push_block):
        indent, text = push_block[idx]
        if text.startswith("branches:"):
            rest = text.removeprefix("branches:")
            parsed, next_idx = _parse_yaml_list_value(rest, push_block, idx + 1, indent)
            branches.extend(parsed)
            idx = next_idx
            continue
        if text.startswith("paths:"):
            rest = text.removeprefix("paths:")
            parsed, next_idx = _parse_yaml_list_value(rest, push_block, idx + 1, indent)
            paths.extend(parsed)
            idx = next_idx
            continue
        idx += 1

    if branches and not matches_workflow_patterns(base_branch, branches):
        return ()
    return tuple(dict.fromkeys(paths))


def _expected_main_legs_unjudged(
    root: Path,
    proved_tree: ProvedTree,
) -> tuple[str, ...]:
    """Compute expected promotion legs from ``workshop.toml`` and *proved_tree*."""
    contract_path = root / "workshop.toml"
    ci: dict[str, Any] = {}
    if contract_path.is_file():
        data = load_contract_unjudged(contract_path)
        raw_ci = data.get("ci")
        if isinstance(raw_ci, dict):
            ci = raw_ci
    runners = tuple(dict.fromkeys((*root_runners(ci), *optional_runners(ci))))
    pythons = gate_pythons_unjudged(root)
    legs: list[str] = []
    for runner in runners:
        for py in pythons:
            legs.append(f"test-{runner}-{py}")
            legs.append(f"check-{runner}-{py}")
    for leg in proved_tree.legs:
        if leg:
            legs.append(leg)
    return tuple(dict.fromkeys(legs))


def promote_main_proved_inline(
    root: Path,
    *,
    base_branch: str,
    tip_sha: str = "",
) -> tuple[ProvedTree | None, str]:
    """Fetch *base_branch* and promote its ``ProvedTree`` to ``main`` inline.

    Fail-open: returns ``(None, reason)`` if no ``ProvedTree`` exists or the
    state store is unreachable.
    """
    if _has_origin_remote(root):
        with contextlib.suppress(git.GitError):
            git.run(root, "fetch", "--no-tags", "origin", base_branch)

    tree_id = ""
    for candidate in (tip_sha, f"origin/{base_branch}", base_branch):
        if not candidate:
            continue
        try:
            resolved = git.run(root, "rev-parse", f"{candidate}:").strip()
        except git.GitError:
            continue
        if resolved:
            tree_id = resolved
            break
    if not tree_id:
        return None, f"could not resolve git tree id for {base_branch}"

    try:
        with unjudged():
            target_store = state_store(root)
            with git.remote_snapshot(target_store, fetch=("proved/trees",)):
                proved_tree, why = read_proved_tree(root, tree_id, store=target_store)
            if why:
                return None, f"could not read proved/trees for {tree_id[:12]}: {why}"
            if proved_tree is None:
                return None, f"no proved tree stamp for {tree_id[:12]}"
            expected_legs = _expected_main_legs_unjudged(root, proved_tree)
            ok, promo_why = promote_proved_tree_to_main(
                root,
                proved_tree,
                expected_legs=expected_legs,
                store=target_store,
            )
    except (git.GitError, OSError, Failed) as exc:
        return None, f"promotion failed ({exc})"

    if not ok:
        return proved_tree, f"promotion skipped ({promo_why})"
    return (
        proved_tree,
        f"promoted {proved_tree.branch} ({tree_id[:12]}) to main",
    )


def ensure_main_promoted_inline(
    root: Path | None,
    *,
    base_branch: str,
) -> tuple[str, ...]:
    """Self-heal missing ``proved/main/<leg>`` baseline refs at queue tick start.

    When *base_branch* carries a ``ProvedTree`` whose legs have not yet been
    promoted onto ``proved/main/*`` (for example across a workflow cutover or
    after a transient store push error), promotes that tree inline. Does no
    fetches or writes once ``proved/main/*`` already holds the tree's legs.
    """
    if not _has_git_checkout(root):
        return ()
    assert root is not None
    if _has_origin_remote(root):
        with contextlib.suppress(git.GitError):
            git.run(root, "fetch", "--no-tags", "origin", base_branch)

    tree_id = ""
    for candidate in (f"origin/{base_branch}", base_branch):
        try:
            resolved = git.run(root, "rev-parse", f"{candidate}:").strip()
        except git.GitError:
            continue
        if resolved:
            tree_id = resolved
            break
    if not tree_id:
        return ()

    try:
        with unjudged():
            target_store = state_store(root)
            with git.remote_snapshot(target_store, fetch=("proved/trees",)):
                proved_tree, why = read_proved_tree(root, tree_id, store=target_store)
            if (
                why
                or proved_tree is None
                or proved_tree.branch == "main"
                or not proved_tree.legs
            ):
                return ()
            proved_keys = PROVED_FAMILY.listed(target_store)
            if proved_keys is None:
                return ()
            main_slugs = {leg_s for base_s, leg_s in proved_keys if base_s == "main"}
            needed_slugs = {
                git.slug(platform_leg(leg)) for leg in proved_tree.legs if leg
            }
            if needed_slugs <= main_slugs:
                return ()
            expected_legs = _expected_main_legs_unjudged(root, proved_tree)
            ok, promo_why = promote_proved_tree_to_main(
                root,
                proved_tree,
                expected_legs=expected_legs,
                store=target_store,
            )
    except (git.GitError, OSError, Failed) as exc:
        return (f"  proved: baseline self-heal skipped ({exc})",)

    if not ok:
        return (f"  proved: baseline self-heal skipped ({promo_why})",)
    return (
        f"  proved: self-healed main baseline from {proved_tree.branch}"
        f" ({tree_id[:12]})",
    )


def _active_queue_run(environ: Mapping[str, str]) -> tuple[str, str]:
    """Return ``(run_id, event)`` for the currently executing queue CI job."""
    gh_id = environ.get("GITHUB_RUN_ID", "").strip()
    if gh_id:
        event = environ.get("GITHUB_EVENT_NAME", "").strip() or "workflow_run"
        return gh_id, event
    gl_id = environ.get("CI_PIPELINE_ID", "").strip()
    if gl_id:
        event = environ.get("CI_PIPELINE_SOURCE", "").strip() or "pipeline"
        return gl_id, event
    return "", ""


def record_landing_traces(
    root: Path,
    repo: Repository,
    *,
    base_branch: str,
    landed_shas: Sequence[str],
    proved_tree: ProvedTree | None = None,
    batch_branch: str = "",
    batch_tip_sha: str = "",
    batch_pushed: bool = False,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Record ``ABOUT`` links tying queue and batch verification runs to landed SHAs."""
    targets = tuple(dict.fromkeys(sha for sha in landed_shas if sha))
    if not targets:
        return ()

    env = os.environ if environ is None else environ
    queue_run_id, queue_event = _active_queue_run(env)

    batch_run_id = (
        proved_tree.run if (proved_tree is not None and proved_tree.run) else ""
    )
    batch_ref = (
        proved_tree.branch
        if (proved_tree is not None and proved_tree.branch)
        else (batch_branch or base_branch)
    )
    if not batch_run_id and batch_pushed and batch_tip_sha:
        try:
            runs = repo.checks.runs(head_sha=batch_tip_sha)
        except (ForgeError, Unsupported):
            runs = ()
        completed = [r for r in runs if r.status == "completed"]
        chosen = max(completed or list(runs), key=lambda r: r.id, default=None)
        if chosen is not None:
            batch_run_id = str(chosen.id)

    lines: list[str] = []
    with unjudged():
        for sha in targets:
            if queue_run_id:
                with contextlib.suppress(git.GitError, OSError, Failed):
                    refused = record_about(
                        root,
                        sha,
                        queue_run_id,
                        event=queue_event,
                        ref=base_branch,
                    )
                    if not refused:
                        lines.append(
                            f"  trace: linked queue run {queue_run_id} to {sha[:12]}"
                        )
            if batch_run_id and batch_run_id != queue_run_id:
                with contextlib.suppress(git.GitError, OSError, Failed):
                    refused = record_about(
                        root,
                        sha,
                        batch_run_id,
                        event="push",
                        ref=batch_ref,
                    )
                    if not refused:
                        lines.append(
                            f"  trace: linked batch run {batch_run_id} to {sha[:12]}"
                        )
    return tuple(lines)


def _committed_workflow_files(root: Path, ref: str) -> tuple[str, ...]:
    """List committed workflow YAML paths under ``.github``/``.gitea/workflows``."""
    found: list[str] = []
    for wf_dir in _WORKFLOW_DIRS:
        try:
            out = git.run(root, "ls-tree", "--name-only", ref, f"{wf_dir}/")
        except git.GitError:
            continue
        for raw in out.splitlines():
            path = raw.strip()
            if path and path.endswith((".yml", ".yaml")):
                found.append(path)
    return tuple(sorted(dict.fromkeys(found)))


def dispatch_missed_batch_workflows(
    repo: Repository,
    root: Path,
    *,
    base_branch: str,
    pre_batch_base: str,
    landed_shas: Sequence[str],
) -> tuple[tuple[str, int | None], ...]:
    """Dispatch path-filtered ``main`` workflows skipped by ``[skip ci]`` commits.

    Given a multi-PR batch ``M_1..M_K`` (``K > 1``) landed onto *pre_batch_base*,
    diffs ``<pre_batch_base>..M_{K-1}`` against ``M_{K-1}..M_K`` and scans the
    committed workflow files at ``M_K``. For every path-filtered workflow
    (excluding ``ci.yml`` and ``queue.yml``) matched by ``M_1..M_{K-1}``:

    - ``release.yml``: dispatches once per intermediate commit ``M_i`` that added
      or modified ``.release-manifests/*.json`` with ``inputs={"ref": M_i}``.
    - Any other workflow not already matched by ``M_K``: dispatches once at
      batch tip ``M_K`` on *base_branch*.

    Records ``ABOUT`` for every dispatched run whose ID is returned by the forge.
    """
    if len(landed_shas) < 2 or not pre_batch_base:
        return ()

    prev_tip = landed_shas[-2]
    tip_sha = landed_shas[-1]
    for sha in (pre_batch_base, prev_tip, tip_sha):
        try:
            if not git.sha_of(root, sha):
                return ()
        except git.GitError:
            return ()

    try:
        intermediate_files = git.changed_between(root, pre_batch_base, prev_tip, ("*",))
        tip_files = git.changed_between(root, prev_tip, tip_sha, ("*",))
    except git.GitError:
        return ()
    if not intermediate_files:
        return ()

    dispatched: list[tuple[str, int | None]] = []
    for wf_path in _committed_workflow_files(root, tip_sha):
        wf_name = wf_path.rsplit("/", 1)[-1]
        if wf_name in _EXCLUDED_TIP_WORKFLOWS:
            continue
        content = git.file_at(root, tip_sha, wf_path)
        if not content:
            continue
        patterns = parse_workflow_push_paths(content, base_branch=base_branch)
        if not patterns:
            continue
        matched_intermediate = any(
            matches_workflow_patterns(path, patterns) for path in intermediate_files
        )
        if not matched_intermediate:
            continue

        if wf_name in _RELEASE_WORKFLOWS:
            for member_sha in landed_shas[:-1]:
                if not manifest_paths_in_commit(root, member_sha):
                    continue
                try:
                    msg = git.commit_message(root, member_sha)
                except git.GitError:
                    continue
                if not changelog_at(msg):
                    continue
                try:
                    run_id = repo.checks.dispatch(
                        wf_name, ref=base_branch, inputs={"ref": member_sha}
                    )
                except (ForgeError, Unsupported):
                    continue
                dispatched.append((wf_name, run_id))
                if run_id is not None:
                    with (
                        unjudged(),
                        contextlib.suppress(git.GitError, OSError, Failed),
                    ):
                        record_about(
                            root,
                            member_sha,
                            str(run_id),
                            event="workflow_dispatch",
                            ref=base_branch,
                        )
            continue

        matched_tip = any(
            matches_workflow_patterns(path, patterns) for path in tip_files
        )
        if matched_tip:
            continue

        try:
            run_id = repo.checks.dispatch(wf_name, ref=base_branch)
        except (ForgeError, Unsupported):
            continue
        dispatched.append((wf_name, run_id))
        if run_id is not None:
            with unjudged(), contextlib.suppress(git.GitError, OSError, Failed):
                record_about(
                    root,
                    tip_sha,
                    str(run_id),
                    event="workflow_dispatch",
                    ref=base_branch,
                )
    return tuple(dispatched)


def post_land_housekeeping(
    repo: Repository,
    root: Path | None,
    *,
    base_branch: str,
    pre_batch_base: str = "",
    landed_shas: Sequence[str] = (),
    batch_branch: str = "",
    batch_tip_sha: str = "",
    batch_pushed: bool = False,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Run inline post-landing promotion, trace stitching, and batch-tip dispatch.

    Safe to call after landing either a single PR (``len(landed_shas) == 1``)
    or a multi-PR batch (``len(landed_shas) > 1``). Fail-open throughout: any
    state-store or forge error logs a clear line without failing the merge.
    """
    if not _has_git_checkout(root):
        return ()
    assert root is not None

    tip_sha = landed_shas[-1] if landed_shas else ""
    lines: list[str] = []

    proved_tree, promo_msg = promote_main_proved_inline(
        root, base_branch=base_branch, tip_sha=tip_sha
    )
    if promo_msg:
        lines.append(f"  proved: {promo_msg}")

    lines.extend(
        record_landing_traces(
            root,
            repo,
            base_branch=base_branch,
            landed_shas=landed_shas,
            proved_tree=proved_tree,
            batch_branch=batch_branch,
            batch_tip_sha=batch_tip_sha,
            batch_pushed=batch_pushed,
            environ=environ,
        )
    )

    if len(landed_shas) > 1 and pre_batch_base:
        dispatched = dispatch_missed_batch_workflows(
            repo,
            root,
            base_branch=base_branch,
            pre_batch_base=pre_batch_base,
            landed_shas=landed_shas,
        )
        for wf_name, run_id in dispatched:
            run_note = f" (run {run_id})" if run_id is not None else ""
            lines.append(
                f"  batch-tip: dispatched {wf_name} on {base_branch}{run_note}"
            )

    for line in lines:
        print(line)
    return tuple(lines)
