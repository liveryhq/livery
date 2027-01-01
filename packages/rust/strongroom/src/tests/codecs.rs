use std::collections::BTreeMap;
use std::error::Error as _;
use std::fs;
use std::io::{self, Cursor, Read};
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use livery_cbor::{Map, Reader, Value, Writer};
use livery_os::{
    AtomicDir, AtomicFile, Durability, LockFile, LockOptions, open_readonly_shared, read_exact_at,
    replace_atomic,
};

use super::*;
use crate::cbor_util::{
    read_digest32, read_pos_uint, read_text, read_uint, sort_by_canonical_key, validate_cbor,
    write_value_checked,
};

fn cbor(v: &Value) -> Vec<u8> {
    livery_cbor::encode(v).expect("encode deterministic test CBOR")
}

fn cmap(entries: &[(&str, Value)]) -> Value {
    let mut m = Map::new();
    for (k, v) in entries {
        m.insert((*k).to_owned(), v.clone());
    }
    Value::Map(m)
}

fn b32(fill: u8) -> Value {
    Value::Bytes(vec![fill; 32])
}

fn b16(fill: u8) -> Value {
    Value::Bytes(vec![fill; 16])
}

struct FlakyReader {
    chunks: Vec<io::Result<Vec<u8>>>,
    idx: usize,
}

impl FlakyReader {
    fn new(chunks: Vec<io::Result<Vec<u8>>>) -> Self {
        Self { chunks, idx: 0 }
    }
}

impl Read for FlakyReader {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.idx >= self.chunks.len() {
            return Ok(0);
        }
        let step = self.idx;
        self.idx += 1;
        match &self.chunks[step] {
            Ok(data) => {
                let n = data.len().min(buf.len());
                buf[..n].copy_from_slice(&data[..n]);
                Ok(n)
            }
            Err(err) => Err(io::Error::new(err.kind(), err.to_string())),
        }
    }
}

fn make_temp_dir(label: &str) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let dir = std::env::temp_dir().join(format!(
        "strongroom_cov_{label}_{}_{nanos}",
        std::process::id()
    ));
    fs::create_dir_all(&dir).expect("create temp dir");
    dir
}

#[test]
fn error_kinds_codes_display_source_and_os_conversions() {
    let all_kinds = [
        (FormatErrorKind::BadMagic, "bad_magic"),
        (FormatErrorKind::CompressionError, "compression_error"),
        (FormatErrorKind::DirtyView, "dirty_view"),
        (FormatErrorKind::DuplicateEntry, "duplicate_entry"),
        (FormatErrorKind::EmptyCollection, "empty_collection"),
        (FormatErrorKind::EmptyRecipe, "empty_recipe"),
        (FormatErrorKind::ForbiddenChar, "forbidden_char"),
        (FormatErrorKind::InvalidCbor, "invalid_cbor"),
        (FormatErrorKind::InvalidChunkSize, "invalid_chunk_size"),
        (FormatErrorKind::InvalidDigest, "invalid_digest"),
        (FormatErrorKind::InvalidEscape, "invalid_escape"),
        (FormatErrorKind::InvalidFormat, "invalid_format"),
        (FormatErrorKind::InvalidKey, "invalid_key"),
        (FormatErrorKind::InvalidName, "invalid_name"),
        (FormatErrorKind::InvalidPath, "invalid_path"),
        (FormatErrorKind::InvalidPolicy, "invalid_policy"),
        (FormatErrorKind::InvalidUtf8, "invalid_utf8"),
        (FormatErrorKind::MaxDepth, "max_depth"),
        (FormatErrorKind::MergeConflict, "merge_conflict"),
        (FormatErrorKind::MissingAnnotation, "missing_annotation"),
        (FormatErrorKind::MissingNode, "missing_node"),
        (FormatErrorKind::MissingRefTarget, "missing_ref_target"),
        (FormatErrorKind::NameTooLong, "name_too_long"),
        (FormatErrorKind::NotNfc, "not_nfc"),
        (FormatErrorKind::OutOfRange, "out_of_range"),
        (FormatErrorKind::ReservedName, "reserved_name"),
        (FormatErrorKind::SizeMismatch, "size_mismatch"),
        (FormatErrorKind::SymlinkEscape, "symlink_escape"),
        (FormatErrorKind::TooManyEntries, "too_many_entries"),
        (FormatErrorKind::TrailerMismatch, "trailer_mismatch"),
        (FormatErrorKind::TrailingBytes, "trailing_bytes"),
        (FormatErrorKind::Truncated, "truncated"),
        (FormatErrorKind::UnknownAlgorithm, "unknown_algorithm"),
        (FormatErrorKind::UnknownEncoding, "unknown_encoding"),
        (FormatErrorKind::UnknownKind, "unknown_kind"),
        (FormatErrorKind::UnknownProfile, "unknown_profile"),
        (FormatErrorKind::UnresolvedConflict, "unresolved_conflict"),
        (FormatErrorKind::UnsortedEntries, "unsorted_entries"),
        (FormatErrorKind::UnsupportedFlags, "unsupported_flags"),
        (FormatErrorKind::UnsupportedLayout, "unsupported_layout"),
        (FormatErrorKind::ViewExists, "view_exists"),
        (FormatErrorKind::ViewMismatch, "view_mismatch"),
        (FormatErrorKind::ViewMissing, "view_missing"),
        (FormatErrorKind::WrongArity, "wrong_arity"),
    ];
    for (kind, expected) in all_kinds {
        assert_eq!(kind.as_str(), expected);
        assert_eq!(kind.to_string(), expected);
        let err = StoreError::format(kind, "detail");
        assert_eq!(err.code(), expected);
        assert_eq!(err.to_string(), "detail");
        assert!(err.source().is_none());
    }

    let variants: Vec<(StoreError, &str)> = vec![
        (
            StoreError::Store {
                message: "s".into(),
            },
            "store_error",
        ),
        (
            StoreError::Manifest {
                message: "m".into(),
            },
            "manifest_error",
        ),
        (
            StoreError::Integrity {
                message: "i".into(),
            },
            "digest_mismatch",
        ),
        (
            StoreError::MissingObject {
                message: "mo".into(),
            },
            "object_missing",
        ),
        (
            StoreError::ErasedObject {
                message: "eo".into(),
            },
            "object_erased",
        ),
        (
            StoreError::UnknownNamespace {
                namespace: "ns".into(),
            },
            "unknown_namespace",
        ),
        (
            StoreError::RefConflict {
                message: "rc".into(),
            },
            "ref_conflict",
        ),
        (
            StoreError::WriteOnceRefused {
                message: "wo".into(),
            },
            "write_once_refused",
        ),
        (
            StoreError::NotFastForward {
                message: "nff".into(),
            },
            "not_fast_forward",
        ),
        (
            StoreError::LockTimeout {
                path: PathBuf::from("/tmp/l"),
                message: "lt".into(),
            },
            "lock_timeout",
        ),
        (
            StoreError::RefProtected {
                message: "rp".into(),
            },
            "ref_protected",
        ),
        (
            StoreError::Unreachable {
                status: Some(503),
                message: "unr".into(),
            },
            "source_unavailable",
        ),
        (
            StoreError::PolicyDenied {
                status: Some(403),
                message: "pd".into(),
            },
            "policy_denied",
        ),
    ];
    for (err, expected_code) in variants {
        assert_eq!(err.code(), expected_code);
        assert!(!err.to_string().is_empty());
        assert!(!format!("{err:?}").is_empty());
        assert!(err.source().is_none());
    }

    let io_err = StoreError::io("read", "/tmp/demo", io::Error::other("disk"));
    assert_eq!(io_err.code(), "io");
    assert!(io_err.to_string().contains("read failed at /tmp/demo"));
    assert!(io_err.source().is_some());

    // Exercise all 7 From<OsError> arms via real livery_os calls.
    let tmp = make_temp_dir("os_errors");
    let lock_path = tmp.join("test.lock");
    let _held = LockFile::acquire(&lock_path, &LockOptions::default()).unwrap();
    let os_lock = LockFile::acquire(
        &lock_path,
        &LockOptions {
            timeout: Duration::from_millis(1),
            ..LockOptions::default()
        },
    )
    .unwrap_err();
    let se_lock = StoreError::from(os_lock);
    assert_eq!(se_lock.code(), "lock_timeout");

    let os_inv_path = AtomicFile::new(Path::new(""), Durability::Os).unwrap_err();
    assert_eq!(StoreError::from(os_inv_path).code(), "invalid_path");

    let existing_dir = tmp.join("already_there");
    let staged_dir = AtomicDir::new(&existing_dir, Durability::Os).unwrap();
    fs::create_dir_all(&existing_dir).unwrap();
    let os_exists = staged_dir.commit_new().unwrap_err();
    assert_eq!(StoreError::from(os_exists).code(), "view_exists");

    let os_io = open_readonly_shared(tmp.join("missing.bin")).unwrap_err();
    assert_eq!(StoreError::from(os_io).code(), "io");

    let os_pair = replace_atomic(tmp.join("no_src"), tmp.join("no_dst")).unwrap_err();
    assert_eq!(StoreError::from(os_pair).code(), "io");

    let empty_path = tmp.join("empty.bin");
    fs::write(&empty_path, b"").unwrap();
    let empty_file = open_readonly_shared(&empty_path).unwrap();
    let os_short = read_exact_at(&empty_file, 0, &mut [0u8; 4]).unwrap_err();
    assert_eq!(StoreError::from(os_short).code(), "store_error");

    drop(_held);
    let _ = fs::remove_dir_all(&tmp);
}

#[test]
fn cbor_util_all_branches() {
    assert!(validate_cbor(&[0x00], "ok").is_ok());
    assert_eq!(
        validate_cbor(&[0xff], "bad").err().unwrap().code(),
        "invalid_cbor"
    );
    assert_eq!(
        validate_cbor(&[0x00, 0x00], "trailing")
            .err()
            .unwrap()
            .code(),
        "invalid_cbor"
    );

    let mut r_not_bytes = Reader::new(&[0x00]);
    assert_eq!(
        read_digest32(&mut r_not_bytes, "d").unwrap_err().code(),
        "invalid_digest"
    );

    let mut r_trunc_bytes = Reader::new(&[0x58, 0x20, 0x01]);
    assert_eq!(
        read_digest32(&mut r_trunc_bytes, "d").unwrap_err().code(),
        "invalid_cbor"
    );

    let short_b = cbor(&Value::Bytes(vec![1, 2, 3]));
    assert_eq!(
        read_digest32(&mut Reader::new(&short_b), "d")
            .unwrap_err()
            .code(),
        "invalid_digest"
    );

    let ok_b = cbor(&b32(0xAA));
    assert_eq!(
        read_digest32(&mut Reader::new(&ok_b), "d").unwrap(),
        [0xAA; 32]
    );

    let txt = cbor(&Value::Text("hi".into()));
    assert_eq!(
        read_uint(&mut Reader::new(&txt), "u").unwrap_err().code(),
        "invalid_format"
    );

    let neg = cbor(&Value::Int(-1));
    assert_eq!(
        read_uint(&mut Reader::new(&neg), "u").unwrap_err().code(),
        "invalid_format"
    );

    let zero = cbor(&Value::Int(0));
    assert_eq!(read_uint(&mut Reader::new(&zero), "u").unwrap(), 0);
    assert_eq!(
        read_pos_uint(&mut Reader::new(&zero), "pu")
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    let five = cbor(&Value::Int(5));
    assert_eq!(read_pos_uint(&mut Reader::new(&five), "pu").unwrap(), 5);

    assert_eq!(
        read_text(&mut Reader::new(&zero), "t", false)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    let mut r_bad_utf8 = Reader::new(&[0x62, 0xff, 0xff]);
    assert_eq!(
        read_text(&mut r_bad_utf8, "t", true).unwrap_err().code(),
        "invalid_cbor"
    );
    let empty_s = cbor(&Value::Text(String::new()));
    assert_eq!(
        read_text(&mut Reader::new(&empty_s), "t", false)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        read_text(&mut Reader::new(&empty_s), "t", true).unwrap(),
        ""
    );
    assert_eq!(read_text(&mut Reader::new(&txt), "t", false).unwrap(), "hi");

    let mut pairs = [("bb", 1), ("a", 2), ("aa", 3)];
    sort_by_canonical_key(&mut pairs);
    assert_eq!(pairs, [("a", 2), ("aa", 3), ("bb", 1)]);

    let mut out = Vec::new();
    let mut w = Writer::new(&mut out);
    write_value_checked(&mut w, &Value::Int(7), "v").unwrap();
    w.finish().unwrap();

    let mut out_err = Vec::new();
    let mut w_err = Writer::new(&mut out_err);
    assert_eq!(
        write_value_checked(&mut w_err, &Value::Int(i128::MAX), "v")
            .unwrap_err()
            .code(),
        "invalid_cbor"
    );
}

#[test]
fn chunkers_fixed_fastcdc_and_stream_all_branches() {
    assert_eq!(
        fixed_chunks(100, 4095).unwrap_err().code(),
        "invalid_chunk_size"
    );
    assert!(fixed_chunks(0, 4096).unwrap().is_empty());
    assert_eq!(
        fixed_chunks(5000, 4096).unwrap(),
        vec![(0, 4096), (4096, 904)]
    );

    assert_eq!(
        fastcdc_chunks(b"x", 2048, 8192, 16384).unwrap_err().code(),
        "invalid_chunk_size"
    );
    assert_eq!(
        fastcdc_chunks(b"x", 8192, 8192, 16384).unwrap_err().code(),
        "invalid_chunk_size"
    );
    assert_eq!(
        fastcdc_chunks(b"x", 4096, 16384, 16384).unwrap_err().code(),
        "invalid_chunk_size"
    );
    assert_eq!(
        fastcdc_chunks(b"x", 4096, 6000, 16384).unwrap_err().code(),
        "invalid_chunk_size"
    );
    assert_eq!(
        fastcdc_chunks(&[], 4096, 1usize << 63, usize::MAX)
            .unwrap_err()
            .code(),
        "invalid_chunk_size"
    );

    assert!(fastcdc_chunks(&[], 4096, 8192, 16384).unwrap().is_empty());
    assert_eq!(
        fastcdc_chunks(&[0x55; 1024], 4096, 8192, 16384).unwrap(),
        vec![(0, 1024)]
    );

    // Deterministic xorshift64 buffer hitting both mask_s (< avg) and mask_l (> avg, < max).
    let mut prng = vec![0u8; 512 * 1024];
    let mut state = 0x9E37_79B9_7F4A_7C15u64;
    for slot in &mut prng {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        *slot = (state & 0xFF) as u8;
    }
    let cuts = fastcdc_chunks(&prng, 4096, 8192, 65536).unwrap();
    assert!(cuts.iter().any(|&(_, sz)| sz > 4096 && sz <= 8192));
    assert!(cuts.iter().any(|&(_, sz)| sz > 8192 && sz < 65536));

    // Tight max_size = avg_size + 2 guarantees hitting the hard `limit` return path too.
    let tight = fastcdc_chunks(&prng[..128 * 1024], 4096, 16384, 16386).unwrap();
    assert!(tight.iter().any(|&(_, sz)| sz == 16386));

    assert!(FastCdcStream::new(Cursor::new(b""), 4096, 8192, 16384, 0).is_err());
    let mut empty_stream = FastCdcStream::new(Cursor::new(b""), 4096, 8192, 16384, 1024).unwrap();
    assert!(empty_stream.next().is_none());

    // Multi-chunk stream exercising start >= max_size buffer compaction and exact drain.
    let stream_slices: Vec<Vec<u8>> =
        FastCdcStream::new(Cursor::new(&prng[..96 * 1024]), 4096, 8192, 16384, 1500)
            .unwrap()
            .collect::<Result<Vec<_>>>()
            .unwrap();
    let expected_slices = fastcdc_chunks(&prng[..96 * 1024], 4096, 8192, 16384).unwrap();
    assert_eq!(stream_slices.len(), expected_slices.len());
    for (got, &(off, len)) in stream_slices.iter().zip(expected_slices.iter()) {
        assert_eq!(got.as_slice(), &prng[off..off + len]);
    }

    // Interrupted error is retried transparently; other io::Error surfaces as StoreError::Io.
    let reader_ok = FlakyReader::new(vec![
        Err(io::Error::from(io::ErrorKind::Interrupted)),
        Ok(vec![0x11; 5000]),
    ]);
    let chunks_ok: Vec<Vec<u8>> = FastCdcStream::new(reader_ok, 4096, 8192, 16384, 8192)
        .unwrap()
        .collect::<Result<Vec<_>>>()
        .unwrap();
    assert_eq!(chunks_ok.len(), 1);
    assert_eq!(chunks_ok[0].len(), 5000);

    let reader_err = FlakyReader::new(vec![Err(io::Error::other("broken pipe"))]);
    let mut err_stream = FastCdcStream::new(reader_err, 4096, 8192, 16384, 4096).unwrap();
    assert_eq!(err_stream.next().unwrap().unwrap_err().code(), "io");
}

fn xorshift_bytes(len: usize, seed: u64) -> Vec<u8> {
    let mut state = seed;
    (0..len)
        .map(|_| {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            (state >> 32) as u8
        })
        .collect()
}

/// Inputs that differ in length around every size boundary and in how random they are.
fn chunker_inputs() -> Vec<Vec<u8>> {
    let random = xorshift_bytes(700_001, 0x9E37_79B9_7F4A_7C15);
    let mut inputs = vec![
        random.clone(),
        random.iter().map(|b| b & 1).collect(),
        vec![0u8; 70_001],
    ];
    for boundary in [4096usize, 8192, 16384, 65536] {
        for len in boundary - 3..=boundary + 3 {
            inputs.push(random[len..2 * len].to_vec());
        }
    }
    inputs
}

const CHUNKER_SIZES: [(usize, usize, usize); 4] = [
    (4096, 8192, 16384),
    (4096, 16384, 16386),
    (4098, 8192, 65536),
    (16384, 65536, 262_144),
];

#[test]
fn fastcdc_cuts_match_the_one_byte_form_in_the_spec() {
    fn spec_cut(data: &[u8], min: usize, avg: usize, max: usize, masks: (u64, u64)) -> usize {
        if data.len() <= min {
            return data.len();
        }
        let end = data.len().min(max);
        let normal = avg.min(end);
        let mut hash = 0u64;
        for (i, &byte) in data.iter().enumerate().take(end / 2 * 2).skip(min) {
            hash = (hash << 1).wrapping_add(chunkers::GEAR[byte as usize]);
            let mask = if i < normal / 2 * 2 { masks.0 } else { masks.1 };
            if hash & mask == 0 {
                return i;
            }
        }
        end
    }
    for data in chunker_inputs() {
        for (min, avg, max) in CHUNKER_SIZES {
            let masks = chunkers::validate_fastcdc_params(min, avg, max).unwrap();
            let mut expected = Vec::new();
            let mut offset = 0;
            while offset < data.len() {
                let size = spec_cut(&data[offset..], min, avg, max, masks);
                expected.push((offset, size));
                offset += size;
            }
            assert_eq!(fastcdc_chunks(&data, min, avg, max).unwrap(), expected);
        }
    }
}

#[test]
fn fastcdc_masks_and_cuts_match_the_fastcdc_crate() {
    use fastcdc::v2020::{FastCDC, Normalization, get_gear_with_seed, select_masks};

    assert_eq!(get_gear_with_seed(0).0.as_ref(), chunkers::GEAR.as_slice());
    for bits in 13..=22 {
        let avg = 1usize << bits;
        let masks = chunkers::validate_fastcdc_params(4096, avg, avg * 4).unwrap();
        assert_eq!(masks, select_masks(avg, Normalization::Level2));
        assert_eq!(masks.0.count_ones(), bits + 2);
        assert_eq!(masks.1.count_ones(), bits - 2);
    }
    for data in chunker_inputs() {
        for (min, avg, max) in CHUNKER_SIZES {
            let expected: Vec<(usize, usize)> =
                FastCDC::with_level(&data, min, avg, max, Normalization::Level2)
                    .map(|chunk| (chunk.offset, chunk.length))
                    .collect();
            assert_eq!(fastcdc_chunks(&data, min, avg, max).unwrap(), expected);
        }
    }
}

#[test]
fn fastcdc_cuts_recover_after_an_insert() {
    let old = xorshift_bytes(700_001, 0x9E37_79B9_7F4A_7C15);
    let mut new = old.clone();
    new.insert(300_000, 0xA5);
    let chunks = |data: &[u8]| -> Vec<Vec<u8>> {
        fastcdc_chunks(data, 4096, 8192, 16384)
            .unwrap()
            .into_iter()
            .map(|(offset, size)| data[offset..offset + size].to_vec())
            .collect()
    };
    let before: std::collections::HashSet<Vec<u8>> = chunks(&old).into_iter().collect();
    let changed = chunks(&new).iter().filter(|c| !before.contains(*c)).count();
    assert!((1..=4).contains(&changed), "{changed} chunks changed");
}

#[test]
fn escape_profiles_validation_and_roundtrips() {
    assert_eq!(Profile::default(), Profile::Portable);
    assert_eq!(Profile::Portable.to_string(), "portable");
    assert_eq!(Profile::Permissive.to_string(), "permissive");
    assert_eq!("portable".parse::<Profile>().unwrap(), Profile::Portable);
    assert_eq!(
        "permissive".parse::<Profile>().unwrap(),
        Profile::Permissive
    );
    assert_eq!(
        "weird".parse::<Profile>().unwrap_err().code(),
        "unknown_profile"
    );

    assert_eq!(
        validate_name("", Profile::Portable).unwrap_err().code(),
        "invalid_name"
    );
    assert_eq!(
        validate_name(".", Profile::Portable).unwrap_err().code(),
        "invalid_name"
    );
    assert_eq!(
        validate_name("..", Profile::Permissive).unwrap_err().code(),
        "invalid_name"
    );
    assert_eq!(
        validate_name("a/b", Profile::Permissive)
            .unwrap_err()
            .code(),
        "forbidden_char"
    );
    assert_eq!(
        validate_name("a\0b", Profile::Permissive)
            .unwrap_err()
            .code(),
        "forbidden_char"
    );
    assert_eq!(
        validate_name("e\u{0301}", Profile::Permissive)
            .unwrap_err()
            .code(),
        "not_nfc"
    );
    assert_eq!(
        validate_name(&"x".repeat(256), Profile::Permissive)
            .unwrap_err()
            .code(),
        "name_too_long"
    );
    assert_eq!(
        validate_name("a:b", Profile::Portable).unwrap_err().code(),
        "forbidden_char"
    );
    assert_eq!(
        validate_name("a\x7fb", Profile::Portable)
            .unwrap_err()
            .code(),
        "forbidden_char"
    );
    assert_eq!(
        validate_name("trail ", Profile::Portable)
            .unwrap_err()
            .code(),
        "forbidden_char"
    );
    assert_eq!(
        validate_name("trail.", Profile::Portable)
            .unwrap_err()
            .code(),
        "forbidden_char"
    );
    assert_eq!(
        validate_name("CON.txt", Profile::Portable)
            .unwrap_err()
            .code(),
        "reserved_name"
    );
    assert_eq!(
        validate_name("lpt\u{00b9}", Profile::Portable)
            .unwrap_err()
            .code(),
        "reserved_name"
    );

    // Non-reserved edge cases in is_windows_reserved_name:
    // leading dot (empty stem), stem > 21 bytes, and NFC Greek U+0390 expanding 3x on uppercase (> 28 bytes).
    assert_eq!(
        validate_name(".gitignore", Profile::Portable).unwrap(),
        ".gitignore"
    );
    let long_stem = "a".repeat(22);
    assert_eq!(
        validate_name(&long_stem, Profile::Portable).unwrap(),
        long_stem
    );
    let expanding_greek = "\u{0390}".repeat(10);
    assert_eq!(
        validate_name(&expanding_greek, Profile::Portable).unwrap(),
        expanding_greek
    );

    assert_eq!(
        escape_name_bytes(&[0xff, 0xfe], false).unwrap_err().code(),
        "invalid_utf8"
    );
    assert_eq!(escape_name_bytes(b"a:b", false).unwrap(), "a%3Ab");

    assert_eq!(
        escape_name(&"%".repeat(100), false).unwrap_err().code(),
        "name_too_long"
    );
    let esc_con = escape_name("CON.txt", false).unwrap();
    assert_eq!(esc_con, "%43ON.txt");
    assert_eq!(unescape_name(&esc_con).unwrap(), "CON.txt");

    let esc_trail = escape_name("dot.", false).unwrap();
    assert_eq!(esc_trail, "dot%2E");
    assert_eq!(unescape_name(&esc_trail).unwrap(), "dot.");

    assert_eq!(unescape_name("").unwrap_err().code(), "invalid_escape");
    assert_eq!(unescape_name("%2").unwrap_err().code(), "invalid_escape");
    assert_eq!(unescape_name("%2g").unwrap_err().code(), "invalid_escape");
    assert_eq!(unescape_name("%00").unwrap_err().code(), "invalid_escape");
    assert_eq!(unescape_name("%2F").unwrap_err().code(), "invalid_escape");
    assert_eq!(unescape_name("%FF").unwrap_err().code(), "invalid_utf8");
    assert_eq!(unescape_name("%2E").unwrap_err().code(), "invalid_name");

    let sibs =
        escape_siblings(&["Readme.md", "readme.md", "straße", "STRASSE", "plain.rs"]).unwrap();
    assert_ne!(sibs["Readme.md"], sibs["readme.md"]);
    assert_ne!(sibs["straße"], sibs["STRASSE"]);
    assert_eq!(sibs["plain.rs"], "plain.rs");
    for (orig, escaped) in &sibs {
        assert_eq!(&unescape_name(escaped).unwrap(), orig);
    }
}

#[test]
fn digest_crc_oci_streams_and_bao_all_branches() {
    // Execute const CRC bitwise table builders at runtime too.
    let c_tbl = digest::make_crc_table(digest::CRC32C_POLY);
    let i_tbl = digest::make_crc_table(digest::CRC32_IEEE_POLY);
    assert_eq!(c_tbl[1], digest::crc32c_table_step(0, 1));
    assert_eq!(i_tbl[1], digest::crc32_ieee_table_step(0, 1));
    assert_eq!(crc32c(b"123456789"), 0xE306_9283);
    assert_eq!(crc32_ieee(b"123456789"), 0xCBF4_3926);

    assert_eq!(
        digest::hex_decode_exact::<2>("ABCD", true),
        Some([0xAB, 0xCD])
    );
    assert_eq!(digest::hex_decode_exact::<2>("ABCD", false), None);
    assert_eq!(digest::hex_decode_exact::<2>("ABC", true), None);
    assert_eq!(digest::hex_decode_exact::<2>("zz00", true), None);
    assert_eq!(digest::hex_decode_exact::<2>("00zz", true), None);

    assert_eq!(Algorithm::default(), Algorithm::Sha256);
    assert!(Algorithm::Sha256.is_enabled());
    assert_eq!(
        Algorithm::Sha256.ensure_enabled().unwrap(),
        Algorithm::Sha256
    );
    assert_eq!(Algorithm::Sha256.to_string(), "sha256");
    assert_eq!(Algorithm::Blake3.to_string(), "blake3");
    assert_eq!("sha256".parse::<Algorithm>().unwrap(), Algorithm::Sha256);
    assert!(Algorithm::Blake3 < Algorithm::Sha256);
    assert_eq!(
        Algorithm::Blake3.partial_cmp(&Algorithm::Sha256),
        Some(std::cmp::Ordering::Less)
    );

    #[cfg(not(feature = "blake3"))]
    {
        assert!(!Algorithm::Blake3.is_enabled());
        assert_eq!(
            Algorithm::Blake3.ensure_enabled().unwrap_err().code(),
            "unknown_algorithm"
        );
    }

    // OCI grammar edge cases in Digest::parse.
    for bad in [
        "nocolon",
        ":0123456789abcdef",
        "-sha256:0123456789abcdef",
        "sha--256:0123456789abcdef",
        "sha256-:0123456789abcdef",
        "SHA256:0123456789abcdef",
        "sha/256:0123456789abcdef",
        "sha256:",
        "sha256:bad!char",
    ] {
        assert_eq!(
            Digest::parse(bad).unwrap_err().code(),
            "invalid_digest",
            "case {bad}"
        );
    }
    assert_eq!(
        Digest::parse("sha-256:0123456789abcdef")
            .unwrap_err()
            .code(),
        "unknown_algorithm"
    );

    let d = Digest::from_bytes(Algorithm::Sha256, &[0x42; 32]).unwrap();
    assert_eq!(d.into_bytes(), [0x42; 32]);
    let slice_ref: &[u8] = d.as_ref();
    assert_eq!(slice_ref, &[0x42; 32]);
    assert!(format!("{d:?}").starts_with("Digest(\"sha256:"));
    assert_eq!(d.to_string().parse::<Digest>().unwrap(), d);
    assert_eq!(
        Digest::from_bytes(Algorithm::Sha256, &[0x42; 31])
            .unwrap_err()
            .code(),
        "invalid_digest"
    );

    // digest_stream Sha256 with Interrupted retry and fatal io::Error.
    let sha_flaky = FlakyReader::new(vec![
        Err(io::Error::from(io::ErrorKind::Interrupted)),
        Ok(b"abc".to_vec()),
    ]);
    assert_eq!(
        digest_stream(sha_flaky, Algorithm::Sha256).unwrap(),
        digest_of(b"abc", Algorithm::Sha256).unwrap()
    );
    let sha_err = FlakyReader::new(vec![Err(io::Error::other("io fail"))]);
    assert_eq!(
        digest_stream(sha_err, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "io"
    );

    #[cfg(feature = "blake3")]
    {
        assert!(Algorithm::Blake3.is_enabled());
        assert_eq!(
            Algorithm::Blake3.ensure_enabled().unwrap(),
            Algorithm::Blake3
        );
        let b3_expected = digest_of(b"abc", Algorithm::Blake3).unwrap();
        let b3_flaky = FlakyReader::new(vec![
            Err(io::Error::from(io::ErrorKind::Interrupted)),
            Ok(b"abc".to_vec()),
        ]);
        assert_eq!(
            digest_stream(b3_flaky, Algorithm::Blake3).unwrap(),
            b3_expected
        );
        let b3_err = FlakyReader::new(vec![Err(io::Error::other("io fail"))]);
        assert_eq!(
            digest_stream(b3_err, Algorithm::Blake3).unwrap_err().code(),
            "io"
        );

        // Blake3OutboardState default, empty update, and exact 500 + 1549 + 3000 boundary updates.
        let mut st = Blake3OutboardState::default();
        st.update(b"");
        let mut full = Vec::new();
        let part1 = vec![0x11u8; 500];
        let part2 = vec![0x22u8; 1549];
        let part3 = vec![0x33u8; 3000];
        st.update(&part1);
        st.update(&part2);
        st.update(&part3);
        full.extend_from_slice(&part1);
        full.extend_from_slice(&part2);
        full.extend_from_slice(&part3);
        let (stream_root, stream_ob) = st.finalize();
        let (oneshot_root, oneshot_ob) = build_bao_outboard(&full);
        assert_eq!(stream_root, oneshot_root);
        assert_eq!(stream_ob, oneshot_ob);

        // Empty content Bao outboard and verification.
        let (empty_root, empty_ob) = build_bao_outboard(b"");
        assert!(verify_bao_slice(&empty_root, &empty_ob, 0, b"").unwrap());
        assert!(!verify_bao_slice(&[0xFF; 32], &empty_ob, 0, b"").unwrap());

        // Single-chunk content Bao outboard and verification.
        let (small_root, small_ob) = build_bao_outboard(b"hello");
        assert!(verify_bao_slice(&small_root, &small_ob, 0, b"hello").unwrap());
        assert!(!verify_bao_slice(&small_root, &small_ob, 0, b"hellp").unwrap());
        assert_eq!(
            verify_bao_slice(&small_root, &small_ob, 0, b"")
                .unwrap_err()
                .code(),
            "size_mismatch"
        );

        // Multi-chunk verification: valid slices, empty chunk-aligned slice, corrupt leaf, corrupt node.
        assert!(verify_bao_slice(&oneshot_root, &oneshot_ob, 0, &full[..1024]).unwrap());
        assert!(verify_bao_slice(&oneshot_root, &oneshot_ob, 1024, &full[1024..2048]).unwrap());
        assert!(verify_bao_slice(&oneshot_root, &oneshot_ob, 4096, &full[4096..]).unwrap());
        assert!(verify_bao_slice(&oneshot_root, &oneshot_ob, 1024, b"").unwrap());

        let mut bad_leaf = full[1024..2048].to_vec();
        bad_leaf[0] ^= 0x01;
        assert!(!verify_bao_slice(&oneshot_root, &oneshot_ob, 1024, &bad_leaf).unwrap());

        let mut bad_tail = full[4096..].to_vec();
        bad_tail[0] ^= 0x01;
        assert!(!verify_bao_slice(&oneshot_root, &oneshot_ob, 4096, &bad_tail).unwrap());

        let mut bad_ob = oneshot_ob.clone();
        bad_ob[12] ^= 0x80;
        assert!(!verify_bao_slice(&oneshot_root, &bad_ob, 0, &full[..1024]).unwrap());

        // Bao validation refusals.
        assert_eq!(
            verify_bao_slice(&[0u8; 31], &oneshot_ob, 0, b"")
                .unwrap_err()
                .code(),
            "invalid_digest"
        );
        assert_eq!(
            verify_bao_slice(&oneshot_root, &[0u8; 7], 0, b"")
                .unwrap_err()
                .code(),
            "truncated"
        );
        assert_eq!(
            verify_bao_slice(&oneshot_root, &[0u8; 10], 0, b"")
                .unwrap_err()
                .code(),
            "size_mismatch"
        );
        assert_eq!(
            verify_bao_slice(&oneshot_root, &oneshot_ob[..8], 0, b"")
                .unwrap_err()
                .code(),
            "size_mismatch"
        );
        assert_eq!(
            verify_bao_slice(&oneshot_root, &oneshot_ob, 7, b"")
                .unwrap_err()
                .code(),
            "out_of_range"
        );
        assert_eq!(
            verify_bao_slice(&oneshot_root, &oneshot_ob, 8192, b"")
                .unwrap_err()
                .code(),
            "out_of_range"
        );
        assert_eq!(
            verify_bao_slice(&oneshot_root, &oneshot_ob, 4096, &[0u8; 2048])
                .unwrap_err()
                .code(),
            "out_of_range"
        );
        assert_eq!(
            verify_bao_slice(&oneshot_root, &oneshot_ob, 0, &full[..500])
                .unwrap_err()
                .code(),
            "out_of_range"
        );
    }
}

#[test]
fn manifest_roundtrips_getters_and_refusals() {
    assert_eq!(
        Manifest::new(Algorithm::Sha256, 2, [1; 16], None)
            .unwrap_err()
            .code(),
        "unsupported_layout"
    );

    let m_none = Manifest::new(Algorithm::Sha256, LAYOUT_VERSION, [0x22; 16], None).unwrap();
    assert_eq!(m_none.algorithm(), Algorithm::Sha256);
    assert_eq!(m_none.layout(), LAYOUT_VERSION);
    assert_eq!(m_none.store_id(), &[0x22; 16]);
    assert_eq!(m_none.profile(), None);
    assert_eq!(m_none.effective_profile(), Profile::Portable);
    assert_eq!(Manifest::decode(&m_none.encode()).unwrap(), m_none);

    let m_perm = Manifest::new(
        Algorithm::Sha256,
        LAYOUT_VERSION,
        [0x33; 16],
        Some(Profile::Permissive),
    )
    .unwrap();
    assert_eq!(m_perm.profile(), Some(Profile::Permissive));
    assert_eq!(m_perm.effective_profile(), Profile::Permissive);
    assert_eq!(Manifest::decode(&m_perm.encode()).unwrap(), m_perm);

    assert_eq!(
        Manifest::decode(&cbor(&Value::Array(vec![])))
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        Manifest::decode(&cbor(&cmap(&[]))).unwrap_err().code(),
        "invalid_key"
    );

    let bad_cases: Vec<(Value, &str)> = vec![
        (
            cmap(&[
                ("layout", Value::Text("1".into())),
                ("store_id", b16(1)),
                ("algorithm", Value::Text("sha256".into())),
            ]),
            "unsupported_layout",
        ),
        (
            cmap(&[
                ("layout", Value::Int(-1)),
                ("store_id", b16(1)),
                ("algorithm", Value::Text("sha256".into())),
            ]),
            "unsupported_layout",
        ),
        (
            cmap(&[
                ("layout", Value::Int(1)),
                ("profile", Value::Int(1)),
                ("store_id", b16(1)),
                ("algorithm", Value::Text("sha256".into())),
            ]),
            "unknown_profile",
        ),
        (
            cmap(&[
                ("layout", Value::Int(1)),
                ("profile", Value::Text("bad".into())),
                ("store_id", b16(1)),
                ("algorithm", Value::Text("sha256".into())),
            ]),
            "unknown_profile",
        ),
        (
            cmap(&[
                ("layout", Value::Int(1)),
                ("store_id", Value::Text("not-bytes".into())),
                ("algorithm", Value::Text("sha256".into())),
            ]),
            "invalid_digest",
        ),
        (
            cmap(&[
                ("layout", Value::Int(1)),
                ("store_id", Value::Bytes(vec![1; 4])),
                ("algorithm", Value::Text("sha256".into())),
            ]),
            "invalid_digest",
        ),
        (
            cmap(&[
                ("layout", Value::Int(1)),
                ("store_id", b16(1)),
                ("algorithm", Value::Int(7)),
            ]),
            "unknown_algorithm",
        ),
        (
            cmap(&[
                ("layout", Value::Int(1)),
                ("store_id", b16(1)),
                ("algorithm", Value::Text("md5".into())),
            ]),
            "unknown_algorithm",
        ),
        (
            cmap(&[
                ("layout", Value::Int(1)),
                ("store_id", b16(1)),
                ("algorithm", Value::Text("sha256".into())),
                ("unexpected", Value::Bool(true)),
            ]),
            "invalid_key",
        ),
    ];
    for (val, code) in bad_cases {
        assert_eq!(Manifest::decode(&cbor(&val)).unwrap_err().code(), code);
    }
}

#[test]
fn policy_modes_namespace_and_storage_policy_all_branches() {
    for (m, s) in [
        (MutationMode::WriteOnce, "write-once"),
        (MutationMode::Monotone, "monotone"),
        (MutationMode::Volatile, "volatile"),
    ] {
        assert_eq!(m.as_str(), s);
        assert_eq!(m.to_string(), s);
        assert_eq!(s.parse::<MutationMode>().unwrap(), m);
    }
    assert_eq!(MutationMode::default(), MutationMode::Monotone);
    assert_eq!(
        "bad".parse::<MutationMode>().unwrap_err().code(),
        "unknown_kind"
    );

    for (m, s) in [
        (MergeMode::Lww, "lww"),
        (MergeMode::Conflict, "conflict"),
        (MergeMode::MapUnion, "map-union"),
    ] {
        assert_eq!(m.as_str(), s);
        assert_eq!(m.to_string(), s);
        assert_eq!(s.parse::<MergeMode>().unwrap(), m);
    }
    assert_eq!(MergeMode::default(), MergeMode::Conflict);
    assert_eq!(
        "bad".parse::<MergeMode>().unwrap_err().code(),
        "unknown_kind"
    );

    for (m, s) in [
        (HistoryMode::Full, "full"),
        (HistoryMode::Window, "window"),
        (HistoryMode::None, "none"),
    ] {
        assert_eq!(m.as_str(), s);
        assert_eq!(m.to_string(), s);
        assert_eq!(s.parse::<HistoryMode>().unwrap(), m);
    }
    assert_eq!(HistoryMode::default(), HistoryMode::Full);
    assert_eq!(
        "bad".parse::<HistoryMode>().unwrap_err().code(),
        "unknown_kind"
    );

    for (m, s, os_d) in [
        (DurabilityMode::Full, "full", Durability::Full),
        (DurabilityMode::Os, "os", Durability::Os),
        (DurabilityMode::None, "none", Durability::Os),
    ] {
        assert_eq!(m.as_str(), s);
        assert_eq!(m.to_string(), s);
        assert_eq!(m.to_os_durability(), os_d);
        assert_eq!(s.parse::<DurabilityMode>().unwrap(), m);
    }
    assert_eq!(DurabilityMode::default(), DurabilityMode::Full);
    assert_eq!(
        "bad".parse::<DurabilityMode>().unwrap_err().code(),
        "unknown_kind"
    );

    // NamespaceConfig constructors and getters.
    assert_eq!(
        NamespaceConfig::new(
            MutationMode::Monotone,
            MergeMode::Conflict,
            HistoryMode::Window,
            None,
            DurabilityMode::Full,
            Profile::Portable,
            vec![]
        )
        .unwrap_err()
        .code(),
        "out_of_range"
    );
    assert_eq!(
        NamespaceConfig::new(
            MutationMode::Monotone,
            MergeMode::Conflict,
            HistoryMode::Full,
            Some(4),
            DurabilityMode::Full,
            Profile::Portable,
            vec![]
        )
        .unwrap_err()
        .code(),
        "invalid_key"
    );
    assert_eq!(
        NamespaceConfig::new(
            MutationMode::Monotone,
            MergeMode::Conflict,
            HistoryMode::Full,
            None,
            DurabilityMode::Full,
            Profile::Portable,
            vec![String::new()]
        )
        .unwrap_err()
        .code(),
        "invalid_policy"
    );
    assert_eq!(
        NamespaceConfig::new(
            MutationMode::Monotone,
            MergeMode::Conflict,
            HistoryMode::Full,
            None,
            DurabilityMode::Full,
            Profile::Portable,
            vec!["lic".into(), "lic".into()]
        )
        .unwrap_err()
        .code(),
        "duplicate_entry"
    );

    let ns_full = NamespaceConfig::new(
        MutationMode::WriteOnce,
        MergeMode::MapUnion,
        HistoryMode::Window,
        Some(8),
        DurabilityMode::None,
        Profile::Permissive,
        vec!["z_key".into(), "a_key".into()],
    )
    .unwrap();
    assert_eq!(ns_full.mutation(), MutationMode::WriteOnce);
    assert_eq!(ns_full.merge(), MergeMode::MapUnion);
    assert_eq!(ns_full.history(), HistoryMode::Window);
    assert_eq!(ns_full.history_window(), Some(8));
    assert_eq!(ns_full.durability(), DurabilityMode::None);
    assert_eq!(ns_full.profile(), Profile::Permissive);
    assert_eq!(ns_full.required_annotations(), &["z_key", "a_key"]);
    let ns_decoded = NamespaceConfig::decode(&ns_full.encode()).unwrap();
    assert_eq!(ns_decoded.required_annotations(), &["a_key", "z_key"]);
    assert_eq!(
        NamespaceConfig::decode(&NamespaceConfig::default().encode()).unwrap(),
        NamespaceConfig::default()
    );

    assert_eq!(
        NamespaceConfig::decode(&cbor(&Value::Int(0)))
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        NamespaceConfig::decode(&cbor(&cmap(&[])))
            .unwrap_err()
            .code(),
        "invalid_key"
    );

    let base_ns = |overrides: &[(&str, Value)]| -> Value {
        let mut entries = vec![
            ("merge", Value::Text("lww".into())),
            ("history", Value::Text("full".into())),
            ("profile", Value::Text("portable".into())),
            ("mutation", Value::Text("volatile".into())),
            ("durability", Value::Text("os".into())),
        ];
        for (k, v) in overrides {
            if let Some(slot) = entries.iter_mut().find(|(ek, _)| ek == k) {
                slot.1 = v.clone();
            } else {
                entries.push((*k, v.clone()));
            }
        }
        cmap(&entries)
    };

    let bad_ns_cases: Vec<(Value, &str)> = vec![
        (base_ns(&[("merge", Value::Int(1))]), "invalid_policy"),
        (
            base_ns(&[("merge", Value::Text("bad".into()))]),
            "invalid_policy",
        ),
        (base_ns(&[("history", Value::Int(1))]), "invalid_policy"),
        (
            base_ns(&[("history", Value::Text("bad".into()))]),
            "invalid_policy",
        ),
        (base_ns(&[("profile", Value::Int(1))]), "unknown_profile"),
        (
            base_ns(&[("profile", Value::Text("bad".into()))]),
            "unknown_profile",
        ),
        (base_ns(&[("mutation", Value::Int(1))]), "invalid_policy"),
        (
            base_ns(&[("mutation", Value::Text("bad".into()))]),
            "invalid_policy",
        ),
        (base_ns(&[("durability", Value::Int(1))]), "invalid_policy"),
        (
            base_ns(&[("durability", Value::Text("bad".into()))]),
            "invalid_policy",
        ),
        (
            base_ns(&[("history_window", Value::Text("x".into()))]),
            "invalid_policy",
        ),
        (
            base_ns(&[("history_window", Value::Int(-1))]),
            "out_of_range",
        ),
        (base_ns(&[("history_window", Value::Int(3))]), "invalid_key"),
        (
            base_ns(&[("required_annotations", Value::Int(1))]),
            "invalid_policy",
        ),
        (
            base_ns(&[("required_annotations", Value::Array(vec![Value::Int(1)]))]),
            "invalid_policy",
        ),
        (
            base_ns(&[(
                "required_annotations",
                Value::Array(vec![Value::Text("b".into()), Value::Text("a".into())]),
            )]),
            "unsorted_entries",
        ),
        (base_ns(&[("extra", Value::Null)]), "invalid_key"),
    ];
    for (val, code) in bad_ns_cases {
        assert_eq!(
            NamespaceConfig::decode(&cbor(&val)).unwrap_err().code(),
            code
        );
    }

    // StoragePolicy constructors, getters, roundtrips, and refusals.
    assert_eq!(
        StoragePolicy::new(1024, 2048, 5, 3, NamespaceConfig::default(), None)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        StoragePolicy::new(1024, 4096, 101, 3, NamespaceConfig::default(), None)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        StoragePolicy::new(1024, 4096, 5, 0, NamespaceConfig::default(), None)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        StoragePolicy::new(1024, 4096, 5, 3, NamespaceConfig::default(), Some(0))
            .unwrap_err()
            .code(),
        "invalid_policy"
    );

    let sp_default = StoragePolicy::default();
    assert_eq!(sp_default.pack_threshold(), DEFAULT_PACK_THRESHOLD);
    assert_eq!(sp_default.pack_target(), DEFAULT_PACK_TARGET);
    assert_eq!(sp_default.min_savings_pct(), DEFAULT_MIN_SAVINGS_PCT);
    assert_eq!(sp_default.zstd_level(), DEFAULT_ZSTD_LEVEL);
    assert_eq!(sp_default.default_namespace(), &NamespaceConfig::default());
    assert_eq!(sp_default.chunk_threshold(), None);
    assert_eq!(
        StoragePolicy::decode(&sp_default.encode()).unwrap(),
        sp_default
    );

    let sp_chunk = StoragePolicy::new(
        8192,
        65536,
        10,
        6,
        NamespaceConfig::default(),
        Some(DEFAULT_CHUNK_THRESHOLD),
    )
    .unwrap();
    assert_eq!(sp_chunk.chunk_threshold(), Some(DEFAULT_CHUNK_THRESHOLD));
    assert_eq!(StoragePolicy::decode(&sp_chunk.encode()).unwrap(), sp_chunk);

    assert_eq!(
        StoragePolicy::decode(&cbor(&Value::Array(vec![])))
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        StoragePolicy::decode(&cbor(&cmap(&[]))).unwrap_err().code(),
        "invalid_key"
    );

    let default_ns_val = base_ns(&[]);
    let base_sp = |overrides: &[(&str, Value)]| -> Value {
        let mut entries = vec![
            ("zstd_level", Value::Int(3)),
            ("pack_target", Value::Int(65536)),
            ("pack_threshold", Value::Int(4096)),
            ("min_savings_pct", Value::Int(5)),
            ("default_namespace", default_ns_val.clone()),
        ];
        for (k, v) in overrides {
            if let Some(slot) = entries.iter_mut().find(|(ek, _)| ek == k) {
                slot.1 = v.clone();
            } else {
                entries.push((*k, v.clone()));
            }
        }
        cmap(&entries)
    };

    let bad_sp_cases: Vec<(Value, &str)> = vec![
        (
            base_sp(&[("zstd_level", Value::Text("3".into()))]),
            "invalid_format",
        ),
        (
            base_sp(&[("zstd_level", Value::Int(i128::from(u64::MAX)))]),
            "out_of_range",
        ),
        (
            base_sp(&[("zstd_level", Value::Int(i128::from(i32::MAX) + 1))]),
            "out_of_range",
        ),
        (
            base_sp(&[("pack_target", Value::Text("x".into()))]),
            "invalid_format",
        ),
        (base_sp(&[("pack_target", Value::Int(-1))]), "out_of_range"),
        (
            base_sp(&[("pack_threshold", Value::Text("x".into()))]),
            "invalid_format",
        ),
        (
            base_sp(&[("pack_threshold", Value::Int(-1))]),
            "out_of_range",
        ),
        (
            base_sp(&[("chunk_threshold", Value::Text("x".into()))]),
            "invalid_policy",
        ),
        (
            base_sp(&[("chunk_threshold", Value::Int(-1))]),
            "invalid_policy",
        ),
        (
            base_sp(&[("chunk_threshold", Value::Int(0))]),
            "invalid_policy",
        ),
        (
            base_sp(&[("min_savings_pct", Value::Text("x".into()))]),
            "invalid_format",
        ),
        (
            base_sp(&[("min_savings_pct", Value::Int(i128::from(u64::MAX)))]),
            "out_of_range",
        ),
        (
            base_sp(&[("min_savings_pct", Value::Int(300))]),
            "out_of_range",
        ),
        (
            base_sp(&[("default_namespace", Value::Int(0))]),
            "invalid_format",
        ),
        (base_sp(&[("extra", Value::Null)]), "invalid_key"),
    ];
    for (val, code) in bad_sp_cases {
        assert_eq!(StoragePolicy::decode(&cbor(&val)).unwrap_err().code(), code);
    }
}

#[test]
fn annotation_codec_and_longest_prefix_resolution() {
    assert_eq!(validate_prefix("").unwrap(), "");
    assert_eq!(validate_prefix("src/vendor").unwrap(), "src/vendor");
    assert_eq!(
        validate_prefix("a\0b").unwrap_err().code(),
        "forbidden_char"
    );
    assert_eq!(validate_prefix("e\u{0301}").unwrap_err().code(), "not_nfc");
    assert_eq!(validate_prefix("/abs").unwrap_err().code(), "invalid_path");
    assert_eq!(
        validate_prefix("trail/").unwrap_err().code(),
        "invalid_path"
    );
    assert_eq!(validate_prefix("a//b").unwrap_err().code(), "invalid_path");
    assert_eq!(validate_prefix("a/./b").unwrap_err().code(), "invalid_path");
    assert_eq!(
        validate_prefix("a/../b").unwrap_err().code(),
        "invalid_path"
    );

    assert_eq!(
        AnnotationRule::new("src", BTreeMap::new())
            .unwrap_err()
            .code(),
        "empty_collection"
    );
    assert_eq!(
        AnnotationRule::new("src", BTreeMap::from([(String::new(), Value::Null)]))
            .unwrap_err()
            .code(),
        "invalid_key"
    );

    let r_root = AnnotationRule::new(
        "",
        BTreeMap::from([
            ("license".into(), Value::Text("MIT".into())),
            ("owner".into(), Value::Text("root".into())),
        ]),
    )
    .unwrap();
    let r_other = AnnotationRule::new(
        "docs",
        BTreeMap::from([("owner".into(), Value::Text("docs".into()))]),
    )
    .unwrap();
    let r_src = AnnotationRule::new(
        "src",
        BTreeMap::from([("license".into(), Value::Text("Apache-2.0".into()))]),
    )
    .unwrap();
    let r_src_ext = AnnotationRule::new(
        "src_extra",
        BTreeMap::from([("license".into(), Value::Text("GPL".into()))]),
    )
    .unwrap();
    assert_eq!(r_src.prefix(), "src");
    assert_eq!(r_src.claims().len(), 1);

    assert_eq!(
        Annotation::new([0x11; 32], vec![r_src.clone(), r_other.clone()])
            .unwrap_err()
            .code(),
        "unsorted_entries"
    );

    let ann = Annotation::new([0x44; 32], vec![r_root, r_other, r_src, r_src_ext]).unwrap();
    assert_eq!(ann.target(), &[0x44; 32]);
    assert_eq!(ann.rules().len(), 4);
    let encoded = ann.encode().unwrap();
    assert_eq!(Annotation::decode(&encoded).unwrap(), ann);

    let resolved = resolve_annotation_claims(&ann, "src/lib.rs").unwrap();
    assert_eq!(resolved["license"], Value::Text("Apache-2.0".into()));
    assert_eq!(resolved["owner"], Value::Text("root".into()));
    assert_eq!(
        resolve_annotation_claims(&ann, "/bad").unwrap_err().code(),
        "invalid_path"
    );

    // Encode failure when in-memory Value exceeds CBOR integer bounds.
    let bad_val_rule =
        AnnotationRule::new("a", BTreeMap::from([("k".into(), Value::Int(i128::MAX))])).unwrap();
    let bad_ann = Annotation::new([0; 32], vec![bad_val_rule]).unwrap();
    assert_eq!(bad_ann.encode().unwrap_err().code(), "invalid_cbor");

    let magic = Value::Bytes(MAGIC_ANNOTATION.to_vec());
    let bad_ann_cbor: Vec<(Value, &str)> = vec![
        (cmap(&[]), "wrong_arity"),
        (Value::Array(vec![magic.clone()]), "wrong_arity"),
        (
            Value::Array(vec![Value::Int(1), b32(1), Value::Array(vec![])]),
            "bad_magic",
        ),
        (
            Value::Array(vec![
                Value::Bytes(b"NOPE".to_vec()),
                b32(1),
                Value::Array(vec![]),
            ]),
            "bad_magic",
        ),
        (
            Value::Array(vec![magic.clone(), Value::Int(1), Value::Array(vec![])]),
            "invalid_digest",
        ),
        (
            Value::Array(vec![magic.clone(), b32(1), Value::Int(1)]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                Value::Array(vec![Value::Int(1)]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                Value::Array(vec![Value::Array(vec![Value::Text("a".into())])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                Value::Array(vec![Value::Array(vec![Value::Int(1), cmap(&[])])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic,
                b32(1),
                Value::Array(vec![Value::Array(vec![
                    Value::Text("a".into()),
                    Value::Int(1),
                ])]),
            ]),
            "invalid_format",
        ),
    ];
    for (val, code) in bad_ann_cbor {
        assert_eq!(Annotation::decode(&cbor(&val)).unwrap_err().code(), code);
    }
}

/// The `i`th chunk of a nesting vector, as `spec/recipe.md` defines it.
fn nesting_chunk(i: u64) -> ([u8; DIGEST_SIZE], u64) {
    let mut name = b"strongroom-recipe-vector:".to_vec();
    name.extend_from_slice(&i.to_be_bytes());
    (
        compute_digest_bytes(&name, Algorithm::Sha256).unwrap(),
        16_384 + (i * 7_919) % 245_761,
    )
}

type Recipes = BTreeMap<[u8; DIGEST_SIZE], Recipe>;

/// Nest `chunks`, and return the root, the file size and every recipe by digest.
fn nest(
    chunks: impl IntoIterator<Item = ([u8; DIGEST_SIZE], u64)>,
) -> Result<([u8; DIGEST_SIZE], u64, Recipes)> {
    let mut recipes = BTreeMap::new();
    let mut store = |recipe: &Recipe| {
        let digest = compute_digest_bytes(&recipe.encode(), Algorithm::Sha256)?;
        recipes.insert(digest, recipe.clone());
        Ok(digest)
    };
    let mut builder = RecipeBuilder::new("fastcdc");
    for (digest, size) in chunks {
        builder.push(digest, size, &mut store)?;
    }
    let (root, size) = builder.finish(&mut store)?;
    Ok((root, size, recipes))
}

#[test]
fn nested_recipes_match_the_vectors_and_stay_small() {
    let doc: serde_json::Value = serde_json::from_str(
        &fs::read_to_string(
            PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("spec/vectors/recipe.json"),
        )
        .unwrap(),
    )
    .unwrap();
    let cases = doc["nesting"].as_array().unwrap();
    assert!(cases.iter().any(|case| case["levels"] == 3));
    for case in cases {
        let count = case["segment_count"].as_u64().unwrap();
        let repeated = case["segments"] == "repeated";
        let (root, size, recipes) =
            nest((0..count).map(|i| nesting_chunk(if repeated { 0 } else { i }))).unwrap();
        assert_eq!(
            digest::hex_encode(&root),
            case["root"].as_str().unwrap(),
            "{case}"
        );
        assert_eq!(size, case["total_size"].as_u64().unwrap());
        assert!(recipes.values().all(|r| r.encode().len() <= 48 * 1024));

        let mut levels = 1;
        let mut recipe = &recipes[&root];
        while let RecipeSegment::Span { digest, span_size } = &recipe.segments()[0] {
            recipe = &recipes[digest];
            assert_eq!(recipe.total_size(), *span_size);
            levels += 1;
        }
        assert_eq!(levels, case["levels"].as_u64().unwrap());
    }

    assert_eq!(nest([]).unwrap_err().code(), "empty_recipe");
}

#[test]
fn an_inserted_chunk_changes_few_recipes() {
    let chunks: Vec<_> = (0..20_000).map(nesting_chunk).collect();
    let (root, _, before) = nest(chunks.iter().copied()).unwrap();
    assert!(before.len() > 40);
    for at in [0, 1, 7_000, 12_345, 19_999, 20_000] {
        let mut edited = chunks.clone();
        edited.insert(at, nesting_chunk(1_000_000));
        let (new_root, _, after) = nest(edited).unwrap();
        assert_ne!(new_root, root);
        let changed = after.keys().filter(|d| !before.contains_key(*d)).count();
        // Two levels: at most two groups of chunks, and the root.
        assert!((2..=3).contains(&changed), "{changed} new recipes at {at}");
    }
}

#[test]
fn recipe_segments_roundtrips_and_refusals() {
    for (kind, tag, name) in [
        (SegmentKind::Chunk, 0, "chunk"),
        (SegmentKind::Slice, 1, "slice"),
        (SegmentKind::Literal, 2, "literal"),
        (SegmentKind::Hole, 3, "hole"),
        (SegmentKind::Span, 4, "span"),
    ] {
        assert_eq!(kind.to_u8(), tag);
        assert_eq!(kind.as_str(), name);
        assert_eq!(kind.to_string(), name);
    }

    assert_eq!(
        RecipeSegment::chunk([1; 32], 0).unwrap_err().code(),
        "invalid_format"
    );
    assert_eq!(
        RecipeSegment::slice([1; 32], 10, 0).unwrap_err().code(),
        "invalid_format"
    );
    assert_eq!(
        RecipeSegment::literal(vec![]).unwrap_err().code(),
        "empty_collection"
    );
    assert_eq!(RecipeSegment::hole(0).unwrap_err().code(), "invalid_format");
    assert_eq!(
        RecipeSegment::span([1; 32], 0).unwrap_err().code(),
        "invalid_format"
    );

    let s_chunk = RecipeSegment::chunk([0x11; 32], 100).unwrap();
    let s_slice = RecipeSegment::slice([0x22; 32], 50, 25).unwrap();
    let s_lit = RecipeSegment::literal(b"hello".to_vec()).unwrap();
    let s_hole = RecipeSegment::hole(10).unwrap();
    let s_span = RecipeSegment::span([0x33; 32], 200).unwrap();

    assert_eq!(s_chunk.kind(), SegmentKind::Chunk);
    assert_eq!(s_slice.kind(), SegmentKind::Slice);
    assert_eq!(s_lit.kind(), SegmentKind::Literal);
    assert_eq!(s_hole.kind(), SegmentKind::Hole);
    assert_eq!(s_span.kind(), SegmentKind::Span);

    assert_eq!(s_chunk.referenced_digest(), Some(&[0x11; 32]));
    assert_eq!(s_slice.referenced_digest(), Some(&[0x22; 32]));
    assert_eq!(s_lit.referenced_digest(), None);
    assert_eq!(s_hole.referenced_digest(), None);
    assert_eq!(s_span.referenced_digest(), Some(&[0x33; 32]));

    assert_eq!(
        Recipe::new(10, vec![s_hole.clone()], Some(String::new()))
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        Recipe::new(0, vec![], None).unwrap_err().code(),
        "empty_recipe"
    );
    assert_eq!(
        Recipe::new(
            10,
            vec![
                RecipeSegment::hole(u64::MAX).unwrap(),
                RecipeSegment::hole(1).unwrap()
            ],
            None
        )
        .unwrap_err()
        .code(),
        "size_mismatch"
    );
    assert_eq!(
        Recipe::new(999, vec![s_hole.clone()], None)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );

    let r1 = Recipe::new(
        340,
        vec![s_chunk, s_slice, s_lit, s_hole, s_span],
        Some("fastcdc-v1".into()),
    )
    .unwrap();
    assert_eq!(r1.total_size(), 340);
    assert_eq!(r1.segments().len(), 5);
    assert_eq!(r1.chunker(), Some("fastcdc-v1"));
    assert_eq!(Recipe::decode(&r1.encode()).unwrap(), r1);

    let r2 = Recipe::new(4, vec![RecipeSegment::hole(4).unwrap()], None).unwrap();
    assert_eq!(r2.chunker(), None);
    assert_eq!(Recipe::decode(&r2.encode()).unwrap(), r2);

    let magic = Value::Bytes(MAGIC_RECIPE.to_vec());
    let hole1 = Value::Array(vec![Value::Int(3), Value::Int(1)]);
    let bad_recipes: Vec<(Value, &str)> = vec![
        (Value::Int(1), "wrong_arity"),
        (Value::Array(vec![magic.clone()]), "wrong_arity"),
        (
            Value::Array(vec![
                Value::Int(1),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![]),
            ]),
            "bad_magic",
        ),
        (
            Value::Array(vec![
                Value::Bytes(b"NOPE".to_vec()),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![]),
            ]),
            "bad_magic",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Text("bad".into()),
                Value::Null,
                Value::Array(vec![]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Text(String::new()),
                Value::Array(vec![hole1.clone()]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(9),
                Value::Array(vec![hole1]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Int(9),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Int(1)]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![Value::Int(0)])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![
                    Value::Text("x".into()),
                    Value::Int(1),
                ])]),
            ]),
            "unknown_kind",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![Value::Int(-1), Value::Int(1)])]),
            ]),
            "unknown_kind",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![Value::Int(9), Value::Int(1)])]),
            ]),
            "unknown_kind",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    Value::Int(1),
                    Value::Int(1),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    b32(1),
                    Value::Int(0),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![
                    Value::Int(1),
                    b32(1),
                    Value::Int(-1),
                    Value::Int(1),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![
                    Value::Int(1),
                    b32(1),
                    Value::Int(0),
                    Value::Int(0),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![
                    Value::Int(2),
                    Value::Text("str".into()),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![
                    Value::Int(2),
                    Value::Bytes(vec![]),
                ])]),
            ]),
            "empty_collection",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![Value::Int(3), Value::Int(0)])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic,
                Value::Int(1),
                Value::Null,
                Value::Array(vec![Value::Array(vec![
                    Value::Int(4),
                    b32(1),
                    Value::Int(0),
                ])]),
            ]),
            "invalid_format",
        ),
    ];
    for (val, code) in bad_recipes {
        assert_eq!(Recipe::decode(&cbor(&val)).unwrap_err().code(), code);
    }
}

#[test]
fn version_roundtrips_getters_and_refusals() {
    assert_eq!(
        Version::new(
            [1; 32],
            vec![[2; 32], [2; 32]],
            BTreeMap::new(),
            None,
            vec![]
        )
        .unwrap_err()
        .code(),
        "duplicate_entry"
    );
    assert_eq!(
        Version::new(
            [1; 32],
            vec![],
            BTreeMap::from([("bad/name".into(), [2; 32])]),
            None,
            vec![]
        )
        .unwrap_err()
        .code(),
        "forbidden_char"
    );
    assert_eq!(
        Version::new(
            [1; 32],
            vec![],
            BTreeMap::new(),
            None,
            vec![(String::new(), Value::Null)]
        )
        .unwrap_err()
        .code(),
        "invalid_key"
    );

    let v_some = Version::new(
        [0x10; 32],
        vec![[0x20; 32], [0x30; 32]],
        BTreeMap::from([("ref_meta".into(), [0x40; 32]), ("a".into(), [0x41; 32])]),
        Some([0x50; 32]),
        vec![("author".into(), Value::Text("alice".into()))],
    )
    .unwrap();
    assert_eq!(v_some.tree(), &[0x10; 32]);
    assert_eq!(v_some.parents().len(), 2);
    assert_eq!(v_some.attachments().len(), 2);
    assert_eq!(v_some.receipt(), Some(&[0x50; 32]));
    assert_eq!(v_some.headers().len(), 1);
    assert_eq!(Version::decode(&v_some.encode().unwrap()).unwrap(), v_some);

    let v_none = Version::new([0x10; 32], vec![], BTreeMap::new(), None, vec![]).unwrap();
    assert_eq!(v_none.receipt(), None);
    assert_eq!(Version::decode(&v_none.encode().unwrap()).unwrap(), v_none);

    let v_bad_val = Version::new(
        [0x10; 32],
        vec![],
        BTreeMap::new(),
        None,
        vec![("k".into(), Value::Int(i128::MAX))],
    )
    .unwrap();
    assert_eq!(v_bad_val.encode().unwrap_err().code(), "invalid_cbor");

    let magic = Value::Bytes(MAGIC_VERSION.to_vec());
    let empty_arr = Value::Array(vec![]);
    let empty_map = cmap(&[]);
    let bad_versions: Vec<(Value, &str)> = vec![
        (Value::Int(0), "wrong_arity"),
        (Value::Array(vec![magic.clone()]), "wrong_arity"),
        (
            Value::Array(vec![
                Value::Int(0),
                b32(1),
                empty_arr.clone(),
                empty_map.clone(),
                Value::Null,
                empty_arr.clone(),
            ]),
            "bad_magic",
        ),
        (
            Value::Array(vec![
                Value::Bytes(b"NOPE".to_vec()),
                b32(1),
                empty_arr.clone(),
                empty_map.clone(),
                Value::Null,
                empty_arr.clone(),
            ]),
            "bad_magic",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                empty_arr.clone(),
                empty_map.clone(),
                Value::Null,
                empty_arr.clone(),
            ]),
            "invalid_digest",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                Value::Int(1),
                empty_map.clone(),
                Value::Null,
                empty_arr.clone(),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                Value::Array(vec![Value::Int(1)]),
                empty_map.clone(),
                Value::Null,
                empty_arr.clone(),
            ]),
            "invalid_digest",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                empty_arr.clone(),
                Value::Int(1),
                Value::Null,
                empty_arr.clone(),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                empty_arr.clone(),
                cmap(&[("a", Value::Int(1))]),
                Value::Null,
                empty_arr.clone(),
            ]),
            "invalid_digest",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                empty_arr.clone(),
                empty_map.clone(),
                Value::Int(1),
                empty_arr.clone(),
            ]),
            "invalid_digest",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                empty_arr.clone(),
                empty_map.clone(),
                Value::Null,
                Value::Int(1),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                empty_arr.clone(),
                empty_map.clone(),
                Value::Null,
                Value::Array(vec![Value::Int(1)]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                b32(1),
                empty_arr.clone(),
                empty_map.clone(),
                Value::Null,
                Value::Array(vec![Value::Array(vec![Value::Text("k".into())])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic,
                b32(1),
                empty_arr,
                empty_map,
                Value::Null,
                Value::Array(vec![Value::Array(vec![Value::Int(1), Value::Null])]),
            ]),
            "wrong_arity",
        ),
    ];
    for (val, code) in bad_versions {
        assert_eq!(Version::decode(&cbor(&val)).unwrap_err().code(), code);
    }
}

#[test]
fn records_subjects_tombstone_listing_lease_and_pruned() {
    for (sk, s) in [
        (SubjectKind::Person, "person"),
        (SubjectKind::Call, "call"),
        (SubjectKind::Receipt, "receipt"),
        (SubjectKind::Code, "code"),
    ] {
        assert_eq!(sk.as_str(), s);
        assert_eq!(sk.to_string(), s);
        assert_eq!(s.parse::<SubjectKind>().unwrap(), sk);
    }
    assert_eq!(
        "robot".parse::<SubjectKind>().unwrap_err().code(),
        "unknown_kind"
    );

    assert_eq!(
        Subject::new(SubjectKind::Person, "").unwrap_err().code(),
        "empty_collection"
    );
    assert_eq!(
        Subject::new(SubjectKind::Code, "not-a-digest")
            .unwrap_err()
            .code(),
        "invalid_digest"
    );
    let d_str = digest_of(b"tool", Algorithm::Sha256).unwrap().to_string();
    let subj = Subject::new(SubjectKind::Receipt, &d_str).unwrap();
    assert_eq!(subj.kind(), SubjectKind::Receipt);
    assert_eq!(subj.value(), d_str);

    // Tombstone.
    assert_eq!(
        Tombstone::new([1; 32], 1, SubjectKind::Person, "", "why", None)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        Tombstone::new([1; 32], 1, SubjectKind::Person, "who", "", None)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    let ts1 = Tombstone::new(
        [0xAA; 32],
        99,
        SubjectKind::Call,
        "rpc-1",
        "gdpr",
        Some([0xBB; 32]),
    )
    .unwrap();
    assert_eq!(ts1.digest(), &[0xAA; 32]);
    assert_eq!(ts1.at_ns(), 99);
    assert_eq!(ts1.by_kind(), SubjectKind::Call);
    assert_eq!(ts1.by_value(), "rpc-1");
    assert_eq!(ts1.reason(), "gdpr");
    assert_eq!(ts1.superseded_by(), Some(&[0xBB; 32]));
    assert_eq!(Tombstone::decode(&ts1.encode()).unwrap(), ts1);

    let ts2 = Tombstone::new(
        [0xAA; 32],
        99,
        SubjectKind::Person,
        "alice",
        "cleanup",
        None,
    )
    .unwrap();
    assert_eq!(ts2.superseded_by(), None);
    assert_eq!(Tombstone::decode(&ts2.encode()).unwrap(), ts2);

    assert_eq!(
        Tombstone::decode(&cbor(&Value::Int(0))).unwrap_err().code(),
        "invalid_format"
    );
    assert_eq!(
        Tombstone::decode(&cbor(&cmap(&[]))).unwrap_err().code(),
        "invalid_key"
    );
    assert_eq!(
        Tombstone::decode(&cbor(&cmap(&[("extra", Value::Null)])))
            .unwrap_err()
            .code(),
        "invalid_key"
    );

    // TierListing.
    assert_eq!(
        TierListing::new([1; 16], vec![String::new()], vec![], BTreeMap::new())
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        TierListing::new(
            [1; 16],
            vec!["b".into(), "a".into()],
            vec![],
            BTreeMap::new()
        )
        .unwrap_err()
        .code(),
        "unsorted_entries"
    );
    assert_eq!(
        TierListing::new([1; 16], vec![], vec![[2; 32], [1; 32]], BTreeMap::new())
            .unwrap_err()
            .code(),
        "unsorted_entries"
    );
    assert_eq!(
        TierListing::new(
            [1; 16],
            vec!["p1".into()],
            vec![],
            BTreeMap::from([("p2".into(), 100)])
        )
        .unwrap_err()
        .code(),
        "invalid_key"
    );

    let tl1 = TierListing::new(
        [0x77; 16],
        vec!["p1".into(), "p2".into()],
        vec![[0x01; 32], [0x02; 32]],
        BTreeMap::from([("p1".into(), 4096)]),
    )
    .unwrap();
    assert_eq!(tl1.store_id(), &[0x77; 16]);
    assert_eq!(tl1.packs(), &["p1", "p2"]);
    assert_eq!(tl1.loose().len(), 2);
    assert_eq!(tl1.pack_sizes()["p1"], 4096);
    assert_eq!(TierListing::decode(&tl1.encode()).unwrap(), tl1);

    let tl2 = TierListing::new([0x77; 16], vec![], vec![], BTreeMap::new()).unwrap();
    assert_eq!(TierListing::decode(&tl2.encode()).unwrap(), tl2);

    assert_eq!(
        TierListing::decode(&cbor(&Value::Int(0)))
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        TierListing::decode(&cbor(&cmap(&[]))).unwrap_err().code(),
        "invalid_key"
    );
    for (val, code) in [
        (cmap(&[("loose", Value::Int(1))]), "invalid_format"),
        (cmap(&[("packs", Value::Int(1))]), "invalid_format"),
        (cmap(&[("store_id", Value::Int(1))]), "invalid_format"),
        (
            cmap(&[("store_id", Value::Bytes(vec![1; 3]))]),
            "invalid_digest",
        ),
        (cmap(&[("pack_sizes", Value::Int(1))]), "invalid_format"),
        (
            cmap(&[("pack_sizes", cmap(&[("", Value::Int(1))]))]),
            "invalid_format",
        ),
        (cmap(&[("extra", Value::Null)]), "invalid_key"),
    ] {
        assert_eq!(TierListing::decode(&cbor(&val)).unwrap_err().code(), code);
    }

    // WriterLease.
    assert_eq!(
        WriterLease::new("", 1, 2, "tok", None).unwrap_err().code(),
        "invalid_format"
    );
    assert_eq!(
        WriterLease::new("w1", 1, 2, "", None).unwrap_err().code(),
        "invalid_format"
    );
    let wl1 = WriterLease::new("w1", 1234, 9999, "tok-1", Some(555)).unwrap();
    assert_eq!(wl1.writer_id(), "w1");
    assert_eq!(wl1.pid(), 1234);
    assert_eq!(wl1.epoch_ns(), 9999);
    assert_eq!(wl1.token(), "tok-1");
    assert_eq!(wl1.proc_start(), Some(555));
    assert_eq!(WriterLease::decode(&wl1.encode()).unwrap(), wl1);

    let wl2 = WriterLease::new("w2", 1, 2, "tok-2", None).unwrap();
    assert_eq!(wl2.proc_start(), None);
    assert_eq!(WriterLease::decode(&wl2.encode()).unwrap(), wl2);

    assert_eq!(
        WriterLease::decode(&cbor(&Value::Int(0)))
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        WriterLease::decode(&cbor(&cmap(&[]))).unwrap_err().code(),
        "invalid_key"
    );
    assert_eq!(
        WriterLease::decode(&cbor(&cmap(&[("extra", Value::Null)])))
            .unwrap_err()
            .code(),
        "invalid_key"
    );

    // PrunedCut.
    assert_eq!(
        PrunedCut::new([1; 32], "", 10).unwrap_err().code(),
        "invalid_format"
    );
    let pc = PrunedCut::new([0xCC; 32], "main", 4242).unwrap();
    assert_eq!(pc.version_digest(), &[0xCC; 32]);
    assert_eq!(pc.namespace(), "main");
    assert_eq!(pc.pruned_at_ns(), 4242);
    assert_eq!(PrunedCut::decode(&pc.encode()).unwrap(), pc);
    assert_eq!(
        PrunedCut::decode(&cbor(&Value::Int(0))).unwrap_err().code(),
        "invalid_format"
    );
    assert_eq!(
        PrunedCut::decode(&cbor(&cmap(&[]))).unwrap_err().code(),
        "invalid_key"
    );
    assert_eq!(
        PrunedCut::decode(&cbor(&cmap(&[("extra", Value::Null)])))
            .unwrap_err()
            .code(),
        "invalid_key"
    );
}

#[test]
fn records_view_conflict_marker_record_and_stat_cache_all_branches() {
    let t_base = ConflictTerm::sized(EntryKind::Blob, 10, [0x01; 32]).unwrap();
    let t_left = ConflictTerm::sized(EntryKind::Blob, 12, [0x02; 32]).unwrap();
    let t_right = ConflictTerm::sized(EntryKind::Blob, 14, [0x03; 32]).unwrap();

    let vc_some = ViewConflict::new(
        vec![t_base.clone()],
        vec![t_left.clone(), t_right.clone()],
        Some([0x99; 32]),
    )
    .unwrap();
    assert_eq!(vc_some.removes().len(), 1);
    assert_eq!(vc_some.adds().len(), 2);
    assert_eq!(vc_some.marker_digest(), Some(&[0x99; 32]));

    let vc_none = ViewConflict::new(vec![], vec![t_left, t_right], None).unwrap();
    assert_eq!(vc_none.marker_digest(), None);

    // ViewMarker validations and roundtrips.
    assert_eq!(
        ViewMarker::new(
            "",
            [1; 32],
            [2; 16],
            view_settings(true, &[]),
            BTreeMap::new()
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );
    assert_eq!(
        ViewMarker::new(
            "v1",
            [1; 32],
            [2; 16],
            view_settings(true, &[""]),
            BTreeMap::new()
        )
        .unwrap_err()
        .code(),
        "invalid_path"
    );
    assert_eq!(
        ViewMarker::new(
            "v1",
            [1; 32],
            [2; 16],
            view_settings(true, &["b", "a"]),
            BTreeMap::new()
        )
        .unwrap_err()
        .code(),
        "unsorted_entries"
    );
    assert_eq!(
        ViewMarker::new(
            "v1",
            [1; 32],
            [2; 16],
            view_settings(true, &[]),
            BTreeMap::from([(String::new(), vc_none.clone())])
        )
        .unwrap_err()
        .code(),
        "invalid_path"
    );

    let vm_full = ViewMarker::new(
        "vid-1",
        [0x11; 32],
        [0x22; 16],
        view_settings(true, &["a", "src/lib.rs"]),
        BTreeMap::from([("a".into(), vc_some.clone()), ("b".into(), vc_none.clone())]),
    )
    .unwrap();
    assert_eq!(vm_full.view_id(), "vid-1");
    assert_eq!(vm_full.root(), &[0x11; 32]);
    assert_eq!(vm_full.store_id(), &[0x22; 16]);
    assert!(vm_full.writable());
    assert_eq!(vm_full.paths(), &["a", "src/lib.rs"]);
    assert_eq!(vm_full.conflicts().len(), 2);
    assert_eq!(ViewMarker::decode(&vm_full.encode()).unwrap(), vm_full);

    let mut settings = ViewSettings::new(false, Profile::Permissive);
    settings.materialize_sides = true;
    let vm_sides = ViewMarker::new("v", [0x11; 32], [0x22; 16], settings, BTreeMap::new()).unwrap();
    assert_eq!(vm_sides.profile(), Profile::Permissive);
    assert!(vm_sides.materialize_sides());
    assert_eq!(ViewMarker::decode(&vm_sides.encode()).unwrap(), vm_sides);

    let vm_min = ViewMarker::new(
        "vid-2",
        [0x11; 32],
        [0x22; 16],
        view_settings(false, &[]),
        BTreeMap::new(),
    )
    .unwrap();
    assert_eq!(ViewMarker::decode(&vm_min.encode()).unwrap(), vm_min);

    assert_eq!(
        ViewMarker::decode(&cbor(&Value::Int(0)))
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        ViewMarker::decode(&cbor(&cmap(&[]))).unwrap_err().code(),
        "invalid_key"
    );
    for (val, code) in [
        (cmap(&[("paths", Value::Int(1))]), "invalid_format"),
        (cmap(&[("profile", Value::Int(1))]), "invalid_format"),
        (
            cmap(&[("profile", Value::Text("other".into()))]),
            "unknown_profile",
        ),
        (
            cmap(&[("materialize_sides", Value::Int(1))]),
            "invalid_format",
        ),
        (cmap(&[("store_id", Value::Int(1))]), "invalid_format"),
        (
            cmap(&[("store_id", Value::Bytes(vec![1; 5]))]),
            "invalid_digest",
        ),
        (cmap(&[("writable", Value::Int(1))]), "invalid_format"),
        (cmap(&[("conflicts", Value::Int(1))]), "invalid_format"),
        (
            cmap(&[("conflicts", cmap(&[("", cmap(&[]))]))]),
            "invalid_path",
        ),
        (
            cmap(&[("conflicts", cmap(&[("f", Value::Int(1))]))]),
            "invalid_format",
        ),
        (
            cmap(&[(
                "conflicts",
                cmap(&[("f", cmap(&[("adds", Value::Int(1))]))]),
            )]),
            "invalid_format",
        ),
        (
            cmap(&[(
                "conflicts",
                cmap(&[("f", cmap(&[("removes", Value::Int(1))]))]),
            )]),
            "invalid_format",
        ),
        (
            cmap(&[("conflicts", cmap(&[("f", cmap(&[("extra", Value::Null)]))]))]),
            "invalid_key",
        ),
        (
            cmap(&[("conflicts", cmap(&[("f", cmap(&[]))]))]),
            "invalid_key",
        ),
        (cmap(&[("extra", Value::Null)]), "invalid_key"),
    ] {
        assert_eq!(ViewMarker::decode(&cbor(&val)).unwrap_err().code(), code);
    }

    // ViewRecord validations and roundtrips.
    let tree_d = Digest::from_array(Algorithm::Sha256, [0x55; 32]).unwrap();
    let vr_full = ViewRecord::new(
        "vid-1",
        "/tmp/checkout",
        tree_d,
        view_settings(true, &["src"]),
        BTreeMap::from([("src/lib.rs".into(), vc_some)]),
    )
    .unwrap();
    assert_eq!(vr_full.id(), "vid-1");
    assert_eq!(vr_full.at(), "/tmp/checkout");
    assert_eq!(vr_full.tree(), tree_d);
    assert!(vr_full.writable());
    assert_eq!(vr_full.paths(), &["src"]);
    assert_eq!(vr_full.conflicts().len(), 1);
    assert_eq!(
        ViewRecord::decode(&vr_full.encode(), Algorithm::Sha256).unwrap(),
        vr_full
    );

    let vr_min = ViewRecord::new(
        "v2",
        "/tmp/c2",
        tree_d,
        view_settings(false, &[]),
        BTreeMap::new(),
    )
    .unwrap();
    assert_eq!(
        ViewRecord::decode(&vr_min.encode(), Algorithm::Sha256).unwrap(),
        vr_min
    );

    assert_eq!(
        ViewRecord::decode(&cbor(&Value::Int(0)), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        ViewRecord::decode(&cbor(&cmap(&[])), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "invalid_key"
    );
    for (val, code) in [
        (cmap(&[("entries", Value::Array(vec![]))]), "invalid_key"),
        (cmap(&[("writable", Value::Int(1))]), "invalid_format"),
        (cmap(&[("extra", Value::Null)]), "invalid_key"),
    ] {
        assert_eq!(
            ViewRecord::decode(&cbor(&val), Algorithm::Sha256)
                .unwrap_err()
                .code(),
            code
        );
    }

    // StatCache::decode_lossy edge cases: non-array row skipped, wrong-arity returns None,
    // non-32-byte digest row skipped, and unknown top-level key skipped.
    let sc_skip_cases = cmap(&[
        (
            "entries",
            cmap(&[
                ("not_arr", Value::Int(7)),
                (
                    "short_digest",
                    Value::Array(vec![
                        Value::Int(1),
                        Value::Int(2),
                        Value::Int(3),
                        Value::Int(4),
                        Value::Bytes(vec![1, 2, 3]),
                        Value::Bool(true),
                    ]),
                ),
            ]),
        ),
        ("extra_field", Value::Text("ignored".into())),
        ("synced_at_ns", Value::Int(42)),
    ]);
    let parsed_sc = StatCache::decode_lossy(&cbor(&sc_skip_cases)).unwrap();
    assert_eq!(parsed_sc.synced_at_ns, 42);
    assert!(parsed_sc.entries.is_empty());

    let sc_bad_arity = cmap(&[
        (
            "entries",
            cmap(&[("bad", Value::Array(vec![Value::Int(1), Value::Int(2)]))]),
        ),
        ("synced_at_ns", Value::Int(42)),
    ]);
    assert!(StatCache::decode_lossy(&cbor(&sc_bad_arity)).is_none());
    let sc_bad_flag_bits = cmap(&[
        (
            "entries",
            cmap(&[(
                "bad_bits",
                Value::Array(vec![
                    Value::Int(1),
                    Value::Int(2),
                    Value::Int(3),
                    Value::Int(4),
                    b32(0x11),
                    Value::Int(4),
                ]),
            )]),
        ),
        ("synced_at_ns", Value::Int(42)),
    ]);
    assert!(StatCache::decode_lossy(&cbor(&sc_bad_flag_bits)).is_none());
    let sc_bad_flag_type = cmap(&[
        (
            "entries",
            cmap(&[(
                "bad_type",
                Value::Array(vec![
                    Value::Int(1),
                    Value::Int(2),
                    Value::Int(3),
                    Value::Int(4),
                    b32(0x11),
                    Value::Text("invalid".into()),
                ]),
            )]),
        ),
        ("synced_at_ns", Value::Int(42)),
    ]);
    assert!(StatCache::decode_lossy(&cbor(&sc_bad_flag_type)).is_none());
    assert!(StatCache::decode_lossy(&cbor(&Value::Array(vec![]))).is_none());
    assert!(StatCache::decode_lossy(&cbor(&cmap(&[]))).is_none());
}

#[test]
fn a_manifest_follows_the_rule_for_unknown_keys() {
    let plain = Manifest::new(
        Algorithm::Sha256,
        LAYOUT_VERSION,
        [7; 16],
        Some(Profile::Portable),
    )
    .unwrap();
    for (key, code) in [("opt_note", None), ("note", Some("invalid_key"))] {
        let value = Reader::new(&plain.encode()).read_value().unwrap();
        let mut map = value.into_map().unwrap();
        map.insert(key, Value::Int(1));
        let decoded = Manifest::decode(&cbor(&Value::Map(map)));
        match code {
            None => assert_eq!(decoded.unwrap(), plain),
            Some(code) => assert_eq!(decoded.unwrap_err().code(), code),
        }
    }
}

/// Settings of a portable view without sidecar files.
fn view_settings(writable: bool, paths: &[&str]) -> ViewSettings {
    let mut settings = ViewSettings::new(writable, Profile::Portable);
    settings.paths = paths.iter().map(|&p| p.to_owned()).collect();
    settings
}

#[test]
fn unicode_16_casefold_and_internal_codec_golden_vectors() {
    // ASCII, non-folding non-ASCII, 1-scalar fold, 2-scalar fold (`ß`, `İ`), and 3-scalar
    // fold (`ﬃ` -> `"ffi"`, `ΐ` -> `\u{03b9}\u{0308}\u{0301}`).
    assert!(char_changes_under_casefold('A'));
    assert!(!char_changes_under_casefold('a'));
    assert!(char_changes_under_casefold('ß'));
    assert!(char_changes_under_casefold('\u{FB03}'));
    assert!(char_changes_under_casefold('\u{1E900}'));
    assert!(!char_changes_under_casefold('é'));
    assert!(!char_changes_under_casefold('雪'));
    assert_eq!(
        casefold_str("AbC-ß-İ-\u{FB03}-é-雪-\u{1E900}"),
        "abc-ss-i\u{0307}-ffi-é-雪-\u{1E922}"
    );

    let vectors_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("spec")
        .join("vectors");
    let unhex = |hex: &str| -> Vec<u8> {
        (0..hex.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
            .collect()
    };

    let rec_doc: serde_json::Value =
        serde_json::from_str(&fs::read_to_string(vectors_dir.join("recipe.json")).unwrap())
            .unwrap();
    for case in rec_doc["refusals"].as_array().unwrap() {
        let err = Recipe::decode(&unhex(case["hex"].as_str().unwrap())).unwrap_err();
        assert_eq!(err.code(), case["code"].as_str().unwrap());
    }
    for case in rec_doc["cases"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let recipe = Recipe::decode(&raw).unwrap();
        assert_eq!(recipe.encode(), raw);
        assert_eq!(recipe.total_size(), case["total_size"].as_u64().unwrap());
    }

    let records_doc: serde_json::Value =
        serde_json::from_str(&fs::read_to_string(vectors_dir.join("records.json")).unwrap())
            .unwrap();
    for case in records_doc["refusals"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let kind = case["kind"].as_str().unwrap();
        let err = match kind {
            "tombstone" => Tombstone::decode(&raw).unwrap_err(),
            "listing" => TierListing::decode(&raw).unwrap_err(),
            "lease" => WriterLease::decode(&raw).unwrap_err(),
            "pruned" => PrunedCut::decode(&raw).unwrap_err(),
            "view_record" => ViewRecord::decode(&raw, Algorithm::Sha256).unwrap_err(),
            other => {
                assert_eq!(other, "view_marker");
                ViewMarker::decode(&raw).unwrap_err()
            }
        };
        assert_eq!(
            err.code(),
            case["code"].as_str().unwrap(),
            "{}",
            case["name"]
        );
    }
    for case in records_doc["cases"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let kind = case["kind"].as_str().unwrap();
        let reencoded = match kind {
            "tombstone" => Tombstone::decode(&raw).unwrap().encode(),
            "listing" => TierListing::decode(&raw).unwrap().encode(),
            "lease" => WriterLease::decode(&raw).unwrap().encode(),
            "pruned" => PrunedCut::decode(&raw).unwrap().encode(),
            "view_record" => ViewRecord::decode(&raw, Algorithm::Sha256)
                .unwrap()
                .encode(),
            other => {
                assert_eq!(other, "view_marker");
                ViewMarker::decode(&raw).unwrap().encode()
            }
        };
        // An optional key that a reader does not know is not written again.
        let expected = match case.get("reencoded") {
            Some(hex) => unhex(hex.as_str().unwrap()),
            None => raw,
        };
        assert_eq!(reencoded, expected, "{}", case["name"]);
    }

    #[cfg(feature = "blake3")]
    {
        let mut st = Blake3OutboardState::new();
        st.update(&[0x11; BAO_CHUNK_LEN]);
        st.update(&[0x22; 10]);
        st.update(&[0x33; 20]);
        let mut whole = vec![0x11; BAO_CHUNK_LEN];
        whole.extend_from_slice(&[0x22; 10]);
        whole.extend_from_slice(&[0x33; 20]);
        let (root_a, ob_a) = st.finalize();
        let (root_b, ob_b) = build_bao_outboard(&whole);
        assert_eq!((root_a, ob_a), (root_b, ob_b));
    }
}

#[test]
fn compression_pack_tier_http_and_tree_boundary_refusals() {
    // 1. Pure zstd frame header window & bounded delta limits.
    assert_eq!(
        compression::check_zstd_frame_window(&[0x28, 0xB5, 0x2F, 0xFD], 1024)
            .unwrap_err()
            .code(),
        "compression_error"
    );
    assert_eq!(
        compression::check_zstd_frame_window(&[0x28, 0xB5, 0x2F, 0xFD, 0x08], 1024)
            .unwrap_err()
            .code(),
        "compression_error"
    );
    assert_eq!(
        compression::check_zstd_frame_window(&[0x28, 0xB5, 0x2F, 0xFD, 0x00, 0xFF], 1 << 26)
            .unwrap_err()
            .code(),
        "compression_error"
    );

    let golden_zstd_frame: &[u8] = &[
        0x28, 0xB5, 0x2F, 0xFD, 0x20, 0x22, 0x11, 0x01, 0x00, b's', b't', b'r', b'o', b'n', b'g',
        b'r', b'o', b'o', b'm', b'-', b'w', b'a', b's', b'm', b'-', b'z', b's', b't', b'd', b'-',
        b'g', b'o', b'l', b'd', b'e', b'n', b'-', b'v', b'e', b'c', b't', b'o', b'r',
    ];
    assert_eq!(
        compression::decompress_zstd_delta_pure_bounded(golden_zstd_frame, b"prefix", 10)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );

    #[cfg(feature = "zstd")]
    {
        let delta_frame =
            compress_zstd_delta(b"delta-payload-exceeding-ten-bytes", b"delta-prefix", 3).unwrap();
        assert_eq!(
            compression::decompress_zstd_delta_bounded(&delta_frame, b"delta-prefix", 10)
                .unwrap_err()
                .code(),
            "size_mismatch"
        );
    }

    // 2. Pack reference chain cycle/depth checks, bounded payload sizing, and thin external error propagation.
    let cyc_a = PackInputEntry::new(
        [0xA1; 32],
        golden_zstd_frame.to_vec(),
        34,
        KIND_HINT_BLOB,
        Encoding::ZstdDelta,
        Some([0xA2; 32]),
        0,
    )
    .unwrap();
    let cyc_b = PackInputEntry::new(
        [0xA2; 32],
        golden_zstd_frame.to_vec(),
        34,
        KIND_HINT_BLOB,
        Encoding::ZstdDelta,
        Some([0xA1; 32]),
        0,
    )
    .unwrap();
    assert_eq!(
        validate_pack_ref_depths(&[cyc_a, cyc_b])
            .unwrap_err()
            .code(),
        "max_depth"
    );

    let mut deep_chain = Vec::new();
    deep_chain.push(PackInputEntry::plain([0u8; 32], b"base".to_vec(), KIND_HINT_BLOB).unwrap());
    for step in 1..=(MAX_PACK_REF_DEPTH as u8 + 2) {
        deep_chain.push(
            PackInputEntry::new(
                [step; 32],
                golden_zstd_frame.to_vec(),
                34,
                KIND_HINT_BLOB,
                Encoding::ZstdDelta,
                Some([step - 1; 32]),
                0,
            )
            .unwrap(),
        );
    }
    assert_eq!(
        validate_pack_ref_depths(&deep_chain).unwrap_err().code(),
        "max_depth"
    );

    assert_eq!(
        decompress_pack_payload_bounded(Encoding::Plain, 64, &[0u8; 64], None, 32)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        decompress_pack_payload_bounded(Encoding::Zstd, 50, golden_zstd_frame, None, 1024)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );

    let thin_plain = b"strongroom-wasm-zstd-golden-vector";
    let thin_digest = compute_digest_bytes(thin_plain, Algorithm::Sha256).unwrap();
    let ext_base_plain = b"external-base-bytes";
    let ext_base_digest = compute_digest_bytes(ext_base_plain, Algorithm::Sha256).unwrap();
    let thin_entry = PackInputEntry::new(
        thin_digest,
        golden_zstd_frame.to_vec(),
        thin_plain.len() as u64,
        KIND_HINT_BLOB,
        Encoding::ZstdDelta,
        Some(ext_base_digest),
        0,
    )
    .unwrap();
    let (thin_pack, _, _) =
        build_wire_pack_with_rows(&[thin_entry], PACK_FLAG_THIN, Algorithm::Sha256).unwrap();

    let mut decoded_count = 0usize;
    let mut on_decoded = |entry: &DecodedWirePackEntry| -> Result<()> {
        assert_eq!(entry.plain, thin_plain);
        decoded_count += 1;
        Ok(())
    };
    let mut ok_resolver = |_d: &[u8; 32]| -> Result<Vec<u8>> { Ok(ext_base_plain.to_vec()) };
    let summary = stream_wire_pack(
        &thin_pack,
        Algorithm::Sha256,
        DEFAULT_MAX_PACK_ENTRY_BYTES,
        Some(&mut ok_resolver),
        &mut on_decoded,
    )
    .unwrap();
    assert_eq!(summary.idx_rows.len(), 1);

    let mut err_resolver = |_d: &[u8; 32]| -> Result<Vec<u8>> {
        Err(StoreError::Integrity {
            message: "corrupt external base".to_owned(),
        })
    };
    assert_eq!(
        stream_wire_pack(
            &thin_pack,
            Algorithm::Sha256,
            DEFAULT_MAX_PACK_ENTRY_BYTES,
            Some(&mut err_resolver),
            &mut on_decoded,
        )
        .err()
        .unwrap()
        .code(),
        "digest_mismatch"
    );
    assert_eq!(decoded_count, 1);

    // 3. TreeEntry::chunked_executable constructor.
    let ce = TreeEntry::chunked_executable("run.sh", 8192, [0x77; 32]).unwrap();
    assert_eq!(ce.kind(), EntryKind::ChunkedExecutable);
    assert_eq!(ce.size(), 8192);

    // 4. HttpTier read-only CAS refusal without opening sockets.
    #[cfg(feature = "http")]
    {
        let http_tier = HttpTier::new("http://127.0.0.1:9", &HttpTierOptions::default()).unwrap();
        assert_eq!(
            http_tier
                .cas("refs/main", None, &[0x11; 32], None)
                .unwrap_err()
                .code(),
            "policy_denied"
        );
    }

    // 5. URL scheme helper, LocalTier UTF-8 / CAS edges, MemoryTier sparse edges, and FakeTier CAS.
    assert!(!has_url_scheme("://missing-scheme"));
    assert_eq!(
        os_str_to_utf8(std::ffi::OsStr::new("ok.pack"), Path::new("/tmp/ok.pack")).unwrap(),
        "ok.pack"
    );
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        let bad_os = std::ffi::OsStr::from_bytes(b"\xff\xfe");
        assert_eq!(
            os_str_to_utf8(bad_os, Path::new("/tmp/bad"))
                .unwrap_err()
                .code(),
            "invalid_utf8"
        );
    }

    let tmp = make_temp_dir("local_tier_cas");
    let local = LocalTier::new(&tmp, DurabilityMode::None, false);
    local.put("objects/a.bin", b"payload", false, None).unwrap();
    assert_eq!(local.list("", None).unwrap().len(), 1);
    assert!(
        !local
            .cas("refs/main", Some(b"absent"), b"v1", None)
            .unwrap()
    );
    assert!(local.cas("refs/main", None, b"v1", None).unwrap());
    assert!(!local.cas("refs/main", None, b"v2", None).unwrap());
    assert!(local.cas("refs/main", Some(b"v1"), b"v2", None).unwrap());
    fs::create_dir_all(tmp.join("refs").join("dir_collision")).unwrap();
    assert_eq!(
        local
            .cas("refs/dir_collision", None, b"v1", None)
            .unwrap_err()
            .code(),
        "io"
    );
    let _ = fs::remove_dir_all(&tmp);

    let mem = MemoryTier::default();
    assert!(format!("{mem:?}").contains("MemoryTier"));
    mem.seed_range("empty.bin", 0, 0, Vec::new()).unwrap();
    assert_eq!(mem.get("empty.bin", None).unwrap(), b"");
    mem.seed_range("whole.bin", 0, 5, b"hello".to_vec())
        .unwrap();
    assert_eq!(mem.get("whole.bin", None).unwrap(), b"hello");

    mem.seed_range("holes.bin", 100, 300, b"mid1".to_vec())
        .unwrap();
    mem.seed_range("holes.bin", 200, 300, b"mid2".to_vec())
        .unwrap();
    mem.seed_range("holes.bin", 10, 300, b"head".to_vec())
        .unwrap();
    assert_eq!(mem.get_range("holes.bin", 10, 4, None).unwrap(), b"head");
    assert_eq!(mem.get_range("holes.bin", 100, 4, None).unwrap(), b"mid1");
    assert_eq!(mem.get_range("holes.bin", 200, 4, None).unwrap(), b"mid2");
    assert_eq!(
        mem.get("holes.bin", None).unwrap_err().code(),
        "object_missing"
    );
    assert_eq!(
        mem.cas("holes.bin", None, b"replace", None)
            .unwrap_err()
            .code(),
        "object_missing"
    );
    assert_eq!(
        mem.seed_range("holes.bin", 0, 999, vec![b'X'])
            .unwrap_err()
            .code(),
        "size_mismatch"
    );
    assert_eq!(
        mem.seed_range("ovf.bin", u64::MAX, u64::MAX, vec![1])
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        mem.seed_range("oob.bin", 6, 8, vec![1, 2, 3])
            .unwrap_err()
            .code(),
        "out_of_range"
    );

    mem.seed("full.bin", b"abcdef".to_vec()).unwrap();
    assert_eq!(
        mem.seed_range("full.bin", 0, 99, vec![b'X'])
            .unwrap_err()
            .code(),
        "size_mismatch"
    );
    mem.seed_range("full.bin", 2, 6, b"CD".to_vec()).unwrap();
    assert_eq!(mem.get("full.bin", None).unwrap(), b"abCDef");

    let restricted = MemoryTier::with_capabilities(TierCapabilities {
        conditional_put: false,
        cas: false,
        list_prefix: false,
        ..TierCapabilities::default()
    });
    assert_eq!(
        restricted.list("", None).unwrap_err().code(),
        "policy_denied"
    );
    assert_eq!(
        restricted.put("k", b"v", true, None).unwrap_err().code(),
        "policy_denied"
    );
    assert_eq!(
        restricted.cas("k", None, b"v", None).unwrap_err().code(),
        "policy_denied"
    );

    let fake = FakeTier::default();
    fake.memory().seed("refs/x", b"v1".to_vec()).unwrap();
    assert!(fake.cas("refs/x", Some(b"v1"), b"v2", None).unwrap());
    assert_eq!(fake.stats().cas, 1);
    assert_eq!(
        fake.cas("../bad", None, b"v", None).unwrap_err().code(),
        "invalid_path"
    );
    fake.inject_policy_denied("refs/x", 403);
    assert_eq!(
        fake.cas("refs/x", Some(b"v2"), b"v3", None)
            .unwrap_err()
            .code(),
        "policy_denied"
    );
}

/// A step is linear in its 12 input bytes when every table is. Then it is right for every
/// input if it is right for every single bit.
#[test]
fn eight_crc32c_bytes_at_once_equal_eight_single_steps() {
    assert_eq!(&digest::make_crc32c_tables(), digest::CRC32C_TABLES);
    for table in digest::CRC32C_TABLES {
        for (i, value) in table.iter().enumerate() {
            let bits = (0..8).filter(|bit| i >> bit & 1 == 1);
            assert_eq!(*value, bits.fold(0, |sum, bit| sum ^ table[1 << bit]));
        }
    }
    let single = |crc, word: [u8; 8]| word.into_iter().fold(crc, digest::crc32c_table_step);
    for bit in 0..32 {
        let crc = 1u32 << bit;
        assert_eq!(digest::crc32c_word_step(crc, &[0; 8]), single(crc, [0; 8]));
    }
    for bit in 0..64 {
        let word = (1u64 << bit).to_le_bytes();
        assert_eq!(digest::crc32c_word_step(0, &word), single(0, word));
    }

    let data: Vec<u8> = (0..100u32).map(|i| (i * 37 % 251) as u8).collect();
    for len in 0..data.len() {
        let single = data[..len]
            .iter()
            .fold(u32::MAX, |crc, byte| digest::crc32c_table_step(crc, *byte));
        assert_eq!(crc32c(&data[..len]), !single, "{len} bytes");
    }
}
