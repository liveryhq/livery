"""Contract reader and validation for ``[observatory]`` in ``workshop.toml``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from livery.footman import fail
from livery.workshop_sdk import (
    SdkError,
    answer,
    is_host_bound,
    load_standalone_contract,
)


def read_contract(root: Path) -> dict[str, Any]:
    """Read *root*'s workspace contract via the bound SDK host or standalone."""
    if (
        is_host_bound()
        and Path(str(answer("workshop.workspace-dir"))).resolve() == root.resolve()
    ):
        raw = answer("workshop.contract")
        return dict(raw) if isinstance(raw, Mapping) else {}
    if not (root / "workshop.toml").is_file():
        return {}
    try:
        return load_standalone_contract(str(root))
    except SdkError as err:
        fail(str(err))


#: Default built static directory emitted by ``fm observatory.build``.
DEFAULT_OUTPUT = ".workshop/observatory/dist"

#: Default number of recent CI run records included in an Observatory snapshot.
DEFAULT_WINDOW = 25

#: Default standard GitHub Actions per-minute Linux runner rate (USD).
DEFAULT_RATE_LINUX = 0.006

#: Default standard GitHub Actions per-minute Windows runner rate (USD).
DEFAULT_RATE_WINDOWS = 0.010

#: Default standard GitHub Actions per-minute macOS runner rate (USD).
DEFAULT_RATE_MACOS = 0.062


@dataclass(frozen=True)
class ObservatoryRates:
    """Per-minute runner rate card (USD) for shadow billing and savings estimates.

    Attributes:
        linux: Per-minute Linux runner cost in USD.
        windows: Per-minute Windows runner cost in USD.
        macos: Per-minute macOS runner cost in USD.
    """

    linux: float = DEFAULT_RATE_LINUX
    windows: float = DEFAULT_RATE_WINDOWS
    macos: float = DEFAULT_RATE_MACOS


@dataclass(frozen=True)
class ObservatoryConfig:
    """Resolved ``[observatory]`` workspace configuration.

    Attributes:
        enabled: Whether Observatory static builds and index updates are active.
        output: Relative or absolute directory where static assets are written.
        window: Maximum recent CI runs retained in the compiled snapshot.
        title: Optional header display title override.
        oauth_client_id: Optional OAuth client ID for browser sign-in (GitHub
            App / OAuth App, GitLab public PKCE app, or Gitea public PKCE app).
        rates: Per-minute runner rate card for paid-tier cost comparisons.
        rates_explicit: Whether ``[observatory.rates]`` was explicitly declared.
    """

    enabled: bool = True
    output: str = DEFAULT_OUTPUT
    window: int = DEFAULT_WINDOW
    title: str = ""
    oauth_client_id: str = ""
    rates: ObservatoryRates = field(default_factory=ObservatoryRates)
    rates_explicit: bool = False


def _read_rate(raw: Mapping[str, object], key: str, default: float) -> float:
    val = raw.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int | float):
        fail(f"[observatory.rates] {key}: expected a non-negative number, got {val!r}")
    num = float(val)
    if num < 0.0:
        fail(f"[observatory.rates] {key}: must be >= 0, got {num}")
    return num


def read_observatory_config(root: Path) -> ObservatoryConfig:
    """Read and validate ``[observatory]`` from *root*'s workspace contract."""
    contract = read_contract(root)
    raw_tbl = contract.get("observatory")
    if not isinstance(raw_tbl, Mapping):
        return ObservatoryConfig()

    enabled_raw = raw_tbl.get("enabled", True)
    if not isinstance(enabled_raw, bool):
        fail(f"[observatory] enabled: expected a boolean, got {enabled_raw!r}")

    output_raw = raw_tbl.get("output", DEFAULT_OUTPUT)
    if not isinstance(output_raw, str) or not output_raw.strip():
        fail("[observatory] output: expected a non-empty directory path string")
    output = output_raw.strip()

    window_raw = raw_tbl.get("window", DEFAULT_WINDOW)
    if (
        isinstance(window_raw, bool)
        or not isinstance(window_raw, int)
        or window_raw < 1
    ):
        fail(f"[observatory] window: expected an integer >= 1, got {window_raw!r}")

    title_raw = raw_tbl.get("title", "")
    if not isinstance(title_raw, str):
        fail(f"[observatory] title: expected a string, got {title_raw!r}")

    oauth_raw = raw_tbl.get("oauth-client-id", "")
    if not isinstance(oauth_raw, str):
        fail(f"[observatory] oauth-client-id: expected a string, got {oauth_raw!r}")

    rates_raw = raw_tbl.get("rates")
    rates = ObservatoryRates()
    if rates_raw is not None:
        if not isinstance(rates_raw, Mapping):
            fail("[observatory] rates: expected a table of per-minute rates")
        rates = ObservatoryRates(
            linux=_read_rate(rates_raw, "linux", DEFAULT_RATE_LINUX),
            windows=_read_rate(rates_raw, "windows", DEFAULT_RATE_WINDOWS),
            macos=_read_rate(rates_raw, "macos", DEFAULT_RATE_MACOS),
        )

    return ObservatoryConfig(
        enabled=enabled_raw,
        output=output,
        window=window_raw,
        title=title_raw.strip(),
        oauth_client_id=oauth_raw.strip(),
        rates=rates,
        rates_explicit=rates_raw is not None,
    )
