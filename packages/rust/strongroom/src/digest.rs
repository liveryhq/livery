//! Content-addressed digests (`sha256` and optional `blake3`), Bao pre-order outboards,
//! Castagnoli CRC-32C, and IEEE CRC-32 (`spec/digests.md`).

use std::cmp::Ordering;
use std::fmt;
use std::io::Read;
use std::str::FromStr;

use sha2::{Digest as _, Sha256};

use crate::error::{FormatErrorKind, Result, StoreError};

/// Raw byte width of every Strongroom object digest (`32` bytes).
pub const DIGEST_SIZE: usize = 32;
/// Raw byte width of `Manifest::store_id` (`16` bytes).
pub const STORE_ID_SIZE: usize = 16;
/// Bao / BLAKE3 chunk size (`1024` bytes).
#[cfg(feature = "blake3")]
pub(crate) const BAO_CHUNK_LEN: usize = 1024;

const STREAM_CHUNK_BYTES: usize = 1 << 20;

#[inline]
pub(crate) const fn crc32_bitwise_bit(crc: u32, poly: u32) -> u32 {
    let mask = (crc & 1).wrapping_neg();
    (crc >> 1) ^ (poly & mask)
}

#[inline]
pub(crate) const fn crc32_bitwise_step(mut crc: u32, byte: u8, poly: u32) -> u32 {
    crc ^= byte as u32;
    crc = crc32_bitwise_bit(crc, poly);
    crc = crc32_bitwise_bit(crc, poly);
    crc = crc32_bitwise_bit(crc, poly);
    crc = crc32_bitwise_bit(crc, poly);
    crc = crc32_bitwise_bit(crc, poly);
    crc = crc32_bitwise_bit(crc, poly);
    crc = crc32_bitwise_bit(crc, poly);
    crc32_bitwise_bit(crc, poly)
}

pub(crate) const fn make_crc_table(poly: u32) -> [u32; 256] {
    let mut table = [0u32; 256];
    let mut i = 0usize;
    while i < 256 {
        table[i] = crc32_bitwise_step(0, i as u8, poly);
        i += 1;
    }
    table
}

pub(crate) const fn make_crc32c_tables() -> [[u32; 256]; 8] {
    let mut tables = [CRC32C_TABLE; 8];
    let mut n = 1usize;
    while n < 8 {
        let mut i = 0usize;
        while i < 256 {
            tables[n][i] = crc32c_table_step(tables[n - 1][i], 0);
            i += 1;
        }
        n += 1;
    }
    tables
}

pub(crate) const CRC32C_POLY: u32 = 0x82F6_3B78;
pub(crate) const CRC32_IEEE_POLY: u32 = 0xEDB8_8320;
const CRC32C_TABLE: [u32; 256] = make_crc_table(CRC32C_POLY);
/// Table `n` has the checksum of a byte that `n` zero bytes follow.
pub(crate) const CRC32C_TABLES: &[[u32; 256]; 8] = &make_crc32c_tables();
const CRC32_IEEE_TABLE: [u32; 256] = make_crc_table(CRC32_IEEE_POLY);

#[inline]
pub(crate) const fn crc32c_table_step(crc: u32, byte: u8) -> u32 {
    let idx = ((crc ^ (byte as u32)) & 0xFF) as usize;
    CRC32C_TABLE[idx] ^ (crc >> 8)
}

#[inline]
pub(crate) const fn crc32_ieee_table_step(crc: u32, byte: u8) -> u32 {
    let idx = ((crc ^ (byte as u32)) & 0xFF) as usize;
    CRC32_IEEE_TABLE[idx] ^ (crc >> 8)
}

/// Advance a CRC-32C over eight bytes at once, as eight calls of [`crc32c_table_step`] do.
#[inline]
pub(crate) const fn crc32c_word_step(crc: u32, word: &[u8; 8]) -> u32 {
    let [b0, b1, b2, b3, b4, b5, b6, b7] = *word;
    let low = crc ^ u32::from_le_bytes([b0, b1, b2, b3]);
    CRC32C_TABLES[7][(low & 0xFF) as usize]
        ^ CRC32C_TABLES[6][((low >> 8) & 0xFF) as usize]
        ^ CRC32C_TABLES[5][((low >> 16) & 0xFF) as usize]
        ^ CRC32C_TABLES[4][(low >> 24) as usize]
        ^ CRC32C_TABLES[3][b4 as usize]
        ^ CRC32C_TABLES[2][b5 as usize]
        ^ CRC32C_TABLES[1][b6 as usize]
        ^ CRC32C_TABLES[0][b7 as usize]
}

/// Compute the Castagnoli CRC-32C checksum of `data` (used in `.idx` and `verified.log`).
///
/// Every byte of a pack payload goes through this, so it takes eight bytes per step.
#[inline]
pub const fn crc32c(data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    #[cfg(not(kani))]
    let data = {
        let (words, rest) = data.as_chunks::<8>();
        let mut i = 0usize;
        while i < words.len() {
            crc = crc32c_word_step(crc, &words[i]);
            i += 1;
        }
        rest
    };
    let mut i = 0usize;
    while i < data.len() {
        #[cfg(kani)]
        {
            crc = crc32_bitwise_step(crc, data[i], CRC32C_POLY);
        }
        #[cfg(not(kani))]
        {
            crc = crc32c_table_step(crc, data[i]);
        }
        i += 1;
    }
    crc ^ 0xFFFF_FFFF
}

/// Compute the IEEE 802.3 CRC-32 checksum of `data` (used in `ProllyMap` rolling-hash
/// boundary determination, matching `zlib.crc32`).
#[inline]
pub const fn crc32_ieee(data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    let mut i = 0usize;
    while i < data.len() {
        #[cfg(kani)]
        {
            crc = crc32_bitwise_step(crc, data[i], CRC32_IEEE_POLY);
        }
        #[cfg(not(kani))]
        {
            crc = crc32_ieee_table_step(crc, data[i]);
        }
        i += 1;
    }
    crc ^ 0xFFFF_FFFF
}

/// Encode `bytes` as lowercase hexadecimal ASCII.
pub(crate) fn hex_encode(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = Vec::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize]);
        out.push(HEX[(b & 0x0F) as usize]);
    }
    String::from_utf8(out).expect("lowercase ASCII hex")
}

#[inline]
const fn decode_hex_nibble(b: u8, allow_upper: bool) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' if allow_upper => Some(b - b'A' + 10),
        _ => None,
    }
}

/// Decode an exact `2 * N`-byte hex string into `[u8; N]`.
pub(crate) fn hex_decode_exact<const N: usize>(hex: &str, allow_upper: bool) -> Option<[u8; N]> {
    let raw = hex.as_bytes();
    if raw.len() != N * 2 {
        return None;
    }
    let mut out = [0u8; N];
    let mut i = 0usize;
    while i < N {
        let hi = decode_hex_nibble(raw[i * 2], allow_upper)?;
        let lo = decode_hex_nibble(raw[i * 2 + 1], allow_upper)?;
        out[i] = (hi << 4) | lo;
        i += 1;
    }
    Some(out)
}

/// Registered cryptographic digest algorithm for a Strongroom address space.
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum Algorithm {
    /// Required SHA-256 (`"sha256"`).
    #[default]
    Sha256,
    /// Optional BLAKE3 (`"blake3"`, enabled when compiled with the `blake3` Cargo feature).
    Blake3,
}

impl Algorithm {
    /// Return the canonical wire spelling (`"sha256"` or `"blake3"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Sha256 => "sha256",
            Self::Blake3 => "blake3",
        }
    }

    /// Return `true` when this algorithm is compiled into the current build.
    #[inline]
    pub const fn is_enabled(self) -> bool {
        match self {
            Self::Sha256 => true,
            #[cfg(feature = "blake3")]
            Self::Blake3 => true,
            #[cfg(not(feature = "blake3"))]
            Self::Blake3 => false,
        }
    }

    /// Ensure this algorithm is enabled in the current build, refusing disabled `blake3`
    /// builds with `unknown_algorithm`.
    #[inline]
    pub fn ensure_enabled(self) -> Result<Self> {
        match self {
            Self::Sha256 => Ok(self),
            #[cfg(feature = "blake3")]
            Self::Blake3 => Ok(self),
            #[cfg(not(feature = "blake3"))]
            Self::Blake3 => Err(StoreError::format(
                FormatErrorKind::UnknownAlgorithm,
                "blake3 support is disabled in this build",
            )),
        }
    }

    /// Parse `"sha256"` or `"blake3"`, without checking whether `blake3` is enabled.
    pub(crate) fn parse_known(s: &str) -> Result<Self> {
        match s {
            "sha256" => Ok(Self::Sha256),
            "blake3" => Ok(Self::Blake3),
            _ => Err(StoreError::format(
                FormatErrorKind::UnknownAlgorithm,
                format!(
                    "digest algorithm {s:?} is not in the registry (registered: blake3, sha256)"
                ),
            )),
        }
    }

    /// Parse `"sha256"` or `"blake3"` and verify that the algorithm is enabled in this
    /// build.
    pub fn parse(s: &str) -> Result<Self> {
        Self::parse_known(s)?.ensure_enabled()
    }
}

impl PartialOrd for Algorithm {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Algorithm {
    fn cmp(&self, other: &Self) -> Ordering {
        self.as_str().cmp(other.as_str())
    }
}

impl fmt::Display for Algorithm {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Algorithm {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

#[inline]
fn is_oci_algorithm_syntax(s: &str) -> bool {
    let bytes = s.as_bytes();
    if bytes.is_empty() {
        return false;
    }
    let mut prev_sep = true;
    for &b in bytes {
        if b.is_ascii_lowercase() || b.is_ascii_digit() {
            prev_sep = false;
        } else if matches!(b, b'.' | b'+' | b'_' | b'-') {
            if prev_sep {
                return false;
            }
            prev_sep = true;
        } else {
            return false;
        }
    }
    !prev_sep
}

#[inline]
fn is_oci_encoded_syntax(s: &str) -> bool {
    !s.is_empty()
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'=' | b'_' | b'-'))
}

/// Validated 32-byte content-addressed object digest (`<algorithm>:<64-lowercase-hex>`).
#[derive(Copy, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct Digest {
    algorithm: Algorithm,
    bytes: [u8; DIGEST_SIZE],
}

impl Digest {
    /// Construct a [`Digest`] from an enabled [`Algorithm`] and 32-byte array.
    pub fn from_array(algorithm: Algorithm, bytes: [u8; DIGEST_SIZE]) -> Result<Self> {
        algorithm.ensure_enabled()?;
        Ok(Self { algorithm, bytes })
    }

    /// Construct a [`Digest`] without feature gating (used internally by wire codecs).
    #[inline]
    pub(crate) const fn from_array_unchecked(
        algorithm: Algorithm,
        bytes: [u8; DIGEST_SIZE],
    ) -> Self {
        Self { algorithm, bytes }
    }

    /// Construct a [`Digest`] from an enabled [`Algorithm`] and 32-byte slice.
    pub fn from_bytes(algorithm: Algorithm, bytes: &[u8]) -> Result<Self> {
        algorithm.ensure_enabled()?;
        let arr = <[u8; DIGEST_SIZE]>::try_from(bytes).map_err(|_| {
            StoreError::format(
                FormatErrorKind::InvalidDigest,
                format!(
                    "digest must be {DIGEST_SIZE} raw bytes (got {} bytes)",
                    bytes.len()
                ),
            )
        })?;
        Ok(Self {
            algorithm,
            bytes: arr,
        })
    }

    /// Construct a [`Digest`] from an enabled [`Algorithm`] and 64-character lowercase
    /// hex string.
    pub fn from_parts(algorithm: Algorithm, hex: &str) -> Result<Self> {
        algorithm.ensure_enabled()?;
        let Some(bytes) = hex_decode_exact::<DIGEST_SIZE>(hex, false) else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidDigest,
                format!("digest {algorithm}:{hex} is not a full lowercase {algorithm} digest"),
            ));
        };
        Ok(Self { algorithm, bytes })
    }

    /// Parse `<algorithm>:<64-lowercase-hex>` in the OCI digest grammar.
    pub fn parse(text: &str) -> Result<Self> {
        let Some((alg_str, enc_str)) = text.split_once(':') else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidDigest,
                format!("digest {text:?} is not '<algorithm>:<encoded>' in the OCI grammar"),
            ));
        };
        if !is_oci_algorithm_syntax(alg_str) || !is_oci_encoded_syntax(enc_str) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidDigest,
                format!("digest {text:?} is not '<algorithm>:<encoded>' in the OCI grammar"),
            ));
        }
        let algorithm = Algorithm::parse(alg_str)?;
        Self::from_parts(algorithm, enc_str)
    }

    /// Return the digest's [`Algorithm`].
    #[inline]
    pub const fn algorithm(&self) -> Algorithm {
        self.algorithm
    }

    /// Borrow the raw 32-byte digest.
    #[inline]
    pub const fn as_bytes(&self) -> &[u8; DIGEST_SIZE] {
        &self.bytes
    }

    /// Consume the digest and return the raw 32-byte array.
    #[inline]
    pub const fn into_bytes(self) -> [u8; DIGEST_SIZE] {
        self.bytes
    }

    /// Format the 32-byte digest as a 64-character lowercase hex string.
    #[inline]
    pub fn to_hex(&self) -> String {
        hex_encode(&self.bytes)
    }

    /// Return `(algorithm, fanout_xx, rest_62hex)` relative components under `objects/`.
    pub fn path_parts(&self) -> (&'static str, String, String) {
        let hex = self.to_hex();
        (
            self.algorithm.as_str(),
            hex[..2].to_owned(),
            hex[2..].to_owned(),
        )
    }
}

impl fmt::Display for Digest {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}:{}", self.algorithm.as_str(), self.to_hex())
    }
}

impl fmt::Debug for Digest {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "Digest(\"{self}\")")
    }
}

impl FromStr for Digest {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

impl AsRef<[u8]> for Digest {
    fn as_ref(&self) -> &[u8] {
        &self.bytes
    }
}

#[cfg(test)]
thread_local! {
    /// How many bytes this thread hashed.
    pub(crate) static HASHED_BYTES: std::cell::Cell<u64> = const { std::cell::Cell::new(0) };
}

/// Compute the raw 32-byte digest of `data` under `algorithm`.
pub fn compute_digest_bytes(data: &[u8], algorithm: Algorithm) -> Result<[u8; DIGEST_SIZE]> {
    algorithm.ensure_enabled()?;
    #[cfg(test)]
    HASHED_BYTES.with(|n| n.set(n.get() + data.len() as u64));
    match algorithm {
        Algorithm::Sha256 => {
            let mut hasher = Sha256::new();
            hasher.update(data);
            Ok(hasher.finalize().into())
        }
        Algorithm::Blake3 => {
            #[cfg(feature = "blake3")]
            {
                Ok(*blake3::hash(data).as_bytes())
            }
            #[cfg(not(feature = "blake3"))]
            {
                unreachable!("ensure_enabled rejected disabled blake3")
            }
        }
    }
}

/// Compute the [`Digest`] of in-memory `data` under `algorithm`.
pub(crate) fn digest_of(data: &[u8], algorithm: Algorithm) -> Result<Digest> {
    let bytes = compute_digest_bytes(data, algorithm)?;
    Ok(Digest::from_array_unchecked(algorithm, bytes))
}

/// Stream `reader` to EOF in bounded 1 MiB chunks and return its [`Digest`].
pub fn digest_stream(mut reader: impl Read, algorithm: Algorithm) -> Result<Digest> {
    let mut hasher = StreamHasher::new(algorithm)?;
    let mut buf = vec![0u8; STREAM_CHUNK_BYTES];
    loop {
        match reader.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => hasher.update(&buf[..n]),
            Err(err) if err.kind() == std::io::ErrorKind::Interrupted => {}
            Err(err) => return Err(StoreError::io("digest_stream", "<stream>", err)),
        }
    }
    Ok(Digest::from_array_unchecked(algorithm, hasher.finalize()))
}

/// Computes a digest from bytes that arrive in parts.
pub(crate) enum StreamHasher {
    Sha256(Sha256),
    #[cfg(feature = "blake3")]
    Blake3(Box<blake3::Hasher>),
}

impl StreamHasher {
    pub(crate) fn new(algorithm: Algorithm) -> Result<Self> {
        match algorithm.ensure_enabled()? {
            Algorithm::Sha256 => Ok(Self::Sha256(Sha256::new())),
            #[cfg(feature = "blake3")]
            Algorithm::Blake3 => Ok(Self::Blake3(Box::default())),
            #[cfg(not(feature = "blake3"))]
            Algorithm::Blake3 => unreachable!("ensure_enabled rejected disabled blake3"),
        }
    }

    pub(crate) fn update(&mut self, data: &[u8]) {
        #[cfg(test)]
        HASHED_BYTES.with(|n| n.set(n.get() + data.len() as u64));
        match self {
            Self::Sha256(hasher) => hasher.update(data),
            #[cfg(feature = "blake3")]
            Self::Blake3(hasher) => {
                hasher.update(data);
            }
        }
    }

    pub(crate) fn finalize(self) -> [u8; DIGEST_SIZE] {
        match self {
            Self::Sha256(hasher) => hasher.finalize().into(),
            #[cfg(feature = "blake3")]
            Self::Blake3(hasher) => *hasher.finalize().as_bytes(),
        }
    }
}

#[cfg(feature = "blake3")]
#[inline]
fn split_left_chunks(chunk_count: usize) -> usize {
    let mut power = 1usize;
    while power.saturating_mul(2) < chunk_count {
        power *= 2;
    }
    power
}

#[cfg(feature = "blake3")]
#[inline]
fn blake3_chunk_cv(chunk: &[u8], chunk_index: u64, is_root: bool) -> [u8; DIGEST_SIZE] {
    debug_assert!(chunk.len() <= BAO_CHUNK_LEN);
    if is_root {
        debug_assert_eq!(chunk_index, 0);
        return *blake3::hash(chunk).as_bytes();
    }
    use blake3::hazmat::HasherExt as _;
    let mut hasher = blake3::Hasher::new();
    hasher.set_input_offset(chunk_index * (BAO_CHUNK_LEN as u64));
    hasher.update(chunk);
    hasher.finalize_non_root()
}

#[cfg(feature = "blake3")]
#[inline]
fn blake3_parent_cv(
    left: &[u8; DIGEST_SIZE],
    right: &[u8; DIGEST_SIZE],
    is_root: bool,
) -> [u8; DIGEST_SIZE] {
    if is_root {
        *blake3::hazmat::merge_subtrees_root(left, right, blake3::hazmat::Mode::Hash).as_bytes()
    } else {
        blake3::hazmat::merge_subtrees_non_root(left, right, blake3::hazmat::Mode::Hash)
    }
}

#[cfg(feature = "blake3")]
fn emit_bao_tree(
    chunks: &[[u8; DIGEST_SIZE]],
    is_root: bool,
    out: &mut Vec<u8>,
) -> [u8; DIGEST_SIZE] {
    if chunks.len() == 1 {
        return chunks[0];
    }
    let slot = out.len();
    out.resize(slot + 64, 0);
    let split = split_left_chunks(chunks.len());
    let left = emit_bao_tree(&chunks[..split], false, out);
    let right = emit_bao_tree(&chunks[split..], false, out);
    out[slot..slot + 32].copy_from_slice(&left);
    out[slot + 32..slot + 64].copy_from_slice(&right);
    blake3_parent_cv(&left, &right, is_root)
}

/// Streaming BLAKE3 digest and 1024-byte Bao pre-order outboard accumulator.
#[cfg(feature = "blake3")]
pub(crate) struct Blake3OutboardState {
    buf: Vec<u8>,
    chunks: Vec<[u8; DIGEST_SIZE]>,
    total_len: u64,
}

#[cfg(feature = "blake3")]
impl Default for Blake3OutboardState {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(feature = "blake3")]
impl Blake3OutboardState {
    /// Create a fresh streaming Bao outboard accumulator.
    pub(crate) fn new() -> Self {
        Self {
            buf: Vec::with_capacity(BAO_CHUNK_LEN * 2),
            chunks: Vec::new(),
            total_len: 0,
        }
    }

    /// Feed additional content bytes into the accumulator.
    pub(crate) fn update(&mut self, data: &[u8]) {
        #[cfg(test)]
        HASHED_BYTES.with(|n| n.set(n.get() + data.len() as u64));
        if data.is_empty() {
            return;
        }
        self.total_len += data.len() as u64;
        if self.buf.len() == BAO_CHUNK_LEN {
            let cv = blake3_chunk_cv(&self.buf, self.chunks.len() as u64, false);
            self.chunks.push(cv);
            self.buf.clear();
        }
        let mut cursor = 0usize;
        if !self.buf.is_empty() {
            let fill = BAO_CHUNK_LEN - self.buf.len();
            if data.len() <= fill {
                self.buf.extend_from_slice(data);
                return;
            }
            self.buf.extend_from_slice(&data[..fill]);
            let cv = blake3_chunk_cv(&self.buf, self.chunks.len() as u64, false);
            self.chunks.push(cv);
            self.buf.clear();
            cursor = fill;
        }
        while data.len() - cursor > BAO_CHUNK_LEN {
            let cv = blake3_chunk_cv(
                &data[cursor..cursor + BAO_CHUNK_LEN],
                self.chunks.len() as u64,
                false,
            );
            self.chunks.push(cv);
            cursor += BAO_CHUNK_LEN;
        }
        self.buf.extend_from_slice(&data[cursor..]);
    }

    /// Finalize into `(root_digest, pre_order_outboard_bytes)`.
    pub(crate) fn finalize(mut self) -> ([u8; DIGEST_SIZE], Vec<u8>) {
        let header = self.total_len.to_le_bytes();
        if self.chunks.is_empty() {
            let root = blake3_chunk_cv(&self.buf, 0, true);
            return (root, header.to_vec());
        }
        let last_cv = blake3_chunk_cv(&self.buf, self.chunks.len() as u64, false);
        self.chunks.push(last_cv);
        let mut out = Vec::with_capacity(8 + (self.chunks.len() - 1) * 64);
        out.extend_from_slice(&header);
        let root = emit_bao_tree(&self.chunks, true, &mut out);
        (root, out)
    }
}

/// Build `(root_digest, outboard)` for `data` in 1024-byte Bao pre-order layout.
#[cfg(feature = "blake3")]
pub fn build_bao_outboard(data: &[u8]) -> ([u8; DIGEST_SIZE], Vec<u8>) {
    let mut state = Blake3OutboardState::new();
    state.update(data);
    state.finalize()
}

/// Verify that `slice_bytes` at 1024-byte-aligned `slice_offset` match `root_digest`
/// against `outboard`.
#[cfg(feature = "blake3")]
pub fn verify_bao_slice(
    root_digest: &[u8],
    outboard: &[u8],
    slice_offset: u64,
    slice_bytes: &[u8],
) -> Result<bool> {
    let Ok(root) = <[u8; DIGEST_SIZE]>::try_from(root_digest) else {
        return Err(StoreError::format(
            FormatErrorKind::InvalidDigest,
            "invalid Bao root digest length",
        ));
    };
    if outboard.len() < 8 {
        return Err(StoreError::format(
            FormatErrorKind::Truncated,
            "truncated Bao outboard header",
        ));
    }
    let mut len_bytes = [0u8; 8];
    len_bytes.copy_from_slice(&outboard[..8]);
    let total_len = u64::from_le_bytes(len_bytes);
    let node_bytes = &outboard[8..];
    if !node_bytes.len().is_multiple_of(64) {
        return Err(StoreError::format(
            FormatErrorKind::SizeMismatch,
            "Bao outboard body is not a multiple of 64 bytes",
        ));
    }
    let chunk_count_u64 = if total_len == 0 {
        1
    } else {
        total_len.div_ceil(BAO_CHUNK_LEN as u64)
    };
    let actual_nodes = node_bytes.len() / 64;
    if (actual_nodes as u64) != chunk_count_u64 - 1 {
        return Err(StoreError::format(
            FormatErrorKind::SizeMismatch,
            "Bao outboard length does not match content size",
        ));
    }
    let chunk_count = actual_nodes + 1;
    if slice_offset > total_len || !slice_offset.is_multiple_of(BAO_CHUNK_LEN as u64) {
        return Err(StoreError::format(
            FormatErrorKind::OutOfRange,
            "Bao slice offset must be within content and 1024-byte chunk-aligned",
        ));
    }
    if (slice_bytes.len() as u64) > total_len - slice_offset {
        return Err(StoreError::format(
            FormatErrorKind::OutOfRange,
            "Bao slice extends beyond content length",
        ));
    }
    let slice_end = slice_offset + (slice_bytes.len() as u64);
    if slice_end != total_len && !slice_end.is_multiple_of(BAO_CHUNK_LEN as u64) {
        return Err(StoreError::format(
            FormatErrorKind::OutOfRange,
            "Bao interior slice must end on a 1024-byte chunk boundary",
        ));
    }
    if total_len == 0 {
        return Ok(blake3_chunk_cv(slice_bytes, 0, true) == root);
    }
    if chunk_count == 1 {
        if slice_offset != 0 || slice_end != total_len {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "Bao single-chunk slice must cover the full content",
            ));
        }
        return Ok(blake3_chunk_cv(slice_bytes, 0, true) == root);
    }

    let first_chunk = usize::try_from(slice_offset / (BAO_CHUNK_LEN as u64)).unwrap_or(usize::MAX);
    let last_chunk = if slice_bytes.is_empty() {
        first_chunk
    } else {
        usize::try_from((slice_end - 1) / (BAO_CHUNK_LEN as u64)).unwrap_or(usize::MAX)
    };
    let mut cursor = 0usize;

    #[expect(clippy::too_many_arguments)]
    fn walk(
        node_bytes: &[u8],
        cursor: &mut usize,
        total_len: u64,
        slice_offset: u64,
        slice_bytes: &[u8],
        first_chunk: usize,
        last_chunk: usize,
        start_chunk: usize,
        count: usize,
        expected_cv: &[u8; DIGEST_SIZE],
        is_root: bool,
    ) -> bool {
        if count == 1 {
            if slice_bytes.is_empty() || start_chunk < first_chunk || start_chunk > last_chunk {
                return true;
            }
            let byte_start = (start_chunk as u64) * (BAO_CHUNK_LEN as u64);
            let local_start = (byte_start - slice_offset) as usize;
            let chunk_end = total_len.min(byte_start + (BAO_CHUNK_LEN as u64));
            let local_end = (chunk_end - slice_offset) as usize;
            let actual = blake3_chunk_cv(
                &slice_bytes[local_start..local_end],
                start_chunk as u64,
                false,
            );
            return &actual == expected_cv;
        }
        let node_offset = *cursor * 64;
        *cursor += 1;
        let mut left_cv = [0u8; DIGEST_SIZE];
        let mut right_cv = [0u8; DIGEST_SIZE];
        left_cv.copy_from_slice(&node_bytes[node_offset..node_offset + 32]);
        right_cv.copy_from_slice(&node_bytes[node_offset + 32..node_offset + 64]);
        if &blake3_parent_cv(&left_cv, &right_cv, is_root) != expected_cv {
            return false;
        }
        let split = split_left_chunks(count);
        let left_ok = walk(
            node_bytes,
            cursor,
            total_len,
            slice_offset,
            slice_bytes,
            first_chunk,
            last_chunk,
            start_chunk,
            split,
            &left_cv,
            false,
        );
        let right_ok = walk(
            node_bytes,
            cursor,
            total_len,
            slice_offset,
            slice_bytes,
            first_chunk,
            last_chunk,
            start_chunk + split,
            count - split,
            &right_cv,
            false,
        );
        left_ok && right_ok
    }

    Ok(walk(
        node_bytes,
        &mut cursor,
        total_len,
        slice_offset,
        slice_bytes,
        first_chunk,
        last_chunk,
        0,
        chunk_count,
        &root,
        true,
    ))
}
