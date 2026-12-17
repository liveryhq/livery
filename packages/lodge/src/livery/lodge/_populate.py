"""Repository population, owner seeding, checkout setup, and workflow adaptation."""

from __future__ import annotations

import contextlib
import os
import secrets
import sys
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import livery.footman as footman
from livery import git
from livery.footman import fail
from livery.forge import Forge, ForgeError, RepoConfig, Unsupported
from livery.lodge._paths import (
    ADMIN_USER,
    Lodge,
    _write_private_text,
    host_qualifier,
)

#: Standard CI secrets configured on every populated lodge repository.
REPO_CI_SECRETS: tuple[str, ...] = (
    "FORGE_TOKEN",
    "FORGE_ADMIN_TOKEN",
    "UV_PUBLISH_TOKEN",
)


def is_url(source: str) -> bool:
    """Return True if *source* looks like a remote git URL rather than a local path."""
    cleaned = source.strip()
    return (
        cleaned.startswith(("http://", "https://", "ssh://", "git://", "git@"))
        or "://" in cleaned
    )


def infer_repo_name(source: str) -> str:
    """Derive a clean repository name from a local path or git URL."""
    cleaned = source.strip().rstrip("/")
    if is_url(cleaned):
        if cleaned.startswith("git@") and ":" in cleaned:
            tail = cleaned.split(":", 1)[1].rsplit("/", 1)[-1]
        else:
            tail = urlparse(cleaned).path.rstrip("/").rsplit("/", 1)[-1]
        name = tail.removesuffix(".git")
    else:
        name = Path(cleaned).resolve().name
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in name)
    safe = safe.strip("-")
    if not safe:
        fail(f"could not infer a repository name from {source!r}")
    return safe


def collect_declared_owners(root: Path) -> tuple[str, ...]:
    """Scan root and package ``workshop.toml`` files for ``[owners] users``."""
    found: list[str] = []
    seen: set[str] = set()
    candidates = [root / "workshop.toml"]
    packages_dir = root / "packages"
    if packages_dir.is_dir():
        candidates.extend(
            sorted(packages_dir.rglob("workshop.toml"), key=lambda p: p.as_posix())
        )
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text("utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        owners = data.get("owners")
        if not isinstance(owners, dict):
            continue
        users = owners.get("users")
        if not isinstance(users, list):
            continue
        for item in users:
            login = str(item).strip()
            if login and login not in seen:
                seen.add(login)
                found.append(login)
    return tuple(found)


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _uses_git_lfs(repo: Path, *, env: dict[str, str]) -> bool:
    """Return True if *repo* tracks any Git LFS filters in ``.gitattributes``."""
    checked = git.call(
        repo,
        "grep",
        "-q",
        "filter=lfs",
        "HEAD",
        "--",
        ".gitattributes",
        ":(glob)**/.gitattributes",
        env=env,
    )
    return checked.code == 0


def _push_lfs_objects(
    repo: Path,
    remote_url: str,
    *,
    lodge_name: str,
    env: dict[str, str],
    push_env: dict[str, str] | None = None,
    fetch_source: str | None = None,
) -> None:
    """Fetch (when mirroring) and push Git LFS objects when *repo* uses LFS."""
    if not _uses_git_lfs(repo, env=env):
        return
    if fetch_source is not None:
        fetched = git.call(repo, "lfs", "fetch", "--all", "origin", env=env)
        if fetched.code != 0:
            fail(
                f"lodge {lodge_name}: could not fetch Git LFS objects from"
                f" {fetch_source}:\n{fetched.stdout}{fetched.stderr}"
            )
    pushed = git.call(
        repo,
        "-c",
        "credential.helper=",
        "lfs",
        "push",
        "--all",
        remote_url,
        env=env if push_env is None else push_env,
    )
    if pushed.code != 0:
        fail(
            f"lodge {lodge_name}: could not push Git LFS objects:"
            f"\n{pushed.stdout}{pushed.stderr}"
        )


def _push_source_to_lodge(
    source: str,
    remote_url: str,
    *,
    lodge_name: str,
    token: str = "",
    username: str = ADMIN_USER,
) -> None:
    env = _git_env()
    push_env = git.auth_env(remote_url, token, username=username, base_env=env)
    if is_url(source):
        with tempfile.TemporaryDirectory(prefix="lodge-mirror-") as scratch:
            mirror = Path(scratch) / "mirror.git"
            cloned = git.call(
                Path(scratch),
                "clone",
                "--mirror",
                source,
                str(mirror),
                env=env,
            )
            if cloned.code != 0:
                fail(
                    f"lodge {lodge_name}: could not mirror {source}:"
                    f"\n{cloned.stdout}{cloned.stderr}"
                )
            _push_lfs_objects(
                mirror,
                remote_url,
                lodge_name=lodge_name,
                env=env,
                push_env=push_env,
                fetch_source=source,
            )
            # Push branches and tags explicitly instead of `git push --mirror`:
            # forge remotes expose read-only synthetic refs (refs/pull/*/head,
            # refs/merge-requests/*/head) that a destination forge rejects with
            # `hook declined`, and another forge's refs/workshop/* state should
            # not pollute a fresh lodge.
            for label, refspec in (
                ("branches", "refs/heads/*:refs/heads/*"),
                ("tags", "refs/tags/*:refs/tags/*"),
            ):
                pushed = git.call(
                    mirror,
                    "-c",
                    "credential.helper=",
                    "push",
                    "--force",
                    remote_url,
                    refspec,
                    env=push_env,
                )
                if pushed.code != 0:
                    fail(
                        f"lodge {lodge_name}: could not push {label} from mirror:"
                        f"\n{pushed.stdout}{pushed.stderr}"
                    )
        return

    src_path = Path(source).expanduser().resolve()
    if not src_path.is_dir():
        fail(f"source path does not exist: {src_path}")
    if not (src_path / ".git").exists():
        fail(f"source path is not a git repository: {src_path}")
    _push_lfs_objects(
        src_path,
        remote_url,
        lodge_name=lodge_name,
        env=env,
        push_env=push_env,
    )
    branches = git.call(
        src_path,
        "-c",
        "credential.helper=",
        "push",
        "--force",
        remote_url,
        "refs/heads/*:refs/heads/*",
        env=push_env,
    )
    if branches.code != 0:
        fail(
            f"lodge {lodge_name}: could not push branches from {src_path}:"
            f"\n{branches.stdout}{branches.stderr}"
        )
    tags = git.call(
        src_path,
        "-c",
        "credential.helper=",
        "push",
        "--force",
        remote_url,
        "refs/tags/*:refs/tags/*",
        env=push_env,
    )
    if tags.code != 0:
        fail(
            f"lodge {lodge_name}: could not push tags from {src_path}:"
            f"\n{tags.stdout}{tags.stderr}"
        )


def _write_checkout_env(checkout: Path, target: Lodge) -> Path:
    """Write host-qualified tokens into ``<checkout>/.repo.env.local`` (``0o600``)."""
    qual = host_qualifier(target.url)
    path = checkout / ".repo.env.local"
    lines = [
        f"# Host-qualified credentials for lodge {target.name!r} ({target.url}).\n",
        f"FORGE_TOKEN__{qual}={target.token}\n",
        f"FORGE_ADMIN_TOKEN__{qual}={target.token}\n",
    ]
    _write_private_text(path, "".join(lines))
    return path


def _configure_credential_helper(checkout: Path, target: Lodge) -> None:
    """Point repo-local git credential config at ``livery.lodge._credential``."""
    base = target.url.rstrip("/")
    helper = f'!"{sys.executable}" -m livery.lodge._credential {target.name}'
    git.config_set(checkout, f"credential.{base}.helper", helper)


def _default_sync_checkout(checkout: Path, *, offline: bool = False) -> None:
    """Run ``fm --no-input -C=<checkout> sync`` inside the lodge checkout."""
    cmd = [footman.prog(), "--no-input", f"-C={checkout}", "sync"]
    if offline:
        cmd.append("--offline")
    result = footman.run(cmd, nofail=True, timeout=600.0)
    if result.code != 0 and offline:
        result = footman.run(
            [footman.prog(), "--no-input", f"-C={checkout}", "sync"],
            nofail=True,
            timeout=600.0,
        )
    if result.code != 0:
        fail(
            f"workflow sync in lodge checkout {checkout} exited {result.code}:"
            f"\n{result.stdout}{result.stderr}"
        )


def _default_configure_checkout(checkout: Path) -> None:
    """Best-effort ``fm --no-input -C=<checkout> workflow.configure``."""
    if not (checkout / "workshop.toml").is_file():
        return
    footman.run(
        [footman.prog(), "--no-input", f"-C={checkout}", "workflow.configure"],
        nofail=True,
        timeout=120.0,
    )


#: Testable seam replacing ``fm -C=<checkout> sync`` in unit tests.
SYNC_CHECKOUT: Callable[..., None] = _default_sync_checkout

#: Testable seam replacing ``fm -C=<checkout> workflow.configure`` in unit tests.
CONFIGURE_CHECKOUT: Callable[[Path], None] = _default_configure_checkout


def _cancel_active_runs(repo: object) -> None:
    """Cancel queued/running pre-adaptation CI runs from the initial raw push."""
    checks = getattr(repo, "checks", None)
    if checks is None:
        return
    with contextlib.suppress(Unsupported, ForgeError):
        for run in checks.runs():
            if run.status in ("queued", "in_progress"):
                with contextlib.suppress(Unsupported, ForgeError):
                    checks.cancel_run(run.id, force=True)


def populate_repository(
    target: Lodge,
    forge: Forge,
    source: str,
    *,
    into: Path,
    repo_name: str = "",
    offline: bool = False,
    push_remote: bool = True,
) -> Path:
    """Populate *source* into *target*, seed owners/secrets, clone *into*, and sync.

    Returns the resolved checkout directory path.
    """
    if not is_url(source):
        src_path = Path(source).expanduser().resolve()
        if not src_path.is_dir():
            fail(f"source path does not exist: {src_path}")
        if not (src_path / ".git").exists():
            fail(f"source path is not a git repository: {src_path}")

    name = repo_name or infer_repo_name(source)
    owner = target.org
    into_dir = into.expanduser().resolve()
    if (
        into_dir.exists()
        and any(into_dir.iterdir())
        and not (into_dir / ".git").exists()
    ):
        fail(
            f"checkout destination {into_dir} already exists and is not empty;"
            " pass --into=<dir> or remove it first"
        )

    try:
        existing = forge.get_repo(owner, name)
        repo = (
            forge.repository(owner, name)
            if existing is not None
            else forge.create_repo(
                owner,
                name,
                private=True,
                description=f"Lodge {target.name} repository",
            )
        )
    except ForgeError as error:
        fail(f"lodge {target.name}: could not ensure {owner}/{name}: {error}")

    clean_url = f"{target.url.rstrip('/')}/{owner}/{name}.git"
    if push_remote:
        _push_source_to_lodge(
            source,
            clean_url,
            lodge_name=target.name,
            token=target.token,
            username=ADMIN_USER,
        )
        _cancel_active_runs(repo)

    # Configure CI secrets on the lodge repository (best-effort where supported).
    if target.token and forge.supports("ci_secrets"):
        with contextlib.suppress(Unsupported, ForgeError):
            repo.configure(
                RepoConfig(secrets=dict.fromkeys(REPO_CI_SECRETS, target.token))
            )

    # Clone or reuse local checkout (matching source's checked-out branch if local).
    source_branch = ""
    if not is_url(source):
        with contextlib.suppress(git.GitError):
            source_branch = git.current_branch(Path(source).expanduser().resolve())
    branch_args = ("-b", source_branch) if source_branch else ()
    env = _git_env()
    auth_git_env = git.auth_env(
        clean_url, target.token, username=ADMIN_USER, base_env=env
    )
    if not (into_dir / ".git").exists():
        into_dir.parent.mkdir(parents=True, exist_ok=True)
        if push_remote:
            cloned = git.call(
                into_dir.parent,
                "-c",
                "credential.helper=",
                "clone",
                *branch_args,
                clean_url,
                str(into_dir),
                env=auth_git_env,
            )
            if cloned.code != 0 and branch_args:
                cloned = git.call(
                    into_dir.parent,
                    "-c",
                    "credential.helper=",
                    "clone",
                    clean_url,
                    str(into_dir),
                    env=auth_git_env,
                )
            if cloned.code != 0:
                fail(
                    f"lodge {target.name}: could not clone {clean_url}:"
                    f"\n{cloned.stdout}{cloned.stderr}"
                )
            git.set_remote_url(into_dir, "origin", clean_url)
        else:
            # Offline/test mode when push_remote=False: clone local source directly.
            cloned = git.call(
                into_dir.parent,
                "clone",
                *branch_args,
                str(Path(source).expanduser().resolve()),
                str(into_dir),
                env=env,
            )
            if cloned.code != 0:
                fail(
                    f"lodge {target.name}: could not clone {source}:"
                    f"\n{cloned.stdout}{cloned.stderr}"
                )
            git.set_remote_url(into_dir, "origin", clean_url)

    _configure_credential_helper(into_dir, target)
    _write_checkout_env(into_dir, target)

    # Seed every owner declared across root and package contracts as org members.
    for login in collect_declared_owners(into_dir):
        if login == ADMIN_USER:
            continue
        if forge.supports("admin_users"):
            with contextlib.suppress(Unsupported, ForgeError):
                forge.admin.ensure_user(
                    login,
                    f"{login}@livery.local",
                    secrets.token_urlsafe(16),
                )
            with contextlib.suppress(Unsupported, ForgeError):
                forge.admin.ensure_org_member(owner, login)

    target.write_meta({"repo": f"{owner}/{name}", "checkout": str(into_dir)})

    # Adapt generated CI workflows for this lodge (leaving workshop.toml untouched).
    if (into_dir / "workshop.toml").is_file():
        SYNC_CHECKOUT(into_dir, offline=offline)
        dirty = [
            path for path in git.dirty_paths(into_dir) if path != ".repo.env.local"
        ]
        if dirty:
            for path in dirty:
                git.add(into_dir, path)
            bot_env = {
                **env,
                "GIT_AUTHOR_NAME": "livery-lodge",
                "GIT_AUTHOR_EMAIL": "lodge@livery.local",
                "GIT_COMMITTER_NAME": "livery-lodge",
                "GIT_COMMITTER_EMAIL": "lodge@livery.local",
            }
            committed = git.call(
                into_dir,
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                f"chore(lodge): sync workflows for lodge {target.name}",
                env=bot_env,
            )
            if committed.code != 0 and "nothing to commit" not in (
                committed.stdout + committed.stderr
            ):
                fail(
                    f"lodge {target.name}: adaptation commit failed:"
                    f"\n{committed.stdout}{committed.stderr}"
                )
            if push_remote:
                pushed = git.call(
                    into_dir,
                    "-c",
                    "credential.helper=",
                    "push",
                    clean_url,
                    "HEAD",
                    env=auth_git_env,
                )
                if pushed.code != 0:
                    fail(
                        f"lodge {target.name}: could not push adaptation commit:"
                        f"\n{pushed.stdout}{pushed.stderr}"
                    )
                with contextlib.suppress(git.GitError):
                    active_branch = git.current_branch(into_dir)
                    if active_branch:
                        git.call(
                            into_dir,
                            "update-ref",
                            f"refs/remotes/origin/{active_branch}",
                            "HEAD",
                            env=env,
                        )
        if push_remote:
            CONFIGURE_CHECKOUT(into_dir)
            _cancel_active_runs(repo)

    return into_dir
