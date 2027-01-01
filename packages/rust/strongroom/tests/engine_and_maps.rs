#![cfg(feature = "fs")]

//! Integration tests for `Tier` (`LocalTier`, `FakeTier`, real loopback `HttpTier` range
//! reads and cross-origin redirect credential isolation), private-staging `WriteBatch` +
//! `.roots` deduplication leases against concurrent `sweep`/`compact`, `pack_target`
//! rollover, `ObjectReader` (`read_at`, `SRR1` recipes, `blake3` Bao slice tamper
//! detection, `backing_file` after `evict`), and `Map` (`SRP1`).

use std::collections::BTreeMap;
use std::fs;
use std::io::Cursor;
#[cfg(feature = "http")]
use std::io::{Read, Write};
use std::path::PathBuf;
#[cfg(feature = "http")]
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use livery_cbor::Value;
use livery_os::remove_sealed_all;
#[cfg(feature = "http")]
use livery_strongroom::EvictScope;
use livery_strongroom::internals::{
    DEFAULT_MIN_SAVINGS_PCT, DEFAULT_ZSTD_LEVEL, FakeTier, InjectedFault, coalesce_ranges,
};
use livery_strongroom::{
    Algorithm, CollectOptions, CompactOptions, DiffKind, DirKind, DurabilityMode, FillPolicy,
    FolderSource, Grant, LocalTier, MapKind, MapMutation, Namespace, NamespaceConfig,
    ObjectLocation, ObjectState, Profile, RefCommitOptions, RefExpect, Source, StoragePolicy,
    Store, StoreError, StoreOptions, Subject, SubjectKind, SweepOptions, Tier, TierCapabilities,
    ViewOptions, validate_tier_key,
};

static TMP_COUNTER: AtomicU64 = AtomicU64::new(1);

struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Self {
        let id = TMP_COUNTER.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "livery-sr-engmap-{label}-{}-{id}",
            std::process::id()
        ));
        let _ = remove_sealed_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        Self(dir)
    }

    fn path(&self) -> &std::path::Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = remove_sealed_all(&self.0);
    }
}

#[test]
fn tier_key_validation_and_range_coalescing() {
    assert_eq!(
        validate_tier_key("objects/pack/ab.pack").unwrap(),
        "objects/pack/ab.pack"
    );
    for bad in [
        "",
        "/abs",
        "trail/",
        "back\\slash",
        "a//b",
        "a/./b",
        "a/../b",
    ] {
        let err = validate_tier_key(bad).unwrap_err();
        assert_eq!(err.code(), "invalid_path", "bad key {bad:?}");
    }
    let nul_err = validate_tier_key("a/\0/b").unwrap_err();
    assert_eq!(nul_err.code(), "forbidden_char");

    assert!(coalesce_ranges(&[], 4096).is_empty());
    assert!(coalesce_ranges(&[(10, 0), (20, 0)], 4096).is_empty());
    let merged = coalesce_ranges(&[(100, 50), (10, 20), (40, 15), (5000, 100)], 20);
    assert_eq!(merged, vec![(10, 45), (100, 50), (5000, 100)]);
}

#[test]
fn local_and_fake_tiers() {
    let tmp = TempDir::new("tiers");
    let local = LocalTier::new(tmp.path(), DurabilityMode::Os, false);
    assert!(local.capabilities().local_path);

    assert!(local.put("a/one.bin", b"abcdef", true, None).unwrap());
    assert!(!local.put("a/one.bin", b"abcdef", true, None).unwrap());
    // Truncated existing file self-heals on conditional put when length disagrees.
    fs::write(tmp.path().join("a").join("one.bin"), b"abc").unwrap();
    assert!(local.put("a/one.bin", b"abcdef", true, None).unwrap());

    assert_eq!(local.get("a/one.bin", None).unwrap(), b"abcdef");
    assert_eq!(local.head("a/one.bin", None).unwrap().size(), 6);
    assert_eq!(local.get_range("a/one.bin", 2, 3, None).unwrap(), b"cde");
    assert_eq!(
        local
            .get_ranges("a/one.bin", &[(0, 2), (4, 2)], None)
            .unwrap(),
        vec![b"ab".to_vec(), b"ef".to_vec()]
    );
    let short_err = local.get_range("a/one.bin", 4, 5, None).unwrap_err();
    assert_eq!(short_err.code(), "digest_mismatch");

    local.put("b/two.bin", b"12", false, None).unwrap();
    let listed = local.list("", None).unwrap();
    assert_eq!(listed.len(), 2);
    assert_eq!(listed[0].key(), "a/one.bin");
    assert_eq!(listed[1].key(), "b/two.bin");
    assert!(local.local_path("a/one.bin").unwrap().is_some());
    local.remove("a/one.bin", None).unwrap();
    assert_eq!(
        local.get("a/one.bin", None).unwrap_err().code(),
        "object_missing"
    );

    // FakeTier fault injection and torn range checks.
    let fake = FakeTier::new(TierCapabilities::default());
    let grant = Grant::new(vec![(
        "Authorization".to_owned(),
        "Bearer secret".to_owned(),
    )]);
    assert!(
        fake.put("k/obj", b"0123456789", true, Some(&grant))
            .unwrap()
    );
    assert!(!fake.put("k/obj", b"0123456789", true, None).unwrap());
    fake.mark_torn_range("k/obj");
    assert_eq!(
        fake.get_range("k/obj", 0, 5, None).unwrap_err().code(),
        "digest_mismatch"
    );
    fake.inject_policy_denied("k/obj", 403);
    match fake.get("k/obj", None).unwrap_err() {
        StoreError::PolicyDenied { status, .. } => assert_eq!(status, Some(403)),
        other => panic!("expected PolicyDenied, got {other:?}"),
    }
    fake.clear_fault("k/obj");
    fake.inject_fault(
        "k/unreach",
        InjectedFault::Unreachable {
            message: "down".to_owned(),
        },
    );
    assert_eq!(
        fake.head("k/unreach", None).unwrap_err().code(),
        "source_unavailable"
    );
    assert_eq!(fake.recorded_grants()[0], Some(grant));
    assert!(fake.stats().puts >= 2);
}

#[test]
fn write_batch_isolation_rollover_object_reader_and_dedup_lease_safety() {
    let tmp = TempDir::new("batch-engine");
    let store_dir = tmp.path().join("store");
    let policy = StoragePolicy::new(
        2048,
        4096, // minimum pack_target forces rollover across multiple .pack files
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        NamespaceConfig::default(),
        Some(4096),
    )
    .unwrap();
    let mut opts = StoreOptions::default();
    opts.policy = policy;
    opts.durability = Some(DurabilityMode::Os);
    opts.namespaces = vec![Namespace::new("refs", NamespaceConfig::default()).unwrap()];

    let store = Store::create(&store_dir, Algorithm::Sha256, &opts).unwrap();

    // Self-source refusal on Store::open.
    let mut self_opts = opts.clone();
    self_opts.sources = vec![Source::Folder(FolderSource::new(
        &store_dir,
        FillPolicy::Copy,
    ))];
    assert_eq!(
        Store::open(&store_dir, &self_opts).unwrap_err().code(),
        "manifest_error"
    );

    // 1. Private staging isolation + abort/Drop rollback: staged objects stay invisible
    //    to `store.get` and sibling batches until `commit()`.
    let mut aborted = store.batch().unwrap();
    let ghost_d = aborted.put(b"never-committed-payload").unwrap();
    assert_eq!(store.state(ghost_d).unwrap(), ObjectState::Absent);
    aborted.abort();
    assert_eq!(store.state(ghost_d).unwrap(), ObjectState::Absent);

    {
        let mut dropped = store.batch().unwrap();
        let big_ghost = vec![0x7Au8; 3000];
        let ghost_loose = dropped.put_reader(&mut Cursor::new(&big_ghost)).unwrap();
        assert_eq!(store.state(ghost_loose).unwrap(), ObjectState::Absent);
    }
    let writers_dir = store_dir.join("index").join("writers");
    let active_leases: Vec<_> = fs::read_dir(&writers_dir)
        .unwrap()
        .filter_map(Result::ok)
        .collect();
    assert!(
        active_leases.is_empty(),
        "abort() and Drop must remove all .cbor, .roots, and .stage-* files"
    );

    // 2. `pack_target` rollover across multiple small objects + loose streaming object.
    let mut b1 = store.batch().unwrap();
    let small = b"small-packed-payload-hello-world-small-packed-payload";
    let d_small = b1.put(small).unwrap();
    let mut roll_digests = Vec::new();
    for i in 0..5u64 {
        let mut st = (i + 1) ^ 0x9E37_79B9_7F4A_7C15;
        let noisy: Vec<u8> = (0..1500usize)
            .map(|_| {
                st ^= st << 13;
                st ^= st >> 7;
                st ^= st << 17;
                (st & 0xFF) as u8
            })
            .collect();
        roll_digests.push(b1.put(&noisy).unwrap());
    }
    let large: Vec<u8> = (0..5000u32).map(|i| (i % 251) as u8).collect();
    let d_large = b1.put_reader(&mut Cursor::new(&large)).unwrap();
    b1.commit().unwrap();

    let pack_files: Vec<_> = fs::read_dir(store_dir.join("objects").join("pack"))
        .unwrap()
        .filter_map(Result::ok)
        .filter(|e| e.path().extension().and_then(|s| s.to_str()) == Some("pack"))
        .collect();
    assert!(
        pack_files.len() >= 2,
        "expected pack_target=1500 rollover into >= 2 packs, got {}",
        pack_files.len()
    );

    assert_eq!(
        store.stat(d_small).unwrap().location(),
        ObjectLocation::Packed
    );
    assert_eq!(
        store.stat(d_large).unwrap().location(),
        ObjectLocation::Loose
    );

    // 3. `ObjectReader` random-offset `read_at` and `backing_file` on packed, loose, and
    //    FastCDC-chunked `SRR1` recipe objects.
    let rdr_small = store.open_object(d_small).unwrap();
    assert_eq!(rdr_small.len(), small.len() as u64);
    assert!(rdr_small.backing_file().is_none());
    let mut slice = [0u8; 11];
    assert_eq!(rdr_small.read_at(21, &mut slice).unwrap(), 11);
    assert_eq!(&slice, b"hello-world");

    let rdr_large = store.open_object(d_large).unwrap();
    let backing = rdr_large.backing_file().expect("loose backing slice");
    assert!(backing.path().is_file());
    assert_eq!(backing.offset(), 0);
    assert_eq!(backing.len(), 5000);
    let mut l_slice = [0u8; 32];
    assert_eq!(rdr_large.read_at(4000, &mut l_slice).unwrap(), 32);
    assert_eq!(&l_slice, &large[4000..4032]);

    // Ingest a 25 KiB file (> 4096 chunk_threshold -> FastCDC `SRR1` recipe) via `collect`.
    let src_dir = tmp.path().join("chunk-src");
    fs::create_dir_all(&src_dir).unwrap();
    let big_stream: Vec<u8> = (0..25_000u32).map(|i| ((i * 31) & 0xFF) as u8).collect();
    fs::write(src_dir.join("big.bin"), &big_stream).unwrap();
    let mut b_col = store.batch().unwrap();
    let mut col_opts = CollectOptions::default();
    let col = b_col.collect(&src_dir, &mut col_opts).unwrap();
    b_col.commit().unwrap();

    // Find the `SRR1` recipe digest from the collected root `SRT1` tree and random-read
    // across FastCDC chunk boundaries via `ObjectReader`!
    let tree_raw = store.get(col.digest).unwrap();
    let tref = livery_strongroom::TreeRef::new(&tree_raw, Profile::Portable).unwrap();
    let big_entry = tref.lookup("big.bin").unwrap();
    let d_recipe =
        livery_strongroom::Digest::from_bytes(Algorithm::Sha256, big_entry.digest().unwrap())
            .unwrap();
    assert_eq!(big_entry.kind(), livery_strongroom::EntryKind::ChunkedBlob);
    let rdr_recipe = store.open_recipe(d_recipe).unwrap();
    assert_eq!(rdr_recipe.len(), 25_000);
    assert!(rdr_recipe.backing_file().is_none());
    let mut cross = vec![0u8; 1200];
    assert_eq!(rdr_recipe.read_at(7900, &mut cross).unwrap(), 1200);
    assert_eq!(cross.as_slice(), &big_stream[7900..9100]);

    // 4. `Store::path` creates `index/extracted/<hex>` (zero `.x` suffix) for packed objects.
    let extracted = store.path(d_small).unwrap();
    assert!(extracted.is_file());
    assert!(!extracted.to_string_lossy().ends_with(".x"));
    assert_eq!(fs::read(&extracted).unwrap(), small);

    // 5. Deduplication lease race check: `d_small` (packed) and `d_large` (loose) are
    //    currently unreferenced by any ref or view. Open an active `WriteBatch` that
    //    deduplicates both, then run `Store::sweep` (with negative `grace_ns`) and
    //    `Store::compact` BEFORE committing the batch: `.roots` must protect both!
    let mut active_batch = store.batch().unwrap();
    assert_eq!(active_batch.put(small).unwrap(), d_small);
    assert_eq!(
        active_batch.put_reader(&mut Cursor::new(&large)).unwrap(),
        d_large
    );
    active_batch
        .set_ref("keep", d_large, BTreeMap::new(), RefExpect::Any)
        .unwrap();

    let mut sweep_opts = SweepOptions::default();
    sweep_opts.grace_ns = -1_000_000_000_000;
    let sw_rep = store.sweep(&sweep_opts).unwrap();
    // Unreferenced `roll_digests` or `col.digest` can be reclaimed, while `d_small` and
    // `d_large` are pinned by `active_batch`'s `.roots` lease!
    assert!(sw_rep.reachable_objects >= 2);
    let _ = store.compact(&CompactOptions::default()).unwrap();
    assert_eq!(store.get(d_small).unwrap(), small);
    assert_eq!(store.get(d_large).unwrap(), large);
    active_batch
        .commit_refs("refs", &RefCommitOptions::default())
        .unwrap();
    assert_eq!(store.get(d_large).unwrap(), large);

    // 6. Corrupt `index/views/<id>.cbor` must cause `Store::sweep` to fail closed.
    let views_idx_dir = store_dir.join("index").join("views");
    fs::create_dir_all(&views_idx_dir).unwrap();
    let bad_view_rec = views_idx_dir.join("corrupt.cbor");
    fs::write(&bad_view_rec, b"\xffnot-valid-cbor").unwrap();
    assert!(
        store.sweep(&sweep_opts).is_err(),
        "sweep() must fail closed when a tracked view record is corrupt"
    );
    fs::remove_file(&bad_view_rec).unwrap();

    // 7. Corrupt `index/midx` self-heals on `Store::open`.
    fs::write(store_dir.join("index").join("midx"), b"corrupt-midx").unwrap();
    let reopened = Store::open(&store_dir, &opts).unwrap();
    assert_eq!(reopened.get(d_small).unwrap(), small);
    assert_eq!(reopened.get(d_large).unwrap(), large);

    // 8. Physical `Store::erase` removes loose, extracted, and packed copies and leaves a
    //    tombstone (`ObjectState::Erased`, `"object_erased"`).
    let actor = Subject::new(SubjectKind::Person, "willem").unwrap();
    let stone = reopened
        .erase(d_small, &actor, "redact test payload")
        .unwrap();
    assert_eq!(stone.digest(), d_small.as_bytes());
    assert!(!extracted.exists());
    assert_eq!(reopened.state(d_small).unwrap(), ObjectState::Erased);
    assert_eq!(reopened.get(d_small).unwrap_err().code(), "object_erased");
    let mut b_erased = reopened.batch().unwrap();
    assert_eq!(b_erased.put(small).unwrap_err().code(), "object_erased");
    b_erased.abort();
}

#[cfg(feature = "blake3")]
#[test]
fn blake3_streaming_bao_slice_verification_and_tamper_detection() {
    let tmp = TempDir::new("blake3-bao");
    let policy = StoragePolicy::new(512, 8192, 5, 3, Default::default(), None).unwrap();
    let mut opts = StoreOptions::default();
    opts.policy = policy;
    opts.durability = Some(DurabilityMode::Os);
    let store = Store::create(tmp.path().join("b3"), Algorithm::Blake3, &opts).unwrap();

    let payload: Vec<u8> = (0..6000u32).map(|i| ((i * 17 + 3) & 0xFF) as u8).collect();
    let mut batch = store.batch().unwrap();
    let digest = batch.put_reader(&mut Cursor::new(&payload)).unwrap();
    batch.commit().unwrap();

    let reader = store.open_object(digest).unwrap();
    let mut buf = [0u8; 200];
    assert_eq!(reader.read_at(2500, &mut buf).unwrap(), 200);
    assert_eq!(&buf[..], &payload[2500..2700]);

    // Flip 1 byte inside chunk 2 (offset 2550) of the loose file on disk and confirm
    // Bao slice verification refuses the read without scanning the rest of the file.
    let loose = reader.backing_file().unwrap().path().to_path_buf();
    let mut perms = fs::metadata(&loose).unwrap().permissions();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        perms.set_mode(0o644);
    }
    #[cfg(not(unix))]
    #[expect(clippy::permissions_set_readonly_false)]
    {
        perms.set_readonly(false);
    }
    fs::set_permissions(&loose, perms).unwrap();
    let mut disk_bytes = fs::read(&loose).unwrap();
    disk_bytes[2550] ^= 0xFF;
    fs::write(&loose, &disk_bytes).unwrap();

    let err = reader.read_at(2500, &mut buf).unwrap_err();
    assert_eq!(err.code(), "digest_mismatch");
}

#[cfg(feature = "http")]
type HeaderList = Vec<(String, String)>;
#[cfg(feature = "http")]
type ParsedReq = (String, String, HeaderList);

#[cfg(feature = "http")]
#[test]
fn http_tier_range_reads_evict_recovery_and_redirect_header_isolation() {
    use std::net::TcpListener;
    use std::sync::Mutex;
    use std::thread;
    use std::time::Duration;

    use livery_strongroom::internals::fetch_url;
    use livery_strongroom::{HttpTier, HttpTierOptions};

    let tmp = TempDir::new("http-tier");
    let origin_dir = tmp.path().join("origin");
    let replica_dir = tmp.path().join("replica");
    let policy = StoragePolicy::new(4096, 32_768, 5, 3, Default::default(), None).unwrap();

    let mut origin_opts = StoreOptions::default();
    origin_opts.policy = policy.clone();
    origin_opts.durability = Some(DurabilityMode::Os);
    let origin_store = Store::create(&origin_dir, Algorithm::Sha256, &origin_opts).unwrap();
    let mut obatch = origin_store.batch().unwrap();
    let d_packed = obatch.put(b"remote-packed-entry-via-http-range").unwrap();
    let large_blob: Vec<u8> = (0..9000u32).map(|i| (i & 0xFF) as u8).collect();
    let d_loose = obatch.put(&large_blob).unwrap();
    obatch.commit().unwrap();
    origin_store.write_listing("listing.cbor", true).unwrap();

    let storage_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let storage_addr = storage_listener.local_addr().unwrap();
    let observed_storage_headers: Arc<Mutex<Vec<HeaderList>>> = Arc::new(Mutex::new(Vec::new()));
    let observed_clone = Arc::clone(&observed_storage_headers);
    let origin_root_clone = origin_dir.clone();

    let storage_handle = thread::spawn(move || {
        for stream_res in storage_listener.incoming() {
            let Ok(mut stream) = stream_res else {
                break;
            };
            let Some((method, path, headers)) = read_http_request(&mut stream) else {
                continue;
            };
            if path == "/__shutdown" {
                break;
            }
            observed_clone.lock().unwrap().push(headers.clone());
            if path == "/denied" {
                let _ = write!(
                    stream,
                    "HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                );
                continue;
            }
            let rel = path.trim_start_matches('/');
            let fs_path = origin_root_clone.join(rel);
            if !fs_path.is_file() {
                let _ = write!(
                    stream,
                    "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                );
                continue;
            }
            let data = fs::read(&fs_path).unwrap();
            if method == "HEAD" {
                let _ = write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    data.len()
                );
                continue;
            }
            if let Some(range_hdr) = headers
                .iter()
                .find(|(k, _)| k.eq_ignore_ascii_case("range"))
                .map(|(_, v)| v.as_str())
                && let Some(spec) = range_hdr.strip_prefix("bytes=")
                && let Some((s_str, e_str)) = spec.split_once('-')
                && let (Ok(start), Ok(end)) = (s_str.parse::<usize>(), e_str.parse::<usize>())
            {
                let clamped_end = end.min(data.len().saturating_sub(1));
                let slice = if start < data.len() && start <= clamped_end {
                    &data[start..=clamped_end]
                } else {
                    &[][..]
                };
                let _ = write!(
                    stream,
                    "HTTP/1.1 206 Partial Content\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    slice.len()
                );
                let _ = stream.write_all(slice);
                continue;
            }
            let _ = write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                data.len()
            );
            let _ = stream.write_all(&data);
        }
    });

    let api_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let api_addr = api_listener.local_addr().unwrap();
    let api_handle = thread::spawn(move || {
        for stream_res in api_listener.incoming() {
            let Ok(mut stream) = stream_res else {
                break;
            };
            let Some((_method, path, headers)) = read_http_request(&mut stream) else {
                continue;
            };
            if path == "/__shutdown" {
                break;
            }
            if path == "/loop" {
                let _ = write!(
                    stream,
                    "HTTP/1.1 302 Found\r\nLocation: /loop\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                );
                continue;
            }
            let has_token = headers
                .iter()
                .any(|(k, v)| k.eq_ignore_ascii_case("x-livery-grant") && v == "top-secret");
            if !has_token {
                let _ = write!(
                    stream,
                    "HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                );
                continue;
            }
            let loc = format!("http://{storage_addr}{path}");
            let _ = write!(
                stream,
                "HTTP/1.1 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            );
        }
    });

    let grant = Grant::new(vec![
        ("X-Livery-Grant".to_owned(), "top-secret".to_owned()),
        ("Authorization".to_owned(), "Bearer api-only".to_owned()),
    ]);
    let mut options = HttpTierOptions::default();
    options.grant = Some(grant);
    let http_tier: Arc<dyn Tier> =
        Arc::new(HttpTier::new(format!("http://{api_addr}"), &options).unwrap());

    let mut replica_opts = StoreOptions::default();
    replica_opts.policy = policy;
    replica_opts.durability = Some(DurabilityMode::Os);
    replica_opts.extra_tiers = vec![Arc::clone(&http_tier)];

    let replica = Store::create(&replica_dir, Algorithm::Sha256, &replica_opts).unwrap();
    assert_eq!(
        replica.get(d_packed).unwrap(),
        b"remote-packed-entry-via-http-range"
    );
    assert_eq!(replica.get(d_loose).unwrap(), large_blob);

    // Open `ObjectReader` on loose cached object, then `evict(LooseOnly)`: `backing_file()`
    // must immediately notice the evicted file and return `None`, while `replica.get`
    // transparently re-fetches from the HTTP tier!
    let rdr_before_evict = replica.open_object(d_loose).unwrap();
    assert!(rdr_before_evict.backing_file().is_some());
    assert!(replica.evict(d_loose, EvictScope::LooseOnly).unwrap());
    assert!(
        rdr_before_evict.backing_file().is_none(),
        "backing_file() must verify on-disk existence after evict()"
    );
    assert_eq!(replica.state(d_loose).unwrap(), ObjectState::Absent);
    assert_eq!(replica.get(d_loose).unwrap(), large_blob);
    assert!(replica.evict(d_packed, EvictScope::All).unwrap());

    // Verify `storage_srv` NEVER received `Authorization` or `X-Livery-Grant` after the
    // cross-port redirect.
    for req_headers in observed_storage_headers.lock().unwrap().iter() {
        assert!(
            !req_headers.iter().any(|(k, _)| {
                k.eq_ignore_ascii_case("authorization") || k.eq_ignore_ascii_case("x-livery-grant")
            }),
            "credential leaked across redirect: {req_headers:?}"
        );
    }

    let direct_storage = HttpTier::new(
        format!("http://{storage_addr}"),
        &HttpTierOptions::default(),
    )
    .unwrap();
    assert_eq!(
        direct_storage.get("denied", None).unwrap_err().code(),
        "policy_denied"
    );
    assert_eq!(
        fetch_url(
            &format!("http://{api_addr}/loop"),
            Duration::from_secs(2),
            Duration::from_secs(2),
            &[("X-Livery-Grant".to_owned(), "top-secret".to_owned())],
        )
        .unwrap_err()
        .code(),
        "source_unavailable"
    );

    let _ = std::net::TcpStream::connect(api_addr)
        .and_then(|mut s| s.write_all(b"GET /__shutdown HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"));
    let _ = std::net::TcpStream::connect(storage_addr)
        .and_then(|mut s| s.write_all(b"GET /__shutdown HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"));
    let _ = api_handle.join();
    let _ = storage_handle.join();
}

#[cfg(feature = "http")]
fn read_http_request(stream: &mut std::net::TcpStream) -> Option<ParsedReq> {
    let mut buf = Vec::with_capacity(1024);
    let mut byte = [0u8; 1];
    while buf.len() < 16_384 {
        if stream.read(&mut byte).ok()? == 0 {
            break;
        }
        buf.push(byte[0]);
        if buf.ends_with(b"\r\n\r\n") {
            break;
        }
    }
    let text = String::from_utf8_lossy(&buf);
    let mut lines = text.split("\r\n");
    let first = lines.next()?;
    let mut parts = first.split_whitespace();
    let method = parts.next()?.to_owned();
    let path = parts.next()?.to_owned();
    let mut headers = Vec::new();
    for line in lines {
        if line.is_empty() {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            headers.push((k.trim().to_owned(), v.trim().to_owned()));
        }
    }
    Some((method, path, headers))
}

#[test]
fn map_handle_history_independence_diff_and_directory_scaling() {
    let tmp = TempDir::new("map-scale");
    let mut opts = StoreOptions::default();
    opts.durability = Some(DurabilityMode::Os);
    let store = Store::create(tmp.path().join("s"), Algorithm::Sha256, &opts).unwrap();

    let mut entries = Vec::new();
    for i in 0..450u32 {
        let key = format!("key-{i:04}").into_bytes();
        let val = Value::Bytes(vec![(i & 0xFF) as u8; 40]);
        entries.push((key, val));
    }
    let mut b1 = store.batch().unwrap();
    let canonical_root = b1.build_map(MapKind::Generic, entries.clone()).unwrap();
    b1.commit().unwrap();

    // Build via out-of-order incremental `edit_map` batches and verify identical root digest!
    let mut b2 = store.batch().unwrap();
    let mut evens = Vec::new();
    for i in (0..450u32).step_by(2).rev() {
        evens.push(MapMutation::Set {
            key: format!("key-{i:04}").into_bytes(),
            value: Value::Bytes(vec![(i & 0xFF) as u8; 40]),
        });
    }
    let mid_root = b2.edit_map(None, MapKind::Generic, &evens).unwrap();
    b2.commit().unwrap();

    let mid_map = store.map(mid_root).unwrap();
    let mut b3 = store.batch().unwrap();
    let mut odds = Vec::new();
    for i in (1..450u32).step_by(2) {
        odds.push(MapMutation::Set {
            key: format!("key-{i:04}").into_bytes(),
            value: Value::Bytes(vec![(i & 0xFF) as u8; 40]),
        });
    }
    let inc_root = mid_map.edit(&mut b3, &odds).unwrap();
    b3.commit().unwrap();
    assert_eq!(inc_root, canonical_root);

    let map = store.map(canonical_root).unwrap();
    assert_eq!(map.map_kind(), MapKind::Generic);
    assert_eq!(map.len().unwrap(), 450);
    assert!(!map.is_empty().unwrap());
    assert_eq!(
        map.get(b"key-0042").unwrap(),
        Some(Value::Bytes(vec![42u8; 40]))
    );
    assert_eq!(map.get(b"missing").unwrap(), None);
    assert_eq!(map.rank(42).unwrap().unwrap().0, b"key-0042");
    assert_eq!(map.rank(5000).unwrap(), None);
    let sub = map.range(Some(b"key-0010"), Some(b"key-0013")).unwrap();
    assert_eq!(sub.len(), 3);

    // Subtree-skipping `Map::diff`.
    let mut b4 = store.batch().unwrap();
    let edited_root = map
        .edit(
            &mut b4,
            &[
                MapMutation::Set {
                    key: b"key-0005".to_vec(),
                    value: Value::Bytes(vec![0xAA; 40]),
                },
                MapMutation::Remove {
                    key: b"key-0200".to_vec(),
                },
            ],
        )
        .unwrap();
    b4.commit().unwrap();
    let edited_map = store.map(edited_root).unwrap();
    let diffs = map.diff(&edited_map).unwrap();
    assert_eq!(diffs.len(), 2);
    assert_eq!(diffs[0].kind, DiffKind::Modified);
    assert_eq!(diffs[1].kind, DiffKind::Removed);

    // Directory promotion (> 256 entries -> DirKind::Large) and demotion (<= 256 -> DirKind::Flat).
    let work = tmp.path().join("dir260");
    fs::create_dir_all(&work).unwrap();
    for i in 0..260u32 {
        fs::write(work.join(format!("file-{i:04}.txt")), b"0123456789").unwrap();
    }
    let mut b_large = store.batch().unwrap();
    let col_large = b_large
        .collect(&work, &mut CollectOptions::default())
        .unwrap();
    b_large.commit().unwrap();
    assert_eq!(col_large.kind, DirKind::Large);

    let (mut v, stats) = store
        .view(
            col_large.digest,
            tmp.path().join("v260"),
            &ViewOptions::default(),
        )
        .unwrap();
    assert_eq!(stats.entries, 260);
    for i in 10..260u32 {
        fs::remove_file(v.path().join(format!("file-{i:04}.txt"))).unwrap();
    }
    let mut b_flat = store.batch().unwrap();
    let col_flat = b_flat
        .collect(v.path(), &mut CollectOptions::default())
        .unwrap();
    b_flat.commit().unwrap();
    assert_eq!(col_flat.kind, DirKind::Flat);
    let _ = v.update(col_flat.digest, None, true).unwrap();
    v.remove().unwrap();
}
