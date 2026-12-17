"""Runner specifications, opt-in emulation rules, and mixed-mode networking."""

from __future__ import annotations

import ipaddress
import shutil
import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

import livery.footman as footman
from livery.footman import fail
from livery.lodge._tools import this_host

#: Valid container runner architectures.
CONTAINER_ARCHES: tuple[str, ...] = ("linux-arm", "linux-x64")

#: Supported host-emulated architectures (Rosetta on Apple Silicon).
HOST_EMULATED_ARCHES: tuple[str, ...] = ("macos-x64",)


@dataclass(frozen=True)
class RunnerSpec:
    """One runner requested via ``--runners``.

    Attributes:
        kind: ``"host"`` (local host process) or ``"container"`` (Docker container).
        arch: Target toolroom host key (for example ``"macos-arm"``, ``"macos-x64"``,
            ``"linux-arm"``, ``"linux-x64"``).
        emulated: True when *arch* differs from the machine's native architecture
            (Rosetta on Apple Silicon or cross-arch Docker emulation).
        raw: Normalized token spelling (for example ``"host"``, ``"host:macos-x64"``,
            ``"container:linux-arm"``, ``"container:linux-x64"``).
    """

    kind: Literal["host", "container"]
    arch: str
    emulated: bool
    raw: str

    @property
    def docker_platform(self) -> str:
        """Docker ``platform:`` value when explicitly constrained, else empty."""
        if self.kind != "container":
            return ""
        if self.arch == "linux-x64":
            return "linux/amd64"
        if self.arch == "linux-arm":
            return "linux/arm64"
        return ""

    @property
    def cache_suffix(self) -> str:
        """Subdirectory suffix isolating foreign-arch tool stores from native ones."""
        return f"-{self.arch}" if self.emulated or self.kind == "container" else ""


def _native_container_arch(native_host: str) -> str:
    return "linux-arm" if native_host.endswith("-arm") else "linux-x64"


def parse_runners(spec: str, *, native_host: str = "") -> tuple[RunnerSpec, ...]:
    """Parse ``--runners`` specification into an ordered tuple of `RunnerSpec` items.

    Accepted shapes (comma-separated, optional ``*<n>`` multiplier with ``n >= 1``):
    - ``host`` — native host runner (default).
    - ``host:macos-x64`` — Apple Silicon Rosetta runner (refuses on non-``macos-arm``).
    - ``container`` — native-arch Linux container runner (no forced amd64 emulation).
    - ``container:linux-arm`` — arm64 Linux container runner.
    - ``container:linux-x64`` — x86_64 Linux container runner.
    """
    current_host = native_host or this_host()
    native_linux = _native_container_arch(current_host)
    parsed: list[RunnerSpec] = []

    for token in (part.strip() for part in spec.split(",")):
        if not token:
            continue
        shape, _, count = token.partition("*")
        times = 1
        if count:
            if not count.isdigit() or int(count) < 1:
                fail(
                    f"--runners: {token!r} must use a positive integer multiplier"
                    " (for example host*2 or container:linux-arm*2)"
                )
            times = int(count)

        kind_part, sep, arch_part = shape.partition(":")
        if kind_part == "host":
            if not sep:
                item = RunnerSpec(
                    kind="host",
                    arch=current_host,
                    emulated=False,
                    raw="host",
                )
            elif arch_part == current_host:
                item = RunnerSpec(
                    kind="host",
                    arch=current_host,
                    emulated=False,
                    raw=f"host:{current_host}",
                )
            elif arch_part == "macos-x64":
                if current_host != "macos-arm":
                    fail(
                        "--runners: host:macos-x64 (Rosetta) requires an Apple"
                        f" Silicon (macos-arm) host; this machine is {current_host}"
                    )
                item = RunnerSpec(
                    kind="host",
                    arch="macos-x64",
                    emulated=True,
                    raw="host:macos-x64",
                )
            else:
                fail(
                    f"--runners: unsupported host runner arch {arch_part!r};"
                    f" use 'host' ({current_host}) or 'host:macos-x64' on Apple Silicon"
                )
        elif kind_part == "container":
            if not sep:
                item = RunnerSpec(
                    kind="container",
                    arch=native_linux,
                    emulated=False,
                    raw=f"container:{native_linux}",
                )
            elif arch_part in CONTAINER_ARCHES:
                item = RunnerSpec(
                    kind="container",
                    arch=arch_part,
                    emulated=(arch_part != native_linux),
                    raw=f"container:{arch_part}",
                )
            else:
                valid = ", ".join(CONTAINER_ARCHES)
                fail(
                    f"--runners: unsupported container arch {arch_part!r};"
                    f" use one of {valid}"
                )
        else:
            fail(
                f"--runners names {shape!r}; use 'host', 'host:macos-x64',"
                " 'container', 'container:linux-arm', or 'container:linux-x64'"
            )
        parsed.extend([item] * times)

    if not parsed:
        fail("--runners names no runner; the default is one host runner")
    return tuple(parsed)


def _host_docker_internal_resolves() -> bool:
    try:
        socket.getaddrinfo("host.docker.internal", None)
        return True
    except OSError:
        return False


#: Testable seam reporting whether the host OS resolves ``host.docker.internal``.
HOST_DOCKER_INTERNAL_RESOLVES: Callable[[], bool] = _host_docker_internal_resolves


def _can_bind_host(ip: str) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((ip, 0))
        return True
    except OSError:
        return False


def _discover_docker_bridge_ip() -> str:
    """Return the host-bindable Docker bridge gateway IP, or empty if unavailable."""
    exe = shutil.which("docker")
    if not exe:
        return ""
    res = footman.run(
        [
            exe,
            "network",
            "inspect",
            "bridge",
            "--format",
            "{{(index .IPAM.Config 0).Gateway}}",
        ],
        nofail=True,
        timeout=5.0,
    )
    if res.code != 0:
        return ""
    candidate = res.stdout.strip()
    if not candidate:
        return ""
    try:
        ipaddress.IPv4Address(candidate)
    except ValueError:
        return ""
    return candidate if _can_bind_host(candidate) else ""


#: Testable seam discovering a host-bindable Docker bridge gateway IP.
DOCKER_BRIDGE_IP: Callable[[], str] = _discover_docker_bridge_ip


def has_container_runners(specs: Sequence[RunnerSpec]) -> bool:
    """Return True if any runner in *specs* runs inside Docker."""
    return any(spec.kind == "container" for spec in specs)


def has_host_runners(specs: Sequence[RunnerSpec]) -> bool:
    """Return True if any runner in *specs* runs directly on the host."""
    return any(spec.kind == "host" for spec in specs)


def needs_mixed_networking(mode: str, specs: Sequence[RunnerSpec]) -> bool:
    """Return True when forge and runner(s) cross the host/container boundary."""
    return (mode == "host" and has_container_runners(specs)) or (
        mode == "docker" and has_host_runners(specs)
    )


def forge_bind_and_public_host(
    mode: str, specs: Sequence[RunnerSpec]
) -> tuple[str, str]:
    """Return ``(bind_host, public_host)`` for a lodge forge.

    - Pure host lodges bind ``127.0.0.1`` and advertise ``localhost``.
    - Docker lodges publish on ``127.0.0.1`` only (container runners connect
      over the internal compose network; host runners connect on loopback) and
      advertise ``host.docker.internal`` when the host resolves it, else
      ``localhost``.
    - Host forges with container runners bind the host-bindable Docker bridge
      IP when discoverable (avoiding an all-interface bind on Linux) and fall
      back to ``0.0.0.0`` only when Docker runs inside an isolated VM without a
      host-bindable bridge address.
    """
    if mode == "host" and not has_container_runners(specs):
        return "127.0.0.1", "localhost"
    if mode == "docker":
        public = (
            "host.docker.internal" if HOST_DOCKER_INTERNAL_RESOLVES() else "localhost"
        )
        return "127.0.0.1", public
    bridge_ip = DOCKER_BRIDGE_IP()
    if bridge_ip:
        return bridge_ip, bridge_ip
    if HOST_DOCKER_INTERNAL_RESOLVES():
        return "0.0.0.0", "host.docker.internal"
    return "0.0.0.0", "localhost"
