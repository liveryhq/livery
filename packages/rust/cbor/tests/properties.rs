#![cfg(feature = "alloc")]

use livery_cbor::{INT_MAX, INT_MIN, MAX_DEPTH, Map, Value, decode, encode};

struct SplitMix64(u64);

impl SplitMix64 {
    fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        z ^ (z >> 31)
    }

    fn gen_range(&mut self, upper: usize) -> usize {
        (self.next_u64() as usize) % upper
    }

    fn gen_text(&mut self, max_len: usize) -> String {
        const ALPHABET: &[char] = &['a', 'b', 'z', '0', 'é', '水', '𐅑'];
        let count = self.gen_range(max_len + 1);
        let mut s = String::new();
        for _ in 0..count {
            s.push(ALPHABET[self.gen_range(ALPHABET.len())]);
        }
        s
    }

    fn gen_value(&mut self, depth: usize) -> Value {
        let limit = if depth >= 4 { 6 } else { 8 };
        match self.gen_range(limit) {
            0 => Value::Null,
            1 => Value::Bool((self.next_u64() & 1) == 1),
            2 => {
                let choices = [
                    0_i128,
                    1,
                    23,
                    24,
                    255,
                    256,
                    65_535,
                    65_536,
                    (1_i128 << 32) - 1,
                    1_i128 << 32,
                    INT_MAX,
                    -1,
                    -24,
                    -25,
                    -256,
                    -257,
                    -65_536,
                    -65_537,
                    -(1_i128 << 32),
                    -(1_i128 << 32) - 1,
                    INT_MIN,
                ];
                if self.gen_range(2) == 0 {
                    Value::Int(choices[self.gen_range(choices.len())])
                } else {
                    Value::Int(i128::from(self.next_u64()))
                }
            }
            3 => {
                let floats = [
                    0.0_f64,
                    -0.0,
                    1.0,
                    -1.0,
                    1.5,
                    1.1,
                    65_504.0,
                    65_536.0,
                    f64::from(f32::MAX),
                    5.960_464_477_539_063e-8,
                    2.0_f64.powi(-30),
                    f64::INFINITY,
                    f64::NEG_INFINITY,
                    f64::NAN,
                    -f64::NAN,
                    1.0e300,
                ];
                Value::Float(floats[self.gen_range(floats.len())])
            }
            4 => {
                let len = self.gen_range(32);
                let mut bytes = Vec::with_capacity(len);
                for _ in 0..len {
                    bytes.push(self.next_u64() as u8);
                }
                Value::Bytes(bytes)
            }
            5 => Value::Text(self.gen_text(12)),
            6 => {
                let len = self.gen_range(5);
                let mut items = Vec::with_capacity(len);
                for _ in 0..len {
                    items.push(self.gen_value(depth + 1));
                }
                Value::Array(items)
            }
            _ => {
                let len = self.gen_range(5);
                let mut map = Map::new();
                for _ in 0..len {
                    map.insert(self.gen_text(6), self.gen_value(depth + 1));
                }
                Value::Map(map)
            }
        }
    }
}

#[test]
fn random_corpus_bijection_and_prefix_truncation() {
    let mut rng = SplitMix64(0x11be_c802_u64.wrapping_add(0xfeed_face));
    for _ in 0..300 {
        let value = rng.gen_value(0);
        let bytes = encode(&value).expect("encode valid generated value");
        let decoded = decode(&bytes).expect("decode canonical bytes");
        assert_eq!(decoded, value);
        assert_eq!(encode(&decoded).expect("re-encode"), bytes);

        // Every strict prefix must fail as truncated.
        for prefix_len in 0..bytes.len() {
            let err = decode(&bytes[..prefix_len]).expect_err("prefix must fail");
            assert_eq!(err.code(), "truncated", "prefix {prefix_len}: {err}");
            assert!(!err.to_string().is_empty());
        }

        // Appending any trailing byte must fail as trailing bytes.
        let mut with_tail = bytes.clone();
        with_tail.push(0x00);
        let err = decode(&with_tail).expect_err("trailing byte must fail");
        assert_eq!(err.code(), "trailing_bytes");
        assert!(!err.to_string().is_empty());
    }
}

#[test]
fn widened_heads_and_floats_are_refused() {
    let bad_heads = [
        vec![0x18, 0x00],
        vec![0x18, 0x17],
        vec![0x19, 0x00, 0xff],
        vec![0x1a, 0x00, 0x00, 0xff, 0xff],
        vec![0x1b, 0x00, 0x00, 0x00, 0x00, 0xff, 0xff, 0xff, 0xff],
        vec![0x38, 0x17],
        vec![0x58, 0x00],
        vec![0x78, 0x01, 0x61],
        vec![0x98, 0x00],
        vec![0xb8, 0x00],
    ];
    for bytes in bad_heads {
        let err = decode(&bytes).expect_err("widened head must fail");
        assert_eq!(err.code(), "not_shortest_form");
        assert!(!err.to_string().is_empty());
    }

    let bad_floats = [
        vec![0xfa, 0x00, 0x00, 0x00, 0x00],
        vec![0xfa, 0x80, 0x00, 0x00, 0x00],
        vec![0xfa, 0x3c, 0x00, 0x00, 0x00],
        vec![0xfa, 0x7f, 0x80, 0x00, 0x00],
        vec![0xfa, 0xff, 0x80, 0x00, 0x00],
        vec![0xfb, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00],
        vec![0xfb, 0x80, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00],
        vec![0xfb, 0x40, 0xf0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00],
    ];
    for bytes in bad_floats {
        let err = decode(&bytes).expect_err("non-shortest float must fail");
        assert_eq!(err.code(), "float_not_shortest");
        assert!(!err.to_string().is_empty());
    }

    let bad_nans = [
        vec![0xf9, 0x7c, 0x01],
        vec![0xf9, 0x7e, 0x01],
        vec![0xf9, 0xfe, 0x00],
        vec![0xf9, 0xff, 0xff],
        vec![0xfa, 0x7f, 0xc0, 0x00, 0x00],
        vec![0xfa, 0x7f, 0x80, 0x00, 0x01],
        vec![0xfb, 0x7f, 0xf8, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00],
        vec![0xfb, 0xff, 0xf8, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01],
    ];
    for bytes in bad_nans {
        let err = decode(&bytes).expect_err("non-canonical NaN must fail");
        assert_eq!(err.code(), "non_canonical_nan");
        assert!(!err.to_string().is_empty());
    }
}

#[test]
fn map_key_mutations_and_dos_bounds() {
    // Unsorted by length ("aa" before "z") and by bytes ("b" before "a").
    let err = decode(&[0xa2, 0x62, 0x61, 0x61, 0x01, 0x61, 0x7a, 0x02]).unwrap_err();
    assert_eq!(err.code(), "map_keys_not_sorted");
    assert!(!err.to_string().is_empty());
    let err = decode(&[0xa2, 0x61, 0x62, 0x01, 0x61, 0x61, 0x02]).unwrap_err();
    assert_eq!(err.code(), "map_keys_not_sorted");
    assert!(!err.to_string().is_empty());
    // Duplicate key.
    let err = decode(&[0xa2, 0x61, 0x61, 0x01, 0x61, 0x61, 0x02]).unwrap_err();
    assert_eq!(err.code(), "duplicate_map_key");
    assert!(!err.to_string().is_empty());

    // Depth 512 passes, 513 fails for both arrays and maps on encode and decode.
    let mut arr_ok = Value::from(1);
    let mut map_ok = Value::from(1);
    for _ in 0..MAX_DEPTH {
        arr_ok = Value::Array(vec![arr_ok]);
        let mut m = Map::new();
        m.insert("a", map_ok);
        map_ok = Value::Map(m);
    }
    let arr_bytes = encode(&arr_ok).expect("depth 512 array encodes");
    assert_eq!(decode(&arr_bytes).expect("depth 512 array decodes"), arr_ok);
    let map_bytes = encode(&map_ok).expect("depth 512 map encodes");
    assert_eq!(decode(&map_bytes).expect("depth 512 map decodes"), map_ok);

    let arr_too_deep = Value::Array(vec![arr_ok]);
    let err = encode(&arr_too_deep).unwrap_err();
    assert_eq!(err.code(), "max_depth_exceeded");
    assert!(!err.to_string().is_empty());
    let mut map_too_deep = Map::new();
    map_too_deep.insert("a", map_ok);
    let err = encode(&Value::Map(map_too_deep)).unwrap_err();
    assert_eq!(err.code(), "max_depth_exceeded");
    assert!(!err.to_string().is_empty());

    // Truncated 64-bit length prefixes fail immediately in O(1) memory.
    for prefix in [0x5b_u8, 0x7b, 0x9b, 0xbb] {
        let mut input = vec![prefix];
        input.extend_from_slice(&u64::MAX.to_be_bytes());
        let err = decode(&input).expect_err("truncated uint64::MAX must fail");
        assert_eq!(err.code(), "truncated");
        assert!(!err.to_string().is_empty());
    }
}
