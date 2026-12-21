"""Isolated Tier 1 entry point for the CI-hosted merge queue.

Invoked as ``python3 -I -m livery.extensions.queue._entry`` inside an
isolated environment holding pinned ``livery-extensions-queue`` and its
runtime dependencies alone. Never runs ``setup.sh``, never imports
``tasks.py``, never folds ``.repo.env``, and never imports workspace
packages outside its static ``--with`` closure. Reads ``workshop.toml``
strictly as TOML data and advances the queue via ``queue_tick(repo)``
across GitHub, GitLab, and Gitea.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from livery import git
from livery.extensions.queue._engine import (
    QueueConfig,
    QueueEntry,
    QueueTickResult,
    is_computing_wait,
    parse_queue_config,
    queue_tick,
)
from livery.extensions.queue._post_merge import (
    check_uncut_releases,
    ensure_main_promoted_inline,
)
from livery.footman import Failed, fail
from livery.forge import (
    Forge,
    ForgeError,
    GiteaForge,
    GithubForge,
    GitlabForge,
    Repository,
)
from livery.workshop import (
    FollowTimedOut,
    Pending,
    configure_ci_git_push_token,
    connect_role_github_app,
    follow,
    forge_token,
    load_contract_unjudged,
)

#: Seconds between polls while the forge computes mergeability.
_COMPUTING_POLL_INTERVAL = 3.0

#: Maximum seconds one CI tick waits for transient mergeability computation.
_COMPUTING_POLL_TIMEOUT = 30.0

_REMOTE_RE = re.compile(
    r"(?:https?://[^/]+/|git@[^:]+:)(?P<owner>.+?)/(?P<name>[^/]+?)(?:\.git)?$"
)


def _read_raw_contract(root: Path) -> dict[str, object]:
    """Read *root*'s ``workshop.toml`` with active ``workshop-config`` unjudged."""
    path = root / "workshop.toml"
    if not path.is_file():
        fail(f"no workshop.toml at {path}")
    try:
        return load_contract_unjudged(path)
    except (Failed, OSError, UnicodeDecodeError) as error:
        fail(f"cannot read {path}: {error}")


def _split_slug(slug: str) -> tuple[str, str]:
    """Split ``owner/name`` (nested GitLab namespaces supported) into a pair."""
    cleaned = slug.strip().strip("/")
    if "/" not in cleaned:
        return "", ""
    owner, _, name = cleaned.rpartition("/")
    return owner.strip(), name.strip()


def _resolve_repo_coords(
    root: Path,
    contract_owner: str,
    environ: Mapping[str, str],
) -> tuple[str, str]:
    """Resolve ``(owner, name)`` from contract, ``origin`` remote, and CI env."""
    remote_owner = ""
    remote_name = ""
    try:
        url = git.remote_url(root)
    except git.GitError:
        url = ""
    if url:
        match = _REMOTE_RE.search(url)
        if match is not None:
            remote_owner = match.group("owner")
            remote_name = match.group("name")

    env_slug = environ.get("GITHUB_REPOSITORY") or environ.get("CI_PROJECT_PATH") or ""
    env_owner, env_name = _split_slug(env_slug)

    owner = contract_owner or remote_owner or env_owner
    name = remote_name or env_name
    if not owner or not name:
        fail(
            "cannot resolve repository owner/name from workshop.toml, origin remote,"
            " or CI environment (GITHUB_REPOSITORY / CI_PROJECT_PATH)"
        )
    return owner, name


def _resolve_forge_url(kind: str, contract_url: str, environ: Mapping[str, str]) -> str:
    """Resolve the forge server web URL for *kind* from contract and CI env."""
    if contract_url:
        return contract_url
    if kind == "gitea":
        return environ.get("GITEA_URL") or environ.get("GITHUB_SERVER_URL") or ""
    if kind == "gitlab":
        return environ.get("GITLAB_URL") or environ.get("CI_SERVER_URL") or ""
    return ""


def _connect_forge(kind: str, url: str, token: str | None) -> Forge:
    """Connect the configured forge backend for *kind*."""
    if kind == "github":
        return GithubForge.connect(url=url, token=token)
    if kind == "gitea":
        return GiteaForge.connect(url=url, token=token)
    if kind == "gitlab":
        return GitlabForge.connect(url=url, token=token)
    fail(f"unknown forge kind {kind!r}: use github, gitea, or gitlab")


def _isolated_context(
    root: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[Forge, Repository, QueueConfig]:
    """Build ``(forge, repo, config)`` for isolated execution at *root*."""
    env = os.environ if environ is None else environ
    data = _read_raw_contract(root)
    cfg = parse_queue_config(data)
    forge_table = data.get("forge")
    if not isinstance(forge_table, dict):
        fail("workshop.toml [forge] must carry kind and owner")
    kind = str(forge_table.get("kind") or "").strip()
    contract_owner = str(forge_table.get("owner") or "").strip()
    contract_url = str(forge_table.get("url") or "").strip()
    if not kind:
        fail("workshop.toml [forge] must carry kind and owner")
    url = _resolve_forge_url(kind, contract_url, env)
    owner, name = _resolve_repo_coords(root, contract_owner, env)
    app_forge, _app_var = connect_role_github_app(root, "automation", repo=name)
    if app_forge is not None:
        configure_ci_git_push_token(root, app_forge.token)
        return app_forge, app_forge.repository(owner, name), cfg
    token, _var = forge_token(kind, url)
    forge = _connect_forge(kind, url, token or None)
    return forge, forge.repository(owner, name), cfg


def _default_base_branch(forge: Forge, repo: Repository) -> str:
    """Query *repo*'s default branch, falling back to ``main``."""
    try:
        info = forge.get_repo(repo.owner, repo.name)
    except ForgeError:
        return "main"
    if info is not None and info.default_branch:
        return info.default_branch
    return "main"


def _print_result(result: QueueTickResult) -> None:
    """Print a concise status and action summary for CI logs."""
    if not result.actions:
        print("  queue empty")
        return
    for entry in result.actions:
        print(f"  PR #{entry.pr_number}: {entry.action} — {entry.detail}")
    if result.remaining:
        listed = ", ".join(f"#{n}" for n in result.remaining)
        print(f"  queue remaining: {listed}")


def run_queue_tick(
    root: Path,
    *,
    base_branch: str = "",
    environ: Mapping[str, str] | None = None,
    computing_interval: float = _COMPUTING_POLL_INTERVAL,
    computing_timeout: float = _COMPUTING_POLL_TIMEOUT,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> QueueTickResult:
    """Run one isolated merge queue tick against *root*'s forge.

    Briefly polls via [livery.workshop.follow][] when the forge reports a
    transient computing-mergeability state (for example GitHub's 2-5 second
    ``mergeable_state == "unknown"`` window right after a push or workflow
    completion) so a single CI trigger advances the queue instead of exiting
    idle.
    """
    forge, repo, cfg = _isolated_context(root, environ=environ)
    base = base_branch or _default_base_branch(forge, repo)
    for line in ensure_main_promoted_inline(root, base_branch=base):
        print(line)
    for line in check_uncut_releases(repo, root, base_branch=base):
        print(line)
    accumulated: list[QueueEntry] = []
    last_result = QueueTickResult()

    def _poll() -> QueueTickResult | Pending:
        nonlocal last_result
        tick = queue_tick(
            repo,
            label=cfg.label,
            urgent_label=cfg.urgent_label,
            required_context=cfg.required_context,
            base_branch=base,
            forge_kind=cfg.forge_kind,
            root=root,
            mode=cfg.mode,
            max_batch_size=cfg.max_batch_size,
            max_speculative=cfg.max_speculative,
            batch_window_seconds=cfg.batch_window_seconds,
            sleep=sleep,
            check_releases=False,
        )
        last_result = tick
        if tick.actions and is_computing_wait(tick.actions[-1]):
            accumulated.extend(tick.actions[:-1])
            waiting = tick.actions[-1]
            return Pending(
                f"  PR #{waiting.pr_number}: waiting — {waiting.detail}",
                key=f"computing:{waiting.pr_number}:{waiting.detail}",
            )
        accumulated.extend(tick.actions)
        return QueueTickResult(
            actions=tuple(accumulated),
            remaining=tick.remaining,
        )

    try:
        result = follow(
            repo,
            _poll,
            subject="merge queue",
            interval=computing_interval,
            timeout=computing_timeout,
            quiet=None,
            retried=(),
            clock=clock,
            sleep=sleep,
        )
    except FollowTimedOut:
        final_actions = tuple(accumulated) + (
            (last_result.actions[-1],) if last_result.actions else ()
        )
        result = QueueTickResult(
            actions=final_actions,
            remaining=last_result.remaining,
        )
    _print_result(result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python3 -I -m livery.extensions.queue._entry``."""
    parser = argparse.ArgumentParser(
        prog="livery.extensions.queue._entry",
        description=(
            "Advance the merge queue by one tick without entering the workspace."
        ),
    )
    parser.add_argument(
        "--root",
        default=".",
        help="workspace root directory (default: current directory)",
    )
    parser.add_argument(
        "--base-branch",
        default="",
        help="target base branch override (default: repository default branch)",
    )
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    try:
        run_queue_tick(Path(parsed.root).resolve(), base_branch=parsed.base_branch)
    except (Failed, ForgeError) as error:
        print(f"queue: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
