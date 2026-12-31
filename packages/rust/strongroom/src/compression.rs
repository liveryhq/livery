//! Zstd frame compression, savings bypass, dictionary training, raw-prefix deltas,
//! bounded streaming decompression, pure-Rust `ruzstd` fallback, and SHA-256-keyed
//! compiled dictionary caching (`spec/compression.md`).

#[cfg(feature = "zstd")]
use std::collections::HashMap;
use std::fmt;
use std::io::Read;
#[cfg(feature = "zstd")]
use std::io::Write;
#[cfg(feature = "zstd")]
use std::sync::{Arc, Mutex, OnceLock};

#[cfg(all(feature = "zstd", not(test)))]
use ruzstd as _;
#[cfg(any(not(feature = "zstd"), test))]
use ruzstd::decoding::{BlockDecodingStrategy, Dictionary, FrameDecoder};
#[cfg(feature = "zstd")]
use sha2::{Digest as _, Sha256};

use crate::error::{FormatErrorKind, Result, StoreError};
use crate::policy::{DEFAULT_MIN_SAVINGS_PCT, DEFAULT_ZSTD_LEVEL};

/// Default per-entry uncompressed payload ceiling (`256 MiB` on native targets, `32 MiB`
/// on `wasm32`) enforced before and during pack decompression.
#[cfg(not(target_arch = "wasm32"))]
pub const DEFAULT_MAX_PACK_ENTRY_BYTES: u64 = 256 * 1024 * 1024;
/// Default per-entry uncompressed payload ceiling (`32 MiB` on `wasm32`).
#[cfg(target_arch = "wasm32")]
pub const DEFAULT_MAX_PACK_ENTRY_BYTES: u64 = 32 * 1024 * 1024;

/// Maximum zstd window size (`16 MiB`, `windowLog = 24`) permitted on `zstd-delta` frames.
pub const MAX_DELTA_WINDOW_BYTES: u64 = 1 << 24;
/// Maximum zstd window size (`64 MiB`, `windowLog = 26`) permitted on standalone/dict frames
/// in the pure-Rust decoder.
#[cfg(any(not(feature = "zstd"), test))]
const MAX_PURE_ZSTD_WINDOW_BYTES: u64 = 1 << 26;
/// Initial output buffer reservation ceiling (`64 KiB`) so untrusted headers never trigger
/// large upfront allocations before payload bytes stream out.
const INITIAL_DECODE_RESERVE_CAP: usize = 65_536;

/// Minimal valid 28-byte RFC 8878 formatted zstd dictionary header used to seed a
/// `ruzstd::decoding::Dictionary` before swapping in raw prefix bytes and repeat offsets
/// `[1, 4, 8]` for `Encoding::ZstdDelta` (`3`) decoding without `zstd-sys`.
#[cfg(any(not(feature = "zstd"), test))]
const RAW_DICT_SEED_HEADER: [u8; 28] = [
    0x37, 0xA4, 0x30, 0xEC, // RFC 8878 dictionary magic (0xEC30A437 LE)
    0x01, 0x00, 0x00, 0x00, // non-zero placeholder dict_id = 1
    0x80, 0x10, // direct 2-symbol Huffman weights [1, 1]
    0x10, 0x3F, // 2-symbol FSE table (acc_log = 5, probs = [16, 16])
    0x10, 0x3F, // 2-symbol FSE table (acc_log = 5, probs = [16, 16])
    0x10, 0x3F, // 2-symbol FSE table (acc_log = 5, probs = [16, 16])
    0x01, 0x00, 0x00, 0x00, // repeat offset 1
    0x04, 0x00, 0x00, 0x00, // repeat offset 4
    0x08, 0x00, 0x00, 0x00, // repeat offset 8
];

/// Pack entry payload encoding discriminant (`0..=3`).
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
#[repr(u8)]
pub enum Encoding {
    /// Uncompressed raw bytes (`0`).
    #[default]
    Plain = 0,
    /// Standalone zstd frame (`1`).
    Zstd = 1,
    /// Zstd frame compressed against a trained dictionary (`ref_digest`, `2`).
    ZstdDict = 2,
    /// Zstd frame compressed against a raw prefix base (`ref_digest`, `3`).
    ZstdDelta = 3,
}

impl Encoding {
    /// Convert a wire byte (`0..=3`) into an [`Encoding`], using `err_kind` on failure.
    pub(crate) fn from_u8_with_kind(raw: u8, err_kind: FormatErrorKind) -> Result<Self> {
        match raw {
            0 => Ok(Self::Plain),
            1 => Ok(Self::Zstd),
            2 => Ok(Self::ZstdDict),
            3 => Ok(Self::ZstdDelta),
            _ => Err(StoreError::format(
                err_kind,
                format!("unknown pack entry encoding {raw}"),
            )),
        }
    }

    /// Convert a wire byte (`0..=3`) into an [`Encoding`] (`unknown_encoding` on error).
    pub fn from_u8(raw: u8) -> Result<Self> {
        Self::from_u8_with_kind(raw, FormatErrorKind::UnknownEncoding)
    }

    /// Return the numeric wire discriminant (`0..=3`).
    #[inline]
    pub const fn to_u8(self) -> u8 {
        self as u8
    }

    /// Return `true` when this encoding requires a 32-byte `ref_digest` (`ZstdDict` or
    /// `ZstdDelta`).
    #[inline]
    pub const fn requires_ref(self) -> bool {
        matches!(self, Self::ZstdDict | Self::ZstdDelta)
    }

    /// Return the lowercase diagnostic name.
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Plain => "plain",
            Self::Zstd => "zstd",
            Self::ZstdDict => "zstd_dict",
            Self::ZstdDelta => "zstd_delta",
        }
    }
}

impl fmt::Display for Encoding {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[cfg(feature = "zstd")]
type DecDictMap = HashMap<[u8; 32], Arc<zstd::dict::DecoderDictionary<'static>>>;
#[cfg(feature = "zstd")]
type EncDictMap = HashMap<([u8; 32], i32), Arc<zstd::dict::EncoderDictionary<'static>>>;

#[cfg(feature = "zstd")]
static DEC_DICT_CACHE: OnceLock<Mutex<DecDictMap>> = OnceLock::new();
#[cfg(feature = "zstd")]
static ENC_DICT_CACHE: OnceLock<Mutex<EncDictMap>> = OnceLock::new();

#[cfg(feature = "zstd")]
fn sha256_key(bytes: &[u8]) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(bytes);
    h.finalize().into()
}

#[cfg(feature = "zstd")]
fn cached_decoder_dict(dict_bytes: &[u8]) -> Arc<zstd::dict::DecoderDictionary<'static>> {
    let key = sha256_key(dict_bytes);
    let mutex = DEC_DICT_CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Some(existing) = mutex.lock().expect("dec dict lock").get(&key) {
        return Arc::clone(existing);
    }
    let compiled = Arc::new(zstd::dict::DecoderDictionary::copy(dict_bytes));
    let mut guard = mutex.lock().expect("dec dict lock");
    Arc::clone(guard.entry(key).or_insert(compiled))
}

#[cfg(feature = "zstd")]
fn cached_encoder_dict(
    dict_bytes: &[u8],
    level: i32,
) -> Arc<zstd::dict::EncoderDictionary<'static>> {
    let key = (sha256_key(dict_bytes), level);
    let mutex = ENC_DICT_CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Some(existing) = mutex.lock().expect("enc dict lock").get(&key) {
        return Arc::clone(existing);
    }
    let compiled = Arc::new(zstd::dict::EncoderDictionary::copy(dict_bytes, level));
    let mut guard = mutex.lock().expect("enc dict lock");
    Arc::clone(guard.entry(key).or_insert(compiled))
}

/// Clear the process-wide compiled zstd dictionary caches.
pub fn clear_compression_caches() {
    #[cfg(feature = "zstd")]
    {
        if let Some(m) = DEC_DICT_CACHE.get() {
            m.lock().expect("dec dict lock").clear();
        }
        if let Some(m) = ENC_DICT_CACHE.get() {
            m.lock().expect("enc dict lock").clear();
        }
    }
}

fn compression_msg_err(msg: impl fmt::Display) -> StoreError {
    StoreError::format(
        FormatErrorKind::CompressionError,
        format!("zstd error: {msg}"),
    )
}

#[cfg(feature = "zstd")]
fn compression_code_err(code: usize) -> StoreError {
    compression_msg_err(zstd_safe::get_error_name(code))
}

fn size_limit_err(max_bytes: usize) -> StoreError {
    StoreError::format(
        FormatErrorKind::SizeMismatch,
        format!("decompressed zstd frame exceeds {max_bytes}-byte limit"),
    )
}

#[cfg(feature = "zstd")]
fn read_bounded_stream<R: Read>(mut reader: R, max_bytes: usize) -> Result<Vec<u8>> {
    let mut out = Vec::with_capacity(max_bytes.min(INITIAL_DECODE_RESERVE_CAP));
    let mut chunk = [0u8; 16_384];
    loop {
        let n = reader.read(&mut chunk).map_err(compression_msg_err)?;
        if n == 0 {
            break;
        }
        if out.len().saturating_add(n) > max_bytes {
            return Err(size_limit_err(max_bytes));
        }
        out.extend_from_slice(&chunk[..n]);
    }
    Ok(out)
}

/// Inspect the RFC 8878 zstd frame header in `data` and verify its declared window size
/// does not exceed `max_window_bytes` before allocating a `ruzstd` scratch buffer.
#[cfg(any(not(feature = "zstd"), test))]
pub(crate) fn check_zstd_frame_window(data: &[u8], max_window_bytes: u64) -> Result<()> {
    if data.len() < 5 {
        return Err(compression_msg_err("truncated zstd frame header"));
    }
    if data[..4] != [0x28, 0xB5, 0x2F, 0xFD] {
        return Err(compression_msg_err("invalid zstd frame magic"));
    }
    let fhd = data[4];
    if (fhd & 0x18) != 0 {
        return Err(compression_msg_err(
            "reserved zstd frame descriptor bit set",
        ));
    }
    let single_segment = (fhd & 0x20) != 0;
    let did_len = [0usize, 1, 2, 4][(fhd & 0x03) as usize];
    let fcs_code = fhd >> 6;
    let fcs_len = match (fcs_code, single_segment) {
        (0, false) => 0usize,
        (0, true) => 1usize,
        (1, _) => 2usize,
        (2, _) => 4usize,
        _ => 8usize,
    };
    let win_bytes = if !single_segment {
        let Some(&wd) = data.get(5) else {
            return Err(compression_msg_err("truncated zstd window descriptor"));
        };
        let window_log = 10 + u32::from(wd >> 3);
        let base = 1u64 << window_log;
        base + (base >> 3) * u64::from(wd & 0x07)
    } else {
        let fcs_off = 5 + did_len;
        let Some(fcs_slice) = data.get(fcs_off..fcs_off + fcs_len) else {
            return Err(compression_msg_err("truncated zstd frame content size"));
        };
        let mut fcs = 0u64;
        for (i, &b) in fcs_slice.iter().enumerate() {
            fcs |= u64::from(b) << (8 * i);
        }
        if fcs_len == 2 {
            fcs += 256;
        }
        fcs
    };
    if win_bytes > max_window_bytes {
        return Err(compression_msg_err(format!(
            "zstd window size {win_bytes} exceeds maximum {max_window_bytes}"
        )));
    }
    Ok(())
}

#[cfg(any(not(feature = "zstd"), test))]
fn run_pure_frame_decoder(
    mut dec: FrameDecoder,
    data: &[u8],
    force_raw_prefix: bool,
    max_window_bytes: u64,
    max_bytes: usize,
) -> Result<Vec<u8>> {
    let mut pos = 0usize;
    let mut out = Vec::with_capacity(max_bytes.min(INITIAL_DECODE_RESERVE_CAP));
    let mut chunk = [0u8; 16_384];
    if data.is_empty() {
        return Err(compression_msg_err("zstd frame is empty"));
    }
    while pos < data.len() {
        let slice = &data[pos..];
        check_zstd_frame_window(slice, max_window_bytes)?;
        let mut cursor = slice;
        dec.reset(&mut cursor).map_err(compression_msg_err)?;
        if force_raw_prefix {
            dec.force_dict(0).map_err(compression_msg_err)?;
        }
        while !dec.is_finished() {
            dec.decode_blocks(&mut cursor, BlockDecodingStrategy::UptoBlocks(1))
                .map_err(compression_msg_err)?;
            while dec.can_collect() > 0 {
                let n = dec.read(&mut chunk).map_err(compression_msg_err)?;
                if out.len().saturating_add(n) > max_bytes {
                    return Err(size_limit_err(max_bytes));
                }
                out.extend_from_slice(&chunk[..n]);
            }
        }
        pos += dec.bytes_read_from_source() as usize;
    }
    Ok(out)
}

#[cfg(any(not(feature = "zstd"), test))]
fn build_pure_raw_prefix_dict(prefix_bytes: &[u8]) -> Dictionary {
    let mut dict =
        Dictionary::decode_dict(&RAW_DICT_SEED_HEADER).expect("static RFC 8878 seed header");
    dict.id = 0;
    dict.offset_hist = [1, 4, 8];
    dict.dict_content = prefix_bytes.to_vec();
    dict
}

/// Pure-Rust `ruzstd` standalone frame decoder bounded to `max_bytes`.
#[cfg(any(not(feature = "zstd"), test))]
pub(crate) fn decompress_zstd_pure_bounded(data: &[u8], max_bytes: usize) -> Result<Vec<u8>> {
    if data.is_empty() {
        return Ok(Vec::new());
    }
    let max_win = (max_bytes as u64).clamp(MAX_DELTA_WINDOW_BYTES, MAX_PURE_ZSTD_WINDOW_BYTES);
    run_pure_frame_decoder(FrameDecoder::new(), data, false, max_win, max_bytes)
}

/// Pure-Rust `ruzstd` dictionary frame decoder bounded to `max_bytes`.
#[cfg(any(not(feature = "zstd"), test))]
pub(crate) fn decompress_zstd_dict_pure_bounded(
    data: &[u8],
    dict_bytes: &[u8],
    max_bytes: usize,
) -> Result<Vec<u8>> {
    if data.is_empty() {
        return Ok(Vec::new());
    }
    let max_win = (max_bytes as u64).clamp(MAX_DELTA_WINDOW_BYTES, MAX_PURE_ZSTD_WINDOW_BYTES);
    let mut dec = FrameDecoder::new();
    let force_raw = match Dictionary::decode_dict(dict_bytes) {
        Ok(formatted) => {
            dec.add_dict(formatted).map_err(compression_msg_err)?;
            false
        }
        Err(_) => {
            dec.add_dict(build_pure_raw_prefix_dict(dict_bytes))
                .map_err(compression_msg_err)?;
            true
        }
    };
    run_pure_frame_decoder(dec, data, force_raw, max_win, max_bytes)
}

/// Pure-Rust `ruzstd` raw-prefix delta decoder bounded to `WindowLogMax(24)` (`16 MiB`)
/// and `max_bytes`.
#[cfg(any(not(feature = "zstd"), test))]
pub(crate) fn decompress_zstd_delta_pure_bounded(
    data: &[u8],
    prefix_bytes: &[u8],
    max_bytes: usize,
) -> Result<Vec<u8>> {
    let mut dec = FrameDecoder::new();
    dec.add_dict(build_pure_raw_prefix_dict(prefix_bytes))
        .map_err(compression_msg_err)?;
    run_pure_frame_decoder(dec, data, true, MAX_DELTA_WINDOW_BYTES, max_bytes)
}

/// Compress `data` as a standalone zstd frame at `level`.
#[cfg(feature = "zstd")]
pub fn compress_zstd(data: &[u8], level: i32) -> Result<Vec<u8>> {
    zstd::stream::encode_all(data, level).map_err(compression_msg_err)
}

/// Decompress a standalone zstd frame bounded to `max_bytes`.
pub(crate) fn decompress_zstd_bounded(data: &[u8], max_bytes: usize) -> Result<Vec<u8>> {
    #[cfg(feature = "zstd")]
    {
        let dec = zstd::stream::read::Decoder::new(data).map_err(compression_msg_err)?;
        read_bounded_stream(dec, max_bytes)
    }
    #[cfg(not(feature = "zstd"))]
    {
        decompress_zstd_pure_bounded(data, max_bytes)
    }
}

/// Decompress a standalone zstd frame (bounded to [`DEFAULT_MAX_PACK_ENTRY_BYTES`]).
pub fn decompress_zstd(data: &[u8]) -> Result<Vec<u8>> {
    let cap = usize::try_from(DEFAULT_MAX_PACK_ENTRY_BYTES).unwrap_or(usize::MAX);
    decompress_zstd_bounded(data, cap)
}

/// Compress `data` with zstd unless empty, zstd is disabled, or savings fall below
/// `min_savings_pct`.
pub fn compress_with_bypass(
    data: &[u8],
    level: i32,
    min_savings_pct: u8,
) -> Result<(Encoding, Vec<u8>)> {
    if data.is_empty() {
        return Ok((Encoding::Plain, Vec::new()));
    }
    #[cfg(feature = "zstd")]
    {
        let compressed = compress_zstd(data, level)?;
        let threshold_pct = 100u128.saturating_sub(u128::from(min_savings_pct));
        if (compressed.len() as u128) * 100 > (data.len() as u128) * threshold_pct {
            return Ok((Encoding::Plain, data.to_vec()));
        }
        Ok((Encoding::Zstd, compressed))
    }
    #[cfg(not(feature = "zstd"))]
    {
        let _ = (level, min_savings_pct);
        Ok((Encoding::Plain, data.to_vec()))
    }
}

/// Compress `data` with default level (`3`) and minimum savings (`5%`).
pub fn compress_default_bypass(data: &[u8]) -> Result<(Encoding, Vec<u8>)> {
    compress_with_bypass(data, DEFAULT_ZSTD_LEVEL, DEFAULT_MIN_SAVINGS_PCT)
}

/// Train a zstd dictionary of up to `dict_size` bytes from `samples`.
#[cfg(feature = "zstd")]
pub fn train_dictionary<S: AsRef<[u8]>>(samples: &[S], dict_size: usize) -> Result<Vec<u8>> {
    if samples.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::EmptyCollection,
            "dictionary training requires at least one sample",
        ));
    }
    if dict_size == 0 {
        return Err(StoreError::format(
            FormatErrorKind::OutOfRange,
            "dictionary size must be positive",
        ));
    }
    zstd::dict::from_samples(samples, dict_size).map_err(compression_msg_err)
}

/// Compress `data` against a trained zstd dictionary `dict_bytes`.
#[cfg(feature = "zstd")]
pub fn compress_zstd_dict(data: &[u8], dict_bytes: &[u8], level: i32) -> Result<Vec<u8>> {
    let dict = cached_encoder_dict(dict_bytes, level);
    let mut out = Vec::new();
    let mut enc = zstd::stream::Encoder::with_prepared_dictionary(&mut out, &dict)
        .map_err(compression_msg_err)?;
    enc.write_all(data).map_err(compression_msg_err)?;
    enc.finish().map_err(compression_msg_err)?;
    Ok(out)
}

/// Decompress `data` against a trained zstd dictionary `dict_bytes` bounded to `max_bytes`.
pub(crate) fn decompress_zstd_dict_bounded(
    data: &[u8],
    dict_bytes: &[u8],
    max_bytes: usize,
) -> Result<Vec<u8>> {
    #[cfg(feature = "zstd")]
    {
        let dict = cached_decoder_dict(dict_bytes);
        let dec = zstd::stream::read::Decoder::with_prepared_dictionary(data, &dict)
            .map_err(compression_msg_err)?;
        read_bounded_stream(dec, max_bytes)
    }
    #[cfg(not(feature = "zstd"))]
    {
        decompress_zstd_dict_pure_bounded(data, dict_bytes, max_bytes)
    }
}

/// Decompress `data` against a trained zstd dictionary `dict_bytes` (bounded to
/// [`DEFAULT_MAX_PACK_ENTRY_BYTES`]).
pub fn decompress_zstd_dict(data: &[u8], dict_bytes: &[u8]) -> Result<Vec<u8>> {
    let cap = usize::try_from(DEFAULT_MAX_PACK_ENTRY_BYTES).unwrap_or(usize::MAX);
    decompress_zstd_dict_bounded(data, dict_bytes, cap)
}

/// Compute the clamped zstd `WindowLog` (`10..=24`) for a raw-prefix delta over
/// `total_bytes = prefix_bytes.len() + data.len()`.
#[cfg(any(feature = "zstd", all(test, feature = "fs")))]
#[inline]
pub(crate) const fn delta_window_log(total_bytes: usize) -> u32 {
    if total_bytes <= 1024 {
        10
    } else {
        let bits = usize::BITS - (total_bytes - 1).leading_zeros();
        if bits > 24 { 24 } else { bits }
    }
}

/// Compress `data` as a zstd frame referencing `prefix_bytes` as a raw prefix delta.
#[cfg(feature = "zstd")]
pub fn compress_zstd_delta(data: &[u8], prefix_bytes: &[u8], level: i32) -> Result<Vec<u8>> {
    let total = prefix_bytes.len().saturating_add(data.len());
    let win_log = delta_window_log(total);
    let mut cctx = zstd_safe::CCtx::create();
    cctx.set_parameter(zstd_safe::CParameter::CompressionLevel(level))
        .map_err(compression_code_err)?;
    cctx.set_parameter(zstd_safe::CParameter::WindowLog(win_log))
        .map_err(compression_code_err)?;
    if total > (1 << 20) {
        cctx.set_parameter(zstd_safe::CParameter::EnableLongDistanceMatching(true))
            .map_err(compression_code_err)?;
    }
    cctx.ref_prefix(prefix_bytes)
        .map_err(compression_code_err)?;
    let bound = zstd_safe::compress_bound(data.len());
    let mut out = vec![0u8; bound];
    let written = cctx
        .compress2(&mut out, data)
        .map_err(compression_code_err)?;
    out.truncate(written);
    Ok(out)
}

/// Decompress a zstd raw-prefix delta frame `data` against `prefix_bytes`, bounded to
/// `WindowLogMax(24)` (`16 MiB`) and `max_bytes`.
pub(crate) fn decompress_zstd_delta_bounded(
    data: &[u8],
    prefix_bytes: &[u8],
    max_bytes: usize,
) -> Result<Vec<u8>> {
    #[cfg(feature = "zstd")]
    {
        if data.is_empty() {
            return Err(compression_msg_err("zstd delta frame is empty"));
        }
        let mut dctx = zstd_safe::DCtx::create();
        dctx.set_parameter(zstd_safe::DParameter::WindowLogMax(24))
            .map_err(compression_code_err)?;
        dctx.ref_prefix(prefix_bytes)
            .map_err(compression_code_err)?;
        let mut in_buf = zstd_safe::InBuffer::around(data);
        let mut out = Vec::with_capacity(max_bytes.min(INITIAL_DECODE_RESERVE_CAP));
        let mut chunk = [0u8; 16_384];
        loop {
            let prev_in = in_buf.pos();
            let mut out_buf = zstd_safe::OutBuffer::around(&mut chunk);
            let last_hint = dctx
                .decompress_stream(&mut out_buf, &mut in_buf)
                .map_err(compression_code_err)?;
            let written = out_buf.pos();
            if out.len().saturating_add(written) > max_bytes {
                return Err(size_limit_err(max_bytes));
            }
            out.extend_from_slice(&chunk[..written]);
            if last_hint == 0 && in_buf.pos() == data.len() {
                break;
            }
            if written == 0 && in_buf.pos() == prev_in {
                return Err(compression_msg_err(
                    "zstd delta frame ended before frame completion",
                ));
            }
        }
        Ok(out)
    }
    #[cfg(not(feature = "zstd"))]
    {
        decompress_zstd_delta_pure_bounded(data, prefix_bytes, max_bytes)
    }
}

/// Decompress a zstd raw-prefix delta frame `data` against `prefix_bytes`
/// (bounded to `WindowLogMax(24)` = `16 MiB` and [`DEFAULT_MAX_PACK_ENTRY_BYTES`]).
pub fn decompress_zstd_delta(data: &[u8], prefix_bytes: &[u8]) -> Result<Vec<u8>> {
    let cap = usize::try_from(DEFAULT_MAX_PACK_ENTRY_BYTES).unwrap_or(usize::MAX);
    decompress_zstd_delta_bounded(data, prefix_bytes, cap)
}
