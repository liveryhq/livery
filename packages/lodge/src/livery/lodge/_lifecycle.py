"""High-level lodge lifecycle operations: up, create, config, ls, down, rm, restart."""

from __future__ import annotations

import sys
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import TextIO
from urllib.parse import urlparse

import livery.footman as footman
from livery.footman import fail
from livery.lodge._paths import (
    ADMIN_USER,
    CACHE_MODES,
    DEFAULT_LODGE,
    FORGES,
    MODES,
    Lodge,
    host_qualifier,
    lodge,
    resolve_lodge_name,
    web_login,
    workshop_config_cache_dir,
)
from livery.lodge._proc import (
    ALIVE,
    format_stayed,
    hand_back_command,
    pid_files,
    purge_cache,
    read_pid,
    removal_blocker,
    remove_tree,
)

#: Valid ``--service`` values for ``fm lodge.logs``.
LOG_SERVICES: tuple[str, ...] = ("all", "forge", "runner", "preview")

#: Testable seam replacing ``webbrowser.open`` in unit tests.
OPEN_BROWSER: Callable[[str], bool] = webbrowser.open


def _missing_lodge(name: str) -> str:
    return f"{name}: no such lodge; `{footman.prog()} lodge.ls` lists existing lodges"


def _has_compose(target: Lodge) -> bool:
    return (target.directory / "compose.yaml").is_file()


def _validate_up_options(
    name: str,
    *,
    forge: str,
    mode: str,
    cache: str = "persistent",
) -> Lodge:
    if mode not in MODES:
        fail(f"--mode={mode!r} is not one of {', '.join(MODES)}")
    if forge not in FORGES:
        fail(f"--forge={forge!r} is not one of {', '.join(FORGES)}")
    if cache not in CACHE_MODES:
        fail(f"--cache={cache!r} is not one of {', '.join(CACHE_MODES)}")
    if mode == "host" and forge == "gitlab":
        fail("host mode supports gitea only; gitlab requires --mode=docker")
    target = lodge(name)
    if target.mode and target.mode != mode:
        fail(
            f"{name} already exists in {target.mode} mode;"
            f" `{footman.prog()} lodge.rm {name}` first, or pick another name"
        )
    if target.forge_kind and target.forge_kind != forge:
        fail(
            f"{name} already exists with forge {target.forge_kind};"
            f" `{footman.prog()} lodge.rm {name}` first, or pick another name"
        )
    if target.mode and target.cache_mode != cache:
        fail(
            f"{name} already exists with cache {target.cache_mode};"
            f" `{footman.prog()} lodge.rm {name}` first, or pick another name"
        )
    return target


def up(
    name: str = DEFAULT_LODGE,
    *,
    forge: str = "gitea",
    mode: str = "host",
    runners: str = "host",
    cache: str = "persistent",
    port: int = 0,
    with_docker: bool = False,
    offline: bool = False,
    push_config: bool = True,
    seed_config: bool = True,
    open_browser: bool = False,
    require_signin_view: bool = True,
) -> Lodge:
    """Bring lodge *name* up idempotently; re-running recovers partial failures."""
    from livery.lodge._runners import parse_runners

    target = _validate_up_options(name, forge=forge, mode=mode, cache=cache)
    specs = parse_runners(runners, default_cache=cache)
    if mode == "docker":
        from livery.lodge._docker import up_docker

        up_docker(
            target,
            forge_kind=forge,
            specs=specs,
            port=port,
            cache=cache,
            with_docker=with_docker,
            offline=offline,
            push_config=push_config,
            seed_config=seed_config,
            require_signin_view=require_signin_view,
        )
    else:
        from livery.lodge._host import up_host

        up_host(
            target,
            specs,
            port=port,
            cache=cache,
            with_docker=with_docker,
            offline=offline,
            push_config=push_config,
            seed_config=seed_config,
            require_signin_view=require_signin_view,
        )
    user, password = web_login(target)
    if target.web_url:
        print(f"  {target.name}: web {target.web_url} (login: {user} / {password})")
    if target.preview_url:
        print(f"  {target.name}: preview {target.preview_url}")
    if open_browser and target.web_url:
        OPEN_BROWSER(target.web_url)
    return target


def create(
    source: str,
    *,
    name: str = "",
    into: str = "",
    forge: str = "gitea",
    mode: str = "host",
    runners: str = "host",
    cache: str = "persistent",
    port: int = 0,
    with_docker: bool = False,
    offline: bool = False,
    push_remote: bool = True,
    open_browser: bool = False,
) -> Path:
    """Bring up a lodge, populate *source*, seed owners/secrets, clone, and sync."""
    from livery.lodge._populate import infer_repo_name, is_url, populate_repository
    from livery.lodge._runners import parse_runners

    inferred = infer_repo_name(source)
    lodge_name = name or inferred
    target = _validate_up_options(lodge_name, forge=forge, mode=mode, cache=cache)
    specs = parse_runners(runners, default_cache=cache)
    if not is_url(source):
        src_path = Path(source).expanduser().resolve()
        if not src_path.is_dir():
            fail(f"source path does not exist: {src_path}")
        if not (src_path / ".git").exists():
            fail(f"source path is not a git repository: {src_path}")
    if mode == "docker":
        from livery.lodge._docker import up_docker

        forge_client = up_docker(
            target,
            forge_kind=forge,
            specs=specs,
            port=port,
            cache=cache,
            with_docker=with_docker,
            offline=offline,
            push_config=push_remote,
        )
    else:
        from livery.lodge._host import up_host

        forge_client = up_host(
            target,
            specs,
            port=port,
            cache=cache,
            with_docker=with_docker,
            offline=offline,
            push_config=push_remote,
        )
    into_path = Path(into) if into else Path.cwd() / lodge_name
    checkout = populate_repository(
        target,
        forge_client,
        source,
        into=into_path,
        repo_name=inferred,
        offline=offline,
        push_remote=push_remote,
    )
    user, password = web_login(target)
    print(f"  {lodge_name}: ready at {checkout}")
    if target.web_url:
        print(f"  {lodge_name}: web {target.web_url} (login: {user} / {password})")
    if target.preview_url:
        print(f"  {lodge_name}: preview {target.preview_url}")
    if open_browser and target.web_url:
        OPEN_BROWSER(target.web_url)
    return checkout


def config_text(name: str = "") -> str:
    """Return the active ``workshop-config/config.toml`` text for lodge *name*."""
    from livery.lodge._config import CONFIG_FILE

    resolved = resolve_lodge_name(name)
    target = lodge(resolved)
    if not target.exists:
        fail(_missing_lodge(resolved))
    qual = host_qualifier(target.url)
    cached = workshop_config_cache_dir(qual, target.org) / CONFIG_FILE
    if not cached.is_file():
        fail(
            f"{resolved}: cached workshop-config not found at {cached};"
            f" run `{footman.prog()} lodge.up --name={resolved}`"
        )
    return cached.read_text("utf-8")


def down(name: str = "") -> list[str]:
    """Stop *name*'s processes and containers while preserving state and checkout."""
    resolved = resolve_lodge_name(name)
    target = lodge(resolved)
    if not target.exists:
        fail(_missing_lodge(resolved))
    if target.mode == "docker":
        from livery.lodge._docker import down_docker

        return down_docker(target)
    from livery.lodge._host import down_host

    lines = down_host(target)
    if _has_compose(target):
        from livery.lodge._docker import down_docker

        lines.extend(down_docker(target))
    return lines


def _check_checkout_clean(target: Lodge) -> None:
    checkout = target.checkout
    if checkout is None or not (checkout / ".git").exists():
        return
    from livery import git

    dirty = [path for path in git.dirty_paths(checkout) if path != ".repo.env.local"]
    if dirty:
        sample = ", ".join(dirty[:3])
        extra = f" (+{len(dirty) - 3} more)" if len(dirty) > 3 else ""
        fail(
            f"{target.name}: checkout {checkout} has uncommitted changes"
            f" ({sample}{extra}); commit/stash them or re-run with --force"
        )
    try:
        ahead = git.unpushed(checkout)
    except git.GitError:
        ahead = []
    if ahead:
        fail(
            f"{target.name}: checkout {checkout} has {len(ahead)} unpushed commit(s);"
            " push them or re-run with --force"
        )


def remove(
    name: str = "",
    *,
    force: bool = False,
    purge_caches: bool = False,
) -> list[str]:
    """Stop lodge *name* and delete its state and cached ``workshop-config``."""
    resolved = resolve_lodge_name(name)
    target = lodge(resolved)
    lines: list[str] = []
    if not target.directory.is_dir():
        lines.append(f"  {resolved}: no such lodge")
    else:
        if not force:
            _check_checkout_clean(target)
        blocker = removal_blocker(target.directory)
        if blocker:
            fail(
                f"{resolved}: {blocker}, so nothing was stopped or removed."
                " Make it this user's, then remove it again:"
                f" {hand_back_command(target.directory)}"
            )
        url = target.url
        org = target.org
        if target.mode == "docker":
            from livery.lodge._docker import remove_docker_resources

            lines.extend(remove_docker_resources(target))
        else:
            from livery.lodge._host import down_host

            lines.extend(down_host(target))
            if _has_compose(target):
                from livery.lodge._docker import remove_docker_resources

                lines.extend(remove_docker_resources(target))
        if url:
            wc_dir = workshop_config_cache_dir(host_qualifier(url), org)
            if wc_dir.is_dir():
                remove_tree(wc_dir)
                # Prune empty parent owner/qualifier directories cleanly.
                for parent in (wc_dir.parent, wc_dir.parent.parent):
                    try:
                        parent.rmdir()
                    except OSError:
                        break
        stayed = remove_tree(target.directory)
        if stayed:
            fail(
                f"{resolved}: {target.directory} is not removed whole;"
                f" {format_stayed(stayed)}. The processes are stopped and"
                " everything else is removed. Make what stayed this user's,"
                f" then remove it again: {hand_back_command(target.directory)}"
            )
        lines.append(f"  {resolved}: removed {target.directory}")
    if purge_caches:
        lines.extend(purge_cache())
    return lines


def restart(
    name: str = "",
    *,
    runner: int | None = None,
    offline: bool = False,
) -> list[str]:
    """Restart runner(s) of lodge *name* without restarting the forge."""
    resolved = resolve_lodge_name(name)
    target = lodge(resolved)
    if not target.exists:
        fail(_missing_lodge(resolved))
    if target.mode == "docker" or _has_compose(target):
        from livery.lodge._docker import restart_runners_docker

        return restart_runners_docker(target, runner=runner, offline=offline)
    from livery.lodge._host import restart_runners_host

    return restart_runners_host(target, runner=runner, offline=offline)


def open_lodge(
    name: str = "",
    *,
    open_browser: bool = True,
    preview: bool = False,
) -> tuple[str, str, str]:
    """Return ``(url, username, password)`` for *name* and open its UI."""
    resolved = resolve_lodge_name(name)
    target = lodge(resolved)
    if not target.exists:
        fail(_missing_lodge(resolved))
    url = target.preview_url if preview else target.web_url
    if not url:
        kind_label = "preview URL" if preview else "web URL"
        fail(
            f"{resolved}: no {kind_label} recorded yet;"
            f" run `{footman.prog()} lodge.up --name={resolved}`"
        )
    user, password = web_login(target)
    if open_browser:
        OPEN_BROWSER(url)
    return url, user, password


def _host_log_files(target: Lodge, service: str) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    if service in ("all", "forge"):
        gitea_log = target.gitea_dir / "gitea.log"
        if gitea_log.is_file():
            found.append(("forge", gitea_log))
    if service in ("all", "preview") and target.preview_log_file.is_file():
        found.append(("preview", target.preview_log_file))
    if service in ("all", "runner") and target.runners_dir.is_dir():
        for child in sorted(target.runners_dir.iterdir()):
            runner_log = child / "runner.log"
            if runner_log.is_file():
                found.append((f"runner-{child.name}", runner_log))
    return found


def lodge_logs(
    name: str = "",
    *,
    service: str = "all",
    lines: int = 50,
    follow: bool = False,
) -> list[str]:
    """Collect (or stream when *follow* is True) logs for lodge *name*."""
    if service not in LOG_SERVICES:
        fail(f"--service={service!r} is not one of {', '.join(LOG_SERVICES)}")
    if lines < 0:
        fail(f"--lines must be non-negative, got {lines}")
    resolved = resolve_lodge_name(name)
    target = lodge(resolved)
    if not target.exists:
        fail(_missing_lodge(resolved))
    output: list[str] = []
    if (target.mode == "docker" or _has_compose(target)) and service != "preview":
        from livery.lodge._docker import docker_logs

        output.extend(docker_logs(target, service=service, lines=lines, follow=follow))
    host_files = _host_log_files(target, service)
    multi = len(host_files) > 1 or bool(output)
    positions: dict[Path, int] = {}
    for label, path in host_files:
        raw = path.read_text("utf-8", errors="replace")
        positions[path] = len(raw.encode("utf-8"))
        tail = raw.splitlines()[-lines:] if lines else []
        if multi and tail:
            output.append(f"==> {label} ({path}) <==")
        output.extend(tail)
    if follow and host_files:
        for line in output:
            print(line)
        try:
            while True:
                time.sleep(0.3)
                for label, path in host_files:
                    try:
                        data = path.read_bytes()
                    except OSError:
                        continue
                    prev = positions.get(path, 0)
                    if len(data) < prev:
                        prev = 0
                    if len(data) > prev:
                        chunk = data[prev:].decode("utf-8", errors="replace")
                        positions[path] = len(data)
                        for entry in chunk.splitlines():
                            print(f"[{label}] {entry}" if multi else entry)
        except KeyboardInterrupt:
            pass
        return []
    return output


def describe(target: Lodge) -> str:
    """Format one summary line for ``fm lodge.ls``."""
    labels = ",".join(target.runner_labels)
    checkout = f", checkout {target.checkout}" if target.checkout else ""
    runners_part = f", runners {labels}" if labels else ""
    preview_part = f", preview {target.preview_url}" if target.preview_url else ""
    if target.mode == "docker":
        from livery.lodge._docker import docker_running_summary

        status = docker_running_summary(target)
    else:
        files = pid_files(target)
        running = sum(1 for item in files if ALIVE(read_pid(item)))
        status = f"{running}/{len(files)} process(es) running"
    return (
        f"  {target.name}: {target.mode}/{target.forge_kind}, {target.url},"
        f" {status}{preview_part}{runners_part}{checkout}"
    )


def credential_helper(
    name: str,
    action: str = "get",
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    """Git credential helper reading *name*'s private ``0o600`` ``env`` token file."""
    if action != "get":
        return
    stream_in = sys.stdin if stdin is None else stdin
    stream_out = sys.stdout if stdout is None else stdout
    attrs: dict[str, str] = {}
    for raw in stream_in.read().splitlines():
        if "=" in raw:
            key, _, val = raw.partition("=")
            attrs[key.strip()] = val.strip()
    req_host = attrs.get("host", "")
    if not req_host:
        return
    target = lodge(name)
    if not target.exists or not target.token:
        return
    parsed = urlparse(target.url)
    expected_host = parsed.netloc
    if not expected_host or req_host.lower() != expected_host.lower():
        return
    stream_out.write(f"username={ADMIN_USER}\npassword={target.token}\n")
    stream_out.flush()
