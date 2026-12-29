use livery_cbor::{
    CborInt, CodecError, Reader, Token, WalkReader, Writer, canonical_key_cmp,
    canonical_key_cmp_bytes, is_canonical_key_order,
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
};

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
}
