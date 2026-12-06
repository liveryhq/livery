"""Every series the workshop keeps, declared in one place.

The janitor walks them to bound them ([livery.git.sweep][]) and a
reader lists them. Each series is declared where its rows mean
something; this module only gathers the declarations: the base's own,
`BASE`, and the ones the listed extensions keep, their answers to
``store.series`` ([livery.workshop._series.declared][]).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from livery import git
from livery.workshop import (
    _diagnostics,
    _metrics,
    _proved,
    _shard,
    _speed,
    _traces,
)

if TYPE_CHECKING:
    from pathlib import Path

#: The local series a loop pass writes its rows to: one file per
#: pass on the driver's checkout, never pushed, so passes compare
#: across days on one machine. Declared here rather than beside the
#: loop, since the loop's module loads the CI verbs and this module
#: must import without them; `fm store.show loop` reads it.
LOOP = git.Series("loop", window=200, ci_only=False, local=True)

#: The base's own series and families, remote and local.
BASE: tuple[git.Series | git.Keyed, ...] = (
    _metrics.SERIES,
    _metrics.RUNS,
    _shard.PLANS,
    _shard.DURATIONS,
    _proved.FAMILY,
    _proved.PROVED_PARTS,
    _proved.LOCAL,
    _proved.SHADOW_DIFFS,
    _proved.MEASURES,
    _proved.ESCAPES,
    _proved.TREES,
    _proved.LOCAL_ESCAPES,
    _speed.SERIES,
    _diagnostics.SERIES,
    _traces.TRACES,
    _traces.ABOUT,
    LOOP,
    git.FETCHED,
)


def declared(root: Path) -> tuple[git.Series | git.Keyed, ...]:
    """Every series and family *root* keeps: the base's, then the listed extensions'.

    An extension keeps a series by answering ``store.series`` with it.
    """
    from livery.workshop._queries import STORE_SERIES, answer

    kept = answer(root, STORE_SERIES)
    return BASE + tuple(item for item in kept if item not in BASE)


def mirrored(item: git.Series | git.Keyed) -> bool:
    """Whether a sync mirrors *item* into the checkout for a desk's gate to read.

    A remote row series under the store's own namespace is mirrored.
    A local series is in the checkout already, a keyed family is
    fetched on read by the verb that needs it, through a live
    snapshot, and a series of another namespace, a trace, is mirrored
    by nothing.
    """
    return isinstance(item, git.Series) and not item.local and not item.namespace


def mirrored_series(root: Path) -> tuple[str, ...]:
    """The names of the series a sync mirrors for *root*, sorted.

    What [livery.git.fetch_store][] is told to mirror: every declared
    remote row series ([livery.workshop._series.mirrored][]) and never
    a keyed family, so a desk's gate reads ``metrics``, ``verified``,
    ``speed/marks`` and the listed extensions' own from the mirror,
    and a verb that needs a family opens a live snapshot.
    """
    return tuple(sorted(item.name for item in declared(root) if mirrored(item)))


def mirrored_prefixes(root: Path) -> tuple[str, ...]:
    """Bounded keyed-family prefixes a sync mirrors alongside `mirrored_series`.

    Mirrors main's proved rows (``proved/main/``) in the same fetch
    round trip so a desk reads CI's proved verdicts offline without
    fetching feature-branch records or coverage families.
    """
    del root
    return (_proved.MAIN_PREFIX,)


# --- temporary one-off migration (nightly -> scheduled) -----------------------
# Remove in the follow-up cleanup PR once origin's refs are migrated.


def _rename_nightly_prefix(value: str) -> str | None:
    """Rename a ``nightly`` or ``nightly-*`` token to ``scheduled*``, else None."""
    if value == "nightly":
        return "scheduled"
    if value.startswith("nightly-"):
        return "scheduled" + value[len("nightly") :]
    return None


def _rename_nightly_job(name: str) -> str | None:
    """Rename a ``nightly`` or ``nightly (...)`` job label to ``scheduled*``."""
    if name == "nightly":
        return "scheduled"
    if name.startswith("nightly ("):
        return "scheduled" + name[len("nightly") :]
    return None


def _migrate_metrics_row(raw: str) -> str | None:
    """Rewrite ``nightly`` / ``gate`` trigger names in one metrics JSON row, or None."""
    import json

    try:
        loaded = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(loaded, dict):
        return None
    changed = False
    trigger = loaded.get("trigger")
    if trigger == "nightly":
        loaded["trigger"] = "scheduled"
        changed = True
    elif trigger == "gate":
        loaded["trigger"] = "pull-request"
        changed = True
    workflow = loaded.get("workflow")
    if isinstance(workflow, str) and (
        workflow == "nightly.yml" or workflow.endswith("/nightly.yml")
    ):
        loaded["workflow"] = workflow[: -len("nightly.yml")] + "scheduled.yml"
        changed = True
    jobs = loaded.get("jobs")
    if isinstance(jobs, dict):
        new_jobs: dict[str, object] = {}
        jobs_changed = False
        for key, value in jobs.items():
            renamed = _rename_nightly_job(str(key))
            if renamed is not None:
                jobs_changed = True
                if renamed not in jobs:
                    new_jobs[renamed] = value
            else:
                new_jobs[str(key)] = value
        if jobs_changed:
            loaded["jobs"] = new_jobs
            changed = True
    if not changed:
        return None
    return json.dumps(loaded, sort_keys=True)


def _migrate_trace_job_file(raw: str) -> str:
    """Rewrite a trace ``job.json`` naming ``nightly`` to ``scheduled``."""
    import json

    try:
        loaded = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(loaded, dict):
        return raw
    job = loaded.get("job")
    if isinstance(job, str):
        renamed = _rename_nightly_job(job)
        if renamed is not None:
            loaded["job"] = renamed
            return json.dumps(loaded, sort_keys=True)
    return raw


def migrate_scheduled_store(root: Path, *, dry_run: bool = False) -> list[str]:
    """Migrate remote store series carrying ``nightly`` to ``scheduled`` (idempotent).

    Moves:
    - ``durations/nightly*`` -> ``durations/scheduled*`` (merging any existing
      rows on the target ref without overwriting newer rows),
    - ``metrics`` rows carrying ``trigger="nightly"`` / ``trigger="gate"``,
      ``workflow="nightly.yml"``, or ``nightly`` job keys,
    - ``refs/workshop-trace/run/<run>/nightly*`` ->
      ``refs/workshop-trace/run/<run>/scheduled*`` (updating ``job.json``).

    Deletes each migrated ``nightly`` ref only after the target ref is written.
    Safe to run repeatedly: a second run finds nothing to migrate.
    """
    from livery.footman import fail
    from livery.workshop._ci_context import state_store

    store = state_store(root)
    prefix = "[dry-run] " if dry_run else ""
    lines: list[str] = []
    refs_to_drop: list[str] = []

    with git.remote_snapshot(
        store, fetch=("durations/", "metrics", f"{git.TRACE_NAMESPACE}run/")
    ):
        # 1. durations/nightly* -> durations/scheduled*
        dur_keys = _shard.DURATIONS.listed(store)
        if dur_keys is None:
            fail("migrate-scheduled: could not list durations keys on origin")
        for (leg,) in dur_keys:
            new_leg = _rename_nightly_prefix(leg)
            if new_leg is None:
                continue
            old_ref = _shard.DURATIONS.at(leg).ref
            new_ref = _shard.DURATIONS.at(new_leg).ref
            old_read = git.read(store, old_ref)
            if old_read.failed:
                fail(f"migrate-scheduled: could not read {old_ref}: {old_read.reason}")
            old_files = old_read.files or {}
            if not dry_run:
                new_read = git.read(store, new_ref)
                if new_read.failed:
                    fail(
                        f"migrate-scheduled: could not read {new_ref}:"
                        f" {new_read.reason}"
                    )
                merged = {**old_files, **(new_read.files or {})}
                why = git.put(
                    store,
                    new_ref,
                    merged,
                    message=f"migrate: {old_ref} -> {new_ref}",
                    window=_shard.WINDOW,
                    ci_only=False,
                )
                if why:
                    fail(f"migrate-scheduled: could not write {new_ref}: {why}")
                refs_to_drop.append(old_ref)
            lines.append(
                f"  {prefix}durations: {leg} -> {new_leg} ({len(old_files)} row(s))"
            )

        # 2. metrics rows
        metrics_ref = _metrics.SERIES.ref
        metrics_read = git.read(store, metrics_ref)
        if metrics_read.failed:
            fail(
                f"migrate-scheduled: could not read {metrics_ref}:"
                f" {metrics_read.reason}"
            )
        if metrics_read.files:
            updated_rows: dict[str, str] = {}
            for name, raw in sorted(metrics_read.files.items()):
                rewritten = _migrate_metrics_row(raw)
                if rewritten is not None:
                    updated_rows[name] = rewritten
            if updated_rows:
                if not dry_run:
                    why = git.put(
                        store,
                        metrics_ref,
                        updated_rows,
                        message="migrate: rename nightly/gate triggers in metrics",
                        ci_only=False,
                    )
                    if why:
                        fail(f"migrate-scheduled: could not write {metrics_ref}: {why}")
                lines.append(f"  {prefix}metrics: migrated {len(updated_rows)} row(s)")

        # 3. refs/workshop-trace/run/<run>/nightly* -> .../scheduled*
        trace_keys = _traces.TRACES.listed(store)
        if trace_keys is None:
            fail("migrate-scheduled: could not list trace keys on origin")
        trace_puts: list[git.RefPut] = []
        trace_old_refs: list[str] = []
        for run_id, leg in trace_keys:
            new_leg = _rename_nightly_prefix(leg)
            if new_leg is None:
                continue
            old_ref = _traces.TRACES.at(run_id, leg).ref
            new_ref = _traces.TRACES.at(run_id, new_leg).ref
            old_read = git.read(store, old_ref)
            if old_read.failed:
                fail(f"migrate-scheduled: could not read {old_ref}: {old_read.reason}")
            old_files = dict(old_read.files or {})
            if _traces.JOB_FILE in old_files:
                old_files[_traces.JOB_FILE] = _migrate_trace_job_file(
                    old_files[_traces.JOB_FILE]
                )
            if not dry_run:
                new_read = git.read(store, new_ref)
                if new_read.failed:
                    fail(
                        f"migrate-scheduled: could not read {new_ref}:"
                        f" {new_read.reason}"
                    )
                if new_read.files is None:
                    trace_puts.append(
                        git.RefPut(
                            new_ref,
                            old_files,
                            f"migrate: {old_ref} -> {new_ref}",
                        )
                    )
                trace_old_refs.append(old_ref)
            lines.append(
                f"  {prefix}trace: run/{run_id}/{leg} -> run/{run_id}/{new_leg}"
            )
        if trace_puts and not dry_run:
            why = git.put_many(store, trace_puts, ci_only=False)
            if why:
                fail(f"migrate-scheduled: could not write migrated traces: {why}")
        refs_to_drop.extend(trace_old_refs)

        # 4. Drop migrated legacy refs once all writes succeeded.
        if refs_to_drop and not dry_run:
            dropped = git.drop_many(store, refs_to_drop)
            failed = {ref: err for ref, err in dropped.items() if err}
            if failed:
                detail = "; ".join(
                    f"{ref}: {err}" for ref, err in sorted(failed.items())
                )
                fail(f"migrate-scheduled: could not delete legacy refs ({detail})")

    if not lines:
        return [f"  {prefix}migrate-scheduled: nothing to migrate"]
    return lines
