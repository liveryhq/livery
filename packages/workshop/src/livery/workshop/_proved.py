"""The proved record: per-unit step verdicts written beside today's records.

A **unit** is one thing that gives a verdict: a step over one package
(``lint.ruff@packages/workshop``), or a workspace step over the root
(``drift.check@.``). Each CI check leg writes its unit rows under the
keyed family ``proved/<base>/<leg>`` in the state store ([livery.git][]),
one file per unit holding the newest `KEEP_READ_SETS` distinct
fingerprints seen for that unit on that platform.

A row records the unit, the platform (OS, runner image version, Python
version), the verdict (``green``, ``red``, ``skipped`` or
``unfinished``), how many times each verdict was seen under the same
fingerprint (so two verdicts under one fingerprint mark the unit flaky),
the run metadata, and the fingerprint of what the step read (its matched
files, pinned tool versions, and declared options).

Concurrent writers targeting the same ref (such as shards of one
platform leg) combine through compare-and-swap with `merge_unit_files`,
so both writers land and per-fingerprint verdict counts accumulate
instead of clobbering one another.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform as _platform
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from livery import git

if TYPE_CHECKING:
    from livery.workshop._ci_context import RunContext
    from livery.workshop._packages import Package
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import StepRecord

#: Row schema version for the proved family and local desk series.
SCHEMA = 1

#: How many newest distinct read-sets (fingerprints) each unit keeps per
#: platform on a ref. Bounds the record by unit count while letting a
#: revert within the last few revisions still hit its proved row.
KEEP_READ_SETS = 3

#: Base key for main's proved rows.
MAIN = "main"

#: Verdicts a unit row may carry.
GREEN = "green"
RED = "red"
SKIPPED = "skipped"
UNFINISHED = "unfinished"
VERDICTS: tuple[str, ...] = (GREEN, RED, SKIPPED, UNFINISHED)


@dataclass(frozen=True)
class Platform:
    """The execution platform recorded on every proved row.

    Attributes:
        os: Runner or host OS label (e.g. ``ubuntu-latest`` or ``darwin``).
        image: Runner image identifier and version when reported by CI, or
            the host OS release outside CI.
        python: Exact Python interpreter version (``major.minor.micro``).
    """

    os: str
    image: str
    python: str

    def to_dict(self) -> dict[str, str]:
        """Serialize as a JSON-compatible dictionary."""
        return {"image": self.image, "os": self.os, "python": self.python}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Platform:
        """Deserialize from a row's ``platform`` mapping."""
        return cls(
            os=str(data.get("os", "")),
            image=str(data.get("image", "")),
            python=str(data.get("python", "")),
        )


def current_platform(
    leg: str = "", environ: Mapping[str, str] | None = None
) -> Platform:
    """The platform of the current process, including runner image when reported."""
    env = os.environ if environ is None else environ
    os_name = env.get("RUNNER_OS", "").strip()
    if not os_name and leg:
        parts = leg.removeprefix("check-").split("-")
        if len(parts) >= 2:
            os_name = "-".join(parts[:2])
    if not os_name:
        os_name = sys.platform
    image_os = env.get("ImageOS", "").strip()
    image_ver = env.get("ImageVersion", "").strip()
    if image_os and image_ver:
        image = f"{image_os}:{image_ver}"
    elif image_ver:
        image = image_ver
    else:
        image = _platform.release()
    py = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    return Platform(os=os_name, image=image, python=py)


@dataclass(frozen=True)
class ReadSetEntry:
    """One fingerprint's verdict history on a unit row.

    Attributes:
        fingerprint: SHA-256 hex digest of what the unit read.
        verdict: Latest verdict observed for this fingerprint.
        counts: Cumulative counts per verdict in `VERDICTS`.
        run: Forge run identifier that last wrote this entry.
        sha: Commit SHA of the run.
        branch: Branch name of the run.
        attempt: Run attempt string (empty when unreported).
        trigger: CI point / trigger name (e.g. ``gate``, ``nightly``).
        when: ISO 8601 UTC timestamp of the observation.
    """

    fingerprint: str
    verdict: str
    counts: Mapping[str, int]
    run: str = ""
    sha: str = ""
    branch: str = ""
    attempt: str = ""
    trigger: str = ""
    when: str = ""

    @property
    def flaky(self) -> bool:
        """Whether both green and red verdicts were observed for this read-set."""
        return self.counts.get(GREEN, 0) > 0 and self.counts.get(RED, 0) > 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "attempt": self.attempt,
            "branch": self.branch,
            "counts": {v: self.counts.get(v, 0) for v in VERDICTS},
            "fingerprint": self.fingerprint,
            "run": self.run,
            "sha": self.sha,
            "trigger": self.trigger,
            "verdict": self.verdict,
            "when": self.when,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReadSetEntry:
        """Deserialize one entry from a unit row's ``entries`` list."""
        raw_counts = data.get("counts")
        counts = {
            v: int(raw_counts.get(v, 0)) if isinstance(raw_counts, dict) else 0
            for v in VERDICTS
        }
        return cls(
            fingerprint=str(data.get("fingerprint", "")),
            verdict=str(data.get("verdict", "")),
            counts=counts,
            run=str(data.get("run", "")),
            sha=str(data.get("sha", "")),
            branch=str(data.get("branch", "")),
            attempt=str(data.get("attempt", "")),
            trigger=str(data.get("trigger", "")),
            when=str(data.get("when", "")),
        )


@dataclass(frozen=True)
class UnitRow:
    """One unit's stored row on a proved ref, holding its newest read-sets.

    Attributes:
        unit: Canonical unit identifier (``<step>@<target>``).
        step: Step name (``lint.ruff``, ``drift.check``).
        target: Target unit path (``.`` for workspace, or package path).
        platform: Execution platform that produced the row.
        entries: Newest distinct read-set entries, newest first.
    """

    unit: str
    step: str
    target: str
    platform: Platform
    entries: tuple[ReadSetEntry, ...]

    @property
    def latest(self) -> ReadSetEntry | None:
        """The most recent read-set entry, or ``None`` if empty."""
        return self.entries[0] if self.entries else None

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary (without store stamp)."""
        return {
            "entries": [entry.to_dict() for entry in self.entries],
            "platform": self.platform.to_dict(),
            "step": self.step,
            "target": self.target,
            "unit": self.unit,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UnitRow:
        """Deserialize from a store row's data mapping."""
        raw_platform = data.get("platform")
        plat = (
            Platform.from_dict(raw_platform)
            if isinstance(raw_platform, Mapping)
            else Platform("", "", "")
        )
        raw_entries = data.get("entries")
        entries = (
            tuple(
                ReadSetEntry.from_dict(item)
                for item in raw_entries
                if isinstance(item, Mapping)
            )
            if isinstance(raw_entries, list)
            else ()
        )
        return cls(
            unit=str(data.get("unit", "")),
            step=str(data.get("step", "")),
            target=str(data.get("target", "")),
            platform=plat,
            entries=entries,
        )


@dataclass(frozen=True)
class Observation:
    """One unit outcome observed during a gate walk, ready to record.

    Attributes:
        step: Registered step name (``lint.ruff``, ``drift.check``).
        target: Package path (``packages/workshop``) or ``"."`` for workspace.
        verdict: One of `VERDICTS` (``green``, ``red``, ``skipped``, ``unfinished``).
        fingerprint: SHA-256 hex digest of the step unit's inputs.
        platform: Platform that ran (or skipped) the unit.
        run: Forge run id (empty locally).
        sha: Commit SHA of the run.
        branch: Branch name of the run.
        attempt: Run attempt string.
        trigger: CI point / trigger name.
        when: ISO 8601 UTC timestamp (stamped now when omitted).
    """

    step: str
    target: str
    verdict: str
    fingerprint: str
    platform: Platform
    run: str = ""
    sha: str = ""
    branch: str = ""
    attempt: str = ""
    trigger: str = ""
    when: str = ""

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise ValueError(
                f"verdict {self.verdict!r} is not one of {', '.join(VERDICTS)}"
            )


def unit_id(step: str, target: str) -> str:
    """Canonical unit identifier for *step* over *target*."""
    return f"{step}@{target}"


def row_name(step: str, target: str) -> str:
    """Stable ref-safe filename for one unit's row file on a proved ref."""
    return f"{git.slug(step)}--{git.slug(target)}.json"


def _branches(root: Path) -> list[str] | None:
    """Branches currently on origin, or ``None`` if unlistable."""
    from livery.workshop._ci_context import state_store

    heads = git.list_refs(state_store(root), "refs/heads/")
    if heads is None:
        return None
    return sorted(name[len("refs/heads/") :] for name in heads)


def current_keys(root: Path) -> set[tuple[str, ...]] | None:
    """The keys the world produces: main and every branch on origin, per check leg."""
    from livery.workshop import check_legs

    try:
        legs = check_legs(root)
    except (Exception, SystemExit):
        return None
    heads = _branches(root)
    if heads is None:
        return None
    bases = {MAIN, *(git.slug(branch) for branch in heads)}
    return {(base, git.slug(leg)) for base in bases for leg in legs}


#: The remote keyed family: one ref per base branch and platform leg,
#: ``refs/workshop/proved/<base>/<leg>``. Gone branches linger for a day
#: so main's run after a merge can still copy their proved rows.
FAMILY: git.Keyed = git.Keyed(
    "proved",
    ("base", "leg"),
    schema=SCHEMA,
    current=current_keys,
    linger=timedelta(days=1),
)

#: The local desk series: rows written locally on a machine, never pushed.
LOCAL: git.Series = git.Series(
    "proved-local",
    window=None,
    ci_only=False,
    local=True,
    schema=SCHEMA,
)

#: Bounded family prefix mirrored into checkouts by ``fm sync`` and ``fm start``
#: so desks read main's proved rows offline in the same fetch round trip.
MAIN_PREFIX = f"{FAMILY.name}/{MAIN}/"


def leg_base(run: RunContext) -> str:
    """The proved-record base key (``main`` or branch slug) for *run*."""
    if run.event == "pull_request" and run.head_ref:
        return git.slug(run.head_ref)
    branch = run.ref.removeprefix("refs/heads/")
    if branch == MAIN or not branch:
        return MAIN
    return git.slug(branch)


def leg_key(run: RunContext) -> str:
    """The platform leg key for *run*, stripping any shard suffix."""
    from livery.workshop._shard import platform_leg

    label = platform_leg(run.leg) if run.leg else ""
    if label:
        return git.slug(label)
    plat = current_platform()
    return git.slug(f"{plat.os}-{sys.version_info.major}.{sys.version_info.minor}")


def _merge_entries(
    left: Sequence[ReadSetEntry],
    right: Sequence[ReadSetEntry],
    *,
    keep: int = KEEP_READ_SETS,
) -> tuple[ReadSetEntry, ...]:
    """Merge read-set entries by fingerprint, accumulating verdict counts."""
    by_fp: dict[str, ReadSetEntry] = {}
    for entry in (*left, *right):
        existing = by_fp.get(entry.fingerprint)
        if existing is None:
            by_fp[entry.fingerprint] = entry
            continue
        merged_counts = {
            v: existing.counts.get(v, 0) + entry.counts.get(v, 0) for v in VERDICTS
        }
        newer = (
            entry
            if (entry.when, entry.run, entry.attempt)
            >= (existing.when, existing.run, existing.attempt)
            else existing
        )
        by_fp[entry.fingerprint] = ReadSetEntry(
            fingerprint=entry.fingerprint,
            verdict=newer.verdict,
            counts=merged_counts,
            run=newer.run,
            sha=newer.sha,
            branch=newer.branch,
            attempt=newer.attempt,
            trigger=newer.trigger,
            when=newer.when,
        )
    ordered = sorted(
        by_fp.values(),
        key=lambda e: (e.when, e.run, e.fingerprint),
        reverse=True,
    )
    return tuple(ordered[: max(1, keep)])


def merge_unit_files(
    existing: dict[str, str],
    incoming: dict[str, str],
    *,
    keep: int = KEEP_READ_SETS,
) -> dict[str, str]:
    """Combine *existing* and *incoming* proved unit files for CAS retry.

    Files present in only one side stand as-is. When both sides write
    the same unit file, their read-set entries merge by fingerprint,
    accumulating verdict counts across concurrent writers and retaining
    the newest *keep* distinct fingerprints.
    """
    merged = dict(existing)
    for name, raw_new in incoming.items():
        if name not in merged:
            merged[name] = raw_new
            continue
        try:
            old_data = json.loads(merged[name])
            new_data = json.loads(raw_new)
        except ValueError:
            merged[name] = raw_new
            continue
        if not isinstance(old_data, dict) or not isinstance(new_data, dict):
            merged[name] = raw_new
            continue
        old_row = UnitRow.from_dict(old_data)
        new_row = UnitRow.from_dict(new_data)
        entries = _merge_entries(old_row.entries, new_row.entries, keep=keep)
        combined = UnitRow(
            unit=new_row.unit or old_row.unit,
            step=new_row.step or old_row.step,
            target=new_row.target or old_row.target,
            platform=new_row.platform if new_row.platform.os else old_row.platform,
            entries=entries,
        )
        stamp = max(str(old_data.get("when", "")), str(new_data.get("when", "")))
        merged[name] = json.dumps(
            {**combined.to_dict(), "schema": SCHEMA, "when": stamp},
            sort_keys=True,
        )
    return merged


def _rows_from_observations(
    observations: Sequence[Observation], *, keep: int = KEEP_READ_SETS
) -> dict[str, dict[str, Any]]:
    """Group *observations* by unit filename into row payloads."""
    stamp = datetime.now(UTC).isoformat(timespec="microseconds")
    grouped: dict[str, UnitRow] = {}
    for obs in observations:
        fname = row_name(obs.step, obs.target)
        when = obs.when or stamp
        counts = {v: (1 if v == obs.verdict else 0) for v in VERDICTS}
        entry = ReadSetEntry(
            fingerprint=obs.fingerprint,
            verdict=obs.verdict,
            counts=counts,
            run=obs.run,
            sha=obs.sha,
            branch=obs.branch,
            attempt=obs.attempt,
            trigger=obs.trigger,
            when=when,
        )
        held = grouped.get(fname)
        if held is None:
            grouped[fname] = UnitRow(
                unit=unit_id(obs.step, obs.target),
                step=obs.step,
                target=obs.target,
                platform=obs.platform,
                entries=(entry,),
            )
        else:
            grouped[fname] = UnitRow(
                unit=held.unit,
                step=held.step,
                target=held.target,
                platform=obs.platform,
                entries=_merge_entries(held.entries, (entry,), keep=keep),
            )
    return {name: row.to_dict() for name, row in grouped.items()}


def write_observations(
    root: Path,
    observations: Sequence[Observation],
    *,
    base: str = MAIN,
    leg: str = "",
    local: bool = False,
    keep: int = KEEP_READ_SETS,
    store: git.StateStore | None = None,
) -> str:
    """Write *observations* to the proved store; ``""`` or the failure reason."""
    if not observations:
        return ""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    series = LOCAL if local else FAMILY.series(base, leg)
    rows = _rows_from_observations(observations, keep=keep)

    def _merge(existing: dict[str, str], incoming: dict[str, str]) -> dict[str, str]:
        return merge_unit_files(existing, incoming, keep=keep)

    return series.put(
        target_store,
        rows,
        message=f"proved: {len(rows)} unit(s)",
        merge=_merge,
    )


def read_unit_rows(
    root: Path,
    *,
    base: str = MAIN,
    leg: str = "",
    local: bool = False,
    store: git.StateStore | None = None,
) -> tuple[tuple[UnitRow, ...], str]:
    """Read all proved unit rows from one series; ``(rows, reason)``."""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    series = LOCAL if local else FAMILY.series(base, leg)
    found = series.rows(target_store)
    if found.failed:
        return (), found.reason
    return tuple(UnitRow.from_dict(row.data) for row in found.rows), ""


def rows_for_run(
    root: Path,
    run_id: str,
    *,
    store: git.StateStore | None = None,
) -> tuple[tuple[tuple[str, str, UnitRow, ReadSetEntry], ...], str]:
    """All ``(base, leg, unit_row, entry)`` records written by *run_id*."""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    keys = FAMILY.listed(target_store)
    if keys is None:
        return (), "proved: keys could not be listed"
    matched: list[tuple[str, str, UnitRow, ReadSetEntry]] = []
    for base, leg in keys:
        found = FAMILY.at(base, leg).rows(target_store)
        if found.failed:
            return (), found.reason
        for raw in found.rows:
            unit_row = UnitRow.from_dict(raw.data)
            for entry in unit_row.entries:
                if entry.run == run_id:
                    matched.append((base, leg, unit_row, entry))
    matched.sort(key=lambda item: (item[0], item[1], item[2].unit))
    return tuple(matched), ""


# --- Step fingerprinting ------------------------------------------------------


def _read_toolroom_versions(root: Path) -> dict[str, str]:
    """Pinned tool versions (and graph digests) from ``toolroom.lock``."""
    lock = root / "toolroom.lock"
    if not lock.is_file():
        return {}
    try:
        data = json.loads(lock.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    tools_table = data.get("tools")
    if not isinstance(tools_table, dict):
        return {}
    out: dict[str, str] = {}
    for name, entry in tools_table.items():
        if not isinstance(entry, dict):
            continue
        version = str(entry.get("version", ""))
        graph = entry.get("graph")
        digest = str(graph.get("digest", "")) if isinstance(graph, dict) else ""
        out[str(name)] = f"{version}:{digest}" if digest else version
    return out


def _file_digest(root: Path, relative: str) -> str:
    """SHA-256 hex digest of *relative* under *root*, or ``missing``."""
    path = root / relative
    if not path.is_file():
        return "missing"
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "unreadable"


@dataclass
class FingerprintContext:
    """Shared per-walk cache for computing step unit fingerprints quickly."""

    root: Path
    packages: tuple[Package, ...]
    files: tuple[str, ...] = field(default_factory=tuple)
    _tool_versions: dict[str, str] | None = field(default=None, repr=False)
    _digests: dict[str, str] = field(default_factory=dict, repr=False)
    _channels: dict[str, str] | None = field(default=None, repr=False)
    _categories: dict[str, tuple[str, str]] | None = field(default=None, repr=False)
    _sets: dict[str, frozenset[str]] | None = field(default=None, repr=False)

    @classmethod
    def for_root(cls, root: Path, packages: tuple[Package, ...]) -> FingerprintContext:
        """Build a context listing the workspace's git-held files once."""
        try:
            listed = tuple(sorted(git.ls_files(root, others=True)))
        except git.GitError:
            listed = tuple(
                sorted(
                    p.relative_to(root).as_posix()
                    for p in root.rglob("*")
                    if p.is_file() and ".git" not in p.parts
                )
            )
        return cls(root=root, packages=packages, files=listed)

    def tool_version(self, name: str) -> str:
        """Pinned version token for tool *name* from ``toolroom.lock``."""
        if self._tool_versions is None:
            self._tool_versions = _read_toolroom_versions(self.root)
        return (
            self._tool_versions.get(name)
            or self._tool_versions.get(name.replace("-", "_"))
            or self._tool_versions.get(name.replace("_", "-"))
            or "unlocked"
        )

    def digest(self, relative: str) -> str:
        """Cached SHA-256 digest for *relative*."""
        found = self._digests.get(relative)
        if found is None:
            found = _file_digest(self.root, relative)
            self._digests[relative] = found
        return found

    def category_of_path(self, relative: str) -> tuple[str, str]:
        """``(unit_key, category_name)`` for *relative*, cached across steps."""
        if self._categories is None:
            from livery.workshop._categories import category_of
            from livery.workshop._provenance import unit_of

            cats: dict[str, tuple[str, str]] = {}
            for path in self.files:
                unit, inside = unit_of(self.root, self.packages, path)
                if unit is None:
                    cats[path] = ("", "")
                else:
                    cats[path] = (unit.path, category_of(unit, inside).name)
            self._categories = cats
        return self._categories.get(relative, ("", ""))

    def channel_of_path(self, relative: str) -> str:
        """Provenance channel for *relative*, cached across steps."""
        if self._channels is None:
            from livery.workshop import _provenance

            batch = getattr(_provenance, "classify_channels", None)
            if callable(batch):
                channels = cast("dict[str, str]", batch(self.root, self.files))
            else:
                emitted = (
                    _provenance.emitted_paths(self.root)
                    if (self.root / "workshop.toml").is_file()
                    else frozenset()
                )
                channels = {
                    path: _provenance.classify(
                        self.root, Path(path), emitted=emitted
                    ).channel
                    for path in self.files
                }
            self._channels = channels
        return self._channels.get(relative, "")

    def sets_of_path(self, relative: str) -> frozenset[str]:
        """Named sets containing *relative*, cached across steps."""
        if self._sets is None:
            from livery.workshop import _influence

            sets_fn = getattr(_influence, "sets_of", None)
            if callable(sets_fn):
                pkg_dirs = frozenset(p.path for p in self.packages)
                sets_map: dict[str, frozenset[str]] = {
                    path: cast(
                        "frozenset[str]",
                        sets_fn(
                            self.root,
                            path,
                            packages=self.packages,
                            package_dirs=pkg_dirs,
                        ),
                    )
                    for path in self.files
                }
            else:
                sets_map = {}
            self._sets = sets_map
        return self._sets.get(relative, frozenset())


def _matches_entry(
    entry: object,
    path: str,
    target: str,
    cache: FingerprintContext,
) -> bool:
    """Whether *path* is matched by an input/claim entry under *target*."""
    from pathlib import PurePosixPath

    # Target scoping: for a package target, only files inside that package
    # (or root configuration files for root-scoped reads) belong to the unit.
    in_target = target == "." or path.startswith(target + "/")
    if isinstance(entry, str):
        from livery.workshop._categories import matches

        return in_target and matches(entry, path)
    category = getattr(entry, "category", "")
    channel = getattr(entry, "channel", "")
    named_set = getattr(entry, "set", "")
    suffixes = getattr(entry, "suffixes", ())
    if suffixes and PurePosixPath(path).suffix not in suffixes:
        return False
    if category:
        unit_path, cat = cache.category_of_path(path)
        if cat != category:
            return False
        return target == "." or unit_path == target
    if channel:
        return in_target and cache.channel_of_path(path) == channel
    if named_set:
        return in_target and named_set in cache.sets_of_path(path)
    return False


def _matched_files(
    record: StepRecord, target: str, cache: FingerprintContext
) -> list[str]:
    """Sorted workspace-relative files read or widened by *record* on *target*."""
    entries: list[object] = []
    if record.inputs is not None:
        raw_reads: Any = record.inputs.reads
        reads_items = cast(
            "Iterable[object]",
            raw_reads(cache.root) if callable(raw_reads) else raw_reads,
        )
        entries.extend(reads_items)
        raw_widens: Any = record.inputs.widens
        widens_items = cast(
            "Iterable[object]",
            raw_widens(cache.root) if callable(raw_widens) else raw_widens,
        )
        entries.extend(widens_items)
    claims = getattr(record, "claims", ())
    if claims:
        entries.extend(claims)
    if not entries:
        # Step declares no explicit inputs: hash files under target (or root
        # contracts for workspace-wide steps).
        if target == ".":
            return list(cache.files)
        prefix = target + "/"
        return [p for p in cache.files if p.startswith(prefix)]
    return [
        path
        for path in cache.files
        if any(_matches_entry(entry, path, target, cache) for entry in entries)
    ]


def step_fingerprint(
    record: StepRecord,
    ctx: PhaseContext,
    target: str,
    *,
    cache: FingerprintContext | None = None,
) -> str:
    """Deterministic SHA-256 fingerprint of what *record* reads on *target*."""
    from livery.workshop._extensions import extension_provider
    from livery.workshop._steps import option_value

    fp_cache = (
        cache
        if cache is not None
        else FingerprintContext.for_root(ctx.root, ctx.packages)
    )
    hasher = hashlib.sha256()

    def feed(tag: str, value: str) -> None:
        hasher.update(f"{tag}:{value}\n".encode())

    feed("schema", str(SCHEMA))
    feed("step", record.name)
    feed("scope", record.scope)
    feed("target", target)
    feed("extension", record.extension)

    # Pinned tool versions.
    for tool in sorted(record.tools):
        feed(f"tool:{tool}", fp_cache.tool_version(tool))

    # Provider's own code or uv.lock for installed tools.
    provider = extension_provider(record.extension, ctx.packages)
    if provider:
        prefix = f"{provider}/src/"
        for path in fp_cache.files:
            if path.startswith(prefix):
                feed(f"provider:{path}", fp_cache.digest(path))
    else:
        feed("lock:uv.lock", fp_cache.digest("uv.lock"))

    # Step options for the target package (if package target).
    package = next((p for p in ctx.packages if p.path == target), None)
    if package is not None:
        feed("opt:enabled", str(option_value(record, package, "enabled")))
        for opt in sorted(record.options, key=lambda o: o.name):
            feed(f"opt:{opt.name}", repr(option_value(record, package, opt.name)))

    # Matched files and their content digests.
    for path in _matched_files(record, target, fp_cache):
        feed(f"file:{path}", fp_cache.digest(path))

    return hasher.hexdigest()
