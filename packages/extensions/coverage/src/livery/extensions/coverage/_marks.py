"""The coverage marks: a package's high-water mark, and how it moves.

A package whose contract declares ``[coverage] floor = "auto-ratchet"``
is judged against the mark recorded on the CI state store instead of a
committed number. Enforcement passes at the mark minus the package's
epsilon (``[coverage] epsilon``, in percentage points, 0.5 when
absent), and the mark ratchets up only when a run clears it by more than
epsilon, so the scheduling wobble of a parallel suite neither fails the
gate nor moves the mark. The first run records the mark and never
judges; a store that cannot be read falls open with its reason and
never writes, since a write from an unread state would erase the marks
it could not see.

Lowering a mark is an explicit act: ``fm coverage.accept`` writes a
dated, reasoned row, and the gate judges from it. Every row names the
run or the person that wrote it, so the trail of a package's floor is
readable on the store. Reach for [livery.extensions.coverage._marks.marks][]
to read the current marks and [livery.extensions.coverage._marks.judge][]
to decide a run.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from livery import git
from livery.extensions.coverage._store import state_store

#: The marks: one row per package, replaced in place so marks are never
#: evicted as package counts grow; anyone may write, since an accept is
#: a person's act, and the ratchet's writer guards its own rule that only
#: a main CI run raises marks.
SERIES = git.Series("coverage/marks", window=None, ci_only=False)

#: The floor value that selects the mode.
AUTO_RATCHET = "auto-ratchet"

#: The tolerance when a package declares none, in percentage points.
DEFAULT_EPSILON = 0.5


@dataclass(frozen=True)
class Mark:
    """A package's current mark and the row that set it.

    Attributes:
        package: The package path (``packages/forge``).
        value: The mark, in percent.
        kind: ``ratchet`` (a run raised it), ``first`` (a run recorded it),
            or ``accept`` (a person lowered it).
        by: The run id or the person that wrote the row.
        reason: The reason an accept gave; empty otherwise.
        when: When the row was written, ISO 8601.
    """

    package: str
    value: float
    kind: str
    by: str
    reason: str
    when: str


@dataclass(frozen=True)
class Verdict:
    """One package's answer under auto-ratchet.

    Attributes:
        package: The package path.
        measured: The union's percentage for the package.
        mark: The current mark, or ``None`` when none is recorded.
        epsilon: The tolerance, in percentage points.
        raises: Whether the run clears the mark by more than epsilon.
    """

    package: str
    measured: float
    mark: Mark | None
    epsilon: float

    @property
    def floor(self) -> float | None:
        """The lowest percentage that passes, or ``None`` without a mark."""
        return None if self.mark is None else self.mark.value - self.epsilon

    @property
    def ok(self) -> bool:
        """Whether the package passes: no mark yet, or at least the floor."""
        return self.floor is None or self.measured >= self.floor

    @property
    def raises(self) -> bool:
        """Whether the run sets a new mark: the first, or a clear rise."""
        return self.mark is None or self.measured > self.mark.value + self.epsilon


@dataclass(frozen=True)
class MarkUpdate:
    """One pending mark write for *package*."""

    package: str
    value: float
    kind: str
    by: str
    reason: str = ""


def _package_row_name(package: str) -> str:
    """Stable per-package row name on ``coverage/marks`` (one row per package)."""
    return git.slug(package)


def marks(root: Path) -> tuple[dict[str, Mark] | None, str]:
    """The current mark per package; ``(None, reason)`` when the store could not answer.

    An empty store is ``({}, "")``: the first run writes. A read the
    transport could not answer returns its reason, and a caller that
    would write refuses on it. A row that does not parse, is of
    another schema, or lacks a mark's fields is skipped, so one bad
    row disables nothing. The newest row per package is its mark.
    """
    found = SERIES.rows(state_store(root))
    if found.failed:
        return None, found.reason
    current: dict[str, Mark] = {}
    for row in found.rows:
        mark = _mark(row.data)
        if mark is not None:
            current.setdefault(mark.package, mark)
    return current, ""


def _mark(data: dict[str, Any]) -> Mark | None:
    """The mark a row sets, or ``None`` when its fields are not a mark's."""
    try:
        return Mark(
            package=str(data["package"]),
            value=float(data["value"]),
            kind=str(data.get("kind", "")),
            by=str(data.get("by", "")),
            reason=str(data.get("reason", "")),
            when=str(data.get("when", "")),
        )
    except (KeyError, TypeError, ValueError):
        return None


def write_marks(root: Path, updates: Sequence[MarkUpdate]) -> str:
    """Write all *updates* to ``coverage/marks`` in a single put; ``""`` or error.

    Each package writes to its stable row name (replacing its previous mark in
    place) and stores the unrounded float value so ``epsilon = 0`` never fails
    on an identical union.
    """
    if not updates:
        return ""
    rows: dict[str, dict[str, Any]] = {}
    for item in updates:
        rows[_package_row_name(item.package)] = {
            "package": item.package,
            "value": float(item.value),
            "kind": item.kind,
            "by": item.by,
            "reason": item.reason,
        }
    if len(updates) == 1:
        one = updates[0]
        message = f"coverage mark: {one.package} {one.kind} {one.value:.2f} by {one.by}"
    else:
        message = f"coverage marks: {len(updates)} package(s) by {updates[0].by}"
    return SERIES.put(state_store(root), rows, message=message)


def write_mark(
    root: Path,
    *,
    package: str,
    value: float,
    kind: str,
    by: str,
    reason: str = "",
) -> str:
    """Write one row setting *package*'s mark; ``""`` or why it was not written."""
    return write_marks(
        root,
        (
            MarkUpdate(
                package=package,
                value=value,
                kind=kind,
                by=by,
                reason=reason,
            ),
        ),
    )


def judge(
    measured: dict[str, float],
    current: dict[str, Mark],
    epsilons: dict[str, float],
) -> list[Verdict]:
    """Compare the measured packages against their marks; one verdict each."""
    return [
        Verdict(
            package=package,
            measured=percent,
            mark=current.get(package),
            epsilon=epsilons.get(package, DEFAULT_EPSILON),
        )
        for package, percent in sorted(measured.items())
    ]


def render(verdict: Verdict) -> str:
    """One line for *verdict*: the measured value, the mark, the floor, the move."""
    if verdict.mark is None:
        return (
            f"  coverage {verdict.package}: {verdict.measured:.1f}% (no mark yet;"
            " this run records it)"
        )
    state = "" if verdict.ok else " BELOW THE FLOOR"
    line = (
        f"  coverage {verdict.package}: {verdict.measured:.1f}% (mark"
        f" {verdict.mark.value:.1f}% {verdict.mark.kind} by {verdict.mark.by},"
        f" floor {verdict.floor:.1f}%, epsilon {verdict.epsilon}){state}"
    )
    if verdict.mark.reason:
        line += f"\n    accepted: {verdict.mark.reason}"
    if verdict.raises:
        line += f"\n    new mark: {verdict.measured:.1f}%"
    return line
