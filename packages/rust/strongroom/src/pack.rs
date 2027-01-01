//! Binary `.pack` (`SRPACK\x00\x01`) and `.idx` (`SRPIDX\x00\x01`) codecs and index
//! reconstruction (`spec/pack.md`).

use std::collections::{BTreeMap, HashMap, HashSet};

#[cfg(all(test, feature = "fs"))]
use crate::compression::DEFAULT_MAX_PACK_ENTRY_BYTES;
use crate::compression::{
    Encoding, decompress_zstd_bounded, decompress_zstd_delta_bounded, decompress_zstd_dict_bounded,
};
use crate::digest::{Algorithm, DIGEST_SIZE, compute_digest_bytes, crc32c};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::objects::KIND_HINT_STRUCTURED;

/// 8-byte binary magic header for `.pack` files (`b"SRPACK\x00\x01"`).
pub const MAGIC_PACK: &[u8; 8] = b"SRPACK\x00\x01";
/// Wire-only `.pack` header flag (`0x0002`) permitting external `zstd-delta` `ref_digest`
/// bases during `export_pack` / `import_pack` (rejected by on-disk `.pack` readers).
pub const PACK_FLAG_THIN: u16 = 0x0002;
/// 8-byte binary magic header for `.idx` files (`b"SRPIDX\x00\x01"`).
pub(crate) const MAGIC_IDX: &[u8; 8] = b"SRPIDX\x00\x01";
/// Pack record alignment boundary (`8` bytes).
pub const ENTRY_ALIGN: usize = 8;
/// Number of 8-bit first-byte fanout buckets (`256`).
pub const FANOUT_SIZE: usize = 256;
/// Byte width of the 256-entry `u32` fanout table (`1024` bytes).
pub const FANOUT_BYTES: usize = FANOUT_SIZE * 4;
/// Fixed byte size of the `.pack` and `.idx` 16-byte header (`magic + flags + res + count`).
pub const PACK_HEADER_SIZE: usize = 16;
/// Fixed byte size of one `.idx` row (`offset:u64 + plain_size:u64 + crc32c:u32 + enc:u8 + flags:u8 + res:u16 = 24`).
pub const IDX_ROW_SIZE: usize = 24;
/// Maximum delta / dictionary reference chain depth (`16`).
pub const MAX_PACK_REF_DEPTH: usize = 16;

/// Compute the `0..=7` zero-padding length required to align `length` up to 8 bytes.
#[inline]
pub const fn pad_len_8(length: usize) -> usize {
    let rem = length % ENTRY_ALIGN;
    if rem == 0 { 0 } else { ENTRY_ALIGN - rem }
}

/// Build the 256-entry cumulative first-byte fanout table for a slice of sorted digests.
pub(crate) fn build_fanout_from_first_bytes<I>(first_bytes: I) -> [u32; FANOUT_SIZE]
where
    I: IntoIterator<Item = u8>,
{
    let mut fanout = [0u32; FANOUT_SIZE];
    for b in first_bytes {
        fanout[b as usize] += 1;
    }
    let mut running = 0u32;
    for slot in &mut fanout {
        running += *slot;
        *slot = running;
    }
    fanout
}

/// Return the `(lo, hi)` slice index bounds in a sorted table for `first_byte`.
#[inline]
pub(crate) const fn fanout_bucket_bounds(
    fanout: &[u32; FANOUT_SIZE],
    first_byte: u8,
) -> (usize, usize) {
    let bucket = first_byte as usize;
    let lo = if bucket == 0 {
        0
    } else {
        fanout[bucket - 1] as usize
    };
    let hi = fanout[bucket] as usize;
    (lo, hi)
}

/// Break any cycles and bound every `target -> base` delta reference chain in `pairs` to
/// at most `max_depth` hops (`<= MAX_PACK_REF_DEPTH`) so `compact` and `export_pack` never
/// loop on cyclic hints or emit packs exceeding the reader's depth limit.
pub(crate) fn sanitize_delta_pairs(
    pairs: &BTreeMap<[u8; DIGEST_SIZE], [u8; DIGEST_SIZE]>,
    max_depth: usize,
) -> BTreeMap<[u8; DIGEST_SIZE], [u8; DIGEST_SIZE]> {
    if max_depth == 0 || pairs.is_empty() {
        return BTreeMap::new();
    }
    // 1. Cut each cycle at its largest child. Every node has at most one base, so one walk
    // from each unseen node finds every cycle.
    let mut cut: HashSet<[u8; DIGEST_SIZE]> = HashSet::new();
    let mut walk_of: HashMap<[u8; DIGEST_SIZE], usize> = HashMap::with_capacity(pairs.len());
    for (walk, &start) in pairs.keys().enumerate() {
        let mut path = Vec::new();
        let mut cur = start;
        while let Some(&base) = pairs.get(&cur)
            && !walk_of.contains_key(&cur)
        {
            walk_of.insert(cur, walk);
            path.push(cur);
            cur = base;
        }
        if walk_of.get(&cur) == Some(&walk) {
            let cycle = path.iter().skip_while(|node| **node != cur);
            cut.extend(cycle.max());
        }
    }

    // 2. Store a node whole when its base already has `max_depth` bases below it, so the
    // chain starts again there.
    let mut depths: HashMap<[u8; DIGEST_SIZE], usize> = HashMap::with_capacity(pairs.len());
    let mut out = BTreeMap::new();
    for &start in pairs.keys() {
        let mut path = Vec::new();
        let mut cur = start;
        let mut depth = loop {
            if let Some(&known) = depths.get(&cur) {
                break known;
            }
            match pairs.get(&cur) {
                Some(&base) if !cut.contains(&cur) => {
                    path.push((cur, base));
                    cur = base;
                }
                _ => {
                    depths.insert(cur, 0);
                    break 0;
                }
            }
        };
        while let Some((node, base)) = path.pop() {
            if depth >= max_depth {
                depth = 0;
            } else {
                depth += 1;
                out.insert(node, base);
            }
            depths.insert(node, depth);
        }
    }
    out
}

pub(crate) fn verify_binary_trailer<'a>(
    data: &'a [u8],
    algorithm: Algorithm,
    where_ctx: &str,
) -> Result<(&'a [u8], [u8; DIGEST_SIZE])> {
    if data.len() < DIGEST_SIZE {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            format!("{where_ctx} is truncated before trailer digest"),
        ));
    }
    let split = data.len() - DIGEST_SIZE;
    let body = &data[..split];
    let mut trailer = [0u8; DIGEST_SIZE];
    trailer.copy_from_slice(&data[split..]);
    let expected = compute_digest_bytes(body, algorithm)?;
    if trailer != expected {
        return Err(StoreError::format(
            FormatErrorKind::TrailerMismatch,
            format!("{where_ctx} trailer digest mismatch"),
        ));
    }
    Ok((body, trailer))
}

/// One entry prepared for writing into a `.pack` file.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct PackInputEntry {
    digest: [u8; DIGEST_SIZE],
    payload: Vec<u8>,
    plain_size: u64,
    kind_hint: u8,
    encoding: Encoding,
    ref_digest: Option<[u8; DIGEST_SIZE]>,
    flags: u8,
}

impl PackInputEntry {
    /// Construct and validate a [`PackInputEntry`].
    pub(crate) fn new(
        digest: [u8; DIGEST_SIZE],
        payload: Vec<u8>,
        plain_size: u64,
        kind_hint: u8,
        encoding: Encoding,
        ref_digest: Option<[u8; DIGEST_SIZE]>,
        flags: u8,
    ) -> Result<Self> {
        if encoding.requires_ref() {
            if ref_digest.is_none() {
                return Err(StoreError::format(
                    FormatErrorKind::MissingRefTarget,
                    "dict/delta pack entry requires a 32-byte ref_digest",
                ));
            }
        } else if ref_digest.is_some() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "plain/zstd pack entry must not carry ref_digest",
            ));
        }
        if flags != 0 {
            return Err(StoreError::format(
                FormatErrorKind::UnsupportedFlags,
                format!("pack entry flags must be 0 (got {flags:#x})"),
            ));
        }
        Ok(Self {
            digest,
            payload,
            plain_size,
            kind_hint,
            encoding,
            ref_digest,
            flags,
        })
    }

    /// Convenience constructor for an uncompressed [`Encoding::Plain`] entry.
    #[cfg(all(test, feature = "fs"))]
    pub(crate) fn plain(digest: [u8; DIGEST_SIZE], data: Vec<u8>, kind_hint: u8) -> Result<Self> {
        let len = data.len() as u64;
        Self::new(digest, data, len, kind_hint, Encoding::Plain, None, 0)
    }

    /// Borrow the entry's 32-byte object digest.
    #[inline]
    pub(crate) const fn digest(&self) -> &[u8; DIGEST_SIZE] {
        &self.digest
    }

    /// Borrow the encoded payload bytes.
    #[inline]
    pub(crate) fn payload(&self) -> &[u8] {
        &self.payload
    }

    /// Return the uncompressed byte size.
    #[inline]
    pub(crate) const fn plain_size(&self) -> u64 {
        self.plain_size
    }

    /// Return the 1-byte `kind_hint`.
    #[inline]
    pub(crate) const fn kind_hint(&self) -> u8 {
        self.kind_hint
    }

    /// Return the payload [`Encoding`].
    #[inline]
    pub(crate) const fn encoding(&self) -> Encoding {
        self.encoding
    }

    /// Return the optional 32-byte dictionary/delta `ref_digest`.
    #[inline]
    pub(crate) const fn ref_digest(&self) -> Option<&[u8; DIGEST_SIZE]> {
        self.ref_digest.as_ref()
    }
}

/// One index row pointing into a `.pack` file.
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) struct IdxEntry {
    /// 32-byte object digest.
    pub digest: [u8; DIGEST_SIZE],
    /// Byte offset of the entry header inside `.pack`.
    pub offset: u64,
    /// Uncompressed object byte length.
    pub plain_size: u64,
    /// Castagnoli CRC-32C checksum over the stored payload bytes.
    pub crc32c: u32,
    /// Payload [`Encoding`].
    pub encoding: Encoding,
    /// Entry flags (`0`).
    pub flags: u8,
}

#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
struct IdxRow {
    offset: u64,
    plain_size: u64,
    crc32c: u32,
    encoding: Encoding,
    flags: u8,
}

/// Decoded `.idx` container bound to a single `.pack` file.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct PackIndex {
    pack_digest: [u8; DIGEST_SIZE],
    fanout: [u32; FANOUT_SIZE],
    digests: Vec<[u8; DIGEST_SIZE]>,
    rows: Vec<IdxRow>,
}

impl PackIndex {
    /// Borrow the 32-byte trailer digest of the companion `.pack` file.
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) const fn pack_digest(&self) -> &[u8; DIGEST_SIZE] {
        &self.pack_digest
    }

    /// Borrow the 256-entry cumulative fanout table.
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) const fn fanout(&self) -> &[u32; FANOUT_SIZE] {
        &self.fanout
    }

    /// Return the number of indexed entries.
    #[inline]
    pub(crate) fn len(&self) -> usize {
        self.digests.len()
    }

    /// Return `true` when zero entries are indexed.
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) fn is_empty(&self) -> bool {
        self.digests.is_empty()
    }

    /// Borrow sorted entry digests.
    #[inline]
    pub(crate) fn digests(&self) -> &[[u8; DIGEST_SIZE]] {
        &self.digests
    }

    /// Iterate over all [`IdxEntry`] rows in sorted digest order.
    pub(crate) fn iter(&self) -> impl Iterator<Item = IdxEntry> + '_ {
        self.digests
            .iter()
            .zip(self.rows.iter())
            .map(|(d, r)| IdxEntry {
                digest: *d,
                offset: r.offset,
                plain_size: r.plain_size,
                crc32c: r.crc32c,
                encoding: r.encoding,
                flags: r.flags,
            })
    }

    /// Look up `digest` in `O(log(N / 256))` using the 256-entry fanout table.
    pub(crate) fn lookup(&self, digest: &[u8; DIGEST_SIZE]) -> Option<IdxEntry> {
        let (lo, hi) = fanout_bucket_bounds(&self.fanout, digest[0]);
        let sub = &self.digests[lo..hi];
        let rel = sub.binary_search(digest).ok()?;
        let pos = lo + rel;
        let row = &self.rows[pos];
        Some(IdxEntry {
            digest: *digest,
            offset: row.offset,
            plain_size: row.plain_size,
            crc32c: row.crc32c,
            encoding: row.encoding,
            flags: row.flags,
        })
    }
}

pub(crate) fn try_u32_count(len: usize, what: &str) -> Result<u32> {
    u32::try_from(len).map_err(|_| {
        StoreError::format(
            FormatErrorKind::OutOfRange,
            format!("{what} exceeds u32::MAX"),
        )
    })
}

pub(crate) fn build_idx_from_rows(
    mut rows: Vec<IdxEntry>,
    pack_digest: [u8; DIGEST_SIZE],
    algorithm: Algorithm,
) -> Result<Vec<u8>> {
    rows.sort_by_key(|r| r.digest);
    let count = try_u32_count(rows.len(), "pack entry count")?;
    let fanout = build_fanout_from_first_bytes(rows.iter().map(|r| r.digest[0]));

    let total_len = PACK_HEADER_SIZE
        + DIGEST_SIZE
        + FANOUT_BYTES
        + rows.len() * (DIGEST_SIZE + IDX_ROW_SIZE)
        + DIGEST_SIZE;
    let mut buf = Vec::with_capacity(total_len);
    buf.extend_from_slice(MAGIC_IDX);
    buf.extend_from_slice(&0u16.to_be_bytes());
    buf.extend_from_slice(&0u16.to_be_bytes());
    buf.extend_from_slice(&count.to_be_bytes());
    buf.extend_from_slice(&pack_digest);
    for &f in &fanout {
        buf.extend_from_slice(&f.to_be_bytes());
    }
    for row in &rows {
        buf.extend_from_slice(&row.digest);
    }
    for row in &rows {
        buf.extend_from_slice(&row.offset.to_be_bytes());
        buf.extend_from_slice(&row.plain_size.to_be_bytes());
        buf.extend_from_slice(&row.crc32c.to_be_bytes());
        buf.push(row.encoding.to_u8());
        buf.push(row.flags);
        buf.extend_from_slice(&0u16.to_be_bytes());
    }
    let trailer = compute_digest_bytes(&buf, algorithm)?;
    buf.extend_from_slice(&trailer);
    Ok(buf)
}

/// Encode the header of a pack with `count` entries.
pub(crate) fn pack_header(flags: u16, count: u32) -> [u8; PACK_HEADER_SIZE] {
    let mut header = [0u8; PACK_HEADER_SIZE];
    header[..8].copy_from_slice(MAGIC_PACK);
    header[8..10].copy_from_slice(&flags.to_be_bytes());
    header[12..].copy_from_slice(&count.to_be_bytes());
    header
}

/// Append the record of `entry` to `buf`, whose first byte is at `base` in the pack, and
/// return its index row.
pub(crate) fn append_pack_record(buf: &mut Vec<u8>, base: u64, entry: &PackInputEntry) -> IdxEntry {
    let start = buf.len();
    buf.push(entry.kind_hint);
    buf.push(entry.encoding.to_u8());
    buf.push(entry.flags);
    buf.push(u8::from(entry.ref_digest.is_some()));
    buf.extend_from_slice(&entry.plain_size.to_be_bytes());
    buf.extend_from_slice(&(entry.payload.len() as u64).to_be_bytes());
    if let Some(ref_d) = &entry.ref_digest {
        buf.extend_from_slice(ref_d);
    }
    buf.extend_from_slice(&entry.payload);
    let pad = pad_len_8(buf.len() - start);
    buf.extend_from_slice(&[0u8; ENTRY_ALIGN][..pad]);
    IdxEntry {
        digest: entry.digest,
        offset: base + start as u64,
        plain_size: entry.plain_size,
        crc32c: crc32c(&entry.payload),
        encoding: entry.encoding,
        flags: entry.flags,
    }
}

pub(crate) fn build_wire_pack_with_rows(
    entries: &[PackInputEntry],
    flags: u16,
    algorithm: Algorithm,
) -> Result<(Vec<u8>, Vec<IdxEntry>, [u8; DIGEST_SIZE])> {
    if flags != 0 && flags != PACK_FLAG_THIN {
        return Err(StoreError::format(
            FormatErrorKind::UnsupportedFlags,
            format!("pack header flags {flags:#x} are unsupported"),
        ));
    }
    let count = try_u32_count(entries.len(), "pack entry count")?;
    let mut present = HashSet::with_capacity(entries.len());
    for entry in entries {
        if !present.insert(entry.digest) {
            return Err(StoreError::format(
                FormatErrorKind::DuplicateEntry,
                "duplicate digest in pack entries",
            ));
        }
    }
    let allow_external_delta = flags == PACK_FLAG_THIN;
    for entry in entries {
        if let Some(ref_d) = &entry.ref_digest
            && !present.contains(ref_d)
            && !(allow_external_delta && entry.encoding == Encoding::ZstdDelta)
        {
            return Err(StoreError::format(
                FormatErrorKind::MissingRefTarget,
                "pack dict/delta ref_digest is missing from the same pack",
            ));
        }
    }

    let mut pack_buf = Vec::with_capacity(PACK_HEADER_SIZE + entries.len() * 64 + DIGEST_SIZE);
    pack_buf.extend_from_slice(&pack_header(flags, count));
    let idx_rows = entries
        .iter()
        .map(|entry| append_pack_record(&mut pack_buf, 0, entry))
        .collect();

    let pack_digest = compute_digest_bytes(&pack_buf, algorithm)?;
    pack_buf.extend_from_slice(&pack_digest);
    Ok((pack_buf, idx_rows, pack_digest))
}

/// Verify that every intra-pack reference chain in `entries` is acyclic and has depth
/// `<= MAX_PACK_REF_DEPTH` (`16`) before sealing an on-disk `.pack` file.
pub(crate) fn validate_pack_ref_depths(entries: &[PackInputEntry]) -> Result<()> {
    let by_digest: HashMap<[u8; DIGEST_SIZE], &PackInputEntry> =
        entries.iter().map(|e| (e.digest, e)).collect();
    for entry in entries {
        if let Some(ref_d) = entry.ref_digest {
            let mut depth = 0usize;
            let mut cur_opt = Some(ref_d);
            while let Some(cur) = cur_opt {
                depth += 1;
                if depth > MAX_PACK_REF_DEPTH || cur == entry.digest {
                    return Err(StoreError::format(
                        FormatErrorKind::MaxDepth,
                        "pack delta reference chain exceeds maximum depth or forms a cycle",
                    ));
                }
                cur_opt = by_digest.get(&cur).and_then(|e| e.ref_digest);
            }
        }
    }
    Ok(())
}

/// Build deterministic `(pack_bytes, idx_bytes, pack_digest)` from self-contained `entries`
/// (`flags == 0`).
pub(crate) fn build_pack_and_idx(
    entries: &[PackInputEntry],
    algorithm: Algorithm,
) -> Result<(Vec<u8>, Vec<u8>, [u8; DIGEST_SIZE])> {
    let (pack_buf, idx_rows, pack_digest) = build_wire_pack_with_rows(entries, 0, algorithm)?;
    let idx_bytes = build_idx_from_rows(idx_rows, pack_digest, algorithm)?;
    Ok((pack_buf, idx_bytes, pack_digest))
}

/// Decode and verify an `.idx` binary file.
pub(crate) fn decode_idx(data: &[u8], algorithm: Algorithm) -> Result<PackIndex> {
    let (body, _) = verify_binary_trailer(data, algorithm, "idx")?;
    if body.len() < PACK_HEADER_SIZE + DIGEST_SIZE + FANOUT_BYTES {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            "idx header is truncated",
        ));
    }
    if &body[..8] != MAGIC_IDX {
        return Err(StoreError::format(
            FormatErrorKind::BadMagic,
            "idx magic must be b\"SRPIDX\\x00\\x01\"",
        ));
    }
    let flags = u16::from_be_bytes([body[8], body[9]]);
    let reserved = u16::from_be_bytes([body[10], body[11]]);
    let count = u32::from_be_bytes([body[12], body[13], body[14], body[15]]) as usize;
    if flags != 0 || reserved != 0 {
        return Err(StoreError::format(
            FormatErrorKind::UnsupportedFlags,
            format!("idx has unsupported flags {flags:#x} or reserved {reserved:#x}"),
        ));
    }
    let mut pack_digest = [0u8; DIGEST_SIZE];
    pack_digest.copy_from_slice(&body[16..48]);

    let fanout_off = 48usize;
    let mut fanout = [0u32; FANOUT_SIZE];
    let mut prev_f = 0u32;
    for (i, slot) in fanout.iter_mut().enumerate() {
        let off = fanout_off + i * 4;
        let v = u32::from_be_bytes([body[off], body[off + 1], body[off + 2], body[off + 3]]);
        if v < prev_f {
            return Err(StoreError::format(
                FormatErrorKind::UnsortedEntries,
                "idx fanout table is not monotonic",
            ));
        }
        prev_f = v;
        *slot = v;
    }
    if fanout[FANOUT_SIZE - 1] as usize != count {
        return Err(StoreError::format(
            FormatErrorKind::SizeMismatch,
            "idx fanout final entry does not match entry count",
        ));
    }

    let digests_off = fanout_off + FANOUT_BYTES;
    let Some(rows_off) = count
        .checked_mul(DIGEST_SIZE)
        .and_then(|n| digests_off.checked_add(n))
        .filter(|&ro| {
            count
                .checked_mul(IDX_ROW_SIZE)
                .and_then(|n| ro.checked_add(n))
                == Some(body.len())
        })
    else {
        return Err(StoreError::format(
            FormatErrorKind::SizeMismatch,
            "idx body length does not match entry count",
        ));
    };

    let mut digests = Vec::with_capacity(count);
    let mut prev_d: Option<[u8; DIGEST_SIZE]> = None;
    for i in 0..count {
        let mut d = [0u8; DIGEST_SIZE];
        d.copy_from_slice(
            &body[digests_off + i * DIGEST_SIZE..digests_off + (i + 1) * DIGEST_SIZE],
        );
        if let Some(p) = prev_d
            && d <= p
        {
            return Err(StoreError::format(
                FormatErrorKind::UnsortedEntries,
                "idx digests must be strictly sorted and unique",
            ));
        }
        prev_d = Some(d);
        digests.push(d);
    }

    let mut rows = Vec::with_capacity(count);
    for i in 0..count {
        let r = &body[rows_off + i * IDX_ROW_SIZE..rows_off + (i + 1) * IDX_ROW_SIZE];
        let offset = u64::from_be_bytes([r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]]);
        let plain_size = u64::from_be_bytes([r[8], r[9], r[10], r[11], r[12], r[13], r[14], r[15]]);
        let checksum = u32::from_be_bytes([r[16], r[17], r[18], r[19]]);
        let encoding = Encoding::from_u8(r[20])?;
        let row_flags = r[21];
        let row_reserved = u16::from_be_bytes([r[22], r[23]]);
        if row_flags != 0 || row_reserved != 0 {
            return Err(StoreError::format(
                FormatErrorKind::UnsupportedFlags,
                "idx row contains unsupported flags",
            ));
        }
        rows.push(IdxRow {
            offset,
            plain_size,
            crc32c: checksum,
            encoding,
            flags: row_flags,
        });
    }

    Ok(PackIndex {
        pack_digest,
        fanout,
        digests,
        rows,
    })
}

/// Decoded 20-or-52-byte `.pack` entry header.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub(crate) struct PackEntryHeader {
    /// 1-byte kind hint (`0` leaf blob, `1` structured CBOR node).
    pub kind_hint: u8,
    /// Payload [`Encoding`].
    pub encoding: Encoding,
    /// Uncompressed object byte length.
    pub plain_size: u64,
    /// Optional 32-byte dictionary or raw-prefix delta target digest.
    pub ref_digest: Option<[u8; DIGEST_SIZE]>,
    /// Byte offset where the payload starts (relative to the buffer passed to
    /// [`decode_pack_entry_header`]).
    pub payload_offset: usize,
    /// Stored payload byte length.
    pub payload_len: u64,
}

/// Decode a `.pack` entry header at `offset` within `data[..limit]`.
pub(crate) fn decode_pack_entry_header(
    data: &[u8],
    offset: usize,
    end: Option<usize>,
) -> Result<PackEntryHeader> {
    let limit = end.unwrap_or(data.len()).min(data.len());
    if offset.checked_add(20).is_none_or(|end_hdr| end_hdr > limit) {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            format!("pack entry header at offset {offset} is truncated"),
        ));
    }
    let hdr = &data[offset..offset + 20];
    let kind_hint = hdr[0];
    let encoding = Encoding::from_u8_with_kind(hdr[1], FormatErrorKind::UnknownKind)?;
    let flags = hdr[2];
    let has_ref = hdr[3];
    if kind_hint > KIND_HINT_STRUCTURED {
        return Err(StoreError::format(
            FormatErrorKind::UnknownKind,
            format!("pack entry header at offset {offset} has unknown kind_hint {kind_hint}"),
        ));
    }
    if flags != 0 {
        return Err(StoreError::format(
            FormatErrorKind::UnsupportedFlags,
            format!("pack entry header at offset {offset} has unsupported flags {flags:#x}"),
        ));
    }
    if has_ref != 0 && has_ref != 1 {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("pack entry header at offset {offset} has invalid has_ref {has_ref}"),
        ));
    }
    if has_ref == 1 && !encoding.requires_ref() {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!(
                "pack entry header at offset {offset} names a base that {encoding} does not use"
            ),
        ));
    }
    let plain_size = u64::from_be_bytes([
        hdr[4], hdr[5], hdr[6], hdr[7], hdr[8], hdr[9], hdr[10], hdr[11],
    ]);
    let payload_len = u64::from_be_bytes([
        hdr[12], hdr[13], hdr[14], hdr[15], hdr[16], hdr[17], hdr[18], hdr[19],
    ]);
    let mut cursor = offset + 20;
    let ref_digest = if has_ref == 1 {
        if cursor + DIGEST_SIZE > limit {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                format!("pack entry ref_digest at offset {offset} is truncated"),
            ));
        }
        let mut rd = [0u8; DIGEST_SIZE];
        rd.copy_from_slice(&data[cursor..cursor + DIGEST_SIZE]);
        cursor += DIGEST_SIZE;
        Some(rd)
    } else {
        None
    };
    Ok(PackEntryHeader {
        kind_hint,
        encoding,
        plain_size,
        ref_digest,
        payload_offset: cursor,
        payload_len,
    })
}

fn read_pack_record_at(
    pack_data: &[u8],
    body_len: usize,
    offset: u64,
) -> Result<(PackEntryHeader, &[u8], usize)> {
    let Some(off) = usize::try_from(offset)
        .ok()
        .filter(|&o| o >= PACK_HEADER_SIZE && o.checked_add(20).is_some_and(|e| e <= body_len))
    else {
        return Err(StoreError::format(
            FormatErrorKind::OutOfRange,
            "pack entry offset is out of bounds",
        ));
    };
    let hdr = decode_pack_entry_header(pack_data, off, Some(body_len))?;
    let Some(payload_end) = usize::try_from(hdr.payload_len)
        .ok()
        .and_then(|n| hdr.payload_offset.checked_add(n))
    else {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            "pack entry payload end overflows usize",
        ));
    };
    if payload_end > body_len {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            "pack entry payload is truncated",
        ));
    }
    let payload = &pack_data[hdr.payload_offset..payload_end];
    let raw_len = payload_end - off;
    let pad = pad_len_8(raw_len);
    let next_offset = payload_end + pad;
    if next_offset > body_len {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            "pack entry padding is truncated",
        ));
    }
    if pad > 0 && pack_data[payload_end..next_offset].iter().any(|&b| b != 0) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            "pack entry padding is non-zero",
        ));
    }
    Ok((hdr, payload, next_offset))
}

/// Decompress a decoded pack payload given an optional resolved `ref_bytes` target,
/// enforcing `plain_size <= max_entry_bytes` before allocation and hard-stopping zstd
/// inflation at `plain_size + 1` bytes.
pub(crate) fn decompress_pack_payload_bounded(
    encoding: Encoding,
    plain_size: u64,
    payload: &[u8],
    ref_bytes: Option<&[u8]>,
    max_entry_bytes: u64,
) -> Result<Vec<u8>> {
    if plain_size > max_entry_bytes.min(usize::MAX as u64) {
        return Err(StoreError::format(
            FormatErrorKind::OutOfRange,
            format!("pack entry plain_size {plain_size} exceeds maximum {max_entry_bytes} bytes"),
        ));
    }
    let expected_len = plain_size as usize;
    let plain = match encoding {
        Encoding::Plain => {
            if payload.len() != expected_len {
                return Err(StoreError::format(
                    FormatErrorKind::SizeMismatch,
                    format!(
                        "plain pack entry payload length {} != declared {plain_size}",
                        payload.len()
                    ),
                ));
            }
            payload.to_vec()
        }
        Encoding::Zstd => decompress_zstd_bounded(payload, expected_len)?,
        Encoding::ZstdDict => {
            let dict = ref_bytes.ok_or_else(|| {
                StoreError::format(
                    FormatErrorKind::MissingRefTarget,
                    "zstd_dict entry missing resolved dictionary bytes",
                )
            })?;
            decompress_zstd_dict_bounded(payload, dict, expected_len)?
        }
        Encoding::ZstdDelta => {
            let prefix = ref_bytes.ok_or_else(|| {
                StoreError::format(
                    FormatErrorKind::MissingRefTarget,
                    "zstd_delta entry missing resolved prefix bytes",
                )
            })?;
            decompress_zstd_delta_bounded(payload, prefix, expected_len)?
        }
    };
    if plain.len() != expected_len {
        return Err(StoreError::format(
            FormatErrorKind::SizeMismatch,
            format!(
                "pack entry decompressed length {} != declared {plain_size}",
                plain.len()
            ),
        ));
    }
    Ok(plain)
}

/// Decompress a decoded pack payload bounded to [`DEFAULT_MAX_PACK_ENTRY_BYTES`].
#[cfg(all(test, feature = "fs"))]
pub(crate) fn decompress_pack_payload(
    encoding: Encoding,
    plain_size: u64,
    payload: &[u8],
    ref_bytes: Option<&[u8]>,
) -> Result<Vec<u8>> {
    decompress_pack_payload_bounded(
        encoding,
        plain_size,
        payload,
        ref_bytes,
        DEFAULT_MAX_PACK_ENTRY_BYTES,
    )
}

pub(crate) fn pack_read_entry_bounded(
    pack_data: &[u8],
    offset: u64,
    expected_digest: Option<&[u8; DIGEST_SIZE]>,
    idx: Option<&PackIndex>,
    algorithm: Algorithm,
    max_entry_bytes: u64,
) -> Result<Vec<u8>> {
    pack_read_entry_with_depth(
        pack_data,
        offset,
        expected_digest,
        idx,
        algorithm,
        max_entry_bytes,
        0,
    )
}

/// Read and decompress one entry at `offset` inside an in-memory `.pack` slice.
#[cfg(all(test, feature = "fs"))]
pub(crate) fn pack_read_entry(
    pack_data: &[u8],
    offset: u64,
    expected_digest: Option<&[u8; DIGEST_SIZE]>,
    idx: Option<&PackIndex>,
    algorithm: Algorithm,
) -> Result<Vec<u8>> {
    pack_read_entry_bounded(
        pack_data,
        offset,
        expected_digest,
        idx,
        algorithm,
        DEFAULT_MAX_PACK_ENTRY_BYTES,
    )
}

pub(crate) fn pack_read_entry_with_depth(
    pack_data: &[u8],
    offset: u64,
    expected_digest: Option<&[u8; DIGEST_SIZE]>,
    idx: Option<&PackIndex>,
    algorithm: Algorithm,
    max_entry_bytes: u64,
    depth: usize,
) -> Result<Vec<u8>> {
    if depth > MAX_PACK_REF_DEPTH {
        return Err(StoreError::format(
            FormatErrorKind::MaxDepth,
            "pack delta reference chain exceeds maximum depth",
        ));
    }
    if pack_data.len() < PACK_HEADER_SIZE + DIGEST_SIZE {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            "pack file is truncated",
        ));
    }
    if &pack_data[..8] != MAGIC_PACK {
        return Err(StoreError::format(
            FormatErrorKind::BadMagic,
            "pack magic must be b\"SRPACK\\x00\\x01\"",
        ));
    }
    let flags = u16::from_be_bytes([pack_data[8], pack_data[9]]);
    let reserved = u16::from_be_bytes([pack_data[10], pack_data[11]]);
    if flags != 0 || reserved != 0 {
        return Err(StoreError::format(
            FormatErrorKind::UnsupportedFlags,
            "pack header flags or reserved bits are non-zero",
        ));
    }
    let body_len = pack_data.len() - DIGEST_SIZE;
    let (hdr, payload, _) = read_pack_record_at(pack_data, body_len, offset)?;
    let ref_bytes = if hdr.encoding.requires_ref() {
        let (Some(ref_d), Some(pack_idx)) = (hdr.ref_digest.as_ref(), idx) else {
            return Err(StoreError::format(
                FormatErrorKind::MissingRefTarget,
                "dict/delta pack entry requires ref_digest and pack index",
            ));
        };
        let Some(ref_row) = pack_idx.lookup(ref_d) else {
            return Err(StoreError::format(
                FormatErrorKind::MissingRefTarget,
                "pack dict/delta ref_digest not found in pack index",
            ));
        };
        Some(pack_read_entry_with_depth(
            pack_data,
            ref_row.offset,
            Some(ref_d),
            idx,
            algorithm,
            max_entry_bytes,
            depth + 1,
        )?)
    } else {
        None
    };

    let plain = decompress_pack_payload_bounded(
        hdr.encoding,
        hdr.plain_size,
        payload,
        ref_bytes.as_deref(),
        max_entry_bytes,
    )?;
    if let Some(exp) = expected_digest {
        let actual = compute_digest_bytes(&plain, algorithm)?;
        if &actual != exp {
            return Err(StoreError::format(
                FormatErrorKind::InvalidDigest,
                "pack entry content digest mismatch",
            ));
        }
    }
    Ok(plain)
}

/// Decoded wire `.pack` entry yielded to [`stream_wire_pack`].
#[derive(Clone, Debug)]
pub(crate) struct DecodedWirePackEntry {
    pub(crate) digest: [u8; DIGEST_SIZE],
    pub(crate) kind_hint: u8,
    pub(crate) plain: Vec<u8>,
}

/// Header and index metadata returned by [`stream_wire_pack`].
pub(crate) struct WirePackSummary {
    #[cfg_attr(not(all(test, feature = "fs")), allow(dead_code))]
    pub(crate) flags: u16,
    pub(crate) pack_digest: [u8; DIGEST_SIZE],
    pub(crate) idx_rows: Vec<IdxEntry>,
    /// Most base bytes held at one time.
    #[cfg(test)]
    #[cfg_attr(not(feature = "fs"), allow(dead_code))]
    pub(crate) peak_base_bytes: usize,
}

pub(crate) type ExternalBaseResolver<'a> = &'a mut dyn FnMut(&[u8; DIGEST_SIZE]) -> Result<Vec<u8>>;

/// Most bytes of delta and dictionary bases that [`stream_wire_pack`] keeps besides the
/// base in use.
const RETAINED_BASE_BYTES: usize = 64 * 1024 * 1024;

/// One record of a wire pack: its offset, header and stored payload.
type WireRecord<'p> = (u64, PackEntryHeader, &'p [u8]);

/// Where the bytes of a base come from.
enum BaseSource {
    /// The record at this position. Its own base, if it has one, is the base before it on
    /// the stack.
    Record(usize),
    /// An object that is not in the pack.
    External([u8; DIGEST_SIZE]),
}

/// A base whose dependent records are being decoded.
struct OpenBase {
    source: BaseSource,
    /// `None` after the bytes were dropped to stay within [`RETAINED_BASE_BYTES`].
    bytes: Option<Vec<u8>>,
    /// Length of the reference chain below this base.
    depth: usize,
    dependents: std::vec::IntoIter<usize>,
}

/// The stack of open bases. Each base on it is the base of the next one.
struct BaseStack<'p, 'r> {
    records: &'r [WireRecord<'p>],
    max_entry_bytes: u64,
    /// Most base bytes to hold besides the top base.
    retained_bytes: usize,
    bases: Vec<OpenBase>,
    /// Most base bytes held at one time.
    #[cfg(test)]
    peak_bytes: usize,
}

impl BaseStack<'_, '_> {
    fn decode(&self, position: usize, base: Option<&[u8]>) -> Result<Vec<u8>> {
        let (_, hdr, payload) = &self.records[position];
        decompress_pack_payload_bounded(
            hdr.encoding,
            hdr.plain_size,
            payload,
            base,
            self.max_entry_bytes,
        )
    }

    fn push(&mut self, base: OpenBase) {
        self.bases.push(base);
        self.drop_bytes_over_budget();
    }

    /// Drop the bytes of the lowest bases until the rest fit the budget. The top base keeps
    /// its bytes.
    fn drop_bytes_over_budget(&mut self) {
        let held = |bases: &[OpenBase]| -> usize {
            bases
                .iter()
                .filter_map(|b| b.bytes.as_ref().map(Vec::len))
                .sum()
        };
        let Some((_, below)) = self.bases.split_last_mut() else {
            return;
        };
        let mut total = held(below);
        for base in below {
            if total <= self.retained_bytes {
                break;
            }
            total -= base.bytes.take().map_or(0, |b| b.len());
        }
        #[cfg(test)]
        {
            self.peak_bytes = self.peak_bytes.max(held(&self.bases));
        }
    }

    /// Decode the bytes of the top base again if they were dropped.
    fn restore_top(&mut self, resolver: Option<&mut ExternalBaseResolver<'_>>) -> Result<()> {
        let Some(from) = self.bases.iter().rposition(|b| b.bytes.is_some()) else {
            // Nothing is held, so start from the lowest base.
            let bytes = match self.bases[0].source {
                BaseSource::Record(position) => self.decode(position, None)?,
                BaseSource::External(digest) => match resolver {
                    Some(resolve) => resolve(&digest)?,
                    None => return Err(unresolved_references()),
                },
            };
            self.bases[0].bytes = Some(bytes);
            return self.restore_top(None);
        };
        for at in from..self.bases.len() - 1 {
            let BaseSource::Record(position) = self.bases[at + 1].source else {
                return Err(unresolved_references());
            };
            let bytes = self.decode(position, self.bases[at].bytes.as_deref())?;
            self.bases[at + 1].bytes = Some(bytes);
            if at > from {
                self.bases[at].bytes = None;
            }
        }
        self.drop_bytes_over_budget();
        Ok(())
    }
}

fn unresolved_references() -> StoreError {
    StoreError::format(
        FormatErrorKind::MissingRefTarget,
        "pack has unresolvable or cyclic dict/delta references",
    )
}

/// Verify and decode a wire `.pack` (`flags == 0` or `PACK_FLAG_THIN`), invoking `on_entry`
/// for each entry as it resolves.
///
/// Each base is followed by everything that depends on it, before the next base is decoded.
/// Memory therefore holds one chain of at most [`MAX_PACK_REF_DEPTH`] bases, and of those at
/// most [`RETAINED_BASE_BYTES`] besides the one in use, whatever the pack contains. Bases
/// outside the pack are resolved one at a time.
pub(crate) fn stream_wire_pack<F>(
    pack_data: &[u8],
    algorithm: Algorithm,
    max_entry_bytes: u64,
    resolve_external: Option<ExternalBaseResolver<'_>>,
    on_entry: F,
) -> Result<WirePackSummary>
where
    F: FnMut(&DecodedWirePackEntry) -> Result<()>,
{
    stream_wire_pack_retaining(
        pack_data,
        algorithm,
        max_entry_bytes,
        RETAINED_BASE_BYTES,
        resolve_external,
        on_entry,
    )
}

/// Run [`stream_wire_pack`] with `retained_bytes` in place of [`RETAINED_BASE_BYTES`].
pub(crate) fn stream_wire_pack_retaining<F>(
    pack_data: &[u8],
    algorithm: Algorithm,
    max_entry_bytes: u64,
    retained_bytes: usize,
    mut resolve_external: Option<ExternalBaseResolver<'_>>,
    mut on_entry: F,
) -> Result<WirePackSummary>
where
    F: FnMut(&DecodedWirePackEntry) -> Result<()>,
{
    let (body, pack_digest) = verify_binary_trailer(pack_data, algorithm, "pack")?;
    if body.len() < PACK_HEADER_SIZE {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            "pack header is truncated",
        ));
    }
    if &body[..8] != MAGIC_PACK {
        return Err(StoreError::format(
            FormatErrorKind::BadMagic,
            "pack magic must be b\"SRPACK\\x00\\x01\"",
        ));
    }
    let flags = u16::from_be_bytes([body[8], body[9]]);
    let reserved = u16::from_be_bytes([body[10], body[11]]);
    let count = u32::from_be_bytes([body[12], body[13], body[14], body[15]]) as usize;
    let allowed_flags = if resolve_external.is_some() {
        PACK_FLAG_THIN
    } else {
        0
    };
    if (flags & !allowed_flags) != 0 || reserved != 0 {
        return Err(StoreError::format(
            FormatErrorKind::UnsupportedFlags,
            format!("pack has unsupported flags {flags:#x} or reserved {reserved:#x}"),
        ));
    }

    let mut raw_records: Vec<WireRecord<'_>> = Vec::with_capacity(count.min(4096));
    let mut whole: Vec<usize> = Vec::new();
    let mut dependents: HashMap<[u8; DIGEST_SIZE], Vec<usize>> = HashMap::new();
    let mut offset = PACK_HEADER_SIZE;
    for _ in 0..count {
        let (hdr, payload, next_offset) =
            read_pack_record_at(pack_data, body.len(), offset as u64)?;
        if hdr.plain_size > max_entry_bytes {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!(
                    "pack entry plain_size {} exceeds maximum {max_entry_bytes} bytes",
                    hdr.plain_size
                ),
            ));
        }
        if let Some(ref_d) = hdr.ref_digest {
            dependents.entry(ref_d).or_default().push(raw_records.len());
        } else if hdr.encoding.requires_ref() {
            return Err(unresolved_references());
        } else {
            whole.push(raw_records.len());
        }
        raw_records.push((offset as u64, hdr, payload));
        offset = next_offset;
    }
    if offset != body.len() {
        return Err(StoreError::format(
            FormatErrorKind::TrailingBytes,
            "pack contains trailing bytes after declared entry count",
        ));
    }

    let mut seen_digests: HashSet<[u8; DIGEST_SIZE]> = HashSet::with_capacity(count.min(4096));
    let mut idx_rows: Vec<IdxEntry> = Vec::with_capacity(count.min(4096));
    let mut stack = BaseStack {
        records: &raw_records,
        max_entry_bytes,
        retained_bytes,
        bases: Vec::new(),
        #[cfg(test)]
        peak_bytes: 0,
    };

    // Verify one decoded record, report it, and open it as a base if others depend on it.
    let mut finish = |stack: &mut BaseStack<'_, '_>,
                      dependents: &mut HashMap<[u8; DIGEST_SIZE], Vec<usize>>,
                      position: usize,
                      depth: usize,
                      plain: Vec<u8>|
     -> Result<()> {
        let (entry_offset, hdr, payload) = &raw_records[position];
        let digest = compute_digest_bytes(&plain, algorithm)?;
        if !seen_digests.insert(digest) {
            return Err(StoreError::format(
                FormatErrorKind::DuplicateEntry,
                "pack contains duplicate entry digest",
            ));
        }
        idx_rows.push(IdxEntry {
            digest,
            offset: *entry_offset,
            plain_size: hdr.plain_size,
            crc32c: crc32c(payload),
            encoding: hdr.encoding,
            flags: 0,
        });
        let entry = DecodedWirePackEntry {
            digest,
            kind_hint: hdr.kind_hint,
            plain,
        };
        on_entry(&entry)?;
        if let Some(positions) = dependents.remove(&digest) {
            stack.push(OpenBase {
                source: BaseSource::Record(position),
                bytes: Some(entry.plain),
                depth,
                dependents: positions.into_iter(),
            });
        }
        Ok(())
    };
    let mut drain = |stack: &mut BaseStack<'_, '_>,
                     dependents: &mut HashMap<[u8; DIGEST_SIZE], Vec<usize>>,
                     mut resolver: Option<&mut ExternalBaseResolver<'_>>,
                     mut start: Option<usize>|
     -> Result<()> {
        loop {
            if let Some(position) = start.take() {
                let plain = stack.decode(position, None)?;
                finish(stack, dependents, position, 0, plain)?;
            }
            let Some(top) = stack.bases.last_mut() else {
                return Ok(());
            };
            let Some(position) = top.dependents.next() else {
                stack.bases.pop();
                continue;
            };
            if top.depth >= MAX_PACK_REF_DEPTH {
                return Err(StoreError::format(
                    FormatErrorKind::MaxDepth,
                    "pack delta reference chain exceeds maximum depth",
                ));
            }
            let depth = top.depth + 1;
            if top.bytes.is_none() {
                stack.restore_top(resolver.as_deref_mut())?;
            }
            let top = stack.bases.last_mut().expect("the base just used");
            let is_last = top.dependents.len() == 0;
            let bytes = if is_last { top.bytes.take() } else { None };
            let base = bytes
                .as_deref()
                .or_else(|| stack.bases.last().and_then(|b| b.bytes.as_deref()));
            let plain = stack.decode(position, base)?;
            drop(bytes);
            finish(stack, dependents, position, depth, plain)?;
        }
    };

    for &position in &whole {
        drain(&mut stack, &mut dependents, None, Some(position))?;
    }

    if flags == PACK_FLAG_THIN
        && let Some(resolver) = resolve_external.as_mut()
    {
        let mut first_missing: Option<([u8; DIGEST_SIZE], StoreError)> = None;
        for (_, hdr, _) in &raw_records {
            let Some(base) = hdr.ref_digest else { continue };
            if hdr.encoding != Encoding::ZstdDelta || !dependents.contains_key(&base) {
                continue;
            }
            let bytes = match resolver(&base) {
                Ok(bytes) => bytes,
                // Another external base can still produce this one from inside the pack.
                Err(err @ StoreError::MissingObject { .. }) => {
                    first_missing.get_or_insert((base, err));
                    continue;
                }
                Err(other) => return Err(other),
            };
            let positions = dependents.remove(&base).unwrap_or_default();
            stack.push(OpenBase {
                source: BaseSource::External(base),
                bytes: Some(bytes),
                depth: 0,
                dependents: positions.into_iter(),
            });
            drain(&mut stack, &mut dependents, Some(&mut *resolver), None)?;
        }
        if !dependents.is_empty()
            && let Some((_, err)) = first_missing
        {
            return Err(err);
        }
    }
    if !dependents.is_empty() {
        return Err(unresolved_references());
    }

    #[cfg(test)]
    let peak_base_bytes = stack.peak_bytes;
    Ok(WirePackSummary {
        flags,
        pack_digest,
        idx_rows,
        #[cfg(test)]
        peak_base_bytes,
    })
}

pub(crate) fn build_idx_for_decoded_pack(
    idx_rows: Vec<IdxEntry>,
    pack_digest: [u8; DIGEST_SIZE],
    algorithm: Algorithm,
) -> Result<Vec<u8>> {
    build_idx_from_rows(idx_rows, pack_digest, algorithm)
}

#[cfg(all(test, feature = "fs"))]
pub(crate) struct DecodedWirePack {
    pub(crate) flags: u16,
    pub(crate) pack_digest: [u8; DIGEST_SIZE],
    pub(crate) entries: Vec<DecodedWirePackEntry>,
    pub(crate) idx_rows: Vec<IdxEntry>,
}

#[cfg(all(test, feature = "fs"))]
pub(crate) fn decode_wire_pack(
    pack_data: &[u8],
    algorithm: Algorithm,
    resolve_external: Option<ExternalBaseResolver<'_>>,
) -> Result<DecodedWirePack> {
    let mut entries = Vec::new();
    let summary = stream_wire_pack(
        pack_data,
        algorithm,
        DEFAULT_MAX_PACK_ENTRY_BYTES,
        resolve_external,
        |entry| {
            entries.push(entry.clone());
            Ok(())
        },
    )?;
    Ok(DecodedWirePack {
        flags: summary.flags,
        pack_digest: summary.pack_digest,
        entries,
        idx_rows: summary.idx_rows,
    })
}

/// Verify a self-contained `.pack` file (`flags == 0`) end-to-end and reconstruct its
/// deterministic `.idx` bytes, refusing entries above `max_entry_bytes`.
pub(crate) fn rebuild_idx_from_pack(
    pack_data: &[u8],
    algorithm: Algorithm,
    max_entry_bytes: u64,
) -> Result<Vec<u8>> {
    let summary = stream_wire_pack(pack_data, algorithm, max_entry_bytes, None, |_| Ok(()))?;
    build_idx_from_rows(summary.idx_rows, summary.pack_digest, algorithm)
}
