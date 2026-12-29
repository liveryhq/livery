use alloc::string::String;
use alloc::vec::Vec;

use crate::error::CodecError;
use crate::float::{encode_float_bytes, encode_float_into};
use crate::value::Value;
use crate::{MAJOR_ARRAY, MAJOR_BYTES, MAJOR_MAP, MAJOR_NINT, MAJOR_TEXT, MAJOR_UINT, MAX_DEPTH};

#[derive(Copy, Clone)]
enum EncodeFrame<'a> {
    Array(&'a [Value]),
    Map(&'a [(String, Value)]),
}

#[inline]
fn sized_len(payload_len: usize) -> usize {
    head_len(payload_len as u64) + payload_len
}

#[inline]
fn write_sized(major: u8, bytes: &[u8], out: &mut Vec<u8>) {
    write_head(major, bytes.len() as u64, out);
    out.extend_from_slice(bytes);
}

/// Return the canonical encoded byte length of a CBOR item header for `argument`.
#[inline]
pub(crate) fn head_len(argument: u64) -> usize {
    if argument < 24 {
        1
    } else if argument <= u64::from(u8::MAX) {
        2
    } else if argument <= u64::from(u16::MAX) {
        3
    } else if argument <= u64::from(u32::MAX) {
        5
    } else {
        9
    }
}

/// Compute the exact canonical encoded byte length of `value` starting at `base_depth`.
///
/// Uses a fixed stack array only when `value` is a non-empty container so measuring any
/// value performs zero heap allocations and constant call-stack space up to [`MAX_DEPTH`].
pub(crate) fn encoded_len_at_depth(root: &Value, base_depth: usize) -> Result<usize, CodecError> {
    match root {
        Value::Bool(_) | Value::Null => Ok(1),
        Value::Int(n) => encode_int_bytes(*n).map(|(_, len)| len),
        Value::Float(v) => Ok(encode_float_bytes(*v).1),
        Value::Bytes(bytes) => Ok(sized_len(bytes.len())),
        Value::Text(text) => Ok(sized_len(text.len())),
        Value::Array(items) if items.is_empty() => {
            if base_depth >= MAX_DEPTH {
                return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
            }
            Ok(1)
        }
        Value::Map(map) if map.is_empty() => {
            if base_depth >= MAX_DEPTH {
                return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
            }
            Ok(1)
        }
        _ => encoded_len_container(root, base_depth),
    }
}

fn encoded_len_container(root: &Value, base_depth: usize) -> Result<usize, CodecError> {
    let mut stack = [EncodeFrame::Array(&[]); MAX_DEPTH];
    let mut sp: usize = 0;
    let mut total: usize = 0;
    let mut current = root;

    loop {
        match current {
            Value::Bool(_) | Value::Null => total += 1,
            Value::Int(n) => total += encode_int_bytes(*n)?.1,
            Value::Float(v) => total += encode_float_bytes(*v).1,
            Value::Bytes(bytes) => total += sized_len(bytes.len()),
            Value::Text(text) => total += sized_len(text.len()),
            Value::Array(items) => {
                if base_depth + sp >= MAX_DEPTH {
                    return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
                }
                total += head_len(items.len() as u64);
                if let Some((first, rest)) = items.split_first() {
                    stack[sp] = EncodeFrame::Array(rest);
                    sp += 1;
                    current = first;
                    continue;
                }
            }
            Value::Map(map) => {
                if base_depth + sp >= MAX_DEPTH {
                    return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
                }
                let entries = map.as_slice();
                total += head_len(entries.len() as u64);
                if let Some(((key, first_val), rest)) = entries.split_first() {
                    total += sized_len(key.len());
                    stack[sp] = EncodeFrame::Map(rest);
                    sp += 1;
                    current = first_val;
                    continue;
                }
            }
        }

        loop {
            if sp == 0 {
                return Ok(total);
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
                        total += sized_len(key.len());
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
///
/// Validation matches [`encode`], enforcing integer range limits and [`MAX_DEPTH`]
/// iteratively with zero heap allocations.
///
/// # Errors
///
/// Returns [`CodecError::IntegerOutOfRange`] when an integer falls outside
/// `-2^64 ..= 2^64 - 1`, or [`CodecError::MaxDepthExceeded`] when containers nest
/// deeper than [`MAX_DEPTH`].
pub(crate) fn encoded_len(value: &Value) -> Result<usize, CodecError> {
    encoded_len_at_depth(value, 0)
}

/// Encode `value` deterministically into a new `Vec<u8>`.
///
/// Computes [`encoded_len`] first and allocates the output buffer once with exact
/// capacity, performing zero auxiliary heap allocations and zero reallocations.
///
/// # Errors
///
/// Returns [`CodecError::IntegerOutOfRange`] when an integer falls outside
/// `-2^64 ..= 2^64 - 1`, or [`CodecError::MaxDepthExceeded`] when containers nest
/// deeper than [`MAX_DEPTH`].
pub(crate) fn encode(value: &Value) -> Result<Vec<u8>, CodecError> {
    let len = encoded_len_at_depth(value, 0)?;
    let mut out = Vec::with_capacity(len);
    encode_valid_into(value, &mut out);
    Ok(out)
}

/// Append the deterministic encoding of `value` to `out`.
///
/// Validates `value` upfront via [`encoded_len`] and reserves exact remaining capacity
/// before appending any bytes, leaving `out` untouched on error.
///
/// # Errors
///
/// Returns [`CodecError::IntegerOutOfRange`] when an integer falls outside
/// `-2^64 ..= 2^64 - 1`, or [`CodecError::MaxDepthExceeded`] when containers nest
/// deeper than [`MAX_DEPTH`].
pub(crate) fn encode_into(value: &Value, out: &mut Vec<u8>) -> Result<(), CodecError> {
    let len = encoded_len_at_depth(value, 0)?;
    out.reserve(len);
    encode_valid_into(value, out);
    Ok(())
}

/// Append a value already validated by [`encoded_len_at_depth`] without allocating a
/// heap traversal stack.
pub(crate) fn encode_valid_into(root: &Value, out: &mut Vec<u8>) {
    match root {
        Value::Bool(false) => out.push(0xf4),
        Value::Bool(true) => out.push(0xf5),
        Value::Null => out.push(0xf6),
        Value::Int(n) => {
            let (buf, len) = encode_int_valid_bytes(*n);
            out.extend_from_slice(&buf[..len]);
        }
        Value::Float(v) => encode_float_into(*v, out),
        Value::Bytes(bytes) => write_sized(MAJOR_BYTES, bytes, out),
        Value::Text(text) => write_sized(MAJOR_TEXT, text.as_bytes(), out),
        Value::Array(items) if items.is_empty() => out.push(0x80),
        Value::Map(map) if map.is_empty() => out.push(0xa0),
        _ => encode_valid_container_into(root, out),
    }
}

fn encode_valid_container_into(root: &Value, out: &mut Vec<u8>) {
    let mut stack = [EncodeFrame::Array(&[]); MAX_DEPTH];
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
            Value::Float(v) => encode_float_into(*v, out),
            Value::Bytes(bytes) => write_sized(MAJOR_BYTES, bytes, out),
            Value::Text(text) => write_sized(MAJOR_TEXT, text.as_bytes(), out),
            Value::Array(items) => {
                write_head(MAJOR_ARRAY, items.len() as u64, out);
                if let Some((first, rest)) = items.split_first() {
                    stack[sp] = EncodeFrame::Array(rest);
                    sp += 1;
                    current = first;
                    continue;
                }
            }
            Value::Map(map) => {
                let entries = map.as_slice();
                write_head(MAJOR_MAP, entries.len() as u64, out);
                if let Some(((key, first_val), rest)) = entries.split_first() {
                    write_sized(MAJOR_TEXT, key.as_bytes(), out);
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
                        write_sized(MAJOR_TEXT, key.as_bytes(), out);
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

#[inline]
pub(crate) fn write_head_bytes(major: u8, argument: u64) -> ([u8; 9], usize) {
    let prefix = major << 5;
    if argument < 24 {
        ([prefix | argument as u8, 0, 0, 0, 0, 0, 0, 0, 0], 1)
    } else if argument <= u64::from(u8::MAX) {
        ([prefix | 24, argument as u8, 0, 0, 0, 0, 0, 0, 0], 2)
    } else if argument <= u64::from(u16::MAX) {
        let [b0, b1] = (argument as u16).to_be_bytes();
        ([prefix | 25, b0, b1, 0, 0, 0, 0, 0, 0], 3)
    } else if argument <= u64::from(u32::MAX) {
        let [b0, b1, b2, b3] = (argument as u32).to_be_bytes();
        ([prefix | 26, b0, b1, b2, b3, 0, 0, 0, 0], 5)
    } else {
        let [b0, b1, b2, b3, b4, b5, b6, b7] = argument.to_be_bytes();
        ([prefix | 27, b0, b1, b2, b3, b4, b5, b6, b7], 9)
    }
}

#[inline]
pub(crate) fn encode_int_bytes(n: i128) -> Result<([u8; 9], usize), CodecError> {
    if n >= 0 {
        let arg = u64::try_from(n).map_err(|_| CodecError::IntegerOutOfRange { value: n })?;
        Ok(write_head_bytes(MAJOR_UINT, arg))
    } else {
        let arg =
            u64::try_from(-1_i128 - n).map_err(|_| CodecError::IntegerOutOfRange { value: n })?;
        Ok(write_head_bytes(MAJOR_NINT, arg))
    }
}

#[inline]
fn encode_int_valid_bytes(n: i128) -> ([u8; 9], usize) {
    if n >= 0 {
        write_head_bytes(MAJOR_UINT, n as u64)
    } else {
        write_head_bytes(MAJOR_NINT, (-1_i128 - n) as u64)
    }
}

#[inline]
pub(crate) fn write_head(major: u8, argument: u64, out: &mut Vec<u8>) {
    let (buf, len) = write_head_bytes(major, argument);
    out.extend_from_slice(&buf[..len]);
}
