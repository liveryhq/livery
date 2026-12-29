#[cfg(feature = "alloc")]
use alloc::vec::Vec;
use core::cmp::Ordering;

#[cfg(all(feature = "alloc", not(kani)))]
use crate::encode::encode_valid_into;
use crate::encode::{encode_int_bytes, write_head_bytes};
#[cfg(feature = "alloc")]
use crate::encode::{encode_valid_into_slice, measure_at_depth};
use crate::error::CodecError;
use crate::float::encode_float_bytes;
use crate::reader::Reader;
#[cfg(feature = "alloc")]
use crate::value::Value;
use crate::{
    MAJOR_ARRAY, MAJOR_BYTES, MAJOR_MAP, MAJOR_TEXT, MAJOR_UINT, MAX_DEPTH, canonical_key_cmp_bytes,
};

enum Sink<'a> {
    Slice {
        buf: &'a mut [u8],
        pos: usize,
    },
    #[cfg(all(feature = "alloc", not(kani)))]
    Vec(&'a mut Vec<u8>),
}

impl Sink<'_> {
    #[inline]
    fn reborrow(&mut self) -> Sink<'_> {
        match self {
            Self::Slice { buf, pos } => Sink::Slice { buf, pos: *pos },
            #[cfg(all(feature = "alloc", not(kani)))]
            Self::Vec(out) => Sink::Vec(out),
        }
    }

    #[inline]
    fn sync_from(&mut self, child_len: usize) {
        match self {
            Self::Slice { pos, .. } => *pos = child_len,
            #[cfg(all(feature = "alloc", not(kani)))]
            Self::Vec(_) => {}
        }
    }

    #[inline]
    fn len(&self) -> usize {
        match self {
            Self::Slice { pos, .. } => *pos,
            #[cfg(all(feature = "alloc", not(kani)))]
            Self::Vec(out) => out.len(),
        }
    }

    #[inline]
    fn as_slice(&self) -> &[u8] {
        match self {
            Self::Slice { buf, pos } => &buf[..*pos],
            #[cfg(all(feature = "alloc", not(kani)))]
            Self::Vec(out) => out.as_slice(),
        }
    }

    #[inline]
    fn truncate(&mut self, new_len: usize) {
        match self {
            Self::Slice { pos, .. } => *pos = new_len,
            #[cfg(all(feature = "alloc", not(kani)))]
            Self::Vec(out) => out.truncate(new_len),
        }
    }

    #[inline]
    fn push(&mut self, byte: u8) -> Result<(), CodecError> {
        match self {
            Self::Slice { buf, pos } => {
                let needed = pos.saturating_add(1);
                if needed > buf.len() {
                    return Err(CodecError::BufferTooSmall {
                        needed,
                        capacity: buf.len(),
                    });
                }
                buf[*pos] = byte;
                *pos = needed;
                Ok(())
            }
            #[cfg(all(feature = "alloc", not(kani)))]
            Self::Vec(out) => {
                out.push(byte);
                Ok(())
            }
        }
    }

    #[inline]
    fn extend_from_slice(&mut self, bytes: &[u8]) -> Result<(), CodecError> {
        match self {
            Self::Slice { buf, pos } => {
                let needed = pos.saturating_add(bytes.len());
                if needed > buf.len() {
                    return Err(CodecError::BufferTooSmall {
                        needed,
                        capacity: buf.len(),
                    });
                }
                buf[*pos..needed].copy_from_slice(bytes);
                *pos = needed;
                Ok(())
            }
            #[cfg(all(feature = "alloc", not(kani)))]
            Self::Vec(out) => {
                out.extend_from_slice(bytes);
                Ok(())
            }
        }
    }

    #[cfg(feature = "alloc")]
    #[inline]
    fn write_valid_value(
        &mut self,
        value: &Value,
        len: usize,
        max_sp: usize,
    ) -> Result<(), CodecError> {
        match self {
            Self::Slice { buf, pos } => {
                let needed = pos.saturating_add(len);
                if needed > buf.len() {
                    return Err(CodecError::BufferTooSmall {
                        needed,
                        capacity: buf.len(),
                    });
                }
                encode_valid_into_slice(value, max_sp, &mut buf[*pos..needed]);
                *pos = needed;
                Ok(())
            }
            #[cfg(not(kani))]
            Self::Vec(out) => {
                out.reserve(len);
                encode_valid_into(value, max_sp, out);
                Ok(())
            }
        }
    }
}

#[inline]
fn write_head_sink(major: u8, argument: u64, out: &mut Sink<'_>) -> Result<(), CodecError> {
    let (buf, len) = write_head_bytes(major, argument);
    out.extend_from_slice(&buf[..len])
}

#[inline]
fn write_float_sink(value: f64, out: &mut Sink<'_>) -> Result<(), CodecError> {
    let (buf, len) = encode_float_bytes(value);
    out.extend_from_slice(&buf[..len])
}

/// Zero-allocation streaming encoder that appends deterministic CBOR to a caller-owned
/// [`alloc::vec::Vec<u8>`] or fixed `&mut [u8]` slice.
///
/// Enforces RFC 8949 section 4.2.1 canonical encoding at write time: minimal integer
/// headers, shortest exact IEEE 754 floats, canonical `NaN` (`f97e00`), strict bytewise
/// map-key ordering and duplicate rejection, [`MAX_DEPTH`], and rollback on error.
pub struct Writer<'a> {
    out: Sink<'a>,
    start_len: usize,
    depth: usize,
    written: bool,
}

impl<'a> Writer<'a> {
    /// Create a single-item writer targeting the end of `out`.
    #[cfg(feature = "alloc")]
    #[inline]
    pub fn new(out: &'a mut Vec<u8>) -> Self {
        #[cfg(not(kani))]
        {
            let start_len = out.len();
            Self {
                out: Sink::Vec(out),
                start_len,
                depth: 0,
                written: false,
            }
        }
        #[cfg(kani)]
        {
            let _ = out;
            unreachable!("use Writer::new_slice under Kani");
        }
    }

    /// Create a single-item writer targeting the start of fixed slice `buf`.
    ///
    /// Returns [`CodecError::BufferTooSmall`] and resets [`Writer::bytes_written`] back
    /// to its pre-item checkpoint if an item does not fit (bytes beyond
    /// `bytes_written()` may have been used as scratch space). Available on pure `core`
    /// with no allocator.
    #[inline]
    pub fn new_slice(buf: &'a mut [u8]) -> Self {
        Self {
            out: Sink::Slice { buf, pos: 0 },
            start_len: 0,
            depth: 0,
            written: false,
        }
    }

    /// Return the number of bytes emitted by this writer so far.
    #[inline]
    pub fn bytes_written(&self) -> usize {
        self.out.len() - self.start_len
    }

    #[inline]
    fn ensure_slot(&self) -> Result<(), CodecError> {
        if self.written {
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 2,
            });
        }
        Ok(())
    }

    /// Consume the writer and confirm exactly one item was written.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::ContainerLengthMismatch`] when no item was written.
    pub fn finish(self) -> Result<(), CodecError> {
        self.finish_len().map(|_| ())
    }

    /// Consume the writer, confirm one item was written, and return bytes written.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::ContainerLengthMismatch`] when no item was written.
    pub fn finish_len(self) -> Result<usize, CodecError> {
        if !self.written {
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 0,
            });
        }
        Ok(self.bytes_written())
    }

    /// Write `null` (`0xf6`).
    pub fn write_null(&mut self) -> Result<(), CodecError> {
        self.ensure_slot()?;
        self.out.push(0xf6)?;
        self.written = true;
        Ok(())
    }

    /// Write a boolean (`0xf4` or `0xf5`).
    pub fn write_bool(&mut self, value: bool) -> Result<(), CodecError> {
        self.ensure_slot()?;
        self.out.push(if value { 0xf5 } else { 0xf4 })?;
        self.written = true;
        Ok(())
    }

    /// Write an unsigned 64-bit integer.
    pub fn write_u64(&mut self, value: u64) -> Result<(), CodecError> {
        self.ensure_slot()?;
        write_head_sink(MAJOR_UINT, value, &mut self.out)?;
        self.written = true;
        Ok(())
    }

    /// Write a signed 64-bit integer.
    pub fn write_i64(&mut self, value: i64) -> Result<(), CodecError> {
        self.write_i128(i128::from(value))
    }

    /// Write a CBOR integer within `-2^64 ..= 2^64 - 1`.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::IntegerOutOfRange`] if `value` falls outside 65 bits.
    pub fn write_i128(&mut self, value: i128) -> Result<(), CodecError> {
        self.ensure_slot()?;
        let (buf, len) = encode_int_bytes(value)?;
        self.out.extend_from_slice(&buf[..len])?;
        self.written = true;
        Ok(())
    }

    /// Write an IEEE 754 float in the shortest exact width, canonicalizing `NaN` to
    /// `f97e00`.
    pub fn write_f64(&mut self, value: f64) -> Result<(), CodecError> {
        self.ensure_slot()?;
        write_float_sink(value, &mut self.out)?;
        self.written = true;
        Ok(())
    }

    /// Write a definite-length byte string.
    pub fn write_bytes(&mut self, bytes: &[u8]) -> Result<(), CodecError> {
        self.ensure_slot()?;
        let checkpoint = self.out.len();
        write_head_sink(MAJOR_BYTES, bytes.len() as u64, &mut self.out)?;
        if let Err(err) = self.out.extend_from_slice(bytes) {
            self.out.truncate(checkpoint);
            return Err(err);
        }
        self.written = true;
        Ok(())
    }

    /// Write a definite-length UTF-8 text string.
    pub fn write_str(&mut self, text: &str) -> Result<(), CodecError> {
        self.ensure_slot()?;
        let checkpoint = self.out.len();
        write_head_sink(MAJOR_TEXT, text.len() as u64, &mut self.out)?;
        if let Err(err) = self.out.extend_from_slice(text.as_bytes()) {
            self.out.truncate(checkpoint);
            return Err(err);
        }
        self.written = true;
        Ok(())
    }

    /// Validate and write a [`Value`] at the current nesting depth.
    ///
    /// Leaves the buffer untouched if validation fails or capacity is insufficient.
    #[cfg(feature = "alloc")]
    pub fn write_value(&mut self, value: &Value) -> Result<(), CodecError> {
        self.ensure_slot()?;
        let (len, max_sp) = measure_at_depth(value, self.depth)?;
        self.out.write_valid_value(value, len, max_sp)?;
        self.written = true;
        Ok(())
    }

    /// Validate one raw canonical CBOR item via [`Reader`] and splice it verbatim into
    /// the output buffer.
    ///
    /// Note that validation errors from `raw` report [`CodecError::offset`] relative to
    /// `raw` (`0..raw.len()`), whereas [`MapWriter`] key-ordering errors report offsets
    /// relative to the destination buffer.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if `raw` does not contain exactly one canonically encoded
    /// CBOR item fitting within the remaining [`MAX_DEPTH`] budget or if the destination
    /// slice is too small.
    pub fn write_raw_item(&mut self, raw: &[u8]) -> Result<(), CodecError> {
        self.ensure_slot()?;
        let mut reader = Reader::with_depth(raw, self.depth);
        reader.skip_item()?;
        reader.finish()?;
        self.out.extend_from_slice(raw)?;
        self.written = true;
        Ok(())
    }

    fn finish_container(
        &mut self,
        checkpoint: usize,
        child_len: usize,
        expected: u64,
        actual: u64,
        result: Result<(), CodecError>,
    ) -> Result<(), CodecError> {
        self.out.sync_from(child_len);
        match result {
            Ok(()) if actual == expected => {
                self.written = true;
                Ok(())
            }
            Ok(()) => {
                self.out.truncate(checkpoint);
                Err(CodecError::ContainerLengthMismatch { expected, actual })
            }
            Err(err) => {
                self.out.truncate(checkpoint);
                Err(err)
            }
        }
    }

    /// Write a definite-length array of exactly `len` elements via `f`.
    ///
    /// Truncates the output buffer back to its pre-array checkpoint if `f` returns an
    /// error or writes fewer or more than `len` elements.
    pub fn write_array<F>(&mut self, len: u64, f: F) -> Result<(), CodecError>
    where
        F: FnOnce(&mut ArrayWriter<'_>) -> Result<(), CodecError>,
    {
        self.ensure_slot()?;
        if self.depth >= MAX_DEPTH {
            return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
        }
        let checkpoint = self.out.len();
        write_head_sink(MAJOR_ARRAY, len, &mut self.out)?;
        let mut arr = ArrayWriter {
            out: self.out.reborrow(),
            depth: self.depth + 1,
            expected: len,
            written: 0,
        };
        let result = f(&mut arr);
        let actual = arr.written;
        let child_len = arr.out.len();
        self.finish_container(checkpoint, child_len, len, actual, result)
    }

    /// Write a definite-length map of exactly `len` canonically ordered entries via `f`.
    ///
    /// Truncates the output buffer back to its pre-map checkpoint if `f` returns an
    /// error, emits unsorted or duplicate keys, or writes fewer or more than `len`
    /// entries.
    pub fn write_map<F>(&mut self, len: u64, f: F) -> Result<(), CodecError>
    where
        F: FnOnce(&mut MapWriter<'_>) -> Result<(), CodecError>,
    {
        self.ensure_slot()?;
        if self.depth >= MAX_DEPTH {
            return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
        }
        let checkpoint = self.out.len();
        write_head_sink(MAJOR_MAP, len, &mut self.out)?;
        let mut map = MapWriter {
            out: self.out.reborrow(),
            depth: self.depth + 1,
            expected: len,
            written: 0,
            prev_key_utf8_range: None,
        };
        let result = f(&mut map);
        let actual = map.written;
        let child_len = map.out.len();
        self.finish_container(checkpoint, child_len, len, actual, result)
    }
}

fn write_child_slot<F>(
    out: &mut Sink<'_>,
    depth: usize,
    checkpoint: usize,
    f: F,
) -> Result<(), CodecError>
where
    F: FnOnce(&mut Writer<'_>) -> Result<(), CodecError>,
{
    let start_len = out.len();
    let mut child = Writer {
        out: out.reborrow(),
        start_len,
        depth,
        written: false,
    };
    let result = f(&mut child);
    let child_written = child.written;
    let child_len = child.out.len();
    out.sync_from(child_len);
    match result {
        Ok(()) if child_written => Ok(()),
        Ok(()) => {
            out.truncate(checkpoint);
            Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 0,
            })
        }
        Err(err) => {
            out.truncate(checkpoint);
            Err(err)
        }
    }
}

/// Streaming writer for the elements of a definite-length CBOR array.
pub struct ArrayWriter<'a> {
    out: Sink<'a>,
    depth: usize,
    expected: u64,
    written: u64,
}

impl ArrayWriter<'_> {
    /// Return the declared element count of the array.
    #[inline]
    pub fn len(&self) -> u64 {
        self.expected
    }

    /// Return `true` when the declared element count is zero.
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.expected == 0
    }

    /// Return the number of elements still to be written.
    #[inline]
    pub fn remaining(&self) -> u64 {
        self.expected - self.written
    }

    /// Write one element using a child [`Writer`].
    ///
    /// Rolls back the output buffer to its pre-element checkpoint if `f` returns an
    /// error or fails to write exactly one item.
    pub fn write_item<F>(&mut self, f: F) -> Result<(), CodecError>
    where
        F: FnOnce(&mut Writer<'_>) -> Result<(), CodecError>,
    {
        if self.written >= self.expected {
            return Err(CodecError::ContainerLengthMismatch {
                expected: self.expected,
                actual: self.written + 1,
            });
        }
        let checkpoint = self.out.len();
        write_child_slot(&mut self.out, self.depth, checkpoint, f)?;
        self.written += 1;
        Ok(())
    }

    /// Write a `null` element.
    pub fn write_null(&mut self) -> Result<(), CodecError> {
        self.write_item(|w| w.write_null())
    }

    /// Write a boolean element.
    pub fn write_bool(&mut self, value: bool) -> Result<(), CodecError> {
        self.write_item(|w| w.write_bool(value))
    }

    /// Write an unsigned 64-bit integer element.
    pub fn write_u64(&mut self, value: u64) -> Result<(), CodecError> {
        self.write_item(|w| w.write_u64(value))
    }

    /// Write a signed 64-bit integer element.
    pub fn write_i64(&mut self, value: i64) -> Result<(), CodecError> {
        self.write_item(|w| w.write_i64(value))
    }

    /// Write a 65-bit CBOR integer element.
    pub fn write_i128(&mut self, value: i128) -> Result<(), CodecError> {
        self.write_item(|w| w.write_i128(value))
    }

    /// Write an IEEE 754 float element.
    pub fn write_f64(&mut self, value: f64) -> Result<(), CodecError> {
        self.write_item(|w| w.write_f64(value))
    }

    /// Write a byte string element.
    pub fn write_bytes(&mut self, bytes: &[u8]) -> Result<(), CodecError> {
        self.write_item(|w| w.write_bytes(bytes))
    }

    /// Write a UTF-8 text string element.
    pub fn write_str(&mut self, text: &str) -> Result<(), CodecError> {
        self.write_item(|w| w.write_str(text))
    }

    /// Write a [`Value`] element.
    #[cfg(feature = "alloc")]
    pub fn write_value(&mut self, value: &Value) -> Result<(), CodecError> {
        self.write_item(|w| w.write_value(value))
    }

    /// Validate and splice a raw canonical CBOR element.
    pub fn write_raw_item(&mut self, raw: &[u8]) -> Result<(), CodecError> {
        self.write_item(|w| w.write_raw_item(raw))
    }

    /// Write a nested definite-length array element.
    pub fn write_array<F>(&mut self, len: u64, f: F) -> Result<(), CodecError>
    where
        F: FnOnce(&mut ArrayWriter<'_>) -> Result<(), CodecError>,
    {
        self.write_item(|w| w.write_array(len, f))
    }

    /// Write a nested definite-length map element.
    pub fn write_map<F>(&mut self, len: u64, f: F) -> Result<(), CodecError>
    where
        F: FnOnce(&mut MapWriter<'_>) -> Result<(), CodecError>,
    {
        self.write_item(|w| w.write_map(len, f))
    }
}

/// Streaming writer for the entries of a definite-length CBOR map.
///
/// Tracks the previous key's UTF-8 payload as a `(start, end)` byte offset range inside
/// the output buffer, comparing length and UTF-8 bytes *before* mutating the buffer and
/// enforcing strict RFC 8949 section 4.2.1 canonical ordering with zero heap allocations.
pub struct MapWriter<'a> {
    out: Sink<'a>,
    depth: usize,
    expected: u64,
    written: u64,
    prev_key_utf8_range: Option<(usize, usize)>,
}

impl MapWriter<'_> {
    /// Return the declared entry count of the map.
    #[inline]
    pub fn len(&self) -> u64 {
        self.expected
    }

    /// Return `true` when the declared entry count is zero.
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.expected == 0
    }

    /// Return the number of entries still to be written.
    #[inline]
    pub fn remaining(&self) -> u64 {
        self.expected - self.written
    }

    /// Write one `(key, value)` entry after verifying `key` sorts strictly after the
    /// previous key in canonical encoded byte order.
    ///
    /// Checks key order before appending any bytes, and truncates the output buffer back
    /// to the pre-entry checkpoint on any value error.
    pub fn write_entry<F>(&mut self, key: &str, f: F) -> Result<(), CodecError>
    where
        F: FnOnce(&mut Writer<'_>) -> Result<(), CodecError>,
    {
        if self.written >= self.expected {
            return Err(CodecError::ContainerLengthMismatch {
                expected: self.expected,
                actual: self.written + 1,
            });
        }
        let checkpoint = self.out.len();
        if let Some((prev_start, prev_end)) = self.prev_key_utf8_range {
            let slice = self.out.as_slice();
            match canonical_key_cmp_bytes(key.as_bytes(), &slice[prev_start..prev_end]) {
                Ordering::Equal => {
                    return Err(CodecError::DuplicateMapKey { offset: checkpoint });
                }
                Ordering::Less => {
                    return Err(CodecError::MapKeysNotSorted { offset: checkpoint });
                }
                Ordering::Greater => {}
            }
        }

        write_head_sink(MAJOR_TEXT, key.len() as u64, &mut self.out)?;
        let key_utf8_start = self.out.len();
        if let Err(err) = self.out.extend_from_slice(key.as_bytes()) {
            self.out.truncate(checkpoint);
            return Err(err);
        }
        let key_utf8_end = self.out.len();

        write_child_slot(&mut self.out, self.depth, checkpoint, f)?;
        self.prev_key_utf8_range = Some((key_utf8_start, key_utf8_end));
        self.written += 1;
        Ok(())
    }

    /// Write a `(key, null)` entry.
    pub fn write_null(&mut self, key: &str) -> Result<(), CodecError> {
        self.write_entry(key, |w| w.write_null())
    }

    /// Write a `(key, bool)` entry.
    pub fn write_bool(&mut self, key: &str, value: bool) -> Result<(), CodecError> {
        self.write_entry(key, |w| w.write_bool(value))
    }

    /// Write a `(key, u64)` entry.
    pub fn write_u64(&mut self, key: &str, value: u64) -> Result<(), CodecError> {
        self.write_entry(key, |w| w.write_u64(value))
    }

    /// Write a `(key, i64)` entry.
    pub fn write_i64(&mut self, key: &str, value: i64) -> Result<(), CodecError> {
        self.write_entry(key, |w| w.write_i64(value))
    }

    /// Write a `(key, i128)` entry.
    pub fn write_i128(&mut self, key: &str, value: i128) -> Result<(), CodecError> {
        self.write_entry(key, |w| w.write_i128(value))
    }

    /// Write a `(key, f64)` entry.
    pub fn write_f64(&mut self, key: &str, value: f64) -> Result<(), CodecError> {
        self.write_entry(key, |w| w.write_f64(value))
    }

    /// Write a `(key, bytes)` entry.
    pub fn write_bytes(&mut self, key: &str, bytes: &[u8]) -> Result<(), CodecError> {
        self.write_entry(key, |w| w.write_bytes(bytes))
    }

    /// Write a `(key, str)` entry.
    pub fn write_str(&mut self, key: &str, text: &str) -> Result<(), CodecError> {
        self.write_entry(key, |w| w.write_str(text))
    }

    /// Write a `(key, Value)` entry.
    #[cfg(feature = "alloc")]
    pub fn write_value(&mut self, key: &str, value: &Value) -> Result<(), CodecError> {
        self.write_entry(key, |w| w.write_value(value))
    }

    /// Validate and splice a raw canonical CBOR value under `key`.
    pub fn write_raw_entry(&mut self, key: &str, raw: &[u8]) -> Result<(), CodecError> {
        self.write_entry(key, |w| w.write_raw_item(raw))
    }

    /// Write a `(key, array)` entry of exactly `len` elements.
    pub fn write_array<F>(&mut self, key: &str, len: u64, f: F) -> Result<(), CodecError>
    where
        F: FnOnce(&mut ArrayWriter<'_>) -> Result<(), CodecError>,
    {
        self.write_entry(key, |w| w.write_array(len, f))
    }

    /// Write a `(key, map)` entry of exactly `len` canonically ordered entries.
    pub fn write_map<F>(&mut self, key: &str, len: u64, f: F) -> Result<(), CodecError>
    where
        F: FnOnce(&mut MapWriter<'_>) -> Result<(), CodecError>,
    {
        self.write_entry(key, |w| w.write_map(len, f))
    }
}
