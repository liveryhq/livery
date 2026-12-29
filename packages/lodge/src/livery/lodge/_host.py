"""Host-mode Gitea lodge startup, bootstrap, runner management, and shutdown."""

from __future__ import annotations

import secrets
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

import livery.footman as footman
from livery.footman import directory_variable, fail
from livery.forge import Forge, ForgeError, GiteaForge
from livery.lodge._config import render_workshop_config, seed_workshop_config
from livery.lodge._paths import (
    ADMIN_USER,
    CACHES,
    DEFAULT_ORG,
    Lodge,
    _write_private_text,
    cache_dir,
)
from livery.lodge._preview import start_preview
from livery.lodge._proc import (
    ALIVE,
    SPAWN,
    STOP,
    free_port,
    pid_files,
    port_in_use,
    read_pid,
)
from livery.lodge._runners import (
    RunnerSpec,
    forge_bind_and_public_host,
    has_container_runners,
)
from livery.lodge._tools import BINARY, SYNC_TOOLS, this_host

#: Maximum seconds ``up`` waits for Gitea's health endpoint to answer.
HEALTH_TIMEOUT = 60.0


def runner_label(lodge_name: str, host: str, number: int) -> str:
    """Return runner label ``<lodge>-<host>-<nn>`` (e.g. ``smoke-macos-arm64-01``)."""
    return f"{lodge_name}-{host}-{number:02d}"


def app_ini(
    target: Lodge,
    port: int,
    *,
    bind_host: str = "127.0.0.1",
    public_host: str = "localhost",
    require_signin_view: bool = True,
) -> str:
    """Render Gitea ``app.ini`` for *target* on *port* (SQLite, Actions, Packages)."""
    gitea = target.gitea_dir
    return (
        f"APP_NAME = livery lodge ({target.name})\n"
        "RUN_MODE = prod\n"
        f"WORK_PATH = {gitea}\n"
        "\n"
        "[server]\n"
        "PROTOCOL = http\n"
        f"DOMAIN = {public_host}\n"
        f"HTTP_ADDR = {bind_host}\n"
        f"HTTP_PORT = {port}\n"
        f"ROOT_URL = http://{public_host}:{port}/\n"
        "START_SSH_SERVER = false\n"
        "DISABLE_SSH = true\n"
        "LFS_START_SERVER = true\n"
        f"LFS_JWT_SECRET = {secrets.token_urlsafe(32)}\n"
        "OFFLINE_MODE = true\n"
        f"APP_DATA_PATH = {gitea / 'data'}\n"
        "\n"
        "[lfs]\n"
        f"PATH = {gitea / 'data' / 'lfs'}\n"
        "\n"
        "[database]\n"
        "DB_TYPE = sqlite3\n"
        f"PATH = {gitea / 'data' / 'gitea.db'}\n"
        "\n"
        "[repository]\n"
        f"ROOT = {gitea / 'data' / 'repositories'}\n"
        "\n"
        "[security]\n"
        "INSTALL_LOCK = true\n"
        f"SECRET_KEY = {secrets.token_hex(32)}\n"
        f"INTERNAL_TOKEN = {secrets.token_hex(32)}\n"
        "\n"
        "[service]\n"
        "DISABLE_REGISTRATION = true\n"
        f"REQUIRE_SIGNIN_VIEW = {'true' if require_signin_view else 'false'}\n"
        "\n"
        "[actions]\n"
        "ENABLED = true\n"
        "DEFAULT_ACTIONS_URL = github\n"
        "\n"
        "[packages]\n"
        "ENABLED = true\n"
        "\n"
        "[log]\n"
        "MODE = file\n"
        "LEVEL = Info\n"
        f"ROOT_PATH = {gitea / 'log'}\n"
    )


def runner_config(
    target: Lodge,
    number: int,
    *,
    capacity: int | None = None,
    cache_suffix: str = "",
    cache_mode: str = "persistent",
) -> str:
    """Render ``act_runner`` ``config.yaml`` for persistent or ephemeral caching."""
    caches = cache_dir()
    effective_capacity = (
        (1 if cache_mode == "persistent" else 4) if capacity is None else capacity
    )
    envs_block = (
        "  envs:\n"
        f"    WORKSHOP_RUNNER_CACHE_DIR: {caches}\n"
        f"    WORKSHOP_RUNNER_SLOT: {target.name}-{number:02d}\n"
        f"    {directory_variable('DATA_DIR')}: {caches / f'footman{cache_suffix}'}\n"
        f"    UV_CACHE_DIR: {caches / 'uv'}\n"
        if cache_mode == "persistent"
        else ""
    )
    return (
        "log:\n"
        "  level: info\n"
        "runner:\n"
        "  file: .runner\n"
        f"  capacity: {effective_capacity}\n"
        f"{envs_block}"
        "  timeout: 3h\n"
        "  fetch_interval: 2s\n"
        "cache:\n"
        "  enabled: true\n"
        f"  dir: {caches / 'actcache'}\n"
        "host:\n"
        f"  workdir_parent: {target.runner_dir(number) / 'work'}\n"
    )


def _gitea_cli(target: Lodge, exe: Path, *args: str) -> footman.Result:
    return footman.run(
        [
            str(exe),
            "--config",
            str(target.app_ini),
            "--work-path",
            str(target.gitea_dir),
            *args,
        ],
        cwd=target.gitea_dir,
        nofail=True,
        timeout=120.0,
    )


def _healthy(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/api/healthz", timeout=2):
            return True
    except (urllib.error.URLError, OSError):
        return False


def _default_forge(url: str, token: str) -> Forge:
    return GiteaForge(f"{url.rstrip('/')}/api/v1", token=token)


#: Testable seams for Gitea health probe and Forge backend creation.
HEALTHY: Callable[[str], bool] = _healthy
FORGE_FACTORY: Callable[[str, str], Forge] = _default_forge


def _token_works(url: str, token: str) -> bool:
    if not token:
        return False
    request = urllib.request.Request(
        f"{url.rstrip('/')}/api/v1/user",
        headers={"Authorization": f"token {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return int(response.status) == 200
    except (urllib.error.URLError, OSError):
        return False


#: Testable seam checking whether a stored API token still answers.
TOKEN_WORKS: Callable[[str, str], bool] = _token_works


def _start_gitea(
    target: Lodge,
    exe: Path,
    *,
    port: int = 0,
    bind_host: str = "127.0.0.1",
    public_host: str = "localhost",
    require_signin_view: bool = True,
) -> tuple[str, int, int]:
    """Start host-mode Gitea unless already running; return ``(url, port, pid)``."""
    signin_line = f"REQUIRE_SIGNIN_VIEW = {'true' if require_signin_view else 'false'}"
    other_signin = f"REQUIRE_SIGNIN_VIEW = {'false' if require_signin_view else 'true'}"
    ini_changed = False
    if target.app_ini.is_file():
        ini_text = target.app_ini.read_text("utf-8")
        if signin_line not in ini_text and other_signin in ini_text:
            _write_private_text(
                target.app_ini,
                ini_text.replace(other_signin, signin_line, 1),
            )
            ini_changed = True
    chosen_port = port or target.port
    pid_file = target.directory / "gitea.pid"
    if chosen_port:
        pid = read_pid(pid_file)
        existing_url = f"http://{public_host}:{chosen_port}"
        if pid and ALIVE(pid):
            if ini_changed:
                STOP(pid)
                pid_file.unlink(missing_ok=True)
            elif HEALTHY(existing_url):
                return existing_url, chosen_port, pid
        if port_in_use(chosen_port, host=bind_host):
            fail(
                f"{target.name}: port {chosen_port} is already in use on {bind_host};"
                " stop the process holding it or remove and recreate the lodge"
            )
    else:
        chosen_port = free_port()

    url = f"http://{public_host}:{chosen_port}"
    target.write_meta(
        {
            "name": target.name,
            "mode": "host",
            "forge": "gitea",
            "port": chosen_port,
            "url": url,
            "org": target.org or DEFAULT_ORG,
        }
    )
    if not target.app_ini.is_file():
        _write_private_text(
            target.app_ini,
            app_ini(
                target,
                chosen_port,
                bind_host=bind_host,
                public_host=public_host,
                require_signin_view=require_signin_view,
            ),
        )
    (target.gitea_dir / "data").mkdir(parents=True, exist_ok=True)
    pid = SPAWN(
        [
            str(exe),
            "--config",
            str(target.app_ini),
            "--work-path",
            str(target.gitea_dir),
            "web",
        ],
        cwd=target.gitea_dir,
        log=target.gitea_dir / "gitea.log",
    )
    (target.directory / "gitea.pid").write_text(f"{pid}\n", encoding="utf-8")

    deadline = time.monotonic() + HEALTH_TIMEOUT
    while time.monotonic() < deadline:
        if HEALTHY(url):
            return url, chosen_port, pid
        if not ALIVE(pid):
            fail(
                f"gitea for lodge {target.name} exited before answering;"
                f" see {target.gitea_dir / 'gitea.log'}"
            )
        time.sleep(0.5)
    fail(
        f"gitea for lodge {target.name} did not answer {url}/api/healthz within"
        f" {HEALTH_TIMEOUT:.0f}s; see {target.gitea_dir / 'gitea.log'}"
    )


def _bootstrap_admin_token(target: Lodge, exe: Path, url: str) -> str:
    """Bootstrap initial Gitea admin user + PAT via CLI (no HTTP API exists)."""
    token = target.token
    if token and TOKEN_WORKS(url, token):
        return token
    password = target.ensure_admin_password()
    created = _gitea_cli(
        target,
        exe,
        "admin",
        "user",
        "create",
        "--username",
        ADMIN_USER,
        "--password",
        footman.Secret(password),
        "--email",
        "admin@livery.local",
        "--admin",
        "--must-change-password=false",
    )
    said = created.stdout + created.stderr
    if created.code != 0 and "already exists" not in said:
        fail(f"lodge {target.name}: admin user creation failed:\n{said}")
    minted = _gitea_cli(
        target,
        exe,
        "admin",
        "user",
        "generate-access-token",
        "--username",
        ADMIN_USER,
        "--token-name",
        f"lodge-{int(time.time())}",
        "--scopes",
        "all",
        "--raw",
    )
    if minted.code != 0:
        fail(
            f"lodge {target.name}: API token generation failed:"
            f"\n{minted.stdout}{minted.stderr}"
        )
    token = minted.stdout.strip().split()[-1]
    target.write_secrets({"FORGE_TOKEN": token, "FORGE_ADMIN_TOKEN": token})
    return token


def start_host_gitea_runner(
    target: Lodge,
    exe: Path,
    number: int,
    url: str,
    registration: str,
    *,
    spec: RunnerSpec | None = None,
    host: str = "",
    with_docker: bool = False,
) -> tuple[str, int]:
    """Register runner *number* once and start its daemon unless already alive."""
    home = target.runner_dir(number)
    home.mkdir(parents=True, exist_ok=True)
    arch = spec.arch if spec is not None else (host or this_host())
    emulated = spec is not None and spec.emulated
    cache_suffix = spec.cache_suffix if spec is not None else ""
    label = runner_label(target.name, arch, number)
    pid_file = home / "runner.pid"
    pid = read_pid(pid_file)
    if pid and ALIVE(pid):
        return label, pid
    prefix = ["arch", "-x86_64"] if emulated and arch == "macos-x64" else []
    if not (home / ".runner").is_file():
        registered = footman.run(
            [
                *prefix,
                str(exe),
                "register",
                "--instance",
                url,
                "--token",
                footman.Secret(registration),
                "--name",
                label,
                "--labels",
                f"{label}:host",
                "--no-interactive",
            ],
            cwd=home,
            nofail=True,
            timeout=120.0,
        )
        if registered.code != 0:
            fail(
                f"runner {label} registration failed:"
                f"\n{registered.stdout}{registered.stderr}"
            )
    cache_mode = spec.cache if spec is not None else target.cache_mode
    (home / "config.yaml").write_text(
        runner_config(target, number, cache_suffix=cache_suffix, cache_mode=cache_mode),
        encoding="utf-8",
    )
    (cache_dir() / "actcache").mkdir(parents=True, exist_ok=True)
    if cache_mode == "persistent":
        for name in CACHES:
            (cache_dir() / name).mkdir(parents=True, exist_ok=True)
        (cache_dir() / f"footman{cache_suffix}").mkdir(parents=True, exist_ok=True)
    spawn_argv = [*prefix, str(exe), "daemon", "--config", str(home / "config.yaml")]
    if with_docker:
        pid = SPAWN(spawn_argv, cwd=home, log=home / "runner.log", allow_docker=True)
    else:
        pid = SPAWN(spawn_argv, cwd=home, log=home / "runner.log")
    pid_file.write_text(f"{pid}\n", encoding="utf-8")
    return label, pid


def up_host(
    target: Lodge,
    runners: tuple[RunnerSpec, ...],
    *,
    port: int = 0,
    cache: str = "persistent",
    with_docker: bool = False,
    offline: bool = False,
    push_config: bool = True,
    seed_config: bool = True,
    require_signin_view: bool = True,
) -> Forge:
    """Bring *target* up in host mode (Gitea + org + ``workshop-config`` + runners)."""
    if (
        target.directory.is_dir()
        and not target.meta_file.is_file()
        and any(target.directory.iterdir())
    ):
        fail(
            f"{target.name}: {target.directory} holds leftover files without"
            f" lodge.toml; remove it first: `{footman.prog()} lodge.rm {target.name}`"
        )
    bind_host, public_host = forge_bind_and_public_host("host", runners)
    host_arches = [spec.arch for spec in runners if spec.kind == "host"]
    needed_tools = ["gitea", "gitea_runner"]
    materialize = ["gitea", *(["gitea_runner"] if host_arches else [])]
    versions = SYNC_TOOLS(
        target,
        tools=needed_tools,
        hosts=[this_host(), *host_arches],
        materialize=materialize,
        offline=offline,
    )
    gitea_exe = BINARY(target, "gitea", offline=offline)
    url, chosen_port, _gitea_pid = _start_gitea(
        target,
        gitea_exe,
        port=port,
        bind_host=bind_host,
        public_host=public_host,
        require_signin_view=require_signin_view,
    )
    token = _bootstrap_admin_token(target, gitea_exe, url)
    forge = FORGE_FACTORY(url, token)

    org = target.org or DEFAULT_ORG
    try:
        forge.admin.ensure_org(org)
        registration = forge.admin.runner_registration_token()
    except ForgeError as error:
        fail(f"lodge {target.name}: admin seeding failed: {error}")

    labels: list[str] = []
    container_entries: list[tuple[int, RunnerSpec, str]] = []
    for number, spec in enumerate(runners, start=1):
        label = runner_label(target.name, spec.arch, number)
        labels.append(label)
        if spec.kind == "container":
            container_entries.append((number, spec, label))
        else:
            runner_exe = BINARY(target, "gitea_runner", host=spec.arch, offline=offline)
            start_host_gitea_runner(
                target,
                runner_exe,
                number,
                url,
                registration,
                spec=spec,
                with_docker=with_docker,
            )

    if has_container_runners(runners):
        from livery.lodge._docker import up_container_runners_for_host_forge

        up_container_runners_for_host_forge(
            target,
            forge_kind="gitea",
            port=chosen_port,
            public_host=public_host,
            registration=registration,
            container_runners=container_entries,
            with_docker=with_docker,
            gitea_runner_version=versions.get("gitea_runner", ""),
        )

    preview_url, preview_port, _preview_pid = start_preview(target)

    hosts = tuple(dict.fromkeys(spec.arch for spec in runners)) or (this_host(),)
    target.write_meta(
        {
            "name": target.name,
            "mode": "host",
            "forge": "gitea",
            "port": chosen_port,
            "preview_port": preview_port,
            "url": url,
            "org": org,
            "cache": cache,
            "runners": [spec.raw for spec in runners],
            "labels": labels,
            "with_docker": with_docker,
        }
    )

    if seed_config:
        config_toml = render_workshop_config(
            target.name,
            forge_kind="gitea",
            url=url,
            owner=org,
            runners=labels,
            hosts=hosts,
            local_root=str(target.deploys_dir),
            local_url=preview_url,
        )
        seed_workshop_config(target, forge, config_toml, push_remote=push_config)
    print(
        f"  {target.name}: gitea {url}, preview {preview_url},"
        f" host mode, {len(labels)} runner(s)"
    )
    for label in labels:
        print(f"  {target.name}: runner {label}")
    return forge


def down_host(target: Lodge) -> list[str]:
    """Stop every host-mode process of *target*, keeping its state directory."""
    lines: list[str] = []
    for pid_file in pid_files(target):
        pid = read_pid(pid_file)
        if pid and ALIVE(pid):
            went = STOP(pid)
            if pid_file.name == "runner.pid":
                what = "runner"
            elif pid_file.name == "preview.pid":
                what = "preview"
            else:
                what = "gitea"
            lines.append(
                f"  {target.name}: {what} {pid} {'stopped' if went else 'did not stop'}"
            )
        pid_file.unlink(missing_ok=True)
    if not lines:
        lines.append(f"  {target.name}: nothing was running")
    return lines


def restart_runners_host(
    target: Lodge,
    *,
    runner: int | None = None,
    offline: bool = False,
) -> list[str]:
    """Restart one or all host-mode runners of *target* without touching Gitea."""
    if not target.url or not target.token:
        fail(f"{target.name}: lodge has no URL or token; run `lodge.up` first")
    runner_exe = BINARY(target, "gitea_runner", offline=offline)
    host = this_host()
    registered = (
        sorted(target.runners_dir.glob("*/.runner"))
        if target.runners_dir.is_dir()
        else []
    )
    numbers = [
        int(item.parent.name) for item in registered if item.parent.name.isdigit()
    ]
    if runner is not None:
        if runner not in numbers:
            fail(f"{target.name}: runner {runner:02d} is not registered")
        numbers = [runner]
    if not numbers:
        fail(f"{target.name}: no runners registered; run `lodge.up` first")
    with_docker = bool(target.meta().get("with_docker", False))
    raw_runners = target.meta().get("runners", ())
    runner_specs = (
        tuple(str(item) for item in raw_runners)
        if isinstance(raw_runners, list)
        else ()
    )
    from livery.lodge._runners import parse_runners

    lines: list[str] = []
    for number in numbers:
        home = target.runner_dir(number)
        pid_file = home / "runner.pid"
        pid = read_pid(pid_file)
        if pid and ALIVE(pid):
            STOP(pid)
        pid_file.unlink(missing_ok=True)
        spec: RunnerSpec | None = None
        if number - 1 < len(runner_specs):
            spec = parse_runners(
                runner_specs[number - 1], default_cache=target.cache_mode
            )[0]
        label, new_pid = start_host_gitea_runner(
            target,
            runner_exe,
            number,
            target.url,
            "",
            spec=spec,
            host=host,
            with_docker=with_docker,
        )
        lines.append(f"  {target.name}: runner {label} restarted (pid {new_pid})")
    return lines
