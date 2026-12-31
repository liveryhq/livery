"""``fm store.ls`` and ``fm store.show``: the state store, read by hand.

Every row the workshop keeps is a declared series of the state store
([livery.git][]), gathered in one place
([livery.workshop._series][]). ``store.ls`` names each series and
family with its scope (local, or remote and mirrored by a sync, or
remote and fetched on read), its window, and what it holds; ``store.show``
prints a series' rows newest first through the same reader the
verdicts use, so what a person reads is what the gate judged. Both
only read: the gate's verbs write, and the janitor bounds.
"""

from __future__ import annotations

import json as _json
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any

from livery import git
from livery.footman import doc, fail, group
from livery.workshop._ci_context import state_store
from livery.workshop._extensions import workspace_root

_MIB = 1024 * 1024

store = group("store", help="The state store, read by hand")


def _root() -> Path:
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    return root


def _declared(root: Path) -> tuple[git.Series | git.Keyed, ...]:
    from livery.workshop._series import declared

    return declared(root)


def _scope(item: git.Series | git.Keyed) -> str:
    """Where *item* lives, how a desk reads it, and its window."""
    from livery.workshop._series import mirrored

    window = "no window" if item.window is None else f"window {item.window}"
    if item.local:
        where = "local"
    elif mirrored(item):
        where = "remote, mirrored by sync"
    else:
        where = "remote, fetched on read"
    return f"{where}, {window}"


def _refs_object_bytes(root: Path, refs: Sequence[str], *, disk: bool = False) -> int:
    """Total raw or on-disk bytes of every git object reachable from *refs*."""
    if not refs:
        return 0
    rev = git.call(root, "rev-list", "--objects", *refs)
    if rev.code != 0 or not rev.stdout.strip():
        return 0
    oids = "\n".join(
        line.split()[0] for line in rev.stdout.splitlines() if line.strip()
    )
    if not oids:
        return 0
    fmt = "%(objectsize:disk)" if disk else "%(objectsize)"
    cat = git.call(root, "cat-file", f"--batch-check={fmt}", input=oids + "\n")
    if cat.code != 0:
        return 0
    return sum(int(line) for line in cat.stdout.splitlines() if line.strip().isdigit())


def _sizes_summary(
    root: Path, local_refs: dict[str, str], fetched_refs: dict[str, str]
) -> str:
    """Footer line comparing reachable state-store MiB against unreachable cruft MiB."""
    from livery.workshop._sweep import (
        _common_git_dir,
        _objects_disk_bytes,
        _reachable_disk_bytes,
    )

    store_refs = sorted(set(local_refs) | set(fetched_refs))
    store_bytes = _refs_object_bytes(root, store_refs, disk=True)
    common = _common_git_dir(root)
    total_bytes = _objects_disk_bytes(common / "objects") if common is not None else 0
    reachable = _reachable_disk_bytes(root)
    cruft_bytes = max(0, total_bytes - reachable) if reachable is not None else 0
    return (
        f"  sizes: reachable state store {store_bytes / _MIB:.2f} MiB,"
        f" unreachable .git/objects cruft {cruft_bytes / _MIB:.2f} MiB"
        f" (total .git/objects {total_bytes / _MIB:.2f} MiB)"
    )


def ls_flow(root: Path, *, sizes: bool = False) -> list[str]:
    """One line per declared series or family: scope, window, and what it holds.

    Lists the remote namespace in one ``ls-remote`` without downloading
    keyed-family packs up front; top-level series count entries from
    trees without decompressing row blobs, and desk reads run inside a
    quarantined object store so zero unreachable packs remain in
    ``.git/objects``. With *sizes*, appends per-series locally held raw
    MiB and a summary footer comparing reachable state-store MiB with
    unreachable ``.git/objects`` cruft MiB.
    """
    target_store = state_store(root)
    with git.remote_snapshot(target_store, quarantine=not target_store.in_ci):
        return _ls_lines(root, sizes=sizes)


def _ls_lines(root: Path, *, sizes: bool = False) -> list[str]:
    from livery.workshop._series import mirrored

    target_store = state_store(root)
    local_refs = (
        (git.list_refs(target_store, git.LOCAL_NAMESPACE) or {}) if sizes else {}
    )
    fetched_refs = (
        (git.list_refs(target_store, git.FETCHED_NAMESPACE) or {}) if sizes else {}
    )
    lines: list[str] = []
    for item in _declared(root):
        if isinstance(item, git.Series):
            found = item.names(target_store)
            if found.failed:
                held = found.reason
            else:
                count = sum(1 for name in found.unread if not item.blob(name))
                held = f"{count} row(s)"
            if sizes:
                held_ref = (
                    item.ref
                    if item.local
                    else (git.FETCHED_NAMESPACE + item.name if mirrored(item) else "")
                )
                if held_ref and (held_ref in local_refs or held_ref in fetched_refs):
                    raw_bytes = _refs_object_bytes(root, (held_ref,))
                    held += f", {raw_bytes / _MIB:.2f} MiB"
            lines.append(f"  {item.name}: {_scope(item)}; {held}")
            continue
        keys = item.listed(target_store)
        held = "could not be listed" if keys is None else f"{len(keys)} key(s)"
        if sizes:
            prefix = (
                item.prefix if item.local else f"{git.FETCHED_NAMESPACE}{item.name}/"
            )
            pool = local_refs if item.local else fetched_refs
            matched = sorted(ref for ref in pool if ref.startswith(prefix))
            if matched:
                raw_bytes = _refs_object_bytes(root, matched)
                held += f", {raw_bytes / _MIB:.2f} MiB"
        spelled = "/".join(f"<{part}>" for part in item.keys)
        lines.append(f"  {item.name}/{spelled}: {_scope(item)}; {held}")
    if sizes:
        lines.append(_sizes_summary(root, local_refs, fetched_refs))
    return lines


def _compact(fields: dict[str, Any]) -> str:
    """The row's fields on one line: scalars as they are, containers by size."""
    parts: list[str] = []
    for name, value in sorted(fields.items()):
        if isinstance(value, dict):
            parts.append(f"{name}: {{{len(value)} entries}}")
        elif isinstance(value, list):
            parts.append(f"{name}: [{len(value)} items]")
        else:
            parts.append(f"{name}: {value}")
    return ", ".join(parts)


def _select_row(rows: tuple[git.Row, ...], name: str, ref: str) -> git.Row:
    """Pick one row of *ref* by exact *name* or unique prefix, or refuse."""
    exact = [entry for entry in rows if entry.name == name]
    if exact:
        return exact[0]
    prefix = [entry for entry in rows if entry.name.startswith(name)]
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        sample = ", ".join(entry.name for entry in prefix[:5])
        fail(f"{name!r} matches {len(prefix)} rows in {ref}: {sample}")
    newest = ", ".join(entry.name for entry in rows[:5])
    hint = f"; newest: {newest}" if newest else " (series is empty)"
    fail(f"no row matching {name!r} in {ref}{hint}")


def show_data(
    root: Path,
    name: str,
    *,
    key: str = "",
    row: str = "",
    run: str = "",
    item: str = "",
    differences: bool = False,
    flaky: bool = False,
    escapes: bool = False,
    limit: int = 0,
) -> tuple[list[str], object]:
    """Return ``(human_lines, structured_payload)`` for ``fm store.show``."""
    if limit < 0:
        fail("limit must be non-negative")
    if row and limit:
        fail("cannot combine --row and --limit")
    declared = _declared(root)
    series_decl = next((each for each in declared if each.name == name), None)
    if series_decl is None:
        fail(
            f"no series named {name!r}; the series are"
            f" {', '.join(each.name for each in declared)}"
        )
    if run and name != "proved":
        fail("--run applies only to the proved family")
    if item and name != "proved":
        fail("--item applies only to the proved family")
    if differences and name != "proved":
        fail("--differences applies only to the proved family")
    if flaky and name != "proved":
        fail("--flaky applies only to the proved family")
    if escapes and name != "proved":
        fail("--escapes applies only to the proved family")
    if differences and (key or row or run or item or flaky or escapes):
        fail(
            "cannot combine --differences with --key, --row, --run, --item,"
            " --flaky, or --escapes"
        )
    if flaky and (key or row or run or item or escapes):
        fail("cannot combine --flaky with --key, --row, --run, --item, or --escapes")
    if escapes and (key or row or run or item):
        fail("cannot combine --escapes with --key, --row, --run, or --item")
    if item and (key or row or run):
        fail("cannot combine --item with --key, --row, or --run")
    target_store = state_store(root)
    quarantine = not target_store.in_ci
    if differences:
        from livery.workshop._proved import SHADOW_DIFFS

        with git.remote_snapshot(
            target_store, fetch=(SHADOW_DIFFS.name,), quarantine=quarantine
        ):
            return _show_proved_differences_data(root, limit=limit)
    if flaky:
        with git.remote_snapshot(target_store, fetch=(name,), quarantine=quarantine):
            return _show_proved_flaky_data(root, limit=limit)
    if escapes:
        from livery.workshop._proved import ESCAPES

        with git.remote_snapshot(
            target_store, fetch=(ESCAPES.name,), quarantine=quarantine
        ):
            return _show_proved_escapes_data(root, limit=limit)
    if item:
        with git.remote_snapshot(target_store, fetch=(name,), quarantine=quarantine):
            return _show_proved_item_data(root, item, limit=limit)
    if name == "measures" and not row and not key:
        with git.remote_snapshot(target_store, fetch=(name,), quarantine=quarantine):
            return _show_measures_data(root, limit=limit)
    if series_decl.local:
        return _show_item_data(
            root,
            series_decl,
            key=key,
            row=row,
            run=run,
            limit=limit,
        )
    with git.remote_snapshot(target_store, fetch=(name,), quarantine=quarantine):
        return _show_item_data(
            root,
            series_decl,
            key=key,
            row=row,
            run=run,
            limit=limit,
        )


def show_flow(
    root: Path,
    name: str,
    *,
    key: str = "",
    row: str = "",
    run: str = "",
    item: str = "",
    differences: bool = False,
    flaky: bool = False,
    escapes: bool = False,
    limit: int = 0,
    as_json: bool = False,
) -> list[str]:
    """A series' rows newest first, a single row in full, or the rows as JSON.

    Refuses an unknown name (naming the known ones), a negative
    *limit*, combining *row* and *limit*, a family without its key
    (listing the keys it holds, unless *run*, *item* or *differences*
    inspects the ``proved`` family), a key of the wrong shape, an unknown
    or ambiguous *row*, and a series the store cannot read (with the
    store's reason). Local series read directly from the checkout's git
    directory; remote series go through one listing of the remote
    namespace.
    """
    lines, payload = show_data(
        root,
        name,
        key=key,
        row=row,
        run=run,
        item=item,
        differences=differences,
        flaky=flaky,
        escapes=escapes,
        limit=limit,
    )
    if as_json and payload is not None:
        return [_json.dumps(payload, indent=1, sort_keys=True)]
    return lines


def _show_proved_escapes_data(root: Path, *, limit: int) -> tuple[list[str], object]:
    """Format recorded selection escapes caught by scheduled full runs."""
    from livery.workshop._proved import read_escapes

    found, why = read_escapes(root, limit=limit)
    if why:
        fail(why)
    payload = [e.to_dict() for e in found]
    if not found:
        return ["  proved: no escapes recorded"], payload
    lines = [f"  proved (escapes): {len(found)} record(s)"]
    for esc in found:
        changed = ", ".join(esc.changed_files[:5]) or "(unknown)"
        if len(esc.changed_files) > 5:
            changed += f", +{len(esc.changed_files) - 5} more"
        lines.append(
            f"  {esc.unit}  [{esc.leg}]  package={esc.package}"
            f"  changed={changed}  {esc.when or '(unstamped)'}"
        )
    return lines, payload


def _entry_platform_dict(unit_row: Any, entry: Any) -> dict[str, str]:
    """Resolve platform dictionary for *entry* from *unit_row*'s descriptors."""
    desc = unit_row.resolve_descriptor(entry.hermetic_fp)
    return desc.platform.to_dict() if desc is not None else {}


def _show_proved_flaky_data(root: Path, *, limit: int) -> tuple[list[str], object]:
    """Format flagged flaky unit entries across proved refs."""
    from livery.workshop._proved import GREEN, RED, flaky_units

    matched, why = flaky_units(root)
    if why:
        fail(why)
    selected = matched[:limit] if limit else matched
    payload = [
        {
            "base": base,
            "leg": leg,
            "platform": _entry_platform_dict(unit_row, entry),
            "step": unit_row.step,
            "target": unit_row.target,
            "unit": unit_row.unit,
            **entry.to_dict(),
        }
        for base, leg, unit_row, entry in selected
    ]
    if not selected:
        return ["  proved: no flaky units recorded"], payload
    lines = [f"  proved (flaky): {len(selected)} record(s)"]
    for base, leg, unit_row, entry in selected:
        greens = entry.counts.get(GREEN, 0)
        reds = entry.counts.get(RED, 0)
        lines.append(
            f"  {unit_row.unit}  [{base}/{leg}]  [flaky]  green={greens} red={reds}"
            f"  fp={entry.fingerprint[:12]}  {entry.when or '(unstamped)'}"
        )
    return lines, payload


def _show_proved_item_data(
    root: Path, item_path: str, *, limit: int
) -> tuple[list[str], object]:
    """Format recorded reads for one test *item_path* across proved refs."""
    from livery.workshop._proved import (
        HermeticDescriptor,
        explain_item_hermetic_diffs,
        item_read_details,
    )

    matched, why = item_read_details(root, item_path)
    if why:
        fail(why)
    selected = matched[:limit] if limit else matched
    cur_desc = HermeticDescriptor.capture(root) if selected else None
    diffs_per_row: list[tuple[str, ...]] = [
        explain_item_hermetic_diffs(
            root,
            unit_row,
            entry,
            decoded,
            current_descriptor=cur_desc,
            exact_image=False,
        )
        for _base, _leg, unit_row, entry, decoded in selected
    ]
    payload = [
        {
            "base": base,
            "hermetic_diffs": list(h_diffs),
            "leg": leg,
            "platform": _entry_platform_dict(unit_row, entry),
            "reads": decoded.to_dict() if decoded is not None else None,
            "step": unit_row.step,
            "target": unit_row.target,
            "unit": unit_row.unit,
            **entry.to_dict(),
        }
        for (base, leg, unit_row, entry, decoded), h_diffs in zip(
            selected, diffs_per_row, strict=True
        )
    ]
    if not selected:
        return [f"  proved: no rows for item {item_path}"], payload
    lines = [f"  proved (item {item_path}): {len(selected)} record(s)"]
    for (base, leg, unit_row, entry, decoded), h_diffs in zip(
        selected, diffs_per_row, strict=True
    ):
        flaky = " [flaky]" if entry.flaky else ""
        lines.append(
            f"  {unit_row.unit}  [{base}/{leg}]  {entry.verdict}{flaky}"
            f"  fp={entry.fingerprint[:12]}  hfp={entry.hermetic_fp.hex()[:12]}"
            f"  {entry.when or '(unstamped)'}"
        )
        if h_diffs:
            lines.append(f"    hermetic-diff ({len(h_diffs)}):")
            for d_line in h_diffs:
                lines.append(f"      {d_line}")
        if decoded is None:
            lines.append("    reads: (none recorded)")
            continue
        if decoded.unrecorded:
            lines.append("    unrecorded: child lost observer hook")
        lines.append(f"    files ({len(decoded.files)}):")
        for path in sorted(decoded.files):
            lines.append(f"      {path}")
        if decoded.pieces:
            lines.append(f"    pieces ({len(decoded.pieces)}):")
            for p_path, p_name in sorted(decoded.pieces):
                lines.append(f"      {p_path}#{p_name}")
        if decoded.absent:
            lines.append(f"    absent ({len(decoded.absent)}):")
            for path in decoded.absent:
                lines.append(f"      {path}")
        if decoded.dirs:
            lines.append(f"    dirs ({len(decoded.dirs)}):")
            for path in sorted(decoded.dirs):
                lines.append(f"      {path}")
        if decoded.dists:
            rec_desc = unit_row.resolve_descriptor(entry.hermetic_fp)
            lines.append(f"    dists ({len(decoded.dists)}):")
            for dist, inline_ver in sorted(decoded.dists.items()):
                ver = inline_ver or (
                    rec_desc.dists.get(dist, "") if rec_desc is not None else ""
                )
                lines.append(f"      {dist}=={ver}" if ver else f"      {dist}")
        if decoded.native_tools:
            lines.append(f"    native-tools: {', '.join(decoded.native_tools)}")
        if decoded.env_keys:
            lines.append(f"    env-keys: {', '.join(decoded.env_keys)}")
    return lines, payload


def _show_measures_data(root: Path, *, limit: int) -> tuple[list[str], object]:
    """Format recorded ``measures`` rows (including ``selected`` share per run)."""
    from livery.workshop._proved import read_measures

    rows, why = read_measures(root, limit=limit)
    if why:
        fail(why)
    payload = list(rows)
    if not rows:
        return ["  measures: no rows recorded yet"], payload
    selected_rows = [r for r in rows if r.get("measure") == "selected"]
    summary = f"  measures: {len(rows)} row(s)"
    if selected_rows:
        mean_items = (
            sum(float(r.get("items-ratio", 0.0)) for r in selected_rows)
            / len(selected_rows)
            * 100.0
        )
        mean_secs = (
            sum(float(r.get("seconds-ratio", 0.0)) for r in selected_rows)
            / len(selected_rows)
            * 100.0
        )
        summary += (
            f" (selected mean: {mean_items:.1f}% items, {mean_secs:.1f}% test seconds)"
        )
    lines = [summary]
    for entry in rows:
        run_id = entry.get("run", "")
        leg = entry.get("leg", "")
        branch = entry.get("branch", "")
        when = entry.get("when", "")
        if entry.get("measure") == "selected":
            i_sel = entry.get("items-selected", 0)
            i_tot = entry.get("items-total", 0)
            i_pct = float(entry.get("items-ratio", 0.0)) * 100.0
            s_sel = float(entry.get("seconds-selected", 0.0))
            s_tot = float(entry.get("seconds-total", 0.0))
            s_pct = float(entry.get("seconds-ratio", 0.0)) * 100.0
            lines.append(
                f"  run={run_id}  {leg}"
                f"  selected: {i_sel}/{i_tot} items ({i_pct:.1f}%),"
                f" {s_sel:.1f}/{s_tot:.1f}s ({s_pct:.1f}%)  [{branch}]  {when}"
            )
        else:
            lines.append(f"  run={run_id}  {leg}  {_compact(entry)}")
    return lines, payload


def _show_proved_differences_data(
    root: Path, *, limit: int
) -> tuple[list[str], object]:
    """Format recorded shadow differences across CI runs."""
    from livery.workshop._proved import read_shadow_differences

    total, rows, why = read_shadow_differences(root, limit=limit)
    if why:
        fail(why)
    payload = list(rows)
    if total == 0:
        return ["  proved: no shadow runs recorded yet"], payload
    if not rows:
        return [f"  proved: 0 differences across {total} run(s)"], payload
    lines = [
        f"  proved: {len(rows)} run(s) with differences (of {total} shadow run(s))"
    ]
    for entry in rows:
        diffs = entry.get("differences") or []
        lines.append(
            f"  run {entry.get('run', '?')}  [{entry.get('leg', '?')}]"
            f"  branch={entry.get('branch', '?')}"
            f"  {len(diffs)} difference(s)  {entry.get('when', '(unstamped)')}"
        )
        for diff in diffs:
            if not isinstance(diff, dict):
                continue
            lines.append(
                f"    {diff.get('unit', '?')}: today={diff.get('today', '?')},"
                f" proved={diff.get('proved', '?')} ({diff.get('reason', '')})"
            )
    return lines, payload


def _show_proved_run_data(
    root: Path, run_id: str, *, limit: int
) -> tuple[list[str], object]:
    """Format every proved unit entry written by *run_id* across legs."""
    from livery.workshop._proved import rows_for_run

    matched, why = rows_for_run(root, run_id)
    if why:
        fail(why)
    selected = matched[:limit] if limit else matched
    payload = [
        {
            "base": base,
            "leg": leg,
            "platform": _entry_platform_dict(unit_row, entry),
            "step": unit_row.step,
            "target": unit_row.target,
            "unit": unit_row.unit,
            **entry.to_dict(),
        }
        for base, leg, unit_row, entry in selected
    ]
    if not selected:
        return [f"  proved: no rows for run {run_id}"], payload
    header = (
        f"  proved (run {run_id}): showing {len(selected)} of {len(matched)} row(s)"
        if limit and len(selected) < len(matched)
        else f"  proved (run {run_id}): {len(matched)} row(s)"
    )
    lines = [header]
    for base, leg, unit_row, entry in selected:
        flaky = " [flaky]" if entry.flaky else ""
        lines.append(
            f"  {unit_row.unit}  [{base}/{leg}]  {entry.verdict}{flaky}"
            f"  fp={entry.fingerprint[:12]}  {entry.when or '(unstamped)'}"
        )
    return lines, payload


def _show_item_data(
    root: Path,
    item: git.Series | git.Keyed,
    *,
    key: str = "",
    row: str = "",
    run: str = "",
    limit: int = 0,
) -> tuple[list[str], object]:
    if run and item.name == "proved":
        return _show_proved_run_data(root, run, limit=limit)
    parts = tuple(part for part in key.split(",") if part) if key else ()
    if isinstance(item, git.Keyed):
        if not parts:
            if row:
                fail(f"{item.name} is keyed; pass --key with --row")
            keys = item.listed(state_store(root))
            if keys is None:
                fail(f"{item.name}: its keys could not be listed")
            spelled = ",".join(f"<{part}>" for part in item.keys)
            lines = [f"  {item.name} is keyed; --key={spelled} picks one of:"]
            lines += [f"    {','.join(found)}" for found in keys] or ["    (none yet)"]
            # Keep `as_json=True` on show_flow returning human lines when no key
            # was given (existing behavior), while store_show exposes the keys.
            return lines, None
        if len(parts) != len(item.keys):
            fail(
                f"{item.name} is keyed by {', '.join(item.keys)}; --key names"
                f" {len(parts)} part(s)"
            )
        series = item.at(*parts)
    elif parts:
        fail(f"{item.name} is not keyed; drop --key")
    else:
        series = item
    found = series.rows(state_store(root))
    if found.failed:
        fail(found.reason)
    if row:
        matched = _select_row(found.rows, row, series.ref)
        row_payload = {"name": matched.name, **matched.data}
        return [_json.dumps(row_payload, indent=1, sort_keys=True)], row_payload
    selected = found.rows[:limit] if limit else found.rows
    rows_payload = [{"name": entry.name, **entry.data} for entry in selected]
    if limit and len(selected) < len(found.rows):
        header = f"  {series.ref}: showing {len(selected)} of {len(found.rows)} row(s)"
    else:
        header = f"  {series.ref}: {len(found.rows)} row(s)"
    lines = [header]
    for entry in selected:
        fields = {k: v for k, v in entry.data.items() if k not in ("schema", "when")}
        lines.append(f"  {entry.name}  {entry.when or '(unstamped)'}")
        lines.append(f"    {_compact(fields)}")
    lines.extend(f"  {skipped}" for skipped in found.skipped)
    return lines, rows_payload


@store.task(name="ls", effect="query")
def store_ls(
    sizes: Annotated[
        bool, doc("include reachable and unreachable git object sizes")
    ] = False,
) -> None:
    """List every series the workshop keeps: its scope, its window, what it holds.

    A remote series is read from origin, a local one from this
    checkout's git directory; a series that cannot be read prints the
    store's reason in its place.
    """
    for line in ls_flow(_root(), sizes=sizes):
        print(line)


@store.task(name="show", effect="query")
def store_show(
    series: Annotated[str, doc("the series' name, as store.ls lists it")],
    key: Annotated[str, doc("a family's key, its parts comma-separated")] = "",
    row: Annotated[str, doc("one row by name or unique prefix, printed in full")] = "",
    run: Annotated[str, doc("filter proved rows to one forge run id")] = "",
    item: Annotated[str, doc("show recorded reads for one proved test item path")] = "",
    differences: Annotated[
        bool, doc("list shadow comparison differences for the proved family")
    ] = False,
    flaky: Annotated[
        bool, doc("list units flagged flaky (both green and red on one fingerprint)")
    ] = False,
    escapes: Annotated[
        bool, doc("list selection escapes caught on scheduled audit runs")
    ] = False,
    limit: Annotated[int, doc("maximum number of newest rows to show (0 for all)")] = 0,
) -> object:
    """Print a series' rows newest first, through the reader the verdicts use.

    Each row prints as its file name and stamp, then its fields on one
    line with containers by size; ``--row`` prints one row in full as
    JSON (by exact name or unique prefix, as the ``diagnostics:`` line
    names it), ``--run`` lists every row written by one run in the
    ``proved`` family, ``--item`` lists what one test item read in the
    ``proved`` family, ``--differences`` lists shadow comparison
    disagreements recorded for the ``proved`` family, ``--flaky`` lists
    units flagged flaky in the ``proved`` family, ``--escapes`` lists
    selection escapes recorded for the ``proved`` family, and ``--limit``
    caps how many newest rows print. Pass global ``fm --json store.show``
    to read the selected rows as structured data in ``returned``. A family
    (``store.ls`` shows its key parts) is shown one key at a time, and
    without ``--key`` lists the keys it holds.
    """
    lines, payload = show_data(
        _root(),
        series,
        key=key,
        row=row,
        run=run,
        item=item,
        differences=differences,
        flaky=flaky,
        escapes=escapes,
        limit=limit,
    )
    for line in lines:
        print(line)
    return payload
