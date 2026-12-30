use core::cmp::Ordering;

#[cfg(feature = "alloc")]
use alloc::string::String;
#[cfg(feature = "alloc")]
use alloc::vec::Vec;

use crate::error::CodecError;
use crate::float::{
    f16_bits_to_f64, f32_bits_to_f64, f64_to_f16_exact, f64_to_f32_exact, is_nan_f32_bits,
    is_nan_f64_bits,
};
#[cfg(feature = "alloc")]
use crate::value::{Map, Value};
use crate::{
    MAJOR_ARRAY, MAJOR_BYTES, MAJOR_MAP, MAJOR_NINT, MAJOR_SIMPLE, MAJOR_TAG, MAJOR_TEXT,
    MAJOR_UINT, MAX_DEPTH, canonical_key_cmp,
};

#[cfg(not(kani))]
pub(crate) type ValidUtf8<'a> = &'a str;
#[cfg(kani)]
pub(crate) type ValidUtf8<'a> = &'a [u8];

#[cfg(not(kani))]
#[inline]
pub(crate) fn validate_utf8<'a>(raw: &'a [u8], offset: usize) -> Result<ValidUtf8<'a>, CodecError> {
    core::str::from_utf8(raw).map_err(|_| CodecError::InvalidUtf8 { offset })
}

#[cfg(kani)]
pub(crate) fn validate_utf8<'a>(raw: &'a [u8], offset: usize) -> Result<ValidUtf8<'a>, CodecError> {
    let mut idx = 0;
    while idx < raw.len() {
        let Some(width) = utf8_char_width_kani(raw, idx) else {
            return Err(CodecError::InvalidUtf8 { offset });
        };
        idx += width;
    }
    Ok(raw)
}

#[cfg(not(kani))]
#[inline]
pub(crate) fn valid_utf8_as_str(text: ValidUtf8<'_>) -> &str {
    text
}

#[cfg(kani)]
#[inline]
pub(crate) fn valid_utf8_as_str(text: ValidUtf8<'_>) -> &str {
    core::str::from_utf8(text).expect("already validated UTF-8")
}

#[cfg(not(kani))]
#[inline]
pub(crate) fn valid_utf8_as_bytes(text: ValidUtf8<'_>) -> &[u8] {
    text.as_bytes()
}

#[cfg(kani)]
#[inline]
pub(crate) fn valid_utf8_as_bytes(text: ValidUtf8<'_>) -> &[u8] {
    text
}

#[cfg(not(kani))]
#[inline]
fn empty_valid_utf8<'a>() -> ValidUtf8<'a> {
    ""
}

#[cfg(kani)]
#[inline]
fn empty_valid_utf8<'a>() -> ValidUtf8<'a> {
    &[]
}

#[cfg(all(feature = "alloc", not(kani)))]
#[inline]
fn valid_utf8_to_string(text: ValidUtf8<'_>) -> String {
    String::from(text)
}

#[cfg(all(feature = "alloc", kani))]
#[inline]
fn valid_utf8_to_string(text: ValidUtf8<'_>) -> String {
    String::from_utf8(text.to_vec()).expect("already validated UTF-8")
}

#[derive(Copy, Clone)]
pub(crate) enum SimpleScalar {
    Bool(bool),
    Null,
    Float(f64),
}

#[cfg(feature = "alloc")]
impl SimpleScalar {
    #[inline]
    pub(crate) fn into_value(self) -> Value {
        match self {
            Self::Bool(flag) => Value::Bool(flag),
            Self::Null => Value::Null,
            Self::Float(float) => Value::Float(float),
        }
    }
}

#[derive(Copy, Clone)]
pub(crate) enum SimpleOrInt {
    Int(i128),
    Simple(SimpleScalar),
}

#[cfg(feature = "alloc")]
impl SimpleOrInt {
    #[inline]
    pub(crate) fn into_value(self) -> Value {
        match self {
            Self::Int(value) => Value::Int(value),
            Self::Simple(scalar) => scalar.into_value(),
        }
    }
}

pub(crate) enum StepItem<'a> {
    Scalar(SimpleOrInt),
    Bytes(&'a [u8]),
    Text(ValidUtf8<'a>),
    ArrayStart {
        count: u64,
        cap: usize,
    },
    MapStart {
        count: u64,
        cap: usize,
        #[cfg(kani)]
        first_key_encoded: &'a [u8],
        first_key_text: ValidUtf8<'a>,
    },
}

#[cfg(feature = "alloc")]
enum DecodeFrame<'a> {
    Array {
        items: Vec<Value>,
        remaining: u64,
    },
    Map {
        map: Map,
        remaining: u64,
        prev_utf8: &'a [u8],
        pending_key: String,
    },
}

/// Cap an upfront container allocation by the remaining input bytes.
#[inline]
pub(crate) fn bounded_container_capacity(argument: u64, remaining: usize, divisor: usize) -> usize {
    usize::try_from(argument)
        .unwrap_or(usize::MAX)
        .min(remaining / divisor)
}

#[cfg(kani)]
pub(crate) fn utf8_char_width_kani(raw: &[u8], start: usize) -> Option<usize> {
    let n = raw.len();
    if start >= n {
        return None;
    }
    let b0 = raw[start];
    if b0 < 0x80 {
        return Some(1);
    }
    if start + 1 >= n {
        return None;
    }
    let b1 = raw[start + 1];
    if (0xc2..=0xdf).contains(&b0) {
        return (0x80..=0xbf).contains(&b1).then_some(2);
    }
    if start + 2 >= n {
        return None;
    }
    let b2 = raw[start + 2];
    if (0x80..=0xbf).contains(&b2) {
        if b0 == 0xe0 {
            return (0xa0..=0xbf).contains(&b1).then_some(3);
        }
        if matches!(b0, 0xe1..=0xec | 0xee..=0xef) {
            return (0x80..=0xbf).contains(&b1).then_some(3);
        }
        if b0 == 0xed {
            return (0x80..=0x9f).contains(&b1).then_some(3);
        }
    }
    if start + 3 >= n {
        return None;
    }
    let b3 = raw[start + 3];
    if (0x80..=0xbf).contains(&b2) && (0x80..=0xbf).contains(&b3) {
        if b0 == 0xf0 {
            return (0x90..=0xbf).contains(&b1).then_some(4);
        }
        if (0xf1..=0xf3).contains(&b0) {
            return (0x80..=0xbf).contains(&b1).then_some(4);
        }
        if b0 == 0xf4 {
            return (0x80..=0x8f).contains(&b1).then_some(4);
        }
    }
    None
}

#[derive(Copy, Clone)]
pub(crate) struct Decoder<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> Decoder<'a> {
    #[inline]
    pub(crate) fn new(data: &'a [u8]) -> Self {
        Self { data, pos: 0 }
    }

    #[inline]
    pub(crate) fn pos(&self) -> usize {
        self.pos
    }

    #[inline]
    pub(crate) fn set_pos(&mut self, pos: usize) {
        self.pos = pos;
    }

    #[inline]
    pub(crate) fn data(&self) -> &'a [u8] {
        self.data
    }

    #[inline]
    pub(crate) fn remaining(&self) -> usize {
        self.data.len() - self.pos
    }

    #[inline]
    pub(crate) fn remaining_slice(&self) -> &'a [u8] {
        &self.data[self.pos..]
    }

    #[inline]
    pub(crate) fn take_byte(&mut self) -> Result<u8, CodecError> {
        let Some(&byte) = self.data.get(self.pos) else {
            return Err(CodecError::Truncated {
                expected: 1,
                actual: 0,
                offset: self.pos,
            });
        };
        self.pos += 1;
        Ok(byte)
    }

    #[inline]
    pub(crate) fn take_u64(&mut self, count: u64) -> Result<&'a [u8], CodecError> {
        let actual = self.remaining();
        if count > actual as u64 {
            return Err(CodecError::Truncated {
                expected: count,
                actual,
                offset: self.pos,
            });
        }
        let len = count as usize;
        let start = self.pos;
        let end = start + len;
        self.pos = end;
        Ok(&self.data[start..end])
    }

    pub(crate) fn take_argument(
        &mut self,
        major: u8,
        info: u8,
        item_offset: usize,
    ) -> Result<u64, CodecError> {
        match info {
            0..=23 => Ok(u64::from(info)),
            24 => {
                let argument = u64::from(self.take_byte()?);
                if argument < 24 {
                    return Err(CodecError::NotShortestForm {
                        argument,
                        width: 1,
                        offset: item_offset,
                    });
                }
                Ok(argument)
            }
            25 => {
                let raw = self.take_u64(2)?;
                let argument = u64::from(u16::from_be_bytes([raw[0], raw[1]]));
                if argument < 256 {
                    return Err(CodecError::NotShortestForm {
                        argument,
                        width: 2,
                        offset: item_offset,
                    });
                }
                Ok(argument)
            }
            26 => {
                let raw = self.take_u64(4)?;
                let argument = u64::from(u32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]));
                if argument < 65_536 {
                    return Err(CodecError::NotShortestForm {
                        argument,
                        width: 4,
                        offset: item_offset,
                    });
                }
                Ok(argument)
            }
            27 => {
                let raw = self.take_u64(8)?;
                let argument = u64::from_be_bytes([
                    raw[0], raw[1], raw[2], raw[3], raw[4], raw[5], raw[6], raw[7],
                ]);
                if argument < (1_u64 << 32) {
                    return Err(CodecError::NotShortestForm {
                        argument,
                        width: 8,
                        offset: item_offset,
                    });
                }
                Ok(argument)
            }
            31 if matches!(major, MAJOR_BYTES | MAJOR_TEXT | MAJOR_ARRAY | MAJOR_MAP) => {
                Err(CodecError::IndefiniteLength {
                    offset: item_offset,
                })
            }
            _ => Err(CodecError::ReservedAdditionalInfo {
                info,
                offset: item_offset,
            }),
        }
    }

    fn decode_simple_non_float(
        &mut self,
        info: u8,
        item_offset: usize,
    ) -> Result<SimpleScalar, CodecError> {
        match info {
            20 => Ok(SimpleScalar::Bool(false)),
            21 => Ok(SimpleScalar::Bool(true)),
            22 => Ok(SimpleScalar::Null),
            24 => {
                let value = self.take_byte()?;
                Err(CodecError::SimpleValueRefused {
                    value,
                    offset: item_offset,
                })
            }
            28..=30 => Err(CodecError::ReservedAdditionalInfo {
                info,
                offset: item_offset,
            }),
            31 => Err(CodecError::IndefiniteLength {
                offset: item_offset,
            }),
            _ => Err(CodecError::SimpleValueRefused {
                value: info,
                offset: item_offset,
            }),
        }
    }

    pub(crate) fn decode_float(&mut self, info: u8, item_offset: usize) -> Result<f64, CodecError> {
        match info {
            25 => {
                let raw = self.take_u64(2)?;
                let bits16 = u16::from_be_bytes([raw[0], raw[1]]);
                if (bits16 & 0x7c00) == 0x7c00 && (bits16 & 0x03ff) != 0 {
                    if bits16 != 0x7e00 {
                        return Err(CodecError::NonCanonicalNan {
                            offset: item_offset,
                        });
                    }
                    return Ok(f64::NAN);
                }
                Ok(f16_bits_to_f64(bits16))
            }
            26 => {
                let raw = self.take_u64(4)?;
                let bits32 = u32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]);
                if is_nan_f32_bits(bits32) {
                    return Err(CodecError::NonCanonicalNan {
                        offset: item_offset,
                    });
                }
                let val64 = f32_bits_to_f64(bits32);
                if f64_to_f16_exact(val64).is_some() {
                    return Err(CodecError::FloatNotShortest {
                        width: 4,
                        offset: item_offset,
                    });
                }
                Ok(val64)
            }
            _ => {
                let raw = self.take_u64(8)?;
                let bits64 = u64::from_be_bytes([
                    raw[0], raw[1], raw[2], raw[3], raw[4], raw[5], raw[6], raw[7],
                ]);
                if is_nan_f64_bits(bits64) {
                    return Err(CodecError::NonCanonicalNan {
                        offset: item_offset,
                    });
                }
                let val64 = f64::from_bits(bits64);
                if f64_to_f16_exact(val64).is_some() || f64_to_f32_exact(val64).is_some() {
                    return Err(CodecError::FloatNotShortest {
                        width: 8,
                        offset: item_offset,
                    });
                }
                Ok(val64)
            }
        }
    }

    pub(crate) fn decode_simple(
        &mut self,
        info: u8,
        item_offset: usize,
    ) -> Result<SimpleScalar, CodecError> {
        if matches!(info, 25..=27) {
            self.decode_float(info, item_offset)
                .map(SimpleScalar::Float)
        } else {
            self.decode_simple_non_float(info, item_offset)
        }
    }

    pub(crate) fn read_first_map_key_slices(
        &mut self,
    ) -> Result<(&'a [u8], ValidUtf8<'a>), CodecError> {
        let key_start = self.pos;
        let head = self.take_byte()?;
        let major = head >> 5;
        let info = head & 0x1f;
        if major != MAJOR_TEXT {
            return Err(CodecError::MapKeyNotText { offset: key_start });
        }
        let length = self.take_argument(major, info, key_start)?;
        let text_offset = self.pos;
        let raw = self.take_u64(length)?;
        let text = validate_utf8(raw, text_offset)?;
        let encoded = &self.data[key_start..self.pos];
        Ok((encoded, text))
    }

    pub(crate) fn read_next_map_key_slices(
        &mut self,
        prev_utf8: &'a [u8],
    ) -> Result<(&'a [u8], ValidUtf8<'a>), CodecError> {
        let key_start = self.pos;
        let (encoded, text) = self.read_first_map_key_slices()?;
        match canonical_key_cmp(valid_utf8_as_bytes(text), prev_utf8) {
            Ordering::Equal => Err(CodecError::DuplicateMapKey { offset: key_start }),
            Ordering::Less => Err(CodecError::MapKeysNotSorted { offset: key_start }),
            Ordering::Greater => Ok((encoded, text)),
        }
    }

    pub(crate) fn next_item(
        &mut self,
        current_depth: usize,
        owed_bytes: u64,
    ) -> Result<StepItem<'a>, CodecError> {
        let item_offset = self.pos;
        let head = self.take_byte()?;
        let major = head >> 5;
        let info = head & 0x1f;

        if major == MAJOR_SIMPLE {
            return Ok(StepItem::Scalar(SimpleOrInt::Simple(
                self.decode_simple(info, item_offset)?,
            )));
        }

        self.next_non_simple_item(major, info, item_offset, current_depth, owed_bytes)
    }

    #[cfg(kani)]
    pub(crate) fn next_item_non_float(
        &mut self,
        current_depth: usize,
        owed_bytes: u64,
    ) -> Result<StepItem<'a>, CodecError> {
        let item_offset = self.pos;
        let head = self.take_byte()?;
        let major = head >> 5;
        let info = head & 0x1f;

        if major == MAJOR_SIMPLE {
            return Ok(StepItem::Scalar(SimpleOrInt::Simple(
                self.decode_simple_non_float(info, item_offset)?,
            )));
        }

        self.next_non_simple_item(major, info, item_offset, current_depth, owed_bytes)
    }

    fn next_non_simple_item(
        &mut self,
        major: u8,
        info: u8,
        item_offset: usize,
        current_depth: usize,
        owed_bytes: u64,
    ) -> Result<StepItem<'a>, CodecError> {
        let argument = self.take_argument(major, info, item_offset)?;
        match major {
            MAJOR_UINT => Ok(StepItem::Scalar(SimpleOrInt::Int(i128::from(argument)))),
            MAJOR_NINT => Ok(StepItem::Scalar(SimpleOrInt::Int(
                -1_i128 - i128::from(argument),
            ))),
            MAJOR_BYTES => Ok(StepItem::Bytes(self.take_u64(argument)?)),
            MAJOR_TEXT => {
                let text_offset = self.pos;
                let raw = self.take_u64(argument)?;
                Ok(StepItem::Text(validate_utf8(raw, text_offset)?))
            }
            MAJOR_TAG => Err(CodecError::TagRefused {
                tag: argument,
                offset: item_offset,
            }),
            MAJOR_ARRAY => {
                if current_depth >= MAX_DEPTH {
                    return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
                }
                let cap = if argument > 0 {
                    let min_needed = owed_bytes.saturating_add(argument);
                    let actual = self.remaining();
                    if min_needed > actual as u64 {
                        return Err(CodecError::Truncated {
                            expected: min_needed,
                            actual,
                            offset: self.pos,
                        });
                    }
                    argument as usize
                } else {
                    0
                };
                Ok(StepItem::ArrayStart {
                    count: argument,
                    cap,
                })
            }
            _ => {
                if current_depth >= MAX_DEPTH {
                    return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
                }
                if argument > 0 {
                    let (_first_key_encoded, first_key_text) = self.read_first_map_key_slices()?;
                    let map_needed = (argument - 1).saturating_mul(2).saturating_add(1);
                    let min_needed = owed_bytes.saturating_add(map_needed);
                    let actual = self.remaining();
                    if min_needed > actual as u64 {
                        return Err(CodecError::Truncated {
                            expected: min_needed,
                            actual,
                            offset: self.pos,
                        });
                    }
                    let cap = argument as usize;
                    Ok(StepItem::MapStart {
                        count: argument,
                        cap,
                        #[cfg(kani)]
                        first_key_encoded: _first_key_encoded,
                        first_key_text,
                    })
                } else {
                    Ok(StepItem::MapStart {
                        count: 0,
                        cap: 0,
                        #[cfg(kani)]
                        first_key_encoded: &[],
                        first_key_text: empty_valid_utf8(),
                    })
                }
            }
        }
    }
}

/// Fast path for top-level empty input, integers, simple values, floats, and tags.
///
/// Returns `None` when the first item is a byte string, text string, array, or map.
pub(crate) fn decode_scalar_item(data: &[u8]) -> Option<Result<SimpleOrInt, CodecError>> {
    let mut decoder = Decoder::new(data);
    let head = match decoder.take_byte() {
        Ok(byte) => byte,
        Err(err) => return Some(Err(err)),
    };
    let major = head >> 5;
    let info = head & 0x1f;
    match major {
        MAJOR_SIMPLE => {
            let scalar = match decoder.decode_simple(info, 0) {
                Ok(value) => value,
                Err(err) => return Some(Err(err)),
            };
            if decoder.pos != data.len() {
                return Some(Err(CodecError::TrailingBytes {
                    offset: decoder.pos,
                }));
            }
            Some(Ok(SimpleOrInt::Simple(scalar)))
        }
        MAJOR_UINT | MAJOR_NINT | MAJOR_TAG => {
            let argument = match decoder.take_argument(major, info, 0) {
                Ok(value) => value,
                Err(err) => return Some(Err(err)),
            };
            if major == MAJOR_TAG {
                return Some(Err(CodecError::TagRefused {
                    tag: argument,
                    offset: 0,
                }));
            }
            if decoder.pos != data.len() {
                return Some(Err(CodecError::TrailingBytes {
                    offset: decoder.pos,
                }));
            }
            let integer = if major == MAJOR_UINT {
                i128::from(argument)
            } else {
                -1_i128 - i128::from(argument)
            };
            Some(Ok(SimpleOrInt::Int(integer)))
        }
        _ => None,
    }
}

/// Decode exactly one deterministically encoded CBOR item from `data`.
#[cfg(feature = "alloc")]
pub(crate) fn decode(data: &[u8]) -> Result<Value, CodecError> {
    if let Some(result) = decode_scalar_item(data) {
        return result.map(SimpleOrInt::into_value);
    }
    let mut decoder = Decoder::new(data);
    let value = decode_item_at_depth(&mut decoder, 0, 0)?;
    if decoder.pos != data.len() {
        return Err(CodecError::TrailingBytes {
            offset: decoder.pos,
        });
    }
    Ok(value)
}

/// Decode one complete deterministic CBOR item from `decoder` starting at `base_depth`.
#[cfg(feature = "alloc")]
pub(crate) fn decode_item_at_depth<'a>(
    decoder: &mut Decoder<'a>,
    base_depth: usize,
    base_owed_bytes: u64,
) -> Result<Value, CodecError> {
    let mut stack: Vec<DecodeFrame<'a>> = Vec::new();
    let mut owed_bytes: u64 = base_owed_bytes;

    loop {
        let mut value = match decoder.next_item(base_depth + stack.len(), owed_bytes)? {
            StepItem::Scalar(scalar) => scalar.into_value(),
            StepItem::Bytes(bytes) => Value::Bytes(bytes.to_vec()),
            StepItem::Text(text) => Value::Text(valid_utf8_to_string(text)),
            StepItem::ArrayStart { count, cap } => {
                if count > 0 {
                    owed_bytes += count - 1;
                    stack.push(DecodeFrame::Array {
                        items: Vec::with_capacity(cap),
                        remaining: count,
                    });
                    continue;
                }
                Value::Array(Vec::new())
            }
            StepItem::MapStart {
                count,
                cap,
                first_key_text,
                ..
            } => {
                if count > 0 {
                    owed_bytes += (count - 1) * 2;
                    stack.push(DecodeFrame::Map {
                        map: Map::with_capacity(cap),
                        remaining: count,
                        prev_utf8: valid_utf8_as_bytes(first_key_text),
                        pending_key: valid_utf8_to_string(first_key_text),
                    });
                    continue;
                }
                Value::Map(Map::new())
            }
        };

        loop {
            let Some(frame) = stack.last_mut() else {
                debug_assert_eq!(owed_bytes, base_owed_bytes);
                return Ok(value);
            };
            match frame {
                DecodeFrame::Array { items, remaining } => {
                    items.push(value);
                    *remaining -= 1;
                    if *remaining > 0 {
                        owed_bytes -= 1;
                        break;
                    }
                }
                DecodeFrame::Map {
                    map,
                    remaining,
                    prev_utf8,
                    pending_key,
                } => {
                    let key = core::mem::take(pending_key);
                    map.push_sorted_unchecked(key, value);
                    *remaining -= 1;
                    if *remaining > 0 {
                        owed_bytes -= 2;
                        let (_encoded_key, text) = decoder.read_next_map_key_slices(prev_utf8)?;
                        *prev_utf8 = valid_utf8_as_bytes(text);
                        *pending_key = valid_utf8_to_string(text);
                        break;
                    }
                }
            }
            value = match stack.pop().expect("stack is non-empty") {
                DecodeFrame::Array { items, .. } => Value::Array(items),
                DecodeFrame::Map { map, .. } => Value::Map(map),
            };
        }
    }
}
