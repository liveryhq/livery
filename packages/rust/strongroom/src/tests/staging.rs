//! Objects that a batch stages for packs: when it writes them, and what a commit does.

use std::fs;
use std::io::Cursor;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime};

use livery_os::remove_sealed_all;

use super::*;
use crate::digest::HASHED_BYTES;
use crate::pack_stage::{PackStage, encode_entry};

static TMP_SEQ: AtomicU64 = AtomicU64::new(1);
pub(super) const MIB: usize = 1 << 20;

pub(super) struct TempDir(pub(super) PathBuf);

impl TempDir {
    pub(super) fn new(tag: &str) -> Self {
        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let name = format!("livery-sr-staging-{tag}-{}-{seq}", std::process::id());
        let dir = std::env::temp_dir().join(name);
        let _ = remove_sealed_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        Self(dir)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = remove_sealed_all(&self.0);
    }
}

/// Bytes that do not compress.
pub(super) fn noise(seed: u64, len: usize) -> Vec<u8> {
    let mut state = seed ^ 0x9E37_79B9_7F4A_7C15;
    (0..len)
        .map(|_| {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            (state & 0xFF) as u8
        })
        .collect()
}

/// Options with a pack target of 1 MiB.
pub(super) fn small_packs() -> StoreOptions {
    StoreOptions {
        policy: StoragePolicy::new(65_536, MIB as u64, 5, 3, NamespaceConfig::default(), None)
            .unwrap(),
        durability: Some(DurabilityMode::Os),
        ..StoreOptions::default()
    }
}

pub(super) fn store_at(tmp: &TempDir, name: &str, options: &StoreOptions) -> Store {
    Store::create(tmp.0.join(name), Algorithm::Sha256, options).unwrap()
}

/// Stage `data` in chunks that are mostly above the pack threshold.
pub(super) fn put_chunked(batch: &mut WriteBatch<'_>, data: &[u8]) -> Result<Digest> {
    let mut reader = Cursor::new(data);
    batch
        .put_chunked_stream(&mut reader, 65_536, 131_072, 262_144)
        .map(|(root, _)| root)
}

fn read_chunked(store: &Store, root: Digest) -> Vec<u8> {
    let reader = store.open_recipe(root).unwrap();
    let mut data = vec![0u8; usize::try_from(reader.len()).unwrap()];
    assert_eq!(reader.read_at(0, &mut data).unwrap(), data.len());
    data
}

fn files_in(dir: &Path, suffix: &str) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut found: Vec<_> = entries
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.to_str().unwrap().ends_with(suffix))
        .collect();
    found.sort();
    found
}

fn staged_files(store: &Store) -> Vec<PathBuf> {
    files_in(&store.root().join("index/writers"), ".part")
}

pub(super) fn pack_files(store: &Store) -> Vec<PathBuf> {
    files_in(&store.root().join("objects/pack"), ".pack")
}

pub(super) fn loose_count(store: &Store) -> usize {
    files_in(&store.root().join("objects/sha256"), "")
        .iter()
        .map(|dir| files_in(dir, "").len())
        .sum()
}

fn label(store: &Store, digest: Digest) -> u8 {
    store
        .engine()
        .lookup_midx(digest.as_bytes())
        .unwrap()
        .0
        .kind_hint()
}

#[test]
fn a_dropped_batch_leaves_no_staged_pack() {
    let tmp = TempDir::new("dropped");
    let store = store_at(&tmp, "store", &small_packs());
    let mut batch = store.batch().unwrap();
    put_chunked(&mut batch, &noise(1, 3 * MIB)).unwrap();
    assert!(staged_files(&store).len() >= 2);
    assert!(pack_files(&store).is_empty());
    drop(batch);
    assert!(files_in(&store.root().join("index/writers"), "").is_empty());
    assert!(pack_files(&store).is_empty());
}

#[test]
fn a_staged_pack_that_cannot_be_written_keeps_its_objects() {
    let tmp = TempDir::new("no-space");
    let store = store_at(&tmp, "store", &small_packs());
    let writers = store.root().join("index/writers");
    let data = noise(2, 3 * MIB);
    let mut batch = store.batch().unwrap();
    let first = batch.put(&data[..60_000]).unwrap();

    // The name of the next staged pack is taken, so the batch cannot create the file.
    let lease = files_in(&writers, ".cbor").remove(0);
    let id = lease.file_stem().unwrap().to_str().unwrap().to_owned();
    let taken = writers.join(format!(".stage-{id}-pack-0.part"));
    fs::create_dir(&taken).unwrap();
    assert_eq!(put_chunked(&mut batch, &data).unwrap_err().code(), "io");
    assert!(batch.has_visible(first.as_bytes()));
    remove_sealed_all(&taken).unwrap();

    let root = put_chunked(&mut batch, &data).unwrap();
    batch.commit().unwrap();
    assert_eq!(store.get(first).unwrap(), data[..60_000]);
    assert!(read_chunked(&store, root) == data);
}

#[test]
fn a_commit_that_fails_between_two_packs_can_be_repeated() {
    let tmp = TempDir::new("between");
    let store = store_at(&tmp, "store", &small_packs());
    let data = noise(3, 4 * MIB);
    let mut batch = store.batch().unwrap();
    put_chunked(&mut batch, &data).unwrap();
    let staged = staged_files(&store);
    assert!(staged.len() >= 3);
    fs::remove_file(&staged[1]).unwrap();
    assert!(batch.commit().is_err());
    assert_eq!(pack_files(&store).len(), 1);
    assert!(files_in(&store.root().join("index/writers"), "").is_empty());

    let mut batch = store.batch().unwrap();
    let root = put_chunked(&mut batch, &data).unwrap();
    batch.commit().unwrap();
    assert!(read_chunked(&store, root) == data);
    let options = SweepOptions {
        extra_roots: vec![root],
        ..SweepOptions::default()
    };
    store.sweep(&options).unwrap();
    store.scrub().unwrap();
    assert!(read_chunked(&store, root) == data);
}

#[test]
fn an_object_erased_after_its_pack_was_staged_stops_the_commit() {
    let tmp = TempDir::new("erased");
    let store = store_at(&tmp, "store", &small_packs());
    let mut batch = store.batch().unwrap();
    let first = batch.put(&noise(4, 50_000)).unwrap();
    put_chunked(&mut batch, &noise(5, 2 * MIB)).unwrap();
    assert!(!staged_files(&store).is_empty());
    store
        .erase(
            first,
            &Subject::new(SubjectKind::Person, "tester").unwrap(),
            "test",
        )
        .unwrap();
    assert_eq!(batch.commit().unwrap_err().code(), "object_erased");
    assert!(pack_files(&store).is_empty());
    assert!(staged_files(&store).is_empty());
}

#[test]
fn a_chunked_file_makes_packs_up_to_the_target_and_no_loose_file() {
    let tmp = TempDir::new("packs");
    let store = store_at(&tmp, "store", &small_packs());
    let data = noise(6, 5 * MIB);
    let mut batch = store.batch().unwrap();
    let small = batch.put(b"a small object").unwrap();
    let root = put_chunked(&mut batch, &data).unwrap();

    // The batch reads its own objects from the packs it wrote, and a sweep leaves them.
    store.sweep(&SweepOptions::default()).unwrap();
    assert_eq!(
        batch.get_visible(small.as_bytes()).unwrap(),
        b"a small object"
    );
    batch.commit().unwrap();

    assert!(staged_files(&store).is_empty());
    assert_eq!(loose_count(&store), 0);
    let packs = pack_files(&store);
    assert!(packs.len() >= 5);
    for pack in &packs {
        assert!(fs::metadata(pack).unwrap().len() < (MIB + 4096) as u64);
    }
    assert!(read_chunked(&store, root) == data);
    assert_eq!(label(&store, root), KIND_HINT_STRUCTURED);

    store.compact(&CompactOptions::default()).unwrap();
    assert_eq!(loose_count(&store), 0);
    let _ = store.engine().rebuild_index().unwrap();
    assert!(read_chunked(&store, root) == data);
}

#[test]
fn storing_a_file_again_writes_no_pack_and_restores_what_was_removed() {
    let tmp = TempDir::new("again");
    let store = store_at(&tmp, "store", &small_packs());
    let data = noise(7, 3 * MIB);
    let mut batch = store.batch().unwrap();
    let root = put_chunked(&mut batch, &data).unwrap();
    batch.commit().unwrap();
    let packs = pack_files(&store);

    let mut batch = store.batch().unwrap();
    assert_eq!(put_chunked(&mut batch, &data).unwrap(), root);
    assert!(staged_files(&store).is_empty());
    batch.commit().unwrap();
    assert_eq!(pack_files(&store), packs);

    // A sweep that started earlier can remove an object after the batch found it. The batch
    // still has the bytes, and stages them when it checks.
    let mut batch = store.batch().unwrap();
    put_chunked(&mut batch, &data[..MIB / 2]).unwrap();
    for pack in &packs {
        fs::remove_file(pack).unwrap();
        fs::remove_file(pack.with_extension("idx")).unwrap();
    }
    store.engine().invalidate_midx_cache();
    assert_eq!(put_chunked(&mut batch, &data).unwrap(), root);
    batch.commit().unwrap();
    assert!(read_chunked(&store, root) == data);
}

#[test]
fn stored_objects_are_checked_when_their_bytes_reach_the_pack_target() {
    let tmp = TempDir::new("settle");
    let store = store_at(&tmp, "store", &small_packs());
    // The first 17 fill one pack, and the 18th goes in another.
    let parts: Vec<_> = (0..18).map(|i| noise(100 + i, 60_000)).collect();
    let mut batch = store.batch().unwrap();
    let digests: Vec<_> = parts.iter().map(|part| batch.put(part).unwrap()).collect();
    batch.commit().unwrap();
    let mut packs = pack_files(&store);
    packs.sort_by_key(|pack| fs::metadata(pack).unwrap().len());
    assert_eq!(packs.len(), 2);

    // The batch finds all of them stored, and the full pack goes before it checks.
    let mut batch = store.batch().unwrap();
    for part in &parts[..17] {
        batch.put(part).unwrap();
    }
    fs::remove_file(packs[1].with_extension("idx")).unwrap();
    fs::remove_file(&packs[1]).unwrap();
    batch.put(&parts[17]).unwrap();
    for (digest, part) in digests.iter().zip(&parts) {
        let is_private = batch.is_privately_staged(digest.as_bytes());
        assert_eq!(is_private, part != &parts[17]);
    }
    batch.commit().unwrap();
    for (digest, part) in digests.iter().zip(&parts) {
        assert_eq!(&store.get(*digest).unwrap(), part);
    }
}

#[test]
fn a_structured_object_keeps_its_label_when_its_bytes_were_staged_as_a_blob() {
    let tmp = TempDir::new("label");
    let store = store_at(&tmp, "store", &small_packs());
    let child = put_alone(&store, &noise(8, 1000));
    let small = Recipe::new(
        1000,
        vec![RecipeSegment::chunk(*child.as_bytes(), 1000).unwrap()],
        None,
    )
    .unwrap()
    .encode();
    // Larger than the pack threshold, and the only chunk of a file.
    let mut segments = vec![RecipeSegment::chunk(*child.as_bytes(), 1000).unwrap(); 2000];
    segments.push(RecipeSegment::literal(noise(9, 1000)).unwrap());
    let large = Recipe::new(2_001_000, segments, None).unwrap().encode();
    assert!(large.len() > 65_536 && large.len() < 131_072);

    let tree_bytes = Tree::new(Vec::new()).unwrap().encode().unwrap();

    // Staged again after its pack was written.
    let mut batch = store.batch().unwrap();
    let small_digest = batch.put(&small).unwrap();
    batch
        .put_chunked_stream(&mut Cursor::new(&large), 131_072, 262_144, 524_288)
        .unwrap();
    put_chunked(&mut batch, &noise(10, 2 * MIB)).unwrap();
    assert!(!staged_files(&store).is_empty());
    // Staged again while it is still in memory.
    let pending = batch.put(&tree_bytes).unwrap();
    assert_eq!(batch.put_structured(&tree_bytes).unwrap(), pending);
    assert_eq!(batch.put(&small).unwrap(), small_digest);
    assert_eq!(batch.put_structured(&small).unwrap(), small_digest);
    let large_digest = batch.put_structured(&large).unwrap();
    batch.commit().unwrap();
    for digest in [small_digest, large_digest, pending] {
        assert_eq!(label(&store, digest), KIND_HINT_STRUCTURED);
    }

    // Staged again after its commit.
    let other = store_at(&tmp, "other", &small_packs());
    put_alone(&other, &noise(8, 1000));
    let mut batch = other.batch().unwrap();
    batch
        .put_chunked_stream(&mut Cursor::new(&large), 131_072, 262_144, 524_288)
        .unwrap();
    batch.commit().unwrap();
    assert_eq!(label(&other, large_digest), KIND_HINT_BLOB);
    let mut batch = other.batch().unwrap();
    batch.put_structured(&large).unwrap();
    batch.commit().unwrap();
    assert_eq!(label(&other, large_digest), KIND_HINT_STRUCTURED);
    assert_eq!(loose_count(&other), 0);
}

fn put_alone(store: &Store, data: &[u8]) -> Digest {
    let mut batch = store.batch().unwrap();
    let digest = batch.put(data).unwrap();
    batch.commit().unwrap();
    digest
}

#[test]
fn a_chunk_that_is_already_a_loose_file_stays_one_and_is_repaired() {
    let tmp = TempDir::new("loose");
    let store = store_at(&tmp, "store", &small_packs());
    let data = noise(11, 100_000);
    let chunk = put_alone(&store, &data);
    assert_eq!(loose_count(&store), 1);
    let path = store.path(chunk).unwrap();
    make_writable(&path);
    fs::write(&path, b"damaged").unwrap();

    let mut batch = store.batch().unwrap();
    let (root, _) = batch
        .put_chunked_stream(&mut Cursor::new(&data), 131_072, 262_144, 524_288)
        .unwrap();
    batch.commit().unwrap();
    assert_eq!(loose_count(&store), 1);
    assert!(read_chunked(&store, root) == data);

    // A whole file that the same batch also cuts into one chunk is stored once.
    let data = noise(12, 100_000);
    let mut batch = store.batch().unwrap();
    let whole = batch.put(&data).unwrap();
    batch
        .put_chunked_stream(&mut Cursor::new(&data), 131_072, 262_144, 524_288)
        .unwrap();
    batch.commit().unwrap();
    assert_eq!(loose_count(&store), 2);
    assert!(store.get(whole).unwrap() == data);
}

#[test]
fn a_chunk_above_the_entry_limit_is_a_loose_file() {
    let tmp = TempDir::new("entry-limit");
    let options = StoreOptions {
        max_pack_entry_bytes: 65_536,
        ..small_packs()
    };
    let store = store_at(&tmp, "store", &options);
    let data = noise(13, MIB);
    let mut batch = store.batch().unwrap();
    let root = put_chunked(&mut batch, &data).unwrap();
    batch.commit().unwrap();
    assert!(loose_count(&store) > 0);
    assert!(read_chunked(&store, root) == data);
}

#[test]
fn an_imported_chunk_goes_in_a_pack() {
    let tmp = TempDir::new("import");
    let store = store_at(&tmp, "store", &small_packs());
    let data = noise(14, 2 * MIB);
    let whole = noise(15, 100_000);
    let mut batch = store.batch().unwrap();
    let root = put_chunked(&mut batch, &data).unwrap();
    let literal = Recipe::new(
        3,
        vec![RecipeSegment::literal(b"abc".to_vec()).unwrap()],
        None,
    )
    .unwrap();
    let literal = batch.put_recipe(&literal).unwrap();
    let tree = Tree::new(vec![
        TreeEntry::chunked_blob("chunked.bin", data.len() as u64, *root.as_bytes()).unwrap(),
        TreeEntry::chunked_blob("literal.bin", 3, *literal.as_bytes()).unwrap(),
        TreeEntry::blob(
            "whole.bin",
            whole.len() as u64,
            *batch.put(&whole).unwrap().as_bytes(),
        )
        .unwrap(),
    ])
    .unwrap();
    let tree = batch.put_tree(&tree).unwrap();
    batch.commit().unwrap();

    // The store writes the objects of a thin pack itself, and a whole file stays loose.
    let pack = store
        .export_pack(&[tree], &[], &ExportOptions::thin())
        .unwrap();
    let other = store_at(&tmp, "other", &small_packs());
    other.import_pack(&pack).unwrap();
    assert_eq!(loose_count(&other), 1);
    assert!(staged_files(&other).is_empty());
    assert!(read_chunked(&other, root) == data);

    // The same on a tier without a directory, where nothing leaves memory before the commit.
    let memory = Store::create_in(
        Arc::new(MemoryTier::new()),
        Algorithm::Sha256,
        &small_packs(),
    )
    .unwrap();
    memory.import_pack(&pack).unwrap();
    assert!(read_chunked(&memory, root) == data);
    assert_eq!(
        memory
            .engine()
            .tier()
            .list("objects/sha256/", None)
            .unwrap()
            .len(),
        1
    );
    memory.import_pack(&pack).unwrap();
    assert!(read_chunked(&memory, root) == data);
}

#[cfg(feature = "blake3")]
#[test]
fn a_blake3_store_writes_staged_packs() {
    let tmp = TempDir::new("blake3");
    let store = Store::create(tmp.0.join("store"), Algorithm::Blake3, &small_packs()).unwrap();
    let data = noise(16, 3 * MIB);
    let mut batch = store.batch().unwrap();
    let root = put_chunked(&mut batch, &data).unwrap();
    assert!(!staged_files(&store).is_empty());
    batch.commit().unwrap();
    store.scrub().unwrap();
    assert!(read_chunked(&store, root) == data);
}

#[test]
fn a_commit_dates_the_files_it_moves() {
    let tmp = TempDir::new("dates");
    let store = store_at(&tmp, "store", &small_packs());
    let mut batch = store.batch().unwrap();
    batch.put(&noise(17, 100_000)).unwrap();
    put_chunked(&mut batch, &noise(18, 2 * MIB)).unwrap();
    let old = SystemTime::now() - Duration::from_secs(36 * 3600);
    let staged = staged_files(&store);
    assert!(staged.len() >= 2);
    for path in &staged {
        let file = fs::OpenOptions::new().write(true).open(path).unwrap();
        file.set_modified(old).unwrap();
    }
    batch.commit().unwrap();
    let loose = files_in(&store.root().join("objects/sha256"), "")
        .iter()
        .flat_map(|dir| files_in(dir, ""))
        .collect::<Vec<_>>();
    assert_eq!(loose.len(), 1);
    for path in pack_files(&store).iter().chain(&loose) {
        let age = fs::metadata(path).unwrap().modified().unwrap();
        assert!(age > old + Duration::from_secs(3600));
    }
}

#[test]
fn an_unwanted_object_leaves_the_packs_that_were_already_written() {
    let tmp = TempDir::new("withdraw");
    let store = store_at(&tmp, "store", &small_packs());
    let engine = store.engine();
    let parts: Vec<_> = (0..40).map(|i| noise(200 + i, 60_000)).collect();
    let digests: Vec<_> = parts
        .iter()
        .map(|part| *digest_of(part, Algorithm::Sha256).unwrap().as_bytes())
        .collect();
    let mut stage = PackStage::new(engine, "test");
    assert!(stage.is_empty());
    for (i, (part, digest)) in parts.iter().zip(&digests).enumerate() {
        let entry = encode_entry(engine.policy(), *digest, part, KIND_HINT_BLOB).unwrap();
        stage.add(entry).unwrap();
        if i == 20 {
            // The first object again, under another label. It is in both packs then.
            let hint = KIND_HINT_STRUCTURED;
            let entry = encode_entry(engine.policy(), digests[0], &parts[0], hint).unwrap();
            stage.add(entry).unwrap();
        }
    }
    assert_eq!(staged_files(&store).len(), 2);
    assert!(stage.pending_len() > 0);

    // One that is in the first pack, and one that is in memory.
    let unwanted = [digests[1], digests[39]];
    stage
        .withdraw(engine.policy(), |digest| unwanted.contains(digest))
        .unwrap();
    for (part, digest) in parts.iter().zip(&digests) {
        let expected = (!unwanted.contains(digest)).then_some(part);
        assert_eq!(stage.read(digest).unwrap().as_ref(), expected);
    }
    assert_eq!(stage.kind_hint(&digests[0]), Some(KIND_HINT_STRUCTURED));

    let guard = engine.acquire_seal_lock().unwrap();
    let published = stage.publish_locked(engine).unwrap();
    guard.release();
    assert_eq!(published.len(), 1);
    let mut left: Vec<_> = published[0]
        .entries
        .iter()
        .map(|(row, _)| row.digest)
        .collect();
    left.extend(stage.take_pending().iter().map(|entry| *entry.digest()));
    left.sort_unstable();
    let mut expected = digests;
    expected.retain(|digest| !unwanted.contains(digest));
    expected.sort_unstable();
    assert_eq!(left, expected);
    drop(stage);
    assert!(staged_files(&store).is_empty());
}

#[test]
fn compact_drops_the_chunks_of_an_old_version_without_an_index_directory() {
    let tmp = TempDir::new("compact");
    let store = store_at(&tmp, "store", &small_packs());
    let mut data = noise(19, 4 * MIB);
    let mut batch = store.batch().unwrap();
    put_chunked(&mut batch, &data).unwrap();
    batch.commit().unwrap();
    for at in (0..data.len()).step_by(MIB / 2) {
        data[at] ^= 1;
    }
    let mut batch = store.batch().unwrap();
    let root = put_chunked(&mut batch, &data).unwrap();
    batch.commit().unwrap();
    let sweep = SweepOptions {
        extra_roots: vec![root],
        ..SweepOptions::default()
    };
    let live = store.sweep(&sweep).unwrap().live_digests;
    drop(store);
    remove_sealed_all(tmp.0.join("store/index")).unwrap();

    let store = Store::open(tmp.0.join("store"), &small_packs()).unwrap();
    let options = CompactOptions {
        live_digests: Some(live.clone()),
        cutoff_ns: Some(i128::MAX),
        ..CompactOptions::default()
    };
    let report = store.compact(&options).unwrap();
    assert!(report.bytes_after < report.bytes_before);
    assert_eq!(report.packs_after, pack_files(&store).len());
    assert!(staged_files(&store).is_empty());
    assert_eq!(loose_count(&store), 0);
    assert_eq!(store.objects().unwrap().len(), live.len());
    assert!(read_chunked(&store, root) == data);
    store.scrub().unwrap();
}

#[test]
fn a_large_object_is_hashed_once_whether_it_is_new_or_not() {
    let algorithms = [
        Algorithm::Sha256,
        #[cfg(feature = "blake3")]
        Algorithm::Blake3,
    ];
    for algorithm in algorithms {
        let tmp = TempDir::new("hash-once");
        let store = Store::create(tmp.0.join("store"), algorithm, &small_packs()).unwrap();
        let data = noise(31, MIB);
        let hashed = || HASHED_BYTES.with(std::cell::Cell::get);
        for _ in 0..2 {
            let mut batch = store.batch().unwrap();
            let before = hashed();
            let digest = batch.put(&data).unwrap();
            // The second copy in one batch needs its digest too.
            assert_eq!(batch.put(&data).unwrap(), digest);
            assert_eq!(hashed() - before, 2 * data.len() as u64);
            batch.commit().unwrap();
            assert!(store.get(digest).unwrap() == data);
        }
    }
}
