use alloc::collections::BTreeMap;
use alloc::format;
use alloc::string::{String, ToString};
use alloc::vec;
use alloc::vec::Vec;

use crate::encode::{encoded_len_at_depth, head_len};
use crate::float::{
    CANONICAL_NAN_F64_BITS, f16_bits_to_f64, f32_bits_to_f64, f64_to_f16_exact, f64_to_f32_exact,
};
use crate::value::deep_nested_array;
use crate::{
    CodecError, INT_MAX, INT_MIN, ItemKind, MAX_DEPTH, Map, Reader, Value, Writer,
    canonical_key_cmp, decode, encode, encode_into, encoded_len,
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
                assert_eq!(err.code(), "non_canonical_nan");
                assert_eq!(err.offset(), Some(0));
                assert!(!err.to_string().is_empty());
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

    assert_eq!(head_len(65_536), 5);
    assert_eq!(head_len(1_u64 << 32), 9);

    let mut ok_out = vec![0xff];
    encode_into(&Value::from(7), &mut ok_out).unwrap();
    assert_eq!(ok_out, [0xff, 0x07]);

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
    let err = decode(&[0xfa, 0x3f, 0x80, 0x00, 0x00]).unwrap_err();
    assert_eq!(err.code(), "float_not_shortest");
    assert_eq!(err.offset(), Some(0));
    let err = decode(&[0xfb, 0x3f, 0xf0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]).unwrap_err();
    assert_eq!(err.code(), "float_not_shortest");
    assert_eq!(err.offset(), Some(0));
    let err = decode(&[0xfa, 0x7f, 0xc0, 0x00, 0x00]).unwrap_err();
    assert_eq!(err.code(), "non_canonical_nan");
    assert_eq!(err.offset(), Some(0));
    let err = decode(&[0xfb, 0x7f, 0xf8, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]).unwrap_err();
    assert_eq!(err.code(), "non_canonical_nan");
    assert_eq!(err.offset(), Some(0));

    // 32-bit overflow-safe length truncation on 64-bit count.
    let err = decode(&[0x5b, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff]).unwrap_err();
    assert_eq!(err.code(), "truncated");
    assert!(!err.to_string().is_empty());
    let err = decode(&[0x7b, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff]).unwrap_err();
    assert_eq!(err.code(), "truncated");
    assert!(!err.to_string().is_empty());

    // All CodecError variants expose distinct codes, offsets, and data-tailored diagnostics.
    let cases = [
        (
            CodecError::NotShortestForm {
                argument: 1,
                width: 1,
                offset: 0,
            },
            "not_shortest_form",
            Some(0),
            "1",
        ),
        (
            CodecError::IndefiniteLength { offset: 2 },
            "indefinite_length",
            Some(2),
            "0xff",
        ),
        (
            CodecError::ReservedAdditionalInfo {
                info: 28,
                offset: 1,
            },
            "reserved_additional_info",
            Some(1),
            "0x1c",
        ),
        (
            CodecError::TagRefused { tag: 42, offset: 0 },
            "tag_refused",
            Some(0),
            "42",
        ),
        (
            CodecError::SimpleValueRefused {
                value: 32,
                offset: 0,
            },
            "simple_value_refused",
            Some(0),
            "0x20",
        ),
        (
            CodecError::FloatNotShortest {
                width: 4,
                offset: 0,
            },
            "float_not_shortest",
            Some(0),
            "4",
        ),
        (
            CodecError::NonCanonicalNan { offset: 0 },
            "non_canonical_nan",
            Some(0),
            "0xf97e00",
        ),
        (
            CodecError::MapKeyNotText { offset: 5 },
            "map_key_not_text",
            Some(5),
            "5",
        ),
        (
            CodecError::MapKeysNotSorted { offset: 6 },
            "map_keys_not_sorted",
            Some(6),
            "6",
        ),
        (
            CodecError::DuplicateMapKey { offset: 7 },
            "duplicate_map_key",
            Some(7),
            "7",
        ),
        (
            CodecError::InvalidUtf8 { offset: 8 },
            "invalid_utf8",
            Some(8),
            "8",
        ),
        (
            CodecError::Truncated {
                wanted: 10,
                left: 1,
                offset: 0,
            },
            "truncated",
            Some(0),
            "10",
        ),
        (
            CodecError::TrailingBytes { offset: 9 },
            "trailing_bytes",
            Some(9),
            "9",
        ),
        (
            CodecError::IntegerOutOfRange { value: INT_MAX + 1 },
            "integer_out_of_range",
            None,
            "18446744073709551616",
        ),
        (
            CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
            "max_depth_exceeded",
            None,
            "512",
        ),
        (
            CodecError::UnexpectedKind {
                expected: ItemKind::Bool,
                found: ItemKind::Text,
                offset: 3,
            },
            "unexpected_kind",
            Some(3),
            "bool",
        ),
        (
            CodecError::IntegerNarrowing {
                target: "u64",
                value: -1,
                offset: 2,
            },
            "integer_narrowing",
            Some(2),
            "u64",
        ),
        (
            CodecError::ContainerLengthMismatch {
                expected: 2,
                actual: 1,
            },
            "container_length_mismatch",
            None,
            "2",
        ),
    ];
    for (kind, expected) in [
        (ItemKind::Null, "null"),
        (ItemKind::Bool, "bool"),
        (ItemKind::Int, "int"),
        (ItemKind::Float, "float"),
        (ItemKind::Bytes, "bytes"),
        (ItemKind::Text, "text"),
        (ItemKind::Array, "array"),
        (ItemKind::Map, "map"),
    ] {
        assert_eq!(format!("{kind}"), expected);
    }
    let mut seen_codes = alloc::collections::BTreeSet::new();
    for (err, expected_code, expected_offset, expected_data_token) in cases {
        assert_eq!(err.code(), expected_code);
        assert!(
            seen_codes.insert(expected_code),
            "duplicate error code {expected_code}"
        );
        assert_eq!(err.offset(), expected_offset);
        let rendered = format!("{err}");
        assert!(
            rendered.contains(expected_data_token),
            "expected {expected_data_token:?} in {rendered:?}"
        );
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
    let err = decode(&[0x81, 0xc0, 0x00]).unwrap_err();
    assert_eq!(err.code(), "tag_refused");
    assert_eq!(err.offset(), Some(1));
    assert!(!err.to_string().is_empty());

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

#[test]
fn encoded_len_covers_all_variants_and_depth_limits() {
    assert_eq!(encoded_len(&Value::Null), Ok(1));
    assert_eq!(encoded_len(&Value::Bool(false)), Ok(1));
    assert_eq!(encoded_len(&Value::Bool(true)), Ok(1));
    assert_eq!(encoded_len(&Value::Int(0)), Ok(1));
    assert_eq!(encoded_len(&Value::Int(24)), Ok(2));
    assert_eq!(encoded_len(&Value::Int(256)), Ok(3));
    assert_eq!(encoded_len(&Value::Int(65_536)), Ok(5));
    assert_eq!(encoded_len(&Value::Int(1_i128 << 32)), Ok(9));
    assert_eq!(
        encoded_len(&Value::Int(INT_MAX + 1)),
        Err(CodecError::IntegerOutOfRange { value: INT_MAX + 1 })
    );
    assert_eq!(encoded_len(&Value::Float(1.0)), Ok(3));
    assert_eq!(encoded_len(&Value::Float(2.0_f64.powi(-30))), Ok(5));
    assert_eq!(encoded_len(&Value::Float(1.1)), Ok(9));
    assert_eq!(encoded_len(&Value::Bytes(vec![0; 4])), Ok(5));
    assert_eq!(encoded_len(&Value::Text(String::from("ab"))), Ok(3));
    assert_eq!(encoded_len(&Value::Array(Vec::new())), Ok(1));
    assert_eq!(encoded_len(&Value::Map(Map::new())), Ok(1));

    assert_eq!(head_len(65_536), 5);
    assert_eq!(head_len(1_u64 << 32), 9);

    let mut ok_out = vec![0xff];
    encode_into(&Value::from(7), &mut ok_out).unwrap();
    assert_eq!(ok_out, [0xff, 0x07]);

    let mut nested = Value::Null;
    for _ in 0..MAX_DEPTH {
        nested = Value::Array(vec![nested]);
    }
    assert_eq!(encoded_len(&nested), encode(&nested).map(|b| b.len()));

    let too_deep_arr = Value::Array(vec![nested.clone()]);
    assert_eq!(
        encoded_len(&too_deep_arr),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );
    let mut too_deep_map = Map::new();
    too_deep_map.insert("a", nested);
    assert_eq!(
        encoded_len(&Value::Map(too_deep_map)),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );

    let mut empty_map_at_limit = Value::Map(Map::new());
    for _ in 0..MAX_DEPTH {
        let mut outer = Map::new();
        outer.insert("a", empty_map_at_limit);
        empty_map_at_limit = Value::Map(outer);
    }
    assert_eq!(
        encoded_len(&empty_map_at_limit),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );

    let mut empty_arr_at_limit = Value::Array(Vec::new());
    for _ in 0..MAX_DEPTH {
        empty_arr_at_limit = Value::Array(vec![empty_arr_at_limit]);
    }
    assert_eq!(
        encoded_len(&empty_arr_at_limit),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );

    assert_eq!(
        encoded_len_at_depth(&Value::Array(Vec::new()), MAX_DEPTH),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );
    assert_eq!(
        encoded_len_at_depth(&Value::Map(Map::new()), MAX_DEPTH),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );

    let mixed = Value::Array(vec![
        Value::Null,
        Value::Bool(true),
        Value::Int(42),
        Value::Float(1.5),
        Value::Bytes(vec![1, 2]),
        Value::Text(String::from("hi")),
        Value::Array(Vec::new()),
        Value::Map(Map::new()),
    ]);
    assert_eq!(encoded_len(&mixed), encode(&mixed).map(|b| b.len()));
    assert_eq!(encode(&Value::Null).unwrap(), [0xf6]);
    assert_eq!(encode(&Value::Bool(false)).unwrap(), [0xf4]);
    assert_eq!(encode(&Value::Bool(true)).unwrap(), [0xf5]);
    assert_eq!(encode(&Value::Int(7)).unwrap(), [0x07]);
    assert_eq!(encode(&Value::Float(1.0)).unwrap(), [0xf9, 0x3c, 0x00]);
    assert_eq!(encode(&Value::Bytes(vec![9])).unwrap(), [0x41, 0x09]);
    assert_eq!(
        encode(&Value::Text(String::from("z"))).unwrap(),
        [0x61, 0x7a]
    );
    assert_eq!(encode(&Value::Array(Vec::new())).unwrap(), [0x80]);
    assert_eq!(encode(&Value::Map(Map::new())).unwrap(), [0xa0]);
}

#[test]
fn reader_covers_getters_errors_rewinding_and_depth_limits() {
    let r = Reader::new(&[]);
    assert!(r.is_eof());
    assert_eq!(r.remaining(), &[] as &[u8]);
    assert!(matches!(r.peek_kind(), Err(CodecError::Truncated { .. })));
    assert!(matches!(r.finish(), Err(CodecError::Truncated { .. })));

    // Scalar mismatch + invalid head reporting + cursor rewinding.
    let mut r = Reader::new(&[0x01]);
    assert!(!r.is_eof());
    assert_eq!(r.peek_kind(), Ok(ItemKind::Int));
    assert_eq!(
        r.read_null(),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Null,
            found: ItemKind::Int,
            offset: 0
        })
    );
    assert_eq!(
        r.read_bool(),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Bool,
            found: ItemKind::Int,
            offset: 0
        })
    );
    assert_eq!(
        r.read_f64(),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Float,
            found: ItemKind::Int,
            offset: 0
        })
    );
    assert_eq!(
        r.read_bytes(),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Bytes,
            found: ItemKind::Int,
            offset: 0
        })
    );
    assert_eq!(
        r.read_str(),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Text,
            found: ItemKind::Int,
            offset: 0
        })
    );
    assert!(matches!(
        r.read_array(),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Array,
            found: ItemKind::Int,
            offset: 0
        })
    ));
    assert!(matches!(
        r.read_map(),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Map,
            found: ItemKind::Int,
            offset: 0
        })
    ));
    assert_eq!(r.read_u64(), Ok(1));
    assert!(matches!(
        r.peek_kind(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));
    assert_eq!(r.finish(), Ok(()));

    // Simple value mismatch in read_i128 and read_f64, plus tag/non-shortest/NaN errors.
    let mut r = Reader::new(&[0xf6]);
    assert_eq!(
        r.read_i128(),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Int,
            found: ItemKind::Null,
            offset: 0
        })
    );
    assert_eq!(
        r.read_f64(),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Float,
            found: ItemKind::Null,
            offset: 0
        })
    );
    assert_eq!(r.read_null(), Ok(()));
    assert_eq!(r.finish(), Ok(()));

    let mut r = Reader::new(&[0xc0, 0x00]);
    assert!(matches!(r.peek_kind(), Err(CodecError::TagRefused { .. })));
    assert!(matches!(r.read_null(), Err(CodecError::TagRefused { .. })));
    assert!(matches!(r.read_bool(), Err(CodecError::TagRefused { .. })));
    assert!(matches!(r.read_i128(), Err(CodecError::TagRefused { .. })));

    let mut r = Reader::new(&[0xf7]);
    assert!(matches!(
        r.read_bool(),
        Err(CodecError::SimpleValueRefused { .. })
    ));

    let mut r = Reader::new(&[0x18, 0x01]);
    assert!(matches!(
        r.read_i128(),
        Err(CodecError::NotShortestForm { .. })
    ));
    assert!(matches!(
        r.read_null(),
        Err(CodecError::NotShortestForm { .. })
    ));

    let mut r = Reader::new(&[0xf9, 0x7e, 0x01]);
    assert!(matches!(
        r.read_f64(),
        Err(CodecError::NonCanonicalNan { .. })
    ));
    let mut r = Reader::new(&[0xf9, 0x3c, 0x00]);
    assert_eq!(r.read_f64(), Ok(1.0));
    assert_eq!(r.finish(), Ok(()));
    let mut r = Reader::new(&[0xf9, 0x3c]);
    assert!(matches!(r.read_f64(), Err(CodecError::Truncated { .. })));

    // Integer narrowing rewinds cleanly so the caller can retry wider.
    let neg_bytes = encode(&Value::Int(-1)).unwrap();
    let mut r = Reader::new(&neg_bytes);
    assert!(matches!(
        r.read_u64(),
        Err(CodecError::IntegerNarrowing { target: "u64", .. })
    ));
    assert_eq!(r.read_i64(), Ok(-1));
    assert_eq!(r.finish(), Ok(()));

    let big_bytes = encode(&Value::Int(i128::from(u64::MAX))).unwrap();
    let mut r = Reader::new(&big_bytes);
    assert!(matches!(
        r.read_i64(),
        Err(CodecError::IntegerNarrowing { target: "i64", .. })
    ));
    assert_eq!(r.read_u64(), Ok(u64::MAX));
    assert_eq!(r.finish(), Ok(()));

    // Bytes/text truncation and invalid UTF-8 rewind.
    let mut r = Reader::new(&[0x42, 0x01]);
    assert!(matches!(r.read_bytes(), Err(CodecError::Truncated { .. })));
    let mut r = Reader::new(&[0x62, 0xc3, 0x28]);
    assert!(matches!(r.read_str(), Err(CodecError::InvalidUtf8 { .. })));
    let mut r = Reader::new(&[0x98, 0x01]);
    assert!(matches!(
        r.read_array(),
        Err(CodecError::NotShortestForm { .. })
    ));
    let mut r = Reader::new(&[0xb8, 0x01]);
    assert!(matches!(
        r.read_map(),
        Err(CodecError::NotShortestForm { .. })
    ));

    // Trailing bytes and unfinished cursor errors.
    let mut r = Reader::new(&[0x01, 0x02]);
    assert_eq!(r.read_u64(), Ok(1));
    assert_eq!(r.finish(), Err(CodecError::TrailingBytes { offset: 1 }));

    let r = Reader::new(&[0x01]);
    assert!(matches!(
        r.finish(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));

    // ArrayReader full API and misuse errors.
    let arr_bytes = encode(&Value::Array(vec![
        Value::Null,
        Value::Bool(true),
        Value::from(1_u64),
        Value::from(-2_i64),
        Value::Int(INT_MAX),
        Value::Float(1.5),
        Value::Bytes(vec![7]),
        Value::Text(String::from("ok")),
        Value::Bytes(vec![8]),
        Value::Bool(false),
        Value::Array(Vec::new()),
        Value::Map(Map::new()),
    ]))
    .unwrap();
    let mut r = Reader::new(&arr_bytes);
    let mut arr = r.read_array().unwrap();
    assert_eq!(arr.len(), 12);
    assert!(!arr.is_empty());
    assert_eq!(arr.remaining(), 12);
    arr.read_null().unwrap();
    assert_eq!(arr.read_bool(), Ok(true));
    assert_eq!(arr.read_u64(), Ok(1));
    assert_eq!(arr.read_i64(), Ok(-2));
    assert_eq!(arr.read_i128(), Ok(INT_MAX));
    assert_eq!(arr.read_f64(), Ok(1.5));
    assert_eq!(arr.read_bytes(), Ok(&[7][..]));
    assert_eq!(arr.read_str(), Ok("ok"));
    assert_eq!(arr.read_raw_item(), Ok(&[0x41, 0x08][..]));
    arr.skip_item().unwrap();
    let nested_arr = arr.read_array().unwrap();
    assert!(nested_arr.is_empty());
    nested_arr.finish().unwrap();
    let nested_map = arr.read_map().unwrap();
    assert!(nested_map.is_empty());
    nested_map.finish().unwrap();
    assert_eq!(arr.remaining(), 0);
    assert!(matches!(arr.next_item(), Ok(None)));
    assert!(matches!(
        arr.read_null(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));
    arr.finish().unwrap();
    r.finish().unwrap();

    // ArrayReader unconsumed item, active child, and dropped unfinished container.
    let mut r = Reader::new(&[0x81, 0x01]);
    let mut arr = r.read_array().unwrap();
    assert!(matches!(arr.next_item(), Ok(Some(_))));
    assert!(matches!(
        arr.next_item(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));
    assert!(matches!(
        arr.finish(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));
    assert!(matches!(
        r.finish(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));

    let mut r = Reader::new(&[0x81, 0x01]);
    let arr = r.read_array().unwrap();
    assert!(matches!(
        arr.finish(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));

    // MapReader ordering, duplicate, key-without-value, and unfinished errors.
    let mut r = Reader::new(&[0xa2, 0x61, 0x62, 0x01, 0x61, 0x61, 0x02]);
    let mut mr = r.read_map().unwrap();
    assert_eq!(mr.len(), 2);
    assert!(!mr.is_empty());
    assert_eq!(mr.remaining(), 2);
    assert!(matches!(
        mr.value_reader(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));
    assert_eq!(mr.next_key_str(), Ok(Some("b")));
    assert!(matches!(
        mr.next_key_str(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));
    assert_eq!(mr.value_reader().unwrap().read_u64(), Ok(1));
    assert!(matches!(
        mr.next_key_str(),
        Err(CodecError::MapKeysNotSorted { offset: 4 })
    ));
    assert!(matches!(
        mr.finish(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));

    let mut r = Reader::new(&[0xa1, 0x61, 0x61, 0x01]);
    let mut mr = r.read_map().unwrap();
    assert_eq!(mr.next_key_str(), Ok(Some("a")));
    assert!(matches!(
        mr.finish(),
        Err(CodecError::ContainerLengthMismatch { .. })
    ));

    let mut r = Reader::new(&[0xa1, 0x61, 0x61, 0x01]);
    let mut mr = r.read_map().unwrap();
    let (k, vr) = mr.next_entry().unwrap().unwrap();
    assert_eq!(k, "a");
    assert_eq!(vr.read_u64(), Ok(1));
    assert!(matches!(mr.next_entry(), Ok(None)));
    mr.finish().unwrap();
    r.finish().unwrap();

    // raw skip on malformed nested map, nested empty containers, and MAX_DEPTH = 512.
    let mut r = Reader::new(&[0x82, 0x80, 0xa0]);
    r.skip_item().unwrap();
    r.finish().unwrap();

    let mut r = Reader::new(&[0xa2, 0x61, 0x61, 0x01, 0x61, 0x61, 0x02]);
    assert!(matches!(
        r.skip_item(),
        Err(CodecError::DuplicateMapKey { offset: 4 })
    ));

    let mut arr_ok = vec![0x81; MAX_DEPTH];
    arr_ok.push(0x01);
    let mut r = Reader::new(&arr_ok);
    assert_eq!(r.read_raw_item(), Ok(arr_ok.as_slice()));
    r.finish().unwrap();

    let mut arr_too_deep = vec![0x81; MAX_DEPTH + 1];
    arr_too_deep.push(0x01);
    let mut r = Reader::new(&arr_too_deep);
    assert_eq!(
        r.skip_item(),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );

    let mut nested_at_limit = Reader::with_depth(&[0x80], MAX_DEPTH);
    assert!(matches!(
        nested_at_limit.read_array(),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    ));
    let mut nested_map_at_limit = Reader::with_depth(&[0xa0], MAX_DEPTH);
    assert!(matches!(
        nested_map_at_limit.read_map(),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    ));
}

#[test]
fn writer_covers_all_methods_rollbacks_and_depth_limits() {
    let mut buf = Vec::new();
    let w = Writer::new(&mut buf);
    assert!(matches!(
        w.finish(),
        Err(CodecError::ContainerLengthMismatch {
            expected: 1,
            actual: 0
        })
    ));

    let mut buf = Vec::new();
    let mut w = Writer::new(&mut buf);
    w.write_array(11, |a| {
        assert_eq!(a.len(), 11);
        assert!(!a.is_empty());
        assert_eq!(a.remaining(), 11);
        a.write_null()?;
        a.write_bool(true)?;
        a.write_u64(5)?;
        a.write_i64(-5)?;
        a.write_i128(INT_MIN)?;
        a.write_f64(1.0)?;
        a.write_bytes(&[1, 2])?;
        a.write_str("hi")?;
        a.write_value(&Value::from(9))?;
        a.write_raw_item(&[0xf5])?;
        a.write_array(1, |inner| {
            inner.write_map(0, |m| {
                assert!(m.is_empty());
                assert_eq!(m.len(), 0);
                assert_eq!(m.remaining(), 0);
                Ok(())
            })
        })
    })
    .unwrap();
    assert!(matches!(
        w.write_null(),
        Err(CodecError::ContainerLengthMismatch {
            expected: 1,
            actual: 2
        })
    ));
    w.finish().unwrap();
    let decoded = decode(&buf).unwrap();
    assert_eq!(decoded.as_array().map(<[Value]>::len), Some(11));

    // Rollback on write_array under-write, over-write, empty item closure, and Err.
    let mut buf = vec![0xaa];
    let mut w = Writer::new(&mut buf);
    assert!(matches!(
        w.write_array(2, |a| a.write_null()),
        Err(CodecError::ContainerLengthMismatch {
            expected: 2,
            actual: 1
        })
    ));
    assert_eq!(buf, [0xaa]);

    let mut w = Writer::new(&mut buf);
    assert!(matches!(
        w.write_array(1, |a| {
            a.write_null()?;
            a.write_null()
        }),
        Err(CodecError::ContainerLengthMismatch {
            expected: 1,
            actual: 2
        })
    ));
    assert_eq!(buf, [0xaa]);

    let mut w = Writer::new(&mut buf);
    assert!(matches!(
        w.write_array(1, |a| a.write_item(|_| Ok(()))),
        Err(CodecError::ContainerLengthMismatch {
            expected: 1,
            actual: 0
        })
    ));
    assert_eq!(buf, [0xaa]);

    let mut w = Writer::new(&mut buf);
    assert!(matches!(
        w.write_array(1, |a| a.write_i128(INT_MAX + 1)),
        Err(CodecError::IntegerOutOfRange { .. })
    ));
    assert_eq!(buf, [0xaa]);

    // Rollback on MapWriter duplicate, unsorted, under-write, over-write, empty value, Err.
    let mut w = Writer::new(&mut buf);
    assert!(matches!(
        w.write_map(2, |m| {
            m.write_entry("a", |vw| vw.write_u64(1))?;
            m.write_entry("a", |vw| vw.write_u64(2))
        }),
        Err(CodecError::DuplicateMapKey { .. })
    ));
    assert_eq!(buf, [0xaa]);

    let mut w = Writer::new(&mut buf);
    assert!(matches!(
        w.write_map(2, |m| {
            m.write_entry("b", |vw| vw.write_u64(1))?;
            m.write_entry("a", |vw| vw.write_u64(2))
        }),
        Err(CodecError::MapKeysNotSorted { .. })
    ));
    assert_eq!(buf, [0xaa]);

    let mut w = Writer::new(&mut buf);
    assert!(matches!(
        w.write_map(2, |m| m.write_entry("a", |vw| vw.write_u64(1))),
        Err(CodecError::ContainerLengthMismatch {
            expected: 2,
            actual: 1
        })
    ));
    assert_eq!(buf, [0xaa]);

    let mut w = Writer::new(&mut buf);
    assert!(matches!(
        w.write_map(1, |m| {
            m.write_entry("a", |vw| vw.write_u64(1))?;
            m.write_entry("b", |vw| vw.write_u64(2))
        }),
        Err(CodecError::ContainerLengthMismatch {
            expected: 1,
            actual: 2
        })
    ));
    assert_eq!(buf, [0xaa]);

    let mut w = Writer::new(&mut buf);
    assert!(matches!(
        w.write_map(1, |m| m.write_entry("a", |_| Ok(()))),
        Err(CodecError::ContainerLengthMismatch {
            expected: 1,
            actual: 0
        })
    ));
    assert_eq!(buf, [0xaa]);

    let mut w = Writer::new(&mut buf);
    assert!(matches!(
        w.write_map(1, |m| m.write_entry("a", |vw| vw.write_i128(INT_MIN - 1))),
        Err(CodecError::IntegerOutOfRange { .. })
    ));
    assert_eq!(buf, [0xaa]);

    // MAX_DEPTH enforcement inside write_array, write_map, write_value, write_raw_item.
    fn build_nested_arr(w: &mut Writer<'_>, depth: usize) -> Result<(), CodecError> {
        if depth == 0 {
            w.write_u64(1)
        } else {
            w.write_array(1, |a| {
                a.write_item(|child| build_nested_arr(child, depth - 1))
            })
        }
    }
    let mut out = Vec::new();
    build_nested_arr(&mut Writer::new(&mut out), 2).unwrap();
    out.clear();
    assert_eq!(
        build_nested_arr(&mut Writer::new(&mut out), MAX_DEPTH + 1),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );
    assert!(out.is_empty());

    fn build_nested_map(w: &mut Writer<'_>, depth: usize) -> Result<(), CodecError> {
        if depth == 0 {
            w.write_u64(1)
        } else {
            w.write_map(1, |m| {
                m.write_entry("a", |child| build_nested_map(child, depth - 1))
            })
        }
    }
    build_nested_map(&mut Writer::new(&mut out), 2).unwrap();
    out.clear();
    assert_eq!(
        build_nested_map(&mut Writer::new(&mut out), MAX_DEPTH + 1),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );
    assert!(out.is_empty());

    let mut w = Writer::new(&mut out);
    assert_eq!(
        w.write_array(1, |a| a.write_raw_item(&vec![0x81; MAX_DEPTH - 1])),
        Err(CodecError::Truncated {
            wanted: 1,
            left: 0,
            offset: MAX_DEPTH - 1
        })
    );
    assert!(out.is_empty());

    let mut raw_depth = vec![0x81; MAX_DEPTH];
    raw_depth.push(0x01);
    let mut w = Writer::new(&mut out);
    assert_eq!(
        w.write_array(1, |a| a.write_raw_item(&raw_depth)),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );
    assert!(out.is_empty());

    // ArrayWriter::write_map direct convenience call.
    let mut w = Writer::new(&mut out);
    w.write_array(1, |a| {
        a.write_map(1, |m| m.write_entry("k", |vw| vw.write_bool(false)))
    })
    .unwrap();
    w.finish().unwrap();
    assert_eq!(out, [0x81, 0xa1, 0x61, 0x6b, 0xf4]);
}
