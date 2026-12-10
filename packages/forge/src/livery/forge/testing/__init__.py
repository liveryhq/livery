"""What every consumer tests against: the verified fake and the fixtures.

Three pieces, one purpose: forge-touching code proves itself without a
forge.

- livery.forge.testing.FakeForge answers the whole protocol from
  memory and injects known forge quirks deterministically through
  livery.forge.testing.Faults.
- livery.forge.testing.SCENARIOS is the one conformance suite. It runs
  against the fake and against every real backend, unchanged, through
  a per-backend livery.forge.testing.ForgeDriver; the fake passing it
  is what makes the fake worth testing against.
- livery.forge.testing.Cassette records real HTTP exchanges once and
  replays them forever, secrets scrubbed, so backend tests gate every
  merge without a network.
"""

from __future__ import annotations

from pathlib import Path

from livery.forge.testing._cassette import (
    FORMAT,
    REDACTED,
    VOLATILE,
    Cassette,
    CassetteError,
    Exchange,
    RecordingOpener,
    ReplayOpener,
    UrlOpener,
)
from livery.forge.testing._conformance import (
    SCENARIOS,
    ForgeDriver,
    Outcome,
    Scenario,
)
from livery.forge.testing._fake import FakeDriver, FakeForge, Faults

__all__ = [
    "FORMAT",
    "REDACTED",
    "SCENARIOS",
    "VOLATILE",
    "Cassette",
    "CassetteError",
    "Exchange",
    "FakeDriver",
    "FakeForge",
    "Faults",
    "ForgeDriver",
    "Outcome",
    "RecordingOpener",
    "ReplayOpener",
    "Scenario",
    "UrlOpener",
    "lodge_credentials",
    "lodge_envs_dir",
    "shared_env_path",
]


def shared_env_path() -> Path:
    """The machine's own shared env file: the one live read a test may make.

    A test that needs host-level credentials names this file by design
    and skips without it; every other read of the runner's directories
    goes through footman, whose pytest plugin points them at a temporary
    directory for the session.
    """
    import os

    home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(home) / "footman" / ".repo.shared.env"


def lodge_envs_dir() -> Path:
    """Directory holding named lodge records (``<data_dir>/lodge/envs``).

    Reads the machine's own data directory directly (``XDG_DATA_HOME``
    or ``~/.local/share`` on POSIX, ``LOCALAPPDATA`` on Windows) so
    live conformance suites locate lodges created by ``fm lodge.up``
    without depending on ``livery-lodge`` or being redirected by
    footman's pytest isolation.
    """
    import os
    import sys

    if sys.platform == "win32":
        base = Path(
            os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        )
    else:
        base = Path(
            os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        )
    return base / "footman" / "lodge" / "envs"


def _read_lodge_record(directory: Path, kind: str) -> dict[str, str]:
    """Read URL and token for *kind* from one lodge directory, or empty dict."""
    import tomllib

    meta_file = directory / "lodge.toml"
    env_file = directory / "env"
    if not meta_file.is_file() or not env_file.is_file():
        return {}
    try:
        meta = tomllib.loads(meta_file.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    if not isinstance(meta, dict) or str(meta.get("forge", "")) != kind:
        return {}
    url = str(meta.get("url", "")).strip()
    if not url:
        return {}
    token = ""
    try:
        for line in env_file.read_text("utf-8").splitlines():
            if "=" in line and not line.startswith("#"):
                key, _, value = line.partition("=")
                if key.strip() == "FORGE_TOKEN":
                    token = value.strip()
                    break
    except OSError:
        return {}
    if not token:
        return {}
    prefix = "GITEA" if kind == "gitea" else "GITLAB"
    result = {f"{prefix}_URL": url, f"{prefix}_TOKEN": token}
    labels = meta.get("labels")
    if isinstance(labels, list) and labels and str(labels[0]).strip():
        result[f"{prefix}_RUNNER_LABEL"] = str(labels[0]).strip()
    return result


def lodge_credentials(
    kind: str,
    *,
    name: str = "",
    envs_dir: Path | None = None,
) -> dict[str, str]:
    """Read live credentials for *kind* (``gitea`` or ``gitlab``) from a lodge record.

    Looks up the named lodge (*name* or ``FORGE_CONFORMANCE_LODGE``);
    when unnamed, checks ``conformance-<kind>``, ``conformance``, and
    then any recorded lodge matching *kind* under ``lodge_envs_dir()``.
    Returns an empty dict when no matching lodge record exists, so live
    conformance suites skip cleanly.
    """
    import os

    root = lodge_envs_dir() if envs_dir is None else envs_dir
    if not root.is_dir():
        return {}
    requested = name or os.environ.get("FORGE_CONFORMANCE_LODGE", "").strip()
    if requested:
        return _read_lodge_record(root / requested, kind)
    candidates: list[Path] = [
        root / f"conformance-{kind}",
        root / "conformance",
    ]
    seen = {path.name for path in candidates}
    for child in sorted(root.iterdir(), key=lambda path: path.name):
        if child.is_dir() and child.name not in seen:
            candidates.append(child)
    for candidate in candidates:
        found = _read_lodge_record(candidate, kind)
        if found:
            return found
    return {}
