#![cfg(feature = "std")]

use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;

use livery_cbor::{
    ConstWriter, ItemKind, Map, Reader, Token, Value, WalkReader, Writer, decode, encode,
    encode_into_slice, encoded_len,
};

#[derive(Clone, Debug)]
enum Json {
    Null,
    Bool(bool),
    Int(i128),
    Float(f64),
    Str(String),
    Arr(Vec<Json>),
    Obj(BTreeMap<String, Json>),
}

impl Json {
    fn as_obj(&self) -> &BTreeMap<String, Json> {
        match self {
            Self::Obj(map) => map,
            other => panic!("expected JSON object, got {other:?}"),
        }
    }

    fn as_arr(&self) -> &[Json] {
        match self {
            Self::Arr(items) => items,
            other => panic!("expected JSON array, got {other:?}"),
        }
    }

    fn as_str(&self) -> &str {
        match self {
            Self::Str(text) => text,
            other => panic!("expected JSON string, got {other:?}"),
        }
    }

    fn to_cbor(&self) -> Value {
        match self {
            Self::Null => Value::Null,
            Self::Bool(b) => Value::Bool(*b),
            Self::Int(n) => Value::Int(*n),
            Self::Float(f) => Value::Float(*f),
            Self::Str(s) => Value::Text(s.clone()),
            Self::Arr(items) => Value::Array(items.iter().map(Json::to_cbor).collect()),
            Self::Obj(entries) => {
                let mut map = Map::new();
                for (k, v) in entries {
                    map.insert(k.clone(), v.to_cbor());
                }
                Value::Map(map)
            }
        }
    }
}

struct JsonParser<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> JsonParser<'a> {
    fn new(input: &'a str) -> Self {
        Self {
            bytes: input.as_bytes(),
            pos: 0,
        }
    }

    fn skip_ws(&mut self) {
        while let Some(&b) = self.bytes.get(self.pos) {
            if matches!(b, b' ' | b'\n' | b'\r' | b'\t') {
                self.pos += 1;
            } else {
                break;
            }
        }
    }

    fn expect(&mut self, expected: u8) {
        self.skip_ws();
        let actual = self.bytes.get(self.pos).copied();
        assert_eq!(actual, Some(expected), "at offset {}", self.pos);
        self.pos += 1;
    }

    fn parse_value(&mut self) -> Json {
        self.skip_ws();
        match self.bytes.get(self.pos).copied().expect("unexpected EOF") {
            b'{' => self.parse_obj(),
            b'[' => self.parse_arr(),
            b'"' => Json::Str(self.parse_str()),
            b't' => {
                assert_eq!(&self.bytes[self.pos..self.pos + 4], b"true");
                self.pos += 4;
                Json::Bool(true)
            }
            b'f' => {
                assert_eq!(&self.bytes[self.pos..self.pos + 5], b"false");
                self.pos += 5;
                Json::Bool(false)
            }
            b'n' => {
                assert_eq!(&self.bytes[self.pos..self.pos + 4], b"null");
                self.pos += 4;
                Json::Null
            }
            b'-' | b'0'..=b'9' => self.parse_number(),
            other => panic!("unexpected byte {other:#x} at offset {}", self.pos),
        }
    }

    fn parse_obj(&mut self) -> Json {
        self.expect(b'{');
        let mut map = BTreeMap::new();
        self.skip_ws();
        if self.bytes.get(self.pos) == Some(&b'}') {
            self.pos += 1;
            return Json::Obj(map);
        }
        loop {
            self.skip_ws();
            let key = self.parse_str();
            self.expect(b':');
            let value = self.parse_value();
            map.insert(key, value);
            self.skip_ws();
            match self.bytes.get(self.pos).copied() {
                Some(b',') => self.pos += 1,
                Some(b'}') => {
                    self.pos += 1;
                    return Json::Obj(map);
                }
                other => panic!("expected ',' or '}}', got {other:?}"),
            }
        }
    }

    fn parse_arr(&mut self) -> Json {
        self.expect(b'[');
        let mut items = Vec::new();
        self.skip_ws();
        if self.bytes.get(self.pos) == Some(&b']') {
            self.pos += 1;
            return Json::Arr(items);
        }
        loop {
            items.push(self.parse_value());
            self.skip_ws();
            match self.bytes.get(self.pos).copied() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    return Json::Arr(items);
                }
                other => panic!("expected ',' or ']', got {other:?}"),
            }
        }
    }

    fn parse_str(&mut self) -> String {
        self.expect(b'"');
        let mut out = String::new();
        loop {
            let b = self.bytes[self.pos];
            self.pos += 1;
            match b {
                b'"' => return out,
                b'\\' => {
                    let esc = self.bytes[self.pos];
                    self.pos += 1;
                    match esc {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{0008}'),
                        b'f' => out.push('\u{000c}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let hex = core::str::from_utf8(&self.bytes[self.pos..self.pos + 4])
                                .expect("valid unicode escape");
                            self.pos += 4;
                            let code = u16::from_str_radix(hex, 16).expect("hex digits");
                            let ch = char::from_u32(u32::from(code)).expect("scalar value");
                            out.push(ch);
                        }
                        other => panic!("unknown escape \\{}", other as char),
                    }
                }
                _ if b < 0x80 => out.push(b as char),
                _ => {
                    let start = self.pos - 1;
                    let width = match b {
                        0xc0..=0xdf => 2,
                        0xe0..=0xef => 3,
                        _ => 4,
                    };
                    self.pos = start + width;
                    let s = core::str::from_utf8(&self.bytes[start..self.pos]).expect("UTF-8");
                    out.push_str(s);
                }
            }
        }
    }

    fn parse_number(&mut self) -> Json {
        let start = self.pos;
        let mut is_float = false;
        while let Some(&b) = self.bytes.get(self.pos) {
            match b {
                b'.' | b'e' | b'E' => {
                    is_float = true;
                    self.pos += 1;
                }
                b'-' | b'+' | b'0'..=b'9' => self.pos += 1,
                _ => break,
            }
        }
        let token = core::str::from_utf8(&self.bytes[start..self.pos]).expect("ASCII number");
        if is_float {
            Json::Float(token.parse::<f64>().expect("valid f64"))
        } else {
            Json::Int(token.parse::<i128>().expect("valid i128"))
        }
    }
}

fn parse_hex(text: &str) -> Vec<u8> {
    assert!(
        !text.bytes().any(|b| b.is_ascii_whitespace()),
        "hex literal must not contain whitespace: {text}"
    );
    assert_eq!(text.len() % 2, 0, "odd hex length: {text}");
    (0..text.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&text[i..i + 2], 16).expect("valid hex byte"))
        .collect()
}

fn to_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn read_value_via_reader(reader: &mut Reader<'_>) -> Value {
    match reader.peek_kind().expect("peek_kind failed") {
        ItemKind::Null => {
            reader.read_null().expect("read_null failed");
            Value::Null
        }
        ItemKind::Bool => Value::Bool(reader.read_bool().expect("read_bool failed")),
        ItemKind::Int => Value::Int(reader.read_i128().expect("read_i128 failed")),
        ItemKind::Float => Value::Float(reader.read_f64().expect("read_f64 failed")),
        ItemKind::Bytes => Value::Bytes(reader.read_bytes().expect("read_bytes failed").to_vec()),
        ItemKind::Text => Value::Text(reader.read_str().expect("read_str failed").to_owned()),
        ItemKind::Array => {
            let mut arr = reader.read_array().expect("read_array failed");
            let mut items = Vec::new();
            while let Some(item_reader) = arr.next_item().expect("next_item failed") {
                items.push(read_value_via_reader(item_reader));
            }
            arr.finish().expect("array finish failed");
            Value::Array(items)
        }
        ItemKind::Map => {
            let mut map_reader = reader.read_map().expect("read_map failed");
            let mut map = Map::new();
            while let Some((key, val_reader)) = map_reader.next_entry().expect("next_entry failed")
            {
                map.insert(key.to_owned(), read_value_via_reader(val_reader));
            }
            map_reader.finish().expect("map finish failed");
            Value::Map(map)
        }
    }
}

fn write_value_via_writer(writer: &mut Writer<'_>, value: &Value) {
    match value {
        Value::Null => writer.write_null().expect("write_null failed"),
        Value::Bool(b) => writer.write_bool(*b).expect("write_bool failed"),
        Value::Int(n) => writer.write_i128(*n).expect("write_i128 failed"),
        Value::Float(f) => writer.write_f64(*f).expect("write_f64 failed"),
        Value::Bytes(b) => writer.write_bytes(b).expect("write_bytes failed"),
        Value::Text(s) => writer.write_str(s).expect("write_str failed"),
        Value::Array(items) => writer
            .write_array(items.len() as u64, |arr| {
                for item in items {
                    arr.write_item(|w| {
                        write_value_via_writer(w, item);
                        Ok(())
                    })?;
                }
                Ok(())
            })
            .expect("write_array failed"),
        Value::Map(map) => writer
            .write_map(map.len() as u64, |m| {
                for (k, v) in map.iter() {
                    m.write_entry(k, |w| {
                        write_value_via_writer(w, v);
                        Ok(())
                    })?;
                }
                Ok(())
            })
            .expect("write_map failed"),
    }
}

enum WalkFrame {
    Array {
        remaining: u64,
        items: Vec<Value>,
    },
    Map {
        remaining: u64,
        map: Map,
        pending_key: Option<String>,
    },
}

fn read_value_via_walker(walker: &mut WalkReader<'_>) -> Value {
    let mut stack: Vec<WalkFrame> = Vec::new();
    loop {
        let token = walker
            .next_token()
            .expect("walker next_token failed")
            .expect("unexpected end of walker stream");
        let value = match token {
            Token::MapKey(k) => {
                match stack.last_mut().expect("MapKey outside map") {
                    WalkFrame::Map { pending_key, .. } => {
                        assert!(pending_key.replace(k.to_owned()).is_none());
                    }
                    WalkFrame::Array { .. } => panic!("MapKey inside array"),
                }
                continue;
            }
            Token::Array { len, bounded_cap } => {
                assert!(bounded_cap <= len as usize);
                if len > 0 {
                    stack.push(WalkFrame::Array {
                        remaining: len,
                        items: Vec::with_capacity(bounded_cap),
                    });
                    continue;
                }
                Value::Array(Vec::new())
            }
            Token::Map { len, bounded_cap } => {
                assert!(bounded_cap <= len as usize);
                if len > 0 {
                    stack.push(WalkFrame::Map {
                        remaining: len,
                        map: Map::with_capacity(bounded_cap),
                        pending_key: None,
                    });
                    continue;
                }
                Value::Map(Map::new())
            }
            Token::Null => Value::Null,
            Token::Bool(b) => Value::Bool(b),
            Token::Int(n) => Value::Int(n.as_i128()),
            Token::Float(f) => Value::Float(f),
            Token::Bytes(b) => Value::Bytes(b.to_vec()),
            Token::Text(s) => Value::Text(s.to_owned()),
        };
        let mut current = value;
        loop {
            let Some(frame) = stack.last_mut() else {
                return current;
            };
            match frame {
                WalkFrame::Array { remaining, items } => {
                    items.push(current);
                    *remaining -= 1;
                    if *remaining > 0 {
                        break;
                    }
                }
                WalkFrame::Map {
                    remaining,
                    map,
                    pending_key,
                } => {
                    let key = pending_key.take().expect("missing pending map key");
                    map.insert(key, current);
                    *remaining -= 1;
                    if *remaining > 0 {
                        break;
                    }
                }
            }
            current = match stack.pop().expect("stack non-empty") {
                WalkFrame::Array { items, .. } => Value::Array(items),
                WalkFrame::Map { map, .. } => Value::Map(map),
            };
        }
    }
}

fn value_depth(root: &Value) -> usize {
    let mut max_depth = 0_usize;
    let mut stack = vec![(root, 0_usize)];
    while let Some((node, depth)) = stack.pop() {
        match node {
            Value::Array(items) => {
                let next = depth + 1;
                max_depth = max_depth.max(next);
                for item in items {
                    stack.push((item, next));
                }
            }
            Value::Map(map) => {
                let next = depth + 1;
                max_depth = max_depth.max(next);
                for (_, v) in map.iter() {
                    stack.push((v, next));
                }
            }
            _ => {}
        }
    }
    max_depth
}

fn write_value_via_const_writer(cw: &mut ConstWriter<2048, 64>, value: &Value) {
    match value {
        Value::Null => cw.try_null().expect("const null"),
        Value::Bool(b) => cw.try_bool(*b).expect("const bool"),
        Value::Int(n) => cw.try_i128(*n).expect("const int"),
        Value::Float(f) => cw.try_f64(*f).expect("const float"),
        Value::Bytes(b) => cw.try_bytes(b).expect("const bytes"),
        Value::Text(s) => cw.try_str(s).expect("const str"),
        Value::Array(items) => {
            cw.try_begin_array(items.len() as u64)
                .expect("const begin_array");
            for item in items {
                write_value_via_const_writer(cw, item);
            }
        }
        Value::Map(map) => {
            cw.try_begin_map(map.len() as u64).expect("const begin_map");
            for (k, v) in map.iter() {
                cw.try_key(k).expect("const key");
                write_value_via_const_writer(cw, v);
            }
        }
    }
}

#[test]
fn golden_vectors_match_spec_exactly() {
    let vector_path = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("spec/vectors/cbor.json");
    assert!(
        vector_path.is_file(),
        "missing golden vectors at {}",
        vector_path.display()
    );
    let raw = fs::read_to_string(&vector_path).expect("read cbor.json");
    let mut parser = JsonParser::new(&raw);
    let root = parser.parse_value();
    parser.skip_ws();
    assert_eq!(parser.pos, parser.bytes.len(), "trailing JSON bytes");

    let doc = root.as_obj();
    let cases = doc["cases"].as_arr();
    let refusals = doc["refusals"].as_arr();
    assert!(!cases.is_empty());
    assert!(!refusals.is_empty());

    let mut by_id = BTreeMap::new();
    for entry in cases {
        let obj = entry.as_obj();
        let id = obj["id"].as_str();
        let expected_hex = obj["hex"].as_str();
        let data = parse_hex(expected_hex);
        assert!(obj.contains_key("diagnostic"), "{id}: missing diagnostic");

        let decoded = decode(&data).unwrap_or_else(|e| panic!("{id}: decode failed: {e}"));
        let measured = encoded_len(&decoded).unwrap_or_else(|e| panic!("{id}: encoded_len: {e}"));
        assert_eq!(measured, data.len(), "{id}: encoded_len mismatch");
        let round_tripped = encode(&decoded).unwrap_or_else(|e| panic!("{id}: encode failed: {e}"));
        assert_eq!(round_tripped, data, "{id}: round-trip bytes differ");

        if value_depth(&decoded) <= 64 && data.len() <= 2048 {
            let mut reader = Reader::new(&data);
            let streamed_val = read_value_via_reader(&mut reader);
            reader
                .finish()
                .unwrap_or_else(|e| panic!("{id}: reader finish failed: {e}"));
            assert_eq!(streamed_val, decoded, "{id}: streamed Reader mismatch");

            let mut streamed_bytes = Vec::with_capacity(data.len());
            let mut writer = Writer::new(&mut streamed_bytes);
            write_value_via_writer(&mut writer, &streamed_val);
            writer
                .finish()
                .unwrap_or_else(|e| panic!("{id}: writer finish failed: {e}"));
            assert_eq!(streamed_bytes, data, "{id}: streamed Writer mismatch");

            let mut cw = ConstWriter::<2048, 64>::new();
            write_value_via_const_writer(&mut cw, &streamed_val);
            let (cbuf, clen) = cw.try_finish().expect("const finish failed");
            assert_eq!(&cbuf[..clen], data.as_slice(), "{id}: ConstWriter mismatch");
        }

        let mut raw_reader = Reader::new(&data);
        let raw_item = raw_reader
            .read_raw_item()
            .unwrap_or_else(|e| panic!("{id}: read_raw_item failed: {e}"));
        raw_reader
            .finish()
            .unwrap_or_else(|e| panic!("{id}: raw reader finish failed: {e}"));
        assert_eq!(raw_item, data.as_slice(), "{id}: raw slice mismatch");

        let mut raw_out = Vec::with_capacity(data.len());
        let mut raw_writer = Writer::new(&mut raw_out);
        raw_writer
            .write_raw_item(raw_item)
            .unwrap_or_else(|e| panic!("{id}: write_raw_item failed: {e}"));
        raw_writer
            .finish()
            .unwrap_or_else(|e| panic!("{id}: raw writer finish failed: {e}"));
        assert_eq!(raw_out, data, "{id}: raw round-trip mismatch");

        let mut walker = WalkReader::new(&data);
        let walked_val = read_value_via_walker(&mut walker);
        assert_eq!(
            walker.next_token(),
            Ok(None),
            "{id}: walker expected EOF after top-level item"
        );
        assert_eq!(walked_val, decoded, "{id}: WalkReader mismatch");

        let mut slice_out = vec![0_u8; data.len()];
        let slice_len = encode_into_slice(&decoded, &mut slice_out)
            .unwrap_or_else(|e| panic!("{id}: encode_into_slice failed: {e}"));
        assert_eq!(&slice_out[..slice_len], data.as_slice(), "{id}: slice enc");

        let mut ws_out = vec![0_u8; data.len()];
        let mut ws = Writer::new_slice(&mut ws_out);
        ws.write_raw_item(raw_item)
            .unwrap_or_else(|e| panic!("{id}: slice writer failed: {e}"));
        assert_eq!(
            ws.finish_len(),
            Ok(data.len()),
            "{id}: slice writer len mismatch"
        );
        assert_eq!(ws_out, data, "{id}: slice writer mismatch");

        if let Some(json_val) = obj.get("value") {
            let expected_val = json_val.to_cbor();
            assert_eq!(
                to_hex(&encode(&expected_val).unwrap_or_else(|e| panic!("{id}: {e}"))),
                expected_hex,
                "{id}: encoded hex mismatch"
            );
            assert_eq!(decoded, expected_val, "{id}: decoded value/shape mismatch");
        }
        assert!(by_id.insert(id, data).is_none(), "duplicate case id: {id}");
    }

    assert_eq!(
        decode(&by_id["float-infinity"]),
        Ok(Value::Float(f64::INFINITY))
    );
    assert_eq!(
        decode(&by_id["float-negative-infinity"]),
        Ok(Value::Float(f64::NEG_INFINITY))
    );
    assert_eq!(decode(&by_id["float-nan"]), Ok(Value::Float(f64::NAN)));
    assert_eq!(
        decode(&by_id["bytes-4"]),
        Ok(Value::Bytes(vec![1, 2, 3, 4]))
    );

    for entry in refusals {
        let obj = entry.as_obj();
        let id = obj["id"].as_str();
        assert!(
            !obj.contains_key("reason"),
            "{id}: legacy reason field present"
        );
        let expected_code = obj["code"].as_str();
        let has_hex = obj.contains_key("hex");
        let has_val = obj.contains_key("value");
        assert_ne!(
            has_hex, has_val,
            "{id}: must have exactly one of hex or value"
        );
        assert!(by_id.insert(id, Vec::new()).is_none(), "duplicate id: {id}");

        let err = if has_hex {
            let bad = parse_hex(obj["hex"].as_str());
            let mut r = Reader::new(&bad);
            let r_err = r
                .skip_item()
                .and_then(|()| r.finish())
                .expect_err(&format!("{id}: Reader unexpectedly succeeded"));
            assert_eq!(r_err.code(), expected_code, "{id}: Reader error {r_err:?}");
            assert!(!r_err.to_string().is_empty());
            let mut out = vec![0xaa];
            let mut w = Writer::new(&mut out);
            let w_err = w.write_raw_item(&bad).expect_err(&format!(
                "{id}: Writer::write_raw_item unexpectedly succeeded"
            ));
            assert_eq!(w_err.code(), expected_code, "{id}: Writer error {w_err:?}");
            assert!(!w_err.to_string().is_empty());
            assert_eq!(out, [0xaa], "{id}: Writer modified out on error");
            let mut walker = WalkReader::new(&bad);
            let walk_err = loop {
                match walker.next_token() {
                    Ok(Some(_)) => {}
                    Ok(None) => panic!("{id}: WalkReader unexpectedly succeeded"),
                    Err(e) => break e,
                }
            };
            assert_eq!(
                walk_err.code(),
                expected_code,
                "{id}: WalkReader error {walk_err:?}"
            );
            assert_eq!(
                walker.next_token(),
                Ok(None),
                "{id}: WalkReader must fuse to Ok(None) after error"
            );
            assert_eq!(
                walker.next(),
                None,
                "{id}: WalkReader Iterator must remain fused after error"
            );
            decode(&bad).expect_err(&format!("{id}: decode unexpectedly succeeded"))
        } else {
            let bad_val = obj["value"].to_cbor();
            let l_err = encoded_len(&bad_val)
                .expect_err(&format!("{id}: encoded_len unexpectedly succeeded"));
            assert_eq!(
                l_err.code(),
                expected_code,
                "{id}: encoded_len error {l_err:?}"
            );
            assert!(!l_err.to_string().is_empty());
            let mut out = vec![0xaa];
            let mut w = Writer::new(&mut out);
            let w_err = w
                .write_value(&bad_val)
                .expect_err(&format!("{id}: Writer::write_value unexpectedly succeeded"));
            assert_eq!(w_err.code(), expected_code, "{id}: Writer error {w_err:?}");
            assert!(!w_err.to_string().is_empty());
            assert_eq!(out, [0xaa], "{id}: Writer modified out on error");
            encode(&bad_val).expect_err(&format!("{id}: encode unexpectedly succeeded"))
        };
        assert_eq!(err.code(), expected_code, "{id}: error {err:?}");
        assert!(!err.to_string().is_empty(), "{id}: empty Display message");
    }
}
