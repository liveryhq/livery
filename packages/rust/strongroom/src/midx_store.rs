//! Incremental `index/midx` + L0 `index/midx.log` merger, streaming binary fold, and
//! zero-`mmap` [`RandomAccess`] reader caching only the 16-byte header, pack filename
//! table, and 1,024-byte fanout in RAM (`spec/midx.md`).

use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet, HashMap};
#[cfg(feature = "fs")]
use std::fs::File;
#[cfg(feature = "fs")]
use std::path::Path;
use std::sync::Arc;

#[cfg(feature = "fs")]
use livery_os::{OsError, open_readonly_shared, read_exact_at as os_read_exact_at};

use crate::digest::{Algorithm, DIGEST_SIZE, compute_digest_bytes, crc32c};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::midx::{
    LOOSE_PACK_ID, MAGIC_MIDX, MIDX_HEADER_SIZE, MIDX_ROW_SIZE, MIN_PACK_NAME_BYTES, MidxRecord,
};
#[cfg(all(test, feature = "fs"))]
use crate::midx::{MultiPackIndex, build_midx, decode_midx};
use crate::pack::{
    FANOUT_BYTES, FANOUT_SIZE, IdxEntry, build_fanout_from_first_bytes, fanout_bucket_bounds,
    try_u32_count,
};
#[cfg(feature = "fs")]
use crate::tier::LocalTier;
use crate::tier::Tier;

/// Maximum number of L0 entries accumulated in `index/midx.log` before folding into
/// `index/midx`.
pub(crate) const MIDX_LOG_FOLD_THRESHOLD: usize = 1024;

const MIDX_LOG_TAG_LOOSE: u8 = 0;
const MIDX_LOG_TAG_PACK: u8 = 1;
const STREAM_CHUNK_ENTRIES: u32 = 2048;

/// Zero-`mmap` random-offset reader backed by an open OS [`File`] (`pread` / `seek_read`)
/// when `LocalTier` (`fs`) is active, or by [`Tier::get_range`] on non-`fs` tiers
/// (`MemoryTier`, `HttpTier`, WASM Workers).
pub(crate) enum RandomAccess {
    #[cfg(feature = "fs")]
    File { file: File, len: u64 },
    Tier {
        tier: Arc<dyn Tier>,
        key: String,
        len: u64,
    },
}

impl RandomAccess {
    /// Open `path` directly as a shared read-only [`File`] (`#[cfg(feature = "fs")]`).
    #[cfg(feature = "fs")]
    pub(crate) fn open_path(path: &Path) -> Result<Self> {
        let file = open_readonly_shared(path).map_err(|err| match err {
            OsError::Io { ref source, .. } if source.kind() == std::io::ErrorKind::NotFound => {
                StoreError::MissingObject {
                    message: format!("file {} is absent", path.display()),
                }
            }
            other => StoreError::from(other),
        })?;
        let len = crate::tier::io_at(file.metadata(), "metadata", path)?.len();
        Ok(Self::File { file, len })
    }

    /// Open `key` from `local` (when `Some`) or `tier`.
    pub(crate) fn open_tier(
        tier: &Arc<dyn Tier>,
        #[cfg(feature = "fs")] local: Option<&LocalTier>,
        key: &str,
    ) -> Result<Self> {
        #[cfg(feature = "fs")]
        if let Some(lt) = local {
            let mut p = lt.root().to_path_buf();
            for seg in key.split('/') {
                p.push(seg);
            }
            return Self::open_path(&p);
        }
        let meta = tier.head(key, None)?;
        Ok(Self::Tier {
            tier: Arc::clone(tier),
            key: key.to_owned(),
            len: meta.size(),
        })
    }

    #[inline]
    pub(crate) const fn len(&self) -> u64 {
        match self {
            #[cfg(feature = "fs")]
            Self::File { len, .. } => *len,
            Self::Tier { len, .. } => *len,
        }
    }

    pub(crate) fn read_exact_at(&self, offset: u64, buf: &mut [u8]) -> Result<()> {
        if buf.is_empty() {
            return Ok(());
        }
        match self {
            #[cfg(feature = "fs")]
            Self::File { file, .. } => {
                os_read_exact_at(file, offset, buf).map_err(|err| match err {
                    OsError::ShortRead {
                        offset: off,
                        expected,
                        actual,
                    } => StoreError::Integrity {
                        message: format!("short read at offset {off}: {actual} != {expected}"),
                    },
                    other => StoreError::from(other),
                })
            }
            Self::Tier { tier, key, .. } => {
                let bytes = tier.get_range(key, offset, buf.len() as u64, None)?;
                if bytes.len() != buf.len() {
                    return Err(StoreError::Integrity {
                        message: format!(
                            "short tier range read for {key:?} at {offset}: {} != {}",
                            bytes.len(),
                            buf.len()
                        ),
                    });
                }
                buf.copy_from_slice(&bytes);
                Ok(())
            }
        }
    }

    /// Stream `0..(self.len() - DIGEST_SIZE)` in 64 KiB windows and verify the trailing
    /// 32-byte digest matches `algorithm`.
    pub(crate) fn verify_trailer(&self, algorithm: Algorithm, where_ctx: &str) -> Result<()> {
        let total = self.len();
        if total < DIGEST_SIZE as u64 {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                format!("{where_ctx} is shorter than 32-byte trailer"),
            ));
        }
        let body_len = total - (DIGEST_SIZE as u64);
        let mut trailer = [0u8; DIGEST_SIZE];
        self.read_exact_at(body_len, &mut trailer)?;

        let computed = match algorithm {
            Algorithm::Sha256 => {
                use sha2::{Digest as _, Sha256};
                let mut h = Sha256::new();
                let mut chunk = [0u8; 65_536];
                let mut pos = 0u64;
                while pos < body_len {
                    let step = usize::try_from((body_len - pos).min(chunk.len() as u64))
                        .expect("chunk fits usize");
                    self.read_exact_at(pos, &mut chunk[..step])?;
                    h.update(&chunk[..step]);
                    pos += step as u64;
                }
                let out: [u8; DIGEST_SIZE] = h.finalize().into();
                out
            }
            Algorithm::Blake3 => {
                #[cfg(feature = "blake3")]
                {
                    let mut h = blake3::Hasher::new();
                    let mut chunk = [0u8; 65_536];
                    let mut pos = 0u64;
                    while pos < body_len {
                        let step = usize::try_from((body_len - pos).min(chunk.len() as u64))
                            .expect("chunk fits usize");
                        self.read_exact_at(pos, &mut chunk[..step])?;
                        h.update(&chunk[..step]);
                        pos += step as u64;
                    }
                    *h.finalize().as_bytes()
                }
                #[cfg(not(feature = "blake3"))]
                {
                    return Err(StoreError::format(
                        FormatErrorKind::UnknownAlgorithm,
                        "blake3 support is disabled in this build",
                    ));
                }
            }
        };

        if computed != trailer {
            return Err(StoreError::format(
                FormatErrorKind::TrailerMismatch,
                format!("{where_ctx} trailer digest mismatch"),
            ));
        }
        Ok(())
    }
}

/// Newly sealed pack metadata passed into incremental `midx` updates.
#[derive(Clone, Debug)]
pub(crate) struct NewSealedPack {
    pub(crate) pack_name: String,
    /// `(idx_entry, kind_hint)` rows belonging to `pack_name`.
    pub(crate) entries: Vec<(IdxEntry, u8)>,
}

/// In-memory representation of the bounded L0 `index/midx.log` + `index/verified.log`
/// delta overlay (`<= MIDX_LOG_FOLD_THRESHOLD` entries).
#[derive(Clone, Debug, Default)]
pub(crate) struct MidxOverlay {
    /// Map from digest to `(MidxRecord_with_pack_id_0_or_1, Option<pack_name>)`.
    pub(crate) entries: HashMap<[u8; DIGEST_SIZE], (MidxRecord, Option<String>)>,
}

impl MidxOverlay {
    #[inline]
    pub(crate) fn len(&self) -> usize {
        self.entries.len()
    }

    #[inline]
    pub(crate) fn lookup(
        &self,
        digest: &[u8; DIGEST_SIZE],
    ) -> Option<(MidxRecord, Option<String>)> {
        self.entries.get(digest).cloned()
    }

    pub(crate) fn insert_loose(&mut self, digest: [u8; DIGEST_SIZE], size: u64, kind_hint: u8) {
        if let Some((existing, _)) = self.entries.get(&digest)
            && existing.pack_id() != LOOSE_PACK_ID
        {
            return;
        }
        self.entries
            .insert(digest, (MidxRecord::loose(digest, size, kind_hint), None));
    }

    pub(crate) fn insert_pack(&mut self, pack: &NewSealedPack) {
        for &(ref row, kind_hint) in &pack.entries {
            let rec = MidxRecord::new(row.digest, 1, row.offset, row.plain_size, kind_hint, 0)
                .expect("valid packed midx record");
            self.entries
                .insert(row.digest, (rec, Some(pack.pack_name.clone())));
        }
    }
}

/// Encode a batch of newly sealed packs and loose entries as CRC32C-framed records for
/// `index/midx.log`.
pub(crate) fn encode_midx_log_delta(
    new_packs: &[NewSealedPack],
    loose_entries: &[([u8; DIGEST_SIZE], u64, u8)],
) -> Vec<u8> {
    let mut out = Vec::new();
    for pack in new_packs {
        let name_bytes = pack.pack_name.as_bytes();
        let Ok(name_len) = u16::try_from(name_bytes.len()) else {
            continue;
        };
        let count = u32::try_from(pack.entries.len()).expect("midx.log pack entry count fits u32");
        let rec_start = out.len();
        out.push(MIDX_LOG_TAG_PACK);
        out.extend_from_slice(&name_len.to_be_bytes());
        out.extend_from_slice(name_bytes);
        out.extend_from_slice(&count.to_be_bytes());
        for &(ref row, kh) in &pack.entries {
            out.extend_from_slice(&row.digest);
            out.extend_from_slice(&row.offset.to_be_bytes());
            out.extend_from_slice(&row.plain_size.to_be_bytes());
            out.push(kh);
        }
        let crc = crc32c(&out[rec_start..]);
        out.extend_from_slice(&crc.to_be_bytes());
    }
    for &(digest, size, kh) in loose_entries {
        let rec_start = out.len();
        out.push(MIDX_LOG_TAG_LOOSE);
        out.extend_from_slice(&digest);
        out.extend_from_slice(&size.to_be_bytes());
        out.push(kh);
        let crc = crc32c(&out[rec_start..]);
        out.extend_from_slice(&crc.to_be_bytes());
    }
    out
}

pub(crate) type LooseLogEntry = ([u8; DIGEST_SIZE], u64, u8);

/// Decode all valid CRC32C-framed records from `index/midx.log`, stopping cleanly at any
/// torn tail record.
pub(crate) fn decode_midx_log(data: &[u8]) -> (Vec<NewSealedPack>, Vec<LooseLogEntry>) {
    let (packs, loose, _) = decode_midx_log_prefix(data);
    (packs, loose)
}

/// Byte length of the valid records at the start of `index/midx.log`. Anything after it is
/// a record whose writer stopped part way.
pub(crate) fn midx_log_valid_len(data: &[u8]) -> usize {
    decode_midx_log_prefix(data).2
}

fn decode_midx_log_prefix(data: &[u8]) -> (Vec<NewSealedPack>, Vec<LooseLogEntry>, usize) {
    let mut packs = Vec::new();
    let mut loose = Vec::new();
    let mut pos = 0usize;
    while pos < data.len() {
        let rec_start = pos;
        match data[pos] {
            MIDX_LOG_TAG_LOOSE => {
                if pos + 46 > data.len() {
                    break;
                }
                let payload_end = pos + 42;
                let exp_crc = u32::from_be_bytes([
                    data[payload_end],
                    data[payload_end + 1],
                    data[payload_end + 2],
                    data[payload_end + 3],
                ]);
                if crc32c(&data[rec_start..payload_end]) != exp_crc {
                    break;
                }
                let mut d = [0u8; DIGEST_SIZE];
                d.copy_from_slice(&data[pos + 1..pos + 33]);
                let sz = u64::from_be_bytes([
                    data[pos + 33],
                    data[pos + 34],
                    data[pos + 35],
                    data[pos + 36],
                    data[pos + 37],
                    data[pos + 38],
                    data[pos + 39],
                    data[pos + 40],
                ]);
                let kh = data[pos + 41];
                loose.push((d, sz, kh));
                pos = payload_end + 4;
            }
            MIDX_LOG_TAG_PACK => {
                if pos + 3 > data.len() {
                    break;
                }
                let name_len = u16::from_be_bytes([data[pos + 1], data[pos + 2]]) as usize;
                let count_off = pos + 3 + name_len;
                if name_len == 0 || count_off + 4 > data.len() {
                    break;
                }
                let Ok(pack_name) = std::str::from_utf8(&data[pos + 3..count_off]) else {
                    break;
                };
                let count = u32::from_be_bytes([
                    data[count_off],
                    data[count_off + 1],
                    data[count_off + 2],
                    data[count_off + 3],
                ]) as usize;
                let entries_off = count_off + 4;
                let Some(payload_end) = count
                    .checked_mul(49)
                    .and_then(|n| entries_off.checked_add(n))
                    .filter(|&end| end + 4 <= data.len())
                else {
                    break;
                };
                let exp_crc = u32::from_be_bytes([
                    data[payload_end],
                    data[payload_end + 1],
                    data[payload_end + 2],
                    data[payload_end + 3],
                ]);
                if crc32c(&data[rec_start..payload_end]) != exp_crc {
                    break;
                }
                let mut entries = Vec::with_capacity(count);
                for i in 0..count {
                    let e_off = entries_off + i * 49;
                    let mut d = [0u8; DIGEST_SIZE];
                    d.copy_from_slice(&data[e_off..e_off + 32]);
                    let offset = u64::from_be_bytes([
                        data[e_off + 32],
                        data[e_off + 33],
                        data[e_off + 34],
                        data[e_off + 35],
                        data[e_off + 36],
                        data[e_off + 37],
                        data[e_off + 38],
                        data[e_off + 39],
                    ]);
                    let plain_size = u64::from_be_bytes([
                        data[e_off + 40],
                        data[e_off + 41],
                        data[e_off + 42],
                        data[e_off + 43],
                        data[e_off + 44],
                        data[e_off + 45],
                        data[e_off + 46],
                        data[e_off + 47],
                    ]);
                    let kh = data[e_off + 48];
                    entries.push((
                        IdxEntry {
                            digest: d,
                            offset,
                            plain_size,
                            crc32c: 0,
                            encoding: crate::compression::Encoding::Plain,
                            flags: 0,
                        },
                        kh,
                    ));
                }
                packs.push(NewSealedPack {
                    pack_name: pack_name.to_owned(),
                    entries,
                });
                pos = payload_end + 4;
            }
            _ => break,
        }
    }
    (packs, loose, pos)
}

/// How many digests the last step of a search on disk reads at once.
const SEARCH_BLOCK_DIGESTS: usize = 64;

/// How much of the start of an index is read at once.
const HEAD_BLOCK_BYTES: u64 = 16 * 1024;

/// Reads the start of an index file in blocks. It has two small fields for each pack.
struct HeadReader<'a> {
    io: &'a RandomAccess,
    at: u64,
    block: Vec<u8>,
}

impl<'a> HeadReader<'a> {
    fn new(io: &'a RandomAccess) -> Self {
        Self {
            io,
            at: 0,
            block: Vec::new(),
        }
    }

    fn read_exact_at(&mut self, offset: u64, buf: &mut [u8]) -> Result<()> {
        let end = offset + buf.len() as u64;
        if offset < self.at || end > self.at + self.block.len() as u64 {
            let len = HEAD_BLOCK_BYTES
                .min(self.io.len().saturating_sub(offset))
                .max(buf.len() as u64);
            self.block.resize(len as usize, 0);
            self.io.read_exact_at(offset, &mut self.block)?;
            self.at = offset;
        }
        let from = (offset - self.at) as usize;
        buf.copy_from_slice(&self.block[from..from + buf.len()]);
        Ok(())
    }
}

/// Zero-`mmap` `index/midx` reader caching only header, pack table, and 256-entry fanout
/// (~1.5 KiB) in RAM (`spec/midx.md`).
pub(crate) struct MidxFileReader {
    io: RandomAccess,
    entry_count: u32,
    pack_names: Vec<String>,
    fanout: [u32; FANOUT_SIZE],
    digests_off: u64,
    rows_off: u64,
}

impl MidxFileReader {
    #[cfg(all(feature = "fs", test))]
    pub(crate) fn open(path: &Path) -> Result<Self> {
        Self::from_random_access(RandomAccess::open_path(path)?)
    }

    /// Open and parse `index/midx` over [`RandomAccess`] without reading Sections 4-5 into
    /// RAM.
    pub(crate) fn from_random_access(io: RandomAccess) -> Result<Self> {
        let file_len = io.len();
        let min_len = (MIDX_HEADER_SIZE + FANOUT_BYTES + DIGEST_SIZE) as u64;
        if file_len < min_len {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                "midx file is shorter than minimum header + fanout + trailer size",
            ));
        }

        let mut head = HeadReader::new(&io);
        let mut hdr = [0u8; MIDX_HEADER_SIZE];
        head.read_exact_at(0, &mut hdr)?;
        if &hdr[..8] != MAGIC_MIDX {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "midx magic must be b\"SRMIDX\\x00\\x01\"",
            ));
        }
        let pack_count = u32::from_be_bytes([hdr[8], hdr[9], hdr[10], hdr[11]]) as usize;
        let entry_count = u32::from_be_bytes([hdr[12], hdr[13], hdr[14], hdr[15]]);

        let body_len = file_len - (DIGEST_SIZE as u64);
        let mut cursor = MIDX_HEADER_SIZE as u64;
        let mut pack_names =
            Vec::with_capacity(pack_count.min(body_len as usize / MIN_PACK_NAME_BYTES));
        for _ in 0..pack_count {
            if cursor + 2 > body_len {
                return Err(StoreError::format(
                    FormatErrorKind::Truncated,
                    "midx pack filename table is truncated",
                ));
            }
            let mut nlen_buf = [0u8; 2];
            head.read_exact_at(cursor, &mut nlen_buf)?;
            let nlen = u16::from_be_bytes(nlen_buf) as u64;
            cursor += 2;
            if nlen == 0 || cursor + nlen > body_len {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    "midx pack filename entry is empty or truncated",
                ));
            }
            let mut name_bytes = vec![0u8; nlen as usize];
            head.read_exact_at(cursor, &mut name_bytes)?;
            cursor += nlen;
            let name = String::from_utf8(name_bytes).map_err(|err| {
                StoreError::format(
                    FormatErrorKind::InvalidUtf8,
                    format!("midx pack filename is not UTF-8: {err}"),
                )
            })?;
            pack_names.push(name);
        }

        if cursor + (FANOUT_BYTES as u64) > body_len {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                "midx fanout table is truncated",
            ));
        }
        let mut raw_fanout = [0u8; FANOUT_BYTES];
        head.read_exact_at(cursor, &mut raw_fanout)?;
        cursor += FANOUT_BYTES as u64;

        let mut fanout = [0u32; FANOUT_SIZE];
        let mut prev = 0u32;
        for (i, slot) in fanout.iter_mut().enumerate() {
            let off = i * 4;
            let v = u32::from_be_bytes([
                raw_fanout[off],
                raw_fanout[off + 1],
                raw_fanout[off + 2],
                raw_fanout[off + 3],
            ]);
            if v < prev {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "midx fanout table is not monotonic",
                ));
            }
            prev = v;
            *slot = v;
        }
        if fanout[FANOUT_SIZE - 1] != entry_count {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "midx fanout final entry does not match entry_count",
            ));
        }

        let digests_off = cursor;
        let digests_bytes = u64::from(entry_count) * (DIGEST_SIZE as u64);
        let rows_bytes = u64::from(entry_count) * (MIDX_ROW_SIZE as u64);
        let rows_off = digests_off.saturating_add(digests_bytes);
        if rows_off.saturating_add(rows_bytes) != body_len {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "midx body length does not match entry_count",
            ));
        }

        Ok(Self {
            io,
            entry_count,
            pack_names,
            fanout,
            digests_off,
            rows_off,
        })
    }

    #[inline]
    pub(crate) const fn entry_count(&self) -> u32 {
        self.entry_count
    }

    #[inline]
    pub(crate) fn pack_names(&self) -> &[String] {
        &self.pack_names
    }

    pub(crate) fn verify_trailer(&self, algorithm: Algorithm) -> Result<()> {
        self.io.verify_trailer(algorithm, "midx")
    }

    /// Binary-search Section 4 within `digest[0]`'s fanout bucket via `read_exact_at`.
    ///
    /// The last steps search one block in memory, because each read is a system call.
    pub(crate) fn ordinal(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Option<u32>> {
        let (lo_usize, hi_usize) = fanout_bucket_bounds(&self.fanout, digest[0]);
        let mut lo = lo_usize as u32;
        let mut hi = hi_usize as u32;
        let mut d_buf = [0u8; DIGEST_SIZE];
        while hi - lo > SEARCH_BLOCK_DIGESTS as u32 {
            let mid = lo + (hi - lo) / 2;
            let off = self.digests_off + u64::from(mid) * (DIGEST_SIZE as u64);
            self.io.read_exact_at(off, &mut d_buf)?;
            match d_buf.cmp(digest) {
                Ordering::Less => lo = mid + 1,
                Ordering::Greater => hi = mid,
                Ordering::Equal => return Ok(Some(mid)),
            }
        }
        let mut block = [[0u8; DIGEST_SIZE]; SEARCH_BLOCK_DIGESTS];
        let block = &mut block[..(hi - lo) as usize];
        let off = self.digests_off + u64::from(lo) * (DIGEST_SIZE as u64);
        self.io.read_exact_at(off, block.as_flattened_mut())?;
        Ok(block.binary_search(digest).ok().map(|at| lo + at as u32))
    }

    pub(crate) fn read_record_at(&self, pos: u32, digest: [u8; DIGEST_SIZE]) -> Result<MidxRecord> {
        let row_off = self.rows_off + u64::from(pos) * (MIDX_ROW_SIZE as u64);
        let mut r = [0u8; MIDX_ROW_SIZE];
        self.io.read_exact_at(row_off, &mut r)?;
        decode_raw_midx_row(digest, &r, self.pack_names.len())
    }

    /// Look up `digest` via `read_exact_at` without loading the full `midx` into memory.
    pub(crate) fn lookup(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Option<MidxRecord>> {
        let Some(pos) = self.ordinal(digest)? else {
            return Ok(None);
        };
        self.read_record_at(pos, *digest).map(Some)
    }
}

fn decode_raw_midx_row(
    digest: [u8; DIGEST_SIZE],
    r: &[u8; MIDX_ROW_SIZE],
    pack_count: usize,
) -> Result<MidxRecord> {
    let pack_id = u32::from_be_bytes([r[0], r[1], r[2], r[3]]);
    let offset_or_size = u64::from_be_bytes([r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[11]]);
    let plain_size = u64::from_be_bytes([r[12], r[13], r[14], r[15], r[16], r[17], r[18], r[19]]);
    let kind_hint = r[20];
    let row_flags = r[21];
    let row_res = u16::from_be_bytes([r[22], r[23]]);
    if row_flags != 0 || row_res != 0 {
        return Err(StoreError::format(
            FormatErrorKind::UnsupportedFlags,
            "midx row contains non-zero flags or reserved bytes",
        ));
    }
    if pack_id as usize > pack_count {
        return Err(StoreError::format(
            FormatErrorKind::OutOfRange,
            "midx row pack_id exceeds pack_count",
        ));
    }
    MidxRecord::new(digest, pack_id, offset_or_size, plain_size, kind_hint, 0)
}

fn encode_raw_midx_row(rec: &MidxRecord, out: &mut Vec<u8>) {
    out.extend_from_slice(&rec.pack_id().to_be_bytes());
    out.extend_from_slice(&rec.offset_or_size().to_be_bytes());
    out.extend_from_slice(&rec.plain_size().to_be_bytes());
    out.push(rec.kind_hint());
    out.push(0);
    out.extend_from_slice(&0u16.to_be_bytes());
}

struct MidxBaseCursor<'a> {
    reader: &'a MidxFileReader,
    next_idx: u32,
    buf_start: u32,
    buf_len: u32,
    digests_buf: Vec<u8>,
    rows_buf: Vec<u8>,
}

impl<'a> MidxBaseCursor<'a> {
    fn new(reader: &'a MidxFileReader) -> Self {
        Self {
            reader,
            next_idx: 0,
            buf_start: 0,
            buf_len: 0,
            digests_buf: Vec::new(),
            rows_buf: Vec::new(),
        }
    }

    fn next_record(&mut self) -> Result<Option<MidxRecord>> {
        if self.next_idx >= self.reader.entry_count() {
            return Ok(None);
        }
        if self.next_idx >= self.buf_start + self.buf_len {
            let rem = self.reader.entry_count() - self.next_idx;
            let take = rem.min(STREAM_CHUNK_ENTRIES);
            let d_bytes = (take as usize) * DIGEST_SIZE;
            let r_bytes = (take as usize) * MIDX_ROW_SIZE;
            self.digests_buf.resize(d_bytes, 0);
            self.rows_buf.resize(r_bytes, 0);
            let d_off = self.reader.digests_off + u64::from(self.next_idx) * (DIGEST_SIZE as u64);
            let r_off = self.reader.rows_off + u64::from(self.next_idx) * (MIDX_ROW_SIZE as u64);
            self.reader.io.read_exact_at(d_off, &mut self.digests_buf)?;
            self.reader.io.read_exact_at(r_off, &mut self.rows_buf)?;
            self.buf_start = self.next_idx;
            self.buf_len = take;
        }
        let rel = (self.next_idx - self.buf_start) as usize;
        self.next_idx += 1;
        let mut digest = [0u8; DIGEST_SIZE];
        digest.copy_from_slice(&self.digests_buf[rel * DIGEST_SIZE..(rel + 1) * DIGEST_SIZE]);
        let mut r = [0u8; MIDX_ROW_SIZE];
        r.copy_from_slice(&self.rows_buf[rel * MIDX_ROW_SIZE..(rel + 1) * MIDX_ROW_SIZE]);
        let rec = decode_raw_midx_row(digest, &r, self.reader.pack_names().len())?;
        Ok(Some(rec))
    }
}

/// Stream-merge an existing [`MidxFileReader`] with newly sealed packs and verified loose
/// entries in `O(delta)` working structs without decoding all `N` base entries into a
/// `BTreeMap`.
pub(crate) fn fold_midx_streaming(
    base: &MidxFileReader,
    new_packs: &[NewSealedPack],
    vlog_entries: &[([u8; DIGEST_SIZE], u64, u8)],
    exclude_packs: &BTreeSet<String>,
    exclude_loose: &BTreeSet<[u8; DIGEST_SIZE]>,
    mut loose_exists: impl FnMut(&[u8; DIGEST_SIZE]) -> bool,
    algorithm: Algorithm,
) -> Result<Vec<u8>> {
    let mut pack_name_set: BTreeSet<String> = base
        .pack_names()
        .iter()
        .filter(|name| !exclude_packs.contains(*name))
        .cloned()
        .collect();
    for np in new_packs {
        if !exclude_packs.contains(&np.pack_name) {
            pack_name_set.insert(np.pack_name.clone());
        }
    }
    let pack_names: Vec<String> = pack_name_set.into_iter().collect();
    let pack_count = try_u32_count(pack_names.len(), "midx pack names")?;
    for name in &pack_names {
        if name.is_empty() || u16::try_from(name.len()).is_err() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "midx pack names must be non-empty UTF-8 strings <= 65535 bytes",
            ));
        }
    }
    let pack_id_by_name: BTreeMap<&str, u32> = pack_names
        .iter()
        .enumerate()
        .map(|(i, name)| (name.as_str(), (i + 1) as u32))
        .collect();
    let old_pack_remap: Vec<Option<u32>> = base
        .pack_names()
        .iter()
        .map(|old| pack_id_by_name.get(old.as_str()).copied())
        .collect();

    // Build sorted delta map only over `new_packs` + `vlog_entries`.
    let mut delta: BTreeMap<[u8; DIGEST_SIZE], MidxRecord> = BTreeMap::new();
    for np in new_packs {
        let Some(&pack_id) = pack_id_by_name.get(np.pack_name.as_str()) else {
            continue;
        };
        for &(ref row, kind_hint) in &np.entries {
            delta.insert(
                row.digest,
                MidxRecord::new(
                    row.digest,
                    pack_id,
                    row.offset,
                    row.plain_size,
                    kind_hint,
                    0,
                )?,
            );
        }
    }
    for &(digest, size, kind_hint) in vlog_entries {
        if exclude_loose.contains(&digest) {
            continue;
        }
        let delta_packed = delta
            .get(&digest)
            .is_some_and(|r| r.pack_id() != LOOSE_PACK_ID);
        if !delta_packed && loose_exists(&digest) {
            delta.insert(digest, MidxRecord::loose(digest, size, kind_hint));
        }
    }

    let est_count = (base.entry_count() as usize).saturating_add(delta.len());
    let mut digests_sec = Vec::with_capacity(est_count * DIGEST_SIZE);
    let mut rows_sec = Vec::with_capacity(est_count * MIDX_ROW_SIZE);
    let mut first_bytes = Vec::with_capacity(est_count);

    let mut base_cur = MidxBaseCursor::new(base);
    let mut delta_iter = delta.into_values().peekable();
    let mut cur_base: Option<MidxRecord> = None;
    let mut prev_emitted: Option<[u8; DIGEST_SIZE]> = None;

    loop {
        if cur_base.is_none() {
            while let Some(raw_b) = base_cur.next_record()? {
                if let Some(prev) = prev_emitted
                    && *raw_b.digest() <= prev
                {
                    return Err(StoreError::format(
                        FormatErrorKind::UnsortedEntries,
                        "base midx digests are not strictly sorted",
                    ));
                }
                if raw_b.pack_id() == LOOSE_PACK_ID {
                    if !exclude_loose.contains(raw_b.digest()) && loose_exists(raw_b.digest()) {
                        cur_base = Some(raw_b);
                        break;
                    }
                } else if let Some(new_pid) = old_pack_remap[(raw_b.pack_id() - 1) as usize] {
                    cur_base = Some(MidxRecord::new(
                        *raw_b.digest(),
                        new_pid,
                        raw_b.offset_or_size(),
                        raw_b.plain_size(),
                        raw_b.kind_hint(),
                        0,
                    )?);
                    break;
                }
            }
        }

        let chosen = match (cur_base, delta_iter.peek().copied()) {
            (Some(b), Some(d)) => match b.digest().cmp(d.digest()) {
                Ordering::Less => {
                    cur_base = None;
                    b
                }
                Ordering::Greater => delta_iter.next().expect("peeked delta"),
                Ordering::Equal => {
                    cur_base = None;
                    let d_rec = delta_iter.next().expect("peeked delta");
                    // Packed record takes precedence over loose record.
                    if d_rec.pack_id() != LOOSE_PACK_ID || b.pack_id() == LOOSE_PACK_ID {
                        d_rec
                    } else {
                        b
                    }
                }
            },
            (Some(b), None) => {
                cur_base = None;
                b
            }
            (None, Some(_)) => delta_iter.next().expect("peeked delta"),
            (None, None) => break,
        };

        prev_emitted = Some(*chosen.digest());
        first_bytes.push(chosen.digest()[0]);
        digests_sec.extend_from_slice(chosen.digest());
        encode_raw_midx_row(&chosen, &mut rows_sec);
    }

    let entry_count = try_u32_count(first_bytes.len(), "midx records")?;
    let fanout = build_fanout_from_first_bytes(first_bytes);
    let names_bytes: usize = pack_names.iter().map(|n| 2 + n.len()).sum();
    let total_len = MIDX_HEADER_SIZE
        + names_bytes
        + FANOUT_BYTES
        + digests_sec.len()
        + rows_sec.len()
        + DIGEST_SIZE;

    let mut out = Vec::with_capacity(total_len);
    out.extend_from_slice(MAGIC_MIDX);
    out.extend_from_slice(&pack_count.to_be_bytes());
    out.extend_from_slice(&entry_count.to_be_bytes());
    for name in &pack_names {
        let raw = name.as_bytes();
        out.extend_from_slice(&(raw.len() as u16).to_be_bytes());
        out.extend_from_slice(raw);
    }
    for &f in &fanout {
        out.extend_from_slice(&f.to_be_bytes());
    }
    out.extend_from_slice(&digests_sec);
    out.extend_from_slice(&rows_sec);
    let trailer = compute_digest_bytes(&out, algorithm)?;
    out.extend_from_slice(&trailer);
    Ok(out)
}

/// Incrementally merge an in-memory `MultiPackIndex` with `new_packs` and `vlog_entries`.
#[cfg(all(test, feature = "fs"))]
pub(crate) fn merge_midx_incremental(
    existing: &MultiPackIndex,
    new_packs: &[NewSealedPack],
    vlog_entries: &[([u8; DIGEST_SIZE], u64, u8)],
    exclude_packs: &BTreeSet<String>,
    exclude_loose: &BTreeSet<[u8; DIGEST_SIZE]>,
    mut loose_exists: impl FnMut(&[u8; DIGEST_SIZE]) -> bool,
    algorithm: Algorithm,
) -> Result<(Vec<u8>, MultiPackIndex)> {
    let mut pack_name_set: BTreeSet<String> = existing
        .pack_names()
        .iter()
        .filter(|name| !exclude_packs.contains(*name))
        .cloned()
        .collect();
    for np in new_packs {
        if !exclude_packs.contains(&np.pack_name) {
            pack_name_set.insert(np.pack_name.clone());
        }
    }
    let pack_names: Vec<String> = pack_name_set.into_iter().collect();
    let pack_id_by_name: BTreeMap<&str, u32> = pack_names
        .iter()
        .enumerate()
        .map(|(i, name)| (name.as_str(), (i + 1) as u32))
        .collect();

    let mut records_by_digest: BTreeMap<[u8; DIGEST_SIZE], MidxRecord> = BTreeMap::new();

    for rec in existing.iter() {
        if rec.pack_id() == LOOSE_PACK_ID {
            if !exclude_loose.contains(rec.digest()) && loose_exists(rec.digest()) {
                records_by_digest.insert(*rec.digest(), rec);
            }
        } else {
            let old_name = &existing.pack_names()[(rec.pack_id() - 1) as usize];
            if let Some(&new_pack_id) = pack_id_by_name.get(old_name.as_str()) {
                records_by_digest.insert(
                    *rec.digest(),
                    MidxRecord::new(
                        *rec.digest(),
                        new_pack_id,
                        rec.offset_or_size(),
                        rec.plain_size(),
                        rec.kind_hint(),
                        0,
                    )?,
                );
            }
        }
    }

    for np in new_packs {
        let Some(&pack_id) = pack_id_by_name.get(np.pack_name.as_str()) else {
            continue;
        };
        for (row, kind_hint) in &np.entries {
            records_by_digest.insert(
                row.digest,
                MidxRecord::new(
                    row.digest,
                    pack_id,
                    row.offset,
                    row.plain_size,
                    *kind_hint,
                    0,
                )?,
            );
        }
    }

    for &(digest, size, kind_hint) in vlog_entries {
        if exclude_loose.contains(&digest) {
            continue;
        }
        let already_packed = records_by_digest
            .get(&digest)
            .is_some_and(|r| r.pack_id() != LOOSE_PACK_ID);
        if !already_packed && loose_exists(&digest) {
            records_by_digest.insert(digest, MidxRecord::loose(digest, size, kind_hint));
        }
    }

    let records: Vec<MidxRecord> = records_by_digest.into_values().collect();
    let midx_bytes = build_midx(&pack_names, &records, algorithm)?;
    let decoded = decode_midx(&midx_bytes, algorithm)?;
    Ok((midx_bytes, decoded))
}
