use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;

use livery_cbor::{Map, Value, decode, encode};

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
    let cleaned: String = text.chars().filter(|c| !c.is_ascii_whitespace()).collect();
    assert_eq!(cleaned.len() % 2, 0, "odd hex length: {text}");
    (0..cleaned.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&cleaned[i..i + 2], 16).expect("valid hex byte"))
        .collect()
}

fn to_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

fn in_monorepo() -> Option<PathBuf> {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let ws_toml = manifest_dir.join("../../../workshop.toml");
    ws_toml.is_file().then_some(manifest_dir)
}

#[test]
fn golden_vectors_match_spec_exactly() {
    let Some(manifest_dir) = in_monorepo() else {
        // Standalone `.crate` unpack smoke check during `[release] prove`.
        assert_eq!(encode(&Value::from(1)).unwrap(), [0x01]);
        assert_eq!(encode(&Value::Float(-0.0)).unwrap(), [0xf9, 0x80, 0x00]);
        assert!(
            decode(&[0x18, 0x01])
                .unwrap_err()
                .to_string()
                .contains("not the shortest form")
        );
        return;
    };

    let vector_path = manifest_dir.join("../../strongroom/spec/vectors/cbor.json");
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
        let expected_hex: String = obj["hex"]
            .as_str()
            .chars()
            .filter(|c| !c.is_ascii_whitespace())
            .collect();
        let data = parse_hex(&expected_hex);
        assert!(obj.contains_key("diagnostic"), "{id}: missing diagnostic");

        let decoded = decode(&data).unwrap_or_else(|e| panic!("{id}: decode failed: {e}"));
        let round_tripped = encode(&decoded).unwrap_or_else(|e| panic!("{id}: encode failed: {e}"));
        assert_eq!(round_tripped, data, "{id}: round-trip bytes differ");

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
        let reason = obj["reason"].as_str();
        let has_hex = obj.contains_key("hex");
        let has_val = obj.contains_key("value");
        assert_ne!(
            has_hex, has_val,
            "{id}: must have exactly one of hex or value"
        );
        assert!(by_id.insert(id, Vec::new()).is_none(), "duplicate id: {id}");

        let err = if has_hex {
            decode(&parse_hex(obj["hex"].as_str()))
                .expect_err(&format!("{id}: decode unexpectedly succeeded"))
        } else {
            encode(&obj["value"].to_cbor())
                .expect_err(&format!("{id}: encode unexpectedly succeeded"))
        };
        let msg = err.to_string();
        assert!(
            msg.contains(reason),
            "{id}: expected reason {reason:?} in error {msg:?}"
        );
    }
}
