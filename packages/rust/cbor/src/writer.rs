use alloc::vec::Vec;
use core::cmp::Ordering;

use crate::encode::{encode_int_bytes, encode_valid_into, encoded_len_at_depth, write_head_bytes};
use crate::error::CodecError;
use crate::float::encode_float_bytes;
use crate::reader::Reader;
use crate::value::Value;
use crate::{MAJOR_ARRAY, MAJOR_BYTES, MAJOR_MAP, MAJOR_TEXT, MAJOR_UINT, MAX_DEPTH};

#[cfg(not(kani))]
struct Sink<'a>(&'a mut Vec<u8>);

#[cfg(not(kani))]
impl<'a> Sink<'a> {
    #[inline]
    fn from_vec(out: &'a mut Vec<u8>) -> Self {
        Self(out)
    }

    #[inline]
    fn reborrow(&mut self) -> Sink<'_> {
        Sink(self.0)
    }

    #[inline]
    fn len(&self) -> usize {
        self.0.len()
    }

    #[inline]
    fn as_slice(&self) -> &[u8] {
        self.0.as_slice()
    }

    #[inline]
    fn truncate(&mut self, len: usize) {
        self.0.truncate(len);
    }

    #[inline]
    fn push(&mut self, byte: u8) {
        self.0.push(byte);
    }

    #[inline]
    fn extend_from_slice(&mut self, bytes: &[u8]) {
        self.0.extend_from_slice(bytes);
    }

    #[inline]
    fn write_valid_value(&mut self, value: &Value, len: usize) {
        self.0.reserve(len);
        encode_valid_into(value, self.0);
    }
}

#[cfg(not(kani))]
#[inline]
pub(crate) fn cmp_key_bytes(lhs: &[u8], rhs: &[u8]) -> Ordering {
    lhs.cmp(rhs)
}

#[cfg(kani)]
enum Sink<'a> {
    Unused(core::marker::PhantomData<&'a mut Vec<u8>>),
    Stack {
        buf: &'a mut [u8; 16],
        len: &'a mut usize,
    },
}

#[cfg(kani)]
impl<'a> Sink<'a> {
    #[inline]
    fn from_vec(_out: &'a mut Vec<u8>) -> Self {
        Self::Unused(core::marker::PhantomData)
    }

    #[inline]
    fn from_stack(buf: &'a mut [u8; 16], len: &'a mut usize) -> Self {
        Self::Stack { buf, len }
    }

    #[inline]
    fn reborrow(&mut self) -> Sink<'_> {
        match self {
            Self::Unused(_) => Sink::Unused(core::marker::PhantomData),
            Self::Stack { buf, len } => Sink::Stack { buf, len },
        }
    }

    #[inline]
    fn len(&self) -> usize {
        match self {
            Self::Unused(_) => unreachable!("Vec sink is unreachable under Kani"),
            Self::Stack { len, .. } => **len,
        }
    }

    #[inline]
    fn as_slice(&self) -> &[u8] {
        match self {
            Self::Unused(_) => unreachable!("Vec sink is unreachable under Kani"),
            Self::Stack { buf, len } => &buf[..**len],
        }
    }

    #[inline]
    fn truncate(&mut self, new_len: usize) {
        match self {
            Self::Unused(_) => unreachable!("Vec sink is unreachable under Kani"),
            Self::Stack { len, .. } => **len = new_len,
        }
    }

    #[inline]
    fn push(&mut self, byte: u8) {
        match self {
            Self::Unused(_) => unreachable!("Vec sink is unreachable under Kani"),
            Self::Stack { buf, len } => {
                buf[**len] = byte;
                **len += 1;
            }
        }
    }

    #[inline]
    fn extend_from_slice(&mut self, bytes: &[u8]) {
        match self {
            Self::Unused(_) => unreachable!("Vec sink is unreachable under Kani"),
            Self::Stack { buf, len } => {
                let start = **len;
                let n = bytes.len();
                let mut idx = 0;
                while idx < n {
                    buf[start + idx] = bytes[idx];
                    idx += 1;
                }
                **len = start + n;
            }
        }
    }

    #[inline]
    fn write_valid_value(&mut self, _value: &Value, _len: usize) {
        unreachable!("write_value is not used under Kani");
    }
}

#[cfg(kani)]
pub(crate) fn cmp_key_bytes(lhs: &[u8], rhs: &[u8]) -> Ordering {
    let min_len = lhs.len().min(rhs.len());
    let mut idx = 0;
    while idx < min_len {
        if lhs[idx] < rhs[idx] {
            return Ordering::Less;
        }
        if lhs[idx] > rhs[idx] {
            return Ordering::Greater;
        }
        idx += 1;
    }
    lhs.len().cmp(&rhs.len())
}

#[inline]
fn write_head_sink(major: u8, argument: u64, out: &mut Sink<'_>) {
    let (buf, len) = write_head_bytes(major, argument);
    out.extend_from_slice(&buf[..len]);
}

#[inline]
fn write_float_sink(value: f64, out: &mut Sink<'_>) {
    let (buf, len) = encode_float_bytes(value);
    out.extend_from_slice(&buf[..len]);
}

/// Zero-allocation streaming encoder that appends deterministic CBOR to a caller-owned
/// [`Vec<u8>`].
///
/// Enforces RFC 8949 section 4.2.1 canonical encoding at write time: minimal integer
/// headers, shortest exact IEEE 754 floats, canonical `NaN` (`f97e00`), strict bytewise
/// map-key ordering and duplicate rejection, [`MAX_DEPTH`], and rollback on error.
pub struct Writer<'a> {
    out: Sink<'a>,
    depth: usize,
    written: bool,
}

impl<'a> Writer<'a> {
    /// Create a single-item writer targeting the end of `out`.
    #[inline]
    pub fn new(out: &'a mut Vec<u8>) -> Self {
        Self {
            out: Sink::from_vec(out),
            depth: 0,
            written: false,
        }
    }

    #[cfg(kani)]
    #[inline]
    pub(crate) fn new_stack(buf: &'a mut [u8; 16], len: &'a mut usize) -> Self {
        Self {
            out: Sink::from_stack(buf, len),
            depth: 0,
            written: false,
        }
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
        if !self.written {
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 0,
            });
        }
        Ok(())
    }

    /// Write `null` (`0xf6`).
    pub fn write_null(&mut self) -> Result<(), CodecError> {
        self.ensure_slot()?;
        self.out.push(0xf6);
        self.written = true;
        Ok(())
    }

    /// Write a boolean (`0xf4` or `0xf5`).
    pub fn write_bool(&mut self, value: bool) -> Result<(), CodecError> {
        self.ensure_slot()?;
        self.out.push(if value { 0xf5 } else { 0xf4 });
        self.written = true;
        Ok(())
    }

    /// Write an unsigned 64-bit integer.
    pub fn write_u64(&mut self, value: u64) -> Result<(), CodecError> {
        self.ensure_slot()?;
        write_head_sink(MAJOR_UINT, value, &mut self.out);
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
        self.out.extend_from_slice(&buf[..len]);
        self.written = true;
        Ok(())
    }

    /// Write an IEEE 754 float in the shortest exact width, canonicalizing `NaN` to
    /// `f97e00`.
    pub fn write_f64(&mut self, value: f64) -> Result<(), CodecError> {
        self.ensure_slot()?;
        write_float_sink(value, &mut self.out);
        self.written = true;
        Ok(())
    }

    /// Write a definite-length byte string.
    pub fn write_bytes(&mut self, bytes: &[u8]) -> Result<(), CodecError> {
        self.ensure_slot()?;
        write_head_sink(MAJOR_BYTES, bytes.len() as u64, &mut self.out);
        self.out.extend_from_slice(bytes);
        self.written = true;
        Ok(())
    }

    /// Write a definite-length UTF-8 text string.
    pub fn write_str(&mut self, text: &str) -> Result<(), CodecError> {
        self.ensure_slot()?;
        write_head_sink(MAJOR_TEXT, text.len() as u64, &mut self.out);
        self.out.extend_from_slice(text.as_bytes());
        self.written = true;
        Ok(())
    }

    /// Validate and write a [`Value`] at the current nesting depth.
    ///
    /// Leaves the buffer untouched if validation fails.
    pub fn write_value(&mut self, value: &Value) -> Result<(), CodecError> {
        self.ensure_slot()?;
        let len = encoded_len_at_depth(value, self.depth)?;
        self.out.write_valid_value(value, len);
        self.written = true;
        Ok(())
    }

    /// Validate one raw canonical CBOR item via [`Reader`] and splice it verbatim into
    /// the output buffer.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if `raw` does not contain exactly one canonically encoded
    /// CBOR item fitting within the remaining [`MAX_DEPTH`] budget.
    pub fn write_raw_item(&mut self, raw: &[u8]) -> Result<(), CodecError> {
        self.ensure_slot()?;
        let mut reader = Reader::with_depth(raw, self.depth);
        reader.skip_item()?;
        reader.finish()?;
        self.out.extend_from_slice(raw);
        self.written = true;
        Ok(())
    }

    fn finish_container(
        &mut self,
        checkpoint: usize,
        expected: u64,
        actual: u64,
        result: Result<(), CodecError>,
    ) -> Result<(), CodecError> {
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
        write_head_sink(MAJOR_ARRAY, len, &mut self.out);
        let mut arr = ArrayWriter {
            out: self.out.reborrow(),
            depth: self.depth + 1,
            expected: len,
            written: 0,
        };
        let result = f(&mut arr);
        let actual = arr.written;
        self.finish_container(checkpoint, len, actual, result)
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
        write_head_sink(MAJOR_MAP, len, &mut self.out);
        let mut map = MapWriter {
            out: self.out.reborrow(),
            depth: self.depth + 1,
            expected: len,
            written: 0,
            prev_key_range: None,
        };
        let result = f(&mut map);
        let actual = map.written;
        self.finish_container(checkpoint, len, actual, result)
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
    let mut child = Writer {
        out: out.reborrow(),
        depth,
        written: false,
    };
    let result = f(&mut child);
    let child_written = child.written;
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
/// Tracks the previous key as a `(start, end)` byte offset range inside the output
/// buffer, enforcing strict RFC 8949 section 4.2.1 canonical ordering and duplicate
/// rejection with zero heap allocations even if the underlying `Vec` reallocates.
pub struct MapWriter<'a> {
    out: Sink<'a>,
    depth: usize,
    expected: u64,
    written: u64,
    prev_key_range: Option<(usize, usize)>,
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
    /// Truncates the output buffer back to the pre-entry checkpoint on any ordering,
    /// duplicate, or value error.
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
        write_head_sink(MAJOR_TEXT, key.len() as u64, &mut self.out);
        self.out.extend_from_slice(key.as_bytes());
        let key_end = self.out.len();

        if let Some((prev_start, prev_end)) = self.prev_key_range {
            let slice = self.out.as_slice();
            match cmp_key_bytes(&slice[checkpoint..key_end], &slice[prev_start..prev_end]) {
                Ordering::Equal => {
                    self.out.truncate(checkpoint);
                    return Err(CodecError::DuplicateMapKey { offset: checkpoint });
                }
                Ordering::Less => {
                    self.out.truncate(checkpoint);
                    return Err(CodecError::MapKeysNotSorted { offset: checkpoint });
                }
                Ordering::Greater => {}
            }
        }

        write_child_slot(&mut self.out, self.depth, checkpoint, f)?;
        self.prev_key_range = Some((checkpoint, key_end));
        self.written += 1;
        Ok(())
    }
}
