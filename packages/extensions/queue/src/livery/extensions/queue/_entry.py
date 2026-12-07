"""Isolated Tier 1 entry point for the CI-hosted serial merge queue.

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
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path

from livery import git
from livery.extensions.queue._engine import (
    QueueConfig,
    QueueTickResult,
    parse_queue_config,
    queue_tick,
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
from livery.workshop import forge_token

_REMOTE_RE = re.compile(
    r"(?:https?://[^/]+/|git@[^:]+:)(?P<owner>.+?)/(?P<name>[^/]+?)(?:\.git)?$"
)


def _read_raw_contract(root: Path) -> dict[str, object]:
    """Read *root*'s ``workshop.toml`` strictly as TOML data without judging."""
    path = root / "workshop.toml"
    if not path.is_file():
        fail(f"no workshop.toml at {path}")
    try:
        data = tomllib.loads(path.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        fail(f"cannot read {path}: {error}")
    return data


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
) -> QueueTickResult:
    """Run one isolated serial merge queue tick against *root*'s forge."""
    forge, repo, cfg = _isolated_context(root, environ=environ)
    base = base_branch or _default_base_branch(forge, repo)
    result = queue_tick(
        repo,
        label=cfg.label,
        required_context=cfg.required_context,
        base_branch=base,
        forge_kind=cfg.forge_kind,
    )
    _print_result(result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python3 -I -m livery.extensions.queue._entry``."""
    parser = argparse.ArgumentParser(
        prog="livery.extensions.queue._entry",
        description=(
            "Advance the serial merge queue by one tick without entering the workspace."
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
