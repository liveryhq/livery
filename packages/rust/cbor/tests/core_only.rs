use livery_cbor::{
    CodecError, ConstWriter, Reader, Token, WalkReader, Writer, canonical_key_cmp, head_len,
    is_canonical_key_order,
};

const _: () = {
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
    .finish()
    .1;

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
        w.finish().unwrap()
    };

    let mut r = Reader::new(&buf[..written]);
    let mut mr = r.read_map().unwrap();
    assert!(mr.bounded_capacity() <= 4);
    let (k0, v0) = mr.next_entry().unwrap().unwrap();
    assert_eq!(k0, "fp");
    assert_eq!(v0.read_byte_array::<32>(), Ok(&digest));
    let (k1, v1) = mr.next_entry().unwrap().unwrap();
    assert_eq!(k1, "ok");
    assert_eq!(v1.read_i128(), Ok(1));
    let (k2, v2) = mr.next_entry().unwrap().unwrap();
    assert_eq!(k2, "flag");
    assert_eq!(v2.read_bool(), Ok(true));
    let (k3, v3) = mr.next_entry().unwrap().unwrap();
    assert_eq!(k3, "name");
    assert_eq!(v3.read_str(), Ok("core"));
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
    assert_eq!(walker.next_token(), Ok(Some(Token::Int(1))));
    assert_eq!(walker.next_token(), Ok(Some(Token::MapKey("flag"))));
    assert_eq!(walker.next_token(), Ok(Some(Token::Bool(true))));
    assert_eq!(walker.next_token(), Ok(Some(Token::MapKey("name"))));
    assert_eq!(walker.next_token(), Ok(Some(Token::Text("core"))));
    assert_eq!(walker.next_token(), Ok(None));
    assert_eq!(walker.depth(), 0);
    assert_eq!(walker.offset(), written);
    assert!(walker.remaining_bytes().is_empty());

    let mut tiny = [0xaa_u8; 2];
    let mut w = Writer::new_slice(&mut tiny);
    assert!(matches!(
        w.write_map(1, |m| m.write_str("key", "value")),
        Err(CodecError::BufferTooSmall { .. })
    ));
    assert_eq!(w.bytes_written(), 0);

    assert_eq!(canonical_key_cmp(b"z", b"aa"), core::cmp::Ordering::Less);

    let mut cr = Reader::new(&CONST_FRAME);
    let mut cm = cr.read_map().unwrap();
    let (ck0, cv0) = cm.next_entry().unwrap().unwrap();
    assert_eq!(ck0, "z");
    assert_eq!(cv0.read_u64(), Ok(42));
    let (ck1, cv1) = cm.next_entry().unwrap().unwrap();
    assert_eq!(ck1, "aa");
    assert_eq!(cv1.read_i64(), Ok(-1));
    let (ck2, cv2) = cm.next_entry().unwrap().unwrap();
    assert_eq!(ck2, "bb");
    let mut ca = cv2.read_array().unwrap();
    assert_eq!(ca.item().unwrap().read_null(), Ok(()));
    assert_eq!(ca.item().unwrap().read_bool(), Ok(true));
    assert_eq!(
        ca.item().unwrap().read_f64().unwrap().to_bits(),
        (-0.0_f64).to_bits()
    );
    assert_eq!(ca.item().unwrap().read_bytes(), Ok(&[0xde, 0xad][..]));
    ca.finish().unwrap();
    let (ck3, cv3) = cm.next_entry().unwrap().unwrap();
    assert_eq!(ck3, "cc");
    assert_eq!(cv3.read_str(), Ok("ok"));
    let (ck4, cv4) = cm.next_entry().unwrap().unwrap();
    assert_eq!(ck4, "dd");
    assert_eq!(cv4.read_i128(), Ok(1_i128 << 63));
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
