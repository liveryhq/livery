use alloc::string::String;
use alloc::vec::Vec;

use crate::MAX_DEPTH;
use crate::error::CodecError;
use crate::float::encode_float_into;
use crate::value::Value;

const MAJOR_UINT: u8 = 0;
const MAJOR_NINT: u8 = 1;
const MAJOR_BYTES: u8 = 2;
const MAJOR_TEXT: u8 = 3;
const MAJOR_ARRAY: u8 = 4;
const MAJOR_MAP: u8 = 5;

enum EncodeFrame<'a> {
    Array(&'a [Value]),
    Map(&'a [(String, Value)]),
}

/// Encode `value` deterministically into a new `Vec<u8>`.
///
/// Encoding uses an explicit heap stack so containers up to [`MAX_DEPTH`] deep use
/// constant call-stack space.
///
/// # Errors
///
/// Returns [`CodecError::IntegerOutOfRange`] when an integer falls outside
/// `-2^64 ..= 2^64 - 1`, or [`CodecError::MaxDepthExceeded`] when containers nest
/// deeper than [`MAX_DEPTH`].
pub fn encode(value: &Value) -> Result<Vec<u8>, CodecError> {
    let mut out = Vec::new();
    encode_into(value, &mut out)?;
    Ok(out)
}

/// Append the deterministic encoding of `value` to `out`.
///
/// If encoding fails, `out` is truncated back to its original length before returning
/// the error.
///
/// # Errors
///
/// Returns [`CodecError::IntegerOutOfRange`] when an integer falls outside
/// `-2^64 ..= 2^64 - 1`, or [`CodecError::MaxDepthExceeded`] when containers nest
/// deeper than [`MAX_DEPTH`].
pub fn encode_into(value: &Value, out: &mut Vec<u8>) -> Result<(), CodecError> {
    let start_len = out.len();
    let result = encode_inner(value, out);
    if result.is_err() {
        out.truncate(start_len);
    }
    result
}

fn encode_inner(root: &Value, out: &mut Vec<u8>) -> Result<(), CodecError> {
    let mut stack: Vec<EncodeFrame<'_>> = Vec::new();
    let mut current = root;

    loop {
        match current {
            Value::Bool(false) => out.push(0xf4),
            Value::Bool(true) => out.push(0xf5),
            Value::Null => out.push(0xf6),
            Value::Int(n) => {
                let (buf, len) = encode_int_bytes(*n)?;
                out.extend_from_slice(&buf[..len]);
            }
            Value::Float(v) => encode_float_into(*v, out),
            Value::Bytes(bytes) => {
                write_head(MAJOR_BYTES, bytes.len() as u64, out);
                out.extend_from_slice(bytes);
            }
            Value::Text(text) => {
                write_head(MAJOR_TEXT, text.len() as u64, out);
                out.extend_from_slice(text.as_bytes());
            }
            Value::Array(items) => {
                if stack.len() >= MAX_DEPTH {
                    return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
                }
                write_head(MAJOR_ARRAY, items.len() as u64, out);
                if let Some((first, rest)) = items.split_first() {
                    stack.push(EncodeFrame::Array(rest));
                    current = first;
                    continue;
                }
            }
            Value::Map(map) => {
                if stack.len() >= MAX_DEPTH {
                    return Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
                }
                let entries = map.as_slice();
                write_head(MAJOR_MAP, entries.len() as u64, out);
                if let Some(((key, first_val), rest)) = entries.split_first() {
                    write_head(MAJOR_TEXT, key.len() as u64, out);
                    out.extend_from_slice(key.as_bytes());
                    stack.push(EncodeFrame::Map(rest));
                    current = first_val;
                    continue;
                }
            }
        }

        loop {
            match stack.last_mut() {
                Some(EncodeFrame::Array(rest)) => {
                    if let Some((next, tail)) = rest.split_first() {
                        *rest = tail;
                        current = next;
                        break;
                    }
                    stack.pop();
                }
                Some(EncodeFrame::Map(rest)) => {
                    if let Some(((key, next), tail)) = rest.split_first() {
                        write_head(MAJOR_TEXT, key.len() as u64, out);
                        out.extend_from_slice(key.as_bytes());
                        *rest = tail;
                        current = next;
                        break;
                    }
                    stack.pop();
                }
                None => return Ok(()),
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
fn write_head(major: u8, argument: u64, out: &mut Vec<u8>) {
    let (buf, len) = write_head_bytes(major, argument);
    out.extend_from_slice(&buf[..len]);
}
