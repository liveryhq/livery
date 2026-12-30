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
//! Three boundary distinctions remain distinct values in `Value` (when the `alloc`
//! feature is enabled):
//!
//! - Integers and floats stay distinct (`Value::Int(1) != Value::Float(1.0)`).
//! - Signed zeros stay distinct (`Value::Float(-0.0) != Value::Float(0.0)`).
//! - Every `NaN` encodes as canonical `f97e00`, and every other `NaN` bit pattern
//!   is refused on decode.
//!
//! Feature flags:
//!
//! - `default = ["std"]`
//! - `std = ["alloc"]`
//! - `alloc = []` (enables `Value`, `Map`, `Vec`-backed `Writer::new`, `encoded_len`,
//!   `encode`, `encode_into`, `encode_into_slice`, `decode`, and `Reader::read_value`)
//! - `default-features = false` compiles on pure `core` with no allocator (`Reader`,
//!   `WalkReader`, `Writer::new_slice`, `ConstWriter`, `head_len`, `CborInt`,
//!   `CodecError`, `canonical_key_cmp`, and `is_canonical_key_order`).
//!
//! # Examples
//!
//! ```
//! use livery_cbor::{Map, Value, decode, encode, is_canonical_key_order};
//!
//! const { assert!(is_canonical_key_order(&["z", "aa"])); }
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

#[cfg(feature = "alloc")]
extern crate alloc;

use core::cmp::Ordering;

mod const_writer;
mod decode;
mod encode;
mod error;
mod float;
mod reader;
#[cfg(feature = "alloc")]
mod value;
mod writer;

pub(crate) const MAJOR_UINT: u8 = 0;
pub(crate) const MAJOR_NINT: u8 = 1;
pub(crate) const MAJOR_BYTES: u8 = 2;
pub(crate) const MAJOR_TEXT: u8 = 3;
pub(crate) const MAJOR_ARRAY: u8 = 4;
pub(crate) const MAJOR_MAP: u8 = 5;
pub(crate) const MAJOR_TAG: u8 = 6;
pub(crate) const MAJOR_SIMPLE: u8 = 7;

/// Inline stack capacity used for shallow container traversals before spilling to
/// a `#[cold]` [`MAX_DEPTH`] stack.
pub(crate) const SMALL_DEPTH: usize = 16;

/// Maximum permitted container nesting depth for both encoding and decoding.
pub const MAX_DEPTH: usize = 512;

/// Minimum integer encodable in CBOR major type 1 (`-2^64`).
pub const INT_MIN: i128 = -(1_i128 << 64);

/// Maximum integer encodable in CBOR major type 0 (`2^64 - 1`).
pub const INT_MAX: i128 = (1_i128 << 64) - 1;

pub use const_writer::ConstWriter;
pub use encode::head_len;
pub use error::{CborInt, CodecError, ItemKind};
pub use reader::{ArrayReader, MapReader, Reader, Token, WalkReader};
#[cfg(feature = "alloc")]
pub use value::{Map, Value};
pub use writer::{ArrayWriter, MapWriter, Writer};

/// Compare two UTF-8 key byte slices in RFC 8949 section 4.2.1 canonical order
/// inside `const` contexts.
///
/// Orders by byte length first, then lexicographically by raw byte value. Prefer
/// [`canonical_key_cmp_bytes`] at runtime so slice comparison dispatches to `memcmp`.
#[inline]
pub const fn const_canonical_key_cmp_bytes(lhs: &[u8], rhs: &[u8]) -> Ordering {
    if lhs.len() < rhs.len() {
        return Ordering::Less;
    }
    if lhs.len() > rhs.len() {
        return Ordering::Greater;
    }
    let mut idx = 0;
    while idx < lhs.len() {
        if lhs[idx] < rhs[idx] {
            return Ordering::Less;
        }
        if lhs[idx] > rhs[idx] {
            return Ordering::Greater;
        }
        idx += 1;
    }
    Ordering::Equal
}

/// Compare two text map keys in RFC 8949 section 4.2.1 canonical order inside `const`
/// contexts.
///
/// Prefer [`canonical_key_cmp`] at runtime so slice comparison dispatches to `memcmp`.
#[inline]
pub const fn const_canonical_key_cmp(lhs: &str, rhs: &str) -> Ordering {
    const_canonical_key_cmp_bytes(lhs.as_bytes(), rhs.as_bytes())
}

/// Compare two UTF-8 key byte slices in RFC 8949 section 4.2.1 canonical order.
///
/// Orders by byte length first, then lexicographically by raw byte value.
#[inline]
pub fn canonical_key_cmp_bytes(lhs: &[u8], rhs: &[u8]) -> Ordering {
    lhs.len().cmp(&rhs.len()).then_with(|| lhs.cmp(rhs))
}

/// Compare two text map keys in RFC 8949 section 4.2.1 canonical order.
///
/// For definite-length CBOR text strings (`major 3 head || utf8`), bytewise comparison
/// orders by UTF-8 byte length first and then by lexicographic UTF-8 bytes, so `"z"`
/// sorts before `"aa"`.
#[inline]
pub fn canonical_key_cmp(lhs: &str, rhs: &str) -> Ordering {
    canonical_key_cmp_bytes(lhs.as_bytes(), rhs.as_bytes())
}

/// Return `true` when `keys` are strictly sorted and duplicate-free in canonical CBOR
/// map-key order.
///
/// Usable inside `const { assert!(is_canonical_key_order(&[...])); }` to verify wire
/// schema field orders at compile time.
#[inline]
pub const fn is_canonical_key_order(keys: &[&str]) -> bool {
    if keys.len() <= 1 {
        return true;
    }
    let mut idx = 1;
    while idx < keys.len() {
        if !matches!(
            const_canonical_key_cmp(keys[idx - 1], keys[idx]),
            Ordering::Less
        ) {
            return false;
        }
        idx += 1;
    }
    true
}

/// Compute the exact canonical encoded byte length of `value`.
///
/// Validation matches [`encode`], enforcing integer range limits, platform allocation
/// limits (`isize::MAX`), and [`MAX_DEPTH`] iteratively with zero heap allocations.
///
/// # Errors
///
/// Returns [`CodecError::IntegerOutOfRange`] when an integer falls outside
/// `-2^64 ..= 2^64 - 1`, [`CodecError::MaxDepthExceeded`] when containers nest deeper
/// than [`MAX_DEPTH`], or [`CodecError::LengthOverflow`] when the total length exceeds
/// `isize::MAX`.
#[cfg(feature = "alloc")]
pub fn encoded_len(value: &Value) -> Result<usize, CodecError> {
    encode::encoded_len(value)
}

/// Encode `value` deterministically into a new [`alloc::vec::Vec`].
///
/// Computes [`encoded_len`] first and allocates the output buffer once with exact
/// capacity, performing zero auxiliary heap allocations and zero reallocations.
///
/// # Errors
///
/// Returns [`CodecError::IntegerOutOfRange`] when an integer falls outside
/// `-2^64 ..= 2^64 - 1`, [`CodecError::MaxDepthExceeded`] when containers nest deeper
/// than [`MAX_DEPTH`], or [`CodecError::LengthOverflow`] when the total length exceeds
/// `isize::MAX`.
#[cfg(feature = "alloc")]
pub fn encode(value: &Value) -> Result<alloc::vec::Vec<u8>, CodecError> {
    encode::encode(value)
}

/// Append the deterministic encoding of `value` to `out`.
///
/// Validates `value` upfront via [`encoded_len`] and reserves exact remaining capacity
/// before appending any bytes, leaving `out` untouched on error.
///
/// # Errors
///
/// Returns [`CodecError::IntegerOutOfRange`] when an integer falls outside
/// `-2^64 ..= 2^64 - 1`, [`CodecError::MaxDepthExceeded`] when containers nest deeper
/// than [`MAX_DEPTH`], or [`CodecError::LengthOverflow`] when the total length exceeds
/// `isize::MAX`.
#[cfg(feature = "alloc")]
pub fn encode_into(value: &Value, out: &mut alloc::vec::Vec<u8>) -> Result<(), CodecError> {
    encode::encode_into(value, out)
}

/// Encode `value` deterministically into the prefix of caller-owned slice `out`.
///
/// Validates `value` upfront and writes directly into `&mut out[..len]` with zero heap
/// allocations, returning the number of bytes written and leaving `out` untouched on
/// error.
///
/// # Errors
///
/// Returns [`CodecError::BufferTooSmall`] when `out` cannot hold the encoded bytes, or
/// any validation error from [`encoded_len`].
#[cfg(feature = "alloc")]
pub fn encode_into_slice(value: &Value, out: &mut [u8]) -> Result<usize, CodecError> {
    encode::encode_into_slice(value, out)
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
#[cfg(feature = "alloc")]
pub fn decode(data: &[u8]) -> Result<Value, CodecError> {
    decode::decode(data)
}

const _: () = {
    struct AssertSendSync<T: Send + Sync>(core::marker::PhantomData<T>);
    let _ = (
        AssertSendSync::<CodecError>(core::marker::PhantomData),
        AssertSendSync::<ItemKind>(core::marker::PhantomData),
        AssertSendSync::<CborInt>(core::marker::PhantomData),
        AssertSendSync::<Token<'static>>(core::marker::PhantomData),
        AssertSendSync::<Reader<'static>>(core::marker::PhantomData),
        AssertSendSync::<WalkReader<'static>>(core::marker::PhantomData),
        AssertSendSync::<Writer<'static>>(core::marker::PhantomData),
        AssertSendSync::<ConstWriter<16>>(core::marker::PhantomData),
    );
    #[cfg(feature = "alloc")]
    let _ = (
        AssertSendSync::<Value>(core::marker::PhantomData),
        AssertSendSync::<Map>(core::marker::PhantomData),
    );
};

#[cfg(test)]
mod tests;

#[cfg(kani)]
mod kani_proofs {
    use core::cmp::Ordering;

    use super::*;

    fn lex_bytes_cmp(lhs: &[u8], rhs: &[u8]) -> Ordering {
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

    fn slice_eq(lhs: &[u8], rhs: &[u8]) -> bool {
        if lhs.len() != rhs.len() {
            return false;
        }
        let mut idx = 0;
        while idx < lhs.len() {
            if lhs[idx] != rhs[idx] {
                return false;
            }
            idx += 1;
        }
        true
    }

    fn is_prefix(prefix: &[u8], full: &[u8]) -> bool {
        prefix.len() <= full.len() && slice_eq(prefix, &full[..prefix.len()])
    }

    fn encode_text_frame_small(bytes: &[u8]) -> ([u8; 12], usize) {
        let (head, hlen) = encode::write_head_bytes(MAJOR_TEXT, bytes.len() as u64);
        let mut out = [0_u8; 12];
        let mut idx = 0;
        while idx < hlen {
            out[idx] = head[idx];
            idx += 1;
        }
        let mut j = 0;
        while j < bytes.len() {
            out[hlen + j] = bytes[j];
            j += 1;
        }
        (out, hlen + bytes.len())
    }

    fn symbolic_stack_str(buf: &mut [u8; 4]) -> &str {
        if kani::any() {
            let ch: char = kani::any();
            ch.encode_utf8(buf)
        } else {
            let len: usize = kani::any();
            kani::assume(len <= 3);
            kani::assume(buf[0] < 0x80 && buf[1] < 0x80 && buf[2] < 0x80);
            let Ok(s) = core::str::from_utf8(&buf[..len]) else {
                panic!("ASCII bytes are valid UTF-8");
            };
            s
        }
    }

    fn canonical_bytes_lt(lhs: &[u8], rhs: &[u8]) -> bool {
        canonical_key_cmp_bytes(lhs, rhs) == Ordering::Less
    }

    fn assert_text_frame_eq(encoded: &[u8], utf8: &[u8]) {
        let (head, hlen) = encode::write_head_bytes(MAJOR_TEXT, utf8.len() as u64);
        assert!(encoded.len() == hlen + utf8.len());
        assert!(slice_eq(&encoded[..hlen], &head[..hlen]));
        assert!(slice_eq(&encoded[hlen..], utf8));
    }

    fn assert_non_float_step_bijection(
        consumed: &[u8],
        prev_remaining: usize,
        post_remaining: usize,
        depth: usize,
        item: &decode::StepItem<'_>,
    ) -> bool {
        match *item {
            decode::StepItem::Scalar(decode::SimpleOrInt::Int(n)) => {
                let Ok((buf, elen)) = encode::encode_int_bytes(n.as_i128()) else {
                    panic!("decoded int must re-encode");
                };
                assert!(slice_eq(&buf[..elen], consumed));
                true
            }
            decode::StepItem::Scalar(decode::SimpleOrInt::Simple(decode::SimpleScalar::Bool(
                false,
            ))) => {
                assert!(slice_eq(consumed, &[0xf4]));
                true
            }
            decode::StepItem::Scalar(decode::SimpleOrInt::Simple(decode::SimpleScalar::Bool(
                true,
            ))) => {
                assert!(slice_eq(consumed, &[0xf5]));
                true
            }
            decode::StepItem::Scalar(decode::SimpleOrInt::Simple(decode::SimpleScalar::Null)) => {
                assert!(slice_eq(consumed, &[0xf6]));
                true
            }
            decode::StepItem::Scalar(decode::SimpleOrInt::Simple(decode::SimpleScalar::Float(
                _,
            ))) => {
                panic!("float heads excluded by assumption");
            }
            decode::StepItem::Bytes(bytes) => {
                let (head, hlen) = encode::write_head_bytes(MAJOR_BYTES, bytes.len() as u64);
                assert!(consumed.len() == hlen + bytes.len());
                assert!(slice_eq(&consumed[..hlen], &head[..hlen]));
                assert!(slice_eq(&consumed[hlen..], bytes));
                true
            }
            decode::StepItem::Text(text) => {
                assert_text_frame_eq(consumed, text);
                true
            }
            decode::StepItem::ArrayStart { count, cap } => {
                assert!(depth < MAX_DEPTH);
                assert!(cap <= post_remaining);
                let (head, hlen) = encode::write_head_bytes(MAJOR_ARRAY, count);
                assert!(slice_eq(&head[..hlen], consumed));
                count == 0
            }
            decode::StepItem::MapStart {
                count,
                cap,
                first_key_encoded,
                first_key_text,
            } => {
                assert!(depth < MAX_DEPTH);
                assert!(cap <= prev_remaining / 2);
                let (head, hlen) = encode::write_head_bytes(MAJOR_MAP, count);
                assert!(consumed.len() >= hlen);
                assert!(slice_eq(&consumed[..hlen], &head[..hlen]));
                if count == 0 {
                    assert!(consumed.len() == hlen);
                    assert!(first_key_encoded.is_empty() && first_key_text.is_empty());
                    true
                } else {
                    assert!(slice_eq(&consumed[hlen..], first_key_encoded));
                    assert_text_frame_eq(first_key_encoded, first_key_text);
                    false
                }
            }
        }
    }

    #[kani::proof]
    #[kani::unwind(7)]
    fn proof_single_step_item_safety_and_bijection() {
        let raw: [u8; 5] = kani::any();
        let len: usize = kani::any();
        let depth: usize = kani::any();
        kani::assume(len <= 5);
        kani::assume(depth <= MAX_DEPTH + 1);
        kani::assume(len == 0 || !matches!(raw[0], 0xf9..=0xfb));
        let slice = &raw[..len];
        let mut decoder = decode::Decoder::new(slice);
        let prev_remaining = decoder.remaining();
        let Ok(item) = decoder.next_item_non_float(depth, 0) else {
            return;
        };
        let _ = assert_non_float_step_bijection(
            &slice[..decoder.pos()],
            prev_remaining,
            decoder.remaining(),
            depth,
            &item,
        );
    }

    #[kani::proof]
    #[kani::unwind(7)]
    fn proof_map_key_sequence_strict_order_and_bijection() {
        let raw: [u8; 5] = kani::any();
        let len: usize = kani::any();
        kani::assume(len <= 5);
        let slice = &raw[..len];
        let mut decoder = decode::Decoder::new(slice);

        let start1 = decoder.pos();
        let Ok((k1_encoded, k1_utf8)) = decoder.read_first_map_key_slices() else {
            return;
        };
        assert!(slice_eq(k1_encoded, &slice[start1..decoder.pos()]));
        assert_text_frame_eq(k1_encoded, k1_utf8);

        let start2 = decoder.pos();
        let Ok((k2_encoded, k2_utf8)) = decoder.read_next_map_key_slices(k1_utf8) else {
            return;
        };
        assert!(slice_eq(k2_encoded, &slice[start2..decoder.pos()]));
        assert_text_frame_eq(k2_encoded, k2_utf8);
        assert!(canonical_bytes_lt(k1_utf8, k2_utf8));
        assert!(!slice_eq(k1_encoded, k2_encoded));
    }

    fn step_frame_info(
        prev_remaining: usize,
        post_remaining: usize,
        depth: usize,
        item: &decode::StepItem<'_>,
    ) -> (u64, bool) {
        match *item {
            decode::StepItem::Scalar(decode::SimpleOrInt::Simple(decode::SimpleScalar::Float(
                _,
            ))) => {
                panic!("float heads excluded by assumption");
            }
            decode::StepItem::Scalar(_)
            | decode::StepItem::Bytes(_)
            | decode::StepItem::Text(_) => (0, false),
            decode::StepItem::ArrayStart { count, cap } => {
                assert!(depth < MAX_DEPTH);
                assert!(cap <= post_remaining);
                (count, false)
            }
            decode::StepItem::MapStart {
                count,
                cap,
                first_key_encoded,
                ..
            } => {
                assert!(depth < MAX_DEPTH);
                assert!(cap <= prev_remaining / 2);
                assert!(first_key_encoded.is_empty() == (count == 0));
                (count, count > 0)
            }
        }
    }

    #[kani::proof]
    #[kani::unwind(3)]
    fn proof_nested_container_framing_and_trailing_bytes() {
        let raw: [u8; 3] = kani::any();
        let len: usize = kani::any();
        kani::assume(len <= 3);
        kani::assume(
            !matches!(raw[0], 0xf9..=0xfb)
                && !matches!(raw[1], 0xf9..=0xfb)
                && !matches!(raw[2], 0xf9..=0xfb),
        );
        let slice = &raw[..len];
        let mut decoder = decode::Decoder::new(slice);

        let prev1 = decoder.remaining();
        let Ok(step1) = decoder.next_item_non_float(0, 0) else {
            return;
        };
        let end1 = decoder.pos();
        assert!(end1 >= 1 && end1 <= len);
        let (owe1, is_map1) = step_frame_info(prev1, decoder.remaining(), 0, &step1);
        if owe1 == 0 {
            return;
        }
        let owed_after1 = if is_map1 { (owe1 - 1) * 2 } else { owe1 - 1 };

        let prev2 = decoder.remaining();
        let Ok(step2) = decoder.next_item_non_float(1, owed_after1) else {
            return;
        };
        let end2 = decoder.pos();
        assert!(end2 > end1 && end2 <= len);
        let (child2, is_map2) = step_frame_info(prev2, decoder.remaining(), 1, &step2);
        if child2 == 0 && owe1 == 1 {
            return;
        }
        if is_map1 {
            assert!(end2 == len && decoder.remaining() == 0);
            return;
        }

        let (depth3, owed_after2) = if child2 > 0 {
            let add2 = if is_map2 {
                (child2 - 1) * 2
            } else {
                child2 - 1
            };
            (2, owed_after1 + add2)
        } else {
            (1, owed_after1 - 1)
        };
        let prev3 = decoder.remaining();
        let Ok(step3) = decoder.next_item_non_float(depth3, owed_after2) else {
            return;
        };
        let end3 = decoder.pos();
        assert!(end3 > end2);
        let _ = step_frame_info(prev3, decoder.remaining(), depth3, &step3);
        assert!(end3 == len && decoder.remaining() == 0);
    }

    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_int_encode_decode_bijection() {
        let x: i128 = kani::any();
        match encode::encode_int_bytes(x) {
            Ok((buf, len)) => {
                assert!(x >= INT_MIN && x <= INT_MAX);
                match decode::decode_scalar_item(&buf[..len]) {
                    Some(Ok(decode::SimpleOrInt::Int(y))) => assert!(y.as_i128() == x),
                    _ => panic!("expected decoded Int"),
                }
            }
            Err(_) => assert!(x < INT_MIN || x > INT_MAX),
        }
    }

    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_int_decode_encode_bijection() {
        let raw: [u8; 9] = kani::any();
        let len: usize = kani::any();
        kani::assume((1..=9).contains(&len));
        kani::assume((raw[0] >> 5) <= 1);
        let slice = &raw[..len];
        if let Some(Ok(decode::SimpleOrInt::Int(x))) = decode::decode_scalar_item(slice) {
            let Ok((buf, elen)) = encode::encode_int_bytes(x.as_i128()) else {
                panic!("decoded int must re-encode");
            };
            assert!(slice_eq(&buf[..elen], slice));
        }
        let mut dec = decode::Decoder::new(slice);
        if dec.next_item_non_float(0, 0).is_ok() && dec.pos() < slice.len() {
            assert!(matches!(
                decode::decode_scalar_item(slice),
                Some(Err(CodecError::TrailingBytes { offset })) if offset == dec.pos()
            ));
        }
    }

    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_float_encode_decode_bijection() {
        let bits: u64 = kani::any();
        let f = f64::from_bits(bits);
        let (buf, len) = float::encode_float_bytes(f);
        if float::is_nan_f64_bits(bits) {
            assert!(len == 3 && buf[0] == 0xf9 && buf[1] == 0x7e && buf[2] == 0x00);
            match decode::decode_scalar_item(&buf[..len]) {
                Some(Ok(decode::SimpleOrInt::Simple(decode::SimpleScalar::Float(d)))) => {
                    assert!(float::is_nan_f64_bits(d.to_bits()));
                }
                _ => panic!("expected decoded NaN"),
            }
        } else {
            match decode::decode_scalar_item(&buf[..len]) {
                Some(Ok(decode::SimpleOrInt::Simple(decode::SimpleScalar::Float(d)))) => {
                    assert!(d.to_bits() == bits);
                }
                _ => panic!("expected decoded Float"),
            }
        }
    }

    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_float_decode_encode_bijection() {
        let raw: [u8; 9] = kani::any();
        let len: usize = kani::any();
        kani::assume((1..=9).contains(&len));
        kani::assume(matches!(raw[0], 0xf9..=0xfb));
        let slice = &raw[..len];
        if let Some(Ok(decode::SimpleOrInt::Simple(decode::SimpleScalar::Float(f)))) =
            decode::decode_scalar_item(slice)
        {
            let (buf, elen) = float::encode_float_bytes(f);
            assert!(slice_eq(&buf[..elen], slice));
        }
    }

    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_major3_header_order_monotonic() {
        let len_a: u64 = kani::any();
        let len_b: u64 = kani::any();
        let (head_a, ha_len) = encode::write_head_bytes(MAJOR_TEXT, len_a);
        let (head_b, hb_len) = encode::write_head_bytes(MAJOR_TEXT, len_b);
        let ha = &head_a[..ha_len];
        let hb = &head_b[..hb_len];
        assert!(lex_bytes_cmp(ha, hb) == len_a.cmp(&len_b));
        if len_a != len_b {
            assert!(!is_prefix(ha, hb) && !is_prefix(hb, ha));
        }
    }

    #[kani::proof]
    #[kani::unwind(6)]
    fn proof_canonical_key_cmp_order_and_cbor_equiv() {
        let mut a_buf: [u8; 4] = kani::any();
        let mut b_buf: [u8; 4] = kani::any();
        let mut c_buf: [u8; 4] = kani::any();
        let a = symbolic_stack_str(&mut a_buf);
        let b = symbolic_stack_str(&mut b_buf);
        let c = symbolic_stack_str(&mut c_buf);

        let ab = canonical_key_cmp(a, b);
        let ba = canonical_key_cmp(b, a);
        let bc = canonical_key_cmp(b, c);
        let ac = canonical_key_cmp(a, c);
        assert!(canonical_key_cmp(a, a) == Ordering::Equal);
        assert!(ab == ba.reverse());
        if ab == Ordering::Less && bc == Ordering::Less {
            assert!(ac == Ordering::Less);
        }
        if ab == Ordering::Equal && bc == Ordering::Equal {
            assert!(ac == Ordering::Equal);
        }

        let (fa, fa_len) = encode_text_frame_small(a.as_bytes());
        let (fb, fb_len) = encode_text_frame_small(b.as_bytes());
        assert!(ab == lex_bytes_cmp(&fa[..fa_len], &fb[..fb_len]));
    }

    #[kani::proof]
    #[kani::unwind(6)]
    fn proof_kani_utf8_matches_core_str() {
        let raw: [u8; 4] = kani::any();
        let len: usize = kani::any();
        kani::assume((1..=4).contains(&len));
        let slice = &raw[..len];
        let kani_res = decode::utf8_char_width_kani(slice, 0);
        let core_res = core::str::from_utf8(slice).ok().and_then(|s| {
            let mut chars = s.chars();
            let _ch = chars.next()?;
            if chars.next().is_some() {
                return None;
            }
            Some(s.len())
        });
        match (kani_res, core_res) {
            (Some(kw), Some(cw)) => assert!(kw == len && cw == len),
            (Some(kw), None) => assert!(kw < len),
            (None, None) => {}
            (None, Some(_)) => panic!("kani UTF-8 rejected valid single scalar"),
        }
    }

    #[kani::proof]
    #[kani::unwind(4)]
    fn proof_truncated_u64_lengths_constant_memory() {
        let argument: u64 = kani::any();
        let remaining: usize = kani::any();
        let cap_arr = decode::bounded_container_capacity(argument, remaining, 1);
        let cap_map = decode::bounded_container_capacity(argument, remaining, 2);
        assert!(cap_arr <= remaining);
        assert!(cap_map <= remaining / 2);

        let mut depth_arr = decode::Decoder::new(&[0x80]);
        assert!(matches!(
            depth_arr.next_item(MAX_DEPTH, 0),
            Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
        ));
        let mut depth_map = decode::Decoder::new(&[0xa0]);
        assert!(matches!(
            depth_map.next_item(MAX_DEPTH, 0),
            Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
        ));

        let raw: [u8; 9] = kani::any();
        let len: usize = kani::any();
        kani::assume((1..=9).contains(&len));
        kani::assume(matches!(raw[0], 0x5b | 0x7b | 0x9b | 0xbb));
        let mut dec = decode::Decoder::new(&raw[..len]);
        match dec.next_item(0, 0) {
            Err(CodecError::Truncated { .. } | CodecError::NotShortestForm { .. }) => {}
            Ok(_) => panic!("truncated 64-bit length prefix must not decode"),
            Err(_) => panic!("unexpected error variant for 64-bit length prefix"),
        }
    }

    #[cfg(feature = "alloc")]
    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_encoded_len_matches_primitives_and_headers() {
        let major: u8 = kani::any();
        let arg: u64 = kani::any();
        kani::assume(major <= 5);
        assert!(encode::head_len(arg) == encode::write_head_bytes(major, arg).1);

        assert!(encoded_len(&Value::Null) == Ok(1));
        let flag: bool = kani::any();
        assert!(encoded_len(&Value::Bool(flag)) == Ok(1));

        let x: i128 = kani::any();
        let int_len = encoded_len(&Value::Int(x));
        match encode::encode_int_bytes(x) {
            Ok((_, elen)) => assert!(int_len == Ok(elen)),
            Err(err) => assert!(int_len == Err(err)),
        }

        let bits: u64 = kani::any();
        let f = f64::from_bits(bits);
        assert!(encoded_len(&Value::Float(f)) == Ok(float::encode_float_bytes(f).1));
    }

    #[kani::proof]
    #[kani::unwind(6)]
    fn proof_reader_raw_item_non_float() {
        let raw_in: [u8; 4] = kani::any();
        let in_len: usize = kani::any();
        kani::assume(in_len <= 4);
        kani::assume(in_len == 0 || !matches!(raw_in[0], 0xf9..=0xfb));
        let slice = &raw_in[..in_len];
        let mut r_raw = Reader::new(slice);
        if let Ok(item) = r_raw.read_raw_item_non_float() {
            assert!(slice_eq(item, &slice[..item.len()]));
            if item.len() == slice.len() {
                assert!(r_raw.finish().is_ok());
            } else {
                assert!(matches!(
                    r_raw.finish(),
                    Err(CodecError::TrailingBytes { offset }) if offset == item.len()
                ));
            }
        }
    }

    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_writer_scalars_match_encoders() {
        let mut nraw = [0_u8; 16];
        let nlen = {
            let mut w = Writer::new_slice(&mut nraw);
            assert!(w.write_null().is_ok());
            w.finish_len().unwrap()
        };
        assert!(nlen == 1 && nraw[0] == 0xf6);

        let flag: bool = kani::any();
        let mut braw = [0_u8; 16];
        let blen = {
            let mut w = Writer::new_slice(&mut braw);
            assert!(w.write_bool(flag).is_ok());
            w.finish_len().unwrap()
        };
        assert!(blen == 1 && braw[0] == if flag { 0xf5 } else { 0xf4 });

        let u: u64 = kani::any();
        let mut uraw = [0_u8; 16];
        let ulen = {
            let mut w = Writer::new_slice(&mut uraw);
            assert!(w.write_u64(u).is_ok());
            w.finish_len().unwrap()
        };
        let (uexp, uelen) = encode::write_head_bytes(MAJOR_UINT, u);
        assert!(slice_eq(&uraw[..ulen], &uexp[..uelen]));

        let y: i64 = kani::any();
        let mut yraw = [0_u8; 16];
        let ylen = {
            let mut w = Writer::new_slice(&mut yraw);
            assert!(w.write_i64(y).is_ok());
            w.finish_len().unwrap()
        };
        let Ok((yexp, yelen)) = encode::encode_int_bytes(i128::from(y)) else {
            panic!("i64 must encode");
        };
        assert!(slice_eq(&yraw[..ylen], &yexp[..yelen]));

        let x: i128 = kani::any();
        let mut iraw = [0_u8; 16];
        let mut w = Writer::new_slice(&mut iraw);
        let wrote = w.write_i128(x);
        if (INT_MIN..=INT_MAX).contains(&x) {
            assert!(wrote.is_ok());
            let ilen = w.finish_len().unwrap();
            let Ok((expected, elen)) = encode::encode_int_bytes(x) else {
                panic!("in-range int must encode");
            };
            assert!(slice_eq(&iraw[..ilen], &expected[..elen]));
            #[cfg(feature = "alloc")]
            {
                assert!(Value::Int(x).as_u64() == u64::try_from(x).ok());
                assert!(Value::Int(x).as_i64() == i64::try_from(x).ok());
            }
        } else {
            assert!(matches!(wrote, Err(CodecError::IntegerOutOfRange { .. })));
            assert!(w.bytes_written() == 0);
        }

        let bits: u64 = kani::any();
        let f = f64::from_bits(bits);
        let mut fraw = [0_u8; 16];
        let flen = {
            let mut w = Writer::new_slice(&mut fraw);
            assert!(w.write_f64(f).is_ok());
            w.finish_len().unwrap()
        };
        let (fexp, felen) = float::encode_float_bytes(f);
        assert!(slice_eq(&fraw[..flen], &fexp[..felen]));
    }

    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_writer_reader_bytes_roundtrip() {
        let payload: [u8; 3] = kani::any();
        let plen: usize = kani::any();
        kani::assume(plen <= 3);
        let input = &payload[..plen];
        let mut raw = [0_u8; 16];
        let len = {
            let mut w = Writer::new_slice(&mut raw);
            assert!(w.write_bytes(input).is_ok());
            w.finish_len().unwrap()
        };
        let mut r = Reader::new(&raw[..len]);
        let Ok(decoded_bytes) = r.read_bytes() else {
            panic!("written bytes must decode");
        };
        assert!(slice_eq(decoded_bytes, input));
        assert!(r.finish().is_ok());
    }

    #[kani::proof]
    #[kani::unwind(5)]
    fn proof_map_writer_canonical_order_and_rollback() {
        let k1_raw: [u8; 2] = kani::any();
        let k2_raw: [u8; 2] = kani::any();
        let k1_len: usize = kani::any();
        let k2_len: usize = kani::any();
        kani::assume(k1_len <= 2 && k2_len <= 2);
        kani::assume(k1_raw[0] < 0x80 && k1_raw[1] < 0x80);
        kani::assume(k2_raw[0] < 0x80 && k2_raw[1] < 0x80);
        let k1_bytes: &[u8] = match k1_len {
            0 => &[],
            1 => &k1_raw[..1],
            _ => &k1_raw[..2],
        };
        let k2_bytes: &[u8] = match k2_len {
            0 => &[],
            1 => &k2_raw[..1],
            _ => &k2_raw[..2],
        };
        let Ok(k1) = core::str::from_utf8(k1_bytes) else {
            panic!("ASCII is valid UTF-8");
        };
        let Ok(k2) = core::str::from_utf8(k2_bytes) else {
            panic!("ASCII is valid UTF-8");
        };
        let v1: u8 = kani::any();
        let v2: u8 = kani::any();

        let mut buf = [0_u8; 16];
        buf[0] = 0xaa;
        let (res, blen) = {
            let mut w = Writer::new_slice(&mut buf[1..]);
            let r = w.write_map(2, |m| {
                m.write_u64(k1, u64::from(v1))?;
                m.write_u64(k2, u64::from(v2))
            });
            let written = w.bytes_written();
            if r.is_ok() {
                assert!(w.finish().is_ok());
            }
            (r, 1 + written)
        };
        match canonical_key_cmp(k1, k2) {
            Ordering::Less => {
                assert!(res.is_ok());
                let (f1, f1_len) = encode_text_frame_small(k1.as_bytes());
                let (vb1, vb1_len) = encode::write_head_bytes(MAJOR_UINT, u64::from(v1));
                let (f2, f2_len) = encode_text_frame_small(k2.as_bytes());
                let (vb2, vb2_len) = encode::write_head_bytes(MAJOR_UINT, u64::from(v2));
                assert!(blen == 2 + f1_len + vb1_len + f2_len + vb2_len);
                assert!(buf[0] == 0xaa && buf[1] == 0xa2);
                let p1 = 2;
                let p2 = p1 + f1_len;
                let p3 = p2 + vb1_len;
                let p4 = p3 + f2_len;
                assert!(slice_eq(&buf[p1..p2], &f1[..f1_len]));
                assert!(slice_eq(&buf[p2..p3], &vb1[..vb1_len]));
                assert!(slice_eq(&buf[p3..p4], &f2[..f2_len]));
                assert!(slice_eq(&buf[p4..blen], &vb2[..vb2_len]));
            }
            Ordering::Equal => {
                assert!(matches!(res, Err(CodecError::DuplicateMapKey { .. })));
                assert!(blen == 1 && buf[0] == 0xaa);
            }
            Ordering::Greater => {
                assert!(matches!(res, Err(CodecError::MapKeysNotSorted { .. })));
                assert!(blen == 1 && buf[0] == 0xaa);
            }
        }
    }

    #[kani::proof]
    #[kani::unwind(4)]
    fn proof_canonical_key_helpers_and_cbor_int() {
        let a: [u8; 2] = kani::any();
        let b: [u8; 2] = kani::any();
        let len: usize = kani::any();
        let len_b: usize = kani::any();
        kani::assume(len <= 2 && len_b <= 2);
        assert!(canonical_key_cmp_bytes(&a[..len], &b[..len]) == a[..len].cmp(&b[..len]));
        assert!(
            canonical_key_cmp_bytes(&a[..len], &b[..len_b])
                == const_canonical_key_cmp_bytes(&a[..len], &b[..len_b])
        );

        // Full Unicode char total order is proved in `proof_canonical_key_cmp_order_and_cbor_equiv`.
        let s1: [u8; 2] = kani::any();
        let s2: [u8; 2] = kani::any();
        let s3: [u8; 2] = kani::any();
        let l1: usize = kani::any();
        let l2: usize = kani::any();
        let l3: usize = kani::any();
        kani::assume(l1 <= 2 && l2 <= 2 && l3 <= 2);
        kani::assume(s1[0] < 0x80 && s1[1] < 0x80);
        kani::assume(s2[0] < 0x80 && s2[1] < 0x80);
        kani::assume(s3[0] < 0x80 && s3[1] < 0x80);
        let k1 = core::str::from_utf8(&s1[..l1]).expect("ASCII");
        let k2 = core::str::from_utf8(&s2[..l2]).expect("ASCII");
        let k3 = core::str::from_utf8(&s3[..l3]).expect("ASCII");
        let expected_sorted = canonical_key_cmp(k1, k2) == Ordering::Less
            && canonical_key_cmp(k2, k3) == Ordering::Less;
        assert!(is_canonical_key_order(&[k1, k2, k3]) == expected_sorted);

        let u: u64 = kani::any();
        let cu = CborInt::Uint(u);
        assert!(cu.as_i128() == i128::from(u));
        assert!(cu.as_u64() == Some(u));
        assert!(cu.as_i64() == i64::try_from(u).ok());

        let n: u64 = kani::any();
        let cn = CborInt::Nint(n);
        assert!(cn.as_i128() == -1_i128 - i128::from(n));
        assert!(cn.as_u64().is_none());
        assert!(cn.as_i64() == i64::try_from(-1_i128 - i128::from(n)).ok());

        #[cfg(feature = "alloc")]
        {
            let total: u64 = kani::any();
            match encode::finalize_encoded_len(total) {
                Ok(val) => {
                    assert!(total <= isize::MAX as u64);
                    assert!(val == total as usize);
                }
                Err(CodecError::LengthOverflow { total: err_total }) => {
                    assert!(total > isize::MAX as u64 && err_total == total);
                }
                Err(_) => panic!("unexpected error variant from finalize_encoded_len"),
            }
        }
    }

    #[kani::proof]
    #[kani::unwind(6)]
    fn proof_slice_writer_bounds_and_byte_array() {
        let cap: usize = kani::any();
        kani::assume(cap <= 6);
        let u: u64 = kani::any();
        let mut backing = [0_u8; 6];
        let (exp, elen) = encode::write_head_bytes(MAJOR_UINT, u);
        let mut w = Writer::new_slice(&mut backing[..cap]);
        match w.write_u64(u) {
            Ok(()) => {
                assert!(elen <= cap);
                assert!(w.finish_len() == Ok(elen));
                assert!(slice_eq(&backing[..elen], &exp[..elen]));
            }
            Err(CodecError::BufferTooSmall { needed, capacity }) => {
                assert!(elen > cap && capacity == cap && needed == elen);
                assert!(w.bytes_written() == 0);
            }
            Err(_) => panic!("unexpected error variant from slice writer"),
        }

        let raw: [u8; 4] = kani::any();
        let len: usize = kani::any();
        kani::assume(len <= 4);
        kani::assume(len == 0 || !matches!(raw[0], 0xf9..=0xfb));
        let mut r = Reader::new(&raw[..len]);
        if let Ok(arr) = r.read_byte_array::<2>() {
            assert!(arr.len() == 2 && r.offset() == 3);
        }
    }

    #[kani::proof]
    #[kani::unwind(5)]
    fn proof_walk_reader_non_float_small() {
        let raw: [u8; 3] = kani::any();
        let len: usize = kani::any();
        kani::assume(len <= 3);
        kani::assume(
            len == 0
                || (!matches!(raw[0], 0xf9..=0xfb)
                    && !matches!(raw[0] >> 5, MAJOR_TEXT | MAJOR_MAP)),
        );
        let mut walker = WalkReader::<3>::with_capacity_depth(&raw[..len]);
        match walker.next_token_non_float() {
            Err(_) | Ok(None) => {
                // Fused after error or EOF: subsequent calls must yield Ok(None).
                assert!(walker.next_token_non_float() == Ok(None));
            }
            Ok(Some(Token::Array { bounded_cap, .. })) => {
                assert!(bounded_cap <= len);
            }
            Ok(Some(_)) => {}
        }
    }

    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_const_writer_equivalence_and_bounds() {
        let cap: usize = kani::any();
        kani::assume(cap <= 4);
        let u: u32 = kani::any();
        let (exp, elen) = encode::write_head_bytes(MAJOR_UINT, u64::from(u));
        let mut cw = ConstWriter::<4>::new();
        if cap == 4 {
            match cw.try_u64(u64::from(u)) {
                Ok(()) => {
                    assert!(elen <= 4);
                    let (out, olen) = cw.try_finish().expect("const finish");
                    assert!(olen == elen);
                    assert!(slice_eq(&out[..olen], &exp[..elen]));
                }
                Err(CodecError::BufferTooSmall { needed, capacity }) => {
                    assert!(elen > 4 && capacity == 4 && needed == elen);
                    assert!(cw.bytes_written() == 0);
                }
                Err(_) => panic!("unexpected error variant from ConstWriter"),
            }
        }

        let bits: u64 = kani::any();
        let f = f64::from_bits(bits);
        let mut fcw = ConstWriter::<9>::new();
        let mut fwbuf = [0_u8; 9];
        let mut fw = Writer::new_slice(&mut fwbuf);
        assert!(fcw.try_f64(f).is_ok());
        assert!(fw.write_f64(f).is_ok());
        let (fout, flen) = fcw.try_finish().expect("float const finish");
        let fwlen = fw.finish_len().expect("float writer finish");
        assert!(flen == fwlen);
        assert!(slice_eq(&fout[..flen], &fwbuf[..fwlen]));

        let s1: [u8; 2] = kani::any();
        let s2: [u8; 2] = kani::any();
        let l1: usize = kani::any();
        let l2: usize = kani::any();
        kani::assume(l1 <= 2 && l2 <= 2);
        kani::assume(s1[0] < 0x80 && s1[1] < 0x80);
        kani::assume(s2[0] < 0x80 && s2[1] < 0x80);
        let k1 = core::str::from_utf8(&s1[..l1]).expect("ASCII");
        let k2 = core::str::from_utf8(&s2[..l2]).expect("ASCII");
        let mut mcw = ConstWriter::<16>::new();
        assert!(mcw.try_begin_map(2).is_ok());
        assert!(mcw.try_key(k1).is_ok());
        assert!(mcw.try_u64(1).is_ok());
        let before = mcw.bytes_written();
        let k2_res = mcw.try_key(k2);
        match canonical_key_cmp(k1, k2) {
            Ordering::Less => {
                assert!(k2_res.is_ok());
                assert!(mcw.try_u64(2).is_ok());
                assert!(mcw.try_finish().is_ok());
            }
            Ordering::Equal => {
                assert!(matches!(k2_res, Err(CodecError::DuplicateMapKey { .. })));
                assert!(mcw.bytes_written() == before);
            }
            Ordering::Greater => {
                assert!(matches!(k2_res, Err(CodecError::MapKeysNotSorted { .. })));
                assert!(mcw.bytes_written() == before);
            }
        }
    }
}
