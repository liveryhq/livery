//! Crash-safe pack compaction: dead-space reclamation, cycle/depth-sanitized raw-prefix
//! deltas (`<= MAX_PACK_REF_DEPTH`), shared `zstd` dictionary training, `index/seal.lock`
//! live `.roots` and tombstone protection, and `pack_target` rolling batches
//! (`spec/lifecycle.md`).

use std::collections::{BTreeMap, BTreeSet, HashMap};
#[cfg(feature = "fs")]
use std::fs;

use crate::compression::compress_with_bypass;
#[cfg(feature = "zstd")]
use crate::compression::{Encoding, compress_zstd_delta, compress_zstd_dict, train_dictionary};
use crate::dag::load_pruned_cuts_by_namespace;
#[cfg(feature = "zstd")]
use crate::digest::compute_digest_bytes;
use crate::digest::{DIGEST_SIZE, Digest};
use crate::error::Result;
use crate::objects::{ObjectEngine, is_staged_or_hidden};
use crate::pack::{
    MAX_PACK_REF_DEPTH, PackInputEntry, decode_idx, pack_read_entry_bounded, sanitize_delta_pairs,
};
use crate::refs::RefEngine;
#[cfg(feature = "fs")]
use crate::sweep::file_mtime_ns;
use crate::sweep::{
    DEFAULT_GRACE_NS, WalkTag, scan_refs_and_views, scan_writer_leases_and_roots, walk_reachable,
};

/// Default sliding-window width (`4`) for `auto_delta` candidate pairing.
pub const DEFAULT_DELTA_WINDOW: usize = 4;
/// Default trained `zstd` dictionary byte budget (`8192`).
pub const DEFAULT_DICT_SIZE: usize = 8192;

/// Configuration options controlling [`Store::compact`](crate::Store::compact).
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct CompactOptions {
    /// Optional set of live digests; unlisted packed entries are dropped during repacking
    /// (unless concurrently protected by active `refs/*`, `index/views/*`, or
    /// `index/writers/*.roots` leases).
    pub live_digests: Option<BTreeSet<Digest>>,
    /// Train a shared `zstd` dictionary when `>= 8` eligible entries remain.
    pub train_dict: bool,
    /// Explicit `(target_digest -> base_digest)` raw-prefix delta pairs.
    pub delta_pairs: BTreeMap<Digest, Digest>,
    /// Automatically pair similar-sized entries within `delta_window` as depth-1 deltas.
    pub auto_delta: bool,
    /// Sliding window size for `auto_delta` (`4`).
    pub delta_window: usize,
    /// Target trained `zstd` dictionary size in bytes (`8192`).
    pub dict_size: usize,
    /// Grace period in nanoseconds subtracted from active writer lease epochs.
    pub grace_ns: i64,
    /// Optional explicit nanosecond modification-time cutoff override.
    pub cutoff_ns: Option<i128>,
}

impl Default for CompactOptions {
    fn default() -> Self {
        Self {
            live_digests: None,
            train_dict: false,
            delta_pairs: BTreeMap::new(),
            auto_delta: false,
            delta_window: DEFAULT_DELTA_WINDOW,
            dict_size: DEFAULT_DICT_SIZE,
            grace_ns: DEFAULT_GRACE_NS,
            cutoff_ns: None,
        }
    }
}

/// Outcome report returned by [`Store::compact`](crate::Store::compact).
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct CompactReport {
    /// Number of `.pack` files present before compaction.
    pub packs_before: usize,
    /// Number of `.pack` files remaining after compaction.
    pub packs_after: usize,
    /// Combined `.pack` + `.idx` byte size before compaction.
    pub bytes_before: u64,
    /// Combined `.pack` + `.idx` byte size after compaction.
    pub bytes_after: u64,
    /// Content [`Digest`] of the trained `zstd` dictionary stored inside the compacted
    /// pack, when dictionary training improved total size.
    pub dict_digest: Option<Digest>,
}

pub(crate) fn roll_pack_batches(
    entries: Vec<PackInputEntry>,
    target_bytes: u64,
) -> Vec<Vec<PackInputEntry>> {
    if entries.is_empty() {
        return Vec::new();
    }
    let by_digest: HashMap<[u8; DIGEST_SIZE], &PackInputEntry> =
        entries.iter().map(|e| (*e.digest(), e)).collect();

    let mut group_order: Vec<[u8; DIGEST_SIZE]> = Vec::new();
    let mut groups: HashMap<[u8; DIGEST_SIZE], Vec<PackInputEntry>> = HashMap::new();

    for entry in &entries {
        if entry.ref_digest().is_none() {
            group_order.push(*entry.digest());
            groups.insert(*entry.digest(), vec![entry.clone()]);
        }
    }
    for entry in &entries {
        if let Some(mut root_d) = entry.ref_digest().copied() {
            let mut hops = 0usize;
            while let Some(parent) = by_digest.get(&root_d).and_then(|e| e.ref_digest()) {
                hops += 1;
                if hops > MAX_PACK_REF_DEPTH {
                    break;
                }
                root_d = *parent;
            }
            if let Some(grp) = groups.get_mut(&root_d) {
                grp.push(entry.clone());
            }
        }
    }

    let mut batches = Vec::new();
    let mut cur = Vec::new();
    let mut cur_size = 0u64;
    for root_d in group_order {
        let grp = groups.remove(&root_d).unwrap_or_default();
        let grp_size: u64 = grp.iter().map(|item| item.payload().len() as u64).sum();
        if !cur.is_empty() && cur_size + grp_size > target_bytes {
            batches.push(cur);
            cur = Vec::new();
            cur_size = 0;
        }
        cur.extend(grp);
        cur_size += grp_size;
    }
    if !cur.is_empty() {
        batches.push(cur);
    }
    batches
}

fn pack_is_fresh(
    #[cfg_attr(not(feature = "fs"), allow(unused_variables))] engine: &ObjectEngine,
    #[cfg_attr(not(feature = "fs"), allow(unused_variables))] pack_key: &str,
    effective_cutoff_ns: i128,
    started_ns: i128,
) -> bool {
    #[cfg(feature = "fs")]
    if let Some(lt) = engine.local_tier()
        && let Ok(meta) = fs::metadata(lt.root().join(pack_key))
    {
        return file_mtime_ns(&meta) >= effective_cutoff_ns;
    }
    started_ns >= effective_cutoff_ns
}

/// Compact sealed `.pack` files, reclaiming dead entries, rolling output packs near
/// `policy.pack_target()`, optionally training a shared `zstd` dictionary or prefix
/// deltas, and holding `index/seal.lock` across a final live-roots rescan before swapping
/// `index/midx` and unlinking superseded packs.
pub(crate) fn compact(
    engine: &ObjectEngine,
    refs: Option<&RefEngine>,
    opts: &CompactOptions,
) -> Result<CompactReport> {
    let mut pack_files: Vec<(String, String, u64)> = engine
        .tier()
        .list("objects/pack/", None)?
        .into_iter()
        .filter_map(|m| {
            let name = m.key().strip_prefix("objects/pack/")?.to_owned();
            (!name.contains('/') && !is_staged_or_hidden(&name) && name.ends_with(".pack"))
                .then_some((name, m.key().to_owned(), m.size()))
        })
        .collect();
    pack_files.sort_by(|a, b| a.0.cmp(&b.0));
    if pack_files.is_empty() {
        return Ok(CompactReport::default());
    }

    let started_ns = i128::from(engine.now_ns());
    let (lease_cutoff, pre_writer_roots) =
        scan_writer_leases_and_roots(engine, opts.grace_ns, true, None)?;
    let effective_cutoff_ns = opts.cutoff_ns.unwrap_or(lease_cutoff);

    let mut raw_live: Option<BTreeSet<[u8; DIGEST_SIZE]>> = opts
        .live_digests
        .as_ref()
        .map(|set| set.iter().map(|d| *d.as_bytes()).collect());

    if let Some(ref mut live) = raw_live
        && !pre_writer_roots.is_empty()
    {
        let midx = engine.load_or_sync_full_midx()?;
        let (extra, _) = walk_reachable(
            engine,
            &pre_writer_roots,
            &BTreeSet::new(),
            Some(&midx),
            true,
        )?;
        live.extend(extra);
    }

    let raw_delta_input: BTreeMap<[u8; DIGEST_SIZE], [u8; DIGEST_SIZE]> = opts
        .delta_pairs
        .iter()
        .map(|(k, v)| (*k.as_bytes(), *v.as_bytes()))
        .collect();
    let raw_delta_pairs = sanitize_delta_pairs(&raw_delta_input, MAX_PACK_REF_DEPTH);

    let mut bytes_before = 0u64;
    for (pack_name, _, pack_size) in &pack_files {
        let stem = pack_name.strip_suffix(".pack").unwrap_or(pack_name);
        let i_sz = engine
            .tier()
            .head(&format!("objects/pack/{stem}.idx"), None)
            .map(|m| m.size())
            .unwrap_or(0);
        bytes_before += pack_size + i_sz;
    }

    let alg = engine.algorithm();
    let policy = engine.policy();
    let max_entry_bytes = engine.max_pack_entry_bytes();
    let allow_skip_full = !opts.train_dict && raw_delta_pairs.is_empty() && !opts.auto_delta;

    let mut plains: BTreeMap<[u8; DIGEST_SIZE], Vec<u8>> = BTreeMap::new();
    let mut hints: HashMap<[u8; DIGEST_SIZE], u8> = HashMap::new();
    let mut kept_packs: BTreeSet<String> = BTreeSet::new();
    let mut kept_bytes = 0u64;
    let mut seen_digests: BTreeSet<[u8; DIGEST_SIZE]> = BTreeSet::new();
    type RewrittenPackRow = (String, String, Vec<([u8; DIGEST_SIZE], u64)>);
    let mut rewritten_packs: Vec<RewrittenPackRow> = Vec::new();

    for (pack_name, pack_key, pack_size) in &pack_files {
        let stem = pack_name.strip_suffix(".pack").unwrap_or(pack_name);
        let idx_key = format!("objects/pack/{stem}.idx");
        let idx_bytes = engine.tier().get(&idx_key, None)?;
        let idx = decode_idx(&idx_bytes, alg)?;
        let is_fresh =
            raw_live.is_some() && pack_is_fresh(engine, pack_key, effective_cutoff_ns, started_ns);
        let has_erased = idx.digests().iter().any(|d| engine.is_erased(d));
        let has_dead = has_erased
            || raw_live
                .as_ref()
                .is_some_and(|live| idx.digests().iter().any(|d| !live.contains(d)));
        let has_dup = idx.digests().iter().any(|d| seen_digests.contains(d));

        if (!has_erased && is_fresh)
            || (allow_skip_full && *pack_size >= policy.pack_target() && !has_dead && !has_dup)
        {
            kept_packs.insert(pack_name.clone());
            kept_bytes += *pack_size + idx_bytes.len() as u64;
            seen_digests.extend(idx.digests().iter().copied());
            continue;
        }

        let pack_data = engine.tier().get(pack_key, None)?;
        let mut omitted_in_this_pack = Vec::new();
        for row in idx.iter() {
            seen_digests.insert(row.digest);
            if engine.is_erased(&row.digest) {
                continue;
            }
            if let Some(ref live) = raw_live
                && !live.contains(&row.digest)
            {
                omitted_in_this_pack.push((row.digest, row.offset));
                continue;
            }
            if plains.contains_key(&row.digest) {
                continue;
            }
            let plain = pack_read_entry_bounded(
                &pack_data,
                row.offset,
                Some(&row.digest),
                Some(&idx),
                alg,
                max_entry_bytes,
            )?;
            let kh = pack_data
                .get(usize::try_from(row.offset).unwrap_or(0))
                .copied()
                .unwrap_or(0);
            plains.insert(row.digest, plain);
            hints.insert(row.digest, kh);
        }
        rewritten_packs.push((pack_name.clone(), pack_key.clone(), omitted_in_this_pack));
    }

    if rewritten_packs.is_empty() {
        return Ok(CompactReport {
            packs_before: pack_files.len(),
            packs_after: kept_packs.len(),
            bytes_before,
            bytes_after: kept_bytes,
            dict_digest: None,
        });
    }

    // Re-run sanitization restricted to objects actually surviving in `plains` so no entry
    // references a dropped/absent base and every chain depth stays `<= MAX_PACK_REF_DEPTH`.
    let present_delta_input: BTreeMap<[u8; DIGEST_SIZE], [u8; DIGEST_SIZE]> = raw_delta_pairs
        .into_iter()
        .filter(|(t, b)| plains.contains_key(t) && plains.contains_key(b))
        .collect();
    let sanitized_deltas = sanitize_delta_pairs(&present_delta_input, MAX_PACK_REF_DEPTH);

    let mut entries: Vec<PackInputEntry> = Vec::new();
    let mut used_digests: BTreeSet<[u8; DIGEST_SIZE]> = BTreeSet::new();
    #[cfg(feature = "zstd")]
    let mut protected_bases: BTreeSet<[u8; DIGEST_SIZE]>;
    #[cfg(not(feature = "zstd"))]
    let _ = &sanitized_deltas;

    // 1. Explicit raw-prefix deltas when strictly smaller than standalone + 32-byte ref.
    #[cfg(feature = "zstd")]
    {
        let mut active_deltas: BTreeMap<[u8; DIGEST_SIZE], [u8; DIGEST_SIZE]> = BTreeMap::new();
        let mut delta_payloads: BTreeMap<[u8; DIGEST_SIZE], Vec<u8>> = BTreeMap::new();
        for (target_d, base_d) in &sanitized_deltas {
            let target_plain = &plains[target_d];
            let base_plain = &plains[base_d];
            if base_plain.len() < 8 {
                continue;
            }
            let (_, std_payload) =
                compress_with_bypass(target_plain, policy.zstd_level(), policy.min_savings_pct())?;
            let delta_payload = compress_zstd_delta(target_plain, base_plain, policy.zstd_level())?;
            if delta_payload.len() + 32 < std_payload.len() {
                active_deltas.insert(*target_d, *base_d);
                delta_payloads.insert(*target_d, delta_payload);
            }
        }
        let final_deltas = sanitize_delta_pairs(&active_deltas, MAX_PACK_REF_DEPTH);
        for (target_d, base_d) in &final_deltas {
            let target_plain = &plains[target_d];
            let payload = delta_payloads
                .remove(target_d)
                .expect("active delta payload present");
            entries.push(PackInputEntry::new(
                *target_d,
                payload,
                target_plain.len() as u64,
                hints[target_d],
                Encoding::ZstdDelta,
                Some(*base_d),
                0,
            )?);
            used_digests.insert(*target_d);
        }
        protected_bases = sanitized_deltas.values().copied().collect();
    }

    // 1b. Automatic sliding-window depth-1 raw-prefix deltas.
    #[cfg(feature = "zstd")]
    if opts.auto_delta && opts.delta_window >= 1 {
        let mut candidates: Vec<[u8; DIGEST_SIZE]> = plains
            .iter()
            .filter(|(d, p)| {
                !used_digests.contains(*d) && !protected_bases.contains(*d) && p.len() >= 64
            })
            .map(|(d, _)| *d)
            .collect();
        candidates.sort_by_key(|d| (hints[d], plains[d].len(), *d));

        let mut recent_bases: Vec<[u8; DIGEST_SIZE]> = Vec::new();
        for target_d in candidates {
            let target_plain = &plains[&target_d];
            let (_, std_payload) =
                compress_with_bypass(target_plain, policy.zstd_level(), policy.min_savings_pct())?;
            let mut best_base: Option<[u8; DIGEST_SIZE]> = None;
            let mut best_payload = std_payload;
            let min_base_len = target_plain.len() >> 1;

            for &base_d in &recent_bases {
                let base_plain = &plains[&base_d];
                if base_plain.len() < min_base_len {
                    continue;
                }
                let cand_payload =
                    compress_zstd_delta(target_plain, base_plain, policy.zstd_level())?;
                if cand_payload.len() + 32 < best_payload.len() {
                    best_payload = cand_payload;
                    best_base = Some(base_d);
                }
            }
            if let Some(bd) = best_base {
                entries.push(PackInputEntry::new(
                    target_d,
                    best_payload,
                    target_plain.len() as u64,
                    hints[&target_d],
                    Encoding::ZstdDelta,
                    Some(bd),
                    0,
                )?);
                used_digests.insert(target_d);
                protected_bases.insert(bd);
            } else {
                recent_bases.push(target_d);
                if recent_bases.len() > opts.delta_window {
                    recent_bases.remove(0);
                }
            }
        }
    }

    // 2. Shared trained `zstd` dictionary over remaining entries.
    #[allow(unused_mut)]
    let mut dict_digest: Option<Digest> = None;
    let remaining_digests: Vec<[u8; DIGEST_SIZE]> = plains
        .keys()
        .copied()
        .filter(|d| !used_digests.contains(d))
        .collect();

    #[cfg(feature = "zstd")]
    if opts.train_dict && remaining_digests.len() >= 8 {
        let samples: Vec<&[u8]> = remaining_digests
            .iter()
            .filter(|d| !protected_bases.contains(*d) && plains[*d].len() >= 16)
            .map(|d| plains[d].as_slice())
            .collect();
        if samples.len() >= 8 {
            let dict_bytes = train_dictionary(&samples, opts.dict_size)?;
            let candidate_dict_d = compute_digest_bytes(&dict_bytes, alg)?;
            if !engine.is_erased(&candidate_dict_d) {
                let mut dict_entries = Vec::with_capacity(remaining_digests.len());
                let mut std_total = 0usize;
                let mut dict_total = dict_bytes.len();

                for &d in &remaining_digests {
                    let raw = &plains[&d];
                    let (s_enc, s_pay) =
                        compress_with_bypass(raw, policy.zstd_level(), policy.min_savings_pct())?;
                    let s_len = s_pay.len();
                    let s_entry =
                        PackInputEntry::new(d, s_pay, raw.len() as u64, hints[&d], s_enc, None, 0)?;
                    std_total += s_len;

                    if !protected_bases.contains(&d) && d != candidate_dict_d {
                        let d_pay = compress_zstd_dict(raw, &dict_bytes, policy.zstd_level())?;
                        if d_pay.len() + 32 < s_len {
                            dict_total += d_pay.len();
                            dict_entries.push(PackInputEntry::new(
                                d,
                                d_pay,
                                raw.len() as u64,
                                hints[&d],
                                Encoding::ZstdDict,
                                Some(candidate_dict_d),
                                0,
                            )?);
                            continue;
                        }
                    }
                    dict_total += s_len;
                    dict_entries.push(s_entry);
                }

                if dict_total < std_total {
                    dict_digest = Some(engine.wrap_digest(candidate_dict_d));
                    if !plains.contains_key(&candidate_dict_d) {
                        let (d_enc, d_pay_self) = compress_with_bypass(
                            &dict_bytes,
                            policy.zstd_level(),
                            policy.min_savings_pct(),
                        )?;
                        entries.push(PackInputEntry::new(
                            candidate_dict_d,
                            d_pay_self,
                            dict_bytes.len() as u64,
                            crate::objects::KIND_HINT_BLOB,
                            d_enc,
                            None,
                            0,
                        )?);
                    }
                    entries.extend(dict_entries);
                    used_digests.extend(remaining_digests.iter().copied());
                }
            }
        }
    }

    // 3. Remaining standalone entries.
    for d in remaining_digests {
        if used_digests.contains(&d) {
            continue;
        }
        let raw = &plains[&d];
        let (enc, payload) =
            compress_with_bypass(raw, policy.zstd_level(), policy.min_savings_pct())?;
        entries.push(PackInputEntry::new(
            d,
            payload,
            raw.len() as u64,
            hints[&d],
            enc,
            None,
            0,
        )?);
    }

    let seal_guard = engine.acquire_seal_lock()?;
    let res = (|| -> Result<(usize, u64)> {
        if raw_live.is_some()
            && rewritten_packs
                .iter()
                .any(|(_, _, omitted)| !omitted.is_empty())
        {
            let (_, late_writer_roots) =
                scan_writer_leases_and_roots(engine, opts.grace_ns, true, None)?;
            let mut seen_heads = BTreeSet::new();
            let mut seen_views = BTreeSet::new();
            let scanned =
                scan_refs_and_views(engine, refs, &mut seen_heads, &mut seen_views, false)?;
            let cuts_by_ns = load_pruned_cuts_by_namespace(engine)?;
            let midx = engine.merge_or_rebuild_midx_locked(
                &[],
                &BTreeSet::new(),
                &BTreeSet::new(),
                &[],
            )?;
            let mut rescued_set = BTreeSet::new();
            let empty_cuts = BTreeSet::new();
            for (ns, head) in &scanned.ns_heads {
                let cuts = cuts_by_ns.get(ns).unwrap_or(&empty_cuts);
                let (part, _) = walk_reachable(
                    engine,
                    &[(*head, WalkTag::Version)],
                    cuts,
                    Some(&midx),
                    true,
                )?;
                rescued_set.extend(part);
            }
            let mut late_unscoped = scanned.unscoped_roots;
            late_unscoped.extend(late_writer_roots);
            if !late_unscoped.is_empty() {
                let (part, _) =
                    walk_reachable(engine, &late_unscoped, &empty_cuts, Some(&midx), true)?;
                rescued_set.extend(part);
            }

            for (pack_name, pack_key, omitted) in &rewritten_packs {
                if omitted.iter().any(|(d, _)| rescued_set.contains(d)) {
                    let stem = pack_name.strip_suffix(".pack").unwrap_or(pack_name);
                    let pack_data = engine.tier().get(pack_key, None)?;
                    let idx_raw = engine
                        .tier()
                        .get(&format!("objects/pack/{stem}.idx"), None)?;
                    let idx = decode_idx(&idx_raw, alg)?;
                    for &(d, off) in omitted {
                        if rescued_set.contains(&d)
                            && !used_digests.contains(&d)
                            && !engine.is_erased(&d)
                        {
                            let plain = pack_read_entry_bounded(
                                &pack_data,
                                off,
                                Some(&d),
                                Some(&idx),
                                alg,
                                max_entry_bytes,
                            )?;
                            let kh = pack_data
                                .get(usize::try_from(off).unwrap_or(0))
                                .copied()
                                .unwrap_or(0);
                            let (enc, pay) = compress_with_bypass(
                                &plain,
                                policy.zstd_level(),
                                policy.min_savings_pct(),
                            )?;
                            entries.push(PackInputEntry::new(
                                d,
                                pay,
                                plain.len() as u64,
                                kh,
                                enc,
                                None,
                                0,
                            )?);
                            hints.insert(d, kh);
                            used_digests.insert(d);
                        }
                    }
                }
            }
        }

        let live_entries: Vec<PackInputEntry> = entries
            .into_iter()
            .filter(|e| !engine.is_erased(e.digest()))
            .collect();
        let batches = roll_pack_batches(live_entries, policy.pack_target());
        let written_packs = engine.seal_pack_batches_locked(&batches, false)?;
        let mut pack_bytes_written = 0u64;
        for wp in &written_packs {
            let stem = wp.pack_name.strip_suffix(".pack").unwrap_or(&wp.pack_name);
            let p_sz = engine
                .tier()
                .head(&format!("objects/pack/{}", wp.pack_name), None)
                .map(|m| m.size())
                .unwrap_or(0);
            let i_sz = engine
                .tier()
                .head(&format!("objects/pack/{stem}.idx"), None)
                .map(|m| m.size())
                .unwrap_or(0);
            pack_bytes_written += p_sz + i_sz;
        }
        let bytes_after = kept_bytes + pack_bytes_written;
        let written_names: BTreeSet<String> =
            written_packs.iter().map(|p| p.pack_name.clone()).collect();

        let rewritten_names: BTreeSet<String> =
            rewritten_packs.iter().map(|(n, _, _)| n.clone()).collect();
        let to_delete: BTreeSet<String> = rewritten_names
            .difference(&kept_packs)
            .filter(|name| !written_names.contains(*name))
            .cloned()
            .collect();
        let _ = engine.merge_or_rebuild_midx_locked(
            &written_packs,
            &to_delete,
            &BTreeSet::new(),
            &[],
        )?;
        for old_name in &to_delete {
            engine.close_pack_cache(old_name);
            let stem = old_name.strip_suffix(".pack").unwrap_or(old_name);
            engine
                .tier()
                .remove(&format!("objects/pack/{old_name}"), None)?;
            engine
                .tier()
                .remove(&format!("objects/pack/{stem}.idx"), None)?;
        }
        Ok((kept_packs.len() + written_names.len(), bytes_after))
    })();
    seal_guard.release();
    let (packs_after, bytes_after) = res?;

    Ok(CompactReport {
        packs_before: pack_files.len(),
        packs_after,
        bytes_before,
        bytes_after,
        dict_digest,
    })
}
