"""Time-bounded degraded mode for bypassing an outaged CI runner platform.

A repository administrator sets ``LIVERY_SKIP_RUNNERS`` via ``fm ci.degrade``
(stored as a plaintext forge CI variable) with comma-separated
``<runner>@<iso-utc-expiry>`` entries, capped at 24 hours. Expired entries are
ignored automatically so an outage window never lingers past its TTL, and at
least one configured runner always remains active.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from livery.workshop._contract import load_contract

#: Forge CI variable and environment variable name holding degraded runners.
SKIP_RUNNERS_VAR = "LIVERY_SKIP_RUNNERS"

#: Hard upper bound on a single degraded-mode TTL window, in hours.
MAX_DEGRADE_HOURS = 24

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([mhd])\s*$", re.IGNORECASE)
_RUNNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _utc_now(now: datetime | None = None) -> datetime:
    """Return *now* normalised to UTC, or the current UTC wall time."""
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


@dataclass(frozen=True)
class DegradedRunner:
    """One active runner bypass with its UTC expiration time.

    Attributes:
        runner: Runner label listed in ``[ci] runners`` (e.g. ``macos-latest``).
        expires_at: Timezone-aware UTC moment after which the bypass expires.
    """

    runner: str
    expires_at: datetime

    def __post_init__(self) -> None:
        if self.expires_at.tzinfo is None:
            object.__setattr__(self, "expires_at", self.expires_at.replace(tzinfo=UTC))
        else:
            object.__setattr__(self, "expires_at", self.expires_at.astimezone(UTC))

    def format_expiry(self) -> str:
        """Render ``expires_at`` as canonical UTC ISO 8601 (``...Z``)."""
        return self.expires_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def remaining(self, *, now: datetime | None = None) -> timedelta:
        """Time remaining until expiry, clamped at zero."""
        current = _utc_now(now)
        delta = self.expires_at - current
        return delta if delta > timedelta(0) else timedelta(0)


def parse_duration(spec: str) -> timedelta:
    """Parse a human TTL duration such as ``"30m"``, ``"4h"``, ``"12h"``, or ``"1d"``.

    Refuses invalid formats, non-positive values, and durations exceeding
    `MAX_DEGRADE_HOURS` (24 hours).

    Raises:
        ValueError: When *spec* is invalid, ``<= 0``, or exceeds 24 hours.
    """
    matched = _DURATION_RE.match(spec)
    if matched is None:
        raise ValueError(
            f"invalid duration {spec!r}: use a positive integer with unit m, h, or d"
            " (for example 30m, 4h, 1d)"
        )
    amount = int(matched.group(1))
    unit = matched.group(2).lower()
    if amount <= 0:
        raise ValueError(f"duration {spec!r} must be greater than zero")
    if unit == "m":
        delta = timedelta(minutes=amount)
    elif unit == "h":
        delta = timedelta(hours=amount)
    else:
        delta = timedelta(days=amount)
    cap = timedelta(hours=MAX_DEGRADE_HOURS)
    if delta > cap:
        raise ValueError(
            f"duration {spec!r} exceeds the {MAX_DEGRADE_HOURS}h maximum safety cap"
        )
    return delta


def format_duration(delta: timedelta) -> str:
    """Format *delta* concisely for human output (e.g. ``3h 45m``, ``20m``, ``<1m``)."""
    total_seconds = int(delta.total_seconds())
    if total_seconds <= 0:
        return "0m"
    if total_seconds < 60:
        return "<1m"
    total_minutes = total_seconds // 60
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    return f"{minutes}m"


def parse_degraded_runners(
    raw: str,
    *,
    now: datetime | None = None,
    warn: Callable[[str], None] | None = None,
) -> tuple[DegradedRunner, ...]:
    """Parse *raw* ``LIVERY_SKIP_RUNNERS`` text into active `DegradedRunner` entries.

    Expected format: comma-separated ``<runner>@<iso-utc-expiry>`` tokens
    (for example ``macos-latest@2026-12-09T02:00:00Z``). Expired entries
    (``expires_at <= now``) are ignored silently; malformed tokens are ignored
    with a warning. Duplicate runner names keep the later expiry.
    """
    if not raw or not raw.strip():
        return ()
    current = _utc_now(now)
    emit = print if warn is None else warn
    by_runner: dict[str, DegradedRunner] = {}
    for piece in raw.split(","):
        token = piece.strip()
        if not token:
            continue
        if "@" not in token:
            emit(
                f"  warning: ignoring malformed {SKIP_RUNNERS_VAR} entry {token!r}"
                " (expected <runner>@<iso-utc-expiry>)"
            )
            continue
        runner, stamp = token.split("@", 1)
        runner = runner.strip()
        stamp = stamp.strip()
        if not runner or not _RUNNER_RE.match(runner) or not stamp:
            emit(
                f"  warning: ignoring malformed {SKIP_RUNNERS_VAR} entry {token!r}"
                " (expected <runner>@<iso-utc-expiry>)"
            )
            continue
        try:
            expires_at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            emit(
                f"  warning: ignoring malformed {SKIP_RUNNERS_VAR} entry {token!r}"
                " (invalid ISO 8601 timestamp)"
            )
            continue
        if expires_at.tzinfo is None:
            emit(
                f"  warning: ignoring malformed {SKIP_RUNNERS_VAR} entry {token!r}"
                " (timestamp must carry a UTC/timezone offset)"
            )
            continue
        expires_utc = expires_at.astimezone(UTC)
        if expires_utc <= current:
            continue
        existing = by_runner.get(runner)
        if existing is None or expires_utc > existing.expires_at:
            by_runner[runner] = DegradedRunner(runner=runner, expires_at=expires_utc)
    return tuple(by_runner[name] for name in sorted(by_runner))


def format_degraded_runners(entries: Sequence[DegradedRunner]) -> str:
    """Format *entries* into canonical comma-separated ``<runner>@<iso-utc>`` form."""
    by_runner: dict[str, DegradedRunner] = {}
    for entry in entries:
        existing = by_runner.get(entry.runner)
        if existing is None or entry.expires_at > existing.expires_at:
            by_runner[entry.runner] = entry
    return ",".join(
        f"{entry.runner}@{entry.format_expiry()}"
        for _name, entry in sorted(by_runner.items())
    )


def configured_runners(root: Path) -> tuple[str, ...]:
    """Runner labels declared in ``[ci] runners`` at *root* (default ubuntu-latest)."""
    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return ("ubuntu-latest",)
    contract = load_contract(contract_path)
    ci = contract.get("ci") or {}
    raw = ci.get("runners") or ["ubuntu-latest"]
    return tuple(str(runner) for runner in raw)


def apply_degraded_runners(
    runners: Sequence[str],
    degraded: Sequence[DegradedRunner],
    *,
    warn: Callable[[str], None] | None = None,
) -> tuple[list[str], tuple[DegradedRunner, ...]]:
    """Filter *degraded* runners out of *runners*, refusing to leave zero runners.

    Returns ``(kept_runners, skipped_entries)``. When *degraded* would remove
    every runner in *runners*, preserves ``runners[0]`` and emits a warning.
    """
    if not runners or not degraded:
        return list(runners), ()
    emit = print if warn is None else warn
    by_name = {entry.runner: entry for entry in degraded}
    remaining = [runner for runner in runners if runner not in by_name]
    if not remaining:
        kept_first = runners[0]
        emit(
            f"WARNING: degraded mode — refusing to skip all runners;"
            f" keeping {kept_first} active"
        )
        remaining = [kept_first]
    kept_set = set(remaining)
    skipped = tuple(
        by_name[runner]
        for runner in runners
        if runner in by_name and runner not in kept_set
    )
    return remaining, skipped


def active_degraded_runners(
    root: Path,
    *,
    environ: Mapping[str, str] | None = None,
    now: datetime | None = None,
    warn: Callable[[str], None] | None = None,
) -> tuple[DegradedRunner, ...]:
    """Active degraded runners for *root* from ``LIVERY_SKIP_RUNNERS``.

    Filters parsed, non-expired entries to runners listed in ``[ci] runners``,
    and never allows skipping all configured runners (preserving ``runners[0]``
    with a warning when every configured runner is marked degraded).
    """
    env = os.environ if environ is None else environ
    raw = env.get(SKIP_RUNNERS_VAR, "")
    if not raw:
        return ()
    parsed = parse_degraded_runners(raw, now=now, warn=warn)
    if not parsed:
        return ()
    runners = configured_runners(root)
    contract_path = root / "workshop.toml"
    opt_runners: tuple[str, ...] = ()
    if contract_path.is_file():
        from livery.workshop._runners import optional_runners

        ci = load_contract(contract_path).get("ci") or {}
        opt_runners = optional_runners(ci)
    allowed = set(runners) | set(opt_runners)
    matched = tuple(entry for entry in parsed if entry.runner in allowed)
    if not matched:
        return ()
    default_matched = tuple(entry for entry in matched if entry.runner in set(runners))
    opt_matched = tuple(entry for entry in matched if entry.runner in set(opt_runners))
    _kept, skipped_default = apply_degraded_runners(runners, default_matched, warn=warn)
    return (*skipped_default, *opt_matched)


def is_degradable_run(event: str, ref: str = "") -> bool:
    """Whether a CI run (*event*, *ref*) honours ``LIVERY_SKIP_RUNNERS``.

    Pull requests, batched merge-queue push runs (``livery-queue/**``), and
    ``main`` pushes may bypass degraded runners; tag pushes, other branches,
    scheduled runs, and manual dispatches always ignore degraded mode.
    """
    if event == "pull_request":
        return True
    if event == "push" and ref:
        if ref in ("main", "refs/heads/main"):
            return True
        from livery.workshop._proved import is_queue_branch

        return is_queue_branch(ref)
    return False
