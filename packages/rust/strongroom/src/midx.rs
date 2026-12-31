//! Multi-pack and verified-loose index (`SRMIDX\x00\x01`) and 45-byte CRC32C
//! `index/verified.log` codec (`spec/midx.md`).

use crate::digest::{Algorithm, DIGEST_SIZE, compute_digest_bytes, crc32c};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::pack::{FANOUT_BYTES, FANOUT_SIZE, try_u32_count, verify_binary_trailer};

/// 8-byte binary magic header for `index/midx` (`b"SRMIDX\x00\x01"`).
pub(crate) const MAGIC_MIDX: &[u8; 8] = b"SRMIDX\x00\x01";
/// Fixed 16-byte `midx` header size (`magic:8 + flags:u16 + pack_count:u16 + entry_count:u32`).
pub(crate) const MIDX_HEADER_SIZE: usize = 16;
/// Fixed 24-byte `midx` row size (`pack_id:u32 + offset_or_size:u64 + plain_size:u64 + kind_hint:u8 + flags:u8 + reserved:u16`).
pub(crate) const MIDX_ROW_SIZE: usize = 24;
/// Sentinel `pack_id` (`0`) marking verified loose objects in `midx`.
pub(crate) const LOOSE_PACK_ID: u32 = 0;
/// Fixed 45-byte record size in `index/verified.log` (`digest:32 + size:u64 + kind_hint:u8 + crc32c:u32`).
pub(crate) const VLOG_RECORD_SIZE: usize = 45;

/// One object location indexed in `midx` (`pack_id == 0` denotes a verified loose file).
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) struct MidxRecord {
    digest: [u8; DIGEST_SIZE],
    pack_id: u32,
    offset_or_size: u64,
    plain_size: u64,
    kind_hint: u8,
    flags: u8,
}

impl MidxRecord {
    /// Construct and validate a [`MidxRecord`].
    pub(crate) fn new(
        digest: [u8; DIGEST_SIZE],
        pack_id: u32,
        offset_or_size: u64,
        plain_size: u64,
        kind_hint: u8,
        flags: u8,
    ) -> Result<Self> {
        if pack_id == LOOSE_PACK_ID && offset_or_size != plain_size {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "loose midx record must have offset_or_size == plain_size",
            ));
        }
        if flags != 0 {
            return Err(StoreError::format(
                FormatErrorKind::UnsupportedFlags,
                format!("midx record flags must be 0 (got {flags:#x})"),
            ));
        }
        Ok(Self {
            digest,
            pack_id,
            offset_or_size,
            plain_size,
            kind_hint,
            flags,
        })
    }

    /// Convenience constructor for a verified loose object (`pack_id = 0`).
    pub(crate) fn loose(digest: [u8; DIGEST_SIZE], plain_size: u64, kind_hint: u8) -> Self {
        Self {
            digest,
            pack_id: LOOSE_PACK_ID,
            offset_or_size: plain_size,
            plain_size,
            kind_hint,
            flags: 0,
        }
    }

    /// Borrow the 32-byte object digest.
    #[inline]
    pub(crate) const fn digest(&self) -> &[u8; DIGEST_SIZE] {
        &self.digest
    }

    /// Return `pack_id` (`0` for loose, `1..=pack_names.len()` for packed).
    #[inline]
    pub(crate) const fn pack_id(&self) -> u32 {
        self.pack_id
    }

    /// Return `.pack` entry byte offset (packed) or plain byte size (loose).
    #[inline]
    pub(crate) const fn offset_or_size(&self) -> u64 {
        self.offset_or_size
    }

    /// Return uncompressed object byte size.
    #[inline]
    pub(crate) const fn plain_size(&self) -> u64 {
        self.plain_size
    }

    /// Return 1-byte `kind_hint`.
    #[inline]
    pub(crate) const fn kind_hint(&self) -> u8 {
        self.kind_hint
    }

    /// Return entry flags (`0`).
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) const fn flags(&self) -> u8 {
        self.flags
    }
}

#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
struct MidxRow {
    pack_id: u32,
    offset_or_size: u64,
    plain_size: u64,
    kind_hint: u8,
    flags: u8,
}

/// Decoded `SRMIDX\x00\x01` table supporting `O(1)` 8-bit bucket narrowing and dense
/// `0..len` ordinal indices for `sweep()` bitsets.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct MultiPackIndex {
    pack_names: Vec<String>,
    fanout: [u32; FANOUT_SIZE],
    digests: Vec<[u8; DIGEST_SIZE]>,
    rows: Vec<MidxRow>,
}

impl MultiPackIndex {
    /// Borrow the ordered pack filenames (`pack_id - 1` indexes into this slice).
    #[inline]
    pub(crate) fn pack_names(&self) -> &[String] {
        &self.pack_names
    }

    /// Borrow the 256-entry cumulative fanout table.
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) const fn fanout(&self) -> &[u32; FANOUT_SIZE] {
        &self.fanout
    }

    /// Return the total number of indexed objects.
    #[inline]
    pub(crate) fn len(&self) -> usize {
        self.digests.len()
    }

    /// Return `true` when zero objects are indexed.
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) fn is_empty(&self) -> bool {
        self.digests.is_empty()
    }

    /// Borrow all sorted object digests.
    #[inline]
    pub(crate) fn digests(&self) -> &[[u8; DIGEST_SIZE]] {
        &self.digests
    }

    /// Return the dense ordinal index (`0..self.len()`) of `digest`, or `None` if absent.
    pub(crate) fn ordinal(&self, digest: &[u8; DIGEST_SIZE]) -> Option<usize> {
        let bucket = digest[0] as usize;
        let lo = if bucket == 0 {
            0
        } else {
            self.fanout[bucket - 1] as usize
        };
        let hi = self.fanout[bucket] as usize;
        let sub = &self.digests[lo..hi];
        let rel = sub.binary_search(digest).ok()?;
        Some(lo + rel)
    }

    /// Return the [`MidxRecord`] at dense `ordinal`, or `None` if out of bounds.
    pub(crate) fn record_at(&self, ordinal: usize) -> Option<MidxRecord> {
        let digest = *self.digests.get(ordinal)?;
        let row = self.rows.get(ordinal)?;
        Some(MidxRecord {
            digest,
            pack_id: row.pack_id,
            offset_or_size: row.offset_or_size,
            plain_size: row.plain_size,
            kind_hint: row.kind_hint,
            flags: row.flags,
        })
    }

    /// Look up `digest` and return its [`MidxRecord`], or `None`.
    pub(crate) fn lookup(&self, digest: &[u8; DIGEST_SIZE]) -> Option<MidxRecord> {
        let pos = self.ordinal(digest)?;
        self.record_at(pos)
    }

    /// Iterate over all [`MidxRecord`] entries in sorted digest order.
    pub(crate) fn iter(&self) -> impl Iterator<Item = MidxRecord> + '_ {
        (0..self.digests.len()).filter_map(|i| self.record_at(i))
    }
}

/// Build a deterministic `SRMIDX\x00\x01` binary file.
pub(crate) fn build_midx<S: AsRef<str>>(
    pack_names: &[S],
    records: &[MidxRecord],
    algorithm: Algorithm,
) -> Result<Vec<u8>> {
    let pack_count = u16::try_from(pack_names.len()).map_err(|_| {
        StoreError::format(
            FormatErrorKind::OutOfRange,
            "midx pack_names exceeds 65535 entries",
        )
    })?;
    let entry_count = try_u32_count(records.len(), "midx records")?;
    for name in pack_names {
        let s = name.as_ref();
        if s.is_empty() || u16::try_from(s.len()).is_err() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "midx pack names must be non-empty UTF-8 strings <= 65535 bytes",
            ));
        }
    }

    let max_pack_id = u32::from(pack_count);
    let mut ordered = records.to_vec();
    ordered.sort_by_key(|r| r.digest);

    let mut fanout = [0u32; FANOUT_SIZE];
    let mut prev: Option<[u8; DIGEST_SIZE]> = None;
    for rec in &ordered {
        if rec.pack_id > max_pack_id {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("midx record references unknown pack_id {}", rec.pack_id),
            ));
        }
        if prev == Some(rec.digest) {
            return Err(StoreError::format(
                FormatErrorKind::DuplicateEntry,
                "midx records contain duplicate digest",
            ));
        }
        prev = Some(rec.digest);
        fanout[rec.digest[0] as usize] += 1;
    }
    let mut running = 0u32;
    for slot in &mut fanout {
        running += *slot;
        *slot = running;
    }

    let names_bytes: usize = pack_names.iter().map(|n| 2 + n.as_ref().len()).sum();
    let total_len = MIDX_HEADER_SIZE
        + names_bytes
        + FANOUT_BYTES
        + ordered.len() * (DIGEST_SIZE + MIDX_ROW_SIZE)
        + DIGEST_SIZE;
    let mut buf = Vec::with_capacity(total_len);
    buf.extend_from_slice(MAGIC_MIDX);
    buf.extend_from_slice(&0u16.to_be_bytes());
    buf.extend_from_slice(&pack_count.to_be_bytes());
    buf.extend_from_slice(&entry_count.to_be_bytes());
    for name in pack_names {
        let raw = name.as_ref().as_bytes();
        buf.extend_from_slice(&(raw.len() as u16).to_be_bytes());
        buf.extend_from_slice(raw);
    }
    for &f in &fanout {
        buf.extend_from_slice(&f.to_be_bytes());
    }
    for rec in &ordered {
        buf.extend_from_slice(&rec.digest);
    }
    for rec in &ordered {
        buf.extend_from_slice(&rec.pack_id.to_be_bytes());
        buf.extend_from_slice(&rec.offset_or_size.to_be_bytes());
        buf.extend_from_slice(&rec.plain_size.to_be_bytes());
        buf.push(rec.kind_hint);
        buf.push(rec.flags);
        buf.extend_from_slice(&0u16.to_be_bytes());
    }
    let trailer = compute_digest_bytes(&buf, algorithm)?;
    buf.extend_from_slice(&trailer);
    Ok(buf)
}

/// Decode and verify an `SRMIDX\x00\x01` binary file.
pub(crate) fn decode_midx(data: &[u8], algorithm: Algorithm) -> Result<MultiPackIndex> {
    if data.len() < MIDX_HEADER_SIZE + DIGEST_SIZE {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            "midx file is truncated",
        ));
    }
    let (body, _) = verify_binary_trailer(data, algorithm, "midx")?;
    if &body[..8] != MAGIC_MIDX {
        return Err(StoreError::format(
            FormatErrorKind::BadMagic,
            "midx magic must be b\"SRMIDX\\x00\\x01\"",
        ));
    }
    let flags = u16::from_be_bytes([body[8], body[9]]);
    let pack_count = u16::from_be_bytes([body[10], body[11]]) as usize;
    let entry_count = u32::from_be_bytes([body[12], body[13], body[14], body[15]]) as usize;
    if flags != 0 {
        return Err(StoreError::format(
            FormatErrorKind::UnsupportedFlags,
            format!("midx has unsupported flags {flags:#x}"),
        ));
    }

    let mut cursor = MIDX_HEADER_SIZE;
    let mut pack_names = Vec::with_capacity(pack_count);
    for _ in 0..pack_count {
        if cursor + 2 > body.len() {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                "midx pack name length is truncated",
            ));
        }
        let name_len = u16::from_be_bytes([body[cursor], body[cursor + 1]]) as usize;
        cursor += 2;
        if name_len == 0 || cursor + name_len > body.len() {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                "midx pack name is empty or truncated",
            ));
        }
        let s = std::str::from_utf8(&body[cursor..cursor + name_len]).map_err(|err| {
            StoreError::format(
                FormatErrorKind::InvalidUtf8,
                format!("midx pack name is invalid UTF-8: {err}"),
            )
        })?;
        pack_names.push(s.to_owned());
        cursor += name_len;
    }

    if cursor + FANOUT_BYTES > body.len() {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            "midx fanout table is truncated",
        ));
    }
    let mut fanout = [0u32; FANOUT_SIZE];
    let mut prev_f = 0u32;
    for (i, slot) in fanout.iter_mut().enumerate() {
        let off = cursor + i * 4;
        let v = u32::from_be_bytes([body[off], body[off + 1], body[off + 2], body[off + 3]]);
        if v < prev_f {
            return Err(StoreError::format(
                FormatErrorKind::UnsortedEntries,
                "midx fanout table is not monotonic",
            ));
        }
        prev_f = v;
        *slot = v;
    }
    cursor += FANOUT_BYTES;
    if fanout[FANOUT_SIZE - 1] as usize != entry_count {
        return Err(StoreError::format(
            FormatErrorKind::SizeMismatch,
            "midx fanout final entry does not match entry count",
        ));
    }

    let digests_off = cursor;
    let Some(rows_off) = entry_count
        .checked_mul(DIGEST_SIZE)
        .and_then(|n| digests_off.checked_add(n))
        .filter(|&ro| {
            entry_count
                .checked_mul(MIDX_ROW_SIZE)
                .and_then(|n| ro.checked_add(n))
                == Some(body.len())
        })
    else {
        return Err(StoreError::format(
            FormatErrorKind::SizeMismatch,
            "midx body length does not match entry count",
        ));
    };

    let mut digests = Vec::with_capacity(entry_count);
    let mut prev_d: Option<[u8; DIGEST_SIZE]> = None;
    for i in 0..entry_count {
        let mut d = [0u8; DIGEST_SIZE];
        d.copy_from_slice(
            &body[digests_off + i * DIGEST_SIZE..digests_off + (i + 1) * DIGEST_SIZE],
        );
        if let Some(p) = prev_d
            && d <= p
        {
            return Err(StoreError::format(
                FormatErrorKind::UnsortedEntries,
                "midx digests must be strictly sorted and unique",
            ));
        }
        prev_d = Some(d);
        digests.push(d);
    }

    let mut rows = Vec::with_capacity(entry_count);
    for i in 0..entry_count {
        let r = &body[rows_off + i * MIDX_ROW_SIZE..rows_off + (i + 1) * MIDX_ROW_SIZE];
        let pack_id = u32::from_be_bytes([r[0], r[1], r[2], r[3]]);
        let offset_or_size = u64::from_be_bytes([r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[11]]);
        let plain_size =
            u64::from_be_bytes([r[12], r[13], r[14], r[15], r[16], r[17], r[18], r[19]]);
        let kind_hint = r[20];
        let row_flags = r[21];
        let reserved = u16::from_be_bytes([r[22], r[23]]);
        if (pack_id as usize) > pack_count || row_flags != 0 || reserved != 0 {
            return Err(StoreError::format(
                FormatErrorKind::UnsupportedFlags,
                "midx row contains invalid pack_id or reserved flags",
            ));
        }
        if pack_id == LOOSE_PACK_ID && offset_or_size != plain_size {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "loose midx row must have offset_or_size == plain_size",
            ));
        }
        rows.push(MidxRow {
            pack_id,
            offset_or_size,
            plain_size,
            kind_hint,
            flags: row_flags,
        });
    }

    Ok(MultiPackIndex {
        pack_names,
        fanout,
        digests,
        rows,
    })
}

/// Encode one fixed 45-byte CRC32C record (`digest || size:u64_be || kind_hint:u8 || crc32c:u32_be`)
/// for `index/verified.log`.
#[cfg(any(feature = "fs", kani))]
#[inline]
pub(crate) const fn encode_verified_log_entry(
    digest: &[u8; DIGEST_SIZE],
    size: u64,
    kind_hint: u8,
) -> [u8; VLOG_RECORD_SIZE] {
    let mut out = [0u8; VLOG_RECORD_SIZE];
    let mut i = 0usize;
    while i < DIGEST_SIZE {
        out[i] = digest[i];
        i += 1;
    }
    let sz = size.to_be_bytes();
    let mut j = 0usize;
    while j < 8 {
        out[32 + j] = sz[j];
        j += 1;
    }
    out[40] = kind_hint;
    // Compute CRC32C over the 41-byte prefix.
    let mut prefix = [0u8; 41];
    let mut k = 0usize;
    while k < 41 {
        prefix[k] = out[k];
        k += 1;
    }
    let crc = crc32c(&prefix).to_be_bytes();
    out[41] = crc[0];
    out[42] = crc[1];
    out[43] = crc[2];
    out[44] = crc[3];
    out
}

/// Decode a single 45-byte `verified.log` record, returning `None` if its CRC32C
/// checksum does not match.
#[inline]
pub(crate) const fn decode_verified_log_record(
    record: &[u8; VLOG_RECORD_SIZE],
) -> Option<([u8; DIGEST_SIZE], u64, u8)> {
    let mut prefix = [0u8; 41];
    let mut i = 0usize;
    while i < 41 {
        prefix[i] = record[i];
        i += 1;
    }
    let expected_crc = u32::from_be_bytes([record[41], record[42], record[43], record[44]]);
    if crc32c(&prefix) != expected_crc {
        return None;
    }
    let mut digest = [0u8; DIGEST_SIZE];
    let mut j = 0usize;
    while j < DIGEST_SIZE {
        digest[j] = record[j];
        j += 1;
    }
    let size = u64::from_be_bytes([
        record[32], record[33], record[34], record[35], record[36], record[37], record[38],
        record[39],
    ]);
    Some((digest, size, record[40]))
}

/// Decode all valid leading 45-byte records from `index/verified.log`, stopping cleanly
/// at any torn tail or corrupted record.
pub(crate) fn decode_verified_log(data: &[u8]) -> Vec<([u8; DIGEST_SIZE], u64, u8)> {
    let mut records = Vec::with_capacity(data.len() / VLOG_RECORD_SIZE);
    let mut offset = 0usize;
    while offset + VLOG_RECORD_SIZE <= data.len() {
        let mut rec = [0u8; VLOG_RECORD_SIZE];
        rec.copy_from_slice(&data[offset..offset + VLOG_RECORD_SIZE]);
        let Some(parsed) = decode_verified_log_record(&rec) else {
            break;
        };
        records.push(parsed);
        offset += VLOG_RECORD_SIZE;
    }
    records
}
