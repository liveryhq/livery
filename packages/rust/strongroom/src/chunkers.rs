//! Deterministic `fixed` and normalized `fastcdc` chunkers (`spec/chunkers.md`).

use std::io::Read;
use std::sync::OnceLock;

use sha2::{Digest as _, Sha256};

use crate::error::{FormatErrorKind, Result, StoreError};

/// Minimum chunk size (`4 KiB`) enforced for both `fixed` and `fastcdc`.
pub const MIN_FIXED_CHUNK: usize = 4096;
/// Default `fixed` chunk size (`64 KiB`).
pub const DEFAULT_FIXED_CHUNK: usize = 65_536;
/// Default normalized `fastcdc` minimum chunk size (`16 KiB`).
pub const DEFAULT_FASTCDC_MIN: usize = 16_384;
/// Default normalized `fastcdc` average chunk size (`64 KiB`).
pub const DEFAULT_FASTCDC_AVG: usize = 65_536;
/// Default normalized `fastcdc` maximum chunk size (`256 KiB`).
pub const DEFAULT_FASTCDC_MAX: usize = 262_144;

static GEAR_TABLE: OnceLock<[u64; 256]> = OnceLock::new();

/// Return the pinned 256-entry 64-bit FastCDC gear table derived from
/// `SHA-256("strongroom-fastcdc-gear-v1:" || byte)[:8]` big-endian.
pub(crate) fn gear_table() -> &'static [u64; 256] {
    GEAR_TABLE.get_or_init(|| {
        let mut table = [0u64; 256];
        for (i, slot) in table.iter_mut().enumerate() {
            let mut h = Sha256::new();
            h.update(b"strongroom-fastcdc-gear-v1:");
            h.update([i as u8]);
            let digest = h.finalize();
            let mut head = [0u8; 8];
            head.copy_from_slice(&digest[..8]);
            *slot = u64::from_be_bytes(head);
        }
        table
    })
}

/// Compute the SHA-256 hex digest of the big-endian serialized 256-entry gear table.
#[cfg(test)]
pub(crate) fn gear_table_sha256_hex() -> String {
    let mut h = Sha256::new();
    for &entry in gear_table() {
        h.update(entry.to_be_bytes());
    }
    crate::digest::hex_encode(&h.finalize())
}

/// Split `data_len` bytes into contiguous `(offset, size)` ranges of `chunk_size` bytes.
///
/// Refuses `chunk_size < 4096` with `invalid_chunk_size`. Empty inputs return an empty
/// vector.
pub fn fixed_chunks(data_len: usize, chunk_size: usize) -> Result<Vec<(usize, usize)>> {
    if chunk_size < MIN_FIXED_CHUNK {
        return Err(StoreError::format(
            FormatErrorKind::InvalidChunkSize,
            format!("fixed chunk size {chunk_size} must be >= {MIN_FIXED_CHUNK}"),
        ));
    }
    if data_len == 0 {
        return Ok(Vec::new());
    }
    let count = data_len.div_ceil(chunk_size);
    let mut out = Vec::with_capacity(count);
    let mut offset = 0usize;
    while offset < data_len {
        let len = chunk_size.min(data_len - offset);
        out.push((offset, len));
        offset += len;
    }
    Ok(out)
}

pub(crate) fn validate_fastcdc_params(
    min_size: usize,
    avg_size: usize,
    max_size: usize,
) -> Result<(u64, u64)> {
    if min_size < MIN_FIXED_CHUNK || min_size >= avg_size || avg_size >= max_size {
        return Err(StoreError::format(
            FormatErrorKind::InvalidChunkSize,
            format!(
                "FastCDC requires {MIN_FIXED_CHUNK} <= min_size ({min_size}) < avg_size ({avg_size}) < max_size ({max_size})"
            ),
        ));
    }
    if !avg_size.is_power_of_two() {
        return Err(StoreError::format(
            FormatErrorKind::InvalidChunkSize,
            format!("FastCDC avg_size ({avg_size}) must be a power of two"),
        ));
    }
    let avg_bits = avg_size.trailing_zeros();
    if avg_bits == 0 || avg_bits >= 63 {
        return Err(StoreError::format(
            FormatErrorKind::InvalidChunkSize,
            format!("FastCDC avg_size ({avg_size}) bit width out of 64-bit mask bounds"),
        ));
    }
    let mask_s = (1u64 << (avg_bits + 1)) - 1;
    let mask_l = (1u64 << (avg_bits - 1)) - 1;
    Ok((mask_s, mask_l))
}

#[inline]
fn fastcdc_cut(
    slice: &[u8],
    min_size: usize,
    avg_size: usize,
    max_size: usize,
    mask_s: u64,
    mask_l: u64,
    gear: &[u64; 256],
) -> usize {
    let remaining = slice.len();
    if remaining <= min_size {
        return remaining;
    }
    let limit = remaining.min(max_size);
    let normal = avg_size.min(limit);
    let mut fp = 0u64;
    let mut pos = min_size;
    while pos < normal {
        fp = (fp << 1).wrapping_add(gear[slice[pos] as usize]);
        pos += 1;
        if (fp & mask_s) == 0 {
            return pos;
        }
    }
    while pos < limit {
        fp = (fp << 1).wrapping_add(gear[slice[pos] as usize]);
        pos += 1;
        if (fp & mask_l) == 0 {
            return pos;
        }
    }
    limit
}

/// Split `data` into contiguous `(offset, size)` ranges using normalized FastCDC.
pub fn fastcdc_chunks(
    data: &[u8],
    min_size: usize,
    avg_size: usize,
    max_size: usize,
) -> Result<Vec<(usize, usize)>> {
    let (mask_s, mask_l) = validate_fastcdc_params(min_size, avg_size, max_size)?;
    if data.is_empty() {
        return Ok(Vec::new());
    }
    let gear = gear_table();
    let mut out = Vec::with_capacity(data.len() / avg_size + 2);
    let mut offset = 0usize;
    while offset < data.len() {
        let cut = fastcdc_cut(
            &data[offset..],
            min_size,
            avg_size,
            max_size,
            mask_s,
            mask_l,
            gear,
        );
        out.push((offset, cut));
        offset += cut;
    }
    Ok(out)
}

/// Bounded-memory streaming normalized FastCDC chunk iterator over any [`Read`] source.
pub struct FastCdcStream<R> {
    reader: R,
    buf: Vec<u8>,
    start: usize,
    eof: bool,
    min_size: usize,
    avg_size: usize,
    max_size: usize,
    mask_s: u64,
    mask_l: u64,
    read_size: usize,
}

impl<R: Read> FastCdcStream<R> {
    /// Construct a new streaming FastCDC chunker with validated parameters.
    pub fn new(
        reader: R,
        min_size: usize,
        avg_size: usize,
        max_size: usize,
        read_size: usize,
    ) -> Result<Self> {
        let (mask_s, mask_l) = validate_fastcdc_params(min_size, avg_size, max_size)?;
        if read_size == 0 {
            return Err(StoreError::format(
                FormatErrorKind::InvalidChunkSize,
                "FastCDC read_size must be >= 1",
            ));
        }
        Ok(Self {
            reader,
            buf: Vec::with_capacity(max_size + read_size.min(1 << 20)),
            start: 0,
            eof: false,
            min_size,
            avg_size,
            max_size,
            mask_s,
            mask_l,
            read_size,
        })
    }
}

impl<R: Read> Iterator for FastCdcStream<R> {
    type Item = Result<Vec<u8>>;

    fn next(&mut self) -> Option<Self::Item> {
        while !self.eof && (self.buf.len() - self.start) < self.max_size {
            if self.start > 0 && self.start >= self.max_size {
                self.buf.drain(..self.start);
                self.start = 0;
            }
            let prev_len = self.buf.len();
            self.buf.resize(prev_len + self.read_size, 0);
            match self.reader.read(&mut self.buf[prev_len..]) {
                Ok(0) => {
                    self.buf.truncate(prev_len);
                    self.eof = true;
                }
                Ok(n) => {
                    self.buf.truncate(prev_len + n);
                }
                Err(err) if err.kind() == std::io::ErrorKind::Interrupted => {
                    self.buf.truncate(prev_len);
                }
                Err(err) => {
                    self.buf.truncate(prev_len);
                    return Some(Err(StoreError::io("fastcdc_stream::read", "<stream>", err)));
                }
            }
        }
        let avail = self.buf.len() - self.start;
        if avail == 0 {
            return None;
        }
        let cut = fastcdc_cut(
            &self.buf[self.start..],
            self.min_size,
            self.avg_size,
            self.max_size,
            self.mask_s,
            self.mask_l,
            gear_table(),
        );
        let chunk = self.buf[self.start..self.start + cut].to_vec();
        self.start += cut;
        if self.start == self.buf.len() {
            self.buf.clear();
            self.start = 0;
        }
        Some(Ok(chunk))
    }
}
