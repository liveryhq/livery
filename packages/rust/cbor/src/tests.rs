#[cfg(feature = "alloc")]
use alloc::collections::BTreeMap;
#[cfg(feature = "alloc")]
use alloc::format;
#[cfg(feature = "alloc")]
use alloc::string::{String, ToString};
#[cfg(feature = "alloc")]
use alloc::vec;
#[cfg(feature = "alloc")]
use alloc::vec::Vec;

#[cfg(feature = "alloc")]
use crate::encode::{finalize_encoded_len, head_len, measure_at_depth};
#[cfg(feature = "alloc")]
use crate::float::{
    CANONICAL_NAN_F64_BITS, f16_bits_to_f64, f32_bits_to_f64, f64_to_f16_exact, f64_to_f32_exact,
};
#[cfg(feature = "alloc")]
use crate::value::deep_nested_array;
#[cfg(feature = "alloc")]
use crate::{
    CborInt, CodecError, ConstWriter, INT_MAX, INT_MIN, ItemKind, MAX_DEPTH, Map, Reader, Token,
    Value, WalkReader, Writer, canonical_key_cmp, canonical_key_cmp_bytes, const_canonical_key_cmp,
    const_canonical_key_cmp_bytes, decode, encode, encode_into, encode_into_slice, encoded_len,
    is_canonical_key_order,
};
#[cfg(not(feature = "alloc"))]
use crate::{
    CborInt, CodecError, ConstWriter, ItemKind, Reader, Token, WalkReader, Writer,
    canonical_key_cmp, canonical_key_cmp_bytes, const_canonical_key_cmp,
    const_canonical_key_cmp_bytes, is_canonical_key_order,
};

#[test]
fn canonical_key_order_is_length_then_utf8_bytes() {
    assert_eq!(canonical_key_cmp("z", "aa"), core::cmp::Ordering::Less);
    assert_eq!(canonical_key_cmp("aa", "z"), core::cmp::Ordering::Greater);
    assert_eq!(canonical_key_cmp("b", "z"), core::cmp::Ordering::Less);
    assert_eq!(canonical_key_cmp("z", "b"), core::cmp::Ordering::Greater);
    assert_eq!(canonical_key_cmp("z", "é"), core::cmp::Ordering::Less);
    assert_eq!(
        canonical_key_cmp("same", "same"),
        core::cmp::Ordering::Equal
    );
    assert!(is_canonical_key_order(&[]));
    assert!(is_canonical_key_order(&["only"]));
    assert!(is_canonical_key_order(&["b", "z", "aa"]));
    assert!(!is_canonical_key_order(&["aa", "z"]));
    assert!(!is_canonical_key_order(&["a", "a"]));

    // Runtime slice comparator matches const bytewise comparator across 64-byte keys.
    let key_a = "a".repeat(64);
    let mut key_b = "a".repeat(63);
    key_b.push('b');
    let key_short = "z".repeat(63);
    for (lhs, rhs) in [
        (key_a.as_str(), key_a.as_str()),
        (key_a.as_str(), key_b.as_str()),
        (key_b.as_str(), key_a.as_str()),
        (key_short.as_str(), key_a.as_str()),
        (key_a.as_str(), key_short.as_str()),
    ] {
        assert_eq!(
            canonical_key_cmp(lhs, rhs),
            const_canonical_key_cmp(lhs, rhs)
        );
        assert_eq!(
            canonical_key_cmp_bytes(lhs.as_bytes(), rhs.as_bytes()),
            const_canonical_key_cmp_bytes(lhs.as_bytes(), rhs.as_bytes())
        );
    }
}

#[test]
fn cbor_int_and_slice_writer_and_walk_reader_pure_core() {
    assert_eq!(CborInt::Uint(0).as_i128(), 0);
    assert_eq!(CborInt::Uint(u64::MAX).as_u64(), Some(u64::MAX));
    assert_eq!(CborInt::Uint(u64::MAX).as_i64(), None);
    assert_eq!(CborInt::Uint(42).as_i64(), Some(42));
    assert_eq!(CborInt::Nint(0).as_i128(), -1);
    assert_eq!(CborInt::Nint(0).as_u64(), None);
    assert_eq!(CborInt::Nint(i64::MAX as u64).as_i64(), Some(i64::MIN));
    assert_eq!(CborInt::Nint(u64::MAX).as_i64(), None);

    let mut empty = [];
    let mut w = Writer::new_slice(&mut empty);
    assert!(matches!(
        w.write_null(),
        Err(CodecError::BufferTooSmall {
            needed: 1,
            capacity: 0
        })
    ));
    let mut one = [0xaa_u8; 1];
    let mut w = Writer::new_slice(&mut one);
    assert!(matches!(
        w.write_bytes(&[1, 2]),
        Err(CodecError::BufferTooSmall { .. })
    ));
    assert_eq!(w.bytes_written(), 0);
    let mut w = Writer::new_slice(&mut one);
    assert!(matches!(
        w.write_str("ab"),
        Err(CodecError::BufferTooSmall { .. })
    ));
    assert_eq!(w.bytes_written(), 0);
    let mut two = [0xaa_u8; 2];
    let mut w = Writer::new_slice(&mut two);
    assert!(matches!(
        w.write_bytes(&[1, 2]),
        Err(CodecError::BufferTooSmall { .. })
    ));
    assert_eq!(w.bytes_written(), 0);
    let mut w = Writer::new_slice(&mut two);
    assert!(matches!(
        w.write_str("ab"),
        Err(CodecError::BufferTooSmall { .. })
    ));
    assert_eq!(w.bytes_written(), 0);
    let mut w = Writer::new_slice(&mut two);
    assert!(matches!(
        w.write_map(1, |m| m.write_str("a", "bc")),
        Err(CodecError::BufferTooSmall { .. })
    ));
    assert_eq!(w.bytes_written(), 0);
    let mut three = [0xaa_u8; 3];
    let mut w = Writer::new_slice(&mut three);
    assert!(matches!(
        w.write_map(1, |m| m.write_str("ab", "c")),
        Err(CodecError::BufferTooSmall { .. })
    ));
    assert_eq!(w.bytes_written(), 0);

    let mut r = Reader::new(&[0x42, 0x01, 0x02]);
    assert!(matches!(
        r.read_byte_array::<4>(),
        Err(CodecError::UnexpectedByteLength {
            expected: 4,
            actual: 2,
            offset: 0
        })
    ));
    assert_eq!(r.offset(), 0);
    assert_eq!(r.read_byte_array::<2>(), Ok(&[0x01, 0x02]));
    r.finish().unwrap();

    let mut walker = WalkReader::<2>::with_capacity_depth(&[0x81, 0x81, 0x80]);
    assert!(matches!(
        walker.next_token(),
        Ok(Some(Token::Array { len: 1, .. }))
    ));
    assert!(matches!(
        walker.next_token(),
        Ok(Some(Token::Array { len: 1, .. }))
    ));
    assert_eq!(
        walker.next_token(),
        Err(CodecError::MaxDepthExceeded { limit: 2 })
    );

    let mut walker_map = WalkReader::<1>::with_capacity_depth(&[0x81, 0xa0]);
    assert!(matches!(
        walker_map.next_token(),
        Ok(Some(Token::Array { len: 1, .. }))
    ));
    assert_eq!(
        walker_map.next_token(),
        Err(CodecError::MaxDepthExceeded { limit: 1 })
    );

    let mut walker_all = WalkReader::new(&[
        0x86, 0xf6, 0xf5, 0x01, 0xf9, 0x3c, 0x00, 0x41, 0x09, 0x61, 0x78,
    ]);
    assert_eq!(walker_all.offset(), 0);
    assert_eq!(walker_all.depth(), 0);
    assert_eq!(walker_all.remaining().len(), 11);
    assert!(matches!(
        walker_all.next_token(),
        Ok(Some(Token::Array { len: 6, .. }))
    ));
    assert_eq!(walker_all.next_token(), Ok(Some(Token::Null)));
    assert_eq!(walker_all.next_token(), Ok(Some(Token::Bool(true))));
    assert_eq!(
        walker_all.next_token(),
        Ok(Some(Token::Int(CborInt::Uint(1))))
    );
    assert_eq!(walker_all.next_token(), Ok(Some(Token::Float(1.0))));
    assert_eq!(walker_all.next_token(), Ok(Some(Token::Bytes(&[0x09]))));
    assert_eq!(walker_all.next_token(), Ok(Some(Token::Text("x"))));
    assert_eq!(walker_all.next_token(), Ok(None));
    assert_eq!(walker_all.next_token(), Ok(None));

    let mut walker_empty_map = WalkReader::new(&[0xa0, 0x00]);
    assert_eq!(
        walker_empty_map.next_token(),
        Err(CodecError::TrailingBytes { offset: 1 })
    );
    assert_eq!(walker_empty_map.next_token(), Ok(None));
    assert_eq!(walker_empty_map.next_token(), Ok(None));

    // WalkReader fuses immediately after duplicate key, unsorted key, trailing bytes,
    // depth overflow, and truncated container headers.
    let mut walker_dup = WalkReader::new(&[0xa2, 0x61, b'a', 0x01, 0x61, b'a', 0x02]);
    assert!(matches!(
        walker_dup.next_token(),
        Ok(Some(Token::Map {
            len: 2,
            bounded_cap: 2
        }))
    ));
    assert_eq!(walker_dup.next_token(), Ok(Some(Token::MapKey("a"))));
    assert_eq!(
        walker_dup.next_token(),
        Err(CodecError::DuplicateMapKey { offset: 4 })
    );
    assert_eq!(walker_dup.next_token(), Ok(None));
    assert_eq!(walker_dup.next(), None);

    let mut walker_unsorted = WalkReader::new(&[0xa2, 0x61, b'b', 0x01, 0x61, b'a', 0x02]);
    assert!(matches!(
        walker_unsorted.next(),
        Some(Ok(Token::Map { len: 2, .. }))
    ));
    assert_eq!(walker_unsorted.next(), Some(Ok(Token::MapKey("b"))));
    assert_eq!(
        walker_unsorted.next(),
        Some(Err(CodecError::MapKeysNotSorted { offset: 4 }))
    );
    assert_eq!(walker_unsorted.next(), None);
    assert_eq!(walker_unsorted.next(), None);

    let mut walker_trailing = WalkReader::new(&[0x01, 0x02]);
    assert_eq!(
        walker_trailing.next(),
        Some(Err(CodecError::TrailingBytes { offset: 1 }))
    );
    assert_eq!(walker_trailing.next(), None);
    assert_eq!(walker_trailing.next_token(), Ok(None));

    let mut walker_empty_arr = WalkReader::new(&[0x80]);
    assert!(matches!(
        walker_empty_arr.next_token(),
        Ok(Some(Token::Array { len: 0, .. }))
    ));
    assert_eq!(walker_empty_arr.next_token(), Ok(None));
}

#[cfg(feature = "alloc")]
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

    let collected: Map = [("aa", 2_i64), ("b", 1_i64), ("b", 3_i64)]
        .into_iter()
        .collect();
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

#[cfg(feature = "alloc")]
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

    // Move extractors (`into_*`, `Map::into_entries`, and `TryFrom<Value>`).
    assert_eq!(Value::Bytes(vec![1, 2]).into_bytes(), Some(vec![1, 2]));
    assert_eq!(Value::Null.into_bytes(), None);
    assert_eq!(
        Value::Text(String::from("ok")).into_text(),
        Some(String::from("ok"))
    );
    assert_eq!(Value::Null.into_text(), None);
    assert_eq!(
        Value::Array(vec![Value::Int(1)]).into_array(),
        Some(vec![Value::Int(1)])
    );
    assert_eq!(Value::Null.into_array(), None);
    let mut m = Map::new();
    m.insert("k", Value::Int(5));
    assert_eq!(
        Value::Map(m.clone()).into_map().unwrap().into_entries(),
        vec![(String::from("k"), Value::Int(5))]
    );
    assert_eq!(Value::Null.into_map(), None);

    assert_eq!(bool::try_from(Value::Bool(true)), Ok(true));
    assert_eq!(bool::try_from(Value::Null), Err(Value::Null));
    assert_eq!(i128::try_from(Value::Int(-5)), Ok(-5));
    assert_eq!(i128::try_from(Value::Null), Err(Value::Null));
    assert_eq!(u64::try_from(Value::Int(9)), Ok(9));
    assert_eq!(u64::try_from(Value::Int(-1)), Err(Value::Int(-1)));
    assert_eq!(i64::try_from(Value::Int(-9)), Ok(-9));
    assert_eq!(i64::try_from(Value::Int(INT_MAX)), Err(Value::Int(INT_MAX)));
    assert_eq!(f64::try_from(Value::Float(1.5)), Ok(1.5));
    assert_eq!(f64::try_from(Value::Null), Err(Value::Null));
    assert_eq!(Vec::<u8>::try_from(Value::Bytes(vec![3])), Ok(vec![3]));
    assert_eq!(Vec::<u8>::try_from(Value::Null), Err(Value::Null));
    assert_eq!(
        String::try_from(Value::Text(String::from("s"))),
        Ok(String::from("s"))
    );
    assert_eq!(String::try_from(Value::Null), Err(Value::Null));
    assert_eq!(
        Vec::<Value>::try_from(Value::Array(vec![Value::Null])),
        Ok(vec![Value::Null])
    );
    assert_eq!(Vec::<Value>::try_from(Value::Null), Err(Value::Null));
    assert_eq!(Map::try_from(Value::Map(m.clone())), Ok(m));
    assert_eq!(Map::try_from(Value::Null), Err(Value::Null));
}

#[cfg(feature = "alloc")]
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

    // Inline equality stack covers empty, length-mismatched, and deep nested maps.
    assert_eq!(Map::new(), Map::new());
    let empty_map_a = Value::Map(Map::new());
    let empty_map_b = Value::Map(Map::new());
    assert_eq!(empty_map_a, empty_map_b);
    let arr_with_empty_a = Value::Array(vec![Value::Array(Vec::new()), Value::Map(Map::new())]);
    let arr_with_empty_b = Value::Array(vec![Value::Array(Vec::new()), Value::Map(Map::new())]);
    let arr_with_len_diff = Value::Array(vec![Value::Array(vec![Value::Null])]);
    let arr_with_map_len_diff = Value::Array(vec![Value::Array(Vec::new()), {
        let mut m = Map::new();
        m.insert("x", Value::Null);
        Value::Map(m)
    }]);
    let arr_with_nested_empty_diff = Value::Array(vec![
        Value::Array(vec![Value::Null]),
        Value::Map(Map::new()),
    ]);
    assert_eq!(arr_with_empty_a, arr_with_empty_b);
    assert_ne!(arr_with_empty_a, arr_with_len_diff);
    assert_ne!(arr_with_empty_a, arr_with_map_len_diff);
    assert_ne!(arr_with_empty_a, arr_with_nested_empty_diff);

    let mut deep_map = Map::new();
    deep_map.insert("a", Value::from(1));
    for _ in 0..32 {
        let mut outer = Map::new();
        outer.insert("a", Value::Map(deep_map));
        deep_map = outer;
    }
    let mut deep_map_len_diff = deep_map.clone();
    deep_map_len_diff.insert("b", Value::Null);
    assert_ne!(deep_map, deep_map_len_diff);
    let mut deep_nested_empty_a = Value::Array(Vec::new());
    let mut deep_nested_empty_b = Value::Array(Vec::new());
    for _ in 0..24 {
        deep_nested_empty_a = Value::Array(vec![deep_nested_empty_a]);
        deep_nested_empty_b = Value::Array(vec![deep_nested_empty_b]);
    }
    assert_eq!(deep_nested_empty_a, deep_nested_empty_b);
    let mut deep_nested_len_diff = Value::Array(vec![Value::Null]);
    for _ in 0..24 {
        deep_nested_len_diff = Value::Array(vec![deep_nested_len_diff]);
    }
    assert_ne!(deep_nested_empty_a, deep_nested_len_diff);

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

#[cfg(feature = "alloc")]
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

#[cfg(feature = "alloc")]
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

#[cfg(feature = "alloc")]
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
        (
            CodecError::LengthOverflow { total: u64::MAX },
            "length_overflow",
            None,
            "18446744073709551615",
        ),
        (
            CodecError::BufferTooSmall {
                needed: 12,
                capacity: 4,
            },
            "buffer_too_small",
            None,
            "12",
        ),
        (
            CodecError::UnexpectedByteLength {
                expected: 32,
                actual: 16,
                offset: 1,
            },
            "unexpected_byte_length",
            Some(1),
            "32",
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

#[cfg(feature = "alloc")]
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
        finalize_encoded_len(u64::MAX),
        Err(CodecError::LengthOverflow { total: u64::MAX })
    );
    assert_eq!(finalize_encoded_len(42), Ok(42));

    assert_eq!(
        measure_at_depth(&Value::Array(Vec::new()), MAX_DEPTH),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );
    assert_eq!(
        measure_at_depth(&Value::Map(Map::new()), MAX_DEPTH),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    );

    let mut deep_map = Value::Null;
    for _ in 0..24 {
        let mut outer = Map::new();
        outer.insert("k", deep_map);
        deep_map = Value::Map(outer);
    }
    let mut deep_buf = vec![0_u8; encoded_len(&deep_map).unwrap()];
    let written = encode_into_slice(&deep_map, &mut deep_buf).unwrap();
    assert_eq!(written, deep_buf.len());
    assert_eq!(decode(&deep_buf).unwrap(), deep_map);
    let mut short_buf = vec![0_u8; written - 1];
    assert_eq!(
        encode_into_slice(&deep_map, &mut short_buf),
        Err(CodecError::BufferTooSmall {
            needed: written,
            capacity: written - 1
        })
    );

    let mut deep_map_spill = Value::Null;
    for _ in 0..17 {
        let mut outer = Map::new();
        outer.insert("a", deep_map_spill);
        deep_map_spill = Value::Map(outer);
    }
    assert_eq!(
        encoded_len(&deep_map_spill),
        encode(&deep_map_spill).map(|b| b.len())
    );

    let mut deep_arr_map_spill = Value::Array(vec![Value::Int(1), Value::Int(2)]);
    for _ in 0..20 {
        let mut m = Map::new();
        m.insert("a", deep_arr_map_spill);
        m.insert("b", Value::from(1));
        deep_arr_map_spill = Value::Map(m);
    }
    let spilled_bytes = encode(&deep_arr_map_spill).unwrap();
    assert_eq!(decode(&spilled_bytes).unwrap(), deep_arr_map_spill);
    let mut r_spill = Reader::new(&spilled_bytes);
    r_spill.skip_item().unwrap();
    r_spill.finish().unwrap();

    // WalkReader struct size stays compact (< 512 bytes under `alloc`) and handles
    // deep-spilled multi-entry maps/arrays and deep MaxDepthExceeded cleanly.
    assert!(size_of::<WalkReader<'_>>() <= 512);
    let walked_spill: Vec<Token<'_>> = WalkReader::new(&spilled_bytes)
        .map(|res| res.expect("deep walk token"))
        .collect();
    assert!(!walked_spill.is_empty());
    let mut limited_deep = WalkReader::<18>::with_capacity_depth(&spilled_bytes);
    let mut saw_limit_err = false;
    for step in limited_deep.by_ref() {
        if step == Err(CodecError::MaxDepthExceeded { limit: 18 }) {
            saw_limit_err = true;
            break;
        }
    }
    assert!(saw_limit_err);
    assert_eq!(limited_deep.next(), None);

    // Truncated nested map after first key in decode / WalkReader / scan_raw_item / Reader.
    let trunc_map_after_key = [0xa2, 0x61, b'a', 0x01];
    assert_eq!(
        decode(&trunc_map_after_key).unwrap_err().code(),
        "truncated"
    );
    assert_eq!(
        WalkReader::new(&trunc_map_after_key)
            .next()
            .unwrap()
            .unwrap_err()
            .code(),
        "truncated"
    );
    assert!(matches!(
        Reader::new(&trunc_map_after_key).read_map(),
        Err(CodecError::Truncated { .. })
    ));
    let trunc_arr_header = [0x83, 0x01, 0x02];
    let mut r_trunc_arr = Reader::new(&trunc_arr_header);
    assert!(matches!(
        r_trunc_arr.read_array(),
        Err(CodecError::Truncated { .. })
    ));
    assert_eq!(r_trunc_arr.offset(), 0);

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

#[cfg(feature = "alloc")]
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
        Value::Bytes(vec![1, 2, 3, 4]),
        Value::Int(123),
        Value::Map(Map::new()),
        Value::Bool(false),
        Value::Array(Vec::new()),
        Value::Map(Map::new()),
    ]))
    .unwrap();
    let mut r = Reader::new(&arr_bytes);
    let mut arr = r.read_array().unwrap();
    assert_eq!(arr.len(), 15);
    assert!(!arr.is_empty());
    assert_eq!(arr.remaining(), 15);
    assert!(arr.bounded_capacity() <= 15);
    arr.read_null().unwrap();
    assert_eq!(arr.read_bool(), Ok(true));
    assert_eq!(arr.read_u64(), Ok(1));
    assert_eq!(arr.read_i64(), Ok(-2));
    assert_eq!(arr.read_i128(), Ok(INT_MAX));
    assert_eq!(arr.read_f64(), Ok(1.5));
    assert_eq!(arr.read_bytes(), Ok(&[7][..]));
    assert_eq!(arr.read_str(), Ok("ok"));
    assert_eq!(arr.read_raw_item(), Ok(&[0x41, 0x08][..]));
    assert_eq!(arr.read_byte_array::<4>(), Ok(&[1, 2, 3, 4]));
    assert_eq!(arr.read_cbor_int(), Ok(CborInt::Uint(123)));
    assert_eq!(arr.read_value(), Ok(Value::Map(Map::new())));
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
    let mut r_bad_val = Reader::new(&[0xf9, 0x7e, 0x01]);
    assert_eq!(
        r_bad_val.read_value(),
        Err(CodecError::NonCanonicalNan { offset: 0 })
    );
    assert_eq!(r_bad_val.offset(), 0);

    let mut nested_map_at_limit = Reader::with_depth(&[0xa0], MAX_DEPTH);
    assert!(matches!(
        nested_map_at_limit.read_map(),
        Err(CodecError::MaxDepthExceeded { limit: MAX_DEPTH })
    ));
}

#[cfg(feature = "alloc")]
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

    // ArrayWriter::write_map direct convenience call and MapWriter typed helpers.
    let mut w = Writer::new(&mut out);
    w.write_array(1, |a| {
        a.write_map(12, |m| {
            m.write_null("a")?;
            m.write_bool("b", true)?;
            m.write_u64("c", 3)?;
            m.write_i64("d", -4)?;
            m.write_i128("e", INT_MIN)?;
            m.write_f64("f", 1.5)?;
            m.write_bytes("g", &[7, 8])?;
            m.write_str("h", "hi")?;
            m.write_value("i", &Value::from(9))?;
            m.write_raw_entry("j", &[0xf5])?;
            m.write_array("k", 1, |inner| inner.write_u64(1))?;
            m.write_map("l", 0, |_| Ok(()))
        })
    })
    .unwrap();
    w.finish().unwrap();
    assert_eq!(
        decode(&out).unwrap().as_array().unwrap()[0]
            .as_map()
            .unwrap()
            .len(),
        12
    );

    // Writer::new_slice with write_value (both ok and BufferTooSmall).
    let mut val_buf = [0_u8; 4];
    let mut ws = Writer::new_slice(&mut val_buf);
    ws.write_value(&Value::from(42)).unwrap();
    assert_eq!(ws.finish_len(), Ok(2));
    assert_eq!(&val_buf[..2], &[0x18, 0x2a]);
    let mut small_val_buf = [0_u8; 1];
    let mut ws = Writer::new_slice(&mut small_val_buf);
    assert_eq!(
        ws.write_value(&Value::from(42)),
        Err(CodecError::BufferTooSmall {
            needed: 2,
            capacity: 1
        })
    );
    assert_eq!(ws.bytes_written(), 0);
}

#[test]
fn const_writer_round_trips_and_refuses_invalid_sequences() {
    let mut cw: ConstWriter<32, 2> = ConstWriter::default();
    assert_eq!(cw.bytes_written(), 0);
    assert!(cw.as_slice().is_empty());

    // Empty finish and key outside map.
    assert_eq!(
        ConstWriter::<8>::new().try_finish(),
        Err(CodecError::ContainerLengthMismatch {
            expected: 1,
            actual: 0
        })
    );
    assert_eq!(
        cw.try_key("a"),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Map,
            found: ItemKind::Text,
            offset: 0
        })
    );

    // Valid nested map + array + empty containers + bool false.
    cw.try_begin_map(3).unwrap();
    assert_eq!(cw.try_null(), Err(CodecError::MapKeyNotText { offset: 1 }));
    cw.try_key("a").unwrap();
    assert_eq!(
        cw.try_key("b"),
        Err(CodecError::UnexpectedKind {
            expected: ItemKind::Map,
            found: ItemKind::Text,
            offset: 3
        })
    );
    cw.try_begin_array(1).unwrap();
    cw.try_bool(false).unwrap();
    assert_eq!(
        cw.try_key("a"),
        Err(CodecError::DuplicateMapKey { offset: 5 })
    );
    cw.try_key("z").unwrap();
    cw.try_begin_array(0).unwrap();
    assert_eq!(
        cw.try_key("b"),
        Err(CodecError::MapKeysNotSorted { offset: 8 })
    );
    cw.try_key("aa").unwrap();
    cw.try_begin_map(0).unwrap();
    assert_eq!(
        cw.try_null(),
        Err(CodecError::ContainerLengthMismatch {
            expected: 1,
            actual: 2
        })
    );
    let expected_len = cw.bytes_written();
    assert_eq!(cw.as_slice().len(), expected_len);
    let (buf, len) = cw.try_finish().unwrap();
    assert_eq!(len, expected_len);
    assert_eq!(
        &buf[..len],
        &[
            0xa3, 0x61, b'a', 0x81, 0xf4, 0x61, b'z', 0x80, 0x62, b'a', b'a', 0xa0
        ]
    );

    // try_finish with open container.
    let mut open = ConstWriter::<8>::new();
    open.try_begin_array(2).unwrap();
    open.try_u64(1).unwrap();
    assert_eq!(
        open.try_finish(),
        Err(CodecError::ContainerLengthMismatch {
            expected: 1,
            actual: 0
        })
    );

    // try_finish_array exact and mismatch.
    let exact = ConstWriter::<1>::new().null().try_finish_array();
    assert_eq!(exact, Ok([0xf6]));
    assert_eq!(
        ConstWriter::<2>::new().null().try_finish_array(),
        Err(CodecError::UnexpectedByteLength {
            expected: 2,
            actual: 1,
            offset: 1
        })
    );
    assert_eq!(
        ConstWriter::<2>::new().try_finish_array(),
        Err(CodecError::ContainerLengthMismatch {
            expected: 1,
            actual: 0
        })
    );

    // Max depth limit (DEPTH < MAX_DEPTH and DEPTH > MAX_DEPTH).
    let mut d = ConstWriter::<8, 1>::new();
    d.try_begin_array(1).unwrap();
    assert_eq!(
        d.try_begin_array(0),
        Err(CodecError::MaxDepthExceeded { limit: 1 })
    );
    let mut big_d = ConstWriter::<8, 600>::new();
    big_d.try_null().unwrap();
    assert_eq!(big_d.try_finish().unwrap().1, 1);

    // BufferTooSmall atomicity across single, two-part, and key writes.
    let mut tiny = ConstWriter::<0>::new();
    assert_eq!(
        tiny.try_null(),
        Err(CodecError::BufferTooSmall {
            needed: 1,
            capacity: 0
        })
    );
    let mut two = ConstWriter::<2>::new();
    assert_eq!(
        two.try_bytes(&[1, 2]),
        Err(CodecError::BufferTooSmall {
            needed: 3,
            capacity: 2
        })
    );
    assert_eq!(two.bytes_written(), 0);
    let mut map_tiny = ConstWriter::<2>::new();
    map_tiny.try_begin_map(1).unwrap();
    assert_eq!(
        map_tiny.try_key("ab"),
        Err(CodecError::BufferTooSmall {
            needed: 4,
            capacity: 2
        })
    );
    assert_eq!(map_tiny.bytes_written(), 1);

    // IntegerOutOfRange through ConstWriter.
    let mut int_cw = ConstWriter::<10>::new();
    assert_eq!(
        int_cw.try_i128(1_i128 << 64),
        Err(CodecError::IntegerOutOfRange {
            value: 1_i128 << 64
        })
    );
    assert_eq!(
        int_cw.try_i128(-(1_i128 << 64) - 1),
        Err(CodecError::IntegerOutOfRange {
            value: -(1_i128 << 64) - 1
        })
    );
    assert_eq!(int_cw.try_i64(-25), Ok(()));
    assert_eq!(&int_cw.try_finish().unwrap().0[..2], &[0x38, 0x18]);

    // Chainable finish_len / finish_array / finish on happy path (covers all builders at runtime).
    assert_eq!(ConstWriter::<4>::new().null().finish_len(), 1);
    assert_eq!(ConstWriter::<1>::new().bool(true).finish_array(), [0xf5]);
    let (chain_buf, chain_len) = ConstWriter::<32>::new()
        .begin_array(5)
        .i64(-1)
        .i128(1_i128 << 63)
        .f64(-0.0)
        .bytes(&[0xde, 0xad])
        .str("ok")
        .finish();
    assert_eq!(chain_len, 20);
    assert_eq!(chain_buf[0], 0x85);
    #[cfg(feature = "alloc")]
    {
        assert_eq!(f64_to_f16_exact(f64::NAN), None);
        assert_eq!(f64_to_f32_exact(f64::NAN), None);
    }
}

#[test]
#[should_panic(expected = "ConstWriter error")]
fn const_writer_chainable_check_panics_on_error() {
    let _ = ConstWriter::<0>::new().null();
}

#[test]
#[should_panic(expected = "ConstWriter error")]
fn const_writer_finish_panics_when_empty() {
    let _ = ConstWriter::<1>::new().finish();
}

#[test]
#[should_panic(expected = "ConstWriter error")]
fn const_writer_finish_array_panics_on_short_fill() {
    let _ = ConstWriter::<2>::new().null().finish_array();
}
