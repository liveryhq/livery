#![cfg(feature = "std")]

use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Stdio};

use livery_cbor::{INT_MAX, INT_MIN, Map, Value, decode, encode};

struct Rng(u64);

impl Rng {
    fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        z ^ (z >> 31)
    }

    fn pick(&mut self, n: usize) -> usize {
        (self.next_u64() as usize) % n
    }

    fn text(&mut self, max_len: usize) -> String {
        const CHARS: &[char] = &['a', 'b', 'z', 'é', '水', '𐅑', '"', '\\'];
        let len = self.pick(max_len + 1);
        let mut out = String::new();
        for _ in 0..len {
            out.push(CHARS[self.pick(CHARS.len())]);
        }
        out
    }

    fn value(&mut self, depth: usize) -> Value {
        let kinds = if depth >= 4 { 6 } else { 8 };
        match self.pick(kinds) {
            0 => Value::Null,
            1 => Value::Bool((self.next_u64() & 1) == 1),
            2 => {
                let edges = [
                    0_i128, 1, 23, 24, 255, 256, 65_536, INT_MAX, -1, -24, -25, INT_MIN,
                ];
                if self.pick(2) == 0 {
                    Value::Int(edges[self.pick(edges.len())])
                } else {
                    Value::Int(i128::from(self.next_u64()) - (1_i128 << 32))
                }
            }
            3 => {
                let fs = [
                    0.0_f64,
                    -0.0,
                    1.0,
                    -1.0,
                    1.1,
                    65_504.0,
                    65_536.0,
                    5.960_464_477_539_063e-8,
                    f64::INFINITY,
                    f64::NEG_INFINITY,
                    f64::NAN,
                ];
                Value::Float(fs[self.pick(fs.len())])
            }
            4 => {
                let len = self.pick(26);
                Value::Bytes((0..len).map(|_| self.next_u64() as u8).collect())
            }
            5 => Value::Text(self.text(10)),
            6 => Value::Array((0..self.pick(5)).map(|_| self.value(depth + 1)).collect()),
            _ => {
                let mut map = Map::new();
                for _ in 0..self.pick(5) {
                    map.insert(self.text(5), self.value(depth + 1));
                }
                Value::Map(map)
            }
        }
    }
}

fn json_escape(s: &str) -> String {
    let mut out = String::from("\"");
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn to_hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn value_to_ast_json(val: &Value) -> String {
    match val {
        Value::Null => String::from("{\"t\":\"null\"}"),
        Value::Bool(b) => format!("{{\"t\":\"bool\",\"v\":{b}}}"),
        Value::Int(n) => format!("{{\"t\":\"int\",\"v\":{n}}}"),
        Value::Float(f) => format!("{{\"t\":\"float\",\"bits\":\"{:016x}\"}}", f.to_bits()),
        Value::Bytes(bs) => format!("{{\"t\":\"bytes\",\"hex\":\"{}\"}}", to_hex(bs)),
        Value::Text(s) => format!("{{\"t\":\"str\",\"v\":{}}}", json_escape(s)),
        Value::Array(items) => {
            let inner: Vec<String> = items.iter().map(value_to_ast_json).collect();
            format!("{{\"t\":\"array\",\"v\":[{}]}}", inner.join(","))
        }
        Value::Map(map) => {
            let inner: Vec<String> = map
                .iter()
                .map(|(k, v)| format!("[{},{}]", json_escape(k), value_to_ast_json(v)))
                .collect();
            format!("{{\"t\":\"map\",\"v\":[{}]}}", inner.join(","))
        }
    }
}

fn find_workspace_python() -> Option<PathBuf> {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    if !manifest_dir.join("../../../workshop.toml").is_file() {
        return None;
    }
    if let Ok(explicit) = std::env::var("PYO3_PYTHON") {
        let p = PathBuf::from(explicit);
        if p.is_file() {
            return Some(p);
        }
    }
    let ws_root = manifest_dir.join("../../..");
    let unix = ws_root.join(".venv/bin/python");
    let win = ws_root.join(".venv/Scripts/python.exe");
    let chosen = if unix.is_file() { unix } else { win };
    assert!(
        chosen.is_file(),
        "expected workspace Python venv interpreter under {}",
        ws_root.display()
    );
    Some(chosen)
}

#[test]
fn matches_python_reference_codec_on_nested_corpus_and_refusals() {
    let Some(python) = find_workspace_python() else {
        return;
    };

    let mut rng = Rng(0xc0de_cafe_2026_u64);
    let mut entries = Vec::new();
    for _ in 0..260 {
        let val = rng.value(0);
        let bytes = encode(&val).expect("rust encode");
        assert_eq!(decode(&bytes).expect("rust decode"), val);
        entries.push(format!(
            "{{\"ast\":{},\"hex\":\"{}\"}}",
            value_to_ast_json(&val),
            to_hex(&bytes)
        ));
    }

    let refusal_hexes = [
        "1801",
        "190001",
        "1a00000001",
        "1b0000000000000001",
        "3800",
        "5fff",
        "7fff",
        "9fff",
        "bfff",
        "ff",
        "1c",
        "c074323031332d30332d32315432303a30343a30305a",
        "f7",
        "f820",
        "fa3f800000",
        "fb3ff0000000000000",
        "f97e01",
        "fa7fc00000",
        "fb7ff8000000000000",
        "a10102",
        "a262616101617a02",
        "a2616101616102",
        "62c328",
        "63eda080",
        "5bffffffffffffffff",
        "9bffffffffffffffff",
        "bbffffffffffffffff",
        "0101",
        "",
    ];
    for hex in refusal_hexes {
        let bytes: Vec<u8> = (0..hex.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
            .collect();
        assert!(decode(&bytes).is_err(), "rust must refuse {hex}");
    }
    let refusals_json: Vec<String> = refusal_hexes.iter().map(|h| format!("\"{h}\"")).collect();
    let payload = format!(
        "{{\"cases\":[{}],\"refusals\":[{}]}}",
        entries.join(","),
        refusals_json.join(",")
    );

    let script = r#"
import json, math, struct, sys
from livery.strongroom.cbor import CodecError, decode, encode

def from_ast(node):
    t = node["t"]
    if t == "null":
        return None
    if t == "bool":
        return node["v"]
    if t == "int":
        return int(node["v"])
    if t == "float":
        return struct.unpack(">d", bytes.fromhex(node["bits"]))[0]
    if t == "bytes":
        return bytes.fromhex(node["hex"])
    if t == "str":
        return node["v"]
    if t == "array":
        return [from_ast(x) for x in node["v"]]
    if t == "map":
        return {k: from_ast(v) for k, v in node["v"]}
    raise AssertionError(f"unknown kind {t}")

def assert_same(a, b):
    assert type(a) is type(b), (type(a), type(b), a, b)
    if isinstance(a, float):
        if math.isnan(a):
            assert math.isnan(b)
        else:
            assert a == b
            assert math.copysign(1.0, a) == math.copysign(1.0, b)
    elif isinstance(a, list):
        assert len(a) == len(b)
        for x, y in zip(a, b, strict=True):
            assert_same(x, y)
    elif isinstance(a, dict):
        assert list(a.keys()) == list(b.keys())
        for k in a:
            assert_same(a[k], b[k])
    else:
        assert a == b

data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
for idx, item in enumerate(data["cases"]):
    val = from_ast(item["ast"])
    expected = bytes.fromhex(item["hex"])
    got = encode(val)
    assert got == expected, (idx, got.hex(), expected.hex())
    assert_same(decode(expected), val)

for h in data["refusals"]:
    try:
        decode(bytes.fromhex(h))
    except CodecError:
        continue
    raise AssertionError(f"python accepted refusal hex: {h}")
"#;

    let mut child = Command::new(&python)
        .env("PYTHONUTF8", "1")
        .args(["-c", script])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn workspace python");
    child
        .stdin
        .take()
        .expect("stdin")
        .write_all(payload.as_bytes())
        .expect("write payload");
    let output = child.wait_with_output().expect("wait python");
    assert!(
        output.status.success(),
        "differential check failed:\nstdout: {}\nstderr: {}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
}
