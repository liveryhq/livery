//! Comprehensive unit and loopback tests covering `compression`, `pack`, `midx`, `tier`,
//! `http`, and `objects`.

use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::io::{self, Cursor, Read};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Barrier, Mutex};
use std::thread;
use std::time::Duration;

use livery_cbor::Writer;
use livery_os::remove_sealed_all;

use super::*;
use crate::digest::{hex_decode_exact, hex_encode};
use crate::tier::{HttpOrigin, ParsedHttpUrl, checked_range_len, filter_redirect_headers};

static COV_TMP_SEQ: AtomicU64 = AtomicU64::new(1);

struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Self {
        let id = COV_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let path = std::env::temp_dir().join(format!(
            "livery-sr-engine-{label}-{}-{id}",
            std::process::id()
        ));
        let _ = remove_sealed_all(&path);
        fs::create_dir_all(&path).expect("create temp dir");
        Self(path)
    }

    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = remove_sealed_all(&self.0);
    }
}

fn with_sha256_trailer(mut body: Vec<u8>) -> Vec<u8> {
    let trailer = compute_digest_bytes(&body, Algorithm::Sha256).expect("sha256");
    body.extend_from_slice(&trailer);
    body
}

struct FailingReader {
    prefix: Vec<u8>,
    offset: usize,
}

impl FailingReader {
    fn new(prefix: Vec<u8>) -> Self {
        Self { prefix, offset: 0 }
    }
}

impl Read for FailingReader {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.offset < self.prefix.len() {
            let avail = self.prefix.len() - self.offset;
            let take = avail.min(buf.len());
            buf[..take].copy_from_slice(&self.prefix[self.offset..self.offset + take]);
            self.offset += take;
            return Ok(take);
        }
        Err(io::Error::other("injected stream read error"))
    }
}

#[derive(Clone)]
enum ScriptedOp {
    PolicyDenied,
    Unreachable,
    Missing,
    Integrity,
    StoreErr,
}

impl ScriptedOp {
    fn into_err(self) -> StoreError {
        match self {
            Self::PolicyDenied => StoreError::PolicyDenied {
                status: Some(403),
                message: "scripted policy denied".to_owned(),
            },
            Self::Unreachable => StoreError::Unreachable {
                status: Some(503),
                message: "scripted unreachable".to_owned(),
            },
            Self::Missing => StoreError::MissingObject {
                message: "scripted missing".to_owned(),
            },
            Self::Integrity => StoreError::Integrity {
                message: "scripted integrity".to_owned(),
            },
            Self::StoreErr => StoreError::Store {
                message: "scripted store error".to_owned(),
            },
        }
    }
}

struct ScriptedTierBackend {
    caps: TierCapabilities,
    objects: Mutex<BTreeMap<String, Vec<u8>>>,
    list_fault: Mutex<Option<ScriptedOp>>,
    get_faults: Mutex<HashMap<String, ScriptedOp>>,
    range_faults: Mutex<HashMap<String, ScriptedOp>>,
    head_faults: Mutex<HashMap<String, ScriptedOp>>,
    short_range: Mutex<bool>,
}

impl ScriptedTierBackend {
    fn new(caps: TierCapabilities) -> Self {
        Self {
            caps,
            objects: Mutex::new(BTreeMap::new()),
            list_fault: Mutex::new(None),
            get_faults: Mutex::new(HashMap::new()),
            range_faults: Mutex::new(HashMap::new()),
            head_faults: Mutex::new(HashMap::new()),
            short_range: Mutex::new(false),
        }
    }

    fn insert(&self, key: impl Into<String>, data: Vec<u8>) {
        self.objects.lock().unwrap().insert(key.into(), data);
    }
}

impl TierBackend for ScriptedTierBackend {
    fn capabilities(&self) -> TierCapabilities {
        self.caps
    }

    fn get(&self, key: &str, _grant: Option<&Grant>) -> Result<Vec<u8>> {
        if let Some(op) = self.get_faults.lock().unwrap().get(key).cloned() {
            return Err(op.into_err());
        }
        self.objects
            .lock()
            .unwrap()
            .get(key)
            .cloned()
            .ok_or_else(|| StoreError::MissingObject {
                message: format!("absent {key}"),
            })
    }

    fn get_range(
        &self,
        key: &str,
        offset: u64,
        length: u64,
        _grant: Option<&Grant>,
    ) -> Result<Vec<u8>> {
        if let Some(op) = self.range_faults.lock().unwrap().get(key).cloned() {
            return Err(op.into_err());
        }
        if *self.short_range.lock().unwrap() {
            return Ok(Vec::new());
        }
        let data = self
            .objects
            .lock()
            .unwrap()
            .get(key)
            .cloned()
            .ok_or_else(|| StoreError::MissingObject {
                message: format!("absent {key}"),
            })?;
        let start = usize::try_from(offset).unwrap_or(usize::MAX);
        let len = usize::try_from(length).unwrap_or(usize::MAX);
        if start.saturating_add(len) > data.len() {
            return Err(StoreError::Integrity {
                message: "short scripted range".to_owned(),
            });
        }
        Ok(data[start..start + len].to_vec())
    }

    fn head(&self, key: &str, _grant: Option<&Grant>) -> Result<ObjectMeta> {
        if let Some(op) = self.head_faults.lock().unwrap().get(key).cloned() {
            return Err(op.into_err());
        }
        let objs = self.objects.lock().unwrap();
        let data = objs.get(key).ok_or_else(|| StoreError::MissingObject {
            message: format!("absent {key}"),
        })?;
        Ok(ObjectMeta::new(key, data.len() as u64))
    }

    fn list(&self, prefix: &str, _grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        if let Some(op) = self.list_fault.lock().unwrap().clone() {
            return Err(op.into_err());
        }
        Ok(self
            .objects
            .lock()
            .unwrap()
            .iter()
            .filter(|(k, _)| k.starts_with(prefix))
            .map(|(k, v)| ObjectMeta::new(k.clone(), v.len() as u64))
            .collect())
    }

    fn put(
        &self,
        key: &str,
        data: &[u8],
        if_none_match: bool,
        _grant: Option<&Grant>,
    ) -> Result<bool> {
        let mut objs = self.objects.lock().unwrap();
        if if_none_match && objs.contains_key(key) {
            return Ok(false);
        }
        objs.insert(key.to_owned(), data.to_vec());
        Ok(true)
    }

    fn cas(
        &self,
        key: &str,
        expected: Option<&[u8]>,
        new_data: &[u8],
        _grant: Option<&Grant>,
    ) -> Result<bool> {
        let mut objs = self.objects.lock().unwrap();
        match (objs.get(key).map(Vec::as_slice), expected) {
            (None, None) => {
                objs.insert(key.to_owned(), new_data.to_vec());
                Ok(true)
            }
            (Some(cur), Some(exp)) if cur == exp => {
                objs.insert(key.to_owned(), new_data.to_vec());
                Ok(true)
            }
            _ => Ok(false),
        }
    }

    fn remove(&self, key: &str, _grant: Option<&Grant>) -> Result<()> {
        self.objects.lock().unwrap().remove(key);
        Ok(())
    }

    fn local_path(&self, _key: &str) -> Result<Option<PathBuf>> {
        Ok(None)
    }
}

#[test]
fn compression_encodings_dicts_deltas_and_errors() {
    clear_compression_caches();

    assert_eq!(Encoding::default(), Encoding::Plain);
    let cases = [
        (0u8, Encoding::Plain, "plain", false),
        (1u8, Encoding::Zstd, "zstd", false),
        (2u8, Encoding::ZstdDict, "zstd_dict", true),
        (3u8, Encoding::ZstdDelta, "zstd_delta", true),
    ];
    for (raw, expected, name, req_ref) in cases {
        let parsed = Encoding::from_u8(raw).unwrap();
        assert_eq!(parsed, expected);
        assert_eq!(parsed.to_u8(), raw);
        assert_eq!(parsed.as_str(), name);
        assert_eq!(parsed.to_string(), name);
        assert_eq!(parsed.requires_ref(), req_ref);
    }
    assert_eq!(Encoding::from_u8(4).unwrap_err().code(), "unknown_encoding");
    assert_eq!(
        Encoding::from_u8_with_kind(9, FormatErrorKind::UnknownKind)
            .unwrap_err()
            .code(),
        "unknown_kind"
    );

    // Bypass & standalone zstd.
    assert_eq!(
        compress_with_bypass(b"", 3, 5).unwrap(),
        (Encoding::Plain, Vec::new())
    );
    let (enc_tiny, body_tiny) = compress_default_bypass(b"tiny").unwrap();
    assert_eq!(enc_tiny, Encoding::Plain);
    assert_eq!(body_tiny, b"tiny");

    let rep = vec![b'R'; 2048];
    let (enc_zstd, body_zstd) = compress_default_bypass(&rep).unwrap();
    assert_eq!(enc_zstd, Encoding::Zstd);
    assert_eq!(decompress_zstd(&body_zstd).unwrap(), rep);
    assert_eq!(
        decompress_zstd(b"not-a-valid-zstd-frame")
            .unwrap_err()
            .code(),
        "compression_error"
    );

    // Dictionary training error paths & cache hit paths.
    let empty_samples: [&[u8]; 0] = [];
    assert_eq!(
        train_dictionary(&empty_samples, 1024).unwrap_err().code(),
        "empty_collection"
    );
    assert_eq!(
        train_dictionary(&[b"sample".as_slice()], 0)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        train_dictionary(&[b"x".as_slice()], 16).unwrap_err().code(),
        "compression_error"
    );

    let samples: Vec<Vec<u8>> = (0..40u32)
        .map(|i| {
            format!(
                "{{\"record\":{i},\"kind\":\"strongroom-entry\",\"shared_prefix\":\"abcdef0123456789\"}}"
            )
            .into_bytes()
        })
        .collect();
    let dict = train_dictionary(&samples, 2048).unwrap();
    let c1 = compress_zstd_dict(&samples[0], &dict, 3).unwrap();
    let c2 = compress_zstd_dict(&samples[1], &dict, 3).unwrap();
    assert_eq!(decompress_zstd_dict(&c1, &dict).unwrap(), samples[0]);
    assert_eq!(decompress_zstd_dict(&c2, &dict).unwrap(), samples[1]);
    assert_eq!(
        decompress_zstd_dict(b"corrupt-dict-frame", &dict)
            .unwrap_err()
            .code(),
        "compression_error"
    );
    clear_compression_caches();

    // Raw-prefix delta compression: multi-chunk, empty, corrupt, and truncated stream.
    let base: Vec<u8> = (0..45_000u32).map(|i| ((i * 7 + 1) & 0xFF) as u8).collect();
    let mut target = base.clone();
    target[20_000] ^= 0x55;
    target.extend_from_slice(b"-extra-delta-tail");

    let delta = compress_zstd_delta(&target, &base, 3).unwrap();
    assert_eq!(decompress_zstd_delta(&delta, &base).unwrap(), target);
    assert_eq!(
        decompress_zstd_delta(b"", &base).unwrap_err().code(),
        "compression_error"
    );
    assert_eq!(
        decompress_zstd_delta(b"invalid-delta-bytes", &base)
            .unwrap_err()
            .code(),
        "compression_error"
    );
    let truncated_delta = &delta[..delta.len() - 2];
    assert_eq!(
        decompress_zstd_delta(truncated_delta, &base)
            .unwrap_err()
            .code(),
        "compression_error"
    );
}

#[test]
fn midx_records_build_decode_and_vlog_refusals() {
    let d0 = [0x00; DIGEST_SIZE];
    let d1 = [0x42; DIGEST_SIZE];
    let d2 = [0xFF; DIGEST_SIZE];

    assert_eq!(
        MidxRecord::new(d0, LOOSE_PACK_ID, 5, 6, 0, 0)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );
    assert_eq!(
        MidxRecord::new(d0, 1, 16, 10, 0, 1).unwrap_err().code(),
        "unsupported_flags"
    );

    let r_loose = MidxRecord::loose(d0, 99, 1);
    assert_eq!(r_loose.digest(), &d0);
    assert_eq!(r_loose.pack_id(), LOOSE_PACK_ID);
    assert_eq!(r_loose.offset_or_size(), 99);
    assert_eq!(r_loose.plain_size(), 99);
    assert_eq!(r_loose.kind_hint(), 1);
    assert_eq!(r_loose.flags(), 0);

    // Empty midx.
    let empty_names: [&str; 0] = [];
    let empty_bytes = build_midx(&empty_names, &[], Algorithm::Sha256).unwrap();
    let empty_midx = decode_midx(&empty_bytes, Algorithm::Sha256).unwrap();
    assert!(empty_midx.is_empty());
    assert_eq!(empty_midx.len(), 0);
    assert_eq!(empty_midx.fanout()[255], 0);
    assert!(empty_midx.pack_names().is_empty());
    assert!(empty_midx.digests().is_empty());
    assert_eq!(empty_midx.ordinal(&d0), None);
    assert_eq!(empty_midx.record_at(0), None);
    assert_eq!(empty_midx.lookup(&d0), None);

    // Populated midx across buckets 0x00, 0x42, 0xFF.
    let r_pack1 = MidxRecord::new(d1, 1, 64, 128, 0, 0).unwrap();
    let r_pack2 = MidxRecord::new(d2, 1, 256, 512, 1, 0).unwrap();
    let populated_bytes = build_midx(
        &["aa.pack"],
        &[r_pack2, r_loose, r_pack1],
        Algorithm::Sha256,
    )
    .unwrap();
    let populated = decode_midx(&populated_bytes, Algorithm::Sha256).unwrap();
    assert!(!populated.is_empty());
    assert_eq!(populated.len(), 3);
    assert_eq!(populated.ordinal(&d0), Some(0));
    assert_eq!(populated.ordinal(&d1), Some(1));
    assert_eq!(populated.ordinal(&d2), Some(2));
    assert_eq!(populated.lookup(&d1), Some(r_pack1));
    assert_eq!(populated.iter().count(), 3);

    // More packs than fit in 16 bits.
    let many_names: Vec<String> = (0..70_000).map(|i| format!("{i}.pack")).collect();
    let in_last = MidxRecord::new(d1, 70_000, 16, 1, 0, 0).unwrap();
    let many_bytes = build_midx(&many_names, &[in_last], Algorithm::Sha256).unwrap();
    let many = decode_midx(&many_bytes, Algorithm::Sha256).unwrap();
    assert_eq!(many.pack_names(), many_names);
    assert_eq!(many.lookup(&d1), Some(in_last));

    // `build_midx` refusals.
    assert_eq!(
        build_midx(&[""], &[], Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    let huge_name = "p".repeat(65_536);
    assert_eq!(
        build_midx(&[huge_name.as_str()], &[], Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    let bad_pid = MidxRecord::new(d1, 2, 16, 10, 0, 0).unwrap();
    assert_eq!(
        build_midx(&["only.pack"], &[bad_pid], Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        build_midx(&["only.pack"], &[r_pack1, r_pack1], Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "duplicate_entry"
    );

    // `decode_midx` structural refusal matrix.
    assert_eq!(
        decode_midx(&[0u8; 10], Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );
    let mut bad_trailer = empty_bytes.clone();
    let last_idx = bad_trailer.len() - 1;
    bad_trailer[last_idx] ^= 0x01;
    assert_eq!(
        decode_midx(&bad_trailer, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "trailer_mismatch"
    );

    let mut bad_magic = empty_bytes[..empty_bytes.len() - DIGEST_SIZE].to_vec();
    bad_magic[0] = b'X';
    assert_eq!(
        decode_midx(&with_sha256_trailer(bad_magic), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "bad_magic"
    );

    // A pack count far beyond the file's length is refused, without allocating for it.
    let mut huge_count = empty_bytes[..empty_bytes.len() - DIGEST_SIZE].to_vec();
    huge_count[8..12].copy_from_slice(&u32::MAX.to_be_bytes());
    assert_eq!(
        decode_midx(&with_sha256_trailer(huge_count), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );

    // Truncated pack name length (`pack_count = 1`, no bytes after header).
    let mut trunc_plen = Vec::new();
    trunc_plen.extend_from_slice(MAGIC_MIDX);
    trunc_plen.extend_from_slice(&0u16.to_be_bytes());
    trunc_plen.extend_from_slice(&1u16.to_be_bytes());
    trunc_plen.extend_from_slice(&0u32.to_be_bytes());
    assert_eq!(
        decode_midx(&with_sha256_trailer(trunc_plen), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );

    // Empty pack name (`name_len = 0`).
    let mut empty_pname = Vec::new();
    empty_pname.extend_from_slice(MAGIC_MIDX);
    empty_pname.extend_from_slice(&0u16.to_be_bytes());
    empty_pname.extend_from_slice(&1u16.to_be_bytes());
    empty_pname.extend_from_slice(&0u32.to_be_bytes());
    empty_pname.extend_from_slice(&0u16.to_be_bytes());
    assert_eq!(
        decode_midx(&with_sha256_trailer(empty_pname), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );

    // Invalid UTF-8 pack name.
    let mut non_utf8_pname = Vec::new();
    non_utf8_pname.extend_from_slice(MAGIC_MIDX);
    non_utf8_pname.extend_from_slice(&0u16.to_be_bytes());
    non_utf8_pname.extend_from_slice(&1u16.to_be_bytes());
    non_utf8_pname.extend_from_slice(&0u32.to_be_bytes());
    non_utf8_pname.extend_from_slice(&2u16.to_be_bytes());
    non_utf8_pname.extend_from_slice(&[0xFF, 0xFE]);
    assert_eq!(
        decode_midx(&with_sha256_trailer(non_utf8_pname), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "invalid_utf8"
    );

    // Truncated fanout table.
    let mut trunc_fanout = Vec::new();
    trunc_fanout.extend_from_slice(MAGIC_MIDX);
    trunc_fanout.extend_from_slice(&0u16.to_be_bytes());
    trunc_fanout.extend_from_slice(&0u16.to_be_bytes());
    trunc_fanout.extend_from_slice(&0u32.to_be_bytes());
    trunc_fanout.extend_from_slice(&[0u8; 32]);
    assert_eq!(
        decode_midx(&with_sha256_trailer(trunc_fanout), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );

    // Non-monotonic fanout table.
    let mut non_mono = empty_bytes[..empty_bytes.len() - DIGEST_SIZE].to_vec();
    non_mono[MIDX_HEADER_SIZE..MIDX_HEADER_SIZE + 4].copy_from_slice(&2u32.to_be_bytes());
    non_mono[MIDX_HEADER_SIZE + 4..MIDX_HEADER_SIZE + 8].copy_from_slice(&1u32.to_be_bytes());
    assert_eq!(
        decode_midx(&with_sha256_trailer(non_mono), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsorted_entries"
    );

    // Final fanout != entry_count.
    let mut fanout_mismatch = empty_bytes[..empty_bytes.len() - DIGEST_SIZE].to_vec();
    fanout_mismatch[12..16].copy_from_slice(&1u32.to_be_bytes());
    assert_eq!(
        decode_midx(&with_sha256_trailer(fanout_mismatch), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );

    // Body length mismatch.
    let mut len_mismatch = populated_bytes[..populated_bytes.len() - DIGEST_SIZE].to_vec();
    len_mismatch.extend_from_slice(&[0u8; 8]);
    assert_eq!(
        decode_midx(&with_sha256_trailer(len_mismatch), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );

    // Unsorted digests in `decode_midx`.
    let mut unsorted_midx = populated_bytes[..populated_bytes.len() - DIGEST_SIZE].to_vec();
    let names_len = 2 + "aa.pack".len();
    let d_off = MIDX_HEADER_SIZE + names_len + FANOUT_BYTES;
    unsorted_midx[d_off..d_off + DIGEST_SIZE].copy_from_slice(&d2);
    unsorted_midx[d_off + DIGEST_SIZE..d_off + 2 * DIGEST_SIZE].copy_from_slice(&d0);
    assert_eq!(
        decode_midx(&with_sha256_trailer(unsorted_midx), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsorted_entries"
    );

    // Invalid row flags / reserved bits.
    let mut bad_row_flags = populated_bytes[..populated_bytes.len() - DIGEST_SIZE].to_vec();
    let rows_off = d_off + 3 * DIGEST_SIZE;
    bad_row_flags[rows_off + 21] = 1;
    assert_eq!(
        decode_midx(&with_sha256_trailer(bad_row_flags), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );

    // Loose row with `offset_or_size != plain_size` (row 0 is `d0` loose).
    let mut bad_loose_row = populated_bytes[..populated_bytes.len() - DIGEST_SIZE].to_vec();
    bad_loose_row[rows_off + 4..rows_off + 12].copy_from_slice(&777u64.to_be_bytes());
    assert_eq!(
        decode_midx(&with_sha256_trailer(bad_loose_row), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );

    // `verified.log` record & stream corruption handling.
    let rec1 = encode_verified_log_entry(&d1, 100, 0);
    let mut rec_bad = encode_verified_log_entry(&d2, 200, 1);
    rec_bad[44] ^= 0xFF;
    assert_eq!(decode_verified_log_record(&rec1), Some((d1, 100, 0)));
    assert_eq!(decode_verified_log_record(&rec_bad), None);

    let mut vlog_stream = Vec::new();
    vlog_stream.extend_from_slice(&rec1);
    vlog_stream.extend_from_slice(&rec_bad);
    vlog_stream.extend_from_slice(&rec1);
    let parsed_log = decode_verified_log(&vlog_stream);
    assert_eq!(parsed_log, vec![(d1, 100, 0)]);
}

#[test]
fn pack_and_idx_codecs_ref_chains_and_refusals() {
    #[cfg(target_pointer_width = "64")]
    {
        let err = try_u32_count((u32::MAX as usize) + 1, "entries").unwrap_err();
        assert_eq!(err.code(), "out_of_range");
    }

    assert_eq!(
        verify_binary_trailer(&[0u8; 10], Algorithm::Sha256, "test")
            .unwrap_err()
            .code(),
        "truncated"
    );

    // `PackInputEntry` validation & accessors.
    let d_a =
        compute_digest_bytes(b"plain-alpha-base-payload-0123456789", Algorithm::Sha256).unwrap();
    assert_eq!(
        PackInputEntry::new(d_a, vec![1], 1, 0, Encoding::ZstdDict, None, 0)
            .unwrap_err()
            .code(),
        "missing_ref_target"
    );
    assert_eq!(
        PackInputEntry::new(d_a, vec![1], 1, 0, Encoding::Plain, Some(d_a), 0)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        PackInputEntry::new(d_a, vec![1], 1, 0, Encoding::Plain, None, 1)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );

    let plain_entry =
        PackInputEntry::plain(d_a, b"plain-alpha-base-payload-0123456789".to_vec(), 1).unwrap();
    assert_eq!(plain_entry.digest(), &d_a);
    assert_eq!(plain_entry.plain_size(), 35);
    assert_eq!(plain_entry.kind_hint(), 1);
    assert_eq!(plain_entry.encoding(), Encoding::Plain);
    assert_eq!(plain_entry.ref_digest(), None);

    // Empty pack & idx accessors.
    let (empty_pack, empty_idx_bytes, empty_pdigest) =
        build_pack_and_idx(&[], Algorithm::Sha256).unwrap();
    let empty_idx = decode_idx(&empty_idx_bytes, Algorithm::Sha256).unwrap();
    assert!(empty_idx.is_empty());
    assert_eq!(empty_idx.len(), 0);
    assert_eq!(empty_idx.pack_digest(), &empty_pdigest);
    assert_eq!(empty_idx.fanout()[255], 0);
    assert!(empty_idx.digests().is_empty());
    assert_eq!(empty_idx.lookup(&[0x00; DIGEST_SIZE]), None);
    assert_eq!(
        rebuild_idx_from_pack(&empty_pack, Algorithm::Sha256, DEFAULT_MAX_PACK_ENTRY_BYTES)
            .unwrap(),
        empty_idx_bytes
    );

    // `build_pack_and_idx` duplicate & missing ref target refusals.
    assert_eq!(
        build_pack_and_idx(
            &[plain_entry.clone(), plain_entry.clone()],
            Algorithm::Sha256
        )
        .unwrap_err()
        .code(),
        "duplicate_entry"
    );
    let orphan_delta = PackInputEntry::new(
        [0x99; DIGEST_SIZE],
        compress_zstd_delta(b"hello", b"base", 3).unwrap(),
        5,
        0,
        Encoding::ZstdDelta,
        Some([0x77; DIGEST_SIZE]),
        0,
    )
    .unwrap();
    assert_eq!(
        build_pack_and_idx(&[orphan_delta], Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "missing_ref_target"
    );

    // Full 4-encoding pack (`Plain`, `Zstd`, `ZstdDict`, `ZstdDelta`) including forward reference!
    let samples: Vec<Vec<u8>> = (0..32u32)
        .map(|i| format!("dict-sample-number-{i:04}-shared-token-strongroom").into_bytes())
        .collect();
    let dict_bytes = train_dictionary(&samples, 2048).unwrap();
    let d_dict = compute_digest_bytes(&dict_bytes, Algorithm::Sha256).unwrap();
    let e_dict = PackInputEntry::plain(d_dict, dict_bytes.clone(), 0).unwrap();

    let zstd_plain = b"standalone-zstd-payload-repeated-standalone-zstd-payload".to_vec();
    let d_zstd = compute_digest_bytes(&zstd_plain, Algorithm::Sha256).unwrap();
    let e_zstd = PackInputEntry::new(
        d_zstd,
        compress_zstd(&zstd_plain, 3).unwrap(),
        zstd_plain.len() as u64,
        0,
        Encoding::Zstd,
        None,
        0,
    )
    .unwrap();

    let dict_user_plain = b"dict-sample-number-9999-shared-token-strongroom-extra".to_vec();
    let d_dict_user = compute_digest_bytes(&dict_user_plain, Algorithm::Sha256).unwrap();
    let e_dict_user = PackInputEntry::new(
        d_dict_user,
        compress_zstd_dict(&dict_user_plain, &dict_bytes, 3).unwrap(),
        dict_user_plain.len() as u64,
        0,
        Encoding::ZstdDict,
        Some(d_dict),
        0,
    )
    .unwrap();

    let delta_user_plain = b"plain-alpha-base-payload-0123456789-plus-delta-suffix".to_vec();
    let d_delta_user = compute_digest_bytes(&delta_user_plain, Algorithm::Sha256).unwrap();
    let e_delta_user = PackInputEntry::new(
        d_delta_user,
        compress_zstd_delta(&delta_user_plain, plain_entry.payload(), 3).unwrap(),
        delta_user_plain.len() as u64,
        0,
        Encoding::ZstdDelta,
        Some(d_a),
        0,
    )
    .unwrap();

    // Put `e_delta_user` and `e_dict_user` BEFORE their bases to exercise multi-pass rebuild!
    let (pack_4, idx_4_bytes, _) = build_pack_and_idx(
        &[
            e_delta_user,
            e_dict_user,
            e_zstd,
            plain_entry.clone(),
            e_dict,
        ],
        Algorithm::Sha256,
    )
    .unwrap();
    let idx_4 = decode_idx(&idx_4_bytes, Algorithm::Sha256).unwrap();
    assert_eq!(
        rebuild_idx_from_pack(&pack_4, Algorithm::Sha256, DEFAULT_MAX_PACK_ENTRY_BYTES).unwrap(),
        idx_4_bytes
    );
    for (d, expected_plain) in [
        (d_a, b"plain-alpha-base-payload-0123456789".as_slice()),
        (d_zstd, zstd_plain.as_slice()),
        (d_dict_user, dict_user_plain.as_slice()),
        (d_delta_user, delta_user_plain.as_slice()),
    ] {
        let row = idx_4.lookup(&d).unwrap();
        let got = pack_read_entry(
            &pack_4,
            row.offset,
            Some(&d),
            Some(&idx_4),
            Algorithm::Sha256,
        )
        .unwrap();
        assert_eq!(got, expected_plain);
    }

    // `decode_idx` refusal matrix.
    assert_eq!(
        decode_idx(&with_sha256_trailer(vec![0u8; 20]), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );
    let mut idx_bad_magic = empty_idx_bytes[..empty_idx_bytes.len() - DIGEST_SIZE].to_vec();
    idx_bad_magic[0] = b'X';
    assert_eq!(
        decode_idx(&with_sha256_trailer(idx_bad_magic), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "bad_magic"
    );
    let mut idx_bad_flags = empty_idx_bytes[..empty_idx_bytes.len() - DIGEST_SIZE].to_vec();
    idx_bad_flags[11] = 1;
    assert_eq!(
        decode_idx(&with_sha256_trailer(idx_bad_flags), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );
    let mut idx_non_mono = empty_idx_bytes[..empty_idx_bytes.len() - DIGEST_SIZE].to_vec();
    idx_non_mono[48..52].copy_from_slice(&3u32.to_be_bytes());
    idx_non_mono[52..56].copy_from_slice(&1u32.to_be_bytes());
    assert_eq!(
        decode_idx(&with_sha256_trailer(idx_non_mono), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsorted_entries"
    );
    let mut idx_cnt_mismatch = empty_idx_bytes[..empty_idx_bytes.len() - DIGEST_SIZE].to_vec();
    idx_cnt_mismatch[12..16].copy_from_slice(&2u32.to_be_bytes());
    assert_eq!(
        decode_idx(&with_sha256_trailer(idx_cnt_mismatch), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );
    let mut idx_len_mismatch = idx_4_bytes[..idx_4_bytes.len() - DIGEST_SIZE].to_vec();
    idx_len_mismatch.extend_from_slice(&[0u8; 8]);
    assert_eq!(
        decode_idx(&with_sha256_trailer(idx_len_mismatch), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );
    let mut idx_unsorted = idx_4_bytes[..idx_4_bytes.len() - DIGEST_SIZE].to_vec();
    let idx_dig_off = 48 + FANOUT_BYTES;
    let first_d = idx_unsorted[idx_dig_off..idx_dig_off + DIGEST_SIZE].to_vec();
    idx_unsorted[idx_dig_off + DIGEST_SIZE..idx_dig_off + 2 * DIGEST_SIZE]
        .copy_from_slice(&first_d);
    assert_eq!(
        decode_idx(&with_sha256_trailer(idx_unsorted), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsorted_entries"
    );
    let mut idx_bad_enc = idx_4_bytes[..idx_4_bytes.len() - DIGEST_SIZE].to_vec();
    let idx_rows_off = idx_dig_off + 5 * DIGEST_SIZE;
    idx_bad_enc[idx_rows_off + 20] = 9;
    assert_eq!(
        decode_idx(&with_sha256_trailer(idx_bad_enc), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unknown_encoding"
    );
    let mut idx_bad_rflags = idx_4_bytes[..idx_4_bytes.len() - DIGEST_SIZE].to_vec();
    idx_bad_rflags[idx_rows_off + 21] = 1;
    assert_eq!(
        decode_idx(&with_sha256_trailer(idx_bad_rflags), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );

    // `decode_pack_entry_header` & `decompress_pack_payload` refusals.
    assert_eq!(
        decode_pack_entry_header(&[0u8; 10], 0, None)
            .unwrap_err()
            .code(),
        "truncated"
    );
    let mut hdr_buf = [0u8; 24];
    hdr_buf[1] = 9;
    assert_eq!(
        decode_pack_entry_header(&hdr_buf, 0, None)
            .unwrap_err()
            .code(),
        "unknown_kind"
    );
    hdr_buf[1] = 0;
    hdr_buf[2] = 1;
    assert_eq!(
        decode_pack_entry_header(&hdr_buf, 0, None)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );
    hdr_buf[2] = 0;
    hdr_buf[3] = 2;
    assert_eq!(
        decode_pack_entry_header(&hdr_buf, 0, None)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    hdr_buf[3] = 1;
    for (encoding, expected) in [
        (Encoding::Plain, "invalid_format"),
        (Encoding::Zstd, "invalid_format"),
        (Encoding::ZstdDelta, "truncated"),
    ] {
        hdr_buf[1] = encoding.to_u8();
        assert_eq!(
            decode_pack_entry_header(&hdr_buf, 0, None)
                .unwrap_err()
                .code(),
            expected
        );
    }
    assert_eq!(
        decompress_pack_payload(Encoding::ZstdDict, 4, b"x", None)
            .unwrap_err()
            .code(),
        "missing_ref_target"
    );
    assert_eq!(
        decompress_pack_payload(Encoding::ZstdDelta, 4, b"x", None)
            .unwrap_err()
            .code(),
        "missing_ref_target"
    );
    assert_eq!(
        decompress_pack_payload(Encoding::Plain, 10, b"short", None)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );

    // `pack_read_entry` refusal matrix.
    assert_eq!(
        pack_read_entry(&[0u8; 20], 16, None, None, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );
    let mut p_bad_magic = pack_4.clone();
    p_bad_magic[0] = b'X';
    assert_eq!(
        pack_read_entry(&p_bad_magic, 16, None, None, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "bad_magic"
    );
    let mut p_bad_flags = pack_4.clone();
    p_bad_flags[8] = 1;
    assert_eq!(
        pack_read_entry(&p_bad_flags, 16, None, None, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );
    assert_eq!(
        pack_read_entry(&pack_4, 4, None, None, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        pack_read_entry(&pack_4, u64::MAX, None, None, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    // Entry 0 in `pack_4` at offset 16 is `e_delta_user`: reading with `idx = None` or an
    // index missing `d_a` fails with `missing_ref_target`.
    assert_eq!(
        pack_read_entry(&pack_4, 16, None, None, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "missing_ref_target"
    );
    assert_eq!(
        pack_read_entry(&pack_4, 16, None, Some(&empty_idx), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "missing_ref_target"
    );
    let plain_off = idx_4.lookup(&d_a).unwrap().offset;
    assert_eq!(
        pack_read_entry(
            &pack_4,
            plain_off,
            Some(&[0xEE; DIGEST_SIZE]),
            Some(&idx_4),
            Algorithm::Sha256,
        )
        .unwrap_err()
        .code(),
        "invalid_digest"
    );

    // Overflowing payload_len, truncated payload, truncated padding, and non-zero padding.
    let (single_pack, _, _) =
        build_pack_and_idx(std::slice::from_ref(&plain_entry), Algorithm::Sha256).unwrap();
    let mut p_overflow_len = single_pack.clone();
    p_overflow_len[16 + 12..16 + 20].copy_from_slice(&u64::MAX.to_be_bytes());
    assert_eq!(
        pack_read_entry(&p_overflow_len, 16, None, None, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );
    let mut p_trunc_pay = single_pack.clone();
    p_trunc_pay[16 + 12..16 + 20].copy_from_slice(&500u64.to_be_bytes());
    assert_eq!(
        pack_read_entry(&p_trunc_pay, 16, None, None, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );
    // `plain_entry` has 20-byte header + 35-byte payload = 55 bytes, padded by 1 byte to 56.
    // Remove the 1 padding byte from body and re-sign trailer -> `pack entry padding is truncated`.
    let mut p_trunc_pad_body = single_pack[..single_pack.len() - DIGEST_SIZE - 1].to_vec();
    let p_trunc_pad = with_sha256_trailer(std::mem::take(&mut p_trunc_pad_body));
    assert_eq!(
        pack_read_entry(&p_trunc_pad, 16, None, None, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );
    let mut p_nonzero_pad = single_pack.clone();
    let pad_byte_idx = single_pack.len() - DIGEST_SIZE - 1;
    p_nonzero_pad[pad_byte_idx] = 0xFF;
    assert_eq!(
        pack_read_entry(&p_nonzero_pad, 16, None, None, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "invalid_format"
    );

    // Delta chain depth > `MAX_PACK_REF_DEPTH` (18 entries = depth 17 > 16).
    let mut chain_entries = Vec::new();
    let base0 = b"depth-00-seed-payload".to_vec();
    let mut prev_digest = compute_digest_bytes(&base0, Algorithm::Sha256).unwrap();
    let mut prev_plain = base0.clone();
    chain_entries.push(PackInputEntry::plain(prev_digest, base0, 0).unwrap());
    for step in 1..=(MAX_PACK_REF_DEPTH + 2) {
        let next_plain = format!("depth-{step:02}-seed-payload-extension").into_bytes();
        let next_d = compute_digest_bytes(&next_plain, Algorithm::Sha256).unwrap();
        let delta_pay = compress_zstd_delta(&next_plain, &prev_plain, 3).unwrap();
        chain_entries.push(
            PackInputEntry::new(
                next_d,
                delta_pay,
                next_plain.len() as u64,
                0,
                Encoding::ZstdDelta,
                Some(prev_digest),
                0,
            )
            .unwrap(),
        );
        prev_digest = next_d;
        prev_plain = next_plain;
    }
    let (deep_pack, deep_idx_bytes, _) =
        build_pack_and_idx(&chain_entries, Algorithm::Sha256).unwrap();
    let deep_idx = decode_idx(&deep_idx_bytes, Algorithm::Sha256).unwrap();
    let leaf_off = deep_idx.lookup(&prev_digest).unwrap().offset;
    assert_eq!(
        pack_read_entry(
            &deep_pack,
            leaf_off,
            Some(&prev_digest),
            Some(&deep_idx),
            Algorithm::Sha256,
        )
        .unwrap_err()
        .code(),
        "max_depth"
    );

    // `rebuild_idx_from_pack` refusal matrix.
    assert_eq!(
        rebuild_idx_from_pack(
            &with_sha256_trailer(vec![0u8; 8]),
            Algorithm::Sha256,
            DEFAULT_MAX_PACK_ENTRY_BYTES
        )
        .unwrap_err()
        .code(),
        "truncated"
    );
    let mut rb_bad_magic = empty_pack[..empty_pack.len() - DIGEST_SIZE].to_vec();
    rb_bad_magic[0] = b'X';
    assert_eq!(
        rebuild_idx_from_pack(
            &with_sha256_trailer(rb_bad_magic),
            Algorithm::Sha256,
            DEFAULT_MAX_PACK_ENTRY_BYTES
        )
        .unwrap_err()
        .code(),
        "bad_magic"
    );
    let mut rb_bad_flags = empty_pack[..empty_pack.len() - DIGEST_SIZE].to_vec();
    rb_bad_flags[9] = 1;
    assert_eq!(
        rebuild_idx_from_pack(
            &with_sha256_trailer(rb_bad_flags),
            Algorithm::Sha256,
            DEFAULT_MAX_PACK_ENTRY_BYTES
        )
        .unwrap_err()
        .code(),
        "unsupported_flags"
    );
    let mut rb_trailing = empty_pack[..empty_pack.len() - DIGEST_SIZE].to_vec();
    rb_trailing.extend_from_slice(&[0u8; 8]);
    assert_eq!(
        rebuild_idx_from_pack(
            &with_sha256_trailer(rb_trailing),
            Algorithm::Sha256,
            DEFAULT_MAX_PACK_ENTRY_BYTES
        )
        .unwrap_err()
        .code(),
        "trailing_bytes"
    );

    // Duplicate entry content in `.pack` (`count = 2`, two identical plain records).
    let mut rb_dup = Vec::new();
    rb_dup.extend_from_slice(MAGIC_PACK);
    rb_dup.extend_from_slice(&0u16.to_be_bytes());
    rb_dup.extend_from_slice(&0u16.to_be_bytes());
    rb_dup.extend_from_slice(&2u32.to_be_bytes());
    let single_record = &single_pack[PACK_HEADER_SIZE..single_pack.len() - DIGEST_SIZE];
    rb_dup.extend_from_slice(single_record);
    rb_dup.extend_from_slice(single_record);
    assert_eq!(
        rebuild_idx_from_pack(
            &with_sha256_trailer(rb_dup),
            Algorithm::Sha256,
            DEFAULT_MAX_PACK_ENTRY_BYTES
        )
        .unwrap_err()
        .code(),
        "duplicate_entry"
    );

    // Unresolvable delta entry with `has_ref = 0` (`encoding = ZstdDelta`, no `ref_digest`).
    let mut rb_noref = Vec::new();
    rb_noref.extend_from_slice(MAGIC_PACK);
    rb_noref.extend_from_slice(&0u16.to_be_bytes());
    rb_noref.extend_from_slice(&0u16.to_be_bytes());
    rb_noref.extend_from_slice(&1u32.to_be_bytes());
    rb_noref.extend_from_slice(&[0, Encoding::ZstdDelta.to_u8(), 0, 0]);
    rb_noref.extend_from_slice(&4u64.to_be_bytes());
    rb_noref.extend_from_slice(&4u64.to_be_bytes());
    rb_noref.extend_from_slice(b"abcd");
    assert_eq!(
        rebuild_idx_from_pack(
            &with_sha256_trailer(rb_noref),
            Algorithm::Sha256,
            DEFAULT_MAX_PACK_ENTRY_BYTES
        )
        .unwrap_err()
        .code(),
        "missing_ref_target"
    );

    // Unresolvable delta entry with `has_ref = 1` pointing to an absent base digest.
    let mut rb_missing_base = Vec::new();
    rb_missing_base.extend_from_slice(MAGIC_PACK);
    rb_missing_base.extend_from_slice(&0u16.to_be_bytes());
    rb_missing_base.extend_from_slice(&0u16.to_be_bytes());
    rb_missing_base.extend_from_slice(&1u32.to_be_bytes());
    rb_missing_base.extend_from_slice(&[0, Encoding::ZstdDelta.to_u8(), 0, 1]);
    rb_missing_base.extend_from_slice(&4u64.to_be_bytes());
    rb_missing_base.extend_from_slice(&4u64.to_be_bytes());
    rb_missing_base.extend_from_slice(&[0xAB; DIGEST_SIZE]);
    rb_missing_base.extend_from_slice(b"abcd");
    assert_eq!(
        rebuild_idx_from_pack(
            &with_sha256_trailer(rb_missing_base),
            Algorithm::Sha256,
            DEFAULT_MAX_PACK_ENTRY_BYTES
        )
        .unwrap_err()
        .code(),
        "missing_ref_target"
    );
}

#[test]
fn tier_sources_urls_local_and_fake_backends() {
    let empty_grant = Grant::default();
    assert!(empty_grant.is_empty());
    assert_eq!(empty_grant.len(), 0);
    let g = Grant::new(vec![("X-Token".to_owned(), "abc".to_owned())]);
    assert!(!g.is_empty());
    assert_eq!(g.len(), 1);
    assert_eq!(g.headers().len(), 1);

    // `FillPolicy`, `FolderSource`, `HttpSource`, `OriginHint`, `Source`.
    assert_eq!(FillPolicy::default(), FillPolicy::Copy);
    assert_eq!(FillPolicy::Copy.as_str(), "copy");
    assert_eq!(FillPolicy::Reference.as_str(), "reference");
    assert_eq!(FillPolicy::Copy.to_string(), "copy");
    assert_eq!(FillPolicy::Reference.to_string(), "reference");
    assert_eq!("copy".parse::<FillPolicy>().unwrap(), FillPolicy::Copy);
    assert_eq!(
        "reference".parse::<FillPolicy>().unwrap(),
        FillPolicy::Reference
    );
    assert_eq!(
        FillPolicy::parse("invalid").unwrap_err().code(),
        "unknown_kind"
    );

    let fs_src = FolderSource::new("/tmp/shared-sr", FillPolicy::Reference);
    assert_eq!(fs_src.path(), Path::new("/tmp/shared-sr"));
    assert_eq!(fs_src.fill(), FillPolicy::Reference);
    assert!(fs_src.describe().contains("reference"));
    assert_eq!(Source::Folder(fs_src.clone()).describe(), fs_src.describe());

    let http_src = HttpSource::with_timeouts(
        "https://mirror.example.com/sr/",
        Duration::from_secs(2),
        Duration::from_secs(15),
    )
    .unwrap();
    assert_eq!(http_src.base_url(), "https://mirror.example.com/sr/");
    assert_eq!(http_src.connect_timeout(), Duration::from_secs(2));
    assert_eq!(http_src.transfer_timeout(), Duration::from_secs(15));
    let http_def = HttpSource::new("https://mirror.example.com/sr/").unwrap();
    assert_eq!(http_def.connect_timeout(), DEFAULT_CONNECT_TIMEOUT);
    assert_eq!(http_def.transfer_timeout(), DEFAULT_TRANSFER_TIMEOUT);
    assert_eq!(
        http_src.url("listing.cbor"),
        "https://mirror.example.com/sr/listing.cbor"
    );
    assert_eq!(
        Source::Http(http_src.clone()).describe(),
        http_src.describe()
    );
    assert_eq!(
        HttpSource::new("ftp://bad.example.com").unwrap_err().code(),
        "invalid_path"
    );

    let d_sample = digest_of(b"origin-payload", Algorithm::Sha256).unwrap();
    let origin_custom = OriginHint::with_timeouts(
        d_sample,
        "https://cdn.example.com/blob.bin",
        Duration::from_secs(4),
        Duration::from_secs(20),
    )
    .unwrap();
    assert_eq!(origin_custom.connect_timeout(), Duration::from_secs(4));
    assert_eq!(origin_custom.transfer_timeout(), Duration::from_secs(20));
    let origin_src = OriginHint::new(d_sample, "https://cdn.example.com/blob.bin").unwrap();
    assert_eq!(origin_src.digest(), d_sample);
    assert_eq!(origin_src.url(), "https://cdn.example.com/blob.bin");
    assert_eq!(origin_src.connect_timeout(), DEFAULT_CONNECT_TIMEOUT);
    assert_eq!(origin_src.transfer_timeout(), DEFAULT_TRANSFER_TIMEOUT);
    assert_eq!(
        Source::Origin(origin_src.clone()).describe(),
        origin_src.describe()
    );
    assert_eq!(
        OriginHint::new(d_sample, "not-http").unwrap_err().code(),
        "invalid_path"
    );

    // `ParsedHttpUrl` RFC 3986 matrix & redirect header filtering.
    for invalid_url in [
        "missing-scheme",
        "ftp://example.com/a",
        "http://",
        "http:///only-path",
        "http://user:pass@example.com/x",
        "http://[::1/unclosed",
        "http://[]/empty-v6",
        "http://[::1]garbage/x",
        "http://[::1]:0/x",
        "http://[::1]:70000/x",
        "http://:8080/no-host",
        "http://example.com:0/zero-port",
        "http://example.com:notnum/bad-port",
    ] {
        assert_eq!(
            ParsedHttpUrl::parse(invalid_url).unwrap_err().code(),
            "invalid_path",
            "url {invalid_url:?}"
        );
    }

    let v6_default = ParsedHttpUrl::parse("https://[2001:DB8::1]").unwrap();
    assert_eq!(v6_default.origin.port, 443);
    assert_eq!(v6_default.format_url(), "https://[2001:db8::1]/");

    let v6_port = ParsedHttpUrl::parse("http://[::1]:8088/dir/sub/item?x=1#frag").unwrap();
    assert_eq!(v6_port.origin.port, 8088);
    assert_eq!(v6_port.format_url(), "http://[::1]:8088/dir/sub/item?x=1");

    assert_eq!(v6_port.resolve_redirect("#only-frag").unwrap(), v6_port);
    assert_eq!(
        v6_port
            .resolve_redirect("https://other.example/a/b/..")
            .unwrap()
            .format_url(),
        "https://other.example/a/"
    );
    assert_eq!(
        v6_port
            .resolve_redirect("//cdn.example:9000/pkg")
            .unwrap()
            .format_url(),
        "http://cdn.example:9000/pkg"
    );
    assert_eq!(
        v6_port
            .resolve_redirect("?replaced=2")
            .unwrap()
            .format_url(),
        "http://[::1]:8088/dir/sub/item?replaced=2"
    );
    assert_eq!(
        v6_port
            .resolve_redirect("sibling.bin")
            .unwrap()
            .format_url(),
        "http://[::1]:8088/dir/sub/sibling.bin"
    );
    assert_eq!(
        v6_port
            .resolve_redirect("/../../root-clamp/.")
            .unwrap()
            .format_url(),
        "http://[::1]:8088/root-clamp/"
    );
    assert_eq!(
        v6_port.resolve_redirect("/../..").unwrap().format_url(),
        "http://[::1]:8088/"
    );

    let o1 = HttpOrigin {
        scheme: "https".to_owned(),
        host: "api.example".to_owned(),
        port: 443,
    };
    let o2 = HttpOrigin {
        scheme: "https".to_owned(),
        host: "cdn.example".to_owned(),
        port: 443,
    };
    let hdrs = vec![
        ("Authorization".to_owned(), "Bearer s".to_owned()),
        ("Cookie".to_owned(), "sid=1".to_owned()),
        ("Proxy-Authorization".to_owned(), "Basic p".to_owned()),
        ("X-Custom-Grant".to_owned(), "secret".to_owned()),
        ("Range".to_owned(), "bytes=0-9".to_owned()),
    ];
    let grant_lower = vec!["x-custom-grant".to_owned()];
    assert_eq!(
        filter_redirect_headers(&hdrs, &grant_lower, &o1, &o1).len(),
        5
    );
    assert_eq!(
        filter_redirect_headers(&hdrs, &grant_lower, &o1, &o2),
        vec![("Range".to_owned(), "bytes=0-9".to_owned())]
    );

    // Helper coverage: `checked_range_len`.
    assert_eq!(checked_range_len(50, 0).unwrap(), 0);
    assert_eq!(
        checked_range_len(10, u64::MAX).unwrap_err().code(),
        "out_of_range"
    );

    // `LocalTierBackend` edge cases & 16-thread conditional put contention.
    let tmp = TempDir::new("local-tier");
    let absent_local =
        LocalTierBackend::new(tmp.path().join("does-not-exist"), DurabilityMode::Os, false);
    assert_eq!(absent_local.durability(), DurabilityMode::Os);
    assert!(absent_local.list("", None).unwrap().is_empty());

    let local = LocalTierBackend::new(tmp.path().join("tier"), DurabilityMode::Os, false);
    fs::create_dir_all(local.root()).unwrap();
    local.put("a/file.bin", b"012345", false, None).unwrap();
    local.put("b/other.bin", b"xy", false, None).unwrap();
    fs::write(local.root().join(".inflight.part"), b"temp").unwrap();

    assert_eq!(local.get_range("a/file.bin", 3, 0, None).unwrap(), b"");
    assert_eq!(
        local
            .get_range("a/file.bin", 10, u64::MAX, None)
            .unwrap_err()
            .code(),
        "out_of_range"
    );

    // Directory target vs blocker file errors.
    fs::create_dir_all(local.root().join("adir")).unwrap();
    assert_eq!(local.get("adir", None).unwrap_err().code(), "io");
    assert_eq!(
        local.head("adir", None).unwrap_err().code(),
        "object_missing"
    );
    assert_eq!(
        local.head("missing/key", None).unwrap_err().code(),
        "object_missing"
    );
    assert_eq!(
        local.head("a/file.bin/not-a-dir", None).unwrap_err().code(),
        // Windows reports a path below a regular file as absent.
        if cfg!(windows) {
            "object_missing"
        } else {
            "io"
        }
    );

    // `list` prefix filtering, invalid prefix, and regular-file root error.
    let filtered = local.list("a/", None).unwrap();
    assert_eq!(filtered.len(), 1);
    assert_eq!(filtered[0].key(), "a/file.bin");
    assert_eq!(local.list("/", None).unwrap_err().code(), "invalid_path");
    let file_root_tier = LocalTierBackend::new(
        local.root().join("a").join("file.bin"),
        DurabilityMode::Os,
        false,
    );
    assert_eq!(file_root_tier.list("", None).unwrap_err().code(), "io");

    // `place_file` branches: fresh, equal-size skip, corrupt-size heal, missing staging, blocked parent.
    let stage1 = tmp.path().join("s1.part");
    fs::write(&stage1, b"placed").unwrap();
    assert!(local.place_file(&stage1, "p/obj", true).unwrap());
    let stage2 = tmp.path().join("s2.part");
    fs::write(&stage2, b"placed").unwrap();
    assert!(!local.place_file(&stage2, "p/obj", true).unwrap());
    assert!(!stage2.exists());
    let stage3 = tmp.path().join("s3.part");
    fs::write(&stage3, b"longer-placed").unwrap();
    assert!(local.place_file(&stage3, "p/obj", true).unwrap());
    assert_eq!(local.get("p/obj", None).unwrap(), b"longer-placed");
    assert_eq!(
        local
            .place_file(&tmp.path().join("no-such-stage"), "p/obj", true)
            .unwrap_err()
            .code(),
        "io"
    );
    let stage4 = tmp.path().join("s4.part");
    fs::write(&stage4, b"x").unwrap();
    assert_eq!(
        local
            .place_file(&stage4, "a/file.bin/blocked", false)
            .unwrap_err()
            .code(),
        "io"
    );

    // 16-thread `if_none_match` contention race on `LocalTierBackend::put`.
    let shared_local = Arc::new(local);
    let barrier = Arc::new(Barrier::new(16));
    let race_payload = Arc::new(vec![0x5Au8; 262_144]);
    let mut handles = Vec::new();
    for _ in 0..16 {
        let l = Arc::clone(&shared_local);
        let b = Arc::clone(&barrier);
        let p = Arc::clone(&race_payload);
        handles.push(thread::spawn(move || {
            b.wait();
            l.put("race/contended.bin", &p, true, None).unwrap()
        }));
    }
    let wins: usize = handles
        .into_iter()
        .map(|h| usize::from(h.join().unwrap()))
        .sum();
    assert_eq!(wins, 1);

    // `FakeTierBackend` complete method & fault matrix.
    let fake = FakeTierBackend::default();
    assert!(format!("{fake:?}").contains("FakeTier"));
    assert!(fake.capabilities().random_read);
    assert_eq!(fake.local_path("x/y").unwrap(), None);
    assert_eq!(
        fake.get("absent/key", None).unwrap_err().code(),
        "object_missing"
    );
    assert_eq!(
        fake.get_range("absent/key", 0, 4, None).unwrap_err().code(),
        "object_missing"
    );
    assert_eq!(
        fake.head("absent/key", None).unwrap_err().code(),
        "object_missing"
    );

    assert!(fake.put("dir/one", b"01234567", true, None).unwrap());
    assert!(!fake.put("dir/one", b"01234567", true, None).unwrap());
    assert_eq!(fake.head("dir/one", None).unwrap().size(), 8);
    assert_eq!(fake.list("dir/", None).unwrap().len(), 1);
    assert_eq!(fake.get_range("dir/one", 99, 0, None).unwrap(), b"");
    assert_eq!(
        fake.get_range("dir/one", 99, 2, None).unwrap_err().code(),
        "digest_mismatch"
    );
    assert_eq!(
        fake.get_range("dir/one", 10, u64::MAX, None)
            .unwrap_err()
            .code(),
        "out_of_range"
    );

    fake.inject_fault(
        "dir/int",
        InjectedFault::Integrity {
            message: "bad crc".to_owned(),
        },
    );
    assert_eq!(
        fake.get("dir/int", None).unwrap_err().code(),
        "digest_mismatch"
    );
    fake.inject_fault(
        "dir/miss",
        InjectedFault::Missing {
            message: "404".to_owned(),
        },
    );
    assert_eq!(
        fake.get("dir/miss", None).unwrap_err().code(),
        "object_missing"
    );
    fake.remove("dir/one", None).unwrap();
    assert_eq!(
        fake.get("dir/one", None).unwrap_err().code(),
        "object_missing"
    );
    assert!(fake.stats().removes >= 1);
}

#[cfg(feature = "http")]
type LoopbackHeaders = Vec<(String, String)>;
#[cfg(feature = "http")]
type LoopbackReq = (String, String, LoopbackHeaders);

#[cfg(feature = "http")]
fn read_loopback_req(stream: &mut std::net::TcpStream) -> LoopbackReq {
    let mut buf = Vec::with_capacity(512);
    let mut b = [0u8; 1];
    while !buf.ends_with(b"\r\n\r\n") && stream.read(&mut b).unwrap() > 0 {
        buf.push(b[0]);
    }
    let text = String::from_utf8_lossy(&buf);
    let mut lines = text.split("\r\n");
    let first = lines.next().unwrap();
    let mut parts = first.split_whitespace();
    let method = parts.next().unwrap().to_owned();
    let path = parts.next().unwrap().to_owned();
    let mut headers = Vec::new();
    for line in lines {
        if line.is_empty() {
            break;
        }
        let (k, v) = line.split_once(':').unwrap();
        headers.push((k.trim().to_owned(), v.trim().to_owned()));
    }
    (method, path, headers)
}

#[cfg(feature = "http")]
#[test]
fn http_loopback_redirects_statuses_ranges_and_caches() {
    use std::io::Write;
    use std::net::{TcpListener, TcpStream};

    // Prepare a real on-disk store so `read_manifest` and `read_listing` fetch valid
    // Strongroom artifacts over loopback HTTP.
    let tmp = TempDir::new("http-cov");
    let store_dir = tmp.path().join("origin");
    let mut store_opts = StoreOptions::new();
    store_opts.durability = Some(DurabilityMode::Os);
    let origin_store = Store::create(&store_dir, Algorithm::Sha256, &store_opts).unwrap();
    let mut ob = origin_store.batch().unwrap();
    let _ = ob.put(b"packed-via-http-index").unwrap();
    ob.commit().unwrap();
    let listing_path = origin_store.write_listing("listing.cbor", true).unwrap();
    let listing = TierListing::decode(&fs::read(listing_path).unwrap()).unwrap();
    assert_eq!(listing.packs().len(), 1);

    let big_range_data: Vec<u8> = (0..12_000u32).map(|i| (i % 251) as u8).collect();
    let big_clone = big_range_data.clone();
    let store_root = store_dir.clone();

    let peer_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let peer_addr = peer_listener.local_addr().unwrap();
    let peer_srv = thread::spawn(move || {
        let (mut stream, _) = peer_listener.accept().unwrap();
        let (_m, _p, headers) = read_loopback_req(&mut stream);
        let has_echo = headers
            .iter()
            .any(|(k, _)| k.eq_ignore_ascii_case("x-echo"));
        let body = if has_echo { "leaked" } else { "stripped" };
        let _ = write!(
            stream,
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            body.len(),
            body
        );
    });

    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();

    let srv = thread::spawn(move || {
        loop {
            let (mut stream, _) = listener.accept().unwrap();
            let (method, path, headers) = read_loopback_req(&mut stream);
            if path == "/__stop" {
                break;
            }
            match path.as_str() {
                "/cross" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 302 Found\r\nLocation: http://{peer_addr}/peer\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/ok" => {
                    let echo = headers
                        .iter()
                        .find(|(k, _)| k.eq_ignore_ascii_case("x-echo"))
                        .map_or("none", |(_, v)| v.as_str());
                    let _ = write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        echo.len(),
                        echo
                    );
                }
                "/hop1" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 301 Moved Permanently\r\nLocation: hop2\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/hop2" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 307 Temporary Redirect\r\nLocation: /ok\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/no-loc" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 302 Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/bad-loc" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 302 Found\r\nLocation: http://[::1\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/loop" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 302 Found\r\nLocation: /loop\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/s401" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/s451" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 451 Unavailable For Legal Reasons\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/s404" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/s412" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 412 Precondition Failed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/s201" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 201 Created\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/s204" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/s500" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/s503" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    );
                }
                "/head-no-len" => {
                    let _ = write!(stream, "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n");
                }
                "/trunc-body" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nContent-Length: 500\r\nConnection: close\r\n\r\nabc"
                    );
                }
                "/full200" => {
                    let payload = b"0123456789abcdef";
                    let _ = write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        payload.len()
                    );
                    let _ = stream.write_all(payload);
                }
                "/short206" => {
                    let _ = write!(
                        stream,
                        "HTTP/1.1 206 Partial Content\r\nContent-Length: 2\r\nConnection: close\r\n\r\nab"
                    );
                }
                "/big" => {
                    if method == "HEAD" {
                        let _ = write!(
                            stream,
                            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            big_clone.len()
                        );
                    } else {
                        let r_hdr = headers
                            .iter()
                            .find(|(k, _)| k.eq_ignore_ascii_case("range"))
                            .map(|(_, v)| v.as_str())
                            .unwrap();
                        let (s, e) = r_hdr
                            .strip_prefix("bytes=")
                            .unwrap()
                            .split_once('-')
                            .unwrap();
                        let start: usize = s.parse().unwrap();
                        let end: usize = e.parse().unwrap();
                        let stop = end.min(big_clone.len() - 1);
                        let slice = &big_clone[start..=stop];
                        let _ = write!(
                            stream,
                            "HTTP/1.1 206 Partial Content\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            slice.len()
                        );
                        let _ = stream.write_all(slice);
                    }
                }
                other => {
                    let rel = other.trim_start_matches('/');
                    let bytes = fs::read(store_root.join(rel)).unwrap();
                    let _ = write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        bytes.len()
                    );
                    let _ = stream.write_all(&bytes);
                }
            }
        }
    });

    // Closed-port address for deterministic transport connection refusal.
    let dead_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let dead_addr = dead_listener.local_addr().unwrap();
    drop(dead_listener);

    let tmo = Duration::from_secs(2);
    assert_eq!(
        fetch_url("not-a-url", tmo, tmo, &[]).unwrap_err().code(),
        "source_unavailable"
    );
    assert_eq!(
        fetch_url(&format!("http://{dead_addr}/ok"), tmo, tmo, &[])
            .unwrap_err()
            .code(),
        "source_unavailable"
    );

    // Same-origin redirect chain `301 -> 307 -> 200` preserving custom header + `FetchedResponse` API.
    let mut resp = fetch_url(
        &format!("http://{addr}/hop1"),
        tmo,
        tmo,
        &[("X-Echo".to_owned(), "kept-same-origin".to_owned())],
    )
    .unwrap();
    assert!(format!("{resp:?}").contains("FetchedResponse"));
    assert_eq!(resp.status(), 200);
    assert!(!resp.headers().is_empty());
    assert_eq!(resp.header("CONTENT-TYPE"), Some("text/plain"));
    assert_eq!(resp.header("x-absent"), None);
    let mut body_str = String::new();
    resp.read_to_string(&mut body_str).unwrap();
    assert_eq!(body_str, "kept-same-origin");

    let mut cross_resp = fetch_url(
        &format!("http://{addr}/cross"),
        tmo,
        tmo,
        &[("X-Echo".to_owned(), "secret-origin-header".to_owned())],
    )
    .unwrap();
    let mut cross_body = String::new();
    cross_resp.read_to_string(&mut cross_body).unwrap();
    assert_eq!(cross_body, "stripped");
    let _ = peer_srv.join();

    for bad_path in ["/no-loc", "/bad-loc", "/s404", "/s500", "/s201", "/s204"] {
        assert_eq!(
            fetch_url(&format!("http://{addr}{bad_path}"), tmo, tmo, &[])
                .unwrap_err()
                .code(),
            "source_unavailable",
            "path {bad_path}"
        );
    }
    for denied_path in ["/s401", "/s451"] {
        assert_eq!(
            fetch_url(&format!("http://{addr}{denied_path}"), tmo, tmo, &[])
                .unwrap_err()
                .code(),
            "policy_denied",
            "path {denied_path}"
        );
    }

    // `HttpTier` complete API, status codes, ranges, fallback 200 slicing, and caches.
    assert_eq!(
        HttpTier::new("ftp://bad", &HttpTierOptions::default())
            .unwrap_err()
            .code(),
        "invalid_path"
    );
    let options = HttpTierOptions {
        connect_timeout: tmo,
        transfer_timeout: tmo,
        max_redirects: 2,
        ..HttpTierOptions::default()
    };
    let dead_tier = HttpTier::new(format!("http://{dead_addr}"), &options).unwrap();
    assert_eq!(
        dead_tier.get("ok", None).unwrap_err().code(),
        "source_unavailable"
    );

    let default_grant = Grant::new(vec![
        ("X-Echo".to_owned(), "from-default".to_owned()),
        ("Range".to_owned(), "bytes=0-0".to_owned()),
    ]);
    let options = HttpTierOptions {
        grant: Some(default_grant),
        coalesce_gap: 16,
        ..options
    };
    let tier = HttpTier::new(format!("http://{addr}/"), &options).unwrap();
    assert!(format!("{tier:?}").contains("HttpTier"));
    assert_eq!(tier.base_url(), format!("http://{addr}"));
    assert!(tier.capabilities().network_fs);
    assert_eq!(tier.local_path("ok").unwrap(), None);
    assert_eq!(tier.list("", None).unwrap_err().code(), "policy_denied");
    assert_eq!(
        tier.put("ok", b"x", true, None).unwrap_err().code(),
        "policy_denied"
    );
    assert_eq!(tier.remove("ok", None).unwrap_err().code(), "policy_denied");

    assert_eq!(tier.get("hop1", None).unwrap(), b"from-default");
    assert_eq!(
        tier.get("no-loc", None).unwrap_err().code(),
        "source_unavailable"
    );
    assert_eq!(
        tier.get("bad-loc", None).unwrap_err().code(),
        "source_unavailable"
    );
    assert_eq!(
        tier.get("loop", None).unwrap_err().code(),
        "source_unavailable"
    );
    assert_eq!(
        tier.get("trunc-body", None).unwrap_err().code(),
        "source_unavailable"
    );
    assert_eq!(tier.get("s401", None).unwrap_err().code(), "policy_denied");
    assert_eq!(tier.get("s451", None).unwrap_err().code(), "policy_denied");
    assert_eq!(tier.get("s404", None).unwrap_err().code(), "object_missing");
    assert_eq!(
        tier.get("s412", None).unwrap_err().code(),
        "source_unavailable"
    );
    assert_eq!(
        tier.get("s503", None).unwrap_err().code(),
        "source_unavailable"
    );

    // `head` valid & missing Content-Length.
    assert_eq!(tier.head("big", None).unwrap().size(), 12_000);
    assert_eq!(
        tier.head("head-no-len", None).unwrap_err().code(),
        "source_unavailable"
    );

    // `get_range` & `get_ranges`: empty, overflow, 206 valid, 206 short, 200 full-body fallback.
    assert_eq!(tier.get_range("big", 0, 0, None).unwrap(), b"");
    assert_eq!(
        tier.get_range("../bad", 0, 0, None).unwrap_err().code(),
        "invalid_path"
    );
    assert_eq!(
        tier.get_range("big", 10, u64::MAX, None)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        tier.get_range("short206", 0, 5, None).unwrap_err().code(),
        "digest_mismatch"
    );
    assert_eq!(tier.get_range("full200", 4, 6, None).unwrap(), b"456789");
    assert_eq!(
        tier.get_range("full200", 100, 4, None).unwrap_err().code(),
        "digest_mismatch"
    );

    assert!(tier.get_ranges("big", &[], None).unwrap().is_empty());
    let spans = tier
        .get_ranges("big", &[(10, 4), (15, 0), (18, 5), (9000, 6)], None)
        .unwrap();
    assert_eq!(spans[0], &big_range_data[10..14]);
    assert!(spans[1].is_empty());
    assert_eq!(spans[2], &big_range_data[18..23]);
    assert_eq!(spans[3], &big_range_data[9000..9006]);

    // Metadata caches: call twice each to hit both fetch and cached branches.
    let m1 = tier.read_manifest(None).unwrap();
    let m2 = tier.read_manifest(None).unwrap();
    assert_eq!(m1, m2);
    let l1 = tier.read_listing("listing.cbor", None).unwrap();
    let l2 = tier.read_listing("listing.cbor", None).unwrap();
    assert_eq!(l1, l2);

    let _ = TcpStream::connect(addr)
        .and_then(|mut s| s.write_all(b"GET /__stop HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"));
    let _ = srv.join();
}

#[test]
fn midx_store_wire_packs_and_internal_pack_midx_vectors() {
    use std::collections::BTreeSet;

    // 1. Run `spec/vectors/pack.json` and `spec/vectors/midx.json` against crate-internal codecs.
    let vectors_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("spec")
        .join("vectors");
    let unhex = |hex: &str| -> Vec<u8> {
        (0..hex.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
            .collect()
    };

    let pack_doc: serde_json::Value =
        serde_json::from_str(&fs::read_to_string(vectors_dir.join("pack.json")).unwrap()).unwrap();
    for case in pack_doc["refusals"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let err = if case["kind"].as_str().unwrap() == "idx" {
            decode_idx(&raw, Algorithm::Sha256).unwrap_err()
        } else {
            rebuild_idx_from_pack(&raw, Algorithm::Sha256, DEFAULT_MAX_PACK_ENTRY_BYTES)
                .unwrap_err()
        };
        assert_eq!(err.code(), case["code"].as_str().unwrap());
    }
    for case in pack_doc["cases"].as_array().unwrap() {
        let pack_b = unhex(case["pack_hex"].as_str().unwrap());
        let idx_b = unhex(case["idx_hex"].as_str().unwrap());
        assert_eq!(
            rebuild_idx_from_pack(&pack_b, Algorithm::Sha256, DEFAULT_MAX_PACK_ENTRY_BYTES)
                .unwrap(),
            idx_b
        );
        let idx = decode_idx(&idx_b, Algorithm::Sha256).unwrap();
        assert_eq!(
            idx.pack_digest().as_slice(),
            unhex(case["pack_digest"].as_str().unwrap()).as_slice()
        );
        assert!(!idx.is_empty());
        assert_eq!(idx.fanout()[255] as usize, idx.len());
        for hex_d in case["entry_digests"].as_array().unwrap() {
            let d: [u8; 32] = unhex(hex_d.as_str().unwrap()).try_into().unwrap();
            let row = idx.lookup(&d).unwrap();
            let plain =
                pack_read_entry(&pack_b, row.offset, Some(&d), Some(&idx), Algorithm::Sha256)
                    .unwrap();
            assert_eq!(plain.len() as u64, row.plain_size);
        }
    }

    let midx_doc: serde_json::Value =
        serde_json::from_str(&fs::read_to_string(vectors_dir.join("midx.json")).unwrap()).unwrap();
    for case in midx_doc["refusals"].as_array().unwrap() {
        let err =
            decode_midx(&unhex(case["hex"].as_str().unwrap()), Algorithm::Sha256).unwrap_err();
        assert_eq!(err.code(), case["code"].as_str().unwrap());
    }
    for case in midx_doc["cases"].as_array().unwrap() {
        let raw = unhex(case["midx_hex"].as_str().unwrap());
        let midx = decode_midx(&raw, Algorithm::Sha256).unwrap();
        assert_eq!(midx.fanout()[255] as usize, midx.len());
        for rec in midx.iter() {
            assert_eq!(rec.flags(), 0);
        }
        let vlog_raw = unhex(case["verified_log_hex"].as_str().unwrap());
        let vlog = decode_verified_log(&vlog_raw);
        assert_eq!(vlog.len(), case["verified_log"].as_array().unwrap().len());
    }

    // 2. Wire-only `PACK_FLAG_THIN` `build_wire_pack_with_rows` & `decode_wire_pack`.
    let base_bytes = b"external-base-payload-for-wire-thin-pack".to_vec();
    let base_d = compute_digest_bytes(&base_bytes, Algorithm::Sha256).unwrap();
    let new_bytes = b"external-base-payload-for-wire-thin-pack-modified".to_vec();
    let new_d = compute_digest_bytes(&new_bytes, Algorithm::Sha256).unwrap();
    let delta_pay = compress_zstd_delta(&new_bytes, &base_bytes, 3).unwrap();
    let thin_entry = PackInputEntry::new(
        new_d,
        delta_pay,
        new_bytes.len() as u64,
        KIND_HINT_BLOB,
        Encoding::ZstdDelta,
        Some(base_d),
        0,
    )
    .unwrap();
    assert_eq!(thin_entry.plain_size(), new_bytes.len() as u64);
    assert_eq!(thin_entry.encoding(), Encoding::ZstdDelta);
    let (wire_pack, wire_rows, wire_digest) =
        build_wire_pack_with_rows(&[thin_entry], PACK_FLAG_THIN, Algorithm::Sha256).unwrap();
    assert_eq!(wire_rows.len(), 1);
    assert_eq!(
        build_wire_pack_with_rows(&[], 0x0004, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );
    assert_eq!(
        rebuild_idx_from_pack(&wire_pack, Algorithm::Sha256, DEFAULT_MAX_PACK_ENTRY_BYTES)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );
    assert_eq!(
        decode_wire_pack(&wire_pack, Algorithm::Sha256, None)
            .err()
            .unwrap()
            .code(),
        "unsupported_flags"
    );
    let mut ext_resolver = |d: &[u8; DIGEST_SIZE]| -> Result<Vec<u8>> {
        if d == &base_d {
            Ok(base_bytes.clone())
        } else {
            Err(StoreError::MissingObject {
                message: "absent".to_owned(),
            })
        }
    };
    let mut empty_resolver = |_: &[u8; DIGEST_SIZE]| -> Result<Vec<u8>> {
        Err(StoreError::MissingObject {
            message: "absent".to_owned(),
        })
    };
    assert_eq!(
        decode_wire_pack(&wire_pack, Algorithm::Sha256, Some(&mut empty_resolver))
            .err()
            .unwrap()
            .code(),
        "object_missing"
    );
    let other_d = compute_digest_bytes(b"other-absent-base", Algorithm::Sha256).unwrap();
    let other_entry = PackInputEntry::new(
        compute_digest_bytes(b"other-new-target-bytes", Algorithm::Sha256).unwrap(),
        compress_zstd_delta(b"other-new-target-bytes", b"other-absent-base", 3).unwrap(),
        22,
        KIND_HINT_BLOB,
        Encoding::ZstdDelta,
        Some(other_d),
        0,
    )
    .unwrap();
    let (other_wire, _, _) =
        build_wire_pack_with_rows(&[other_entry], PACK_FLAG_THIN, Algorithm::Sha256).unwrap();
    assert_eq!(
        decode_wire_pack(&other_wire, Algorithm::Sha256, Some(&mut ext_resolver))
            .err()
            .unwrap()
            .code(),
        "object_missing"
    );
    let decoded_wire =
        decode_wire_pack(&wire_pack, Algorithm::Sha256, Some(&mut ext_resolver)).unwrap();
    assert_eq!(decoded_wire.flags, PACK_FLAG_THIN);
    assert_eq!(decoded_wire.pack_digest, wire_digest);
    assert_eq!(decoded_wire.entries[0].plain, new_bytes);
    let thin_idx_b = build_idx_for_decoded_pack(
        decoded_wire.idx_rows,
        decoded_wire.pack_digest,
        Algorithm::Sha256,
    )
    .unwrap();
    assert_eq!(decode_idx(&thin_idx_b, Algorithm::Sha256).unwrap().len(), 1);
    let (std_pack, _, _) = build_wire_pack_with_rows(
        &[PackInputEntry::plain(base_d, base_bytes.clone(), 0).unwrap()],
        0,
        Algorithm::Sha256,
    )
    .unwrap();
    let std_decoded = decode_wire_pack(&std_pack, Algorithm::Sha256, None).unwrap();
    let std_idx_b = build_idx_for_decoded_pack(
        std_decoded.idx_rows,
        std_decoded.pack_digest,
        Algorithm::Sha256,
    )
    .unwrap();
    assert_eq!(decode_idx(&std_idx_b, Algorithm::Sha256).unwrap().len(), 1);

    // Wire pack delta chain > MAX_PACK_REF_DEPTH (8) and unresolvable ZstdDict inside thin pack.
    let mut chain_entries = Vec::new();
    let mut prev_plain = vec![b'C'; 128];
    let mut prev_digest = compute_digest_bytes(&prev_plain, Algorithm::Sha256).unwrap();
    chain_entries.push(PackInputEntry::plain(prev_digest, prev_plain.clone(), 0).unwrap());
    for step in 1..=(MAX_PACK_REF_DEPTH + 1) {
        let mut next_plain = prev_plain.clone();
        next_plain[step] = b'X';
        let next_digest = compute_digest_bytes(&next_plain, Algorithm::Sha256).unwrap();
        let delta = compress_zstd_delta(&next_plain, &prev_plain, 1).unwrap();
        chain_entries.push(
            PackInputEntry::new(
                next_digest,
                delta,
                next_plain.len() as u64,
                KIND_HINT_BLOB,
                Encoding::ZstdDelta,
                Some(prev_digest),
                0,
            )
            .unwrap(),
        );
        prev_plain = next_plain;
        prev_digest = next_digest;
    }
    let (deep_pack, _, _) =
        build_wire_pack_with_rows(&chain_entries, 0, Algorithm::Sha256).unwrap();
    assert_eq!(
        decode_wire_pack(&deep_pack, Algorithm::Sha256, None)
            .err()
            .unwrap()
            .code(),
        "max_depth"
    );
    // Craft a thin pack containing an entry with ZstdDict referencing a missing dict digest -> falls through `!fetched_external` to `missing_ref_target`!
    let mut thin_missing_dict = Vec::new();
    thin_missing_dict.extend_from_slice(MAGIC_PACK);
    thin_missing_dict.extend_from_slice(&PACK_FLAG_THIN.to_be_bytes());
    thin_missing_dict.extend_from_slice(&0u16.to_be_bytes());
    thin_missing_dict.extend_from_slice(&1u32.to_be_bytes());
    thin_missing_dict.extend_from_slice(&[0x00, Encoding::ZstdDict.to_u8(), 0x00, 0x01]);
    thin_missing_dict.extend_from_slice(&4u64.to_be_bytes());
    thin_missing_dict.extend_from_slice(&4u64.to_be_bytes());
    thin_missing_dict.extend_from_slice(&[0xEE; 32]);
    thin_missing_dict.extend_from_slice(&[0x00; 4]);
    let pad = pad_len_8(thin_missing_dict.len() - PACK_HEADER_SIZE);
    thin_missing_dict.extend_from_slice(&[0u8; 8][..pad]);
    let thin_missing_dict = with_sha256_trailer(thin_missing_dict);
    assert_eq!(
        decode_wire_pack(
            &thin_missing_dict,
            Algorithm::Sha256,
            Some(&mut ext_resolver),
        )
        .err()
        .unwrap()
        .code(),
        "missing_ref_target"
    );

    // 3. `MidxFileReader` & `merge_midx_incremental` all valid and refusal branches.
    let tmp = TempDir::new("midx-store");
    let d0 = [0x00u8; DIGEST_SIZE];
    let d1 = [0x44u8; DIGEST_SIZE];
    let d2 = [0xFFu8; DIGEST_SIZE];
    let (_, idx1_b, _) = build_pack_and_idx(
        &[PackInputEntry::plain(d1, b"p1".to_vec(), 0).unwrap()],
        Algorithm::Sha256,
    )
    .unwrap();
    let idx1 = decode_idx(&idx1_b, Algorithm::Sha256).unwrap();
    let empty_midx = decode_midx(
        &build_midx::<&str>(&[], &[], Algorithm::Sha256).unwrap(),
        Algorithm::Sha256,
    )
    .unwrap();

    let np1 = NewSealedPack {
        pack_name: "a.pack".to_owned(),
        entries: idx1.iter().map(|r| (r, KIND_HINT_BLOB)).collect(),
    };
    let (m_bytes1, m_idx1) = merge_midx_incremental(
        &empty_midx,
        &[np1],
        &[(d0, 10, 0), (d1, 2, 0), (d2, 20, 1)],
        &BTreeSet::new(),
        &BTreeSet::from([d0]),
        |_| true,
        Algorithm::Sha256,
    )
    .unwrap();
    let midx_path = tmp.path().join("midx");
    fs::write(&midx_path, &m_bytes1).unwrap();
    let reader = MidxFileReader::open(&midx_path).unwrap();
    assert_eq!(reader.pack_names(), &["a.pack".to_owned()]);
    assert_eq!(reader.lookup(&d0).unwrap(), None);
    assert_eq!(reader.lookup(&d1).unwrap().unwrap().pack_id(), 1);
    assert_eq!(
        reader.lookup(&d2).unwrap().unwrap().pack_id(),
        LOOSE_PACK_ID
    );
    assert_eq!(reader.lookup(&[0x22; DIGEST_SIZE]).unwrap(), None);

    let (_, m_idx2) = merge_midx_incremental(
        &m_idx1,
        &[],
        &[],
        &BTreeSet::from(["a.pack".to_owned()]),
        &BTreeSet::from([d2]),
        |_| true,
        Algorithm::Sha256,
    )
    .unwrap();
    assert!(m_idx2.is_empty());

    let write_and_open_err = |label: &str, bytes: &[u8]| -> String {
        let p = tmp.path().join(label);
        fs::write(&p, bytes).unwrap();
        MidxFileReader::open(&p).err().unwrap().code().to_owned()
    };
    assert_eq!(write_and_open_err("short", &[0u8; 20]), "truncated");
    let mut bad_magic = m_bytes1.clone();
    bad_magic[0] = b'X';
    assert_eq!(write_and_open_err("magic", &bad_magic), "bad_magic");
    let mut huge_count = vec![0u8; MIDX_HEADER_SIZE + FANOUT_BYTES + DIGEST_SIZE];
    huge_count[..8].copy_from_slice(MAGIC_MIDX);
    huge_count[8..12].copy_from_slice(&u32::MAX.to_be_bytes());
    assert_eq!(write_and_open_err("count", &huge_count), "invalid_format");

    let mut bad_utf8 = m_bytes1.clone();
    bad_utf8[18] = 0xFF;
    assert_eq!(write_and_open_err("utf8", &bad_utf8), "invalid_utf8");
    let mut zero_plen = vec![0u8; MIDX_HEADER_SIZE + FANOUT_BYTES + DIGEST_SIZE + 2];
    zero_plen[..8].copy_from_slice(MAGIC_MIDX);
    zero_plen[10..12].copy_from_slice(&1u16.to_be_bytes());
    assert_eq!(write_and_open_err("zplen", &zero_plen), "invalid_format");

    let mut non_mono = m_bytes1.clone();
    let fan_start = 16 + 2 + 6;
    non_mono[fan_start..fan_start + 4].copy_from_slice(&5u32.to_be_bytes());
    assert_eq!(write_and_open_err("nonmono", &non_mono), "unsorted_entries");
    let mut bad_total = m_bytes1.clone();
    bad_total[fan_start + 255 * 4..fan_start + 256 * 4].copy_from_slice(&99u32.to_be_bytes());
    assert_eq!(write_and_open_err("badtot", &bad_total), "size_mismatch");
    let mut extra_byte = m_bytes1.clone();
    extra_byte.push(0);
    assert_eq!(write_and_open_err("extrab", &extra_byte), "size_mismatch");

    let row0_off = fan_start + FANOUT_BYTES + 2 * DIGEST_SIZE;
    let mut bad_row_flags = m_bytes1.clone();
    bad_row_flags[row0_off + 21] = 1;
    let p_rf = tmp.path().join("rowflags");
    fs::write(&p_rf, &bad_row_flags).unwrap();
    assert_eq!(
        MidxFileReader::open(&p_rf)
            .unwrap()
            .lookup(&d1)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );
    let mut bad_row_pid = m_bytes1;
    bad_row_pid[row0_off..row0_off + 4].copy_from_slice(&9u32.to_be_bytes());
    let p_rp = tmp.path().join("rowpid");
    fs::write(&p_rp, &bad_row_pid).unwrap();
    assert_eq!(
        MidxFileReader::open(&p_rp)
            .unwrap()
            .lookup(&d1)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
}

#[test]
fn objects_batch_reader_recipes_caches_and_corruption_healing() {
    for valid_structured in [
        Tree::new(Vec::new()).unwrap().encode().unwrap(),
        ProllyLeaf::new(MapKind::Generic, Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
        Version::new([0x11; 32], Vec::new(), BTreeMap::new(), None, Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
        Recipe::new(4, vec![RecipeSegment::hole(4).unwrap()], None)
            .unwrap()
            .encode(),
        Annotation::new([0x22; 32], Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
    ] {
        assert!(has_valid_structured_magic(&valid_structured));
    }
    assert!(!has_valid_structured_magic(b"short"));
    assert!(!has_valid_structured_magic(b"\x84\x44XXXX"));
    assert!(!has_valid_structured_magic(b"\x84\x44SRT1truncated"));

    for (loc, name, present) in [
        (ObjectLocation::Packed, "packed", true),
        (ObjectLocation::Loose, "loose", true),
        (ObjectLocation::Erased, "erased", false),
        (ObjectLocation::Absent, "absent", false),
    ] {
        assert_eq!(loc.as_str(), name);
        assert_eq!(loc.to_string(), name);
        assert_eq!(loc.is_present(), present);
    }
    assert_eq!(EvictScope::LooseOnly.as_str(), "loose_only");
    assert_eq!(EvictScope::All.to_string(), "all");

    let d_sample = Digest::from_array(Algorithm::Sha256, [0x11; DIGEST_SIZE]).unwrap();
    let st = ObjectStat::new(
        d_sample,
        42,
        ObjectLocation::Packed,
        Some("a.pack".to_owned()),
    );
    assert_eq!(st.digest(), d_sample);
    assert_eq!(st.size(), 42);
    assert_eq!(st.location(), ObjectLocation::Packed);
    assert_eq!(st.pack_name(), Some("a.pack"));

    let bslice = BackingSlice::new("/tmp/obj", 0, 0);
    assert_eq!(bslice.path(), Path::new("/tmp/obj"));
    assert_eq!(bslice.offset(), 0);
    assert_eq!(bslice.len(), 0);
    assert!(bslice.is_empty());

    let tmp = TempDir::new("obj-batch-core");
    let store_dir = tmp.path().join("store");
    assert_eq!(
        ObjectEngine::open(
            store_dir.clone(),
            StoragePolicy::default(),
            Vec::new(),
            None
        )
        .unwrap_err()
        .code(),
        "manifest_error"
    );

    let auto_policy =
        StoragePolicy::new(2048, 4096, 5, 3, NamespaceConfig::default(), Some(4096)).unwrap();
    let mut store_opts = StoreOptions::new();
    store_opts.policy = auto_policy.clone();
    store_opts.profile = Some(Profile::Portable);
    store_opts.durability = Some(DurabilityMode::Os);
    store_opts.namespaces = vec![Namespace::new("refs", NamespaceConfig::default()).unwrap()];

    let store = Store::create(&store_dir, Algorithm::Sha256, &store_opts).unwrap();
    let engine = Arc::clone(store.engine());
    assert!(format!("{engine:?}").contains("ObjectEngine"));
    assert_eq!(engine.root(), store_dir.as_path());
    assert_eq!(engine.manifest().algorithm(), Algorithm::Sha256);
    assert_eq!(engine.policy().pack_target(), 4096);
    assert_eq!(engine.durability(), DurabilityMode::Os);
    assert_eq!(engine.local_backend().root(), store_dir.as_path());
    assert!(engine.sources().is_empty());

    assert_eq!(
        ObjectEngine::create(
            store_dir.clone(),
            Algorithm::Sha256,
            None,
            auto_policy.clone(),
            Vec::new(),
            None,
        )
        .unwrap_err()
        .code(),
        "manifest_error"
    );

    let bad_manifest_dir = tmp.path().join("bad-manifest");
    fs::create_dir_all(&bad_manifest_dir).unwrap();
    fs::write(bad_manifest_dir.join(MANIFEST_NAME), b"\xff").unwrap();
    assert_eq!(
        ObjectEngine::open(
            bad_manifest_dir.clone(),
            auto_policy.clone(),
            Vec::new(),
            None
        )
        .unwrap_err()
        .code(),
        "manifest_error"
    );
    let mut unk_alg_cbor = Vec::new();
    let mut cw = Writer::new(&mut unk_alg_cbor);
    cw.write_map(3, |m| {
        m.write_u64("layout", 1)?;
        m.write_bytes("store_id", &[0x22; STORE_ID_SIZE])?;
        m.write_str("algorithm", "md5")
    })
    .unwrap();
    cw.finish().unwrap();
    fs::write(bad_manifest_dir.join(MANIFEST_NAME), &unk_alg_cbor).unwrap();
    assert_eq!(
        ObjectEngine::open(bad_manifest_dir, auto_policy.clone(), Vec::new(), None)
            .unwrap_err()
            .code(),
        "unknown_algorithm"
    );

    let fault_src = Arc::new(FakeTier::default());
    fault_src.inject_fault(
        MANIFEST_NAME,
        InjectedFault::Integrity {
            message: "corrupt remote manifest".to_owned(),
        },
    );
    ObjectEngine::open(
        store_dir.clone(),
        auto_policy,
        vec![fault_src],
        Some(DurabilityMode::Os),
    )
    .unwrap();

    let empty_b = store.batch().unwrap();
    assert!(format!("{empty_b:?}").contains("WriteBatch"));
    empty_b.commit().unwrap();

    let mut b_err = store.batch().unwrap();
    assert_eq!(
        b_err
            .put_raw(b"hello", Some(&[0xAA; DIGEST_SIZE]), 0)
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );
    assert_eq!(
        b_err
            .put_unchunked_stream(&mut FailingReader::new(vec![1, 2, 3]), None)
            .unwrap_err()
            .code(),
        "io"
    );
    assert_eq!(
        b_err
            .put_unchunked_stream(&mut FailingReader::new(vec![0xAB; 2200]), None)
            .unwrap_err()
            .code(),
        "io"
    );
    assert_eq!(
        b_err
            .put_unchunked_stream(
                &mut Cursor::new(vec![0x4Du8; 3200]),
                Some(&[0x00; DIGEST_SIZE]),
            )
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );
    assert_eq!(
        b_err
            .put_chunked_stream(&mut Cursor::new(b""), 4096, 8192, 16384)
            .unwrap_err()
            .code(),
        "empty_recipe"
    );
    assert_eq!(
        b_err
            .put_chunked_stream(&mut FailingReader::new(vec![1, 2]), 4096, 8192, 16384)
            .unwrap_err()
            .code(),
        "io"
    );
    let d_ref_tmp = b_err.put(b"ref-guard").unwrap();
    b_err
        .set_ref("k", d_ref_tmp, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    assert_eq!(b_err.commit().unwrap_err().code(), "invalid_policy");

    let loose_blob = vec![0x3Cu8; 3000];
    let d_loose_raw = compute_digest_bytes(&loose_blob, Algorithm::Sha256).unwrap();
    let loose_path = engine.loose_path(&d_loose_raw);
    fs::create_dir_all(loose_path.parent().unwrap()).unwrap();
    fs::write(&loose_path, b"corrupt-short").unwrap();

    let disk_small = tmp.path().join("disk_small.bin");
    fs::write(&disk_small, b"disk-small-file").unwrap();
    let disk_big = tmp.path().join("disk_big.bin");
    fs::write(&disk_big, vec![0x5Au8; 9000]).unwrap();

    let mut b_write = store.batch().unwrap();
    let d_small = b_write.put(b"after-loose-midx").unwrap();
    assert_eq!(b_write.put(b"after-loose-midx").unwrap(), d_small);
    let d_loose = b_write.put(&loose_blob).unwrap();
    assert_eq!(b_write.put(&loose_blob).unwrap(), d_loose);
    let _ = b_write.put_file(&disk_small).unwrap();
    let _ = b_write
        .put_file_with_chunking(&disk_small, 15, Some(4096))
        .unwrap();
    let (d_chunked, sz_chunked, is_chunked) = b_write
        .put_file_with_chunking(&disk_big, 9000, Some(4096))
        .unwrap();
    assert!(is_chunked);
    assert_eq!(sz_chunked, 9000);
    assert!(b_write.has_visible(d_small.as_bytes()));
    assert!(b_write.is_privately_staged(d_small.as_bytes()));
    assert_eq!(
        b_write.get_visible(d_small.as_bytes()).unwrap(),
        b"after-loose-midx"
    );
    assert_eq!(b_write.get_visible(d_loose.as_bytes()).unwrap(), loose_blob);
    b_write.commit().unwrap();

    let mut b_dedup = store.batch().unwrap();
    assert_eq!(b_dedup.put(b"after-loose-midx").unwrap(), d_small);
    assert_eq!(b_dedup.put(&loose_blob).unwrap(), d_loose);
    assert_eq!(
        b_dedup.get_visible(d_small.as_bytes()).unwrap(),
        b"after-loose-midx"
    );
    b_dedup.commit().unwrap();

    let rdr_chunked = store.open_object(d_chunked).unwrap();
    assert!(!rdr_chunked.is_empty());
    assert!(format!("{rdr_chunked:?}").contains("ObjectReader"));
    let mut peek = [0u8; 4];
    assert_eq!(rdr_chunked.read_at(0, &mut []).unwrap(), 0);
    assert_eq!(rdr_chunked.read_at(99_999, &mut peek).unwrap(), 0);

    make_writable(&loose_path);
    fs::write(&loose_path, vec![0x99u8; 3000]).unwrap();
    fs::write(store_dir.join("index").join("verified.log"), b"").unwrap();
    assert_eq!(store.get(d_loose).unwrap_err().code(), "digest_mismatch");
    let mut b_heal = store.batch().unwrap();
    let _ = b_heal
        .put_unchunked_stream(&mut Cursor::new(&loose_blob), Some(&d_loose_raw))
        .unwrap();
    b_heal.commit().unwrap();
    assert_eq!(store.get(d_loose).unwrap(), loose_blob);

    for entry in fs::read_dir(store_dir.join("objects").join("pack")).unwrap() {
        let p = entry.unwrap().path();
        if p.extension().and_then(|e| e.to_str()) == Some("idx") {
            remove_sealed_all(&p).unwrap();
        }
    }
    remove_sealed_all(store_dir.join("index").join("midx")).unwrap();
    fs::write(
        store_dir.join("index").join("verified.log"),
        b"corrupt-45-bytes-not-valid-crc32c-record-000000",
    )
    .unwrap();
    let healed = Store::open(&store_dir, &store_opts).unwrap();
    assert_eq!(healed.get(d_small).unwrap(), b"after-loose-midx");

    let writer_store = Store::open(&store_dir, &store_opts).unwrap();
    let mut bw = writer_store.batch().unwrap();
    let d_cross = bw.put(b"cross-engine-sealed-item").unwrap();
    bw.commit().unwrap();
    assert_eq!(healed.get(d_cross).unwrap(), b"cross-engine-sealed-item");

    let p1 = engine.extract_to_cache(d_small.as_bytes()).unwrap();
    let p2 = engine.extract_to_cache(d_small.as_bytes()).unwrap();
    assert_eq!(p1, p2);
    make_writable(&p1);
    fs::write(&p1, b"tampered-extracted").unwrap();
    let p3 = engine.extract_to_cache(d_small.as_bytes()).unwrap();
    assert_eq!(fs::read(&p3).unwrap(), b"after-loose-midx");

    let put_raw_obj = |bytes: &[u8], hint: u8| -> Digest {
        let mut b = store.batch().unwrap();
        let raw = b.put_raw(bytes, None, hint).unwrap();
        b.commit().unwrap();
        Digest::from_array(Algorithm::Sha256, raw).unwrap()
    };
    let short_chunk_d = put_raw_obj(b"10bytes---", KIND_HINT_BLOB);
    let bad_chunk_rec = Recipe::new(
        50,
        vec![RecipeSegment::chunk(*short_chunk_d.as_bytes(), 50).unwrap()],
        None,
    )
    .unwrap();
    let d_bad_chunk = put_raw_obj(&bad_chunk_rec.encode(), KIND_HINT_STRUCTURED);
    assert!(
        store
            .open_recipe(d_bad_chunk)
            .unwrap()
            .read_at(0, &mut [0u8; 50])
            .is_err()
    );

    let bad_slice_rec = Recipe::new(
        20,
        vec![RecipeSegment::slice(*short_chunk_d.as_bytes(), 8, 20).unwrap()],
        None,
    )
    .unwrap();
    let d_bad_slice = put_raw_obj(&bad_slice_rec.encode(), KIND_HINT_STRUCTURED);
    assert_eq!(
        store
            .open_recipe(d_bad_slice)
            .unwrap()
            .read_at(0, &mut [0u8; 20])
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );

    let overflow_slice_rec = Recipe::new(
        10,
        vec![RecipeSegment::slice(*short_chunk_d.as_bytes(), u64::MAX, 10).unwrap()],
        None,
    )
    .unwrap();
    let d_ov_slice = put_raw_obj(&overflow_slice_rec.encode(), KIND_HINT_STRUCTURED);
    assert_eq!(
        store
            .open_recipe(d_ov_slice)
            .unwrap()
            .read_at(1, &mut [0u8; 8])
            .unwrap_err()
            .code(),
        "out_of_range"
    );

    let child_small_rec = Recipe::new(
        5,
        vec![RecipeSegment::literal(b"12345".to_vec()).unwrap()],
        None,
    )
    .unwrap();
    let d_child_small = put_raw_obj(&child_small_rec.encode(), KIND_HINT_STRUCTURED);
    let bad_span_rec = Recipe::new(
        20,
        vec![RecipeSegment::span(*d_child_small.as_bytes(), 20).unwrap()],
        None,
    )
    .unwrap();
    let d_bad_span = put_raw_obj(&bad_span_rec.encode(), KIND_HINT_STRUCTURED);
    assert_eq!(
        store
            .open_recipe(d_bad_span)
            .unwrap()
            .read_at(0, &mut [0u8; 20])
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );

    let valid_comp = Recipe::new(
        10 + 5 + 4 + 5,
        vec![
            RecipeSegment::hole(10).unwrap(),
            RecipeSegment::literal(b"HELLO".to_vec()).unwrap(),
            RecipeSegment::slice(*short_chunk_d.as_bytes(), 2, 4).unwrap(),
            RecipeSegment::span(*d_child_small.as_bytes(), 5).unwrap(),
        ],
        None,
    )
    .unwrap();
    let d_valid_comp = put_raw_obj(&valid_comp.encode(), KIND_HINT_STRUCTURED);
    let mut comp_out = [0u8; 24];
    assert_eq!(
        store
            .open_recipe(d_valid_comp)
            .unwrap()
            .read_at(0, &mut comp_out)
            .unwrap(),
        24
    );
    assert_eq!(&comp_out[..10], &[0u8; 10]);
    assert_eq!(&comp_out[10..15], b"HELLO");
    assert_eq!(&comp_out[15..19], b"byte");
    assert_eq!(&comp_out[19..24], b"12345");

    let victim_chunk = put_raw_obj(b"erased-recipe-chunk", KIND_HINT_BLOB);
    let actor = Subject::new(SubjectKind::Person, "op").unwrap();
    store.erase(victim_chunk, &actor, "redact").unwrap();
    assert_eq!(
        store.open_object(victim_chunk).unwrap_err().code(),
        "object_erased"
    );
    assert_eq!(
        store
            .evict(victim_chunk, EvictScope::LooseOnly)
            .unwrap_err()
            .code(),
        "object_erased"
    );
    let erased_chunk_rec = Recipe::new(
        19,
        vec![RecipeSegment::chunk(*victim_chunk.as_bytes(), 19).unwrap()],
        None,
    )
    .unwrap();
    let d_erased_rec = put_raw_obj(&erased_chunk_rec.encode(), KIND_HINT_STRUCTURED);
    assert_eq!(
        store
            .open_recipe(d_erased_rec)
            .unwrap()
            .read_at(0, &mut [0u8; 8])
            .unwrap_err()
            .code(),
        "object_erased"
    );

    let sha_dir = store_dir.join("objects").join("sha256");
    fs::write(sha_dir.join("stray-file"), b"ignore").unwrap();
    fs::create_dir_all(sha_dir.join(".hidden")).unwrap();
    let ab_dir = sha_dir.join("ab");
    fs::create_dir_all(ab_dir.join("nested_dir")).unwrap();
    fs::write(ab_dir.join(".stage.part"), b"ignore").unwrap();
    fs::write(
        store_dir.join("objects").join("pack").join(".pack.part"),
        b"ignore",
    )
    .unwrap();
    let listing_no_sz = engine.build_listing(false).unwrap();
    assert!(listing_no_sz.pack_sizes().is_empty());
    engine.rebuild_index().unwrap();

    let bogus_hex = "ab".to_owned() + &"cd".repeat(31);
    let bogus_loose = ab_dir.join(&bogus_hex[2..]);
    fs::write(&bogus_loose, b"mismatched-loose-bytes").unwrap();
    assert_eq!(
        engine.rebuild_index().unwrap_err().code(),
        "digest_mismatch"
    );
    fs::remove_file(&bogus_loose).unwrap();

    let big_pack_dir = tmp.path().join("big-pack-cache");
    let mut cache_opts = StoreOptions::new();
    cache_opts.policy = StoragePolicy::new(
        6 * 1024 * 1024,
        64 * 1024 * 1024,
        0,
        1,
        NamespaceConfig::default(),
        None,
    )
    .unwrap();
    cache_opts.durability = Some(DurabilityMode::Os);
    let cache_store = Store::create(&big_pack_dir, Algorithm::Sha256, &cache_opts).unwrap();
    let mut cb = cache_store.batch().unwrap();
    let d_oh = cb.put(&vec![b'O'; 4_500_000]).unwrap();
    let d_b1 = cb.put(&vec![b'1'; 3_000_000]).unwrap();
    let d_b2 = cb.put(&vec![b'2'; 3_000_000]).unwrap();
    let d_b3 = cb.put(&vec![b'3'; 3_000_000]).unwrap();
    let d_b4 = cb.put(&vec![b'4'; 3_000_000]).unwrap();
    cb.commit().unwrap();
    assert_eq!(cache_store.get(d_oh).unwrap().len(), 4_500_000);
    assert_eq!(cache_store.get(d_b1).unwrap().len(), 3_000_000);
    assert_eq!(cache_store.get(d_b1).unwrap().len(), 3_000_000);
    assert_eq!(cache_store.get(d_b2).unwrap().len(), 3_000_000);
    cache_store.erase(d_b1, &actor, "evict-from-cache").unwrap();
    assert_eq!(cache_store.get(d_b3).unwrap().len(), 3_000_000);
    assert_eq!(cache_store.get(d_b4).unwrap().len(), 3_000_000);
}

#[test]
fn remote_packs_erase_rewrites_and_source_fault_matrix() {
    let tmp = TempDir::new("remote-faults");
    let policy = StoragePolicy::new(4096, 65_536, 5, 3, NamespaceConfig::default(), None).unwrap();

    let samples: Vec<Vec<u8>> = (0..32u32)
        .map(|i| format!("remote-dict-sample-{i:03}-common-strongroom-header").into_bytes())
        .collect();
    let dict_raw = train_dictionary(&samples, 2048).unwrap();
    let d_rdict = compute_digest_bytes(&dict_raw, Algorithm::Sha256).unwrap();
    let r_plain_bytes = b"remote-plain-base-0123456789abcdef".to_vec();
    let d_rplain = compute_digest_bytes(&r_plain_bytes, Algorithm::Sha256).unwrap();
    let r_zstd_bytes = b"remote-zstd-body-remote-zstd-body-remote-zstd-body".to_vec();
    let d_rzstd = compute_digest_bytes(&r_zstd_bytes, Algorithm::Sha256).unwrap();
    let r_dict_user = b"remote-dict-sample-777-common-strongroom-header-tail".to_vec();
    let d_rdict_u = compute_digest_bytes(&r_dict_user, Algorithm::Sha256).unwrap();
    let r_delta_user = b"remote-plain-base-0123456789abcdef-delta-ext".to_vec();
    let d_rdelta_u = compute_digest_bytes(&r_delta_user, Algorithm::Sha256).unwrap();

    let (rpack, ridx, rp_digest) = build_pack_and_idx(
        &[
            PackInputEntry::plain(d_rdict, dict_raw.clone(), 0).unwrap(),
            PackInputEntry::plain(d_rplain, r_plain_bytes.clone(), 0).unwrap(),
            PackInputEntry::new(
                d_rzstd,
                compress_zstd(&r_zstd_bytes, 3).unwrap(),
                r_zstd_bytes.len() as u64,
                0,
                Encoding::Zstd,
                None,
                0,
            )
            .unwrap(),
            PackInputEntry::new(
                d_rdict_u,
                compress_zstd_dict(&r_dict_user, &dict_raw, 3).unwrap(),
                r_dict_user.len() as u64,
                0,
                Encoding::ZstdDict,
                Some(d_rdict),
                0,
            )
            .unwrap(),
            PackInputEntry::new(
                d_rdelta_u,
                compress_zstd_delta(&r_delta_user, &r_plain_bytes, 3).unwrap(),
                r_delta_user.len() as u64,
                0,
                Encoding::ZstdDelta,
                Some(d_rplain),
                0,
            )
            .unwrap(),
        ],
        Algorithm::Sha256,
    )
    .unwrap();
    let rstem = hex_encode(&rp_digest);

    let list_tier = Arc::new(FakeTier::new(TierCapabilities::default()));
    list_tier
        .put(&format!("objects/pack/{rstem}.pack"), &rpack, false, None)
        .unwrap();
    list_tier
        .put(&format!("objects/pack/{rstem}.idx"), &ridx, false, None)
        .unwrap();

    let replica1 = Arc::new(
        ObjectEngine::create(
            tmp.path().join("rep1"),
            Algorithm::Sha256,
            None,
            policy.clone(),
            vec![list_tier.clone()],
            Some(DurabilityMode::Os),
        )
        .unwrap(),
    );
    assert_eq!(replica1.get(&d_rzstd, None).unwrap(), r_zstd_bytes);
    assert_eq!(replica1.get(&d_rdict_u, None).unwrap(), r_dict_user);
    assert_eq!(replica1.get(&d_rdelta_u, None).unwrap(), r_delta_user);

    let late_bytes = b"late-published-remote-pack-object".to_vec();
    let d_late = compute_digest_bytes(&late_bytes, Algorithm::Sha256).unwrap();
    let (lpack, lidx, lp_digest) = build_pack_and_idx(
        &[PackInputEntry::plain(d_late, late_bytes.clone(), 0).unwrap()],
        Algorithm::Sha256,
    )
    .unwrap();
    let lstem = hex_encode(&lp_digest);
    list_tier
        .put(&format!("objects/pack/{lstem}.pack"), &lpack, false, None)
        .unwrap();
    list_tier
        .put(&format!("objects/pack/{lstem}.idx"), &lidx, false, None)
        .unwrap();
    assert_eq!(replica1.get(&d_late, None).unwrap(), late_bytes);
    let rdr_remote = replica1.open_object(&d_late).unwrap();
    let mut rbuf = [0u8; 4];
    assert_eq!(rdr_remote.read_at(0, &mut rbuf).unwrap(), 4);
    assert_eq!(&rbuf, b"late");

    let erase_dir = tmp.path().join("erase-packs");
    let erase_eng = ObjectEngine::create(
        erase_dir.clone(),
        Algorithm::Sha256,
        None,
        policy,
        Vec::new(),
        Some(DurabilityMode::Os),
    )
    .unwrap();
    let p_dir = erase_dir.join("objects").join("pack");
    fs::create_dir_all(&p_dir).unwrap();
    fs::write(p_dir.join(format!("{lstem}.pack")), &lpack).unwrap();
    fs::write(p_dir.join(format!("{lstem}.idx")), &lidx).unwrap();
    let d_solo = compute_digest_bytes(b"solo-packed-victim", Algorithm::Sha256).unwrap();
    let (spack, sidx, sp_d) = build_pack_and_idx(
        &[PackInputEntry::plain(d_solo, b"solo-packed-victim".to_vec(), 0).unwrap()],
        Algorithm::Sha256,
    )
    .unwrap();
    let sstem = hex_encode(&sp_d);
    fs::write(p_dir.join(format!("{sstem}.pack")), &spack).unwrap();
    fs::write(p_dir.join(format!("{sstem}.idx")), &sidx).unwrap();
    fs::write(p_dir.join(format!("{rstem}.pack")), &rpack).unwrap();
    fs::write(p_dir.join(format!("{rstem}.idx")), &ridx).unwrap();
    erase_eng.rebuild_index().unwrap();

    erase_eng
        .erase(&d_solo, SubjectKind::Person, "op", "wipe solo", Some(10))
        .unwrap();
    assert!(!p_dir.join(format!("{sstem}.pack")).exists());
    erase_eng
        .erase(
            &d_rdict,
            SubjectKind::Person,
            "op",
            "wipe dict base",
            Some(11),
        )
        .unwrap();
    assert_eq!(erase_eng.get(&d_rplain, None).unwrap(), r_plain_bytes);
    assert_eq!(erase_eng.get(&d_rzstd, None).unwrap(), r_zstd_bytes);
    assert_eq!(erase_eng.get(&d_rdict_u, None).unwrap(), r_dict_user);
    assert_eq!(erase_eng.get(&d_rdelta_u, None).unwrap(), r_delta_user);
    assert_eq!(erase_eng.get(&d_late, None).unwrap(), late_bytes);

    let payload = b"target-remote-object-bytes".to_vec();
    let digest = compute_digest_bytes(&payload, Algorithm::Sha256).unwrap();
    let hex = hex_encode(&digest);
    let loose_key = format!("objects/sha256/{}/{}", &hex[..2], &hex[2..]);
    let (valid_pack, valid_idx, pack_d) = build_pack_and_idx(
        &[PackInputEntry::plain(digest, payload.clone(), 0).unwrap()],
        Algorithm::Sha256,
    )
    .unwrap();
    let stem = hex_encode(&pack_d);
    let pack_key = format!("objects/pack/{stem}.pack");
    let idx_key = format!("objects/pack/{stem}.idx");

    let run_with_sources = |label: &str, sources: Vec<Arc<dyn TierBackend>>| -> Result<Vec<u8>> {
        let eng = ObjectEngine::create(
            tmp.path().join(label),
            Algorithm::Sha256,
            None,
            StoragePolicy::default(),
            sources,
            Some(DurabilityMode::Os),
        )
        .unwrap();
        eng.get(&digest, None)
    };

    let caps_list = TierCapabilities::default();
    for (name, op, expected_code) in [
        ("list-denied", ScriptedOp::PolicyDenied, "policy_denied"),
        (
            "list-unreach",
            ScriptedOp::Unreachable,
            "source_unavailable",
        ),
        ("list-integ", ScriptedOp::Integrity, "digest_mismatch"),
        ("list-store", ScriptedOp::StoreErr, "store_error"),
    ] {
        let t = Arc::new(ScriptedTierBackend::new(caps_list));
        *t.list_fault.lock().unwrap() = Some(op);
        assert_eq!(
            run_with_sources(name, vec![t]).unwrap_err().code(),
            expected_code
        );
    }

    let caps_nolist = TierCapabilities {
        list_prefix: false,
        ..TierCapabilities::default()
    };
    for (name, op, expected_code) in [
        ("l-denied", ScriptedOp::PolicyDenied, "policy_denied"),
        ("l-unreach", ScriptedOp::Unreachable, "source_unavailable"),
        ("l-integ", ScriptedOp::Integrity, "digest_mismatch"),
    ] {
        let t = Arc::new(ScriptedTierBackend::new(caps_nolist));
        t.get_faults
            .lock()
            .unwrap()
            .insert("listing.cbor".to_owned(), op);
        assert_eq!(
            run_with_sources(name, vec![t]).unwrap_err().code(),
            expected_code
        );
    }
    let t_bad_cbor = Arc::new(ScriptedTierBackend::new(caps_nolist));
    t_bad_cbor.insert("listing.cbor", b"\xff".to_vec());
    assert_eq!(
        run_with_sources("l-badcbor", vec![t_bad_cbor])
            .unwrap_err()
            .code(),
        "invalid_cbor"
    );

    let listing_no_sizes = TierListing::new(
        [0x55; STORE_ID_SIZE],
        vec![format!("{stem}.pack")],
        Vec::new(),
        BTreeMap::new(),
    )
    .unwrap()
    .encode();

    let t_idx_miss = Arc::new(ScriptedTierBackend::new(caps_nolist));
    t_idx_miss.insert("listing.cbor", listing_no_sizes.clone());
    assert_eq!(
        run_with_sources("idx-miss", vec![t_idx_miss])
            .unwrap_err()
            .code(),
        "object_missing"
    );

    let t_idx_denied = Arc::new(ScriptedTierBackend::new(caps_nolist));
    t_idx_denied.insert("listing.cbor", listing_no_sizes.clone());
    t_idx_denied
        .get_faults
        .lock()
        .unwrap()
        .insert(idx_key.clone(), ScriptedOp::PolicyDenied);
    assert_eq!(
        run_with_sources("idx-denied", vec![t_idx_denied])
            .unwrap_err()
            .code(),
        "policy_denied"
    );

    let t_idx_integ = Arc::new(ScriptedTierBackend::new(caps_nolist));
    t_idx_integ.insert("listing.cbor", listing_no_sizes.clone());
    t_idx_integ
        .get_faults
        .lock()
        .unwrap()
        .insert(idx_key.clone(), ScriptedOp::Integrity);
    assert_eq!(
        run_with_sources("idx-integ", vec![t_idx_integ])
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );

    let t_head_denied = Arc::new(ScriptedTierBackend::new(caps_nolist));
    t_head_denied.insert("listing.cbor", listing_no_sizes);
    t_head_denied.insert(&pack_key, valid_pack.clone());
    t_head_denied.insert(&idx_key, valid_idx.clone());
    t_head_denied
        .head_faults
        .lock()
        .unwrap()
        .insert(pack_key.clone(), ScriptedOp::PolicyDenied);
    assert_eq!(
        run_with_sources("head-denied", vec![t_head_denied])
            .unwrap_err()
            .code(),
        "policy_denied"
    );

    let t_rng_denied = Arc::new(ScriptedTierBackend::new(caps_list));
    t_rng_denied.insert(&pack_key, valid_pack.clone());
    t_rng_denied.insert(&idx_key, valid_idx.clone());
    t_rng_denied
        .range_faults
        .lock()
        .unwrap()
        .insert(pack_key.clone(), ScriptedOp::PolicyDenied);
    assert_eq!(
        run_with_sources("rng-denied", vec![t_rng_denied])
            .unwrap_err()
            .code(),
        "policy_denied"
    );

    let t_rng_unreach = Arc::new(ScriptedTierBackend::new(caps_list));
    t_rng_unreach.insert(&pack_key, valid_pack.clone());
    t_rng_unreach.insert(&idx_key, valid_idx.clone());
    t_rng_unreach
        .range_faults
        .lock()
        .unwrap()
        .insert(pack_key.clone(), ScriptedOp::Unreachable);
    assert_eq!(
        run_with_sources("rng-unreach", vec![t_rng_unreach])
            .unwrap_err()
            .code(),
        "source_unavailable"
    );

    let t_short_pack = Arc::new(ScriptedTierBackend::new(caps_list));
    t_short_pack.insert(&pack_key, vec![0u8; 40]);
    t_short_pack.insert(&idx_key, valid_idx.clone());
    assert_eq!(
        run_with_sources("short-pack", vec![t_short_pack])
            .unwrap_err()
            .code(),
        "truncated"
    );

    let mut mismatch_pack = valid_pack.clone();
    mismatch_pack[17] = Encoding::Zstd.to_u8();
    let t_hdr_mm = Arc::new(ScriptedTierBackend::new(caps_list));
    t_hdr_mm.insert(&pack_key, mismatch_pack);
    t_hdr_mm.insert(&idx_key, valid_idx.clone());
    assert_eq!(
        run_with_sources("hdr-mismatch", vec![t_hdr_mm])
            .unwrap_err()
            .code(),
        "invalid_format"
    );

    let mut trunc_pay_pack = valid_pack.clone();
    trunc_pay_pack[16 + 12..16 + 20].copy_from_slice(&999_999u64.to_be_bytes());
    let t_trunc_pay = Arc::new(ScriptedTierBackend::new(caps_list));
    t_trunc_pay.insert(&pack_key, trunc_pay_pack);
    t_trunc_pay.insert(&idx_key, valid_idx.clone());
    assert_eq!(
        run_with_sources("trunc-pay", vec![t_trunc_pay])
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );

    let mut bad_crc_pack = valid_pack;
    bad_crc_pack[36] ^= 0xFF;
    let t_bad_crc = Arc::new(ScriptedTierBackend::new(caps_list));
    t_bad_crc.insert(&pack_key, bad_crc_pack);
    t_bad_crc.insert(&idx_key, valid_idx);
    assert_eq!(
        run_with_sources("bad-crc", vec![t_bad_crc])
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );

    let wrong_bytes = b"wrong!-remote-object-bytes".to_vec();
    let (_, wrong_idx_for_crc, _) = build_pack_and_idx(
        &[PackInputEntry::plain(digest, wrong_bytes.clone(), 0).unwrap()],
        Algorithm::Sha256,
    )
    .unwrap();
    let (wrong_pack_actual, _, _) = build_pack_and_idx(
        &[PackInputEntry::plain(
            compute_digest_bytes(&wrong_bytes, Algorithm::Sha256).unwrap(),
            wrong_bytes,
            0,
        )
        .unwrap()],
        Algorithm::Sha256,
    )
    .unwrap();
    let t_wrong_digest = Arc::new(ScriptedTierBackend::new(caps_list));
    t_wrong_digest.insert(&pack_key, wrong_pack_actual);
    t_wrong_digest.insert(&idx_key, wrong_idx_for_crc);
    assert_eq!(
        run_with_sources("wrong-content-digest", vec![t_wrong_digest])
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );

    let base_b = b"remote-delta-base".to_vec();
    let d_base_b = compute_digest_bytes(&base_b, Algorithm::Sha256).unwrap();
    let delta_pay = compress_zstd_delta(&payload, &base_b, 3).unwrap();
    let (dpack, didx, _) = build_pack_and_idx(
        &[
            PackInputEntry::plain(d_base_b, base_b, 0).unwrap(),
            PackInputEntry::new(
                digest,
                delta_pay.clone(),
                payload.len() as u64,
                0,
                Encoding::ZstdDelta,
                Some(d_base_b),
                0,
            )
            .unwrap(),
        ],
        Algorithm::Sha256,
    )
    .unwrap();
    let parsed_didx = decode_idx(&didx, Algorithm::Sha256).unwrap();
    let delta_row = parsed_didx.lookup(&digest).unwrap();
    let mut one_idx_body = Vec::new();
    one_idx_body.extend_from_slice(MAGIC_IDX);
    one_idx_body.extend_from_slice(&0u16.to_be_bytes());
    one_idx_body.extend_from_slice(&0u16.to_be_bytes());
    one_idx_body.extend_from_slice(&1u32.to_be_bytes());
    one_idx_body.extend_from_slice(parsed_didx.pack_digest());
    for bucket in 0..FANOUT_SIZE {
        let v = u32::from(bucket >= (digest[0] as usize));
        one_idx_body.extend_from_slice(&v.to_be_bytes());
    }
    one_idx_body.extend_from_slice(&digest);
    one_idx_body.extend_from_slice(&delta_row.offset.to_be_bytes());
    one_idx_body.extend_from_slice(&delta_row.plain_size.to_be_bytes());
    one_idx_body.extend_from_slice(&delta_row.crc32c.to_be_bytes());
    one_idx_body.push(Encoding::ZstdDelta.to_u8());
    one_idx_body.push(0);
    one_idx_body.extend_from_slice(&0u16.to_be_bytes());
    let one_idx = with_sha256_trailer(one_idx_body);

    let t_no_ref_in_idx = Arc::new(ScriptedTierBackend::new(caps_list));
    t_no_ref_in_idx.insert(&pack_key, dpack.clone());
    t_no_ref_in_idx.insert(&idx_key, one_idx.clone());
    assert_eq!(
        run_with_sources("no-ref-in-idx", vec![t_no_ref_in_idx])
            .unwrap_err()
            .code(),
        "missing_ref_target"
    );

    let mut no_hdr_ref_pack = Vec::new();
    no_hdr_ref_pack.extend_from_slice(&dpack[..delta_row.offset as usize]);
    no_hdr_ref_pack.extend_from_slice(&[0, Encoding::ZstdDelta.to_u8(), 0, 0]);
    no_hdr_ref_pack.extend_from_slice(&delta_row.plain_size.to_be_bytes());
    no_hdr_ref_pack.extend_from_slice(&(delta_pay.len() as u64).to_be_bytes());
    no_hdr_ref_pack.extend_from_slice(&delta_pay);
    let pad = pad_len_8(20 + delta_pay.len());
    no_hdr_ref_pack.extend_from_slice(&[0u8; 8][..pad]);
    no_hdr_ref_pack.extend_from_slice(&[0u8; DIGEST_SIZE]);
    let t_no_hdr_ref = Arc::new(ScriptedTierBackend::new(caps_list));
    t_no_hdr_ref.insert(&pack_key, no_hdr_ref_pack);
    t_no_hdr_ref.insert(&idx_key, one_idx);
    assert_eq!(
        run_with_sources("no-hdr-ref", vec![t_no_hdr_ref])
            .unwrap_err()
            .code(),
        "missing_ref_target"
    );

    let mut chain = Vec::new();
    let s0 = b"rchain-0".to_vec();
    let mut pd = compute_digest_bytes(&s0, Algorithm::Sha256).unwrap();
    let mut pp = s0.clone();
    chain.push(PackInputEntry::plain(pd, s0, 0).unwrap());
    for step in 1..=(MAX_PACK_REF_DEPTH + 1) {
        let np = format!("rchain-{step}").into_bytes();
        let nd = compute_digest_bytes(&np, Algorithm::Sha256).unwrap();
        let dp = compress_zstd_delta(&np, &pp, 3).unwrap();
        chain.push(
            PackInputEntry::new(nd, dp, np.len() as u64, 0, Encoding::ZstdDelta, Some(pd), 0)
                .unwrap(),
        );
        pd = nd;
        pp = np;
    }
    let dp_leaf = compress_zstd_delta(&payload, &pp, 3).unwrap();
    chain.push(
        PackInputEntry::new(
            digest,
            dp_leaf,
            payload.len() as u64,
            0,
            Encoding::ZstdDelta,
            Some(pd),
            0,
        )
        .unwrap(),
    );
    let (deep_rpack, deep_ridx, _) = build_pack_and_idx(&chain, Algorithm::Sha256).unwrap();
    let t_deep = Arc::new(ScriptedTierBackend::new(caps_list));
    t_deep.insert(&pack_key, deep_rpack);
    t_deep.insert(&idx_key, deep_ridx);
    assert_eq!(
        run_with_sources("deep-remote-chain", vec![t_deep])
            .unwrap_err()
            .code(),
        "max_depth"
    );

    let t_corrupt_loose = Arc::new(ScriptedTierBackend::new(caps_list));
    t_corrupt_loose.insert(&loose_key, b"corrupted-remote-loose".to_vec());
    assert_eq!(
        run_with_sources("loose-corrupt-only", vec![t_corrupt_loose.clone()])
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );
    let t_good_loose = Arc::new(ScriptedTierBackend::new(caps_list));
    t_good_loose.insert(&loose_key, payload.clone());
    assert_eq!(
        run_with_sources("loose-failover", vec![t_corrupt_loose, t_good_loose]).unwrap(),
        payload
    );

    for (name, op, code) in [
        ("loose-denied", ScriptedOp::PolicyDenied, "policy_denied"),
        ("loose-missing", ScriptedOp::Missing, "object_missing"),
        ("loose-store", ScriptedOp::StoreErr, "store_error"),
    ] {
        let t = Arc::new(ScriptedTierBackend::new(caps_list));
        t.get_faults.lock().unwrap().insert(loose_key.clone(), op);
        assert_eq!(run_with_sources(name, vec![t]).unwrap_err().code(), code);
    }

    assert_eq!(hex_decode_exact::<DIGEST_SIZE>(&hex, false), Some(digest));
    let sb_misc = ScriptedTierBackend::new(caps_list);
    assert!(sb_misc.put("k", b"abcd", false, None).unwrap());
    assert_eq!(sb_misc.local_path("k").unwrap(), None);
    assert!(sb_misc.get_range("absent", 0, 1, None).is_err());
    assert!(sb_misc.get_range("k", 2, 10, None).is_err());
    assert!(sb_misc.head("absent", None).is_err());
    sb_misc.remove("k", None).unwrap();

    let one_entry = PackInputEntry::new(
        compute_digest_bytes(b"plain-none-check", Algorithm::Sha256).unwrap(),
        b"plain-none-check".to_vec(),
        16,
        KIND_HINT_BLOB,
        Encoding::Plain,
        None,
        0,
    )
    .unwrap();
    let (p_bytes, i_bytes, _) = build_pack_and_idx(&[one_entry], Algorithm::Sha256).unwrap();
    let p_idx = decode_idx(&i_bytes, Algorithm::Sha256).unwrap();
    let off0 = p_idx.iter().next().unwrap().offset;
    assert_eq!(
        pack_read_entry(&p_bytes, off0, None, None, Algorithm::Sha256).unwrap(),
        b"plain-none-check"
    );

    // MidxFileReader pack-table / fanout truncation & merge_midx_incremental new/excluded packs.
    let midx_tmp = TempDir::new("midx-trunc");
    let mut trunc_pt = Vec::new();
    trunc_pt.extend_from_slice(MAGIC_MIDX);
    trunc_pt.extend_from_slice(&0u16.to_be_bytes());
    trunc_pt.extend_from_slice(&350u16.to_be_bytes());
    trunc_pt.extend_from_slice(&0u32.to_be_bytes());
    for _ in 0..341 {
        trunc_pt.extend_from_slice(&1u16.to_be_bytes());
        trunc_pt.push(b'p');
    }
    trunc_pt.push(0);
    let trunc_pt_path = midx_tmp.path().join("trunc_pt.midx");
    fs::write(&trunc_pt_path, with_sha256_trailer(trunc_pt)).unwrap();
    assert_eq!(
        MidxFileReader::open(&trunc_pt_path).err().unwrap().code(),
        "truncated"
    );

    let mut trunc_fo = Vec::new();
    trunc_fo.extend_from_slice(MAGIC_MIDX);
    trunc_fo.extend_from_slice(&0u16.to_be_bytes());
    trunc_fo.extend_from_slice(&1u16.to_be_bytes());
    trunc_fo.extend_from_slice(&0u32.to_be_bytes());
    trunc_fo.extend_from_slice(&5u16.to_be_bytes());
    trunc_fo.extend_from_slice(b"a.pck");
    trunc_fo.extend_from_slice(&[0u8; FANOUT_BYTES - 1]);
    let trunc_fo_path = midx_tmp.path().join("trunc_fo.midx");
    fs::write(&trunc_fo_path, with_sha256_trailer(trunc_fo)).unwrap();
    assert_eq!(
        MidxFileReader::open(&trunc_fo_path).err().unwrap().code(),
        "truncated"
    );

    let base_midx_bytes = build_midx::<String>(&[], &[], Algorithm::Sha256).unwrap();
    let base_midx = decode_midx(&base_midx_bytes, Algorithm::Sha256).unwrap();
    let row0 = p_idx.iter().next().unwrap();
    let mut ex_packs = std::collections::BTreeSet::new();
    ex_packs.insert("excluded.pack".to_owned());
    let (_, merged_m) = merge_midx_incremental(
        &base_midx,
        &[
            NewSealedPack {
                pack_name: "kept.pack".to_owned(),
                entries: vec![(row0, KIND_HINT_BLOB)],
            },
            NewSealedPack {
                pack_name: "excluded.pack".to_owned(),
                entries: vec![(row0, KIND_HINT_BLOB)],
            },
        ],
        &[],
        &ex_packs,
        &std::collections::BTreeSet::new(),
        |_| false,
        Algorithm::Sha256,
    )
    .unwrap();
    assert_eq!(merged_m.pack_names(), &["kept.pack".to_owned()]);

    assert!(
        read_optional_bytes(&midx_tmp.path().join("missing"))
            .unwrap()
            .is_none()
    );
    assert!(read_optional_bytes(midx_tmp.path()).is_err());
}

#[cfg(feature = "blake3")]
#[test]
fn blake3_loose_write_bao_eof_and_tail_slices() {
    let tmp = TempDir::new("b3-cov");
    let mut opts = StoreOptions::new();
    opts.policy = StoragePolicy::new(512, 8192, 5, 3, NamespaceConfig::default(), None).unwrap();
    opts.durability = Some(DurabilityMode::Os);
    let store = Store::create(tmp.path().join("b3"), Algorithm::Blake3, &opts).unwrap();

    let data: Vec<u8> = (0..3500u32).map(|i| ((i * 13 + 7) & 0xFF) as u8).collect();
    let mut b = store.batch().unwrap();
    let d = b.put(&data).unwrap();
    assert_eq!(b.put(&data).unwrap(), d);
    b.commit().unwrap();

    let rdr = store.open_object(d).unwrap();
    let mut tail = [0u8; 100];
    assert_eq!(rdr.read_at(0, &mut []).unwrap(), 0);
    assert_eq!(rdr.read_at(5000, &mut tail).unwrap(), 0);
    assert_eq!(rdr.read_at(3400, &mut tail).unwrap(), 100);
    assert_eq!(&tail[..], &data[3400..3500]);

    let bao_file = store
        .root()
        .join("index")
        .join("outboards")
        .join(format!("{}.bao", d.to_hex()));
    let _ = livery_os::unlink_retry(bao_file).unwrap();
    let rdr_mem = store.open_object(d).unwrap();
    assert!(rdr_mem.backing_file().is_some());
    assert_eq!(rdr_mem.read_at(0, &mut tail).unwrap(), 100);
    assert_eq!(&tail[..], &data[..100]);
}

#[test]
fn remote_fetch_healing_verified_log_fallback_and_missing_pack_recovery() {
    let tmp = TempDir::new("obj-batch-rem");
    let mut remote_opts = StoreOptions::new();
    remote_opts.policy =
        StoragePolicy::new(64, 4096, 5, 3, NamespaceConfig::default(), None).unwrap();
    remote_opts.durability = Some(DurabilityMode::None);
    let remote_root = tmp.path().join("remote");
    let remote = Store::create(&remote_root, Algorithm::Sha256, &remote_opts).unwrap();

    // Populate remote with: a small SRV1 Version, a loose SRR1 Recipe (> 64B), and a loose blob.
    let mut rb = remote.batch().unwrap();
    let r_empty_tree = rb.put_tree(&Tree::new(Vec::new()).unwrap()).unwrap();
    let r_ver = Version::new(
        *r_empty_tree.as_bytes(),
        Vec::new(),
        BTreeMap::new(),
        None,
        Vec::new(),
    )
    .unwrap();
    let r_ver_d = rb.put_version(&r_ver).unwrap();
    let r_big_blob = vec![b'R'; 200];
    let r_big_d = rb.put(&r_big_blob).unwrap();
    let r_rec = Recipe::new(
        200,
        vec![
            RecipeSegment::chunk(*r_big_d.as_bytes(), 100).unwrap(),
            RecipeSegment::literal(vec![b'L'; 100]).unwrap(),
        ],
        None,
    )
    .unwrap();
    let r_rec_d = rb.put_recipe(&r_rec).unwrap();
    rb.commit().unwrap();

    let mut local_opts = remote_opts.clone();
    local_opts.sources = vec![Source::Folder(FolderSource::new(
        &remote_root,
        FillPolicy::Copy,
    ))];
    let local = Store::create(tmp.path().join("local"), Algorithm::Sha256, &local_opts).unwrap();

    // 1. Remote fetch of small SRV1 Version via `get` (packs SRV1 and updates index/dag in persist_fetched_object).
    let got_ver = local.get(r_ver_d).unwrap();
    assert_eq!(got_ver, r_ver.encode().unwrap());

    // 2. `open_recipe` remote fetch of an SRR1 Recipe and `open_object` on a loose blob, plus local loose SRR1 Recipe!
    let rdr_remote_rec = local.open_recipe(r_rec_d).unwrap();
    assert_eq!(rdr_remote_rec.len(), 200);
    let mut buf10 = [0u8; 10];
    assert_eq!(rdr_remote_rec.read_at(0, &mut buf10).unwrap(), 10);
    assert_eq!(&buf10, &[b'R'; 10]);
    // Now `r_rec_d` is stored locally as a loose SRR1 Recipe (> 64B): re-opening hits loose recipe branch!
    let rdr_local_loose_rec = local.open_recipe(r_rec_d).unwrap();
    assert_eq!(rdr_local_loose_rec.len(), 200);

    // Remote fetch via `open_object` on a fresh uncached blob in remote:
    let mut rb2 = remote.batch().unwrap();
    let r_fresh_d = rb2.put(&[b'Z'; 150]).unwrap();
    rb2.commit().unwrap();
    let rdr_remote_blob = local.open_object(r_fresh_d).unwrap();
    assert!(rdr_remote_blob.backing_file().is_some());

    // 3. `publish_loose_bytes` when loose_path already exists (valid and corrupt), and `BackingSlice` size mismatch.
    local
        .engine()
        .publish_loose_bytes(r_fresh_d.as_bytes(), &[b'Z'; 150], KIND_HINT_BLOB)
        .unwrap();
    let fresh_loose = local.engine().loose_path(r_fresh_d.as_bytes());
    make_writable(&fresh_loose);
    // Same-size corrupt loose file hits `objects.rs:1037-1038` (`put(..., if_none_match=true)` returns `Ok(false)` and `file_matches_digest` is `false`):
    fs::write(&fresh_loose, [b'X'; 150]).unwrap();
    local
        .engine()
        .publish_loose_bytes(r_fresh_d.as_bytes(), &[b'Z'; 150], KIND_HINT_BLOB)
        .unwrap();
    assert_eq!(fs::read(&fresh_loose).unwrap(), vec![b'Z'; 150]);
    make_writable(&fresh_loose);
    fs::write(&fresh_loose, b"short-corrupt").unwrap();
    assert!(rdr_remote_blob.backing_file().is_none());
    local
        .engine()
        .publish_loose_bytes(r_fresh_d.as_bytes(), &[b'Z'; 150], KIND_HINT_BLOB)
        .unwrap();
    assert_eq!(fs::read(&fresh_loose).unwrap(), vec![b'Z'; 150]);

    // 4. `is_verified_loose`, `open_object`, `backing_file`, `stat_raw`, and `record_and_verify_existing_local`
    // when `index/midx` is removed and `verified.log` is consulted or absent.
    let midx_p = local.root().join("index").join("midx");
    let vlog_p = local.root().join("index").join("verified.log");
    let _ = livery_os::unlink_retry(&midx_p);
    let _ = livery_os::unlink_retry(&vlog_p);
    // `stat_raw` without midx finds loose file via metadata fallback; `record_and_verify_existing_local` checks `file_matches_digest`.
    assert_eq!(
        local.stat(r_fresh_d).unwrap().location(),
        ObjectLocation::Loose
    );
    {
        let mut b_chk = local.batch().unwrap();
        assert!(
            b_chk
                .record_and_verify_existing_local(*r_fresh_d.as_bytes())
                .unwrap()
        );
        b_chk.abort();
    }
    // `backing_file` without midx/vlog verifies digest & appends `verified.log`!
    assert!(
        local
            .engine()
            .backing_file(r_fresh_d.as_bytes())
            .unwrap()
            .is_some()
    );
    assert!(vlog_p.is_file());
    // Now `is_verified_loose` hits `verified.log` scan (`true` for `r_fresh_d`, `false` for `r_big_d`).
    assert!(local.engine().is_verified_loose(r_fresh_d.as_bytes(), 150));
    assert!(!local.engine().is_verified_loose(r_big_d.as_bytes(), 200));
    // `open_object` on `r_big_d` without midx/vlog entry verifies & appends `verified.log`.
    let _ = local.open_object(r_big_d).unwrap();
    // Corrupt `r_big_d` loose file (without midx/vlog) -> `open_object` and `backing_file` fail with `Integrity`.
    let big_loose = local.engine().loose_path(r_big_d.as_bytes());
    let _ = livery_os::unlink_retry(&vlog_p);
    make_writable(&big_loose);
    fs::write(&big_loose, vec![b'X'; 200]).unwrap();
    assert_eq!(
        local.open_object(r_big_d).unwrap_err().code(),
        "digest_mismatch"
    );
    assert_eq!(
        local
            .engine()
            .backing_file(r_big_d.as_bytes())
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );
    // Restore `r_big_d` and rebuild index.
    fs::write(&big_loose, &r_big_blob).unwrap();
    local.engine().rebuild_index().unwrap();
    local.engine().clear_caches();

    // 5. `stat_raw`, `read_from_pack`, `get`, `open_object` when midx references a missing loose or missing pack/idx.
    let _ = remove_sealed_all(&big_loose);
    assert_eq!(
        local.stat(r_big_d).unwrap().location(),
        ObjectLocation::Absent
    );
    // Re-fetch `r_big_d` from remote, then test `EvictScope::LooseOnly` with extracted cache & `EvictScope::All`.
    assert_eq!(local.get(r_big_d).unwrap(), r_big_blob);
    let _extracted_ver = local.path(r_ver_d).unwrap();
    assert!(local.evict(r_ver_d, EvictScope::LooseOnly).unwrap());
    let _extracted_big = local.path(r_big_d).unwrap();
    assert!(local.evict(r_big_d, EvictScope::All).unwrap());

    // Missing `.idx` and missing `.pack` in `read_from_pack` / `stat_raw`:
    let mut b_p = local.batch().unwrap();
    let p_small = b_p.put(b"small-pack-obj").unwrap();
    b_p.commit().unwrap();
    let pname = local.stat(p_small).unwrap().pack_name().unwrap().to_owned();
    local.engine().clear_caches();
    let idx_on_disk = local.engine().pack_dir().join(&pname).with_extension("idx");
    let idx_saved = fs::read(&idx_on_disk).unwrap();
    let _ = livery_os::unlink_retry(&idx_on_disk);
    assert!(local.open_object(p_small).is_err());
    let pack_on_disk = local.engine().pack_dir().join(&pname);
    let pack_saved = fs::read(&pack_on_disk).unwrap();
    let _ = livery_os::unlink_retry(&pack_on_disk);
    assert_eq!(
        local.stat(p_small).unwrap().location(),
        ObjectLocation::Absent
    );
    assert!(local.get(p_small).is_err());
    fs::write(&pack_on_disk, pack_saved).unwrap();
    fs::write(&idx_on_disk, idx_saved).unwrap();

    // `backing_file` when loose path is a directory, and on an erased object; `erase` cleaning `index/extracted`.
    let dir_d = Digest::from_array(Algorithm::Sha256, [0x98; 32]).unwrap();
    let dir_loose = local.engine().loose_path(dir_d.as_bytes());
    fs::create_dir_all(&dir_loose).unwrap();
    assert!(
        local
            .engine()
            .backing_file(dir_d.as_bytes())
            .unwrap()
            .is_none()
    );
    fs::remove_dir_all(&dir_loose).unwrap();

    let subj = Subject::new(SubjectKind::Person, "tester").unwrap();
    let _ext_p = local.path(p_small).unwrap();
    local.erase(p_small, &subj, "gdpr").unwrap();
    assert_eq!(
        local
            .engine()
            .backing_file(p_small.as_bytes())
            .unwrap_err()
            .code(),
        "object_erased"
    );
    // `put_unchunked_stream` on an erased loose object:
    let erased_big_bytes = vec![b'E'; 150];
    let mut eb1 = local.batch().unwrap();
    let erased_big_d = eb1.put(&erased_big_bytes).unwrap();
    eb1.commit().unwrap();
    local.erase(erased_big_d, &subj, "gdpr").unwrap();
    let mut eb2 = local.batch().unwrap();
    assert_eq!(
        eb2.put_reader(&mut Cursor::new(&erased_big_bytes))
            .unwrap_err()
            .code(),
        "object_erased"
    );
    eb2.abort();
}

#[test]
fn write_batch_dedup_eviction_fanout_blocker_and_blake3_outboards() {
    let tmp = TempDir::new("obj-batch-dedup");
    let mut remote_opts = StoreOptions::new();
    remote_opts.policy =
        StoragePolicy::new(64, 4096, 5, 3, NamespaceConfig::default(), None).unwrap();
    remote_opts.durability = Some(DurabilityMode::None);
    let remote_root = tmp.path().join("remote");
    let remote = Store::create(&remote_root, Algorithm::Sha256, &remote_opts).unwrap();
    let mut rb = remote.batch().unwrap();
    let r_empty_tree = rb.put_tree(&Tree::new(Vec::new()).unwrap()).unwrap();
    let r_ver = Version::new(
        *r_empty_tree.as_bytes(),
        Vec::new(),
        BTreeMap::new(),
        None,
        Vec::new(),
    )
    .unwrap();
    let r_ver_d = rb.put_version(&r_ver).unwrap();
    let r_fresh_d = rb.put(&[b'Z'; 150]).unwrap();
    rb.commit().unwrap();

    let mut local_opts = remote_opts.clone();
    local_opts.sources = vec![Source::Folder(FolderSource::new(
        &remote_root,
        FillPolicy::Copy,
    ))];
    let local = Store::create(tmp.path().join("local"), Algorithm::Sha256, &local_opts).unwrap();
    let _ = local.get(r_ver_d).unwrap();

    // 6. `WriteBatch` edge cases: `edit_map` algorithm mismatch & missing root, concurrent `already_packed`,
    // `dedup_small_fallback` on SRV1 Version & evicted small blob, and `place_file` failure cleanup.
    #[cfg(feature = "blake3")]
    {
        let b3_d = Digest::from_array(Algorithm::Blake3, [0x11; 32]).unwrap();
        let mut bm = local.batch().unwrap();
        assert_eq!(
            bm.edit_map(Some(b3_d), MapKind::Generic, &[])
                .unwrap_err()
                .code(),
            "invalid_digest"
        );
        assert_eq!(
            bm.edit_map(
                Some(Digest::from_array(Algorithm::Sha256, [0x76; 32]).unwrap()),
                MapKind::Generic,
                &[],
            )
            .unwrap_err()
            .code(),
            "object_missing"
        );
        bm.abort();
    }

    let mut c1 = local.batch().unwrap();
    let mut c2 = local.batch().unwrap();
    let _ = c1.put(b"concurrent-small").unwrap();
    let _ = c2.put(b"concurrent-small").unwrap();
    c1.commit().unwrap();
    c2.commit().unwrap();

    // `dedup_small_fallback` with an already-present SRV1 Version + a small blob present in remote then evicted before commit!
    let mut rb3 = remote.batch().unwrap();
    let ev_small_d = rb3.put(b"evict-me-small").unwrap();
    rb3.commit().unwrap();
    let _ = local.get(ev_small_d).unwrap();
    let mut fb_batch = local.batch().unwrap();
    let _ = fb_batch.put_version(&r_ver).unwrap();
    let _ = fb_batch.put(b"evict-me-small").unwrap();
    assert!(local.evict(ev_small_d, EvictScope::All).unwrap());
    fb_batch.commit().unwrap();
    assert_eq!(
        local.stat(ev_small_d).unwrap().location(),
        ObjectLocation::Packed
    );

    // `place_file` error when fanout prefix in `objects/sha256/<xx>` is blocked by a regular file:
    let blocked_bytes = vec![b'B'; 180];
    let blocked_d = digest_of(&blocked_bytes, Algorithm::Sha256).unwrap();
    let mut fail_b = local.batch().unwrap();
    let _ = fail_b.put(&blocked_bytes).unwrap();
    let fanout_dir = local
        .root()
        .join("objects")
        .join("sha256")
        .join(blocked_d.path_parts().1);
    let _ = remove_sealed_all(&fanout_dir);
    fs::create_dir_all(fanout_dir.parent().unwrap()).unwrap();
    fs::write(&fanout_dir, b"blocker").unwrap();
    assert!(fail_b.commit().is_err());
    let _ = remove_sealed_all(&fanout_dir);

    // 6b. Store without `objects/pack/` dir, non-hex loose entry in `build_listing`, excluded loose in `full_rebuild_midx_locked`, and no-op `evict(All)`.
    let np_store = Store::create(
        tmp.path().join("no-packs-store"),
        Algorithm::Sha256,
        &local_opts,
    )
    .unwrap();
    let np_loose = {
        let mut nb = np_store.batch().unwrap();
        let d = nb.put(&[b'N'; 160]).unwrap();
        nb.commit().unwrap();
        d
    };
    let _ = remove_sealed_all(np_store.root().join("objects").join("pack"));
    let non_hex_dir = np_store.root().join("objects").join("sha256").join("ab");
    fs::create_dir_all(&non_hex_dir).unwrap();
    fs::write(non_hex_dir.join("not_hex_digest"), b"junk").unwrap();
    let _ = np_store.engine().build_listing(false).unwrap();
    let _ = remove_sealed_all(&non_hex_dir);
    let _ = np_store.engine().rebuild_index().unwrap();
    let _ = np_store
        .engine()
        .full_rebuild_midx_locked(
            &std::collections::BTreeSet::new(),
            &std::collections::BTreeSet::from([*np_loose.as_bytes()]),
        )
        .unwrap();
    assert!(!np_store.evict(r_fresh_d, EvictScope::All).unwrap());

    // 7. Blake3 remote loose fetch (writes `.bao`) and 0-byte loose corrupt `.bao` refusal.
    #[cfg(feature = "blake3")]
    {
        let mut b3_opts = StoreOptions::new();
        b3_opts.policy =
            StoragePolicy::new(64, 4096, 5, 3, NamespaceConfig::default(), None).unwrap();
        b3_opts.durability = Some(DurabilityMode::None);
        let b3_rem_root = tmp.path().join("b3-rem");
        let b3_rem = Store::create(&b3_rem_root, Algorithm::Blake3, &b3_opts).unwrap();
        let mut br = b3_rem.batch().unwrap();
        let b3_big = br.put(&[b'3'; 200]).unwrap();
        br.commit().unwrap();

        b3_opts.sources = vec![Source::Folder(FolderSource::new(
            &b3_rem_root,
            FillPolicy::Copy,
        ))];
        let b3_loc = Store::create(tmp.path().join("b3-loc"), Algorithm::Blake3, &b3_opts).unwrap();
        assert_eq!(b3_loc.get(b3_big).unwrap().len(), 200);

        let wrong_b3 = digest_of(b"non-empty", Algorithm::Blake3).unwrap();
        let empty_loose = b3_loc.engine().loose_path(wrong_b3.as_bytes());
        fs::create_dir_all(empty_loose.parent().unwrap()).unwrap();
        fs::write(&empty_loose, b"").unwrap();
        let (_, zero_bao) = build_bao_outboard(b"");
        let bad_bao = b3_loc.engine().outboard_path(wrong_b3.as_bytes());
        fs::create_dir_all(bad_bao.parent().unwrap()).unwrap();
        fs::write(&bad_bao, zero_bao).unwrap();
        assert_eq!(
            b3_loc.open_object(wrong_b3).unwrap_err().code(),
            "digest_mismatch"
        );
    }
}

#[test]
fn pure_rust_ruzstd_frame_dict_delta_and_window_limits() {
    use crate::compression::{
        check_zstd_frame_window, decompress_zstd_delta_pure_bounded,
        decompress_zstd_dict_pure_bounded, decompress_zstd_pure_bounded,
    };

    assert_eq!(decompress_zstd_pure_bounded(b"", 1024).unwrap(), b"");
    assert_eq!(
        decompress_zstd_dict_pure_bounded(b"", b"dict", 1024).unwrap(),
        b""
    );

    let plain = b"pure-rust ruzstd frame payload ".repeat(64);
    let zframe = compress_zstd(&plain, 3).unwrap();
    assert_eq!(
        decompress_zstd_pure_bounded(&zframe, plain.len()).unwrap(),
        plain
    );
    assert_eq!(
        decompress_zstd_pure_bounded(&zframe, plain.len() - 1)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );

    // Multi-frame concatenation exercises the `while pos < data.len()` loop in `run_pure_frame_decoder`.
    let mut two_frames = zframe.clone();
    two_frames.extend_from_slice(&zframe);
    let mut two_plain = plain.clone();
    two_plain.extend_from_slice(&plain);
    assert_eq!(
        decompress_zstd_pure_bounded(&two_frames, two_plain.len()).unwrap(),
        two_plain
    );

    // Formatted zstd dictionary (`0xEC30A437` magic) AND raw unformatted dictionary bytes.
    let samples: Vec<Vec<u8>> = (0..32u32)
        .map(|i| {
            format!("{{\"kind\":\"strongroom\",\"seq\":{i:04},\"prefix\":\"0123456789abcdef\"}}")
                .into_bytes()
        })
        .collect();
    let dict = train_dictionary(&samples, 1024).unwrap();
    let dframe = compress_zstd_dict(&samples[0], &dict, 3).unwrap();
    assert_eq!(
        decompress_zstd_dict_pure_bounded(&dframe, &dict, samples[0].len()).unwrap(),
        samples[0]
    );
    let raw_dict = b"raw-unformatted-dictionary-seed-bytes-0123456789abcdef";
    let raw_delta_as_dict = compress_zstd_delta(&plain, raw_dict, 3).unwrap();
    assert_eq!(
        decompress_zstd_dict_pure_bounded(&raw_delta_as_dict, raw_dict, plain.len()).unwrap(),
        plain
    );

    // Raw-prefix `zstd-delta` (`CCtx::ref_prefix`) decoded purely via `ruzstd`.
    let base: Vec<u8> = (0..90_000u32)
        .map(|i| ((i * 31 + 7) & 0xFF) as u8)
        .collect();
    let mut edited = base.clone();
    edited[45_000..45_016].copy_from_slice(b"PURE_RUST_DELTA!");
    let delta_frame = compress_zstd_delta(&edited, &base, 3).unwrap();
    assert_eq!(
        decompress_zstd_delta_pure_bounded(&delta_frame, &base, edited.len()).unwrap(),
        edited
    );
    assert_eq!(
        decompress_zstd_delta_pure_bounded(b"", &base, 16)
            .unwrap_err()
            .code(),
        "compression_error"
    );

    // RFC 8878 frame window descriptor preflight refusals (`check_zstd_frame_window`).
    assert!(check_zstd_frame_window(b"short", MAX_DELTA_WINDOW_BYTES).is_err());
    assert!(check_zstd_frame_window(b"notzstd!", MAX_DELTA_WINDOW_BYTES).is_err());
    // Truncated non-single-segment window descriptor (5 bytes: magic + FHD=0x00, missing byte 5):
    assert!(check_zstd_frame_window(&[0x28, 0xB5, 0x2F, 0xFD, 0x00], 1024).is_err());
    // Non-single-segment with huge windowLog (`wd = 0xFF` -> `window_log = 10 + 31 = 41` -> > 16 MiB):
    assert!(
        check_zstd_frame_window(
            &[0x28, 0xB5, 0x2F, 0xFD, 0x00, 0xFF],
            MAX_DELTA_WINDOW_BYTES
        )
        .is_err()
    );
    // Single-segment (`FHD = 0x60`, 2-byte FCS + 256, DID=0) valid and truncated:
    assert!(check_zstd_frame_window(&[0x28, 0xB5, 0x2F, 0xFD, 0x60, 0x10], 4096).is_err());
    assert!(check_zstd_frame_window(&[0x28, 0xB5, 0x2F, 0xFD, 0x60, 0x10, 0x00], 4096).is_ok());
    // Single-segment (`FHD = 0x23`, 1-byte FCS + 4-byte DID) & (`FHD = 0xA2`, 4-byte FCS + 2-byte DID) & (`FHD = 0xE1`, 8-byte FCS + 1-byte DID):
    assert!(
        check_zstd_frame_window(&[0x28, 0xB5, 0x2F, 0xFD, 0x23, 1, 2, 3, 4, 100], 4096).is_ok()
    );
    assert!(
        check_zstd_frame_window(
            &[0x28, 0xB5, 0x2F, 0xFD, 0xA2, 1, 2, 0xFF, 0xFF, 0xFF, 0x7F],
            4096
        )
        .is_err()
    );
    assert!(
        check_zstd_frame_window(
            &[0x28, 0xB5, 0x2F, 0xFD, 0xE1, 1, 10, 0, 0, 0, 0, 0, 0, 0],
            4096
        )
        .is_ok()
    );
}

#[test]
fn memory_tier_batch_streaming_blake3_outboards_eviction_and_erasure() {
    // 1. Exercise `ScriptedTierBackend::cas` arms and concurrent `create_in` race when
    // `head(MANIFEST_NAME)` misses while conditional `put(MANIFEST_NAME, ..., true)` loses.
    let race_backend = Arc::new(ScriptedTierBackend::new(TierCapabilities::default()));
    assert!(!race_backend.cas("k", Some(b"absent"), b"v1", None).unwrap());
    assert!(race_backend.cas("k", None, b"v1", None).unwrap());
    assert!(!race_backend.cas("k", None, b"v2", None).unwrap());
    assert!(race_backend.cas("k", Some(b"v1"), b"v2", None).unwrap());

    let seeded_manifest = Manifest::new(
        Algorithm::Sha256,
        LAYOUT_VERSION,
        [0x41; STORE_ID_SIZE],
        None,
    )
    .unwrap()
    .encode();
    race_backend.insert(MANIFEST_NAME, seeded_manifest.clone());
    race_backend
        .head_faults
        .lock()
        .unwrap()
        .insert(MANIFEST_NAME.to_owned(), ScriptedOp::Missing);
    let race_tier: Arc<dyn Tier> = race_backend;
    assert_eq!(
        Store::create_in(race_tier, Algorithm::Sha256, &StoreOptions::new())
            .unwrap_err()
            .code(),
        "manifest_error"
    );

    // 2. Read-only / non-listable tier (`open_in` skips rebuild; `persist_fetched_object`
    // skips writeback when `!conditional_put`).
    let mut mem_opts = StoreOptions::new();
    mem_opts.policy = StoragePolicy::new(64, 4096, 5, 3, NamespaceConfig::default(), None).unwrap();
    mem_opts.durability = Some(DurabilityMode::None);

    let remote_tier: Arc<dyn Tier> = Arc::new(MemoryTier::new());
    let remote_store =
        Store::create_in(Arc::clone(&remote_tier), Algorithm::Sha256, &mem_opts).unwrap();
    let (rem_small_d, rem_large_d) = {
        let mut rb = remote_store.batch().unwrap();
        let ds = rb.put(b"remote-small-item").unwrap();
        let dl = rb.put(&[b'R'; 180]).unwrap();
        rb.commit().unwrap();
        (ds, dl)
    };

    let ro_caps = TierCapabilities {
        random_read: true,
        conditional_put: false,
        cas: false,
        list_prefix: false,
        local_path: false,
        network_fs: true,
    };
    let ro_backend = Arc::new(ScriptedTierBackend::new(ro_caps));
    ro_backend.insert(MANIFEST_NAME, seeded_manifest);
    let mut ro_opts = mem_opts.clone();
    ro_opts.extra_tiers = vec![Arc::clone(&remote_tier)];
    let ro_tier: Arc<dyn Tier> = ro_backend;
    let ro_store = Store::open_in(ro_tier, &ro_opts).unwrap();
    assert_eq!(ro_store.get(rem_small_d).unwrap(), b"remote-small-item");

    // 3. Full `MemoryTier` (`local == None`) store lifecycle: duplicate `create_in`,
    // `expect_root`, `backing_file`, `extract_to_cache`, `append_verified_log`, remote loose
    // fetch + `evict(LooseOnly)` / `evict(All)`, and `WriteBatch` memory streaming paths.
    let mem_tier: Arc<dyn Tier> = Arc::new(MemoryTier::new());
    let mut mem_with_remote = mem_opts.clone();
    mem_with_remote.extra_tiers = vec![Arc::clone(&remote_tier)];
    let mem_store =
        Store::create_in(Arc::clone(&mem_tier), Algorithm::Sha256, &mem_with_remote).unwrap();
    assert_eq!(
        Store::create_in(Arc::clone(&mem_tier), Algorithm::Sha256, &mem_opts)
            .unwrap_err()
            .code(),
        "manifest_error"
    );
    assert_eq!(
        mem_store
            .engine()
            .write_listing("listing.cbor", false)
            .unwrap_err()
            .code(),
        "store_error"
    );
    assert_eq!(
        mem_store
            .engine()
            .backing_file(rem_small_d.as_bytes())
            .unwrap(),
        None
    );
    assert_eq!(
        mem_store.path(rem_small_d).unwrap_err().code(),
        "store_error"
    );
    mem_store
        .engine()
        .append_verified_log(&[0x33; DIGEST_SIZE], 12, KIND_HINT_BLOB)
        .unwrap();

    assert_eq!(mem_store.get(rem_large_d).unwrap().len(), 180);
    assert_eq!(mem_store.get(rem_small_d).unwrap(), b"remote-small-item");
    assert!(mem_store.evict(rem_large_d, EvictScope::LooseOnly).unwrap());
    assert!(mem_store.evict(rem_small_d, EvictScope::All).unwrap());

    // `WriteBatch` memory stream errors, digest mismatch, structured loose promotion, DAG log
    // append + reopen reload, loose dedup, abort cleanup, and tombstoned stream / commit checks.
    let mut mb_err = mem_store.batch().unwrap();
    assert_eq!(
        mb_err
            .put_reader(&mut FailingReader::new(vec![1, 2, 3]))
            .unwrap_err()
            .code(),
        "store_error"
    );
    assert_eq!(
        mb_err
            .put_reader(&mut FailingReader::new(vec![b'H'; 96]))
            .unwrap_err()
            .code(),
        "store_error"
    );
    assert_eq!(
        mb_err
            .put_unchunked_stream(
                &mut Cursor::new(vec![b'M'; 120]),
                Some(&[0xEE; DIGEST_SIZE]),
            )
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );
    let _ = mb_err.put(&[b'A'; 120]).unwrap();
    mb_err.abort();

    let mut mb1 = mem_store.batch().unwrap();
    let empty_tree_d = mb1.put_tree(&Tree::new(Vec::new()).unwrap()).unwrap();
    let big_ver1 = Version::new(
        *empty_tree_d.as_bytes(),
        Vec::new(),
        BTreeMap::new(),
        Some([0x71; DIGEST_SIZE]),
        vec![(
            "message".to_owned(),
            Value::Text("initial memory-tier version exceeding 64-byte pack threshold".to_owned()),
        )],
    )
    .unwrap();
    let big_ver1_bytes = big_ver1.encode().unwrap();
    assert!(big_ver1_bytes.len() > 64);
    let v1_d_blob = mb1.put(&big_ver1_bytes).unwrap();
    assert_eq!(
        mb1.get_visible(v1_d_blob.as_bytes()).unwrap(),
        big_ver1_bytes
    );
    let v1_d = mb1.put_structured(&big_ver1_bytes).unwrap();
    assert_eq!(v1_d, v1_d_blob);
    mb1.commit().unwrap();

    // Second version on `MemoryTier` appends to `index/dag.log` and `index/midx.log`;
    // reopening reloads `index/dag.log` uncached.
    let mut mb2 = mem_store.batch().unwrap();
    let big_ver2 = Version::new(
        *empty_tree_d.as_bytes(),
        vec![*v1_d.as_bytes()],
        BTreeMap::new(),
        Some([0x72; DIGEST_SIZE]),
        vec![(
            "message".to_owned(),
            Value::Text("second memory-tier version appending to dag.log and midx.log".to_owned()),
        )],
    )
    .unwrap();
    let v2_d = mb2.put_version(&big_ver2).unwrap();
    // Dedup existing loose object on `MemoryTier` (`record_and_verify_existing_local` + `put_unchunked_stream_memory` hit).
    assert_eq!(mb2.put(&big_ver1_bytes).unwrap(), v1_d);
    mb2.commit().unwrap();

    let reopened_mem = Store::open_in(Arc::clone(&mem_tier), &mem_with_remote).unwrap();
    let dag_view = reopened_mem.engine().open_dag_view().unwrap();
    assert_eq!(dag_view.total_count(), 2);

    // `append_dag_log_locked` when `dag_state.view` is `None` (on both `MemoryTier` and `LocalTier`).
    let saved_dag_base = mem_tier.get("index/dag", None).unwrap();
    mem_store.engine().clear_dag_files_locked().unwrap();
    mem_tier
        .put("index/dag", &saved_dag_base, false, None)
        .unwrap();
    let dummy_row = DagRow {
        digest: *v2_d.as_bytes(),
        tree: *empty_tree_d.as_bytes(),
        parents: vec![0],
        generation: 2,
        flags: 0,
        bloom: Vec::new(),
    };
    let dummy_log = encode_dag_log_rows(std::slice::from_ref(&dummy_row)).unwrap();
    mem_store
        .engine()
        .append_dag_log_locked(&dummy_log, std::slice::from_ref(&dummy_row))
        .unwrap();

    // Tombstone validation error (`objects.rs` `Tombstone::new` `?`), erased stream refusal,
    // and concurrent erase before `commit()` on `MemoryTier`.
    let alice = Subject::new(SubjectKind::Person, "alice").unwrap();
    assert_eq!(
        mem_store
            .engine()
            .erase(&[0x55; DIGEST_SIZE], SubjectKind::Person, "", "bad", None)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    let erasable_loose = vec![b'E'; 140];
    let erasable_d = {
        let mut b = mem_store.batch().unwrap();
        let d = b.put(&erasable_loose).unwrap();
        b.commit().unwrap();
        d
    };
    mem_store.erase(erasable_d, &alice, "purge").unwrap();
    let mut mb_erased_stream = mem_store.batch().unwrap();
    assert_eq!(
        mb_erased_stream
            .put_reader(&mut Cursor::new(erasable_loose))
            .unwrap_err()
            .code(),
        "object_erased"
    );
    mb_erased_stream.abort();

    let race_small = b"mem-race-small".to_vec();
    let race_loose = vec![b'L'; 130];
    let race_small_d = digest_of(&race_small, Algorithm::Sha256).unwrap();
    let mut mb_race = mem_store.batch().unwrap();
    let _ = mb_race.put(&race_loose).unwrap();
    let _ = mb_race.put(&race_small).unwrap();
    mem_store.erase(race_small_d, &alice, "race").unwrap();
    assert_eq!(mb_race.commit().unwrap_err().code(), "object_erased");

    // LocalTier counterparts: `dedup_small_fallback` structured promotion, `staged_loose`
    // structured promotion, `append_dag_log_locked` with `view == None`, and `TempFile`
    // cleanup when a staged small object is erased before `commit()`.
    let tmp = TempDir::new("batch-local-promotions");
    let local_store =
        Store::create(tmp.path().join("local"), Algorithm::Sha256, &mem_opts).unwrap();
    let small_tree_bytes = Tree::new(Vec::new()).unwrap().encode().unwrap();
    {
        let mut lb0 = local_store.batch().unwrap();
        let _ = lb0.put(&small_tree_bytes).unwrap();
        lb0.commit().unwrap();
    }
    {
        let mut lb1 = local_store.batch().unwrap();
        let _ = lb1.put(&small_tree_bytes).unwrap();
        let _ = lb1.put_structured(&small_tree_bytes).unwrap();
        let _ = lb1.put(&big_ver1_bytes).unwrap();
        let _ = lb1.put_structured(&big_ver1_bytes).unwrap();
        lb1.commit().unwrap();
    }
    let local_dag_base = fs::read(local_store.root().join("index").join("dag")).unwrap();
    local_store.engine().clear_dag_files_locked().unwrap();
    fs::write(
        local_store.root().join("index").join("dag"),
        &local_dag_base,
    )
    .unwrap();
    local_store
        .engine()
        .append_dag_log_locked(&dummy_log, &[dummy_row])
        .unwrap();

    let loc_small = b"local-race-small";
    let loc_small_d = digest_of(loc_small, Algorithm::Sha256).unwrap();
    let mut lb_race = local_store.batch().unwrap();
    let _ = lb_race.put(&[b'T'; 150]).unwrap();
    let _ = lb_race.put(loc_small).unwrap();
    local_store.erase(loc_small_d, &alice, "race").unwrap();
    assert_eq!(lb_race.commit().unwrap_err().code(), "object_erased");

    // 4. `MemoryTier` Blake3 store: streaming loose `.bao` creation, `open_object` whole +
    // `.bao` slice verification, corrupt `.bao` / corrupt loose refusals, and `.bao` erasure.
    #[cfg(feature = "blake3")]
    {
        let b3_tier: Arc<dyn Tier> = Arc::new(MemoryTier::new());
        let b3_store =
            Store::create_in(Arc::clone(&b3_tier), Algorithm::Blake3, &mem_opts).unwrap();
        let b3_payload = vec![b'B'; 2200];
        let b3_d = {
            let mut b = b3_store.batch().unwrap();
            let d = b.put(&b3_payload).unwrap();
            b.commit().unwrap();
            d
        };
        let reader = b3_store.open_object(b3_d).unwrap();
        let mut slice = [0u8; 16];
        assert_eq!(reader.read_at(10, &mut slice).unwrap(), 16);
        assert_eq!(&slice, &[b'B'; 16]);

        let ob_key = b3_store.engine().outboard_key(b3_d.as_bytes());
        let good_ob = b3_tier.get(&ob_key, None).unwrap();
        let (_, bad_ob) = build_bao_outboard(&vec![b'X'; 2200]);
        b3_tier.put(&ob_key, &bad_ob, false, None).unwrap();
        assert_eq!(
            b3_store.open_object(b3_d).unwrap_err().code(),
            "digest_mismatch"
        );
        b3_tier.put(&ob_key, &good_ob, false, None).unwrap();

        let loose_key = b3_store.engine().loose_key(b3_d.as_bytes());
        b3_tier
            .put(&loose_key, b"corrupt-loose", false, None)
            .unwrap();
        assert_eq!(
            b3_store.open_object(b3_d).unwrap_err().code(),
            "digest_mismatch"
        );
        b3_tier.put(&loose_key, &b3_payload, false, None).unwrap();

        b3_store.erase(b3_d, &alice, "purge-b3").unwrap();
        assert!(b3_tier.head(&loose_key, None).is_err());
        assert!(b3_tier.head(&ob_key, None).is_err());
    }
}

#[test]
fn midx_random_access_log_recovery_and_streaming_fold_refusals() {
    use std::collections::BTreeSet;

    let tmp = TempDir::new("midx-ra-fold");
    let small_file = tmp.path().join("small.bin");
    fs::write(&small_file, b"abcd").unwrap();

    // 1. `RandomAccess`: non-NotFound `open_path`, `File` short read & directory IO error,
    // `Tier` short range read, `< 32`-byte `verify_trailer`, and Blake3 `verify_trailer`.
    assert_eq!(
        RandomAccess::open_path(&small_file.join("not_a_dir"))
            .err()
            .unwrap()
            .code(),
        // Windows reports a path below a regular file as absent.
        if cfg!(windows) {
            "object_missing"
        } else {
            "io"
        }
    );
    let ra_file = RandomAccess::open_path(&small_file).unwrap();
    ra_file.read_exact_at(0, &mut []).unwrap();
    assert_eq!(
        ra_file.read_exact_at(2, &mut [0u8; 8]).unwrap_err().code(),
        "digest_mismatch"
    );
    assert_eq!(
        ra_file
            .verify_trailer(Algorithm::Sha256, "short")
            .unwrap_err()
            .code(),
        "truncated"
    );

    #[cfg(unix)]
    {
        let dir_handle = fs::File::open(tmp.path()).unwrap();
        let ra_dir = RandomAccess::File {
            file: dir_handle,
            len: 64,
        };
        assert_eq!(
            ra_dir.read_exact_at(0, &mut [0u8; 4]).unwrap_err().code(),
            "io"
        );
    }

    let short_backend = Arc::new(ScriptedTierBackend::new(TierCapabilities::default()));
    short_backend.insert("k", vec![0u8; 64]);
    *short_backend.short_range.lock().unwrap() = true;
    let short_tier: Arc<dyn Tier> = short_backend;
    let ra_tier = RandomAccess::open_tier(&short_tier, None, "k").unwrap();
    assert_eq!(
        ra_tier.read_exact_at(0, &mut [0u8; 4]).unwrap_err().code(),
        "digest_mismatch"
    );

    #[cfg(feature = "blake3")]
    {
        let mut b3_body = vec![0x5Au8; 128];
        let b3_tr = compute_digest_bytes(&b3_body, Algorithm::Blake3).unwrap();
        b3_body.extend_from_slice(&b3_tr);
        let b3_mem: Arc<dyn Tier> = Arc::new(MemoryTier::new());
        b3_mem.put("b3.midx", &b3_body, false, None).unwrap();
        let ra_b3 = RandomAccess::open_tier(&b3_mem, None, "b3.midx").unwrap();
        ra_b3.verify_trailer(Algorithm::Blake3, "b3.midx").unwrap();
        b3_body[0] ^= 0xFF;
        b3_mem.put("b3.midx", &b3_body, false, None).unwrap();
        let ra_b3_bad = RandomAccess::open_tier(&b3_mem, None, "b3.midx").unwrap();
        assert_eq!(
            ra_b3_bad
                .verify_trailer(Algorithm::Blake3, "b3.midx")
                .unwrap_err()
                .code(),
            "trailer_mismatch"
        );
    }

    // 2. `MidxOverlay` precedence, `encode_midx_log_delta` >65535-byte name skip, and
    // `decode_midx_log` complete torn/corrupt tail matrix.
    let d0 = [0x10u8; DIGEST_SIZE];
    let d1 = [0x40u8; DIGEST_SIZE];
    let d2 = [0x80u8; DIGEST_SIZE];
    let (_, idx1_b, _) = build_pack_and_idx(
        &[PackInputEntry::plain(d1, b"pack1".to_vec(), 0).unwrap()],
        Algorithm::Sha256,
    )
    .unwrap();
    let idx1 = decode_idx(&idx1_b, Algorithm::Sha256).unwrap();
    let sample_pack = NewSealedPack {
        pack_name: "p1.pack".to_owned(),
        entries: idx1.iter().map(|r| (r, KIND_HINT_BLOB)).collect(),
    };

    let mut overlay = MidxOverlay::default();
    overlay.insert_pack(&sample_pack);
    overlay.insert_loose(d1, 5, KIND_HINT_BLOB);
    assert_eq!(overlay.lookup(&d1).unwrap().0.pack_id(), 1);
    overlay.insert_loose(d2, 9, KIND_HINT_BLOB);
    overlay.insert_loose(d2, 9, KIND_HINT_STRUCTURED);
    assert_eq!(
        overlay.lookup(&d2).unwrap().0.kind_hint(),
        KIND_HINT_STRUCTURED
    );

    let huge_name_pack = NewSealedPack {
        pack_name: "p".repeat(65_536),
        entries: Vec::new(),
    };
    assert!(encode_midx_log_delta(&[huge_name_pack], &[]).is_empty());

    let valid_pack_rec = encode_midx_log_delta(std::slice::from_ref(&sample_pack), &[]);
    let valid_loose_rec = encode_midx_log_delta(&[], &[(d0, 11, KIND_HINT_BLOB)]);
    let mut bad_loose_crc = valid_loose_rec.clone();
    *bad_loose_crc.last_mut().unwrap() ^= 0xFF;
    let mut bad_pack_crc = valid_pack_rec.clone();
    *bad_pack_crc.last_mut().unwrap() ^= 0xFF;

    let mut trunc_pack_entries = Vec::new();
    trunc_pack_entries.push(1u8);
    trunc_pack_entries.extend_from_slice(&7u16.to_be_bytes());
    trunc_pack_entries.extend_from_slice(b"p1.pack");
    trunc_pack_entries.extend_from_slice(&2u32.to_be_bytes());

    for corrupt_tail in [
        &[0u8, 1, 2][..],
        bad_loose_crc.as_slice(),
        &[1u8, 0][..],
        &[1u8, 0, 0, 0, 0, 0, 0][..],
        &[1u8, 0, 4, b'a', b'b'][..],
        &[1u8, 0, 2, 0xFF, 0xFE, 0, 0, 0, 0][..],
        trunc_pack_entries.as_slice(),
        bad_pack_crc.as_slice(),
        &[0x7Fu8][..],
    ] {
        let (ps, ls) = decode_midx_log(corrupt_tail);
        assert!(ps.is_empty() && ls.is_empty());
    }

    // 3. `fold_midx_streaming` limits, duplicate delta + packed-over-loose precedence,
    // unsorted base `MidxFileReader`, and `merge_midx_incremental` retained records.
    let base_midx_bytes = build_midx(
        &["p1.pack"],
        &[
            MidxRecord::loose(d0, 11, KIND_HINT_BLOB),
            MidxRecord::new(d1, 1, 16, 5, KIND_HINT_BLOB, 0).unwrap(),
        ],
        Algorithm::Sha256,
    )
    .unwrap();
    let base_midx_path = tmp.path().join("base.midx");
    fs::write(&base_midx_path, &base_midx_bytes).unwrap();
    let base_reader = MidxFileReader::open(&base_midx_path).unwrap();

    // More packs than fit in 16 bits fold, and the file reader opens the result.
    let many_packs: Vec<NewSealedPack> = (0..70_000u32)
        .map(|i| NewSealedPack {
            pack_name: format!("p{i}.pack"),
            entries: Vec::new(),
        })
        .collect();
    let many_bytes = fold_midx_streaming(
        &base_reader,
        &many_packs,
        &[],
        &BTreeSet::new(),
        &BTreeSet::new(),
        |_| true,
        Algorithm::Sha256,
    )
    .unwrap();
    let many_path = tmp.path().join("many-packs");
    fs::write(&many_path, &many_bytes).unwrap();
    let many_reader = MidxFileReader::open(&many_path).unwrap();
    assert!(many_reader.pack_names().len() >= many_packs.len());
    let empty_name_pack = NewSealedPack {
        pack_name: String::new(),
        entries: Vec::new(),
    };
    assert_eq!(
        fold_midx_streaming(
            &base_reader,
            &[empty_name_pack],
            &[],
            &BTreeSet::new(),
            &BTreeSet::new(),
            |_| true,
            Algorithm::Sha256,
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );

    let (_, idx2_b, _) = build_pack_and_idx(
        &[PackInputEntry::plain(d2, b"pack2".to_vec(), 0).unwrap()],
        Algorithm::Sha256,
    )
    .unwrap();
    let idx2 = decode_idx(&idx2_b, Algorithm::Sha256).unwrap();
    let np2 = NewSealedPack {
        pack_name: "p2.pack".to_owned(),
        entries: idx2.iter().map(|r| (r, KIND_HINT_BLOB)).collect(),
    };
    let folded_bytes = fold_midx_streaming(
        &base_reader,
        std::slice::from_ref(&np2),
        &[(d1, 5, KIND_HINT_BLOB), (d2, 5, KIND_HINT_BLOB)],
        &BTreeSet::new(),
        &BTreeSet::new(),
        |_| true,
        Algorithm::Sha256,
    )
    .unwrap();
    let folded = decode_midx(&folded_bytes, Algorithm::Sha256).unwrap();
    // `d1` was packed in `base_reader` and loose in `vlog_entries`, so packed record wins!
    assert_eq!(folded.lookup(&d1).unwrap().pack_id(), 1);
    assert_eq!(folded.lookup(&d2).unwrap().pack_id(), 2);

    // Unsorted Section 4 digests in `base_reader` caught during `fold_midx_streaming`.
    let mut unsorted_body = base_midx_bytes[..base_midx_bytes.len() - DIGEST_SIZE].to_vec();
    let d_sec_off = MIDX_HEADER_SIZE + 2 + "p1.pack".len() + FANOUT_BYTES;
    unsorted_body[d_sec_off..d_sec_off + DIGEST_SIZE].copy_from_slice(&d2);
    unsorted_body[d_sec_off + DIGEST_SIZE..d_sec_off + 2 * DIGEST_SIZE].copy_from_slice(&d0);
    let unsorted_midx_path = tmp.path().join("unsorted.midx");
    fs::write(&unsorted_midx_path, with_sha256_trailer(unsorted_body)).unwrap();
    let unsorted_reader = MidxFileReader::open(&unsorted_midx_path).unwrap();
    assert_eq!(
        fold_midx_streaming(
            &unsorted_reader,
            &[],
            &[],
            &BTreeSet::new(),
            &BTreeSet::new(),
            |_| true,
            Algorithm::Sha256,
        )
        .unwrap_err()
        .code(),
        "unsorted_entries"
    );

    let decoded_base = decode_midx(&base_midx_bytes, Algorithm::Sha256).unwrap();
    let (_, retained) = merge_midx_incremental(
        &decoded_base,
        &[np2],
        &[],
        &BTreeSet::from(["p2.pack".to_owned()]),
        &BTreeSet::new(),
        |_| true,
        Algorithm::Sha256,
    )
    .unwrap();
    assert_eq!(retained.len(), 2);
    assert_eq!(retained.lookup(&d0).unwrap().pack_id(), LOOSE_PACK_ID);
    assert_eq!(retained.lookup(&d1).unwrap().pack_id(), 1);
}

#[test]
fn pack_range_reader_seal_tombstones_and_scrub_corruption_attribution() {
    use std::collections::BTreeSet;

    // 1. `parse_loose_object_rel`, `FileStamp::of` on a directory, and `ObjectEngine::open`
    // non-MissingObject manifest IO error.
    let prefix = "objects/sha256/";
    assert_eq!(parse_loose_object_rel("other/ab/cd", prefix), None);
    assert_eq!(
        parse_loose_object_rel("objects/sha256/ab/cd.tombstone", prefix),
        None
    );
    assert_eq!(
        parse_loose_object_rel("objects/sha256/toponly", prefix),
        None
    );
    assert_eq!(
        parse_loose_object_rel("objects/sha256/.ab/cd", prefix),
        None
    );
    assert_eq!(
        parse_loose_object_rel("objects/sha256/ab/.cd", prefix),
        None
    );
    assert_eq!(
        parse_loose_object_rel("objects/sha256/ab/sub/cd", prefix),
        None
    );
    assert_eq!(
        parse_loose_object_rel("objects/sha256/ab/cd", prefix),
        Some(("ab", "cd"))
    );

    let tmp = TempDir::new("pack-range-scrub");
    let dir_manifest_root = tmp.path().join("dir-manifest");
    fs::create_dir_all(dir_manifest_root.join(MANIFEST_NAME)).unwrap();
    assert_eq!(
        ObjectEngine::open(
            dir_manifest_root,
            StoragePolicy::default(),
            Vec::new(),
            None
        )
        .unwrap_err()
        .code(),
        "io"
    );

    let mut opts = StoreOptions::new();
    opts.policy = StoragePolicy::new(64, 4096, 5, 3, NamespaceConfig::default(), None).unwrap();
    opts.durability = Some(DurabilityMode::None);
    let store = Store::create(tmp.path().join("main"), Algorithm::Sha256, &opts).unwrap();
    let engine = Arc::clone(store.engine());

    let vlog_dir_path = store.root().join("index").join("verified.log");
    fs::create_dir_all(&vlog_dir_path).unwrap();
    let _ = store
        .stat(digest_of(b"probe", Algorithm::Sha256).unwrap())
        .unwrap();
    fs::remove_dir_all(&vlog_dir_path).unwrap();

    // 2. `seal_pack_batches_locked`, `publish_loose_bytes`, `record_published_in_index_locked`,
    // `fold_or_rebuild_midx_locked` (`verified.log` + unsorted base fallback),
    // `merge_or_rebuild_midx_locked` (`new_versions`), and `full_rebuild_midx_bytes_locked`.
    let erased_base_plain = b"erased-delta-base-payload-bytes".to_vec();
    let erased_base_d = compute_digest_bytes(&erased_base_plain, Algorithm::Sha256).unwrap();
    let alice = Subject::new(SubjectKind::Person, "alice").unwrap();
    store
        .erase(engine.wrap_digest(erased_base_d), &alice, "tombstone")
        .unwrap();
    let erased_entry =
        PackInputEntry::plain(erased_base_d, erased_base_plain.clone(), KIND_HINT_BLOB).unwrap();
    let live_plain = b"live-plain-pack-entry".to_vec();
    let live_d = compute_digest_bytes(&live_plain, Algorithm::Sha256).unwrap();
    let live_entry = PackInputEntry::plain(live_d, live_plain.clone(), KIND_HINT_BLOB).unwrap();
    let child_plain = b"erased-delta-base-payload-bytes-child".to_vec();
    let child_d = compute_digest_bytes(&child_plain, Algorithm::Sha256).unwrap();
    let child_delta = PackInputEntry::new(
        child_d,
        compress_zstd_delta(&child_plain, &erased_base_plain, 3).unwrap(),
        child_plain.len() as u64,
        KIND_HINT_BLOB,
        Encoding::ZstdDelta,
        Some(erased_base_d),
        0,
    )
    .unwrap();

    {
        let guard = engine.acquire_seal_lock().unwrap();
        assert_eq!(
            engine
                .seal_pack_batches_locked(&[vec![erased_entry.clone()]], true)
                .unwrap_err()
                .code(),
            "object_erased"
        );
        assert!(
            engine
                .seal_pack_batches_locked(&[vec![erased_entry.clone()]], false)
                .unwrap()
                .is_empty()
        );
        let kept = engine
            .seal_pack_batches_locked(&[vec![erased_entry.clone(), live_entry]], false)
            .unwrap();
        assert_eq!(kept.len(), 1);
        assert_eq!(
            engine
                .seal_pack_batches_locked(&[vec![erased_entry, child_delta]], false)
                .unwrap_err()
                .code(),
            "object_erased"
        );
        assert_eq!(
            engine
                .record_published_in_index_locked(
                    &[],
                    &[(erased_base_d, 10, KIND_HINT_BLOB)],
                    &BTreeSet::new(),
                    &BTreeSet::new(),
                    &[],
                    false,
                )
                .unwrap_err()
                .code(),
            "object_erased"
        );
        guard.release();
    }
    assert_eq!(
        engine
            .publish_loose_bytes(&erased_base_d, &erased_base_plain, KIND_HINT_BLOB)
            .unwrap_err()
            .code(),
        "object_erased"
    );

    // Populate `midx.log` overlay, then trigger `overlay.len() > 0` fold & subsequent no-op.
    let d_b1 = {
        let mut b = store.batch().unwrap();
        let d = b.put(b"batch-one").unwrap();
        b.commit().unwrap();
        d
    };
    let d_b2 = {
        let mut b = store.batch().unwrap();
        let d = b.put(b"batch-two").unwrap();
        b.commit().unwrap();
        d
    };
    assert!(store.root().join("index").join("midx.log").is_file());
    {
        let guard = engine.acquire_seal_lock().unwrap();
        engine
            .record_published_in_index_locked(
                &[],
                &[],
                &BTreeSet::new(),
                &BTreeSet::new(),
                &[],
                false,
            )
            .unwrap();
        assert!(!store.root().join("index").join("midx.log").exists());
        // Second call with empty overlay and `reader_opt.is_some()` hits the no-op fallthrough.
        engine
            .record_published_in_index_locked(
                &[],
                &[],
                &BTreeSet::new(),
                &BTreeSet::new(),
                &[],
                false,
            )
            .unwrap();
        guard.release();
    }

    // Unindexed loose file verified via `backing_file` -> folded from `verified.log`, plus
    // unsorted `index/midx` fallback to `full_rebuild_midx_bytes_locked` and `merge_or_rebuild`
    // with `new_versions`.
    let raw_unindexed = vec![b'U'; 150];
    let d_unindexed = digest_of(&raw_unindexed, Algorithm::Sha256).unwrap();
    let unindexed_path = engine.loose_path(d_unindexed.as_bytes());
    fs::create_dir_all(unindexed_path.parent().unwrap()).unwrap();
    fs::write(&unindexed_path, &raw_unindexed).unwrap();
    assert!(
        engine
            .backing_file(d_unindexed.as_bytes())
            .unwrap()
            .is_some()
    );
    assert!(store.root().join("index").join("verified.log").is_file());
    let _ = engine.load_or_sync_full_midx().unwrap();

    // Craft a valid-trailer 2-entry `index/midx` with swapped Section 4 digests so
    // `open_midx_reader_verified` succeeds and `fold_midx_streaming` falls back to rebuild.
    let good_midx = fs::read(store.root().join("index").join("midx")).unwrap();
    let parsed_midx = decode_midx(&good_midx, Algorithm::Sha256).unwrap();
    let two_midx = build_midx(
        parsed_midx.pack_names(),
        &[
            parsed_midx.lookup(d_b1.as_bytes()).unwrap(),
            parsed_midx.lookup(d_b2.as_bytes()).unwrap(),
        ],
        Algorithm::Sha256,
    )
    .unwrap();
    let mut swapped_body = two_midx[..two_midx.len() - DIGEST_SIZE].to_vec();
    let pnames_bytes: usize = parsed_midx.pack_names().iter().map(|n| 2 + n.len()).sum();
    let d_off = MIDX_HEADER_SIZE + pnames_bytes + FANOUT_BYTES;
    let first_d = swapped_body[d_off..d_off + DIGEST_SIZE].to_vec();
    let second_d = swapped_body[d_off + DIGEST_SIZE..d_off + 2 * DIGEST_SIZE].to_vec();
    swapped_body[d_off..d_off + DIGEST_SIZE].copy_from_slice(&second_d);
    swapped_body[d_off + DIGEST_SIZE..d_off + 2 * DIGEST_SIZE].copy_from_slice(&first_d);
    fs::write(
        store.root().join("index").join("midx"),
        with_sha256_trailer(swapped_body),
    )
    .unwrap();
    engine.invalidate_midx_cache();
    engine
        .append_verified_log(d_unindexed.as_bytes(), 150, KIND_HINT_BLOB)
        .unwrap();
    let healed_midx = engine.load_or_sync_full_midx().unwrap();
    assert!(healed_midx.lookup(d_b1.as_bytes()).is_some());

    let empty_tree_d = {
        let mut b = store.batch().unwrap();
        let td = b.put_tree(&Tree::new(Vec::new()).unwrap()).unwrap();
        b.commit().unwrap();
        td
    };
    let ver = Version::new(
        *empty_tree_d.as_bytes(),
        Vec::new(),
        BTreeMap::new(),
        None,
        Vec::new(),
    )
    .unwrap();
    let ver_d = compute_digest_bytes(&ver.encode().unwrap(), Algorithm::Sha256).unwrap();
    {
        let guard = engine.acquire_seal_lock().unwrap();
        let _ = engine
            .merge_or_rebuild_midx_locked(&[], &BTreeSet::new(), &BTreeSet::new(), &[(ver_d, ver)])
            .unwrap();
        guard.release();
    }

    // 3. `load_pack_meta`, `read_from_pack_with_depth`, and `stat_raw` full refusal matrix.
    let p_item_a = b"pack-matrix-alpha".to_vec();
    let p_item_b = b"pack-matrix-bravo".to_vec();
    let da = compute_digest_bytes(&p_item_a, Algorithm::Sha256).unwrap();
    let db = compute_digest_bytes(&p_item_b, Algorithm::Sha256).unwrap();
    let (valid_pack, valid_idx_b, valid_pdigest) = build_pack_and_idx(
        &[
            PackInputEntry::plain(da, p_item_a.clone(), KIND_HINT_BLOB).unwrap(),
            PackInputEntry::plain(db, p_item_b, KIND_HINT_BLOB).unwrap(),
        ],
        Algorithm::Sha256,
    )
    .unwrap();
    let valid_idx = decode_idx(&valid_idx_b, Algorithm::Sha256).unwrap();
    let da_off = valid_idx.lookup(&da).unwrap().offset;
    let db_off = valid_idx.lookup(&db).unwrap().offset;
    let valid_pname = format!("{}.pack", hex_encode(&valid_pdigest));

    // Scripted tier covering `full_rebuild_midx` range fault (`kh = 0` fallback) + erased pack
    // entry skip, `load_pack_meta` head fault, and post-meta-cache `open_tier` head fault!
    let scripted = Arc::new(ScriptedTierBackend::new(TierCapabilities::default()));
    let scripted_tier: Arc<dyn Tier> = Arc::clone(&scripted) as Arc<dyn Tier>;
    let s_store = Store::create_in(Arc::clone(&scripted_tier), Algorithm::Sha256, &opts).unwrap();
    let s_engine = s_store.engine();
    let s_pack_key = format!("objects/pack/{valid_pname}");
    let s_idx_key = format!("objects/pack/{}.idx", hex_encode(&valid_pdigest));
    scripted.insert(&s_pack_key, valid_pack.clone());
    scripted.insert(&s_idx_key, valid_idx_b.clone());
    let db_stone = Tombstone::new(db, 1, SubjectKind::Person, "alice", "erase", None).unwrap();
    scripted.insert(s_engine.tombstone_key(&db), db_stone.encode());
    scripted
        .range_faults
        .lock()
        .unwrap()
        .insert(s_pack_key.clone(), ScriptedOp::StoreErr);
    let rebuilt_s = s_engine.rebuild_index().unwrap();
    assert!(rebuilt_s.lookup(&da).is_some());
    assert!(rebuilt_s.lookup(&db).is_none());
    scripted.range_faults.lock().unwrap().clear();

    // `load_pack_meta` head error:
    scripted
        .head_faults
        .lock()
        .unwrap()
        .insert(s_pack_key.clone(), ScriptedOp::StoreErr);
    assert_eq!(
        s_engine
            .read_from_pack_with_depth(&valid_pname, Some(da_off), &da, 0)
            .unwrap_err()
            .code(),
        "store_error"
    );
    scripted.head_faults.lock().unwrap().clear();

    // Populate `load_pack_meta` cache via `da`, then inject `head_faults` on `s_pack_key` and
    // read uncached `db` (`db` has no `plain_cache` entry) to hit `open_tier` `Err(other)`!
    let _ = s_engine
        .read_from_pack_with_depth(&valid_pname, Some(da_off), &da, 0)
        .unwrap();
    scripted
        .head_faults
        .lock()
        .unwrap()
        .insert(s_pack_key.clone(), ScriptedOp::StoreErr);
    assert_eq!(
        s_engine
            .read_from_pack_with_depth(&valid_pname, Some(db_off), &db, 0)
            .unwrap_err()
            .code(),
        "store_error"
    );
    // And if the `.pack` vanishes after `load_pack_meta` cached it (`MissingObject` -> `Ok(None)`):
    scripted.head_faults.lock().unwrap().clear();
    scripted.remove(&s_pack_key, None).unwrap();
    assert!(
        s_engine
            .read_from_pack_with_depth(&valid_pname, Some(db_off), &db, 0)
            .unwrap()
            .is_none()
    );

    // Bounded `max_pack_entry_bytes` span check (`span_u64 > max_pack_entry_bytes + 128`).
    let mut tiny_opts = opts.clone();
    tiny_opts.max_pack_entry_bytes = 16;
    tiny_opts.policy =
        StoragePolicy::new(16, 1 << 20, 5, 3, NamespaceConfig::default(), None).unwrap();
    let tiny_tier: Arc<dyn Tier> = Arc::new(MemoryTier::new());
    let tiny_store =
        Store::create_in(Arc::clone(&tiny_tier), Algorithm::Sha256, &tiny_opts).unwrap();
    let big_entry_bytes = vec![0x7Au8; 256];
    let big_entry_d = compute_digest_bytes(&big_entry_bytes, Algorithm::Sha256).unwrap();
    let (big_p, big_i, big_pd) = build_pack_and_idx(
        &[PackInputEntry::plain(big_entry_d, big_entry_bytes, KIND_HINT_BLOB).unwrap()],
        Algorithm::Sha256,
    )
    .unwrap();
    let big_pname = format!("{}.pack", hex_encode(&big_pd));
    tiny_tier
        .put(&format!("objects/pack/{big_pname}"), &big_p, false, None)
        .unwrap();
    tiny_tier
        .put(
            &format!("objects/pack/{}.idx", hex_encode(&big_pd)),
            &big_i,
            false,
            None,
        )
        .unwrap();
    assert_eq!(
        tiny_store
            .engine()
            .read_from_pack_with_depth(&big_pname, None, &big_entry_d, 0)
            .unwrap_err()
            .code(),
        "out_of_range"
    );

    // Remaining `read_from_pack_with_depth` refusals on `tiny_tier` (with normal limit store):
    let p_tier: Arc<dyn Tier> = Arc::new(MemoryTier::new());
    let p_store = Store::create_in(Arc::clone(&p_tier), Algorithm::Sha256, &opts).unwrap();
    let p_eng = p_store.engine();

    let put_pack_pair = |name: &str, pack_b: &[u8], idx_b: &[u8]| {
        p_eng.clear_caches();
        let stem = name.strip_suffix(".pack").unwrap();
        p_tier
            .put(&format!("objects/pack/{name}"), pack_b, false, None)
            .unwrap();
        p_tier
            .put(&format!("objects/pack/{stem}.idx"), idx_b, false, None)
            .unwrap();
    };

    // Max depth refusal:
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("any.pack", None, &da, MAX_PACK_REF_DEPTH + 1)
            .unwrap_err()
            .code(),
        "max_depth"
    );
    // Truncated `< 48`-byte pack:
    put_pack_pair("trunc.pack", &[0u8; 20], &valid_idx_b);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("trunc.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "truncated"
    );
    // Digest absent from `.idx`, and `offset_hint != idx_row.offset`:
    put_pack_pair("valid.pack", &valid_pack, &valid_idx_b);
    assert!(
        p_eng
            .read_from_pack_with_depth("valid.pack", None, &[0xEE; DIGEST_SIZE], 0)
            .unwrap()
            .is_none()
    );
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("valid.pack", Some(da_off + 8), &da, 0)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    // `slice_end <= entry_offset` (empty 48-byte pack paired with `valid_idx_b`):
    let (empty_pack, _, _) = build_pack_and_idx(&[], Algorithm::Sha256).unwrap();
    put_pack_pair("span.pack", &empty_pack, &valid_idx_b);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("span.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    // Bad pack magic & unsupported pack flags:
    let mut bad_magic_p = valid_pack.clone();
    bad_magic_p[0] = b'X';
    put_pack_pair("magic.pack", &bad_magic_p, &valid_idx_b);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("magic.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "bad_magic"
    );
    let mut bad_flags_p = valid_pack.clone();
    bad_flags_p[8] = 1;
    put_pack_pair("flags.pack", &bad_flags_p, &valid_idx_b);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("flags.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );
    // Entry header vs `.idx` row mismatch, truncated `payload_len`, and CRC32C mismatch:
    let mut hdr_mismatch_p = valid_pack.clone();
    hdr_mismatch_p[da_off as usize + 1] = Encoding::Zstd.to_u8();
    put_pack_pair("hdrmis.pack", &hdr_mismatch_p, &valid_idx_b);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("hdrmis.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    let mut trunc_pay_p = valid_pack.clone();
    let plen_pos = da_off as usize + 12;
    trunc_pay_p[plen_pos..plen_pos + 8].copy_from_slice(&9999u64.to_be_bytes());
    put_pack_pair("truncpay.pack", &trunc_pay_p, &valid_idx_b);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("truncpay.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "truncated"
    );
    let mut bad_crc_p = valid_pack.clone();
    bad_crc_p[da_off as usize + 20] ^= 0xFF;
    put_pack_pair("badcrc.pack", &bad_crc_p, &valid_idx_b);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("badcrc.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );

    // Custom single-entry packs for `ZstdDelta` without `ref_digest`, `ZstdDelta` with
    // absent `ref_digest`, corrupt `Zstd` payload, and `Plain` payload failing digest check:
    let make_single_pack =
        |enc: Encoding, has_ref: Option<[u8; DIGEST_SIZE]>, payload: &[u8], plain_sz: u64| {
            let mut body = Vec::new();
            body.extend_from_slice(MAGIC_PACK);
            body.extend_from_slice(&0u16.to_be_bytes());
            body.extend_from_slice(&0u16.to_be_bytes());
            body.extend_from_slice(&1u32.to_be_bytes());
            body.push(0);
            body.push(enc.to_u8());
            body.push(0);
            body.push(u8::from(has_ref.is_some()));
            body.extend_from_slice(&plain_sz.to_be_bytes());
            body.extend_from_slice(&(payload.len() as u64).to_be_bytes());
            if let Some(rd) = has_ref {
                body.extend_from_slice(&rd);
            }
            body.extend_from_slice(payload);
            let pad = pad_len_8(body.len() - PACK_HEADER_SIZE);
            body.extend_from_slice(&[0u8; 8][..pad]);
            let pack_b = with_sha256_trailer(body);
            let idx_b = build_idx_for_decoded_pack(
                vec![IdxEntry {
                    digest: da,
                    offset: 16,
                    plain_size: plain_sz,
                    crc32c: crc32c(payload),
                    encoding: enc,
                    flags: 0,
                }],
                [0x11; DIGEST_SIZE],
                Algorithm::Sha256,
            )
            .unwrap();
            (pack_b, idx_b)
        };

    let (noref_p, noref_i) = make_single_pack(Encoding::ZstdDelta, None, b"abcd", 4);
    put_pack_pair("noref.pack", &noref_p, &noref_i);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("noref.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "missing_ref_target"
    );

    let (absref_p, absref_i) =
        make_single_pack(Encoding::ZstdDelta, Some([0xCC; DIGEST_SIZE]), b"abcd", 4);
    put_pack_pair("absref.pack", &absref_p, &absref_i);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("absref.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "missing_ref_target"
    );

    let (badz_p, badz_i) = make_single_pack(Encoding::Zstd, None, b"not-zstd", 4);
    put_pack_pair("badz.pack", &badz_p, &badz_i);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("badz.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "compression_error"
    );

    let (wrongd_p, wrongd_i) = make_single_pack(Encoding::Plain, None, b"wrong-bytes", 11);
    put_pack_pair("wrongd.pack", &wrongd_p, &wrongd_i);
    assert_eq!(
        p_eng
            .read_from_pack_with_depth("wrongd.pack", None, &da, 0)
            .unwrap_err()
            .code(),
        "digest_mismatch"
    );

    // `stat_raw` retry loop when a `.pack` listed in `index/midx` has been deleted on disk:
    let st_tier: Arc<dyn Tier> = Arc::new(MemoryTier::new());
    let st_store = Store::create_in(Arc::clone(&st_tier), Algorithm::Sha256, &opts).unwrap();
    let st_d = {
        let mut b = st_store.batch().unwrap();
        let d = b.put(b"vanishing-pack-entry").unwrap();
        b.commit().unwrap();
        d
    };
    let st_pname = st_store.stat(st_d).unwrap().pack_name().unwrap().to_owned();
    st_tier
        .remove(&format!("objects/pack/{st_pname}"), None)
        .unwrap();
    assert_eq!(
        st_store.stat(st_d).unwrap().location(),
        ObjectLocation::Absent
    );

    // 4. `scrub()` complete corruption, overlay, erasure, and missing-object attribution matrix!
    let sc_backend = Arc::new(ScriptedTierBackend::new(TierCapabilities::default()));
    let sc_tier: Arc<dyn Tier> = Arc::clone(&sc_backend) as Arc<dyn Tier>;
    let sc_store = Store::create_in(Arc::clone(&sc_tier), Algorithm::Sha256, &opts).unwrap();
    let sc_eng = sc_store.engine();

    // Missing `index/midx` branch:
    sc_backend.remove("index/midx", None).unwrap();
    assert_eq!(sc_store.scrub().unwrap().checked, 0);

    // Base `index/midx` entries (`base_packed_d`, `base_erased_d`, `vanished_pack_d`,
    // `vanished_loose_d`) followed by L0 `index/midx.log` overlay entries (`ov_packed_d`,
    // `ov_erased_d`, `fault_loose_d`).
    let (base_packed_d, base_erased_d, vanished_loose_d) = {
        let mut b = sc_store.batch().unwrap();
        let d1 = b.put(b"sc-base-packed-1").unwrap();
        let d2 = b.put(b"sc-base-erased-2").unwrap();
        let dl = b.put(&[b'V'; 120]).unwrap();
        b.commit().unwrap();
        (d1, d2, dl)
    };
    let base_pname = sc_store
        .stat(base_packed_d)
        .unwrap()
        .pack_name()
        .unwrap()
        .to_owned();

    // Commit a second batch to populate L0 `index/midx.log` (`overlay` non-empty!):
    let (ov_packed_d, ov_erased_d, fault_loose_d, erased_loose_d) = {
        let mut b = sc_store.batch().unwrap();
        let d3 = b.put(b"sc-overlay-packed-3").unwrap();
        let d4 = b.put(b"sc-overlay-erased-4").unwrap();
        let dl_f = b.put(&[b'F'; 130]).unwrap();
        let dl_e = b.put(&[b'X'; 140]).unwrap();
        b.commit().unwrap();
        (d3, d4, dl_f, dl_e)
    };
    let ov_pname = sc_store
        .stat(ov_packed_d)
        .unwrap()
        .pack_name()
        .unwrap()
        .to_owned();
    assert!(sc_backend.head("index/midx.log", None).is_ok());

    // Place tombstones directly for `base_erased_d`, `ov_erased_d`, and `erased_loose_d`
    // without rewriting packs/midx yet so `scrub()` exercises tombstone skips across
    // `overlay`, `midx`, `.idx` rows, and loose files!
    for ed in [base_erased_d, ov_erased_d, erased_loose_d] {
        let stone = Tombstone::new(*ed.as_bytes(), 1, SubjectKind::Person, "a", "r", None).unwrap();
        sc_backend.insert(sc_eng.tombstone_key(ed.as_bytes()), stone.encode());
    }

    // Corrupt `base_pname` entry payload WITH a valid recomputed `.pack` SHA-256 trailer
    // (`pack_trailer_ok == true`, `pack_read_entry_bounded` fails -> line 3407)!
    let base_pkey = format!("objects/pack/{base_pname}");
    let mut base_pbytes = sc_backend.get(&base_pkey, None).unwrap();
    let body_end = base_pbytes.len() - DIGEST_SIZE;
    base_pbytes[24] ^= 0xFF;
    let resigned = with_sha256_trailer(base_pbytes[..body_end].to_vec());
    sc_backend.insert(&base_pkey, resigned);

    // Non-hex loose key, vanished loose key, and get-faulting loose key:
    sc_backend.insert("objects/sha256/ab/not_hex_digest", b"junk".to_vec());
    sc_backend
        .remove(&sc_eng.loose_key(vanished_loose_d.as_bytes()), None)
        .unwrap();
    let fault_loose_key = sc_eng.loose_key(fault_loose_d.as_bytes());
    sc_backend
        .get_faults
        .lock()
        .unwrap()
        .insert(fault_loose_key, ScriptedOp::StoreErr);

    // First scrub pass: `ov_pname` fails `tier.get` (indexed) + `unindexed_fault.pack` fails `tier.get` (unindexed).
    let ov_pkey = format!("objects/pack/{ov_pname}");
    sc_backend.insert("objects/pack/unindexed_fault.pack", b"dummy".to_vec());
    sc_backend
        .get_faults
        .lock()
        .unwrap()
        .insert(ov_pkey.clone(), ScriptedOp::StoreErr);
    sc_backend.get_faults.lock().unwrap().insert(
        "objects/pack/unindexed_fault.pack".to_owned(),
        ScriptedOp::StoreErr,
    );
    let rep1 = sc_store.scrub().unwrap();
    assert!(rep1.corrupt.contains(&base_packed_d));
    assert!(rep1.corrupt.contains(&ov_packed_d));
    assert!(rep1.corrupt.contains(&vanished_loose_d));
    assert!(rep1.corrupt.contains(&fault_loose_d));

    // Second scrub pass: clear pack `get_faults`, remove `ov_pname`'s `.idx` (indexed missing
    // idx) + add `unindexed_noidx.pack` (unindexed missing idx), and delete `base_pname`
    // `.pack` (vanished pack listed in `midx`)!
    sc_backend.get_faults.lock().unwrap().remove(&ov_pkey);
    sc_backend
        .remove("objects/pack/unindexed_fault.pack", None)
        .unwrap();
    let ov_stem = ov_pname.strip_suffix(".pack").unwrap();
    sc_backend
        .remove(&format!("objects/pack/{ov_stem}.idx"), None)
        .unwrap();
    sc_backend.insert("objects/pack/unindexed_noidx.pack", valid_pack);
    sc_backend.remove(&base_pkey, None).unwrap();
    assert_eq!(
        sc_store.stat(base_packed_d).unwrap().location(),
        ObjectLocation::Absent
    );

    let rep2 = sc_store.scrub().unwrap();
    assert!(rep2.corrupt.contains(&ov_packed_d));
    assert!(rep2.corrupt.contains(&base_packed_d));

    #[cfg(feature = "fs")]
    {
        let opt_tmp = TempDir::new("tier-opt-io");
        let file_p = opt_tmp.path().join("f.bin");
        fs::write(&file_p, b"ok").unwrap();
        assert!(
            lstat_optional(&opt_tmp.path().join("absent"))
                .unwrap()
                .is_none()
        );
        // Windows reports a path below a regular file as absent.
        if cfg!(windows) {
            assert!(lstat_optional(&file_p.join("child")).unwrap().is_none());
        } else {
            assert_eq!(
                lstat_optional(&file_p.join("child")).unwrap_err().code(),
                "io"
            );
        }
        assert!(
            read_dir_optional(&opt_tmp.path().join("absent"))
                .unwrap()
                .is_none()
        );
        assert_eq!(read_dir_optional(&file_p).err().unwrap().code(), "io");
        let lt = LocalTier::new(opt_tmp.path(), DurabilityMode::Os, false);
        lt.put("refs/other", b"1", false, None).unwrap();
        lt.put("refs/main", b"2", false, None).unwrap();
        assert_eq!(lt.list("refs/main", None).unwrap().len(), 1);
    }
}

#[test]
fn an_index_on_disk_is_searched_right_at_every_size() {
    let tmp = TempDir::new("index-sizes");
    let digest = |index: usize| {
        let mut digest = [0xAB; DIGEST_SIZE];
        digest[1..9].copy_from_slice(&(index as u64).to_be_bytes());
        digest
    };
    // More than one block of pack names.
    let packs: Vec<_> = (0..400).map(|n| format!("{n:064}.pack")).collect();
    for count in [0, 1, 2, 63, 64, 65, 129, 1000] {
        // The even ones are absent.
        let records: Vec<_> = (0..count)
            .map(|n| MidxRecord::new(digest(2 * n + 1), 400, n as u64 + 16, 7, 0, 0).unwrap())
            .collect();
        let path = tmp.path().join(format!("midx{count}"));
        fs::write(
            &path,
            build_midx(&packs, &records, Algorithm::Sha256).unwrap(),
        )
        .unwrap();
        let reader = MidxFileReader::open(&path).unwrap();
        assert_eq!(reader.pack_names(), packs);
        for n in 0..count {
            let found = reader.lookup(&digest(2 * n + 1)).unwrap().unwrap();
            assert_eq!(found.offset_or_size(), n as u64 + 16, "{n} of {count}");
        }
        for n in 0..=count {
            assert_eq!(
                reader.lookup(&digest(2 * n)).unwrap(),
                None,
                "{n} of {count}"
            );
        }
    }
}
