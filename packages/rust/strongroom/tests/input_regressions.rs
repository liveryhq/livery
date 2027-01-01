//! Regression tests for bytes that come from another machine: packs, trees, maps, recipes,
//! compressed frames, and the work that reading them may cause.
//!
//! Inputs are written by hand where the crate's own writers refuse to produce them. Tests
//! that need a limited stack run on a thread with a stated stack size.

use std::collections::BTreeMap;
use std::sync::Arc;

use livery_strongroom::internals::{
    MAGIC_PACK, PACK_HEADER_SIZE, compute_digest_bytes, decompress_zstd_dict, diff3_text_merge,
    pad_len_8,
};
use livery_strongroom::{
    Algorithm, Annotation, AnnotationRule, DiffOptions, Digest, DurabilityMode, EntryKind,
    ExportOptions, Grant, MapMutation, MemoryTier, MergeOptions, NamespaceConfig, StoragePolicy,
    Store, StoreError, StoreOptions, Tier, Tree, TreeEntry, Version,
};

type Raw = [u8; 32];

/// A stack that one frame for each level of [`DEEP`] nested objects overflows.
const SMALL_STACK: usize = 512 * 1024;

/// A nesting depth that no honest input reaches.
const DEEP: usize = 20_000;

fn sha(data: &[u8]) -> Raw {
    compute_digest_bytes(data, Algorithm::Sha256).unwrap()
}

fn digest(raw: Raw) -> Digest {
    Digest::from_bytes(Algorithm::Sha256, &raw).unwrap()
}

fn code<T>(result: Result<T, StoreError>) -> String {
    match result {
        Ok(_) => "ok".to_owned(),
        Err(err) => err.code().to_owned(),
    }
}

fn on_stack(size: usize, test: impl FnOnce() + Send + 'static) {
    std::thread::Builder::new()
        .stack_size(size)
        .spawn(test)
        .unwrap()
        .join()
        .unwrap();
}

fn on_small_stack(test: impl FnOnce() + Send + 'static) {
    on_stack(SMALL_STACK, test);
}

/// Run `test` on a stack that a view at the depth limit fits in and [`DEEP`] levels do not.
/// An unoptimised build needs about 20 KB for each level of `collect`.
#[cfg(feature = "fs")]
fn on_view_stack(test: impl FnOnce() + Send + 'static) {
    let size = if cfg!(debug_assertions) { 8 } else { 1 };
    on_stack(size << 20, test);
}

fn store_with(configure: impl FnOnce(&mut StoreOptions)) -> Store {
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    configure(&mut opts);
    let tier: Arc<dyn Tier> = Arc::new(MemoryTier::new());
    Store::create_in(tier, Algorithm::Sha256, &opts).unwrap()
}

fn store() -> Store {
    store_with(|_| {})
}

/// One pack entry as it stands on the wire.
struct WireEntry {
    kind_hint: u8,
    encoding: u8,
    plain_len: u64,
    payload: Vec<u8>,
    reference: Option<Raw>,
}

fn stored(kind_hint: u8, data: &[u8]) -> WireEntry {
    WireEntry {
        kind_hint,
        encoding: 0,
        plain_len: data.len() as u64,
        payload: data.to_vec(),
        reference: None,
    }
}

fn structured(data: &[u8]) -> WireEntry {
    stored(1, data)
}

fn pack(entries: &[WireEntry]) -> Vec<u8> {
    let mut out = MAGIC_PACK.to_vec();
    out.extend_from_slice(&[0; 4]);
    out.extend_from_slice(&u32::try_from(entries.len()).unwrap().to_be_bytes());
    for entry in entries {
        let has_ref = u8::from(entry.reference.is_some());
        out.extend_from_slice(&[entry.kind_hint, entry.encoding, 0, has_ref]);
        out.extend_from_slice(&entry.plain_len.to_be_bytes());
        out.extend_from_slice(&(entry.payload.len() as u64).to_be_bytes());
        if let Some(reference) = entry.reference {
            out.extend_from_slice(&reference);
        }
        out.extend_from_slice(&entry.payload);
        let pad = pad_len_8(out.len() - PACK_HEADER_SIZE);
        out.extend_from_slice(&[0; 8][..pad]);
    }
    let trailer = sha(&out);
    out.extend_from_slice(&trailer);
    out
}

fn import(store: &Store, objects: &[Vec<u8>]) {
    let entries: Vec<WireEntry> = objects.iter().map(|o| structured(o)).collect();
    store.import_pack(&pack(&entries)).unwrap();
}

fn tree(entries: Vec<TreeEntry>) -> Vec<u8> {
    Tree::new(entries).unwrap().encode().unwrap()
}

fn subdir(name: &str, child: &[u8]) -> TreeEntry {
    TreeEntry::sized(EntryKind::Tree, name, 0, sha(child)).unwrap()
}

fn version(tree: &[u8], parents: Vec<Raw>) -> Vec<u8> {
    Version::new(sha(tree), parents, BTreeMap::new(), None, Vec::new())
        .unwrap()
        .encode()
        .unwrap()
}

/// `levels` trees around `bottom`, each naming the one below it once for each of `names`.
/// The last one is the root.
fn nest(bottom: Vec<u8>, names: &[&str], levels: usize) -> Vec<Vec<u8>> {
    let mut out = vec![bottom];
    for _ in 0..levels {
        let below = out.last().unwrap();
        out.push(tree(names.iter().map(|n| subdir(n, below)).collect()));
    }
    out
}

fn cbor_head(out: &mut Vec<u8>, major: u8, value: u64) {
    let major = major << 5;
    let bytes = value.to_be_bytes();
    match value {
        0..24 => out.push(major | bytes[7]),
        24..0x100 => out.extend_from_slice(&[major | 24, bytes[7]]),
        0x100..0x1_0000 => {
            out.push(major | 25);
            out.extend_from_slice(&bytes[6..]);
        }
        0x1_0000..0x1_0000_0000 => {
            out.push(major | 26);
            out.extend_from_slice(&bytes[4..]);
        }
        _ => {
            out.push(major | 27);
            out.extend_from_slice(&bytes);
        }
    }
}

fn cbor_bytes(out: &mut Vec<u8>, data: &[u8]) {
    cbor_head(out, 2, data.len() as u64);
    out.extend_from_slice(data);
}

/// A child row of an internal map node: last key, child bytes, entry count, byte total.
type ChildRow<'a> = (&'a [u8], &'a [u8], u64, u64);

fn internal(kind: u64, level: u64, children: &[ChildRow<'_>]) -> Vec<u8> {
    let mut out = b"\x84\x44SRP1".to_vec();
    cbor_head(&mut out, 0, kind);
    cbor_head(&mut out, 0, level);
    cbor_head(&mut out, 4, children.len() as u64);
    for (key, child, count, bytes) in children {
        cbor_head(&mut out, 4, 4);
        cbor_bytes(&mut out, key);
        cbor_bytes(&mut out, &sha(child));
        cbor_head(&mut out, 0, *count);
        cbor_head(&mut out, 0, *bytes);
    }
    out
}

/// A map leaf whose values are small integers.
fn leaf(kind: u64, entries: &[(&[u8], u64)]) -> Vec<u8> {
    let mut out = b"\x84\x44SRP1".to_vec();
    cbor_head(&mut out, 0, kind);
    cbor_head(&mut out, 0, 0);
    cbor_head(&mut out, 4, entries.len() as u64);
    for (key, value) in entries {
        cbor_head(&mut out, 4, 2);
        cbor_bytes(&mut out, key);
        cbor_head(&mut out, 0, *value);
    }
    out
}

// ---------------------------------------------------------------------------------------
// Trees that name one subtree many times
// ---------------------------------------------------------------------------------------

/// 2^60 paths lead to the file at the bottom of these trees.
const SHARED_LEVELS: usize = 60;

#[test]
fn import_of_a_version_over_a_widely_shared_subtree_stops_at_the_path_filter_limit() {
    let store = store();
    let empty = tree(Vec::new());
    let trees = nest(
        tree(vec![TreeEntry::blob("f", 1, sha(b"x")).unwrap()]),
        &["a", "b"],
        SHARED_LEVELS,
    );
    let first = version(&empty, Vec::new());
    let second = version(trees.last().unwrap(), vec![sha(&first)]);
    let mut objects = trees;
    objects.extend([empty, first, second.clone()]);
    import(&store, &objects);

    // A version with too many changed paths for a filter answers "maybe" for every path.
    for path in ["a", "a/b/a", "nowhere"] {
        assert!(
            store
                .first_parent_may_touch(digest(sha(&second)), path)
                .unwrap()
        );
    }
}

#[test]
fn diff_merge_and_annotation_check_visit_a_shared_silent_subtree_once() {
    let store = store();
    let empty = tree(Vec::new());
    let shared = nest(empty.clone(), &["a", "b"], SHARED_LEVELS);
    let root = digest(sha(shared.last().unwrap()));
    import(&store, &shared);

    assert_eq!(
        store
            .diff_trees(None, Some(root), &DiffOptions::default())
            .unwrap(),
        []
    );

    let ann = Annotation::new(*root.as_bytes(), Vec::new()).unwrap();
    store
        .check_required_annotations(root, &ann, &["owner".to_owned()])
        .unwrap();

    // Each side wraps its own shared tree, so no directory is equal on both sides.
    let mine = nest(
        tree(vec![subdir("mine", &empty)]),
        &["a", "b"],
        SHARED_LEVELS,
    );
    let other = nest(
        tree(vec![subdir("other", &empty)]),
        &["a", "b"],
        SHARED_LEVELS,
    );
    import(&store, &mine);
    import(&store, &other);
    let mut batch = store.batch().unwrap();
    let merged = batch
        .merge_trees(
            Some(root),
            digest(sha(mine.last().unwrap())),
            digest(sha(other.last().unwrap())),
            &MergeOptions::new().with_text_merge(true),
        )
        .unwrap();
    assert_eq!(merged.conflicts, Vec::<String>::new());
    let both = nest(
        tree(vec![subdir("mine", &empty), subdir("other", &empty)]),
        &["a", "b"],
        SHARED_LEVELS,
    );
    assert_eq!(merged.tree, digest(sha(both.last().unwrap())));
}

#[test]
fn annotation_check_still_finds_the_one_uncovered_file_in_shared_directories() {
    let store = store();
    let bottom = tree(vec![TreeEntry::blob("f", 1, sha(b"x")).unwrap()]);
    let trees = nest(bottom, &["a", "b"], 2);
    import(&store, &trees);
    let root = digest(sha(trees.last().unwrap()));
    let required = ["owner".to_owned()];
    let annotate = |prefixes: &[&str]| {
        let rules = prefixes
            .iter()
            .map(|p| {
                let claims = BTreeMap::from([(
                    "owner".to_owned(),
                    livery_cbor::Value::Text("me".to_owned()),
                )]);
                AnnotationRule::new(*p, claims).unwrap()
            })
            .collect();
        Annotation::new(*root.as_bytes(), rules).unwrap()
    };

    for covered in [&[""][..], &["a", "b"], &["a", "b/a", "b/b/f"]] {
        store
            .check_required_annotations(root, &annotate(covered), &required)
            .unwrap();
    }
    let err = store
        .check_required_annotations(root, &annotate(&["a", "b/a"]), &required)
        .unwrap_err();
    assert_eq!(err.code(), "missing_annotation");
    assert!(err.to_string().contains("\"b/b/f\""), "{err}");
}

// ---------------------------------------------------------------------------------------
// Deep nesting on a small stack
// ---------------------------------------------------------------------------------------

#[test]
fn deeply_nested_trees_are_refused_on_a_small_stack() {
    on_small_stack(|| {
        let store = store();
        let empty = tree(Vec::new());
        let file = |data: &[u8]| tree(vec![TreeEntry::blob("f", 1, sha(data)).unwrap()]);
        let deep = nest(file(b"x"), &["a"], DEEP);
        let other = nest(file(b"y"), &["a"], DEEP);
        let first = version(&empty, Vec::new());
        let second = version(deep.last().unwrap(), vec![sha(&first)]);
        let root = digest(sha(deep.last().unwrap()));
        let other_root = digest(sha(other.last().unwrap()));
        let mut objects = deep;
        objects.extend(other);
        objects.extend([empty.clone(), first.clone(), second.clone()]);
        import(&store, &objects);

        assert_eq!(
            code(store.diff_trees(None, Some(root), &DiffOptions::default())),
            "max_depth"
        );
        assert_eq!(
            code(store.diff_trees(Some(other_root), Some(root), &DiffOptions::default())),
            "max_depth"
        );
        let ann = Annotation::new(*root.as_bytes(), Vec::new()).unwrap();
        assert_eq!(
            code(store.check_required_annotations(root, &ann, &["owner".to_owned()])),
            "max_depth"
        );
        let base = digest(sha(&empty));
        let mut batch = store.batch().unwrap();
        for (ours, theirs) in [(root, root), (root, other_root), (base, root)] {
            assert_eq!(
                code(batch.merge_trees(Some(base), ours, theirs, &MergeOptions::new())),
                "max_depth"
            );
        }
        drop(batch);
    });
}

#[test]
fn a_diff_ends_when_it_has_more_entries_than_allowed() {
    let store = store();
    let file = tree(vec![TreeEntry::blob("f", 1, sha(b"x")).unwrap()]);
    let small = nest(file.clone(), &["a", "b"], 3);
    let bomb = nest(file, &["a", "b"], SHARED_LEVELS);
    import(&store, &small);
    import(&store, &bomb);
    let small = digest(sha(small.last().unwrap()));
    let bomb = digest(sha(bomb.last().unwrap()));
    let limit = |max_entries: usize, paths: &[&str]| {
        let mut options = DiffOptions::default();
        options.max_entries = Some(max_entries);
        if !paths.is_empty() {
            options.paths = Some(paths.iter().map(|p| (*p).to_owned()).collect());
        }
        options
    };

    for (old, new) in [(None, Some(bomb)), (Some(bomb), None)] {
        let found = store.diff_trees(old, new, &limit(100, &[]));
        assert_eq!(code(found), "too_many_entries");
    }
    for (max_entries, paths, want) in [
        (0, &[][..], "too_many_entries"),
        (7, &[], "too_many_entries"),
        (8, &[], "ok"),
        // Only what is reported counts.
        (1, &["a/b"], "too_many_entries"),
        (2, &["a/b"], "ok"),
    ] {
        let found = store.diff_trees(None, Some(small), &limit(max_entries, paths));
        assert_eq!(code(found), want, "{max_entries} {paths:?}");
    }
    let same = store.diff_trees(Some(bomb), Some(bomb), &limit(0, &[]));
    assert_eq!(same.unwrap(), []);
}

#[test]
fn a_tree_at_the_depth_limit_still_diffs_and_merges() {
    on_small_stack(|| {
        let store = store();
        let empty = tree(Vec::new());
        let file = |data: &[u8]| tree(vec![TreeEntry::blob("f", 1, sha(data)).unwrap()]);
        let base = nest(file(b"x"), &["a"], 1024);
        let ours = nest(file(b"y"), &["a"], 1024);
        let roots: Vec<Digest> = [&base, &ours]
            .iter()
            .map(|t| digest(sha(t.last().unwrap())))
            .collect();
        import(&store, &base);
        import(&store, &ours);
        import(&store, &[empty]);
        let changes = store
            .diff_trees(Some(roots[0]), Some(roots[1]), &DiffOptions::default())
            .unwrap();
        assert_eq!(changes.len(), 1);
        assert_eq!(changes[0].path, format!("{}f", "a/".repeat(1024)));
        let mut batch = store.batch().unwrap();
        let merged = batch
            .merge_trees(Some(roots[0]), roots[1], roots[0], &MergeOptions::new())
            .unwrap();
        assert_eq!(merged.tree, roots[1]);
    });
}

// ---------------------------------------------------------------------------------------
// Path filter and empty directories
// ---------------------------------------------------------------------------------------

#[test]
fn path_filter_answers_maybe_for_an_added_or_removed_empty_directory() {
    let store = store();
    let empty = tree(Vec::new());
    let keep = TreeEntry::blob("keep", 1, sha(b"x")).unwrap();
    let without = tree(vec![keep.clone()]);
    let parent = tree(vec![subdir("nested", &empty)]);
    let with = tree(vec![subdir("gone", &parent), keep]);
    let first = version(&without, Vec::new());
    let added = version(&with, vec![sha(&first)]);
    let removed = version(&without, vec![sha(&added)]);
    import(
        &store,
        &[
            empty,
            without,
            parent,
            with,
            first,
            added.clone(),
            removed.clone(),
        ],
    );
    for v in [added, removed] {
        let v = digest(sha(&v));
        for path in ["gone", "gone/nested"] {
            assert!(store.first_parent_may_touch(v, path).unwrap(), "{path}");
        }
        assert!(!store.first_parent_may_touch(v, "keep").unwrap());
    }
}

// ---------------------------------------------------------------------------------------
// Map nodes that do not match what their parent states
// ---------------------------------------------------------------------------------------

/// Run every map operation that descends from `root` and return the distinct error codes.
fn map_codes(store: &Store, root: &[u8], other: Digest) -> Vec<String> {
    let map = store.map(digest(sha(root))).unwrap();
    let other_map = store.map(other).unwrap();
    let edit = [MapMutation::remove(b"a")];
    let mut batch = store.batch().unwrap();
    let mut codes = vec![
        code(map.get(b"a")),
        code(map.range(None, None)),
        code(map.rank(0)),
        code(map.diff(&other_map)),
        code(map.edit(&mut batch, &edit)),
    ];
    codes.sort();
    codes.dedup();
    codes
}

#[test]
fn map_operations_refuse_a_child_that_its_parent_describes_wrongly() {
    let store = store();
    let good = leaf(0, &[(b"a", 1), (b"b", 2)]);
    let other = leaf(0, &[(b"x", 1)]);
    import(&store, &[good.clone(), other.clone()]);
    let other = digest(sha(&other));

    let honest = internal(0, 1, &[(b"b", &good, 2, 4)]);
    import(&store, std::slice::from_ref(&honest));
    assert_eq!(map_codes(&store, &honest, other), ["ok"]);

    let lies = [
        // The level skips from 7 to 0.
        (internal(0, 7, &[(b"b", &good, 2, 4)]), "invalid_format"),
        // The count or the byte total is off by one.
        (internal(0, 1, &[(b"b", &good, 3, 4)]), "size_mismatch"),
        (internal(0, 1, &[(b"b", &good, 2, 5)]), "size_mismatch"),
        // The last key of the child is not the stated one.
        (internal(0, 1, &[(b"c", &good, 2, 4)]), "invalid_key"),
    ];
    for (root, expected) in lies {
        import(&store, std::slice::from_ref(&root));
        assert_eq!(map_codes(&store, &root, other), [expected]);
    }
}

#[test]
fn a_child_of_another_map_kind_is_refused() {
    let store = store();
    let generic = leaf(0, &[(b"a", 1)]);
    let root = internal(1, 1, &[(b"a", &generic, 1, 2)]);
    import(&store, &[generic, root.clone()]);
    let root = digest(sha(&root));
    let map = store.map(root).unwrap();
    assert_eq!(code(map.get(b"a")), "invalid_format");
    assert_eq!(code(map.range(None, None)), "invalid_format");
    assert_eq!(
        code(store.diff_trees(None, Some(root), &DiffOptions::default())),
        "invalid_format"
    );
}

#[test]
fn a_child_named_twice_is_refused_before_it_multiplies() {
    let store = store();
    let bottom = leaf(0, &[(b"z", 9), (b"zz", 1)]);
    // The same leaf under two keys: its keys are outside the second range.
    let twice = internal(0, 1, &[(b"zz", &bottom, 2, 5), (b"zzz", &bottom, 2, 5)]);
    import(&store, &[bottom, twice.clone()]);
    let map = store.map(digest(sha(&twice))).unwrap();
    assert_eq!(code(map.range(None, None)), "invalid_key");
    assert_eq!(code(map.rank(2)), "invalid_key");
    assert_eq!(code(map.get(b"zzz")), "invalid_key");

    // 2^60 paths to one leaf.
    let mut nodes = vec![leaf(0, &[(b"k", 1)])];
    for level in 1..=60 {
        let below = nodes.last().unwrap();
        nodes.push(internal(
            0,
            level,
            &[(b"k", below, 1, 2), (b"l", below, 1, 2)],
        ));
    }
    import(&store, &nodes);
    let map = store.map(digest(sha(nodes.last().unwrap()))).unwrap();
    assert!(map.range(None, None).is_err());
}

#[test]
fn a_chain_of_map_nodes_is_refused_on_a_small_stack() {
    on_small_stack(|| {
        let store = store();
        let mut nodes = vec![leaf(0, &[(b"a", 1)])];
        for _ in 0..DEEP {
            let below = nodes.last().unwrap();
            nodes.push(internal(0, 1, &[(b"a", below, 1, 2)]));
        }
        let other = leaf(0, &[(b"x", 1)]);
        import(&store, &nodes);
        import(&store, std::slice::from_ref(&other));
        let root = nodes.last().unwrap();
        assert_eq!(
            map_codes(&store, root, digest(sha(&other))),
            ["invalid_format"]
        );
    });
}

#[test]
fn map_totals_that_pass_64_bits_are_refused() {
    let store = store();
    let bottom = leaf(0, &[(b"a", 1)]);
    let max = u64::MAX;
    let root = internal(
        0,
        1,
        &[(b"a", &bottom, max, max), (b"b", &bottom, max, max)],
    );
    import(&store, &[bottom, root.clone()]);
    let map = store.map(digest(sha(&root))).unwrap();
    assert_eq!(code(map.len()), "out_of_range");
    assert_eq!(code(map.is_empty()), "out_of_range");
}

// ---------------------------------------------------------------------------------------
// Line merges
// ---------------------------------------------------------------------------------------

#[test]
fn a_text_merge_with_too_many_changed_lines_is_a_conflict() {
    let lines = |tag: &str, n: usize| -> Vec<u8> {
        (0..n)
            .map(|i| format!("{tag}{i}\n"))
            .collect::<String>()
            .into_bytes()
    };
    // Only `ours` differs, so this merge is clean at any size that is matched at all.
    let small = lines("base", 1000);
    let small_ours = lines("ours", 1000);
    assert_eq!(
        diff3_text_merge(&small, &small_ours, &small),
        Some(small_ours)
    );
    let large = lines("base", 20_000);
    assert_eq!(
        diff3_text_merge(&large, &lines("ours", 20_000), &large),
        None
    );
    // Size alone is no reason to give up.
    let mut edited = b"first\n".to_vec();
    edited.extend_from_slice(&large);
    let mut appended = large.clone();
    appended.extend_from_slice(b"last\n");
    let mut both = edited.clone();
    both.extend_from_slice(b"last\n");
    assert_eq!(diff3_text_merge(&large, &edited, &appended), Some(both));
}

// ---------------------------------------------------------------------------------------
// Packs and compressed frames
// ---------------------------------------------------------------------------------------

#[test]
fn a_plain_or_zstd_entry_that_names_a_base_is_refused() {
    let store = store();
    let base = stored(0, b"base");
    for encoding in [0, 1] {
        let mut entry = stored(0, b"data");
        entry.encoding = encoding;
        entry.reference = Some(sha(b"base"));
        let bytes = pack(&[stored(0, b"base"), entry]);
        assert_eq!(code(store.import_pack(&bytes)), "invalid_format");
    }
    store.import_pack(&pack(&[base])).unwrap();
}

/// Bytes that start as a formatted zstd dictionary and then are not one.
fn malformed_dictionaries() -> Vec<Vec<u8>> {
    let mut garbage = vec![0x37, 0xA4, 0x30, 0xEC, 1, 0, 0, 0];
    let header_only = garbage.clone();
    garbage.extend_from_slice(&[0xFF; 64]);
    vec![header_only, garbage]
}

/// A frame that holds `strongroom-wasm-zstd-golden-vector` in one uncompressed block.
fn small_frame() -> (Vec<u8>, &'static [u8]) {
    let plain = b"strongroom-wasm-zstd-golden-vector";
    let len = u8::try_from(plain.len()).unwrap();
    let mut frame = vec![0x28, 0xB5, 0x2F, 0xFD, 0x20, len];
    let block = (u32::from(len) << 3) | 1;
    frame.extend_from_slice(&block.to_le_bytes()[..3]);
    frame.extend_from_slice(plain);
    (frame, plain)
}

#[test]
fn a_malformed_dictionary_is_an_error() {
    let (frame, plain) = small_frame();
    assert_eq!(decompress_zstd_dict(&frame, b"raw content").unwrap(), plain);
    for dict in malformed_dictionaries() {
        assert_eq!(
            code(decompress_zstd_dict(&frame, &dict)),
            "compression_error"
        );
        let store = store();
        let entry = WireEntry {
            kind_hint: 0,
            encoding: 2,
            plain_len: plain.len() as u64,
            payload: frame.clone(),
            reference: Some(sha(&dict)),
        };
        assert_eq!(
            code(store.import_pack(&pack(&[stored(0, &dict), entry]))),
            "compression_error"
        );
    }
    // Shorter than a dictionary header, so this is raw content.
    assert_eq!(
        decompress_zstd_dict(&frame, &[0x37, 0xA4, 0x30, 0xEC]).unwrap(),
        plain
    );
}

#[cfg(feature = "zstd")]
#[test]
fn compression_with_a_malformed_dictionary_is_an_error() {
    for dict in malformed_dictionaries() {
        assert_eq!(
            code(livery_strongroom::internals::compress_zstd_dict(
                b"hello", &dict, 3
            )),
            "compression_error"
        );
    }
}

#[test]
fn export_refuses_an_object_that_a_receiver_with_the_same_limit_refuses() {
    let limit = 1000;
    let limited = || {
        store_with(|o| {
            o.max_pack_entry_bytes = limit;
            o.policy =
                StoragePolicy::new(limit, 16_384, 5, 3, NamespaceConfig::default(), None).unwrap();
        })
    };
    let source = limited();
    let mut batch = source.batch().unwrap();
    let fits = batch.put(&vec![1; limit as usize]).unwrap();
    let above = batch.put(&vec![2; limit as usize + 1]).unwrap();
    batch.commit().unwrap();

    for options in [ExportOptions::new(), ExportOptions::thin()] {
        let err = source
            .export_pack(&[fits, above], &[], &options)
            .unwrap_err();
        assert_eq!(err.code(), "out_of_range");
        let message = err.to_string();
        for part in [&above.to_string()[7..], "1001", "1000", "export"] {
            assert!(message.contains(part), "{message}");
        }
        let bytes = source.export_pack(&[fits], &[], &options).unwrap();
        assert_eq!(limited().import_pack(&bytes).unwrap().imported, 1);
    }
}

#[test]
fn a_deep_tree_exports_and_imports_on_a_small_stack() {
    on_small_stack(|| {
        let source = store();
        let empty = tree(Vec::new());
        let blob = b"x".to_vec();
        let bottom = tree(vec![TreeEntry::blob("f", 1, sha(&blob)).unwrap()]);
        let trees = nest(bottom, &["a"], DEEP);
        let first = version(&empty, Vec::new());
        let second = version(trees.last().unwrap(), vec![sha(&first)]);
        let want = digest(sha(&second));
        let have = digest(sha(&first));
        source.import_pack(&pack(&[stored(0, &blob)])).unwrap();
        import(&source, &trees);
        import(&source, &[empty, first, second]);

        let missing = source.missing_objects(&[want], &[have]).unwrap();
        assert_eq!(missing.len(), DEEP + 3);
        assert_eq!(missing[0], digest(sha(&blob)));
        assert_eq!(missing.last(), Some(&want));
        let bytes = source
            .export_pack(&[want], &[have], &ExportOptions::new())
            .unwrap();
        assert_eq!(store().import_pack(&bytes).unwrap().imported, DEEP + 3);
    });
}

// ---------------------------------------------------------------------------------------
// Nested recipes
// ---------------------------------------------------------------------------------------

/// A recipe with one segment that is not a span, and `levels` recipes around it, each with
/// one span. The last one is the root.
fn recipe_chain(data: &[u8], levels: usize) -> Vec<Vec<u8>> {
    let head = |out: &mut Vec<u8>| {
        out.extend_from_slice(b"\x84\x44SRR1");
        cbor_head(out, 0, data.len() as u64);
        out.extend_from_slice(b"\xf6\x81");
    };
    let mut bottom = Vec::new();
    head(&mut bottom);
    bottom.extend_from_slice(b"\x82\x02");
    cbor_bytes(&mut bottom, data);
    let mut chain = vec![bottom];
    for _ in 0..levels {
        let mut parent = Vec::new();
        head(&mut parent);
        parent.extend_from_slice(b"\x83\x04");
        cbor_bytes(&mut parent, &sha(chain.last().unwrap()));
        cbor_head(&mut parent, 0, data.len() as u64);
        chain.push(parent);
    }
    chain
}

#[test]
fn a_deep_recipe_chain_is_refused_on_a_small_stack() {
    on_small_stack(|| {
        let read = |levels: usize| {
            let store = store();
            let chain = recipe_chain(b"spanned bytes", levels);
            import(&store, &chain);
            let root = digest(sha(chain.last().unwrap()));
            let mut buf = [0u8; 13];
            let n = store.open_recipe(root)?.read_at(0, &mut buf)?;
            Ok(buf[..n].to_vec())
        };
        assert_eq!(code(read(DEEP)), "max_depth");
        assert_eq!(code(read(65)), "max_depth");
        assert_eq!(read(64).unwrap(), b"spanned bytes");
    });
}

#[test]
fn debug_output_of_a_grant_hides_the_header_values() {
    let grant = Grant::new(vec![(
        "Authorization".to_owned(),
        "Bearer s3cret".to_owned(),
    )]);
    let shown = format!("{grant:?}");
    assert!(!shown.contains("s3cret"), "{shown}");
    assert!(shown.contains("Authorization"), "{shown}");
}

#[cfg(all(feature = "fs", feature = "http"))]
#[path = "input_regressions/http_sources.rs"]
mod http_sources;

#[cfg(feature = "fs")]
#[test]
fn a_view_of_a_deeply_nested_tree_is_refused() {
    on_view_stack(|| {
        let dir = std::env::temp_dir().join(format!("livery-sr-deep-{}", std::process::id()));
        let _ = livery_os::remove_sealed_all(&dir);
        let root = dir.join("store");
        let store = Store::create(&root, Algorithm::Sha256, &StoreOptions::new()).unwrap();
        let flat = tree(Vec::new());
        let deep = nest(flat.clone(), &["a"], DEEP);
        let top = digest(sha(deep.last().unwrap()));
        import(&store, &deep);

        let opts = livery_strongroom::ViewOptions::default();
        assert_eq!(code(store.view(top, dir.join("deep"), &opts)), "max_depth");
        assert!(!dir.join("deep").exists());
        let (mut view, _) = store
            .view(digest(sha(&flat)), dir.join("flat"), &opts)
            .unwrap();
        assert_eq!(code(view.update(top, None, false)), "max_depth");
        livery_os::remove_sealed_all(&dir).unwrap();
    });
}

#[test]
fn a_store_refuses_limits_under_which_it_cannot_read_its_packs() {
    let mut opts = StoreOptions::new();
    opts.max_pack_entry_bytes = opts.policy.pack_threshold() - 1;
    let tier = Arc::new(MemoryTier::new());
    assert_eq!(
        code(Store::create_in(tier, Algorithm::Sha256, &opts)),
        "invalid_policy"
    );
}

#[cfg(all(unix, feature = "fs"))]
#[test]
fn a_view_at_the_depth_limit_works() {
    on_view_stack(view_at_the_depth_limit);
}

#[cfg(all(unix, feature = "fs"))]
fn view_at_the_depth_limit() {
    use livery_strongroom::{CollectOptions, StatusOptions, ViewOptions};
    let dir = std::env::temp_dir().join(format!("livery-sr-limit-{}", std::process::id()));
    let _ = livery_os::remove_sealed_all(&dir);
    let store = Store::create(dir.join("s"), Algorithm::Sha256, &StoreOptions::new()).unwrap();
    let flat = tree(Vec::new());
    let deep = nest(flat.clone(), &["a"], 128);
    import(&store, &deep);
    let top = digest(sha(deep.last().unwrap()));

    let opts = ViewOptions::default();
    let (mut view, _) = store
        .view(digest(sha(&flat)), dir.join("v"), &opts)
        .unwrap();
    view.update(top, None, false).unwrap();
    let status = view.status(&mut StatusOptions::default()).unwrap();
    assert!(status.is_clean());
    let mut b = store.batch().unwrap();
    let again = b.collect(view.path(), &mut CollectOptions::default());
    assert_eq!(again.unwrap().digest, top);
    livery_os::remove_sealed_all(&dir).unwrap();
}
