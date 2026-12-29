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

#[cfg(kani)]
mod kani_proofs {
    use core::cmp::Ordering;

    use super::*;

    fn slice_cmp(lhs: &[u8], rhs: &[u8]) -> Ordering {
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
        let (head, hlen) = encode::write_head_bytes(3, bytes.len() as u64);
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
        lhs.len().cmp(&rhs.len()).then_with(|| slice_cmp(lhs, rhs)) == Ordering::Less
    }

    fn assert_text_frame_eq(encoded: &[u8], utf8: &[u8]) {
        let (head, hlen) = encode::write_head_bytes(3, utf8.len() as u64);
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
                let Ok((buf, elen)) = encode::encode_int_bytes(n) else {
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
                let (head, hlen) = encode::write_head_bytes(2, bytes.len() as u64);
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
                let (head, hlen) = encode::write_head_bytes(4, count);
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
                let (head, hlen) = encode::write_head_bytes(5, count);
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
        let Ok(item) = decoder.next_item_non_float(depth) else {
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
        let Ok((k2_encoded, k2_utf8)) = decoder.read_next_map_key_slices(k1_encoded) else {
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
        // Float heads (0xf9..=0xfb) are proved exhaustively in the dedicated float
        // harnesses, and single-step byte bijection is proved in the single-step and
        // map-key harnesses. Three linear sequential decoder calls cover every
        // 0..=3-byte non-float nesting path without duplicating CBMC loops.
        kani::assume(
            !matches!(raw[0], 0xf9..=0xfb)
                && !matches!(raw[1], 0xf9..=0xfb)
                && !matches!(raw[2], 0xf9..=0xfb),
        );
        let slice = &raw[..len];
        let mut decoder = decode::Decoder::new(slice);

        let prev1 = decoder.remaining();
        let Ok(step1) = decoder.next_item_non_float(0) else {
            return;
        };
        let end1 = decoder.pos();
        assert!(end1 >= 1 && end1 <= len);
        let (owe1, is_map1) = step_frame_info(prev1, decoder.remaining(), 0, &step1);
        if owe1 == 0 {
            return;
        }

        let prev2 = decoder.remaining();
        let Ok(step2) = decoder.next_item_non_float(1) else {
            return;
        };
        let end2 = decoder.pos();
        assert!(end2 > end1 && end2 <= len);
        let (child2, _) = step_frame_info(prev2, decoder.remaining(), 1, &step2);
        if child2 == 0 && owe1 == 1 {
            return;
        }
        if is_map1 {
            // Non-empty map head + first key consumed >= 2 bytes and step2 >= 1 byte.
            assert!(end2 == len && decoder.remaining() == 0);
            return;
        }

        let depth3 = if child2 > 0 { 2 } else { 1 };
        let prev3 = decoder.remaining();
        let Ok(step3) = decoder.next_item_non_float(depth3) else {
            return;
        };
        let end3 = decoder.pos();
        assert!(end3 > end2);
        let _ = step_frame_info(prev3, decoder.remaining(), depth3, &step3);
        // Three steps each consumed >= 1 byte from len <= 3, leaving 0 bytes.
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
                    Some(Ok(decode::SimpleOrInt::Int(y))) => assert!(y == x),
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
            let Ok((buf, elen)) = encode::encode_int_bytes(x) else {
                panic!("decoded int must re-encode");
            };
            assert!(slice_eq(&buf[..elen], slice));
        }
        let mut dec = decode::Decoder::new(slice);
        if dec.next_item_non_float(0).is_ok() && dec.pos() < slice.len() {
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
        let (head_a, ha_len) = encode::write_head_bytes(3, len_a);
        let (head_b, hb_len) = encode::write_head_bytes(3, len_b);
        let ha = &head_a[..ha_len];
        let hb = &head_b[..hb_len];
        assert!(slice_cmp(ha, hb) == len_a.cmp(&len_b));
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
        assert!(ab == slice_cmp(&fa[..fa_len], &fb[..fb_len]));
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
            depth_arr.next_item(MAX_DEPTH),
            Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
        ));
        let mut depth_map = decode::Decoder::new(&[0xa0]);
        assert!(matches!(
            depth_map.next_item(MAX_DEPTH),
            Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
        ));

        let raw: [u8; 9] = kani::any();
        let len: usize = kani::any();
        kani::assume((1..=9).contains(&len));
        kani::assume(matches!(raw[0], 0x5b | 0x7b | 0x9b | 0xbb));
        let mut dec = decode::Decoder::new(&raw[..len]);
        match dec.next_item(0) {
            Err(CodecError::Truncated { .. } | CodecError::NotShortestForm { .. }) => {}
            Ok(decode::StepItem::ArrayStart { count, cap }) => {
                assert!(raw[0] == 0x9b && len == 9 && count >= (1_u64 << 32) && cap == 0);
                assert!(matches!(
                    dec.next_item(1),
                    Err(CodecError::Truncated { .. })
                ));
            }
            Ok(_) => panic!("truncated 64-bit length prefix must not decode"),
            Err(_) => panic!("unexpected error variant for 64-bit length prefix"),
        }
    }
}
