use core::cmp::Ordering;

use crate::encode::{encode_int_bytes, write_head_bytes};
use crate::error::{CodecError, ItemKind};
use crate::float::encode_float_bytes;
use crate::{
    MAJOR_ARRAY, MAJOR_BYTES, MAJOR_MAP, MAJOR_TEXT, MAJOR_UINT, MAX_DEPTH,
    const_canonical_key_cmp_bytes,
};

#[derive(Copy, Clone)]
struct ConstFrame {
    remaining: u64,
    is_map: bool,
    expecting_key: bool,
    prev_key_start: usize,
    prev_key_len: usize,
    has_prev_key: bool,
}

const EMPTY_FRAME: ConstFrame = ConstFrame {
    remaining: 0,
    is_map: false,
    expecting_key: false,
    prev_key_start: 0,
    prev_key_len: 0,
    has_prev_key: false,
};

#[inline]
const fn check(res: Result<(), CodecError>) {
    if res.is_err() {
        panic!("ConstWriter error");
    }
}

macro_rules! const_try {
    ($expr:expr) => {
        match $expr {
            Ok(val) => val,
            Err(err) => return Err(err),
        }
    };
}

/// Compile-time (`const fn`) and zero-allocation deterministic CBOR encoder.
///
/// Builds a single canonical RFC 8949 section 4.2.1 CBOR item inside an owned
/// `[u8; CAP]` buffer with an inline frame stack of depth `DEPTH.min(MAX_DEPTH)`.
/// Every `try_*` method returns a [`CodecError`] without mutating `self` on failure;
/// the chainable counterparts panic at compile time (or runtime) on violation.
///
/// # Examples
///
/// ```
/// use livery_cbor::ConstWriter;
///
/// const LEN: usize = ConstWriter::<32>::new()
///     .begin_map(2)
///     .key("z")
///     .u64(1)
///     .key("aa")
///     .str("ok")
///     .finish_len();
/// const FRAME: [u8; LEN] = ConstWriter::<LEN>::new()
///     .begin_map(2)
///     .key("z")
///     .u64(1)
///     .key("aa")
///     .str("ok")
///     .finish_array();
/// assert_eq!(FRAME, [0xa2, 0x61, 0x7a, 0x01, 0x62, 0x61, 0x61, 0x62, 0x6f, 0x6b]);
/// ```
pub struct ConstWriter<const CAP: usize, const DEPTH: usize = 16> {
    buf: [u8; CAP],
    len: usize,
    stack: [ConstFrame; DEPTH],
    sp: usize,
    written: bool,
}

impl<const CAP: usize, const DEPTH: usize> Default for ConstWriter<CAP, DEPTH> {
    #[inline]
    fn default() -> Self {
        Self::new()
    }
}

impl<const CAP: usize, const DEPTH: usize> ConstWriter<CAP, DEPTH> {
    /// Create a new empty encoder.
    #[inline]
    pub const fn new() -> Self {
        Self {
            buf: [0; CAP],
            len: 0,
            stack: [EMPTY_FRAME; DEPTH],
            sp: 0,
            written: false,
        }
    }

    /// Return the number of bytes written so far.
    #[inline]
    pub const fn bytes_written(&self) -> usize {
        self.len
    }

    /// Return the bytes written so far as a slice.
    #[inline]
    pub const fn as_slice(&self) -> &[u8] {
        self.buf.split_at(self.len).0
    }

    #[inline]
    const fn depth_limit() -> usize {
        if DEPTH < MAX_DEPTH { DEPTH } else { MAX_DEPTH }
    }

    #[inline]
    const fn prepare_value_slot(&self) -> Result<(), CodecError> {
        if self.sp > 0 {
            let frame = self.stack[self.sp - 1];
            if frame.is_map && frame.expecting_key {
                return Err(CodecError::MapKeyNotText { offset: self.len });
            }
        } else if self.written {
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 2,
            });
        }
        Ok(())
    }

    #[inline]
    const fn finish_value_slot(&mut self) {
        if self.sp == 0 {
            self.written = true;
            return;
        }
        while self.sp > 0 {
            let idx = self.sp - 1;
            self.stack[idx].remaining -= 1;
            if self.stack[idx].remaining > 0 {
                if self.stack[idx].is_map {
                    self.stack[idx].expecting_key = true;
                }
                return;
            }
            self.sp -= 1;
        }
        self.written = true;
    }

    #[inline]
    const fn copy_raw(&mut self, src: &[u8]) {
        let mut i = 0;
        while i < src.len() {
            self.buf[self.len + i] = src[i];
            i += 1;
        }
        self.len += src.len();
    }

    #[inline]
    const fn write_atomic(&mut self, bytes: &[u8]) -> Result<(), CodecError> {
        let needed = self.len.saturating_add(bytes.len());
        if needed > CAP {
            return Err(CodecError::BufferTooSmall {
                needed,
                capacity: CAP,
            });
        }
        self.copy_raw(bytes);
        Ok(())
    }

    #[inline]
    const fn write_two_atomic(&mut self, head: &[u8], body: &[u8]) -> Result<(), CodecError> {
        let total = head.len().saturating_add(body.len());
        let needed = self.len.saturating_add(total);
        if needed > CAP {
            return Err(CodecError::BufferTooSmall {
                needed,
                capacity: CAP,
            });
        }
        self.copy_raw(head);
        self.copy_raw(body);
        Ok(())
    }

    /// Encode `null` (`0xf6`).
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::MapKeyNotText`] if a map key is expected,
    /// [`CodecError::ContainerLengthMismatch`] if a top-level item was already written,
    /// or [`CodecError::BufferTooSmall`] if `CAP` cannot hold the byte.
    pub const fn try_null(&mut self) -> Result<(), CodecError> {
        const_try!(self.prepare_value_slot());
        const_try!(self.write_atomic(&[0xf6]));
        self.finish_value_slot();
        Ok(())
    }

    /// Encode `false` (`0xf4`) or `true` (`0xf5`).
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] on slot mismatch or insufficient capacity.
    pub const fn try_bool(&mut self, value: bool) -> Result<(), CodecError> {
        const_try!(self.prepare_value_slot());
        let byte = if value { 0xf5 } else { 0xf4 };
        const_try!(self.write_atomic(&[byte]));
        self.finish_value_slot();
        Ok(())
    }

    /// Encode an unsigned integer (`0 ..= 2^64 - 1`).
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] on slot mismatch or insufficient capacity.
    pub const fn try_u64(&mut self, value: u64) -> Result<(), CodecError> {
        const_try!(self.prepare_value_slot());
        let (buf, len) = write_head_bytes(MAJOR_UINT, value);
        const_try!(self.write_atomic(buf.split_at(len).0));
        self.finish_value_slot();
        Ok(())
    }

    /// Encode a signed 64-bit integer.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] on slot mismatch or insufficient capacity.
    pub const fn try_i64(&mut self, value: i64) -> Result<(), CodecError> {
        self.try_i128(value as i128)
    }

    /// Encode an integer in `-2^64 ..= 2^64 - 1`.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::IntegerOutOfRange`] outside `-2^64 ..= 2^64 - 1`, or
    /// [`CodecError`] on slot mismatch or insufficient capacity.
    pub const fn try_i128(&mut self, value: i128) -> Result<(), CodecError> {
        const_try!(self.prepare_value_slot());
        let (buf, len) = const_try!(encode_int_bytes(value));
        const_try!(self.write_atomic(buf.split_at(len).0));
        self.finish_value_slot();
        Ok(())
    }

    /// Encode an IEEE 754 float in its shortest exact width (canonical `NaN` `f97e00`).
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] on slot mismatch or insufficient capacity.
    pub const fn try_f64(&mut self, value: f64) -> Result<(), CodecError> {
        const_try!(self.prepare_value_slot());
        let (buf, len) = encode_float_bytes(value);
        const_try!(self.write_atomic(buf.split_at(len).0));
        self.finish_value_slot();
        Ok(())
    }

    /// Encode a definite-length byte string (major type 2).
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] on slot mismatch or insufficient capacity.
    pub const fn try_bytes(&mut self, bytes: &[u8]) -> Result<(), CodecError> {
        const_try!(self.prepare_value_slot());
        let (buf, len) = write_head_bytes(MAJOR_BYTES, bytes.len() as u64);
        const_try!(self.write_two_atomic(buf.split_at(len).0, bytes));
        self.finish_value_slot();
        Ok(())
    }

    /// Encode a definite-length UTF-8 text string (major type 3).
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] on slot mismatch or insufficient capacity.
    pub const fn try_str(&mut self, text: &str) -> Result<(), CodecError> {
        const_try!(self.prepare_value_slot());
        let bytes = text.as_bytes();
        let (buf, len) = write_head_bytes(MAJOR_TEXT, bytes.len() as u64);
        const_try!(self.write_two_atomic(buf.split_at(len).0, bytes));
        self.finish_value_slot();
        Ok(())
    }

    const fn try_begin_container(
        &mut self,
        major: u8,
        len: u64,
        is_map: bool,
    ) -> Result<(), CodecError> {
        const_try!(self.prepare_value_slot());
        let limit = Self::depth_limit();
        if self.sp >= limit {
            return Err(CodecError::MaxDepthExceeded { limit });
        }
        let (buf, hdr_len) = write_head_bytes(major, len);
        const_try!(self.write_atomic(buf.split_at(hdr_len).0));
        if len == 0 {
            self.finish_value_slot();
        } else {
            self.stack[self.sp] = ConstFrame {
                remaining: len,
                is_map,
                expecting_key: is_map,
                prev_key_start: 0,
                prev_key_len: 0,
                has_prev_key: false,
            };
            self.sp += 1;
        }
        Ok(())
    }

    /// Begin a definite-length array containing `len` items.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::MaxDepthExceeded`] when nesting would exceed
    /// `DEPTH.min(MAX_DEPTH)`, or [`CodecError`] on slot mismatch or insufficient
    /// capacity.
    pub const fn try_begin_array(&mut self, len: u64) -> Result<(), CodecError> {
        self.try_begin_container(MAJOR_ARRAY, len, false)
    }

    /// Begin a definite-length map containing `len` key-value pairs.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::MaxDepthExceeded`] when nesting would exceed
    /// `DEPTH.min(MAX_DEPTH)`, or [`CodecError`] on slot mismatch or insufficient
    /// capacity.
    pub const fn try_begin_map(&mut self, len: u64) -> Result<(), CodecError> {
        self.try_begin_container(MAJOR_MAP, len, true)
    }

    /// Emit the next canonical text key for the innermost open map.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::UnexpectedKind`] if no map key is expected,
    /// [`CodecError::DuplicateMapKey`] or [`CodecError::MapKeysNotSorted`] on ordering
    /// violations, or [`CodecError::BufferTooSmall`] if `CAP` cannot hold the key.
    pub const fn try_key(&mut self, key: &str) -> Result<(), CodecError> {
        if self.sp == 0 {
            return Err(CodecError::UnexpectedKind {
                expected: ItemKind::Map,
                found: ItemKind::Text,
                offset: self.len,
            });
        }
        let idx = self.sp - 1;
        let frame = self.stack[idx];
        if !frame.is_map || !frame.expecting_key {
            return Err(CodecError::UnexpectedKind {
                expected: ItemKind::Map,
                found: ItemKind::Text,
                offset: self.len,
            });
        }
        let key_bytes = key.as_bytes();
        if frame.has_prev_key {
            let tail = self.buf.split_at(frame.prev_key_start).1;
            let prev = tail.split_at(frame.prev_key_len).0;
            match const_canonical_key_cmp_bytes(prev, key_bytes) {
                Ordering::Less => {}
                Ordering::Equal => {
                    return Err(CodecError::DuplicateMapKey { offset: self.len });
                }
                Ordering::Greater => {
                    return Err(CodecError::MapKeysNotSorted { offset: self.len });
                }
            }
        }
        let (buf, hdr_len) = write_head_bytes(MAJOR_TEXT, key_bytes.len() as u64);
        let key_offset = self.len + hdr_len;
        const_try!(self.write_two_atomic(buf.split_at(hdr_len).0, key_bytes));
        self.stack[idx].prev_key_start = key_offset;
        self.stack[idx].prev_key_len = key_bytes.len();
        self.stack[idx].has_prev_key = true;
        self.stack[idx].expecting_key = false;
        Ok(())
    }

    /// Consume the writer and return `(buffer, bytes_written)` after confirming that
    /// exactly one complete top-level item was written.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::ContainerLengthMismatch`] when a container remains open or
    /// no top-level item was written.
    pub const fn try_finish(self) -> Result<([u8; CAP], usize), CodecError> {
        if self.sp > 0 {
            return Err(CodecError::ContainerLengthMismatch {
                expected: self.stack[self.sp - 1].remaining,
                actual: 0,
            });
        }
        if !self.written {
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 0,
            });
        }
        Ok((self.buf, self.len))
    }

    /// Consume the writer and return the buffer when it was filled to exact length `CAP`.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::ContainerLengthMismatch`] if the item is incomplete, or
    /// [`CodecError::UnexpectedByteLength`] when `bytes_written() != CAP`.
    pub const fn try_finish_array(self) -> Result<[u8; CAP], CodecError> {
        let (buf, len) = const_try!(self.try_finish());
        if len != CAP {
            return Err(CodecError::UnexpectedByteLength {
                expected: CAP,
                actual: len,
                offset: len,
            });
        }
        Ok(buf)
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_null`].
    pub const fn null(mut self) -> Self {
        check(self.try_null());
        self
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_bool`].
    pub const fn bool(mut self, value: bool) -> Self {
        check(self.try_bool(value));
        self
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_u64`].
    pub const fn u64(mut self, value: u64) -> Self {
        check(self.try_u64(value));
        self
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_i64`].
    pub const fn i64(mut self, value: i64) -> Self {
        check(self.try_i64(value));
        self
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_i128`].
    pub const fn i128(mut self, value: i128) -> Self {
        check(self.try_i128(value));
        self
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_f64`].
    pub const fn f64(mut self, value: f64) -> Self {
        check(self.try_f64(value));
        self
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_bytes`].
    pub const fn bytes(mut self, bytes: &[u8]) -> Self {
        check(self.try_bytes(bytes));
        self
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_str`].
    pub const fn str(mut self, text: &str) -> Self {
        check(self.try_str(text));
        self
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_begin_array`].
    pub const fn begin_array(mut self, len: u64) -> Self {
        check(self.try_begin_array(len));
        self
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_begin_map`].
    pub const fn begin_map(mut self, len: u64) -> Self {
        check(self.try_begin_map(len));
        self
    }

    /// Chainable `const fn` wrapper around [`ConstWriter::try_key`].
    pub const fn key(mut self, key: &str) -> Self {
        check(self.try_key(key));
        self
    }

    /// Consume the writer and return `(buffer, bytes_written)`, panicking on error.
    pub const fn finish(self) -> ([u8; CAP], usize) {
        match self.try_finish() {
            Ok(out) => out,
            Err(_) => panic!("ConstWriter error"),
        }
    }

    /// Consume the writer and return the exact encoded byte length, panicking on error.
    pub const fn finish_len(self) -> usize {
        self.finish().1
    }

    /// Consume the writer and return the exact-sized `[u8; CAP]` array, panicking on error.
    pub const fn finish_array(self) -> [u8; CAP] {
        match self.try_finish_array() {
            Ok(buf) => buf,
            Err(_) => panic!("ConstWriter error"),
        }
    }
}
