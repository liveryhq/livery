"""Provision a dummy test workspace's ``.toolroom`` from an existing checkout's lock."""

from __future__ import annotations

import shutil
from pathlib import Path


def _link_matching_bins(
    source_bin: Path, target_bin: Path, entry_points: tuple[str, ...]
) -> None:
    if not source_bin.is_dir():
        return
    target_bin.mkdir(parents=True, exist_ok=True)
    names = {Path(ep).name for ep in entry_points}
    for entry in source_bin.iterdir():
        if entry.name not in names and entry.stem not in names:
            continue
        dest = target_bin / entry.name
        if dest.exists() or dest.is_symlink():
            continue
        try:
            dest.symlink_to(entry.resolve())
        except OSError:
            shutil.copy2(entry, dest)


def _real_store_home(src_receipts: dict[str, object]) -> object:
    from livery.toolroom import Home, ToolReceipt
    from livery.workshop._tools import store_home

    for receipt in src_receipts.values():
        if not isinstance(receipt, ToolReceipt) or not receipt.tool_dir:
            continue
        parents = Path(receipt.tool_dir).parents
        if len(parents) >= 3 and (parents[2] / "tools").is_dir():
            return Home(parents[2])
    return store_home()


def materialise_test_env(
    dummy_root: Path,
    source_root: Path,
    names: tuple[str, ...] = (),
    *,
    offline: bool = False,
) -> tuple[str, ...]:
    """Copy *source_root*'s lock to *dummy_root* and materialise *names* from the store.

    Fast-paths tools already provisioned in *source_root*'s ``.toolroom`` so
    tests remain self-contained even when ``footman_pytest`` redirects
    ``FOOTMAN_DATA_DIR`` to an empty session scratch directory.

    Returns:
        The names of tools whose receipts were written into *dummy_root*.
    """
    from livery.footman import fail
    from livery.toolroom import (
        LOCK_FILE,
        Catalogue,
        EnvError,
        Home,
        read_table,
        sources_from_table,
    )
    from livery.workshop._tools import (
        PINNED_TOOLS,
        bin_dir,
        current_lock,
        this_host,
        tool_env,
        tool_receipts,
        try_deployed_tool,
    )

    src_lock_file = source_root / LOCK_FILE
    dst_lock_file = dummy_root / LOCK_FILE
    if not src_lock_file.is_file():
        fail(f"{source_root}: missing {LOCK_FILE} for materialise_test_env")
    src_lock = current_lock(source_root)
    if src_lock is None:
        fail(f"{source_root}: could not load {LOCK_FILE}")
    if not dst_lock_file.is_file():
        dst_lock_file.write_text(
            src_lock_file.read_text(encoding="utf-8"), encoding="utf-8"
        )
    host = this_host()
    try:
        src_receipts = tool_receipts(source_root)
    except (EnvError, ValueError):
        src_receipts = {}
    if names:
        pinned_available = tuple(p for p in PINNED_TOOLS if p in src_receipts)
        wanted = tuple(dict.fromkeys((*pinned_available, *names)))
    else:
        wanted = tuple(
            name for name in src_lock.tools if name in src_lock.on_host(host)
        )

    dst_env = tool_env(dummy_root)
    dst_receipts = dst_env.receipts()
    satisfied: list[str] = []
    remaining: list[str] = []
    for name in wanted:
        receipt = src_receipts.get(name)
        if receipt is not None and (
            try_deployed_tool(source_root, name) is not None
            or (
                receipt.mode == "none"
                and (
                    bool(receipt.env)
                    or (bool(receipt.tool_dir) and Path(receipt.tool_dir).is_dir())
                )
            )
        ):
            dst_receipts[name] = receipt
            if receipt.mode == "link":
                _link_matching_bins(
                    bin_dir(source_root), bin_dir(dummy_root), receipt.entry_points
                )
            satisfied.append(name)
        else:
            remaining.append(name)
    if satisfied:
        dst_env.write_receipts(dst_receipts, host=host)

    if not remaining:
        return tuple(satisfied)

    src_table = read_table(source_root)
    raw_modes = src_table.get("modes", {})
    modes = dict(raw_modes) if isinstance(raw_modes, dict) else {}
    home = _real_store_home(dict(src_receipts))
    assert isinstance(home, Home)
    listing = Catalogue.from_table(source_root, src_table, home=home, offline=offline)
    try:
        created = dst_env.create(
            src_lock,
            listing,
            home=home,
            sources=sources_from_table(src_table, source_root),
            offline=offline,
            strict=True,
            modes=modes,
            modes_where="workshop.toml: [toolroom] modes",
            floors={},
            names=tuple(remaining),
            lock_path=dst_lock_file,
            config_path=dummy_root / "workshop.toml",
        )
    except EnvError as exc:
        fail(str(exc))
    satisfied.extend(item.receipt.tool for item in created if item.receipt is not None)
    return tuple(satisfied)
