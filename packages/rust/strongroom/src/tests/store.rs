use std::collections::{BTreeMap, BTreeSet};
use std::fs;
#[cfg(feature = "http")]
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use livery_cbor::{Value, Writer};
use livery_os::{remove_sealed_all, seal_readonly, unlink_retry};

use super::*;

static COV_TMP_SEQ: AtomicU64 = AtomicU64::new(1);

struct TempDir(PathBuf);

impl TempDir {
    fn new(tag: &str) -> Self {
        let seq = COV_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "livery-sr-store-{tag}-{}-{seq}",
            std::process::id()
        ));
        let _ = remove_sealed_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        Self(dir)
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

fn prng_bytes(seed: u64, len: usize) -> Vec<u8> {
    let mut state = seed ^ 0x9E37_79B9_7F4A_7C15;
    let mut out = Vec::with_capacity(len);
    for _ in 0..len {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        out.push((state & 0xFF) as u8);
    }
    out
}

fn make_store(root: impl AsRef<Path>) -> Store {
    let opts = StoreOptions {
        durability: Some(DurabilityMode::Os),
        ..StoreOptions::default()
    };
    Store::create(root, Algorithm::Sha256, &opts).expect("create store")
}

fn make_store_with_policy(root: impl AsRef<Path>, policy: StoragePolicy) -> Store {
    let opts = StoreOptions {
        policy,
        durability: Some(DurabilityMode::Os),
        ..StoreOptions::default()
    };
    Store::create(root, Algorithm::Sha256, &opts).expect("create store with policy")
}

fn put_one(store: &Store, data: &[u8]) -> Digest {
    let mut batch = store.batch().expect("open batch");
    let d = if has_valid_structured_magic(data) {
        batch.put_structured(data).expect("stage structured")
    } else {
        batch.put(data).expect("stage bytes")
    };
    batch.commit().expect("commit batch");
    d
}

fn put_one_raw(store: &Store, data: &[u8]) -> [u8; 32] {
    *put_one(store, data).as_bytes()
}

struct ManifestErrTier;

impl Tier for ManifestErrTier {
    fn capabilities(&self) -> TierCapabilities {
        TierCapabilities::default()
    }

    fn get(&self, key: &str, _grant: Option<&Grant>) -> Result<Vec<u8>> {
        if key == MANIFEST_NAME {
            return Err(StoreError::MissingObject {
                message: key.to_owned(),
            });
        }
        Err(StoreError::Manifest {
            message: "synthetic tier manifest error".to_owned(),
        })
    }

    fn get_range(
        &self,
        _key: &str,
        _offset: u64,
        _length: u64,
        _grant: Option<&Grant>,
    ) -> Result<Vec<u8>> {
        Err(StoreError::Manifest {
            message: "synthetic range error".to_owned(),
        })
    }

    fn head(&self, _key: &str, _grant: Option<&Grant>) -> Result<ObjectMeta> {
        Err(StoreError::Manifest {
            message: "synthetic head error".to_owned(),
        })
    }

    fn list(&self, _prefix: &str, _grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        Err(StoreError::Manifest {
            message: "synthetic list error".to_owned(),
        })
    }

    fn put(
        &self,
        _key: &str,
        _data: &[u8],
        _if_none_match: bool,
        _grant: Option<&Grant>,
    ) -> Result<bool> {
        Ok(false)
    }

    fn cas(
        &self,
        _key: &str,
        _expected: Option<&[u8]>,
        _new_data: &[u8],
        _grant: Option<&Grant>,
    ) -> Result<bool> {
        Ok(false)
    }

    fn remove(&self, _key: &str, _grant: Option<&Grant>) -> Result<()> {
        Ok(())
    }

    fn local_path(&self, _key: &str) -> Result<Option<PathBuf>> {
        Ok(None)
    }
}

#[cfg(feature = "http")]
fn spawn_one_shot_http_server(responses: Vec<Vec<u8>>) -> (String, std::thread::JoinHandle<()>) {
    use std::io::Write as _;
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind loopback");
    let addr = listener.local_addr().expect("local addr");
    let handle = std::thread::spawn(move || {
        for resp in responses {
            let (mut stream, _) = listener.accept().expect("accept");
            let mut req_buf = [0u8; 4096];
            let _ = stream.read(&mut req_buf);
            let _ = stream.write_all(&resp);
            let _ = stream.flush();
        }
    });
    (format!("http://127.0.0.1:{}", addr.port()), handle)
}

#[test]
fn bundle_missing_export_import_thin_frontier_and_errors() {
    let tmp = TempDir::new("bundle");
    let low_pol = StoragePolicy::new(
        1024,
        65_536,
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        NamespaceConfig::default(),
        None,
    )
    .unwrap();
    let src = make_store_with_policy(tmp.path().join("src"), low_pol.clone());
    let dst = make_store_with_policy(tmp.path().join("dst"), low_pol.clone());

    assert_eq!(ExportOptions::new(), ExportOptions::default());
    assert!(ExportOptions::thin().thin);

    // 1. Empty self-contained and thin export + import (0 entries -> pack_name == None).
    for opts in [ExportOptions::new(), ExportOptions::thin()] {
        let empty_pack = src.export_pack(&[], &[], &opts).unwrap();
        let empty_rep = dst.import_pack(&empty_pack).unwrap();
        assert_eq!(
            empty_rep,
            ImportReport {
                imported: 0,
                pack_name: None,
            }
        );
    }

    // 2. Non-SRV1 generic DFS closure (`missing_objects_dfs`) across every structured tag and MapKind.
    let shared_blob = put_one_raw(&src, b"shared-leaf");
    let have_tree = put_one_raw(
        &src,
        &Tree::new(vec![TreeEntry::blob("s.txt", 11, shared_blob).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let pseudo_tagged_blob = put_one_raw(&src, b"\x83\x44BLOBraw");
    let chunk_d = put_one_raw(&src, b"chunk-payload");
    let sub_recipe = Recipe::new(
        4,
        vec![RecipeSegment::literal(b"sub!".to_vec()).unwrap()],
        None,
    )
    .unwrap();
    let sub_recipe_d = put_one_raw(&src, &sub_recipe.encode());
    let full_recipe = Recipe::new(
        13 + 5 + 4 + 3 + 8,
        vec![
            RecipeSegment::chunk(chunk_d, 13).unwrap(),
            RecipeSegment::slice(chunk_d, 0, 5).unwrap(),
            RecipeSegment::span(sub_recipe_d, 4).unwrap(),
            RecipeSegment::literal(b"xyz".to_vec()).unwrap(),
            RecipeSegment::hole(8).unwrap(),
        ],
        Some("fastcdc".to_owned()),
    )
    .unwrap();
    let full_recipe_d = put_one_raw(&src, &full_recipe.encode());

    // LargeDir (`SRP1` internal + directory leaves) built via `WriteBatch` BlockStore.
    let dir_entry_blob = put_one_raw(&src, b"dir-leaf-blob");
    let big_dir_root = {
        let mut batch = src.batch().unwrap();
        let mut big_entries = Vec::new();
        for i in 0..260 {
            big_entries.push(TreeEntry::blob(format!("f-{i:03}.txt"), 13, dir_entry_blob).unwrap());
        }
        let (_, root_raw) = {
            let mut bs = BatchBlockStore::new(&mut batch);
            write_directory(&mut bs, big_entries, 0x07).unwrap()
        };
        batch.commit().unwrap();
        root_raw
    };

    // MapKind::Refs (`[+ [digest, ?meta]]`), MapKind::BlobMap, MapKind::Generic.
    let ref_t1 = put_one_raw(&src, b"ref-target-1");
    let ref_t2 = put_one_raw(&src, b"ref-target-2");
    let mut cands = vec![
        RawRefCandidate {
            target: ref_t1,
            meta: BTreeMap::new(),
        },
        RawRefCandidate {
            target: ref_t2,
            meta: BTreeMap::from([("by".to_owned(), Value::Text("ci".to_owned()))]),
        },
    ];
    cands.sort_by_key(|c| c.target);
    let refs_leaf = ProllyLeaf::new(
        MapKind::Refs,
        vec![
            (
                b"heads/conflict".to_vec(),
                encode_ref_candidates_value(&cands).unwrap(),
            ),
            (
                b"heads/main".to_vec(),
                encode_ref_candidates_value(&[RawRefCandidate {
                    target: ref_t1,
                    meta: BTreeMap::new(),
                }])
                .unwrap(),
            ),
        ],
    )
    .unwrap();
    let refs_leaf_d = put_one_raw(&src, &refs_leaf.encode().unwrap());
    let refs_internal = ProllyInternal::new(
        MapKind::Refs,
        1,
        vec![ProllyChild::new(b"heads/main".to_vec(), refs_leaf_d, 2, 64).unwrap()],
    )
    .unwrap();
    let refs_root_d = put_one_raw(&src, &refs_internal.encode());

    let blob_map_target = put_one_raw(&src, b"blob-map-val");
    let blobs_leaf = ProllyLeaf::new(
        MapKind::BlobMap,
        vec![(b"k1".to_vec(), Value::Bytes(blob_map_target.to_vec()))],
    )
    .unwrap();
    let blobs_root_d = put_one_raw(&src, &blobs_leaf.encode().unwrap());

    let gen_present = put_one_raw(&src, b"generic-present-target");
    let gen_leaf = ProllyLeaf::new(
        MapKind::Generic,
        vec![
            (b"a".to_vec(), Value::Bytes(gen_present.to_vec())),
            (b"b".to_vec(), Value::Bytes([0xEE; 32].to_vec())),
            (b"c".to_vec(), Value::Bytes(vec![1, 2, 3])),
            (b"d".to_vec(), Value::Int(7)),
        ],
    )
    .unwrap();
    let gen_root_d = put_one_raw(&src, &gen_leaf.encode().unwrap());

    let conflict_blob = put_one_raw(&src, b"conflict-side");
    let conflict_dir = put_one_raw(
        &src,
        &Tree::new(vec![TreeEntry::blob("cd.txt", 11, shared_blob).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let mut c_adds = vec![
        ConflictTerm::sized(EntryKind::Blob, 13, conflict_blob).unwrap(),
        ConflictTerm::sized(EntryKind::Tree, 0, conflict_dir).unwrap(),
    ];
    c_adds.sort_by_key(ConflictTerm::canonical_key);

    let sub_ver_d = put_one_raw(
        &src,
        &Version::new(have_tree, Vec::new(), BTreeMap::new(), None, Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
    );

    let main_tree_d = put_one_raw(
        &src,
        &Tree::new(vec![
            TreeEntry::conflict("c.txt", Vec::new(), c_adds).unwrap(),
            TreeEntry::marker(EntryKind::Fifo, "fifo.pipe").unwrap(),
            TreeEntry::sized(EntryKind::LargeDir, "large", 0, big_dir_root).unwrap(),
            TreeEntry::symlink("lnk", "s.txt").unwrap(),
            TreeEntry::blob("pseudo.bin", 9, pseudo_tagged_blob).unwrap(),
            TreeEntry::chunked_blob("rec.bin", full_recipe.total_size(), full_recipe_d).unwrap(),
            TreeEntry::blob("s.txt", 11, shared_blob).unwrap(),
            TreeEntry::sized(EntryKind::Version, "submod", 0, sub_ver_d).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let mut claims = BTreeMap::new();
    claims.insert("license".to_owned(), Value::Text("MIT".to_owned()));
    let ann = Annotation::new(main_tree_d, vec![AnnotationRule::new("", claims).unwrap()]).unwrap();
    let ann_d = put_one_raw(&src, &ann.encode().unwrap());

    let receipt_d = put_one_raw(&src, b"receipt-payload");
    let mut attachments = BTreeMap::new();
    attachments.insert("blobs_map".to_owned(), blobs_root_d);
    attachments.insert("gen_map".to_owned(), gen_root_d);
    attachments.insert("refs_map".to_owned(), refs_root_d);
    let child_ver = Version::new(
        main_tree_d,
        vec![sub_ver_d],
        attachments,
        Some(receipt_d),
        vec![("msg".to_owned(), Value::Text("hello".to_owned()))],
    )
    .unwrap();
    let child_ver_d = put_one_raw(&src, &child_ver.encode().unwrap());

    // Passing `ann_d` (non-SRV1) in `want_roots` forces fallback to `missing_objects_dfs`.
    let absent_have = [0xFF; 32];
    let missing_dfs = missing_objects(
        src.engine(),
        &[child_ver_d, ann_d, child_ver_d, sub_ver_d],
        &[sub_ver_d, absent_have],
    )
    .unwrap();
    assert!(!missing_dfs.contains(&shared_blob));
    assert!(!missing_dfs.contains(&have_tree));
    assert!(!missing_dfs.contains(&sub_ver_d));
    assert!(missing_dfs.contains(&child_ver_d));
    assert!(missing_dfs.contains(&ann_d));
    assert!(missing_dfs.contains(&gen_present));

    // Export full closure via Store and import into dst.
    let child_ver_dig = Digest::from_array(Algorithm::Sha256, child_ver_d).unwrap();
    let ann_dig = Digest::from_array(Algorithm::Sha256, ann_d).unwrap();
    let full_pack = src
        .export_pack(&[child_ver_dig, ann_dig], &[], &ExportOptions::new())
        .unwrap();
    let imp_rep = dst.import_pack(&full_pack).unwrap();
    assert!(imp_rep.imported > 10);
    assert!(imp_rep.pack_name.is_some());
    assert_eq!(
        dst.get(child_ver_dig).unwrap(),
        src.get(child_ver_dig).unwrap()
    );

    // 3. Indexed `index/dag` frontier walk + multi-parent merge `{p_i.tree}` pruning +
    // `ParsedBaseDir::Prolly` spine pruning + thin-pack `PACK_FLAG_THIN` loose-only & mixed thickening!
    let base_large_blob = prng_bytes(42, 4096); // > pack_threshold (1024) -> loose!
    let mut edit_large_blob = base_large_blob.clone();
    edit_large_blob[4000..4016].copy_from_slice(b"MODIFIED-TAIL-16");
    let rand_incompressible = prng_bytes(999, 128);

    let d_base_large = put_one_raw(&src, &base_large_blob);
    let d_edit_large = put_one_raw(&src, &edit_large_blob);
    let d_rand1 = put_one_raw(&src, &prng_bytes(998, 128));
    let d_rand2 = put_one_raw(&src, &rand_incompressible);

    // Build two large Prolly directories differing in one entry + one appending past max_key!
    let prolly_dir_v1 = {
        let mut batch = src.batch().unwrap();
        let mut entries = Vec::new();
        for i in 0..265 {
            entries.push(TreeEntry::blob(format!("p-{i:03}.txt"), 11, shared_blob).unwrap());
        }
        let (_, root_raw) = {
            let mut bs = BatchBlockStore::new(&mut batch);
            write_directory(&mut bs, entries, 0x07).unwrap()
        };
        batch.commit().unwrap();
        root_raw
    };
    let prolly_dir_v2 = {
        let mut batch = src.batch().unwrap();
        let mut entries = Vec::new();
        for i in 0..265 {
            let d = if i == 10 { dir_entry_blob } else { shared_blob };
            let sz = if i == 10 { 13 } else { 11 };
            entries.push(TreeEntry::blob(format!("p-{i:03}.txt"), sz, d).unwrap());
        }
        entries.push(TreeEntry::blob("z-beyond-max.txt", 11, shared_blob).unwrap());
        let (_, root_raw) = {
            let mut bs = BatchBlockStore::new(&mut batch);
            write_directory(&mut bs, entries, 0x07).unwrap()
        };
        batch.commit().unwrap();
        root_raw
    };

    let p0_tree = put_one_raw(
        &src,
        &Tree::new(vec![
            TreeEntry::blob("big.bin", 4096, d_base_large).unwrap(),
            TreeEntry::sized(EntryKind::LargeDir, "pdir", 0, prolly_dir_v1).unwrap(),
            TreeEntry::blob("rnd.bin", 128, d_rand1).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let p1_side_blob = put_one_raw(&src, b"merged-from-p1-unchanged");
    let p1_sub_dir = put_one_raw(
        &src,
        &Tree::new(vec![TreeEntry::blob("side.txt", 24, p1_side_blob).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let p1_tree = put_one_raw(
        &src,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::LargeDir, "pdir_same", 0, prolly_dir_v1).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "side_dir", 0, p1_sub_dir).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let p0_ver = put_one(
        &src,
        &Version::new(p0_tree, Vec::new(), BTreeMap::new(), None, Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
    );
    let p1_ver = put_one(
        &src,
        &Version::new(p1_tree, Vec::new(), BTreeMap::new(), None, Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
    );

    let merge_tree = put_one_raw(
        &src,
        &Tree::new(vec![
            TreeEntry::blob("big.bin", 4096, d_edit_large).unwrap(),
            TreeEntry::conflict("conf_in_frontier", Vec::new(), {
                let mut ca = vec![
                    ConflictTerm::sized(EntryKind::Blob, 13, conflict_blob).unwrap(),
                    ConflictTerm::sized(EntryKind::Tree, 0, conflict_dir).unwrap(),
                ];
                ca.sort_by_key(ConflictTerm::canonical_key);
                ca
            })
            .unwrap(),
            TreeEntry::sized(EntryKind::LargeDir, "pdir", 0, prolly_dir_v2).unwrap(),
            TreeEntry::sized(EntryKind::LargeDir, "pdir_same", 0, prolly_dir_v1).unwrap(),
            TreeEntry::blob("rnd.bin", 128, d_rand2).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "side_dir", 0, p1_sub_dir).unwrap(),
            TreeEntry::symlink("sym_in_frontier", "big.bin").unwrap(),
            TreeEntry::sized(EntryKind::Version, "ver_in_frontier", 0, *p0_ver.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let merge_rcpt = put_one_raw(&src, b"merge-receipt-bytes");
    let merge_att = put_one_raw(&src, b"merge-attachment-bytes");
    let merge_ver = put_one(
        &src,
        &Version::new(
            merge_tree,
            vec![*p0_ver.as_bytes(), *p1_ver.as_bytes()],
            BTreeMap::from([("att".to_owned(), merge_att)]),
            Some(merge_rcpt),
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );

    let frontier_missing = src
        .missing_objects(&[merge_ver], &[p0_ver, p1_ver])
        .unwrap();
    // `p1_side_blob` and `p1_sub_dir` come unchanged from second parent `p1_ver` in `HAVE` -> pruned!
    assert!(
        !frontier_missing.contains(&Digest::from_array(Algorithm::Sha256, p1_side_blob).unwrap())
    );
    assert!(
        !frontier_missing.contains(&Digest::from_array(Algorithm::Sha256, p1_sub_dir).unwrap())
    );
    assert!(frontier_missing.contains(&Digest::from_array(Algorithm::Sha256, merge_rcpt).unwrap()));
    assert!(frontier_missing.contains(&Digest::from_array(Algorithm::Sha256, merge_att).unwrap()));

    // Seed `thin_dst` with `p0_ver` and `p1_ver`, then export a thin pack (`PACK_FLAG_THIN`)!
    let thin_dst = make_store_with_policy(tmp.path().join("thin-dst"), low_pol.clone());
    let seed_pack = src
        .export_pack(&[p0_ver, p1_ver], &[], &ExportOptions::new())
        .unwrap();
    thin_dst.import_pack(&seed_pack).unwrap();

    let thin_pack = src
        .export_pack(&[merge_ver], &[p0_ver, p1_ver], &ExportOptions::thin())
        .unwrap();
    let non_thin_pack = src
        .export_pack(&[merge_ver], &[p0_ver, p1_ver], &ExportOptions::new())
        .unwrap();
    assert!(thin_pack.len() < non_thin_pack.len());

    // Importing into an empty store lacking `d_base_large` must fail closed with `MissingObject`!
    let bare_dst = make_store_with_policy(tmp.path().join("bare-dst"), low_pol.clone());
    assert!(matches!(
        bare_dst.import_pack(&thin_pack),
        Err(StoreError::MissingObject { .. })
    ));

    // Importing into `thin_dst` thickens `d_edit_large` (> 1024) to loose and small metadata to a `flags == 0` pack!
    let thin_rep = thin_dst.import_pack(&thin_pack).unwrap();
    assert!(thin_rep.imported >= 3);
    assert!(thin_rep.pack_name.is_some());
    assert_eq!(
        thin_dst
            .get(Digest::from_array(Algorithm::Sha256, d_edit_large).unwrap())
            .unwrap(),
        edit_large_blob
    );

    // Also test `max_delta_base_bytes` cap bypass AND loose-only thin pack (`pack_name == None`)!
    let small_cap_opts = ExportOptions {
        thin: true,
        max_delta_base_bytes: 128,
    };
    let capped_thin = src
        .export_pack(&[merge_ver], &[p0_ver, p1_ver], &small_cap_opts)
        .unwrap();
    assert!(capped_thin.len() > thin_pack.len());

    // Loose-only thin pack (`> 1024` single entry -> thickens to loose file with `pack_name: None`):
    let loose_only_entry = PackInputEntry::plain(d_edit_large, edit_large_blob.clone(), 0).unwrap();
    let (loose_wire, _, _) =
        build_wire_pack_with_rows(&[loose_only_entry], PACK_FLAG_THIN, Algorithm::Sha256).unwrap();
    let loose_only_dst = make_store_with_policy(tmp.path().join("loose-only-dst"), low_pol);
    let loose_rep = loose_only_dst.import_pack(&loose_wire).unwrap();
    assert_eq!(
        loose_rep,
        ImportReport {
            imported: 1,
            pack_name: None,
        }
    );

    // 4. Corrupt pack rejection: bad magic & bad structured payloads for all 5 tags.
    let mut bad_magic = full_pack.clone();
    bad_magic[0] = b'X';
    assert!(dst.import_pack(&bad_magic).is_err());

    for bad_payload in [
        &b"\x86\x44SRV1\xff"[..],
        &b"\x84\x44SRT1\xff"[..],
        &b"\x84\x44SRP1\xff"[..],
        &b"\x84\x44SRR1\xff"[..],
        &b"\x83\x44SRA1\xff"[..],
    ] {
        let d = compute_digest_bytes(bad_payload, Algorithm::Sha256).unwrap();
        let entry = PackInputEntry::plain(d, bad_payload.to_vec(), KIND_HINT_STRUCTURED).unwrap();
        let (bad_pack, _, _) = build_pack_and_idx(&[entry], Algorithm::Sha256).unwrap();
        assert!(dst.import_pack(&bad_pack).is_err());
    }
}

#[test]
fn compact_roll_batches_deltas_dict_leases_and_skip_full() {
    // 1. Direct unit tests of `roll_pack_batches` edge cases.
    assert!(roll_pack_batches(Vec::new(), 4096).is_empty());

    let orphan_d = compute_digest_bytes(b"orphan", Algorithm::Sha256).unwrap();
    let orphan_entry = PackInputEntry::new(
        orphan_d,
        b"orphan".to_vec(),
        6,
        0,
        Encoding::ZstdDelta,
        Some([0x99; 32]),
        0,
    )
    .unwrap();
    assert!(roll_pack_batches(vec![orphan_entry], 4096).is_empty());

    let root_c_raw = prng_bytes(1, 2500);
    let root_c_d = compute_digest_bytes(&root_c_raw, Algorithm::Sha256).unwrap();
    let mid_b_d = [0x22; 32];
    let leaf_a_d = [0x11; 32];
    let root_d2_raw = prng_bytes(2, 2500);
    let root_d2_d = compute_digest_bytes(&root_d2_raw, Algorithm::Sha256).unwrap();

    let e_c = PackInputEntry::plain(root_c_d, root_c_raw, 0).unwrap();
    let e_b = PackInputEntry::new(
        mid_b_d,
        vec![0u8; 500],
        500,
        0,
        Encoding::ZstdDelta,
        Some(root_c_d),
        0,
    )
    .unwrap();
    let e_a = PackInputEntry::new(
        leaf_a_d,
        vec![0u8; 500],
        500,
        0,
        Encoding::ZstdDelta,
        Some(mid_b_d),
        0,
    )
    .unwrap();
    let e_d2 = PackInputEntry::plain(root_d2_d, root_d2_raw, 0).unwrap();
    let rolled = roll_pack_batches(vec![e_a, e_b, e_c, e_d2], 4096);
    assert_eq!(rolled.len(), 2);
    assert_eq!(rolled[0].len(), 3);
    assert_eq!(rolled[1].len(), 1);

    // 2. Empty store & missing objects/pack dir no-ops.
    let tmp = TempDir::new("compact");
    let small_target_policy = StoragePolicy::new(
        DEFAULT_PACK_THRESHOLD,
        4096,
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        NamespaceConfig::default(),
        None,
    )
    .unwrap();
    let st_empty = make_store_with_policy(tmp.path().join("empty"), small_target_policy.clone());
    assert_eq!(
        st_empty.compact(&CompactOptions::default()).unwrap(),
        CompactReport::default()
    );
    let pack_dir = st_empty.root().join("objects").join("pack");
    fs::create_dir_all(&pack_dir).unwrap();
    assert_eq!(
        st_empty.compact(&CompactOptions::default()).unwrap(),
        CompactReport::default()
    );
    let _ = fs::remove_dir_all(&pack_dir);
    assert_eq!(
        st_empty.compact(&CompactOptions::default()).unwrap(),
        CompactReport::default()
    );

    // 3. Skip-full (`pack_size >= pack_target = 4096`), fresh-pack cutoff, active `.roots` protection,
    // and duplicate digest compaction.
    let st_skip = make_store_with_policy(tmp.path().join("skip"), small_target_policy);
    let (big1, big2) = {
        let mut batch = st_skip.batch().unwrap();
        let b1 = batch.put(&prng_bytes(10, 3000)).unwrap();
        let b2 = batch.put(&prng_bytes(11, 3000)).unwrap();
        batch.commit().unwrap();
        (b1, b2)
    };
    // Both rolled into 2 packs because 3000 + 3000 > 4096; write a single >= 4096 pack via 4500-byte entry:
    let big_full = put_one(&st_skip, &prng_bytes(12, 4500));
    let st_single = make_store_with_policy(
        tmp.path().join("single-full"),
        StoragePolicy::new(
            DEFAULT_PACK_THRESHOLD,
            4096,
            DEFAULT_MIN_SAVINGS_PCT,
            DEFAULT_ZSTD_LEVEL,
            NamespaceConfig::default(),
            None,
        )
        .unwrap(),
    );
    let full_d = put_one(&st_single, &prng_bytes(13, 4500));
    let skip_rep = st_single.compact(&CompactOptions::default()).unwrap();
    assert_eq!(skip_rep.packs_before, 1);
    assert_eq!(skip_rep.packs_after, 1);
    assert_eq!(st_single.state(full_d).unwrap(), ObjectState::Present);

    let mut live_set = BTreeSet::new();
    live_set.insert(big1);
    live_set.insert(big_full);
    let fresh_rep = st_skip
        .compact(&CompactOptions {
            live_digests: Some(live_set.clone()),
            cutoff_ns: Some(0),
            ..CompactOptions::default()
        })
        .unwrap();
    assert_eq!(fresh_rep.packs_after, 3);
    assert_eq!(st_skip.state(big2).unwrap(), ObjectState::Present);

    // Open an active `WriteBatch` that deduplicates `big2` (recording `big2` in `.roots`),
    // verifying `compact` with `live_digests = Some({big1})` rescues `big2`!
    {
        let mut active_batch = st_skip.batch().unwrap();
        let dedup_d = active_batch.put(&prng_bytes(11, 3000)).unwrap();
        assert_eq!(dedup_d, big2);
        let rescued_rep = st_skip
            .compact(&CompactOptions {
                live_digests: Some(live_set.clone()),
                cutoff_ns: Some(i128::MAX),
                ..CompactOptions::default()
            })
            .unwrap();
        assert!(rescued_rep.packs_after >= 1);
        assert_eq!(st_skip.state(big2).unwrap(), ObjectState::Present);
        active_batch.abort();
    }

    // Also test post-walk rescue in `compact` when `refs/main` protects `big2` even though
    // `live_digests` omitted `big2` and no `.roots` existed pre-walk!
    let st_late = make_store(tmp.path().join("compact-late"));
    let omitted_blob = put_one(&st_late, b"rescued-by-ref-rescan");
    let keep_blob = put_one(&st_late, b"explicitly-live");
    let omitted_tree = put_one(
        &st_late,
        &Tree::new(vec![
            TreeEntry::blob("o.txt", 21, *omitted_blob.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let omitted_ver = put_one(
        &st_late,
        &Version::new(
            *omitted_tree.as_bytes(),
            Vec::new(),
            BTreeMap::new(),
            None,
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );
    fs::create_dir_all(st_late.root().join("refs")).unwrap();
    fs::write(
        st_late.root().join("refs").join("undecl"),
        omitted_ver.as_bytes(),
    )
    .unwrap();
    let _ = st_late
        .compact(&CompactOptions {
            live_digests: Some(BTreeSet::from([keep_blob])),
            cutoff_ns: Some(i128::MAX),
            ..CompactOptions::default()
        })
        .unwrap();
    assert_eq!(st_late.state(omitted_blob).unwrap(), ObjectState::Present);

    // Import overlapping pack to create duplicate digest across packs, then compact dropping `big2`.
    let dup_pack = st_skip
        .export_pack(&[big1], &[], &ExportOptions::new())
        .unwrap();
    let _ = st_skip.import_pack(&dup_pack).unwrap();
    let dedup_rep = st_skip
        .compact(&CompactOptions {
            live_digests: Some(live_set),
            cutoff_ns: Some(i128::MAX),
            ..CompactOptions::default()
        })
        .unwrap();
    assert!(dedup_rep.packs_after >= 1);
    assert_eq!(st_skip.state(big2).unwrap(), ObjectState::Absent);

    // Drop all remaining packed digests -> 0 packs after.
    let empty_live_rep = st_skip
        .compact(&CompactOptions {
            live_digests: Some(BTreeSet::new()),
            cutoff_ns: Some(i128::MAX),
            ..CompactOptions::default()
        })
        .unwrap();
    assert_eq!(empty_live_rep.packs_after, 0);

    // 4. Explicit `delta_pairs` & `auto_delta`.
    let st_delta = make_store(tmp.path().join("delta"));
    let tiny = put_one(&st_delta, b"short");
    let base_buf = prng_bytes(100, 4096);
    let mut target_buf = base_buf.clone();
    target_buf[4000..].copy_from_slice(&prng_bytes(101, 96));
    let mut auto_buf = base_buf.clone();
    auto_buf[3950..].copy_from_slice(&prng_bytes(102, 146));

    let base_d = put_one(&st_delta, &base_buf);
    let target_d = put_one(&st_delta, &target_buf);
    let auto_d = put_one(&st_delta, &auto_buf);
    let misc1 = put_one(&st_delta, &prng_bytes(201, 100));
    let misc2 = put_one(&st_delta, &prng_bytes(202, 120));
    let misc3 = put_one(&st_delta, &prng_bytes(203, 140));
    let huge_jump = put_one(&st_delta, &prng_bytes(204, 1000));
    let mut jump_sib = prng_bytes(204, 1000);
    jump_sib[960..].copy_from_slice(&prng_bytes(205, 40));
    let huge_jump_sib = put_one(&st_delta, &jump_sib);

    let mut pairs = BTreeMap::new();
    pairs.insert(tiny, tiny); // self-pair
    pairs.insert(
        Digest::from_array(Algorithm::Sha256, [0xAB; 32]).unwrap(),
        base_d,
    ); // missing target
    pairs.insert(misc1, tiny); // base < 8 bytes
    pairs.insert(misc2, misc3); // non-beneficial delta
    pairs.insert(target_d, base_d); // beneficial delta

    let _ = st_delta
        .compact(&CompactOptions {
            delta_pairs: pairs,
            auto_delta: true,
            delta_window: 0,
            ..CompactOptions::default()
        })
        .unwrap();

    let _ = put_one(&st_delta, b"force-second-pack");
    let _ = st_delta
        .compact(&CompactOptions {
            auto_delta: true,
            delta_window: 2,
            ..CompactOptions::default()
        })
        .unwrap();
    assert_eq!(st_delta.get(target_d).unwrap(), target_buf);
    assert_eq!(st_delta.get(auto_d).unwrap(), auto_buf);
    assert_eq!(st_delta.get(misc3).unwrap(), prng_bytes(203, 140));
    assert_eq!(st_delta.get(huge_jump).unwrap(), prng_bytes(204, 1000));
    assert_eq!(st_delta.get(huge_jump_sib).unwrap(), jump_sib);

    // 5. Dictionary training: < 8 samples, random non-beneficial, beneficial new dict, and
    // beneficial dict whose digest is ALREADY in `plains`!
    let st_tiny_dict = make_store(tmp.path().join("dict-tiny"));
    {
        let mut b = st_tiny_dict.batch().unwrap();
        for i in 0..8u8 {
            b.put(&[i, i + 1, i + 2]).unwrap();
        }
        b.commit().unwrap();
    }
    assert!(
        st_tiny_dict
            .compact(&CompactOptions {
                train_dict: true,
                dict_size: 1024,
                ..CompactOptions::default()
            })
            .unwrap()
            .dict_digest
            .is_none()
    );

    let st_rand_dict = make_store(tmp.path().join("dict-rand"));
    {
        let mut b = st_rand_dict.batch().unwrap();
        for i in 0..8 {
            b.put(&prng_bytes(500 + i, 128)).unwrap();
        }
        b.commit().unwrap();
    }
    assert!(
        st_rand_dict
            .compact(&CompactOptions {
                train_dict: true,
                dict_size: 4096,
                ..CompactOptions::default()
            })
            .unwrap()
            .dict_digest
            .is_none()
    );

    let st_good_dict = make_store(tmp.path().join("dict-good"));
    let shared_header = prng_bytes(777, 600);
    let mut template_blobs = Vec::new();
    {
        let mut b = st_good_dict.batch().unwrap();
        for i in 0..16u64 {
            let mut rec = shared_header.clone();
            rec.extend_from_slice(&prng_bytes(900 + i, 80));
            let d = b.put(&rec).unwrap();
            template_blobs.push((d, rec));
        }
        b.commit().unwrap();
    }
    let outlier = put_one(&st_good_dict, b"tiny-outlier");
    let mut prot_pairs = BTreeMap::new();
    prot_pairs.insert(outlier, template_blobs[0].0);
    let rep_good = st_good_dict
        .compact(&CompactOptions {
            train_dict: true,
            dict_size: 1024,
            delta_pairs: prot_pairs,
            ..CompactOptions::default()
        })
        .unwrap();
    assert!(rep_good.dict_digest.is_some());
    for (d, expected) in &template_blobs {
        assert_eq!(&st_good_dict.get(*d).unwrap(), expected);
    }

    // Pre-existing dictionary object in `plains` (`plains.contains_key(&candidate_dict_d)` == true):
    let st_pre_dict = make_store(tmp.path().join("dict-preexisting"));
    let tiny_b = put_one(&st_pre_dict, b"tiny");
    let mut samples_by_digest: BTreeMap<[u8; 32], Vec<u8>> = BTreeMap::new();
    for i in 0..25u32 {
        let s = format!(
            "{{\"schema\":\"strongroom.record.v1\",\"namespace\":\"packages/tools\",\"owner\":\"livery\",\"status\":\"published\",\"seq\":{i:04},\"footer\":\"end-of-structured-record\"}}"
        )
        .into_bytes();
        let d = compute_digest_bytes(&s, Algorithm::Sha256).unwrap();
        samples_by_digest.insert(d, s);
    }
    let samples_vec: Vec<Vec<u8>> = samples_by_digest.values().cloned().collect();
    let sample_slices: Vec<&[u8]> = samples_vec.iter().map(Vec::as_slice).collect();
    let pre_dict = train_dictionary(&sample_slices, 512).unwrap();
    let pre_dict_d = put_one(&st_pre_dict, &pre_dict);
    let mut s_digests = Vec::new();
    for s in &samples_vec {
        s_digests.push(put_one(&st_pre_dict, s));
    }
    let mut dp = BTreeMap::new();
    dp.insert(s_digests[0], tiny_b);
    dp.insert(tiny_b, pre_dict_d);
    let c_rep = st_pre_dict
        .compact(&CompactOptions {
            train_dict: true,
            dict_size: 512,
            delta_pairs: dp,
            ..CompactOptions::default()
        })
        .unwrap();
    assert_eq!(c_rep.dict_digest, Some(pre_dict_d));
}

#[test]
fn sweep_leases_reachability_views_fail_closed_extracted_and_rescan() {
    let tmp = TempDir::new("sweep");
    assert_eq!(map_io(Ok(7usize), "op", tmp.path()).unwrap(), 7);
    assert!(
        map_io::<usize>(
            Err(std::io::Error::new(std::io::ErrorKind::NotFound, "missing")),
            "op",
            tmp.path(),
        )
        .is_err()
    );
    assert_eq!(SweepOptions::new().grace_ns, 0);

    // Bare store without `refs/` or `index/writers/` or `index/extracted/`.
    let bare_store = make_store(tmp.path().join("sw-bare"));
    let _ = fs::remove_dir_all(bare_store.root().join("refs"));
    let _ = fs::remove_dir_all(bare_store.root().join("index").join("writers"));
    let _ = fs::remove_dir_all(bare_store.root().join("index").join("extracted"));
    let _ = bare_store.sweep(&SweepOptions::new()).unwrap();

    let ns_cfg = NamespaceConfig::new(
        MutationMode::Volatile,
        MergeMode::Conflict,
        HistoryMode::Full,
        None,
        DurabilityMode::Os,
        Profile::Portable,
        Vec::new(),
    )
    .unwrap();
    let low_pack_policy = StoragePolicy::new(
        512,
        4096,
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        ns_cfg.clone(),
        None,
    )
    .unwrap();

    let store = Store::create(
        tmp.path().join("store"),
        Algorithm::Sha256,
        &StoreOptions {
            namespaces: vec![Namespace::new("main", ns_cfg).unwrap()],
            policy: low_pack_policy,
            durability: Some(DurabilityMode::Os),
            ..StoreOptions::default()
        },
    )
    .unwrap();

    // Erased `extra_root` must fail before unlinking dead leases!
    let erased_d = put_one(&store, b"erased-extra-root");
    let subj = Subject::new(SubjectKind::Person, "alice").unwrap();
    store.erase(erased_d, &subj, "gdpr").unwrap();
    assert!(matches!(
        store.sweep(&SweepOptions {
            extra_roots: vec![erased_d],
            ..SweepOptions::default()
        }),
        Err(StoreError::ErasedObject { .. })
    ));

    // Undeclared namespace head file on disk + .lock + .hidden + short ref file.
    let undecl_blob = put_one_raw(&store, b"undeclared-live-blob");
    let undecl_tree = put_one_raw(
        &store,
        &Tree::new(vec![TreeEntry::blob("u.txt", 20, undecl_blob).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let undecl_ver = put_one_raw(
        &store,
        &Version::new(undecl_tree, Vec::new(), BTreeMap::new(), None, Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
    );
    let refs_dir = store.root().join("refs");
    fs::create_dir_all(&refs_dir).unwrap();
    fs::write(refs_dir.join("undeclared"), undecl_ver).unwrap();
    fs::write(refs_dir.join("undeclared.lock"), b"lock").unwrap();
    fs::write(refs_dir.join(".hidden"), b"dot").unwrap();
    fs::write(refs_dir.join("corrupt_ref"), b"short").unwrap();
    assert_eq!(
        store.sweep(&SweepOptions::default()).unwrap_err().code(),
        "invalid_digest"
    );
    fs::remove_file(refs_dir.join("corrupt_ref")).unwrap();

    // Rich reachable graph across all structured tags.
    let pruned_blob = put_one_raw(&store, b"pruned-old-blob");
    let pruned_tree = put_one_raw(
        &store,
        &Tree::new(vec![TreeEntry::blob("p.txt", 15, pruned_blob).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let pruned_ver = put_one_raw(
        &store,
        &Version::new(pruned_tree, Vec::new(), BTreeMap::new(), None, Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
    );
    let pruned_dir = store.root().join("index").join("pruned");
    fs::create_dir_all(&pruned_dir).unwrap();
    let cut = PrunedCut::new(pruned_ver, "main", 100).unwrap();
    fs::write(
        pruned_dir.join(format!("{}.cbor", digest::hex_encode(&pruned_ver))),
        cut.encode(),
    )
    .unwrap();

    let sub_blob = put_one_raw(&store, b"nested-sub-blob");
    let sub_tree = put_one_raw(
        &store,
        &Tree::new(vec![TreeEntry::blob("sub.txt", 15, sub_blob).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );

    let large_dir_d = {
        let mut batch = store.batch().unwrap();
        let mut ld_entries = Vec::new();
        for i in 0..270 {
            ld_entries.push(TreeEntry::blob(format!("ld-{i:03}"), 15, sub_blob).unwrap());
        }
        let (_, root_raw) = {
            let mut bs = BatchBlockStore::new(&mut batch);
            write_directory(&mut bs, ld_entries, 0x07).unwrap()
        };
        batch.commit().unwrap();
        root_raw
    };

    let sub_ver_live = put_one_raw(
        &store,
        &Version::new(sub_tree, Vec::new(), BTreeMap::new(), None, Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
    );

    let ct_blob = ConflictTerm::sized(EntryKind::Blob, 15, sub_blob).unwrap();
    let ct_tree = ConflictTerm::sized(EntryKind::Tree, 0, sub_tree).unwrap();
    let ct_ver = ConflictTerm::sized(EntryKind::Version, 0, sub_ver_live).unwrap();
    let ct_link = ConflictTerm::symlink("sub.txt").unwrap();
    let mut c_adds = vec![ct_blob, ct_tree, ct_ver];
    c_adds.sort_by_key(ConflictTerm::canonical_key);

    let root_tree = put_one_raw(
        &store,
        &Tree::new(vec![
            TreeEntry::conflict("conf", vec![ct_link], c_adds).unwrap(),
            TreeEntry::marker(EntryKind::Fifo, "fifo").unwrap(),
            TreeEntry::sized(EntryKind::LargeDir, "ld", 0, large_dir_d).unwrap(),
            TreeEntry::sized(EntryKind::Version, "pruned_sub", 0, pruned_ver).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "sub1", 0, sub_tree).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "sub2", 0, sub_tree).unwrap(),
            TreeEntry::sized(EntryKind::Version, "ver_sub", 0, sub_ver_live).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let r_chunk = put_one_raw(&store, &vec![b'R'; 700]); // loose (> 512)
    let r_sub = Recipe::new(
        3,
        vec![RecipeSegment::literal(b"abc".to_vec()).unwrap()],
        None,
    )
    .unwrap();
    let r_sub_d = put_one_raw(&store, &r_sub.encode());
    let r_main = Recipe::new(
        700 + 10 + 3 + 2 + 5,
        vec![
            RecipeSegment::chunk(r_chunk, 700).unwrap(),
            RecipeSegment::slice(r_chunk, 5, 10).unwrap(),
            RecipeSegment::span(r_sub_d, 3).unwrap(),
            RecipeSegment::literal(b"hi".to_vec()).unwrap(),
            RecipeSegment::hole(5).unwrap(),
        ],
        None,
    )
    .unwrap();
    let r_main_d = put_one_raw(&store, &r_main.encode());

    let mut ann_claims = BTreeMap::new();
    ann_claims.insert("owner".to_owned(), Value::Text("team".to_owned()));
    let ann = Annotation::new(
        root_tree,
        vec![AnnotationRule::new("", ann_claims).unwrap()],
    )
    .unwrap();
    let ann_dig = put_one(&store, &ann.encode().unwrap());

    let bmap_blob = put_one_raw(&store, b"bmap-target");
    let bmap_leaf = ProllyLeaf::new(
        MapKind::BlobMap,
        vec![(b"bm".to_vec(), Value::Bytes(bmap_blob.to_vec()))],
    )
    .unwrap();
    let bmap_d = put_one_raw(&store, &bmap_leaf.encode().unwrap());

    let gmap_blob = put_one_raw(&store, b"gmap-target");
    let gmap_leaf = ProllyLeaf::new(
        MapKind::Generic,
        vec![
            (b"gm".to_vec(), Value::Bytes(gmap_blob.to_vec())),
            (b"num".to_vec(), Value::Int(1)),
        ],
    )
    .unwrap();
    let gmap_d = put_one_raw(&store, &gmap_leaf.encode().unwrap());

    let mut r_cands = vec![
        RawRefCandidate {
            target: sub_tree,
            meta: BTreeMap::new(),
        },
        RawRefCandidate {
            target: undecl_tree,
            meta: BTreeMap::new(),
        },
    ];
    r_cands.sort_by_key(|c| c.target);
    let rmap_leaf = ProllyLeaf::new(
        MapKind::Refs,
        vec![
            (
                b"c/ref".to_vec(),
                encode_ref_candidates_value(&r_cands).unwrap(),
            ),
            (
                b"s/ref".to_vec(),
                encode_ref_candidates_value(&[RawRefCandidate {
                    target: sub_tree,
                    meta: BTreeMap::new(),
                }])
                .unwrap(),
            ),
        ],
    )
    .unwrap();
    let rmap_d = put_one_raw(&store, &rmap_leaf.encode().unwrap());

    let rcpt_blob = put_one_raw(&store, b"ver-receipt");
    let mut ver_atts = BTreeMap::new();
    ver_atts.insert("bmap".to_owned(), bmap_d);
    ver_atts.insert("rmap".to_owned(), rmap_d);
    let parent_live_ver = put_one_raw(
        &store,
        &Version::new(
            sub_tree,
            vec![pruned_ver],
            BTreeMap::new(),
            None,
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );
    let extra_ver = put_one_raw(
        &store,
        &Version::new(
            sub_tree,
            vec![parent_live_ver, pruned_ver],
            ver_atts,
            Some(rcpt_blob),
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );

    // `Store::reachable` exercises `allow_missing = true` on Generic map and missing child digest.
    let gmap_dig = Digest::from_array(Algorithm::Sha256, gmap_d).unwrap();
    let g_reach = store.reachable(gmap_dig).unwrap();
    assert!(g_reach.contains(&Digest::from_array(Algorithm::Sha256, gmap_blob).unwrap()));

    let missing_child_tree = put_one(
        &store,
        &Tree::new(vec![TreeEntry::blob("absent.bin", 9, [0xCC; 32]).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let m_reach = store.reachable(missing_child_tree).unwrap();
    assert!(m_reach.contains(&Digest::from_array(Algorithm::Sha256, [0xCC; 32]).unwrap()));

    // Bind `main` namespace ref so head is live.
    {
        let mut batch = store.batch().unwrap();
        batch
            .set_ref("ann", ann_dig, BTreeMap::new(), RefExpect::Absent)
            .unwrap();
        batch
            .commit_refs("main", &RefCommitOptions::default())
            .unwrap();
    }

    // Set up views in `index/views`: live view with `marker.root() != rec.tree()` + view conflicts,
    // missing-at stale view, missing-marker stale view, mismatched-marker stale view, and test
    // fail-closed corrupt `ViewRecord`!
    let view1_at = tmp.path().join("view-live");
    let root_tree_dig = Digest::from_array(Algorithm::Sha256, root_tree).unwrap();
    let (v1, _) = store
        .view(root_tree_dig, &view1_at, &ViewOptions::new())
        .unwrap();
    let diff_root_marker = ViewMarker::new(
        v1.id(),
        sub_tree,
        *store.manifest().store_id(),
        ViewSettings::new(true, Profile::Portable),
        v1.conflicts().clone(),
    )
    .unwrap();
    fs::write(view1_at.join(VIEW_MARKER_NAME), diff_root_marker.encode()).unwrap();

    let views_idx_dir = store.root().join("index").join("views");
    fs::write(views_idx_dir.join(".hidden.cbor"), b"\xff").unwrap();

    // Corrupt `ViewRecord` MUST fail closed!
    fs::write(views_idx_dir.join("corrupt.cbor"), b"\xff").unwrap();
    assert!(store.sweep(&SweepOptions::new()).is_err());
    unlink_retry(views_idx_dir.join("corrupt.cbor")).unwrap();

    // Corrupt `.strongroom-view` marker inside a live directory also fails closed!
    let bad_marker_at = tmp.path().join("view-bad-marker");
    fs::create_dir_all(&bad_marker_at).unwrap();
    fs::write(bad_marker_at.join(VIEW_MARKER_NAME), b"\xff").unwrap();
    let rec_bad_marker = ViewRecord::new(
        "badmarker-id",
        bad_marker_at.to_string_lossy().into_owned(),
        root_tree_dig,
        ViewSettings::new(true, Profile::Portable),
        BTreeMap::new(),
    )
    .unwrap();
    fs::write(
        views_idx_dir.join("badmarker-id.cbor"),
        rec_bad_marker.encode(),
    )
    .unwrap();
    assert!(store.sweep(&SweepOptions::new()).is_err());
    unlink_retry(views_idx_dir.join("badmarker-id.cbor")).unwrap();

    let gone_at = tmp.path().join("view-gone");
    let rec_gone = ViewRecord::new(
        "gone-id",
        gone_at.to_string_lossy().into_owned(),
        root_tree_dig,
        ViewSettings::new(true, Profile::Portable),
        BTreeMap::new(),
    )
    .unwrap();
    fs::write(views_idx_dir.join("gone-id.cbor"), rec_gone.encode()).unwrap();

    let no_marker_at = tmp.path().join("view-no-marker");
    fs::create_dir_all(&no_marker_at).unwrap();
    let rec_no_marker = ViewRecord::new(
        "nomarker-id",
        no_marker_at.to_string_lossy().into_owned(),
        root_tree_dig,
        ViewSettings::new(true, Profile::Portable),
        BTreeMap::new(),
    )
    .unwrap();
    fs::write(
        views_idx_dir.join("nomarker-id.cbor"),
        rec_no_marker.encode(),
    )
    .unwrap();

    let mismatch_at = tmp.path().join("view-mismatch");
    fs::create_dir_all(&mismatch_at).unwrap();
    let wrong_marker = ViewMarker::new(
        "different-id",
        sub_tree,
        *store.manifest().store_id(),
        ViewSettings::new(true, Profile::Portable),
        BTreeMap::new(),
    )
    .unwrap();
    fs::write(mismatch_at.join(VIEW_MARKER_NAME), wrong_marker.encode()).unwrap();
    let rec_mismatch = ViewRecord::new(
        "mismatch-id",
        mismatch_at.to_string_lossy().into_owned(),
        root_tree_dig,
        ViewSettings::new(true, Profile::Portable),
        BTreeMap::new(),
    )
    .unwrap();
    fs::write(
        views_idx_dir.join("mismatch-id.cbor"),
        rec_mismatch.encode(),
    )
    .unwrap();

    // Unreferenced dead loose object (> 512B), evicted loose object, and wholly dead pack (with SRV1 for DAG pruning!).
    let dead_loose = put_one(&store, &vec![b'D'; 800]);
    let evicted_loose = put_one(&store, &vec![b'S'; 850]);
    store.evict(evicted_loose, EvictScope::LooseOnly).unwrap();
    let dead_ver = put_one(
        &store,
        &Version::new(
            sub_tree,
            Vec::new(),
            BTreeMap::new(),
            None,
            Vec::from([("dead".to_owned(), Value::Bool(true))]),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );

    let extracted_dir = store.root().join("index").join("extracted");
    fs::create_dir_all(&extracted_dir).unwrap();
    fs::write(extracted_dir.join(".stage.part"), b"part").unwrap();
    fs::write(extracted_dir.join(digest::hex_encode(&sub_blob)), b"live").unwrap();
    fs::write(
        extracted_dir.join(digest::hex_encode(dead_ver.as_bytes())),
        b"dead",
    )
    .unwrap();
    fs::write(extracted_dir.join("not-a-digest"), b"junk").unwrap();

    // Active `WriteBatch` protects both fresh unreferenced objects AND `.roots`-deduped objects!
    {
        let mut active_batch = store.batch().unwrap();
        let fresh_unref = put_one(&store, &vec![b'F'; 900]);
        let dedup_dead = active_batch.put(&vec![b'D'; 800]).unwrap();
        assert_eq!(dedup_dead, dead_loose);
        fs::write(extracted_dir.join("fresh-junk"), b"protected").unwrap();
        let protected_rep = store
            .sweep(&SweepOptions {
                grace_ns: 60_000_000_000,
                ..SweepOptions::default()
            })
            .unwrap();
        assert_eq!(protected_rep.deleted_loose, 0);
        assert_eq!(store.state(fresh_unref).unwrap(), ObjectState::Present);
        assert_eq!(store.state(dead_loose).unwrap(), ObjectState::Present);
        assert!(extracted_dir.join("fresh-junk").exists());
        active_batch.abort();
    }

    // Re-seed `index/extracted` and populate `index/writers` with `.dot.cbor`, `corrupt.cbor`,
    // dead-PID lease, and PID-reused lease.
    fs::write(extracted_dir.join(".stage.part"), b"part").unwrap();
    fs::write(extracted_dir.join(digest::hex_encode(&sub_blob)), b"live").unwrap();
    fs::write(
        extracted_dir.join(digest::hex_encode(dead_ver.as_bytes())),
        b"dead",
    )
    .unwrap();
    fs::write(extracted_dir.join("not-a-digest"), b"junk").unwrap();

    let writers_dir = store.root().join("index").join("writers");
    fs::create_dir_all(&writers_dir).unwrap();
    fs::write(writers_dir.join(".dot.cbor"), b"\xff").unwrap();
    fs::write(writers_dir.join("corrupt.cbor"), b"\xff").unwrap();
    assert!(store.sweep(&SweepOptions::default()).is_err());
    fs::remove_file(writers_dir.join("corrupt.cbor")).unwrap();
    let dead_lease = WriterLease::new("dead-w", u64::MAX, 1, "tok", None).unwrap();
    fs::write(writers_dir.join("dead-w.cbor"), dead_lease.encode()).unwrap();
    let reused_lease = WriterLease::new(
        "reused-w",
        u64::from(std::process::id()),
        1,
        "tok2",
        Some(111),
    )
    .unwrap();
    fs::write(writers_dir.join("reused-w.cbor"), reused_lease.encode()).unwrap();

    let _ = unlink_retry(store.root().join("index").join("midx")).unwrap();
    store.engine().clear_caches();

    let head_d = store.head_version("main").unwrap().unwrap();
    let extra_roots = vec![
        head_d, // already in seen_heads
        Digest::from_array(Algorithm::Sha256, r_main_d).unwrap(),
        Digest::from_array(Algorithm::Sha256, r_main_d).unwrap(), // duplicate
        Digest::from_array(Algorithm::Sha256, extra_ver).unwrap(),
        gmap_dig,
        Digest::from_array(Algorithm::Sha256, [0xDD; 32]).unwrap(), // absent locally
    ];
    let probe_mismatch = |_pid: u64| Some(999u64);
    let dry_rep = store
        .sweep_with_probe(
            &SweepOptions {
                extra_roots: extra_roots.clone(),
                dry_run: true,
                grace_ns: -5_000_000_000,
                forget_missing_views: false,
            },
            Some(&probe_mismatch),
        )
        .unwrap();
    assert!(dry_rep.deleted_loose >= 1);
    assert_eq!(
        dry_rep.missing_views,
        ["gone-id", "mismatch-id", "nomarker-id"]
    );
    assert!(dry_rep.deleted_packs >= 1);
    assert!(dry_rep.reclaimed_digests.contains(&dead_loose));
    assert!(dry_rep.reclaimed_digests.contains(&dead_ver));
    assert!(writers_dir.join("reused-w.cbor").exists());

    // Deterministic post-walk rescan test: on the post-lock pass (`call == 2`), write a new
    // `.roots` entry and undeclared head file pointing to a pre-existing unreferenced object so
    // `new_roots` rescues it!
    let rescued_by_rescan = put_one(&store, b"rescued-during-post-lock-rescan");
    let rescued_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("r.txt", 31, *rescued_by_rescan.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let rescued_ver = put_one(
        &store,
        &Version::new(
            *rescued_tree.as_bytes(),
            Vec::new(),
            BTreeMap::new(),
            None,
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );
    let live_probe_lease = WriterLease::new(
        "live-probe",
        u64::from(std::process::id()),
        u64::MAX,
        "tok3",
        Some(999),
    )
    .unwrap();
    fs::write(
        writers_dir.join("z-live-probe.cbor"),
        live_probe_lease.encode(),
    )
    .unwrap();
    let probe_calls = AtomicU64::new(0);
    let rescan_probe = |_pid: u64| -> Option<u64> {
        let call = probe_calls.fetch_add(1, Ordering::SeqCst);
        if call == 2 {
            fs::write(
                store.root().join("refs").join("late_head"),
                rescued_ver.as_bytes(),
            )
            .unwrap();
            fs::write(
                writers_dir.join("z-live-probe.roots"),
                rescued_by_rescan.as_bytes(),
            )
            .unwrap();
        }
        Some(999)
    };
    let real_rep = store
        .sweep_with_probe(
            &SweepOptions {
                extra_roots: extra_roots.clone(),
                dry_run: false,
                grace_ns: -5_000_000_000,
                forget_missing_views: true,
            },
            Some(&rescan_probe),
        )
        .unwrap();
    let _ = unlink_retry(writers_dir.join("z-live-probe.cbor"));
    let _ = unlink_retry(writers_dir.join("z-live-probe.roots"));
    assert!(real_rep.live_digests.contains(&rescued_by_rescan));
    assert_eq!(
        store.state(rescued_by_rescan).unwrap(),
        ObjectState::Present
    );
    assert_eq!(store.state(dead_loose).unwrap(), ObjectState::Absent);
    assert_eq!(store.state(dead_ver).unwrap(), ObjectState::Absent);
    assert!(!writers_dir.join("reused-w.cbor").exists());
    assert!(!views_idx_dir.join("gone-id.cbor").exists());
    assert!(!views_idx_dir.join("mismatch-id.cbor").exists());
    assert!(!views_idx_dir.join("nomarker-id.cbor").exists());
    assert!(extracted_dir.join(".stage.part").exists());
    assert!(extracted_dir.join(digest::hex_encode(&sub_blob)).exists());
    assert!(
        !extracted_dir
            .join(digest::hex_encode(dead_ver.as_bytes()))
            .exists()
    );
    assert!(!extracted_dir.join("not-a-digest").exists());

    // Subsequent sweep on already-clean store hits `(all_before, BTreeSet::new())` branch.
    let clean_rep = store
        .sweep(&SweepOptions {
            extra_roots,
            ..SweepOptions::default()
        })
        .unwrap();
    assert_eq!(clean_rep.deleted_loose, 0);
    assert_eq!(clean_rep.deleted_packs, 0);
    assert!(clean_rep.reclaimed_digests.is_empty());

    // Vanished loose file and vanished pack file while `midx` is cached skip cleanly.
    let vanish_loose = put_one(&store, &vec![b'V'; 800]);
    let vanish_pack_d = put_one(&store, b"vanishing-pack-entry");
    let vanish_pack = store
        .stat(vanish_pack_d)
        .unwrap()
        .pack_name()
        .unwrap()
        .to_owned();
    remove_sealed_all(store.engine().loose_path(vanish_loose.as_bytes())).unwrap();
    let _ = unlink_retry(store.root().join("objects").join("pack").join(&vanish_pack)).unwrap();
    let _ = store
        .sweep(&SweepOptions {
            dry_run: true,
            grace_ns: -5_000_000_000,
            ..SweepOptions::default()
        })
        .unwrap();
    let _ = store.engine().rebuild_index().unwrap();

    // Missing root object referenced by a head must propagate error in sweep (`allow_missing = false`).
    fs::write(refs_dir.join("broken_head"), [0xAA; 32]).unwrap();
    assert!(
        store
            .sweep(&SweepOptions {
                dry_run: true,
                ..SweepOptions::default()
            })
            .is_err()
    );
}

#[test]
fn store_facade_types_tiers_fetch_refs_maps_and_views() {
    let tmp = TempDir::new("store-facade");

    // 1. Standalone types: ObjectState, Namespace, StoreOptions.
    for (s, st) in [
        ("present", ObjectState::Present),
        ("absent", ObjectState::Absent),
        ("erased", ObjectState::Erased),
    ] {
        assert_eq!(st.as_str(), s);
        assert_eq!(st.to_string(), s);
        assert_eq!(ObjectState::parse(s).unwrap(), st);
        assert_eq!(s.parse::<ObjectState>().unwrap(), st);
    }
    assert!(ObjectState::parse("bogus").is_err());

    assert!(Namespace::new("", NamespaceConfig::default()).is_err());
    assert!(Namespace::new("a/b", NamespaceConfig::default()).is_err());
    assert!(Namespace::new("a\0b", NamespaceConfig::default()).is_err());
    let ns_ok = Namespace::new("vol", NamespaceConfig::default()).unwrap();
    assert_eq!(ns_ok.name(), "vol");
    assert_eq!(ns_ok.config(), &NamespaceConfig::default());
    assert!(!format!("{:?}", StoreOptions::new()).is_empty());

    let d_sha = digest_of(b"hello", Algorithm::Sha256).unwrap();
    let d_b3 = Digest::from_array_unchecked(Algorithm::Blake3, [0x33; 32]);

    // 2. `ReportingTier` & `build_backends` coverage.
    let logs: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let logs_clone = Arc::clone(&logs);
    let sink: ProgressSink = Arc::new(move |msg: &str| {
        logs_clone.lock().unwrap().push(msg.to_owned());
    });
    let fake = Arc::new(FakeTier::default());
    let _ = fake.put("ok/key", b"0123456789", false, None).unwrap();
    fake.inject_fault(
        "down/key",
        InjectedFault::Unreachable {
            message: "net down".to_owned(),
        },
    );
    fake.inject_policy_denied("denied/key", 403);

    let folder_src = Source::Folder(FolderSource::new(
        tmp.path().join("mirror-dir"),
        FillPolicy::Copy,
    ));
    let origin_src = Source::Origin(OriginHint::new(d_sha, "http://127.0.0.1:9/obj").unwrap());
    let extra_list: Vec<Arc<dyn Tier>> = vec![
        Arc::clone(&fake) as Arc<dyn Tier>,
        Arc::new(ManifestErrTier),
    ];

    let unwrapped = crate::store::build_backends(
        &[folder_src.clone(), origin_src.clone()],
        &extra_list,
        DurabilityMode::Os,
        None,
    )
    .unwrap();
    assert_eq!(unwrapped.len(), 3);

    let wrapped = crate::store::build_backends(
        &[folder_src, origin_src],
        &extra_list,
        DurabilityMode::Os,
        Some(&sink),
    )
    .unwrap();
    assert_eq!(wrapped.len(), 3);
    let rb = &wrapped[1];
    let _ = rb.capabilities();
    assert_eq!(rb.get("ok/key", None).unwrap(), b"0123456789");
    assert!(rb.get("missing/key", None).is_err());
    assert!(rb.get("down/key", None).is_err());
    assert!(rb.get("denied/key", None).is_err());
    assert_eq!(rb.get_range("ok/key", 2, 4, None).unwrap(), b"2345");
    assert!(rb.get_range("down/key", 0, 2, None).is_err());
    assert!(rb.get_range("denied/key", 0, 2, None).is_err());
    assert_eq!(
        rb.get_ranges("ok/key", &[(0, 2), (4, 2)], None)
            .unwrap()
            .len(),
        2
    );
    assert!(rb.get_ranges("down/key", &[(0, 2)], None).is_err());
    assert!(rb.get_ranges("denied/key", &[(0, 2)], None).is_err());
    assert_eq!(rb.head("ok/key", None).unwrap().size(), 10);
    assert!(rb.head("down/key", None).is_err());
    assert!(rb.head("denied/key", None).is_err());
    assert!(!rb.list("ok", None).unwrap().is_empty());
    assert!(wrapped[2].list("x", None).is_err());

    let lu_fake = Arc::new(FakeTier::default());
    lu_fake.inject_fault(
        "",
        InjectedFault::Unreachable {
            message: "list unreachable".to_owned(),
        },
    );
    let wrapped_lu =
        crate::store::build_backends(&[], &[lu_fake], DurabilityMode::Os, Some(&sink)).unwrap();
    assert!(wrapped_lu[0].list("", None).is_err());

    let meb = ManifestErrTier;
    assert_eq!(meb.capabilities(), TierCapabilities::default());
    assert!(meb.get(MANIFEST_NAME, None).is_err());
    assert!(meb.get("other", None).is_err());
    assert!(meb.get_range("other", 0, 1, None).is_err());
    assert!(meb.head("other", None).is_err());
    assert!(meb.list("other", None).is_err());
    assert!(!meb.put("other", b"", false, None).unwrap());
    assert!(!meb.cas("other", None, b"", None).unwrap());
    meb.remove("other", None).unwrap();
    assert_eq!(meb.local_path("other").unwrap(), None);
    assert!(rb.put("put/key", b"v", false, None).unwrap());
    assert!(rb.cas("put/key", Some(b"v"), b"v2", None).unwrap());
    rb.remove("put/key", None).unwrap();
    assert!(rb.local_path("ok/key").unwrap().is_none());
    assert!(!logs.lock().unwrap().is_empty());

    // 3. `Store::open` error paths (missing manifest, corrupt manifest, unknown algorithm).
    assert!(Store::open(tmp.path().join("no-such-store"), &StoreOptions::default()).is_err());
    let bad_manifest_dir = tmp.path().join("bad-manifest");
    fs::create_dir_all(&bad_manifest_dir).unwrap();
    fs::write(bad_manifest_dir.join(MANIFEST_NAME), b"\xff").unwrap();
    assert!(matches!(
        Store::open(&bad_manifest_dir, &StoreOptions::default()),
        Err(StoreError::Manifest { .. })
    ));

    let unk_alg_dir = tmp.path().join("unk-alg");
    fs::create_dir_all(&unk_alg_dir).unwrap();
    let mut unk_cbor = Vec::new();
    let mut w = Writer::new(&mut unk_cbor);
    w.write_map(3, |m| {
        m.write_u64("layout", 1)?;
        m.write_bytes("store_id", &[0x11; 16])?;
        m.write_str("algorithm", "md5")
    })
    .unwrap();
    let _ = w.finish().unwrap();
    fs::write(unk_alg_dir.join(MANIFEST_NAME), unk_cbor).unwrap();
    assert_eq!(
        Store::open(&unk_alg_dir, &StoreOptions::default())
            .unwrap_err()
            .code(),
        "unknown_algorithm"
    );

    // 4. Mirrors (`Reference` & `Copy`), `Store::create` / `Store::open`, getters, `ObjectReader`, `Map`, `Refs`.
    let ns_vol = Namespace::new(
        "vol",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::Conflict,
            HistoryMode::Full,
            None,
            DurabilityMode::Os,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();

    let ref_mirror = make_store_with_policy(
        tmp.path().join("ref-mirror"),
        StoragePolicy::new(
            16,
            4096,
            DEFAULT_MIN_SAVINGS_PCT,
            DEFAULT_ZSTD_LEVEL,
            NamespaceConfig::default(),
            None,
        )
        .unwrap(),
    );
    let ref_good_d = put_one(&ref_mirror, b"reference-loose-payload-good");
    let ref_bad_d = put_one(&ref_mirror, b"reference-loose-payload-corrupt");
    let ref_bad_p = ref_mirror.path(ref_bad_d).unwrap();
    make_writable(&ref_bad_p);
    fs::write(&ref_bad_p, b"tampered-bytes").unwrap();

    let copy_mirror = make_store(tmp.path().join("copy-mirror"));
    let copy_hit_d = put_one(&copy_mirror, &vec![b'C'; 70_000]);

    let store_opts = StoreOptions {
        namespaces: vec![ns_vol],
        sources: vec![
            Source::Folder(FolderSource::new(ref_mirror.root(), FillPolicy::Reference)),
            Source::Folder(FolderSource::new(copy_mirror.root(), FillPolicy::Copy)),
        ],
        extra_tiers: vec![Arc::clone(&fake) as Arc<dyn Tier>],
        offline: true,
        progress: Some(Arc::clone(&sink)),
        policy: StoragePolicy::new(
            64,
            4096,
            DEFAULT_MIN_SAVINGS_PCT,
            DEFAULT_ZSTD_LEVEL,
            NamespaceConfig::default(),
            None,
        )
        .unwrap(),
        profile: Some(Profile::Portable),
        durability: None,
        ..StoreOptions::default()
    };
    assert!(!format!("{store_opts:?}").is_empty());

    let store_path = tmp.path().join("main-store");
    let store_first = Store::create(&store_path, Algorithm::Sha256, &store_opts).unwrap();
    assert!(!format!("{store_first:?}").is_empty());
    assert_eq!(store_first.root(), store_path.as_path());
    assert_eq!(store_first.manifest().algorithm(), Algorithm::Sha256);
    assert_eq!(store_first.algorithm(), Algorithm::Sha256);
    assert_eq!(store_first.policy().pack_threshold(), 64);
    assert!(store_first.namespaces().contains_key("vol"));
    assert_eq!(store_first.sources().len(), 2);
    assert!(store_first.offline());
    let _ = store_first.ref_engine();

    // Algorithm mismatch refusals on `Store`.
    assert!(store_first.get(d_b3).is_err());
    assert!(store_first.missing_objects(&[d_b3], &[]).is_err());
    assert!(store_first.missing_objects(&[d_sha], &[d_b3]).is_err());
    assert!(
        store_first
            .export_pack(&[d_b3], &[], &ExportOptions::new())
            .is_err()
    );
    assert!(
        store_first
            .export_pack(&[d_sha], &[d_b3], &ExportOptions::new())
            .is_err()
    );
    drop(store_first);

    let store = Store::open(&store_path, &store_opts).unwrap();
    let s1 = put_one(&store, b"packed-small-1");
    let s2 = put_one(&store, b"packed-small-2");
    let loose_big = put_one(&store, &vec![b'L'; 256]);

    assert_eq!(store.get(s1).unwrap(), b"packed-small-1");
    let reader = store.open_object(s1).unwrap();
    assert_eq!(reader.len(), 14);
    let mut slice_buf = [0u8; 5];
    assert_eq!(reader.read_at(7, &mut slice_buf).unwrap(), 5);
    assert_eq!(&slice_buf, b"small");

    assert!(!store.objects().unwrap().is_empty());
    let _ = unlink_retry(store.root().join("index").join("midx")).unwrap();
    store.engine().clear_caches();
    assert!(!store.objects().unwrap().is_empty());

    // Reference folder `path` & `fetch`, Copy folder `fetch`, `Erased`, `Absent`.
    assert_eq!(
        store.path(ref_good_d).unwrap(),
        ref_mirror.path(ref_good_d).unwrap()
    );
    assert_eq!(
        store.fetch(ref_good_d, None).unwrap(),
        ref_mirror.path(ref_good_d).unwrap()
    );
    assert!(store.path(ref_bad_d).is_err());
    assert!(store.fetch(copy_hit_d, None).unwrap().is_file());
    assert_eq!(store.fetch(s1, None).unwrap(), store.path(s1).unwrap());

    let absent_d = digest_of(b"never-stored", Algorithm::Sha256).unwrap();
    assert_eq!(store.state(absent_d).unwrap(), ObjectState::Absent);
    assert!(matches!(
        store.fetch(absent_d, None),
        Err(StoreError::MissingObject { .. })
    ));

    let denied_d = digest_of(b"denied-obj", Algorithm::Sha256).unwrap();
    let denied_key = store.engine().loose_key(denied_d.as_bytes());
    fake.inject_policy_denied(&denied_key, 403);
    assert!(matches!(
        store.fetch(denied_d, None),
        Err(StoreError::PolicyDenied { .. })
    ));

    let integ_d = digest_of(b"integrity-obj", Algorithm::Sha256).unwrap();
    let integ_key = store.engine().loose_key(integ_d.as_bytes());
    let _ = fake
        .put(&integ_key, b"wrong-bytes-for-digest", false, None)
        .unwrap();
    assert!(matches!(
        store.fetch(integ_d, None),
        Err(StoreError::Integrity { .. })
    ));

    let err_store = Store::create(
        tmp.path().join("err-store"),
        Algorithm::Sha256,
        &StoreOptions {
            extra_tiers: vec![Arc::new(ManifestErrTier)],
            durability: Some(DurabilityMode::Os),
            ..StoreOptions::default()
        },
    )
    .unwrap();
    assert!(matches!(
        err_store.fetch(absent_d, None),
        Err(StoreError::Manifest { .. })
    ));

    // `erase`, `evict` (`LooseOnly` and `All`), `write_listing`, `scrub`.
    let subj = Subject::new(SubjectKind::Person, "bob").unwrap();
    let erase_me = put_one(&store, b"to-be-erased");
    let tomb = store.erase(erase_me, &subj, "gdpr").unwrap();
    assert_eq!(tomb.reason(), "gdpr");
    assert_eq!(store.state(erase_me).unwrap(), ObjectState::Erased);
    assert!(matches!(
        store.path(erase_me),
        Err(StoreError::ErasedObject { .. })
    ));
    assert!(matches!(
        store.fetch(erase_me, None),
        Err(StoreError::ErasedObject { .. })
    ));

    // Irrecoverable `s1` refuses `EvictScope::All` (`Ok(false)`), while remote-backed `s2` and
    // `loose_big` evict cleanly!
    assert!(!store.evict(s1, EvictScope::All).unwrap());
    let _ = fake
        .put(
            &store.engine().loose_key(s2.as_bytes()),
            b"packed-small-2",
            false,
            None,
        )
        .unwrap();
    let _ = fake
        .put(
            &store.engine().loose_key(loose_big.as_bytes()),
            &vec![b'L'; 256],
            false,
            None,
        )
        .unwrap();
    let extracted_s2 = store.path(s2).unwrap();
    assert!(extracted_s2.is_file());
    assert!(store.evict(s2, EvictScope::All).unwrap());
    assert!(!extracted_s2.exists());
    assert_eq!(store.state(s2).unwrap(), ObjectState::Absent);
    assert!(!store.evict(absent_d, EvictScope::All).unwrap());
    assert!(store.evict(loose_big, EvictScope::LooseOnly).unwrap());
    assert!(!store.evict(absent_d, EvictScope::LooseOnly).unwrap());

    let listing_path = store.write_listing("listing.cbor", true).unwrap();
    assert!(listing_path.is_file());

    let clean_scrub = store.scrub().unwrap();
    assert!(clean_scrub.corrupt.is_empty());
    let loose_victim = put_one(&store, &[b'V'; 200]);
    let victim_path = store.path(loose_victim).unwrap();
    make_writable(&victim_path);
    fs::write(&victim_path, vec![b'X'; 200]).unwrap();
    let bad_scrub = store.scrub().unwrap();
    assert_eq!(bad_scrub.corrupt, vec![loose_victim]);
    remove_sealed_all(&victim_path).unwrap();
    assert_eq!(store.scrub().unwrap().corrupt, vec![loose_victim]);
    let _ = store.engine().rebuild_index().unwrap();

    // 5. `Map`, `WriteBatch` ref operations, DAG (`merge_base`, `first_parent_may_touch`), `diff_trees`, `merge_trees`, `merge_versions`.
    let map_root = {
        let mut batch = store.batch().unwrap();
        let r1 = batch
            .build_map(MapKind::Generic, vec![(b"a".to_vec(), Value::Int(1))])
            .unwrap();
        let r2 = batch
            .edit_map(
                Some(r1),
                MapKind::Generic,
                &[MapMutation::set(b"b".to_vec(), Value::Int(2))],
            )
            .unwrap();
        batch.commit().unwrap();
        r2
    };
    let map_handle = store.map(map_root).unwrap();
    assert_eq!(map_handle.map_kind(), MapKind::Generic);
    assert_eq!(map_handle.get(b"b").unwrap(), Some(Value::Int(2)));
    assert_eq!(map_handle.range(None, None).unwrap().len(), 2);

    assert!(store.ref_entry("vol", "missing").unwrap().is_none());
    let head_v1 = {
        let mut batch = store.batch().unwrap();
        batch
            .set_ref(
                "k1",
                s1,
                BTreeMap::from([("env".to_owned(), Value::Text("prod".to_owned()))]),
                RefExpect::Absent,
            )
            .unwrap();
        batch
            .commit_refs("vol", &RefCommitOptions::default())
            .unwrap()
    };
    assert_eq!(store.head_version("vol").unwrap(), Some(head_v1));
    assert_eq!(
        store
            .ref_entry("vol", "k1")
            .unwrap()
            .unwrap()
            .target()
            .unwrap(),
        s1
    );
    assert_eq!(store.refs("vol", Some("k")).unwrap().len(), 1);
    assert_eq!(store.namespace_history("vol", Some(5)).unwrap().len(), 1);

    let t_a = put_one(
        &store,
        &Tree::new(vec![TreeEntry::blob("a.txt", 14, *s1.as_bytes()).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let t_b = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("a.txt", 14, *s1.as_bytes()).unwrap(),
            TreeEntry::blob("b.txt", 14, *s1.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let v_base = put_one(
        &store,
        &Version::new(
            *t_a.as_bytes(),
            Vec::new(),
            BTreeMap::new(),
            None,
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );
    let v_child = put_one(
        &store,
        &Version::new(
            *t_b.as_bytes(),
            vec![*v_base.as_bytes()],
            BTreeMap::new(),
            None,
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );
    assert_eq!(store.merge_base(v_base, v_child).unwrap(), vec![v_base]);
    assert!(store.first_parent_may_touch(v_child, "b.txt").unwrap());
    assert!(
        !store
            .first_parent_may_touch(v_child, "unmodified/dir")
            .unwrap()
    );
    assert_eq!(
        store
            .diff_trees(Some(t_a), Some(t_b), &DiffOptions::default())
            .unwrap()
            .len(),
        1
    );
    assert!(
        store
            .merge_trees(
                Some(t_a),
                t_a,
                t_b,
                &MergeOptions::new().with_text_merge(true)
            )
            .unwrap()
            .conflicts
            .is_empty()
    );
    assert!(
        store
            .merge_versions(v_base, v_child, &MergeOptions::new().with_text_merge(true))
            .unwrap()
            .conflicts
            .is_empty()
    );
    assert_eq!(store.prefetch(t_a, None).unwrap(), 1);

    // 6. `Store::view`, `Store::open_view` (by path, missing record fallback, by ID, `ViewMismatch`, `ViewMissing`), `Store::views`, `View::remove`, `Store::remove`.
    assert!(store.views().unwrap().is_empty());
    let checkout = tmp.path().join("checkout");
    let (v_first, _) = store.view(t_a, &checkout, &ViewOptions::new()).unwrap();
    let first_id = v_first.id().to_owned();
    remove_sealed_all(&checkout).unwrap();
    let (v_second, _) = store.view(t_a, &checkout, &ViewOptions::new()).unwrap();
    let second_id = v_second.id().to_owned();
    assert_ne!(first_id, second_id);
    // The first view may have been moved, so its record stays until it is forgotten.
    assert_eq!(store.views().unwrap().len(), 2);
    assert!(store.forget_view(&first_id).unwrap());
    assert!(!store.forget_view(&first_id).unwrap());
    assert_eq!(store.views().unwrap().len(), 1);

    let vdir = store.root().join("index").join("views");
    fs::write(vdir.join(".dot.cbor"), b"\xff").unwrap();
    assert_eq!(store.views().unwrap().len(), 1);

    // Open by checkout path, by view ID, and by checkout path when `.cbor` record is absent on disk!
    assert_eq!(store.open_view(&checkout).unwrap().id(), second_id);
    assert_eq!(store.open_view(&second_id).unwrap().id(), second_id);

    // Delete `.strongroom-view` temporarily so `open_view(&checkout)` falls through to `self.views()` scan!
    let saved_marker = fs::read(checkout.join(VIEW_MARKER_NAME)).unwrap();
    unlink_retry(checkout.join(VIEW_MARKER_NAME)).unwrap();
    assert_eq!(store.open_view(&checkout).unwrap().id(), second_id);
    fs::write(checkout.join(VIEW_MARKER_NAME), saved_marker).unwrap();

    // Delete `index/views/<id>.cbor` so `open_view(&checkout)` synthesizes `ViewRecord` from `.strongroom-view`!
    let saved_rec = fs::read(vdir.join(format!("{second_id}.cbor"))).unwrap();
    unlink_retry(vdir.join(format!("{second_id}.cbor"))).unwrap();
    let reopened = store.open_view(&checkout).unwrap();
    assert_eq!(reopened.id(), second_id);
    assert_eq!(
        reopened.path(),
        fs::canonicalize(&checkout).unwrap().as_path()
    );
    assert_eq!(reopened.tree(), t_a);
    assert!(reopened.writable());
    assert!(reopened.paths().is_empty());
    assert_eq!(reopened.record().id(), second_id);
    fs::write(vdir.join(format!("{second_id}.cbor")), saved_rec).unwrap();

    // `ViewMismatch` when opening checkout from a different store + `ViewMissing` on unknown ID/path.
    let other_store = make_store(tmp.path().join("other-store"));
    assert_eq!(
        other_store.open_view(&checkout).unwrap_err().code(),
        "view_mismatch"
    );
    assert_eq!(
        store.open_view("no-such-view-id").unwrap_err().code(),
        "view_missing"
    );

    reopened.remove().unwrap();
    assert!(!checkout.exists());

    // `check_required_annotations` + `Store::remove` (both present and already-unlinked root).
    let mut req_claims = BTreeMap::new();
    req_claims.insert("spdx".to_owned(), Value::Text("MIT".to_owned()));
    let ann_ok = Annotation::new(
        *t_a.as_bytes(),
        vec![AnnotationRule::new("", req_claims).unwrap()],
    )
    .unwrap();
    store
        .check_required_annotations(t_a, &ann_ok, &["spdx".to_owned()])
        .unwrap();

    store.remove().unwrap();
    assert!(!store_path.exists());

    let pre_removed_path = tmp.path().join("pre-removed");
    let pre_removed = make_store(&pre_removed_path);
    remove_sealed_all(&pre_removed_path).unwrap();
    pre_removed.remove().unwrap();

    // 7. HTTP source & `OriginHint` fetch coverage.
    #[cfg(feature = "http")]
    {
        let http_logs: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let hl_clone = Arc::clone(&http_logs);
        let http_sink: ProgressSink = Arc::new(move |m: &str| {
            hl_clone.lock().unwrap().push(m.to_owned());
        });

        let (url_404, h_404) = spawn_one_shot_http_server(vec![
            b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_vec(),
        ]);
        let http_src = Source::Http(HttpSource::new(&url_404).unwrap());
        let _ = crate::store::build_backends(
            std::slice::from_ref(&http_src),
            &[],
            DurabilityMode::Os,
            None,
        )
        .unwrap();
        let http_wrapped =
            crate::store::build_backends(&[http_src], &[], DurabilityMode::Os, Some(&http_sink))
                .unwrap();
        assert!(http_wrapped[0].get("objects/sha256/aa/bb", None).is_err());
        h_404.join().unwrap();
        assert!(
            http_logs
                .lock()
                .unwrap()
                .iter()
                .any(|l| l.contains("HTTP 404"))
        );

        // `OriginHint`: 1st hint 503 Unreachable (logged), 2nd hint recovers from tier `Integrity` with 200 OK!
        let payload = b"fetched-from-origin-url";
        let target_dig = digest_of(payload, Algorithm::Sha256).unwrap();
        let (bad_url, h_bad) = spawn_one_shot_http_server(vec![
            b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                .to_vec(),
        ]);
        let mut ok_resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            payload.len()
        )
        .into_bytes();
        ok_resp.extend_from_slice(payload);
        let (good_url, h_good) = spawn_one_shot_http_server(vec![ok_resp]);

        let corrupt_tier = Arc::new(FakeTier::default());
        let loose_k = other_store.engine().loose_key(target_dig.as_bytes());
        let _ = corrupt_tier
            .put(&loose_k, b"corrupt-tier-bytes", false, None)
            .unwrap();

        let other_dig = digest_of(b"other", Algorithm::Sha256).unwrap();
        let net_store = Store::create(
            tmp.path().join("net-store"),
            Algorithm::Sha256,
            &StoreOptions {
                sources: vec![
                    Source::Origin(OriginHint::new(other_dig, &good_url).unwrap()),
                    Source::Origin(OriginHint::new(target_dig, &good_url).unwrap()),
                ],
                extra_tiers: vec![corrupt_tier],
                offline: false,
                progress: Some(Arc::clone(&http_sink)),
                durability: Some(DurabilityMode::Os),
                ..StoreOptions::default()
            },
        )
        .unwrap();
        let explicit_bad = OriginHint::new(target_dig, &bad_url).unwrap();
        let fetched_p = net_store.fetch(target_dig, Some(&explicit_bad)).unwrap();
        assert_eq!(fs::read(fetched_p).unwrap(), payload);
        h_bad.join().unwrap();
        h_good.join().unwrap();

        // `PolicyDenied` 403 from `OriginHint` + dead port `Unreachable` with `progress = None` + `Integrity` without matching origin.
        let (deny_url, h_deny) = spawn_one_shot_http_server(vec![
            b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_vec(),
        ]);
        let deny_dig = digest_of(b"denied-origin", Algorithm::Sha256).unwrap();
        let explicit_deny = OriginHint::new(deny_dig, &deny_url).unwrap();
        assert!(matches!(
            net_store.fetch(deny_dig, Some(&explicit_deny)),
            Err(StoreError::PolicyDenied { .. })
        ));
        h_deny.join().unwrap();

        let closed_listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let closed_port = closed_listener.local_addr().unwrap().port();
        drop(closed_listener);
        let dead_hint =
            OriginHint::new(other_dig, format!("http://127.0.0.1:{closed_port}/dead")).unwrap();
        let mismatch_hint =
            OriginHint::new(deny_dig, format!("http://127.0.0.1:{closed_port}/other")).unwrap();
        let integ_fake = Arc::new(FakeTier::default());
        integ_fake.inject_fault(
            other_store.engine().loose_key(other_dig.as_bytes()),
            InjectedFault::Integrity {
                message: "bad".to_owned(),
            },
        );
        integ_fake.inject_fault(
            other_store.engine().loose_key(deny_dig.as_bytes()),
            InjectedFault::Integrity {
                message: "bad".to_owned(),
            },
        );
        let noprog_store = Store::create(
            tmp.path().join("fetch-noprog"),
            Algorithm::Sha256,
            &StoreOptions {
                sources: vec![Source::Origin(dead_hint)],
                extra_tiers: vec![integ_fake],
                progress: None,
                ..StoreOptions::default()
            },
        )
        .unwrap();
        assert_eq!(
            noprog_store
                .fetch(other_dig, Some(&mismatch_hint))
                .unwrap_err()
                .code(),
            "digest_mismatch"
        );
        assert_eq!(
            noprog_store.fetch(deny_dig, None).unwrap_err().code(),
            "digest_mismatch"
        );
    }

    #[cfg(not(feature = "http"))]
    {
        let no_http_logs: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let nh_clone = Arc::clone(&no_http_logs);
        let nh_sink: ProgressSink = Arc::new(move |m: &str| {
            nh_clone.lock().unwrap().push(m.to_owned());
        });
        let http_src = Source::Http(HttpSource::new("http://127.0.0.1:9").unwrap());
        assert!(crate::store::build_backends(&[http_src], &[], DurabilityMode::Os, None).is_err());
        let nh_store = Store::create(
            tmp.path().join("no-http-store"),
            Algorithm::Sha256,
            &StoreOptions {
                offline: false,
                progress: Some(nh_sink),
                durability: Some(DurabilityMode::Os),
                ..StoreOptions::default()
            },
        )
        .unwrap();
        let hint = OriginHint::new(d_sha, "http://127.0.0.1:9/x").unwrap();
        assert!(matches!(
            nh_store.fetch(d_sha, Some(&hint)),
            Err(StoreError::Unreachable { .. })
        ));
        assert!(!no_http_logs.lock().unwrap().is_empty());
    }
}

#[test]
fn views_lockstep_cursor_filters_quarantine_aliases_conflicts_and_sparse() {
    let tmp = TempDir::new("views");

    // 1. Direct helper & option tests: `map_io`, `path_to_utf8`, `normalize_lexical`, `fnmatch_case`,
    // `ViewOptions`, `StatusOptions`, `CollectOptions`, `GlobWalkFilter`.
    assert_eq!(
        path_to_utf8(Path::new("rel/target"), Path::new("lnk")).unwrap(),
        "rel/target"
    );
    assert_eq!(normalize_lexical(Path::new("./a/../b")), PathBuf::from("b"));
    #[cfg(unix)]
    {
        use std::ffi::OsStr;
        use std::os::unix::ffi::OsStrExt;
        let bad_os = OsStr::from_bytes(b"bad\xfftarget");
        assert_eq!(
            path_to_utf8(Path::new(bad_os), Path::new("lnk"))
                .unwrap_err()
                .code(),
            "invalid_utf8"
        );
    }

    assert!(fnmatch_case("abc", "a?c"));
    assert!(!fnmatch_case("ac", "a?c"));
    assert!(fnmatch_case("hello.rs", "*.rs***"));
    assert!(!fnmatch_case("hello.py", "hello.rs"));
    assert!(fnmatch_case("b", "[a-c]"));
    assert!(!fnmatch_case("z", "[a-c]"));
    assert!(fnmatch_case("z", "[!a-c]"));
    assert!(!fnmatch_case("b", "[^a-c]"));
    assert!(fnmatch_case("xxa", "*[a]"));
    assert!(!fnmatch_case("xxb", "*[a]"));
    assert!(fnmatch_case("]", "[]a]"));
    assert!(fnmatch_case("-", "[a-]"));
    assert!(fnmatch_case("a[", "a["));
    assert!(fnmatch_case("a[bc", "a[bc"));

    assert!(!ViewOptions::read_only().writable);
    let mut gwf = GlobWalkFilter::new(["*.log", "node_modules"])
        .with_quarantine_glob(".env*", "secret file")
        .with_max_blob_bytes(100, "too large");
    assert_eq!(
        gwf.classify("build/app.log", "app.log", DiskEntryKind::File, 10),
        FilterDecision::Ignore
    );
    assert_eq!(
        gwf.classify(".env.local", ".env.local", DiskEntryKind::File, 10),
        FilterDecision::Quarantine {
            reason: "secret file".to_owned(),
        }
    );
    assert_eq!(
        gwf.classify("core.dump", "core.dump", DiskEntryKind::File, 101),
        FilterDecision::Quarantine {
            reason: "too large".to_owned(),
        }
    );
    assert_eq!(
        gwf.classify("big_dir", "big_dir", DiskEntryKind::Directory, 999),
        FilterDecision::Include
    );
    assert!(!format!("{:?}", StatusOptions::with_filter(&mut gwf)).is_empty());
    assert!(!format!("{:?}", CollectOptions::with_filter(&mut gwf)).is_empty());
    assert_eq!(
        select_loose_clone_mode(true, false),
        livery_os::CloneMode::Writable
    );
    assert_eq!(
        select_loose_clone_mode(false, true),
        livery_os::CloneMode::ReadOnlyExecutable
    );
    assert_eq!(
        select_loose_clone_mode(false, false),
        livery_os::CloneMode::ReadOnly
    );

    // 2. Rich `Store` + `View` covering symlinks (valid, `./../`, dangling, chain, loop, escape),
    // `WINDOWS_MAX_PATH` `over_limit`, parked entries, portable `%XX` escaping, parallel workers,
    // and worker failure propagation.
    let low_policy = StoragePolicy::new(
        128,
        4096,
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        NamespaceConfig::default(),
        None,
    )
    .unwrap();
    let store = make_store_with_policy(tmp.path().join("store"), low_policy);

    let small_b = put_one_raw(&store, b"packed-hello");
    let loose_exec = put_one_raw(&store, &vec![b'E'; 300]);
    let sub_tree = put_one_raw(
        &store,
        &Tree::new(vec![
            TreeEntry::symlink("back_link", "./../con.txt").unwrap(),
            TreeEntry::symlink("dangling_link", "nonexistent/leaf.txt").unwrap(),
            TreeEntry::blob("file:2.txt", 12, small_b).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let long_seg = "a".repeat(140);
    let deep_leaf_tree = put_one_raw(
        &store,
        &Tree::new(vec![TreeEntry::blob(&long_seg, 12, small_b).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let deep_mid_tree = put_one_raw(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, &long_seg, 0, deep_leaf_tree).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let rich_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("CON", 12, small_b).unwrap(),
            TreeEntry::symlink("chain1", "chain2").unwrap(),
            TreeEntry::symlink("chain2", "con.txt").unwrap(),
            TreeEntry::blob("con.txt", 12, small_b).unwrap(),
            TreeEntry::device(EntryKind::BlockDev, "dev0", 8, 1).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "dir:1", 0, sub_tree).unwrap(),
            TreeEntry::executable("exec.sh", 300, loose_exec).unwrap(),
            TreeEntry::marker(EntryKind::Fifo, "fifo0").unwrap(),
            TreeEntry::sized(EntryKind::Tree, "long", 0, deep_mid_tree).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let v_rich_path = tmp.path().join("v-rich");
    let (mut v_rich, stats_rich) = store
        .view(
            rich_tree,
            &v_rich_path,
            &ViewOptions {
                writable: true,
                profile: Some(Profile::Portable),
                max_workers: 4,
                id: Some("custom-vid".to_owned()),
                ..ViewOptions::default()
            },
        )
        .unwrap();
    assert_eq!(v_rich.id(), "custom-vid");
    assert!(!stats_rich.escaped.is_empty());
    assert_eq!(stats_rich.parked, 2);
    assert!(!stats_rich.over_limit.is_empty());
    assert_eq!(
        store
            .view(rich_tree, &v_rich_path, &ViewOptions::new())
            .unwrap_err()
            .code(),
        "view_exists"
    );

    // Algorithm mismatch on `View::update`.
    let b3_dig = Digest::from_array_unchecked(Algorithm::Blake3, [0x44; 32]);
    assert_eq!(
        v_rich.update(b3_dig, None, false).unwrap_err().code(),
        "unknown_algorithm"
    );

    // Read-only permissive view. Its tree has `:` in names, which Windows cannot store.
    #[cfg(unix)]
    {
        let v_ro_path = tmp.path().join("v-ro");
        let (v_ro, _) = store
            .view(
                rich_tree,
                &v_ro_path,
                &ViewOptions {
                    writable: false,
                    profile: Some(Profile::Permissive),
                    max_workers: 1,
                    ..ViewOptions::default()
                },
            )
            .unwrap();
        assert!(v_ro.status(&mut StatusOptions::new()).unwrap().is_clean());
    }

    // Parallel worker error propagation.
    let mut missing_entries = vec![TreeEntry::blob("a-missing", 10, [0xA0; 32]).unwrap()];
    for i in 1..25u8 {
        missing_entries.push(TreeEntry::blob(format!("m-{i:03}"), 12, small_b).unwrap());
    }
    let broken_many_tree = put_one(
        &store,
        &Tree::new(missing_entries).unwrap().encode().unwrap(),
    );
    assert!(
        store
            .view(
                broken_many_tree,
                tmp.path().join("v-broken-workers"),
                &ViewOptions {
                    max_workers: 4,
                    ..ViewOptions::default()
                },
            )
            .is_err()
    );
    // Symlink loop & symlink escape refusals.
    let loop_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::symlink("l1", "l2").unwrap(),
            TreeEntry::symlink("l2", "l1").unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let esc_tree = put_one(
        &store,
        &Tree::new(vec![TreeEntry::symlink("esc", "../../outside").unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    assert_eq!(
        store
            .view(loop_tree, tmp.path().join("v-loop"), &ViewOptions::new())
            .unwrap_err()
            .code(),
        "symlink_escape"
    );
    assert_eq!(
        store
            .view(esc_tree, tmp.path().join("v-esc"), &ViewOptions::new())
            .unwrap_err()
            .code(),
        "symlink_escape"
    );

    // 3. `BaseDirCursor::Prolly` (> 265 entries in an `SRP1` `LargeDir`) + unconditional `StatCache`
    // `aliases` carry-forward on both `Flat` and `Prolly` base entries + tracked-over-ignore
    // precedence + ignored tracked directory `tracked_only` descent + `Quarantine`!
    let aliased_map = BTreeMap::from([("tenant_oid".to_owned(), vec![0xAA; 32])]);
    let prolly_base_tree = {
        let mut batch = store.batch().unwrap();
        let mut big_entries = Vec::new();
        for i in 0..270 {
            let mut aliases = BTreeMap::new();
            if i == 0 {
                aliases = aliased_map.clone();
            }
            big_entries.push(
                TreeEntry::new_non_conflict(
                    EntryKind::Blob,
                    format!("item-{i:03}.log"),
                    12,
                    Some(small_b),
                    None,
                    0,
                    0,
                    aliases,
                )
                .unwrap(),
            );
        }
        let (_, prolly_sub) = {
            let mut bs = BatchBlockStore::new(&mut batch);
            write_directory(&mut bs, big_entries, 0x07).unwrap()
        };
        let flat_root = Tree::new(vec![
            TreeEntry::new_non_conflict(
                EntryKind::Blob,
                "a-flat.log".to_owned(),
                12,
                Some(small_b),
                None,
                0,
                0,
                aliased_map.clone(),
            )
            .unwrap(),
            TreeEntry::blob("a:colon.txt", 12, small_b).unwrap(),
            TreeEntry::sized(EntryKind::LargeDir, "ignored_tracked_dir", 0, prolly_sub).unwrap(),
            TreeEntry::sized(EntryKind::LargeDir, "removed_prolly_dir", 0, prolly_sub).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap();
        let d = batch.put(&flat_root).unwrap();
        batch.commit().unwrap();
        d
    };

    let v_prolly_path = tmp.path().join("v-prolly");
    let (v_prolly, _) = store
        .view(
            prolly_base_tree,
            &v_prolly_path,
            &ViewOptions {
                writable: true,
                profile: Some(Profile::Portable),
                max_workers: 1,
                ..ViewOptions::default()
            },
        )
        .unwrap();
    // Bump `synced_at_ns = u64::MAX` so `StatCache` hits deterministically on same-nanosecond filesystems!
    let stat_dir = store.root().join("index").join("stat");
    for entry in fs::read_dir(&stat_dir).unwrap().flatten() {
        let raw = fs::read(entry.path()).unwrap();
        let mut sc = StatCache::decode_lossy(&raw).unwrap();
        sc.synced_at_ns = u64::MAX;
        fs::write(entry.path(), sc.encode()).unwrap();
    }

    // Add an untracked ignored directory, an untracked sibling inside `ignored_tracked_dir`,
    // a quarantined `.env` file, and remove `removed_prolly_dir` to exercise `record_removed_base_subtree` over `Prolly`!
    fs::create_dir_all(v_prolly_path.join("node_modules").join("pkg")).unwrap();
    fs::write(
        v_prolly_path
            .join("node_modules")
            .join("pkg")
            .join("index.js"),
        b"ignored",
    )
    .unwrap();
    fs::write(
        v_prolly_path
            .join("ignored_tracked_dir")
            .join("untracked_inside.txt"),
        b"ignored-in-tracked-only",
    )
    .unwrap();
    fs::write(v_prolly_path.join(".env"), b"SECRET=1").unwrap();
    remove_sealed_all(v_prolly_path.join("removed_prolly_dir")).unwrap();

    let mut filter = GlobWalkFilter::new(["*.log", "node_modules", "ignored_tracked_dir"])
        .with_quarantine_glob(".env*", "secret");
    let st_prolly = v_prolly
        .status(&mut StatusOptions::with_filter(&mut filter))
        .unwrap();
    // Tracked `a-flat.log` and `ignored_tracked_dir/item-000.log` win over `*.log` and `ignored_tracked_dir` ignore rules!
    assert!(st_prolly.added.is_empty());
    assert!(st_prolly.modified.is_empty());
    assert_eq!(st_prolly.removed.len(), 270);
    assert_eq!(
        st_prolly.quarantined,
        vec![QuarantinedPath {
            path: ".env".to_owned(),
            reason: "secret".to_owned(),
        }]
    );

    let collected_prolly = {
        let mut batch = store.batch().unwrap();
        let res = batch
            .collect(
                &v_prolly_path,
                &mut CollectOptions::with_filter(&mut filter),
            )
            .unwrap();
        batch.commit().unwrap();
        res
    };
    assert_eq!(collected_prolly.quarantined.len(), 1);
    let adapter = ReadOnlyBlockStore::new(store.engine());
    let root_entries = iter_directory(&adapter, collected_prolly.digest.as_bytes()).unwrap();
    let flat_entry = root_entries
        .iter()
        .find(|e| e.name() == "a-flat.log")
        .unwrap();
    assert_eq!(flat_entry.aliases(), &aliased_map);
    let prolly_sub_d = root_entries
        .iter()
        .find(|e| e.name() == "ignored_tracked_dir")
        .unwrap()
        .digest()
        .unwrap();
    let sub_entries = iter_directory(&adapter, prolly_sub_d).unwrap();
    assert_eq!(sub_entries.len(), 270);
    assert_eq!(sub_entries[0].aliases(), &aliased_map);

    // 4. `SRR1` Recipe materialisation (`> 64 KiB` for multi-chunk `bytes_match_recipe`), staged
    // `View::update` recipe write, and short-slice `StoreError::Integrity`.
    let rec_chunk = put_one_raw(&store, &vec![b'K'; 50_000]);
    let sub_rec = Recipe::new(
        4,
        vec![RecipeSegment::literal(b"SPAN".to_vec()).unwrap()],
        None,
    )
    .unwrap();
    let sub_rec_d = put_one_raw(&store, &sub_rec.encode());
    let big_rec = Recipe::new(
        20_000 + 4 + 50_000 + 100 + 4,
        vec![
            RecipeSegment::hole(20_000).unwrap(),
            RecipeSegment::literal(b"HEAD".to_vec()).unwrap(),
            RecipeSegment::chunk(rec_chunk, 50_000).unwrap(),
            RecipeSegment::slice(rec_chunk, 10, 100).unwrap(),
            RecipeSegment::span(sub_rec_d, 4).unwrap(),
        ],
        None,
    )
    .unwrap();
    let big_rec_d = put_one_raw(&store, &big_rec.encode());
    let rec_tree1 = put_one(
        &store,
        &Tree::new(vec![TreeEntry::blob("only.txt", 12, small_b).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let rec_tree2 = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::chunked_blob("assembled.bin", big_rec.total_size(), big_rec_d).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let v_rec_direct_path = tmp.path().join("v-rec-direct");
    let (mut v_rec_direct, _) = store
        .view(rec_tree2, &v_rec_direct_path, &ViewOptions::new())
        .unwrap();
    let _ = fs::remove_dir_all(store.root().join("index").join("stat"));
    assert!(
        v_rec_direct
            .status(&mut StatusOptions::new())
            .unwrap()
            .is_clean()
    );
    let mut assembled_bytes = fs::read(v_rec_direct_path.join("assembled.bin")).unwrap();
    assembled_bytes[20_001] ^= 0xFF;
    fs::write(v_rec_direct_path.join("assembled.bin"), assembled_bytes).unwrap();
    assert_eq!(
        v_rec_direct
            .status(&mut StatusOptions::new())
            .unwrap()
            .modified,
        vec!["assembled.bin".to_owned()]
    );
    // `DirtyView` refusal when `force = false`, then succeeds when `force = true` and updates back to `rec_tree2` (`direct_in_stage = false`).
    assert_eq!(
        v_rec_direct
            .update(rec_tree1, None, false)
            .unwrap_err()
            .code(),
        "dirty_view"
    );
    v_rec_direct.update(rec_tree1, None, true).unwrap();
    v_rec_direct.update(rec_tree2, None, false).unwrap();
    assert!(v_rec_direct_path.join("assembled.bin").is_file());

    let short_rec = Recipe::new(
        100,
        vec![RecipeSegment::slice(small_b, 8, 100).unwrap()],
        None,
    )
    .unwrap();
    let short_rec_d = put_one_raw(&store, &short_rec.encode());
    let short_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::chunked_blob("bad.bin", 100, short_rec_d).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    assert!(matches!(
        store.view(
            short_tree,
            tmp.path().join("v-short-slice"),
            &ViewOptions {
                max_workers: 1,
                ..ViewOptions::default()
            }
        ),
        Err(StoreError::Integrity { .. })
    ));

    // 5. StatCache edge cases (`ino = 0`, `ino` mismatch, `ctime_ns` mismatch, corrupt file) + file<->dir mutations.
    // Re-populate `v_rich`'s stat cache first (`collect` writes `index/stat/<sha256(v_rich)>.cbor` with >= 4 real tracked files!):
    {
        let mut sb = store.batch().unwrap();
        let _ = sb
            .collect(&v_rich_path, &mut CollectOptions::new())
            .unwrap();
        sb.abort();
    }
    for entry in fs::read_dir(store.root().join("index").join("stat"))
        .unwrap()
        .flatten()
    {
        let raw = fs::read(entry.path()).unwrap();
        let mut sc = StatCache::decode_lossy(&raw).unwrap();
        for (idx, val) in sc.entries.values_mut().enumerate() {
            if idx == 0 {
                val.ino = 0;
            } else if idx == 1 {
                val.ino = val.ino.wrapping_add(9999);
            } else if idx == 2 {
                val.ctime_ns = 0;
            }
        }
        sc.synced_at_ns = u64::MAX;
        fs::write(entry.path(), sc.encode()).unwrap();
    }
    assert!(v_rich.status(&mut StatusOptions::new()).unwrap().is_clean());
    for entry in fs::read_dir(store.root().join("index").join("stat"))
        .unwrap()
        .flatten()
    {
        fs::write(entry.path(), b"\xff").unwrap();
    }
    assert!(v_rich.status(&mut StatusOptions::new()).unwrap().is_clean());

    // Mutate `v_rich`: replace `%63on.txt` (`con.txt`) with dir, replace `dir%3A1` dir with regular file,
    // retarget `chain2`, remove `%43ON`, chmod `exec.sh` -x!
    remove_sealed_all(v_rich_path.join("%63on.txt")).unwrap();
    fs::create_dir_all(v_rich_path.join("%63on.txt").join("child")).unwrap();
    fs::write(v_rich_path.join("%63on.txt").join("child").join("x"), b"1").unwrap();
    remove_sealed_all(v_rich_path.join("dir%3A1")).unwrap();
    fs::write(v_rich_path.join("dir%3A1"), b"dir-replaced-by-file").unwrap();
    unlink_retry(v_rich_path.join("chain2")).unwrap();
    fs::write(v_rich_path.join("chain2"), b"now-a-file").unwrap();
    unlink_retry(v_rich_path.join("%43ON")).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(
            v_rich_path.join("exec.sh"),
            fs::Permissions::from_mode(0o644),
        )
        .unwrap();
    }
    let st_mut = v_rich.status(&mut StatusOptions::new()).unwrap();
    assert!(st_mut.removed.contains(&"CON".to_owned()));
    assert!(st_mut.removed.contains(&"dir:1/file:2.txt".to_owned()));
    assert!(st_mut.added.contains(&"dir:1".to_owned()));
    assert!(st_mut.modified.contains(&"con.txt".to_owned()));
    assert!(st_mut.modified.contains(&"chain2".to_owned()));
    let _ = {
        let mut batch = store.batch().unwrap();
        let res = batch
            .collect(&v_rich_path, &mut CollectOptions::new())
            .unwrap();
        batch.commit().unwrap();
        res
    };

    // 6. All conflict flavours (Case A 2-side & 3-side text, Case B blob & symlink modify/delete,
    // Case C binary/kind + sidecars), `View::materialize_conflict_sides`, `View::resolve_conflict`,
    // read-only conflict resolution, and `collect` conflict round-trip / auto-clear!
    let txt_base = put_one_raw(&store, b"base line");
    let txt_s1 = put_one_raw(&store, b"side one");
    let txt_s2 = put_one_raw(&store, b"side two");
    let txt_s3 = put_one_raw(&store, b"side three\n");
    let bin_nul_a = put_one_raw(&store, b"bin\0a");
    let bin_nul_b = put_one_raw(&store, b"bin\0b");

    let mut add3 = vec![
        ConflictTerm::sized(EntryKind::Blob, 8, txt_s1).unwrap(),
        ConflictTerm::sized(EntryKind::Blob, 8, txt_s2).unwrap(),
        ConflictTerm::sized(EntryKind::Blob, 11, txt_s3).unwrap(),
    ];
    add3.sort_by_key(ConflictTerm::canonical_key);
    let rem_base = vec![ConflictTerm::sized(EntryKind::Blob, 9, txt_base).unwrap()];

    let mut bin_adds = vec![
        ConflictTerm::sized(EntryKind::Blob, 5, bin_nul_a).unwrap(),
        ConflictTerm::sized(EntryKind::Blob, 5, bin_nul_b).unwrap(),
    ];
    bin_adds.sort_by_key(ConflictTerm::canonical_key);

    let mut txt_adds2 = vec![
        ConflictTerm::sized(EntryKind::Blob, 8, txt_s1).unwrap(),
        ConflictTerm::sized(EntryKind::Blob, 8, txt_s2).unwrap(),
    ];
    txt_adds2.sort_by_key(ConflictTerm::canonical_key);
    let rem_bin = vec![ConflictTerm::sized(EntryKind::Blob, 5, bin_nul_a).unwrap()];

    let nested_in_conf = put_one_raw(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("CON", 8, txt_s1).unwrap(),
            TreeEntry::symlink("in_lnk", "CON").unwrap(),
            TreeEntry::sized(EntryKind::Tree, "sub", 0, *rec_tree1.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let mut tree_vs_link = vec![
        ConflictTerm::sized(EntryKind::Tree, 0, nested_in_conf).unwrap(),
        ConflictTerm::symlink("octo.txt").unwrap(),
    ];
    tree_vs_link.sort_by_key(ConflictTerm::canonical_key);
    let rem_link = vec![ConflictTerm::symlink("no_base.txt").unwrap()];
    let deep_conf_sub = put_one_raw(
        &store,
        &Tree::new(vec![
            TreeEntry::conflict("deep.dat", rem_link.clone(), tree_vs_link.clone()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let conf_suite_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::conflict("bin_adds.dat", rem_base.clone(), bin_adds).unwrap(),
            TreeEntry::conflict("bin_rem.dat", rem_bin, txt_adds2.clone()).unwrap(),
            TreeEntry::conflict(
                "mod_del_blob.txt",
                rem_base.clone(),
                vec![ConflictTerm::sized(EntryKind::Blob, 8, txt_s1).unwrap()],
            )
            .unwrap(),
            TreeEntry::conflict(
                "mod_del_lnk",
                rem_base.clone(),
                vec![ConflictTerm::symlink("octo.txt").unwrap()],
            )
            .unwrap(),
            TreeEntry::conflict("no_base.txt", Vec::new(), txt_adds2.clone()).unwrap(),
            TreeEntry::conflict("octo.txt", rem_base.clone(), add3).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "sub_del", 0, deep_conf_sub).unwrap(),
            TreeEntry::conflict("tree_or_lnk", rem_link.clone(), tree_vs_link.clone()).unwrap(),
            TreeEntry::conflict("tree_perm", rem_link, tree_vs_link.clone()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let v_conf_path = tmp.path().join("v-conf");
    let (mut v_conf, _) = store
        .view(
            conf_suite_tree,
            &v_conf_path,
            &ViewOptions {
                materialize_sides: true,
                id: Some("conf-vid".to_owned()),
                ..ViewOptions::default()
            },
        )
        .unwrap();
    assert!(v_conf_path.join("bin_adds.dat.conflict-1").is_file());
    assert!(v_conf_path.join("bin_adds.dat.conflict-2").is_file());
    v_conf.materialize_conflict_sides("no_base.txt").unwrap();

    // Unresolved conflicts block `collect` when `allow_conflicts = false`, and round-trip when `true`.
    {
        let mut batch = store.batch().unwrap();
        assert_eq!(
            batch
                .collect(&v_conf_path, &mut CollectOptions::new())
                .unwrap_err()
                .code(),
            "unresolved_conflict"
        );
    }
    let collected_conf = {
        let mut batch = store.batch().unwrap();
        let mut ignore_sides = GlobWalkFilter::new(["*.conflict-*"]);
        let res = batch
            .collect(
                &v_conf_path,
                &mut CollectOptions {
                    filter: Some(&mut ignore_sides),
                    allow_conflicts: true,
                    ..CollectOptions::default()
                },
            )
            .unwrap();
        batch.commit().unwrap();
        res
    };
    assert!(
        iter_directory(&adapter, collected_conf.digest.as_bytes())
            .unwrap()
            .iter()
            .any(|e| e.name() == "bin_adds.dat" && e.kind() == EntryKind::Conflict)
    );

    fs::write(
        v_conf_path.join("octo.txt"),
        b"edited\n<<<<<<< side 1\na\n=======\nb\n>>>>>>> side 2\n",
    )
    .unwrap();
    fs::create_dir_all(v_conf_path.join("bin_rem.dat")).unwrap();
    unlink_retry(v_conf_path.join("mod_del_blob.txt")).unwrap();
    unlink_retry(v_conf_path.join("mod_del_lnk")).unwrap();
    create_symlink(
        &v_conf_path,
        "no_base.txt",
        &v_conf_path.join("mod_del_lnk"),
    )
    .unwrap();

    let st_conf = v_conf.status(&mut StatusOptions::new()).unwrap();
    assert!(st_conf.conflicts.contains(&"octo.txt".to_owned()));
    assert!(st_conf.removed.contains(&"mod_del_blob.txt".to_owned()));
    assert!(st_conf.modified.contains(&"mod_del_lnk".to_owned()));

    assert_eq!(
        v_conf
            .resolve_conflict("not-a-conflict", ConflictChoice::Working)
            .unwrap_err()
            .code(),
        "invalid_path"
    );
    assert_eq!(
        v_conf
            .resolve_conflict("no_base.txt", ConflictChoice::Base)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        v_conf
            .resolve_conflict("no_base.txt", ConflictChoice::Side(99))
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    v_conf
        .resolve_conflict("tree_or_lnk", ConflictChoice::Side(1))
        .unwrap();
    let _ = resolve_conflict_at(
        store.engine(),
        &v_conf_path,
        &read_view_marker(store.engine(), &v_conf_path).unwrap(),
        "tree_perm",
        ConflictChoice::Side(1),
        false,
    )
    .unwrap();
    v_conf
        .resolve_conflict("sub_del/deep.dat", ConflictChoice::Side(0))
        .unwrap();
    v_conf
        .resolve_conflict("octo.txt", ConflictChoice::Base)
        .unwrap();
    v_conf
        .resolve_conflict("bin_adds.dat", ConflictChoice::Delete)
        .unwrap();
    v_conf
        .resolve_conflict("no_base.txt", ConflictChoice::Working)
        .unwrap();

    // Read-only view conflict resolution + read-only `collect` auto-clearing resolved conflict!
    let ro_conf_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::conflict(
                "c_lnk",
                vec![ConflictTerm::symlink("c_txt").unwrap()],
                tree_vs_link,
            )
            .unwrap(),
            TreeEntry::conflict("c_txt", rem_base, txt_adds2.clone()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let v_ro_conf_path = tmp.path().join("v-ro-conf");
    let (mut v_ro_conf, _) = store
        .view(
            ro_conf_tree,
            &v_ro_conf_path,
            &ViewOptions {
                writable: false,
                profile: Some(Profile::Permissive),
                max_workers: 1,
                ..ViewOptions::default()
            },
        )
        .unwrap();
    v_ro_conf
        .resolve_conflict("c_lnk", ConflictChoice::Base)
        .unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&v_ro_conf_path, fs::Permissions::from_mode(0o755)).unwrap();
    }
    make_writable(&v_ro_conf_path.join("c_txt"));
    fs::write(v_ro_conf_path.join("c_txt"), b"resolved cleanly\n").unwrap();
    seal_readonly(v_ro_conf_path.join("c_txt")).unwrap();
    seal_readonly(&v_ro_conf_path).unwrap();
    {
        let mut batch = store.batch().unwrap();
        let _ = batch
            .collect(
                &v_ro_conf_path,
                &mut CollectOptions {
                    profile: Some(Profile::Permissive),
                    use_stat_cache: false,
                    ..CollectOptions::default()
                },
            )
            .unwrap();
        batch.commit().unwrap();
    }
    assert!(
        read_view_marker(store.engine(), &v_ro_conf_path)
            .unwrap()
            .conflicts()
            .is_empty()
    );

    // 7. Read-only `View::update` changing sparse paths + symlink/conflict/parked deltas,
    // `collect` edge cases (`invalid_path`, `chunk_threshold = 0`, `UnescapeMode`, duplicate logical
    // names, `names`, `executable`, FastCDC chunking, Unix socket skip, sparse splicing),
    // `prefetch` diamond & sparse subtrees, and `check_required_annotations`.
    let upd_t1 = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "a", 0, *rec_tree1.as_bytes()).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "b", 0, *rec_tree1.as_bytes()).unwrap(),
            TreeEntry::blob("keep.txt", 12, small_b).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let upd_t2 = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "b", 0, *rec_tree1.as_bytes()).unwrap(),
            TreeEntry::conflict("new_conf.txt", Vec::new(), txt_adds2.clone()).unwrap(),
            TreeEntry::marker(EntryKind::Whiteout, "new_parked").unwrap(),
            TreeEntry::symlink("new_sym", "b/only.txt").unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let v_upd_ro_path = tmp.path().join("v-upd-ro");
    let (mut v_upd_ro, _) = store
        .view(
            upd_t1,
            &v_upd_ro_path,
            &ViewOptions {
                writable: false,
                paths: Some(vec!["a".to_owned()]),
                max_workers: 1,
                ..ViewOptions::default()
            },
        )
        .unwrap();
    v_upd_ro
        .update(
            upd_t2,
            Some(&[
                "b".to_owned(),
                "new_conf.txt".to_owned(),
                "new_parked".to_owned(),
                "new_sym".to_owned(),
            ]),
            false,
        )
        .unwrap();
    assert!(!v_upd_ro_path.join("a").exists());
    assert!(v_upd_ro_path.join("new_conf.txt").is_file());

    {
        let mut batch = store.batch().unwrap();
        assert_eq!(
            batch
                .collect(tmp.path().join("missing-dir"), &mut CollectOptions::new())
                .unwrap_err()
                .code(),
            "invalid_path"
        );
        assert_eq!(
            batch
                .collect(
                    &v_upd_ro_path,
                    &mut CollectOptions {
                        chunk_threshold: Some(0),
                        ..CollectOptions::default()
                    }
                )
                .unwrap_err()
                .code(),
            "invalid_policy"
        );
    }

    let plain_collect = tmp.path().join("plain-collect");
    fs::create_dir_all(plain_collect.join("sub")).unwrap();
    fs::write(plain_collect.join("run.sh"), vec![b'X'; 20_000]).unwrap();
    fs::write(plain_collect.join("skip.txt"), b"ignored").unwrap();
    create_symlink(
        &plain_collect,
        "run.sh",
        &plain_collect.join("sub").join("lnk"),
    )
    .unwrap();
    #[cfg(unix)]
    let _sock_guard = std::os::unix::net::UnixListener::bind(plain_collect.join("sock")).ok();

    let c_filtered = {
        let mut batch = store.batch().unwrap();
        let res = batch
            .collect(
                &plain_collect,
                &mut CollectOptions {
                    names: Some(vec![
                        "run.sh".to_owned(),
                        "sub".to_owned(),
                        "sock".to_owned(),
                    ]),
                    executable: vec!["./run.sh".to_owned()],
                    use_stat_cache: false,
                    unescape: UnescapeMode::Never,
                    chunk_threshold: Some(4096),
                    ..CollectOptions::default()
                },
            )
            .unwrap();
        batch.commit().unwrap();
        res
    };
    let c_items = iter_directory(&adapter, c_filtered.digest.as_bytes()).unwrap();
    assert!(
        c_items
            .iter()
            .any(|e| e.name() == "run.sh" && e.kind() == EntryKind::ChunkedExecutable)
    );
    assert!(!c_items.iter().any(|e| e.name() == "skip.txt"));

    // Duplicate logical name (`"a"` and `"%61"`) under `UnescapeMode::Always`.
    let dup_dir = tmp.path().join("dup-collect");
    fs::create_dir_all(&dup_dir).unwrap();
    fs::write(dup_dir.join("a"), b"1").unwrap();
    fs::write(dup_dir.join("%61"), b"2").unwrap();
    {
        let mut batch = store.batch().unwrap();
        assert_eq!(
            batch
                .collect(
                    &dup_dir,
                    &mut CollectOptions {
                        unescape: UnescapeMode::Always,
                        ..CollectOptions::default()
                    }
                )
                .unwrap_err()
                .code(),
            "duplicate_entry"
        );
    }

    // Sparse view splicing (`collect`): out-of-scope siblings preserved, deleted sparse target,
    // deleted sparse ancestor with/without remaining base siblings, sparse ancestor replaced by file,
    // unresolved conflict in sparse view!
    let sp_leaf = put_one_raw(
        &store,
        &Tree::new(vec![TreeEntry::blob("item.txt", 12, small_b).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let sp_keep_dir = put_one_raw(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("outside_sub.txt", 12, small_b).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "target", 0, sp_leaf).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let sp_only_dir = put_one_raw(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "target", 0, sp_leaf).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let sp_root = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::conflict("c_sp.txt", Vec::new(), txt_adds2).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "docs", 0, sp_leaf).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "empty_anc", 0, sp_only_dir).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "file_anc", 0, sp_only_dir).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "keep_anc", 0, sp_keep_dir).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let v_sparse_path = tmp.path().join("v-sparse");
    let (v_sparse, _) = store
        .view(
            sp_root,
            &v_sparse_path,
            &ViewOptions {
                paths: Some(vec![
                    "c_sp.txt".to_owned(),
                    "empty_anc/target".to_owned(),
                    "file_anc/target".to_owned(),
                    "keep_anc/target".to_owned(),
                    "brand_new_anc/deep/target".to_owned(),
                ]),
                max_workers: 1,
                ..ViewOptions::default()
            },
        )
        .unwrap();
    let _ = v_sparse.status(&mut StatusOptions::new()).unwrap();
    remove_sealed_all(v_sparse_path.join("file_anc")).unwrap();
    fs::write(v_sparse_path.join("file_anc"), b"replaced-dir-with-file").unwrap();
    remove_sealed_all(v_sparse_path.join("empty_anc")).unwrap();
    remove_sealed_all(v_sparse_path.join("keep_anc")).unwrap();
    fs::write(v_sparse_path.join("extra_root.txt"), b"extra").unwrap();
    fs::write(v_sparse_path.join("ignore.tmp"), b"tmp").unwrap();

    let spliced = {
        let mut batch = store.batch().unwrap();
        let mut f = GlobWalkFilter::new(["*.tmp"]);
        let res = batch
            .collect(
                &v_sparse_path,
                &mut CollectOptions {
                    filter: Some(&mut f),
                    allow_conflicts: true,
                    ..CollectOptions::default()
                },
            )
            .unwrap();
        batch.commit().unwrap();
        res
    };
    let spliced_entries = iter_directory(&adapter, spliced.digest.as_bytes()).unwrap();
    assert!(spliced_entries.iter().any(|e| e.name() == "docs"));
    assert!(spliced_entries.iter().any(|e| e.name() == "keep_anc"));
    assert!(
        spliced_entries
            .iter()
            .any(|e| e.name() == "file_anc" && e.kind() == EntryKind::Blob)
    );
    assert!(!spliced_entries.iter().any(|e| e.name() == "empty_anc"));
    assert!(spliced_entries.iter().any(|e| e.name() == "extra_root.txt"));
    assert!(
        spliced_entries
            .iter()
            .any(|e| e.name() == "c_sp.txt" && e.kind() == EntryKind::Conflict)
    );

    // `read_view_marker` & `remove_view_dir` refusals, `prefetch` diamond + sparse, `check_required_annotations`.
    let other_st = make_store(tmp.path().join("other-st"));
    assert_eq!(
        read_view_marker(other_st.engine(), &v_sparse_path)
            .unwrap_err()
            .code(),
        "view_mismatch"
    );
    assert_eq!(
        read_view_marker(store.engine(), &plain_collect)
            .unwrap_err()
            .code(),
        "view_missing"
    );
    assert_eq!(
        remove_view_dir(&plain_collect, "any").unwrap_err().code(),
        "view_missing"
    );
    assert_eq!(
        remove_view_dir(&v_rich_path, "wrong-id")
            .unwrap_err()
            .code(),
        "view_mismatch"
    );
    v_rich.remove().unwrap();
    assert!(!v_rich_path.exists());

    let pf_inner = put_one_raw(
        &store,
        &Tree::new(vec![TreeEntry::blob("f.txt", 12, small_b).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let pf_shared_target = put_one_raw(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("b.txt", 12, small_b).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "i1", 0, pf_inner).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "i2", 0, pf_inner).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let pf_anc = put_one_raw(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "t", 0, pf_shared_target).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let pf_root = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "a1", 0, pf_anc).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "a2", 0, pf_anc).unwrap(),
            TreeEntry::blob("root.txt", 12, small_b).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "unused", 0, sp_leaf).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    assert_eq!(store.prefetch(pf_root, None).unwrap(), 5);
    assert_eq!(
        store
            .prefetch(pf_root, Some(&["a1/t".to_owned(), "a2/t".to_owned()]))
            .unwrap(),
        4
    );

    let mut c_map = BTreeMap::new();
    c_map.insert("author".to_owned(), Value::Text("me".to_owned()));
    let wrong_target_ann = Annotation::new(
        [0x77; 32],
        vec![AnnotationRule::new("", c_map.clone()).unwrap()],
    )
    .unwrap();
    assert_eq!(
        store
            .check_required_annotations(pf_root, &wrong_target_ann, &["author".to_owned()])
            .unwrap_err()
            .code(),
        "invalid_digest"
    );
    let right_ann = Annotation::new(
        *pf_root.as_bytes(),
        vec![AnnotationRule::new("", c_map).unwrap()],
    )
    .unwrap();
    store
        .check_required_annotations(pf_root, &right_ann, &[])
        .unwrap();
    store
        .check_required_annotations(pf_root, &right_ann, &["author".to_owned()])
        .unwrap();
    assert_eq!(
        store
            .check_required_annotations(pf_root, &right_ann, &["missing_claim".to_owned()])
            .unwrap_err()
            .code(),
        "missing_annotation"
    );
}

#[test]
fn compact_duplicate_packs_view_rescue_and_sweep_unindexed_roots() {
    let tmp = TempDir::new("rem-d");
    let store = Store::create(
        tmp.path().join("store"),
        Algorithm::Sha256,
        &StoreOptions {
            namespaces: vec![Namespace::new("heads", NamespaceConfig::default()).unwrap()],
            durability: Some(DurabilityMode::Os),
            ..StoreOptions::default()
        },
    )
    .unwrap();

    // 1. `ViewStats::record_rung` all 3 rungs + dangling symlink in `index/views/` (`store::list_views` & `sweep`)
    // and `index/writers/` (`sweep`).
    let mut vs = ViewStats::default();
    vs.record_rung(livery_os::MadeRung::Clone);
    vs.record_rung(livery_os::MadeRung::Hardlink);
    vs.record_rung(livery_os::MadeRung::Copy);
    assert_eq!((vs.cloned, vs.hardlinked, vs.copied), (1, 1, 1));

    #[cfg(unix)]
    {
        let views_dir = store.root().join("index").join("views");
        fs::create_dir_all(&views_dir).unwrap();
        std::os::unix::fs::symlink(
            tmp.path().join("no-such-view-rec"),
            views_dir.join("dangling.cbor"),
        )
        .unwrap();
        assert!(store.views().unwrap().is_empty());

        let writers_dir = store.root().join("index").join("writers");
        fs::create_dir_all(&writers_dir).unwrap();
        std::os::unix::fs::symlink(
            tmp.path().join("no-such-lease"),
            writers_dir.join("dangling.cbor"),
        )
        .unwrap();
    }

    // 2. `compact.rs`: duplicate digest across two packs (`243`) + live-view rescue alongside unreferenced omitted entry (`511`).
    let d_keep = put_one(&store, b"keep-in-view");
    let d_drop = put_one(&store, b"drop-in-compact");
    let (p_dup, i_dup, d_dup) = build_pack_and_idx(
        &[
            PackInputEntry::plain(*d_keep.as_bytes(), b"keep-in-view".to_vec(), 0).unwrap(),
            PackInputEntry::plain(*d_drop.as_bytes(), b"drop-in-compact".to_vec(), 0).unwrap(),
        ],
        Algorithm::Sha256,
    )
    .unwrap();
    let dup_stem = digest::hex_encode(&d_dup);
    fs::write(
        store.engine().pack_dir().join(format!("{dup_stem}.pack")),
        p_dup,
    )
    .unwrap();
    fs::write(
        store.engine().pack_dir().join(format!("{dup_stem}.idx")),
        i_dup,
    )
    .unwrap();
    store.engine().rebuild_index().unwrap();
    let _ = store.compact(&CompactOptions::default()).unwrap();

    // Put `d_keep` in a view, add `d_drop2` into the same pack, and compact with `live_digests = Some(empty)`:
    let d_drop2 = put_one(&store, b"drop-second-entry");
    let _ = store.compact(&CompactOptions::default()).unwrap();
    let t_keep = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("keep.txt", 12, *d_keep.as_bytes()).unwrap(),
            TreeEntry::symlink("lnk", "keep.txt").unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let (v_keep, _) = store
        .view(t_keep, tmp.path().join("v-keep"), &ViewOptions::new())
        .unwrap();
    let co_empty = CompactOptions {
        live_digests: Some(BTreeSet::new()),
        ..Default::default()
    };
    let _ = store.compact(&co_empty).unwrap();
    assert_eq!(store.get(d_keep).unwrap(), b"keep-in-view");
    let _ = d_drop2;

    // 3. `sweep.rs`: `scan_refs_and_views(..., None, ...)`, `Version` with parent + attachment + receipt,
    // `Recipe` referencing unindexed chunk (`midx.ordinal == None` in `live_set`), missing loose file in `midx`,
    // writer `.roots` with duplicate/absent digest, and `sweep` with `index/dag` present (`dry_run: true` & `false`).
    let _ = scan_refs_and_views(
        store.engine(),
        None,
        &mut BTreeSet::new(),
        &mut BTreeSet::new(),
        false,
    )
    .unwrap();

    // `check_required_annotations` on `t_keep` (which contains a `Symlink` -> `!is_blob_kind` arm!).
    let ann_keep = Annotation::new(
        *t_keep.as_bytes(),
        vec![
            AnnotationRule::new(
                "",
                BTreeMap::from([("owner".to_owned(), Value::Text("team".to_owned()))]),
            )
            .unwrap(),
        ],
    )
    .unwrap();
    store
        .check_required_annotations(t_keep, &ann_keep, &["owner".to_owned()])
        .unwrap();

    let mut sb = store.batch().unwrap();
    let att_d = sb.put(b"att-bytes").unwrap();
    let rcpt_d = sb.put(b"rcpt-bytes").unwrap();
    let rec_unindexed =
        Recipe::new(4, vec![RecipeSegment::chunk([0xEE; 32], 4).unwrap()], None).unwrap();
    let rec_un_d = sb.put_recipe(&rec_unindexed).unwrap();
    let t_rec_un = sb
        .put_tree(
            &Tree::new(vec![
                TreeEntry::chunked_blob("r.bin", 4, *rec_un_d.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    sb.set_ref("p", t_rec_un, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let _h_s0 = sb.commit_refs("heads", &RefCommitOptions::new()).unwrap();

    let mut sb2 = store.batch().unwrap();
    // A recorded object that is not stored refuses the commit.
    sb2.record_root_raw([0xFE; 32]).unwrap();
    sb2.set_ref("p2", t_keep, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    assert_eq!(
        sb2.commit_refs("heads", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "object_missing"
    );
    let mut sb2 = store.batch().unwrap();
    sb2.set_ref("p2", t_keep, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut s_ropts = RefCommitOptions::new();
    s_ropts.attachments.insert("a".to_owned(), att_d);
    s_ropts.receipt = Some(rcpt_d);
    let _h_s1 = sb2.commit_refs("heads", &s_ropts).unwrap();

    // Create a loose blob, then unlink its file while leaving it in `index/midx`:
    let big_orphan = put_one(&store, &vec![b'O'; 100_000]);
    let big_orphan_path = store.engine().loose_path(big_orphan.as_bytes());
    remove_sealed_all(&big_orphan_path).unwrap();

    // Hold a live `WriteBatch` with an absent `.roots` digest during `sweep`:
    let live_batch = store.batch().unwrap();
    fs::write(
        store
            .root()
            .join("index")
            .join("writers")
            .join(format!("{}.roots", "dummy")),
        [0xFD; 32],
    )
    .unwrap();
    // Also record an absent root on `live_batch`:
    let mut live_batch = live_batch;
    live_batch.record_root_raw([0xFC; 32]).unwrap();

    let mut sw_opts = SweepOptions::new();
    sw_opts.grace_ns = -1_000_000_000_000;
    sw_opts.dry_run = true;
    let _ = store.sweep(&sw_opts).unwrap();
    sw_opts.dry_run = false;
    let _ = store.sweep(&sw_opts).unwrap();
    live_batch.abort();

    // Delete checkout directory before `View::remove()` to cover `674` false arm:
    remove_sealed_all(v_keep.path()).unwrap();
    v_keep.remove().unwrap();
}

#[test]
fn bundle_frontier_prolly_transitions_and_view_conflict_resolution_matrix() {
    let tmp = TempDir::new("rem-bundle-views");
    let store = Store::create(
        tmp.path().join("store"),
        Algorithm::Sha256,
        &StoreOptions {
            namespaces: vec![Namespace::new("heads", NamespaceConfig::default()).unwrap()],
            durability: Some(DurabilityMode::Os),
            ..StoreOptions::default()
        },
    )
    .unwrap();

    // 4. `bundle.rs` frontier transitions: Flat -> 1-leaf Prolly -> multi-leaf Prolly -> back to 1-leaf Prolly,
    // duplicate-chunk `SRR1` closure, nested subdir diff, `EntryKind::Version` + `EntryKind::Conflict` (dir & blob terms).
    let mut bb = store.batch().unwrap();
    let c_dup = bb.put(b"chunk-dup").unwrap();
    let rec_dup = Recipe::new(
        18,
        vec![
            RecipeSegment::chunk(*c_dup.as_bytes(), 9).unwrap(),
            RecipeSegment::chunk(*c_dup.as_bytes(), 9).unwrap(),
        ],
        None,
    )
    .unwrap();
    let rec_dup_d = bb.put_recipe(&rec_dup).unwrap();
    let sub_d1 = bb
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("s.txt", 9, *c_dup.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let sub_d2 = bb
        .put_tree(
            &Tree::new(vec![
                TreeEntry::chunked_blob("s.txt", 18, *rec_dup_d.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let sub_ver = bb
        .put_version(
            &Version::new(*sub_d1.as_bytes(), vec![], BTreeMap::new(), None, vec![]).unwrap(),
        )
        .unwrap();
    let mut cf_adds = vec![
        ConflictTerm::sized(EntryKind::Tree, 0, *sub_d1.as_bytes()).unwrap(),
        ConflictTerm::sized(EntryKind::Blob, 9, *c_dup.as_bytes()).unwrap(),
    ];
    cf_adds.sort_by_key(ConflictTerm::canonical_key);
    let t_b0 = bb
        .put_tree(
            &Tree::new(vec![
                TreeEntry::sized(EntryKind::Tree, "sub", 0, *sub_d1.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let t_b1 = bb
        .put_tree(
            &Tree::new(vec![
                TreeEntry::conflict("cf", vec![], cf_adds).unwrap(),
                TreeEntry::sized(EntryKind::Tree, "sub", 0, *sub_d2.as_bytes()).unwrap(),
                TreeEntry::sized(EntryKind::Version, "vref", 0, *sub_ver.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();

    // Build a 1-leaf `MapKind::Directory` Prolly node and a multi-leaf `MapKind::Directory` Prolly tree sharing that leaf!
    let mut p_pairs_small = Vec::new();
    let mut p_pairs_big = Vec::new();
    for i in 0..800u32 {
        let te = TreeEntry::blob(format!("f{i:04}"), 9, *c_dup.as_bytes()).unwrap();
        let val = livery_cbor::decode(&te.encode_prolly_value()).unwrap();
        let pair = (format!("f{i:04}").into_bytes(), val);
        if i < 5 {
            p_pairs_small.push(pair.clone());
        }
        p_pairs_big.push(pair);
    }
    let one_leaf_prolly = {
        let leaf = ProllyLeaf::new(MapKind::Directory, p_pairs_small).unwrap();
        bb.put_structured(&leaf.encode().unwrap()).unwrap()
    };
    let multi_leaf_prolly = {
        let mut bs = BatchBlockStore::new(&mut bb);
        let r = prolly_build_from_sorted(&mut bs, MapKind::Directory, p_pairs_big, 0x3F).unwrap();
        Digest::from_array(Algorithm::Sha256, r).unwrap()
    };
    // Also grab the actual first leaf digest of `multi_leaf_prolly`!
    let first_leaf_of_multi = {
        let raw = bb.get_visible(multi_leaf_prolly.as_bytes()).unwrap();
        let mut cur = *multi_leaf_prolly.as_bytes();
        let mut cur_raw = raw;
        while let ProllyNode::Internal(int) = decode_prolly_node(&cur_raw).unwrap() {
            cur = *int.children()[0].child();
            cur_raw = bb.get_visible(&cur).unwrap();
        }
        Digest::from_array(Algorithm::Sha256, cur).unwrap()
    };
    // And a root with TWO subdirs pointing to the same `one_leaf_prolly` (`self.emitted.contains(&node_digest)` true at `399`):
    let dup_prolly_parent = bb
        .put_tree(
            &Tree::new(vec![
                TreeEntry::sized(EntryKind::LargeDir, "d1", 0, *one_leaf_prolly.as_bytes())
                    .unwrap(),
                TreeEntry::sized(EntryKind::LargeDir, "d2", 0, *one_leaf_prolly.as_bytes())
                    .unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();

    let bv0 = bb
        .put_version(
            &Version::new(*t_b0.as_bytes(), vec![], BTreeMap::new(), None, vec![]).unwrap(),
        )
        .unwrap();
    let bv1 = bb
        .put_version(
            &Version::new(
                *t_b1.as_bytes(),
                vec![*bv0.as_bytes()],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    let bv2 = bb
        .put_version(
            &Version::new(
                *multi_leaf_prolly.as_bytes(),
                vec![*bv1.as_bytes()],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    let bv3 = bb
        .put_version(
            &Version::new(
                *first_leaf_of_multi.as_bytes(),
                vec![*bv2.as_bytes()],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    let bv4 = bb
        .put_version(
            &Version::new(
                *multi_leaf_prolly.as_bytes(),
                vec![*bv3.as_bytes()],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    let bv5 = bb
        .put_version(
            &Version::new(
                *dup_prolly_parent.as_bytes(),
                vec![*bv4.as_bytes()],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    bb.commit().unwrap();

    let _ = store.missing_objects(&[bv5], &[bv0]).unwrap();

    // 5. `views.rs` remaining branches:
    // - parallel worker error (`max_workers: 2` with 2 bad recipe entries)
    // - same-size non-recipe blob modification (`bytes_match_recipe` returning `Ok(false)`)
    // - `Prolly` cold-stat-cache `status` (`BaseEntryView::Prolly::size`) & `>= 2`-level `Prolly` directory walk (`1855`)
    // - sparse `View::update` changing `paths` (`else` branch `2686-2703`) + parked entry (`EntryKind::Fifo`)
    // - conflict resolution & status/collect conflict states (read-only view collect clearing conflict, `Side(99)` out-of-range,
    //   `Base` with no base term, directory `ConflictTerm` containing blob + subdir + symlink, symlink/dir replacing conflict on disk,
    //   missing/corrupt `ViewRecord` in `sync_view_record_conflicts`, sparse `collect` with deleted target & ancestor dir)
    // - `prefetch` with sparse `paths` targeting a directory containing nested subdirectories (`3495`).
    let bad_rec = put_one(
        &store,
        &Recipe::new(
            50,
            vec![RecipeSegment::slice(*c_dup.as_bytes(), 5, 50).unwrap()],
            None,
        )
        .unwrap()
        .encode(),
    );
    let par_fail_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::chunked_blob("bad1.bin", 50, *bad_rec.as_bytes()).unwrap(),
            TreeEntry::chunked_blob("bad2.bin", 50, *bad_rec.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    assert!(matches!(
        store.view(
            par_fail_tree,
            tmp.path().join("v-par-fail"),
            &ViewOptions {
                max_workers: 2,
                ..ViewOptions::default()
            }
        ),
        Err(StoreError::Integrity { .. })
    ));

    // Multi-level (`mask = 0x3`) `MapKind::Directory` Prolly view + cold StatCache `status()` + same-size edit!
    let ml_dir = {
        let mut b = store.batch().unwrap();
        let mut pairs = Vec::new();
        for i in 0..40u32 {
            let te = TreeEntry::blob(format!("m{i:03}.txt"), 9, *c_dup.as_bytes()).unwrap();
            let val = livery_cbor::decode(&te.encode_prolly_value()).unwrap();
            pairs.push((format!("m{i:03}.txt").into_bytes(), val));
        }
        let mut bs = BatchBlockStore::new(&mut b);
        let r = prolly_build_from_sorted(&mut bs, MapKind::Directory, pairs, 0x3).unwrap();
        b.commit().unwrap();
        Digest::from_array(Algorithm::Sha256, r).unwrap()
    };
    let v_ml_path = tmp.path().join("v-ml");
    let (v_ml, _) = store.view(ml_dir, &v_ml_path, &ViewOptions::new()).unwrap();
    let _ = fs::remove_dir_all(store.root().join("index").join("stat"));
    // Same-size 9-byte modification on `m000.txt` triggers `bytes_match_recipe` -> `is_recipe_object` (`Ok(None)`) -> `modified`!
    fs::write(v_ml_path.join("m000.txt"), b"DIFF-9BYT").unwrap();
    let st_ml = v_ml.status(&mut StatusOptions::new()).unwrap();
    assert_eq!(st_ml.modified, vec!["m000.txt"]);

    // `is_recipe_object` on a structured non-recipe (`SRT1`) digest directly:
    let non_rec_blob_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("t_as_blob", 9, *sub_d1.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let v_nrb_path = tmp.path().join("v-nrb");
    let (v_nrb, _) = store
        .view(non_rec_blob_tree, &v_nrb_path, &ViewOptions::new())
        .unwrap();
    let _ = v_nrb;

    // Sparse view: `prefetch` on parent dir with nested subdirs, `update` changing `paths` + `Fifo` parked entry,
    // `status` with deleted tracked dir containing nested subdir + out-of-scope sparse sibling, and `collect` deleting sparse target!
    let nested_leaf = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("leaf.txt", 9, *c_dup.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let nested_mid = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "child_dir", 0, *nested_leaf.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let sp_tree1 = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "anc", 0, *nested_mid.as_bytes()).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "other", 0, *nested_mid.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    assert_eq!(
        store.prefetch(sp_tree1, Some(&["anc".to_owned()])).unwrap(),
        3
    );
    let sp_tree2 = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "anc", 0, *nested_mid.as_bytes()).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "other", 0, *nested_leaf.as_bytes()).unwrap(),
            TreeEntry::new_non_conflict(
                EntryKind::Fifo,
                "pipe".to_owned(),
                0,
                None,
                None,
                0,
                0,
                BTreeMap::new(),
            )
            .unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let v_sp_path = tmp.path().join("v-sparse-upd");
    let (mut v_sp, _) = store
        .view(
            sp_tree1,
            &v_sp_path,
            &ViewOptions {
                paths: Some(vec!["anc/child_dir".to_owned()]),
                ..ViewOptions::default()
            },
        )
        .unwrap();
    // Delete `anc` on disk -> `status` records `anc/child_dir/leaf.txt` removed, `collect` walks `None` disk_dir for `anc`!
    remove_sealed_all(v_sp_path.join("anc")).unwrap();
    assert_eq!(
        v_sp.status(&mut StatusOptions::new()).unwrap().removed,
        vec!["anc/child_dir/leaf.txt"]
    );
    {
        let mut cb = store.batch().unwrap();
        let col = cb.collect(&v_sp_path, &mut CollectOptions::new()).unwrap();
        cb.commit().unwrap();
        // `other` out-of-scope subtree was preserved!
        let entries = iter_directory(
            &ReadOnlyBlockStore::new(store.engine()),
            col.digest.as_bytes(),
        )
        .unwrap();
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].name(), "other");
    }
    // `View::update` changing sparse `paths` (`flatten_expected` branch), then same-`paths` update adding `Fifo` parked entry!
    let _ = v_sp
        .update(
            sp_tree1,
            Some(&["other".to_owned(), "pipe".to_owned()]),
            true,
        )
        .unwrap();
    let upd_stats = v_sp.update(sp_tree2, None, true).unwrap();
    assert_eq!(upd_stats.parked, 1);

    // Tracked ignored directory containing a nested tracked subdirectory (`tracked_only` recursion at `2230` & `3220`)!
    let ig_root = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "ig_parent", 0, *nested_mid.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let v_ig_path = tmp.path().join("v-ig-nested");
    let (v_ig, _) = store
        .view(ig_root, &v_ig_path, &ViewOptions::new())
        .unwrap();
    let mut ig_filter = GlobWalkFilter::new(["ig_parent"]);
    assert!(
        v_ig.status(&mut StatusOptions::with_filter(&mut ig_filter))
            .unwrap()
            .is_clean()
    );
    {
        let mut cb = store.batch().unwrap();
        let col = cb
            .collect(&v_ig_path, &mut CollectOptions::with_filter(&mut ig_filter))
            .unwrap();
        cb.commit().unwrap();
        assert_eq!(col.digest, ig_root);
    }

    // Conflict coverage: directory `ConflictTerm` (with blob + subdir + symlink), symlink conflict term,
    // no-base conflict (`ConflictChoice::Base` error), `ConflictChoice::Side(99)` error, read-only view conflict collect,
    // missing/corrupt `ViewRecord` in `sync_view_record_conflicts`, and deleted/untracked conflicts in `status` & `collect(allow_conflicts: true)`!
    let dir_term_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("f.txt", 9, *c_dup.as_bytes()).unwrap(),
            TreeEntry::symlink("l", "f.txt").unwrap(),
            TreeEntry::sized(EntryKind::Tree, "sub", 0, *nested_leaf.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let mut dir_vs_sym_adds = vec![
        ConflictTerm::sized(EntryKind::Tree, 0, *dir_term_tree.as_bytes()).unwrap(),
        ConflictTerm::symlink("target_in_root.txt").unwrap(),
    ];
    dir_vs_sym_adds.sort_by_key(ConflictTerm::canonical_key);

    let b_txt1 = put_one(&store, b"side-one\n");
    let b_txt2 = put_one(&store, b"side-two\n");
    let mut txt_adds = vec![
        ConflictTerm::sized(EntryKind::Blob, 9, *b_txt1.as_bytes()).unwrap(),
        ConflictTerm::sized(EntryKind::Blob, 9, *b_txt2.as_bytes()).unwrap(),
    ];
    txt_adds.sort_by_key(ConflictTerm::canonical_key);

    let cf_sub = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::conflict("sub_cf.txt", vec![], txt_adds.clone()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let cf_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::conflict("a_dir_sym", vec![], dir_vs_sym_adds).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "c_sub", 0, *cf_sub.as_bytes()).unwrap(),
            TreeEntry::conflict("t_no_base.txt", vec![], txt_adds.clone()).unwrap(),
            TreeEntry::blob("target_in_root.txt", 9, *c_dup.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let v_cf_path = tmp.path().join("v-cf-rem");
    let (mut v_cf, _) = store
        .view(cf_tree, &v_cf_path, &ViewOptions::new())
        .unwrap();
    assert_eq!(
        v_cf.resolve_conflict("t_no_base.txt", ConflictChoice::Side(99))
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        v_cf.resolve_conflict("t_no_base.txt", ConflictChoice::Base)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    // Resolve `a_dir_sym` choosing the `Tree` side, and re-test choosing the `Symlink` side on a second view:
    let tree_side_idx = v_cf.conflicts()["a_dir_sym"]
        .adds()
        .iter()
        .position(|t| t.kind() == EntryKind::Tree)
        .unwrap();
    let sym_side_idx = 1 - tree_side_idx;
    // Corrupt `index/views/<id>.cbor` before `resolve_conflict`? Wait: `View::resolve_conflict` saves a fresh record after `resolve_conflict_at`,
    // whereas `resolve_conflict_at` calls `sync_view_record_conflicts` first! Writing corrupt bytes to `index/views/<id>.cbor` hits `1543`, and unlinking it hits `1537`!
    let rec_p = store
        .root()
        .join("index")
        .join("views")
        .join(format!("{}.cbor", v_cf.id()));
    fs::write(&rec_p, b"\xff").unwrap();
    v_cf.resolve_conflict("a_dir_sym", ConflictChoice::Side(tree_side_idx))
        .unwrap();
    assert!(
        v_cf_path
            .join("a_dir_sym")
            .join("l")
            .symlink_metadata()
            .is_ok()
    );

    // Delete `c_sub` directory (so `c_sub/sub_cf.txt` is missing on disk -> `Ordering::Greater` & `record_removed_base_subtree` conflict branch!)
    // and replace `t_no_base.txt` with a directory (`is_conflict_unresolved` `meta.is_dir()` -> `Ok(false)` -> `modified`!):
    remove_sealed_all(v_cf_path.join("c_sub")).unwrap();
    remove_sealed_all(v_cf_path.join("t_no_base.txt")).unwrap();
    fs::create_dir_all(v_cf_path.join("t_no_base.txt")).unwrap();
    let st_cf = v_cf.status(&mut StatusOptions::new()).unwrap();
    assert!(st_cf.conflicts.contains(&"c_sub/sub_cf.txt".to_owned()));

    // `collect` with `allow_conflicts = true` when `c_sub` is missing on disk!
    {
        let mut cb = store.batch().unwrap();
        let mut copts = CollectOptions::new();
        copts.allow_conflicts = true;
        let _ = cb.collect(&v_cf_path, &mut copts).unwrap();
        cb.abort();
    }

    // Read-only conflicted view: resolve conflict on disk (unseal file, edit clean text), unlink `ViewRecord`, and `collect` (unseals/reseals view marker + hits `1537`)!
    let v_ro_cf_path = tmp.path().join("v-ro-cf");
    let (v_ro_cf, _) = store
        .view(cf_tree, &v_ro_cf_path, &ViewOptions::read_only())
        .unwrap();
    let ro_rec_p = store
        .root()
        .join("index")
        .join("views")
        .join(format!("{}.cbor", v_ro_cf.id()));
    let _ = unlink_retry(&ro_rec_p);
    // Resolve `a_dir_sym` via `resolve_conflict_at` with `Side(sym_side_idx)` while `ro_rec_p` is missing (`1537` + `Side` symlink arm `2870`):
    let _ = resolve_conflict_at(
        store.engine(),
        &v_ro_cf_path,
        &read_view_marker(store.engine(), &v_ro_cf_path).unwrap(),
        "a_dir_sym",
        ConflictChoice::Side(sym_side_idx),
        false,
    )
    .unwrap();
    let _ = resolve_conflict_at(
        store.engine(),
        &v_ro_cf_path,
        &read_view_marker(store.engine(), &v_ro_cf_path).unwrap(),
        "c_sub/sub_cf.txt",
        ConflictChoice::Delete,
        false,
    )
    .unwrap();
    // Edit `t_no_base.txt` in-place to clean text, then `collect` on the read-only view!
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&v_ro_cf_path, fs::Permissions::from_mode(0o755)).unwrap();
    }
    make_writable(&v_ro_cf_path.join("t_no_base.txt"));
    fs::write(v_ro_cf_path.join("t_no_base.txt"), b"clean-resolved\n").unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&v_ro_cf_path, fs::Permissions::from_mode(0o555)).unwrap();
    }
    {
        let mut cb = store.batch().unwrap();
        let _ = cb
            .collect(&v_ro_cf_path, &mut CollectOptions::new())
            .unwrap();
        cb.commit().unwrap();
    }

    // `collect` when `.strongroom-view` points to an absent root digest (`3348`), plus `Ordering::Less` conflict in marker (`2168`, `3160`)!
    let v_ghost = tmp.path().join("v-ghost");
    fs::create_dir_all(&v_ghost).unwrap();
    fs::write(
        v_ghost.join("ghost_cf.txt"),
        b"<<<<<<< side 1\na\n=======\nb\n>>>>>>> side 2\n",
    )
    .unwrap();
    let ghost_vc = ViewConflict::new(vec![], txt_adds, None).unwrap();
    let ghost_marker = ViewMarker::new(
        "ghost123",
        [0x79; 32],
        *store.manifest().store_id(),
        ViewSettings::new(true, Profile::Portable),
        BTreeMap::from([("ghost_cf.txt".to_owned(), ghost_vc)]),
    )
    .unwrap();
    fs::write(v_ghost.join(VIEW_MARKER_NAME), ghost_marker.encode()).unwrap();
    // Wait: `status_at` opens `BaseDirCursor` on `marker.root()`, so give `ghost_marker` an empty valid tree for `status_at`, and `[0x79; 32]` for `collect`!
    let empty_tree_d = put_one(&store, &Tree::new(vec![]).unwrap().encode().unwrap());
    let ghost_marker_empty = ViewMarker::new(
        "ghost123",
        *empty_tree_d.as_bytes(),
        *store.manifest().store_id(),
        ViewSettings::new(true, Profile::Portable),
        BTreeMap::from([(
            "ghost_cf.txt".to_owned(),
            ghost_marker.conflicts()["ghost_cf.txt"].clone(),
        )]),
    )
    .unwrap();
    fs::write(v_ghost.join(VIEW_MARKER_NAME), ghost_marker_empty.encode()).unwrap();
    let st_ghost = status_at(store.engine(), &v_ghost, &ghost_marker_empty, None).unwrap();
    assert_eq!(st_ghost.conflicts, vec!["ghost_cf.txt"]);
    // Now overwrite `ghost_cf.txt` with clean text (hits `Ordering::Less` resolved -> `modified` at `2177`!)
    fs::write(v_ghost.join("ghost_cf.txt"), b"resolved\n").unwrap();
    let st_ghost2 = status_at(store.engine(), &v_ghost, &ghost_marker_empty, None).unwrap();
    assert_eq!(st_ghost2.modified, vec!["ghost_cf.txt"]);
    // Put conflict markers back + absent root `[0x79; 32]` and `collect(allow_conflicts: true)` -> hits `3348` AND `3160-3166`!
    fs::write(
        v_ghost.join("ghost_cf.txt"),
        b"<<<<<<< side 1\na\n=======\nb\n>>>>>>> side 2\n",
    )
    .unwrap();
    fs::write(v_ghost.join(VIEW_MARKER_NAME), ghost_marker.encode()).unwrap();
    {
        let mut cb = store.batch().unwrap();
        let mut copts = CollectOptions::new();
        copts.allow_conflicts = true;
        let _ = cb.collect(&v_ghost, &mut copts).unwrap();
        cb.abort();
    }
    // Delete `ghost_cf.txt` on disk while `[0x79; 32]` root is still absent -> `inject_missing_conflicts` (`3053-3057`)!
    unlink_retry(v_ghost.join("ghost_cf.txt")).unwrap();
    {
        let mut cb = store.batch().unwrap();
        let mut copts = CollectOptions::new();
        copts.allow_conflicts = true;
        let col = cb.collect(&v_ghost, &mut copts).unwrap();
        cb.commit().unwrap();
        let t_inj = Tree::decode(&store.get(col.digest).unwrap(), Profile::Portable).unwrap();
        assert_eq!(t_inj.entries().len(), 1);
        assert_eq!(t_inj.entries()[0].kind(), EntryKind::Conflict);
    }

    // Additional `bundle.rs` & `views.rs` coverage for 100.0% line coverage:
    // A. `bundle.rs`:
    //    - `contains_prolly_block` `root == target_block` (`247`) & `emit_prolly_dir_node` leaf pruning (`416-418`) & duplicate prolly block (`395`)
    //    - `emit_object_closure` diamond `SRR1` recipe (`304, 310`)
    //    - `process_directory_entry` modified blob pairing (`342`) & symlink conflict term (`375`)
    //    - `emit_dir_diff` missing base tree (`447`)
    {
        let b_dir = TempDir::new("bundle-extra");
        let b_store = Store::create(
            b_dir.path().join("bs"),
            Algorithm::Sha256,
            &StoreOptions::default(),
        )
        .unwrap();
        let mut bb = b_store.batch().unwrap();
        // Multi-leaf prolly directory (`mask = 0x03`, 60 entries) and its first leaf block:
        let mut p_entries = Vec::new();
        let d_leaf_blob1 = *bb.put(b"leaf-blob-1").unwrap().as_bytes();
        let d_leaf_blob2 = *bb.put(b"leaf-blob-2-modified").unwrap().as_bytes();
        for i in 0..260u32 {
            p_entries.push(TreeEntry::blob(format!("p_{i:03}.txt"), 11, d_leaf_blob1).unwrap());
        }
        let multi_prolly_d = {
            let mut bs = BatchBlockStore::new(&mut bb);
            let (_, d) = write_directory(&mut bs, p_entries, 0x03).unwrap();
            d
        };
        let mut first_leaf_d = multi_prolly_d;
        while let ProllyNode::Internal(int) =
            decode_prolly_node(&bb.get_visible(&first_leaf_d).unwrap()).unwrap()
        {
            first_leaf_d = *int.children()[0].child();
        }

        // Diamond `SRR1` recipe: `rec_top -> [Span(rec_a), Span(rec_b), Chunk(c_sh)]` where `rec_a -> [c_sh]` and `rec_b -> [c_sh]`:
        let c_sh = *bb.put(b"shared-chunk").unwrap().as_bytes();
        let rec_a = *bb
            .put_recipe(
                &Recipe::new(12, vec![RecipeSegment::chunk(c_sh, 12).unwrap()], None).unwrap(),
            )
            .unwrap()
            .as_bytes();
        let rec_b = *bb
            .put_recipe(
                &Recipe::new(
                    13,
                    vec![
                        RecipeSegment::chunk(c_sh, 12).unwrap(),
                        RecipeSegment::literal(b"!".to_vec()).unwrap(),
                    ],
                    None,
                )
                .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let rec_top = *bb
            .put_recipe(
                &Recipe::new(
                    37,
                    vec![
                        RecipeSegment::span(rec_a, 12).unwrap(),
                        RecipeSegment::span(rec_b, 13).unwrap(),
                        RecipeSegment::chunk(c_sh, 12).unwrap(),
                    ],
                    None,
                )
                .unwrap(),
            )
            .unwrap()
            .as_bytes();

        let t_w1 = *bb
            .put_tree(
                &Tree::new(vec![
                    TreeEntry::blob("f.txt", 11, d_leaf_blob1).unwrap(),
                    TreeEntry::sized(EntryKind::LargeDir, "sub", 0, first_leaf_d).unwrap(),
                    TreeEntry::symlink("sym_to_blob", "f.txt").unwrap(),
                ])
                .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let t_w2 = *bb
            .put_tree(
                &Tree::new(vec![
                    TreeEntry::conflict(
                        "cf_sym",
                        vec![],
                        vec![
                            ConflictTerm::symlink("s1").unwrap(),
                            ConflictTerm::symlink("s2").unwrap(),
                        ],
                    )
                    .unwrap(),
                    TreeEntry::chunked_blob("diamond.bin", 37, rec_top).unwrap(),
                    TreeEntry::blob("f.txt", 20, d_leaf_blob2).unwrap(),
                    TreeEntry::sized(EntryKind::LargeDir, "sub", 0, multi_prolly_d).unwrap(),
                    TreeEntry::blob("sym_to_blob", 11, d_leaf_blob1).unwrap(),
                ])
                .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let other_1leaf_d = {
            let entry_raw = TreeEntry::blob("other.txt", 20, d_leaf_blob2)
                .unwrap()
                .encode_prolly_value();
            let val = livery_cbor::decode(&entry_raw).unwrap();
            let leaf =
                ProllyLeaf::new(MapKind::Directory, vec![(b"other.txt".to_vec(), val)]).unwrap();
            *bb.put_structured(&leaf.encode().unwrap())
                .unwrap()
                .as_bytes()
        };
        let t_w3 = *bb
            .put_tree(
                &Tree::new(vec![
                    TreeEntry::sized(EntryKind::LargeDir, "other_sub", 0, other_1leaf_d).unwrap(),
                    TreeEntry::sized(EntryKind::LargeDir, "sub", 0, first_leaf_d).unwrap(),
                ])
                .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let t_w4 = *bb
            .put_tree(
                &Tree::new(vec![
                    TreeEntry::sized(EntryKind::LargeDir, "sub", 0, other_1leaf_d).unwrap(),
                ])
                .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let t_dup_prolly = *bb
            .put_tree(
                &Tree::new(vec![
                    TreeEntry::sized(EntryKind::LargeDir, "a_first", 0, first_leaf_d).unwrap(),
                    TreeEntry::sized(EntryKind::LargeDir, "b_multi", 0, multi_prolly_d).unwrap(),
                ])
                .unwrap(),
            )
            .unwrap()
            .as_bytes();

        let cw1 = bb
            .put_version(&Version::new(t_w1, vec![], BTreeMap::new(), None, vec![]).unwrap())
            .unwrap();
        let cw2 = bb
            .put_version(
                &Version::new(t_w2, vec![*cw1.as_bytes()], BTreeMap::new(), None, vec![]).unwrap(),
            )
            .unwrap();
        let cw3 = bb
            .put_version(
                &Version::new(t_w3, vec![*cw2.as_bytes()], BTreeMap::new(), None, vec![]).unwrap(),
            )
            .unwrap();
        let cw4 = bb
            .put_version(
                &Version::new(t_w4, vec![*cw2.as_bytes()], BTreeMap::new(), None, vec![]).unwrap(),
            )
            .unwrap();
        let cw_dup = bb
            .put_version(
                &Version::new(t_dup_prolly, vec![], BTreeMap::new(), None, vec![]).unwrap(),
            )
            .unwrap();
        bb.commit().unwrap();

        // `cw1 -> cw2` hits `247`, `304`, `310`, `342`, `375`!
        let miss_12 = b_store.missing_objects(&[cw2], &[cw1]).unwrap();
        assert!(!miss_12.contains(&Digest::from_array(Algorithm::Sha256, first_leaf_d).unwrap()));
        // `cw2 -> cw3` hits `417`, and `cw2 -> cw4` (`other_1leaf_d` absent from `multi_prolly_d`) hits `418`!
        let miss_23 = b_store.missing_objects(&[cw3], &[cw2]).unwrap();
        assert!(!miss_23.contains(&Digest::from_array(Algorithm::Sha256, first_leaf_d).unwrap()));
        let miss_24 = b_store.missing_objects(&[cw4], &[cw2]).unwrap();
        assert!(miss_24.contains(&Digest::from_array(Algorithm::Sha256, other_1leaf_d).unwrap()));
        // `cw_dup` hits `395`!
        let _ = b_store.missing_objects(&[cw_dup], &[]).unwrap();

        // Erase `t_w1` after `index/dag` indexed `cw1 -> cw2` (re-writing `index/dag` as originally indexed),
        // then `missing_objects(&[cw2], &[cw1])` hits `447` (`!engine.has_local(&bd)`):
        let saved_dag = fs::read(b_store.root().join("index").join("dag")).unwrap();
        let _ = b_store
            .erase(
                Digest::from_array(Algorithm::Sha256, t_w1).unwrap(),
                &Subject::new(SubjectKind::Person, "u").unwrap(),
                "test",
            )
            .unwrap();
        fs::write(b_store.root().join("index").join("dag"), saved_dag).unwrap();
        let _ = b_store.missing_objects(&[cw2], &[cw1]).unwrap();
    }

    // B. `views.rs`:
    //    - `map_io` `Err` (`60`), `prune_empty_dirs` non-empty parent (`1142`),
    //      `find_disk_path_for_logical` & `compute_disk_path_for_logical` `%XX` escaped dirs & file blocker (`1162, 1178-1182, 1206-1212`)
    //    - `materialize_tree_recursive` & `materialize_term` `Fifo` entries (`1420, 1457`)
    //    - `is_conflict_unresolved` symlink 1-add & 2-add (`1485-1486`)
    //    - `BaseEntryView::Prolly(te).target()` (`1706`)
    //    - `record_removed_base_subtree` sparse skip, 1-add removed conflict, nested dir, fifo (`2023, 2029, 2034, 2037`) & `compare_tracked_leaf` `Fifo` (`2065-2066`)
    //    - `status()` `FilterDecision::Include` + untracked subdir (`2200, 2204`) & `DiskEntryKind::Other` FIFO on disk (`2210, 2265, 3249, 3271`)
    //    - `View::update` preserving/replacing conflicts across same-paths (`2691-2692`) and changed-paths (`2700, 2705, 2710-2711`)
    //    - `resolve_conflict` `ConflictChoice::Side(0)` on a `Blob` (`2871, 2873-2877`)
    //    - `collect()` sparse out-of-scope `Symlink` (`be_owned.digest() == None` at `3156`)
    //    - `prefetch` sparse `full_subtree` nested shared subdirs (`3491, 3505`)
    {
        let mut vb = store.batch().unwrap();
        let d_va = *vb.put(b"va\n").unwrap().as_bytes();
        let d_vb = *vb.put(b"vb\n").unwrap().as_bytes();

        // 1. Escaped `"con"` dir (`%63on/keep.txt` & `%63on/%61ux.txt`) + non-empty sibling dir (`1142, 1162, 1178-1182, 1206-1212`):
        let t_con_sub1 = *vb
            .put(
                &Tree::new(vec![
                    TreeEntry::blob("aux.txt", 3, d_va).unwrap(),
                    TreeEntry::blob("keep.txt", 3, d_va).unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let t_con_sub2 = *vb
            .put(
                &Tree::new(vec![
                    TreeEntry::blob("keep.txt", 3, d_va).unwrap(),
                    TreeEntry::blob("new.txt", 3, d_vb).unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let t_esc1 = vb
            .put(
                &Tree::new(vec![
                    TreeEntry::sized(EntryKind::Tree, "con", 0, t_con_sub1).unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap();
        let t_esc2 = vb
            .put(
                &Tree::new(vec![
                    TreeEntry::sized(EntryKind::Tree, "con", 0, t_con_sub2).unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap();
        let t_esc_empty = vb
            .put(&Tree::new(vec![]).unwrap().encode().unwrap())
            .unwrap();

        // 2. Prolly `LargeDir` containing a `Symlink` (`1706`):
        let mut lg_entries = vec![TreeEntry::symlink("a_sym", "p_000.txt").unwrap()];
        for i in 0..260u32 {
            lg_entries.push(TreeEntry::blob(format!("p_{i:03}.txt"), 3, d_va).unwrap());
        }
        let lg_sym_root = {
            let mut bs = BatchBlockStore::new(&mut vb);
            let (_, d) = write_directory(&mut bs, lg_entries, DEFAULT_BOUNDARY_MASK).unwrap();
            Digest::from_array(Algorithm::Sha256, d).unwrap()
        };

        // 3. Conflict + Fifo + Sparse + Prefetch trees:
        let mk_fifo = |name: &str| -> TreeEntry {
            TreeEntry::new_non_conflict(
                EntryKind::Fifo,
                name.to_owned(),
                0,
                None,
                None,
                0,
                0,
                BTreeMap::new(),
            )
            .unwrap()
        };
        let t_fifo_dir = *vb
            .put(
                &Tree::new(vec![mk_fifo("inner_p")])
                    .unwrap()
                    .encode()
                    .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let blob_cf_adds = vec![
            ConflictTerm::sized(EntryKind::Blob, 3, d_va.min(d_vb)).unwrap(),
            ConflictTerm::sized(EntryKind::Blob, 3, d_va.max(d_vb)).unwrap(),
        ];
        let fifo_cf_adds = vec![
            ConflictTerm::new(EntryKind::Fifo, 0, None, None, 0, 0, BTreeMap::new()).unwrap(),
            ConflictTerm::sized(EntryKind::Tree, 0, t_fifo_dir).unwrap(),
        ];
        let t_cf_all = vb
            .put(
                &Tree::new(vec![
                    TreeEntry::conflict("blob_cf.txt", vec![], blob_cf_adds).unwrap(),
                    TreeEntry::conflict("fifo_cf", vec![], fifo_cf_adds).unwrap(),
                    TreeEntry::blob("keep.txt", 3, d_va).unwrap(),
                    TreeEntry::conflict(
                        "sym_1add",
                        vec![ConflictTerm::sized(EntryKind::Blob, 3, d_va).unwrap()],
                        vec![ConflictTerm::symlink("keep.txt").unwrap()],
                    )
                    .unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap();
        let t_cf_next = vb
            .put(
                &Tree::new(vec![
                    TreeEntry::blob("blob_cf.txt", 3, d_vb).unwrap(),
                    TreeEntry::blob("keep.txt", 3, d_va).unwrap(),
                    TreeEntry::blob("only_drop.txt", 3, d_va).unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap();

        // Deleted-subtree + Fifo + Sparse out-of-scope symlink tree:
        let t_deep_leaf = *vb
            .put(
                &Tree::new(vec![TreeEntry::blob("leaf.txt", 3, d_va).unwrap()])
                    .unwrap()
                    .encode()
                    .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let t_sub_in = *vb
            .put(
                &Tree::new(vec![
                    TreeEntry::conflict(
                        "cf1.txt",
                        vec![ConflictTerm::symlink("leaf.txt").unwrap()],
                        vec![ConflictTerm::sized(EntryKind::Blob, 3, d_va).unwrap()],
                    )
                    .unwrap(),
                    mk_fifo("f_pipe"),
                    TreeEntry::sized(EntryKind::Tree, "nested", 0, t_deep_leaf).unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let t_sub_all = *vb
            .put(
                &Tree::new(vec![
                    TreeEntry::sized(EntryKind::Tree, "in", 0, t_sub_in).unwrap(),
                    TreeEntry::blob("out_file.txt", 3, d_va).unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let t_sparse_root = vb
            .put(
                &Tree::new(vec![
                    TreeEntry::symlink("out_sym", "sub/in/nested/leaf.txt").unwrap(),
                    mk_fifo("root_fifo"),
                    TreeEntry::sized(EntryKind::Tree, "sub", 0, t_sub_all).unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap();

        // Prefetch shared-child tree (`sub -> {n1: t_deep_leaf, n2: t_deep_leaf}`):
        let t_pref_sub = *vb
            .put(
                &Tree::new(vec![
                    TreeEntry::sized(EntryKind::Tree, "n1", 0, t_deep_leaf).unwrap(),
                    TreeEntry::sized(EntryKind::Tree, "n2", 0, t_deep_leaf).unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap()
            .as_bytes();
        let t_pref_root = vb
            .put(
                &Tree::new(vec![
                    TreeEntry::sized(EntryKind::Tree, "a_wrap", 0, t_pref_sub).unwrap(),
                    TreeEntry::sized(EntryKind::Tree, "z_direct", 0, t_deep_leaf).unwrap(),
                ])
                .unwrap()
                .encode()
                .unwrap(),
            )
            .unwrap();
        vb.commit().unwrap();

        // Execute `prefetch` with sparse `paths = ["a_wrap", "z_direct"]` -> LIFO pops `z_direct` (`t_deep_leaf`) first into `seen_full`, then `a_wrap` (`t_pref_sub`) hits `3491` & `3495`!
        assert_eq!(
            store
                .prefetch(
                    t_pref_root,
                    Some(&["a_wrap".to_owned(), "z_direct".to_owned()])
                )
                .unwrap(),
            3
        );

        // Execute `%XX` escaped `update` paths (`1142, 1162, 1178-1182, 1206-1212`):
        let v_esc_p = tmp.path().join("v-esc-cov");
        let (mut v_esc, _) = store.view(t_esc1, &v_esc_p, &ViewOptions::new()).unwrap();
        // Update `t_esc1 -> t_esc2` removes `con/aux.txt` (`%63on/%61ux.txt`, non-empty `%63on` hits `1142` & `1178-1179`) and adds `con/new.txt` (`compute_disk_path_for_logical` hits `1206-1212`)!
        v_esc.update(t_esc2, None, false).unwrap();
        assert!(v_esc_p.join("%63on").join("new.txt").is_file());
        // Delete `new.txt` manually so `find_disk_path_for_logical("con/new.txt")` scans `%63on` without finding `new.txt` (`1182`), and replace `%63on` with a regular file named `con` for `"con/keep.txt"` (`1162`)!
        unlink_retry(v_esc_p.join("%63on").join("new.txt")).unwrap();
        v_esc.update(t_esc_empty, None, true).unwrap();
        v_esc.update(t_esc2, None, true).unwrap();
        remove_sealed_all(v_esc_p.join("%63on")).unwrap();
        fs::write(v_esc_p.join("%63on"), b"blocker-file").unwrap();
        v_esc.update(t_esc_empty, None, true).unwrap();

        // Execute Prolly `LargeDir` symlink `status()` (`1706`) + `WalkFilter` `Include` & untracked subdir (`2200, 2204`) + `map_io` `Err` (`60`):
        let v_lg_p = tmp.path().join("v-lg-sym");
        let (v_lg, _) = store
            .view(lg_sym_root, &v_lg_p, &ViewOptions::new())
            .unwrap();
        fs::write(v_lg_p.join("inc.txt"), b"hi").unwrap();
        fs::create_dir_all(v_lg_p.join("untracked_sub")).unwrap();
        fs::write(v_lg_p.join("untracked_sub").join("u.txt"), b"u").unwrap();
        let mut g_filt = GlobWalkFilter::new(["*.ign"]);
        let mut st_opts_f = StatusOptions::with_filter(&mut g_filt);
        let st_lg = v_lg.status(&mut st_opts_f).unwrap();
        assert!(st_lg.added.contains(&"inc.txt".to_owned()));
        assert!(st_lg.added.contains(&"untracked_sub/u.txt".to_owned()));
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let unrd = v_lg_p.join("untracked_sub");
            fs::set_permissions(&unrd, fs::Permissions::from_mode(0o000)).unwrap();
            let err_res = v_lg.status(&mut StatusOptions::new());
            fs::set_permissions(&unrd, fs::Permissions::from_mode(0o755)).unwrap();
            assert_eq!(err_res.unwrap_err().code(), "io");
        }

        // Execute conflict symlink 1-add/2-add (`1485-1486`), `Fifo` side resolution (`1420, 1457`),
        // `Blob` `ConflictChoice::Side(0)` (`2871, 2873-2877`), and `View::update` conflict filtering (`2691-2692, 2700, 2705, 2710-2711`):
        let v_cf_p = tmp.path().join("v-cf-extra");
        let (mut v_cf, _) = store.view(t_cf_all, &v_cf_p, &ViewOptions::new()).unwrap();
        // `sym_1add` is a symlink on disk -> `status()` hits `1481-1485`!
        let st_cf1 = v_cf.status(&mut StatusOptions::new()).unwrap();
        assert!(st_cf1.conflicts.contains(&"sym_1add".to_owned()));
        // Resolve `fifo_cf` to `Side(0)` (`Tree` containing `Fifo` -> `1420`) and recreate/resolve to `Side(1)` (`Fifo` term -> `1457`):
        v_cf.resolve_conflict("fifo_cf", ConflictChoice::Side(0))
            .unwrap();
        let (mut v_cf2, _) = store
            .view(
                t_cf_all,
                tmp.path().join("v-cf-extra2"),
                &ViewOptions::new(),
            )
            .unwrap();
        v_cf2
            .resolve_conflict("fifo_cf", ConflictChoice::Side(1))
            .unwrap();
        // Replace 2-add `blob_cf.txt` on disk in `v_cf2` with a symlink -> `status()` hits `1486`!
        #[cfg(unix)]
        {
            let bp = v_cf2.path().join("blob_cf.txt");
            unlink_retry(&bp).unwrap();
            std::os::unix::fs::symlink("keep.txt", &bp).unwrap();
            let st_cf2 = v_cf2.status(&mut StatusOptions::new()).unwrap();
            assert!(st_cf2.modified.contains(&"blob_cf.txt".to_owned()));
        }
        // In `v_cf`, `update(t_cf_next, None, true)` (same `paths`, while `blob_cf.txt` & `sym_1add` are in `marker.conflicts()`) -> hits `2691-2692`!
        let (mut v_cf3, _) = store
            .view(
                t_cf_all,
                tmp.path().join("v-cf-extra3"),
                &ViewOptions::new(),
            )
            .unwrap();
        // First resolve `blob_cf.txt` with `ConflictChoice::Side(0)` (`Blob` side -> `2871, 2873-2877`), leaving `sym_1add` & `fifo_cf` in `marker.conflicts()`:
        v_cf3
            .resolve_conflict("blob_cf.txt", ConflictChoice::Side(0))
            .unwrap();
        // Same-paths `update` with active conflicts (`2691-2692`):
        v_cf3.update(t_cf_all, None, true).unwrap();
        // Changed-paths `update` (`None -> Some(["keep.txt", "sym_1add"])`) with active `sym_1add` conflict (`2706`), unchanged `keep.txt` (`2705`), and removed out-of-scope entries (`2700`):
        let keep_paths = vec!["keep.txt".to_owned(), "sym_1add".to_owned()];
        v_cf3.update(t_cf_all, Some(&keep_paths), true).unwrap();
        let _ = v_cf.update(t_cf_next, None, true).unwrap();

        // `Profile::Permissive` view `update` removing an already-unlinked file -> hits `views.rs:1182`:
        {
            let mut perm_opts = StoreOptions::new();
            perm_opts.profile = Some(Profile::Permissive);
            perm_opts.durability = Some(DurabilityMode::None);
            let perm_store = Store::create(
                tmp.path().join("perm-upd-store"),
                Algorithm::Sha256,
                &perm_opts,
            )
            .unwrap();
            let mut pb = perm_store.batch().unwrap();
            let pd = *pb.put(b"p").unwrap().as_bytes();
            let pt1 = pb
                .put(
                    &Tree::new(vec![TreeEntry::blob("gone.txt", 1, pd).unwrap()])
                        .unwrap()
                        .encode()
                        .unwrap(),
                )
                .unwrap();
            let pt2 = pb
                .put(&Tree::new(vec![]).unwrap().encode().unwrap())
                .unwrap();
            pb.commit().unwrap();
            let vp_dir = tmp.path().join("v-perm-upd");
            let (mut vp, _) = perm_store.view(pt1, &vp_dir, &ViewOptions::new()).unwrap();
            unlink_retry(vp_dir.join("gone.txt")).unwrap();
            vp.update(pt2, None, true).unwrap();
        }

        // Execute sparse `record_removed_base_subtree` (`2023, 2029, 2034, 2037`), `compare_tracked_leaf` on `Fifo` (`2065-2066`),
        // sparse out-of-scope `Symlink` `collect` (`3156`), and `mkfifo` `DiskEntryKind::Other` (`2210, 2265, 3249, 3271`):
        let v_sp_p = tmp.path().join("v-sp-extra");
        let mut sp_vopts = ViewOptions::new();
        sp_vopts.paths = Some(vec!["sub/in".to_owned(), "root_fifo".to_owned()]);
        let (v_sp, _) = store.view(t_sparse_root, &v_sp_p, &sp_vopts).unwrap();
        // Write a regular file at `root_fifo` (`compare_tracked_leaf` sees base `EntryKind::Fifo` with `digest() == None` -> `2065-2066`),
        // and delete entire `sub` directory (`record_removed_base_subtree` hits `2023` on `sub/out_file.txt`, `2029` on 1-add `sub/in/cf1.txt`, `2034` on `sub/in/nested`, `2037` on `sub/in/f_pipe`)!
        fs::write(v_sp_p.join("root_fifo"), b"file-over-fifo").unwrap();
        remove_sealed_all(v_sp_p.join("sub")).unwrap();
        let st_sp = v_sp.status(&mut StatusOptions::new()).unwrap();
        assert!(st_sp.modified.contains(&"root_fifo".to_owned()));
        assert!(st_sp.removed.contains(&"sub/in/cf1.txt".to_owned()));
        assert!(st_sp.removed.contains(&"sub/in/nested/leaf.txt".to_owned()));
        // `collect()` on `v_sp` splices out-of-scope `out_sym` (`Symlink`, `digest() == None` -> `3156`)!
        {
            let mut sb = store.batch().unwrap();
            let _ = sb.collect(&v_sp_p, &mut CollectOptions::new()).unwrap();
            sb.abort();
        }

        // POSIX FIFO (`DiskEntryKind::Other`) on disk via safe `mkfifo` subprocess (`2210, 2265, 3249, 3271`):
        #[cfg(unix)]
        {
            let v_fifo_p = tmp.path().join("v-disk-fifo");
            let t_for_fifo = {
                let mut fb = store.batch().unwrap();
                let sub_d = *fb
                    .put(
                        &Tree::new(vec![TreeEntry::blob("x.txt", 3, d_va).unwrap()])
                            .unwrap()
                            .encode()
                            .unwrap(),
                    )
                    .unwrap()
                    .as_bytes();
                let root_d = fb
                    .put(
                        &Tree::new(vec![
                            TreeEntry::sized(EntryKind::Tree, "dir_to_fifo", 0, sub_d).unwrap(),
                            TreeEntry::blob("file_to_fifo", 3, d_va).unwrap(),
                        ])
                        .unwrap()
                        .encode()
                        .unwrap(),
                    )
                    .unwrap();
                fb.commit().unwrap();
                root_d
            };
            let (v_fifo, _) = store
                .view(t_for_fifo, &v_fifo_p, &ViewOptions::new())
                .unwrap();
            remove_sealed_all(v_fifo_p.join("dir_to_fifo")).unwrap();
            unlink_retry(v_fifo_p.join("file_to_fifo")).unwrap();
            for name in ["untracked_pipe", "dir_to_fifo", "file_to_fifo"] {
                let st = std::process::Command::new("mkfifo")
                    .arg(v_fifo_p.join(name))
                    .status()
                    .unwrap();
                assert!(st.success());
            }
            let _ = v_fifo.status(&mut StatusOptions::new()).unwrap();
            let mut fb2 = store.batch().unwrap();
            let _ = fb2.collect(&v_fifo_p, &mut CollectOptions::new()).unwrap();
            fb2.abort();
        }
    }
}

struct CountdownTombstoneTier {
    inner: MemoryTier,
    armed: Mutex<Option<(String, usize)>>,
}

impl CountdownTombstoneTier {
    fn new() -> Self {
        Self {
            inner: MemoryTier::new(),
            armed: Mutex::new(None),
        }
    }

    fn arm(&self, tombstone_key: String, skips_before_present: usize) {
        *self.armed.lock().unwrap() = Some((tombstone_key, skips_before_present));
    }
}

impl Tier for CountdownTombstoneTier {
    fn capabilities(&self) -> TierCapabilities {
        self.inner.capabilities()
    }

    fn get(&self, key: &str, grant: Option<&Grant>) -> Result<Vec<u8>> {
        self.inner.get(key, grant)
    }

    fn get_range(
        &self,
        key: &str,
        offset: u64,
        length: u64,
        grant: Option<&Grant>,
    ) -> Result<Vec<u8>> {
        self.inner.get_range(key, offset, length, grant)
    }

    fn head(&self, key: &str, grant: Option<&Grant>) -> Result<ObjectMeta> {
        let mut guard = self.armed.lock().unwrap();
        if let Some((target, remaining)) = guard.as_mut()
            && target == key
        {
            if *remaining == 0 {
                return Ok(ObjectMeta::new(key, 16));
            }
            *remaining -= 1;
        }
        drop(guard);
        self.inner.head(key, grant)
    }

    fn list(&self, prefix: &str, grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        self.inner.list(prefix, grant)
    }

    fn put(
        &self,
        key: &str,
        data: &[u8],
        if_none_match: bool,
        grant: Option<&Grant>,
    ) -> Result<bool> {
        self.inner.put(key, data, if_none_match, grant)
    }

    fn cas(
        &self,
        key: &str,
        expected: Option<&[u8]>,
        new_data: &[u8],
        grant: Option<&Grant>,
    ) -> Result<bool> {
        self.inner.cas(key, expected, new_data, grant)
    }

    fn remove(&self, key: &str, grant: Option<&Grant>) -> Result<()> {
        self.inner.remove(key, grant)
    }
}

#[test]
fn store_open_in_validation_and_memory_tier_accessors() {
    let empty_tier: Arc<dyn Tier> = Arc::new(MemoryTier::new());
    assert!(matches!(
        Store::open_in(empty_tier, &StoreOptions::default()),
        Err(StoreError::Manifest { .. })
    ));

    let denied_tier = Arc::new(FakeTier::default());
    denied_tier.inject_policy_denied(MANIFEST_NAME, 403);
    assert!(matches!(
        Store::open_in(denied_tier, &StoreOptions::default()),
        Err(StoreError::PolicyDenied { .. })
    ));

    let corrupt_tier = Arc::new(MemoryTier::new());
    corrupt_tier
        .put(MANIFEST_NAME, b"\xff", false, None)
        .unwrap();
    assert!(matches!(
        Store::open_in(corrupt_tier, &StoreOptions::default()),
        Err(StoreError::Manifest { .. })
    ));

    let unk_alg_tier = Arc::new(MemoryTier::new());
    let mut unk_cbor = Vec::new();
    let mut w = Writer::new(&mut unk_cbor);
    w.write_map(3, |m| {
        m.write_u64("layout", 1)?;
        m.write_bytes("store_id", &[0x22; 16])?;
        m.write_str("algorithm", "md5")
    })
    .unwrap();
    let _ = w.finish().unwrap();
    unk_alg_tier
        .put(MANIFEST_NAME, &unk_cbor, false, None)
        .unwrap();
    assert_eq!(
        Store::open_in(unk_alg_tier, &StoreOptions::default())
            .unwrap_err()
            .code(),
        "unknown_algorithm"
    );

    let mem_tier: Arc<dyn Tier> = Arc::new(MemoryTier::new());
    let mem_store = Store::create_in(
        Arc::clone(&mem_tier),
        Algorithm::Sha256,
        &StoreOptions::default(),
    )
    .unwrap();
    let dbg = format!("{mem_store:?}");
    assert!(dbg.contains("Store"));
    assert!(!dbg.contains("root:"));
    assert!(Arc::ptr_eq(mem_store.tier(), &mem_tier));
    let reopened = Store::open_in(Arc::clone(&mem_tier), &StoreOptions::default()).unwrap();
    assert_eq!(
        reopened.manifest().store_id(),
        mem_store.manifest().store_id()
    );

    let fake = Arc::new(FakeTier::default());
    let fake_store = Store::create_in(
        Arc::clone(&fake) as Arc<dyn Tier>,
        Algorithm::Sha256,
        &StoreOptions::default(),
    )
    .unwrap();
    for key in [
        "refs/vanished",
        "index/views/vanished.cbor",
        "index/writers/vanished.cbor",
        "index/writers/orphan.roots",
    ] {
        fake.memory().put(key, b"placeholder", false, None).unwrap();
        fake.inject_fault(
            key,
            InjectedFault::Missing {
                message: format!("{key} vanished concurrently"),
            },
        );
    }
    fake.memory()
        .put("index/writers/stray.tmp", b"ignore-me", false, None)
        .unwrap();
    assert!(fake_store.views().unwrap().is_empty());
    let rep = fake_store.sweep(&SweepOptions::default()).unwrap();
    assert_eq!(rep.reachable_objects, 0);
}

#[test]
fn bundle_strict_structured_import_unindexed_walk_and_erased_fences() {
    let tmp = TempDir::new("bundle-strict");
    let dst = make_store(tmp.path().join("dst"));

    // 1. Strict structured magic validation on put_structured and import_pack (thin and full).
    for bad_structured in [&b"not-cbor"[..], &b"\x83\x44BLOB\x00"[..]] {
        let mut batch = dst.batch().unwrap();
        assert_eq!(
            batch.put_structured(bad_structured).unwrap_err().code(),
            "bad_magic"
        );
        batch.abort();

        let d = compute_digest_bytes(bad_structured, Algorithm::Sha256).unwrap();
        let entry =
            PackInputEntry::plain(d, bad_structured.to_vec(), KIND_HINT_STRUCTURED).unwrap();
        let (full_pack, _, _) =
            build_pack_and_idx(std::slice::from_ref(&entry), Algorithm::Sha256).unwrap();
        assert_eq!(dst.import_pack(&full_pack).unwrap_err().code(), "bad_magic");
        let (thin_pack, _, _) =
            build_wire_pack_with_rows(&[entry], PACK_FLAG_THIN, Algorithm::Sha256).unwrap();
        assert_eq!(dst.import_pack(&thin_pack).unwrap_err().code(), "bad_magic");
    }

    // 2. Unindexed loose objects (`lookup_midx == None`): kind_hint inference and untyped/typed walk.
    let tiny_thresh = StoragePolicy::new(
        4,
        65_536,
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        NamespaceConfig::default(),
        None,
    )
    .unwrap();
    let unidx_tier = Arc::new(MemoryTier::new());
    let unidx_store = Store::create_in(
        Arc::clone(&unidx_tier) as Arc<dyn Tier>,
        Algorithm::Sha256,
        &StoreOptions {
            policy: tiny_thresh,
            ..StoreOptions::default()
        },
    )
    .unwrap();

    let plain_blob = put_one(&unidx_store, b"plain-loose-leaf-bytes");
    let untyped_plain = put_one(&unidx_store, b"untyped-plain-loose-bytes");
    let unknown_magic = put_one(&unidx_store, b"\x83\x44BLOBunknown");
    let bad_srv1 = put_one(&unidx_store, b"\x86\x44SRV1\xff\xff");
    let bad_srt1 = put_one(&unidx_store, b"\x84\x44SRT1\xff\xff");
    let bad_srp1 = put_one(&unidx_store, b"\x84\x44SRP1\xff\xff");
    let bad_srr1 = put_one(&unidx_store, b"\x84\x44SRR1\xff\xff");
    let bad_sra1 = put_one(&unidx_store, b"\x83\x44SRA1\xff\xff");
    let valid_tree = put_one(
        &unidx_store,
        &Tree::new(vec![
            TreeEntry::blob("leaf.txt", 22, *plain_blob.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let typed_bad_srv1_tree = put_one(
        &unidx_store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Version, "v", 0, *bad_srv1.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let typed_bad_srt1_tree = put_one(
        &unidx_store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "t", 0, *bad_srt1.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let typed_bad_srp1_tree = put_one(
        &unidx_store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::LargeDir, "p", 0, *bad_srp1.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let typed_bad_srr1_tree = put_one(
        &unidx_store,
        &Tree::new(vec![
            TreeEntry::chunked_blob("r", 10, *bad_srr1.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let typed_bad_sra1_tree = put_one(
        &unidx_store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Version, "a", 0, *bad_sra1.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    unidx_tier.remove("index/midx", None).unwrap();
    unidx_tier.remove("index/midx.log", None).unwrap();
    unidx_store.engine().clear_caches();

    let exported = unidx_store
        .export_pack(
            &[
                valid_tree,
                plain_blob,
                untyped_plain,
                unknown_magic,
                bad_srv1,
                bad_srt1,
                bad_srp1,
                bad_srr1,
                bad_sra1,
            ],
            &[],
            &ExportOptions::new(),
        )
        .unwrap();
    let check_dst = make_store(tmp.path().join("check-dst"));
    let imp = check_dst.import_pack(&exported).unwrap();
    assert_eq!(imp.imported, 9);

    for bad_typed_root in [
        typed_bad_srv1_tree,
        typed_bad_srt1_tree,
        typed_bad_srp1_tree,
        typed_bad_srr1_tree,
        typed_bad_sra1_tree,
    ] {
        assert!(unidx_store.missing_objects(&[bad_typed_root], &[]).is_err());
    }

    // 3. Frontier collector Conflict entry carrying ChunkedBlob (Recipe) and Version terms.
    let src = make_store(tmp.path().join("frontier-conflict"));
    let base_tree_d = put_one_raw(&src, &Tree::new(Vec::new()).unwrap().encode().unwrap());
    let base_ver = put_one(
        &src,
        &Version::new(base_tree_d, Vec::new(), BTreeMap::new(), None, Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
    );
    let rec_chunk = put_one_raw(&src, b"conflict-recipe-chunk");
    let rec_obj =
        Recipe::new(21, vec![RecipeSegment::chunk(rec_chunk, 21).unwrap()], None).unwrap();
    let rec_d = put_one_raw(&src, &rec_obj.encode());
    let side_tree_d = put_one_raw(
        &src,
        &Tree::new(vec![TreeEntry::blob("v.txt", 21, rec_chunk).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let side_ver_d = put_one_raw(
        &src,
        &Version::new(side_tree_d, Vec::new(), BTreeMap::new(), None, Vec::new())
            .unwrap()
            .encode()
            .unwrap(),
    );
    let mut cf_terms = vec![
        ConflictTerm::sized(EntryKind::ChunkedBlob, 21, rec_d).unwrap(),
        ConflictTerm::sized(EntryKind::Version, 0, side_ver_d).unwrap(),
    ];
    cf_terms.sort_by_key(ConflictTerm::canonical_key);
    let next_tree_d = put_one_raw(
        &src,
        &Tree::new(vec![
            TreeEntry::conflict("mixed_cf", Vec::new(), cf_terms).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let next_ver = put_one(
        &src,
        &Version::new(
            next_tree_d,
            vec![*base_ver.as_bytes()],
            BTreeMap::new(),
            None,
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );
    let frontier_out = src.missing_objects(&[next_ver], &[base_ver]).unwrap();
    assert!(frontier_out.contains(&Digest::from_array(Algorithm::Sha256, rec_d).unwrap()));
    assert!(frontier_out.contains(&Digest::from_array(Algorithm::Sha256, side_ver_d).unwrap()));

    // 4. Thin pack referencing an erased base object, thin pack containing an erased object,
    // seal.lock acquisition failure during import_pack, and late tombstone fence under seal.lock.
    let actor = Subject::new(SubjectKind::Person, "sec").unwrap();
    let erase_dst = make_store(tmp.path().join("erase-dst"));
    let base_for_thin = put_one(&erase_dst, &prng_bytes(31337, 2048));
    erase_dst
        .erase(base_for_thin, &actor, "purge base")
        .unwrap();
    let delta_target_d = compute_digest_bytes(b"delta-child", Algorithm::Sha256).unwrap();
    let delta_entry = PackInputEntry::new(
        delta_target_d,
        vec![0u8; 4],
        11,
        KIND_HINT_BLOB,
        Encoding::ZstdDelta,
        Some(*base_for_thin.as_bytes()),
        0,
    )
    .unwrap();
    let (thin_erased_base, _, _) =
        build_wire_pack_with_rows(&[delta_entry], PACK_FLAG_THIN, Algorithm::Sha256).unwrap();
    assert!(matches!(
        erase_dst.import_pack(&thin_erased_base),
        Err(StoreError::ErasedObject { .. })
    ));

    let erased_entry_d = put_one(&erase_dst, b"to-be-erased-entry");
    erase_dst
        .erase(erased_entry_d, &actor, "purge entry")
        .unwrap();
    let thin_erased_item = PackInputEntry::plain(
        *erased_entry_d.as_bytes(),
        b"to-be-erased-entry".to_vec(),
        KIND_HINT_BLOB,
    )
    .unwrap();
    let (thin_erased_pack, _, _) = build_wire_pack_with_rows(
        std::slice::from_ref(&thin_erased_item),
        PACK_FLAG_THIN,
        Algorithm::Sha256,
    )
    .unwrap();
    assert!(matches!(
        erase_dst.import_pack(&thin_erased_pack),
        Err(StoreError::ErasedObject { .. })
    ));

    let ok_payload = b"lock-failure-entry".to_vec();
    let ok_d = compute_digest_bytes(&ok_payload, Algorithm::Sha256).unwrap();
    let ok_entry = PackInputEntry::plain(ok_d, ok_payload, KIND_HINT_BLOB).unwrap();
    let (ok_pack, _, _) = build_pack_and_idx(&[ok_entry], Algorithm::Sha256).unwrap();

    let seal_lock_path = dst.root().join("index").join("seal.lock");
    let _ = unlink_retry(&seal_lock_path);
    fs::create_dir_all(&seal_lock_path).unwrap();
    let lock_err = dst.import_pack(&ok_pack);
    fs::remove_dir_all(&seal_lock_path).unwrap();
    assert!(lock_err.is_err());

    let race_tier = Arc::new(CountdownTombstoneTier::new());
    let race_store = Store::create_in(
        Arc::clone(&race_tier) as Arc<dyn Tier>,
        Algorithm::Sha256,
        &StoreOptions::default(),
    )
    .unwrap();
    let tkey = race_store.engine().tombstone_key(&ok_d);
    race_tier.arm(tkey, 1);
    assert!(matches!(
        race_store.import_pack(&ok_pack),
        Err(StoreError::ErasedObject { .. })
    ));
}

#[test]
fn compact_cycle_break_memory_tier_tombstone_skip_and_erased_dict() {
    // 1. Cycle in `roll_pack_batches` breaks cleanly at `MAX_PACK_REF_DEPTH`.
    let root_raw = b"cycle-anchor".to_vec();
    let root_d = compute_digest_bytes(&root_raw, Algorithm::Sha256).unwrap();
    let cyc_a = [0xA1; 32];
    let cyc_b = [0xB2; 32];
    let batches = roll_pack_batches(
        vec![
            PackInputEntry::plain(root_d, root_raw, KIND_HINT_BLOB).unwrap(),
            PackInputEntry::new(
                cyc_a,
                vec![1, 2, 3],
                3,
                KIND_HINT_BLOB,
                Encoding::ZstdDelta,
                Some(cyc_b),
                0,
            )
            .unwrap(),
            PackInputEntry::new(
                cyc_b,
                vec![4, 5, 6],
                3,
                KIND_HINT_BLOB,
                Encoding::ZstdDelta,
                Some(cyc_a),
                0,
            )
            .unwrap(),
        ],
        4096,
    );
    assert_eq!(batches.len(), 1);
    assert_eq!(batches[0].len(), 1);

    // 2. `MemoryTier` compaction exercises non-`LocalTier` `pack_is_fresh` and skips tombstoned packed entries.
    let mem_tier = Arc::new(MemoryTier::new());
    let mem_store = Store::create_in(
        Arc::clone(&mem_tier) as Arc<dyn Tier>,
        Algorithm::Sha256,
        &StoreOptions::default(),
    )
    .unwrap();
    let (d1, d2) = {
        let mut batch = mem_store.batch().unwrap();
        let a = batch.put(b"packed-keep-one").unwrap();
        let b = batch.put(b"packed-tombstoned-two").unwrap();
        batch.commit().unwrap();
        (a, b)
    };
    let fresh_rep = mem_store
        .compact(&CompactOptions {
            live_digests: Some(BTreeSet::from([d1])),
            cutoff_ns: Some(0),
            ..CompactOptions::default()
        })
        .unwrap();
    assert_eq!(fresh_rep.packs_after, 1);

    let tomb = Tombstone::new(
        *d2.as_bytes(),
        100,
        SubjectKind::Person,
        "sec",
        "tombstone in pack",
        None,
    )
    .unwrap();
    mem_tier
        .put(
            &mem_store.engine().tombstone_key(d2.as_bytes()),
            &tomb.encode(),
            false,
            None,
        )
        .unwrap();
    let tomb_rep = mem_store
        .compact(&CompactOptions {
            cutoff_ns: Some(i128::MAX),
            ..CompactOptions::default()
        })
        .unwrap();
    assert_eq!(tomb_rep.packs_after, 1);
    assert_eq!(mem_store.state(d1).unwrap(), ObjectState::Present);
    assert_eq!(mem_store.state(d2).unwrap(), ObjectState::Erased);

    // 3. Dictionary training skips a candidate dictionary whose digest was erased.
    #[cfg(feature = "zstd")]
    {
        let tmp = TempDir::new("compact-erased-dict");
        let st = make_store(tmp.path().join("store"));
        let hdr = prng_bytes(4242, 600);
        let mut items = Vec::new();
        {
            let mut b = st.batch().unwrap();
            for i in 0..16u64 {
                let mut buf = hdr.clone();
                buf.extend_from_slice(&prng_bytes(8000 + i, 80));
                let d = b.put(&buf).unwrap();
                items.push((d, buf));
            }
            b.commit().unwrap();
        }
        // Train the exact candidate dictionary digest first on identical samples.
        let sorted_plains: BTreeMap<[u8; 32], Vec<u8>> = items
            .iter()
            .map(|(d, b)| (*d.as_bytes(), b.clone()))
            .collect();
        let sample_slices: Vec<&[u8]> = sorted_plains.values().map(Vec::as_slice).collect();
        let trained_bytes = train_dictionary(&sample_slices, 1024).unwrap();
        let trained_d = digest_of(&trained_bytes, Algorithm::Sha256).unwrap();
        let actor = Subject::new(SubjectKind::Person, "sec").unwrap();
        st.erase(trained_d, &actor, "ban dictionary").unwrap();
        let _ = sorted_plains.len();

        let rep = st
            .compact(&CompactOptions {
                train_dict: true,
                dict_size: 1024,
                ..CompactOptions::default()
            })
            .unwrap();
        assert!(rep.dict_digest.is_none());
        for (d, buf) in &items {
            assert_eq!(&st.get(*d).unwrap(), buf);
        }
    }
}

#[test]
fn sweep_memory_tier_corrupt_leases_recipes_pruned_attachments_and_late_erase() {
    let tmp = TempDir::new("sweep-branches");

    // 1. `MemoryTier`-backed `Store` with an active `WriteBatch` lease and a recorded `View` during `sweep`.
    let mem_tier = Arc::new(MemoryTier::new());
    let mem_store = Store::create_in(
        Arc::clone(&mem_tier) as Arc<dyn Tier>,
        Algorithm::Sha256,
        &StoreOptions::default(),
    )
    .unwrap();
    let v_blob = put_one_raw(&mem_store, b"mem-view-blob");
    let v_tree = put_one(
        &mem_store,
        &Tree::new(vec![TreeEntry::blob("m.txt", 13, v_blob).unwrap()])
            .unwrap()
            .encode()
            .unwrap(),
    );
    let (_mem_view, _) = mem_store
        .view(v_tree, tmp.path().join("mem-view"), &ViewOptions::new())
        .unwrap();
    let mut active_mem_batch = mem_store.batch().unwrap();
    let _ = active_mem_batch.put(b"staged-in-mem").unwrap();
    let mem_rep = mem_store.sweep(&SweepOptions::default()).unwrap();
    active_mem_batch.abort();
    assert!(mem_rep.live_digests.contains(&v_tree));

    // 2. Live `WriterLease` paired with a corrupt (non-32-byte-multiple) `.roots` file fails closed.
    let bad_lease = WriterLease::new("active-bad", 1, 100, "tok", None).unwrap();
    mem_tier
        .put(
            "index/writers/active-bad.cbor",
            &bad_lease.encode(),
            false,
            None,
        )
        .unwrap();
    mem_tier
        .put("index/writers/active-bad.roots", b"short", false, None)
        .unwrap();
    assert_eq!(
        mem_store
            .sweep(&SweepOptions::default())
            .unwrap_err()
            .code(),
        "invalid_digest"
    );
    mem_tier
        .remove("index/writers/active-bad.cbor", None)
        .unwrap();
    mem_tier
        .remove("index/writers/active-bad.roots", None)
        .unwrap();

    // 3. `CountdownTombstoneTier` exercises late `ErasedObject` during `walk_reachable_into` (`get_local`)
    // plus every `Tier` method on `CountdownTombstoneTier`.
    let race_tier = Arc::new(CountdownTombstoneTier::new());
    assert!(race_tier.capabilities().cas);
    let race_store = Store::create_in(
        Arc::clone(&race_tier) as Arc<dyn Tier>,
        Algorithm::Sha256,
        &StoreOptions::default(),
    )
    .unwrap();
    assert_eq!(
        race_tier
            .get_range(MANIFEST_NAME, 0, 1, None)
            .unwrap()
            .len(),
        1
    );
    assert!(race_tier.cas("custom/cas", None, b"1", None).unwrap());
    race_tier.remove("custom/cas", None).unwrap();

    let late_erased_tree = put_one(
        &race_store,
        &Tree::new(Vec::new()).unwrap().encode().unwrap(),
    );
    let late_ver = put_one(
        &race_store,
        &Version::new(
            *late_erased_tree.as_bytes(),
            Vec::new(),
            BTreeMap::new(),
            None,
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );
    race_tier
        .put("refs/main", late_ver.as_bytes(), false, None)
        .unwrap();
    let tree_tomb_key = race_store
        .engine()
        .tombstone_key(late_erased_tree.as_bytes());
    // Skip call 1 (`is_erased` check at top of `walk_reachable_into`), fire on call 2 (`get_local`).
    race_tier.arm(tree_tomb_key, 1);
    let late_rep = race_store.sweep(&SweepOptions::default()).unwrap();
    assert!(late_rep.live_digests.contains(&late_ver));

    // 4. Typed `WalkTag::Recipe` with both an erased chunk and a `Span` sub-recipe,
    // `Store::reachable` corrupt-magic blobs + erased recipe chunk, and `UntypedRoot` `SRV1` with pruned parent.
    let ns_main = Namespace::new("main", NamespaceConfig::default()).unwrap();
    let st = Store::create(
        tmp.path().join("full-store"),
        Algorithm::Sha256,
        &StoreOptions {
            namespaces: vec![ns_main],
            durability: Some(DurabilityMode::None),
            ..StoreOptions::default()
        },
    )
    .unwrap();
    let live_chunk = put_one_raw(&st, b"live-chunk-bytes");
    let doomed_chunk = put_one(&st, b"erased-chunk-bytes");
    let sub_rec = Recipe::new(
        16,
        vec![RecipeSegment::chunk(live_chunk, 16).unwrap()],
        None,
    )
    .unwrap();
    let sub_rec_d = put_one(&st, &sub_rec.encode());
    let top_rec = Recipe::new(
        18 + 16,
        vec![
            RecipeSegment::chunk(*doomed_chunk.as_bytes(), 18).unwrap(),
            RecipeSegment::span(*sub_rec_d.as_bytes(), 16).unwrap(),
        ],
        None,
    )
    .unwrap();
    let top_rec_d = put_one(&st, &top_rec.encode());
    let actor = Subject::new(SubjectKind::Person, "sec").unwrap();
    st.erase(doomed_chunk, &actor, "erase chunk").unwrap();

    // `Store::open_recipe` and `Store::write_listing` smoke checks on live store.
    let sub_reader = st.open_recipe(sub_rec_d).unwrap();
    assert_eq!(sub_reader.len(), 16);
    let listing_p = st.write_listing("listing.cbor", true).unwrap();
    assert!(listing_p.is_file());

    for raw_corrupt in [
        &b"\x84\x44SRT1\xff"[..],
        &b"\x84\x44SRP1\xff"[..],
        &b"\x86\x44SRV1\xff"[..],
        &b"\x84\x44SRR1\xff"[..],
    ] {
        let d = put_one(&st, raw_corrupt);
        assert!(st.reachable(d).unwrap().contains(&d));
    }
    let rec_reach = st.reachable(top_rec_d).unwrap();
    assert!(!rec_reach.contains(&doomed_chunk));
    assert!(rec_reach.contains(&sub_rec_d));

    let tree_with_chunked = put_one_raw(
        &st,
        &Tree::new(vec![
            TreeEntry::chunked_blob("big.bin", 34, *top_rec_d.as_bytes()).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let pruned_parent_ver = put_one_raw(
        &st,
        &Version::new(
            tree_with_chunked,
            Vec::new(),
            BTreeMap::new(),
            None,
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );
    let target_ver_with_pruned_parent = put_one(
        &st,
        &Version::new(
            tree_with_chunked,
            vec![pruned_parent_ver],
            BTreeMap::new(),
            None,
            Vec::new(),
        )
        .unwrap()
        .encode()
        .unwrap(),
    );
    let pruned_dir = st.root().join("index").join("pruned");
    fs::create_dir_all(&pruned_dir).unwrap();
    let cut = PrunedCut::new(pruned_parent_ver, "main", 100).unwrap();
    fs::write(
        pruned_dir.join(format!("{}.cbor", digest::hex_encode(&pruned_parent_ver))),
        cut.encode(),
    )
    .unwrap();

    let mut b = st.batch().unwrap();
    b.set_ref(
        "target_ver",
        target_ver_with_pruned_parent,
        BTreeMap::new(),
        RefExpect::Absent,
    )
    .unwrap();
    b.commit_refs("main", &RefCommitOptions::default()).unwrap();

    let sw = st.sweep(&SweepOptions::default()).unwrap();
    assert!(sw.live_digests.contains(&top_rec_d));
    assert!(sw.live_digests.contains(&sub_rec_d));
    assert!(!sw.live_digests.contains(&doomed_chunk));
    assert!(
        !sw.live_digests
            .contains(&Digest::from_array(Algorithm::Sha256, pruned_parent_ver).unwrap())
    );
}

#[test]
fn view_safe_parent_containment_and_update_over_existing_targets() {
    let tmp = TempDir::new("view-containment");
    let vroot = tmp.path().join("vroot");
    fs::create_dir_all(&vroot).unwrap();

    // 1. Direct containment checks on `ensure_safe_parent_dir`.
    assert_eq!(
        ensure_safe_parent_dir(&vroot, Path::new("/"), false)
            .unwrap_err()
            .code(),
        "symlink_escape"
    );
    assert_eq!(
        ensure_safe_parent_dir(&vroot, &tmp.path().join("outside").join("f"), false)
            .unwrap_err()
            .code(),
        "symlink_escape"
    );
    assert_eq!(
        ensure_safe_parent_dir(&vroot, &vroot.join("a/../b/f"), false)
            .unwrap_err()
            .code(),
        "symlink_escape"
    );
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let locked = vroot.join("locked");
        fs::create_dir_all(&locked).unwrap();
        fs::set_permissions(&locked, fs::Permissions::from_mode(0o000)).unwrap();
        let err = ensure_safe_parent_dir(&vroot, &locked.join("inner").join("leaf"), false);
        fs::set_permissions(&locked, fs::Permissions::from_mode(0o755)).unwrap();
        assert_eq!(err.unwrap_err().code(), "io");
    }

    // 2. Non-directory intermediate component fails closed with `SymlinkEscape` during `resolve_conflict`.
    let store = make_store(tmp.path().join("store"));
    let side_a = put_one_raw(&store, b"side-a\n");
    let side_b = put_one_raw(&store, b"side-b\n");
    let mut text_adds = vec![
        ConflictTerm::sized(EntryKind::Blob, 7, side_a).unwrap(),
        ConflictTerm::sized(EntryKind::Blob, 7, side_b).unwrap(),
    ];
    text_adds.sort_by_key(ConflictTerm::canonical_key);
    let sub_cf_tree = put_one_raw(
        &store,
        &Tree::new(vec![
            TreeEntry::conflict("conf.txt", Vec::new(), text_adds).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let root_cf_tree = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::sized(EntryKind::Tree, "sub", 0, sub_cf_tree).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let v_escape_at = tmp.path().join("v-escape");
    let (mut v_escape, _) = store
        .view(root_cf_tree, &v_escape_at, &ViewOptions::new())
        .unwrap();
    remove_sealed_all(v_escape_at.join("sub")).unwrap();
    fs::write(v_escape_at.join("sub"), b"not-a-directory").unwrap();
    assert_eq!(
        v_escape
            .resolve_conflict("sub/conf.txt", ConflictChoice::Side(0))
            .unwrap_err()
            .code(),
        "symlink_escape"
    );

    // 3. `View::update` over an untracked directory containing an empty subdirectory (`DirtyView`),
    // replacing existing regular files with a 2-add binary conflict and a parked `Fifo`, plus `ChunkedExecutable`.
    let bin1 = put_one_raw(&store, b"\x00\xffbin-one");
    let bin2 = put_one_raw(&store, b"\x00\xfebin-two");
    let mut bin_adds = vec![
        ConflictTerm::sized(EntryKind::Blob, 9, bin1).unwrap(),
        ConflictTerm::sized(EntryKind::Blob, 9, bin2).unwrap(),
    ];
    bin_adds.sort_by_key(ConflictTerm::canonical_key);

    let exec_chunk = put_one_raw(&store, b"#!/bin/sh\necho ok\n");
    let exec_rec = Recipe::new(
        18,
        vec![RecipeSegment::chunk(exec_chunk, 18).unwrap()],
        None,
    )
    .unwrap();
    let exec_rec_d = put_one_raw(&store, &exec_rec.encode());

    let t1 = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("bin.dat", 7, side_a).unwrap(),
            TreeEntry::blob("pipe", 7, side_b).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );
    let t2 = put_one(
        &store,
        &Tree::new(vec![
            TreeEntry::blob("bar", 7, side_a).unwrap(),
            TreeEntry::conflict("bin.dat", Vec::new(), bin_adds).unwrap(),
            TreeEntry::marker(EntryKind::Fifo, "pipe").unwrap(),
            TreeEntry::chunked_executable("run.sh", 18, exec_rec_d).unwrap(),
        ])
        .unwrap()
        .encode()
        .unwrap(),
    );

    let v_upd_at = tmp.path().join("v-upd");
    let (mut v_upd, _) = store.view(t1, &v_upd_at, &ViewOptions::new()).unwrap();
    fs::create_dir_all(v_upd_at.join("bar").join("empty_sub")).unwrap();
    assert_eq!(
        v_upd.update(t2, None, false).unwrap_err().code(),
        "dirty_view"
    );

    fs::remove_dir(v_upd_at.join("bar").join("empty_sub")).unwrap();
    let stats = v_upd.update(t2, None, false).unwrap();
    assert_eq!(stats.conflicts, 1);
    assert_eq!(stats.parked, 1);
    assert!(!v_upd_at.join("bin.dat").exists());
    assert!(!v_upd_at.join("pipe").exists());
    assert_eq!(
        fs::read(v_upd_at.join("run.sh")).unwrap(),
        b"#!/bin/sh\necho ok\n"
    );
}

#[test]
fn a_nested_file_reads_checks_out_sweeps_and_syncs() {
    let tmp = TempDir::new("nested-recipe");
    let store = make_store(tmp.path().join("store"));
    let data = prng_bytes(11, 6 * 1024 * 1024);

    let mut batch = store.batch().unwrap();
    let (root, size) = batch
        .put_chunked_stream(&mut data.as_slice(), 4096, 8192, 16384)
        .unwrap();
    assert_eq!(size, data.len() as u64);
    let tree = batch
        .put_tree(
            &Tree::new(vec![
                TreeEntry::chunked_blob("big.bin", size, *root.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    batch.commit().unwrap();

    let top = Recipe::decode(&store.get(root).unwrap()).unwrap();
    let groups = top.segments().len();
    assert!(groups >= 2);
    assert!(
        top.segments()
            .iter()
            .all(|segment| matches!(segment, RecipeSegment::Span { .. }))
    );

    // A read in one place opens one recipe below the root.
    let reader = store.open_recipe(root).unwrap();
    let mut range = [0u8; 100];
    assert_eq!(reader.read_at(3_000_000, &mut range).unwrap(), 100);
    assert_eq!(range, data[3_000_000..3_000_100]);
    assert_eq!(reader.recipes_decoded(), 1);

    // A read from start to end opens each recipe once.
    let reader = store.open_recipe(root).unwrap();
    let mut read = Vec::new();
    let mut part = vec![0u8; 10_000];
    loop {
        let n = reader.read_at(read.len() as u64, &mut part).unwrap();
        if n == 0 {
            break;
        }
        read.extend_from_slice(&part[..n]);
    }
    assert!(read == data);
    assert_eq!(reader.recipes_decoded(), groups);

    // A sweep keeps every recipe and chunk that the tree reaches.
    let options = SweepOptions {
        extra_roots: vec![tree],
        ..SweepOptions::default()
    };
    store.sweep(&options).unwrap();
    let at = tmp.path().join("view");
    let (view, _) = store.view(tree, &at, &ViewOptions::new()).unwrap();
    assert!(fs::read(at.join("big.bin")).unwrap() == data);
    let _ = fs::remove_dir_all(store.root().join("index").join("stat"));
    assert!(view.status(&mut StatusOptions::new()).unwrap().is_clean());

    let other = make_store(tmp.path().join("other"));
    let pack = store
        .export_pack(&[tree], &[], &ExportOptions::new())
        .unwrap();
    other.import_pack(&pack).unwrap();
    let reader = other.open_recipe(root).unwrap();
    let mut synced = vec![0u8; data.len()];
    assert_eq!(reader.read_at(0, &mut synced).unwrap(), data.len());
    assert!(synced == data);
}

#[test]
fn a_recipe_that_lists_every_chunk_in_one_level_still_reads() {
    let tmp = TempDir::new("flat-recipe");
    let store = make_store(tmp.path().join("store"));
    let data = prng_bytes(12, 1024 * 1024);
    let mut batch = store.batch().unwrap();
    let mut segments = Vec::new();
    for (offset, size) in fastcdc_chunks(&data, 4096, 8192, 16384).unwrap() {
        let chunk = batch.put(&data[offset..offset + size]).unwrap();
        segments.push(RecipeSegment::chunk(*chunk.as_bytes(), size as u64).unwrap());
    }
    assert!(segments.len() > 64);
    let flat = Recipe::new(data.len() as u64, segments, Some("fastcdc".to_owned())).unwrap();
    let flat = batch.put_structured(&flat.encode()).unwrap();
    batch.commit().unwrap();

    let reader = store.open_recipe(flat).unwrap();
    let mut read = vec![0u8; data.len()];
    assert_eq!(reader.read_at(0, &mut read).unwrap(), data.len());
    assert!(read == data);
    assert_eq!(reader.recipes_decoded(), 0);
    assert_eq!(store.open_object(flat).unwrap().recipes_decoded(), 0);
}
