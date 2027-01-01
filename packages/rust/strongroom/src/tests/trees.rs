//! Comprehensive unit tests for `tree`, `prolly`, `prolly_map`, `refs`, `dag`, `diff`,
//! and `merge`.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use livery_cbor::{Value, encode};
use livery_os::remove_sealed_all;

use super::*;
use crate::prolly::is_prolly_boundary_hash;

static NEXT_TEMP_ID: AtomicU64 = AtomicU64::new(1);

struct TempStoreDir {
    path: PathBuf,
}

impl TempStoreDir {
    fn new(tag: &str) -> Self {
        let id = NEXT_TEMP_ID.fetch_add(1, Ordering::Relaxed);
        let path =
            std::env::temp_dir().join(format!("sr-cov-trees-{}-{tag}-{id}", std::process::id()));
        let _ = remove_sealed_all(&path);
        Self { path }
    }
}

impl Drop for TempStoreDir {
    fn drop(&mut self) {
        let _ = remove_sealed_all(&self.path);
    }
}

fn new_test_store(tag: &str, namespaces: Vec<Namespace>) -> (TempStoreDir, Store) {
    let dir = TempStoreDir::new(tag);
    let mut opts = StoreOptions::new();
    opts.namespaces = namespaces;
    opts.durability = Some(DurabilityMode::None);
    opts.ref_lock_timeout = Duration::from_millis(50);
    let store = Store::create(&dir.path, Algorithm::Sha256, &opts).unwrap();
    (dir, store)
}

fn d32(byte: u8) -> [u8; DIGEST_SIZE] {
    [byte; DIGEST_SIZE]
}

fn cbor_bytes(val: &Value) -> Vec<u8> {
    encode(val).unwrap()
}

fn put_version(
    store: &Store,
    tree: [u8; DIGEST_SIZE],
    parents: Vec<[u8; DIGEST_SIZE]>,
    tag: &str,
) -> [u8; DIGEST_SIZE] {
    let ver = Version::new(
        tree,
        parents,
        BTreeMap::new(),
        None,
        vec![("tag".to_owned(), Value::Text(tag.to_owned()))],
    )
    .unwrap();
    let mut b = store.batch().unwrap();
    let d = b.put_version(&ver).unwrap();
    b.commit().unwrap();
    *d.as_bytes()
}

fn put_flat_dir(store: &Store, entries: Vec<TreeEntry>) -> [u8; DIGEST_SIZE] {
    let mut b = store.batch().unwrap();
    let mut bs = BatchBlockStore::new(&mut b);
    let (kind, root) = write_directory(&mut bs, entries, DEFAULT_BOUNDARY_MASK).unwrap();
    assert_eq!(kind, EntryKind::Tree);
    b.commit().unwrap();
    root
}

// ============================================================================
// 1. tree.rs coverage
// ============================================================================

#[test]
fn entry_kind_and_symlink_validation_coverage() {
    let all = [
        (0u64, EntryKind::Blob, "blob", true, false, false),
        (1, EntryKind::Executable, "executable", true, false, false),
        (2, EntryKind::Tree, "tree", true, false, false),
        (3, EntryKind::Symlink, "symlink", false, false, false),
        (4, EntryKind::Version, "version", true, false, false),
        (5, EntryKind::LargeDir, "large_dir", true, false, false),
        (6, EntryKind::Conflict, "conflict", false, false, false),
        (
            7,
            EntryKind::ChunkedBlob,
            "chunked_blob",
            true,
            false,
            false,
        ),
        (
            8,
            EntryKind::ChunkedExecutable,
            "chunked_executable",
            true,
            false,
            false,
        ),
        (16, EntryKind::BlockDev, "block_dev", false, true, false),
        (17, EntryKind::CharDev, "char_dev", false, true, false),
        (18, EntryKind::Fifo, "fifo", false, false, true),
        (19, EntryKind::Socket, "socket", false, false, true),
        (20, EntryKind::Whiteout, "whiteout", false, false, true),
    ];
    for (wire, expected, label, sized, dev, marker) in all {
        let parsed = EntryKind::from_u64(wire).unwrap();
        assert_eq!(parsed, expected);
        assert_eq!(u64::from(parsed.to_u8()), wire);
        assert_eq!(parsed.as_str(), label);
        assert_eq!(parsed.to_string(), label);
        assert_eq!(parsed.is_sized(), sized);
        assert_eq!(parsed.is_device(), dev);
        assert_eq!(parsed.is_marker(), marker);
    }
    assert_eq!(EntryKind::from_u64(9).unwrap_err().code(), "unknown_kind");
    assert_eq!(EntryKind::from_u64(99).unwrap_err().code(), "unknown_kind");

    assert_eq!(
        check_symlink_target("../ok/target").unwrap(),
        "../ok/target"
    );
    assert_eq!(check_symlink_target("").unwrap_err().code(), "invalid_path");
    assert_eq!(
        check_symlink_target("bad\0nul").unwrap_err().code(),
        "forbidden_char"
    );
    assert_eq!(
        check_symlink_target("/abs/path").unwrap_err().code(),
        "invalid_path"
    );
    assert_eq!(
        check_symlink_target("e\u{0301}").unwrap_err().code(),
        "not_nfc"
    );
}

#[test]
fn conflict_term_and_algebraic_simplification_coverage() {
    let mut aliases = BTreeMap::new();
    aliases.insert("git-sha1".to_owned(), vec![0x11; 20]);

    let blob_term = ConflictTerm::new(
        EntryKind::Blob,
        123,
        Some(d32(1)),
        None,
        0,
        0,
        aliases.clone(),
    )
    .unwrap();
    assert_eq!(blob_term.kind(), EntryKind::Blob);
    assert_eq!(blob_term.size(), 123);
    assert_eq!(blob_term.digest(), Some(&d32(1)));
    assert_eq!(blob_term.target(), None);
    assert_eq!(blob_term.major(), 0);
    assert_eq!(blob_term.minor(), 0);
    assert_eq!(blob_term.aliases(), &aliases);

    let sym_term = ConflictTerm::symlink("rel/link").unwrap();
    assert_eq!(sym_term.target(), Some("rel/link"));
    assert_eq!(sym_term.digest(), None);

    let dev_term =
        ConflictTerm::new(EntryKind::BlockDev, 0, None, None, 8, 1, BTreeMap::new()).unwrap();
    assert_eq!(dev_term.major(), 8);
    assert_eq!(dev_term.minor(), 1);

    let named = blob_term.to_tree_entry("data.bin").unwrap();
    assert_eq!(named.name(), "data.bin");
    assert_eq!(named.aliases(), &aliases);
    assert_eq!(ConflictTerm::from_tree_entry(&named).unwrap(), blob_term);

    // Validation refusals on ConflictTerm::new.
    assert_eq!(
        ConflictTerm::new(EntryKind::Conflict, 0, None, None, 0, 0, BTreeMap::new())
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        ConflictTerm::new(EntryKind::Blob, 0, None, None, 0, 0, BTreeMap::new())
            .unwrap_err()
            .code(),
        "invalid_digest"
    );
    assert_eq!(
        ConflictTerm::new(
            EntryKind::Blob,
            0,
            Some(d32(1)),
            Some("t".to_owned()),
            0,
            0,
            BTreeMap::new()
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );
    assert_eq!(
        ConflictTerm::new(
            EntryKind::Blob,
            0,
            Some(d32(1)),
            None,
            0,
            0,
            BTreeMap::from([(String::new(), vec![1])])
        )
        .unwrap_err()
        .code(),
        "invalid_key"
    );
    assert_eq!(
        ConflictTerm::new(EntryKind::Symlink, 0, None, None, 0, 0, BTreeMap::new())
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        ConflictTerm::new(
            EntryKind::Symlink,
            0,
            Some(d32(1)),
            Some("t".to_owned()),
            0,
            0,
            BTreeMap::new()
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );
    assert_eq!(
        ConflictTerm::new(
            EntryKind::Fifo,
            0,
            Some(d32(1)),
            None,
            0,
            0,
            BTreeMap::new()
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );
    assert_eq!(
        ConflictTerm::new(
            EntryKind::CharDev,
            0,
            None,
            Some("t".to_owned()),
            1,
            2,
            BTreeMap::new()
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );

    // Algebraic multiset simplification and conflict validation.
    let t_a = ConflictTerm::sized(EntryKind::Blob, 1, d32(0x10)).unwrap();
    let t_b = ConflictTerm::sized(EntryKind::Blob, 2, d32(0x20)).unwrap();
    let t_c = ConflictTerm::sized(EntryKind::Blob, 3, d32(0x30)).unwrap();
    assert!(t_a.canonical_key() < t_b.canonical_key());
    assert!(t_b.canonical_key() < t_c.canonical_key());

    assert_eq!(
        simplify_conflict_terms(&[t_a.clone(), t_a.clone()], std::slice::from_ref(&t_a)),
        SimplifiedConflict::Deleted
    );
    assert_eq!(
        simplify_conflict_terms(std::slice::from_ref(&t_a), &[t_a.clone(), t_b.clone()]),
        SimplifiedConflict::Resolved(t_b.clone())
    );
    assert_eq!(
        simplify_conflict_terms(&[t_a.clone(), t_a.clone()], &[t_b.clone(), t_b.clone()]),
        SimplifiedConflict::Conflict {
            removes: vec![t_a.clone(), t_a.clone()],
            adds: vec![t_b.clone(), t_b.clone()],
        }
    );

    assert_eq!(
        validate_conflict_terms(&[], &[], "test")
            .unwrap_err()
            .code(),
        "wrong_arity"
    );
    assert_eq!(
        validate_conflict_terms(&[], std::slice::from_ref(&t_a), "test")
            .unwrap_err()
            .code(),
        "wrong_arity"
    );
    assert_eq!(
        validate_conflict_terms(
            &[t_b.clone(), t_a.clone()],
            std::slice::from_ref(&t_c),
            "test"
        )
        .unwrap_err()
        .code(),
        "unsorted_entries"
    );
    assert_eq!(
        validate_conflict_terms(
            std::slice::from_ref(&t_a),
            &[t_c.clone(), t_b.clone()],
            "test"
        )
        .unwrap_err()
        .code(),
        "unsorted_entries"
    );
    assert_eq!(
        validate_conflict_terms(
            std::slice::from_ref(&t_a),
            &[t_a.clone(), t_b.clone()],
            "test"
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );

    let conflict_entry = TreeEntry::conflict("c.txt", vec![t_a], vec![t_b, t_c]).unwrap();
    assert_eq!(
        ConflictTerm::from_tree_entry(&conflict_entry)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
}

#[test]
fn tree_entry_constructors_getters_and_prolly_entry_codecs() {
    let aliases = BTreeMap::from([("b".to_owned(), vec![1, 2]), ("aa".to_owned(), vec![3, 4])]);
    let blob = TreeEntry::blob("blob.txt", 10, d32(1))
        .unwrap()
        .with_aliases(aliases.clone())
        .unwrap();
    assert_eq!(blob.kind(), EntryKind::Blob);
    assert_eq!(blob.name(), "blob.txt");
    assert_eq!(blob.size(), 10);
    assert_eq!(blob.digest(), Some(&d32(1)));
    assert_eq!(blob.aliases(), &aliases);

    let exe = TreeEntry::executable("run.sh", 5, d32(2)).unwrap();
    assert_eq!(exe.kind(), EntryKind::Executable);

    let sym = TreeEntry::symlink("lnk", "blob.txt").unwrap();
    assert_eq!(sym.target(), Some("blob.txt"));
    assert_eq!(
        sym.clone().with_aliases(aliases).unwrap_err().code(),
        "invalid_format"
    );

    let blk = TreeEntry::device(EntryKind::BlockDev, "sda", 8, 0).unwrap();
    assert_eq!(blk.major(), 8);
    assert_eq!(blk.minor(), 0);
    let chr = TreeEntry::device(EntryKind::CharDev, "null", 1, 3).unwrap();
    assert_eq!(chr.major(), 1);
    assert_eq!(chr.minor(), 3);
    assert_eq!(
        TreeEntry::device(EntryKind::Blob, "bad", 0, 0)
            .unwrap_err()
            .code(),
        "unknown_kind"
    );

    let fifo = TreeEntry::marker(EntryKind::Fifo, "pipe").unwrap();
    let sock = TreeEntry::marker(EntryKind::Socket, "sock").unwrap();
    let white = TreeEntry::marker(EntryKind::Whiteout, "wh").unwrap();
    assert_eq!(fifo.kind(), EntryKind::Fifo);
    assert_eq!(sock.kind(), EntryKind::Socket);
    assert_eq!(white.kind(), EntryKind::Whiteout);
    assert_eq!(
        TreeEntry::marker(EntryKind::Blob, "bad")
            .unwrap_err()
            .code(),
        "unknown_kind"
    );

    let t1 = ConflictTerm::sized(EntryKind::Blob, 1, d32(1)).unwrap();
    let t2 = ConflictTerm::sized(EntryKind::Executable, 2, d32(2)).unwrap();
    let t3 = ConflictTerm::symlink("target").unwrap();
    let mut adds = vec![t2, t3];
    adds.sort_by_key(ConflictTerm::canonical_key);
    let conf = TreeEntry::conflict("conf", vec![t1.clone()], adds.clone()).unwrap();
    assert_eq!(conf.removes(), &[t1]);
    assert_eq!(conf.adds(), adds.as_slice());

    // Roundtrip encode_prolly_value -> decode_prolly_entry for every shape.
    for entry in [&blob, &exe, &sym, &blk, &chr, &fifo, &sock, &white, &conf] {
        let raw_val = entry.encode_prolly_value();
        let decoded =
            TreeEntry::decode_prolly_entry(entry.name().as_bytes(), &raw_val, Profile::Permissive)
                .unwrap();
        assert_eq!(&decoded, entry);
    }

    // decode_prolly_entry refusals.
    assert_eq!(
        TreeEntry::decode_prolly_entry(&[0xFF], &[0x81, 18], Profile::Permissive)
            .unwrap_err()
            .code(),
        "invalid_utf8"
    );
    assert_eq!(
        TreeEntry::decode_prolly_entry(b"ok", &cbor_bytes(&Value::Int(1)), Profile::Permissive)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        TreeEntry::decode_prolly_entry(
            b"ok",
            &cbor_bytes(&Value::Array(vec![])),
            Profile::Permissive
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );
    assert_eq!(
        TreeEntry::decode_prolly_entry(
            b"ok",
            &cbor_bytes(&Value::Array(vec![Value::Text("bad".to_owned())])),
            Profile::Permissive
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );
    assert_eq!(
        TreeEntry::decode_prolly_entry(
            b"ok",
            &cbor_bytes(&Value::Array(vec![Value::Int(6), Value::Array(vec![])])),
            Profile::Permissive
        )
        .unwrap_err()
        .code(),
        "wrong_arity"
    );
    assert_eq!(
        TreeEntry::decode_prolly_entry(
            b"ok",
            &cbor_bytes(&Value::Array(vec![
                Value::Int(6),
                Value::Int(0),
                Value::Array(vec![])
            ])),
            Profile::Permissive
        )
        .unwrap_err()
        .code(),
        "wrong_arity"
    );
    assert_eq!(
        TreeEntry::decode_prolly_entry(
            b"ok",
            &cbor_bytes(&Value::Array(vec![
                Value::Int(6),
                Value::Array(vec![]),
                Value::Int(0)
            ])),
            Profile::Permissive
        )
        .unwrap_err()
        .code(),
        "wrong_arity"
    );
    assert_eq!(
        TreeEntry::decode_prolly_entry(
            b"ok",
            &cbor_bytes(&Value::Array(vec![
                Value::Int(6),
                Value::Array(vec![Value::Int(0)]),
                Value::Array(vec![])
            ])),
            Profile::Permissive
        )
        .unwrap_err()
        .code(),
        "wrong_arity"
    );
    assert_eq!(
        TreeEntry::decode_prolly_entry(
            b"ok",
            &cbor_bytes(&Value::Array(vec![
                Value::Int(6),
                Value::Array(vec![]),
                Value::Array(vec![Value::Int(0)])
            ])),
            Profile::Permissive
        )
        .unwrap_err()
        .code(),
        "wrong_arity"
    );
}

#[test]
fn flat_tree_and_tree_ref_roundtrip_and_refusals() {
    let empty_tree = Tree::default();
    assert!(empty_tree.is_empty());
    assert_eq!(empty_tree.len(), 0);
    assert_eq!(empty_tree.byte_total(), 0);
    let empty_raw = empty_tree.encode().unwrap();
    let empty_ref = TreeRef::new(&empty_raw, Profile::Portable).unwrap();
    assert!(empty_ref.is_empty());
    assert_eq!(empty_ref.len(), 0);
    assert_eq!(empty_ref.byte_total(), 0);
    assert_eq!(empty_ref.get_index(0), None);
    assert_eq!(empty_ref.lookup("x"), None);

    let e_blob = TreeEntry::blob("b_blob", 42, d32(1))
        .unwrap()
        .with_aliases(BTreeMap::from([("sha1".to_owned(), vec![9; 20])]))
        .unwrap();
    let mut e_conf_adds = vec![
        ConflictTerm::sized(EntryKind::Blob, 2, d32(3)).unwrap(),
        ConflictTerm::symlink("b_blob").unwrap(),
    ];
    e_conf_adds.sort_by_key(ConflictTerm::canonical_key);
    let e_conf = TreeEntry::conflict(
        "c_conf",
        vec![ConflictTerm::sized(EntryKind::Blob, 1, d32(2)).unwrap()],
        e_conf_adds,
    )
    .unwrap();
    let e_dev = TreeEntry::device(EntryKind::BlockDev, "d_dev", 7, 9).unwrap();
    let e_fifo = TreeEntry::marker(EntryKind::Fifo, "a_fifo").unwrap();
    let e_sym = TreeEntry::symlink("e_sym", "b_blob").unwrap();

    // Unsorted rejected by Tree::new, accepted by Tree::from_unsorted.
    assert_eq!(
        Tree::new(vec![e_blob.clone(), e_fifo.clone()])
            .unwrap_err()
            .code(),
        "unsorted_entries"
    );
    let tree = Tree::from_unsorted(vec![e_sym, e_blob.clone(), e_fifo, e_dev, e_conf]).unwrap();
    assert!(!tree.is_empty());
    assert_eq!(tree.len(), 5);
    assert_eq!(tree.byte_total(), 42);
    assert_eq!(tree.get("b_blob"), Some(&e_blob));
    assert_eq!(tree.get("missing"), None);

    let encoded = tree.encode().unwrap();
    let decoded = Tree::decode(&encoded, Profile::Permissive).unwrap();
    assert_eq!(decoded, tree);

    let view = TreeRef::new(&encoded, Profile::Permissive).unwrap();
    assert!(!view.is_empty());
    assert_eq!(view.len(), 5);
    assert_eq!(view.byte_total(), 42);
    assert_eq!(view.get_index(5), None);

    let items: Vec<EntryRef<'_>> = view.iter().collect();
    assert_eq!(items.len(), 5);
    assert_eq!(items[0].kind(), EntryKind::Fifo);
    assert_eq!(items[0].name(), "a_fifo");
    assert_eq!(items[0].size(), 0);

    assert_eq!(items[1].kind(), EntryKind::Blob);
    assert_eq!(items[1].size(), 42);
    assert_eq!(items[1].digest(), Some(&d32(1)));
    assert!(items[1].aliases_raw().is_some());
    assert!(items[1].removes_raw().is_none());
    assert!(items[1].adds_raw().is_none());

    assert_eq!(items[2].kind(), EntryKind::Conflict);
    assert!(items[2].removes_raw().is_some());
    assert!(items[2].adds_raw().is_some());

    assert_eq!(items[3].kind(), EntryKind::BlockDev);
    assert_eq!(items[3].major(), 7);
    assert_eq!(items[3].minor(), 9);

    assert_eq!(items[4].kind(), EntryKind::Symlink);
    assert_eq!(items[4].target(), Some("b_blob"));

    for name in ["a_fifo", "b_blob", "c_conf", "d_dev", "e_sym"] {
        assert_eq!(view.lookup(name).unwrap().name(), name);
    }
    assert_eq!(view.lookup("00_before"), None);
    assert_eq!(view.lookup("c_mid"), None);
    assert_eq!(view.lookup("zz_after"), None);

    // > 256 entries rejected by Tree::new.
    let too_many: Vec<TreeEntry> = (0..=MAX_FLAT_TREE_ENTRIES)
        .map(|i| TreeEntry::marker(EntryKind::Fifo, format!("f{i:04}")).unwrap())
        .collect();
    assert_eq!(Tree::new(too_many).unwrap_err().code(), "size_mismatch");

    // <= 256 entries exceeding 16384 encoded bytes rejected by Tree::encode.
    let big_alias = BTreeMap::from([("big".to_owned(), vec![0xAA; 120])]);
    let heavy_entries: Vec<TreeEntry> = (0..160)
        .map(|i| {
            TreeEntry::blob(format!("entry_{i:04}"), 1, d32(1))
                .unwrap()
                .with_aliases(big_alias.clone())
                .unwrap()
        })
        .collect();
    let heavy_tree = Tree::new(heavy_entries).unwrap();
    assert_eq!(heavy_tree.encode().unwrap_err().code(), "size_mismatch");

    // Oversized raw slice rejected by Tree::decode and TreeRef::new.
    let oversized = vec![0u8; MAX_FLAT_TREE_BYTES + 1];
    assert_eq!(
        Tree::decode(&oversized, Profile::Permissive)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );
    assert_eq!(
        TreeRef::new(&oversized, Profile::Permissive)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );
}

#[test]
fn flat_tree_and_prolly_dir_wire_refusal_matrix() {
    let magic = Value::Bytes(MAGIC_TREE.to_vec());
    let d_val = Value::Bytes(d32(5).to_vec());

    let bad_trees: Vec<(Value, &str)> = vec![
        (Value::Int(0), "wrong_arity"),
        (
            Value::Array(vec![magic.clone(), Value::Int(0), Value::Int(0)]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                Value::Int(1),
                Value::Int(0),
                Value::Int(0),
                Value::Array(vec![]),
            ]),
            "bad_magic",
        ),
        (
            Value::Array(vec![
                Value::Bytes(b"SRP1".to_vec()),
                Value::Int(0),
                Value::Int(0),
                Value::Array(vec![]),
            ]),
            "bad_magic",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Text("x".to_owned()),
                Value::Int(0),
                Value::Array(vec![]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Text("x".to_owned()),
                Value::Array(vec![]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(0),
                Value::Int(0),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![]),
            ]),
            "size_mismatch",
        ),
        // byte_total mismatch
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(99),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    Value::Text("a".to_owned()),
                    Value::Int(10),
                    d_val.clone(),
                ])]),
            ]),
            "size_mismatch",
        ),
        // Unsorted entries
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(2),
                Value::Int(0),
                Value::Array(vec![
                    Value::Array(vec![Value::Int(18), Value::Text("b".to_owned())]),
                    Value::Array(vec![Value::Int(18), Value::Text("a".to_owned())]),
                ]),
            ]),
            "unsorted_entries",
        ),
        // Entry shape refusals
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Int(0)]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![Value::Int(18)])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Text("bad".to_owned()),
                    Value::Text("a".to_owned()),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![Value::Int(18), Value::Int(1)])]),
            ]),
            "invalid_format",
        ),
        // Sized tail refusals
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    Value::Text("a".to_owned()),
                    Value::Int(1),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    Value::Text("a".to_owned()),
                    Value::Text("sz".to_owned()),
                    d_val.clone(),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    Value::Text("a".to_owned()),
                    Value::Int(0),
                    Value::Int(5),
                ])]),
            ]),
            "invalid_digest",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    Value::Text("a".to_owned()),
                    Value::Int(0),
                    Value::Bytes(vec![1, 2, 3]),
                ])]),
            ]),
            "invalid_digest",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    Value::Text("a".to_owned()),
                    Value::Int(0),
                    d_val.clone(),
                    Value::Int(1),
                ])]),
            ]),
            "empty_collection",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    Value::Text("a".to_owned()),
                    Value::Int(0),
                    d_val.clone(),
                    Value::Map(livery_cbor::Map::new()),
                ])]),
            ]),
            "empty_collection",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    Value::Text("a".to_owned()),
                    Value::Int(0),
                    d_val.clone(),
                    {
                        let mut m = livery_cbor::Map::new();
                        m.insert("", Value::Bytes(vec![1]));
                        Value::Map(m)
                    },
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(0),
                    Value::Text("a".to_owned()),
                    Value::Int(0),
                    d_val.clone(),
                    {
                        let mut m = livery_cbor::Map::new();
                        m.insert("k", Value::Text("v".to_owned()));
                        Value::Map(m)
                    },
                ])]),
            ]),
            "invalid_format",
        ),
        // Symlink, device, marker, and conflict entry refusals
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(3),
                    Value::Text("a".to_owned()),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(3),
                    Value::Text("a".to_owned()),
                    Value::Int(9),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(16),
                    Value::Text("a".to_owned()),
                    Value::Int(1),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(16),
                    Value::Text("a".to_owned()),
                    Value::Text("maj".to_owned()),
                    Value::Int(0),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(16),
                    Value::Text("a".to_owned()),
                    Value::Int(1),
                    Value::Text("min".to_owned()),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(18),
                    Value::Text("a".to_owned()),
                    Value::Int(0),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![]),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Int(0),
                    Value::Array(vec![]),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![]),
                    Value::Int(0),
                ])]),
            ]),
            "wrong_arity",
        ),
        // Conflict term refusals (non-array, empty array, non-int kind, nested KIND_CONFLICT)
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![]),
                    Value::Array(vec![Value::Int(0)]),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![]),
                    Value::Array(vec![Value::Array(vec![])]),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![]),
                    Value::Array(vec![Value::Array(vec![Value::Text("k".to_owned())])]),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![]),
                    Value::Array(vec![Value::Array(vec![Value::Int(6)])]),
                ])]),
            ]),
            "invalid_format",
        ),
        // Conflict array order, arity, and disjointness refusals
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![]),
                    Value::Array(vec![]),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![]),
                    Value::Array(vec![Value::Array(vec![Value::Int(18)])]),
                ])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![
                        Value::Array(vec![Value::Int(19)]),
                        Value::Array(vec![Value::Int(18)]),
                    ]),
                    Value::Array(vec![Value::Array(vec![Value::Int(20)])]),
                ])]),
            ]),
            "unsorted_entries",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![]),
                    Value::Array(vec![
                        Value::Array(vec![Value::Int(19)]),
                        Value::Array(vec![Value::Int(18)]),
                    ]),
                ])]),
            ]),
            "unsorted_entries",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(1),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Int(6),
                    Value::Text("a".to_owned()),
                    Value::Array(vec![
                        Value::Array(vec![Value::Int(18)]),
                        Value::Array(vec![Value::Int(20)]),
                    ]),
                    Value::Array(vec![
                        Value::Array(vec![Value::Int(19)]),
                        Value::Array(vec![Value::Int(20)]),
                    ]),
                ])]),
            ]),
            "invalid_format",
        ),
    ];

    for (val, code) in &bad_trees {
        let raw = cbor_bytes(val);
        assert_eq!(
            Tree::decode(&raw, Profile::Permissive).unwrap_err().code(),
            *code
        );
        assert_eq!(
            TreeRef::new(&raw, Profile::Permissive).unwrap_err().code(),
            *code
        );
    }

    // Valid conflict where rem > add so both two-pointer advance directions run.
    let valid_two_ptr = cbor_bytes(&Value::Array(vec![
        magic.clone(),
        Value::Int(1),
        Value::Int(0),
        Value::Array(vec![Value::Array(vec![
            Value::Int(6),
            Value::Text("a".to_owned()),
            Value::Array(vec![
                Value::Array(vec![Value::Int(18)]),
                Value::Array(vec![Value::Int(20)]),
            ]),
            Value::Array(vec![Value::Array(vec![Value::Int(19)])]),
        ])]),
    ]));
    assert!(TreeRef::new(&valid_two_ptr, Profile::Permissive).is_ok());

    // 257 tiny entries fit in < 16 KiB and trigger declared_count > 256 in TreeRef::new.
    let entries_257: Vec<Value> = (0..=MAX_FLAT_TREE_ENTRIES)
        .map(|i| Value::Array(vec![Value::Int(18), Value::Text(format!("f{i:03}"))]))
        .collect();
    let raw_257 = cbor_bytes(&Value::Array(vec![
        magic,
        Value::Int((MAX_FLAT_TREE_ENTRIES as i128) + 1),
        Value::Int(0),
        Value::Array(entries_257),
    ]));
    assert!(raw_257.len() < MAX_FLAT_TREE_BYTES);
    assert_eq!(
        TreeRef::new(&raw_257, Profile::Permissive)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );

    // validate_prolly_directory_entry_raw branches via ProllyNodeRef::new(MapKind::Directory).
    let dir_leaf_wrap = |key: Vec<u8>, val: Value| -> Vec<u8> {
        cbor_bytes(&Value::Array(vec![
            Value::Bytes(MAGIC_PROLLY.to_vec()),
            Value::Int(1),
            Value::Int(0),
            Value::Array(vec![Value::Array(vec![Value::Bytes(key), val])]),
        ]))
    };
    assert_eq!(
        ProllyNodeRef::new(&dir_leaf_wrap(
            vec![0xFF],
            Value::Array(vec![Value::Int(18)])
        ))
        .unwrap_err()
        .code(),
        "invalid_utf8"
    );
    assert_eq!(
        ProllyNodeRef::new(&dir_leaf_wrap(b"a".to_vec(), Value::Int(0)))
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        ProllyNodeRef::new(&dir_leaf_wrap(b"a".to_vec(), Value::Array(vec![])))
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert_eq!(
        ProllyNodeRef::new(&dir_leaf_wrap(
            b"a".to_vec(),
            Value::Array(vec![Value::Text("bad".to_owned())])
        ))
        .unwrap_err()
        .code(),
        "invalid_format"
    );
    assert_eq!(
        ProllyNodeRef::new(&dir_leaf_wrap(
            b"a".to_vec(),
            Value::Array(vec![Value::Int(6), Value::Array(vec![])])
        ))
        .unwrap_err()
        .code(),
        "wrong_arity"
    );
    assert_eq!(
        ProllyNodeRef::new(&dir_leaf_wrap(
            b"a".to_vec(),
            Value::Array(vec![Value::Int(6), Value::Int(0), Value::Array(vec![])])
        ))
        .unwrap_err()
        .code(),
        "wrong_arity"
    );
    assert_eq!(
        ProllyNodeRef::new(&dir_leaf_wrap(
            b"a".to_vec(),
            Value::Array(vec![Value::Int(6), Value::Array(vec![]), Value::Int(0)])
        ))
        .unwrap_err()
        .code(),
        "wrong_arity"
    );
    assert!(
        ProllyNodeRef::new(&dir_leaf_wrap(
            b"a".to_vec(),
            Value::Array(vec![
                Value::Int(6),
                Value::Array(vec![Value::Array(vec![Value::Int(18)])]),
                Value::Array(vec![Value::Array(vec![Value::Int(19)])]),
            ])
        ))
        .is_ok()
    );
}

// ============================================================================
// 2. prolly.rs coverage
// ============================================================================

#[test]
fn prolly_types_boundaries_ref_keys_and_node_ref_coverage() {
    for (raw, kind, label) in [
        (0u64, MapKind::Generic, "generic"),
        (1, MapKind::Directory, "directory"),
        (2, MapKind::Refs, "refs"),
        (3, MapKind::BlobMap, "blob_map"),
    ] {
        assert_eq!(MapKind::from_u64(raw).unwrap(), kind);
        assert_eq!(u64::from(kind.to_u8()), raw);
        assert_eq!(kind.as_str(), label);
        assert_eq!(kind.to_string(), label);
    }
    assert_eq!(MapKind::from_u64(4).unwrap_err().code(), "unknown_kind");

    // Boundary edge cases (MAX_PROLLY_LEVEL, mask == 0, shift > 32, shift == 32).
    assert!(!is_prolly_boundary_hash(MAX_PROLLY_LEVEL, 0, 1));
    assert!(!is_prolly_boundary_hash(0, 0, 0));
    assert!(!is_prolly_boundary_hash(10, 0, DEFAULT_BOUNDARY_MASK));
    assert!(is_prolly_boundary_hash(3, 0, 0xFF));
    assert!(!is_prolly_boundary_hash(3, 1, 0xFF));

    assert!(!is_prolly_boundary(
        MAX_PROLLY_LEVEL,
        b"k",
        DEFAULT_BOUNDARY_MASK
    ));
    assert!(!is_prolly_boundary(0, b"k", 0));
    assert!(!is_prolly_boundary(10, b"k", DEFAULT_BOUNDARY_MASK));
    let _ = is_prolly_boundary(3, b"k", 0xFF);

    // validate_ref_key branches.
    assert_eq!(validate_ref_key(b"heads/main").unwrap(), "heads/main");
    assert_eq!(
        validate_ref_key(&[0xFF]).unwrap_err().code(),
        "invalid_utf8"
    );
    assert_eq!(validate_ref_key(b"").unwrap_err().code(), "invalid_path");
    assert_eq!(
        validate_ref_key(b"a\0b").unwrap_err().code(),
        "invalid_path"
    );
    assert_eq!(
        validate_ref_key("e\u{0301}".as_bytes()).unwrap_err().code(),
        "not_nfc"
    );
    assert_eq!(
        validate_ref_key(b"/lead").unwrap_err().code(),
        "invalid_path"
    );
    assert_eq!(
        validate_ref_key(b"trail/").unwrap_err().code(),
        "invalid_path"
    );
    assert_eq!(
        validate_ref_key(b"a//b").unwrap_err().code(),
        "invalid_path"
    );
    assert_eq!(
        validate_ref_key(b"a/./b").unwrap_err().code(),
        "invalid_path"
    );
    assert_eq!(
        validate_ref_key(b"a/../b").unwrap_err().code(),
        "invalid_path"
    );

    // ProllyChild, ProllyLeaf, ProllyInternal, ProllyNode.
    assert_eq!(
        ProllyChild::new(b"a".to_vec(), d32(1), 0, 0)
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    let c1 = ProllyChild::new(b"a".to_vec(), d32(1), 2, 10).unwrap();
    let c2 = ProllyChild::new(b"b".to_vec(), d32(2), 3, 20).unwrap();
    assert_eq!(c1.max_key(), b"a");
    assert_eq!(c1.child(), &d32(1));
    assert_eq!(c1.subtree_count(), 2);
    assert_eq!(c1.subtree_bytes(), 10);

    assert_eq!(
        ProllyLeaf::new(
            MapKind::Generic,
            vec![
                (b"b".to_vec(), Value::Int(1)),
                (b"a".to_vec(), Value::Int(2)),
            ]
        )
        .unwrap_err()
        .code(),
        "unsorted_entries"
    );
    assert_eq!(
        ProllyLeaf::new(
            MapKind::Refs,
            vec![(b"main".to_vec(), Value::Int(i128::MAX))]
        )
        .unwrap_err()
        .code(),
        "invalid_cbor"
    );
    let unencodable_leaf = ProllyLeaf::new(
        MapKind::Generic,
        vec![(b"main".to_vec(), Value::Int(i128::MAX))],
    )
    .unwrap();
    assert_eq!(unencodable_leaf.level(), 0);
    assert_eq!(
        unencodable_leaf.encode().unwrap_err().code(),
        "invalid_cbor"
    );

    // MapKind::Refs (`[+ [digest, ?meta]]`) and MapKind::BlobMap schema validations.
    assert!(
        ProllyLeaf::new(
            MapKind::Refs,
            vec![
                (
                    b"a".to_vec(),
                    Value::Array(vec![Value::Array(vec![Value::Bytes(d32(1).to_vec())])]),
                ),
                (
                    b"b".to_vec(),
                    Value::Array(vec![
                        Value::Array(vec![Value::Bytes(d32(1).to_vec())]),
                        Value::Array(vec![Value::Bytes(d32(2).to_vec()), {
                            let mut m = livery_cbor::Map::new();
                            m.insert("role".to_owned(), Value::Text("primary".to_owned()));
                            Value::Map(m)
                        },]),
                    ]),
                ),
            ]
        )
        .is_ok()
    );
    assert_eq!(
        ProllyLeaf::new(MapKind::Refs, vec![(b"a".to_vec(), Value::Array(vec![]))])
            .unwrap_err()
            .code(),
        "empty_collection"
    );
    assert_eq!(
        ProllyLeaf::new(
            MapKind::Refs,
            vec![(
                b"a".to_vec(),
                Value::Array(vec![Value::Array(vec![Value::Bytes(vec![1, 2])])])
            )]
        )
        .unwrap_err()
        .code(),
        "invalid_digest"
    );
    assert_eq!(
        ProllyLeaf::new(
            MapKind::Refs,
            vec![(
                b"a".to_vec(),
                Value::Array(vec![
                    Value::Array(vec![Value::Bytes(d32(2).to_vec())]),
                    Value::Array(vec![Value::Bytes(d32(1).to_vec())]),
                ])
            )]
        )
        .unwrap_err()
        .code(),
        "unsorted_entries"
    );
    assert_eq!(
        ProllyLeaf::new(MapKind::Refs, vec![(b"a".to_vec(), Value::Int(7))])
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    assert!(
        ProllyLeaf::new(
            MapKind::BlobMap,
            vec![(b"k".to_vec(), Value::Bytes(d32(9).to_vec()))]
        )
        .is_ok()
    );
    assert_eq!(
        ProllyLeaf::new(
            MapKind::BlobMap,
            vec![(b"k".to_vec(), Value::Bytes(vec![1]))]
        )
        .unwrap_err()
        .code(),
        "invalid_digest"
    );

    assert_eq!(
        ProllyInternal::new(MapKind::Generic, 0, vec![c1.clone()])
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        ProllyInternal::new(MapKind::Generic, 1, vec![])
            .unwrap_err()
            .code(),
        "empty_collection"
    );
    assert_eq!(
        ProllyInternal::new(MapKind::Generic, 1, vec![c2.clone(), c1.clone()])
            .unwrap_err()
            .code(),
        "unsorted_entries"
    );

    let leaf_node = ProllyNode::Leaf(
        ProllyLeaf::new(MapKind::Generic, vec![(b"k".to_vec(), Value::Int(5))]).unwrap(),
    );
    assert_eq!(leaf_node.map_kind(), MapKind::Generic);
    assert_eq!(leaf_node.level(), 0);
    let leaf_bytes = leaf_node.encode().unwrap();
    assert_eq!(decode_prolly_node(&leaf_bytes).unwrap(), leaf_node);

    let int_node =
        ProllyNode::Internal(ProllyInternal::new(MapKind::Generic, 2, vec![c1, c2]).unwrap());
    assert_eq!(int_node.map_kind(), MapKind::Generic);
    assert_eq!(int_node.level(), 2);
    let int_bytes = int_node.encode().unwrap();
    assert_eq!(decode_prolly_node(&int_bytes).unwrap(), int_node);
}

#[test]
fn prolly_node_ref_refusals_and_strided_binary_search() {
    #[cfg(target_pointer_width = "64")]
    {
        let giant = vec![0u8; (u32::MAX as usize) + 1];
        assert_eq!(
            ProllyNodeRef::new(&giant).unwrap_err().code(),
            "out_of_range"
        );
    }

    let magic = Value::Bytes(MAGIC_PROLLY.to_vec());
    let d_val = Value::Bytes(d32(4).to_vec());
    let bad_nodes: Vec<(Value, &str)> = vec![
        (Value::Int(0), "wrong_arity"),
        (
            Value::Array(vec![magic.clone(), Value::Int(0), Value::Int(0)]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                Value::Int(0),
                Value::Int(0),
                Value::Int(0),
                Value::Array(vec![]),
            ]),
            "bad_magic",
        ),
        (
            Value::Array(vec![
                Value::Bytes(b"SRT1".to_vec()),
                Value::Int(0),
                Value::Int(0),
                Value::Array(vec![]),
            ]),
            "bad_magic",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Text("x".to_owned()),
                Value::Int(0),
                Value::Array(vec![]),
            ]),
            "unknown_kind",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(-1),
                Value::Int(0),
                Value::Array(vec![]),
            ]),
            "unknown_kind",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Text("x".to_owned()),
                Value::Array(vec![]),
            ]),
            "out_of_range",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(-1),
                Value::Array(vec![]),
            ]),
            "out_of_range",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(256),
                Value::Array(vec![]),
            ]),
            "out_of_range",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(0),
                Value::Int(0),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(1),
                Value::Array(vec![]),
            ]),
            "empty_collection",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(0),
                Value::Array(vec![Value::Int(0)]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![Value::Bytes(b"a".to_vec())])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(0),
                Value::Array(vec![Value::Array(vec![
                    Value::Text("a".to_owned()),
                    Value::Int(1),
                ])]),
            ]),
            "invalid_key",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(0),
                Value::Array(vec![
                    Value::Array(vec![Value::Bytes(b"b".to_vec()), Value::Int(1)]),
                    Value::Array(vec![Value::Bytes(b"a".to_vec()), Value::Int(2)]),
                ]),
            ]),
            "unsorted_entries",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(1),
                Value::Array(vec![Value::Int(0)]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(1),
                Value::Array(vec![Value::Array(vec![Value::Bytes(b"a".to_vec())])]),
            ]),
            "wrong_arity",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(1),
                Value::Array(vec![Value::Array(vec![
                    Value::Text("a".to_owned()),
                    d_val.clone(),
                    Value::Int(1),
                    Value::Int(1),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(1),
                Value::Array(vec![
                    Value::Array(vec![
                        Value::Bytes(b"b".to_vec()),
                        d_val.clone(),
                        Value::Int(1),
                        Value::Int(1),
                    ]),
                    Value::Array(vec![
                        Value::Bytes(b"a".to_vec()),
                        d_val.clone(),
                        Value::Int(1),
                        Value::Int(1),
                    ]),
                ]),
            ]),
            "unsorted_entries",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(1),
                Value::Array(vec![Value::Array(vec![
                    Value::Bytes(b"a".to_vec()),
                    d_val.clone(),
                    Value::Text("bad".to_owned()),
                    Value::Int(1),
                ])]),
            ]),
            "invalid_format",
        ),
        (
            Value::Array(vec![
                magic.clone(),
                Value::Int(0),
                Value::Int(1),
                Value::Array(vec![Value::Array(vec![
                    Value::Bytes(b"a".to_vec()),
                    d_val.clone(),
                    Value::Int(0),
                    Value::Int(1),
                ])]),
            ]),
            "out_of_range",
        ),
        (
            Value::Array(vec![
                magic,
                Value::Int(0),
                Value::Int(1),
                Value::Array(vec![Value::Array(vec![
                    Value::Bytes(b"a".to_vec()),
                    d_val,
                    Value::Int(1),
                    Value::Text("bad".to_owned()),
                ])]),
            ]),
            "invalid_format",
        ),
    ];
    for (val, code) in &bad_nodes {
        let raw = cbor_bytes(val);
        assert_eq!(ProllyNodeRef::new(&raw).unwrap_err().code(), *code);
    }

    // Empty leaf view.
    let empty_leaf = ProllyLeaf::new(MapKind::Generic, vec![])
        .unwrap()
        .encode()
        .unwrap();
    let empty_view = ProllyNodeRef::new(&empty_leaf).unwrap();
    assert!(empty_view.is_empty());
    assert_eq!(empty_view.len(), 0);
    assert_eq!(empty_view.lookup_leaf(b"a"), None);
    assert_eq!(empty_view.lookup_child(b"a"), None);

    // > 512 entries leaf (stride = 2) to cover strided checkpoint binary search and scan.
    let big_entries: Vec<(Vec<u8>, Value)> = (0..600u32)
        .map(|i| {
            let k = format!("k{:04}", i * 2).into_bytes();
            (k, Value::Int(i128::from(i)))
        })
        .collect();
    let big_leaf_raw = ProllyLeaf::new(MapKind::Generic, big_entries)
        .unwrap()
        .encode()
        .unwrap();
    let big_leaf_view = ProllyNodeRef::new(&big_leaf_raw).unwrap();
    assert!(!big_leaf_view.is_empty());
    assert_eq!(big_leaf_view.len(), 600);
    assert_eq!(big_leaf_view.lookup_child(b"k0000"), None);
    assert_eq!(big_leaf_view.lookup_leaf(b"a_before"), None);
    assert_eq!(big_leaf_view.lookup_leaf(b"z_after"), None);
    for i in [0u32, 1, 2, 3, 255, 256, 598, 599] {
        let hit_key = format!("k{:04}", i * 2);
        assert!(big_leaf_view.lookup_leaf(hit_key.as_bytes()).is_some());
        let miss_key = format!("k{:04}", i * 2 + 1);
        assert_eq!(big_leaf_view.lookup_leaf(miss_key.as_bytes()), None);
    }

    // > 512 children internal node (stride = 2).
    let big_children: Vec<ProllyChild> = (0..600u32)
        .map(|i| {
            ProllyChild::new(
                format!("m{:04}", i * 2).into_bytes(),
                d32((i & 0xFF) as u8),
                1,
                8,
            )
            .unwrap()
        })
        .collect();
    let big_int_raw = ProllyInternal::new(MapKind::Generic, 1, big_children)
        .unwrap()
        .encode();
    let big_int_view = ProllyNodeRef::new(&big_int_raw).unwrap();
    assert_eq!(big_int_view.len(), 600);
    assert_eq!(big_int_view.lookup_leaf(b"m0000"), None);
    assert_eq!(
        big_int_view.lookup_child(b"a_before").unwrap().max_key,
        b"m0000"
    );
    for i in [0u32, 1, 2, 3, 300, 301, 598, 599] {
        let exact = format!("m{:04}", i * 2);
        assert_eq!(
            big_int_view.lookup_child(exact.as_bytes()).unwrap().max_key,
            exact.as_bytes()
        );
        if i > 0 {
            let between = format!("m{:04}", i * 2 - 1);
            assert_eq!(
                big_int_view
                    .lookup_child(between.as_bytes())
                    .unwrap()
                    .max_key,
                exact.as_bytes()
            );
        }
    }
    assert_eq!(big_int_view.lookup_child(b"z_after"), None);
}

// ============================================================================
// 3. prolly_map.rs, map.rs, and spec/vectors/prolly.json coverage
// ============================================================================

#[test]
fn prolly_internal_vectors_block_stores_mutations_diff_merge_and_map_handle() {
    use std::str::FromStr;

    // 1. `spec/vectors/prolly.json` against `decode_prolly_node` / `ProllyNode::encode`.
    let vectors_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("spec")
        .join("vectors");
    let unhex = |hex: &str| -> Vec<u8> {
        (0..hex.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
            .collect()
    };
    let pdoc: serde_json::Value =
        serde_json::from_str(&fs::read_to_string(vectors_dir.join("prolly.json")).unwrap())
            .unwrap();
    for case in pdoc["refusals"].as_array().unwrap() {
        let err = decode_prolly_node(&unhex(case["hex"].as_str().unwrap())).unwrap_err();
        assert_eq!(err.code(), case["code"].as_str().unwrap());
    }
    for case in pdoc["cases"].as_array().unwrap() {
        let raw = unhex(case["hex"].as_str().unwrap());
        let node = decode_prolly_node(&raw).unwrap();
        assert_eq!(node.encode().unwrap(), raw);
        assert_eq!(
            u64::from(node.map_kind().to_u8()),
            case["map_kind"].as_u64().unwrap()
        );
        assert_eq!(u64::from(node.level()), case["level"].as_u64().unwrap());
    }

    // 2. `ReadOnlyBlockStore`, `MemoryBlockStore`, `DiffKind`, `MapMutation`, `prolly_verify_tree`.
    let (_dir, store) = new_test_store("prolly-stores", Vec::new());
    let mut ro = ReadOnlyBlockStore::new(store.engine());
    assert_eq!(ro.put_block(b"x").unwrap_err().code(), "store_error");

    let mut mem = MemoryBlockStore::new(Algorithm::Sha256);
    assert_eq!(mem.len(), 0);
    assert_eq!(
        mem.get_block(&d32(0xEE)).unwrap_err().code(),
        "missing_node"
    );
    let raw_leaf = ProllyLeaf::new(MapKind::Generic, vec![])
        .unwrap()
        .encode()
        .unwrap();
    let d_mem = mem.put_block(&raw_leaf).unwrap();
    assert_eq!(mem.len(), 1);
    assert_eq!(mem.get_block(&d_mem).unwrap(), raw_leaf);

    for (dk, label) in [
        (DiffKind::Added, "added"),
        (DiffKind::Removed, "removed"),
        (DiffKind::Modified, "modified"),
    ] {
        assert_eq!(dk.as_str(), label);
        assert_eq!(dk.to_string(), label);
        assert_eq!(DiffKind::parse(label).unwrap(), dk);
        assert_eq!(DiffKind::from_str(label).unwrap(), dk);
    }
    assert_eq!(DiffKind::parse("bad").unwrap_err().code(), "unknown_kind");
    assert_eq!(MapMutation::set(b"k".to_vec(), Value::Null).key(), b"k");
    assert_eq!(MapMutation::remove(b"k".to_vec()).key(), b"k");

    let empty_root = prolly_build_from_sorted(&mut mem, MapKind::Generic, Vec::new(), 1).unwrap();
    assert_eq!(
        prolly_stats(&mem, &empty_root).unwrap(),
        (0, 0, MapKind::Generic)
    );
    assert_eq!(
        prolly_build_from_sorted(
            &mut mem,
            MapKind::Generic,
            vec![
                (b"b".to_vec(), Value::Int(1)),
                (b"a".to_vec(), Value::Int(2)),
            ],
            1,
        )
        .unwrap_err()
        .code(),
        "unsorted_entries"
    );

    // `prolly_verify_tree` refusal branches (map_kind mismatch, level >= parent, size mismatch, max_key mismatch).
    let leaf_a = mem
        .put_block(
            &ProllyLeaf::new(
                MapKind::Generic,
                vec![(b"a".to_vec(), Value::Bytes(vec![1, 2]))],
            )
            .unwrap()
            .encode()
            .unwrap(),
        )
        .unwrap();
    let bad_kind_root = mem
        .put_block(
            &ProllyInternal::new(
                MapKind::BlobMap,
                1,
                vec![ProllyChild::new(b"a".to_vec(), leaf_a, 1, 5).unwrap()],
            )
            .unwrap()
            .encode(),
        )
        .unwrap();
    assert_eq!(
        prolly_verify_tree(&mem, &bad_kind_root).unwrap_err().code(),
        "invalid_format"
    );
    let bad_max_root = mem
        .put_block(
            &ProllyInternal::new(
                MapKind::Generic,
                1,
                vec![ProllyChild::new(b"z".to_vec(), leaf_a, 1, 4).unwrap()],
            )
            .unwrap()
            .encode(),
        )
        .unwrap();
    assert_eq!(
        prolly_verify_tree(&mem, &bad_max_root).unwrap_err().code(),
        "invalid_key"
    );
    let bad_count_root = mem
        .put_block(
            &ProllyInternal::new(
                MapKind::Generic,
                1,
                vec![ProllyChild::new(b"a".to_vec(), leaf_a, 99, 5).unwrap()],
            )
            .unwrap()
            .encode(),
        )
        .unwrap();
    assert_eq!(
        prolly_verify_tree(&mem, &bad_count_root)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );
    let int_l1 = mem
        .put_block(
            &ProllyInternal::new(
                MapKind::Generic,
                1,
                vec![ProllyChild::new(b"a".to_vec(), leaf_a, 1, 4).unwrap()],
            )
            .unwrap()
            .encode(),
        )
        .unwrap();
    let bad_lvl_root = mem
        .put_block(
            &ProllyInternal::new(
                MapKind::Generic,
                1,
                vec![ProllyChild::new(b"a".to_vec(), int_l1, 1, 4).unwrap()],
            )
            .unwrap()
            .encode(),
        )
        .unwrap();
    assert_eq!(
        prolly_verify_tree(&mem, &bad_lvl_root).unwrap_err().code(),
        "invalid_format"
    );

    // 3. Multi-level seam mutations, `prolly_range`, `prolly_rank`, `prolly_diff`, and `prolly_merge`.
    let mask = 1u32;
    let mut ref_map: BTreeMap<Vec<u8>, Value> = BTreeMap::new();
    for i in 0..120u32 {
        ref_map.insert(
            format!("key_{i:04}").into_bytes(),
            Value::Int(i128::from(i)),
        );
    }
    let sorted_vec = |m: &BTreeMap<Vec<u8>, Value>| -> Vec<(Vec<u8>, Value)> {
        m.iter().map(|(k, v)| (k.clone(), v.clone())).collect()
    };
    let root =
        prolly_build_from_sorted(&mut mem, MapKind::Generic, sorted_vec(&ref_map), mask).unwrap();
    assert!(
        decode_prolly_node(&mem.get_block(&root).unwrap())
            .unwrap()
            .level()
            >= 3
    );
    let (cnt, bytes) = prolly_verify_tree(&mem, &root).unwrap();
    assert_eq!(cnt, 120);
    assert_eq!(
        prolly_stats(&mem, &root).unwrap(),
        (cnt, bytes, MapKind::Generic)
    );
    assert_eq!(
        prolly_get(&mem, &root, b"key_0050").unwrap(),
        Some(Value::Int(50))
    );
    assert_eq!(prolly_get(&mem, &root, b"zzz").unwrap(), None);
    assert!(
        prolly_range(&mem, &root, Some(b"z"), Some(b"a"))
            .unwrap()
            .is_empty()
    );
    assert_eq!(
        prolly_range(&mem, &root, Some(b"key_0025"), Some(b"key_0060"))
            .unwrap()
            .len(),
        35
    );
    assert_eq!(
        prolly_rank(&mem, &root, 59).unwrap().unwrap().0,
        b"key_0059"
    );
    assert_eq!(prolly_rank(&mem, &root, 500).unwrap(), None);

    // Empty mutations + map_kind mismatch check.
    assert_eq!(
        prolly_apply_mutations(&mut mem, Some(&root), MapKind::Generic, &[], mask).unwrap(),
        root
    );
    assert_eq!(
        prolly_apply_mutations(&mut mem, Some(&root), MapKind::BlobMap, &[], mask)
            .unwrap_err()
            .code(),
        "invalid_format"
    );

    // Remove boundary keys across internal seams and verify history independence!
    let mut cur_map = ref_map;
    let mut muts = Vec::new();
    for i in 0..120u32 {
        let k = format!("key_{i:04}").into_bytes();
        if is_prolly_boundary(0, &k, mask) || i > 95 {
            cur_map.remove(&k);
            muts.push(MapMutation::remove(k));
        }
    }
    for i in 0..40u32 {
        let k = format!("key_{:04}_ins", i * 2).into_bytes();
        let v = Value::Int(i128::from(i + 1000));
        cur_map.insert(k.clone(), v.clone());
        muts.push(MapMutation::set(k, v));
    }
    let next_root =
        prolly_apply_mutations(&mut mem, Some(&root), MapKind::Generic, &muts, mask).unwrap();
    let expected_root =
        prolly_build_from_sorted(&mut mem, MapKind::Generic, sorted_vec(&cur_map), mask).unwrap();
    assert_eq!(next_root, expected_root);
    let _ = prolly_verify_tree(&mem, &next_root).unwrap();
    assert!(!prolly_diff(&mem, &root, &next_root).unwrap().is_empty());

    // Shrink all the way to 1 key, then to 0 keys.
    let mut keep_one = Vec::new();
    let first_k = cur_map.keys().next().unwrap().clone();
    for k in cur_map.keys() {
        if k != &first_k {
            keep_one.push(MapMutation::remove(k.clone()));
        }
    }
    let one_root = prolly_apply_mutations(
        &mut mem,
        Some(&next_root),
        MapKind::Generic,
        &keep_one,
        mask,
    )
    .unwrap();
    assert_eq!(prolly_stats(&mem, &one_root).unwrap().0, 1);
    let zero_root = prolly_apply_mutations(
        &mut mem,
        Some(&one_root),
        MapKind::Generic,
        &[MapMutation::remove(first_k)],
        mask,
    )
    .unwrap();
    assert_eq!(zero_root, empty_root);

    // 3-way `prolly_merge`: `Lww`, `MapUnion`, and `Conflict` (with and without resolver).
    let sub_base = prolly_build_from_sorted(
        &mut mem,
        MapKind::Generic,
        vec![(b"shared".to_vec(), Value::Int(0))],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let sub_left = prolly_build_from_sorted(
        &mut mem,
        MapKind::Generic,
        vec![
            (b"left".to_vec(), Value::Int(1)),
            (b"shared".to_vec(), Value::Int(0)),
        ],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let sub_right = prolly_build_from_sorted(
        &mut mem,
        MapKind::Generic,
        vec![
            (b"right".to_vec(), Value::Int(2)),
            (b"shared".to_vec(), Value::Int(0)),
        ],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();

    let m_base = prolly_build_from_sorted(
        &mut mem,
        MapKind::Generic,
        vec![
            (b"both_same".to_vec(), Value::Int(1)),
            (b"del_mod".to_vec(), Value::Int(1)),
            (b"nested".to_vec(), Value::Bytes(sub_base.to_vec())),
        ],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let m_left = prolly_apply_mutations(
        &mut mem,
        Some(&m_base),
        MapKind::Generic,
        &[
            MapMutation::set(b"both_same".to_vec(), Value::Int(9)),
            MapMutation::remove(b"del_mod".to_vec()),
            MapMutation::set(b"nested".to_vec(), Value::Bytes(sub_left.to_vec())),
            MapMutation::set(b"l_only".to_vec(), Value::Int(10)),
        ],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let m_right = prolly_apply_mutations(
        &mut mem,
        Some(&m_base),
        MapKind::Generic,
        &[
            MapMutation::set(b"both_same".to_vec(), Value::Int(9)),
            MapMutation::set(b"del_mod".to_vec(), Value::Int(3)),
            MapMutation::set(b"nested".to_vec(), Value::Bytes(sub_right.to_vec())),
            MapMutation::set(b"r_only".to_vec(), Value::Int(20)),
        ],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();

    assert_eq!(
        prolly_merge(
            &mut mem,
            &m_base,
            &m_base,
            &m_left,
            MapKind::Generic,
            ProllyMergePolicy::Lww,
            None,
            DEFAULT_BOUNDARY_MASK,
        )
        .unwrap(),
        m_left
    );
    assert_eq!(
        prolly_merge(
            &mut mem,
            &m_base,
            &m_left,
            &m_base,
            MapKind::Generic,
            ProllyMergePolicy::Lww,
            None,
            DEFAULT_BOUNDARY_MASK,
        )
        .unwrap(),
        m_left
    );
    let lww_out = prolly_merge(
        &mut mem,
        &m_base,
        &m_left,
        &m_right,
        MapKind::Generic,
        ProllyMergePolicy::Lww,
        None,
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    assert_eq!(
        prolly_get(&mem, &lww_out, b"del_mod").unwrap(),
        Some(Value::Int(3))
    );
    assert_eq!(
        prolly_merge(
            &mut mem,
            &m_base,
            &m_left,
            &m_right,
            MapKind::Generic,
            ProllyMergePolicy::Conflict,
            None,
            DEFAULT_BOUNDARY_MASK,
        )
        .unwrap_err()
        .code(),
        "merge_conflict"
    );

    let m_left_clean = prolly_apply_mutations(
        &mut mem,
        Some(&m_base),
        MapKind::Generic,
        &[
            MapMutation::set(b"int".to_vec(), Value::Int(1)),
            MapMutation::set(b"nested".to_vec(), Value::Bytes(sub_left.to_vec())),
        ],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let m_right_clean = prolly_apply_mutations(
        &mut mem,
        Some(&m_base),
        MapKind::Generic,
        &[
            MapMutation::set(b"int".to_vec(), Value::Int(2)),
            MapMutation::set(b"nested".to_vec(), Value::Bytes(sub_right.to_vec())),
        ],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let union_out = prolly_merge(
        &mut mem,
        &m_base,
        &m_left_clean,
        &m_right_clean,
        MapKind::Generic,
        ProllyMergePolicy::MapUnion,
        None,
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let nested_d = prolly_get(&mem, &union_out, b"nested")
        .unwrap()
        .unwrap()
        .into_bytes()
        .unwrap();
    let nested_arr: [u8; DIGEST_SIZE] = nested_d.as_slice().try_into().unwrap();
    assert_eq!(prolly_stats(&mem, &nested_arr).unwrap().0, 3);

    let mut custom_res =
        |_bs: &mut dyn BlockStore, _k: &[u8], _b: Option<&Value>, l: &Value, r: &Value| {
            Ok(Some(Value::Array(vec![l.clone(), r.clone()])))
        };
    let resolved_out = prolly_merge(
        &mut mem,
        &m_base,
        &m_left_clean,
        &m_right_clean,
        MapKind::Generic,
        ProllyMergePolicy::Conflict,
        Some(&mut custom_res),
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    assert_eq!(
        prolly_get(&mem, &resolved_out, b"int").unwrap(),
        Some(Value::Array(vec![Value::Int(1), Value::Int(2)]))
    );

    // 4. `Map` handle edge cases (`is_empty`, mismatched `MapKind` diff refusal, wrong algorithm).
    let mut b_map = store.batch().unwrap();
    let gen_empty = b_map
        .build_map(MapKind::Generic, Vec::<(&[u8], Value)>::new())
        .unwrap();
    let blob_empty = b_map
        .build_map(MapKind::BlobMap, Vec::<(&[u8], Value)>::new())
        .unwrap();
    assert_eq!(
        b_map
            .build_map(
                MapKind::Generic,
                vec![(b"dup", Value::Null), (b"dup", Value::Null)],
            )
            .unwrap_err()
            .code(),
        "duplicate_entry"
    );
    b_map.commit().unwrap();
    let m_gen = store.map(gen_empty).unwrap();
    let m_blob = store.map(blob_empty).unwrap();
    assert_eq!(m_gen.root(), gen_empty);
    assert!(m_gen.is_empty().unwrap());
    assert_eq!(m_gen.diff(&m_blob).unwrap_err().code(), "invalid_format");
    #[cfg(feature = "blake3")]
    {
        let wrong_alg = Digest::from_array(Algorithm::Blake3, [0x11; 32]).unwrap();
        assert_eq!(
            store.map(wrong_alg).unwrap_err().code(),
            "unknown_algorithm"
        );
    }

    // `write_directory` & `iter_directory` non-SRT1 fallbacks.
    let d_non_arr = mem.put_block(&[0x00]).unwrap();
    assert!(iter_directory(&mem, &d_non_arr).is_err());
    let d_empty_arr = mem.put_block(&[0x80]).unwrap();
    assert!(iter_directory(&mem, &d_empty_arr).is_err());

    // `SeamCarries::has_carry_below` (`!self.leaves.is_empty()`), `Ordering::Greater` `Remove` on leaf,
    // and `diff_fast` multi-child tail loops (`while i < oc.len()` / `while j < nc.len()`):
    let leaf_b12 = ProllyLeaf::new(
        MapKind::Generic,
        vec![
            (b"b1".to_vec(), Value::Int(1)),
            (b"b2".to_vec(), Value::Int(2)),
        ],
    )
    .unwrap();
    let enc_b12 = leaf_b12.encode().unwrap();
    let d_b12 = mem.put_block(&enc_b12).unwrap();
    let ch_b12 = ProllyChild::new(b"b2".to_vec(), d_b12, 2, 6).unwrap();
    let mk_leaf_child = |mem: &mut dyn BlockStore, key: &[u8]| -> ProllyChild {
        let leaf = ProllyLeaf::new(MapKind::Generic, vec![(key.to_vec(), Value::Int(1))]).unwrap();
        let enc = leaf.encode().unwrap();
        let d = mem.put_block(&enc).unwrap();
        ProllyChild::new(key.to_vec(), d, 1, key.len() as u64 + 1).unwrap()
    };
    let c_b = mk_leaf_child(&mut mem, b"b");
    let c_c = mk_leaf_child(&mut mem, b"c");
    let c_d = mk_leaf_child(&mut mem, b"d");
    let c_e = mk_leaf_child(&mut mem, b"e");
    let c_f = mk_leaf_child(&mut mem, b"f");
    let two_lvl = mem
        .put_block(
            &ProllyInternal::new(MapKind::Generic, 1, vec![ch_b12, c_d.clone()])
                .unwrap()
                .encode(),
        )
        .unwrap();
    let _ = prolly_apply_mutations(
        &mut mem,
        Some(&two_lvl),
        MapKind::Generic,
        &[
            MapMutation::remove(b"a_before_all"),
            MapMutation::remove(b"b2"),
        ],
        0xFFFF_FFFF,
    )
    .unwrap();
    let int_bc = mem
        .put_block(
            &ProllyInternal::new(MapKind::Generic, 1, vec![c_b, c_c])
                .unwrap()
                .encode(),
        )
        .unwrap();
    let int_def = mem
        .put_block(
            &ProllyInternal::new(MapKind::Generic, 1, vec![c_d, c_e, c_f])
                .unwrap()
                .encode(),
        )
        .unwrap();
    assert_eq!(prolly_diff(&mem, &int_bc, &int_def).unwrap().len(), 5);
    assert_eq!(prolly_diff(&mem, &int_def, &int_bc).unwrap().len(), 5);
}

// ============================================================================
// 4. dag.rs (`SRDAG\x00\x00\x01`) coverage
// ============================================================================

#[test]
fn dag_binary_codec_bloom_octopus_shallow_and_frontier_coverage() {
    use std::collections::BTreeSet;

    // 1. Bloom sizing, `build_path_bloom`, `bloom_may_contain`, and `insert_path_and_prefixes`.
    assert_eq!(bloom_byte_len(0), 0);
    assert_eq!(bloom_byte_len(1), 8);
    assert!(!bloom_may_contain(&[], b"x"));
    let mut pset = BTreeSet::new();
    insert_path_and_prefixes(&mut pset, "/");
    assert!(pset.is_empty());
    insert_path_and_prefixes(&mut pset, "a/b/c.rs");
    assert_eq!(
        pset.iter().map(String::as_str).collect::<Vec<_>>(),
        vec!["a", "a/b", "a/b/c.rs"]
    );
    let bloom = build_path_bloom(&pset.iter().cloned().collect::<Vec<_>>()).unwrap();
    assert!(bloom_may_contain(&bloom, b"a"));
    assert!(bloom_may_contain(&bloom, b"a/b"));
    assert!(bloom_may_contain(&bloom, b"a/b/c.rs"));

    let over_max: Vec<String> = (0..=DAG_MAX_BLOOM_KEYS)
        .map(|i| format!("file_{i:04}.rs"))
        .collect();
    assert!(build_path_bloom(&over_max).is_none());

    // 2. `DagIndex` construction (root, single-parent, 2-parent, >= 3 octopus parents,
    //    `shallow_boundary` propagation of `generation == 0`, duplicate `append_row` idempotency,
    //    out-of-bounds parent refusal) + `encode` / `decode` + `DagFileReader`!
    let mut dag = DagIndex::new();
    let r0 = dag
        .append_row([0x10; 32], [0xA0; 32], Vec::new(), false, None)
        .unwrap();
    assert_eq!(r0, 0);
    assert_eq!(
        dag.append_row([0x10; 32], [0xA0; 32], Vec::new(), false, None)
            .unwrap(),
        0
    );
    assert_eq!(
        dag.append_row([0x11; 32], [0xA1; 32], vec![99], false, None)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    let r1 = dag
        .append_row([0x20; 32], [0xA1; 32], vec![r0], false, Some(bloom.clone()))
        .unwrap();
    let r2 = dag
        .append_row([0x30; 32], [0xA2; 32], vec![r0], true, Some(bloom.clone()))
        .unwrap();
    assert!(dag.row(r2).unwrap().shallow_boundary());
    assert_eq!(dag.row(r2).unwrap().generation, 0);
    // Child of a `generation == 0` node inherits `generation == 0`!
    let r3_octo = dag
        .append_row([0x40; 32], [0xA3; 32], vec![r0, r1, r2], false, Some(bloom))
        .unwrap();
    assert_eq!(dag.row(r3_octo).unwrap().generation, 0);
    assert!(!dag.row(r1).unwrap().bloom_all());
    assert!(dag.row(r0).unwrap().bloom_all());

    let encoded = dag.encode(Algorithm::Sha256).unwrap();
    let decoded = DagIndex::decode(&encoded, Algorithm::Sha256).unwrap();
    assert_eq!(decoded, dag);

    let tmp = TempStoreDir::new("dag-bin");
    fs::create_dir_all(&tmp.path).unwrap();
    let dag_file = tmp.path.join("dag");
    fs::write(&dag_file, &encoded).unwrap();
    let freader = DagFileReader::open(&dag_file).unwrap();
    assert_eq!(freader.lookup_row_id(&[0x40; 32]).unwrap(), Some(r3_octo));
    assert_eq!(freader.lookup_row_id(&[0x99; 32]).unwrap(), None);

    // Corrupt `SRDAG` refusal cases on both `DagIndex::decode` and `DagFileReader::open`.
    let resign = |body: &[u8]| -> Vec<u8> {
        let mut out = body.to_vec();
        let tr = compute_digest_bytes(&out, Algorithm::Sha256).unwrap();
        out.extend_from_slice(&tr);
        out
    };
    let body_len = encoded.len() - DIGEST_SIZE;
    let valid_body = &encoded[..body_len];

    assert_eq!(
        DagIndex::decode(&[0u8; 20], Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "truncated"
    );
    let mut bad_magic = valid_body.to_vec();
    bad_magic[0] = b'X';
    let bad_magic_signed = resign(&bad_magic);
    assert_eq!(
        DagIndex::decode(&bad_magic_signed, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "bad_magic"
    );
    let p_bm = tmp.path.join("bm");
    fs::write(&p_bm, &bad_magic_signed).unwrap();
    assert_eq!(
        DagFileReader::open(&p_bm).err().unwrap().code(),
        "bad_magic"
    );

    let mut bad_flags = valid_body.to_vec();
    bad_flags[8] = 1;
    let bad_flags_signed = resign(&bad_flags);
    assert_eq!(
        DagIndex::decode(&bad_flags_signed, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsupported_flags"
    );
    let p_bf = tmp.path.join("bf");
    fs::write(&p_bf, &bad_flags_signed).unwrap();
    assert_eq!(
        DagFileReader::open(&p_bf).err().unwrap().code(),
        "unsupported_flags"
    );

    let mut non_mono = valid_body.to_vec();
    non_mono[16..20].copy_from_slice(&99u32.to_be_bytes());
    let non_mono_signed = resign(&non_mono);
    assert_eq!(
        DagIndex::decode(&non_mono_signed, Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "unsorted_entries"
    );

    let mut bad_total = valid_body.to_vec();
    bad_total[16 + 255 * 4..16 + 256 * 4].copy_from_slice(&99u32.to_be_bytes());
    assert_eq!(
        DagIndex::decode(&resign(&bad_total), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "size_mismatch"
    );

    // 3. `merge_base` topologies (disjoint, diamond, criss-cross, missing parent, `PrunedCut`,
    //    `ErasedObject`), `DAG_FLAG_BLOOM_ALL` (> 512 changed paths), and `first_parent_may_touch`.
    let (_sdir, store) = new_test_store("dag-engine", Vec::new());
    let engine = store.engine();
    let t0 = put_flat_dir(&store, vec![]);

    let a0 = put_version(&store, t0, vec![], "a0");
    let b0 = put_version(&store, t0, vec![], "b0");
    assert!(merge_base(engine, &a0, &b0).unwrap().is_empty());
    assert_eq!(merge_base(engine, &a0, &a0).unwrap(), vec![a0]);

    let g0 = put_version(&store, t0, vec![], "g0");
    let g1 = put_version(&store, t0, vec![g0], "g1");
    let g2 = put_version(&store, t0, vec![g0], "g2");
    let mid = put_version(&store, t0, vec![g1, g2], "mid");
    let left = put_version(&store, t0, vec![mid], "left");
    let right = put_version(&store, t0, vec![mid], "right");
    assert_eq!(merge_base(engine, &g0, &left).unwrap(), vec![g0]);
    assert_eq!(merge_base(engine, &left, &right).unwrap(), vec![mid]);

    let cc_m1 = put_version(&store, t0, vec![left, right], "cc_m1");
    let cc_m2 = put_version(&store, t0, vec![left, right], "cc_m2");
    let mut expected_cc = vec![left, right];
    expected_cc.sort();
    assert_eq!(merge_base(engine, &cc_m1, &cc_m2).unwrap(), expected_cc);

    let missing_tip1 = put_version(&store, t0, vec![d32(0xFE)], "m1");
    let missing_tip2 = put_version(&store, t0, vec![d32(0xFE)], "m2");
    assert!(
        merge_base(engine, &missing_tip1, &missing_tip2)
            .unwrap()
            .is_empty()
    );

    // Commit modifying > 512 paths sets `DAG_FLAG_BLOOM_ALL` -> `first_parent_may_touch` returns `true`!
    let mut b_big = store.batch().unwrap();
    let d_x = *b_big.put(b"x").unwrap().as_bytes();
    let many_entries: Vec<TreeEntry> = (0..520u32)
        .map(|i| TreeEntry::blob(format!("f_{i:04}.txt"), 1, d_x).unwrap())
        .collect();
    let mut bs_big = BatchBlockStore::new(&mut b_big);
    let (_, big_tree) = write_directory(&mut bs_big, many_entries, DEFAULT_BOUNDARY_MASK).unwrap();
    let v_big_obj = Version::new(big_tree, vec![g0], BTreeMap::new(), None, Vec::new()).unwrap();
    let v_big = b_big.put_version(&v_big_obj).unwrap();
    b_big.commit().unwrap();
    assert!(
        store
            .first_parent_may_touch(v_big, "unmentioned/path.rs")
            .unwrap()
    );

    // Pruned cuts + rebuild `index/dag` with shallow boundary (`generation == 0`).
    let pruned_dir = store.root().join("index").join("pruned");
    fs::create_dir_all(&pruned_dir).unwrap();
    fs::write(pruned_dir.join(".hidden.cbor"), b"ignored").unwrap();
    fs::write(pruned_dir.join("notes.txt"), b"ignored").unwrap();
    fs::create_dir_all(pruned_dir.join("dir.cbor")).unwrap();
    let cut1 = PrunedCut::new(mid, "main", 100).unwrap();
    fs::write(pruned_dir.join("01_mid.cbor"), cut1.encode()).unwrap();
    let _ = fs::remove_file(store.root().join("index").join("dag"));

    assert_eq!(
        merge_base(engine, &d32(0x77), &d32(0x77))
            .unwrap_err()
            .code(),
        "object_missing"
    );
    let cuts_set = BTreeSet::from([mid]);
    assert!(
        merge_base_with_cuts(engine, &mid, &mid, &cuts_set)
            .unwrap()
            .is_empty()
    );
    assert!(
        merge_base_with_cuts(engine, &mid, &left, &cuts_set)
            .unwrap()
            .is_empty()
    );
    assert!(
        merge_base_with_cuts(engine, &left, &right, &cuts_set)
            .unwrap()
            .is_empty()
    );

    // Erased ancestor acts as a terminal shallow cut without failing unrelated walks;
    // querying the erased version directly as a root returns `object_erased`.
    let doomed = put_version(&store, t0, vec![], "doomed");
    let child_of_doomed = put_version(&store, t0, vec![doomed], "child_of_doomed");
    let actor = Subject::new(SubjectKind::Person, "auditor").unwrap();
    store
        .erase(
            Digest::from_array(Algorithm::Sha256, doomed).unwrap(),
            &actor,
            "gdpr erasure",
        )
        .unwrap();
    assert!(
        merge_base(engine, &child_of_doomed, &a0)
            .unwrap()
            .is_empty()
    );
    assert_eq!(
        merge_base(engine, &doomed, &a0).unwrap_err().code(),
        "object_erased"
    );
}

// ============================================================================
// 5. diff.rs coverage
// ============================================================================

#[test]
fn diff_trees_sparse_paths_prolly_dirs_and_type_transitions() {
    assert!(normalize_sparse_paths(None).unwrap().is_empty());
    assert_eq!(
        normalize_sparse_paths(Some(&[])).unwrap_err().code(),
        "invalid_path"
    );
    assert_eq!(
        normalize_sparse_paths(Some(&[String::new()]))
            .unwrap_err()
            .code(),
        "invalid_path"
    );
    assert_eq!(
        normalize_sparse_paths(Some(&[
            "pkg/sub".to_owned(),
            "pkg".to_owned(),
            "pkg".to_owned(),
            "pkg_extra".to_owned(),
            "a/b/target.txt".to_owned(),
        ]))
        .unwrap(),
        vec![
            "a/b/target.txt".to_owned(),
            "pkg".to_owned(),
            "pkg_extra".to_owned()
        ]
    );

    let (_dir, store) = new_test_store("diff", Vec::new());
    let engine = store.engine();
    let mut b_init = store.batch().unwrap();
    let b1 = *b_init.put(b"v1").unwrap().as_bytes();
    let b2 = *b_init.put(b"v2").unwrap().as_bytes();
    let wrong_schema_root = *b_init
        .build_map(MapKind::Generic, Vec::<(&[u8], Value)>::new())
        .unwrap()
        .as_bytes();
    let mut large_old_entries: Vec<TreeEntry> = (0..260)
        .map(|i| TreeEntry::blob(format!("f{i:04}"), 2, b1).unwrap())
        .collect();
    let mut bs = BatchBlockStore::new(&mut b_init);
    let (_, large_old) =
        write_directory(&mut bs, large_old_entries.clone(), DEFAULT_BOUNDARY_MASK).unwrap();
    large_old_entries.remove(0);
    large_old_entries[0] = TreeEntry::blob("f0001", 2, b2).unwrap();
    large_old_entries.push(TreeEntry::blob("f9999", 2, b2).unwrap());
    let (_, large_new) =
        write_directory(&mut bs, large_old_entries, DEFAULT_BOUNDARY_MASK).unwrap();
    b_init.commit().unwrap();

    let empty_dir = put_flat_dir(&store, vec![]);
    assert!(
        diff_trees(
            engine,
            Some(&empty_dir),
            Some(&empty_dir),
            &DiffOptions::default()
        )
        .unwrap()
        .is_empty()
    );
    assert_eq!(
        diff_trees(
            engine,
            Some(&wrong_schema_root),
            Some(&empty_dir),
            &DiffOptions::default()
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );

    let large_diffs = diff_trees(
        engine,
        Some(&large_old),
        Some(&large_new),
        &DiffOptions::default(),
    )
    .unwrap();
    assert_eq!(large_diffs.len(), 3);
    assert_eq!(large_diffs[0].kind, DiffKind::Removed);
    assert_eq!(large_diffs[1].kind, DiffKind::Modified);
    assert_eq!(large_diffs[2].kind, DiffKind::Added);

    let sub_leaf_1 = put_flat_dir(
        &store,
        vec![
            TreeEntry::blob("keep.txt", 2, b1).unwrap(),
            TreeEntry::blob("target.txt", 2, b1).unwrap(),
            TreeEntry::blob("gone.txt", 2, b1).unwrap(),
        ],
    );
    let sub_leaf_2 = put_flat_dir(
        &store,
        vec![
            TreeEntry::blob("a_lead.txt", 2, b2).unwrap(),
            TreeEntry::blob("keep.txt", 2, b1).unwrap(),
            TreeEntry::blob("target.txt", 2, b2).unwrap(),
            TreeEntry::blob("z_trail.txt", 2, b2).unwrap(),
        ],
    );
    let deep_dir_old = put_flat_dir(
        &store,
        vec![
            TreeEntry::sized(EntryKind::Tree, "nested", 0, sub_leaf_1).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "same_digest_dir", 0, empty_dir).unwrap(),
            TreeEntry::blob("skip_me.txt", 2, b1).unwrap(),
        ],
    );
    let deep_dir_new = put_flat_dir(
        &store,
        vec![
            TreeEntry::sized(EntryKind::Tree, "nested", 0, sub_leaf_2).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "same_digest_dir", 99, empty_dir).unwrap(),
            TreeEntry::blob("skip_me.txt", 2, b2).unwrap(),
        ],
    );
    let dir_with_sub = put_flat_dir(
        &store,
        vec![
            TreeEntry::sized(EntryKind::Tree, "inner", 0, sub_leaf_1).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "other_inner", 0, sub_leaf_1).unwrap(),
            TreeEntry::blob("top.txt", 2, b1).unwrap(),
        ],
    );
    let root_old = put_flat_dir(
        &store,
        vec![
            TreeEntry::blob("anc_file_mod", 2, b1).unwrap(),
            TreeEntry::blob("anc_file_rem", 2, b1).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "deep", 0, deep_dir_old).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "dir_to_file", 0, dir_with_sub).unwrap(),
            TreeEntry::blob("file_to_dir", 2, b1).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "rem_dir", 0, dir_with_sub).unwrap(),
            TreeEntry::blob("unrelated", 2, b1).unwrap(),
        ],
    );
    let root_new = put_flat_dir(
        &store,
        vec![
            TreeEntry::blob("a_first", 2, b2).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "add_dir", 0, dir_with_sub).unwrap(),
            TreeEntry::blob("anc_file_add", 2, b2).unwrap(),
            TreeEntry::blob("anc_file_mod", 2, b2).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "deep", 0, deep_dir_new).unwrap(),
            TreeEntry::blob("dir_to_file", 2, b2).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "file_to_dir", 0, dir_with_sub).unwrap(),
            TreeEntry::blob("unrelated", 2, b2).unwrap(),
            TreeEntry::blob("z_last", 2, b2).unwrap(),
        ],
    );

    let full_diffs = diff_trees(
        engine,
        Some(&root_old),
        Some(&root_new),
        &DiffOptions::default(),
    )
    .unwrap();
    assert!(
        full_diffs
            .iter()
            .any(|d| d.path == "dir_to_file" && d.kind == DiffKind::Added)
    );
    assert!(
        full_diffs
            .iter()
            .any(|d| d.path == "file_to_dir" && d.kind == DiffKind::Removed)
    );

    let sparse = vec![
        "add_dir/inner/target.txt".to_owned(),
        "add_dir_full".to_owned(),
        "anc_file_add/child".to_owned(),
        "anc_file_mod/child".to_owned(),
        "anc_file_rem/child".to_owned(),
        "deep/nested/target.txt".to_owned(),
        "dir_to_file/inner".to_owned(),
        "file_to_dir/inner".to_owned(),
        "rem_dir/inner/target.txt".to_owned(),
    ];
    let only_sparse = DiffOptions {
        paths: Some(sparse),
        ..DiffOptions::default()
    };
    let sparse_diffs = diff_trees(engine, Some(&root_old), Some(&root_new), &only_sparse).unwrap();
    let sparse_paths: Vec<(&str, DiffKind)> = sparse_diffs
        .iter()
        .map(|e| (e.path.as_str(), e.kind))
        .collect();
    assert!(sparse_paths.contains(&("add_dir/inner/target.txt", DiffKind::Added)));
    assert!(sparse_paths.contains(&("rem_dir/inner/target.txt", DiffKind::Removed)));
    assert!(sparse_paths.contains(&("deep/nested/target.txt", DiffKind::Modified)));
    assert!(sparse_paths.contains(&("dir_to_file/inner/keep.txt", DiffKind::Removed)));
    assert!(sparse_paths.contains(&("file_to_dir/inner/keep.txt", DiffKind::Added)));
}

// ============================================================================
// 6. merge.rs coverage
// ============================================================================

#[test]
fn diff3_text_merge_and_algebraic_tree_version_merges() {
    assert_eq!(DirKind::Flat.as_str(), "flat");
    assert_eq!(DirKind::Large.to_string(), "large");
    assert_eq!(diff3_text_merge(b"", b"", b""), Some(Vec::new()));
    assert_eq!(
        diff3_text_merge(b"a\r\nb\r\n", b"A\r\nb\r\n", b"a\r\nB\r\n"),
        Some(b"A\r\nB\r\n".to_vec())
    );
    assert_eq!(
        diff3_text_merge(b"a\rb\r", b"A\rb\r", b"a\rB\r"),
        Some(b"A\rB\r".to_vec())
    );
    assert_eq!(diff3_text_merge(b"bin\0", b"a", b"b"), None);
    assert_eq!(diff3_text_merge(&[0xFF], b"a", b"b"), None);
    assert_eq!(diff3_text_merge(b"same\n", b"left\n", b"right\n"), None);

    let (_dir, store) = new_test_store("merge", Vec::new());
    let mut b0 = store.batch().unwrap();
    let d_base_txt = *b0.put(b"line1\nline2\nline3\n").unwrap().as_bytes();
    let d_ours_txt = *b0.put(b"OURS1\nline2\nline3\n").unwrap().as_bytes();
    let d_theirs_txt = *b0.put(b"line1\nline2\nTHEIRS3\n").unwrap().as_bytes();
    let d_merged_txt = *b0.put(b"OURS1\nline2\nTHEIRS3\n").unwrap().as_bytes();
    let d_bin_a = *b0.put(b"bin\0a").unwrap().as_bytes();
    let d_bin_b = *b0.put(b"bin\0b").unwrap().as_bytes();
    let large_entries: Vec<TreeEntry> = (0..260)
        .map(|i| TreeEntry::blob(format!("f{i:04}"), 5, d_bin_a).unwrap())
        .collect();
    let mut bs0 = BatchBlockStore::new(&mut b0);
    let (_, large_root_raw) =
        write_directory(&mut bs0, large_entries, DEFAULT_BOUNDARY_MASK).unwrap();
    b0.commit().unwrap();

    let wrap = |r: [u8; DIGEST_SIZE]| Digest::from_array(Algorithm::Sha256, r).unwrap();

    let term_a = ConflictTerm::sized(EntryKind::Blob, 5, d_bin_a).unwrap();
    let term_b = ConflictTerm::sized(EntryKind::Blob, 5, d_bin_b).unwrap();
    let term_c = ConflictTerm::sized(EntryKind::Blob, 18, d_base_txt).unwrap();
    let mut ordered_ab = vec![term_a.clone(), term_b.clone()];
    ordered_ab.sort_by_key(ConflictTerm::canonical_key);
    let mut ordered_ac = vec![term_a, term_c];
    ordered_ac.sort_by_key(ConflictTerm::canonical_key);

    let pre_conflict = TreeEntry::conflict("pre_conf", vec![], ordered_ab.clone()).unwrap();
    let sub_with_conf = put_flat_dir(&store, vec![pre_conflict.clone()]);
    let root_with_nested_conf = wrap(put_flat_dir(
        &store,
        vec![
            pre_conflict,
            TreeEntry::sized(EntryKind::Tree, "sub", 0, sub_with_conf).unwrap(),
        ],
    ));
    let empty_root = wrap(put_flat_dir(&store, vec![]));

    let rep_same = store
        .merge_trees(
            Some(empty_root),
            root_with_nested_conf,
            root_with_nested_conf,
            &MergeOptions::new().with_text_merge(true),
        )
        .unwrap();
    assert_eq!(rep_same.kind, DirKind::Flat);
    assert_eq!(rep_same.conflicts, vec!["pre_conf", "sub/pre_conf"]);

    let rep_bo = store
        .merge_trees(
            Some(empty_root),
            empty_root,
            root_with_nested_conf,
            &MergeOptions::new().with_text_merge(true),
        )
        .unwrap();
    assert_eq!(rep_bo.conflicts, vec!["pre_conf", "sub/pre_conf"]);
    let rep_bt = store
        .merge_trees(
            Some(empty_root),
            root_with_nested_conf,
            empty_root,
            &MergeOptions::new().with_text_merge(true),
        )
        .unwrap();
    assert_eq!(rep_bt.conflicts, vec!["pre_conf", "sub/pre_conf"]);

    let large_root = wrap(large_root_raw);
    let rep_large = store
        .merge_trees(None, large_root, large_root, &MergeOptions::new())
        .unwrap();
    assert_eq!(rep_large.kind, DirKind::Large);

    let sub_base = put_flat_dir(&store, vec![TreeEntry::blob("x", 18, d_base_txt).unwrap()]);
    let sub_o = put_flat_dir(
        &store,
        vec![
            TreeEntry::blob("o_only", 5, d_bin_a).unwrap(),
            TreeEntry::blob("x", 5, d_bin_a).unwrap(),
        ],
    );
    let sub_t = put_flat_dir(
        &store,
        vec![
            TreeEntry::blob("t_only", 5, d_bin_b).unwrap(),
            TreeEntry::blob("x", 5, d_bin_b).unwrap(),
        ],
    );
    let base_dir = wrap(put_flat_dir(
        &store,
        vec![
            TreeEntry::conflict("alg_del", vec![], ordered_ab.clone()).unwrap(),
            TreeEntry::blob("alg_res", 5, d_bin_a).unwrap(),
            TreeEntry::blob("bin_conf", 5, d_base_txt).unwrap(),
            TreeEntry::blob("both_del", 5, d_bin_a).unwrap(),
            TreeEntry::blob("o_del", 5, d_bin_a).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "rec_dir", 0, sub_base).unwrap(),
            TreeEntry::blob("t_del", 5, d_bin_a).unwrap(),
            TreeEntry::blob("txt_exec_o", 18, d_base_txt).unwrap(),
            TreeEntry::blob("txt_exec_t", 18, d_base_txt).unwrap(),
        ],
    ));
    let ours_dir = wrap(put_flat_dir(
        &store,
        vec![
            TreeEntry::blob("alg_del", 5, d_bin_a).unwrap(),
            TreeEntry::conflict("alg_res", vec![term_b], ordered_ac).unwrap(),
            TreeEntry::blob("bin_conf", 5, d_bin_a).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "new_shared_dir", 0, sub_o).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "rec_dir", 0, sub_o).unwrap(),
            TreeEntry::blob("t_del", 5, d_bin_a).unwrap(),
            TreeEntry::executable("txt_exec_o", 18, d_ours_txt).unwrap(),
            TreeEntry::blob("txt_exec_t", 18, d_ours_txt).unwrap(),
        ],
    ));
    let theirs_dir = wrap(put_flat_dir(
        &store,
        vec![
            TreeEntry::blob("alg_res", 5, d_bin_b).unwrap(),
            TreeEntry::blob("bin_conf", 5, d_bin_b).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "new_shared_dir", 0, sub_t).unwrap(),
            TreeEntry::blob("o_del", 5, d_bin_a).unwrap(),
            TreeEntry::sized(EntryKind::Tree, "rec_dir", 0, sub_t).unwrap(),
            TreeEntry::blob("txt_exec_o", 20, d_theirs_txt).unwrap(),
            TreeEntry::executable("txt_exec_t", 20, d_theirs_txt).unwrap(),
        ],
    ));
    let merged = store
        .merge_trees(
            Some(base_dir),
            ours_dir,
            theirs_dir,
            &MergeOptions::new().with_text_merge(true),
        )
        .unwrap();
    let ro_bs = ReadOnlyBlockStore::new(store.engine());
    let merged_entries: BTreeMap<String, TreeEntry> =
        iter_directory(&ro_bs, merged.tree.as_bytes())
            .unwrap()
            .into_iter()
            .map(|e| (e.name().to_owned(), e))
            .collect();
    assert!(!merged_entries.contains_key("alg_del"));
    assert_eq!(merged_entries["alg_res"].digest(), Some(&d_base_txt));
    assert_eq!(merged_entries["txt_exec_o"].kind(), EntryKind::Executable);
    assert_eq!(merged_entries["txt_exec_o"].digest(), Some(&d_merged_txt));
    assert_eq!(merged_entries["txt_exec_t"].kind(), EntryKind::Executable);

    // `merge_versions`: disjoint, single LCA, and criss-cross 2 LCAs.
    let t_a = put_flat_dir(&store, vec![TreeEntry::blob("a", 5, d_bin_a).unwrap()]);
    let t_b = put_flat_dir(&store, vec![TreeEntry::blob("b", 5, d_bin_b).unwrap()]);
    let v_dis1 = wrap(put_version(&store, t_a, vec![], "dis1"));
    let v_dis2 = wrap(put_version(&store, t_b, vec![], "dis2"));
    assert!(
        store
            .merge_versions(v_dis1, v_dis2, &MergeOptions::new().with_text_merge(true))
            .unwrap()
            .conflicts
            .is_empty()
    );
    let v_root = put_version(&store, *empty_root.as_bytes(), vec![], "root");
    let v_l = put_version(&store, t_a, vec![v_root], "l");
    let v_r = put_version(&store, t_b, vec![v_root], "r");
    assert!(
        store
            .merge_versions(
                wrap(v_l),
                wrap(v_r),
                &MergeOptions::new().with_text_merge(true)
            )
            .unwrap()
            .conflicts
            .is_empty()
    );
    let t_m1 = put_flat_dir(
        &store,
        vec![
            TreeEntry::blob("a", 5, d_bin_a).unwrap(),
            TreeEntry::blob("b", 5, d_bin_b).unwrap(),
            TreeEntry::blob("m1", 5, d_bin_a).unwrap(),
        ],
    );
    let t_m2 = put_flat_dir(
        &store,
        vec![
            TreeEntry::blob("a", 5, d_bin_a).unwrap(),
            TreeEntry::blob("b", 5, d_bin_b).unwrap(),
            TreeEntry::blob("m2", 5, d_bin_b).unwrap(),
        ],
    );
    let v_cc1 = wrap(put_version(&store, t_m1, vec![v_l, v_r], "cc1"));
    let v_cc2 = wrap(put_version(&store, t_m2, vec![v_l, v_r], "cc2"));
    let rep_cc = store
        .merge_versions(v_cc1, v_cc2, &MergeOptions::new().with_text_merge(true))
        .unwrap();
    assert!(rep_cc.conflicts.is_empty());
    assert_eq!(
        iter_directory(&ro_bs, rep_cc.tree.as_bytes())
            .unwrap()
            .len(),
        4
    );
}

// ============================================================================
// 7. refs.rs coverage
// ============================================================================

#[test]
fn refs_candidates_policies_cas_merges_history_restore_and_annotations() {
    let d1 = Digest::from_array(Algorithm::Sha256, d32(1)).unwrap();
    let d2 = Digest::from_array(Algorithm::Sha256, d32(2)).unwrap();
    let m1 = BTreeMap::from([("k".to_owned(), Value::Int(1))]);
    let c_no_meta = RefCandidate::new(d1);
    let c_with_meta = RefCandidate::with_meta(d2, m1.clone());
    assert!(c_no_meta.meta.is_empty());
    assert_eq!(c_with_meta.meta, m1);

    let clean_entry = RefEntry::new("ns", "main", vec![c_with_meta.clone()]);
    assert_eq!(clean_entry.key(), "main");
    assert!(!clean_entry.is_conflict());
    assert_eq!(clean_entry.target().unwrap(), d2);
    assert_eq!(clean_entry.meta().unwrap(), &m1);

    let conf_entry = RefEntry::new("ns", "main", vec![c_no_meta, c_with_meta]);
    assert!(conf_entry.is_conflict());
    assert_eq!(conf_entry.candidates().len(), 2);
    assert_eq!(conf_entry.target().unwrap_err().code(), "ref_conflict");
    assert_eq!(conf_entry.meta().unwrap_err().code(), "ref_conflict");

    let raw_c = RawRefCandidate {
        target: d32(2),
        meta: m1.clone(),
    };
    assert!(RefExpect::default().matches(None));
    assert!(RefExpect::Absent.matches(None));
    assert!(!RefExpect::Absent.matches(Some(std::slice::from_ref(&raw_c))));
    assert!(RefExpect::Target(d2).matches(Some(std::slice::from_ref(&raw_c))));
    assert!(!RefExpect::Target(d1).matches(Some(std::slice::from_ref(&raw_c))));
    assert!(
        RefExpect::Exact {
            target: d2,
            meta: m1.clone()
        }
        .matches(Some(std::slice::from_ref(&raw_c)))
    );
    assert!(
        !RefExpect::Exact {
            target: d2,
            meta: BTreeMap::new()
        }
        .matches(Some(std::slice::from_ref(&raw_c)))
    );

    let ns_vol = Namespace::new(
        "vol",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::Conflict,
            HistoryMode::Full,
            None,
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let ns_wo = Namespace::new(
        "wo",
        NamespaceConfig::new(
            MutationMode::WriteOnce,
            MergeMode::Conflict,
            HistoryMode::None,
            None,
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let ns_mono = Namespace::new(
        "mono",
        NamespaceConfig::new(
            MutationMode::Monotone,
            MergeMode::Conflict,
            HistoryMode::Window,
            Some(2),
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let ns_lww = Namespace::new(
        "lww",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::Lww,
            HistoryMode::Full,
            None,
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let ns_union = Namespace::new(
        "union",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::MapUnion,
            HistoryMode::Full,
            None,
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let ns_ann = Namespace::new(
        "ann",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::Lww,
            HistoryMode::Full,
            None,
            DurabilityMode::None,
            Profile::Portable,
            vec!["license".to_owned()],
        )
        .unwrap(),
    )
    .unwrap();

    let (_dir, store) = new_test_store(
        "refs-full",
        vec![ns_vol, ns_wo, ns_mono, ns_lww, ns_union, ns_ann],
    );
    assert!(format!("{:?}", store.ref_engine()).contains("RefEngine"));
    assert_eq!(
        store.head_version("unknown").unwrap_err().code(),
        "unknown_namespace"
    );
    assert_eq!(store.head_version("vol").unwrap(), None);
    assert_eq!(store.ref_entry("vol", "main").unwrap(), None);
    assert!(store.refs("vol", None).unwrap().is_empty());
    assert!(store.namespace_history("vol", None).unwrap().is_empty());
    assert!(store.namespace_history("vol", Some(0)).unwrap().is_empty());

    // Corrupt head file refusals.
    let bad_head = store.root().join("refs").join("lww");
    fs::create_dir_all(&bad_head).unwrap();
    assert_eq!(store.head_version("lww").unwrap_err().code(), "io");
    fs::remove_dir(&bad_head).unwrap();
    fs::write(&bad_head, b"short").unwrap();
    assert_eq!(
        store.head_version("lww").unwrap_err().code(),
        "invalid_digest"
    );
    fs::remove_file(&bad_head).unwrap();

    // Empty meta key validation on `set_ref`, `resolve_ref`, and `RefExpect::Exact`.
    let mut b_bad_meta = store.batch().unwrap();
    let d_obj1 = b_bad_meta.put(b"obj1").unwrap();
    let empty_key_meta = BTreeMap::from([(String::new(), Value::Null)]);
    assert_eq!(
        b_bad_meta
            .set_ref("k", d_obj1, empty_key_meta.clone(), RefExpect::Any)
            .unwrap_err()
            .code(),
        "invalid_key"
    );
    assert_eq!(
        b_bad_meta
            .resolve_ref("k", d_obj1, empty_key_meta.clone())
            .unwrap_err()
            .code(),
        "invalid_key"
    );
    assert_eq!(
        b_bad_meta
            .set_ref(
                "k",
                d_obj1,
                BTreeMap::new(),
                RefExpect::Exact {
                    target: d_obj1,
                    meta: empty_key_meta,
                },
            )
            .unwrap_err()
            .code(),
        "invalid_key"
    );
    b_bad_meta.abort();

    // Volatile lifecycle, prefix listing, `restore_version`, headers/attachments/receipts.
    let mut b1 = store.batch().unwrap();
    let d_a = b1.put(b"alpha").unwrap();
    let d_b = b1.put(b"beta").unwrap();
    let d_rcpt = b1.put(b"receipt-payload").unwrap();
    b1.set_ref("tags/v1", d_a, m1.clone(), RefExpect::Absent)
        .unwrap();
    b1.set_ref("zzz", d_b, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut ropts1 = RefCommitOptions::new();
    ropts1.headers = vec![("author".to_owned(), Value::Text("willem".to_owned()))];
    ropts1.receipt = Some(d_rcpt);
    let h1 = b1.commit_refs("vol", &ropts1).unwrap();
    assert_eq!(store.refs("vol", Some("tags/")).unwrap().len(), 1);
    assert_eq!(store.refs("vol", None).unwrap().len(), 2);

    let mut b2 = store.batch().unwrap();
    b2.remove_ref("tags/v1", RefExpect::Target(d_a)).unwrap();
    let h2 = b2.commit_refs("vol", &RefCommitOptions::new()).unwrap();
    assert_ne!(h1, h2);
    assert_eq!(store.refs("vol", None).unwrap().len(), 1);

    // Forward-committing undo via `RefCommitOptions.restore_version = Some(h1)`!
    let b_undo = store.batch().unwrap();
    let mut undo_opts = RefCommitOptions::new();
    undo_opts.restore_version = Some(h1);
    let h3 = b_undo.commit_refs("vol", &undo_opts).unwrap();
    assert_eq!(store.refs("vol", None).unwrap().len(), 2);
    let hist = store.namespace_history("vol", None).unwrap();
    assert_eq!(hist.len(), 3);
    assert_eq!(hist[0].version, h3);
    assert_eq!(hist[0].parents, vec![h2]);
    assert_eq!(store.namespace_history("vol", Some(1)).unwrap().len(), 1);

    // `required_annotations` enforcement on `"ann"` namespace (`MissingAnnotation` vs valid `SRA1`).
    let mut b_ann = store.batch().unwrap();
    let d_file = b_ann.put(b"bin").unwrap();
    let t_ann_bytes = Tree::new(vec![
        TreeEntry::blob("app.bin", 3, *d_file.as_bytes()).unwrap(),
    ])
    .unwrap()
    .encode()
    .unwrap();
    let d_t_ann = b_ann.put(&t_ann_bytes).unwrap();
    b_ann
        .set_ref("rel", d_t_ann, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    assert_eq!(
        b_ann
            .commit_refs("ann", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "missing_annotation"
    );

    let mut b_ann_ok = store.batch().unwrap();
    let d_file2 = b_ann_ok.put(b"bin").unwrap();
    let t_ann_bytes2 = Tree::new(vec![
        TreeEntry::blob("app.bin", 3, *d_file2.as_bytes()).unwrap(),
    ])
    .unwrap()
    .encode()
    .unwrap();
    let d_t_ann2 = b_ann_ok.put_structured(&t_ann_bytes2).unwrap();
    let ann_obj = Annotation::new(
        *d_t_ann2.as_bytes(),
        vec![
            AnnotationRule::new(
                "",
                BTreeMap::from([("license".to_owned(), Value::Text("MIT".to_owned()))]),
            )
            .unwrap(),
        ],
    )
    .unwrap();
    let d_ann = b_ann_ok.put_annotation(&ann_obj).unwrap();
    b_ann_ok
        .set_ref("rel", d_t_ann2, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut ann_opts = RefCommitOptions::new();
    ann_opts.attachments.insert("annotations".to_owned(), d_ann);
    b_ann_ok.commit_refs("ann", &ann_opts).unwrap();

    // Concurrent `MergeMode::Lww` base_version commit + `resolve_ref` when not in conflict refusal.
    let mut bl0 = store.batch().unwrap();
    let dl0 = bl0.put(b"0").unwrap();
    bl0.set_ref("k", dl0, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let lww_base = bl0.commit_refs("lww", &RefCommitOptions::new()).unwrap();

    let mut bl1 = store.batch().unwrap();
    let dl1 = bl1.put(b"1").unwrap();
    bl1.set_ref("k", dl1, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    bl1.commit_refs("lww", &RefCommitOptions::new()).unwrap();

    let mut bl2 = store.batch().unwrap();
    let dl2 = bl2.put(b"2").unwrap();
    bl2.set_ref("k", dl2, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut lww_ropts = RefCommitOptions::new();
    lww_ropts.base_version = Some(lww_base);
    bl2.commit_refs("lww", &lww_ropts).unwrap();
    assert_eq!(
        store
            .ref_entry("lww", "k")
            .unwrap()
            .unwrap()
            .target()
            .unwrap(),
        dl2
    );

    let mut b_res_err = store.batch().unwrap();
    b_res_err.resolve_ref("k", dl2, BTreeMap::new()).unwrap();
    assert_eq!(
        b_res_err
            .commit_refs("lww", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "ref_conflict"
    );
}

/// Options that diff one path.
fn only(path: &str) -> DiffOptions {
    DiffOptions {
        paths: Some(vec![path.to_owned()]),
        ..DiffOptions::default()
    }
}

#[test]
fn diff3_text_merge_line_endings_myers_clusters_and_refusals() {
    // Empty, CRLF, bare CR, and no-trailing-newline inputs.
    assert_eq!(diff3_text_merge(b"", b"", b""), Some(Vec::new()));
    assert_eq!(
        diff3_text_merge(b"", b"hello", b""),
        Some(b"hello".to_vec())
    );
    assert_eq!(
        diff3_text_merge(b"l1\r\nl2\rl3", b"L1\r\nl2\rl3", b"l1\r\nl2\rL3\r"),
        Some(b"L1\r\nl2\rL3\r".to_vec())
    );

    // Binary (NUL), non-UTF-8, and > MAX_TEXT_MERGE_BYTES refusals.
    assert_eq!(diff3_text_merge(b"a\0b", b"a\0b", b"a\0b"), None);
    assert_eq!(diff3_text_merge(&[0xFF], b"a", b"a"), None);
    assert_eq!(diff3_text_merge(b"a", &[0xFF], b"a"), None);
    assert_eq!(diff3_text_merge(b"a", b"a", &[0xFF]), None);
    let huge = vec![b'x'; MAX_TEXT_MERGE_BYTES + 1];
    assert_eq!(diff3_text_merge(&huge, b"a", b"a"), None);

    // Multi-hunk Myers middle snake + ours trailing edits + theirs leading edits.
    let base = b"p\nh0\nmidA\nmidB\nh1\nend0\ns\n";
    let ours = b"p\nh0\nmidA\nmidB\nH1_OURS\nEND_OURS\ns\n";
    let theirs = b"p\nH0_THEIRS\nmidA\nmidB\nh1\nend0\ns\n";
    assert_eq!(
        diff3_text_merge(base, ours, theirs),
        Some(b"p\nH0_THEIRS\nmidA\nmidB\nH1_OURS\nEND_OURS\ns\n".to_vec())
    );
    // Symmetric order (ours edits first, theirs has remaining trailing edits).
    assert_eq!(
        diff3_text_merge(base, theirs, ours),
        Some(b"p\nH0_THEIRS\nmidA\nmidB\nH1_OURS\nEND_OURS\ns\n".to_vec())
    );

    // Pure insertion overlap cases:
    // 1) Both insert identical text at same point -> Some
    assert_eq!(
        diff3_text_merge(b"a\nb\n", b"a\nINS\nb\n", b"a\nINS\nb\n"),
        Some(b"a\nINS\nb\n".to_vec())
    );
    // 2) Both insert different text at same point -> None
    assert_eq!(
        diff3_text_merge(b"a\nb\n", b"a\nINS1\nb\n", b"a\nINS2\nb\n"),
        None
    );
    // 3) Disjoint pure insertions at different points -> Some
    assert_eq!(
        diff3_text_merge(b"a\nb\nc\n", b"TOP\na\nb\nc\n", b"a\nb\nc\nBOT\n"),
        Some(b"TOP\na\nb\nc\nBOT\n".to_vec())
    );
    // 4) Pure insertion on one side vs replacement on the other (both disjoint & overlapping).
    assert_eq!(
        diff3_text_merge(b"a\nb\nc\n", b"INS\na\nb\nc\n", b"a\nb\nC2\n"),
        Some(b"INS\na\nb\nC2\n".to_vec())
    );
    assert_eq!(
        diff3_text_merge(b"a\nb\nc\n", b"a\nb\nC2\n", b"INS\na\nb\nc\n"),
        Some(b"INS\na\nb\nC2\n".to_vec())
    );
    assert_eq!(diff3_text_merge(b"a\nb\n", b"a\nINS\nb\n", b"X\nY\n"), None);
    assert_eq!(diff3_text_merge(b"a\nb\n", b"X\nY\n", b"a\nINS\nb\n"), None);

    // Connected component cluster pulling multiple edits from ours (`while oi < ...`)
    // and symmetrically from theirs (`while ti < ...`).
    let cluster_base = b"0\n1\n2\n3\n";
    let two_edits = b"A\n1\nB\n3\n";
    let span_edit = b"SPAN\n3\n";
    assert_eq!(diff3_text_merge(cluster_base, two_edits, span_edit), None);
    assert_eq!(diff3_text_merge(cluster_base, span_edit, two_edits), None);

    // Additional coverage for TreeRef::get_index, DirKind::to_entry_kind, RawRefCandidate/ProllyIter,
    // pre-existing Conflict entries in merge_trees, diff_trees with None roots, and dag_section_offsets.
    assert_eq!(DirKind::Flat.to_entry_kind(), EntryKind::Tree);
    assert_eq!(DirKind::Large.to_entry_kind(), EntryKind::LargeDir);

    let te_one = Tree::new(vec![TreeEntry::blob("one", 1, d32(0x11)).unwrap()])
        .unwrap()
        .encode()
        .unwrap();
    let tr_one = TreeRef::new(&te_one, Profile::Portable).unwrap();
    assert_eq!(tr_one.get_index(0).unwrap().name(), "one");
    assert!(tr_one.get_index(1).is_none());

    let mut bad_meta = BTreeMap::new();
    bad_meta.insert(String::new(), Value::Int(1));
    assert_eq!(
        RawRefCandidate {
            target: d32(1),
            meta: bad_meta,
        }
        .encode_cbor()
        .unwrap_err()
        .code(),
        "invalid_key"
    );
    let mut oor_meta = BTreeMap::new();
    oor_meta.insert("f".to_owned(), Value::Int(i128::MAX));
    assert_eq!(
        RawRefCandidate {
            target: d32(1),
            meta: oor_meta,
        }
        .encode_cbor()
        .unwrap_err()
        .code(),
        "invalid_cbor"
    );
    assert_eq!(
        encode_ref_candidates_bytes(&[]).unwrap_err().code(),
        "empty_collection"
    );
    assert_eq!(
        validate_ref_candidates_raw(&cbor_bytes(&Value::Array(vec![Value::Int(1)])))
            .unwrap_err()
            .code(),
        "wrong_arity"
    );
    assert_eq!(
        validate_ref_candidates_raw(&cbor_bytes(&Value::Array(vec![Value::Array(vec![
            Value::Bytes(vec![1; 32]),
            Value::Int(2),
            Value::Int(3),
        ])])))
        .unwrap_err()
        .code(),
        "wrong_arity"
    );
    assert_eq!(
        validate_ref_candidates_raw(&cbor_bytes(&Value::Array(vec![Value::Array(vec![
            Value::Bytes(vec![1; 32]),
            Value::Int(2),
        ])])))
        .unwrap_err()
        .code(),
        "invalid_format"
    );
    let mut empty_key_map = livery_cbor::Map::new();
    empty_key_map.insert(String::new(), Value::Int(1));
    assert_eq!(
        validate_ref_candidates_raw(&cbor_bytes(&Value::Array(vec![Value::Array(vec![
            Value::Bytes(vec![1; 32]),
            Value::Map(empty_key_map),
        ])])))
        .unwrap_err()
        .code(),
        "invalid_key"
    );

    let leaf_raw = ProllyLeaf::new(MapKind::Generic, vec![(b"k".to_vec(), Value::Int(1))])
        .unwrap()
        .encode()
        .unwrap();
    let leaf_nr = ProllyNodeRef::new(&leaf_raw).unwrap();
    assert_eq!(leaf_nr.iter_leaf().len(), 1);
    let int_raw = ProllyInternal::new(
        MapKind::Generic,
        1,
        vec![ProllyChild::new(b"k".to_vec(), d32(2), 1, 5).unwrap()],
    )
    .unwrap()
    .encode();
    let int_nr = ProllyNodeRef::new(&int_raw).unwrap();
    assert_eq!(int_nr.iter_children().len(), 1);

    assert!(dag_section_offsets(1, 0, usize::MAX).is_none());

    // Pre-existing Conflict entries in `merge_trees` (o == t, o == b, t == b) + `diff_trees_scoped` None roots.
    let (_mdir, mstore) = new_test_store("merge-pre-conflict", Vec::new());
    let mut mb = mstore.batch().unwrap();
    let ba = mb.put(b"a").unwrap();
    let bb = mb.put(b"b").unwrap();
    let mut sorted_terms = vec![
        ConflictTerm::sized(EntryKind::Blob, 1, *ba.as_bytes()).unwrap(),
        ConflictTerm::sized(EntryKind::Blob, 1, *bb.as_bytes()).unwrap(),
    ];
    sorted_terms.sort_by_key(ConflictTerm::canonical_key);
    let cf_entry = |name: &str| TreeEntry::conflict(name, vec![], sorted_terms.clone()).unwrap();
    let sub_t = mb
        .put(
            &Tree::new(vec![
                TreeEntry::blob("inner.txt", 1, *ba.as_bytes()).unwrap(),
            ])
            .unwrap()
            .encode()
            .unwrap(),
        )
        .unwrap();
    let t_base = mb
        .put(
            &Tree::new(vec![
                TreeEntry::blob("c_ob", 1, *ba.as_bytes()).unwrap(),
                cf_entry("c_ot"),
                TreeEntry::blob("c_tb", 1, *ba.as_bytes()).unwrap(),
                TreeEntry::sized(EntryKind::Tree, "dir", 0, *sub_t.as_bytes()).unwrap(),
            ])
            .unwrap()
            .encode()
            .unwrap(),
        )
        .unwrap();
    let t_ours = mb
        .put(
            &Tree::new(vec![
                TreeEntry::blob("c_ob", 1, *ba.as_bytes()).unwrap(),
                cf_entry("c_ot"),
                cf_entry("c_tb"),
                TreeEntry::sized(EntryKind::Tree, "dir", 0, *sub_t.as_bytes()).unwrap(),
            ])
            .unwrap()
            .encode()
            .unwrap(),
        )
        .unwrap();
    let t_theirs = mb
        .put(
            &Tree::new(vec![
                cf_entry("c_ob"),
                cf_entry("c_ot"),
                TreeEntry::blob("c_tb", 1, *ba.as_bytes()).unwrap(),
                TreeEntry::sized(EntryKind::Tree, "dir", 0, *sub_t.as_bytes()).unwrap(),
            ])
            .unwrap()
            .encode()
            .unwrap(),
        )
        .unwrap();
    let mr = mb
        .merge_trees(
            Some(t_base),
            t_ours,
            t_theirs,
            &MergeOptions::new().with_text_merge(true),
        )
        .unwrap();
    mb.commit().unwrap();
    assert_eq!(mr.conflicts, vec!["c_ob", "c_ot", "c_tb"]);

    assert!(
        diff_trees(mstore.engine(), None, None, &DiffOptions::default())
            .unwrap()
            .is_empty()
    );
    assert_eq!(
        diff_trees(
            mstore.engine(),
            None,
            Some(t_base.as_bytes()),
            &DiffOptions::default()
        )
        .unwrap()
        .len(),
        4
    );
    assert_eq!(
        diff_trees(
            mstore.engine(),
            Some(t_base.as_bytes()),
            None,
            &DiffOptions::default()
        )
        .unwrap()
        .len(),
        4
    );
    assert_eq!(
        diff_trees(
            mstore.engine(),
            None,
            Some(t_base.as_bytes()),
            &only("dir/inner.txt"),
        )
        .unwrap()
        .len(),
        1
    );
    assert_eq!(
        diff_trees(
            mstore.engine(),
            Some(t_base.as_bytes()),
            None,
            &only("c_ob"),
        )
        .unwrap()
        .len(),
        1
    );
}

#[test]
fn prolly_map_multi_level_seams_collapse_and_merge_policies() {
    // 1. `prolly_map`: tiny `mask = 0x3` multi-level build, single-child collapse, mutations, seam carries,
    // out-of-bounds rank, multi-level diff windows, and all `prolly_merge` policies.
    let mut mem = MemoryBlockStore::new(Algorithm::Sha256);
    let mask = 0x3u32;
    let mut prev_root: Option<[u8; DIGEST_SIZE]> = None;
    for n in 1..=48u32 {
        let entries: Vec<(Vec<u8>, Value)> = (0..n)
            .map(|i| (format!("k{i:03}").into_bytes(), Value::Int(i128::from(i))))
            .collect();
        let built = prolly_build_from_sorted(&mut mem, MapKind::Generic, entries, mask).unwrap();
        let _ = prolly_verify_tree(&mem, &built).unwrap();
        if let Some(pr) = prev_root {
            let _ = prolly_diff(&mem, &pr, &built).unwrap();
            let _ = prolly_diff(&mem, &built, &pr).unwrap();
        }
        prev_root = Some(built);
    }
    let root48 = prev_root.unwrap();
    assert!(prolly_diff(&mem, &root48, &root48).unwrap().is_empty());

    // Leaf rank out of bounds + map_kind mismatch in `mutate_subtree`:
    let leaf1 = prolly_build_from_sorted(
        &mut mem,
        MapKind::Generic,
        vec![(b"a".to_vec(), Value::Int(1))],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    assert!(prolly_rank(&mem, &leaf1, 99).unwrap().is_none());
    let _ = prolly_diff(&mem, &leaf1, &root48).unwrap();
    assert_eq!(
        prolly_apply_mutations(
            &mut mem,
            Some(&leaf1),
            MapKind::BlobMap,
            &[MapMutation::set(b"a", Value::Bytes(vec![0; 32]))],
            mask,
        )
        .unwrap_err()
        .code(),
        "invalid_format"
    );

    // Multi-level mutations: insert before/between/after keys and remove chunks to exercise `has_carry_below` & multi-top rebuild:
    let mut muts = vec![
        MapMutation::set(b"a000", Value::Int(100)),
        MapMutation::set(b"k010_mid", Value::Int(101)),
        MapMutation::set(b"z999", Value::Int(102)),
    ];
    for i in (0..40u32).step_by(2) {
        muts.push(MapMutation::remove(format!("k{i:03}").into_bytes()));
    }
    let mutated =
        prolly_apply_mutations(&mut mem, Some(&root48), MapKind::Generic, &muts, mask).unwrap();
    let _ = prolly_verify_tree(&mem, &mutated).unwrap();
    let _ = prolly_diff(&mem, &root48, &mutated).unwrap();
    let _ = prolly_diff(&mem, &mutated, &root48).unwrap();

    // `prolly_merge` remaining arms: both removed, LWW right-removed, MapUnion resolver->None,
    // MapUnion newly added nested maps (`old_value == None`), Conflict resolver->None, Conflict without resolver, one-side removed.
    let sub_empty = prolly_empty_root(&mut mem, MapKind::Generic).unwrap();
    let base_m = prolly_build_from_sorted(
        &mut mem,
        MapKind::Generic,
        vec![
            (b"both_rem".to_vec(), Value::Int(1)),
            (b"conflict_k".to_vec(), Value::Int(1)),
            (b"lww_rem".to_vec(), Value::Int(1)),
            (b"one_rem".to_vec(), Value::Int(1)),
        ],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let left_m = prolly_build_from_sorted(
        &mut mem,
        MapKind::Generic,
        vec![
            (b"conflict_k".to_vec(), Value::Int(2)),
            (b"lww_rem".to_vec(), Value::Int(2)),
            (b"new_nested".to_vec(), Value::Bytes(leaf1.to_vec())),
        ],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let right_m = prolly_build_from_sorted(
        &mut mem,
        MapKind::Generic,
        vec![
            (b"conflict_k".to_vec(), Value::Int(3)),
            (b"new_nested".to_vec(), Value::Bytes(sub_empty.to_vec())),
            (b"one_rem".to_vec(), Value::Int(1)),
        ],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let _ = prolly_merge(
        &mut mem,
        &base_m,
        &left_m,
        &right_m,
        MapKind::Generic,
        ProllyMergePolicy::Lww,
        None,
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    // MapUnion without resolver (merges `new_nested` with `old_value == None` and falls back to LWW on `Int`!):
    let base_no_rem = prolly_build_from_sorted(
        &mut mem,
        MapKind::Generic,
        vec![(b"conflict_k".to_vec(), Value::Int(1))],
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let _ = prolly_merge(
        &mut mem,
        &base_no_rem,
        &left_m,
        &right_m,
        MapKind::Generic,
        ProllyMergePolicy::MapUnion,
        None,
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let mut drop_resolver =
        |_bs: &mut dyn BlockStore, _k: &[u8], _o: Option<&Value>, _l: &Value, _r: &Value| Ok(None);
    let _ = prolly_merge(
        &mut mem,
        &base_no_rem,
        &left_m,
        &right_m,
        MapKind::Generic,
        ProllyMergePolicy::MapUnion,
        Some(&mut drop_resolver),
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    let _ = prolly_merge(
        &mut mem,
        &base_no_rem,
        &left_m,
        &right_m,
        MapKind::Generic,
        ProllyMergePolicy::Conflict,
        Some(&mut drop_resolver),
        DEFAULT_BOUNDARY_MASK,
    )
    .unwrap();
    assert_eq!(
        prolly_merge(
            &mut mem,
            &base_no_rem,
            &left_m,
            &right_m,
            MapKind::Generic,
            ProllyMergePolicy::Conflict,
            None,
            DEFAULT_BOUNDARY_MASK,
        )
        .unwrap_err()
        .code(),
        "merge_conflict"
    );
}

#[test]
fn dag_malformed_binary_refusals_and_frontier_queries() {
    // 2. `dag.rs`: empty bloom, id limits, corrupt `SRDAG` binary matrix (`DagIndex::decode` + `DagFileReader`),
    // `is_ancestor` priority queue & shallow horizon, `first_parent_may_touch` empty/unchanged, and frontier edge cases.
    assert_eq!(build_path_bloom::<&[u8]>(&[]), Some(Vec::new()));
    assert_eq!(
        check_dag_id_limit(DAG_OCTOPUS_BIT as usize, "test")
            .unwrap_err()
            .code(),
        "out_of_range"
    );
    assert_eq!(
        checked_dag_body_len(1, 0, usize::MAX).unwrap_err().code(),
        "out_of_range"
    );

    let mut dag = DagIndex::new();
    let r0 = dag
        .append_row(d32(0x00), d32(0xA0), vec![], false, None)
        .unwrap();
    assert_eq!(
        dag.append_row(d32(0x00), d32(0xA0), vec![], false, None)
            .unwrap(),
        r0
    );
    assert_eq!(
        dag.append_row(d32(0x99), d32(0xA0), vec![99], false, None)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    let r1 = dag
        .append_row(d32(0x10), d32(0xA1), vec![r0], false, Some(Vec::new()))
        .unwrap();
    let r2 = dag
        .append_row(
            d32(0x20),
            d32(0xA2),
            vec![r0, r1],
            false,
            Some(vec![0xAA; 8]),
        )
        .unwrap();
    let _r3 = dag
        .append_row(
            d32(0x30),
            d32(0xA3),
            vec![r0, r1, r2],
            false,
            Some(vec![0xBB; 8]),
        )
        .unwrap();
    let valid_dag_bytes = dag.encode(Algorithm::Sha256).unwrap();
    assert_eq!(
        DagIndex::decode(&valid_dag_bytes, Algorithm::Sha256).unwrap(),
        dag
    );

    let mut huge_bloom_dag = dag.clone();
    huge_bloom_dag.rows[1].bloom = vec![0u8; 70_000];
    assert_eq!(
        huge_bloom_dag.encode(Algorithm::Sha256).unwrap_err().code(),
        "out_of_range"
    );

    let dag_tmp = TempStoreDir::new("dag-corrupt");
    fs::create_dir_all(&dag_tmp.path).unwrap();
    let resign = |body: &[u8]| -> Vec<u8> {
        let mut out = body.to_vec();
        let tr = compute_digest_bytes(&out, Algorithm::Sha256).unwrap();
        out.extend_from_slice(&tr);
        out
    };
    let valid_body = &valid_dag_bytes[..valid_dag_bytes.len() - 32];
    let check_both_reject = |idx_case: usize, raw: Vec<u8>, exp_code: &str| {
        assert_eq!(
            DagIndex::decode(&raw, Algorithm::Sha256)
                .unwrap_err()
                .code(),
            exp_code,
            "DagIndex case {idx_case}"
        );
        let p = dag_tmp.path.join(format!("c{idx_case}.dag"));
        fs::write(&p, &raw).unwrap();
        let err_code = match DagFileReader::open(&p) {
            Err(e) => e.code(),
            Ok(rdr) => {
                let mut code = "ok";
                for d in [d32(0x00), d32(0x10), d32(0x20), d32(0x30)] {
                    match rdr.lookup_row_id(&d) {
                        Err(e) => {
                            code = e.code();
                            break;
                        }
                        Ok(Some(rid)) => match rdr.read_row(rid) {
                            Err(e) => {
                                code = e.code();
                                break;
                            }
                            Ok(dr) => {
                                let _ = rdr.read_row_bloom(&dr).unwrap();
                            }
                        },
                        Ok(None) => {}
                    }
                }
                code
            }
        };
        if err_code != "ok" {
            assert_eq!(err_code, exp_code, "DagFileReader case {idx_case}");
        }
    };

    // Short header
    check_both_reject(0, resign(&[0u8; 20]), "truncated");
    // Bad magic
    let mut b = valid_body.to_vec();
    b[0] = b'X';
    check_both_reject(1, resign(&b), "bad_magic");
    // Unsupported header flags
    let mut b = valid_body.to_vec();
    b[8] = 1;
    check_both_reject(2, resign(&b), "unsupported_flags");
    // Non-monotonic fanout
    let mut b = valid_body.to_vec();
    b[16..20].copy_from_slice(&3u32.to_be_bytes());
    b[20..24].copy_from_slice(&1u32.to_be_bytes());
    check_both_reject(3, resign(&b), "unsorted_entries");
    // Fanout last != count
    let mut b = valid_body.to_vec();
    b[16 + 255 * 4..16 + 256 * 4].copy_from_slice(&99u32.to_be_bytes());
    check_both_reject(4, resign(&b), "size_mismatch");
    // Truncated before extra-parent table (count=100 on small body with fanout[255]=100)
    let mut b = valid_body.to_vec();
    b[12..16].copy_from_slice(&100u32.to_be_bytes());
    for i in 0..256 {
        b[16 + i * 4..20 + i * 4].copy_from_slice(&100u32.to_be_bytes());
    }
    check_both_reject(5, resign(&b), "size_mismatch");
    // Huge extra_count overflowing body_len
    let (lookup_off, rows_off, extra_off, _, _) = dag_section_offsets(4, 0, 0).unwrap();
    let mut b = valid_body.to_vec();
    b[extra_off..extra_off + 4].copy_from_slice(&5000u32.to_be_bytes());
    check_both_reject(6, resign(&b), "size_mismatch");
    // Unsorted lookup digests
    let mut b = valid_body.to_vec();
    b[lookup_off + 36..lookup_off + 68].copy_from_slice(&[0x00; 32]);
    check_both_reject(7, resign(&b), "unsorted_entries");
    // Fanout bucket disagrees with digest prefix (fanout[0] = 0 while digest[0] == 0x00)
    let mut b = valid_body.to_vec();
    b[16..20].copy_from_slice(&0u32.to_be_bytes());
    check_both_reject(8, resign(&b), "size_mismatch");
    // Lookup row_id >= n
    let mut b = valid_body.to_vec();
    b[lookup_off + 32..lookup_off + 36].copy_from_slice(&99u32.to_be_bytes());
    check_both_reject(9, resign(&b), "out_of_range");
    // Duplicate row_id across two digests
    let mut b = valid_body.to_vec();
    b[lookup_off + 36 + 32..lookup_off + 36 + 36].copy_from_slice(&0u32.to_be_bytes());
    assert_eq!(
        DagIndex::decode(&resign(&b), Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "duplicate_entry"
    );
    // Unsupported row flags
    let mut b = valid_body.to_vec();
    b[rows_off + 50..rows_off + 52].copy_from_slice(&0x0080u16.to_be_bytes());
    check_both_reject(16, resign(&b), "unsupported_flags");
    // Row bloom slice out of bounds
    let mut b = valid_body.to_vec();
    b[rows_off + 44..rows_off + 48].copy_from_slice(&9999u32.to_be_bytes());
    b[rows_off + 48..rows_off + 50].copy_from_slice(&8u16.to_be_bytes());
    check_both_reject(10, resign(&b), "out_of_range");
    // p1 without p0
    let mut b = valid_body.to_vec();
    b[rows_off + 36..rows_off + 40].copy_from_slice(&0u32.to_be_bytes());
    check_both_reject(17, resign(&b), "invalid_format");
    // p0 >= row_id (on row 1)
    let mut b = valid_body.to_vec();
    b[rows_off + 52 + 32..rows_off + 52 + 36].copy_from_slice(&1u32.to_be_bytes());
    check_both_reject(11, resign(&b), "invalid_format");
    // p1 >= row_id (on row 2, 2-parent non-octopus)
    let mut b = valid_body.to_vec();
    b[rows_off + 2 * 52 + 36..rows_off + 2 * 52 + 40].copy_from_slice(&2u32.to_be_bytes());
    check_both_reject(12, resign(&b), "invalid_format");
    // Octopus start out of bounds (on row 3)
    let mut b = valid_body.to_vec();
    b[rows_off + 3 * 52 + 36..rows_off + 3 * 52 + 40]
        .copy_from_slice(&(DAG_OCTOPUS_BIT | 50).to_be_bytes());
    check_both_reject(13, resign(&b), "out_of_range");
    // Octopus tail_len < 2 (span out of bounds)
    let mut b = valid_body.to_vec();
    b[extra_off + 4..extra_off + 8].copy_from_slice(&1u32.to_be_bytes());
    check_both_reject(14, resign(&b), "out_of_range");
    // Octopus pid >= row_id (on row 3, pid = 3)
    let mut b = valid_body.to_vec();
    b[extra_off + 8..extra_off + 12].copy_from_slice(&3u32.to_be_bytes());
    check_both_reject(15, resign(&b), "invalid_format");

    let valid_p = dag_tmp.path.join("valid.dag");
    fs::write(&valid_p, &valid_dag_bytes).unwrap();
    let v_rdr = DagFileReader::open(&valid_p).unwrap();
    assert_eq!(v_rdr.read_row(99).unwrap_err().code(), "out_of_range");
    assert!(v_rdr.lookup_row_id(&d32(0x05)).unwrap().is_none());
    let mut bad_bloom_row = v_rdr.read_row(0).unwrap();
    bad_bloom_row.bloom_offset = 9999;
    bad_bloom_row.bloom_len = 8;
    assert_eq!(
        v_rdr.read_row_bloom(&bad_bloom_row).unwrap_err().code(),
        "out_of_range"
    );
    assert!(
        v_rdr
            .scan_digests_for_rows(&std::collections::HashSet::new())
            .unwrap()
            .is_empty()
    );
    assert!(
        v_rdr
            .scan_digests_for_rows(&std::collections::HashSet::from([99]))
            .unwrap()
            .is_empty()
    );

    // `is_ancestor`, `first_parent_may_touch`, `update_dag_locked(&[])`, cycle refusal, and frontier delta edge cases:
    let (_ddir, dstore) = new_test_store("dag-queries", Vec::new());
    update_dag_locked(dstore.engine(), &[]).unwrap();
    let empty_t = put_flat_dir(&dstore, vec![]);
    let mut db = dstore.batch().unwrap();
    let b_one = *db.put(b"1").unwrap().as_bytes();
    let b_two = *db.put(b"2").unwrap().as_bytes();
    db.commit().unwrap();
    let dt1 = put_flat_dir(&dstore, vec![TreeEntry::blob("f1", 1, b_one).unwrap()]);
    let dt2 = put_flat_dir(&dstore, vec![TreeEntry::blob("f2", 1, b_two).unwrap()]);

    let dv0 = put_version(&dstore, empty_t, vec![], "v0");
    let dv1 = put_version(&dstore, empty_t, vec![dv0], "v1-same-tree");
    let dv2 = put_version(&dstore, dt1, vec![dv1], "v2");
    let dv3 = put_version(&dstore, dt2, vec![dv0], "v3-branch");
    let dv4 = put_version(&dstore, dt2, vec![dv2, dv3], "v4-merge");
    let dv_shallow = put_version(&dstore, dt1, vec![d32(0xFE)], "v-shallow");
    let dv_shallow_child = put_version(&dstore, dt2, vec![dv_shallow], "v-shallow-child");

    assert!(first_parent_may_touch(dstore.engine(), &dv1, "/").unwrap());
    assert!(!first_parent_may_touch(dstore.engine(), &dv1, "f1").unwrap());
    assert!(is_ancestor(dstore.engine(), &dv0, &dv0).unwrap());
    assert!(is_ancestor(dstore.engine(), &dv0, &dv4).unwrap());
    assert!(!is_ancestor(dstore.engine(), &dv4, &dv0).unwrap());
    assert!(!is_ancestor(dstore.engine(), &dv2, &dv3).unwrap());
    assert!(is_ancestor(dstore.engine(), &dv_shallow, &dv_shallow_child).unwrap());
    assert!(!is_ancestor(dstore.engine(), &dv0, &dv_shallow_child).unwrap());
    assert!(!is_ancestor(dstore.engine(), &d32(0xFD), &dv4).unwrap());
    assert!(
        merge_base(dstore.engine(), &dv0, &d32(0xFD))
            .unwrap()
            .is_empty()
    );

    // Frontier delta edge cases: empty want, non-version want, shallow want, disjoint have_roots!
    assert!(
        compute_dag_frontier_delta(dstore.engine(), &[], &[dv0])
            .unwrap()
            .unwrap()
            .wanted_commits
            .is_empty()
    );
    assert!(
        compute_dag_frontier_delta(dstore.engine(), &[b_one], &[])
            .unwrap()
            .is_none()
    );
    assert!(
        compute_dag_frontier_delta(dstore.engine(), &[dv_shallow_child], &[dv0])
            .unwrap()
            .is_none()
    );
    let dv_disjoint = put_version(&dstore, dt1, vec![], "disjoint-root");
    let dis_delta = compute_dag_frontier_delta(dstore.engine(), &[dv_disjoint], &[dv2])
        .unwrap()
        .unwrap();
    assert_eq!(dis_delta.wanted_commits.len(), 1);
    assert_eq!(dis_delta.wanted_commits[0].2, vec![dt1]);

    // Pruned cut branches in `is_ancestor`, `merge_base`, `prune_dag_locked`, and `compute_dag_frontier_delta`:
    let cut = PrunedCut::new(dv0, "heads", 123).unwrap();
    let pruned_p = dstore
        .root()
        .join("index")
        .join("pruned")
        .join(format!("{}.cbor", digest::hex_encode(&dv0)));
    fs::create_dir_all(pruned_p.parent().unwrap()).unwrap();
    fs::write(&pruned_p, cut.encode()).unwrap();
    {
        let lk = dstore.engine().acquire_seal_lock().unwrap();
        prune_dag_locked(dstore.engine(), |d| d != &dv0).unwrap();
        lk.release();
    }
    let dv0_cuts = BTreeSet::from([dv0]);
    assert!(is_ancestor_with_cuts(dstore.engine(), &dv0, &dv0, &dv0_cuts).unwrap());
    assert!(!is_ancestor_with_cuts(dstore.engine(), &dv0, &dv2, &dv0_cuts).unwrap());
    assert!(
        merge_base_with_cuts(dstore.engine(), &dv0, &dv0, &dv0_cuts)
            .unwrap()
            .is_empty()
    );
    assert!(
        merge_base_with_cuts(dstore.engine(), &dv0, &dv2, &dv0_cuts)
            .unwrap()
            .is_empty()
    );
    assert!(
        compute_dag_frontier_delta(dstore.engine(), &[d32(0xFE)], &[])
            .unwrap()
            .is_none()
    );
    assert!(
        compute_dag_frontier_delta(dstore.engine(), &[dv2], &[dv0])
            .unwrap()
            .is_none()
    );
}

#[test]
fn ref_namespace_monotone_conflicts_annotations_and_shallow_history() {
    // 3. `refs.rs` remaining branches: diamond/missing/limited history, privately staged monotone ancestry,
    // required annotations on SRV1 Version, MapUnion/LWW conflict merges, restore_version refusals & window cuts,
    // WriteOnce/Monotone CAS refusals, and `resolve_ref` with `base_version`.
    let ns_mono_conf = Namespace::new(
        "mconf",
        NamespaceConfig::new(
            MutationMode::Monotone,
            MergeMode::Conflict,
            HistoryMode::Window,
            Some(1),
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let ns_wo = Namespace::new(
        "wo",
        NamespaceConfig::new(
            MutationMode::WriteOnce,
            MergeMode::Conflict,
            HistoryMode::None,
            None,
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let ns_lww = Namespace::new(
        "lww",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::Lww,
            HistoryMode::Full,
            None,
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let ns_union = Namespace::new(
        "union",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::MapUnion,
            HistoryMode::Full,
            None,
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let ns_ann = Namespace::new(
        "ann",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::Conflict,
            HistoryMode::Full,
            None,
            DurabilityMode::None,
            Profile::Portable,
            vec!["lic".to_owned()],
        )
        .unwrap(),
    )
    .unwrap();
    let (_rdir, rstore) = new_test_store(
        "refs-rem",
        vec![ns_mono_conf, ns_wo, ns_lww, ns_union, ns_ann],
    );
    let wrap_r = |raw: [u8; 32]| Digest::from_array(Algorithm::Sha256, raw).unwrap();

    // Privately staged monotone ancestry chain (`v_c0 -> v_s1 -> v_s2`, self-equal, non-version parent, base_version):
    let mut rb0 = rstore.batch().unwrap();
    let rt0 = *rb0
        .put_tree(&Tree::new(Vec::new()).unwrap())
        .unwrap()
        .as_bytes();
    let rv_c0 = Version::new(rt0, vec![], BTreeMap::new(), None, vec![]).unwrap();
    let d_c0 = rb0.put_version(&rv_c0).unwrap();
    rb0.set_ref("main", d_c0, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    let h_m0 = rb0.commit_refs("mconf", &RefCommitOptions::new()).unwrap();

    let mut rb1 = rstore.batch().unwrap();
    let non_ver = rb1.put(b"not-a-version").unwrap();
    let rv_s1a = Version::new(
        rt0,
        vec![*non_ver.as_bytes(), *d_c0.as_bytes()],
        BTreeMap::new(),
        None,
        vec![("s".to_owned(), Value::Int(1))],
    )
    .unwrap();
    let d_s1a = rb1.put_version(&rv_s1a).unwrap();
    let rv_s1b = Version::new(
        rt0,
        vec![*d_c0.as_bytes()],
        BTreeMap::new(),
        None,
        vec![("s".to_owned(), Value::Int(2))],
    )
    .unwrap();
    let d_s1b = rb1.put_version(&rv_s1b).unwrap();
    let rv_s2 = Version::new(
        rt0,
        vec![*d_s1a.as_bytes(), *d_s1b.as_bytes()],
        BTreeMap::new(),
        None,
        vec![],
    )
    .unwrap();
    let d_s2 = rb1.put_version(&rv_s2).unwrap();
    rb1.set_ref("main", d_s2, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut m_opts = RefCommitOptions::new();
    m_opts.base_version = Some(h_m0);
    let h_m1 = rb1.commit_refs("mconf", &m_opts).unwrap();

    // Create a 2-candidate conflict on `mconf/branch` via concurrent `base_version`, then test monotone refusal on conflicted ref + `resolve_ref` errors + `resolve_ref` with `base_version`!
    let mut cb_a = rstore.batch().unwrap();
    let d_ca = cb_a
        .put(
            &Version::new(
                rt0,
                vec![],
                BTreeMap::new(),
                None,
                vec![("b".to_owned(), Value::Int(1))],
            )
            .unwrap()
            .encode()
            .unwrap(),
        )
        .unwrap();
    cb_a.set_ref("branch", d_ca, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let _h_ca = cb_a.commit_refs("mconf", &RefCommitOptions::new()).unwrap();

    let mut cb_b = rstore.batch().unwrap();
    let d_cb = cb_b
        .put(
            &Version::new(
                rt0,
                vec![],
                BTreeMap::new(),
                None,
                vec![("b".to_owned(), Value::Int(2))],
            )
            .unwrap()
            .encode()
            .unwrap(),
        )
        .unwrap();
    cb_b.set_ref("branch", d_cb, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut cb_opts = RefCommitOptions::new();
    cb_opts.base_version = Some(h_m1);
    let _h_cb = cb_b.commit_refs("mconf", &cb_opts).unwrap();
    assert!(
        rstore
            .ref_entry("mconf", "branch")
            .unwrap()
            .unwrap()
            .is_conflict()
    );

    // Monotone `set_ref` on conflicted ref -> `ref_conflict`:
    let mut cb_fail = rstore.batch().unwrap();
    cb_fail
        .set_ref("branch", d_s2, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    assert_eq!(
        cb_fail
            .commit_refs("mconf", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "ref_conflict"
    );

    // `resolve_ref` on absent ref, non-conflicted ref, non-candidate digest, and valid `resolve_ref` with `base_version`:
    let mut res_err1 = rstore.batch().unwrap();
    res_err1
        .resolve_ref("absent", d_ca, BTreeMap::new())
        .unwrap();
    assert_eq!(
        res_err1
            .commit_refs("mconf", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "ref_conflict"
    );

    let mut res_err2 = rstore.batch().unwrap();
    res_err2.resolve_ref("main", d_s2, BTreeMap::new()).unwrap();
    assert_eq!(
        res_err2
            .commit_refs("mconf", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "ref_conflict"
    );

    let mut res_err3 = rstore.batch().unwrap();
    res_err3
        .resolve_ref("branch", d_s2, BTreeMap::new())
        .unwrap();
    assert_eq!(
        res_err3
            .commit_refs("mconf", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "invalid_digest"
    );

    let mut res_ok = rstore.batch().unwrap();
    res_ok.resolve_ref("branch", d_ca, BTreeMap::new()).unwrap();
    let mut res_opts = RefCommitOptions::new();
    res_opts.base_version = Some(h_m1);
    let _ = res_ok.commit_refs("mconf", &res_opts).unwrap();
    assert!(
        !rstore
            .ref_entry("mconf", "branch")
            .unwrap()
            .unwrap()
            .is_conflict()
    );

    // `restore_version` combined with staged ref -> `invalid_policy`, and valid `restore_version` on windowed `mconf` & history-none `wo`:
    let mut rst_bad = rstore.batch().unwrap();
    rst_bad
        .set_ref("x", d_c0, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut rst_opts = RefCommitOptions::new();
    rst_opts.restore_version = Some(h_m1);
    assert_eq!(
        rst_bad.commit_refs("mconf", &rst_opts).unwrap_err().code(),
        "invalid_policy"
    );

    let rst_good = rstore.batch().unwrap();
    rst_opts.attachments.insert("extra".to_owned(), d_c0);
    let _ = rst_good.commit_refs("mconf", &rst_opts).unwrap();
    assert_eq!(rstore.namespace_history("mconf", Some(1)).unwrap().len(), 1);

    // WriteOnce CAS & remove refusals + `restore_version` on `HistoryMode::None`:
    let mut wo1 = rstore.batch().unwrap();
    wo1.set_ref("r", d_c0, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    let h_wo1 = wo1.commit_refs("wo", &RefCommitOptions::new()).unwrap();

    let mut wo2 = rstore.batch().unwrap();
    wo2.set_ref("r", d_s2, BTreeMap::new(), RefExpect::Target(d_s2))
        .unwrap();
    assert_eq!(
        wo2.commit_refs("wo", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "write_once_refused"
    );

    let mut wo3 = rstore.batch().unwrap();
    wo3.remove_ref("r", RefExpect::Target(d_s2)).unwrap();
    assert_eq!(
        wo3.commit_refs("wo", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "write_once_refused"
    );

    let wo_rst = rstore.batch().unwrap();
    let mut wo_ropts = RefCommitOptions::new();
    wo_ropts.restore_version = Some(h_wo1);
    let _ = wo_rst.commit_refs("wo", &wo_ropts).unwrap();

    // LWW concurrent conflict merge (`merge_ref_conflict_values` Lww arm) & remove_ref CAS failure:
    let mut lb0 = rstore.batch().unwrap();
    lb0.set_ref("k", d_c0, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    let h_l0 = lb0.commit_refs("lww", &RefCommitOptions::new()).unwrap();

    let mut lb1 = rstore.batch().unwrap();
    lb1.set_ref("k", d_ca, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let _ = lb1.commit_refs("lww", &RefCommitOptions::new()).unwrap();

    let mut lb2 = rstore.batch().unwrap();
    lb2.set_ref("k", d_cb, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut l_opts = RefCommitOptions::new();
    l_opts.base_version = Some(h_l0);
    let _ = lb2.commit_refs("lww", &l_opts).unwrap();
    assert_eq!(
        rstore
            .ref_entry("lww", "k")
            .unwrap()
            .unwrap()
            .target()
            .unwrap(),
        d_cb
    );

    let mut lb_rem_fail = rstore.batch().unwrap();
    lb_rem_fail
        .remove_ref("k", RefExpect::Target(d_c0))
        .unwrap();
    assert_eq!(
        lb_rem_fail
            .commit_refs("lww", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "ref_conflict"
    );

    // MapUnion: metadata-carrying `resolve_ref` refusal, concurrent new key (`old_val == None`), and mismatched `MapKind` refusal!
    let mut ub0 = rstore.batch().unwrap();
    let m_gen1 = ub0
        .build_map(MapKind::Generic, [(b"a".as_slice(), Value::Int(1))])
        .unwrap();
    let m_gen2 = ub0
        .build_map(MapKind::Generic, [(b"b".as_slice(), Value::Int(2))])
        .unwrap();
    let m_blob = ub0
        .build_map(
            MapKind::BlobMap,
            [(b"c".as_slice(), Value::Bytes(vec![0x11; 32]))],
        )
        .unwrap();
    ub0.set_ref("seed", m_gen1, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    let h_u0 = ub0.commit_refs("union", &RefCommitOptions::new()).unwrap();

    let mut ub_meta_res = rstore.batch().unwrap();
    ub_meta_res
        .resolve_ref(
            "seed",
            m_gen1,
            BTreeMap::from([("m".to_owned(), Value::Int(1))]),
        )
        .unwrap();
    assert_eq!(
        ub_meta_res
            .commit_refs("union", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "invalid_policy"
    );

    let mut ub1 = rstore.batch().unwrap();
    ub1.set_ref("added_both", m_gen1, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let _ = ub1.commit_refs("union", &RefCommitOptions::new()).unwrap();

    let mut ub2 = rstore.batch().unwrap();
    ub2.set_ref("added_both", m_gen2, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut u_opts = RefCommitOptions::new();
    u_opts.base_version = Some(h_u0);
    let h_u2 = ub2.commit_refs("union", &u_opts).unwrap();
    let merged_map_d = rstore
        .ref_entry("union", "added_both")
        .unwrap()
        .unwrap()
        .target()
        .unwrap();
    assert_eq!(rstore.map(merged_map_d).unwrap().len().unwrap(), 2);

    let mut ub_mismatch = rstore.batch().unwrap();
    ub_mismatch
        .set_ref("added_both", m_blob, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    u_opts.base_version = Some(h_u0);
    assert_eq!(
        ub_mismatch
            .commit_refs("union", &u_opts)
            .unwrap_err()
            .code(),
        "invalid_format"
    );
    let _ = h_u2;

    // Required annotations on an SRV1 Version target (missing vs embedded in Version.attachments):
    let mut ab = rstore.batch().unwrap();
    let f_d = ab.put(b"code").unwrap();
    let t_code = ab
        .put(
            &Tree::new(vec![TreeEntry::blob("a.rs", 4, *f_d.as_bytes()).unwrap()])
                .unwrap()
                .encode()
                .unwrap(),
        )
        .unwrap();
    let ver_no_ann = ab
        .put(
            &Version::new(*t_code.as_bytes(), vec![], BTreeMap::new(), None, vec![])
                .unwrap()
                .encode()
                .unwrap(),
        )
        .unwrap();
    ab.set_ref("v", ver_no_ann, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    assert_eq!(
        ab.commit_refs("ann", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "missing_annotation"
    );

    let mut ab2 = rstore.batch().unwrap();
    let f_d2 = ab2.put(b"code").unwrap();
    let t_code2 = ab2
        .put(
            &Tree::new(vec![TreeEntry::blob("a.rs", 4, *f_d2.as_bytes()).unwrap()])
                .unwrap()
                .encode()
                .unwrap(),
        )
        .unwrap();
    let ann_obj = Annotation::new(
        *t_code2.as_bytes(),
        vec![
            AnnotationRule::new(
                "",
                BTreeMap::from([("lic".to_owned(), Value::Text("MIT".to_owned()))]),
            )
            .unwrap(),
        ],
    )
    .unwrap();
    let ann_d = ab2.put_annotation(&ann_obj).unwrap();
    let ver_with_ann = ab2
        .put_version(
            &Version::new(
                *t_code2.as_bytes(),
                vec![],
                BTreeMap::from([("annotations".to_owned(), *ann_d.as_bytes())]),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    ab2.set_ref("v", ver_with_ann, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let _ = ab2.commit_refs("ann", &RefCommitOptions::new()).unwrap();

    #[cfg(feature = "blake3")]
    {
        let bad_alg_b = rstore.batch().unwrap();
        let mut bad_ropts = RefCommitOptions::new();
        bad_ropts.base_version = Some(Digest::from_array(Algorithm::Blake3, [0x22; 32]).unwrap());
        assert_eq!(
            bad_alg_b.commit_refs("lww", &bad_ropts).unwrap_err().code(),
            "invalid_digest"
        );
    }

    // Diamond + missing parent in `namespace_history`:
    let mut hb = rstore.batch().unwrap();
    let p_a = hb
        .put_version(
            &Version::new(
                *m_gen1.as_bytes(),
                vec![d32(0xEE)],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    let p_b1 = hb
        .put_version(
            &Version::new(
                *m_gen1.as_bytes(),
                vec![*p_a.as_bytes()],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    let p_b2 = hb
        .put_version(
            &Version::new(
                *m_gen1.as_bytes(),
                vec![*p_a.as_bytes()],
                BTreeMap::from([("att".to_owned(), *f_d.as_bytes())]),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    let p_top = hb
        .put_version(
            &Version::new(
                *m_gen1.as_bytes(),
                vec![*p_b1.as_bytes(), *p_b2.as_bytes()],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    hb.commit().unwrap();
    fs::write(rstore.root().join("refs").join("lww"), p_top.as_bytes()).unwrap();
    let hist = rstore.namespace_history("lww", None).unwrap();
    assert_eq!(hist.len(), 4);

    // Additional DAG & refs edge cases for 100% line coverage:
    // 1. `DagFileReader::lookup_row_id` `Ordering::Greater` (`hi = mid`) within a single fanout bucket:
    {
        let mut b_dag = DagIndex::new();
        let mut d_lo = [0u8; 32];
        d_lo[0] = 0x42;
        d_lo[1] = 0x10;
        let mut d_hi = [0u8; 32];
        d_hi[0] = 0x42;
        d_hi[1] = 0x30;
        let _ = b_dag
            .append_row(d_lo, [0x01; 32], vec![], false, Some(vec![]))
            .unwrap();
        let _ = b_dag
            .append_row(d_hi, [0x01; 32], vec![], false, Some(vec![]))
            .unwrap();
        let b_dag_path = _rdir.path.join("bucket_dag.bin");
        fs::write(&b_dag_path, b_dag.encode(Algorithm::Sha256).unwrap()).unwrap();
        let rdr = DagFileReader::open(&b_dag_path).unwrap();
        let mut q_less = [0u8; 32];
        q_less[0] = 0x42;
        q_less[1] = 0x05;
        assert_eq!(rdr.lookup_row_id(&q_less).unwrap(), None);
    }

    // 2. `update_dag_locked` pruned root skip (`965`), cycle refusal (`971-974`), unindexed stored ancestor (`981`),
    //    `first_parent_may_touch` on pruned version before & after `index/dag` exists (`1204, 1207`),
    //    `is_ancestor` & `merge_base` on erased version (`1224, 1384`), generation cutoff (`1291`),
    //    stale-in-heap decrement (`1338, 1423`), shallow row_cache re-push (`1343`),
    //    and `compute_dag_frontier_delta` active==0 (`1596`), duplicate have trees (`1628`), duplicate merge parent trees (`1676`):
    {
        let (_ddir, dstore) = new_test_store("dag-extra", vec![]);
        let mut b0 = dstore.batch().unwrap();
        let t_e = b0.put_tree(&Tree::new(vec![]).unwrap()).unwrap();
        let v_cut_obj =
            Version::new(*t_e.as_bytes(), vec![], BTreeMap::new(), None, vec![]).unwrap();
        let v_cut_d = b0.put_version(&v_cut_obj).unwrap();
        b0.commit().unwrap();
        // Remove `index/dag` and mark `v_cut_d` as a `PrunedCut`:
        let dag_file = dstore.root().join("index").join("dag");
        let _ = livery_os::unlink_retry(&dag_file);
        let cut_rec = PrunedCut::new(*v_cut_d.as_bytes(), "main", 1).unwrap();
        let cut_dir = dstore.root().join("index").join("pruned");
        fs::create_dir_all(&cut_dir).unwrap();
        fs::write(
            cut_dir.join(format!("{}.cbor", digest::hex_encode(v_cut_d.as_bytes()))),
            cut_rec.encode(),
        )
        .unwrap();
        // `update_dag_locked` on pruned version (`965`) leaves `index/dag` absent, and `first_parent_may_touch` hits `1204`:
        update_dag_locked(dstore.engine(), &[(*v_cut_d.as_bytes(), v_cut_obj.clone())]).unwrap();
        assert!(dstore.first_parent_may_touch(v_cut_d, "foo.rs").unwrap());

        // Cycle refusal (`971-974`):
        let cyc_a = [0xC1; 32];
        let cyc_b = [0xC2; 32];
        let cyc_va =
            Version::new(*t_e.as_bytes(), vec![cyc_b], BTreeMap::new(), None, vec![]).unwrap();
        let cyc_vb =
            Version::new(*t_e.as_bytes(), vec![cyc_a], BTreeMap::new(), None, vec![]).unwrap();
        assert_eq!(
            update_dag_locked(dstore.engine(), &[(cyc_a, cyc_va), (cyc_b, cyc_vb)],)
                .unwrap_err()
                .code(),
            "invalid_format"
        );

        // Build commit graph for `981`, `1207`, `1284/1291`, `1338/1343/1423`, `1596`, `1628`, `1676`:
        let mk_ver = |st: &Store, parents: Vec<Digest>, hdr: &str| -> Digest {
            let mut b = st.batch().unwrap();
            let v = Version::new(
                *t_e.as_bytes(),
                parents.into_iter().map(|d| *d.as_bytes()).collect(),
                BTreeMap::new(),
                None,
                vec![(hdr.to_owned(), Value::Int(1))],
            )
            .unwrap();
            let d = b.put_version(&v).unwrap();
            b.commit().unwrap();
            d
        };
        let r0 = mk_ver(&dstore, vec![], "r0"); // gen 1
        let a1 = mk_ver(&dstore, vec![r0], "a1"); // gen 2
        let anc_a2 = mk_ver(&dstore, vec![a1], "a2"); // gen 3 (anc)
        let b0 = mk_ver(&dstore, vec![], "b0"); // gen 1 (disjoint root sharing `t_e`)
        let b1 = mk_ver(&dstore, vec![b0], "b1"); // gen 2, row_id > anc_a2
        let b2 = mk_ver(&dstore, vec![b1], "b2"); // gen 3 == anc_a2.gen, row_id > anc_a2
        let desc_b3 = mk_ver(&dstore, vec![b2], "b3"); // gen 4 -> pops b2 (gen 3 <= anc.gen 3) -> hits `1291`!
        assert!(!is_ancestor(dstore.engine(), anc_a2.as_bytes(), desc_b3.as_bytes()).unwrap());

        // Delete `index/dag` and re-index from `desc_b3` so `index_version_recursive` loads stored `b2, b1, b0` (`981`):
        let _ = livery_os::unlink_retry(&dag_file);
        let _ = ensure_roots_indexed(dstore.engine(), &[*desc_b3.as_bytes()]).unwrap();
        // Now `index/dag` exists without `v_cut_d`: `first_parent_may_touch(v_cut_d)` hits `1207`!
        assert!(dstore.first_parent_may_touch(v_cut_d, "foo.rs").unwrap());

        // Asymmetric diamond for `1338` (`was_active && !now_active`) and `1423` (`!was_active` on pop):
        let p_low = a1; // gen 2
        let lca3 = anc_a2; // gen 3, parent p_low
        let m4 = mk_ver(&dstore, vec![lca3], "m4"); // gen 4, parent lca3
        let v1_asym = mk_ver(&dstore, vec![p_low, m4], "v1_asym"); // gen 5, parents [p_low(gen 2), m4(gen 4)]
        let v2_asym = mk_ver(&dstore, vec![lca3, b0], "v2_asym"); // gen 4, parents [lca3(gen 3), b0(gen 1)]
        assert_eq!(dstore.merge_base(v1_asym, v2_asym).unwrap(), vec![lca3]);

        // Shallow boundary (`gen == 0`, heap key `u32::MAX`) re-push from child (`gen == 1`) -> hits `1343` (`row_cache.get` `Some`):
        let sh_p = mk_ver(&dstore, vec![v_cut_d], "sh_p"); // parent is pruned -> shallow_boundary (`gen == 0`)!
        let sh_q = mk_ver(&dstore, vec![sh_p], "sh_q"); // gen 1
        let sh_v1 = mk_ver(&dstore, vec![sh_p], "sh_v1"); // gen 1
        let sh_v2 = mk_ver(&dstore, vec![sh_q], "sh_v2"); // gen 2
        assert_eq!(dstore.merge_base(sh_v1, sh_v2).unwrap(), vec![sh_p]);

        // Frontier delta: `want == have` (`1596`), disjoint multiple `have_roots` sharing `t_e` (`1628`),
        // and `WANT` merge commit whose two parents share `t_e` (`1676`):
        assert!(dstore.missing_objects(&[r0], &[r0]).unwrap().is_empty());
        let w_merge_same_tree = mk_ver(&dstore, vec![r0, a1], "w_merge_same_tree");
        let _ = dstore
            .missing_objects(&[w_merge_same_tree], &[v_cut_d, b0, b1])
            .unwrap();

        // Erased version error propagation in `is_ancestor` (`1224`) & `merge_base` (`1384`):
        let subj = Subject::new(SubjectKind::Person, "u").unwrap();
        let v_er = mk_ver(&dstore, vec![], "er");
        let _ = dstore.erase(v_er, &subj, "test").unwrap();
        assert_eq!(
            is_ancestor(dstore.engine(), r0.as_bytes(), v_er.as_bytes())
                .unwrap_err()
                .code(),
            "object_erased"
        );
        assert_eq!(
            dstore.merge_base(r0, v_er).unwrap_err().code(),
            "object_erased"
        );
    }

    // 3. Remaining `refs.rs` branches:
    //    - `namespace_history` erased ancestor (`443`) & pruned parent (`471`)
    //    - `is_ancestor_in_batch`: committed descendant (`530`), pruned ancestor (`535`), diamond staged + non-SRV1 parent + committed frontier (`542..565`)
    //    - `extract_map_union_digest` multi-candidate refusal (`613-616`) & non-SRP1 target in `MapUnion` (`787`)
    //    - `remove_ref` in `required_annotations` + `Volatile` namespace (`800, 930`)
    {
        // `remove_ref` in `"ann"` (`Volatile` + `required_annotations = ["lic"]`) on existing & non-existent keys (`800, 917, 930`), and `remove_ref` in `"union"` (`MapUnion`, `774`):
        let mut ab_rem = rstore.batch().unwrap();
        ab_rem.remove_ref("v", RefExpect::Any).unwrap();
        ab_rem.remove_ref("absent_v", RefExpect::Any).unwrap();
        let _ = ab_rem.commit_refs("ann", &RefCommitOptions::new()).unwrap();
        assert!(rstore.ref_entry("ann", "v").unwrap().is_none());

        let mut ub_rem = rstore.batch().unwrap();
        ub_rem.remove_ref("absent_u", RefExpect::Any).unwrap();
        let _ = ub_rem
            .commit_refs("union", &RefCommitOptions::new())
            .unwrap();

        // Non-SRP1 target in `"union"` (`MapUnion`) -> covers `787`!
        let mut ub_bad = rstore.batch().unwrap();
        ub_bad
            .set_ref("not_prolly", f_d2, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        assert_eq!(
            ub_bad
                .commit_refs("union", &RefCommitOptions::new())
                .unwrap_err()
                .code(),
            "wrong_arity"
        );

        // `extract_map_union_digest` refusal (`613-616`) when existing ref on disk in `"union"` has metadata:
        let mut cand_map = livery_cbor::Map::new();
        cand_map.insert("m", Value::Int(1));
        let bad_cand_val = Value::Array(vec![Value::Array(vec![
            Value::Bytes(m_gen1.as_bytes().to_vec()),
            Value::Map(cand_map),
        ])]);
        let bad_union_leaf =
            ProllyLeaf::new(MapKind::Refs, vec![(b"corrupt_u".to_vec(), bad_cand_val)]).unwrap();
        let mut ub_seed = rstore.batch().unwrap();
        let bad_u_tree = ub_seed
            .put_structured(&bad_union_leaf.encode().unwrap())
            .unwrap();
        let bad_u_ver = ub_seed
            .put_version(
                &Version::new(
                    *bad_u_tree.as_bytes(),
                    vec![],
                    BTreeMap::new(),
                    None,
                    vec![],
                )
                .unwrap(),
            )
            .unwrap();
        ub_seed.commit().unwrap();
        fs::write(
            rstore.root().join("refs").join("union"),
            bad_u_ver.as_bytes(),
        )
        .unwrap();
        let mut ub_c1 = rstore.batch().unwrap();
        ub_c1
            .set_ref("corrupt_u", m_gen1, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        let _ = ub_c1
            .commit_refs("union", &RefCommitOptions::new())
            .unwrap();
        let mut ub_c2 = rstore.batch().unwrap();
        ub_c2
            .set_ref("corrupt_u", m_gen2, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        let mut u_bad_opts = RefCommitOptions::new();
        u_bad_opts.base_version = Some(bad_u_ver);
        assert_eq!(
            ub_c2.commit_refs("union", &u_bad_opts).unwrap_err().code(),
            "invalid_policy"
        );

        // `is_ancestor_in_batch` full path in a clean `Monotone` namespace:
        let mono_cfg = NamespaceConfig::new(
            MutationMode::Monotone,
            MergeMode::Lww,
            HistoryMode::Window,
            Some(1),
            DurabilityMode::None,
            Profile::Portable,
            vec![],
        )
        .unwrap();
        let (_mdir, mstore) =
            new_test_store("mono-extra", vec![Namespace::new("m", mono_cfg).unwrap()]);
        let mut mb0 = mstore.batch().unwrap();
        let mt_e = mb0.put_tree(&Tree::new(vec![]).unwrap()).unwrap();
        let mc0 = mb0
            .put_version(
                &Version::new(*mt_e.as_bytes(), vec![], BTreeMap::new(), None, vec![]).unwrap(),
            )
            .unwrap();
        let mc1 = mb0
            .put_version(
                &Version::new(
                    *mt_e.as_bytes(),
                    vec![*mc0.as_bytes()],
                    BTreeMap::new(),
                    None,
                    vec![],
                )
                .unwrap(),
            )
            .unwrap();
        let mc2 = mb0
            .put_version(
                &Version::new(
                    *mt_e.as_bytes(),
                    vec![*mc1.as_bytes()],
                    BTreeMap::new(),
                    None,
                    vec![],
                )
                .unwrap(),
            )
            .unwrap();
        mb0.set_ref("tip", mc0, BTreeMap::new(), RefExpect::Absent)
            .unwrap();
        let _ = mb0.commit_refs("m", &RefCommitOptions::new()).unwrap();

        // Update `"tip"` to ALREADY-COMMITTED `mc1` -> hits `530`!
        let mut mb1 = mstore.batch().unwrap();
        mb1.set_ref("tip", mc1, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        let _ = mb1.commit_refs("m", &RefCommitOptions::new()).unwrap();

        // Staged commit whose committed parent `mc0` is NOT a descendant of `mc1` -> hits `refs.rs:557` (`is_ancestor` returns `false`):
        let mut mb_non_ff = mstore.batch().unwrap();
        let ms_non_ff = mb_non_ff
            .put_version(
                &Version::new(
                    *mt_e.as_bytes(),
                    vec![*mc0.as_bytes()],
                    BTreeMap::new(),
                    None,
                    vec![("nff".to_owned(), Value::Int(1))],
                )
                .unwrap(),
            )
            .unwrap();
        mb_non_ff
            .set_ref("tip", ms_non_ff, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        assert_eq!(
            mb_non_ff
                .commit_refs("m", &RefCommitOptions::new())
                .unwrap_err()
                .code(),
            "not_fast_forward"
        );

        // Stage diamond `ms2 -> [ms1a, ms1b] -> ms0 -> [mblob, mc2]` (where `mc2` descends from committed `mc1`!) -> hits `542, 548-549, 553, 563-565`, AND `history_window = Some(1)` cuts namespace history so `namespace_history` hits `471`!
        let mut mb2 = mstore.batch().unwrap();
        let mblob = mb2.put(b"not-a-version-blob").unwrap();
        let ms0 = mb2
            .put_version(
                &Version::new(
                    *mt_e.as_bytes(),
                    vec![*mblob.as_bytes(), *mc2.as_bytes()],
                    BTreeMap::new(),
                    None,
                    vec![],
                )
                .unwrap(),
            )
            .unwrap();
        let ms1a = mb2
            .put_version(
                &Version::new(
                    *mt_e.as_bytes(),
                    vec![*ms0.as_bytes()],
                    BTreeMap::new(),
                    None,
                    vec![("a".to_owned(), Value::Int(1))],
                )
                .unwrap(),
            )
            .unwrap();
        let ms1b = mb2
            .put_version(
                &Version::new(
                    *mt_e.as_bytes(),
                    vec![*ms0.as_bytes()],
                    BTreeMap::new(),
                    None,
                    vec![("b".to_owned(), Value::Int(2))],
                )
                .unwrap(),
            )
            .unwrap();
        let ms2 = mb2
            .put_version(
                &Version::new(
                    *mt_e.as_bytes(),
                    vec![*ms1a.as_bytes(), *ms1b.as_bytes()],
                    BTreeMap::new(),
                    None,
                    vec![],
                )
                .unwrap(),
            )
            .unwrap();
        mb2.set_ref("tip", ms2, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        let _ = mb2.commit_refs("m", &RefCommitOptions::new()).unwrap();
        // `history_window = Some(1)` recorded a PrunedCut on the parent of `m`'s head -> `namespace_history` hits `471`!
        assert_eq!(mstore.namespace_history("m", None).unwrap().len(), 1);

        // Mark `ms2` itself in `index/pruned/` and attempt a staged update on `"tip"` -> hits `535`!
        let cut_ms2 = PrunedCut::new(*ms2.as_bytes(), "m", 2).unwrap();
        fs::write(
            mstore.root().join("index").join("pruned").join(format!(
                "{}--{}.cbor",
                digest::hex_encode(b"m"),
                digest::hex_encode(ms2.as_bytes())
            )),
            cut_ms2.encode(),
        )
        .unwrap();
        let mut mb3 = mstore.batch().unwrap();
        let ms3 = mb3
            .put_version(
                &Version::new(
                    *mt_e.as_bytes(),
                    vec![*ms2.as_bytes()],
                    BTreeMap::new(),
                    None,
                    vec![],
                )
                .unwrap(),
            )
            .unwrap();
        mb3.set_ref("tip", ms3, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        assert_eq!(
            mb3.commit_refs("m", &RefCommitOptions::new())
                .unwrap_err()
                .code(),
            "not_fast_forward"
        );

        // Erasing ancestor `p_a` acts as a shallow terminal cut (`hist.len() == 3`), while
        // erasing the head `p_top` itself returns `"object_erased"`.
        let _ = rstore
            .erase(
                p_a,
                &Subject::new(SubjectKind::Person, "u").unwrap(),
                "gdpr",
            )
            .unwrap();
        assert_eq!(rstore.namespace_history("lww", None).unwrap().len(), 3);
        let _ = rstore
            .erase(
                p_top,
                &Subject::new(SubjectKind::Person, "u").unwrap(),
                "gdpr-head",
            )
            .unwrap();
        assert!(rstore.namespace_history("lww", None).unwrap().is_empty());
    }
    let _ = wrap_r(rt0);
}

struct TransientRangeFaultTier {
    inner: MemoryTier,
    fail_range_min_offset: AtomicU64,
}

impl Tier for TransientRangeFaultTier {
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
        let min_off = self.fail_range_min_offset.load(Ordering::SeqCst);
        if min_off > 0
            && offset >= min_off
            && self
                .fail_range_min_offset
                .compare_exchange(min_off, 0, Ordering::SeqCst, Ordering::SeqCst)
                .is_ok()
        {
            return Err(StoreError::Unreachable {
                status: None,
                message: format!("transient range fault on {key} at {offset}"),
            });
        }
        self.inner.get_range(key, offset, length, grant)
    }

    fn head(&self, key: &str, grant: Option<&Grant>) -> Result<ObjectMeta> {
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
fn readonly_local_block_store_rejects_writes_and_myers_middle_snakes_converge() {
    let (_dir, store) = new_test_store("ro-local-and-myers", Vec::new());
    let mut ro_local = ReadOnlyLocalBlockStore::new(store.engine());
    assert_eq!(ro_local.put_block(b"x").unwrap_err().code(), "store_error");

    // Odd-delta completely disjoint slices (`edit_d >= n + m` in forward wave).
    assert_eq!(
        diff3_text_merge(b"a\nb\n", b"c\n", b"a\nb\n"),
        Some(b"c\n".to_vec())
    );

    // Odd-delta middle snake (`edit_d < n + m` in forward wave) with non-empty left and right recursion.
    let odd_base = b"x0\nM\nx1\nx2\n";
    let odd_ours = b"y0\nM\ny1\n";
    assert_eq!(
        diff3_text_merge(odd_base, odd_ours, odd_base),
        Some(odd_ours.to_vec())
    );

    // Boundary middle snakes where `x == 0 || y == 0` and `u == a.len() || v == b.len()`.
    assert_eq!(
        diff3_text_merge(b"X\nM\n", b"M\nY\n", b"X\nM\n"),
        Some(b"M\nY\n".to_vec())
    );
    assert_eq!(
        diff3_text_merge(b"M\nY\n", b"X\nM\n", b"M\nY\n"),
        Some(b"X\nM\n".to_vec())
    );

    // Forward-wave left subproblem exposing trailing matches (`tail_matches > 0`).
    let tail_base = b"S1\nS2\nS3\nS3\nM1\nM2\nM3\nEND_A\n";
    let tail_ours = b"Y\nS1\nS2\nS3\nM1\nM2\nM3\n";
    assert_eq!(
        diff3_text_merge(tail_base, tail_ours, tail_base),
        Some(tail_ours.to_vec())
    );

    // Backward-wave right subproblem exposing leading matches that exhaust the remaining subslice.
    let head_base = b"A0\nA1\nM1\nM2\nM3\nS1\n";
    let head_ours = b"M1\nM2\nM3\nS1\nS1\nY\n";
    assert_eq!(
        diff3_text_merge(head_base, head_ours, head_base),
        Some(head_ours.to_vec())
    );
}

#[test]
fn ref_engine_cas_tier_policies_erased_targets_and_monotone_window_cuts() {
    let mono_cfg = NamespaceConfig::new(
        MutationMode::Monotone,
        MergeMode::Lww,
        HistoryMode::Full,
        None,
        DurabilityMode::None,
        Profile::Portable,
        Vec::new(),
    )
    .unwrap();
    let (_dir, store) = new_test_store(
        "refs-cas-and-cuts",
        vec![Namespace::new("mono", mono_cfg).unwrap()],
    );

    // Unknown namespace on `acquire_head_lock`.
    assert_eq!(
        store
            .ref_engine()
            .acquire_head_lock("missing")
            .err()
            .unwrap()
            .code(),
        "unknown_namespace"
    );

    // Tier without CAS capability refuses `write_head` / `commit_refs` with `policy_denied`.
    let no_cas_tier = std::sync::Arc::new(FakeTier::new(TierCapabilities {
        cas: false,
        ..TierCapabilities::default()
    }));
    let mut no_cas_opts = StoreOptions::new();
    no_cas_opts.namespaces = vec![Namespace::new("heads", NamespaceConfig::default()).unwrap()];
    let no_cas_store = Store::create_in(no_cas_tier, Algorithm::Sha256, &no_cas_opts).unwrap();
    let mut ncb = no_cas_store.batch().unwrap();
    let ncd = ncb.put(b"payload").unwrap();
    ncb.set_ref("main", ncd, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    assert_eq!(
        ncb.commit_refs("heads", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "policy_denied"
    );

    // `Tier::cas` returning `Ok(false)` on concurrent head movement yields `ref_conflict`.
    let loose_only_policy = StoragePolicy::new(
        0,
        DEFAULT_PACK_TARGET,
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        NamespaceConfig::default(),
        None,
    )
    .unwrap();
    let fault_tier = std::sync::Arc::new(FakeTier::default());
    let mut mem_opts = StoreOptions::new();
    mem_opts.policy = loose_only_policy;
    mem_opts.namespaces = vec![Namespace::new("heads", NamespaceConfig::default()).unwrap()];
    let mem_store = Store::create_in(
        std::sync::Arc::clone(&fault_tier) as std::sync::Arc<dyn Tier>,
        Algorithm::Sha256,
        &mem_opts,
    )
    .unwrap();
    assert_eq!(
        mem_store
            .ref_engine()
            .write_head("heads", Some(&d32(0x99)), &d32(0x11))
            .unwrap_err()
            .code(),
        "ref_conflict"
    );

    // `record_window_cut` stops cleanly at a missing parent, and propagates transport errors
    // in both `record_window_cut` and `namespace_history`.
    let mut fb = mem_store.batch().unwrap();
    let f_empty_tree = fb
        .put(&Tree::new(Vec::new()).unwrap().encode().unwrap())
        .unwrap();
    let f_shallow_ver = Version::new(
        *f_empty_tree.as_bytes(),
        vec![d32(0xEE)],
        BTreeMap::new(),
        None,
        Vec::new(),
    )
    .unwrap();
    let f_shallow_d = fb.put_version(&f_shallow_ver).unwrap();
    fb.set_ref("main", f_shallow_d, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let head_ver_d = fb.commit_refs("heads", &RefCommitOptions::new()).unwrap();

    // Step 0 decodes `f_shallow_d` and steps to `d32(0xEE)`; step 1 hits `MissingObject` -> `Ok(())`.
    mem_store
        .ref_engine()
        .record_window_cut("heads", 2, f_shallow_d.as_bytes())
        .unwrap();

    let (alg_s, fan_s, rest_s) = head_ver_d.path_parts();
    let head_loose_key = format!("objects/{alg_s}/{fan_s}/{rest_s}");
    fault_tier.inject_fault(
        &head_loose_key,
        InjectedFault::Unreachable {
            message: "tier offline".to_owned(),
        },
    );
    assert_eq!(
        mem_store
            .namespace_history("heads", None)
            .unwrap_err()
            .code(),
        "source_unavailable"
    );
    assert_eq!(
        mem_store
            .ref_engine()
            .record_window_cut("heads", 2, head_ver_d.as_bytes())
            .unwrap_err()
            .code(),
        "source_unavailable"
    );
    fault_tier.clear_fault(&head_loose_key);

    // Erased object referenced by `commit_refs` fails closed with `object_erased`.
    let mut eb = store.batch().unwrap();
    let erased_blob = eb.put(b"erase-me").unwrap();
    let live_tree = eb
        .put(&Tree::new(Vec::new()).unwrap().encode().unwrap())
        .unwrap();
    let ver0 = eb
        .put_version(
            &Version::new(
                *live_tree.as_bytes(),
                Vec::new(),
                BTreeMap::new(),
                None,
                Vec::new(),
            )
            .unwrap(),
        )
        .unwrap();
    let ver1 = eb
        .put_version(
            &Version::new(
                *live_tree.as_bytes(),
                vec![*ver0.as_bytes()],
                BTreeMap::new(),
                None,
                Vec::new(),
            )
            .unwrap(),
        )
        .unwrap();
    eb.commit().unwrap();
    let _ = store
        .erase(
            erased_blob,
            &Subject::new(SubjectKind::Person, "u").unwrap(),
            "gdpr",
        )
        .unwrap();
    let mut bad_ref_batch = store.batch().unwrap();
    bad_ref_batch
        .set_ref("k", erased_blob, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    assert_eq!(
        bad_ref_batch
            .commit_refs("mono", &RefCommitOptions::new())
            .unwrap_err()
            .code(),
        "object_erased"
    );

    // Monotone `base_version` merge where a staged ref key is absent from `cur_tree`.
    let mut mb1 = store.batch().unwrap();
    mb1.set_ref("r1", ver0, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let base_ns_ver = mb1.commit_refs("mono", &RefCommitOptions::new()).unwrap();

    let mut mb2 = store.batch().unwrap();
    mb2.set_ref("r2", ver0, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let _ = mb2.commit_refs("mono", &RefCommitOptions::new()).unwrap();

    let mut mb3 = store.batch().unwrap();
    mb3.set_ref("r1", ver1, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    mb3.set_ref("r3_new", ver0, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut merge_opts = RefCommitOptions::new();
    merge_opts.base_version = Some(base_ns_ver);
    let _ = mb3.commit_refs("mono", &merge_opts).unwrap();
    assert_eq!(
        store
            .ref_entry("mono", "r1")
            .unwrap()
            .unwrap()
            .target()
            .unwrap(),
        ver1
    );
    assert_eq!(
        store
            .ref_entry("mono", "r3_new")
            .unwrap()
            .unwrap()
            .target()
            .unwrap(),
        ver0
    );
}

#[test]
fn dag_log_overlay_codec_bounds_and_streaming_fold() {
    // `encode_dag_log_rows` bounds refusals.
    let too_many_parents = DagRow {
        digest: d32(0x01),
        tree: d32(0xA1),
        parents: vec![0u32; usize::from(u16::MAX) + 1],
        generation: 1,
        flags: DAG_FLAG_BLOOM_ALL,
        bloom: Vec::new(),
    };
    assert_eq!(
        encode_dag_log_rows(&[too_many_parents]).unwrap_err().code(),
        "out_of_range"
    );

    let too_large_bloom = DagRow {
        digest: d32(0x01),
        tree: d32(0xA1),
        parents: vec![0],
        generation: 2,
        flags: 0,
        bloom: vec![0xAA; usize::from(u16::MAX) + 1],
    };
    assert_eq!(
        encode_dag_log_rows(std::slice::from_ref(&too_large_bloom))
            .unwrap_err()
            .code(),
        "out_of_range"
    );

    // `decode_dag_log` valid records and corruption/truncation tail stops.
    let l0_row2 = DagRow {
        digest: d32(0x22),
        tree: d32(0xB2),
        parents: vec![0],
        generation: 2,
        flags: 0,
        bloom: vec![0x55; 8],
    };
    let l0_row3 = DagRow {
        digest: d32(0x33),
        tree: d32(0xB3),
        parents: vec![1, 2],
        generation: 0,
        flags: DAG_FLAG_BLOOM_ALL | DAG_FLAG_SHALLOW_BOUNDARY,
        bloom: Vec::new(),
    };
    let raw_r2 = encode_dag_log_rows(std::slice::from_ref(&l0_row2)).unwrap();
    let raw_both = encode_dag_log_rows(&[l0_row2.clone(), l0_row3.clone()]).unwrap();

    let mut with_short_tail = raw_both.clone();
    with_short_tail.extend_from_slice(&[0u8; 10]);
    let decoded = decode_dag_log(&with_short_tail, 2);
    assert_eq!(decoded.len(), 2);
    assert_eq!(decoded.by_digest.get(&d32(0x22)), Some(&2));
    assert_eq!(decoded.by_digest.get(&d32(0x33)), Some(&3));

    // Truncated inside parent table (`parents_end + 2 > data.len()`).
    assert_eq!(decode_dag_log(&raw_r2[..73], 2).len(), 0);
    // Truncated inside bloom/CRC (`payload_end + 4 > data.len()`).
    assert_eq!(decode_dag_log(&raw_r2[..80], 2).len(), 0);
    // Bad CRC32C.
    let mut bad_crc = raw_r2.clone();
    *bad_crc.last_mut().unwrap() ^= 0xFF;
    assert_eq!(decode_dag_log(&bad_crc, 2).len(), 0);
    // Unsupported flags.
    let mut bad_flags_row = l0_row2.clone();
    bad_flags_row.flags = 0x0080;
    let raw_bad_flags = encode_dag_log_rows(&[bad_flags_row]).unwrap();
    assert_eq!(decode_dag_log(&raw_bad_flags, 2).len(), 0);
    // Parent ID violating topological order (`pid >= cur_row_id`).
    let mut bad_parent_row = l0_row2.clone();
    bad_parent_row.parents = vec![2];
    let raw_bad_parent = encode_dag_log_rows(&[bad_parent_row]).unwrap();
    assert_eq!(decode_dag_log(&raw_bad_parent, 2).len(), 0);
    // Duplicate digest in overlay stops at the duplicate.
    let mut dup_log = raw_r2.clone();
    dup_log.extend_from_slice(&raw_r2);
    assert_eq!(decode_dag_log(&dup_log, 2).len(), 1);

    // Build a 3-row base `DagFileReader` (`0x05`, `0x50`, `0xF5`) so `0xF5` outranks all L0 digests.
    let mut base_idx = DagIndex::new();
    let b0 = base_idx
        .append_row(d32(0x05), d32(0xA0), Vec::new(), false, None)
        .unwrap();
    let b1 = base_idx
        .append_row(d32(0x50), d32(0xA1), vec![b0], false, Some(vec![0x11; 8]))
        .unwrap();
    let b2 = base_idx
        .append_row(
            d32(0xF5),
            d32(0xA2),
            vec![b0, b1],
            false,
            Some(vec![0x22; 8]),
        )
        .unwrap();
    let base_bytes = base_idx.encode(Algorithm::Sha256).unwrap();
    let tmp = TempStoreDir::new("dag-fold");
    fs::create_dir_all(&tmp.path).unwrap();
    let base_path = tmp.path.join("base.dag");
    fs::write(&base_path, &base_bytes).unwrap();
    let base_reader = std::sync::Arc::new(DagFileReader::open(&base_path).unwrap());

    // `DagView` overlay reads, out-of-bounds refusals, and `scan_digests_for_rows` across base + overlay.
    let overlay_for_view = decode_dag_log(
        &encode_dag_log_rows(std::slice::from_ref(&l0_row2)).unwrap(),
        3,
    );
    let view = DagView {
        base: Some(std::sync::Arc::clone(&base_reader)),
        overlay: overlay_for_view,
    };
    let ov_row = view.read_row(3).unwrap();
    assert_eq!(ov_row.tree, d32(0xB2));
    assert_eq!(view.read_row_bloom(3, &ov_row).unwrap(), vec![0x55; 8]);
    assert_eq!(view.read_row(99).unwrap_err().code(), "out_of_range");
    assert_eq!(
        view.read_row_bloom(99, &ov_row).unwrap_err().code(),
        "out_of_range"
    );
    let scanned = view
        .scan_digests_for_rows(&std::collections::HashSet::from([0, 3, 99]))
        .unwrap();
    assert_eq!(scanned.len(), 2);
    assert_eq!(scanned.get(&0), Some(&d32(0x05)));
    assert_eq!(scanned.get(&3), Some(&d32(0x22)));

    // `fold_dag_streaming`: 1-parent, 2-parent, and 3-parent (octopus) delta rows, plus trailing base row `0xF5`.
    let delta_rows = vec![
        DagRow {
            digest: d32(0x20),
            tree: d32(0xC0),
            parents: vec![b0],
            generation: 2,
            flags: 0,
            bloom: vec![0x33; 8],
        },
        DagRow {
            digest: d32(0x30),
            tree: d32(0xC1),
            parents: vec![b0, b1],
            generation: 3,
            flags: 0,
            bloom: vec![0x44; 8],
        },
        DagRow {
            digest: d32(0x40),
            tree: d32(0xC2),
            parents: vec![b0, b1, b2, 3],
            generation: 4,
            flags: 0,
            bloom: vec![0x66; 8],
        },
    ];
    let folded_bytes = fold_dag_streaming(&base_reader, &delta_rows, Algorithm::Sha256).unwrap();
    let folded_decoded = DagIndex::decode(&folded_bytes, Algorithm::Sha256).unwrap();
    assert_eq!(folded_decoded.rows.len(), 6);
    assert_eq!(folded_decoded.row(5).unwrap().parents, vec![0, 1, 2, 3]);

    // Duplicate digest in `fold_dag_streaming` and oversized bloom refusal.
    let mut dup_delta = delta_rows[0].clone();
    dup_delta.digest = d32(0x05);
    assert_eq!(
        fold_dag_streaming(&base_reader, &[dup_delta], Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "duplicate_entry"
    );
    assert_eq!(
        fold_dag_streaming(&base_reader, &[too_large_bloom], Algorithm::Sha256)
            .unwrap_err()
            .code(),
        "out_of_range"
    );

    // End-to-end store reopen decoding an on-disk L0 `index/dag.log`.
    let (sdir, s1) = new_test_store("dag-log-reopen", Vec::new());
    let t0 = put_flat_dir(&s1, Vec::new());
    let v0 = put_version(&s1, t0, Vec::new(), "v0");
    let v1 = put_version(&s1, t0, vec![v0], "v1");
    assert!(s1.root().join("index").join("dag.log").exists());
    drop(s1);
    let s2 = Store::open(&sdir.path, &StoreOptions::new()).unwrap();
    assert!(is_ancestor(s2.engine(), &v0, &v1).unwrap());
}

#[test]
fn dag_pruned_cuts_healing_erased_ancestors_and_frontier_queries() {
    let resign_dag = |body: &[u8]| -> Vec<u8> {
        let mut out = body.to_vec();
        let tr = compute_digest_bytes(&out, Algorithm::Sha256).unwrap();
        out.extend_from_slice(&tr);
        out
    };

    // 1. `load_pruned_cuts_by_namespace` hidden/non-cbor skips and tier faults.
    let fake = std::sync::Arc::new(FakeTier::default());
    let mut fstore_opts = StoreOptions::new();
    fstore_opts.policy = StoragePolicy::new(
        0,
        DEFAULT_PACK_TARGET,
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        NamespaceConfig::default(),
        None,
    )
    .unwrap();
    let fstore = Store::create_in(
        std::sync::Arc::clone(&fake) as std::sync::Arc<dyn Tier>,
        Algorithm::Sha256,
        &fstore_opts,
    )
    .unwrap();
    fake.put("index/pruned/.hidden", b"ignored", false, None)
        .unwrap();
    fake.put("index/pruned/readme.txt", b"ignored", false, None)
        .unwrap();
    let cut_bytes = PrunedCut::new(d32(0x11), "heads", 1).unwrap().encode();
    let cut_key = pruned_cut_key(fstore.engine(), "heads", &d32(0x11)).unwrap();
    fake.put(&cut_key, &cut_bytes, false, None).unwrap();
    assert_eq!(
        load_pruned_cuts_for_namespace(fstore.engine(), "heads").unwrap(),
        BTreeSet::from([d32(0x11)])
    );

    fake.inject_fault(
        &cut_key,
        InjectedFault::Missing {
            message: "vanished".to_owned(),
        },
    );
    assert!(
        load_pruned_cuts_by_namespace(fstore.engine())
            .unwrap()
            .is_empty()
    );
    fake.inject_fault(
        &cut_key,
        InjectedFault::Unreachable {
            message: "io".to_owned(),
        },
    );
    assert_eq!(
        load_pruned_cuts_by_namespace(fstore.engine())
            .unwrap_err()
            .code(),
        "source_unavailable"
    );
    fake.clear_fault(&cut_key);
    let cut_prefix = cut_key.split_inclusive("--").next().unwrap();

    fake.inject_fault(
        cut_prefix,
        InjectedFault::Missing {
            message: "no dir".to_owned(),
        },
    );
    assert!(
        load_pruned_cuts_for_namespace(fstore.engine(), "heads")
            .unwrap()
            .is_empty()
    );
    fake.inject_fault(
        cut_prefix,
        InjectedFault::Unreachable {
            message: "list io".to_owned(),
        },
    );
    assert_eq!(
        load_pruned_cuts_for_namespace(fstore.engine(), "heads")
            .unwrap_err()
            .code(),
        "source_unavailable"
    );
    fake.clear_fault(cut_prefix);

    fake.put(&format!("{cut_prefix}zz.cbor"), &cut_bytes, false, None)
        .unwrap();
    assert!(load_pruned_cuts_for_namespace(fstore.engine(), "heads").is_err());
    fake.remove(&format!("{cut_prefix}zz.cbor"), None).unwrap();

    // Transport error during `index_versions_iterative`, `has_parent_edge_to_cut`, and `is_ancestor_with_cuts`.
    let mut fb = fstore.batch().unwrap();
    let ft = fb
        .put(&Tree::new(Vec::new()).unwrap().encode().unwrap())
        .unwrap();
    let fv_parent_obj = Version::new(
        *ft.as_bytes(),
        Vec::new(),
        BTreeMap::new(),
        None,
        Vec::new(),
    )
    .unwrap();
    // Store `fv_parent` with `KIND_HINT_BLOB` (`put`) so `rebuild_dag_from_local_store_locked` leaves it unindexed!
    let fv_parent_d = fb.put(&fv_parent_obj.encode().unwrap()).unwrap();
    let fv_child_obj = Version::new(
        *ft.as_bytes(),
        vec![*fv_parent_d.as_bytes()],
        BTreeMap::new(),
        None,
        Vec::new(),
    )
    .unwrap();
    let fv_child_d = fb.put(&fv_child_obj.encode().unwrap()).unwrap();
    fb.commit().unwrap();

    let (alg_p, fan_p, rest_p) = fv_parent_d.path_parts();
    let parent_loose_key = format!("objects/{alg_p}/{fan_p}/{rest_p}");
    fake.inject_fault(
        &parent_loose_key,
        InjectedFault::Unreachable {
            message: "parent offline".to_owned(),
        },
    );
    {
        let lk = fstore.engine().acquire_seal_lock().unwrap();
        assert_eq!(
            update_dag_locked(
                fstore.engine(),
                &[(*fv_child_d.as_bytes(), fv_child_obj.clone())],
            )
            .unwrap_err()
            .code(),
            "source_unavailable"
        );
        lk.release();
    }
    assert_eq!(
        is_ancestor(fstore.engine(), &d32(0xFA), fv_child_d.as_bytes())
            .unwrap_err()
            .code(),
        "source_unavailable"
    );
    assert_eq!(
        is_ancestor(
            fstore.engine(),
            fv_parent_d.as_bytes(),
            fv_child_d.as_bytes(),
        )
        .unwrap_err()
        .code(),
        "source_unavailable"
    );
    fake.clear_fault(&parent_loose_key);

    // 2. Empty-store rebuild + `run_with_dag_healing` when rebuild yields 0 versions.
    let (_edir, empty_store) = new_test_store("dag-empty-heal", Vec::new());
    {
        let lk = empty_store.engine().acquire_seal_lock().unwrap();
        let rebuilt = rebuild_dag_from_local_store_locked(empty_store.engine(), &[]).unwrap();
        assert_eq!(rebuilt.total_count(), 0);
        lk.release();
    }
    let mut one_dag = DagIndex::new();
    let _ = one_dag
        .append_row(d32(0x55), d32(0xA0), Vec::new(), false, None)
        .unwrap();
    let one_valid = one_dag.encode(Algorithm::Sha256).unwrap();
    let (_, one_rows_off, _, _, _) = dag_section_offsets(1, 0, 0).unwrap();
    let mut one_bad_flags = one_valid[..one_valid.len() - 32].to_vec();
    one_bad_flags[one_rows_off + 50..one_rows_off + 52].copy_from_slice(&0x0080u16.to_be_bytes());
    let empty_dag_path = empty_store.root().join("index").join("dag");
    fs::create_dir_all(empty_dag_path.parent().unwrap()).unwrap();
    fs::write(&empty_dag_path, resign_dag(&one_bad_flags)).unwrap();
    assert!(
        compute_dag_frontier_delta(empty_store.engine(), &[d32(0x55)], &[])
            .unwrap()
            .is_none()
    );

    // 3. `TransientRangeFaultTier` for `prune_dag_locked` scan error recovery and `run_with_dag_healing` non-format error propagation.
    let tr_tier = std::sync::Arc::new(TransientRangeFaultTier {
        inner: MemoryTier::new(),
        fail_range_min_offset: AtomicU64::new(0),
    });
    let mut tr_opts = StoreOptions::new();
    tr_opts.policy = StoragePolicy::new(
        0,
        DEFAULT_PACK_TARGET,
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        NamespaceConfig::default(),
        None,
    )
    .unwrap();
    tr_opts.namespaces = vec![Namespace::new("heads", NamespaceConfig::default()).unwrap()];
    let tr_store = Store::create_in(
        std::sync::Arc::clone(&tr_tier) as std::sync::Arc<dyn Tier>,
        Algorithm::Sha256,
        &tr_opts,
    )
    .unwrap();
    let mut tr_b = tr_store.batch().unwrap();
    let tr_t = tr_b
        .put(&Tree::new(Vec::new()).unwrap().encode().unwrap())
        .unwrap();
    let tr_v0 = tr_b
        .put_version(
            &Version::new(
                *tr_t.as_bytes(),
                Vec::new(),
                BTreeMap::new(),
                None,
                Vec::new(),
            )
            .unwrap(),
        )
        .unwrap();
    tr_b.set_ref("main", tr_v0, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let _ = tr_b.commit_refs("heads", &RefCommitOptions::new()).unwrap();
    let _ = tr_store.engine().open_dag_view().unwrap();

    // Transient range fault during `prune_dag_locked`'s `scan_digests_for_rows` rebuilds and retries cleanly.
    tr_tier.fail_range_min_offset.store(1, Ordering::SeqCst);
    {
        let lk = tr_store.engine().acquire_seal_lock().unwrap();
        prune_dag_locked(tr_store.engine(), |_| true).unwrap();
        lk.release();
    }

    // Non-format (`Unreachable`) range fault on Section 4 (`rows_off`) inside `run_with_dag_healing` propagates directly.
    let _ = tr_store.engine().open_dag_view().unwrap();
    let (_, tr_rows_off, _, _, _) = dag_section_offsets(1, 0, 0).unwrap();
    tr_tier
        .fail_range_min_offset
        .store(tr_rows_off as u64, Ordering::SeqCst);
    assert_eq!(
        compute_dag_frontier_delta(tr_store.engine(), &[*tr_v0.as_bytes()], &[])
            .err()
            .unwrap()
            .code(),
        "source_unavailable"
    );

    // 4. Diamond stack deduplication, cycle healing, erased ancestors, `prune_dag_locked` corruption healing & full clear,
    // `ensure_roots_indexed` / `run_with_dag_healing` corruption recovery, and `is_ancestor` / `merge_base` / frontier queries.
    let (_hdir, hstore) = new_test_store("dag-heal-and-cuts", Vec::new());
    let empty_t = put_flat_dir(&hstore, Vec::new());
    let mut hb = hstore.batch().unwrap();
    let raw_blob = *hb.put(b"not-a-version").unwrap().as_bytes();
    let b_f1 = *hb.put(b"f1").unwrap().as_bytes();
    hb.commit().unwrap();
    let t_f1 = put_flat_dir(&hstore, vec![TreeEntry::blob("f1", 2, b_f1).unwrap()]);

    let hv0 = put_version(&hstore, empty_t, Vec::new(), "hv0");
    let hv1 = put_version(&hstore, t_f1, vec![hv0], "hv1");
    let hv2 = put_version(&hstore, t_f1, vec![hv0, hv1], "hv2-diamond");
    let hv2_rev = put_version(&hstore, t_f1, vec![hv1, hv0], "hv2-diamond-rev");
    let hv_branch = put_version(&hstore, empty_t, vec![hv0], "hv-branch");
    let hv_shallow = put_version(&hstore, t_f1, vec![d32(0xFE)], "hv-shallow");
    let hv_shallow_child = put_version(&hstore, empty_t, vec![hv_shallow], "hv-shallow-child");
    let hv_blob_parent = put_version(&hstore, empty_t, vec![raw_blob], "hv-blob-parent");

    let hv_erased_ver = Version::new(
        empty_t,
        Vec::new(),
        BTreeMap::new(),
        None,
        vec![("e".to_owned(), Value::Int(1))],
    )
    .unwrap();
    let mut heb = hstore.batch().unwrap();
    let hv_erased_d = heb.put_version(&hv_erased_ver).unwrap();
    heb.commit().unwrap();
    let hv_erased = *hv_erased_d.as_bytes();
    let _ = hstore
        .erase(
            hv_erased_d,
            &Subject::new(SubjectKind::Person, "u").unwrap(),
            "gdpr",
        )
        .unwrap();
    let hv_child_of_erased_ver = Version::new(
        t_f1,
        vec![hv_erased],
        BTreeMap::new(),
        None,
        vec![("ce".to_owned(), Value::Int(2))],
    )
    .unwrap();
    let mut hceb = hstore.batch().unwrap();
    let hv_child_of_erased = *hceb
        .put_version(&hv_child_of_erased_ver)
        .unwrap()
        .as_bytes();
    hceb.commit().unwrap();

    // Full clear via `prune_dag_locked` (`new_dag.rows.is_empty()`), then re-index diamond from `[hv2]` alone (hitting `1430`)
    // and `[hv_child_of_erased]` (hitting `1441` on erased parent!).
    {
        let lk = hstore.engine().acquire_seal_lock().unwrap();
        prune_dag_locked(hstore.engine(), |_| false).unwrap();
        lk.release();
    }
    assert!(!hstore.root().join("index").join("dag").exists());
    assert!(!first_parent_may_touch(hstore.engine(), &hv2_rev, "f1").unwrap());
    assert!(is_ancestor(hstore.engine(), &hv0, &hv2_rev).unwrap());
    assert!(is_ancestor(hstore.engine(), &hv0, &hv2).unwrap());
    assert!(first_parent_may_touch(hstore.engine(), &hv_child_of_erased, "f1").unwrap());

    // `update_dag_locked` with only erased versions (`roots.is_empty()`), self-loop cycle healing, and corrupt `index/dag` healing.
    let dag_file = hstore.root().join("index").join("dag");
    {
        let lk = hstore.engine().acquire_seal_lock().unwrap();
        update_dag_locked(hstore.engine(), &[(hv_erased, hv_erased_ver.clone())]).unwrap();
        let cycle_ver =
            Version::new(empty_t, vec![d32(0x77)], BTreeMap::new(), None, Vec::new()).unwrap();
        assert_eq!(
            update_dag_locked(hstore.engine(), &[(d32(0x77), cycle_ver)])
                .unwrap_err()
                .code(),
            "invalid_format"
        );
        lk.release();
    }
    fs::write(&dag_file, b"corrupt-dag-header").unwrap();
    {
        let lk = hstore.engine().acquire_seal_lock().unwrap();
        update_dag_locked(
            hstore.engine(),
            &[
                (hv_erased, hv_erased_ver.clone()),
                (hv_child_of_erased, hv_child_of_erased_ver.clone()),
            ],
        )
        .unwrap();
        lk.release();
    }

    // `prune_dag_locked` healing on corrupt header (`1677-1678`), duplicate `row_id` in Section 3 (`1698-1699`),
    // and corrupt row flags in Section 4 (`1702-1703`).
    fs::write(&dag_file, b"corrupt-dag-header").unwrap();
    {
        let lk = hstore.engine().acquire_seal_lock().unwrap();
        prune_dag_locked(hstore.engine(), |_| true).unwrap();
        lk.release();
    }

    let mut two_dag = DagIndex::new();
    let _ = two_dag
        .append_row(hv0, empty_t, Vec::new(), false, None)
        .unwrap();
    let _ = two_dag
        .append_row(hv1, t_f1, Vec::new(), false, None)
        .unwrap();
    let two_valid = two_dag.encode(Algorithm::Sha256).unwrap();
    let (two_lookup_off, two_rows_off, _, _, _) = dag_section_offsets(2, 0, 0).unwrap();

    // Duplicate `row_id = 0` on both entries so `old_id = 1` is absent from `digest_by_id`.
    let mut dup_rid_body = two_valid[..two_valid.len() - 32].to_vec();
    dup_rid_body[two_lookup_off + 32..two_lookup_off + 36].copy_from_slice(&0u32.to_be_bytes());
    dup_rid_body[two_lookup_off + 36 + 32..two_lookup_off + 36 + 36]
        .copy_from_slice(&0u32.to_be_bytes());
    fs::write(&dag_file, resign_dag(&dup_rid_body)).unwrap();
    {
        let lk = hstore.engine().acquire_seal_lock().unwrap();
        prune_dag_locked(hstore.engine(), |_| true).unwrap();
        lk.release();
    }

    // Corrupt row flags in Section 4: first healed by `prune_dag_locked`, then healed by `run_with_dag_healing` (`1837`).
    let mut bad_row_body = two_valid[..two_valid.len() - 32].to_vec();
    bad_row_body[two_rows_off + 50..two_rows_off + 52].copy_from_slice(&0x0080u16.to_be_bytes());
    let signed_bad_row = resign_dag(&bad_row_body);
    fs::write(&dag_file, &signed_bad_row).unwrap();
    {
        let lk = hstore.engine().acquire_seal_lock().unwrap();
        prune_dag_locked(hstore.engine(), |_| true).unwrap();
        lk.release();
    }
    fs::write(&dag_file, &signed_bad_row).unwrap();
    assert!(first_parent_may_touch(hstore.engine(), &hv0, "f1").unwrap());

    // `ensure_roots_indexed` corrupt header with an unindexed missing root (`1790`).
    fs::write(&dag_file, b"corrupt-dag-header").unwrap();
    let _ = ensure_roots_indexed(hstore.engine(), &[hv0, d32(0xFE)]).unwrap();

    // Version stored with `KIND_HINT_BLOB` + corrupt `lookup_row_id` in Section 3 exercises
    // `ensure_roots_indexed` `corrupt = true` (`1767-1768, 1776-1778`) and post-heal `None` lookups
    // in `first_parent_may_touch` (`1868`), `is_ancestor` (`1968, 1971`), and `merge_base` (`2118, 2121`).
    let blob_hint_ver = Version::new(
        empty_t,
        Vec::new(),
        BTreeMap::new(),
        None,
        vec![("bh".to_owned(), Value::Int(9))],
    )
    .unwrap();
    let mut bhb = hstore.batch().unwrap();
    let hv_blob_hint = *bhb
        .put(&blob_hint_ver.encode().unwrap())
        .unwrap()
        .as_bytes();
    bhb.commit().unwrap();

    let write_corrupt_lookup = |target: [u8; DIGEST_SIZE]| {
        let mut d = DagIndex::new();
        let _ = d
            .append_row(target, empty_t, Vec::new(), false, None)
            .unwrap();
        let enc = d.encode(Algorithm::Sha256).unwrap();
        let (loff, _, _, _, _) = dag_section_offsets(1, 0, 0).unwrap();
        let mut body = enc[..enc.len() - 32].to_vec();
        body[loff + 32..loff + 36].copy_from_slice(&99u32.to_be_bytes());
        fs::write(&dag_file, resign_dag(&body)).unwrap();
    };

    write_corrupt_lookup(hv_blob_hint);
    assert!(first_parent_may_touch(hstore.engine(), &hv_blob_hint, "f1").unwrap());

    write_corrupt_lookup(hv_blob_hint);
    assert!(!is_ancestor(hstore.engine(), &hv_blob_hint, &hv0).unwrap());

    write_corrupt_lookup(hv0);
    assert!(!is_ancestor(hstore.engine(), &hv0, &hv_blob_hint).unwrap());

    write_corrupt_lookup(hv_blob_hint);
    assert!(
        merge_base(hstore.engine(), &hv_blob_hint, &hv0)
            .unwrap()
            .is_empty()
    );

    write_corrupt_lookup(hv0);
    assert!(
        merge_base(hstore.engine(), &hv0, &hv_blob_hint)
            .unwrap()
            .is_empty()
    );

    // `has_parent_edge_to_cut`, `check_local_version`, non-version ancestor, live cut IDs in `index/dag`,
    // and unknown/duplicate-tree `have_roots` in `compute_dag_frontier_delta`.
    assert!(!is_ancestor(hstore.engine(), &d32(0xFA), &hv2).unwrap());
    assert!(!is_ancestor(hstore.engine(), &d32(0xFA), &hv_shallow_child).unwrap());
    assert!(is_ancestor(hstore.engine(), &d32(0xFE), &hv_shallow_child).unwrap());
    assert!(!is_ancestor(hstore.engine(), &d32(0xFA), &hv_blob_parent).unwrap());
    assert!(!is_ancestor(hstore.engine(), &hv0, &d32(0xFA)).unwrap());
    assert!(!is_ancestor(hstore.engine(), &raw_blob, &hv0).unwrap());

    assert!(
        !is_ancestor_with_cuts(
            hstore.engine(),
            &hv0,
            &hv1,
            &BTreeSet::from([hv_branch, d32(0xCC)]),
        )
        .is_err()
    );
    assert!(
        merge_base_with_cuts(
            hstore.engine(),
            &hv1,
            &hv_branch,
            &BTreeSet::from([hv0, d32(0xCC)]),
        )
        .unwrap()
        .is_empty()
    );

    let hv_disjoint = put_version(&hstore, t_f1, Vec::new(), "hv-disjoint");
    let delta = compute_dag_frontier_delta(
        hstore.engine(),
        &[hv_disjoint],
        &[hv0, hv_branch, d32(0xAB)],
    )
    .unwrap()
    .unwrap();
    assert_eq!(delta.wanted_commits.len(), 1);
    assert_eq!(delta.wanted_commits[0].2, vec![empty_t]);
}
