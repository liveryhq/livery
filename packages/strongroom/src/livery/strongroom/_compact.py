"""Pack compaction: dead-space reclamation, zstd dictionaries, and prefix deltas."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from livery.strongroom._backends._local import unlink_atomic
from livery.strongroom._formats._blake3 import compute_digest_bytes
from livery.strongroom._formats._compression import (
    ENCODING_ZSTD_DELTA,
    ENCODING_ZSTD_DICT,
    compress_with_bypass,
    compress_zstd_delta,
    compress_zstd_dict,
    train_dictionary,
)
from livery.strongroom._formats._pack import (
    PackInputEntry,
    build_pack_and_idx,
    decode_idx,
    pack_read_entry,
)
from livery.strongroom._objects import ObjectEngine, detect_kind_hint
from livery.strongroom._sweep import DEFAULT_GRACE_NS, _active_epoch_cutoff


@dataclass(frozen=True)
class CompactResult:
    """Summary counters returned by `compact`."""

    packs_before: int
    packs_after: int
    bytes_before: int
    bytes_after: int
    dict_digest: bytes | None = None


def compact(
    engine: ObjectEngine,
    *,
    live_digests: set[bytes] | None = None,
    train_dict: bool = False,
    delta_pairs: Mapping[bytes, bytes] | None = None,
    auto_delta: bool = False,
    delta_window: int = 4,
    dict_size: int = 8192,
    grace_ns: int = DEFAULT_GRACE_NS,
    cutoff_ns: int | None = None,
) -> CompactResult:
    """Compact sealed packs, optionally training a zstd dictionary or prefix deltas."""
    engine.seal()
    pack_dir = engine._pack_dir
    if not pack_dir.exists():
        return CompactResult(0, 0, 0, 0)
    pack_files = sorted(pack_dir.glob("*.pack"))
    if not pack_files:
        return CompactResult(0, 0, 0, 0)

    effective_cutoff_ns = (
        _active_epoch_cutoff(engine, grace_ns=grace_ns)
        if cutoff_ns is None
        else cutoff_ns
    )

    bytes_before = sum(
        p.stat().st_size
        + (
            p.with_suffix(".idx").stat().st_size
            if p.with_suffix(".idx").is_file()
            else 0
        )
        for p in pack_files
    )

    plains: dict[bytes, bytes] = {}
    hints: dict[bytes, int] = {}
    kept_packs: set[str] = set()
    kept_bytes = 0
    seen_digests: set[bytes] = set()
    allow_skip_full = not train_dict and not delta_pairs and not auto_delta
    rewritten_packs: list[Path] = []
    for pack_path in pack_files:
        idx_path = pack_path.with_suffix(".idx")
        try:
            pack_stat = pack_path.stat()
        except FileNotFoundError:
            continue
        idx = decode_idx(idx_path.read_bytes(), algorithm=engine.manifest.algorithm)
        pack_size = pack_stat.st_size
        is_fresh = (
            live_digests is not None and pack_stat.st_mtime_ns >= effective_cutoff_ns
        )
        has_dead = live_digests is not None and any(
            d not in live_digests for d in idx.digests
        )
        has_dup = any(d in seen_digests for d in idx.digests)
        if is_fresh or (
            allow_skip_full
            and pack_size >= engine.policy.pack_target
            and not has_dead
            and not has_dup
        ):
            kept_packs.add(pack_path.name)
            kept_bytes += pack_size + (
                idx_path.stat().st_size if idx_path.is_file() else 0
            )
            seen_digests.update(idx.digests)
            continue
        rewritten_packs.append(pack_path)
        pack_data = pack_path.read_bytes()
        for digest, row in zip(idx.digests, idx.rows, strict=True):
            seen_digests.add(digest)
            if live_digests is not None and digest not in live_digests:
                continue
            if digest in plains:
                continue
            offset, _plain_size, _crc, _enc, _flags = row
            plain = pack_read_entry(
                pack_data,
                offset,
                expected_digest=digest,
                idx=idx,
                algorithm=engine.manifest.algorithm,
            )
            plains[digest] = plain
            hints[digest] = pack_data[offset]
    if not rewritten_packs:
        return CompactResult(
            packs_before=len(pack_files),
            packs_after=len(kept_packs),
            bytes_before=bytes_before,
            bytes_after=kept_bytes,
        )

    entries: list[PackInputEntry] = []
    used_digests: set[bytes] = set()
    delta_map = dict(delta_pairs) if delta_pairs is not None else {}
    protected_bases: set[bytes] = set(delta_map.values())

    # 1. Encode requested raw-prefix deltas when smaller than standalone.
    for target_d, base_d in sorted(delta_map.items()):
        if target_d not in plains or base_d not in plains or target_d == base_d:
            continue
        target_plain = plains[target_d]
        base_plain = plains[base_d]
        if len(base_plain) < 8:
            continue
        _std_enc, std_payload = compress_with_bypass(
            target_plain,
            level=engine.policy.zstd_level,
            min_savings_pct=engine.policy.min_savings_pct,
        )
        delta_payload = compress_zstd_delta(
            target_plain, base_plain, level=engine.policy.zstd_level
        )
        if len(delta_payload) + 32 < len(std_payload):
            entries.append(
                PackInputEntry(
                    digest=target_d,
                    payload=delta_payload,
                    plain_size=len(target_plain),
                    kind_hint=hints[target_d],
                    encoding=ENCODING_ZSTD_DELTA,
                    ref_digest=base_d,
                )
            )
            used_digests.add(target_d)

    # 1b. Optionally pair similar-sized entries as depth-1 raw-prefix deltas.
    if auto_delta and delta_window >= 1:
        candidates = sorted(
            (
                d
                for d in plains
                if d not in used_digests
                and d not in protected_bases
                and len(plains[d]) >= 64
            ),
            key=lambda d: (hints[d], len(plains[d]), d),
        )
        recent_bases: list[bytes] = []
        for target_d in candidates:
            target_plain = plains[target_d]
            _std_enc, std_payload = compress_with_bypass(
                target_plain,
                level=engine.policy.zstd_level,
                min_savings_pct=engine.policy.min_savings_pct,
            )
            best_base: bytes | None = None
            best_payload = std_payload
            min_base_len = len(target_plain) >> 1
            for base_d in recent_bases:
                base_plain = plains[base_d]
                if len(base_plain) < min_base_len:
                    continue
                cand_payload = compress_zstd_delta(
                    target_plain, base_plain, level=engine.policy.zstd_level
                )
                if len(cand_payload) + 32 < len(best_payload):
                    best_payload = cand_payload
                    best_base = base_d
            if best_base is not None:
                entries.append(
                    PackInputEntry(
                        digest=target_d,
                        payload=best_payload,
                        plain_size=len(target_plain),
                        kind_hint=hints[target_d],
                        encoding=ENCODING_ZSTD_DELTA,
                        ref_digest=best_base,
                    )
                )
                used_digests.add(target_d)
                protected_bases.add(best_base)
            else:
                recent_bases.append(target_d)
                if len(recent_bases) > delta_window:
                    del recent_bases[0]

    # 2. Optionally train a shared zstd dictionary over remaining entries.
    dict_digest: bytes | None = None
    remaining_digests = [d for d in sorted(plains) if d not in used_digests]
    if train_dict and len(remaining_digests) >= 8:
        samples = [
            plains[d]
            for d in remaining_digests
            if d not in protected_bases and len(plains[d]) >= 16
        ]
        if len(samples) >= 8:
            dict_bytes = train_dictionary(samples, dict_size=dict_size)
            candidate_dict_d = compute_digest_bytes(
                dict_bytes, engine.manifest.algorithm
            )
            std_entries: list[PackInputEntry] = []
            dict_entries: list[PackInputEntry] = []
            std_total = 0
            dict_total = len(dict_bytes)
            for d in remaining_digests:
                raw = plains[d]
                s_enc, s_pay = compress_with_bypass(
                    raw,
                    level=engine.policy.zstd_level,
                    min_savings_pct=engine.policy.min_savings_pct,
                )
                std_entries.append(
                    PackInputEntry(
                        digest=d,
                        payload=s_pay,
                        plain_size=len(raw),
                        kind_hint=hints[d],
                        encoding=s_enc,
                    )
                )
                std_total += len(s_pay)
                if d not in protected_bases and d != candidate_dict_d:
                    d_pay = compress_zstd_dict(
                        raw, dict_bytes, level=engine.policy.zstd_level
                    )
                    if len(d_pay) + 32 < len(s_pay):
                        dict_entries.append(
                            PackInputEntry(
                                digest=d,
                                payload=d_pay,
                                plain_size=len(raw),
                                kind_hint=hints[d],
                                encoding=ENCODING_ZSTD_DICT,
                                ref_digest=candidate_dict_d,
                            )
                        )
                        dict_total += len(d_pay)
                        continue
                dict_entries.append(std_entries[-1])
                dict_total += len(s_pay)
            if dict_total < std_total:
                dict_digest = candidate_dict_d
                if candidate_dict_d not in plains:
                    d_enc, d_pay_self = compress_with_bypass(
                        dict_bytes,
                        level=engine.policy.zstd_level,
                        min_savings_pct=engine.policy.min_savings_pct,
                    )
                    entries.append(
                        PackInputEntry(
                            digest=candidate_dict_d,
                            payload=d_pay_self,
                            plain_size=len(dict_bytes),
                            kind_hint=detect_kind_hint(dict_bytes),
                            encoding=d_enc,
                        )
                    )
                entries.extend(dict_entries)
                used_digests.update(remaining_digests)

    # 3. Encode any remaining entries standalone.
    for d in remaining_digests:
        if d in used_digests:
            continue
        raw = plains[d]
        enc, payload = compress_with_bypass(
            raw,
            level=engine.policy.zstd_level,
            min_savings_pct=engine.policy.min_savings_pct,
        )
        entries.append(
            PackInputEntry(
                digest=d,
                payload=payload,
                plain_size=len(raw),
                kind_hint=hints[d],
                encoding=enc,
            )
        )

    batches = _roll_pack_batches(entries, target_bytes=engine.policy.pack_target)
    with engine._seal_lock:
        written_names: set[str] = set()
        bytes_after = kept_bytes
        for batch in batches:
            new_pack, new_idx, new_digest = build_pack_and_idx(
                batch, algorithm=engine.manifest.algorithm
            )
            new_name = f"{new_digest.hex()}.pack"
            engine._local.put(
                f"objects/pack/{new_name}",
                new_pack,
                if_none_match=True,
            )
            engine._local.put(
                f"objects/pack/{new_digest.hex()}.idx",
                new_idx,
                if_none_match=True,
            )
            written_names.add(new_name)
            bytes_after += len(new_pack) + len(new_idx)
        to_delete = ({p.name for p in rewritten_packs} - kept_packs) - written_names
        engine._rebuild_midx_locked(exclude_packs=to_delete)
        for old_name in sorted(to_delete):
            engine._close_pack_cache(old_name)
            old_pack = pack_dir / old_name
            unlink_atomic(old_pack, missing_ok=True)
            unlink_atomic(old_pack.with_suffix(".idx"), missing_ok=True)
        packs_after = len(kept_packs) + len(written_names)

    return CompactResult(
        packs_before=len(pack_files),
        packs_after=packs_after,
        bytes_before=bytes_before,
        bytes_after=bytes_after,
        dict_digest=dict_digest,
    )


def _roll_pack_batches(
    entries: list[PackInputEntry], *, target_bytes: int
) -> list[list[PackInputEntry]]:
    """Split *entries* into self-contained packs bounded near *target_bytes*."""
    if not entries:
        return []
    groups: list[list[PackInputEntry]] = []
    grouped_digests: dict[bytes, list[PackInputEntry]] = {}
    for entry in entries:
        if entry.ref_digest is None:
            grp = [entry]
            groups.append(grp)
            grouped_digests[entry.digest] = grp
    by_digest = {entry.digest: entry for entry in entries}
    for entry in entries:
        if entry.ref_digest is not None:
            root_d = entry.ref_digest
            while (parent := by_digest[root_d].ref_digest) is not None:
                root_d = parent
            grouped_digests[root_d].append(entry)
    batches: list[list[PackInputEntry]] = []
    cur: list[PackInputEntry] = []
    cur_size = 0
    for grp in groups:
        grp_size = sum(len(item.payload) for item in grp)
        if cur and cur_size + grp_size > target_bytes:
            batches.append(cur)
            cur = []
            cur_size = 0
        cur.extend(grp)
        cur_size += grp_size
    batches.append(cur)
    return batches
