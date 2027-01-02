"""The gate job's fold: a platform's shards become one check leg on the run's refs.

A platform's check leg may run as several shards, each on a runner of
its own, each leaving a per-run ref of its own ([livery.workshop._metrics.RUNS][])
with its timing row and the files its entries left. Every reader after
the gate job's first entries, the coverage union, the verified stamp
and the speed marks, reads one leg per platform, keyed by the platform
leg ([livery.workshop.platform_leg][]). `fold_run` is that fold, run
once in the gate job before any of them: it lists the run's refs,
groups them by platform, proves that the shards of a platform are one
leg's work, puts one folded ref under the platform leg's key, and drops
the shards' refs. A platform whose one ref is one shard of one is left
as it is.

The proof is the plan's first ground-truth contract: nothing is assumed
from a shard that did not write. A platform's shards fold only when
every shard the matrix produces left a ref with a row and the record of
what it partitioned, every row names one scope, every record names one
item set and one list of durations rows read under one bound, no item
ran in two shards, and the items the shards ran are together the set
they partitioned. Anything else is red by name: the platform,
the shards and what differs. A shard whose record says it ran as one
shard of one fell open on the record and ran the whole set; when every
shard of the platform did, the first stands for the platform. A
platform none of whose shards left a record partitioned nothing: the
gate skipped on every shard, the tree already proved or nothing
affected, or no step that reads the shard ran. Its shards fold on their
scopes and files alone, with no partition to prove, and the line says
so; one shard with a record beside one without is red by name. Shards
whose partitions differ and whose records name two attempts of the run
are a rerun of some jobs: the refusal names the attempts and says to
rerun the whole run.

The folded row is the first shard's timing row (its tasks, steps and
waits) with every shard's package sums added and its seconds per item
merged, keyed by the platform leg and named by the platform's own
display name ([livery.workshop._speed.platform_display][]), with the
shards listed under ``shard``. Every other file of the shards' refs
folds through the ``ci.fold`` query ([livery.workshop._queries.FOLDERS][]):
the extension whose leg entry leaves the file answers with the folder;
a file nobody answers for is red by name.

A fold that dies midway is re-run as its own recovery: the shards' refs
stay until the folded ref is put, a put replaces the folded ref in
place, and a shard's ref a failed drop left behind is known by the
stamp the folded row recorded for it and dropped on the next run.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import livery.footman as footman
from livery import git
from livery.footman import Failed, fail
from livery.workshop._ci_context import RunContext, is_main_push, state_store
from livery.workshop._metrics import (
    ROW_FILE,
    RUN_LEGS,
    SLOWEST,
    drop_leg_dir,
    read_all_leg_files,
    read_leg_cbor_files,
    run_leg_dirs,
    write_leg_bundle,
)
from livery.workshop._queries import (
    FOLD_PARTIAL,
    FOLDERS,
    Folder,
    QueryError,
    answer,
)
from livery.workshop._shard import (
    ONE,
    SHARD_FILE,
    Shard,
    ShardMarker,
    files_digest,
    parse_marker,
    platform_leg,
    shard_of,
)
from livery.workshop._speed import leg_label, platform_display

#: How many items a refusal names before it counts the rest.
NAMED = 5

#: Compact CBOR leg file carrying spooled `UnitResult.parts` across shards.
PROVED_PARTS_SPOOL_FILE = "proved-parts.cbor"


@dataclass(frozen=True)
class _Ref:
    """One per-run ref of the run, as the fold reads it.

    Attributes:
        key: The ref's key under the family, as the ref spells it.
        ref: The full ref.
        label: The leg's label: the row's own, else the one its
            display name spells, else the key.
        row: The leg's timing row, ``None`` when the ref carries none.
        files: The ref's other rows, by file name.
        marker: The record the shard left of what it partitioned, when
            the row carries one.
        why: Why the row's record is not one, when it is not.
        skipped: The ref's files that are not rows, named.
    """

    key: tuple[str, ...]
    ref: str
    label: str
    row: dict[str, Any] | None
    files: dict[str, dict[str, Any]]
    marker: ShardMarker | None
    why: str
    skipped: tuple[str, ...]
    deferred_proved: Mapping[str, Any] | None = None
    deferred_measures: Mapping[str, Any] | None = None
    deferred_escapes: Mapping[str, Any] | None = None
    cbor_files: Mapping[str, bytes] = field(default_factory=dict)

    @property
    def shard(self) -> Shard:
        """The shard the label spells; `ONE` for a label outside the form."""
        return _label_shard(self.label)

    @property
    def folded(self) -> bool:
        """Whether the row is a fold's own: its ``shard`` lists the shards."""
        shard = self.row.get("shard") if self.row is not None else None
        return isinstance(shard, dict) and "shards" in shard

    @property
    def sharded(self) -> bool:
        """Whether the ref is one shard's: its label or its record says so."""
        return self.shard != ONE or self.marker is not None or bool(self.why)

    @property
    def stamp(self) -> str:
        """When the store stamped the row; empty without a row."""
        return str(self.row.get("when", "") or "") if self.row is not None else ""


def _label_shard(label: str) -> Shard:
    try:
        return shard_of(label)
    except ValueError:
        return ONE


def _index(ref: _Ref) -> tuple[int, str]:
    return ref.shard.index, ref.label


def _seconds(item: Mapping[str, Any]) -> float:
    held = item.get("s", 0.0)
    return -float(held) if isinstance(held, int | float) else 0.0


def _read_leg(slug: str, leg_dir: Path) -> _Ref:
    """One collected leg directory, its row, its other files, and its shard record.

    Raises:
        Failed: When any JSON file in *leg_dir* cannot be parsed or is
            not a JSON object, naming the leg and file.
    """
    rows, skipped, error = read_all_leg_files(leg_dir)
    if error:
        fail(f"{error}; the fold proves nothing from a malformed leg artifact")
    cbor_files, cbor_error = read_leg_cbor_files(leg_dir)
    if cbor_error:
        fail(f"{cbor_error}; the fold proves nothing from a malformed leg artifact")
    from livery.workshop._proved import (
        ESCAPES_SPOOL_FILE,
        MEASURES_SPOOL_FILE,
        PROVED_SHARDED_FILE,
    )

    ref_name = f"{RUN_LEGS}/{slug}"
    row = rows.pop(ROW_FILE, None)
    deferred_proved = rows.pop(PROVED_SHARDED_FILE, None)
    deferred_measures = rows.pop(MEASURES_SPOOL_FILE, None)
    deferred_escapes = rows.pop(ESCAPES_SPOOL_FILE, None)
    label = slug
    marker: ShardMarker | None = None
    why = ""
    if row is not None:
        scope = row.get("scope")
        own = str(scope.get("leg") or "") if isinstance(scope, Mapping) else ""
        label = own or leg_label(str(row.get("job", ""))) or slug
        shard = row.get("shard")
        if shard is not None and not (isinstance(shard, dict) and "shards" in shard):
            marker, why = parse_marker(shard, source=f"{ref_name}'s shard record")
    return _Ref(
        (slug,),
        ref_name,
        label,
        row,
        rows,
        marker,
        why,
        skipped,
        deferred_proved=deferred_proved
        if isinstance(deferred_proved, Mapping)
        else None,
        deferred_measures=deferred_measures
        if isinstance(deferred_measures, Mapping)
        else None,
        deferred_escapes=deferred_escapes
        if isinstance(deferred_escapes, Mapping)
        else None,
        cbor_files=cbor_files,
    )


def expected_shards(root: Path, run: RunContext) -> dict[str, tuple[str, ...]]:
    """The shard labels the matrix produces, by platform leg, where it splits one.

    Reads the run's planned shard counts (``plan/<run_id>`` written by
    ``fm ci.plan``) when present; otherwise falls back to ``[ci] shards``
    ([livery.workshop._triggers.check_shards][]). A platform of one shard is left
    out. Empty without a root contract, as a test workspace may be.
    """
    from livery.workshop._shard import read_shard_plan
    from livery.workshop._triggers import check_shards

    if not (root / "workshop.toml").is_file():
        return {}
    if run.run_id:
        planned, why = read_shard_plan(root, run.run_id)
        if not why and planned is not None:
            return {
                platform: tuple(
                    f"{platform}-{Shard(index, count)}" for index in range(1, count + 1)
                )
                for platform, count in planned.items()
                if count > 1
            }
    legs = check_shards(root)
    from livery.workshop._degrade import active_degraded_runners, is_degradable_run
    from livery.workshop._proved import _known_runners_for_root
    from livery.workshop._runners import runner_of_leg

    if is_degradable_run(run.event, run.ref):
        degraded_names = {entry.runner for entry in active_degraded_runners(root)}
        if degraded_names:
            known = _known_runners_for_root(root)
            kept_legs = [
                leg for leg in legs if runner_of_leg(leg, known) not in degraded_names
            ]
            if kept_legs:
                legs = kept_legs
    by_platform: dict[str, list[str]] = defaultdict(list)
    for leg in legs:
        by_platform[platform_leg(leg)].append(leg)
    return {
        platform: tuple(labels)
        for platform, labels in by_platform.items()
        if len(labels) > 1
    }


def fold_run(
    root: Path, run: RunContext, *, folders: Mapping[str, Folder] | None = None
) -> None:
    """Fold each platform's shards on *run*'s refs into one leg, or refuse by name.

    Lists the run's per-run refs and groups them by platform leg. A
    platform with one ref that is one shard of one is left as it is.
    A platform the matrix splits, or whose refs are shards', is proved
    and folded (`_fold_platform`), its line printed; with no platform
    sharded, one line says so. *folders* fold the files beside the
    row, by file name; the listed extensions' answers to the
    ``ci.fold`` query when absent.

    Raises:
        Failed: When the refs cannot be listed or read, when a
            platform's shards are not one leg's work, naming the
            platform, the shards and what differs, when a file nobody
            folds is on a shard's ref, and when the folded ref cannot
            be put; the shards' refs then stay for the next run.
    """
    store = state_store(root)
    from livery.workshop._plan import promote_main_from_proved_tree
    from livery.workshop._proved import head_tree_id
    from livery.workshop._shard import (
        read_narrowed_plan,
        read_shard_plan,
        read_verified_plan,
    )
    from livery.workshop._triggers import main_check_policy

    main_push = is_main_push(run)
    if run.run_id:
        verified, verified_why = read_verified_plan(root, run.run_id, store=store)
        if not verified_why and verified is not None:
            current_tree = head_tree_id(root)
            if current_tree and verified.tree == current_tree:
                if verified.kind == "batch-member":
                    note = "; superseded on origin/main" if verified.superseded else ""
                    print(
                        f"  fold: tree {verified.tree[:12]} is a batch-member"
                        f" (run {verified.run}, {verified.branch}); check"
                        f" skipped, nothing to fold{note}"
                    )
                else:
                    if main_push:
                        promote_main_from_proved_tree(
                            root, run=run, store=store, record=False
                        )
                    print(
                        f"  fold: tree {verified.tree[:12]} proved on run"
                        f" {verified.run} ({verified.branch}); check skipped,"
                        " nothing to fold"
                    )
                return
        narrowed, narrowed_why = read_narrowed_plan(root, run.run_id, store=store)
        if not narrowed_why and narrowed is not None and narrowed.skip_check:
            current_tree = head_tree_id(root)
            if current_tree and narrowed.tree == current_tree:
                print(
                    f"  fold: {narrowed.tier} PR (tree {narrowed.tree[:12]});"
                    " check skipped, nothing to fold"
                )
                return
    if main_push and main_check_policy(root) == "never":
        promote_main_from_proved_tree(root, run=run, store=store)
        return
    refs = [_read_leg(slug, leg_dir) for slug, leg_dir in run_leg_dirs(root)]
    expected = expected_shards(root, run)
    planned_counts: dict[str, int] = {}
    if (root / "workshop.toml").is_file() and run.run_id:
        planned, plan_why = read_shard_plan(root, run.run_id)
        if not plan_why and planned is not None:
            planned_counts = dict(planned)
    # Grouped by the platform's slug, since a leg without a row has no
    # label but its directory slug; named by the matrix's spelling
    # or the first row's.
    groups: dict[str, list[_Ref]] = defaultdict(list)
    names: dict[str, str] = {git.slug(platform): platform for platform in expected}
    for ref in refs:
        platform = platform_leg(ref.label)
        groups[git.slug(platform)].append(ref)
        if ref.row is not None:
            names.setdefault(git.slug(platform), platform)
    if folders is None:
        try:
            folders = answer(root, FOLDERS)
        except QueryError as error:
            fail(str(error))
    folded = 0
    flushed_refs: list[_Ref] = []
    completed_platforms: list[str] = []
    errors: list[str] = []
    for key in sorted(set(groups) | set(names)):
        platform = names.get(key, key)
        held = groups.get(key, [])
        shards = [ref for ref in held if ref.sharded]
        wanted = expected.get(platform, ())
        if not shards and not wanted and not any(ref.folded for ref in held):
            # Flush proved observations spooled by unsharded check legs (both
            # green legs and failed legs that spooled proved-sharded.json).
            _flush_deferred_proved(root, store, held, run=run)
            flushed_refs.extend(held)
            if any(ref.row is not None for ref in held):
                completed_platforms.append(platform)
            continue
        folded += 1
        try:
            flushed_refs.extend(
                _fold_platform(
                    root,
                    store,
                    run,
                    platform,
                    shards,
                    held,
                    wanted,
                    folders,
                    planned_count=planned_counts.get(platform),
                )
            )
            completed_platforms.append(platform)
        except Failed as error:
            # Flush completed/partial shards' red observations, per-item
            # observations, and unsharded step observations while withholding
            # green package-level observations of sharded steps.
            if held:
                _flush_deferred_proved(root, store, held, run=run, partial=True)
            errors.append(str(error))
    _flush_deferred_measures(root, store, flushed_refs, run=run)
    _flush_deferred_escapes(root, store, refs, run=run)
    if errors:
        if completed_platforms and not run.is_fork_pr:
            _run_partial_fold_hooks(root, run, tuple(completed_platforms))
        fail("\n".join(errors))
    if not folded:
        print("  fold: no check leg ran as shards; nothing to fold")


def _run_partial_fold_hooks(
    root: Path,
    run: RunContext,
    platforms: tuple[str, ...],
) -> None:
    """Invoke ``ci.fold.partial`` handlers for platforms that folded cleanly."""
    try:
        handlers = answer(root, FOLD_PARTIAL)
    except QueryError as error:
        print(f"  fold: partial hooks unavailable ({error})")
        return
    for name, handler in sorted(handlers.items()):
        try:
            handler(root, run, platforms)
        except Exception as error:
            print(f"  fold: partial hook {name} failed ({error})")


def _flush_deferred_measures(
    root: Path,
    store: git.StateStore,
    chosen: Sequence[_Ref],
    *,
    run: RunContext | None = None,
) -> None:
    """Publish spooled selection measure rows in one batched MEASURES.put."""
    from livery.workshop import _proved

    if run is not None and run.is_fork_pr:
        return
    merged: dict[str, dict[str, Any]] = {}
    for ref in chosen:
        payload = ref.deferred_measures
        if not payload:
            continue
        raw_rows = payload.get("rows")
        if not isinstance(raw_rows, Mapping):
            continue
        for name, row in raw_rows.items():
            if isinstance(name, str) and isinstance(row, Mapping):
                merged[name] = dict(row)
    if not merged:
        return
    why = _proved.MEASURES.put(
        store,
        merged,
        message=f"measures: flushed {len(merged)} row(s)",
    )
    if why:
        print(f"  fold: measures flush failed ({why})")
    else:
        print(f"  fold: flushed {len(merged)} selection measure(s)")


def _flush_deferred_escapes(
    root: Path,
    store: git.StateStore,
    chosen: Sequence[_Ref],
    *,
    run: RunContext | None = None,
) -> None:
    """Publish spooled audit escape rows in one batched ``ESCAPES.put``."""
    from livery.workshop import _proved

    if run is not None and run.is_fork_pr:
        return
    merged: dict[str, dict[str, Any]] = {}
    for ref in chosen:
        payload = ref.deferred_escapes
        if not payload:
            continue
        raw_rows = payload.get("rows")
        if not isinstance(raw_rows, Mapping):
            continue
        for name, row in raw_rows.items():
            if isinstance(name, str) and isinstance(row, Mapping):
                merged[name] = dict(row)
    if not merged:
        return
    why = _proved.ESCAPES.put(
        store,
        merged,
        message=f"proved escapes: {len(merged)} escape(s)",
    )
    if why:
        print(f"  fold: escapes flush failed ({why})")
    else:
        print(f"  fold: flushed {len(merged)} escape(s)")


def flush_audit_spools(
    root: Path,
    run: RunContext,
    *,
    partial: bool = False,
) -> None:
    """Flush spooled proved observations, measures, and escapes from ``audit/suite``."""
    if run.is_fork_pr:
        return
    leg_dirs = run_leg_dirs(root)
    if not leg_dirs:
        return
    refs = [_read_leg(slug, leg_dir) for slug, leg_dir in leg_dirs]
    store = state_store(root)
    _flush_deferred_escapes(root, store, refs, run=run)
    _flush_deferred_proved(root, store, refs, run=run, partial=partial)
    _flush_deferred_measures(root, store, refs, run=run)


def _is_sharded_step(step_name: str) -> bool:
    """Whether *step_name* decomposes work across shards (``scope == 'unit'``)."""
    from livery.workshop import _extensions, _steps

    record = _steps.steps_by_name().get(step_name)
    if record is None:
        record = _extensions.installed_record(step_name)
    if record is None:
        return step_name.startswith("test.")
    return record.scope == _steps.UNIT


def _flush_deferred_proved(
    root: Path,
    store: git.StateStore,
    chosen: Sequence[_Ref],
    *,
    run: RunContext | None = None,
    partial: bool = False,
) -> None:
    """Publish spooled proved observations once collected in the gate job.

    When *partial* is true (a sharded leg failed to fold cleanly), flushes all
    red observations, all per-item observations (carrying a ``read_set``), and
    all unsharded-step observations while dropping green package-level
    observations of sharded steps so half-tested suites are never marked green.
    """
    from livery.workshop import _lookups, _proved

    if run is not None and run.is_fork_pr:
        if any(ref.deferred_proved for ref in chosen):
            print("  fork PR: read-only mode, skipping state-store writes")
        return

    by_target: dict[tuple[str, str], list[_proved.Observation]] = {}
    branches_by_target: dict[tuple[str, str], set[str]] = {}
    platform_by_target: dict[tuple[str, str], _proved.Platform | None] = {}
    exact_by_target: dict[tuple[str, str], bool] = {}
    sharded_cache: dict[str, bool] = {}
    for ref in chosen:
        payload = ref.deferred_proved
        if not payload:
            continue
        base = str(payload.get("base", "") or "")
        leg = str(payload.get("leg", "") or "")
        raw_obs = payload.get("observations")
        if not base or not leg or not isinstance(raw_obs, list):
            continue
        target = (base, leg)
        bucket = by_target.setdefault(target, [])
        for item in raw_obs:
            if not isinstance(item, Mapping):
                continue
            try:
                obs = _proved.Observation.from_dict(item)
            except ValueError:
                continue
            if partial and obs.verdict == _proved.GREEN and obs.read_set is None:
                is_sharded = sharded_cache.get(obs.step)
                if is_sharded is None:
                    is_sharded = _is_sharded_step(obs.step)
                    sharded_cache[obs.step] = is_sharded
                if is_sharded:
                    continue
            bucket.append(obs)
        if not partial:
            raw_branches = payload.get("matched_branches")
            if isinstance(raw_branches, list):
                branches_by_target.setdefault(target, set()).update(
                    str(b) for b in raw_branches if b
                )
        raw_plat = payload.get("platform")
        if isinstance(raw_plat, Mapping) and target not in platform_by_target:
            platform_by_target[target] = _proved.Platform.from_dict(raw_plat)
        if "exact_image" in payload:
            exact_by_target[target] = exact_by_target.get(target, True) and bool(
                payload["exact_image"]
            )
    for target, observations in sorted(by_target.items()):
        base, leg = target
        branches = sorted(branches_by_target.get(target, ()))
        if not observations and not branches:
            continue
        if not partial and base == _proved.MAIN and branches:
            why = _proved.copy_branch_rows_to_main(
                root,
                observations=observations,
                leg=leg,
                matched_branches=branches,
                platform=platform_by_target.get(target),
                exact_image=exact_by_target.get(target, True),
                store=store,
            )
        else:
            why = _proved.write_observations(
                root, observations, base=base, leg=leg, store=store
            )
        if why:
            print(f"  fold: proved flush ({base}/{leg}) failed ({why})")
        else:
            if run is not None:
                _lookups.leave(
                    root,
                    run,
                    _lookups.PROOFS,
                    leg,
                    writes={
                        obs.target: obs.fingerprint
                        for obs in observations
                        if obs.read_set is not None and obs.verdict == _proved.GREEN
                    },
                )
            kind = "partial " if partial else ""
            print(
                f"  fold: flushed {len(observations)} {kind}proved sharded unit(s) to"
                f" {_proved.FAMILY.name}/{base}/{leg}"
            )


def _fold_platform(
    root: Path,
    store: git.StateStore,
    run: RunContext,
    platform: str,
    shards: list[_Ref],
    held: list[_Ref],
    wanted: tuple[str, ...],
    folders: Mapping[str, Folder],
    *,
    planned_count: int | None = None,
) -> list[_Ref]:
    """Prove *platform*'s *shards* are one leg's work, put the folded ref, drop theirs.

    *held* is every ref of the platform, *wanted* the shard labels the
    matrix produces for it. A folded ref already there with no shard
    ref beside it is the fold's earlier work, said so and left; one
    with shard refs beside it whose rows the fold stamped is a drop
    that failed, and the leftovers go. Returns the chosen refs folded so
    the caller can flush their spooled measures together.
    """
    whole = [ref for ref in held if not ref.sharded]
    already = [ref for ref in whole if ref.folded]
    stray = [ref for ref in whole if not ref.folded]
    # A rerun via `fm ci.legs` can scale a platform down from N shards to 1
    # unsharded leg; drop the stale shard dirs from the earlier attempt and
    # keep the unsharded leg dir.
    if planned_count == 1 and stray and shards and not wanted:
        for ref in shards:
            drop_leg_dir(root, ref.key[-1])
        _flush_deferred_proved(root, store, stray, run=run)
        print(
            f"  fold: {platform}: planned as 1 shard; dropped {len(shards)} stale"
            " shard artifact(s) from an earlier attempt"
        )
        return list(stray)
    if stray and (shards or wanted):
        fail(
            f"{platform}: {', '.join(ref.ref for ref in stray)} carries no shard"
            " record while the platform runs as shards; a leg that did not say"
            " what it partitioned proves nothing"
        )
    if already and not shards:
        count = _recorded_count(already[0])
        print(f"  fold: {platform}: already folded, {count} shard(s)")
        return []
    if not shards:
        fail(
            f"{platform}: the matrix splits it into {len(wanted)} shards"
            f" ({', '.join(wanted)}) and none left an artifact; a shard that did not"
            " write proves nothing"
        )
    if already and all(_leftover(already[0], ref) for ref in shards):
        for ref in shards:
            drop_leg_dir(root, ref.key[-1])
        print(
            f"  fold: {platform}: already folded, {_recorded_count(already[0])}"
            f" shard(s); {len(shards)} artifact(s) left behind dropped"
        )
        return []
    # A rerun via `fm ci.legs` can change the shard count between attempts
    # (for example 3 -> 2). Drop shard dirs belonging to an older plan count
    # instead of folding two attempts together.
    stale_plan: list[_Ref] = []
    if wanted:
        wanted_slugs = {git.slug(label) for label in wanted}
        stale_plan = [
            ref
            for ref in shards
            if git.slug(ref.label) not in wanted_slugs
            and _label_shard(ref.label).count != len(wanted)
        ]
        if stale_plan:
            shards = [ref for ref in shards if ref not in stale_plan]
    chosen, items, whole_set, unpartitioned = _prove(platform, shards, wanted)
    row = _folded_row(platform, chosen, shards)
    folded_files = _fold_files(platform, chosen, folders)
    folded_cbor = _fold_cbor_files(platform, chosen)
    write_leg_bundle(
        root, platform, {ROW_FILE: row, **folded_files}, cbor_files=folded_cbor
    )
    _flush_deferred_proved(root, store, chosen, run=run)
    for ref in (*shards, *stale_plan):
        drop_leg_dir(root, ref.key[-1])
    print(
        f"  fold: {platform}: {len(shards)} shard(s) folded, {len(items)} item(s) ran"
    )
    if whole_set:
        print(
            f"  fold: {platform}: each shard ran the whole set as one shard of one;"
            f" {chosen[0].label} stands for the platform"
        )
    if unpartitioned:
        print(
            f"  fold: {platform}: no shard partitioned items ({unpartitioned});"
            " folded without a partition"
        )
    return list(chosen)


def _recorded_count(folded: _Ref) -> int:
    shard: Any = (folded.row or {}).get("shard")
    listed: Any = shard.get("shards") if isinstance(shard, dict) else None
    return len(listed) if isinstance(listed, list) else 0


def _leftover(folded: _Ref, ref: _Ref) -> bool:
    """Whether *ref* is a shard's ref the fold that put *folded* already read.

    The folded row records the stamp of each shard's row it folded; a
    shard ref whose row carries that stamp is the same write, left
    behind by a drop that failed, and a later write is a new one.
    """
    shard: Any = (folded.row or {}).get("shard")
    listed: Any = shard.get("shards") if isinstance(shard, dict) else None
    if not isinstance(listed, list):
        return False
    stamps = {
        str(item.get("leg", "")): str(item.get("when", ""))
        for item in listed
        if isinstance(item, dict)
    }
    return bool(ref.stamp) and stamps.get(ref.label) == ref.stamp


def _scope_of(row: Mapping[str, Any]) -> tuple[str, tuple[str, ...], str]:
    scope: Any = row.get("scope")
    if not isinstance(scope, Mapping):
        return "unknown", (), ""
    packages: Any = scope.get("packages") or []
    named = (
        tuple(sorted(str(item) for item in packages))
        if isinstance(packages, list)
        else ()
    )
    return (
        str(scope.get("scope", "unknown")),
        named,
        str(scope.get("base_tree", "") or ""),
    )


def _shown_scope(scope: tuple[str, tuple[str, ...], str]) -> str:
    name, packages, base = scope
    shown = name + (f" ({', '.join(packages)})" if packages else "")
    return shown + (f" from {base[:12]}" if base else "")


def _prove(
    platform: str, shards: list[_Ref], wanted: tuple[str, ...]
) -> tuple[list[_Ref], set[str], bool, str]:
    """Prove *shards* are one leg's work; what to fold, what ran, how partitioned.

    Each check fails by name, in this order: a shard without a row, a
    ref carrying a file that is not a row, a record that is not one, a
    shard without a record beside one with, a record whose shard is not
    the label's, a shard the matrix produces that left no ref (or,
    without a matrix, an index of the records' count that did, or of
    the labels' count when no shard left a record), the shards' scopes,
    their item sets, their suites, their durations rows, their bounds,
    and the items: an item in two shards, or a union whose digest is
    not the set's. Where the partitions disagree and the shards'
    records name two attempts of the run, the refusal names the
    attempts instead (`_refuse_attempts`). A record of one shard of one
    says the shard fell open on the record and ran the whole set; every
    shard of the platform must have, and each one's items must be the
    set, and then the first is folded alone.

    Returns:
        The shards to fold, the items they ran, whether each ran the
        whole set, and the shards' one scope when no shard left a
        record, so the shards partitioned nothing and the proof ends
        at their scopes; empty when they partitioned.
    """
    shards = sorted(shards, key=_index)
    names = ", ".join(ref.label for ref in shards)
    without_row = [ref.ref for ref in shards if ref.row is None]
    if without_row:
        fail(
            f"{platform}: {', '.join(without_row)} left no row; a shard that did"
            " not write proves nothing"
        )
    for ref in shards:
        if ref.skipped:
            fail(
                f"{platform}: {ref.ref} carries {', '.join(ref.skipped)}, which is"
                " not a row; the fold cannot carry it"
            )
    for ref in shards:
        if ref.why:
            fail(f"{platform}: {ref.label}: {ref.why}")
    without_record = [ref.label for ref in shards if ref.marker is None]
    with_record = [ref.label for ref in shards if ref.marker is not None]
    if without_record and with_record:
        fail(
            f"{platform}: {', '.join(without_record)} left no shard record"
            f" ({SHARD_FILE} rides the leg's row) and {', '.join(with_record)} did;"
            " a shard that did not say what it partitioned proves nothing"
        )
    markers = {ref.label: ref.marker for ref in shards if ref.marker is not None}
    disagree = [
        f"{label} ran as {marker.shard}"
        for label, marker in markers.items()
        if marker.shard not in (ONE, _label_shard(label))
    ]
    if disagree:
        fail(
            f"{platform}: {', '.join(disagree)}; a shard's label and its record"
            " name one shard"
        )
    present = {git.slug(ref.label) for ref in shards}
    if wanted:
        missing = [label for label in wanted if git.slug(label) not in present]
        if missing:
            fail(
                f"{platform}: {', '.join(missing)} left no ref ({len(present)} of"
                f" {len(wanted)} shards did: {names}); a shard that did not write"
                " proves nothing"
            )
    else:
        # The records' counts, or the labels' when no shard left a
        # record: either way every index of the count must be present.
        counts = sorted(
            {marker.shard.count for marker in markers.values() if marker.shard != ONE}
            or {ref.shard.count for ref in shards if ref.shard != ONE}
        )
        if len(counts) > 1:
            fail(
                f"{platform}: the shards disagree on their count"
                f" ({', '.join(str(count) for count in counts)}): {names}"
            )
        if counts:
            spelled = [
                f"{platform}-{Shard(index, counts[0])}"
                for index in range(1, counts[0] + 1)
            ]
            missing = [label for label in spelled if git.slug(label) not in present]
            if missing:
                fail(
                    f"{platform}: {', '.join(missing)} left no ref ({len(present)}"
                    f" of {counts[0]} shards did: {names}); a shard that did not"
                    " write proves nothing"
                )
    scopes = {ref.label: _scope_of(ref.row or {}) for ref in shards}
    if len(set(scopes.values())) > 1:
        shown = ", ".join(
            f"{label} {_shown_scope(scope)}" for label, scope in scopes.items()
        )
        fail(
            f"{platform}: the shards name different scopes ({shown}); a platform's"
            " shards run one gate"
        )
    if not markers:
        # No shard partitioned: the gate skipped on every shard, or no
        # step that reads the shard ran. One scope is the whole proof.
        return shards, set(), False, _shown_scope(next(iter(scopes.values())))
    digests = {label: marker.digest for label, marker in markers.items()}
    if len(set(digests.values())) > 1:
        _refuse_attempts(platform, markers)
        shown = ", ".join(f"{label} {digest[:12]}" for label, digest in digests.items())
        fail(
            f"{platform}: the shards partitioned different item sets ({shown});"
            " a platform's shards partition one set"
        )
    suites = {label: marker.suites for label, marker in markers.items()}
    if len(set(suites.values())) > 1:
        _refuse_attempts(platform, markers)
        shown = ", ".join(
            f"{label} {', '.join(named) if named else 'none'}"
            for label, named in suites.items()
        )
        fail(
            f"{platform}: the shards partitioned different suites ({shown}); a"
            " platform's shards partition one set"
        )
    rows = {label: marker.rows for label, marker in markers.items()}
    if len(set(rows.values())) > 1:
        _refuse_attempts(platform, markers)
        shown = ", ".join(
            f"{label} {', '.join(read) if read else 'none'}"
            for label, read in rows.items()
        )
        fail(
            f"{platform}: the shards read different durations rows ({shown}); a"
            " platform's shards partition by one row"
        )
    bounds = {label: marker.before for label, marker in markers.items()}
    if len(set(bounds.values())) > 1:
        _refuse_attempts(platform, markers)
        shown = ", ".join(
            f"{label} {before.isoformat()}" for label, before in bounds.items()
        )
        fail(
            f"{platform}: the shards read the durations under different bounds"
            f" ({shown}); every shard of a run reads before its checkout's time"
        )
    recorded = next(iter(digests.values()))
    whole_set = [ref for ref in shards if markers[ref.label].shard == ONE]
    if whole_set and len(whole_set) != len(shards):
        sliced = [ref.label for ref in shards if ref not in whole_set]
        fail(
            f"{platform}: {', '.join(ref.label for ref in whole_set)} ran the whole"
            f" set as one shard of one while {', '.join(sliced)} ran a slice; a"
            " platform's shards ran one partition or none"
        )
    if whole_set:
        for ref in whole_set:
            own = files_digest(markers[ref.label].items)
            if own != recorded:
                fail(
                    f"{platform}: {ref.label} says it ran the whole set, and its"
                    f" items' digest {own[:12]} is not the set's {recorded[:12]}"
                )
        return [whole_set[0]], set(markers[whole_set[0].label].items), True, ""
    seen: dict[str, str] = {}
    twice: list[str] = []
    for ref in shards:
        for name in markers[ref.label].items:
            if name in seen:
                twice.append(f"{name} ({seen[name]} and {ref.label})")
            else:
                seen[name] = ref.label
    if twice:
        _refuse_attempts(platform, markers)
        rest = f" and {len(twice) - NAMED} more" if len(twice) > NAMED else ""
        fail(
            f"{platform}: {len(twice)} item(s) ran in two shards:"
            f" {', '.join(twice[:NAMED])}{rest}; every item lands in exactly one"
            " shard"
        )
    together = files_digest(seen)
    if together != recorded:
        _refuse_attempts(platform, markers)
        fail(
            f"{platform}: the items the shards ran together have digest"
            f" {together[:12]}, and the set they partitioned has {recorded[:12]}:"
            " an item of the set ran in no shard"
        )
    return shards, set(seen), False, ""


def _refuse_attempts(platform: str, markers: Mapping[str, ShardMarker]) -> None:
    """Refuse naming the shards' attempts when they differ; return when they agree.

    Called where the shards' partitions disagree. A rerun of some jobs
    of a run keeps the per-run refs the first attempt's passing shards
    left, and the shard that reruns partitions afresh from the record
    as it then is, so the shards come from two attempts with two
    partitions; the fold cannot reconcile them, and the recovery is a
    rerun of the whole run (``fm ci.rerun``, which does that for a
    sharded contract). Shards of one attempt, or of records that name
    none, return to the refusal that names what differs. The line is
    printed and is the refusal's reason.
    """
    attempts = {label: marker.attempt for label, marker in markers.items()}
    if len(set(attempts.values())) < 2:
        return
    shown = ", ".join(
        f"{label} attempt {attempt or 'unknown'}" for label, attempt in attempts.items()
    )
    reason = (
        f"{platform}: its shards come from different attempts of the run ({shown});"
        " a rerun of some jobs partitions afresh, so rerun the whole run"
        f" ({footman.prog()} ci.rerun --no-failed-only)"
    )
    print(f"  fold: {reason}")
    fail(reason)


def _folded_row(
    platform: str, chosen: Sequence[_Ref], shards: Sequence[_Ref]
) -> dict[str, Any]:
    """The platform's one timing row from *chosen*'s rows, listing *shards*.

    The first chosen shard's row stands, its tasks, steps, waits and
    wall as they are; the package sums and the seconds per item are
    every chosen shard's added, the slowest tests every chosen
    shard's, slowest first; the row is named by the platform's display
    name and keyed by the platform leg under ``scope.leg``; ``shard``
    records the set's digest, its suites, the rows and the bound the
    shards read, and each shard's label, job, row stamp, item count,
    wall and package sums. Shards that left no record partitioned
    nothing: the digest, the suites, the rows and the bound are empty.
    """
    first = chosen[0].row or {}
    marker = chosen[0].marker
    packages: dict[str, dict[str, float | int]] = defaultdict(
        lambda: {"tests_ms": 0.0, "tests": 0}
    )
    per_item: dict[str, float] = defaultdict(float)
    per_item_tests: dict[str, int] = defaultdict(int)
    slowest: list[dict[str, Any]] = []
    for ref in chosen:
        row = ref.row or {}
        held: Any = row.get("packages")
        for name, data in held.items() if isinstance(held, dict) else ():
            if not isinstance(data, dict):
                continue
            ms = data.get("tests_ms", 0.0)
            tests = data.get("tests", 0)
            packages[str(name)]["tests_ms"] = round(
                float(packages[str(name)]["tests_ms"])
                + (float(ms) if isinstance(ms, int | float) else 0.0),
                1,
            )
            packages[str(name)]["tests"] = int(packages[str(name)]["tests"]) + (
                tests if isinstance(tests, int) else 0
            )
        timed: Any = row.get("items")
        for name, seconds in timed.items() if isinstance(timed, dict) else ():
            if isinstance(seconds, int | float):
                per_item[str(name)] = round(per_item[str(name)] + float(seconds), 1)
        counted: Any = row.get("item_tests")
        for name, count in counted.items() if isinstance(counted, dict) else ():
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                per_item_tests[str(name)] += count
        slow: Any = row.get("slowest")
        if isinstance(slow, list):
            slowest.extend(item for item in slow if isinstance(item, dict))
    slowest.sort(key=_seconds)
    scope: Any = first.get("scope")
    folded_scope: dict[str, Any] = {
        **(scope if isinstance(scope, dict) else {}),
        "leg": platform,
    }
    if any(
        isinstance((shard_scope := (ref.row or {}).get("scope")), dict)
        and shard_scope.get("narrowed")
        for ref in shards
    ):
        folded_scope["narrowed"] = True
    folded = {
        key: value for key, value in first.items() if key not in ("schema", "when")
    }
    folded.update(
        {
            "job": platform_display(str(first.get("job", ""))),
            "packages": dict(sorted(packages.items())),
            "items": dict(sorted(per_item.items())),
            "slowest": slowest[:SLOWEST],
            "scope": folded_scope,
            "shard": {
                "count": len(shards),
                "digest": marker.digest if marker is not None else "",
                "suites": list(marker.suites) if marker is not None else [],
                "rows": list(marker.rows) if marker is not None else [],
                "before": marker.before.isoformat() if marker is not None else "",
                "shards": [
                    {
                        "shard": str(ref.shard),
                        "leg": ref.label,
                        "job": str((ref.row or {}).get("job", "")),
                        "when": ref.stamp,
                        "items": len(ref.marker.items) if ref.marker else 0,
                        "total_ms": (ref.row or {}).get("total_ms"),
                        "packages": (ref.row or {}).get("packages", {}),
                    }
                    for ref in sorted(shards, key=_index)
                ],
            },
        }
    )
    if per_item_tests:
        folded["item_tests"] = dict(sorted(per_item_tests.items()))
    return folded


def _fold_files(
    platform: str, chosen: Sequence[_Ref], folders: Mapping[str, Folder]
) -> dict[str, Mapping[str, Any]]:
    """Fold every file beside the row through its folder; red by name when one cannot.

    Every chosen shard left the same file names, since a leg's entries
    run alike on every shard; a name some left and some did not fails
    naming both sides. A name nobody folds, and a folder that refuses,
    fail naming the platform and the file.
    """
    names = sorted({name for ref in chosen for name in ref.files})
    folded: dict[str, Mapping[str, Any]] = {}
    for name in names:
        lacking = [ref.label for ref in chosen if name not in ref.files]
        if lacking:
            having = [ref.label for ref in chosen if name in ref.files]
            fail(
                f"{platform}: {name} is on {', '.join(having)} and not on"
                f" {', '.join(lacking)}; a leg's entries leave the same files on"
                " every shard"
            )
        folder = folders.get(name)
        if folder is None:
            fail(
                f"{platform}: nobody folds {name}: an extension answers the ci.fold"
                " query with a folder for each file its leg entry leaves"
            )
        shards_files = [
            {
                key: value
                for key, value in ref.files[name].items()
                if key not in ("schema", "when")
            }
            for ref in chosen
        ]
        try:
            folded[name] = folder(shards_files)
        except ValueError as error:
            fail(f"{platform}: {name} does not fold ({error})")
    return folded


def _merge_cbor_part_entries(
    existing: Mapping[str, Any], incoming: Mapping[str, Any], *, unit: str
) -> dict[str, Any]:
    """Union two compact CBOR unit part entries for *unit* across shards."""
    old_key = str(existing.get("closure") or existing.get("key") or "")
    new_key = str(incoming.get("closure") or incoming.get("key") or "")
    if old_key != new_key:
        raise ValueError(
            f"{unit} is measured at closure {old_key[:12]} by one shard and"
            f" {new_key[:12]} by another; a platform's shards measure one closure"
        )
    merged = dict(existing)
    if new_key and not old_key:
        merged["key"] = new_key
    old_parts = existing.get("parts")
    new_parts = incoming.get("parts")
    if isinstance(old_parts, list) and isinstance(new_parts, list):
        merged["parts"] = [*old_parts, *new_parts]
    else:
        old_payload = existing.get("payload")
        new_payload = incoming.get("payload")
        if (
            isinstance(old_payload, Mapping)
            and isinstance(new_payload, Mapping)
            and isinstance(old_payload.get("parts"), list)
            and isinstance(new_payload.get("parts"), list)
        ):
            merged_payload = dict(old_payload)
            merged_payload["parts"] = [*old_payload["parts"], *new_payload["parts"]]
            merged["payload"] = merged_payload
        elif isinstance(old_payload, list) and isinstance(new_payload, list):
            merged["payload"] = [*old_payload, *new_payload]
        else:
            merged["payload"] = new_payload
    old_refs = existing.get("blob_refs")
    new_refs = incoming.get("blob_refs")
    if isinstance(old_refs, list) or isinstance(new_refs, list):
        refs = [
            *(str(r) for r in (old_refs if isinstance(old_refs, list) else ())),
            *(str(r) for r in (new_refs if isinstance(new_refs, list) else ())),
        ]
        merged["blob_refs"] = list(dict.fromkeys(refs))
    return merged


def union_cbor_part_bundles(
    platform: str, shards: Sequence[bytes | Mapping[str, Any]]
) -> bytes:
    """Union the shards' CBOR part bundles, opening a unit only when two hold it."""
    from livery import cbor
    from livery.workshop._local_strongroom import to_cbor_value
    from livery.workshop._sealed import opened, seal_bundle, sealed

    if not shards:
        raise ValueError("no shard left its part bundle; nothing to fold")
    decoded_shards: list[Mapping[str, Any]] = []
    for raw in shards:
        item = (
            cbor.decode(raw) if isinstance(raw, (bytes, bytearray, memoryview)) else raw
        )
        if not isinstance(item, Mapping):
            raise ValueError("shard CBOR part bundle is not a map")
        decoded_shards.append(seal_bundle(item))

    legs = {
        str(s.get("leg", "") or "")
        for s in decoded_shards
        if "leg" in s and str(s.get("leg", "") or "")
    }
    platforms = {platform_leg(leg) for leg in legs}
    if len(platforms) > 1:
        raise ValueError(
            f"the files belong to {len(platforms)} platforms"
            f" ({', '.join(sorted(platforms))}); a fold is one platform's"
        )
    if any("scope" in s for s in decoded_shards):
        scopes = {str(s.get("scope", "") or "") for s in decoded_shards}
    else:
        scopes = set()
    if len(scopes) > 1:
        raise ValueError(
            f"the shards measured different scopes ({', '.join(sorted(scopes))});"
            " a platform's shards run one gate"
        )
    pkg_sets = {
        tuple(sorted(str(p) for p in (s.get("packages") or [])))
        for s in decoded_shards
        if "packages" in s
    }
    if len(pkg_sets) > 1:
        shown = "; ".join(", ".join(held) or "none" for held in sorted(pkg_sets))
        raise ValueError(
            f"the shards named different packages ({shown}); a platform's shards"
            " run one gate"
        )

    namespaces: dict[str, dict[str, Any]] = {}
    for shard_doc in decoded_shards:
        raw_ns_map = shard_doc.get("namespaces")
        if isinstance(raw_ns_map, Mapping):
            ns_iter = list(raw_ns_map.items())
        else:
            # Direct single-namespace CBOR bundle (e.g. units/facts/item-keys).
            default_ns = str(shard_doc.get("namespace") or "default")
            ns_iter = [(default_ns, shard_doc)]
        for ns_name, ns_doc in ns_iter:
            if not isinstance(ns_doc, Mapping):
                continue
            bucket = namespaces.setdefault(
                str(ns_name),
                {"units": {}, "blobs": {}, "facts": {}, "item-keys": {}},
            )
            units_map = bucket["units"]
            raw_units = ns_doc.get("units")
            if isinstance(raw_units, Mapping):
                for u_path, u_val in sorted(raw_units.items()):
                    if not isinstance(u_val, bytes):
                        continue
                    u_str = str(u_path)
                    if u_str not in units_map:
                        units_map[u_str] = u_val
                    else:
                        units_map[u_str] = sealed(
                            _merge_cbor_part_entries(
                                opened(units_map[u_str]), opened(u_val), unit=u_str
                            )
                        )
            raw_blobs = ns_doc.get("blobs")
            if isinstance(raw_blobs, Mapping):
                for b_id, b_val in raw_blobs.items():
                    bucket["blobs"].setdefault(str(b_id), b_val)
            raw_facts = ns_doc.get("facts")
            if isinstance(raw_facts, Mapping):
                for f_id, f_val in raw_facts.items():
                    bucket["facts"].setdefault(str(f_id), f_val)
            raw_ikeys = ns_doc.get("item-keys")
            if isinstance(raw_ikeys, Mapping):
                for i_path, i_fp in sorted(raw_ikeys.items()):
                    k_str = str(i_fp)
                    existing_k = bucket["item-keys"].get(str(i_path))
                    if existing_k is not None and existing_k != k_str:
                        raise ValueError(
                            f"{i_path} has item key {existing_k[:12]} on one shard"
                            f" and {k_str[:12]} on another; a platform's shards"
                            " measure one checkout"
                        )
                    bucket["item-keys"][str(i_path)] = k_str

    first = decoded_shards[0]
    if "namespaces" not in first and len(namespaces) == 1:
        only_bucket = next(iter(namespaces.values()))
        flat_out: dict[str, Any] = {
            "v": 1,
            "leg": platform,
            "scope": next(iter(scopes)) if scopes else str(first.get("scope", "")),
            "packages": list(next(iter(pkg_sets))) if pkg_sets else [],
            "run": str(first.get("run", "")),
            "forge": str(first.get("forge", "")),
            "units": only_bucket["units"],
            "facts": only_bucket["facts"],
        }
        if only_bucket["blobs"]:
            flat_out["blobs"] = only_bucket["blobs"]
        if only_bucket["item-keys"]:
            flat_out["item-keys"] = only_bucket["item-keys"]
        return cbor.encode(to_cbor_value(flat_out))

    out_doc: dict[str, Any] = {
        "v": 1,
        "leg": platform,
        "scope": next(iter(scopes)) if scopes else "",
        "packages": list(next(iter(pkg_sets))) if pkg_sets else [],
        "run": str(first.get("run", "")),
        "forge": str(first.get("forge", "")),
        "namespaces": namespaces,
    }
    return cbor.encode(to_cbor_value(out_doc))


def _fold_cbor_files(platform: str, chosen: Sequence[_Ref]) -> dict[str, bytes]:
    """Union compact CBOR leg files across *chosen* shards."""
    cbor_names = sorted({name for ref in chosen for name in ref.cbor_files})
    if not cbor_names:
        return {}
    folded: dict[str, bytes] = {}
    for name in cbor_names:
        if name != PROVED_PARTS_SPOOL_FILE:
            lacking = [ref.label for ref in chosen if name not in ref.cbor_files]
            if lacking:
                having = [ref.label for ref in chosen if name in ref.cbor_files]
                fail(
                    f"{platform}: {name} is on {', '.join(having)} and not on"
                    f" {', '.join(lacking)}; a leg's entries leave the same files on"
                    " every shard"
                )
        bundles = [ref.cbor_files[name] for ref in chosen if name in ref.cbor_files]
        try:
            folded[name] = union_cbor_part_bundles(platform, bundles)
        except ValueError as error:
            fail(f"{platform}: {name} does not fold ({error})")
    return folded
