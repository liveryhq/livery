//! Feature-independent integration tests for `Tier`-backed `Store` operation without the
//! `fs`, `http`, or `zstd` Cargo features (`wasm32-unknown-unknown` target portability),
//! the Sans-IO `MemoryTier` bridge (`seed`, sparse `seed_range`, `take_missing_reads`,
//! `take_writes`, `Tier::cas`), injectable `StoreOptions::with_clock_ns`, and pure-Rust
//! `ruzstd` frame decoding.

use std::collections::BTreeMap;
use std::io::Cursor;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use livery_cbor::Value;
use livery_strongroom::internals::{
    Encoding, FakeTier, compress_default_bypass, decompress_zstd, decompress_zstd_delta,
    decompress_zstd_dict,
};
use livery_strongroom::{
    Algorithm, Annotation, AnnotationRule, CompactOptions, DiffKind, DiffOptions, EntryKind,
    ExportOptions, HistoryMode, MapKind, MapMutation, MemoryTier, MergeMode, MergeOptions,
    MutationMode, Namespace, NamespaceConfig, ObjectState, RefCommitOptions, RefExpect,
    StoragePolicy, Store, StoreOptions, Subject, SubjectKind, SweepOptions, Tier, TierCapabilities,
    TierWrite, Tree, TreeEntry, Version,
};

#[test]
fn memory_tier_store_full_lifecycle_without_host_filesystem() {
    let clock_tick = Arc::new(AtomicU64::new(1_700_000_000_000_000_000));
    let clock_for_opts = Arc::clone(&clock_tick);

    let main_ns = Namespace::new(
        "main",
        NamespaceConfig::new(
            MutationMode::Monotone,
            MergeMode::Conflict,
            HistoryMode::Full,
            None,
            livery_strongroom::DurabilityMode::None,
            livery_strongroom::Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let tags_ns = Namespace::new("tags", NamespaceConfig::default()).unwrap();

    let mut opts = StoreOptions::new()
        .with_clock_ns(move || clock_for_opts.fetch_add(1_000_000, Ordering::SeqCst));
    opts.policy = StoragePolicy::new(128, 8192, 5, 3, NamespaceConfig::default(), None).unwrap();
    opts.namespaces = vec![main_ns.clone(), tags_ns.clone()];

    let tier = Arc::new(MemoryTier::new());
    let store = Store::create_in(Arc::clone(&tier) as Arc<dyn Tier>, Algorithm::Sha256, &opts)
        .expect("create store in MemoryTier");

    // Re-open the same MemoryTier via `Store::open_in`.
    let reopened =
        Store::open_in(Arc::clone(&tier) as Arc<dyn Tier>, &opts).expect("reopen MemoryTier");
    assert_eq!(reopened.manifest().store_id(), store.manifest().store_id());

    // 1. Commit v1 with packed + loose blobs, a sorted `ProllyMap`, and an `SRA1` annotation.
    let mut b1 = store.batch().unwrap();
    let readme_d = b1.put(b"# Strongroom WASM\nline2\nline3\n").unwrap();
    let large_payload = vec![b'W'; 512];
    let large_d = b1.put_reader(&mut Cursor::new(&large_payload)).unwrap();

    let map_entries: Vec<(Vec<u8>, Value)> = (0..120u32)
        .map(|i| {
            (
                format!("pkg-{i:03}").into_bytes(),
                Value::Text(format!("0.1.{i}")),
            )
        })
        .collect();
    let map_v1 = b1.build_map(MapKind::Generic, map_entries).unwrap();
    let map_v2 = b1
        .edit_map(
            Some(map_v1),
            MapKind::Generic,
            &[
                MapMutation::set(b"pkg-120".to_vec(), Value::Text("0.2.0".to_owned())),
                MapMutation::remove(b"pkg-000".to_vec()),
            ],
        )
        .unwrap();

    let t1 = b1
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("README.md", 30, *readme_d.as_bytes()).unwrap(),
                TreeEntry::blob("assets.bin", 512, *large_d.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let ann = Annotation::new(
        *t1.as_bytes(),
        vec![
            AnnotationRule::new(
                "",
                BTreeMap::from([("license".to_owned(), Value::Text("Apache-2.0".to_owned()))]),
            )
            .unwrap(),
        ],
    )
    .unwrap();
    let ann_d = b1.put_annotation(&ann).unwrap();

    let v1_obj = Version::new(
        *t1.as_bytes(),
        Vec::new(),
        BTreeMap::from([
            ("annotations".to_owned(), *ann_d.as_bytes()),
            ("packages".to_owned(), *map_v2.as_bytes()),
        ]),
        None,
        vec![("summary".to_owned(), Value::Text("initial".to_owned()))],
    )
    .unwrap();
    let v1 = b1.put_version(&v1_obj).unwrap();
    b1.set_ref("heads/trunk", v1, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    let ns_head_1 = b1
        .commit_refs("main", &RefCommitOptions::default())
        .unwrap();
    assert_eq!(store.head_version("main").unwrap(), Some(ns_head_1));

    // Verify `Map` cursor operations without `fs`.
    let m1 = store.map(map_v1).unwrap();
    let m2 = store.map(map_v2).unwrap();
    assert_eq!(
        m2.get(b"pkg-120").unwrap(),
        Some(Value::Text("0.2.0".to_owned()))
    );
    assert_eq!(m2.get(b"pkg-000").unwrap(), None);
    assert_eq!(
        m2.rank(0).unwrap(),
        Some((b"pkg-001".to_vec(), Value::Text("0.1.1".to_owned())))
    );
    assert_eq!(
        m2.range(Some(b"pkg-001"), Some(b"pkg-004")).unwrap().len(),
        3
    );
    let mdiff = m1.diff(&m2).unwrap();
    assert!(
        mdiff
            .iter()
            .any(|d| d.kind == DiffKind::Removed && d.key == b"pkg-000")
    );
    assert!(
        mdiff
            .iter()
            .any(|d| d.kind == DiffKind::Added && d.key == b"pkg-120")
    );

    // 2. Branch v2a and v2b from v1, test `diff_trees`, `merge_trees` (with conflict),
    // `merge_base`, and `first_parent_may_touch`.
    let mut b2 = store.batch().unwrap();
    let readme_a = b2.put(b"# Strongroom WASM\nline2-side-a\nline3\n").unwrap();
    let readme_b = b2.put(b"# Strongroom WASM\nline2-side-b\nline3\n").unwrap();
    let extra_b = b2.put(b"only-on-b").unwrap();

    let t2a = b2
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("README.md", 37, *readme_a.as_bytes()).unwrap(),
                TreeEntry::blob("assets.bin", 512, *large_d.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let t2b = b2
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("README.md", 37, *readme_b.as_bytes()).unwrap(),
                TreeEntry::blob("assets.bin", 512, *large_d.as_bytes()).unwrap(),
                TreeEntry::blob("extra.txt", 9, *extra_b.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let v2a = b2
        .put_version(
            &Version::new(
                *t2a.as_bytes(),
                vec![*v1.as_bytes()],
                BTreeMap::new(),
                None,
                Vec::new(),
            )
            .unwrap(),
        )
        .unwrap();
    let v2b = b2
        .put_version(
            &Version::new(
                *t2b.as_bytes(),
                vec![*v1.as_bytes()],
                BTreeMap::new(),
                None,
                Vec::new(),
            )
            .unwrap(),
        )
        .unwrap();

    let merged = b2
        .merge_versions(v2a, v2b, &MergeOptions::new().with_text_merge(true))
        .unwrap();
    assert_eq!(merged.conflicts, vec!["README.md".to_owned()]);
    let v3 = b2
        .put_version(
            &Version::new(
                *merged.tree.as_bytes(),
                vec![*v2a.as_bytes(), *v2b.as_bytes()],
                BTreeMap::new(),
                None,
                Vec::new(),
            )
            .unwrap(),
        )
        .unwrap();
    b2.set_ref("heads/trunk", v3, BTreeMap::new(), RefExpect::Target(v1))
        .unwrap();
    b2.commit_refs("main", &RefCommitOptions::default())
        .unwrap();

    assert_eq!(store.merge_base(v2a, v2b).unwrap(), vec![v1]);
    assert!(store.first_parent_may_touch(v2a, "README.md").unwrap());
    assert!(!store.first_parent_may_touch(v2a, "assets.bin").unwrap());
    assert_eq!(
        store
            .diff_trees(Some(t1), Some(t2b), &DiffOptions::default())
            .unwrap()
            .len(),
        2
    );

    // 3. Export self-contained + thin packs into a second MemoryTier store.
    let dst_tier = Arc::new(MemoryTier::new());
    let dst = Store::create_in(
        Arc::clone(&dst_tier) as Arc<dyn Tier>,
        Algorithm::Sha256,
        &opts,
    )
    .unwrap();

    let pack_v1 = store
        .export_pack(&[v1], &[], &ExportOptions::default())
        .unwrap();
    let rep1 = dst.import_pack(&pack_v1).unwrap();
    assert!(rep1.imported >= 4);

    let thin_delta = store
        .export_pack(&[v3], &[v1], &ExportOptions::thin())
        .unwrap();
    let rep2 = dst.import_pack(&thin_delta).unwrap();
    assert!(rep2.imported >= 5);
    assert_eq!(dst.get(v3).unwrap(), store.get(v3).unwrap());
    assert_eq!(dst.merge_base(v2a, v2b).unwrap(), vec![v1]);

    // 4. Compact, sweep, scrub, erase, listing, and remove purely over MemoryTier.
    let orphan_d = {
        let mut bo = store.batch().unwrap();
        let d = bo.put(&vec![b'O'; 300]).unwrap();
        bo.commit().unwrap();
        d
    };
    let _ = store.compact(&CompactOptions::default()).unwrap();
    let sw = store.sweep(&SweepOptions::default()).unwrap();
    assert!(sw.reclaimed_digests.contains(&orphan_d));
    assert_eq!(store.state(orphan_d).unwrap(), ObjectState::Absent);

    let scrub = store.scrub().unwrap();
    assert!(scrub.corrupt.is_empty());
    assert!(scrub.checked >= 8);

    let actor = Subject::new(SubjectKind::Person, "wasm-worker").unwrap();
    store.erase(extra_b, &actor, "redact").unwrap();
    assert_eq!(store.state(extra_b).unwrap(), ObjectState::Erased);

    let listing = store.build_listing("index/listing.cbor", true).unwrap();
    assert!(!listing.packs().is_empty());

    dst.remove().unwrap();
    store.remove().unwrap();
}

#[test]
fn memory_tier_sans_io_sparse_range_seeding_demand_paging_and_cas() {
    // 1. Direct `MemoryTier` sparse extents coalescing, CAS, and journal tests.
    let mem = MemoryTier::new();
    mem.seed_range("objects/pack/demo.pack", 100, 1024, b"world".to_vec())
        .unwrap();
    mem.seed_range("objects/pack/demo.pack", 94, 1024, b"hello-".to_vec())
        .unwrap();
    // Overlapping extent overwrite/merge:
    mem.seed_range("objects/pack/demo.pack", 99, 1024, b"_WORLD!".to_vec())
        .unwrap();
    assert!(
        mem.take_writes().is_empty(),
        "seeding must not record dirty writes"
    );
    assert_eq!(
        mem.get_range("objects/pack/demo.pack", 94, 12, None)
            .unwrap(),
        b"hello_WORLD!"
    );

    // Unseeded range records a `TierReadRequest` in `take_missing_reads()`.
    assert_eq!(
        mem.get_range("objects/pack/demo.pack", 0, 16, None)
            .unwrap_err()
            .code(),
        "object_missing"
    );
    let misses = mem.take_missing_reads();
    assert_eq!(misses.len(), 1);
    assert_eq!(misses[0].key, "objects/pack/demo.pack");
    assert_eq!(misses[0].range, Some((0, 16)));
    assert!(mem.take_missing_reads().is_empty());

    // `Tier::cas` compare-and-swap + `take_writes()` journal.
    assert!(
        !mem.cas("refs/main", Some(&[0x11; 32]), &[0x22; 32], None)
            .unwrap()
    );
    assert!(mem.cas("refs/main", None, &[0x11; 32], None).unwrap());
    assert!(!mem.cas("refs/main", None, &[0x22; 32], None).unwrap());
    assert!(
        mem.cas("refs/main", Some(&[0x11; 32]), &[0x22; 32], None)
            .unwrap()
    );
    let writes = mem.take_writes();
    assert_eq!(
        writes,
        vec![
            TierWrite::Cas {
                key: "refs/main".to_owned(),
                expected: None,
                new_data: vec![0x11; 32],
            },
            TierWrite::Cas {
                key: "refs/main".to_owned(),
                expected: Some(vec![0x11; 32]),
                new_data: vec![0x22; 32],
            },
        ]
    );

    // 2. End-to-end Sans-IO demand-paging replay loop over an origin store!
    let origin_tier = Arc::new(MemoryTier::new());
    let mut opts = StoreOptions::new().with_clock_ns(|| 1_700_000_000_000_000_000);
    opts.policy = StoragePolicy::new(4096, 65_536, 5, 3, NamespaceConfig::default(), None).unwrap();
    opts.namespaces = vec![Namespace::new("main", NamespaceConfig::default()).unwrap()];

    let origin = Store::create_in(
        Arc::clone(&origin_tier) as Arc<dyn Tier>,
        Algorithm::Sha256,
        &opts,
    )
    .unwrap();
    let target_digest = {
        let mut b = origin.batch().unwrap();
        let mut items = Vec::new();
        for i in 0..40u32 {
            let _ = b
                .put(format!("filler-object-payload-{i:04}").as_bytes())
                .unwrap();
            items.push((format!("k-{i:03}").into_bytes(), Value::Int(i128::from(i))));
        }
        let target = b.put(b"demand-paged-target-payload").unwrap();
        let map_root = b.build_map(MapKind::Generic, items).unwrap();
        b.set_ref("map", map_root, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        b.commit_refs("main", &RefCommitOptions::default()).unwrap();
        target
    };
    // Fold L0 into base `index/midx` via `compact` so `index/midx` + a single `.pack` hold everything.
    let _ = origin.compact(&CompactOptions::default()).unwrap();

    // Seed a Worker cache `MemoryTier` ONLY with `strongroom.cbor` and `index/midx` (zero `.pack` bytes!).
    let worker_cache = Arc::new(MemoryTier::new());
    for meta_key in ["strongroom.cbor", "index/midx", "refs/main"] {
        let bytes = origin_tier.get(meta_key, None).unwrap();
        worker_cache.seed(meta_key, bytes).unwrap();
    }
    let worker_store = Store::open_in(Arc::clone(&worker_cache) as Arc<dyn Tier>, &opts).unwrap();
    let _ = worker_cache.take_missing_reads();

    // Replay loop: run synchronous `worker_store.get(target_digest)` -> fulfill missing
    // byte ranges from `origin_tier` via `seed_range` (never loading the full `.pack`!).
    let mut resolved = None;
    let mut total_seeded_pack_bytes = 0usize;
    let mut full_pack_size = 0u64;
    for _step in 0..8 {
        match worker_store.get(target_digest) {
            Ok(bytes) => {
                resolved = Some(bytes);
                break;
            }
            Err(_) => {
                let reqs = worker_cache.take_missing_reads();
                assert!(!reqs.is_empty(), "expected demand-paging read request");
                for req in reqs {
                    let Ok(meta) = origin_tier.head(&req.key, None) else {
                        continue;
                    };
                    let total = meta.size();
                    if req.key.ends_with(".pack") {
                        full_pack_size = total;
                    }
                    match req.range {
                        Some((off, len)) => {
                            let clamp_len = len.min(total.saturating_sub(off));
                            let slice = origin_tier
                                .get_range(&req.key, off, clamp_len, None)
                                .unwrap();
                            if req.key.ends_with(".pack") {
                                total_seeded_pack_bytes += slice.len();
                            }
                            worker_cache
                                .seed_range(&req.key, off, total, slice)
                                .unwrap();
                        }
                        None => {
                            if let Ok(full) = origin_tier.get(&req.key, None) {
                                worker_cache.seed(&req.key, full).unwrap();
                            }
                        }
                    }
                }
            }
        }
    }
    assert_eq!(
        resolved.as_deref(),
        Some(b"demand-paged-target-payload".as_slice())
    );
    assert!(
        full_pack_size > 0 && (total_seeded_pack_bytes as u64) < full_pack_size,
        "Sans-IO sparse range paging must read strictly less than full pack ({total_seeded_pack_bytes} < {full_pack_size})"
    );
}

#[test]
fn pure_rust_zstd_golden_frames_decode_without_c_libzstd() {
    #[cfg(not(feature = "zstd"))]
    {
        let (enc, body) = compress_default_bypass(&b"wasm-no-c-zstd ".repeat(32)).unwrap();
        assert_eq!(enc, Encoding::Plain);
        assert_eq!(body, b"wasm-no-c-zstd ".repeat(32));
    }
    #[cfg(feature = "zstd")]
    {
        let (enc, body) = compress_default_bypass(&b"native-c-zstd ".repeat(32)).unwrap();
        assert_eq!(enc, Encoding::Zstd);
        assert_eq!(
            decompress_zstd(&body).unwrap(),
            b"native-c-zstd ".repeat(32)
        );
    }

    // Pre-encoded RFC 8878 standalone zstd frame for `b"strongroom-wasm-zstd-golden-vector"` (34 bytes).
    let golden_zstd_frame: &[u8] = &[
        0x28, 0xB5, 0x2F, 0xFD, 0x20, 0x22, 0x11, 0x01, 0x00, b's', b't', b'r', b'o', b'n', b'g',
        b'r', b'o', b'o', b'm', b'-', b'w', b'a', b's', b'm', b'-', b'z', b's', b't', b'd', b'-',
        b'g', b'o', b'l', b'd', b'e', b'n', b'-', b'v', b'e', b'c', b't', b'o', b'r',
    ];
    assert_eq!(
        decompress_zstd(golden_zstd_frame).unwrap(),
        b"strongroom-wasm-zstd-golden-vector"
    );
    assert_eq!(
        decompress_zstd_dict(golden_zstd_frame, b"raw-dict-unused-by-literal-block").unwrap(),
        b"strongroom-wasm-zstd-golden-vector"
    );
    assert_eq!(
        decompress_zstd_delta(golden_zstd_frame, b"raw-prefix-unused-by-literal-block").unwrap(),
        b"strongroom-wasm-zstd-golden-vector"
    );
}

#[test]
fn memory_tier_fake_tier_and_chunked_executable_sans_io_edge_cases() {
    let ce = TreeEntry::chunked_executable("worker", 16_384, [0x77; 32]).unwrap();
    assert_eq!(ce.kind(), EntryKind::ChunkedExecutable);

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

    let mut capabilities = TierCapabilities::default();
    capabilities.conditional_put = false;
    capabilities.cas = false;
    capabilities.list_prefix = false;
    let restricted = MemoryTier::with_capabilities(capabilities);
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
    fake.inject_policy_denied("refs/x", 403);
    assert_eq!(
        fake.cas("refs/x", Some(b"v2"), b"v3", None)
            .unwrap_err()
            .code(),
        "policy_denied"
    );
}
