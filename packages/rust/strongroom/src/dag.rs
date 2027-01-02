//! Disposable commit-graph and first-parent changed-path Bloom index (`index/dag`,
//! `SRDAG\x00\x00\x01`, `spec/dag.md`), L0 `index/dag.log` delta overlay, streaming binary
//! fold, iterative non-recursive rebuilds, generation-ordered max-heap `merge_base` and
//! `is_ancestor` queries, and `first_parent_may_touch`.

use std::cell::Cell;
use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, BinaryHeap, HashMap, HashSet};
#[cfg(all(feature = "fs", test))]
use std::path::Path;
use std::sync::Arc;

use crate::diff::{DiffSink, TreeDiffEntry, walk_tree_diff};
use crate::digest::{
    Algorithm, DIGEST_SIZE, compute_digest_bytes, crc32_ieee, crc32c, hex_decode_exact, hex_encode,
};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::midx_store::RandomAccess;
use crate::objects::{KIND_HINT_STRUCTURED, ObjectEngine};
#[cfg(all(test, feature = "fs"))]
use crate::pack::verify_binary_trailer;
use crate::pack::{
    FANOUT_BYTES, FANOUT_SIZE, build_fanout_from_first_bytes, fanout_bucket_bounds, try_u32_count,
};
use crate::prolly_map::{BlockStore, ReadOnlyLocalBlockStore};
use crate::records::PrunedCut;
use crate::version::Version;

/// 8-byte binary magic header for `index/dag` (`b"SRDAG\x00\x00\x01"`).
pub(crate) const MAGIC_DAG: &[u8; 8] = b"SRDAG\x00\x00\x01";
/// Fixed byte size of the `SRDAG\x00\x00\x01` header (`16` bytes).
pub(crate) const DAG_HEADER_SIZE: usize = 16;
/// Fixed byte size of one Section 3 `(digest: 32B, row_id: u32)` lookup entry (`36` bytes).
pub(crate) const DAG_LOOKUP_SIZE: usize = 36;
/// Fixed byte size of one Section 4 commit row (`52` bytes).
pub(crate) const DAG_ROW_SIZE: usize = 52;
/// Sentinel parent `row_id` (`u32::MAX`) indicating no indexed parent in `p0` or `p1`.
pub(crate) const DAG_NO_PARENT: u32 = u32::MAX;
/// High bit (`0x8000_0000`) on `p1` indicating an index into the Section 5 octopus table.
pub(crate) const DAG_OCTOPUS_BIT: u32 = 0x8000_0000;
/// Per-row flag (`0x0001`) indicating the Bloom filter matches all paths (root commits or
/// commits whose first-parent diff exceeds [`DAG_MAX_BLOOM_KEYS`]).
pub(crate) const DAG_FLAG_BLOOM_ALL: u16 = 0x0001;
/// Per-row flag (`0x0002`) indicating one or more `SRV1` parents sit on a missing or
/// pruned shallow horizon (`generation == 0`).
pub(crate) const DAG_FLAG_SHALLOW_BOUNDARY: u16 = 0x0002;
/// Maximum number of changed paths + ancestor directory prefixes encoded into a per-commit
/// Bloom filter (`512`) before falling back to [`DAG_FLAG_BLOOM_ALL`].
pub(crate) const DAG_MAX_BLOOM_KEYS: usize = 512;
/// Bits allocated per path key in Section 6 (`10` bits/key).
pub(crate) const DAG_BLOOM_BITS_PER_KEY: usize = 10;
/// Number of double-hashed bit probes per path key (`k = 7`).
pub(crate) const DAG_BLOOM_HASHES: u32 = 7;
/// Maximum number of L0 commit rows accumulated in `index/dag.log` before folding into
/// `index/dag`.
pub(crate) const DAG_LOG_FOLD_THRESHOLD: usize = 1024;

/// Compute the byte length of a Section 6 Bloom filter for `key_count` keys (`0` when
/// `key_count == 0`, otherwise `max(8, ceil(10 * key_count / 8))`).
#[inline]
pub(crate) const fn bloom_byte_len(key_count: usize) -> usize {
    if key_count == 0 {
        0
    } else {
        let bytes = (key_count.saturating_mul(DAG_BLOOM_BITS_PER_KEY)).div_ceil(8);
        if bytes < 8 { 8 } else { bytes }
    }
}

/// Compute the `k_idx`-th (`0..7`) double-hashed bit index within `0..bit_count`
/// (`bit_count > 0`).
#[inline]
pub(crate) const fn bloom_bit_index(h1: u32, h2: u32, k_idx: u32, bit_count: u32) -> u32 {
    let step = k_idx.wrapping_mul(h2 | 1);
    h1.wrapping_add(step) % bit_count
}

#[inline]
const fn bloom_key_hashes(key: &[u8]) -> (u32, u32) {
    let c1 = crc32c(key);
    let c2 = crc32_ieee(key);
    let h1 = c1.wrapping_mul(0x9E37_79B1) ^ c2.rotate_left(13);
    let h2 = (c2.wrapping_mul(0x85EB_CA6B) ^ c1.rotate_right(7)) | 1;
    (h1, h2)
}

/// Build a `10`-bit/key, `k = 7` Bloom filter over `keys`, or return `None` when
/// `keys.len() > DAG_MAX_BLOOM_KEYS` (signaling [`DAG_FLAG_BLOOM_ALL`]).
pub(crate) fn build_path_bloom<S: AsRef<[u8]>>(keys: &[S]) -> Option<Vec<u8>> {
    if keys.len() > DAG_MAX_BLOOM_KEYS {
        return None;
    }
    if keys.is_empty() {
        return Some(Vec::new());
    }
    let byte_len = bloom_byte_len(keys.len());
    let bit_count = (byte_len * 8) as u32;
    let mut filter = vec![0u8; byte_len];
    for key in keys {
        let (h1, h2) = bloom_key_hashes(key.as_ref());
        let mut k = 0u32;
        while k < DAG_BLOOM_HASHES {
            let bit = bloom_bit_index(h1, h2, k, bit_count) as usize;
            filter[bit >> 3] |= 1u8 << (bit & 7);
            k += 1;
        }
    }
    Some(filter)
}

/// Return `true` if `bloom` may contain `key`, or `false` if `key` is definitely absent.
#[inline]
pub(crate) const fn bloom_may_contain(bloom: &[u8], key: &[u8]) -> bool {
    if bloom.is_empty() || bloom.len() > (u16::MAX as usize) {
        return false;
    }
    let bit_count = (bloom.len() * 8) as u32;
    let (h1, h2) = bloom_key_hashes(key);
    let mut k = 0u32;
    while k < DAG_BLOOM_HASHES {
        let bit = bloom_bit_index(h1, h2, k, bit_count) as usize;
        if (bloom[bit >> 3] & (1u8 << (bit & 7))) == 0 {
            return false;
        }
        k += 1;
    }
    true
}

/// Collect a changed relative path together with all its ancestor directory prefixes
/// (`"a/b/c.txt"` inserts `"a"`, `"a/b"`, and `"a/b/c.txt"`).
pub(crate) fn insert_path_and_prefixes(set: &mut BTreeSet<String>, rel_path: &str) {
    let trimmed = rel_path.trim_matches('/');
    if trimmed.is_empty() {
        return;
    }
    for (idx, b) in trimmed.bytes().enumerate() {
        if b == b'/' && idx > 0 {
            set.insert(trimmed[..idx].to_owned());
        }
    }
    set.insert(trimmed.to_owned());
}

/// Checked section byte offsets `(lookup_off, rows_off, extra_off, bloom_off, body_len)`
/// for an `SRDAG\x00\x00\x01` body (excluding the trailing 32-byte digest).
#[inline]
pub(crate) const fn dag_section_offsets(
    entry_count: u32,
    extra_u32_count: u32,
    bloom_slab_len: usize,
) -> Option<(usize, usize, usize, usize, usize)> {
    let n = entry_count as u64;
    let m = extra_u32_count as u64;
    let lookup_off = (DAG_HEADER_SIZE + FANOUT_BYTES) as u64;
    let rows_off = lookup_off + n * (DAG_LOOKUP_SIZE as u64);
    let extra_off = rows_off + n * (DAG_ROW_SIZE as u64);
    let bloom_off = extra_off + 4 + m * 4;
    let total = (bloom_off as u128) + (bloom_slab_len as u128);
    if total > (usize::MAX as u128) {
        return None;
    }
    Some((
        lookup_off as usize,
        rows_off as usize,
        extra_off as usize,
        bloom_off as usize,
        total as usize,
    ))
}

pub(crate) fn check_dag_id_limit(len: usize, what: &'static str) -> Result<u32> {
    let val = try_u32_count(len, what)?;
    if val >= DAG_OCTOPUS_BIT {
        return Err(StoreError::format(
            FormatErrorKind::OutOfRange,
            format!("{what} exceeds 2^31 - 1"),
        ));
    }
    Ok(val)
}

pub(crate) fn checked_dag_body_len(
    entry_count: u32,
    extra_count: u32,
    bloom_slab_len: usize,
) -> Result<usize> {
    dag_section_offsets(entry_count, extra_count, bloom_slab_len)
        .map(|(_, _, _, _, body_len)| body_len)
        .ok_or_else(|| {
            StoreError::format(
                FormatErrorKind::OutOfRange,
                "dag binary size overflows usize",
            )
        })
}

/// Decoded fixed-width commit row from Section 4 of `index/dag`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct DagRow {
    pub(crate) digest: [u8; DIGEST_SIZE],
    pub(crate) tree: [u8; DIGEST_SIZE],
    pub(crate) parents: Vec<u32>,
    pub(crate) generation: u32,
    pub(crate) flags: u16,
    pub(crate) bloom: Vec<u8>,
}

impl DagRow {
    #[inline]
    pub(crate) const fn bloom_all(&self) -> bool {
        (self.flags & DAG_FLAG_BLOOM_ALL) != 0
    }

    #[inline]
    pub(crate) const fn shallow_boundary(&self) -> bool {
        (self.flags & DAG_FLAG_SHALLOW_BOUNDARY) != 0
    }
}

/// Owned decoded `SRDAG\x00\x00\x01` index used for deterministic encoding, verification,
/// and incremental append.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct DagIndex {
    /// Append-only rows indexed by `row_id` (`0..rows.len()`), ordered topologically
    /// (`parent_row_id < row_id`).
    pub(crate) rows: Vec<DagRow>,
    /// Lookup map from 32-byte `SRV1` digest to `row_id`.
    pub(crate) by_digest: BTreeMap<[u8; DIGEST_SIZE], u32>,
}

impl DagIndex {
    pub(crate) fn new() -> Self {
        Self::default()
    }

    #[inline]
    pub(crate) fn row_id(&self, digest: &[u8; DIGEST_SIZE]) -> Option<u32> {
        self.by_digest.get(digest).copied()
    }

    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) fn row(&self, row_id: u32) -> Option<&DagRow> {
        self.rows.get(row_id as usize)
    }

    /// Append one topologically ready commit to `self` (no-op if `digest` is already
    /// indexed). Every `parent_id` in `parents` must be `< self.rows.len()`.
    pub(crate) fn append_row(
        &mut self,
        digest: [u8; DIGEST_SIZE],
        tree: [u8; DIGEST_SIZE],
        parents: Vec<u32>,
        shallow_boundary: bool,
        bloom: Option<Vec<u8>>,
    ) -> Result<u32> {
        if let Some(existing) = self.row_id(&digest) {
            return Ok(existing);
        }
        let row_id = check_dag_id_limit(self.rows.len(), "dag row count")?;
        let mut max_parent_gen = 0u32;
        let mut any_zero_gen_parent = false;
        for &pid in &parents {
            let Some(prow) = self.rows.get(pid as usize) else {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    format!("dag parent row_id {pid} out of bounds for row {row_id}"),
                ));
            };
            if prow.generation == 0 {
                any_zero_gen_parent = true;
            } else if prow.generation > max_parent_gen {
                max_parent_gen = prow.generation;
            }
        }
        let generation = if shallow_boundary || any_zero_gen_parent {
            0
        } else if parents.is_empty() {
            1
        } else {
            max_parent_gen.saturating_add(1)
        };
        let mut flags = 0u16;
        if shallow_boundary {
            flags |= DAG_FLAG_SHALLOW_BOUNDARY;
        }
        let bloom_bytes = match bloom {
            Some(b) if !parents.is_empty() && b.len() <= usize::from(u16::MAX) => b,
            _ => {
                flags |= DAG_FLAG_BLOOM_ALL;
                Vec::new()
            }
        };
        self.rows.push(DagRow {
            digest,
            tree,
            parents,
            generation,
            flags,
            bloom: bloom_bytes,
        });
        self.by_digest.insert(digest, row_id);
        Ok(row_id)
    }

    /// Encode this `DagIndex` into deterministic `SRDAG\x00\x00\x01` binary bytes.
    pub(crate) fn encode(&self, algorithm: Algorithm) -> Result<Vec<u8>> {
        let count = try_u32_count(self.rows.len(), "dag entry count")?;
        let fanout = build_fanout_from_first_bytes(self.by_digest.keys().map(|d| d[0]));

        let mut extra_u32s: Vec<u32> = Vec::new();
        let mut bloom_slab: Vec<u8> = Vec::new();
        let mut raw_rows = Vec::with_capacity(self.rows.len() * DAG_ROW_SIZE);

        for row in &self.rows {
            encode_dag_row_parts(row, 0, 0, &mut extra_u32s, &mut bloom_slab, &mut raw_rows)?;
        }

        let extra_count = try_u32_count(extra_u32s.len(), "dag extra u32 count")?;
        let body_len = checked_dag_body_len(count, extra_count, bloom_slab.len())?;

        let mut buf = Vec::with_capacity(body_len + DIGEST_SIZE);
        buf.extend_from_slice(MAGIC_DAG);
        buf.extend_from_slice(&0u16.to_be_bytes());
        buf.extend_from_slice(&0u16.to_be_bytes());
        buf.extend_from_slice(&count.to_be_bytes());
        for &f in &fanout {
            buf.extend_from_slice(&f.to_be_bytes());
        }
        for (digest, &row_id) in &self.by_digest {
            buf.extend_from_slice(digest);
            buf.extend_from_slice(&row_id.to_be_bytes());
        }
        buf.extend_from_slice(&raw_rows);
        buf.extend_from_slice(&extra_count.to_be_bytes());
        for &v in &extra_u32s {
            buf.extend_from_slice(&v.to_be_bytes());
        }
        buf.extend_from_slice(&bloom_slab);
        let trailer = compute_digest_bytes(&buf, algorithm)?;
        buf.extend_from_slice(&trailer);
        Ok(buf)
    }

    /// Decode and validate an `SRDAG\x00\x00\x01` byte slice end-to-end.
    #[cfg(all(test, feature = "fs"))]
    pub(crate) fn decode(data: &[u8], algorithm: Algorithm) -> Result<Self> {
        let (body, _) = verify_binary_trailer(data, algorithm, "dag")?;
        if body.len() < DAG_HEADER_SIZE + FANOUT_BYTES + 4 {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                "dag header is truncated",
            ));
        }
        if &body[..8] != MAGIC_DAG {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "dag magic must be b\"SRDAG\\x00\\x00\\x01\"",
            ));
        }
        let flags = u16::from_be_bytes([body[8], body[9]]);
        let reserved = u16::from_be_bytes([body[10], body[11]]);
        let count = u32::from_be_bytes([body[12], body[13], body[14], body[15]]);
        if flags != 0 || reserved != 0 {
            return Err(StoreError::format(
                FormatErrorKind::UnsupportedFlags,
                format!("dag has unsupported flags {flags:#x} or reserved {reserved:#x}"),
            ));
        }
        let n = count as usize;

        let mut fanout = [0u32; FANOUT_SIZE];
        let mut prev_f = 0u32;
        for (i, slot) in fanout.iter_mut().enumerate() {
            let off = DAG_HEADER_SIZE + i * 4;
            let v = u32::from_be_bytes([body[off], body[off + 1], body[off + 2], body[off + 3]]);
            if v < prev_f {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "dag fanout table is not monotonic",
                ));
            }
            prev_f = v;
            *slot = v;
        }
        if fanout[FANOUT_SIZE - 1] != count {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "dag fanout final entry does not match entry count",
            ));
        }

        let Some((lookup_off, rows_off, extra_off, _, _)) = dag_section_offsets(count, 0, 0)
            .filter(|&(_, _, eo, _, _)| eo.saturating_add(4) <= body.len())
        else {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "dag body truncated before extra-parent table",
            ));
        };
        let extra_count = u32::from_be_bytes([
            body[extra_off],
            body[extra_off + 1],
            body[extra_off + 2],
            body[extra_off + 3],
        ]);
        let Some((_, _, _, bloom_off, _)) =
            dag_section_offsets(count, extra_count, 0).filter(|&(_, _, _, bo, _)| bo <= body.len())
        else {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "dag extra-parent table exceeds body length",
            ));
        };
        let bloom_slab = &body[bloom_off..];

        let mut by_digest = BTreeMap::new();
        let mut digest_for_row: Vec<Option<[u8; DIGEST_SIZE]>> = vec![None; n];
        let mut prev_d: Option<[u8; DIGEST_SIZE]> = None;
        for i in 0..n {
            let off = lookup_off + i * DAG_LOOKUP_SIZE;
            let mut d = [0u8; DIGEST_SIZE];
            d.copy_from_slice(&body[off..off + DIGEST_SIZE]);
            if let Some(p) = prev_d
                && d <= p
            {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "dag lookup digests must be strictly sorted and unique",
                ));
            }
            let (bucket_start, bucket_end) = fanout_bucket_bounds(&fanout, d[0]);
            if i < bucket_start || i >= bucket_end {
                return Err(StoreError::format(
                    FormatErrorKind::SizeMismatch,
                    "dag fanout bucket disagrees with lookup digest prefix",
                ));
            }
            let row_id = u32::from_be_bytes([
                body[off + 32],
                body[off + 33],
                body[off + 34],
                body[off + 35],
            ]);
            if (row_id as usize) >= n {
                return Err(StoreError::format(
                    FormatErrorKind::OutOfRange,
                    format!("dag lookup row_id {row_id} >= entry_count {n}"),
                ));
            }
            if digest_for_row[row_id as usize].is_some() {
                return Err(StoreError::format(
                    FormatErrorKind::DuplicateEntry,
                    format!("dag row_id {row_id} referenced by multiple digests"),
                ));
            }
            digest_for_row[row_id as usize] = Some(d);
            by_digest.insert(d, row_id);
            prev_d = Some(d);
        }

        let mut extra_u32s = Vec::with_capacity(extra_count as usize);
        for i in 0..(extra_count as usize) {
            let off = extra_off + 4 + i * 4;
            extra_u32s.push(u32::from_be_bytes([
                body[off],
                body[off + 1],
                body[off + 2],
                body[off + 3],
            ]));
        }

        let allowed_row_flags = DAG_FLAG_BLOOM_ALL | DAG_FLAG_SHALLOW_BOUNDARY;
        let mut rows = Vec::with_capacity(n);
        for (row_id, digest_opt) in digest_for_row.iter().enumerate().take(n) {
            let digest = digest_opt.expect("bijection verified");
            let off = rows_off + row_id * DAG_ROW_SIZE;
            let r = &body[off..off + DAG_ROW_SIZE];
            let mut tree = [0u8; DIGEST_SIZE];
            tree.copy_from_slice(&r[..32]);
            let p0 = u32::from_be_bytes([r[32], r[33], r[34], r[35]]);
            let p1 = u32::from_be_bytes([r[36], r[37], r[38], r[39]]);
            let generation = u32::from_be_bytes([r[40], r[41], r[42], r[43]]);
            let bloom_offset = u32::from_be_bytes([r[44], r[45], r[46], r[47]]) as usize;
            let bloom_len = u16::from_be_bytes([r[48], r[49]]) as usize;
            let row_flags = u16::from_be_bytes([r[50], r[51]]);
            if (row_flags & !allowed_row_flags) != 0 {
                return Err(StoreError::format(
                    FormatErrorKind::UnsupportedFlags,
                    format!("dag row {row_id} has unsupported flags {row_flags:#x}"),
                ));
            }
            let parents = decode_row_parents(row_id as u32, p0, p1, &extra_u32s)?;
            let Some(bloom_end) = bloom_offset
                .checked_add(bloom_len)
                .filter(|&end| end <= bloom_slab.len())
            else {
                return Err(StoreError::format(
                    FormatErrorKind::OutOfRange,
                    format!("dag row {row_id} bloom slice out of bounds"),
                ));
            };
            rows.push(DagRow {
                digest,
                tree,
                parents,
                generation,
                flags: row_flags,
                bloom: bloom_slab[bloom_offset..bloom_end].to_vec(),
            });
        }

        Ok(Self { rows, by_digest })
    }
}

fn encode_dag_row_parts(
    row: &DagRow,
    base_extra_count: usize,
    base_bloom_len: usize,
    extra_u32s: &mut Vec<u32>,
    bloom_slab: &mut Vec<u8>,
    raw_rows: &mut Vec<u8>,
) -> Result<()> {
    let p0 = row.parents.first().copied().unwrap_or(DAG_NO_PARENT);
    let p1 = match row.parents.len() {
        0 | 1 => DAG_NO_PARENT,
        2 => row.parents[1],
        _ => {
            let start =
                check_dag_id_limit(base_extra_count + extra_u32s.len(), "dag octopus offset")?;
            let tail = &row.parents[1..];
            let tail_len = try_u32_count(tail.len(), "dag octopus parent count")?;
            extra_u32s.push(tail_len);
            extra_u32s.extend_from_slice(tail);
            DAG_OCTOPUS_BIT | start
        }
    };
    let bloom_offset = try_u32_count(base_bloom_len + bloom_slab.len(), "dag bloom slab offset")?;
    let bloom_len = u16::try_from(row.bloom.len()).map_err(|_| {
        StoreError::format(
            FormatErrorKind::OutOfRange,
            "dag row bloom filter exceeds u16::MAX bytes",
        )
    })?;
    bloom_slab.extend_from_slice(&row.bloom);

    raw_rows.extend_from_slice(&row.tree);
    raw_rows.extend_from_slice(&p0.to_be_bytes());
    raw_rows.extend_from_slice(&p1.to_be_bytes());
    raw_rows.extend_from_slice(&row.generation.to_be_bytes());
    raw_rows.extend_from_slice(&bloom_offset.to_be_bytes());
    raw_rows.extend_from_slice(&bloom_len.to_be_bytes());
    raw_rows.extend_from_slice(&row.flags.to_be_bytes());
    Ok(())
}

#[cfg(all(test, feature = "fs"))]
fn decode_row_parents(row_id: u32, p0: u32, p1: u32, extra_u32s: &[u32]) -> Result<Vec<u32>> {
    let mut parents = Vec::new();
    if p0 == DAG_NO_PARENT {
        if p1 != DAG_NO_PARENT {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("dag row {row_id} has p1 without p0"),
            ));
        }
        return Ok(parents);
    }
    if p0 >= row_id {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("dag row {row_id} parent p0={p0} violates topological order"),
        ));
    }
    parents.push(p0);
    if p1 == DAG_NO_PARENT {
        return Ok(parents);
    }
    if (p1 & DAG_OCTOPUS_BIT) == 0 {
        if p1 >= row_id {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("dag row {row_id} parent p1={p1} violates topological order"),
            ));
        }
        parents.push(p1);
    } else {
        let start = (p1 & !DAG_OCTOPUS_BIT) as usize;
        let Some(&tail_len_u32) = extra_u32s.get(start) else {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("dag row {row_id} octopus index {start} out of bounds"),
            ));
        };
        let tail_len = tail_len_u32 as usize;
        let Some(end) = start
            .checked_add(1)
            .and_then(|s| s.checked_add(tail_len))
            .filter(|&e| tail_len >= 2 && e <= extra_u32s.len())
        else {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("dag row {row_id} octopus span out of bounds"),
            ));
        };
        for &pid in &extra_u32s[start + 1..end] {
            if pid >= row_id {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    format!("dag row {row_id} octopus parent {pid} violates topological order"),
                ));
            }
            parents.push(pid);
        }
    }
    Ok(parents)
}

/// Zero-`mmap` random-access `index/dag` reader caching only the 16-byte header,
/// 1,024-byte fanout table, and section offsets in RAM (`spec/dag.md`).
pub(crate) struct DagFileReader {
    io: RandomAccess,
    entry_count: u32,
    fanout: [u32; FANOUT_SIZE],
    lookup_off: u64,
    rows_off: u64,
    extra_off: u64,
    extra_count: u32,
    bloom_off: u64,
    bloom_slab_len: u64,
}

/// Lightweight fixed-row metadata read via `read_exact_at` from Section 4 of `index/dag`
/// or from the in-memory L0 [`DagOverlay`].
#[derive(Clone, Debug)]
pub(crate) struct DiskDagRow {
    pub(crate) tree: [u8; DIGEST_SIZE],
    pub(crate) parents: Vec<u32>,
    pub(crate) generation: u32,
    pub(crate) bloom_offset: u32,
    pub(crate) bloom_len: u16,
    pub(crate) flags: u16,
}

impl DagFileReader {
    #[cfg(all(feature = "fs", test))]
    pub(crate) fn open(path: &Path) -> Result<Self> {
        Self::from_random_access(RandomAccess::open_path(path)?, None)
    }

    /// Open `io`, optionally verify its 32-byte trailer digest against `algorithm`, and
    /// validate header, fanout, and section bounds without reading Sections 3-6 into RAM.
    pub(crate) fn from_random_access(
        io: RandomAccess,
        algorithm: Option<Algorithm>,
    ) -> Result<Self> {
        let file_len = io.len();
        let min_len = (DAG_HEADER_SIZE + FANOUT_BYTES + 4 + DIGEST_SIZE) as u64;
        if file_len < min_len {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                "dag file is shorter than minimum header + fanout + trailer size",
            ));
        }
        if let Some(alg) = algorithm {
            io.verify_trailer(alg, "dag")?;
        }
        let mut hdr_fanout = [0u8; DAG_HEADER_SIZE + FANOUT_BYTES];
        io.read_exact_at(0, &mut hdr_fanout)?;
        if &hdr_fanout[..8] != MAGIC_DAG {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "dag magic must be b\"SRDAG\\x00\\x00\\x01\"",
            ));
        }
        let flags = u16::from_be_bytes([hdr_fanout[8], hdr_fanout[9]]);
        let reserved = u16::from_be_bytes([hdr_fanout[10], hdr_fanout[11]]);
        let entry_count = u32::from_be_bytes([
            hdr_fanout[12],
            hdr_fanout[13],
            hdr_fanout[14],
            hdr_fanout[15],
        ]);
        if flags != 0 || reserved != 0 {
            return Err(StoreError::format(
                FormatErrorKind::UnsupportedFlags,
                "dag header flags or reserved bits are non-zero",
            ));
        }
        let mut fanout = [0u32; FANOUT_SIZE];
        let mut prev = 0u32;
        for (i, slot) in fanout.iter_mut().enumerate() {
            let off = DAG_HEADER_SIZE + i * 4;
            let v = u32::from_be_bytes([
                hdr_fanout[off],
                hdr_fanout[off + 1],
                hdr_fanout[off + 2],
                hdr_fanout[off + 3],
            ]);
            if v < prev {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "dag fanout is not monotonic",
                ));
            }
            prev = v;
            *slot = v;
        }
        if fanout[FANOUT_SIZE - 1] != entry_count {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "dag fanout final entry does not match entry_count",
            ));
        }
        let body_len = file_len - (DIGEST_SIZE as u64);
        let Some((lookup_off, rows_off, extra_off, _, _)) = dag_section_offsets(entry_count, 0, 0)
            .filter(|&(_, _, eo, _, _)| (eo as u64).saturating_add(4) <= body_len)
        else {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "dag file truncated before extra-parent count",
            ));
        };
        let mut extra_hdr = [0u8; 4];
        io.read_exact_at(extra_off as u64, &mut extra_hdr)?;
        let extra_count = u32::from_be_bytes(extra_hdr);
        let Some((_, _, _, bloom_off, _)) = dag_section_offsets(entry_count, extra_count, 0)
            .filter(|&(_, _, _, bo, _)| (bo as u64) <= body_len && body_len <= (usize::MAX as u64))
        else {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "dag extra-parent table exceeds body length",
            ));
        };
        Ok(Self {
            io,
            entry_count,
            fanout,
            lookup_off: lookup_off as u64,
            rows_off: rows_off as u64,
            extra_off: extra_off as u64,
            extra_count,
            bloom_off: bloom_off as u64,
            bloom_slab_len: body_len - (bloom_off as u64),
        })
    }

    #[inline]
    pub(crate) const fn entry_count(&self) -> u32 {
        self.entry_count
    }

    /// Binary-search Section 3 within `digest[0]`'s fanout bucket via `read_exact_at`.
    pub(crate) fn lookup_row_id(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Option<u32>> {
        let (lo_usize, hi_usize) = fanout_bucket_bounds(&self.fanout, digest[0]);
        let mut lo = lo_usize as u32;
        let mut hi = hi_usize as u32;
        let mut buf = [0u8; DAG_LOOKUP_SIZE];
        while lo < hi {
            let mid = lo + (hi - lo) / 2;
            let off = self.lookup_off + u64::from(mid) * (DAG_LOOKUP_SIZE as u64);
            self.io.read_exact_at(off, &mut buf)?;
            match buf[..DIGEST_SIZE].cmp(digest) {
                Ordering::Less => lo = mid + 1,
                Ordering::Greater => hi = mid,
                Ordering::Equal => {
                    let row_id = u32::from_be_bytes([buf[32], buf[33], buf[34], buf[35]]);
                    if row_id >= self.entry_count {
                        return Err(StoreError::format(
                            FormatErrorKind::OutOfRange,
                            "dag lookup row_id exceeds entry_count",
                        ));
                    }
                    return Ok(Some(row_id));
                }
            }
        }
        Ok(None)
    }

    /// Read the 32-byte `SRV1` digest for each wanted `row_id` in Section 3.
    pub(crate) fn scan_digests_for_rows(
        &self,
        wanted: &HashSet<u32>,
    ) -> Result<HashMap<u32, [u8; DIGEST_SIZE]>> {
        let mut out = HashMap::with_capacity(wanted.len());
        if wanted.is_empty() {
            return Ok(out);
        }
        let chunk_entries = 1024u32;
        let mut buf = Vec::new();
        let mut idx = 0u32;
        while idx < self.entry_count {
            let take = (self.entry_count - idx).min(chunk_entries);
            buf.resize((take as usize) * DAG_LOOKUP_SIZE, 0);
            let off = self.lookup_off + u64::from(idx) * (DAG_LOOKUP_SIZE as u64);
            self.io.read_exact_at(off, &mut buf)?;
            for rel in 0..(take as usize) {
                let slot = &buf[rel * DAG_LOOKUP_SIZE..(rel + 1) * DAG_LOOKUP_SIZE];
                let rid = u32::from_be_bytes([slot[32], slot[33], slot[34], slot[35]]);
                if wanted.contains(&rid) {
                    let mut d = [0u8; DIGEST_SIZE];
                    d.copy_from_slice(&slot[..32]);
                    out.insert(rid, d);
                    if out.len() == wanted.len() {
                        return Ok(out);
                    }
                }
            }
            idx += take;
        }
        Ok(out)
    }

    /// Read one 52-byte row (and any Section 5 octopus parents) via `read_exact_at`.
    pub(crate) fn read_row(&self, row_id: u32) -> Result<DiskDagRow> {
        if row_id >= self.entry_count {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                "dag row_id exceeds entry_count",
            ));
        }
        let off = self.rows_off + u64::from(row_id) * (DAG_ROW_SIZE as u64);
        let mut r = [0u8; DAG_ROW_SIZE];
        self.io.read_exact_at(off, &mut r)?;
        let mut tree = [0u8; DIGEST_SIZE];
        tree.copy_from_slice(&r[..32]);
        let p0 = u32::from_be_bytes([r[32], r[33], r[34], r[35]]);
        let p1 = u32::from_be_bytes([r[36], r[37], r[38], r[39]]);
        let generation = u32::from_be_bytes([r[40], r[41], r[42], r[43]]);
        let bloom_offset = u32::from_be_bytes([r[44], r[45], r[46], r[47]]);
        let bloom_len = u16::from_be_bytes([r[48], r[49]]);
        let flags = u16::from_be_bytes([r[50], r[51]]);

        let allowed_flags = DAG_FLAG_BLOOM_ALL | DAG_FLAG_SHALLOW_BOUNDARY;
        if (flags & !allowed_flags) != 0 {
            return Err(StoreError::format(
                FormatErrorKind::UnsupportedFlags,
                format!("dag row {row_id} has unsupported flags {flags:#x}"),
            ));
        }
        if u64::from(bloom_offset) + u64::from(bloom_len) > self.bloom_slab_len {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                "dag bloom slice exceeds slab length",
            ));
        }

        let mut parents = Vec::new();
        if p0 == DAG_NO_PARENT {
            if p1 != DAG_NO_PARENT {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    "dag row has p1 without p0",
                ));
            }
        } else {
            if p0 >= row_id {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    "dag row p0 violates topological order",
                ));
            }
            parents.push(p0);
            if p1 != DAG_NO_PARENT {
                if (p1 & DAG_OCTOPUS_BIT) == 0 {
                    if p1 >= row_id {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "dag row p1 violates topological order",
                        ));
                    }
                    parents.push(p1);
                } else {
                    let start = p1 & !DAG_OCTOPUS_BIT;
                    if start >= self.extra_count {
                        return Err(StoreError::format(
                            FormatErrorKind::OutOfRange,
                            "dag octopus start out of bounds",
                        ));
                    }
                    let mut len_buf = [0u8; 4];
                    self.io
                        .read_exact_at(self.extra_off + 4 + u64::from(start) * 4, &mut len_buf)?;
                    let tail_len = u32::from_be_bytes(len_buf);
                    if tail_len < 2
                        || start.saturating_add(1).saturating_add(tail_len) > self.extra_count
                    {
                        return Err(StoreError::format(
                            FormatErrorKind::OutOfRange,
                            "dag octopus span out of bounds",
                        ));
                    }
                    let mut raw_tail = vec![0u8; (tail_len as usize) * 4];
                    self.io.read_exact_at(
                        self.extra_off + 4 + u64::from(start + 1) * 4,
                        &mut raw_tail,
                    )?;
                    for chunk in raw_tail.as_chunks::<4>().0 {
                        let pid = u32::from_be_bytes(*chunk);
                        if pid >= row_id {
                            return Err(StoreError::format(
                                FormatErrorKind::InvalidFormat,
                                "dag octopus parent violates topological order",
                            ));
                        }
                        parents.push(pid);
                    }
                }
            }
        }
        Ok(DiskDagRow {
            tree,
            parents,
            generation,
            bloom_offset,
            bloom_len,
            flags,
        })
    }

    /// Read a row's Section 6 Bloom filter bytes via `read_exact_at`.
    pub(crate) fn read_row_bloom(&self, row: &DiskDagRow) -> Result<Vec<u8>> {
        let end = u64::from(row.bloom_offset) + u64::from(row.bloom_len);
        if end > self.bloom_slab_len {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                "dag bloom slice exceeds slab length",
            ));
        }
        let mut buf = vec![0u8; usize::from(row.bloom_len)];
        if !buf.is_empty() {
            self.io
                .read_exact_at(self.bloom_off + u64::from(row.bloom_offset), &mut buf)?;
        }
        Ok(buf)
    }
}

/// Bounded L0 delta overlay (`index/dag.log`, `<= DAG_LOG_FOLD_THRESHOLD` commits) sitting
/// above an immutable `DagFileReader` with `row_id = base_count + idx`.
#[derive(Clone, Debug, Default)]
pub(crate) struct DagOverlay {
    pub(crate) rows: Vec<DagRow>,
    pub(crate) by_digest: HashMap<[u8; DIGEST_SIZE], u32>,
}

impl DagOverlay {
    pub(crate) fn with_base_count(_base_count: u32) -> Self {
        Self {
            rows: Vec::new(),
            by_digest: HashMap::new(),
        }
    }

    #[inline]
    pub(crate) fn len(&self) -> usize {
        self.rows.len()
    }
}

/// Unified read view over `index/dag` (`DagFileReader`) + L0 `index/dag.log` (`DagOverlay`).
pub(crate) struct DagView {
    pub(crate) base: Option<Arc<DagFileReader>>,
    pub(crate) overlay: DagOverlay,
}

impl DagView {
    #[inline]
    pub(crate) fn total_count(&self) -> u32 {
        let b = self.base.as_ref().map_or(0, |r| r.entry_count());
        b + (self.overlay.rows.len() as u32)
    }

    pub(crate) fn lookup_row_id(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Option<u32>> {
        if let Some(&rid) = self.overlay.by_digest.get(digest) {
            return Ok(Some(rid));
        }
        if let Some(ref b) = self.base {
            return b.lookup_row_id(digest);
        }
        Ok(None)
    }

    pub(crate) fn read_row(&self, row_id: u32) -> Result<DiskDagRow> {
        let b_count = self.base.as_ref().map_or(0, |r| r.entry_count());
        if row_id < b_count {
            return self
                .base
                .as_ref()
                .expect("base present when row_id < b_count")
                .read_row(row_id);
        }
        let rel = (row_id - b_count) as usize;
        let Some(r) = self.overlay.rows.get(rel) else {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                "dag overlay row_id out of bounds",
            ));
        };
        Ok(DiskDagRow {
            tree: r.tree,
            parents: r.parents.clone(),
            generation: r.generation,
            bloom_offset: 0,
            bloom_len: u16::try_from(r.bloom.len()).unwrap_or(0),
            flags: r.flags,
        })
    }

    pub(crate) fn read_row_bloom(&self, row_id: u32, row: &DiskDagRow) -> Result<Vec<u8>> {
        let b_count = self.base.as_ref().map_or(0, |r| r.entry_count());
        if row_id < b_count {
            return self
                .base
                .as_ref()
                .expect("base present when row_id < b_count")
                .read_row_bloom(row);
        }
        let rel = (row_id - b_count) as usize;
        let Some(r) = self.overlay.rows.get(rel) else {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                "dag overlay row_id out of bounds",
            ));
        };
        Ok(r.bloom.clone())
    }

    pub(crate) fn scan_digests_for_rows(
        &self,
        wanted: &HashSet<u32>,
    ) -> Result<HashMap<u32, [u8; DIGEST_SIZE]>> {
        let mut out = HashMap::with_capacity(wanted.len());
        if wanted.is_empty() {
            return Ok(out);
        }
        let b_count = self.base.as_ref().map_or(0, |r| r.entry_count());
        let mut base_wanted = HashSet::new();
        for &rid in wanted {
            if rid >= b_count {
                if let Some(r) = self.overlay.rows.get((rid - b_count) as usize) {
                    out.insert(rid, r.digest);
                }
            } else {
                base_wanted.insert(rid);
            }
        }
        if !base_wanted.is_empty()
            && let Some(ref b) = self.base
        {
            out.extend(b.scan_digests_for_rows(&base_wanted)?);
        }
        Ok(out)
    }
}

/// Encode new L0 `DagRow` records into CRC32C-framed bytes for `index/dag.log`.
pub(crate) fn encode_dag_log_rows(rows: &[DagRow]) -> Result<Vec<u8>> {
    let mut out = Vec::with_capacity(rows.len() * 96);
    for row in rows {
        let p_count = u16::try_from(row.parents.len()).map_err(|_| {
            StoreError::format(
                FormatErrorKind::OutOfRange,
                "dag.log parent count exceeds u16::MAX",
            )
        })?;
        let b_len = u16::try_from(row.bloom.len()).map_err(|_| {
            StoreError::format(
                FormatErrorKind::OutOfRange,
                "dag.log bloom length exceeds u16::MAX",
            )
        })?;
        let rec_start = out.len();
        out.extend_from_slice(&row.digest);
        out.extend_from_slice(&row.tree);
        out.extend_from_slice(&row.generation.to_be_bytes());
        out.extend_from_slice(&row.flags.to_be_bytes());
        out.extend_from_slice(&p_count.to_be_bytes());
        for &pid in &row.parents {
            out.extend_from_slice(&pid.to_be_bytes());
        }
        out.extend_from_slice(&b_len.to_be_bytes());
        out.extend_from_slice(&row.bloom);
        let crc = crc32c(&out[rec_start..]);
        out.extend_from_slice(&crc.to_be_bytes());
    }
    Ok(out)
}

/// Decode all valid CRC32C-framed `DagRow` entries from `index/dag.log` above `base_count`.
pub(crate) fn decode_dag_log(data: &[u8], base_count: u32) -> DagOverlay {
    decode_dag_log_prefix(data, base_count).0
}

/// Byte length of the valid records at the start of `index/dag.log`. Anything after it is
/// a record whose writer stopped part way.
pub(crate) fn dag_log_valid_len(data: &[u8], base_count: u32) -> usize {
    decode_dag_log_prefix(data, base_count).1
}

fn decode_dag_log_prefix(data: &[u8], base_count: u32) -> (DagOverlay, usize) {
    let mut overlay = DagOverlay::with_base_count(base_count);
    let mut pos = 0usize;
    let allowed_flags = DAG_FLAG_BLOOM_ALL | DAG_FLAG_SHALLOW_BOUNDARY;
    while pos + 72 <= data.len() {
        let rec_start = pos;
        let p_count = u16::from_be_bytes([data[pos + 70], data[pos + 71]]) as usize;
        let parents_end = pos + 72 + p_count * 4;
        if parents_end + 2 > data.len() {
            break;
        }
        let b_len = u16::from_be_bytes([data[parents_end], data[parents_end + 1]]) as usize;
        let payload_end = parents_end + 2 + b_len;
        if payload_end + 4 > data.len() {
            break;
        }
        let exp_crc = u32::from_be_bytes([
            data[payload_end],
            data[payload_end + 1],
            data[payload_end + 2],
            data[payload_end + 3],
        ]);
        if crc32c(&data[rec_start..payload_end]) != exp_crc {
            break;
        }
        let mut digest = [0u8; DIGEST_SIZE];
        digest.copy_from_slice(&data[pos..pos + 32]);
        let mut tree = [0u8; DIGEST_SIZE];
        tree.copy_from_slice(&data[pos + 32..pos + 64]);
        let generation = u32::from_be_bytes([
            data[pos + 64],
            data[pos + 65],
            data[pos + 66],
            data[pos + 67],
        ]);
        let flags = u16::from_be_bytes([data[pos + 68], data[pos + 69]]);
        if (flags & !allowed_flags) != 0 {
            break;
        }
        let cur_row_id = base_count + (overlay.rows.len() as u32);
        let mut parents = Vec::with_capacity(p_count);
        let mut bad_parent = false;
        for i in 0..p_count {
            let p_off = pos + 72 + i * 4;
            let pid = u32::from_be_bytes([
                data[p_off],
                data[p_off + 1],
                data[p_off + 2],
                data[p_off + 3],
            ]);
            if pid >= cur_row_id {
                bad_parent = true;
                break;
            }
            parents.push(pid);
        }
        if bad_parent || overlay.by_digest.contains_key(&digest) {
            break;
        }
        let bloom = data[parents_end + 2..payload_end].to_vec();
        overlay.by_digest.insert(digest, cur_row_id);
        overlay.rows.push(DagRow {
            digest,
            tree,
            parents,
            generation,
            flags,
            bloom,
        });
        pos = payload_end + 4;
    }
    (overlay, pos)
}

/// Stream-fold `overlay_rows` (`row_id = base.entry_count()..`) into `base` without
/// decoding all `base` rows into `DagRow` structs.
pub(crate) fn fold_dag_streaming(
    base: &DagFileReader,
    overlay_rows: &[DagRow],
    algorithm: Algorithm,
) -> Result<Vec<u8>> {
    let base_n = base.entry_count();
    let total_n = check_dag_id_limit((base_n as usize) + overlay_rows.len(), "dag row count")?;

    let mut sorted_delta: BTreeMap<[u8; DIGEST_SIZE], u32> = BTreeMap::new();
    for (i, row) in overlay_rows.iter().enumerate() {
        sorted_delta.insert(row.digest, base_n + (i as u32));
    }

    // 1. Two-way merge Section 3 `(digest: 32B, row_id: u32)` sequentially.
    let mut lookup_sec = Vec::with_capacity((total_n as usize) * DAG_LOOKUP_SIZE);
    let mut first_bytes = Vec::with_capacity(total_n as usize);
    let mut delta_iter = sorted_delta.into_iter().peekable();

    let chunk_entries = 2048u32;
    let mut base_buf = Vec::new();
    let mut base_idx = 0u32;
    let mut buf_start = 0u32;
    let mut buf_len = 0u32;
    let mut cur_base: Option<([u8; DIGEST_SIZE], u32)> = None;

    loop {
        if cur_base.is_none() && base_idx < base_n {
            if base_idx >= buf_start + buf_len {
                let take = (base_n - base_idx).min(chunk_entries);
                base_buf.resize((take as usize) * DAG_LOOKUP_SIZE, 0);
                let off = base.lookup_off + u64::from(base_idx) * (DAG_LOOKUP_SIZE as u64);
                base.io.read_exact_at(off, &mut base_buf)?;
                buf_start = base_idx;
                buf_len = take;
            }
            let rel = (base_idx - buf_start) as usize;
            base_idx += 1;
            let slot = &base_buf[rel * DAG_LOOKUP_SIZE..(rel + 1) * DAG_LOOKUP_SIZE];
            let mut d = [0u8; DIGEST_SIZE];
            d.copy_from_slice(&slot[..32]);
            let rid = u32::from_be_bytes([slot[32], slot[33], slot[34], slot[35]]);
            cur_base = Some((d, rid));
        }

        let (emit_d, emit_rid) = match (cur_base, delta_iter.peek().copied()) {
            (Some((bd, brid)), Some((dd, drid))) => match bd.cmp(&dd) {
                Ordering::Less => {
                    cur_base = None;
                    (bd, brid)
                }
                Ordering::Greater => {
                    let _ = delta_iter.next();
                    (dd, drid)
                }
                Ordering::Equal => {
                    return Err(StoreError::format(
                        FormatErrorKind::DuplicateEntry,
                        "dag overlay contains duplicate digest already in base",
                    ));
                }
            },
            (Some(b), None) => {
                cur_base = None;
                b
            }
            (None, Some(_)) => delta_iter.next().expect("peeked delta"),
            (None, None) => break,
        };

        first_bytes.push(emit_d[0]);
        lookup_sec.extend_from_slice(&emit_d);
        lookup_sec.extend_from_slice(&emit_rid.to_be_bytes());
    }

    let fanout = build_fanout_from_first_bytes(first_bytes);

    // 2. Encode overlay's appended Sections 4-6 parts with offsets shifted past `base`.
    let base_extra_count = base.extra_count as usize;
    let base_bloom_len = base.bloom_slab_len as usize;
    let mut delta_extra: Vec<u32> = Vec::new();
    let mut delta_bloom: Vec<u8> = Vec::new();
    let mut delta_rows_raw = Vec::with_capacity(overlay_rows.len() * DAG_ROW_SIZE);

    for row in overlay_rows {
        encode_dag_row_parts(
            row,
            base_extra_count,
            base_bloom_len,
            &mut delta_extra,
            &mut delta_bloom,
            &mut delta_rows_raw,
        )?;
    }

    let total_extra_count = try_u32_count(base_extra_count + delta_extra.len(), "dag extra count")?;
    let total_bloom_len = base_bloom_len + delta_bloom.len();
    let body_len = checked_dag_body_len(total_n, total_extra_count, total_bloom_len)?;

    let mut out = Vec::with_capacity(body_len + DIGEST_SIZE);
    out.extend_from_slice(MAGIC_DAG);
    out.extend_from_slice(&0u16.to_be_bytes());
    out.extend_from_slice(&0u16.to_be_bytes());
    out.extend_from_slice(&total_n.to_be_bytes());
    for &f in &fanout {
        out.extend_from_slice(&f.to_be_bytes());
    }
    out.extend_from_slice(&lookup_sec);

    // Copy base Section 4 raw rows, then append delta rows.
    let base_rows_bytes = (base_n as usize) * DAG_ROW_SIZE;
    let rows_pos = out.len();
    out.resize(rows_pos + base_rows_bytes, 0);
    base.io.read_exact_at(
        base.rows_off,
        &mut out[rows_pos..rows_pos + base_rows_bytes],
    )?;
    out.extend_from_slice(&delta_rows_raw);

    // Section 5: extra count, base extra u32s, delta extra u32s.
    out.extend_from_slice(&total_extra_count.to_be_bytes());
    let base_extra_bytes = base_extra_count * 4;
    let extra_pos = out.len();
    out.resize(extra_pos + base_extra_bytes, 0);
    base.io.read_exact_at(
        base.extra_off + 4,
        &mut out[extra_pos..extra_pos + base_extra_bytes],
    )?;
    for &v in &delta_extra {
        out.extend_from_slice(&v.to_be_bytes());
    }

    // Section 6: base Bloom slab, then delta Bloom slab.
    let bloom_pos = out.len();
    out.resize(bloom_pos + base_bloom_len, 0);
    base.io.read_exact_at(
        base.bloom_off,
        &mut out[bloom_pos..bloom_pos + base_bloom_len],
    )?;
    out.extend_from_slice(&delta_bloom);

    let trailer = compute_digest_bytes(&out, algorithm)?;
    out.extend_from_slice(&trailer);
    Ok(out)
}

/// Load all `index/pruned/*.cbor` cut markers grouped by `PrunedCut::namespace()`, failing
/// closed on any corrupt CBOR cut file.
pub(crate) fn load_pruned_cuts_by_namespace(
    engine: &ObjectEngine,
) -> Result<BTreeMap<String, BTreeSet<[u8; DIGEST_SIZE]>>> {
    let mut by_ns: BTreeMap<String, BTreeSet<[u8; DIGEST_SIZE]>> = BTreeMap::new();
    let listed = match engine.tier().list("index/pruned/", None) {
        Ok(v) => v,
        Err(StoreError::MissingObject { .. }) => return Ok(by_ns),
        Err(other) => return Err(other),
    };
    for meta in listed {
        let key = meta.key();
        let file_name = key.rsplit('/').next().unwrap_or(key);
        if file_name.starts_with('.') || !file_name.ends_with(".cbor") {
            continue;
        }
        let raw = match engine.tier().get(key, None) {
            Ok(b) => b,
            Err(StoreError::MissingObject { .. }) => continue,
            Err(other) => return Err(other),
        };
        let cut = PrunedCut::decode(&raw)?;
        by_ns
            .entry(cut.namespace().to_owned())
            .or_default()
            .insert(*cut.version_digest());
    }
    Ok(by_ns)
}

/// Load `PrunedCut` boundary digests scoped strictly to `namespace`.
pub(crate) fn load_pruned_cuts_for_namespace(
    engine: &ObjectEngine,
    namespace: &str,
) -> Result<BTreeSet<[u8; DIGEST_SIZE]>> {
    // The name of a cut file says which version it cuts at, so this reads no file. Every
    // commit of a namespace with a history window adds a cut.
    let prefix = pruned_cut_prefix(engine, namespace)?;
    let listed = match engine.tier().list(&prefix, None) {
        Ok(v) => v,
        Err(StoreError::MissingObject { .. }) => return Ok(BTreeSet::new()),
        Err(other) => return Err(other),
    };
    listed
        .iter()
        .filter_map(|meta| meta.key().strip_prefix(&prefix)?.strip_suffix(".cbor"))
        .map(|hex| {
            hex_decode_exact::<DIGEST_SIZE>(hex, false).ok_or_else(|| {
                StoreError::format(
                    FormatErrorKind::InvalidDigest,
                    format!("cut file {prefix}{hex}.cbor does not name a version"),
                )
            })
        })
        .collect()
}

/// Longest namespace, in bytes, that a cut file is named after. Twice this, for the hex form,
/// plus a digest stays under the 255 bytes that file systems allow.
const MAX_NAMESPACE_IN_CUT_NAME: usize = 64;

fn pruned_cut_prefix(engine: &ObjectEngine, namespace: &str) -> Result<String> {
    let raw = namespace.as_bytes();
    let part = if raw.len() <= MAX_NAMESPACE_IN_CUT_NAME {
        hex_encode(raw)
    } else {
        format!(
            "long-{}",
            hex_encode(&compute_digest_bytes(raw, engine.algorithm())?)
        )
    };
    Ok(format!("index/pruned/{part}--"))
}

/// Key of the file that says that the history of `namespace` ends at `version`.
pub(crate) fn pruned_cut_key(
    engine: &ObjectEngine,
    namespace: &str,
    version: &[u8; DIGEST_SIZE],
) -> Result<String> {
    Ok(format!(
        "{}{}.cbor",
        pruned_cut_prefix(engine, namespace)?,
        hex_encode(version)
    ))
}

/// Most blocks that one first-parent diff reads before the version gets
/// [`DAG_FLAG_BLOOM_ALL`].
const BLOOM_DIFF_MAX_BLOCKS: usize = 4096;

/// Most block bytes that one first-parent diff reads before the version gets
/// [`DAG_FLAG_BLOOM_ALL`].
const BLOOM_DIFF_MAX_BYTES: usize = 64 * 1024 * 1024;

/// Local blocks that stop answering once a diff has read its share.
struct BudgetedBlocks<'a> {
    inner: ReadOnlyLocalBlockStore<'a>,
    blocks: Cell<usize>,
    bytes: Cell<usize>,
}

impl BlockStore for BudgetedBlocks<'_> {
    fn get_block(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Vec<u8>> {
        if self.blocks.get() == BLOOM_DIFF_MAX_BLOCKS || self.bytes.get() > BLOOM_DIFF_MAX_BYTES {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                "first-parent diff reads too many blocks for a path filter",
            ));
        }
        let raw = self.inner.get_block(digest)?;
        self.blocks.set(self.blocks.get() + 1);
        self.bytes.set(self.bytes.get() + raw.len());
        Ok(raw)
    }

    fn put_block(&mut self, data: &[u8]) -> Result<[u8; DIGEST_SIZE]> {
        self.inner.put_block(data)
    }
}

/// The keys of a path filter: changed paths, changed directories, and all their ancestors.
#[derive(Default)]
struct BloomPaths(BTreeSet<String>);

impl BloomPaths {
    fn insert(&mut self, path: &str) -> Result<()> {
        insert_path_and_prefixes(&mut self.0, path);
        if self.0.len() > DAG_MAX_BLOOM_KEYS {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("more than {DAG_MAX_BLOOM_KEYS} changed paths"),
            ));
        }
        Ok(())
    }
}

impl DiffSink for BloomPaths {
    fn directory(&mut self, path: &str) -> Result<()> {
        self.insert(path)
    }

    fn change(&mut self, entry: TreeDiffEntry) -> Result<()> {
        self.insert(&entry.path)
    }

    fn kept(&self) -> usize {
        self.0.len()
    }
}

/// Build the path filter of a version, or return `None` when it must be
/// [`DAG_FLAG_BLOOM_ALL`].
///
/// The diff stops as soon as it has too many keys or has read too much, because the caller
/// holds `index/seal.lock` and the trees can come from another machine.
fn compute_first_parent_bloom(
    engine: &ObjectEngine,
    parent_tree: &[u8; DIGEST_SIZE],
    child_tree: &[u8; DIGEST_SIZE],
) -> Option<Vec<u8>> {
    let blocks = BudgetedBlocks {
        inner: ReadOnlyLocalBlockStore::new(engine),
        blocks: Cell::new(0),
        bytes: Cell::new(0),
    };
    let mut paths = BloomPaths::default();
    walk_tree_diff(
        &blocks,
        Some(parent_tree),
        Some(child_tree),
        &[],
        &mut paths,
    )
    .ok()?;
    let keys: Vec<String> = paths.0.into_iter().collect();
    build_path_bloom(&keys)
}

/// Iteratively index `roots` (and any unindexed local `SRV1` ancestors) into `new_rows`
/// above `existing_view` using an explicit heap stack (zero recursion, `O(1)` call stack
/// even on 100,000-deep linear histories) and strictly local `engine.get_local` reads
/// (never triggering remote source fetches under `index/seal.lock`).
fn index_versions_iterative(
    engine: &ObjectEngine,
    existing: &DagView,
    pending_versions: &HashMap<[u8; DIGEST_SIZE], Version>,
    roots: &[[u8; DIGEST_SIZE]],
) -> Result<Vec<DagRow>> {
    let start_id = existing.total_count();
    let mut new_rows: Vec<DagRow> = Vec::new();
    let mut new_by_digest: HashMap<[u8; DIGEST_SIZE], u32> = HashMap::new();
    let mut unindexable: HashSet<[u8; DIGEST_SIZE]> = HashSet::new();
    let mut loaded: HashMap<[u8; DIGEST_SIZE], Version> = HashMap::new();
    let mut in_stack: HashSet<[u8; DIGEST_SIZE]> = HashSet::new();
    let mut stack: Vec<([u8; DIGEST_SIZE], bool)> = Vec::new();

    let lookup_any =
        |d: &[u8; DIGEST_SIZE], new_map: &HashMap<[u8; DIGEST_SIZE], u32>| -> Result<Option<u32>> {
            if let Some(&rid) = new_map.get(d) {
                return Ok(Some(rid));
            }
            existing.lookup_row_id(d)
        };

    for &root in roots {
        if unindexable.contains(&root) || lookup_any(&root, &new_by_digest)?.is_some() {
            continue;
        }
        stack.push((root, false));
        while let Some((cur, expanded)) = stack.pop() {
            if !expanded {
                if unindexable.contains(&cur) || lookup_any(&cur, &new_by_digest)?.is_some() {
                    continue;
                }
                in_stack.insert(cur);
                let ver_opt = if let Some(v) = pending_versions.get(&cur) {
                    Some(v.clone())
                } else if engine.is_erased(&cur) {
                    None
                } else {
                    match engine.get_local(&cur) {
                        Ok(raw) => Version::decode(&raw).ok(),
                        Err(StoreError::MissingObject { .. } | StoreError::ErasedObject { .. }) => {
                            None
                        }
                        Err(err) => return Err(err),
                    }
                };
                let Some(ver) = ver_opt else {
                    in_stack.remove(&cur);
                    unindexable.insert(cur);
                    continue;
                };
                let parents: Vec<[u8; DIGEST_SIZE]> = ver.parents().to_vec();
                loaded.insert(cur, ver);
                stack.push((cur, true));
                for p in parents.into_iter().rev() {
                    if in_stack.contains(&p) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "cycle detected in SRV1 version parents",
                        ));
                    }
                    if !unindexable.contains(&p) && lookup_any(&p, &new_by_digest)?.is_none() {
                        stack.push((p, false));
                    }
                }
            } else {
                in_stack.remove(&cur);
                let ver = loaded.remove(&cur).expect("expanded version was loaded");
                let mut parent_ids = Vec::with_capacity(ver.parents().len());
                let mut shallow_boundary = false;
                let mut first_parent_tree: Option<[u8; DIGEST_SIZE]> = None;
                let mut max_parent_gen = 0u32;
                let mut any_zero_gen_parent = false;

                for (idx, p_digest) in ver.parents().iter().enumerate() {
                    if let Some(pid) = lookup_any(p_digest, &new_by_digest)? {
                        let (p_tree, p_gen) = if pid < start_id {
                            let r = existing.read_row(pid)?;
                            (r.tree, r.generation)
                        } else {
                            let r = &new_rows[(pid - start_id) as usize];
                            (r.tree, r.generation)
                        };
                        if idx == 0 {
                            first_parent_tree = Some(p_tree);
                        }
                        if p_gen == 0 {
                            any_zero_gen_parent = true;
                        } else if p_gen > max_parent_gen {
                            max_parent_gen = p_gen;
                        }
                        parent_ids.push(pid);
                    } else {
                        shallow_boundary = true;
                    }
                }

                let row_id =
                    check_dag_id_limit((start_id as usize) + new_rows.len(), "dag row count")?;
                let generation = if shallow_boundary || any_zero_gen_parent {
                    0
                } else if parent_ids.is_empty() {
                    1
                } else {
                    max_parent_gen.saturating_add(1)
                };
                let mut flags = 0u16;
                if shallow_boundary {
                    flags |= DAG_FLAG_SHALLOW_BOUNDARY;
                }
                let bloom_opt = match first_parent_tree {
                    Some(p0_tree) => compute_first_parent_bloom(engine, &p0_tree, ver.tree()),
                    None => None,
                };
                let bloom_bytes = match bloom_opt {
                    Some(b) if !parent_ids.is_empty() && b.len() <= usize::from(u16::MAX) => b,
                    _ => {
                        flags |= DAG_FLAG_BLOOM_ALL;
                        Vec::new()
                    }
                };
                new_by_digest.insert(cur, row_id);
                new_rows.push(DagRow {
                    digest: cur,
                    tree: *ver.tree(),
                    parents: parent_ids,
                    generation,
                    flags,
                    bloom: bloom_bytes,
                });
            }
        }
    }
    Ok(new_rows)
}

/// Synchronously update `index/dag` (or append L0 `index/dag.log`) with `new_versions`
/// (caller holds `index/seal.lock`).
pub(crate) fn update_dag_locked(
    engine: &ObjectEngine,
    new_versions: &[([u8; DIGEST_SIZE], Version)],
) -> Result<()> {
    if new_versions.is_empty() {
        return Ok(());
    }
    let view = match engine.load_or_open_dag_view_locked() {
        Ok(v) => v,
        Err(_) => return rebuild_dag_from_local_store_locked(engine, new_versions).map(|_| ()),
    };

    let mut pending_map: HashMap<[u8; DIGEST_SIZE], Version> =
        HashMap::with_capacity(new_versions.len());
    let mut roots = Vec::with_capacity(new_versions.len());
    for (d, v) in new_versions {
        if !engine.is_erased(d) {
            pending_map.insert(*d, v.clone());
            roots.push(*d);
        }
    }
    if roots.is_empty() {
        return Ok(());
    }

    let added_rows = match index_versions_iterative(engine, &view, &pending_map, &roots) {
        Ok(rows) => rows,
        Err(StoreError::Format { .. } | StoreError::Integrity { .. }) => {
            return rebuild_dag_from_local_store_locked(engine, new_versions).map(|_| ());
        }
        Err(other) => return Err(other),
    };
    if added_rows.is_empty() {
        return Ok(());
    }

    match &view.base {
        None => {
            let mut full = DagIndex::new();
            for row in added_rows {
                let shallow = row.shallow_boundary();
                let bloom = (!row.bloom_all()).then_some(row.bloom);
                let _ = full.append_row(row.digest, row.tree, row.parents, shallow, bloom)?;
            }
            let bytes = full.encode(engine.algorithm())?;
            engine.write_dag_base_locked(&bytes)?;
        }
        Some(base_reader) => {
            if view.overlay.len() + added_rows.len() < DAG_LOG_FOLD_THRESHOLD {
                let log_chunk = encode_dag_log_rows(&added_rows)?;
                engine.append_dag_log_locked(&log_chunk, &added_rows)?;
            } else {
                let mut combined = view.overlay.rows.clone();
                combined.extend(added_rows);
                let bytes = fold_dag_streaming(base_reader, &combined, engine.algorithm())?;
                engine.write_dag_base_locked(&bytes)?;
            }
        }
    }
    Ok(())
}

/// Rebuild `index/dag` from scratch by scanning all locally present `SRV1` versions in
/// `index/midx` (caller holds `index/seal.lock`).
pub(crate) fn rebuild_dag_from_local_store_locked(
    engine: &ObjectEngine,
    extra_versions: &[([u8; DIGEST_SIZE], Version)],
) -> Result<Arc<DagView>> {
    engine.clear_dag_files_locked()?;
    let midx = engine.load_or_sync_full_midx_locked()?;
    let erased = engine.erased_objects();
    let mut pending: HashMap<[u8; DIGEST_SIZE], Version> = HashMap::new();
    let mut roots: Vec<[u8; DIGEST_SIZE]> = Vec::new();
    for (d, v) in extra_versions {
        if !erased.has(d) {
            pending.insert(*d, v.clone());
            roots.push(*d);
        }
    }
    for rec in midx.iter() {
        if rec.kind_hint() != KIND_HINT_STRUCTURED || erased.has(rec.digest()) {
            continue;
        }
        if pending.contains_key(rec.digest()) {
            continue;
        }
        if let Ok(raw) = engine.get_local(rec.digest())
            && raw.starts_with(b"\x86\x44SRV1")
            && let Ok(ver) = Version::decode(&raw)
        {
            pending.insert(*rec.digest(), ver);
            roots.push(*rec.digest());
        }
    }
    let empty_view = DagView {
        base: None,
        overlay: DagOverlay::with_base_count(0),
    };
    let rows = index_versions_iterative(engine, &empty_view, &pending, &roots)?;
    if !rows.is_empty() {
        let mut full = DagIndex::new();
        for row in rows {
            let shallow = row.shallow_boundary();
            let bloom = (!row.bloom_all()).then_some(row.bloom);
            let _ = full.append_row(row.digest, row.tree, row.parents, shallow, bloom)?;
        }
        let bytes = full.encode(engine.algorithm())?;
        engine.write_dag_base_locked(&bytes)?;
    }
    engine.load_or_open_dag_view_locked()
}

/// Prune `index/dag` so only commits present in `is_live` (and not tombstoned) remain,
/// marking commits whose parent was pruned with [`DAG_FLAG_SHALLOW_BOUNDARY`] and
/// `generation = 0` (caller holds `index/seal.lock`).
pub(crate) fn prune_dag_locked<F>(engine: &ObjectEngine, mut is_live: F) -> Result<()>
where
    F: FnMut(&[u8; DIGEST_SIZE]) -> bool,
{
    let Ok(view) = engine.load_or_open_dag_view_locked() else {
        let _ = rebuild_dag_from_local_store_locked(engine, &[])?;
        return Ok(());
    };
    let total = view.total_count() as usize;
    if total == 0 {
        return Ok(());
    }

    // Materialize `(digest, row)` for all indexed rows, rebuilding if corrupt.
    let all_ids: HashSet<u32> = (0..view.total_count()).collect();
    let Ok(digest_by_id) = view.scan_digests_for_rows(&all_ids) else {
        let _ = rebuild_dag_from_local_store_locked(engine, &[])?;
        return prune_dag_locked(engine, is_live);
    };

    let erased = engine.erased_objects();
    let mut new_dag = DagIndex::new();
    let mut old_to_new: Vec<Option<u32>> = vec![None; total];
    let mut changed = view.overlay.len() > 0;

    for old_id in 0..(total as u32) {
        let Some(&digest) = digest_by_id.get(&old_id) else {
            let _ = rebuild_dag_from_local_store_locked(engine, &[])?;
            return prune_dag_locked(engine, is_live);
        };
        let Ok(row) = view.read_row(old_id) else {
            let _ = rebuild_dag_from_local_store_locked(engine, &[])?;
            return prune_dag_locked(engine, is_live);
        };
        if erased.has(&digest) || !is_live(&digest) {
            changed = true;
            continue;
        }
        let mut new_parents = Vec::with_capacity(row.parents.len());
        let mut shallow = (row.flags & DAG_FLAG_SHALLOW_BOUNDARY) != 0;
        let mut p0_kept = false;
        for (p_idx, &old_pid) in row.parents.iter().enumerate() {
            if let Some(mapped) = old_to_new[old_pid as usize] {
                if p_idx == 0 {
                    p0_kept = true;
                }
                new_parents.push(mapped);
            } else {
                shallow = true;
                changed = true;
            }
        }
        if shallow != ((row.flags & DAG_FLAG_SHALLOW_BOUNDARY) != 0) {
            changed = true;
        }
        let bloom =
            if (row.flags & DAG_FLAG_BLOOM_ALL) != 0 || (!row.parents.is_empty() && !p0_kept) {
                None
            } else {
                view.read_row_bloom(old_id, &row).ok()
            };
        let new_id = new_dag.append_row(digest, row.tree, new_parents, shallow, bloom)?;
        old_to_new[old_id as usize] = Some(new_id);
    }

    if changed {
        if new_dag.rows.is_empty() {
            engine.clear_dag_files_locked()?;
        } else {
            let bytes = new_dag.encode(engine.algorithm())?;
            engine.write_dag_base_locked(&bytes)?;
        }
    }
    Ok(())
}

/// Ensure `roots` are indexed in `index/dag` (rebuilding automatically if `index/dag` was
/// deleted or corrupted on disk), acquiring `index/seal.lock` only on a cache miss or
/// corruption.
pub(crate) fn ensure_roots_indexed(
    engine: &ObjectEngine,
    roots: &[[u8; DIGEST_SIZE]],
) -> Result<Option<Arc<DagView>>> {
    let mut current_view = match engine.open_dag_view() {
        Ok(view) if view.total_count() > 0 => {
            let mut all_present = true;
            let mut corrupt = false;
            for r in roots {
                match view.lookup_row_id(r) {
                    Ok(Some(_)) => {}
                    Ok(None) => {
                        all_present = false;
                        break;
                    }
                    Err(_) => {
                        corrupt = true;
                        break;
                    }
                }
            }
            if !corrupt && all_present {
                return Ok(Some(view));
            }
            if corrupt {
                let _guard = engine.acquire_seal_lock()?;
                let rebuilt = rebuild_dag_from_local_store_locked(engine, &[])?;
                return Ok((rebuilt.total_count() > 0).then_some(rebuilt));
            }
            view
        }
        Ok(view) => view,
        Err(_) => {
            let _guard = engine.acquire_seal_lock()?;
            let rebuilt = rebuild_dag_from_local_store_locked(engine, &[])?;
            if roots
                .iter()
                .all(|r| rebuilt.lookup_row_id(r).ok().flatten().is_some())
            {
                return Ok((rebuilt.total_count() > 0).then_some(rebuilt));
            }
            rebuilt
        }
    };

    let mut to_index = Vec::new();
    for r in roots {
        if !engine.is_erased(r)
            && let Ok(raw) = engine.get_local(r)
            && raw.starts_with(b"\x86\x44SRV1")
            && let Ok(ver) = Version::decode(&raw)
        {
            to_index.push((*r, ver));
        }
    }
    if !to_index.is_empty() {
        let _guard = engine.acquire_seal_lock()?;
        update_dag_locked(engine, &to_index)?;
        current_view = engine.load_or_open_dag_view_locked()?;
    }
    Ok((current_view.total_count() > 0).then_some(current_view))
}

fn run_with_dag_healing<T, F>(
    engine: &ObjectEngine,
    roots: &[[u8; DIGEST_SIZE]],
    mut op: F,
) -> Result<Option<T>>
where
    F: FnMut(&DagView) -> Result<T>,
{
    let Some(view) = ensure_roots_indexed(engine, roots)? else {
        return Ok(None);
    };
    match op(&view) {
        Ok(val) => Ok(Some(val)),
        Err(StoreError::Format { .. } | StoreError::Integrity { .. }) => {
            let _guard = engine.acquire_seal_lock()?;
            let rebuilt = rebuild_dag_from_local_store_locked(engine, &[])?;
            if rebuilt.total_count() == 0 {
                return Ok(None);
            }
            op(&rebuilt).map(Some)
        }
        Err(other) => Err(other),
    }
}

#[inline]
const fn heap_generation_key(generation: u32) -> u32 {
    if generation == 0 {
        u32::MAX
    } else {
        generation
    }
}

/// Query whether `version`'s first-parent diff (`diff_trees(p0.tree, version.tree)`) may
/// have touched `rel_path` (or any file inside directory `rel_path`) in `O(1)` using
/// `index/dag` (`spec/dag.md`).
pub(crate) fn first_parent_may_touch(
    engine: &ObjectEngine,
    version: &[u8; DIGEST_SIZE],
    rel_path: &str,
) -> Result<bool> {
    let raw_ver = engine.get(version, None)?;
    let _ = Version::decode(&raw_ver)?;
    let trimmed = rel_path.trim_matches('/');
    if trimmed.is_empty() {
        return Ok(true);
    }
    let res = run_with_dag_healing(engine, &[*version], |view| {
        let Some(row_id) = view.lookup_row_id(version)? else {
            return Ok(true);
        };
        let row = view.read_row(row_id)?;
        if (row.flags & DAG_FLAG_BLOOM_ALL) != 0 || row.parents.is_empty() {
            return Ok(true);
        }
        if row.bloom_len == 0 {
            return Ok(false);
        }
        let bloom = view.read_row_bloom(row_id, &row)?;
        Ok(bloom_may_contain(&bloom, trimmed.as_bytes()))
    })?;
    Ok(res.unwrap_or(true))
}

fn has_parent_edge_to_cut(
    engine: &ObjectEngine,
    cut_ancestor: &[u8; DIGEST_SIZE],
    descendant: &[u8; DIGEST_SIZE],
    pruned_cuts: &BTreeSet<[u8; DIGEST_SIZE]>,
) -> Result<bool> {
    let mut seen = HashSet::new();
    let mut stack = vec![*descendant];
    while let Some(cur) = stack.pop() {
        if pruned_cuts.contains(&cur) || !seen.insert(cur) {
            continue;
        }
        let raw = match engine.get_local(&cur) {
            Ok(b) => b,
            Err(StoreError::MissingObject { .. } | StoreError::ErasedObject { .. }) => continue,
            Err(err) => return Err(err),
        };
        let Ok(ver) = Version::decode(&raw) else {
            continue;
        };
        for p in ver.parents() {
            if p == cut_ancestor {
                return Ok(true);
            }
            if !pruned_cuts.contains(p) && !seen.contains(p) {
                stack.push(*p);
            }
        }
    }
    Ok(false)
}

fn check_local_version(engine: &ObjectEngine, digest: &[u8; DIGEST_SIZE]) -> Result<bool> {
    match engine.get_local(digest) {
        Ok(raw) => Ok(Version::decode(&raw).is_ok()),
        Err(StoreError::MissingObject { .. }) => Ok(false),
        Err(err) => Err(err),
    }
}

/// Return `Ok(true)` when `ancestor` is an ancestor of `descendant` (including
/// `ancestor == descendant`), stopping at any `pruned_cuts` horizon for the caller's
/// namespace.
pub(crate) fn is_ancestor_with_cuts(
    engine: &ObjectEngine,
    ancestor: &[u8; DIGEST_SIZE],
    descendant: &[u8; DIGEST_SIZE],
    pruned_cuts: &BTreeSet<[u8; DIGEST_SIZE]>,
) -> Result<bool> {
    if ancestor == descendant {
        if !pruned_cuts.contains(descendant) && !engine.is_erased(descendant) {
            let raw = engine.get_local(descendant)?;
            let _ = Version::decode(&raw)?;
        }
        return Ok(true);
    }
    if pruned_cuts.contains(ancestor)
        || pruned_cuts.contains(descendant)
        || !check_local_version(engine, descendant)?
    {
        return Ok(false);
    }
    let anc_ok = match engine.get_local(ancestor) {
        Ok(raw) => Version::decode(&raw).is_ok(),
        Err(StoreError::MissingObject { .. } | StoreError::ErasedObject { .. }) => {
            return has_parent_edge_to_cut(engine, ancestor, descendant, pruned_cuts);
        }
        Err(err) => return Err(err),
    };
    if !anc_ok {
        return Ok(false);
    }

    let cut_row_ids_fn = |view: &DagView| -> Result<HashSet<u32>> {
        let mut ids = HashSet::new();
        for c in pruned_cuts {
            if let Some(rid) = view.lookup_row_id(c)? {
                ids.insert(rid);
            }
        }
        Ok(ids)
    };

    let ans = run_with_dag_healing(engine, &[*ancestor, *descendant], |view| {
        let Some(anc_id) = view.lookup_row_id(ancestor)? else {
            return Ok(false);
        };
        let Some(desc_id) = view.lookup_row_id(descendant)? else {
            return Ok(false);
        };
        if anc_id >= desc_id {
            return Ok(false);
        }
        let cut_ids = cut_row_ids_fn(view)?;
        let anc_row = view.read_row(anc_id)?;
        let desc_row = view.read_row(desc_id)?;
        if cut_ids.is_empty()
            && anc_row.generation > 0
            && desc_row.generation > 0
            && anc_row.generation >= desc_row.generation
        {
            return Ok(false);
        }
        let mut heap: BinaryHeap<(u32, u32)> = BinaryHeap::new();
        let mut seen: HashSet<u32> = HashSet::new();
        let mut shallow_in_heap = usize::from(desc_row.generation == 0);
        seen.insert(desc_id);
        heap.push((heap_generation_key(desc_row.generation), desc_id));

        while let Some((hgen, cur_id)) = heap.pop() {
            if hgen == u32::MAX {
                shallow_in_heap -= 1;
            }
            if cur_id == anc_id {
                return Ok(true);
            }
            if cut_ids.is_empty()
                && anc_row.generation > 0
                && shallow_in_heap == 0
                && hgen != u32::MAX
                && hgen <= anc_row.generation
            {
                continue;
            }
            let row = view.read_row(cur_id)?;
            for pid in row.parents {
                if pid >= anc_id && !cut_ids.contains(&pid) && seen.insert(pid) {
                    let prow = view.read_row(pid)?;
                    if prow.generation == 0 {
                        shallow_in_heap += 1;
                    }
                    heap.push((heap_generation_key(prow.generation), pid));
                }
            }
        }
        Ok(false)
    })?;
    Ok(ans.unwrap_or(false))
}

#[allow(dead_code)]
pub(crate) fn is_ancestor(
    engine: &ObjectEngine,
    ancestor: &[u8; DIGEST_SIZE],
    descendant: &[u8; DIGEST_SIZE],
) -> Result<bool> {
    is_ancestor_with_cuts(engine, ancestor, descendant, &BTreeSet::new())
}

const FLAG_SIDE1: u8 = 0b0000_0001;
const FLAG_SIDE2: u8 = 0b0000_0010;
const FLAG_STALE: u8 = 0b0000_0100;
const FLAG_IN_HEAP: u8 = 0b0000_1000;
const FLAG_RESULT: u8 = 0b0001_0000;

fn push_paint_node(
    view: &DagView,
    row_cache: &mut HashMap<u32, DiskDagRow>,
    state: &mut HashMap<u32, u8>,
    heap: &mut BinaryHeap<(u32, u32)>,
    non_stale_in_heap: &mut usize,
    row_id: u32,
    add_flags: u8,
) -> Result<()> {
    let old = state.get(&row_id).copied().unwrap_or(0);
    let was_in_heap = (old & FLAG_IN_HEAP) != 0;
    let was_active = was_in_heap && (old & FLAG_STALE) == 0;

    let mut merged = old | add_flags;
    if (add_flags & FLAG_STALE) != 0 {
        merged &= !FLAG_RESULT;
    }
    if (merged & !FLAG_IN_HEAP) == (old & !FLAG_IN_HEAP) {
        return Ok(());
    }
    let new_state = merged | FLAG_IN_HEAP;
    let now_active = (new_state & FLAG_STALE) == 0;
    if !was_active && now_active {
        *non_stale_in_heap += 1;
    } else if was_active && !now_active {
        *non_stale_in_heap -= 1;
    }
    state.insert(row_id, new_state);
    if !was_in_heap {
        let r = view.read_row(row_id)?;
        let generation = r.generation;
        row_cache.insert(row_id, r);
        heap.push((heap_generation_key(generation), row_id));
    }
    Ok(())
}

/// Return sorted maximal lowest common ancestors of `SRV1` versions `v1` and `v2`.
pub(crate) fn merge_base(
    engine: &ObjectEngine,
    v1: &[u8; DIGEST_SIZE],
    v2: &[u8; DIGEST_SIZE],
) -> Result<Vec<[u8; DIGEST_SIZE]>> {
    merge_base_with_cuts(engine, v1, v2, &BTreeSet::new())
}

pub(crate) fn merge_base_with_cuts(
    engine: &ObjectEngine,
    v1: &[u8; DIGEST_SIZE],
    v2: &[u8; DIGEST_SIZE],
    pruned: &BTreeSet<[u8; DIGEST_SIZE]>,
) -> Result<Vec<[u8; DIGEST_SIZE]>> {
    if v1 == v2 {
        if pruned.contains(v1) {
            return Ok(Vec::new());
        }
        let raw = engine.get(v1, None)?;
        let _ = Version::decode(&raw)?;
        return Ok(vec![*v1]);
    }
    if pruned.contains(v1) || pruned.contains(v2) {
        return Ok(Vec::new());
    }
    for root in [v1, v2] {
        match engine.get_local(root) {
            Ok(raw) => {
                let _ = Version::decode(&raw)?;
            }
            Err(StoreError::MissingObject { .. }) => {
                return Ok(Vec::new());
            }
            Err(other) => return Err(other),
        }
    }

    let ans = run_with_dag_healing(engine, &[*v1, *v2], |view| {
        let Some(id1) = view.lookup_row_id(v1)? else {
            return Ok(Vec::new());
        };
        let Some(id2) = view.lookup_row_id(v2)? else {
            return Ok(Vec::new());
        };
        let mut cut_ids = HashSet::new();
        for c in pruned {
            if let Some(rid) = view.lookup_row_id(c)? {
                cut_ids.insert(rid);
            }
        }

        let mut row_cache: HashMap<u32, DiskDagRow> = HashMap::new();
        let mut state: HashMap<u32, u8> = HashMap::new();
        let mut heap: BinaryHeap<(u32, u32)> = BinaryHeap::new();
        let mut non_stale = 0usize;

        push_paint_node(
            view,
            &mut row_cache,
            &mut state,
            &mut heap,
            &mut non_stale,
            id1,
            FLAG_SIDE1,
        )?;
        push_paint_node(
            view,
            &mut row_cache,
            &mut state,
            &mut heap,
            &mut non_stale,
            id2,
            FLAG_SIDE2,
        )?;

        while let Some((_, cur_id)) = heap.pop() {
            let entry = state.get_mut(&cur_id).expect("popped node has state");
            let was_active = (*entry & FLAG_STALE) == 0;
            *entry &= !FLAG_IN_HEAP;
            if was_active {
                non_stale -= 1;
            }
            let cur_flags = *entry;
            let prop_flags = if (cur_flags & (FLAG_SIDE1 | FLAG_SIDE2 | FLAG_STALE))
                == (FLAG_SIDE1 | FLAG_SIDE2)
            {
                *entry |= FLAG_RESULT | FLAG_STALE;
                FLAG_SIDE1 | FLAG_SIDE2 | FLAG_STALE
            } else {
                cur_flags & (FLAG_SIDE1 | FLAG_SIDE2 | FLAG_STALE)
            };

            let parents = row_cache
                .get(&cur_id)
                .expect("pushed node cached")
                .parents
                .clone();
            for pid in parents {
                if !cut_ids.contains(&pid) {
                    push_paint_node(
                        view,
                        &mut row_cache,
                        &mut state,
                        &mut heap,
                        &mut non_stale,
                        pid,
                        prop_flags,
                    )?;
                }
            }
            if non_stale == 0 {
                break;
            }
        }

        let result_rows: HashSet<u32> = state
            .into_iter()
            .filter_map(|(rid, fl)| ((fl & FLAG_RESULT) != 0).then_some(rid))
            .collect();
        let digests_map = view.scan_digests_for_rows(&result_rows)?;
        let mut out: Vec<[u8; DIGEST_SIZE]> = digests_map.into_values().collect();
        out.sort();
        Ok(out)
    })?;
    Ok(ans.unwrap_or_default())
}

pub(crate) type WantedCommitRow = ([u8; DIGEST_SIZE], [u8; DIGEST_SIZE], Vec<[u8; DIGEST_SIZE]>);

/// Result of a two-color (`WANT` / `HAVE`) frontier walk in `index/dag` for
/// `missing_objects` and thin-pack delta pairing (`bundle.rs`).
pub(crate) struct DagFrontierDelta {
    pub(crate) wanted_commits: Vec<WantedCommitRow>,
    pub(crate) known_have: HashSet<[u8; DIGEST_SIZE]>,
}

/// Walk `want_roots` and `have_roots` in `index/dag` using a two-color (`WANT` / `HAVE`)
/// generation-ordered max-heap without walking `have_roots` to commit 0.
pub(crate) fn compute_dag_frontier_delta(
    engine: &ObjectEngine,
    want_roots: &[[u8; DIGEST_SIZE]],
    have_roots: &[[u8; DIGEST_SIZE]],
) -> Result<Option<DagFrontierDelta>> {
    if want_roots.is_empty() {
        return Ok(Some(DagFrontierDelta {
            wanted_commits: Vec::new(),
            known_have: HashSet::new(),
        }));
    }
    let mut index_candidates = Vec::with_capacity(want_roots.len() + have_roots.len());
    index_candidates.extend_from_slice(want_roots);
    index_candidates.extend_from_slice(have_roots);

    let res = run_with_dag_healing(engine, &index_candidates, |view| {
        let mut want_ids = Vec::with_capacity(want_roots.len());
        for w in want_roots {
            let Some(wid) = view.lookup_row_id(w)? else {
                return Ok(None);
            };
            want_ids.push(wid);
        }
        let mut have_ids = Vec::new();
        for h in have_roots {
            if let Some(hid) = view.lookup_row_id(h)? {
                have_ids.push(hid);
            }
        }

        let mut row_cache: HashMap<u32, DiskDagRow> = HashMap::new();
        let mut state: HashMap<u32, u8> = HashMap::new();
        let mut heap: BinaryHeap<(u32, u32)> = BinaryHeap::new();
        let mut active_want_in_heap = 0usize;

        for wid in want_ids {
            push_paint_node(
                view,
                &mut row_cache,
                &mut state,
                &mut heap,
                &mut active_want_in_heap,
                wid,
                FLAG_SIDE1,
            )?;
        }
        for hid in have_ids {
            push_paint_node(
                view,
                &mut row_cache,
                &mut state,
                &mut heap,
                &mut active_want_in_heap,
                hid,
                FLAG_SIDE2 | FLAG_STALE,
            )?;
        }

        if active_want_in_heap > 0 {
            while let Some((_, cur_id)) = heap.pop() {
                let entry = state.get_mut(&cur_id).expect("popped node has state");
                let was_active = (*entry & FLAG_STALE) == 0;
                *entry &= !FLAG_IN_HEAP;
                if was_active {
                    active_want_in_heap -= 1;
                }
                let cur_flags = *entry;
                let is_have = (cur_flags & FLAG_STALE) != 0;
                let prop_flags = if is_have {
                    FLAG_SIDE2 | FLAG_STALE
                } else {
                    FLAG_SIDE1
                };

                let row = row_cache.get(&cur_id).expect("pushed node cached").clone();
                if !is_have && (row.flags & DAG_FLAG_SHALLOW_BOUNDARY) != 0 {
                    return Ok(None);
                }
                for pid in row.parents {
                    push_paint_node(
                        view,
                        &mut row_cache,
                        &mut state,
                        &mut heap,
                        &mut active_want_in_heap,
                        pid,
                        prop_flags,
                    )?;
                }
                if active_want_in_heap == 0 {
                    break;
                }
            }
        }

        let mut pure_want_ids: Vec<u32> = state
            .iter()
            .filter_map(|(&rid, &fl)| {
                ((fl & FLAG_SIDE1) != 0 && (fl & FLAG_STALE) == 0).then_some(rid)
            })
            .collect();
        pure_want_ids.sort_unstable();

        let mut nearest_have_frontier_trees: Vec<[u8; DIGEST_SIZE]> = Vec::new();
        for (&rid, &fl) in &state {
            if (fl & FLAG_SIDE1) != 0
                && (fl & FLAG_STALE) != 0
                && let Some(r) = row_cache.get(&rid)
                && !nearest_have_frontier_trees.contains(&r.tree)
            {
                nearest_have_frontier_trees.push(r.tree);
            }
        }
        if nearest_have_frontier_trees.is_empty() {
            for h in have_roots {
                if let Some(hid) = view.lookup_row_id(h)? {
                    let ht = row_cache.get(&hid).expect("have root cached").tree;
                    if !nearest_have_frontier_trees.contains(&ht) {
                        nearest_have_frontier_trees.push(ht);
                    }
                }
            }
        }

        let mut lookup_id_set: HashSet<u32> = pure_want_ids.iter().copied().collect();
        let mut visited_have_ids: Vec<u32> = Vec::new();
        for (&rid, &fl) in &state {
            if (fl & FLAG_STALE) != 0 {
                lookup_id_set.insert(rid);
                visited_have_ids.push(rid);
            }
        }
        let digest_map = view.scan_digests_for_rows(&lookup_id_set)?;
        let mut known_have: HashSet<[u8; DIGEST_SIZE]> = have_roots
            .iter()
            .copied()
            .filter(|d| engine.has_local(d))
            .collect();
        for hid in visited_have_ids {
            known_have.insert(digest_map[&hid]);
            known_have.insert(row_cache[&hid].tree);
        }
        for &ht in &nearest_have_frontier_trees {
            known_have.insert(ht);
        }

        let mut wanted_commits = Vec::with_capacity(pure_want_ids.len());
        for wid in pure_want_ids {
            let ver_digest = *digest_map.get(&wid).expect("wanted row_id has digest");
            let (ver_tree, row_parents) = {
                let row = row_cache.get(&wid).expect("wanted row cached");
                (row.tree, row.parents.clone())
            };
            let mut base_trees = Vec::with_capacity(row_parents.len());
            if row_parents.is_empty() {
                for ht in &nearest_have_frontier_trees {
                    base_trees.push(*ht);
                }
            } else {
                for pid in row_parents {
                    let pt = row_cache.get(&pid).expect("parent row cached").tree;
                    if !base_trees.contains(&pt) {
                        base_trees.push(pt);
                    }
                }
            }
            wanted_commits.push((ver_digest, ver_tree, base_trees));
        }

        Ok(Some(DagFrontierDelta {
            wanted_commits,
            known_have,
        }))
    })?;
    Ok(res.flatten())
}
