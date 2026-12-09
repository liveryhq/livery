"""Footman plugin entry mounting ``fm lodge.*`` verbs."""

from __future__ import annotations

from typing import Annotated

from livery.footman import Arg, doc, group
from livery.lodge._lifecycle import (
    config_text,
    create,
    credential_helper,
    describe,
    down,
    remove,
    restart,
    up,
)
from livery.lodge._paths import DEFAULT_LODGE, envs_dir, lodges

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
) -> None:
    """Bring a named lodge up, seed ``workshop-config``, and register runners."""
    up(
        name=name,
        forge=forge,
        mode=mode,
        runners=runners,
        port=port,
        with_docker=with_docker,
        offline=offline,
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
) -> None:
    """Create a lodge, populate *source*, seed owners/secrets, clone, and sync."""
    create(
        source,
        name=name,
        into=into,
        forge=forge,
        mode=mode,
        runners=runners,
        port=port,
        with_docker=with_docker,
        offline=offline,
    )


@lodge_group.task(name="config")
def lodge_config(
    name: Annotated[Arg[str], doc("lodge name")] = DEFAULT_LODGE,
) -> None:
    """Print the ``workshop-config/config.toml`` hosted by lodge *name*."""
    print(config_text(name), end="")


@lodge_group.task(name="ls")
def lodge_ls() -> None:
    """List every lodge with mode, forge, URL, running processes, and checkout."""
    found = lodges()
    if not found:
        print(f"  no lodges under {envs_dir()}")
        return
    for item in found:
        print(describe(item))


@lodge_group.task(name="down")
def lodge_down(
    name: Annotated[Arg[str], doc("lodge name")] = DEFAULT_LODGE,
) -> None:
    """Stop lodge *name*'s processes while keeping its state and checkout."""
    for line in down(name):
        print(line)


@lodge_group.task(name="rm")
def lodge_rm(
    name: Annotated[Arg[str], doc("lodge name")] = DEFAULT_LODGE,
    force: Annotated[
        bool, doc("remove even if the lodge checkout has uncommitted/unpushed changes")
    ] = False,
    purge_cache: Annotated[bool, doc("also remove shared lodge caches")] = False,
) -> None:
    """Stop lodge *name* and delete its state; shared caches stay unless asked."""
    for line in remove(name, force=force, purge_caches=purge_cache):
        print(line)


@lodge_group.task(name="restart")
def lodge_restart(
    name: Annotated[Arg[str], doc("lodge name")] = DEFAULT_LODGE,
    runner: Annotated[
        int | None, doc("1-based runner index to restart (all when omitted)")
    ] = None,
    offline: Annotated[bool, doc("supply tools from the local store only")] = False,
) -> None:
    """Restart lodge *name*'s runner(s) without restarting its forge."""
    for line in restart(name, runner=runner, offline=offline):
        print(line)


@lodge_group.task(name="credential")
def lodge_credential(
    action: Annotated[
        Arg[str], doc("git credential action (get, store, erase)")
    ] = "get",
    name: Annotated[str, doc("lodge name")] = DEFAULT_LODGE,
) -> None:
    """Internal git credential helper serving a lodge's ``0o600`` token."""
    credential_helper(name, action=action)
