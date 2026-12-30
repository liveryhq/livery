#[cfg(feature = "alloc")]
use alloc::string::String;
#[cfg(feature = "alloc")]
use alloc::vec::Vec;

use crate::error::CodecError;
#[cfg(feature = "alloc")]
use crate::float::encode_float_bytes;
#[cfg(feature = "alloc")]
use crate::value::Value;
#[cfg(feature = "alloc")]
use crate::{MAJOR_ARRAY, MAJOR_BYTES, MAJOR_MAP, MAJOR_TEXT, MAX_DEPTH, SMALL_DEPTH};
use crate::{MAJOR_NINT, MAJOR_UINT};

/// Return the canonical encoded byte length of a CBOR item header for `argument`.
#[inline]
pub const fn head_len(argument: u64) -> usize {
    if argument < 24 {
        1
    } else if argument <= u8::MAX as u64 {
        2
    } else if argument <= u16::MAX as u64 {
        3
    } else if argument <= u32::MAX as u64 {
        5
    } else {
        9
    }
}

#[inline]
pub(crate) const fn write_head_bytes(major: u8, argument: u64) -> ([u8; 9], usize) {
    let prefix = major << 5;
    if argument < 24 {
        ([prefix | argument as u8, 0, 0, 0, 0, 0, 0, 0, 0], 1)
    } else if argument <= u8::MAX as u64 {
        ([prefix | 24, argument as u8, 0, 0, 0, 0, 0, 0, 0], 2)
    } else if argument <= u16::MAX as u64 {
        let [b0, b1] = (argument as u16).to_be_bytes();
        ([prefix | 25, b0, b1, 0, 0, 0, 0, 0, 0], 3)
    } else if argument <= u32::MAX as u64 {
        let [b0, b1, b2, b3] = (argument as u32).to_be_bytes();
        ([prefix | 26, b0, b1, b2, b3, 0, 0, 0, 0], 5)
    } else {
        let [b0, b1, b2, b3, b4, b5, b6, b7] = argument.to_be_bytes();
        ([prefix | 27, b0, b1, b2, b3, b4, b5, b6, b7], 9)
    }
}

#[inline]
pub(crate) const fn encode_int_bytes(n: i128) -> Result<([u8; 9], usize), CodecError> {
    if n >= 0 {
        if n > u64::MAX as i128 {
            return Err(CodecError::IntegerOutOfRange { value: n });
        }
        Ok(write_head_bytes(MAJOR_UINT, n as u64))
    } else {
        let mag = -1_i128 - n;
        if mag > u64::MAX as i128 {
            return Err(CodecError::IntegerOutOfRange { value: n });
        }
        Ok(write_head_bytes(MAJOR_NINT, mag as u64))
    }
}

#[cfg(feature = "alloc")]
#[inline]
fn encode_int_valid_bytes(n: i128) -> ([u8; 9], usize) {
    if n >= 0 {
        write_head_bytes(MAJOR_UINT, n as u64)
    } else {
        write_head_bytes(MAJOR_NINT, (-1_i128 - n) as u64)
    }
}

#[cfg(feature = "alloc")]
#[derive(Copy, Clone)]
enum EncodeFrame<'a> {
    Array(&'a [Value]),
    Map(&'a [(String, Value)]),
}

#[cfg(feature = "alloc")]
enum OutBuf<'a> {
    Vec(&'a mut Vec<u8>),
    Slice { buf: &'a mut [u8], pos: usize },
}

#[cfg(feature = "alloc")]
impl OutBuf<'_> {
    #[inline]
    fn push(&mut self, byte: u8) {
        match self {
            Self::Vec(out) => out.push(byte),
            Self::Slice { buf, pos } => {
                buf[*pos] = byte;
                *pos += 1;
            }
        }
    }

    #[inline]
    fn extend_from_slice(&mut self, bytes: &[u8]) {
        match self {
            Self::Vec(out) => out.extend_from_slice(bytes),
            Self::Slice { buf, pos } => {
                let end = *pos + bytes.len();
                buf[*pos..end].copy_from_slice(bytes);
                *pos = end;
            }
        }
    }

    #[inline]
    fn write_head(&mut self, major: u8, argument: u64) {
        let (buf, len) = write_head_bytes(major, argument);
        self.extend_from_slice(&buf[..len]);
    }

    #[inline]
    fn write_sized(&mut self, major: u8, bytes: &[u8]) {
        self.write_head(major, bytes.len() as u64);
        self.extend_from_slice(bytes);
    }
}

#[cfg(feature = "alloc")]
#[inline]
fn sized_len_u64(payload_len: usize) -> u64 {
    (head_len(payload_len as u64) as u64).saturating_add(payload_len as u64)
}

#[cfg(feature = "alloc")]
#[inline]
pub(crate) fn finalize_encoded_len(total: u64) -> Result<usize, CodecError> {
    if total > isize::MAX as u64 {
        return Err(CodecError::LengthOverflow { total });
    }
    Ok(total as usize)
}

/// Compute the exact canonical encoded byte length and peak container stack depth of
/// `value` starting at `base_depth`.
///
/// Uses a small inline stack (`SMALL_DEPTH = 16`) for shallow containers and spills to
/// a `#[cold]` `MAX_DEPTH` stack only when nesting exceeds 16, performing zero heap
/// allocations and constant call-stack space up to [`MAX_DEPTH`].
#[cfg(feature = "alloc")]
pub(crate) fn measure_at_depth(
    root: &Value,
    base_depth: usize,
) -> Result<(usize, usize), CodecError> {
    match root {
        Value::Bool(_) | Value::Null => Ok((1, 0)),
        Value::Int(n) => encode_int_bytes(*n).map(|(_, len)| (len, 0)),
        Value::Float(v) => Ok((encode_float_bytes(*v).1, 0)),
        Value::Bytes(bytes) => Ok((finalize_encoded_len(sized_len_u64(bytes.len()))?, 0)),
        Value::Text(text) => Ok((finalize_encoded_len(sized_len_u64(text.len()))?, 0)),
        Value::Array(items) if items.is_empty() => {
            if base_depth >= MAX_DEPTH {
                return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
            }
            Ok((1, 0))
        }
        Value::Map(map) if map.is_empty() => {
            if base_depth >= MAX_DEPTH {
                return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
            }
            Ok((1, 0))
        }
        _ => {
            let mut small = [EncodeFrame::Array(&[]); SMALL_DEPTH];
            let (total, max_sp) = measure_container_with(root, base_depth, &mut small)?;
            if max_sp == usize::MAX {
                let (deep_total, deep_max_sp) = measure_container_deep(root, base_depth)?;
                return Ok((finalize_encoded_len(deep_total)?, deep_max_sp));
            }
            Ok((finalize_encoded_len(total)?, max_sp))
        }
    }
}

#[cfg(feature = "alloc")]
#[cold]
#[inline(never)]
fn measure_container_deep(root: &Value, base_depth: usize) -> Result<(u64, usize), CodecError> {
    let mut big = [EncodeFrame::Array(&[]); MAX_DEPTH];
    measure_container_with(root, base_depth, &mut big)
}

#[cfg(feature = "alloc")]
fn measure_container_with<'a>(
    root: &'a Value,
    base_depth: usize,
    stack: &mut [EncodeFrame<'a>],
) -> Result<(u64, usize), CodecError> {
    let mut sp: usize = 0;
    let mut max_sp: usize = 0;
    let mut total: u64 = 0;
    let mut current = root;

    loop {
        match current {
            Value::Bool(_) | Value::Null => total = total.saturating_add(1),
            Value::Int(n) => total = total.saturating_add(encode_int_bytes(*n)?.1 as u64),
            Value::Float(v) => total = total.saturating_add(encode_float_bytes(*v).1 as u64),
            Value::Bytes(bytes) => total = total.saturating_add(sized_len_u64(bytes.len())),
            Value::Text(text) => total = total.saturating_add(sized_len_u64(text.len())),
            Value::Array(items) => {
                if base_depth + sp >= MAX_DEPTH {
                    return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
                }
                total = total.saturating_add(head_len(items.len() as u64) as u64);
                if let Some((first, rest)) = items.split_first() {
                    if sp == stack.len() {
                        return Ok((0, usize::MAX));
                    }
                    stack[sp] = EncodeFrame::Array(rest);
                    sp += 1;
                    max_sp = max_sp.max(sp);
                    current = first;
                    continue;
                }
            }
            Value::Map(map) => {
                if base_depth + sp >= MAX_DEPTH {
                    return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
                }
                let entries = map.as_slice();
                total = total.saturating_add(head_len(entries.len() as u64) as u64);
                if let Some(((key, first_val), rest)) = entries.split_first() {
                    if sp == stack.len() {
                        return Ok((0, usize::MAX));
                    }
                    total = total.saturating_add(sized_len_u64(key.len()));
                    stack[sp] = EncodeFrame::Map(rest);
                    sp += 1;
                    max_sp = max_sp.max(sp);
                    current = first_val;
                    continue;
                }
            }
        }

        loop {
            if sp == 0 {
                return Ok((total, max_sp));
            }
            match &mut stack[sp - 1] {
                EncodeFrame::Array(rest) => {
                    if let Some((next, tail)) = rest.split_first() {
                        *rest = tail;
                        current = next;
                        break;
                    }
                    sp -= 1;
                }
                EncodeFrame::Map(rest) => {
                    if let Some(((key, next), tail)) = rest.split_first() {
                        total = total.saturating_add(sized_len_u64(key.len()));
                        *rest = tail;
                        current = next;
                        break;
                    }
                    sp -= 1;
                }
            }
        }
    }
}

/// Compute the exact canonical encoded byte length of `value`.
#[cfg(feature = "alloc")]
pub(crate) fn encoded_len(value: &Value) -> Result<usize, CodecError> {
    measure_at_depth(value, 0).map(|(len, _)| len)
}

/// Encode `value` deterministically into a new `Vec<u8>`.
#[cfg(feature = "alloc")]
pub(crate) fn encode(value: &Value) -> Result<Vec<u8>, CodecError> {
    let (len, max_sp) = measure_at_depth(value, 0)?;
    let mut out = Vec::with_capacity(len);
    encode_valid_into_buf(value, max_sp, &mut OutBuf::Vec(&mut out));
    Ok(out)
}

/// Append the deterministic encoding of `value` to `out`.
#[cfg(feature = "alloc")]
pub(crate) fn encode_into(value: &Value, out: &mut Vec<u8>) -> Result<(), CodecError> {
    let (len, max_sp) = measure_at_depth(value, 0)?;
    out.reserve(len);
    encode_valid_into_buf(value, max_sp, &mut OutBuf::Vec(out));
    Ok(())
}

/// Encode `value` deterministically into the prefix of caller-owned slice `out`.
#[cfg(feature = "alloc")]
pub(crate) fn encode_into_slice(value: &Value, out: &mut [u8]) -> Result<usize, CodecError> {
    let (len, max_sp) = measure_at_depth(value, 0)?;
    if len > out.len() {
        return Err(CodecError::BufferTooSmall {
            needed: len,
            capacity: out.len(),
        });
    }
    encode_valid_into_buf(
        value,
        max_sp,
        &mut OutBuf::Slice {
            buf: &mut out[..len],
            pos: 0,
        },
    );
    Ok(len)
}

/// Append a value already validated by [`measure_at_depth`] directly to `out`.
#[cfg(feature = "alloc")]
pub(crate) fn encode_valid_into(root: &Value, max_sp: usize, out: &mut Vec<u8>) {
    encode_valid_into_buf(root, max_sp, &mut OutBuf::Vec(out));
}

/// Write a value already validated by [`measure_at_depth`] into an exact-sized slice.
#[cfg(feature = "alloc")]
pub(crate) fn encode_valid_into_slice(root: &Value, max_sp: usize, out: &mut [u8]) {
    encode_valid_into_buf(root, max_sp, &mut OutBuf::Slice { buf: out, pos: 0 });
}

#[cfg(feature = "alloc")]
fn encode_valid_into_buf(root: &Value, max_sp: usize, out: &mut OutBuf<'_>) {
    match root {
        Value::Bool(false) => out.push(0xf4),
        Value::Bool(true) => out.push(0xf5),
        Value::Null => out.push(0xf6),
        Value::Int(n) => {
            let (buf, len) = encode_int_valid_bytes(*n);
            out.extend_from_slice(&buf[..len]);
        }
        Value::Float(v) => {
            let (buf, len) = encode_float_bytes(*v);
            out.extend_from_slice(&buf[..len]);
        }
        Value::Bytes(bytes) => out.write_sized(MAJOR_BYTES, bytes),
        Value::Text(text) => out.write_sized(MAJOR_TEXT, text.as_bytes()),
        Value::Array(items) if items.is_empty() => out.push(0x80),
        Value::Map(map) if map.is_empty() => out.push(0xa0),
        _ if max_sp <= SMALL_DEPTH => {
            let mut small = [EncodeFrame::Array(&[]); SMALL_DEPTH];
            encode_valid_container_with(root, out, &mut small);
        }
        _ => encode_valid_container_deep(root, out),
    }
}

#[cfg(feature = "alloc")]
#[cold]
#[inline(never)]
fn encode_valid_container_deep(root: &Value, out: &mut OutBuf<'_>) {
    let mut big = [EncodeFrame::Array(&[]); MAX_DEPTH];
    encode_valid_container_with(root, out, &mut big);
}

#[cfg(feature = "alloc")]
fn encode_valid_container_with<'a>(
    root: &'a Value,
    out: &mut OutBuf<'_>,
    stack: &mut [EncodeFrame<'a>],
) {
    let mut sp: usize = 0;
    let mut current = root;

    loop {
        match current {
            Value::Bool(false) => out.push(0xf4),
            Value::Bool(true) => out.push(0xf5),
            Value::Null => out.push(0xf6),
            Value::Int(n) => {
                let (buf, len) = encode_int_valid_bytes(*n);
                out.extend_from_slice(&buf[..len]);
            }
            Value::Float(v) => {
                let (buf, len) = encode_float_bytes(*v);
                out.extend_from_slice(&buf[..len]);
            }
            Value::Bytes(bytes) => out.write_sized(MAJOR_BYTES, bytes),
            Value::Text(text) => out.write_sized(MAJOR_TEXT, text.as_bytes()),
            Value::Array(items) => {
                out.write_head(MAJOR_ARRAY, items.len() as u64);
                if let Some((first, rest)) = items.split_first() {
                    stack[sp] = EncodeFrame::Array(rest);
                    sp += 1;
                    current = first;
                    continue;
                }
            }
            Value::Map(map) => {
                let entries = map.as_slice();
                out.write_head(MAJOR_MAP, entries.len() as u64);
                if let Some(((key, first_val), rest)) = entries.split_first() {
                    out.write_sized(MAJOR_TEXT, key.as_bytes());
                    stack[sp] = EncodeFrame::Map(rest);
                    sp += 1;
                    current = first_val;
                    continue;
                }
            }
        }

        loop {
            if sp == 0 {
                return;
            }
            match &mut stack[sp - 1] {
                EncodeFrame::Array(rest) => {
                    if let Some((next, tail)) = rest.split_first() {
                        *rest = tail;
                        current = next;
                        break;
                    }
                    sp -= 1;
                }
                EncodeFrame::Map(rest) => {
                    if let Some(((key, next), tail)) = rest.split_first() {
                        out.write_sized(MAJOR_TEXT, key.as_bytes());
                        *rest = tail;
                        current = next;
                        break;
                    }
                    sp -= 1;
                }
            }
        }
    }
}
