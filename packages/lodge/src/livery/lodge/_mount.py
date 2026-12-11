"""Footman plugin entry mounting ``fm lodge.*`` verbs."""

from __future__ import annotations

from typing import Annotated

from livery.footman import Arg, doc, group
from livery.lodge._paths import DEFAULT_LODGE

lodge_group = group(
    "lodge", help="Disposable named local development forge environments"
)


@lodge_group.task(name="up")
def lodge_up(
    name: Annotated[str, doc("lodge name")] = DEFAULT_LODGE,
    forge: Annotated[str, doc("forge kind: gitea or gitlab")] = "gitea",
    mode: Annotated[str, doc("execution mode: host or docker")] = "host",
    runners: Annotated[
        str,
        doc("runner spec: host, host*<n>, host:macos-x64, container[:linux-arm|x64]"),
    ] = "host",
    port: Annotated[int, doc("explicit HTTP port (0 picks a free port)")] = 0,
    with_docker: Annotated[bool, doc("mount host docker socket into runners")] = False,
    offline: Annotated[bool, doc("supply tools from the local store only")] = False,
    open: Annotated[bool, doc("open the lodge web UI in the default browser")] = False,
) -> None:
    """Bring a named lodge up, seed ``workshop-config``, and register runners."""
    from livery.lodge import _lifecycle

    _lifecycle.up(
        name=name,
        forge=forge,
        mode=mode,
        runners=runners,
        port=port,
        with_docker=with_docker,
        offline=offline,
        open_browser=open,
    )


@lodge_group.task(name="create")
def lodge_create(
    source: Annotated[str, doc("local git repo path or remote URL")],
    name: Annotated[str, doc("lodge name (defaults to repository name)")] = "",
    into: Annotated[str, doc("local checkout directory (defaults to ./<name>)")] = "",
    forge: Annotated[str, doc("forge kind: gitea or gitlab")] = "gitea",
    mode: Annotated[str, doc("execution mode: host or docker")] = "host",
    runners: Annotated[
        str,
        doc("runner spec: host, host*<n>, host:macos-x64, container[:linux-arm|x64]"),
    ] = "host",
    port: Annotated[int, doc("explicit HTTP port (0 picks a free port)")] = 0,
    with_docker: Annotated[bool, doc("mount host docker socket into runners")] = False,
    offline: Annotated[bool, doc("supply tools from the local store only")] = False,
    open: Annotated[bool, doc("open the lodge web UI in the default browser")] = False,
) -> None:
    """Create a lodge, populate *source*, seed owners/secrets, clone, and sync."""
    from livery.lodge import _lifecycle

    _lifecycle.create(
        source,
        name=name,
        into=into,
        forge=forge,
        mode=mode,
        runners=runners,
        port=port,
        with_docker=with_docker,
        offline=offline,
        open_browser=open,
    )


@lodge_group.task(name="open")
def lodge_open(
    name: Annotated[
        Arg[str], doc("lodge name (inferred from current checkout if omitted)")
    ] = "",
    browser: Annotated[
        bool, doc("open the URL in the default browser (--no-browser prints only)")
    ] = True,
    preview: Annotated[
        bool, doc("open the local deploy preview server URL instead of the forge UI")
    ] = False,
) -> None:
    """Open lodge *name*'s web or preview UI and print URLs and login credentials."""
    from livery.lodge import _lifecycle
    from livery.lodge._paths import lodge, resolve_lodge_name
    from livery.lodge._preview import list_deployed_targets

    url, user, password = _lifecycle.open_lodge(
        name, open_browser=browser, preview=preview
    )
    target = lodge(resolve_lodge_name(name))
    print(f"  url:     {url}")
    print(f"  login:   {user} / {password}")
    if target.preview_url and not preview:
        print(f"  preview: {target.preview_url}")
    for item in list_deployed_targets(target):
        print(f"  deploy:  {item.repo}/{item.name} ({item.kind}) -> {item.url}")


@lodge_group.task(name="logs")
def lodge_logs(
    name: Annotated[
        Arg[str], doc("lodge name (inferred from current checkout if omitted)")
    ] = "",
    service: Annotated[
        str, doc("which logs to show: all, forge, runner, or preview")
    ] = "all",
    lines: Annotated[int, doc("number of trailing lines to show")] = 50,
    follow: Annotated[bool, doc("stream new log lines until interrupted")] = False,
) -> None:
    """Show or tail forge and runner logs for lodge *name*."""
    from livery.lodge import _lifecycle

    for line in _lifecycle.lodge_logs(
        name, service=service, lines=lines, follow=follow
    ):
        print(line)


@lodge_group.task(name="config")
def lodge_config(
    name: Annotated[
        Arg[str], doc("lodge name (inferred from current checkout if omitted)")
    ] = "",
) -> None:
    """Print the ``workshop-config/config.toml`` hosted by lodge *name*."""
    from livery.lodge import _lifecycle

    print(_lifecycle.config_text(name), end="")


@lodge_group.task(name="ls")
def lodge_ls() -> None:
    """List every lodge with mode, forge, URL, running processes, and checkout."""
    from livery.lodge import _lifecycle
    from livery.lodge._paths import envs_dir, lodges

    found = lodges()
    if not found:
        print(f"  no lodges under {envs_dir()}")
        return
    for item in found:
        print(_lifecycle.describe(item))


@lodge_group.task(name="down")
def lodge_down(
    name: Annotated[
        Arg[str], doc("lodge name (inferred from current checkout if omitted)")
    ] = "",
) -> None:
    """Stop lodge *name*'s processes while keeping its state and checkout."""
    from livery.lodge import _lifecycle

    for line in _lifecycle.down(name):
        print(line)


@lodge_group.task(name="rm")
def lodge_rm(
    name: Annotated[
        Arg[str], doc("lodge name (inferred from current checkout if omitted)")
    ] = "",
    force: Annotated[
        bool, doc("remove even if the lodge checkout has uncommitted/unpushed changes")
    ] = False,
    purge_cache: Annotated[bool, doc("also remove shared lodge caches")] = False,
) -> None:
    """Stop lodge *name* and delete its state; shared caches stay unless asked."""
    from livery.lodge import _lifecycle

    for line in _lifecycle.remove(name, force=force, purge_caches=purge_cache):
        print(line)


@lodge_group.task(name="restart")
def lodge_restart(
    name: Annotated[
        Arg[str], doc("lodge name (inferred from current checkout if omitted)")
    ] = "",
    runner: Annotated[
        int | None, doc("1-based runner index to restart (all when omitted)")
    ] = None,
    offline: Annotated[bool, doc("supply tools from the local store only")] = False,
) -> None:
    """Restart lodge *name*'s runner(s) without restarting its forge."""
    from livery.lodge import _lifecycle

    for line in _lifecycle.restart(name, runner=runner, offline=offline):
        print(line)


@lodge_group.task(name="credential", interactive=True)
def lodge_credential(
    action: Annotated[
        Arg[str], doc("git credential action (get, store, erase)")
    ] = "get",
    name: Annotated[str, doc("lodge name")] = DEFAULT_LODGE,
) -> None:
    """Internal git credential helper serving a lodge's ``0o600`` token."""
    from livery.lodge import _lifecycle

    _lifecycle.credential_helper(name, action=action)
