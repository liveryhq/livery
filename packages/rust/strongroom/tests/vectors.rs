//! Public golden vectors and refusal conformance suite against `spec/vectors/*.json`.
//!
//! Crate-internal codecs (`ProllyNode`, `Recipe`, `WriterLease`, `PrunedCut`, `PackIndex`,
//! `MultiPackIndex`) are exercised against their golden vector JSONs inside `src/tests/codecs.rs`.

use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;

use livery_cbor::Value;
use livery_strongroom::internals::*;
use livery_strongroom::*;

fn vectors_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("spec")
        .join("vectors")
}

fn load_json(name: &str) -> serde_json::Value {
    let text = fs::read_to_string(vectors_dir().join(format!("{name}.json"))).unwrap();
    // `escape.json` contains a literal `\ud800` lone surrogate test case for Python's
    // UCS-4 strings; sanitize that single escape when parsing with strict UTF-8
    // `serde_json` and verify the WTF-8 / invalid UTF-8 bytes separately below.
    let sanitized = if name == "escape" {
        text.replace("\\ud800", "__LONE_SURROGATE_SENTINEL__")
    } else {
        text
    };
    serde_json::from_str(&sanitized).unwrap()
}

fn unhex(hex: &str) -> Vec<u8> {
    assert!(hex.len().is_multiple_of(2));
    (0..hex.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
        .collect()
}

fn json_to_cbor(v: &serde_json::Value) -> Value {
    match v {
        serde_json::Value::Null => Value::Null,
        serde_json::Value::Bool(b) => Value::Bool(*b),
        serde_json::Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Value::Int(i128::from(i))
            } else if let Some(u) = n.as_u64() {
                Value::Int(i128::from(u))
            } else {
                Value::Float(n.as_f64().unwrap())
            }
        }
        serde_json::Value::String(s) => Value::Text(s.clone()),
        serde_json::Value::Array(items) => Value::Array(items.iter().map(json_to_cbor).collect()),
        serde_json::Value::Object(obj) => {
            let mut map = livery_cbor::Map::new();
            for (k, val) in obj {
                map.insert(k.clone(), json_to_cbor(val));
            }
            Value::Map(map)
        }
    }
}

#[test]
fn vector_manifest_refusals_and_cases() {
    let doc = load_json("manifest");
    for case in doc["refusals"].as_array().unwrap() {
        let err = Manifest::decode(&unhex(case["hex"].as_str().unwrap())).unwrap_err();
        assert_eq!(
            err.code(),
            case["code"].as_str().unwrap(),
            "manifest refusal {}",
            case["name"]
        );
        assert!(!err.to_string().is_empty());
    }
    for case in doc["cases"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let manifest = Manifest::decode(&raw).unwrap();
        assert_eq!(manifest.encode(), raw);
        assert_eq!(
            manifest.algorithm().as_str(),
            case["algorithm"].as_str().unwrap()
        );
        assert_eq!(manifest.layout(), case["layout"].as_u64().unwrap());
        assert_eq!(
            manifest.store_id(),
            unhex(case["store_id"].as_str().unwrap()).as_slice()
        );
        let expected_eff = case["profile"].as_str().unwrap_or("portable");
        assert_eq!(manifest.effective_profile().as_str(), expected_eff);
    }
}

#[test]
fn vector_policy_refusals_and_cases() {
    let doc = load_json("policy");
    for case in doc["refusals"].as_array().unwrap() {
        let err = NamespaceConfig::decode(&unhex(case["hex"].as_str().unwrap())).unwrap_err();
        assert_eq!(
            err.code(),
            case["code"].as_str().unwrap(),
            "policy refusal {}",
            case["name"]
        );
    }
    for case in doc["cases"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let policy = StoragePolicy::decode(&raw).unwrap();
        assert_eq!(policy.encode(), raw, "policy case {}", case["name"]);
    }
}

#[test]
fn vector_tree_refusals_cases_and_tree_ref() {
    let doc = load_json("tree");
    for case in doc["refusals"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let expected_code = case["code"].as_str().unwrap();
        let err = Tree::decode(&raw, Profile::Permissive).unwrap_err();
        assert_eq!(err.code(), expected_code, "Tree refusal {}", case["name"]);
        let ref_err = TreeRef::new(&raw, Profile::Permissive).unwrap_err();
        assert_eq!(
            ref_err.code(),
            expected_code,
            "TreeRef refusal {}",
            case["name"]
        );
    }
    for case in doc["cases"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let tree = Tree::decode(&raw, Profile::Permissive).unwrap();
        assert_eq!(tree.encode().unwrap(), raw, "tree case {}", case["name"]);
        assert_eq!(tree.len(), case["entry_count"].as_u64().unwrap() as usize);
        assert_eq!(tree.byte_total(), case["byte_total"].as_u64().unwrap());

        let tref = TreeRef::new(&raw, Profile::Permissive).unwrap();
        assert_eq!(tref.len(), tree.len());
        assert_eq!(tref.byte_total(), tree.byte_total());
        for entry in tree.entries() {
            let found = tref.lookup(entry.name()).expect("sequential lookup hit");
            assert_eq!(found.name(), entry.name());
            assert_eq!(found.kind(), entry.kind());
            assert_eq!(found.size(), entry.size());
        }
        assert!(tref.lookup("__absent__").is_none());
    }
}

#[test]
fn vector_prolly_node_ref_refusals_and_cases() {
    let doc = load_json("prolly");
    for case in doc["refusals"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let expected_code = case["code"].as_str().unwrap();
        let ref_err = ProllyNodeRef::new(&raw).unwrap_err();
        assert_eq!(
            ref_err.code(),
            expected_code,
            "ProllyNodeRef refusal {}",
            case["name"]
        );
    }
    for case in doc["cases"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let nref = ProllyNodeRef::new(&raw).unwrap();
        assert_eq!(
            u64::from(nref.map_kind().to_u8()),
            case["map_kind"].as_u64().unwrap(),
            "prolly case {}",
            case["name"]
        );
        assert_eq!(u64::from(nref.level()), case["level"].as_u64().unwrap());
        if nref.level() == 0 {
            for (k, v) in nref.iter_leaf() {
                assert_eq!(nref.lookup_leaf(k), Some(v));
                let _ = livery_cbor::decode(v).unwrap();
            }
            assert!(nref.lookup_leaf(b"\xff\xff\xff").is_none());
        } else {
            for child in nref.iter_children() {
                let hit = nref.lookup_child(child.max_key).expect("child route hit");
                assert_eq!(hit.max_key, child.max_key);
                assert_eq!(hit.child, child.child);
            }
        }
    }
}

#[test]
fn vector_version_and_annotation() {
    let ver_doc = load_json("version");
    for case in ver_doc["refusals"].as_array().unwrap() {
        let err = Version::decode(&unhex(case["hex"].as_str().unwrap())).unwrap_err();
        assert_eq!(
            err.code(),
            case["code"].as_str().unwrap(),
            "version refusal {}",
            case["name"]
        );
    }
    for case in ver_doc["cases"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        assert_eq!(Version::decode(&raw).unwrap().encode().unwrap(), raw);
    }

    let ann_doc = load_json("annotation");
    for case in ann_doc["refusals"].as_array().unwrap() {
        let err = Annotation::decode(&unhex(case["hex"].as_str().unwrap())).unwrap_err();
        assert_eq!(
            err.code(),
            case["code"].as_str().unwrap(),
            "annotation refusal {}",
            case["name"]
        );
    }
    for case in ann_doc["cases"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let ann = Annotation::decode(&raw).unwrap();
        assert_eq!(ann.encode().unwrap(), raw);
        let resolved = resolve_annotation_claims(&ann, case["query"].as_str().unwrap()).unwrap();
        let expected_obj = case["expected"].as_object().unwrap();
        let expected: BTreeMap<String, Value> = expected_obj
            .iter()
            .map(|(k, v)| (k.clone(), json_to_cbor(v)))
            .collect();
        assert_eq!(resolved, expected);
    }
}

fn decode_public_record_by_kind(kind: &str, raw: &[u8]) -> Option<Result<Vec<u8>>> {
    match kind {
        "tombstone" => Some(Ok(Tombstone::decode(raw).ok()?.encode())),
        "listing" => Some(TierListing::decode(raw).map(|v| v.encode())),
        "view_record" => Some(ViewRecord::decode(raw, Algorithm::Sha256).map(|v| v.encode())),
        "view_marker" => Some(ViewMarker::decode(raw).map(|v| v.encode())),
        "lease" | "pruned" => None,
        other => panic!("unknown record vector kind {other}"),
    }
}

fn decode_public_record_err(kind: &str, raw: &[u8]) -> Option<StoreError> {
    match kind {
        "tombstone" => Some(Tombstone::decode(raw).unwrap_err()),
        "listing" => Some(TierListing::decode(raw).unwrap_err()),
        "view_record" => Some(ViewRecord::decode(raw, Algorithm::Sha256).unwrap_err()),
        "view_marker" => Some(ViewMarker::decode(raw).unwrap_err()),
        "lease" | "pruned" => None,
        other => panic!("unknown record vector kind {other}"),
    }
}

#[test]
fn vector_public_records_and_refs() {
    let doc = load_json("records");
    for case in doc["refusals"].as_array().unwrap() {
        let kind = case["kind"].as_str().unwrap();
        let raw = unhex(case["hex"].as_str().unwrap());
        if let Some(err) = decode_public_record_err(kind, &raw) {
            assert_eq!(
                err.code(),
                case["code"].as_str().unwrap(),
                "record refusal {}",
                case["name"]
            );
        }
    }
    for case in doc["cases"].as_array().unwrap() {
        let kind = case["kind"].as_str().unwrap();
        let raw = unhex(case["hex"].as_str().unwrap());
        if let Some(res) = decode_public_record_by_kind(kind, &raw) {
            // An optional key that a reader does not know is not written again.
            let expected = match case.get("reencoded") {
                Some(hex) => unhex(hex.as_str().unwrap()),
                None => raw,
            };
            assert_eq!(res.unwrap(), expected, "record case {}", case["name"]);
        }
    }

    let refs_doc = load_json("refs");
    for refusal in refs_doc["refusals"].as_array().unwrap() {
        let bad_head = unhex(refusal["head_hex"].as_str().unwrap());
        let err = Digest::from_bytes(Algorithm::Sha256, &bad_head).unwrap_err();
        assert_eq!(err.code(), refusal["code"].as_str().unwrap());
    }
    for case in refs_doc["cases"].as_array().unwrap() {
        let ver_b = unhex(case["version_hex"].as_str().unwrap());
        let head_b = unhex(case["head_hex"].as_str().unwrap());
        assert_eq!(
            compute_digest_bytes(&ver_b, Algorithm::Sha256)
                .unwrap()
                .as_slice(),
            head_b.as_slice()
        );
        let ver = Version::decode(&ver_b).unwrap();
        assert_eq!(ver.encode().unwrap(), ver_b);
        let leaf_b = unhex(case["refs_map_leaf_hex"].as_str().unwrap());
        let leaf_d = unhex(case["refs_map_digest_hex"].as_str().unwrap());
        assert_eq!(
            compute_digest_bytes(&leaf_b, Algorithm::Sha256)
                .unwrap()
                .as_slice(),
            leaf_d.as_slice()
        );
        assert_eq!(ver.tree().as_slice(), leaf_d.as_slice());
        let leaf_ref = ProllyNodeRef::new(&leaf_b).unwrap();
        assert_eq!(leaf_ref.map_kind(), MapKind::Refs);
        assert_eq!(leaf_ref.level(), 0);
    }
}

#[test]
fn vector_escape_and_chunkers() {
    let esc_doc = load_json("escape");
    for case in esc_doc["refusals"].as_array().unwrap() {
        let err = unescape_name(case["escaped"].as_str().unwrap()).unwrap_err();
        assert_eq!(
            err.code(),
            case["code"].as_str().unwrap(),
            "escape refusal {}",
            case["name"]
        );
    }
    for case in esc_doc["escape_refusals"].as_array().unwrap() {
        let raw = case["raw"].as_str().unwrap();
        let err = if raw == "__LONE_SURROGATE_SENTINEL__" {
            // CESU-8 / WTF-8 encoding of lone surrogate U+D800: 0xED 0xA0 0x80.
            escape_name_bytes(&[0xED, 0xA0, 0x80], false).unwrap_err()
        } else {
            escape_name(raw, false).unwrap_err()
        };
        assert_eq!(
            err.code(),
            case["code"].as_str().unwrap(),
            "escape encode refusal {}",
            case["name"]
        );
    }
    for case in esc_doc["cases"].as_array().unwrap() {
        let raw = case["raw"].as_str().unwrap();
        let escaped = case["escaped"].as_str().unwrap();
        assert_eq!(escape_name(raw, false).unwrap(), escaped);
        assert_eq!(unescape_name(escaped).unwrap(), raw);
    }
    for case in esc_doc["sibling_cases"].as_array().unwrap() {
        let names: Vec<String> = case["names"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_owned())
            .collect();
        let mapping = escape_siblings(&names).unwrap();
        for (k, v) in case["mapping"].as_object().unwrap() {
            assert_eq!(mapping.get(k).unwrap(), v.as_str().unwrap());
            assert_eq!(unescape_name(v.as_str().unwrap()).unwrap(), k.as_str());
        }
    }

    let chk_doc = load_json("chunkers");
    for case in chk_doc["refusals"].as_array().unwrap() {
        let err = if case["chunker"].as_str().unwrap() == "fixed" {
            fixed_chunks(1, case["chunk_size"].as_u64().unwrap() as usize).unwrap_err()
        } else {
            fastcdc_chunks(
                b"x",
                case["min_size"].as_u64().unwrap() as usize,
                case["avg_size"].as_u64().unwrap() as usize,
                case["max_size"].as_u64().unwrap() as usize,
            )
            .unwrap_err()
        };
        assert_eq!(err.code(), case["code"].as_str().unwrap());
    }
    let size_of = |case: &serde_json::Value, key: &str| case[key].as_u64().unwrap() as usize;
    let mut cut_kinds = [false; 3];
    for case in chk_doc["cases"].as_array().unwrap() {
        let input = chunker_input(case["input"].as_str().unwrap(), size_of(case, "input_len"));
        let ranges = if case["chunker"].as_str().unwrap() == "fixed" {
            fixed_chunks(input.len(), size_of(case, "chunk_size")).unwrap()
        } else {
            let (min_s, avg_s, max_s) = (
                size_of(case, "min_size"),
                size_of(case, "avg_size"),
                size_of(case, "max_size"),
            );
            let direct = fastcdc_chunks(&input, min_s, avg_s, max_s).unwrap();
            let stream_chunks: Vec<Vec<u8>> =
                FastCdcStream::new(input.as_slice(), min_s, avg_s, max_s, 7777)
                    .unwrap()
                    .map(|r| r.unwrap())
                    .collect();
            assert_eq!(stream_chunks.len(), direct.len());
            for (chunk, &(off, sz)) in stream_chunks.iter().zip(direct.iter()) {
                assert_eq!(chunk.as_slice(), &input[off..off + sz]);
            }
            for &(off, sz) in &direct {
                cut_kinds[0] |= off + sz < input.len() && sz < avg_s;
                cut_kinds[1] |= off + sz < input.len() && sz >= avg_s && sz < max_s;
                cut_kinds[2] |= sz == max_s;
            }
            direct
        };
        let sizes: Vec<usize> = ranges.iter().map(|&(_, size)| size).collect();
        let expected: Vec<usize> = case["sizes"]
            .as_array()
            .unwrap()
            .iter()
            .map(|size| size.as_u64().unwrap() as usize)
            .collect();
        assert_eq!(sizes, expected, "{}", case["name"]);
        let mut next = 0;
        for (offset, size) in ranges {
            assert_eq!(offset, next);
            next = offset + size;
        }
        assert_eq!(next, input.len());
    }
    assert_eq!(
        cut_kinds, [true; 3],
        "the vectors have a strict, a loose and a max_size cut"
    );
}

/// Build a chunker vector's input as `spec/chunkers.md` defines it.
fn chunker_input(kind: &str, len: usize) -> Vec<u8> {
    if kind == "zeros" {
        return vec![0; len];
    }
    assert_eq!(kind, "counter");
    let mut input = Vec::with_capacity(len + 32);
    for i in 0u64.. {
        if input.len() >= len {
            break;
        }
        let mut block = b"strongroom-chunker-vector:".to_vec();
        block.extend_from_slice(&i.to_be_bytes());
        input.extend_from_slice(digest_of(&block, Algorithm::Sha256).unwrap().as_bytes());
    }
    input.truncate(len);
    input
}

#[cfg(feature = "zstd")]
#[test]
fn compression_dict_and_window_scaled_delta_roundtrip() {
    clear_compression_caches();
    assert_eq!(
        compress_default_bypass(b"").unwrap(),
        (Encoding::Plain, Vec::new())
    );
    let comp_in = b"strongroom ".repeat(100);
    let (enc, comp_out) = compress_default_bypass(&comp_in).unwrap();
    assert_eq!(enc, Encoding::Zstd);
    assert_eq!(decompress_zstd(&comp_out).unwrap(), comp_in);
    assert_eq!(
        decompress_zstd(b"not-a-zstd-frame").unwrap_err().code(),
        "compression_error"
    );

    let samples: Vec<Vec<u8>> = (0..20)
        .map(|i| {
            let mut v = format!("record-{i}-").into_bytes();
            v.extend_from_slice(&b"payload-value-common-prefix-".repeat(8));
            v
        })
        .collect();
    let dict_bytes = train_dictionary(&samples, 2048).unwrap();
    let dcomp = compress_zstd_dict(&samples[0], &dict_bytes, 3).unwrap();
    assert_eq!(
        decompress_zstd_dict(&dcomp, &dict_bytes).unwrap(),
        samples[0]
    );

    // Exercise both small and > 1 MiB LDM `WindowLog`-scaled `zstd-delta` frames!
    let big_base: Vec<u8> = (0..600_000u32)
        .map(|i| ((i * 73 + 19) & 0xFF) as u8)
        .collect();
    let mut big_target = big_base.clone();
    big_target[300_000..300_016].copy_from_slice(b"MODIFIED_SEGMENT");
    big_target.extend_from_slice(&big_base[..600_000]);
    let delta = compress_zstd_delta(&big_target, &big_base, 3).unwrap();
    assert!(
        delta.len() < 4096,
        "1.2 MiB edited payload must delta-compress tightly against 600 KiB base, got {} bytes",
        delta.len()
    );
    assert_eq!(
        decompress_zstd_delta(&delta, &big_base).unwrap(),
        big_target
    );
    assert_eq!(
        decompress_zstd_delta(b"bad", &big_base).unwrap_err().code(),
        "compression_error"
    );
}

#[cfg(feature = "blake3")]
#[test]
fn blake3_and_bao_outboard_slices() {
    assert_eq!(
        digest_of(b"", Algorithm::Blake3).unwrap().to_hex(),
        "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"
    );
    assert_eq!(
        digest_of(b"abc", Algorithm::Blake3).unwrap().to_hex(),
        "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"
    );

    let big: Vec<u8> = (0..3500usize).map(|i| ((i * 7) & 0xFF) as u8).collect();
    let (root, ob) = build_bao_outboard(&big);
    assert_eq!(root, compute_digest_bytes(&big, Algorithm::Blake3).unwrap());
    assert!(verify_bao_slice(&root, &ob, 0, &big).unwrap());
    assert!(verify_bao_slice(&root, &ob, 1024, &big[1024..2048]).unwrap());
    assert!(verify_bao_slice(&root, &ob, 2048, &big[2048..]).unwrap());
    let mut bad_slice = big[1024..2048].to_vec();
    bad_slice[0] ^= 0xFF;
    assert!(!verify_bao_slice(&root, &ob, 1024, &bad_slice).unwrap());
}
