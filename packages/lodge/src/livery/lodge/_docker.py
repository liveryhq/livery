"""Docker-mode lodges (Gitea and GitLab), container runners, and host gitlab-runner."""

from __future__ import annotations

import hashlib
import os
import platform
import secrets
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path

import livery.footman as footman
from livery.footman import directory_variable, fail
from livery.forge import Forge, ForgeError, GiteaForge, GitlabForge
from livery.lodge._config import render_workshop_config, seed_workshop_config
from livery.lodge._paths import (
    ADMIN_USER,
    CACHES,
    DEFAULT_ORG,
    Lodge,
    _write_private_text,
    cache_dir,
)
from livery.lodge._preview import start_preview, stop_preview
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
from livery.lodge._tools import BINARY, SYNC_TOOLS, TOOL_FLOORS, this_host

#: Health check timeout (seconds) for Docker Gitea.
GITEA_HEALTH_TIMEOUT = 120.0

#: Health check timeout (seconds) for Docker GitLab (omnibus first boot).
GITLAB_HEALTH_TIMEOUT = 600.0


def compose_project(name: str) -> str:
    """Unique Docker Compose project name for lodge *name*."""
    return f"livery-lodge-{name}"


def assets_dir() -> Path:
    """Packaged ``assets/`` directory with ``runner.Dockerfile`` and ``act_run.sh``."""
    return Path(__file__).resolve().parent / "assets"


def gitea_image(version: str = "") -> str:
    """Gitea container image (honouring ``LODGE_GITEA_IMAGE`` override)."""
    override = os.environ.get("LODGE_GITEA_IMAGE", "").strip()
    if override:
        return override
    tag = version.strip() or TOOL_FLOORS["gitea"]
    return f"docker.gitea.com/gitea:{tag}"


def gitlab_image() -> str:
    """Arch-appropriate GitLab CE image (honouring ``GITLAB_IMAGE`` override)."""
    override = os.environ.get("GITLAB_IMAGE", "").strip()
    if override:
        return override
    if platform.machine().lower() in ("arm64", "aarch64"):
        return "yrzr/gitlab-ce-arm64v8:latest"
    return "gitlab/gitlab-ce:latest"


def _default_docker_run(
    args: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float | None = 600.0,
) -> footman.Result:
    exe = shutil.which("docker")
    if not exe:
        return footman.Result(code=127, stdout="", stderr="docker executable not found")
    return footman.run(
        [exe, *args],
        env=env,
        nofail=True,
        timeout=timeout,
    )


#: Testable seam executing ``docker ...`` subcommands.
DOCKER_RUN: Callable[..., footman.Result] = _default_docker_run


def ensure_docker_available() -> None:
    """Refuse with an actionable message if Docker CLI or daemon is unavailable."""
    res = DOCKER_RUN(["info", "--format", "{{.ServerVersion}}"], timeout=15.0)
    if res.code != 0:
        detail = (res.stderr or res.stdout).strip()
        fail(
            "docker daemon is not reachable (required for --mode=docker or"
            f" container runners): {detail or 'start Docker and re-run'}"
        )


def _compose(
    target: Lodge,
    *args: str,
    env: dict[str, str] | None = None,
    timeout: float | None = 600.0,
) -> footman.Result:
    compose_file = target.directory / "compose.yaml"
    return DOCKER_RUN(
        [
            "compose",
            "-p",
            compose_project(target.name),
            "-f",
            str(compose_file),
            *args,
        ],
        env=env,
        timeout=timeout,
    )


def _docker_forge_factory(forge_kind: str, url: str, token: str) -> Forge:
    base = url.rstrip("/")
    if forge_kind == "gitlab":
        return GitlabForge(f"{base}/api/v4", token=token)
    return GiteaForge(f"{base}/api/v1", token=token)


#: Testable seam constructing a Forge client for docker mode.
FORGE_FACTORY: Callable[[str, str, str], Forge] = _docker_forge_factory


def _http_ok(url: str, *, headers: dict[str, str] | None = None) -> bool:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return 200 <= int(resp.status) < 300
    except (urllib.error.URLError, OSError):
        return False


#: Testable seam for HTTP readiness/token probes.
HTTP_OK: Callable[..., bool] = _http_ok


def runner_label(lodge_name: str, arch: str, number: int) -> str:
    """Return canonical runner label ``<lodge>-<arch>-<nn>``."""
    return f"{lodge_name}-{arch}-{number:02d}"


def render_compose_yaml(
    target: Lodge,
    *,
    forge_kind: str,
    include_forge: bool,
    port: int,
    public_host: str,
    container_runners: Sequence[tuple[int, RunnerSpec, str]],
    with_docker: bool = False,
    gitea_version: str = "",
    gitea_runner_version: str = "",
    gitlab_runner_version: str = "",
    admin_password: str = "",
    require_signin_view: bool = True,
) -> str:
    """Render an isolated per-lodge ``compose.yaml`` with no hardcoded amd64 default."""
    project = compose_project(target.name)
    ctx = str(assets_dir())
    caches = cache_dir()
    lines = [
        f"# Generated by livery-lodge for lodge {target.name!r}.\n",
        f"name: {project}\n\n",
        "services:\n",
    ]
    volumes: list[str] = []

    if include_forge and forge_kind == "gitea":
        lines.extend(
            [
                "  gitea:\n",
                f"    image: {gitea_image(gitea_version)}\n",
                "    environment:\n",
                '      GITEA__security__INSTALL_LOCK: "true"\n',
                f"      GITEA__server__ROOT_URL: http://{public_host}:{port}/\n",
                '      GITEA__server__LFS_START_SERVER: "true"\n',
                '      GITEA__actions__ENABLED: "true"\n',
                '      GITEA__packages__ENABLED: "true"\n',
                '      GITEA__service__DISABLE_REGISTRATION: "true"\n',
                (
                    "      GITEA__service__REQUIRE_SIGNIN_VIEW:"
                    f' "{"true" if require_signin_view else "false"}"\n'
                ),
                "    extra_hosts:\n",
                '      - "host.docker.internal:host-gateway"\n',
                "    ports:\n",
                f'      - "127.0.0.1:{port}:3000"\n',
                "    volumes:\n",
                "      - gitea-data:/data\n",
                "    healthcheck:\n",
                '      test: ["CMD", "curl", "-fsS", "http://localhost:3000/api/healthz"]\n',
                "      interval: 2s\n",
                "      timeout: 2s\n",
                "      retries: 60\n\n",
            ]
        )
        volumes.append("gitea-data")
    elif include_forge and forge_kind == "gitlab":
        gitlab_password = admin_password or target.ensure_admin_password()
        escaped_pw = gitlab_password.replace("\\", "\\\\").replace("'", "\\'")
        lines.extend(
            [
                "  gitlab:\n",
                f"    image: {gitlab_image()}\n",
                "    shm_size: 512m\n",
                "    environment:\n",
                "      GITLAB_OMNIBUS_CONFIG: |\n",
                f"        external_url 'http://{public_host}:{port}'\n",
                f"        gitlab_rails['initial_root_password'] = '{escaped_pw}'\n",
                "        gitlab_rails['monitoring_whitelist'] ="
                " ['0.0.0.0/0', '::/0']\n",
                "        prometheus_monitoring['enable'] = false\n",
                "    extra_hosts:\n",
                '      - "host.docker.internal:host-gateway"\n',
                "    ports:\n",
                f'      - "127.0.0.1:{port}:{port}"\n',
                "    volumes:\n",
                "      - gitlab-config:/etc/gitlab\n",
                "      - gitlab-logs:/var/log/gitlab\n",
                "      - gitlab-data:/var/opt/gitlab\n",
                "    healthcheck:\n",
                f'      test: ["CMD", "curl", "-fsS", "http://localhost:{port}/-/readiness"]\n',
                "      interval: 10s\n",
                "      timeout: 5s\n",
                "      retries: 60\n",
                "      start_period: 10m\n\n",
            ]
        )
        volumes.extend(["gitlab-config", "gitlab-logs", "gitlab-data"])

    for number, spec, label in container_runners:
        svc = f"runner-{number:02d}"
        vol = f"runner-{number:02d}-data"
        volumes.append(vol)
        footman_cache = caches / f"footman{spec.cache_suffix}"
        uv_cache = caches / "uv"
        if include_forge:
            target_url = (
                "http://gitea:3000"
                if forge_kind == "gitea"
                else f"http://gitlab:{port}"
            )
        else:
            target_url = f"http://host.docker.internal:{port}"

        lines.extend(
            [
                f"  {svc}:\n",
                "    build:\n",
                f"      context: {ctx}\n",
                "      dockerfile: runner.Dockerfile\n",
            ]
        )
        if gitea_runner_version or gitlab_runner_version:
            lines.append("      args:\n")
            if gitea_runner_version:
                lines.append(f"        GITEA_RUNNER_VERSION: {gitea_runner_version}\n")
            if gitlab_runner_version:
                lines.append(
                    f"        GITLAB_RUNNER_VERSION: {gitlab_runner_version}\n"
                )
        lines.append(f"    image: livery-lodge-runner-{spec.arch}:pinned\n")
        if spec.emulated and spec.docker_platform:
            lines.append(f"    platform: {spec.docker_platform}\n")
        lines.extend(
            [
                "    extra_hosts:\n",
                '      - "host.docker.internal:host-gateway"\n',
            ]
        )
        if include_forge:
            forge_svc = "gitea" if forge_kind == "gitea" else "gitlab"
            lines.extend(
                [
                    "    depends_on:\n",
                    f"      {forge_svc}:\n",
                    "        condition: service_healthy\n",
                ]
            )
        if forge_kind == "gitlab":
            lines.extend(
                [
                    '    entrypoint: ["gitlab-runner"]\n',
                    '    command: ["run", "--working-directory", "/builds"]\n',
                ]
            )
        env_lines: list[str] = []
        if spec.cache == "persistent":
            env_lines.extend(
                [
                    "      WORKSHOP_RUNNER_CACHE_DIR: /cache\n",
                    f"      WORKSHOP_RUNNER_SLOT: {target.name}-{number:02d}\n",
                    f"      {directory_variable('DATA_DIR')}: /cache/footman\n",
                    "      UV_CACHE_DIR: /cache/uv\n",
                ]
            )
        if forge_kind == "gitea":
            env_lines.extend(
                [
                    f"      GITEA_INSTANCE_URL: {target_url}\n",
                    "      GITEA_RUNNER_REGISTRATION_TOKEN: ${LODGE_RUNNER_TOKEN:-}\n",
                    f"      GITEA_RUNNER_NAME: {label}\n",
                    f"      GITEA_RUNNER_LABELS: {label}:host\n",
                ]
            )
        if env_lines:
            lines.append("    environment:\n")
            lines.extend(env_lines)
        vol_mount = "/etc/gitlab-runner" if forge_kind == "gitlab" else "/data"
        lines.extend(
            [
                "    volumes:\n",
                f"      - {vol}:{vol_mount}\n",
            ]
        )
        if spec.cache == "persistent":
            lines.extend(
                [
                    f"      - {caches}:/cache\n",
                    f"      - {footman_cache}:/cache/footman\n",
                    f"      - {uv_cache}:/cache/uv\n",
                ]
            )
        lines.append(f"      - {target.deploys_dir}:{target.deploys_dir}\n")
        if with_docker:
            lines.append("      - /var/run/docker.sock:/var/run/docker.sock\n")
        lines.append("\n")

    if volumes:
        lines.append("volumes:\n")
        for vol in volumes:
            lines.append(f"  {vol}:\n")
    return "".join(lines)


def _wait_for_health(url: str, *, forge_kind: str, lodge_name: str) -> None:
    endpoints = (
        ("/-/readiness", "/users/sign_in")
        if forge_kind == "gitlab"
        else ("/api/healthz",)
    )
    timeout = GITLAB_HEALTH_TIMEOUT if forge_kind == "gitlab" else GITEA_HEALTH_TIMEOUT
    deadline = time.monotonic() + timeout
    base = url.rstrip("/")
    while time.monotonic() < deadline:
        if any(HTTP_OK(f"{base}{endpoint}") for endpoint in endpoints):
            return
        time.sleep(2.0 if forge_kind == "gitlab" else 0.5)
    fail(
        f"{forge_kind} for lodge {lodge_name} did not answer {endpoints[0]}"
        f" within {timeout:.0f}s"
    )


def _bootstrap_docker_gitea(target: Lodge, url: str) -> str:
    token = target.token
    if token and HTTP_OK(
        f"{url.rstrip('/')}/api/v1/user", headers={"Authorization": f"token {token}"}
    ):
        return token
    password = target.ensure_admin_password()
    created = _compose(
        target,
        "exec",
        "-T",
        "-u",
        "git",
        "gitea",
        "gitea",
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
        fail(f"lodge {target.name}: docker gitea admin creation failed:\n{said}")
    minted = _compose(
        target,
        "exec",
        "-T",
        "-u",
        "git",
        "gitea",
        "gitea",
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
            f"lodge {target.name}: docker gitea token mint failed:"
            f"\n{minted.stdout}{minted.stderr}"
        )
    token = minted.stdout.strip().split()[-1]
    target.write_secrets({"FORGE_TOKEN": token, "FORGE_ADMIN_TOKEN": token})
    return token


def _ensure_gitlab_runner_tags(url: str, token: str, labels: Sequence[str]) -> None:
    """Attach *labels* (and ``ubuntu-latest``) to registered GitLab instance runners."""
    import contextlib
    import json

    base = url.rstrip("/")
    headers = {"PRIVATE-TOKEN": token, "Content-Type": "application/json"}
    tags = list(dict.fromkeys([*labels, "ubuntu-latest"]))
    with contextlib.suppress(Exception):
        req = urllib.request.Request(f"{base}/api/v4/runners/all", headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            runners = json.loads(resp.read().decode("utf-8"))
        if isinstance(runners, list):
            for idx, entry in enumerate(runners):
                if not isinstance(entry, dict) or "id" not in entry:
                    continue
                own_tag = labels[idx] if idx < len(labels) else labels[0]
                body = json.dumps(
                    {
                        "tag_list": list(dict.fromkeys([own_tag, *tags])),
                        "run_untagged": True,
                    }
                ).encode("utf-8")
                put_req = urllib.request.Request(
                    f"{base}/api/v4/runners/{entry['id']}",
                    data=body,
                    headers=headers,
                    method="PUT",
                )
                with urllib.request.urlopen(put_req, timeout=10):
                    pass


def _bootstrap_docker_gitlab(target: Lodge, url: str) -> str:
    token = target.token
    if token and HTTP_OK(
        f"{url.rstrip('/')}/api/v4/user", headers={"PRIVATE-TOKEN": token}
    ):
        return token
    token = f"livery-{secrets.token_hex(24)}"
    script = footman.Secret(
        "u = User.find_by_username('root'); "
        "t = u.personal_access_tokens.build("
        'scopes: [:api], name: "lodge-" + Time.now.to_i.to_s, '
        "expires_at: 365.days.from_now); "
        f"t.set_token('{token}'); t.save!"
    )
    minted = _compose(target, "exec", "-T", "gitlab", "gitlab-rails", "runner", script)
    if minted.code != 0:
        fail(
            f"lodge {target.name}: gitlab PAT mint failed:"
            f"\n{minted.stdout}{minted.stderr}"
        )
    target.write_secrets({"FORGE_TOKEN": token, "FORGE_ADMIN_TOKEN": token})
    return token


def _gitlab_runner_shell_path(path: Path) -> str:
    r"""Format *path* for ``gitlab-runner`` with ``--shell bash``.

    On Windows, ``gitlab-runner`` running the ``bash`` shell joins non-``/``
    paths (such as ``C:\\...``) onto its working directory as relative POSIX
    paths. Translating drive-rooted Windows paths to MSYS2 POSIX form
    (``/c/...``) keeps ``builds_dir`` and ``cache_dir`` absolute.
    """
    raw = str(path)
    if sys.platform == "win32" and len(raw) >= 2 and raw[1] == ":":
        drive = raw[0].lower()
        rest = raw[2:].replace("\\", "/")
        return f"/{drive}{rest}"
    return raw


def _gitlab_builds_dir(home: Path) -> Path:
    """Return the host ``gitlab-runner`` builds directory for runner *home*.

    On Windows, ``gitlab-runner`` appends ``<token>/<concurrent>/<group>/<repo>``
    beneath ``builds_dir``, and nested CMake/MSBuild ``.tlog`` paths easily
    exceed Windows' 260-character ``MAX_PATH`` limit (``FTK1011``) when placed
    under ``~/.local/share/footman/lodge/envs/<name>/runners/01/builds``.
    Placing Windows builds under a short hashed directory in the temp folder
    keeps MSBuild paths comfortably below ``MAX_PATH``.
    """
    if sys.platform == "win32":
        digest = hashlib.sha256(str(home).encode("utf-8")).hexdigest()[:8]
        return Path(tempfile.gettempdir()) / "lg" / digest
    return home / "builds"


def _start_host_gitlab_runner(
    target: Lodge,
    exe: Path,
    number: int,
    url: str,
    registration_token: str,
    spec: RunnerSpec,
    *,
    with_docker: bool = False,
) -> tuple[str, int]:
    """Register and launch a host-process ``gitlab-runner`` shell executor."""
    home = target.runner_dir(number)
    home.mkdir(parents=True, exist_ok=True)
    label = runner_label(target.name, spec.arch, number)
    pid_file = home / "runner.pid"
    pid = read_pid(pid_file)
    if pid and ALIVE(pid):
        return label, pid

    config_toml = home / "config.toml"
    caches = cache_dir()
    footman_cache = caches / f"footman{spec.cache_suffix}"
    uv_cache = caches / "uv"
    (caches / "actcache").mkdir(parents=True, exist_ok=True)
    if spec.cache == "persistent":
        footman_cache.mkdir(parents=True, exist_ok=True)
        uv_cache.mkdir(parents=True, exist_ok=True)

    builds_dir = _gitlab_builds_dir(home)
    prefix = ["arch", "-x86_64"] if spec.emulated and spec.arch == "macos-x64" else []
    cache_env_args = (
        [
            "--env",
            f"WORKSHOP_RUNNER_CACHE_DIR={caches}",
            "--env",
            f"WORKSHOP_RUNNER_SLOT={target.name}-{number:02d}",
            "--env",
            f"{directory_variable('DATA_DIR')}={footman_cache}",
            "--env",
            f"UV_CACHE_DIR={uv_cache}",
        ]
        if spec.cache == "persistent"
        else []
    )
    if not config_toml.is_file() or "url =" not in config_toml.read_text("utf-8"):
        registered = footman.run(
            [
                *prefix,
                str(exe),
                "register",
                "--non-interactive",
                "--config",
                str(config_toml),
                "--url",
                f"{url.rstrip('/')}/",
                "--token",
                footman.Secret(registration_token),
                "--executor",
                "shell",
                "--shell",
                "bash",
                "--builds-dir",
                _gitlab_runner_shell_path(builds_dir),
                "--cache-dir",
                _gitlab_runner_shell_path(caches / "actcache"),
                *cache_env_args,
            ],
            cwd=home,
            nofail=True,
            timeout=120.0,
        )
        if registered.code != 0:
            fail(
                f"gitlab-runner {label} registration failed:"
                f"\n{registered.stdout}{registered.stderr}"
            )
        # Raise concurrency so multi-job pipelines do not serialize unnecessarily.
        text = config_toml.read_text("utf-8")
        if "concurrent = 1" in text:
            config_toml.write_text(
                text.replace("concurrent = 1", "concurrent = 4", 1), encoding="utf-8"
            )

    work_dir = home / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    builds_dir.mkdir(parents=True, exist_ok=True)
    spawn_argv = [
        *prefix,
        str(exe),
        "run",
        "--config",
        str(config_toml),
        "--working-directory",
        str(work_dir),
    ]
    if with_docker:
        pid = SPAWN(spawn_argv, cwd=home, log=home / "runner.log", allow_docker=True)
    else:
        pid = SPAWN(spawn_argv, cwd=home, log=home / "runner.log")
    pid_file.write_text(f"{pid}\n", encoding="utf-8")
    return label, pid


def _register_container_gitlab_runner(
    target: Lodge,
    svc: str,
    *,
    port: int,
    registration_token: str,
) -> None:
    existing = _compose(
        target,
        "exec",
        "-T",
        svc,
        "sh",
        "-c",
        "cat /etc/gitlab-runner/config.toml || true",
    )
    if "url = " in existing.stdout:
        return
    registered = _compose(
        target,
        "exec",
        "-T",
        svc,
        "gitlab-runner",
        "register",
        "--non-interactive",
        "--url",
        f"http://gitlab:{port}/",
        "--token",
        footman.Secret(registration_token),
        "--executor",
        "shell",
        "--clone-url",
        f"http://gitlab:{port}",
    )
    if registered.code != 0:
        fail(
            f"container gitlab-runner {svc} registration failed:"
            f"\n{registered.stdout}{registered.stderr}"
        )


def up_container_runners_for_host_forge(
    target: Lodge,
    *,
    forge_kind: str,
    port: int,
    public_host: str,
    registration: str,
    container_runners: Sequence[tuple[int, RunnerSpec, str]],
    with_docker: bool = False,
    gitea_runner_version: str = "",
) -> None:
    """Start container runner services attached to a host-mode forge."""
    if not container_runners:
        return
    ensure_docker_available()
    for name in CACHES:
        (cache_dir() / name).mkdir(parents=True, exist_ok=True)
    for _num, spec, _label in container_runners:
        (cache_dir() / f"footman{spec.cache_suffix}").mkdir(parents=True, exist_ok=True)
    compose_text = render_compose_yaml(
        target,
        forge_kind=forge_kind,
        include_forge=False,
        port=port,
        public_host=public_host,
        container_runners=container_runners,
        with_docker=with_docker,
        gitea_runner_version=gitea_runner_version,
    )
    _write_private_text(target.directory / "compose.yaml", compose_text)
    services = [f"runner-{num:02d}" for num, _s, _l in container_runners]
    env = {**dict(os.environ), "LODGE_RUNNER_TOKEN": registration}
    started = _compose(target, "up", "-d", "--build", *services, env=env)
    if started.code != 0:
        fail(
            f"lodge {target.name}: container runner startup failed:"
            f"\n{started.stdout}{started.stderr}"
        )


def up_docker(
    target: Lodge,
    *,
    forge_kind: str,
    specs: tuple[RunnerSpec, ...],
    port: int = 0,
    cache: str = "persistent",
    with_docker: bool = False,
    offline: bool = False,
    push_config: bool = True,
    seed_config: bool = True,
    require_signin_view: bool = True,
) -> Forge:
    """Bring *target* up in Docker mode (Gitea or GitLab + host/container runners)."""
    if (
        target.directory.is_dir()
        and not target.meta_file.is_file()
        and any(target.directory.iterdir())
    ):
        fail(
            f"{target.name}: {target.directory} holds leftover files without"
            f" lodge.toml; remove it first: `{footman.prog()} lodge.rm {target.name}`"
        )
    ensure_docker_available()

    chosen_port = port or target.port
    if chosen_port and not target.exists and port_in_use(chosen_port):
        fail(
            f"{target.name}: port {chosen_port} is already in use;"
            " pick another port or stop the conflicting process"
        )
    if not chosen_port:
        chosen_port = free_port()

    _bind_host, public_host = forge_bind_and_public_host("docker", specs)
    url = f"http://{public_host}:{chosen_port}"
    org = target.org or DEFAULT_ORG

    indexed_labels = [
        (idx, spec, runner_label(target.name, spec.arch, idx))
        for idx, spec in enumerate(specs, start=1)
    ]
    container_runners = [item for item in indexed_labels if item[1].kind == "container"]
    host_runners = [item for item in indexed_labels if item[1].kind == "host"]

    for name in CACHES:
        (cache_dir() / name).mkdir(parents=True, exist_ok=True)
    for _num, spec, _label in indexed_labels:
        (cache_dir() / f"footman{spec.cache_suffix}").mkdir(parents=True, exist_ok=True)

    host_arches = [spec.arch for _num, spec, _label in host_runners]
    needed_tools = (
        ["gitea", "gitea_runner"] if forge_kind == "gitea" else ["gitlab_runner"]
    )
    materialize = (
        (["gitea_runner"] if forge_kind == "gitea" else ["gitlab_runner"])
        if host_runners
        else []
    )
    versions = SYNC_TOOLS(
        target,
        tools=needed_tools,
        hosts=[this_host(), *host_arches],
        materialize=materialize,
        offline=offline,
    )

    target.directory.mkdir(parents=True, exist_ok=True)
    target.deploys_dir.mkdir(parents=True, exist_ok=True)
    compose_text = render_compose_yaml(
        target,
        forge_kind=forge_kind,
        include_forge=True,
        port=chosen_port,
        public_host=public_host,
        container_runners=container_runners,
        with_docker=with_docker,
        gitea_version=versions.get("gitea", ""),
        gitea_runner_version=versions.get("gitea_runner", ""),
        gitlab_runner_version=versions.get("gitlab_runner", ""),
        require_signin_view=require_signin_view,
    )
    _write_private_text(target.directory / "compose.yaml", compose_text)

    target.write_meta(
        {
            "name": target.name,
            "mode": "docker",
            "forge": forge_kind,
            "port": chosen_port,
            "url": url,
            "org": org,
            "cache": cache,
            "with_docker": with_docker,
        }
    )

    forge_svc = "gitea" if forge_kind == "gitea" else "gitlab"
    started_forge = _compose(target, "up", "-d", "--wait", forge_svc)
    if started_forge.code != 0:
        fail(
            f"lodge {target.name}: {forge_svc} container failed to start:"
            f"\n{started_forge.stdout}{started_forge.stderr}"
        )
    _wait_for_health(url, forge_kind=forge_kind, lodge_name=target.name)

    token = (
        _bootstrap_docker_gitlab(target, url)
        if forge_kind == "gitlab"
        else _bootstrap_docker_gitea(target, url)
    )
    forge = FORGE_FACTORY(forge_kind, url, token)
    try:
        forge.admin.ensure_org(org)
    except ForgeError as error:
        fail(f"lodge {target.name}: admin org seeding failed: {error}")

    # Mint runner registration tokens via Forge.admin and launch runners.
    if container_runners:
        try:
            reg_token = (
                forge.admin.runner_registration_token() if forge_kind == "gitea" else ""
            )
        except ForgeError as error:
            fail(f"lodge {target.name}: runner token mint failed: {error}")
        services = [f"runner-{num:02d}" for num, _s, _l in container_runners]
        env = {**dict(os.environ), "LODGE_RUNNER_TOKEN": reg_token}
        started_runners = _compose(target, "up", "-d", "--build", *services, env=env)
        if started_runners.code != 0:
            fail(
                f"lodge {target.name}: container runners failed to start:"
                f"\n{started_runners.stdout}{started_runners.stderr}"
            )
        if forge_kind == "gitlab":
            for num, _spec, _label in container_runners:
                try:
                    gl_tok = forge.admin.runner_registration_token()
                except ForgeError as error:
                    fail(f"lodge {target.name}: gitlab runner token failed: {error}")
                _register_container_gitlab_runner(
                    target,
                    f"runner-{num:02d}",
                    port=chosen_port,
                    registration_token=gl_tok,
                )

    if host_runners:
        from livery.lodge._host import start_host_gitea_runner

        for num, spec, _label in host_runners:
            try:
                reg = forge.admin.runner_registration_token()
            except ForgeError as error:
                fail(f"lodge {target.name}: runner token mint failed: {error}")
            if forge_kind == "gitlab":
                exe = BINARY(
                    target,
                    "gitlab_runner",
                    host=spec.arch,
                    offline=offline,
                )
                _start_host_gitlab_runner(
                    target,
                    exe,
                    num,
                    url,
                    reg,
                    spec,
                    with_docker=with_docker,
                )
            else:
                exe = BINARY(
                    target,
                    "gitea_runner",
                    host=spec.arch,
                    offline=offline,
                )
                start_host_gitea_runner(
                    target,
                    exe,
                    num,
                    url,
                    reg,
                    spec=spec,
                    with_docker=with_docker,
                )

    preview_url, preview_port, _preview_pid = start_preview(target)

    labels = [label for _num, _spec, label in indexed_labels]
    if forge_kind == "gitlab" and labels:
        _ensure_gitlab_runner_tags(url, token, labels)
    hosts = tuple(dict.fromkeys(spec.arch for spec in specs)) or (this_host(),)
    target.write_meta(
        {
            "name": target.name,
            "mode": "docker",
            "forge": forge_kind,
            "port": chosen_port,
            "preview_port": preview_port,
            "url": url,
            "org": org,
            "cache": cache,
            "runners": [spec.raw for spec in specs],
            "labels": labels,
            "with_docker": with_docker,
        }
    )

    if seed_config:
        config_toml = render_workshop_config(
            target.name,
            forge_kind=forge_kind,
            url=url,
            owner=org,
            runners=labels,
            hosts=hosts,
            local_root=str(target.deploys_dir),
            local_url=preview_url,
        )
        seed_workshop_config(target, forge, config_toml, push_remote=push_config)
    print(
        f"  {target.name}: {forge_kind} {url}, preview {preview_url},"
        f" docker mode, {len(labels)} runner(s)"
    )
    for label in labels:
        print(f"  {target.name}: runner {label}")
    return forge


def _stop_host_runner_pids(target: Lodge) -> list[str]:
    lines: list[str] = []
    for pid_file in pid_files(target):
        if pid_file.name != "runner.pid":
            continue
        pid = read_pid(pid_file)
        if pid and ALIVE(pid):
            went = STOP(pid)
            lines.append(
                f"  {target.name}: host runner {pid}"
                f" {'stopped' if went else 'did not stop'}"
            )
        pid_file.unlink(missing_ok=True)
    return lines


def down_docker(target: Lodge) -> list[str]:
    """Stop Docker containers, preview server, and host runners of *target*."""
    lines = _stop_host_runner_pids(target)
    lines.extend(stop_preview(target))
    if (target.directory / "compose.yaml").is_file():
        res = _compose(target, "stop")
        if res.code != 0:
            fail(
                f"lodge {target.name}: docker compose stop failed:"
                f"\n{res.stdout}{res.stderr}"
            )
        lines.append(f"  {target.name}: containers stopped")
    if not lines:
        lines.append(f"  {target.name}: nothing was running")
    return lines


def remove_docker_resources(target: Lodge) -> list[str]:
    """Tear down compose containers, volumes, preview server, and host runners."""
    from livery.lodge._proc import remove_tree

    lines = _stop_host_runner_pids(target)
    lines.extend(stop_preview(target))
    if sys.platform == "win32" and target.runners_dir.is_dir():
        for home in sorted(target.runners_dir.iterdir()):
            if home.is_dir():
                external = _gitlab_builds_dir(home)
                if external.is_dir() and not external.is_relative_to(target.directory):
                    remove_tree(external)
    if (target.directory / "compose.yaml").is_file():
        res = _compose(target, "down", "--volumes", "--remove-orphans")
        if res.code != 0:
            fail(
                f"lodge {target.name}: docker compose down failed:"
                f"\n{res.stdout}{res.stderr}"
            )
        lines.append(f"  {target.name}: containers and volumes removed")
    return lines


def restart_runners_docker(
    target: Lodge,
    *,
    runner: int | None = None,
    offline: bool = False,
) -> list[str]:
    """Restart container or host runners of *target* without restarting the forge."""
    lines: list[str] = []
    has_compose = (target.directory / "compose.yaml").is_file()
    raw_runners = target.meta().get("runners", ())
    specs = (
        tuple(str(item) for item in raw_runners)
        if isinstance(raw_runners, list)
        else ()
    )
    total = max(len(specs), len(target.runner_labels))
    if runner is not None and (runner < 1 or runner > total):
        fail(f"{target.name}: runner {runner:02d} is not registered")
    indices = [runner] if runner is not None else list(range(1, total + 1))

    with_docker = bool(target.meta().get("with_docker", False))
    for idx in indices:
        home = target.runner_dir(idx)
        pid_file = home / "runner.pid"
        if (home / ".runner").is_file() or (home / "config.toml").is_file():
            pid = read_pid(pid_file)
            if pid and ALIVE(pid):
                STOP(pid)
            pid_file.unlink(missing_ok=True)
            spec_str = specs[idx - 1] if idx - 1 < len(specs) else "host"
            from livery.lodge._runners import parse_runners

            spec = parse_runners(spec_str, default_cache=target.cache_mode)[0]
            if target.forge_kind == "gitlab":
                exe = BINARY(
                    target,
                    "gitlab_runner",
                    host=spec.arch,
                    offline=offline,
                )
                label, new_pid = _start_host_gitlab_runner(
                    target,
                    exe,
                    idx,
                    target.url,
                    "",
                    spec,
                    with_docker=with_docker,
                )
            else:
                from livery.lodge._host import start_host_gitea_runner

                exe = BINARY(
                    target,
                    "gitea_runner",
                    host=spec.arch,
                    offline=offline,
                )
                label, new_pid = start_host_gitea_runner(
                    target,
                    exe,
                    idx,
                    target.url,
                    "",
                    spec=spec,
                    with_docker=with_docker,
                )
            lines.append(f"  {target.name}: runner {label} restarted (pid {new_pid})")
        elif has_compose:
            svc = f"runner-{idx:02d}"
            res = _compose(target, "restart", svc)
            if res.code != 0:
                fail(
                    f"lodge {target.name}: docker compose restart {svc} failed:"
                    f"\n{res.stdout}{res.stderr}"
                )
            lines.append(f"  {target.name}: container runner {svc} restarted")
    if not lines:
        fail(f"{target.name}: no runners registered; run `lodge.up` first")
    return lines


def docker_running_summary(target: Lodge) -> str:
    """Return a concise container/process running summary for ``fm lodge.ls``."""
    running = 0
    total = 0
    if (target.directory / "compose.yaml").is_file():
        res = _compose(target, "ps", "-a", "--format", "{{.State}}", timeout=10.0)
        if res.code == 0 and res.stdout.strip():
            states = [line.strip() for line in res.stdout.splitlines() if line.strip()]
            total += len(states)
            running += sum(1 for state in states if state.lower() == "running")
    host_pids = [p for p in pid_files(target) if p.name == "runner.pid"]
    total += len(host_pids)
    running += sum(1 for p in host_pids if ALIVE(read_pid(p)))
    return f"{running}/{total} service(s) running"


def has_compose_file(target: Lodge) -> bool:
    """Return True if *target* owns a generated ``compose.yaml``."""
    return (target.directory / "compose.yaml").is_file()


def docker_logs(
    target: Lodge,
    *,
    service: str = "all",
    lines: int = 50,
    follow: bool = False,
) -> list[str]:
    """Return (or stream when *follow*) Docker Compose logs for *target*."""
    if not has_compose_file(target):
        return []
    args: list[str] = ["logs", f"--tail={lines}"]
    if follow:
        args.append("-f")
    if service == "forge":
        args.append(target.forge_kind or "gitea")
    elif service == "runner":
        # Container runner services are named runner-01, runner-02, ...
        compose_text = (target.directory / "compose.yaml").read_text("utf-8")
        runner_svcs = [
            line.strip().rstrip(":")
            for line in compose_text.splitlines()
            if line.startswith("  runner-") and line.strip().endswith(":")
        ]
        if not runner_svcs:
            return []
        args.extend(runner_svcs)
    res = _compose(target, *args, timeout=None if follow else 30.0)
    if res.code != 0:
        fail(
            f"lodge {target.name}: docker compose logs failed:"
            f"\n{res.stdout}{res.stderr}"
        )
    text = res.stdout or res.stderr
    return text.splitlines()


def any_container_runner(specs: Sequence[RunnerSpec]) -> bool:
    """Return True if *specs* requests at least one container runner."""
    return has_container_runners(specs)
