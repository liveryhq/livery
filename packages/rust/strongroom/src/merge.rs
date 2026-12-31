//! Conflict-preserving algebraic 3-way merge over flat (`SRT1`) and prolly (`SRP1`)
//! directory trees, deterministic Myers line-level `diff3` text merge, and `SRV1` version
//! merging (`spec/merge.md`).

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;

use crate::batch::{BatchBlockStore, WriteBatch};
use crate::dag::merge_base;
use crate::diff::is_dir_kind;
use crate::digest::{DIGEST_SIZE, Digest};
use crate::error::Result;
use crate::prolly::{DEFAULT_BOUNDARY_MASK, decode_prolly_node};
use crate::prolly_map::{BlockStore, iter_directory, write_directory};
use crate::tree::{
    ConflictTerm, EntryKind, SimplifiedConflict, TreeEntry, simplify_conflict_terms,
};
use crate::version::Version;

/// Maximum input blob size (`16 MiB`) eligible for line-level `diff3` text merging.
pub const MAX_TEXT_MERGE_BYTES: usize = 16 * 1024 * 1024;

fn is_blob_kind(kind: EntryKind) -> bool {
    matches!(kind, EntryKind::Blob | EntryKind::Executable)
}

/// Representation discriminant for a stored directory root (`SRT1` vs `SRP1`).
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub enum DirKind {
    /// Flat `SRT1` directory (`<= 256` entries and `<= 16 KiB`).
    Flat,
    /// Content-defined `SRP1` (`MapKind::Directory`) prolly tree.
    Large,
}

impl DirKind {
    /// Return the canonical `snake_case` name (`"flat"` or `"large"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Flat => "flat",
            Self::Large => "large",
        }
    }

    #[inline]
    pub(crate) const fn from_entry_kind(kind: EntryKind) -> Self {
        match kind {
            EntryKind::LargeDir => Self::Large,
            _ => Self::Flat,
        }
    }

    /// Return the corresponding directory [`EntryKind`].
    #[inline]
    pub const fn to_entry_kind(self) -> EntryKind {
        match self {
            Self::Flat => EntryKind::Tree,
            Self::Large => EntryKind::LargeDir,
        }
    }
}

impl fmt::Display for DirKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Outcome returned by [`Store::merge_trees`](crate::Store::merge_trees) and
/// [`Store::merge_versions`](crate::Store::merge_versions).
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct MergeResult {
    /// Merged root directory [`Digest`].
    pub tree: Digest,
    /// Merged root directory [`DirKind`] (`DirKind::Flat` or `DirKind::Large`).
    pub kind: DirKind,
    /// Sorted relative logical paths carrying unresolved [`EntryKind::Conflict`] entries.
    pub conflicts: Vec<String>,
}

#[derive(Clone, Debug)]
struct LineEdit<'a> {
    start: usize,
    end: usize,
    replacement: Vec<&'a str>,
}

fn split_lines_keepends(text: &str) -> Vec<&str> {
    if text.is_empty() {
        return Vec::new();
    }
    let bytes = text.as_bytes();
    let mut lines = Vec::new();
    let mut start = 0usize;
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] == b'\n' {
            lines.push(&text[start..=i]);
            start = i + 1;
            i += 1;
        } else if bytes[i] == b'\r' {
            if i + 1 < bytes.len() && bytes[i + 1] == b'\n' {
                lines.push(&text[start..=i + 1]);
                start = i + 2;
                i += 2;
            } else {
                lines.push(&text[start..=i]);
                start = i + 1;
                i += 1;
            }
        } else {
            i += 1;
        }
    }
    if start < bytes.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// Compute Myers shortest-edit-script matching index pairs `(src_idx, dst_idx)` between
/// `src` and `dst` in `O(N + M)` space using Myers 1986 Section 4B linear-space
/// divide-and-conquer over pre-hashed line tokens.
fn myers_matches<'a>(src: &[&'a str], dst: &[&'a str]) -> Vec<(usize, usize)> {
    let mut prefix = 0usize;
    while prefix < src.len() && prefix < dst.len() && src[prefix] == dst[prefix] {
        prefix += 1;
    }
    let mut suffix = 0usize;
    while prefix + suffix < src.len()
        && prefix + suffix < dst.len()
        && src[src.len() - 1 - suffix] == dst[dst.len() - 1 - suffix]
    {
        suffix += 1;
    }

    let mut matches = Vec::with_capacity(prefix + suffix + 16);
    for i in 0..prefix {
        matches.push((i, i));
    }

    let a = &src[prefix..src.len() - suffix];
    let b = &dst[prefix..dst.len() - suffix];
    if !a.is_empty() && !b.is_empty() {
        let a_hashes: Vec<u32> = a
            .iter()
            .map(|s| crate::digest::crc32c(s.as_bytes()))
            .collect();
        let b_hashes: Vec<u32> = b
            .iter()
            .map(|s| crate::digest::crc32c(s.as_bytes()))
            .collect();
        let max_len = a.len() + b.len();
        let mut vf = vec![0isize; 2 * max_len + 3];
        let mut vb = vec![0isize; 2 * max_len + 3];
        myers_linear_lcs(
            a,
            &a_hashes,
            0,
            b,
            &b_hashes,
            0,
            prefix,
            &mut vf,
            &mut vb,
            &mut matches,
        );
    }

    for i in 0..suffix {
        matches.push((src.len() - suffix + i, dst.len() - suffix + i));
    }
    matches
}

#[inline]
fn lines_eq(a: &[&str], ah: &[u32], i: usize, b: &[&str], bh: &[u32], j: usize) -> bool {
    ah[i] == bh[j] && a[i] == b[j]
}

#[expect(clippy::too_many_arguments)]
fn myers_linear_lcs(
    mut a: &[&str],
    mut ah: &[u32],
    mut a_off: usize,
    mut b: &[&str],
    mut bh: &[u32],
    mut b_off: usize,
    base_prefix: usize,
    vf: &mut [isize],
    vb: &mut [isize],
    out: &mut Vec<(usize, usize)>,
) {
    while !a.is_empty() && !b.is_empty() && lines_eq(a, ah, 0, b, bh, 0) {
        out.push((base_prefix + a_off, base_prefix + b_off));
        a = &a[1..];
        ah = &ah[1..];
        a_off += 1;
        b = &b[1..];
        bh = &bh[1..];
        b_off += 1;
    }
    let mut tail_matches = 0usize;
    while tail_matches < a.len()
        && tail_matches < b.len()
        && lines_eq(
            a,
            ah,
            a.len() - 1 - tail_matches,
            b,
            bh,
            b.len() - 1 - tail_matches,
        )
    {
        tail_matches += 1;
    }
    let tail_a_start = a_off + a.len() - tail_matches;
    let tail_b_start = b_off + b.len() - tail_matches;
    a = &a[..a.len() - tail_matches];
    ah = &ah[..ah.len() - tail_matches];
    b = &b[..b.len() - tail_matches];
    bh = &bh[..bh.len() - tail_matches];

    if !a.is_empty()
        && !b.is_empty()
        && let Some((x, y, u, v)) = find_middle_snake(a, ah, b, bh, vf, vb)
    {
        if x > 0 && y > 0 {
            myers_linear_lcs(
                &a[..x],
                &ah[..x],
                a_off,
                &b[..y],
                &bh[..y],
                b_off,
                base_prefix,
                vf,
                vb,
                out,
            );
        }
        let snake_len = u - x;
        for s in 0..snake_len {
            out.push((base_prefix + a_off + x + s, base_prefix + b_off + y + s));
        }
        if u < a.len() && v < b.len() {
            myers_linear_lcs(
                &a[u..],
                &ah[u..],
                a_off + u,
                &b[v..],
                &bh[v..],
                b_off + v,
                base_prefix,
                vf,
                vb,
                out,
            );
        }
    }

    for s in 0..tail_matches {
        out.push((
            base_prefix + tail_a_start + s,
            base_prefix + tail_b_start + s,
        ));
    }
}

/// Myers 1986 Section 4B bidirectional middle-snake finder (`O(N + M)` scratch slices).
/// Returns `Some((x, y, u, v))` when `D < N + M` (at least one common line or split point
/// exists with `D > 0`), or `None` when `a` and `b` share zero lines (`D == N + M`).
fn find_middle_snake(
    a: &[&str],
    ah: &[u32],
    b: &[&str],
    bh: &[u32],
    vf: &mut [isize],
    vb: &mut [isize],
) -> Option<(usize, usize, usize, usize)> {
    let n = a.len() as isize;
    let m = b.len() as isize;
    let max_sum = (n + m) as usize;
    let max_d = max_sum.div_ceil(2) as isize;
    let delta = n - m;
    let odd = (delta & 1) != 0;
    let off = (max_d + 1) as usize;
    let width = 2 * off + 1;
    vf[..width].fill(0);
    vb[..width].fill(0);

    // By Myers 1986 Lemma 3, for non-empty `a` and `b` the forward and backward waves
    // always overlap at or before `d == max_d`.
    let mut d = 0isize;
    loop {
        // Forward wave from (0, 0).
        let mut k = -d;
        while k <= d {
            let idx = (k + off as isize) as usize;
            let mut x = if k == -d || (k != d && vf[idx - 1] < vf[idx + 1]) {
                vf[idx + 1]
            } else {
                vf[idx - 1] + 1
            };
            let mut y = x - k;
            let x_start = x;
            let y_start = y;
            while x < n && y < m && lines_eq(a, ah, x as usize, b, bh, y as usize) {
                x += 1;
                y += 1;
            }
            vf[idx] = x;
            let k_rev_match = delta - k;
            if odd && k_rev_match.abs() < d {
                let b_idx = (k_rev_match + off as isize) as usize;
                let bx = n - vb[b_idx];
                if x >= bx {
                    let edit_d = 2 * d - 1;
                    if edit_d >= n + m {
                        return None;
                    }
                    return Some((x_start as usize, y_start as usize, x as usize, y as usize));
                }
            }
            k += 2;
        }

        // Backward wave from (N, M), tracking reverse distance from (N, M).
        let mut k_rev = -d;
        while k_rev <= d {
            let idx = (k_rev + off as isize) as usize;
            let mut rx = if k_rev == -d || (k_rev != d && vb[idx - 1] < vb[idx + 1]) {
                vb[idx + 1]
            } else {
                vb[idx - 1] + 1
            };
            let mut ry = rx - k_rev;
            let rx_start = rx;
            let ry_start = ry;
            while rx < n
                && ry < m
                && lines_eq(a, ah, (n - 1 - rx) as usize, b, bh, (m - 1 - ry) as usize)
            {
                rx += 1;
                ry += 1;
            }
            vb[idx] = rx;
            let fk = delta - k_rev;
            if !odd && fk.abs() <= d {
                let f_idx = (fk + off as isize) as usize;
                let fx = vf[f_idx];
                let bx = n - rx;
                if fx >= bx {
                    let edit_d = 2 * d;
                    if edit_d >= n + m {
                        return None;
                    }
                    let x0 = (n - rx) as usize;
                    let y0 = (m - ry) as usize;
                    let x1 = (n - rx_start) as usize;
                    let y1 = (m - ry_start) as usize;
                    return Some((x0, y0, x1, y1));
                }
            }
            k_rev += 2;
        }
        d += 1;
    }
}

fn extract_edits<'a>(src: &[&'a str], dst: &[&'a str]) -> Vec<LineEdit<'a>> {
    let matches = myers_matches(src, dst);
    let mut edits = Vec::new();
    let mut ai = 0usize;
    let mut bi = 0usize;
    for (ma, mb) in matches {
        if ai < ma || bi < mb {
            edits.push(LineEdit {
                start: ai,
                end: ma,
                replacement: dst[bi..mb].to_vec(),
            });
        }
        ai = ma + 1;
        bi = mb + 1;
    }
    if ai < src.len() || bi < dst.len() {
        edits.push(LineEdit {
            start: ai,
            end: src.len(),
            replacement: dst[bi..].to_vec(),
        });
    }
    edits
}

fn edits_overlap(a: &LineEdit<'_>, b: &LineEdit<'_>) -> bool {
    if a.start == a.end && b.start == b.end {
        return a.start == b.start;
    }
    if a.start == a.end {
        return b.start <= a.start && a.start <= b.end;
    }
    if b.start == b.end {
        return a.start <= b.start && b.start <= a.end;
    }
    a.start < b.end && b.start < a.end
}

fn apply_edits<'a>(
    base_lines: &[&'a str],
    lo: usize,
    hi: usize,
    edits: &[LineEdit<'a>],
) -> Vec<&'a str> {
    let mut out = Vec::new();
    let mut pos = lo;
    for e in edits {
        out.extend_from_slice(&base_lines[pos..e.start]);
        out.extend_from_slice(&e.replacement);
        pos = e.end;
    }
    out.extend_from_slice(&base_lines[pos..hi]);
    out
}

/// Deterministic line-level 3-way UTF-8 text merge (`diff3`).
///
/// Returns `Some(merged_bytes)` when edits are disjoint or identical, or `None` for
/// binary (`NUL`), non-UTF-8, oversized (`> 16 MiB`), or overlapping conflicting edits.
pub fn diff3_text_merge(base: &[u8], ours: &[u8], theirs: &[u8]) -> Option<Vec<u8>> {
    if base.len().max(ours.len()).max(theirs.len()) > MAX_TEXT_MERGE_BYTES {
        return None;
    }
    if base.contains(&0) || ours.contains(&0) || theirs.contains(&0) {
        return None;
    }
    let base_text = std::str::from_utf8(base).ok()?;
    let ours_text = std::str::from_utf8(ours).ok()?;
    let theirs_text = std::str::from_utf8(theirs).ok()?;

    let base_lines = split_lines_keepends(base_text);
    let ours_lines = split_lines_keepends(ours_text);
    let theirs_lines = split_lines_keepends(theirs_text);

    let ours_edits = extract_edits(&base_lines, &ours_lines);
    let theirs_edits = extract_edits(&base_lines, &theirs_lines);

    let mut merged: Vec<&str> = Vec::with_capacity(base_lines.len() + 8);
    let mut base_pos = 0usize;
    let mut oi = 0usize;
    let mut ti = 0usize;

    while oi < ours_edits.len() || ti < theirs_edits.len() {
        if ti >= theirs_edits.len() {
            let e = &ours_edits[oi];
            merged.extend_from_slice(&base_lines[base_pos..e.start]);
            merged.extend_from_slice(&e.replacement);
            base_pos = e.end;
            oi += 1;
            continue;
        }
        if oi >= ours_edits.len() {
            let e = &theirs_edits[ti];
            merged.extend_from_slice(&base_lines[base_pos..e.start]);
            merged.extend_from_slice(&e.replacement);
            base_pos = e.end;
            ti += 1;
            continue;
        }
        let oe = &ours_edits[oi];
        let te = &theirs_edits[ti];
        if !edits_overlap(oe, te) {
            if (oe.end, oe.start) < (te.end, te.start) {
                merged.extend_from_slice(&base_lines[base_pos..oe.start]);
                merged.extend_from_slice(&oe.replacement);
                base_pos = oe.end;
                oi += 1;
            } else {
                merged.extend_from_slice(&base_lines[base_pos..te.start]);
                merged.extend_from_slice(&te.replacement);
                base_pos = te.end;
                ti += 1;
            }
            continue;
        }

        // Gather connected component of overlapping edits across both sides.
        let mut cluster_o = vec![oe.clone()];
        let mut cluster_t = vec![te.clone()];
        let lo = oe.start.min(te.start);
        let mut hi = oe.end.max(te.end);
        oi += 1;
        ti += 1;
        let mut changed = true;
        while changed {
            changed = false;
            while oi < ours_edits.len()
                && cluster_t
                    .iter()
                    .any(|prev| edits_overlap(&ours_edits[oi], prev))
            {
                let nxt = ours_edits[oi].clone();
                hi = hi.max(nxt.end);
                cluster_o.push(nxt);
                oi += 1;
                changed = true;
            }
            while ti < theirs_edits.len()
                && cluster_o
                    .iter()
                    .any(|prev| edits_overlap(&theirs_edits[ti], prev))
            {
                let nxt = theirs_edits[ti].clone();
                hi = hi.max(nxt.end);
                cluster_t.push(nxt);
                ti += 1;
                changed = true;
            }
        }
        let o_slice = apply_edits(&base_lines, lo, hi, &cluster_o);
        let t_slice = apply_edits(&base_lines, lo, hi, &cluster_t);
        if o_slice != t_slice {
            return None;
        }
        merged.extend_from_slice(&base_lines[base_pos..lo]);
        merged.extend_from_slice(&o_slice);
        base_pos = hi;
    }

    merged.extend_from_slice(&base_lines[base_pos..]);
    let total_bytes: usize = merged.iter().map(|s| s.len()).sum();
    let mut out = Vec::with_capacity(total_bytes);
    for line in merged {
        out.extend_from_slice(line.as_bytes());
    }
    Some(out)
}

fn dir_kind(adapter: &dyn BlockStore, root_digest: &[u8; DIGEST_SIZE]) -> Result<EntryKind> {
    let raw = adapter.get_block(root_digest)?;
    if raw.starts_with(b"\x84\x44SRT1") {
        return Ok(EntryKind::Tree);
    }
    let _ = decode_prolly_node(&raw)?;
    Ok(EntryKind::LargeDir)
}

fn collect_conflicts(
    adapter: &dyn BlockStore,
    root_digest: &[u8; DIGEST_SIZE],
    prefix: &str,
    out: &mut Vec<String>,
) -> Result<()> {
    for entry in iter_directory(adapter, root_digest)? {
        let rel = if prefix.is_empty() {
            entry.name().to_owned()
        } else {
            format!("{prefix}/{}", entry.name())
        };
        if entry.kind() == EntryKind::Conflict {
            out.push(rel);
        } else if is_dir_kind(entry.kind())
            && let Some(sub_d) = entry.digest()
        {
            collect_conflicts(adapter, sub_d, &rel, out)?;
        }
    }
    Ok(())
}

fn entry_terms(entry: Option<&TreeEntry>) -> Result<(Vec<ConflictTerm>, Vec<ConflictTerm>)> {
    let Some(e) = entry else {
        return Ok((Vec::new(), Vec::new()));
    };
    if e.kind() == EntryKind::Conflict {
        return Ok((e.removes().to_vec(), e.adds().to_vec()));
    }
    Ok((Vec::new(), vec![ConflictTerm::from_tree_entry(e)?]))
}

fn merge_dir(
    batch: &mut WriteBatch<'_>,
    base_d: Option<&[u8; DIGEST_SIZE]>,
    ours_d: &[u8; DIGEST_SIZE],
    theirs_d: &[u8; DIGEST_SIZE],
    prefix: &str,
    text_merge: bool,
    conflicts: &mut Vec<String>,
) -> Result<(EntryKind, [u8; DIGEST_SIZE])> {
    if ours_d == theirs_d {
        let bs = BatchBlockStore::new(batch);
        collect_conflicts(&bs, ours_d, prefix, conflicts)?;
        return Ok((dir_kind(&bs, ours_d)?, *ours_d));
    }
    if base_d == Some(ours_d) {
        let bs = BatchBlockStore::new(batch);
        collect_conflicts(&bs, theirs_d, prefix, conflicts)?;
        return Ok((dir_kind(&bs, theirs_d)?, *theirs_d));
    }
    if base_d == Some(theirs_d) {
        let bs = BatchBlockStore::new(batch);
        collect_conflicts(&bs, ours_d, prefix, conflicts)?;
        return Ok((dir_kind(&bs, ours_d)?, *ours_d));
    }

    let (base_map, ours_map, theirs_map) = {
        let bs = BatchBlockStore::new(batch);
        let b_map: BTreeMap<String, TreeEntry> = match base_d {
            Some(bd) => iter_directory(&bs, bd)?
                .into_iter()
                .map(|e| (e.name().to_owned(), e))
                .collect(),
            None => BTreeMap::new(),
        };
        let o_map: BTreeMap<String, TreeEntry> = iter_directory(&bs, ours_d)?
            .into_iter()
            .map(|e| (e.name().to_owned(), e))
            .collect();
        let t_map: BTreeMap<String, TreeEntry> = iter_directory(&bs, theirs_d)?
            .into_iter()
            .map(|e| (e.name().to_owned(), e))
            .collect();
        (b_map, o_map, t_map)
    };

    let mut all_names: Vec<String> = base_map
        .keys()
        .chain(ours_map.keys())
        .chain(theirs_map.keys())
        .cloned()
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    all_names.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));

    let mut merged_entries = Vec::with_capacity(all_names.len());
    for name in all_names {
        let rel = if prefix.is_empty() {
            name.clone()
        } else {
            format!("{prefix}/{name}")
        };
        let b = base_map.get(&name);
        let o = ours_map.get(&name);
        let t = theirs_map.get(&name);

        if o == t {
            if let Some(oe) = o {
                merged_entries.push(oe.clone());
                if oe.kind() == EntryKind::Conflict {
                    conflicts.push(rel);
                } else if is_dir_kind(oe.kind())
                    && let Some(sub_d) = oe.digest()
                {
                    let bs = BatchBlockStore::new(batch);
                    collect_conflicts(&bs, sub_d, &rel, conflicts)?;
                }
            }
            continue;
        }
        if o == b {
            if let Some(te) = t {
                merged_entries.push(te.clone());
                if te.kind() == EntryKind::Conflict {
                    conflicts.push(rel);
                } else if is_dir_kind(te.kind())
                    && let Some(sub_d) = te.digest()
                {
                    let bs = BatchBlockStore::new(batch);
                    collect_conflicts(&bs, sub_d, &rel, conflicts)?;
                }
            }
            continue;
        }
        if t == b {
            if let Some(oe) = o {
                merged_entries.push(oe.clone());
                if oe.kind() == EntryKind::Conflict {
                    conflicts.push(rel);
                } else if is_dir_kind(oe.kind())
                    && let Some(sub_d) = oe.digest()
                {
                    let bs = BatchBlockStore::new(batch);
                    collect_conflicts(&bs, sub_d, &rel, conflicts)?;
                }
            }
            continue;
        }

        if let (Some(oe), Some(te)) = (o, t)
            && is_dir_kind(oe.kind())
            && is_dir_kind(te.kind())
            && b.is_none_or(|be| is_dir_kind(be.kind()))
        {
            let sub_base = b.and_then(TreeEntry::digest);
            let (sub_kind, sub_d) = merge_dir(
                batch,
                sub_base,
                oe.digest().expect("dir digest"),
                te.digest().expect("dir digest"),
                &rel,
                text_merge,
                conflicts,
            )?;
            merged_entries.push(TreeEntry::sized(sub_kind, &name, 0, sub_d)?);
            continue;
        }

        if text_merge
            && let (Some(be), Some(oe), Some(te)) = (b, o, t)
            && is_blob_kind(be.kind())
            && is_blob_kind(oe.kind())
            && is_blob_kind(te.kind())
        {
            let b_bytes = batch.get_visible(be.digest().expect("blob digest"))?;
            let o_bytes = batch.get_visible(oe.digest().expect("blob digest"))?;
            let t_bytes = batch.get_visible(te.digest().expect("blob digest"))?;
            if let Some(merged_bytes) = diff3_text_merge(&b_bytes, &o_bytes, &t_bytes) {
                let merged_digest = batch.put_raw(&merged_bytes, None, 0)?;
                let merged_kind = if oe.kind() == te.kind() || oe.kind() != be.kind() {
                    oe.kind()
                } else {
                    te.kind()
                };
                merged_entries.push(TreeEntry::sized(
                    merged_kind,
                    &name,
                    merged_bytes.len() as u64,
                    merged_digest,
                )?);
                continue;
            }
        }

        let (b_rem, b_add) = entry_terms(b)?;
        let (o_rem, o_add) = entry_terms(o)?;
        let (t_rem, t_add) = entry_terms(t)?;
        let mut neg = Vec::with_capacity(o_rem.len() + t_rem.len() + b_add.len());
        neg.extend(o_rem);
        neg.extend(t_rem);
        neg.extend(b_add);
        let mut pos = Vec::with_capacity(o_add.len() + t_add.len() + b_rem.len());
        pos.extend(o_add);
        pos.extend(t_add);
        pos.extend(b_rem);

        match simplify_conflict_terms(&neg, &pos) {
            SimplifiedConflict::Deleted => {}
            SimplifiedConflict::Resolved(term) => {
                merged_entries.push(term.to_tree_entry(&name)?);
            }
            SimplifiedConflict::Conflict { removes, adds } => {
                merged_entries.push(TreeEntry::conflict(&name, removes, adds)?);
                conflicts.push(rel);
            }
        }
    }

    let mut bs = BatchBlockStore::new(batch);
    write_directory(&mut bs, merged_entries, DEFAULT_BOUNDARY_MASK)
}

/// Perform a conflict-preserving algebraic 3-way merge of directory trees inside `batch`.
pub(crate) fn merge_trees_in_batch(
    batch: &mut WriteBatch<'_>,
    base_root: Option<&[u8; DIGEST_SIZE]>,
    ours_root: &[u8; DIGEST_SIZE],
    theirs_root: &[u8; DIGEST_SIZE],
    text_merge: bool,
) -> Result<MergeResult> {
    if let Some(bd) = base_root {
        batch.record_root_raw(*bd)?;
    }
    batch.record_root_raw(*ours_root)?;
    batch.record_root_raw(*theirs_root)?;

    let mut conflicts = Vec::new();
    let (kind, out_digest) = merge_dir(
        batch,
        base_root,
        ours_root,
        theirs_root,
        "",
        text_merge,
        &mut conflicts,
    )?;
    conflicts.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
    Ok(MergeResult {
        tree: Digest::from_array_unchecked(batch.engine().algorithm(), out_digest),
        kind: DirKind::from_entry_kind(kind),
        conflicts,
    })
}

/// Merge two `SRV1` versions using [`merge_base`], folding multiple criss-cross LCAs into a
/// virtual base tree when needed, staging new objects inside `batch`.
pub(crate) fn merge_versions_in_batch(
    batch: &mut WriteBatch<'_>,
    ours_version: &[u8; DIGEST_SIZE],
    theirs_version: &[u8; DIGEST_SIZE],
    text_merge: bool,
) -> Result<MergeResult> {
    let engine = std::sync::Arc::clone(batch.engine());
    let ours_ver = Version::decode(&batch.get_visible(ours_version)?)?;
    let theirs_ver = Version::decode(&batch.get_visible(theirs_version)?)?;
    let bases = merge_base(&engine, ours_version, theirs_version)?;
    let base_tree = if bases.is_empty() {
        None
    } else if bases.len() == 1 {
        Some(*Version::decode(&batch.get_visible(&bases[0])?)?.tree())
    } else {
        let mut acc = *Version::decode(&batch.get_visible(&bases[0])?)?.tree();
        for base_v in &bases[1..] {
            let bt = *Version::decode(&batch.get_visible(base_v)?)?.tree();
            let merged_lca = merge_trees_in_batch(batch, None, &acc, &bt, text_merge)?;
            acc = *merged_lca.tree.as_bytes();
        }
        Some(acc)
    };
    merge_trees_in_batch(
        batch,
        base_tree.as_ref(),
        ours_ver.tree(),
        theirs_ver.tree(),
        text_merge,
    )
}
