use alloc::collections::BTreeMap;
use alloc::format;
use alloc::string::{String, ToString};
use alloc::vec;
use alloc::vec::Vec;

use crate::float::{
    CANONICAL_NAN_F64_BITS, f16_bits_to_f64, f32_bits_to_f64, f64_to_f16_exact, f64_to_f32_exact,
};
use crate::value::deep_nested_array;
use crate::{
    CodecError, INT_MAX, INT_MIN, MAX_DEPTH, Map, Value, canonical_key_cmp, decode, encode,
    encode_into,
};

#[test]
fn canonical_key_order_is_length_then_utf8_bytes() {
    assert_eq!(canonical_key_cmp("z", "aa"), core::cmp::Ordering::Less);
    assert_eq!(canonical_key_cmp("b", "z"), core::cmp::Ordering::Less);
    assert_eq!(canonical_key_cmp("z", "é"), core::cmp::Ordering::Less);
    assert_eq!(
        canonical_key_cmp("same", "same"),
        core::cmp::Ordering::Equal
    );
}

#[test]
fn map_operations_maintain_canonical_order() {
    let mut map = Map::new();
    assert!(map.is_empty());
    assert_eq!(map.len(), 0);
    assert_eq!(map.get("missing"), None);
    assert!(!map.contains_key("missing"));

    assert_eq!(map.insert("aa", Value::from(2)), None);
    assert_eq!(map.insert("z", Value::from(1)), None);
    assert_eq!(map.insert("b", Value::from(3)), None);
    assert_eq!(map.insert("z", Value::from(9)), Some(Value::from(1)));

    assert!(!map.is_empty());
    assert_eq!(map.len(), 3);
    assert!(map.contains_key("z"));
    assert_eq!(map["z"], Value::from(9));
    assert_eq!(
        map.iter().map(|(k, _)| k).collect::<Vec<_>>(),
        vec!["b", "z", "aa"]
    );
    assert_eq!(
        (&map).into_iter().map(|(k, _)| k).collect::<Vec<_>>(),
        vec!["b", "z", "aa"]
    );
    assert_eq!(map.remove("missing"), None);
    assert_eq!(map.remove("z"), Some(Value::from(9)));
    assert_eq!(map.len(), 2);

    let collected: Map = [("aa", 2_i64), ("b", 3_i64)].into_iter().collect();
    assert_eq!(collected, map);

    let mut tree = BTreeMap::new();
    tree.insert(String::from("aa"), Value::from(2));
    tree.insert(String::from("b"), Value::from(3));
    let from_tree = Value::from(tree);
    assert_eq!(from_tree.as_map(), Some(&map));
    assert_eq!(Value::from(map.clone()), from_tree);

    let owned_pairs: Vec<(String, Value)> = map.into_iter().collect();
    assert_eq!(owned_pairs.len(), 2);
}

#[test]
fn value_constructors_conversions_and_accessors() {
    assert!(Value::Null.is_null());
    assert!(!Value::from(true).is_null());
    assert_eq!(Value::from(true).as_bool(), Some(true));
    assert_eq!(Value::Null.as_bool(), None);

    assert_eq!(Value::from(7_u8).as_u64(), Some(7));
    assert_eq!(Value::from(7_u16).as_u64(), Some(7));
    assert_eq!(Value::from(7_u32).as_u64(), Some(7));
    assert_eq!(Value::from(7_u64).as_u64(), Some(7));
    assert_eq!(Value::from(7_usize).as_u64(), Some(7));
    assert_eq!(Value::from(-7_i8).as_i64(), Some(-7));
    assert_eq!(Value::from(-7_i16).as_i64(), Some(-7));
    assert_eq!(Value::from(-7_i32).as_i64(), Some(-7));
    assert_eq!(Value::from(-7_i64).as_i64(), Some(-7));
    assert_eq!(Value::from(-7_isize).as_i64(), Some(-7));
    assert_eq!(Value::Null.as_i128(), None);
    assert_eq!(Value::Int(INT_MAX).as_i64(), None);
    assert_eq!(Value::Int(INT_MIN).as_u64(), None);

    assert_eq!(Value::try_int(INT_MIN), Ok(Value::Int(INT_MIN)));
    assert_eq!(Value::try_int(INT_MAX), Ok(Value::Int(INT_MAX)));
    assert_eq!(
        Value::try_int(INT_MIN - 1),
        Err(CodecError::IntegerOutOfRange { value: INT_MIN - 1 })
    );
    assert_eq!(
        Value::try_int(INT_MAX + 1),
        Err(CodecError::IntegerOutOfRange { value: INT_MAX + 1 })
    );

    assert_eq!(Value::from(1.5_f32).as_f64(), Some(1.5));
    assert_eq!(Value::from(1.1_f64).as_f64(), Some(1.1));
    assert_eq!(Value::Null.as_f64(), None);

    let b: &[u8] = &[1, 2];
    assert_eq!(Value::from(b).as_bytes(), Some(b));
    assert_eq!(Value::from(vec![1_u8, 2]).as_bytes(), Some(b));
    assert_eq!(Value::Null.as_bytes(), None);

    assert_eq!(Value::from("hi").as_str(), Some("hi"));
    assert_eq!(Value::from(String::from("hi")).as_str(), Some("hi"));
    assert_eq!(Value::Null.as_str(), None);

    let arr = Value::from(vec![Value::Null]);
    assert_eq!(arr.as_array().map(<[Value]>::len), Some(1));
    assert_eq!(Value::Null.as_array(), None);
    assert_eq!(Value::Null.as_map(), None);
}

#[test]
fn value_equality_handles_boundaries_and_nested_containers() {
    assert_eq!(Value::Null, Value::Null);
    assert_eq!(Value::Bool(true), Value::Bool(true));
    assert_ne!(Value::Bool(true), Value::Bool(false));
    assert_eq!(Value::Int(1), Value::Int(1));
    assert_ne!(Value::Int(1), Value::Float(1.0));
    assert_ne!(Value::Float(0.0), Value::Float(-0.0));
    assert_eq!(Value::Float(f64::NAN), Value::Float(-f64::NAN));
    assert_eq!(Value::Bytes(vec![1]), Value::Bytes(vec![1]));
    assert_eq!(
        Value::Text(String::from("a")),
        Value::Text(String::from("a"))
    );
    assert_eq!(Value::Array(Vec::new()), Value::Array(Vec::new()));
    assert_ne!(Value::Array(Vec::new()), Value::Array(vec![Value::Null]));

    let mut m1 = Map::new();
    m1.insert("a", Value::from(1));
    let mut m2 = Map::new();
    m2.insert("b", Value::from(1));
    let mut m3 = Map::new();
    m3.insert("a", Value::from(1));
    m3.insert("b", Value::from(2));
    assert_ne!(m1, m2);
    assert_ne!(m1, m3);

    let nested_a = Value::Array(vec![
        Value::Null,
        Value::Bool(false),
        Value::Int(42),
        Value::Float(f64::NAN),
        Value::Bytes(vec![0]),
        Value::Text(String::from("x")),
        Value::Array(vec![Value::from(1)]),
        Value::Map(m1.clone()),
    ]);
    assert_eq!(nested_a, nested_a.clone());

    let nested_diff_key = Value::Array(vec![Value::Map(m1)]);
    let nested_diff_key_rhs = Value::Array(vec![Value::Map(m2)]);
    assert_ne!(nested_diff_key, nested_diff_key_rhs);

    let nested_scalar_mismatch = Value::Array(vec![Value::Int(1)]);
    let nested_scalar_mismatch_rhs = Value::Array(vec![Value::Int(2)]);
    assert_ne!(nested_scalar_mismatch, nested_scalar_mismatch_rhs);

    let deep_a = deep_nested_array(2_000, Value::from(7));
    let deep_b = deep_nested_array(2_000, Value::from(7));
    let deep_c = deep_nested_array(2_000, Value::from(8));
    assert_eq!(deep_a, deep_b);
    assert_ne!(deep_a, deep_c);

    let mut deep_map = Map::new();
    deep_map.insert("a", Value::from(1));
    for _ in 0..1_200 {
        let mut outer = Map::new();
        outer.insert("a", Value::Map(deep_map));
        deep_map = outer;
    }
    let cloned = deep_map.clone();
    assert_eq!(deep_map, cloned);
    drop(deep_map);
    drop(cloned);
    drop(deep_a);
    drop(deep_b);
    drop(deep_c);
}

#[test]
fn f16_exhaustive_round_trip_and_non_canonical_nan_refusal() {
    for bits16 in 0..=u16::MAX {
        let val = f16_bits_to_f64(bits16);
        let is_nan = (bits16 & 0x7c00) == 0x7c00 && (bits16 & 0x03ff) != 0;
        let bytes = [0xf9, (bits16 >> 8) as u8, bits16 as u8];
        if is_nan {
            assert_eq!(val.to_bits(), CANONICAL_NAN_F64_BITS);
            if bits16 == 0x7e00 {
                let decoded = decode(&bytes).unwrap();
                assert_eq!(decoded, Value::Float(f64::NAN));
                assert_eq!(encode(&decoded).unwrap(), bytes);
            } else {
                let err = decode(&bytes).unwrap_err();
                assert!(err.to_string().contains("NaN is not the canonical NaN"));
            }
        } else {
            assert_eq!(f64_to_f16_exact(val), Some(bits16));
            let decoded = decode(&bytes).unwrap();
            assert_eq!(encode(&decoded).unwrap(), bytes);
        }
    }
}

#[test]
fn encode_into_rolls_back_on_error() {
    let mut out = vec![0xaa, 0xbb];
    let bad = Value::Array(vec![Value::Int(1), Value::Int(INT_MAX + 1)]);
    let err = encode_into(&bad, &mut out).unwrap_err();
    assert_eq!(err, CodecError::IntegerOutOfRange { value: INT_MAX + 1 });
    assert_eq!(out, [0xaa, 0xbb]);

    let mut nested = Value::Null;
    for _ in 0..=MAX_DEPTH {
        let mut map = Map::new();
        map.insert("a", nested);
        nested = Value::Map(map);
    }
    let depth_err = encode_into(&nested, &mut out).unwrap_err();
    assert_eq!(depth_err, CodecError::MaxDepthExceeded { limit: MAX_DEPTH });
    assert_eq!(out, [0xaa, 0xbb]);
}

#[test]
fn encode_and_decode_cover_all_head_widths_and_errors() {
    let mut map = Map::new();
    map.insert("a", Value::from(1));
    map.insert("b", Value::from(2));
    map.insert("c", Value::from(3));
    let wide = Value::Array(vec![
        Value::from(0),
        Value::from(24),
        Value::from(256),
        Value::from(65_536),
        Value::from(1_u64 << 32),
        Value::Int(INT_MIN),
        Value::Float(2.0_f64.powi(-30)),
        Value::Float(1.1),
        Value::Bytes(vec![0; 300]),
        Value::Text("a".repeat(24)),
        Value::Map(map),
        Value::Array(Vec::new()),
        Value::Map(Map::new()),
    ]);
    let encoded = encode(&wide).unwrap();
    assert_eq!(decode(&encoded).unwrap(), wide);

    // Non-canonical float32 / float64 encodings of NaN and narrowable values.
    assert!(
        decode(&[0xfa, 0x3f, 0x80, 0x00, 0x00])
            .unwrap_err()
            .to_string()
            .contains("float is not in its shortest form")
    );
    assert!(
        decode(&[0xfb, 0x3f, 0xf0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])
            .unwrap_err()
            .to_string()
            .contains("float is not in its shortest form")
    );
    assert!(
        decode(&[0xfa, 0x7f, 0xc0, 0x00, 0x00])
            .unwrap_err()
            .to_string()
            .contains("NaN is not the canonical NaN")
    );
    assert!(
        decode(&[0xfb, 0x7f, 0xf8, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])
            .unwrap_err()
            .to_string()
            .contains("NaN is not the canonical NaN")
    );

    // 32-bit overflow-safe length truncation on 64-bit count.
    let err = decode(&[0x5b, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff]).unwrap_err();
    assert!(err.to_string().contains("truncated"));
    let err = decode(&[0x7b, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff]).unwrap_err();
    assert!(err.to_string().contains("truncated"));

    // All CodecError variants render the expected rule phrases.
    let cases = [
        (
            CodecError::NotShortestForm {
                argument: 1,
                width: 1,
                offset: 0,
            },
            "not the shortest form: 1 in 1 bytes at offset 0",
        ),
        (
            CodecError::IndefiniteLength { offset: 2 },
            "indefinite length at offset 2",
        ),
        (
            CodecError::ReservedAdditionalInfo {
                info: 28,
                offset: 1,
            },
            "reserved additional information 28 at offset 1",
        ),
        (
            CodecError::TagRefused { tag: 0, offset: 0 },
            "tag 0 at offset 0: tags are refused",
        ),
        (
            CodecError::SimpleValueRefused {
                value: 23,
                offset: 0,
            },
            "simple value 23 is refused at offset 0",
        ),
        (
            CodecError::FloatNotShortest {
                width: 4,
                offset: 0,
            },
            "float is not in its shortest form: 4 bytes at offset 0",
        ),
        (
            CodecError::NonCanonicalNan { offset: 0 },
            "NaN is not the canonical NaN f97e00 at offset 0",
        ),
        (
            CodecError::MapKeyNotText { offset: 1 },
            "map key is not a text string at offset 1",
        ),
        (
            CodecError::MapKeysNotSorted { offset: 4 },
            "map keys are not sorted at offset 4",
        ),
        (
            CodecError::DuplicateMapKey { offset: 4 },
            "duplicate map key at offset 4",
        ),
        (
            CodecError::InvalidUtf8 { offset: 1 },
            "not valid UTF-8 at offset 1",
        ),
        (
            CodecError::Truncated {
                wanted: 2,
                left: 1,
                offset: 0,
            },
            "truncated: 2 bytes wanted at offset 0, 1 left",
        ),
        (
            CodecError::TrailingBytes { offset: 1 },
            "trailing bytes after the item at offset 1",
        ),
        (
            CodecError::IntegerOutOfRange { value: INT_MAX + 1 },
            "integer past 64 bits: 18446744073709551616",
        ),
        (
            CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
            "nesting deeper than 512",
        ),
    ];
    for (err, expected) in cases {
        assert_eq!(format!("{err}"), expected);
        let _: &dyn core::error::Error = &err;
    }

    // Verify map/array depth refusal and subnormal f64-to-f16 rejection.
    let mut nested = Value::Array(Vec::new());
    for _ in 0..MAX_DEPTH {
        nested = Value::Array(vec![nested]);
    }
    assert_eq!(
        encode(&nested),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );
    let mut arr_bytes = vec![0x81; MAX_DEPTH + 1];
    arr_bytes.push(0x80);
    assert_eq!(
        decode(&arr_bytes),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );
    let mut map_bytes = Vec::new();
    for _ in 0..=MAX_DEPTH {
        map_bytes.extend_from_slice(&[0xa1, 0x61, 0x61]);
    }
    map_bytes.push(0xa0);
    assert_eq!(
        decode(&map_bytes),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );

    // Subnormal f64 and f64 with extra low mantissa bits keep full precision.
    let tiny_subnormal = f64::from_bits(1);
    assert_eq!(
        decode(&encode(&Value::Float(tiny_subnormal)).unwrap()).unwrap(),
        Value::Float(tiny_subnormal)
    );
    let just_above_half_min_normal = f64::from_bits(0x3f10_0000_0000_0001);
    assert_eq!(
        decode(&encode(&Value::Float(just_above_half_min_normal)).unwrap()).unwrap(),
        Value::Float(just_above_half_min_normal)
    );
    let just_above_half_subnormal = f64::from_bits(0x3e70_0000_0000_0001);
    assert_eq!(
        decode(&encode(&Value::Float(just_above_half_subnormal)).unwrap()).unwrap(),
        Value::Float(just_above_half_subnormal)
    );

    // Nested tag refusal reaches `next_non_simple_item` directly.
    assert!(
        decode(&[0x81, 0xc0, 0x00])
            .unwrap_err()
            .to_string()
            .contains("tags are refused")
    );

    // Direct coverage for pure bitwise f32 <-> f64 helper edge cases.
    assert_eq!(f32_bits_to_f64(0x0000_0000).to_bits(), 0);
    assert_eq!(
        f32_bits_to_f64(0x8000_0000).to_bits(),
        0x8000_0000_0000_0000
    );
    assert_eq!(
        f32_bits_to_f64(0x0000_0001),
        f64::from_bits(0x36a0_0000_0000_0000)
    );
    assert_eq!(f32_bits_to_f64(0x7f80_0000), f64::INFINITY);
    assert_eq!(
        f32_bits_to_f64(0x7fc0_0000).to_bits(),
        CANONICAL_NAN_F64_BITS
    );
    assert_eq!(f64_to_f32_exact(f64::INFINITY), Some(0x7f80_0000));
    assert_eq!(
        f64_to_f32_exact(f64::from_bits(0x36a0_0000_0000_0000)),
        Some(1)
    );
    assert_eq!(
        f64_to_f32_exact(f64::from_bits(0x36a0_0000_0000_0001)),
        None
    );
    assert_eq!(
        decode(&[0xfa, 0x00, 0x00, 0x00, 0x01]).unwrap(),
        Value::Float(f64::from_bits(0x36a0_0000_0000_0000))
    );
}
