#[cfg(kani)]
use crate::decode::SimpleOrInt;
#[cfg(feature = "alloc")]
use crate::decode::decode_item_at_depth;
use crate::decode::{
    Decoder, SimpleScalar, StepItem, bounded_container_capacity, valid_utf8_as_bytes,
    valid_utf8_as_str, validate_utf8,
};
use crate::error::{CborInt, CodecError, ItemKind};
#[cfg(feature = "alloc")]
use crate::value::Value;
use crate::{
    MAJOR_ARRAY, MAJOR_BYTES, MAJOR_MAP, MAJOR_NINT, MAJOR_SIMPLE, MAJOR_TAG, MAJOR_TEXT,
    MAJOR_UINT, MAX_DEPTH, SMALL_DEPTH,
};

#[derive(Copy, Clone)]
enum SkipFrame<'a> {
    Array { remaining: u64 },
    Map { remaining: u64, prev_utf8: &'a [u8] },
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

fn scan_raw_item(
    dec: &mut Decoder<'_>,
    base_depth: usize,
    base_owed_bytes: u64,
) -> Result<(), CodecError> {
    let (first_frame, first_owed) = match dec.next_item(base_depth, base_owed_bytes)? {
        StepItem::Scalar(_) | StepItem::Bytes(_) | StepItem::Text(_) => return Ok(()),
        StepItem::ArrayStart { count: 0, .. } => return Ok(()),
        StepItem::MapStart { count: 0, .. } => return Ok(()),
        StepItem::ArrayStart { count, .. } => (
            SkipFrame::Array { remaining: count },
            base_owed_bytes + (count - 1),
        ),
        StepItem::MapStart {
            count,
            first_key_text,
            ..
        } => (
            SkipFrame::Map {
                remaining: count,
                prev_utf8: valid_utf8_as_bytes(first_key_text),
            },
            base_owed_bytes + (count - 1) * 2,
        ),
    };
    let saved = *dec;
    let mut small = [SkipFrame::Array { remaining: 0 }; SMALL_DEPTH];
    if scan_raw_container_with(dec, base_depth, first_frame, first_owed, &mut small)? {
        return Ok(());
    }
    *dec = saved;
    scan_raw_container_deep(dec, base_depth, first_frame, first_owed)
}

#[cold]
#[inline(never)]
fn scan_raw_container_deep<'a>(
    dec: &mut Decoder<'a>,
    base_depth: usize,
    first_frame: SkipFrame<'a>,
    first_owed: u64,
) -> Result<(), CodecError> {
    let mut big = [SkipFrame::Array { remaining: 0 }; MAX_DEPTH];
    let _ = scan_raw_container_with(dec, base_depth, first_frame, first_owed, &mut big)?;
    Ok(())
}

fn scan_raw_container_with<'a>(
    dec: &mut Decoder<'a>,
    base_depth: usize,
    first_frame: SkipFrame<'a>,
    mut owed_bytes: u64,
    stack: &mut [SkipFrame<'a>],
) -> Result<bool, CodecError> {
    stack[0] = first_frame;
    let mut sp: usize = 1;

    loop {
        let pushed = match dec.next_item(base_depth + sp, owed_bytes)? {
            StepItem::Scalar(_) | StepItem::Bytes(_) | StepItem::Text(_) => false,
            StepItem::ArrayStart { count: 0, .. } => false,
            StepItem::MapStart { count: 0, .. } => false,
            StepItem::ArrayStart { count, .. } => {
                if sp == stack.len() {
                    return Ok(false);
                }
                owed_bytes += count - 1;
                stack[sp] = SkipFrame::Array { remaining: count };
                sp += 1;
                true
            }
            StepItem::MapStart {
                count,
                first_key_text,
                ..
            } => {
                if sp == stack.len() {
                    return Ok(false);
                }
                owed_bytes += (count - 1) * 2;
                stack[sp] = SkipFrame::Map {
                    remaining: count,
                    prev_utf8: valid_utf8_as_bytes(first_key_text),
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
                        owed_bytes -= 1;
                        break;
                    }
                    sp -= 1;
                }
                SkipFrame::Map {
                    remaining,
                    prev_utf8,
                } => {
                    *remaining -= 1;
                    if *remaining > 0 {
                        owed_bytes -= 2;
                        let (_, text) = dec.read_next_map_key_slices(prev_utf8)?;
                        *prev_utf8 = valid_utf8_as_bytes(text);
                        break;
                    }
                    sp -= 1;
                }
            }
            if sp == 0 {
                return Ok(true);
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
    owed_bytes: u64,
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
            owed_bytes: 0,
            ready: true,
            incomplete: false,
        }
    }

    /// Return the current byte offset from the start of the backing slice.
    #[inline]
    pub fn offset(&self) -> usize {
        self.dec.pos()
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

    /// Read a CBOR integer preserving its major type (`Uint(u64)` or `Nint(u64)`).
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the next item is not an integer or is invalid.
    pub fn read_cbor_int(&mut self) -> Result<CborInt, CodecError> {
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
                        CborInt::Uint(argument)
                    } else {
                        CborInt::Nint(argument)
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

    /// Read a CBOR integer in `-2^64 ..= 2^64 - 1`.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the next item is not an integer or is invalid.
    pub fn read_i128(&mut self) -> Result<i128, CodecError> {
        self.read_cbor_int().map(CborInt::as_i128)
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

    /// Read a definite-length byte string of exact length `N`, borrowing `&'a [u8; N]`.
    ///
    /// Useful for fixed-size digests (`read_byte_array::<32>()`) and signatures
    /// (`read_byte_array::<64>()`) without extra length checks or copies.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError::UnexpectedByteLength`] when the byte string length differs
    /// from `N`, rewinding the cursor to the item head, or another [`CodecError`] when
    /// the item is not a valid canonical byte string.
    pub fn read_byte_array<const N: usize>(&mut self) -> Result<&'a [u8; N], CodecError> {
        let start = self.dec.pos();
        let bytes = self.read_bytes()?;
        match <&[u8; N]>::try_from(bytes) {
            Ok(array) => Ok(array),
            Err(_) => {
                self.dec.set_pos(start);
                self.ready = true;
                Err(CodecError::UnexpectedByteLength {
                    expected: N,
                    actual: bytes.len(),
                    offset: start,
                })
            }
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

    /// Decode one complete canonical CBOR item into an owned [`Value`] in a single pass.
    ///
    /// Rewinds the cursor to the item head if decoding fails.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] if the item is invalid, truncated, or exceeds the
    /// remaining [`MAX_DEPTH`] budget.
    #[cfg(feature = "alloc")]
    pub fn read_value(&mut self) -> Result<Value, CodecError> {
        self.ensure_ready()?;
        let start = self.dec.pos();
        match decode_item_at_depth(&mut self.dec, self.depth, self.owed_bytes) {
            Ok(value) => {
                self.ready = false;
                Ok(value)
            }
            Err(err) => {
                self.dec.set_pos(start);
                Err(err)
            }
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
            let item_weight: u64 = if expected_major == MAJOR_MAP { 2 } else { 1 };
            let added = count.saturating_mul(item_weight);
            let min_needed = self.owed_bytes.saturating_add(added);
            let left = self.dec.remaining();
            if min_needed > left as u64 {
                let err_offset = self.dec.pos();
                self.dec.set_pos(start);
                return Err(CodecError::Truncated {
                    wanted: min_needed,
                    left,
                    offset: err_offset,
                });
            }
            self.owed_bytes = min_needed;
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
            prev_utf8: None,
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
        if let Err(err) = scan_raw_item(&mut self.dec, self.depth, self.owed_bytes) {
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
        match self.dec.next_item_non_float(self.depth, self.owed_bytes) {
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

    /// Return a safe preallocation hint for remaining elements capped by unclaimed bytes.
    #[inline]
    pub fn bounded_capacity(&self) -> usize {
        let ancestors_owed = self.reader.owed_bytes - self.remaining;
        let unclaimed = self
            .reader
            .remaining()
            .len()
            .saturating_sub(usize::try_from(ancestors_owed).unwrap_or(usize::MAX));
        bounded_container_capacity(self.remaining, unclaimed, 1)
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
        self.reader.owed_bytes -= 1;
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

    /// Read the next element as a [`CborInt`].
    pub fn read_cbor_int(&mut self) -> Result<CborInt, CodecError> {
        self.expect_item()?.read_cbor_int()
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

    /// Read the next element as a fixed-length borrowed byte array.
    pub fn read_byte_array<const N: usize>(&mut self) -> Result<&'a [u8; N], CodecError> {
        self.expect_item()?.read_byte_array::<N>()
    }

    /// Read the next element as a borrowed UTF-8 text string.
    pub fn read_str(&mut self) -> Result<&'a str, CodecError> {
        self.expect_item()?.read_str()
    }

    /// Decode the next element into an owned [`Value`] in a single pass.
    #[cfg(feature = "alloc")]
    pub fn read_value(&mut self) -> Result<Value, CodecError> {
        self.expect_item()?.read_value()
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
        self.reader.owed_bytes -= self.remaining;
        if !self.finished {
            self.reader.incomplete = true;
        }
    }
}

/// Streaming cursor over the entries of a definite-length CBOR map.
///
/// Enforces unique text keys sorted strictly by their canonical encoded CBOR bytes
/// directly on borrowed `&'a [u8]` UTF-8 slices without heap allocation.
pub struct MapReader<'r, 'a> {
    reader: &'r mut Reader<'a>,
    len: u64,
    remaining: u64,
    prev_utf8: Option<&'a [u8]>,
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

    /// Return a safe preallocation hint for remaining entries capped by unclaimed bytes.
    #[inline]
    pub fn bounded_capacity(&self) -> usize {
        let ancestors_owed = self.reader.owed_bytes - (self.remaining * 2);
        let unclaimed = self
            .reader
            .remaining()
            .len()
            .saturating_sub(usize::try_from(ancestors_owed).unwrap_or(usize::MAX));
        bounded_container_capacity(self.remaining, unclaimed, 2)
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
        let res = match self.prev_utf8 {
            None => self.reader.dec.read_first_map_key_slices(),
            Some(prev) => self.reader.dec.read_next_map_key_slices(prev),
        };
        match res {
            Ok((_encoded, text)) => {
                self.prev_utf8 = Some(valid_utf8_as_bytes(text));
                self.remaining -= 1;
                self.reader.owed_bytes -= 2;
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
        self.reader.owed_bytes -= self.remaining * 2;
        if !self.finished {
            self.reader.incomplete = true;
        }
    }
}

/// Single-pass streaming token yielded by [`WalkReader`].
#[derive(Copy, Clone, Debug, PartialEq)]
pub enum Token<'a> {
    /// CBOR `null` (`0xf6`).
    Null,
    /// CBOR boolean (`0xf4` or `0xf5`).
    Bool(bool),
    /// CBOR 65-bit integer split by major type.
    Int(CborInt),
    /// CBOR IEEE 754 float in shortest canonical form.
    Float(f64),
    /// Borrowed CBOR byte string (major type 2).
    Bytes(&'a [u8]),
    /// Borrowed CBOR UTF-8 text string (major type 3).
    Text(&'a str),
    /// Start of a definite-length array (`len` elements follow).
    Array {
        /// Declared element count.
        len: u64,
        /// Safe preallocation hint capped by remaining input bytes.
        bounded_cap: usize,
    },
    /// Start of a definite-length map (`len` entries follow, each preceded by [`Token::MapKey`]).
    Map {
        /// Declared entry count.
        len: u64,
        /// Safe preallocation hint capped by remaining input bytes.
        bounded_cap: usize,
    },
    /// Canonically validated and ordered UTF-8 map key preceding its value token.
    MapKey(&'a str),
}

#[derive(Copy, Clone)]
struct WalkFrame<'a> {
    remaining: u64,
    prev_utf8: Option<&'a [u8]>,
}

const EMPTY_WALK_FRAME: WalkFrame<'static> = WalkFrame {
    remaining: 0,
    prev_utf8: None,
};

#[cfg(all(feature = "alloc", not(kani)))]
struct WalkCore<'a> {
    dec: Decoder<'a>,
    inline: [WalkFrame<'a>; SMALL_DEPTH],
    spill: alloc::vec::Vec<WalkFrame<'a>>,
    pending_key: Option<&'a str>,
    owed_bytes: u64,
    sp: usize,
    depth_limit: usize,
    finished: bool,
}

#[cfg(any(not(feature = "alloc"), kani))]
struct WalkCore<'a, const CAP: usize> {
    dec: Decoder<'a>,
    inline: [WalkFrame<'a>; CAP],
    pending_key: Option<&'a str>,
    owed_bytes: u64,
    sp: usize,
    depth_limit: usize,
    finished: bool,
}

#[cfg(all(feature = "alloc", not(kani)))]
type WalkInner<'a, const CAP: usize> = WalkCore<'a>;
#[cfg(any(not(feature = "alloc"), kani))]
type WalkInner<'a, const CAP: usize> = WalkCore<'a, CAP>;

#[cfg(all(feature = "alloc", not(kani)))]
impl<'a> WalkCore<'a> {
    #[inline]
    fn new(buf: &'a [u8], depth_limit: usize) -> Self {
        Self {
            dec: Decoder::new(buf),
            inline: [EMPTY_WALK_FRAME; SMALL_DEPTH],
            spill: alloc::vec::Vec::new(),
            pending_key: None,
            owed_bytes: 0,
            sp: 0,
            depth_limit,
            finished: false,
        }
    }

    #[inline]
    fn push_frame(&mut self, frame: WalkFrame<'a>) {
        if self.sp < SMALL_DEPTH {
            self.inline[self.sp] = frame;
        } else {
            self.spill.push(frame);
        }
        self.sp += 1;
    }

    #[inline]
    fn top_frame_mut(&mut self) -> &mut WalkFrame<'a> {
        let idx = self.sp - 1;
        if idx < SMALL_DEPTH {
            &mut self.inline[idx]
        } else {
            &mut self.spill[idx - SMALL_DEPTH]
        }
    }

    #[inline]
    fn pop_frame(&mut self) {
        self.sp -= 1;
        if self.sp >= SMALL_DEPTH {
            self.spill.pop();
        }
    }
}

#[cfg(any(not(feature = "alloc"), kani))]
impl<'a, const CAP: usize> WalkCore<'a, CAP> {
    #[inline]
    fn new(buf: &'a [u8], depth_limit: usize) -> Self {
        Self {
            dec: Decoder::new(buf),
            inline: [EMPTY_WALK_FRAME; CAP],
            pending_key: None,
            owed_bytes: 0,
            sp: 0,
            depth_limit,
            finished: false,
        }
    }

    #[inline]
    fn push_frame(&mut self, frame: WalkFrame<'a>) {
        self.inline[self.sp] = frame;
        self.sp += 1;
    }

    #[inline]
    fn top_frame_mut(&mut self) -> &mut WalkFrame<'a> {
        &mut self.inline[self.sp - 1]
    }

    #[inline]
    fn pop_frame(&mut self) {
        self.sp -= 1;
    }
}

macro_rules! impl_walk_core_common {
    ($($generics:tt)*) => {
        impl $($generics)* {
            fn advance_after_leaf(&mut self) -> Result<(), CodecError> {
                while self.sp > 0 {
                    let next_map_prev = {
                        let frame = self.top_frame_mut();
                        frame.remaining -= 1;
                        if frame.remaining > 0 {
                            match frame.prev_utf8 {
                                None => {
                                    self.owed_bytes -= 1;
                                    return Ok(());
                                }
                                Some(prev) => Some(prev),
                            }
                        } else {
                            None
                        }
                    };
                    if let Some(prev) = next_map_prev {
                        self.owed_bytes -= 2;
                        let (_, text) = self.dec.read_next_map_key_slices(prev)?;
                        self.top_frame_mut().prev_utf8 = Some(valid_utf8_as_bytes(text));
                        self.pending_key = Some(valid_utf8_as_str(text));
                        return Ok(());
                    }
                    self.pop_frame();
                }
                debug_assert_eq!(self.owed_bytes, 0);
                if self.dec.remaining() != 0 {
                    return Err(CodecError::TrailingBytes {
                        offset: self.dec.pos(),
                    });
                }
                self.finished = true;
                Ok(())
            }

            fn next_token(&mut self) -> Result<Option<Token<'a>>, CodecError> {
                if self.finished {
                    return Ok(None);
                }
                if let Some(key) = self.pending_key.take() {
                    return Ok(Some(Token::MapKey(key)));
                }
                let res = self
                    .dec
                    .next_item(self.sp, self.owed_bytes)
                    .and_then(|item| self.step_item(item));
                if res.is_err() {
                    self.finished = true;
                }
                res
            }

            #[cfg(kani)]
            fn next_token_non_float(&mut self) -> Result<Option<Token<'a>>, CodecError> {
                if self.finished {
                    return Ok(None);
                }
                if let Some(key) = self.pending_key.take() {
                    return Ok(Some(Token::MapKey(key)));
                }
                let res = self
                    .dec
                    .next_item_non_float(self.sp, self.owed_bytes)
                    .and_then(|item| self.step_item(item));
                if res.is_err() {
                    self.finished = true;
                }
                res
            }

            fn step_item(&mut self, item: StepItem<'a>) -> Result<Option<Token<'a>>, CodecError> {
                let token = match item {
                    StepItem::Scalar(scalar) => match scalar {
                        crate::decode::SimpleOrInt::Int(n) => Token::Int(n),
                        crate::decode::SimpleOrInt::Simple(SimpleScalar::Null) => Token::Null,
                        crate::decode::SimpleOrInt::Simple(SimpleScalar::Bool(flag)) => {
                            Token::Bool(flag)
                        }
                        crate::decode::SimpleOrInt::Simple(SimpleScalar::Float(val)) => {
                            Token::Float(val)
                        }
                    },
                    StepItem::Bytes(bytes) => Token::Bytes(bytes),
                    StepItem::Text(text) => Token::Text(valid_utf8_as_str(text)),
                    StepItem::ArrayStart { count, cap } => {
                        if self.sp >= self.depth_limit {
                            return Err(CodecError::MaxDepthExceeded {
                                limit: self.depth_limit,
                            });
                        }
                        if count > 0 {
                            self.owed_bytes += count - 1;
                            self.push_frame(WalkFrame {
                                remaining: count,
                                prev_utf8: None,
                            });
                            return Ok(Some(Token::Array {
                                len: count,
                                bounded_cap: cap,
                            }));
                        }
                        Token::Array {
                            len: 0,
                            bounded_cap: 0,
                        }
                    }
                    StepItem::MapStart {
                        count,
                        cap,
                        first_key_text,
                        ..
                    } => {
                        if self.sp >= self.depth_limit {
                            return Err(CodecError::MaxDepthExceeded {
                                limit: self.depth_limit,
                            });
                        }
                        if count > 0 {
                            self.owed_bytes += (count - 1) * 2;
                            self.push_frame(WalkFrame {
                                remaining: count,
                                prev_utf8: Some(valid_utf8_as_bytes(first_key_text)),
                            });
                            self.pending_key = Some(valid_utf8_as_str(first_key_text));
                            return Ok(Some(Token::Map {
                                len: count,
                                bounded_cap: cap,
                            }));
                        }
                        Token::Map {
                            len: 0,
                            bounded_cap: 0,
                        }
                    }
                };
                self.advance_after_leaf()?;
                Ok(Some(token))
            }
        }
    };
}

#[cfg(all(feature = "alloc", not(kani)))]
impl_walk_core_common!(<'a> WalkCore<'a>);
#[cfg(any(not(feature = "alloc"), kani))]
impl_walk_core_common!(<'a, const CAP: usize> WalkCore<'a, CAP>);

/// Flat, non-recursive single-pass token walker over deterministic CBOR.
///
/// Uses a `16`-frame inline stack (`384` bytes, zero heap allocations up to depth `16`)
/// and spills only when container nesting exceeds `16`. After returning either `Ok(None)`
/// or an `Err`, subsequent calls to [`WalkReader::next_token`] or [`Iterator::next`] are
/// fused and always return `Ok(None)` / `None`.
pub struct WalkReader<'a, const CAP: usize = MAX_DEPTH> {
    inner: WalkInner<'a, CAP>,
}

impl<'a> WalkReader<'a, MAX_DEPTH> {
    /// Create a token walker supporting the full [`MAX_DEPTH`] nesting limit.
    #[inline]
    pub fn new(buf: &'a [u8]) -> Self {
        Self::with_capacity_depth(buf)
    }
}

impl<'a, const CAP: usize> WalkReader<'a, CAP> {
    /// Create a token walker with a compile-time stack capacity `CAP`.
    ///
    /// Enforces a nesting depth limit of `CAP.min(MAX_DEPTH)`.
    #[inline]
    pub fn with_capacity_depth(buf: &'a [u8]) -> Self {
        let depth_limit = if CAP < MAX_DEPTH { CAP } else { MAX_DEPTH };
        Self {
            inner: WalkInner::<CAP>::new(buf, depth_limit),
        }
    }

    /// Return the current byte offset from the start of the backing slice.
    #[inline]
    pub fn offset(&self) -> usize {
        self.inner.dec.pos()
    }

    /// Return the current container nesting depth.
    #[inline]
    pub fn depth(&self) -> usize {
        self.inner.sp
    }

    /// Return the unconsumed byte slice remaining in the input buffer.
    #[inline]
    pub fn remaining(&self) -> &'a [u8] {
        self.inner.dec.remaining_slice()
    }

    /// Validate and return the next streaming [`Token`], or `Ok(None)` after the single
    /// top-level item has been completely walked with no trailing bytes or after any
    /// previous error.
    ///
    /// # Errors
    ///
    /// Returns [`CodecError`] on empty/truncated input, trailing bytes after the
    /// top-level item, nesting deeper than `CAP.min(MAX_DEPTH)`, or any RFC 8949
    /// section 4.2.1 canonical violation.
    #[inline]
    pub fn next_token(&mut self) -> Result<Option<Token<'a>>, CodecError> {
        self.inner.next_token()
    }

    #[cfg(kani)]
    #[inline]
    pub(crate) fn next_token_non_float(&mut self) -> Result<Option<Token<'a>>, CodecError> {
        self.inner.next_token_non_float()
    }
}

impl<'a, const CAP: usize> Iterator for WalkReader<'a, CAP> {
    type Item = Result<Token<'a>, CodecError>;

    #[inline]
    fn next(&mut self) -> Option<Self::Item> {
        self.next_token().transpose()
    }
}

impl<const CAP: usize> core::iter::FusedIterator for WalkReader<'_, CAP> {}
