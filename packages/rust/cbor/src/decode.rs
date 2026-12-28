use alloc::string::String;
use alloc::vec::Vec;

use crate::MAX_DEPTH;
use crate::error::CodecError;
use crate::float::{f16_bits_to_f64, f64_to_f16_exact, f64_to_f32_exact};
use crate::value::{Map, Value};

const MAJOR_UINT: u8 = 0;
const MAJOR_NINT: u8 = 1;
const MAJOR_BYTES: u8 = 2;
const MAJOR_TEXT: u8 = 3;
const MAJOR_ARRAY: u8 = 4;
const MAJOR_MAP: u8 = 5;
const MAJOR_TAG: u8 = 6;
const MAJOR_SIMPLE: u8 = 7;

enum DecodeFrame<'a> {
    Array {
        items: Vec<Value>,
        remaining: u64,
    },
    Map {
        map: Map,
        remaining: u64,
        previous_key: Option<&'a [u8]>,
        pending_key: String,
    },
}

struct Decoder<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> Decoder<'a> {
    #[inline]
    fn remaining(&self) -> usize {
        self.data.len() - self.pos
    }

    #[inline]
    fn take_byte(&mut self) -> Result<u8, CodecError> {
        let Some(&byte) = self.data.get(self.pos) else {
            return Err(CodecError::Truncated {
                wanted: 1,
                left: 0,
                offset: self.pos,
            });
        };
        self.pos += 1;
        Ok(byte)
    }

    #[inline]
    fn take_u64(&mut self, count: u64) -> Result<&'a [u8], CodecError> {
        let left = self.remaining();
        if count > left as u64 {
            return Err(CodecError::Truncated {
                wanted: count,
                left,
                offset: self.pos,
            });
        }
        let len = count as usize;
        let start = self.pos;
        let end = start + len;
        self.pos = end;
        Ok(&self.data[start..end])
    }

    fn take_argument(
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

    fn decode_simple(&mut self, info: u8, item_offset: usize) -> Result<Value, CodecError> {
        match info {
            20 => Ok(Value::Bool(false)),
            21 => Ok(Value::Bool(true)),
            22 => Ok(Value::Null),
            24 => {
                let value = self.take_byte()?;
                Err(CodecError::SimpleValueRefused {
                    value,
                    offset: item_offset,
                })
            }
            25 => {
                let raw = self.take_u64(2)?;
                let bits16 = u16::from_be_bytes([raw[0], raw[1]]);
                if (bits16 & 0x7c00) == 0x7c00 && (bits16 & 0x03ff) != 0 {
                    if bits16 != 0x7e00 {
                        return Err(CodecError::NonCanonicalNan {
                            offset: item_offset,
                        });
                    }
                    return Ok(Value::Float(f64::NAN));
                }
                Ok(Value::Float(f16_bits_to_f64(bits16)))
            }
            26 => {
                let raw = self.take_u64(4)?;
                let bits32 = u32::from_be_bytes([raw[0], raw[1], raw[2], raw[3]]);
                let val32 = f32::from_bits(bits32);
                if val32.is_nan() {
                    return Err(CodecError::NonCanonicalNan {
                        offset: item_offset,
                    });
                }
                let val64 = f64::from(val32);
                if f64_to_f16_exact(val64).is_some() {
                    return Err(CodecError::FloatNotShortest {
                        width: 4,
                        offset: item_offset,
                    });
                }
                Ok(Value::Float(val64))
            }
            27 => {
                let raw = self.take_u64(8)?;
                let bits64 = u64::from_be_bytes([
                    raw[0], raw[1], raw[2], raw[3], raw[4], raw[5], raw[6], raw[7],
                ]);
                let val64 = f64::from_bits(bits64);
                if val64.is_nan() {
                    return Err(CodecError::NonCanonicalNan {
                        offset: item_offset,
                    });
                }
                if f64_to_f16_exact(val64).is_some() || f64_to_f32_exact(val64).is_some() {
                    return Err(CodecError::FloatNotShortest {
                        width: 8,
                        offset: item_offset,
                    });
                }
                Ok(Value::Float(val64))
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

    fn read_text(&mut self, length: u64) -> Result<String, CodecError> {
        let text_offset = self.pos;
        let raw = self.take_u64(length)?;
        let text = core::str::from_utf8(raw).map_err(|_| CodecError::InvalidUtf8 {
            offset: text_offset,
        })?;
        Ok(String::from(text))
    }

    fn read_map_key(
        &mut self,
        previous_key: Option<&'a [u8]>,
    ) -> Result<(&'a [u8], String), CodecError> {
        let key_start = self.pos;
        let head = self.take_byte()?;
        let major = head >> 5;
        let info = head & 0x1f;
        if major != MAJOR_TEXT {
            return Err(CodecError::MapKeyNotText { offset: key_start });
        }
        let length = self.take_argument(major, info, key_start)?;
        let text = self.read_text(length)?;
        let encoded = &self.data[key_start..self.pos];
        if let Some(prev) = previous_key {
            if encoded == prev {
                return Err(CodecError::DuplicateMapKey { offset: key_start });
            }
            if encoded < prev {
                return Err(CodecError::MapKeysNotSorted { offset: key_start });
            }
        }
        Ok((encoded, text))
    }
}

/// Decode exactly one deterministically encoded CBOR item from `data`.
///
/// Decoding uses an explicit heap stack so containers up to [`MAX_DEPTH`] deep use
/// constant call-stack space, and caps upfront container allocations by the remaining
/// input length so truncated 64-bit length prefixes fail in constant memory.
///
/// # Errors
///
/// Returns [`CodecError`] when `data` is truncated, has trailing bytes, nests deeper
/// than [`MAX_DEPTH`], or violates any RFC 8949 section 4.2.1 canonical rule.
pub fn decode(data: &[u8]) -> Result<Value, CodecError> {
    let mut decoder = Decoder { data, pos: 0 };
    let mut stack: Vec<DecodeFrame<'_>> = Vec::new();

    loop {
        let item_offset = decoder.pos;
        let head = decoder.take_byte()?;
        let major = head >> 5;
        let info = head & 0x1f;

        let mut value = if major == MAJOR_SIMPLE {
            decoder.decode_simple(info, item_offset)?
        } else {
            let argument = decoder.take_argument(major, info, item_offset)?;
            match major {
                MAJOR_UINT => Value::Int(i128::from(argument)),
                MAJOR_NINT => Value::Int(-1_i128 - i128::from(argument)),
                MAJOR_BYTES => Value::Bytes(decoder.take_u64(argument)?.to_vec()),
                MAJOR_TEXT => Value::Text(decoder.read_text(argument)?),
                MAJOR_TAG => {
                    return Err(CodecError::TagRefused {
                        tag: argument,
                        offset: item_offset,
                    });
                }
                MAJOR_ARRAY => {
                    if stack.len() >= MAX_DEPTH {
                        return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
                    }
                    if argument > 0 {
                        let cap = usize::try_from(argument)
                            .unwrap_or(usize::MAX)
                            .min(decoder.remaining());
                        stack.push(DecodeFrame::Array {
                            items: Vec::with_capacity(cap),
                            remaining: argument,
                        });
                        continue;
                    }
                    Value::Array(Vec::new())
                }
                _ => {
                    if stack.len() >= MAX_DEPTH {
                        return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
                    }
                    if argument > 0 {
                        let cap = usize::try_from(argument)
                            .unwrap_or(usize::MAX)
                            .min(decoder.remaining() / 2);
                        let (encoded_key, text) = decoder.read_map_key(None)?;
                        stack.push(DecodeFrame::Map {
                            map: Map::with_capacity(cap),
                            remaining: argument,
                            previous_key: Some(encoded_key),
                            pending_key: text,
                        });
                        continue;
                    }
                    Value::Map(Map::new())
                }
            }
        };

        loop {
            let Some(frame) = stack.last_mut() else {
                if decoder.pos != data.len() {
                    return Err(CodecError::TrailingBytes {
                        offset: decoder.pos,
                    });
                }
                return Ok(value);
            };
            match frame {
                DecodeFrame::Array { items, remaining } => {
                    items.push(value);
                    *remaining -= 1;
                    if *remaining > 0 {
                        break;
                    }
                }
                DecodeFrame::Map {
                    map,
                    remaining,
                    previous_key,
                    pending_key,
                } => {
                    let key = core::mem::take(pending_key);
                    map.push_sorted_unchecked(key, value);
                    *remaining -= 1;
                    if *remaining > 0 {
                        let (encoded_key, text) = decoder.read_map_key(*previous_key)?;
                        *previous_key = Some(encoded_key);
                        *pending_key = text;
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
