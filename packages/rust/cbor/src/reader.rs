#[cfg(kani)]
use crate::decode::SimpleOrInt;
use crate::decode::{Decoder, SimpleScalar, StepItem, valid_utf8_as_str, validate_utf8};
use crate::error::{CodecError, ItemKind};
use crate::{
    MAJOR_ARRAY, MAJOR_BYTES, MAJOR_MAP, MAJOR_NINT, MAJOR_SIMPLE, MAJOR_TAG, MAJOR_TEXT,
    MAJOR_UINT, MAX_DEPTH,
};

#[derive(Copy, Clone)]
enum SkipFrame<'a> {
    Array { remaining: u64 },
    Map { remaining: u64, prev_key: &'a [u8] },
}

fn kind_of_simple(scalar: SimpleScalar) -> ItemKind {
    match scalar {
        SimpleScalar::Null => ItemKind::Null,
        SimpleScalar::Bool(_) => ItemKind::Bool,
        SimpleScalar::Float(_) => ItemKind::Float,
    }
}

fn kind_of_major(major: u8) -> ItemKind {
    match major {
        MAJOR_UINT | MAJOR_NINT => ItemKind::Int,
        MAJOR_BYTES => ItemKind::Bytes,
        MAJOR_TEXT => ItemKind::Text,
        MAJOR_ARRAY => ItemKind::Array,
        _ => ItemKind::Map,
    }
}

fn read_kind_after_head(
    dec: &mut Decoder<'_>,
    major: u8,
    info: u8,
    offset: usize,
) -> Result<ItemKind, CodecError> {
    if major == MAJOR_SIMPLE {
        return dec.decode_simple(info, offset).map(kind_of_simple);
    }
    let arg = dec.take_argument(major, info, offset)?;
    if major == MAJOR_TAG {
        return Err(CodecError::TagRefused { tag: arg, offset });
    }
    Ok(kind_of_major(major))
}

fn read_item_kind(dec: &mut Decoder<'_>) -> Result<ItemKind, CodecError> {
    let offset = dec.pos();
    let head = dec.take_byte()?;
    read_kind_after_head(dec, head >> 5, head & 0x1f, offset)
}

fn unexpected_after_head(
    dec: &mut Decoder<'_>,
    major: u8,
    info: u8,
    offset: usize,
    expected: ItemKind,
) -> CodecError {
    match read_kind_after_head(dec, major, info, offset) {
        Ok(found) => CodecError::UnexpectedKind {
            expected,
            found,
            offset,
        },
        Err(err) => err,
    }
}

fn scan_raw_item(dec: &mut Decoder<'_>, base_depth: usize) -> Result<(), CodecError> {
    let first_frame = match dec.next_item(base_depth)? {
        StepItem::Scalar(_) | StepItem::Bytes(_) | StepItem::Text(_) => return Ok(()),
        StepItem::ArrayStart { count: 0, .. } => return Ok(()),
        StepItem::MapStart { count: 0, .. } => return Ok(()),
        StepItem::ArrayStart { count, .. } => SkipFrame::Array { remaining: count },
        StepItem::MapStart {
            count,
            first_key_encoded,
            ..
        } => SkipFrame::Map {
            remaining: count,
            prev_key: first_key_encoded,
        },
    };
    scan_raw_container(dec, base_depth, first_frame)
}

fn scan_raw_container<'a>(
    dec: &mut Decoder<'a>,
    base_depth: usize,
    first_frame: SkipFrame<'a>,
) -> Result<(), CodecError> {
    let mut stack = [SkipFrame::Array { remaining: 0 }; MAX_DEPTH];
    stack[0] = first_frame;
    let mut sp: usize = 1;

    loop {
        let pushed = match dec.next_item(base_depth + sp)? {
            StepItem::Scalar(_) | StepItem::Bytes(_) | StepItem::Text(_) => false,
            StepItem::ArrayStart { count: 0, .. } => false,
            StepItem::MapStart { count: 0, .. } => false,
            StepItem::ArrayStart { count, .. } => {
                stack[sp] = SkipFrame::Array { remaining: count };
                sp += 1;
                true
            }
            StepItem::MapStart {
                count,
                first_key_encoded,
                ..
            } => {
                stack[sp] = SkipFrame::Map {
                    remaining: count,
                    prev_key: first_key_encoded,
                };
                sp += 1;
                true
            }
        };
        if pushed {
            continue;
        }

        loop {
            match &mut stack[sp - 1] {
                SkipFrame::Array { remaining } => {
                    *remaining -= 1;
                    if *remaining > 0 {
                        break;
                    }
                    sp -= 1;
                }
                SkipFrame::Map {
                    remaining,
                    prev_key,
                } => {
                    *remaining -= 1;
                    if *remaining > 0 {
                        let (encoded_key, _) = dec.read_next_map_key_slices(prev_key)?;
                        *prev_key = encoded_key;
                        break;
                    }
                    sp -= 1;
                }
            }
            if sp == 0 {
                return Ok(());
            }
        }
    }
}

/// Zero-copy, zero-allocation pull cursor over deterministically encoded CBOR bytes.
///
/// Every getter validates RFC 8949 section 4.2.1 canonical rules without allocating on
/// the heap. Byte and text getters borrow directly from the backing slice `'a`.
pub struct Reader<'a> {
    dec: Decoder<'a>,
    depth: usize,
    ready: bool,
    incomplete: bool,
}

impl<'a> Reader<'a> {
    /// Create a cursor positioned at the start of `buf`.
    #[inline]
    pub fn new(buf: &'a [u8]) -> Self {
        Self::with_depth(buf, 0)
    }

    #[inline]
    pub(crate) fn with_depth(buf: &'a [u8], depth: usize) -> Self {
        Self {
            dec: Decoder::new(buf),
            depth,
            ready: true,
            incomplete: false,
        }
    }

    /// Return the unconsumed byte slice remaining in the input buffer.
    #[inline]
    pub fn remaining(&self) -> &'a [u8] {
        self.dec.remaining_slice()
    }

    /// Return `true` when no unconsumed bytes remain.
    #[inline]
    pub fn is_eof(&self) -> bool {
        self.dec.remaining() == 0
    }

    #[inline]
    fn ensure_ready(&self) -> Result<(), CodecError> {
        if self.incomplete || !self.ready {
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 0,
            });
        }
        Ok(())
    }

    /// Inspect and validate the header of the next item without advancing the cursor.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] when no item is expected, the input is truncated, or the
    /// next item header violates deterministic encoding rules.
    pub fn peek_kind(&self) -> Result<ItemKind, CodecError> {
        self.ensure_ready()?;
        let mut tmp = self.dec;
        read_item_kind(&mut tmp)
    }

    /// Consume the cursor and confirm exactly one item was read with no trailing bytes.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::Truncated`] on empty input,
    /// [`CodecError::ContainerLengthMismatch`] when the item or a nested container was
    /// not completely consumed, or [`CodecError::TrailingBytes`] when bytes remain.
    pub fn finish(self) -> Result<(), CodecError> {
        if self.incomplete || self.ready {
            if self.ready && self.dec.pos() == 0 && self.dec.remaining() == 0 {
                return Err(CodecError::Truncated {
                    wanted: 1,
                    left: 0,
                    offset: 0,
                });
            }
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 0,
            });
        }
        if self.dec.remaining() != 0 {
            return Err(CodecError::TrailingBytes {
                offset: self.dec.pos(),
            });
        }
        Ok(())
    }

    /// Read a `null` item (`0xf6`).
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the next item is not `null` or is invalid.
    pub fn read_null(&mut self) -> Result<(), CodecError> {
        self.ensure_ready()?;
        let start = self.dec.pos();
        let head = self.dec.take_byte()?;
        if head == 0xf6 {
            self.ready = false;
            return Ok(());
        }
        let err =
            unexpected_after_head(&mut self.dec, head >> 5, head & 0x1f, start, ItemKind::Null);
        self.dec.set_pos(start);
        Err(err)
    }

    /// Read a boolean item (`0xf4` or `0xf5`).
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the next item is not a boolean or is invalid.
    pub fn read_bool(&mut self) -> Result<bool, CodecError> {
        self.ensure_ready()?;
        let start = self.dec.pos();
        let head = self.dec.take_byte()?;
        match head {
            0xf4 => {
                self.ready = false;
                Ok(false)
            }
            0xf5 => {
                self.ready = false;
                Ok(true)
            }
            _ => {
                let err = unexpected_after_head(
                    &mut self.dec,
                    head >> 5,
                    head & 0x1f,
                    start,
                    ItemKind::Bool,
                );
                self.dec.set_pos(start);
                Err(err)
            }
        }
    }

    /// Read a CBOR integer in `-2^64 ..= 2^64 - 1`.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the next item is not an integer or is invalid.
    pub fn read_i128(&mut self) -> Result<i128, CodecError> {
        self.ensure_ready()?;
        let start = self.dec.pos();
        let head = self.dec.take_byte()?;
        let major = head >> 5;
        let info = head & 0x1f;
        if major == MAJOR_UINT || major == MAJOR_NINT {
            match self.dec.take_argument(major, info, start) {
                Ok(argument) => {
                    self.ready = false;
                    let value = if major == MAJOR_UINT {
                        i128::from(argument)
                    } else {
                        -1_i128 - i128::from(argument)
                    };
                    Ok(value)
                }
                Err(err) => {
                    self.dec.set_pos(start);
                    Err(err)
                }
            }
        } else {
            let err = unexpected_after_head(&mut self.dec, major, info, start, ItemKind::Int);
            self.dec.set_pos(start);
            Err(err)
        }
    }

    fn read_narrow_int<T: TryFrom<i128>>(&mut self, target: &'static str) -> Result<T, CodecError> {
        let start = self.dec.pos();
        let value = self.read_i128()?;
        match T::try_from(value) {
            Ok(narrow) => Ok(narrow),
            Err(_) => {
                self.dec.set_pos(start);
                self.ready = true;
                Err(CodecError::IntegerNarrowing {
                    target,
                    value,
                    offset: start,
                })
            }
        }
    }

    /// Read a non-negative CBOR integer fitting in `u64`.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::IntegerNarrowing`] if the integer is negative, or another
    /// [`CodecError`] if the next item is not an integer or is invalid.
    pub fn read_u64(&mut self) -> Result<u64, CodecError> {
        self.read_narrow_int("u64")
    }

    /// Read a CBOR integer fitting in `i64`.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::IntegerNarrowing`] if the integer falls outside
    /// `i64::MIN..=i64::MAX`, or another [`CodecError`] if the next item is not an
    /// integer or is invalid.
    pub fn read_i64(&mut self) -> Result<i64, CodecError> {
        self.read_narrow_int("i64")
    }

    /// Read an IEEE 754 float, enforcing shortest-width encoding and canonical `NaN`.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the next item is not a float, is not in its shortest
    /// exact width, or carries a non-canonical `NaN` bit pattern.
    pub fn read_f64(&mut self) -> Result<f64, CodecError> {
        self.ensure_ready()?;
        let start = self.dec.pos();
        let head = self.dec.take_byte()?;
        let major = head >> 5;
        let info = head & 0x1f;
        if major == MAJOR_SIMPLE && matches!(info, 25..=27) {
            match self.dec.decode_float(info, start) {
                Ok(value) => {
                    self.ready = false;
                    Ok(value)
                }
                Err(err) => {
                    self.dec.set_pos(start);
                    Err(err)
                }
            }
        } else {
            let err = unexpected_after_head(&mut self.dec, major, info, start, ItemKind::Float);
            self.dec.set_pos(start);
            Err(err)
        }
    }

    /// Read a definite-length byte string borrowing directly from the input slice.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the next item is not a byte string or is invalid.
    pub fn read_bytes(&mut self) -> Result<&'a [u8], CodecError> {
        self.ensure_ready()?;
        let start = self.dec.pos();
        let head = self.dec.take_byte()?;
        let major = head >> 5;
        let info = head & 0x1f;
        if major == MAJOR_BYTES {
            let result = self
                .dec
                .take_argument(major, info, start)
                .and_then(|len| self.dec.take_u64(len));
            match result {
                Ok(bytes) => {
                    self.ready = false;
                    Ok(bytes)
                }
                Err(err) => {
                    self.dec.set_pos(start);
                    Err(err)
                }
            }
        } else {
            let err = unexpected_after_head(&mut self.dec, major, info, start, ItemKind::Bytes);
            self.dec.set_pos(start);
            Err(err)
        }
    }

    /// Read a definite-length UTF-8 text string borrowing directly from the input slice.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the next item is not a text string, is invalid UTF-8,
    /// or violates canonical head rules.
    pub fn read_str(&mut self) -> Result<&'a str, CodecError> {
        self.ensure_ready()?;
        let start = self.dec.pos();
        let head = self.dec.take_byte()?;
        let major = head >> 5;
        let info = head & 0x1f;
        if major == MAJOR_TEXT {
            let result = self.dec.take_argument(major, info, start).and_then(|len| {
                let text_offset = self.dec.pos();
                let raw = self.dec.take_u64(len)?;
                validate_utf8(raw, text_offset)
            });
            match result {
                Ok(text) => {
                    self.ready = false;
                    Ok(valid_utf8_as_str(text))
                }
                Err(err) => {
                    self.dec.set_pos(start);
                    Err(err)
                }
            }
        } else {
            let err = unexpected_after_head(&mut self.dec, major, info, start, ItemKind::Text);
            self.dec.set_pos(start);
            Err(err)
        }
    }

    fn enter_container(
        &mut self,
        expected_major: u8,
        expected_kind: ItemKind,
    ) -> Result<u64, CodecError> {
        self.ensure_ready()?;
        let start = self.dec.pos();
        let head = self.dec.take_byte()?;
        let major = head >> 5;
        let info = head & 0x1f;
        if major == expected_major {
            let count = match self.dec.take_argument(major, info, start) {
                Ok(count) => count,
                Err(err) => {
                    self.dec.set_pos(start);
                    return Err(err);
                }
            };
            if self.depth >= MAX_DEPTH {
                self.dec.set_pos(start);
                return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
            }
            self.ready = false;
            self.depth += 1;
            Ok(count)
        } else {
            let err = unexpected_after_head(&mut self.dec, major, info, start, expected_kind);
            self.dec.set_pos(start);
            Err(err)
        }
    }

    fn finish_container(&self, len: u64, remaining: u64) -> Result<(), CodecError> {
        if self.ready || self.incomplete {
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 0,
            });
        }
        if remaining != 0 {
            return Err(CodecError::ContainerLengthMismatch {
                expected: len,
                actual: len - remaining,
            });
        }
        Ok(())
    }

    /// Enter a definite-length array and return a streaming element cursor.
    ///
    /// Call [`ArrayReader::finish`] after reading every element so the parent cursor
    /// knows the container closed cleanly.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::MaxDepthExceeded`] when entering would exceed
    /// [`MAX_DEPTH`], or another [`CodecError`] if the next item is not an array.
    pub fn read_array(&mut self) -> Result<ArrayReader<'_, 'a>, CodecError> {
        let count = self.enter_container(MAJOR_ARRAY, ItemKind::Array)?;
        Ok(ArrayReader {
            reader: self,
            len: count,
            remaining: count,
            finished: false,
        })
    }

    /// Enter a definite-length map and return a streaming key-value cursor.
    ///
    /// Call [`MapReader::finish`] after reading every entry so the parent cursor knows
    /// the container closed cleanly.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::MaxDepthExceeded`] when entering would exceed
    /// [`MAX_DEPTH`], or another [`CodecError`] if the next item is not a map.
    pub fn read_map(&mut self) -> Result<MapReader<'_, 'a>, CodecError> {
        let count = self.enter_container(MAJOR_MAP, ItemKind::Map)?;
        Ok(MapReader {
            reader: self,
            len: count,
            remaining: count,
            prev_key: None,
            finished: false,
        })
    }

    /// Validate one complete item (including any nested containers) and return its raw
    /// canonical byte slice without allocating on the heap.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the item or any nested item is truncated, exceeds
    /// [`MAX_DEPTH`], or violates any RFC 8949 section 4.2.1 canonical rule.
    pub fn read_raw_item(&mut self) -> Result<&'a [u8], CodecError> {
        self.ensure_ready()?;
        let start = self.dec.pos();
        if let Err(err) = scan_raw_item(&mut self.dec, self.depth) {
            self.dec.set_pos(start);
            return Err(err);
        }
        self.ready = false;
        Ok(&self.dec.data()[start..self.dec.pos()])
    }

    /// Validate and skip one complete item (including any nested containers) with zero
    /// heap allocations.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the item or any nested item is truncated, exceeds
    /// [`MAX_DEPTH`], or violates any RFC 8949 section 4.2.1 canonical rule.
    pub fn skip_item(&mut self) -> Result<(), CodecError> {
        self.read_raw_item().map(|_| ())
    }

    #[cfg(kani)]
    pub(crate) fn read_raw_item_non_float(&mut self) -> Result<&'a [u8], CodecError> {
        self.ensure_ready()?;
        let start = self.dec.pos();
        match self.dec.next_item_non_float(self.depth) {
            Ok(
                StepItem::Scalar(SimpleOrInt::Int(_))
                | StepItem::Scalar(SimpleOrInt::Simple(SimpleScalar::Bool(_) | SimpleScalar::Null))
                | StepItem::Bytes(_)
                | StepItem::Text(_)
                | StepItem::ArrayStart { count: 0, .. }
                | StepItem::MapStart { count: 0, .. },
            ) => {
                self.ready = false;
                Ok(&self.dec.data()[start..self.dec.pos()])
            }
            Ok(_) => {
                self.dec.set_pos(start);
                Err(CodecError::ContainerLengthMismatch {
                    expected: 0,
                    actual: 1,
                })
            }
            Err(err) => {
                self.dec.set_pos(start);
                Err(err)
            }
        }
    }
}

/// Streaming cursor over the elements of a definite-length CBOR array.
pub struct ArrayReader<'r, 'a> {
    reader: &'r mut Reader<'a>,
    len: u64,
    remaining: u64,
    finished: bool,
}

impl<'r, 'a> ArrayReader<'r, 'a> {
    /// Return the total declared element count of the array.
    #[inline]
    pub fn len(&self) -> u64 {
        self.len
    }

    /// Return `true` when the declared element count is zero.
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.len == 0
    }

    /// Return the number of elements not yet requested.
    #[inline]
    pub fn remaining(&self) -> u64 {
        self.remaining
    }

    /// Advance to the next array element and return a mutable handle to read it.
    ///
    /// Returns `Ok(None)` after every declared element has been consumed.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::ContainerLengthMismatch`] if the previously returned
    /// element has not yet been consumed.
    pub fn next_item(&mut self) -> Result<Option<&mut Reader<'a>>, CodecError> {
        if self.reader.ready || self.reader.incomplete {
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 0,
            });
        }
        if self.remaining == 0 {
            return Ok(None);
        }
        self.remaining -= 1;
        self.reader.ready = true;
        Ok(Some(self.reader))
    }

    fn expect_item(&mut self) -> Result<&mut Reader<'a>, CodecError> {
        let len = self.len;
        self.next_item()?
            .ok_or(CodecError::ContainerLengthMismatch {
                expected: len,
                actual: len + 1,
            })
    }

    /// Read the next element as `null`.
    pub fn read_null(&mut self) -> Result<(), CodecError> {
        self.expect_item()?.read_null()
    }

    /// Read the next element as a boolean.
    pub fn read_bool(&mut self) -> Result<bool, CodecError> {
        self.expect_item()?.read_bool()
    }

    /// Read the next element as a `u64`.
    pub fn read_u64(&mut self) -> Result<u64, CodecError> {
        self.expect_item()?.read_u64()
    }

    /// Read the next element as an `i64`.
    pub fn read_i64(&mut self) -> Result<i64, CodecError> {
        self.expect_item()?.read_i64()
    }

    /// Read the next element as an `i128`.
    pub fn read_i128(&mut self) -> Result<i128, CodecError> {
        self.expect_item()?.read_i128()
    }

    /// Read the next element as an `f64`.
    pub fn read_f64(&mut self) -> Result<f64, CodecError> {
        self.expect_item()?.read_f64()
    }

    /// Read the next element as a borrowed byte string.
    pub fn read_bytes(&mut self) -> Result<&'a [u8], CodecError> {
        self.expect_item()?.read_bytes()
    }

    /// Read the next element as a borrowed UTF-8 text string.
    pub fn read_str(&mut self) -> Result<&'a str, CodecError> {
        self.expect_item()?.read_str()
    }

    /// Validate and return the next element as a raw canonical byte slice.
    pub fn read_raw_item(&mut self) -> Result<&'a [u8], CodecError> {
        self.expect_item()?.read_raw_item()
    }

    /// Validate and skip the next element.
    pub fn skip_item(&mut self) -> Result<(), CodecError> {
        self.expect_item()?.skip_item()
    }

    /// Enter the next element as a nested array.
    pub fn read_array(&mut self) -> Result<ArrayReader<'_, 'a>, CodecError> {
        self.expect_item()?.read_array()
    }

    /// Enter the next element as a nested map.
    pub fn read_map(&mut self) -> Result<MapReader<'_, 'a>, CodecError> {
        self.expect_item()?.read_map()
    }

    /// Confirm all declared elements were consumed and close the array cursor.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::ContainerLengthMismatch`] when elements remain unconsumed
    /// or the previous element was not fully read.
    pub fn finish(mut self) -> Result<(), CodecError> {
        self.reader.finish_container(self.len, self.remaining)?;
        self.finished = true;
        Ok(())
    }
}

impl Drop for ArrayReader<'_, '_> {
    fn drop(&mut self) {
        self.reader.depth -= 1;
        if !self.finished {
            self.reader.incomplete = true;
        }
    }
}

/// Streaming cursor over the entries of a definite-length CBOR map.
///
/// Enforces unique text keys sorted strictly by their canonical encoded CBOR bytes
/// directly on borrowed `&'a [u8]` key frames without heap allocation.
pub struct MapReader<'r, 'a> {
    reader: &'r mut Reader<'a>,
    len: u64,
    remaining: u64,
    prev_key: Option<&'a [u8]>,
    finished: bool,
}

impl<'r, 'a> MapReader<'r, 'a> {
    /// Return the total declared entry count of the map.
    #[inline]
    pub fn len(&self) -> u64 {
        self.len
    }

    /// Return `true` when the declared entry count is zero.
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.len == 0
    }

    /// Return the number of entries not yet requested.
    #[inline]
    pub fn remaining(&self) -> u64 {
        self.remaining
    }

    /// Read and canonically validate the next map key as a borrowed `&'a str`.
    ///
    /// Returns `Ok(None)` after every declared entry has been consumed. Call
    /// [`MapReader::value_reader`] to read the associated value before requesting the
    /// next key.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::MapKeyNotText`], [`CodecError::InvalidUtf8`],
    /// [`CodecError::DuplicateMapKey`], [`CodecError::MapKeysNotSorted`], or
    /// [`CodecError::ContainerLengthMismatch`] when a previous value was not consumed.
    pub fn next_key_str(&mut self) -> Result<Option<&'a str>, CodecError> {
        if self.reader.ready || self.reader.incomplete {
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 0,
            });
        }
        if self.remaining == 0 {
            return Ok(None);
        }
        let start = self.reader.dec.pos();
        let res = match self.prev_key {
            None => self.reader.dec.read_first_map_key_slices(),
            Some(prev) => self.reader.dec.read_next_map_key_slices(prev),
        };
        match res {
            Ok((encoded, text)) => {
                self.prev_key = Some(encoded);
                self.remaining -= 1;
                self.reader.ready = true;
                Ok(Some(valid_utf8_as_str(text)))
            }
            Err(err) => {
                self.reader.dec.set_pos(start);
                Err(err)
            }
        }
    }

    /// Return the cursor positioned at the value for the key just read by
    /// [`MapReader::next_key_str`].
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::ContainerLengthMismatch`] if no key is currently active.
    pub fn value_reader(&mut self) -> Result<&mut Reader<'a>, CodecError> {
        if !self.reader.ready || self.reader.incomplete {
            return Err(CodecError::ContainerLengthMismatch {
                expected: 1,
                actual: 0,
            });
        }
        Ok(self.reader)
    }

    /// Read the next canonical map key and return it paired with its value cursor.
    ///
    /// # Errors
    ///
    /// Propagates any error from [`MapReader::next_key_str`].
    pub fn next_entry(&mut self) -> Result<Option<(&'a str, &mut Reader<'a>)>, CodecError> {
        match self.next_key_str()? {
            Some(key) => Ok(Some((key, self.reader))),
            None => Ok(None),
        }
    }

    /// Confirm all declared entries were consumed and close the map cursor.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::ContainerLengthMismatch`] when entries remain unconsumed
    /// or the previous entry value was not fully read.
    pub fn finish(mut self) -> Result<(), CodecError> {
        self.reader.finish_container(self.len, self.remaining)?;
        self.finished = true;
        Ok(())
    }
}

impl Drop for MapReader<'_, '_> {
    fn drop(&mut self) {
        self.reader.depth -= 1;
        if !self.finished {
            self.reader.incomplete = true;
        }
    }
}
