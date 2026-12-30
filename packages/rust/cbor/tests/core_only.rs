use livery_cbor::{
    CborInt, CodecError, ConstWriter, Reader, Token, WalkReader, Writer, canonical_key_cmp,
    canonical_key_cmp_bytes, const_canonical_key_cmp, const_canonical_key_cmp_bytes, head_len,
    is_canonical_key_order,
};

const _: () = {
    assert!(matches!(
        const_canonical_key_cmp("z", "aa"),
        core::cmp::Ordering::Less
    ));
    assert!(matches!(
        const_canonical_key_cmp_bytes(b"aa", b"z"),
        core::cmp::Ordering::Greater
    ));
    assert!(is_canonical_key_order(&[]));
    assert!(is_canonical_key_order(&["v"]));
    assert!(is_canonical_key_order(&[
        "fp",
        "env",
        "host",
        "links",
        "paths",
        "stubs",
        "schema",
        "lock_sha",
        "receipts",
        "lock_path",
        "config_path",
    ]));
    assert!(!is_canonical_key_order(&["aa", "z"]));
    assert!(!is_canonical_key_order(&["a", "a"]));
    assert!(head_len(0) == 1);
    assert!(head_len(24) == 2);
    assert!(head_len(256) == 3);
    assert!(head_len(65_536) == 5);
    assert!(head_len(u64::MAX) == 9);
};

const CONST_FRAME_LEN: usize = ConstWriter::<64>::new()
    .begin_map(5)
    .key("z")
    .u64(42)
    .key("aa")
    .i64(-1)
    .key("bb")
    .begin_array(4)
    .null()
    .bool(true)
    .f64(-0.0)
    .bytes(&[0xde, 0xad])
    .key("cc")
    .str("ok")
    .key("dd")
    .i128(1_i128 << 63)
    .finish_len();

const CONST_FRAME: [u8; CONST_FRAME_LEN] = ConstWriter::<CONST_FRAME_LEN>::new()
    .begin_map(5)
    .key("z")
    .u64(42)
    .key("aa")
    .i64(-1)
    .key("bb")
    .begin_array(4)
    .null()
    .bool(true)
    .f64(-0.0)
    .bytes(&[0xde, 0xad])
    .key("cc")
    .str("ok")
    .key("dd")
    .i128(1_i128 << 63)
    .finish_array();

#[test]
fn pure_core_streaming_round_trip_and_bounds() {
    let mut buf = [0_u8; 128];
    let digest = [0x42_u8; 32];
    let written = {
        let mut w = Writer::new_slice(&mut buf);
        w.write_map(4, |m| {
            m.write_bytes("fp", &digest)?;
            m.write_u64("ok", 1)?;
            m.write_bool("flag", true)?;
            m.write_str("name", "core")
        })
        .unwrap();
        w.finish_len().unwrap()
    };

    let mut r = Reader::new(&buf[..written]);
    let mut mr = r.read_map().unwrap();
    assert!(mr.bounded_capacity() <= 4);
    assert_eq!(mr.next_key_str(), Ok(Some("fp")));
    assert_eq!(
        mr.value_reader().unwrap().read_byte_array::<32>(),
        Ok(&digest)
    );
    assert_eq!(mr.next_key_str(), Ok(Some("ok")));
    assert_eq!(
        mr.value_reader().unwrap().read_cbor_int(),
        Ok(CborInt::Uint(1))
    );
    assert_eq!(mr.next_key_str(), Ok(Some("flag")));
    assert_eq!(mr.value_reader().unwrap().read_bool(), Ok(true));
    assert_eq!(mr.next_key_str(), Ok(Some("name")));
    assert_eq!(mr.value_reader().unwrap().read_str(), Ok("core"));
    mr.finish().unwrap();
    assert_eq!(r.offset(), written);
    r.finish().unwrap();

    let mut walker = WalkReader::<8>::with_capacity_depth(&buf[..written]);
    assert!(matches!(
        walker.next_token(),
        Ok(Some(Token::Map { len: 4, .. }))
    ));
    assert_eq!(walker.depth(), 1);
    assert_eq!(walker.next_token(), Ok(Some(Token::MapKey("fp"))));
    assert_eq!(walker.next_token(), Ok(Some(Token::Bytes(&digest))));
    assert_eq!(walker.next_token(), Ok(Some(Token::MapKey("ok"))));
    assert_eq!(walker.next_token(), Ok(Some(Token::Int(CborInt::Uint(1)))));
    assert_eq!(walker.next_token(), Ok(Some(Token::MapKey("flag"))));
    assert_eq!(walker.next_token(), Ok(Some(Token::Bool(true))));
    assert_eq!(walker.next_token(), Ok(Some(Token::MapKey("name"))));
    assert_eq!(walker.next_token(), Ok(Some(Token::Text("core"))));
    assert_eq!(walker.next_token(), Ok(None));
    assert_eq!(walker.depth(), 0);
    assert_eq!(walker.offset(), written);
    assert!(walker.remaining().is_empty());

    let mut tiny = [0xaa_u8; 2];
    let mut w = Writer::new_slice(&mut tiny);
    assert!(matches!(
        w.write_map(1, |m| m.write_str("key", "value")),
        Err(CodecError::BufferTooSmall { .. })
    ));
    assert_eq!(w.bytes_written(), 0);

    assert_eq!(
        canonical_key_cmp("z", "aa"),
        canonical_key_cmp_bytes(b"z", b"aa")
    );

    let mut cr = Reader::new(&CONST_FRAME);
    let mut cm = cr.read_map().unwrap();
    assert_eq!(cm.next_key_str(), Ok(Some("z")));
    assert_eq!(cm.value_reader().unwrap().read_u64(), Ok(42));
    assert_eq!(cm.next_key_str(), Ok(Some("aa")));
    assert_eq!(cm.value_reader().unwrap().read_i64(), Ok(-1));
    assert_eq!(cm.next_key_str(), Ok(Some("bb")));
    let mut ca = cm.value_reader().unwrap().read_array().unwrap();
    assert_eq!(ca.read_null(), Ok(()));
    assert_eq!(ca.read_bool(), Ok(true));
    assert_eq!(ca.read_f64().unwrap().to_bits(), (-0.0_f64).to_bits());
    assert_eq!(ca.read_bytes(), Ok(&[0xde, 0xad][..]));
    ca.finish().unwrap();
    assert_eq!(cm.next_key_str(), Ok(Some("cc")));
    assert_eq!(cm.value_reader().unwrap().read_str(), Ok("ok"));
    assert_eq!(cm.next_key_str(), Ok(Some("dd")));
    assert_eq!(cm.value_reader().unwrap().read_i128(), Ok(1_i128 << 63));
    cm.finish().unwrap();
    cr.finish().unwrap();

    // Deep pure-core WalkReader (> SMALL_DEPTH = 16) spills into inline [WalkFrame; CAP]
    // without requiring an allocator, and fuses on error.
    let mut deep_core = [0x81_u8; 21];
    deep_core[20] = 0x07;
    let mut deep_walker = WalkReader::<24>::with_capacity_depth(&deep_core);
    let mut count = 0_usize;
    for res in deep_walker.by_ref() {
        let _ = res.unwrap();
        count += 1;
    }
    assert_eq!(count, 21);
    assert_eq!(deep_walker.next(), None);
}
