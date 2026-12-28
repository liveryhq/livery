//! Deterministic RFC 8949 section 4.2.1 CBOR codec.
//!
//! This crate encodes and decodes a strict subset of CBOR where every value has
//! exactly one byte representation, and the decoder refuses every byte sequence
//! that is not the canonical encoding of a value in the subset:
//!
//! - Integers from `-2^64` through `2^64 - 1` (major types 0 and 1).
//! - Byte strings (major type 2) and valid UTF-8 text strings (major type 3).
//! - Definite-length arrays (major type 4).
//! - Definite-length maps with unique, canonically sorted text keys (major type 5).
//! - `false`, `true`, and `null` (heads `0xf4`, `0xf5`, and `0xf6`).
//! - IEEE 754 floats in the shortest exact width of 16, 32, or 64 bits.
//!
//! Three boundary distinctions remain distinct values in [`Value`]:
//!
//! - Integers and floats stay distinct (`Value::Int(1) != Value::Float(1.0)`).
//! - Signed zeros stay distinct (`Value::Float(-0.0) != Value::Float(0.0)`).
//! - Every `NaN` encodes as canonical `f97e00`, and every other `NaN` bit pattern
//!   is refused on decode.
//!
//! Encoding, decoding, equality, and drop run iteratively with explicit heap
//! stacks so inputs near [`MAX_DEPTH`] use constant call-stack space.
//!
//! # Examples
//!
//! ```
//! use livery_cbor::{Map, Value, decode, encode};
//!
//! let mut map = Map::new();
//! map.insert("z", Value::from(1));
//! map.insert("aa", Value::from(2));
//! let bytes = encode(&Value::Map(map.clone())).unwrap();
//! assert_eq!(bytes, [0xa2, 0x61, 0x7a, 0x01, 0x62, 0x61, 0x61, 0x02]);
//! assert_eq!(decode(&bytes).unwrap(), Value::Map(map));
//! ```

#![no_std]
#![forbid(unsafe_code)]
#![deny(missing_docs)]

extern crate alloc;
#[cfg(feature = "std")]
extern crate std;

mod decode;
mod encode;
mod error;
mod float;
mod value;

/// Maximum permitted container nesting depth for both [`encode`] and [`decode`].
pub const MAX_DEPTH: usize = 512;

/// Minimum integer encodable in CBOR major type 1 (`-2^64`).
pub const INT_MIN: i128 = -(1_i128 << 64);

/// Maximum integer encodable in CBOR major type 0 (`2^64 - 1`).
pub const INT_MAX: i128 = (1_i128 << 64) - 1;

pub use error::CodecError;
pub use value::{Map, Value, canonical_key_cmp};

/// Encode `value` deterministically into a new [`alloc::vec::Vec`].
///
/// Encoding uses an explicit heap stack so containers up to [`MAX_DEPTH`] deep use
/// constant call-stack space.
///
/// # Errors
///
/// Returns [`CodecError::IntegerOutOfRange`] when an integer falls outside
/// `-2^64 ..= 2^64 - 1`, or [`CodecError::MaxDepthExceeded`] when containers nest
/// deeper than [`MAX_DEPTH`].
pub fn encode(value: &Value) -> Result<alloc::vec::Vec<u8>, CodecError> {
    encode::encode(value)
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
pub fn encode_into(value: &Value, out: &mut alloc::vec::Vec<u8>) -> Result<(), CodecError> {
    encode::encode_into(value, out)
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
    decode::decode(data)
}

#[cfg(test)]
mod tests;
