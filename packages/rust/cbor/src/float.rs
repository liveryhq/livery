use alloc::vec::Vec;

pub(crate) const CANONICAL_NAN_F64_BITS: u64 = 0x7ff8_0000_0000_0000;

/// Return `true` when `bits64` encodes an IEEE 754 binary64 `NaN`.
#[inline]
pub(crate) fn is_nan_f64_bits(bits64: u64) -> bool {
    (bits64 & 0x7ff0_0000_0000_0000) == 0x7ff0_0000_0000_0000
        && (bits64 & 0x000f_ffff_ffff_ffff) != 0
}

/// Return `true` when `bits32` encodes an IEEE 754 binary32 `NaN`.
#[inline]
pub(crate) fn is_nan_f32_bits(bits32: u32) -> bool {
    (bits32 & 0x7f80_0000) == 0x7f80_0000 && (bits32 & 0x007f_ffff) != 0
}

/// Return a canonical bit representation for `f64` where `-0.0 != +0.0` and all
/// `NaN` values share one bit pattern.
#[inline]
pub(crate) fn canonical_f64_bits(value: f64) -> u64 {
    let bits = value.to_bits();
    if is_nan_f64_bits(bits) {
        CANONICAL_NAN_F64_BITS
    } else {
        bits
    }
}

/// Convert an IEEE 754 binary16 bit pattern to `f64` using pure integer bit math.
///
/// The caller checks for non-canonical `NaN` bit patterns before accepting decoded
/// binary16 inputs.
pub(crate) fn f16_bits_to_f64(bits16: u16) -> f64 {
    let sign64 = u64::from(bits16 & 0x8000) << 48;
    let exp16 = (bits16 >> 10) & 0x1f;
    let mant16 = bits16 & 0x03ff;

    if exp16 == 0 {
        if mant16 == 0 {
            return f64::from_bits(sign64);
        }
        // Normalize a 10-bit subnormal mantissa: bit 10 is the implicit leading 1.
        let shift = mant16.leading_zeros() - 5;
        let norm_mant = (mant16 << shift) & 0x03ff;
        let exp64 = u64::from(1009_u32 - shift);
        return f64::from_bits(sign64 | (exp64 << 52) | (u64::from(norm_mant) << 42));
    }

    if exp16 == 31 {
        if mant16 == 0 {
            return f64::from_bits(sign64 | (0x7ff_u64 << 52));
        }
        return f64::from_bits(CANONICAL_NAN_F64_BITS);
    }

    let exp64 = u64::from(exp16) + 1008;
    f64::from_bits(sign64 | (exp64 << 52) | (u64::from(mant16) << 42))
}

/// Convert an IEEE 754 binary32 bit pattern to `f64` using pure integer bit math.
///
/// The caller checks for `NaN` bit patterns before accepting decoded binary32 inputs.
pub(crate) fn f32_bits_to_f64(bits32: u32) -> f64 {
    let sign64 = u64::from(bits32 & 0x8000_0000) << 32;
    let exp32 = (bits32 >> 23) & 0xff;
    let mant32 = bits32 & 0x007f_ffff;

    if exp32 == 0 {
        if mant32 == 0 {
            return f64::from_bits(sign64);
        }
        // Normalize a 23-bit subnormal mantissa: bit 23 is the implicit leading 1.
        let shift = mant32.leading_zeros() - 8;
        let norm_mant = (mant32 << shift) & 0x007f_ffff;
        let exp64 = u64::from(897_u32 - shift);
        return f64::from_bits(sign64 | (exp64 << 52) | (u64::from(norm_mant) << 29));
    }

    if exp32 == 0xff {
        if mant32 == 0 {
            return f64::from_bits(sign64 | (0x7ff_u64 << 52));
        }
        return f64::from_bits(CANONICAL_NAN_F64_BITS);
    }

    let exp64 = u64::from(exp32) + 896;
    f64::from_bits(sign64 | (exp64 << 52) | (u64::from(mant32) << 29))
}

/// Return the exact IEEE 754 binary16 encoding of a non-`NaN` `f64`, if one exists.
pub(crate) fn f64_to_f16_exact(value: f64) -> Option<u16> {
    let bits64 = value.to_bits();
    let sign16 = ((bits64 >> 48) & 0x8000) as u16;
    let exp64 = ((bits64 >> 52) & 0x7ff) as i32;
    let mant64 = bits64 & 0x000f_ffff_ffff_ffff;

    if exp64 == 0 {
        return (mant64 == 0).then_some(sign16);
    }
    if exp64 == 0x7ff {
        return (mant64 == 0).then_some(sign16 | 0x7c00);
    }

    let exp = exp64 - 1023;
    if !(-24..=15).contains(&exp) {
        return None;
    }

    if exp >= -14 {
        if (mant64 & ((1_u64 << 42) - 1)) != 0 {
            return None;
        }
        let biased = (exp + 15) as u16;
        return Some(sign16 | (biased << 10) | ((mant64 >> 42) as u16));
    }

    // Subnormal binary16 range: exponent in -24..=-15.
    let sig = (1_u64 << 52) | mant64;
    let shift = (28 - exp) as u32;
    if (sig & ((1_u64 << shift) - 1)) != 0 {
        return None;
    }
    Some(sign16 | ((sig >> shift) as u16))
}

/// Return the exact IEEE 754 binary32 encoding of a non-`NaN` `f64`, if one exists.
pub(crate) fn f64_to_f32_exact(value: f64) -> Option<u32> {
    let bits64 = value.to_bits();
    let sign32 = ((bits64 >> 32) & 0x8000_0000) as u32;
    let exp64 = ((bits64 >> 52) & 0x7ff) as i32;
    let mant64 = bits64 & 0x000f_ffff_ffff_ffff;

    if exp64 == 0 {
        return (mant64 == 0).then_some(sign32);
    }
    if exp64 == 0x7ff {
        return (mant64 == 0).then_some(sign32 | 0x7f80_0000);
    }

    let exp = exp64 - 1023;
    if !(-149..=127).contains(&exp) {
        return None;
    }

    if exp >= -126 {
        if (mant64 & ((1_u64 << 29) - 1)) != 0 {
            return None;
        }
        let biased = (exp + 127) as u32;
        return Some(sign32 | (biased << 23) | ((mant64 >> 29) as u32));
    }

    // Subnormal binary32 range: exponent in -149..=-127.
    let sig = (1_u64 << 52) | mant64;
    let shift = (-97 - exp) as u32;
    if (sig & ((1_u64 << shift) - 1)) != 0 {
        return None;
    }
    Some(sign32 | ((sig >> shift) as u32))
}

/// Encode `value` into a fixed buffer in the shortest exact IEEE 754 width.
pub(crate) fn encode_float_bytes(value: f64) -> ([u8; 9], usize) {
    if is_nan_f64_bits(value.to_bits()) {
        ([0xf9, 0x7e, 0x00, 0, 0, 0, 0, 0, 0], 3)
    } else if let Some(bits16) = f64_to_f16_exact(value) {
        let [b0, b1] = bits16.to_be_bytes();
        ([0xf9, b0, b1, 0, 0, 0, 0, 0, 0], 3)
    } else if let Some(bits32) = f64_to_f32_exact(value) {
        let [b0, b1, b2, b3] = bits32.to_be_bytes();
        ([0xfa, b0, b1, b2, b3, 0, 0, 0, 0], 5)
    } else {
        let [b0, b1, b2, b3, b4, b5, b6, b7] = value.to_bits().to_be_bytes();
        ([0xfb, b0, b1, b2, b3, b4, b5, b6, b7], 9)
    }
}

/// Encode `value` in the shortest exact IEEE 754 width, canonicalizing any `NaN`.
#[inline]
pub(crate) fn encode_float_into(value: f64, out: &mut Vec<u8>) {
    let (buf, len) = encode_float_bytes(value);
    out.extend_from_slice(&buf[..len]);
}
