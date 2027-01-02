//! A checkout that fetches what is missing here from a source.

use std::fs;
use std::io::Cursor;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use super::staging::{
    MIB, TempDir, loose_count, noise, pack_files, put_chunked, small_packs, store_at,
};
use super::*;
use crate::recipe::{Recipe, RecipeSegment};
use crate::tier::RANGE_READS;
use crate::views::materialize_blob;

/// Options of a store that reads through to `origin`.
fn reading_from(origin: &Store, options: StoreOptions) -> StoreOptions {
    let folder = FolderSource::new(origin.root(), FillPolicy::Copy);
    StoreOptions {
        sources: vec![Source::Folder(folder)],
        ..options
    }
}

/// Write the chunked file `root` to a new file and return its content.
fn write_out(store: &Store, root: Digest, size: usize, to: PathBuf) -> Result<Vec<u8>> {
    let size = Some(size as u64);
    materialize_blob(
        store.engine(),
        root.as_bytes(),
        &to,
        false,
        size,
        true,
        true,
    )?;
    Ok(fs::read(to).unwrap())
}

fn store_chunked(store: &Store, data: &[u8]) -> Digest {
    let mut batch = store.batch().unwrap();
    let root = put_chunked(&mut batch, data).unwrap();
    batch.commit().unwrap();
    root
}

fn store_recipe(store: &Store, segments: Vec<RecipeSegment>) -> Digest {
    let size = segments.iter().map(RecipeSegment::span_len).sum();
    let recipe = Recipe::new(size, segments, None).unwrap();
    let mut batch = store.batch().unwrap();
    let root = batch
        .put_raw(&recipe.encode(), None, KIND_HINT_STRUCTURED)
        .unwrap();
    batch.commit().unwrap();
    store.engine().wrap_digest(root)
}

fn recipe_of(store: &Store, root: Digest) -> Recipe {
    Recipe::decode(&store.get(root).unwrap()).unwrap()
}

fn total_size(files: &[PathBuf]) -> u64 {
    files
        .iter()
        .map(|path| fs::metadata(path).unwrap().len())
        .sum()
}

fn writers_left(store: &Store) -> usize {
    fs::read_dir(store.root().join("index/writers"))
        .unwrap()
        .count()
}

#[test]
fn the_fetched_chunks_of_a_file_share_packs() {
    let tmp = TempDir::new("fetch");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(21, 5 * MIB);
    let root = store_chunked(&origin, &data);
    let far = store_at(&tmp, "far", &reading_from(&origin, small_packs()));

    assert!(write_out(&far, root, data.len(), tmp.0.join("out")).unwrap() == data);
    assert_eq!(loose_count(&far), 0);
    // One pack has the first recipe alone.
    assert!(pack_files(&far).len() <= pack_files(&origin).len() + 2);
    assert_eq!(writers_left(&far), 0);

    // The store has everything now.
    drop(far);
    let alone = Store::open(tmp.0.join("far"), &small_packs()).unwrap();
    assert!(write_out(&alone, root, data.len(), tmp.0.join("again")).unwrap() == data);
}

#[test]
fn every_kind_of_segment_is_fetched() {
    let tmp = TempDir::new("fetch-kinds");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(22, 8 * MIB);
    let mut batch = origin.batch().unwrap();
    let (nested, _) = batch
        .put_chunked_stream(&mut Cursor::new(&data), 4096, 8192, 16_384)
        .unwrap();
    let part = batch.put(b"0123456789").unwrap();
    batch.commit().unwrap();
    let is_span = |segment: &RecipeSegment| matches!(segment, RecipeSegment::Span { .. });
    assert!(recipe_of(&origin, nested).segments().iter().all(is_span));

    let span = || RecipeSegment::span(*nested.as_bytes(), data.len() as u64).unwrap();
    let root = store_recipe(
        &origin,
        vec![
            span(),
            RecipeSegment::slice(*part.as_bytes(), 2, 3).unwrap(),
            RecipeSegment::hole(4).unwrap(),
            RecipeSegment::literal(b"literal".to_vec()).unwrap(),
            span(),
        ],
    );
    let expected = [&data[..], b"234\0\0\0\0literal", &data[..]].concat();
    let far = store_at(&tmp, "far", &reading_from(&origin, small_packs()));
    // This recipe is here already, and what it names is not.
    far.get(nested).unwrap();
    assert!(write_out(&far, root, expected.len(), tmp.0.join("out")).unwrap() == expected);
    // The content fills nine packs, and each level of recipes is saved before what it names.
    assert!(pack_files(&far).len() <= 13);
}

#[test]
fn what_was_fetched_before_a_failure_is_kept() {
    let tmp = TempDir::new("fetch-missing");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(23, 6 * MIB);
    let root = store_chunked(&origin, &data);
    let chunks = recipe_of(&origin, root);
    let middle = chunks.segments()[chunks.segments().len() / 2].clone();
    let pack = origin
        .engine()
        .lookup_midx(middle.referenced_digest().unwrap())
        .unwrap()
        .1
        .unwrap();
    let pack = origin.root().join("objects/pack").join(pack);
    let aside = tmp.0.join("aside.pack");
    fs::rename(&pack, &aside).unwrap();

    let options = reading_from(&origin, small_packs());
    let far = store_at(&tmp, "far", &options);
    let failure = write_out(&far, root, data.len(), tmp.0.join("out")).unwrap_err();
    assert!(
        !matches!(failure, StoreError::ErasedObject { .. }),
        "{failure}"
    );
    let kept = total_size(&pack_files(&far));
    assert!(kept > MIB as u64);

    // A later checkout fetches only the rest.
    drop(far);
    fs::rename(&aside, &pack).unwrap();
    let far = Store::open(tmp.0.join("far"), &options).unwrap();
    assert!(write_out(&far, root, data.len(), tmp.0.join("out")).unwrap() == data);
    assert!(total_size(&pack_files(&far)) < (data.len() + data.len() / 20) as u64);
}

#[test]
fn a_store_that_cannot_save_still_checks_out() {
    let tmp = TempDir::new("fetch-locked");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(24, 3 * MIB);
    let root = store_chunked(&origin, &data);
    let options = StoreOptions {
        index_lock_timeout: Duration::from_millis(1),
        ..reading_from(&origin, small_packs())
    };
    let far = store_at(&tmp, "far", &options);
    let other = Store::open(far.root(), &small_packs()).unwrap();
    let lock = other.engine().acquire_seal_lock().unwrap();
    assert!(write_out(&far, root, data.len(), tmp.0.join("out")).unwrap() == data);
    lock.release();
    assert!(pack_files(&far).is_empty());
    assert_eq!(loose_count(&far), 0);
    assert_eq!(writers_left(&far), 0);
}

#[test]
fn an_erased_chunk_is_not_fetched_again() {
    let tmp = TempDir::new("fetch-erased");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(25, 2 * MIB);
    let root = store_chunked(&origin, &data);
    let far = store_at(&tmp, "far", &reading_from(&origin, small_packs()));
    write_out(&far, root, data.len(), tmp.0.join("out")).unwrap();
    let first = *recipe_of(&origin, root).segments()[0]
        .referenced_digest()
        .unwrap();
    let person = Subject::new(SubjectKind::Person, "tester").unwrap();
    far.erase(far.engine().wrap_digest(first), &person, "a test")
        .unwrap();
    let failure = write_out(&far, root, data.len(), tmp.0.join("again")).unwrap_err();
    assert!(
        matches!(failure, StoreError::ErasedObject { .. }),
        "{failure}"
    );
    assert!(!far.engine().has_local(&first));
}

#[test]
fn a_fetched_chunk_above_the_entry_limit_is_a_loose_file() {
    let tmp = TempDir::new("fetch-limit");
    let options = StoreOptions {
        max_pack_entry_bytes: 65_536,
        ..small_packs()
    };
    let origin = store_at(&tmp, "origin", &options);
    let data = noise(26, MIB);
    let root = store_chunked(&origin, &data);
    let far = store_at(&tmp, "far", &reading_from(&origin, options));
    assert!(write_out(&far, root, data.len(), tmp.0.join("out")).unwrap() == data);
    assert_eq!(loose_count(&far), loose_count(&origin));
}

#[test]
fn a_fetched_chunk_of_another_length_is_refused() {
    let tmp = TempDir::new("fetch-length");
    let origin = store_at(&tmp, "origin", &small_packs());
    let mut batch = origin.batch().unwrap();
    let chunk = batch.put(b"five!").unwrap();
    batch.commit().unwrap();
    let root = store_recipe(
        &origin,
        vec![RecipeSegment::chunk(*chunk.as_bytes(), 6).unwrap()],
    );
    let far = store_at(&tmp, "far", &reading_from(&origin, small_packs()));
    let out = tmp.0.join("out");
    let (engine, digest) = (far.engine(), root.as_bytes());
    let failure = materialize_blob(engine, digest, &out, false, Some(6), true, false).unwrap_err();
    assert_eq!(failure.code(), FormatErrorKind::SizeMismatch.as_str());
    assert!(!out.exists());
}

/// A folder of `count` small files in `dirs` folders.
fn folder_of(tmp: &TempDir, count: usize, dirs: usize) -> PathBuf {
    let folder = tmp.0.join("folder");
    for index in 0..count {
        let part = folder.join(format!("part-{}", index % dirs));
        fs::create_dir_all(&part).unwrap();
        fs::write(part.join(index.to_string()), noise(index as u64 + 1, 2000)).unwrap();
    }
    folder
}

fn collect_in(store: &Store, folder: &Path) -> Digest {
    let mut options = CollectOptions {
        chunk_threshold: Some(MIB as u64),
        ..CollectOptions::default()
    };
    let mut batch = store.batch().unwrap();
    let tree = batch.collect(folder, &mut options).unwrap().digest;
    batch.commit().unwrap();
    tree
}

/// Place `tree` from one thread, and return how many parts of packs the source was asked for.
fn place(store: &Store, tree: Digest, at: &Path) -> Result<usize> {
    let before = RANGE_READS.with(std::cell::Cell::get);
    let options = ViewOptions {
        max_workers: 1,
        ..ViewOptions::default()
    };
    store.view(tree, at, &options)?;
    Ok(RANGE_READS.with(std::cell::Cell::get) - before)
}

fn assert_same_files(one: &Path, other: &Path) {
    for entry in fs::read_dir(one).unwrap() {
        let name = entry.unwrap().file_name();
        let (one, other) = (one.join(&name), other.join(&name));
        if one.is_dir() {
            assert_same_files(&one, &other);
        } else {
            assert!(
                fs::read(&one).unwrap() == fs::read(&other).unwrap(),
                "{name:?}"
            );
        }
    }
}

#[test]
fn the_missing_files_of_a_folder_come_in_few_requests() {
    let tmp = TempDir::new("fetch-folder");
    let origin = store_at(&tmp, "origin", &StoreOptions::default());
    let folder = folder_of(&tmp, 200, 20);
    let tree = collect_in(&origin, &folder);
    let far = store_at(&tmp, "far", &reading_from(&origin, StoreOptions::default()));
    // The first folder, the folders below it, and the files. These can lie so far apart that
    // a level takes two requests.
    assert!(place(&far, tree, &tmp.0.join("view")).unwrap() <= 5);
    assert_same_files(&folder, &tmp.0.join("view"));
    assert_eq!(pack_files(&far).len(), 3);
    assert_eq!(writers_left(&far), 0);
    // Everything is here now.
    assert_eq!(place(&far, tree, &tmp.0.join("again")).unwrap(), 0);
}

#[test]
fn the_chunks_of_large_files_come_with_the_small_files() {
    let tmp = TempDir::new("fetch-mixed");
    let origin = store_at(&tmp, "origin", &StoreOptions::default());
    let folder = folder_of(&tmp, 50, 1);
    for index in 0..3 {
        let file = folder.join(format!("large-{index}"));
        fs::write(file, noise(90_000 + index, 2 * MIB)).unwrap();
    }
    let tree = collect_in(&origin, &folder);
    let far = store_at(&tmp, "far", &reading_from(&origin, StoreOptions::default()));
    // Two folders, at most three parts with recipes, and the rest.
    assert!(place(&far, tree, &tmp.0.join("view")).unwrap() <= 6);
    assert_same_files(&folder, &tmp.0.join("view"));
    assert_eq!(pack_files(&far).len(), 4);
}

#[test]
fn only_what_a_view_shows_is_fetched() {
    let tmp = TempDir::new("fetch-part");
    let origin = store_at(&tmp, "origin", &StoreOptions::default());
    let tree = collect_in(&origin, &folder_of(&tmp, 200, 20));
    let far = store_at(&tmp, "far", &reading_from(&origin, StoreOptions::default()));
    let options = ViewOptions {
        paths: Some(vec!["part-3".to_owned()]),
        ..ViewOptions::default()
    };
    far.view(tree, tmp.0.join("view"), &options).unwrap();
    // Ten files and three folders.
    assert!(total_size(&pack_files(&far)) < 30_000);
}

#[test]
fn an_update_fetches_the_new_files_together() {
    let tmp = TempDir::new("fetch-update");
    let origin = store_at(&tmp, "origin", &StoreOptions::default());
    let folder = folder_of(&tmp, 10, 1);
    let old = collect_in(&origin, &folder);
    let far = store_at(&tmp, "far", &reading_from(&origin, StoreOptions::default()));
    let at = tmp.0.join("view");
    place(&far, old, &at).unwrap();
    for index in 0..100 {
        fs::write(
            folder.join(format!("new-{index}")),
            noise(500 + index, 2000),
        )
        .unwrap();
    }
    // The pack with these files is not in the list that the store read before.
    let new = collect_in(&origin, &folder);
    let packs = pack_files(&far).len();
    far.open_view(&at)
        .unwrap()
        .update(new, None, false)
        .unwrap();
    assert_same_files(&folder, &at);
    assert!(pack_files(&far).len() <= packs + 3);
}

#[test]
fn files_packed_with_a_dictionary_or_a_base_are_fetched_together() {
    for (train_dict, auto_delta) in [(true, false), (false, true)] {
        let tmp = TempDir::new("fetch-dictionary");
        let origin = store_at(&tmp, "origin", &StoreOptions::default());
        let folder = tmp.0.join("folder");
        fs::create_dir(&folder).unwrap();
        for index in 0..100 {
            let text = format!("name = \"package-{index}\"\nversion = \"1.{index}.0\"\n");
            fs::write(folder.join(index.to_string()), text.repeat(12)).unwrap();
        }
        let tree = collect_in(&origin, &folder);
        let options = CompactOptions {
            train_dict,
            auto_delta,
            ..CompactOptions::default()
        };
        origin.compact(&options).unwrap();
        let far = store_at(&tmp, "far", &reading_from(&origin, StoreOptions::default()));
        assert!(place(&far, tree, &tmp.0.join("view")).unwrap() <= 4);
        assert_same_files(&folder, &tmp.0.join("view"));
    }
}

#[test]
fn a_damaged_file_in_a_source_is_reported_and_the_others_are_kept() {
    let tmp = TempDir::new("fetch-damaged");
    let origin = store_at(&tmp, "origin", &StoreOptions::default());
    let tree = collect_in(&origin, &folder_of(&tmp, 50, 1));
    let victim = digest_of(&noise(7, 2000), Algorithm::Sha256).unwrap();
    let (row, pack) = origin.engine().lookup_midx(victim.as_bytes()).unwrap();
    let pack = origin.root().join("objects/pack").join(pack.unwrap());
    make_writable(&pack);
    let mut bytes = fs::read(&pack).unwrap();
    let at = usize::try_from(row.offset_or_size()).unwrap() + 100;
    bytes[at] ^= 1;
    fs::write(&pack, bytes).unwrap();

    let far = store_at(&tmp, "far", &reading_from(&origin, StoreOptions::default()));
    let view = tmp.0.join("view");
    let failure = place(&far, tree, &view).unwrap_err();
    assert!(matches!(failure, StoreError::Integrity { .. }), "{failure}");
    assert!(!view.exists());
    assert!(!far.engine().has_local(victim.as_bytes()));
    let other = digest_of(&noise(8, 2000), Algorithm::Sha256).unwrap();
    assert!(far.engine().has_local(other.as_bytes()));
}

#[test]
fn a_file_above_the_pack_threshold_is_fetched_as_a_loose_file() {
    let tmp = TempDir::new("fetch-threshold");
    let origin = store_at(&tmp, "origin", &small_packs());
    let folder = tmp.0.join("folder");
    fs::create_dir(&folder).unwrap();
    for index in 0..4 {
        fs::write(folder.join(index.to_string()), noise(index + 1, 9000)).unwrap();
    }
    let tree = collect_in(&origin, &folder);
    let policy =
        StoragePolicy::new(8192, MIB as u64, 5, 3, NamespaceConfig::default(), None).unwrap();
    let options = StoreOptions {
        policy,
        ..small_packs()
    };
    let far = store_at(&tmp, "far", &reading_from(&origin, options));
    place(&far, tree, &tmp.0.join("view")).unwrap();
    assert_eq!(loose_count(&far), 4);
}

/// Save `count` objects of about 2 KB in `store`.
fn small_objects(store: &Store, count: u64) -> Vec<Digest> {
    let mut batch = store.batch().unwrap();
    let digests = (0..count)
        .map(|seed| batch.put(&noise(700 + seed, 2000)).unwrap())
        .collect();
    batch.commit().unwrap();
    digests
}

/// The number of pack parts that `work` reads.
fn parts_read(work: impl FnOnce()) -> usize {
    let before = RANGE_READS.with(std::cell::Cell::get);
    work();
    RANGE_READS.with(std::cell::Cell::get) - before
}

#[test]
fn many_objects_are_fetched_and_saved_together() {
    let tmp = TempDir::new("fetch-many");
    let origin = store_at(&tmp, "origin", &StoreOptions::default());
    let mut wanted = small_objects(&origin, 200);
    // One that is a loose file, one that is asked for twice, and one that is here already.
    let mut batch = origin.batch().unwrap();
    wanted.push(batch.put(&noise(9, 300_000)).unwrap());
    batch.commit().unwrap();
    wanted.push(wanted[3]);
    let far = store_at(&tmp, "far", &reading_from(&origin, StoreOptions::default()));
    far.get(wanted[7]).unwrap();
    let packs = pack_files(&far).len();

    assert!(parts_read(|| far.fetch_many(&wanted).unwrap()) <= 2);
    assert_eq!(pack_files(&far).len(), packs + 1);
    assert_eq!(loose_count(&far), 1);
    assert_eq!(writers_left(&far), 0);
    assert_eq!(parts_read(|| far.fetch_many(&wanted).unwrap()), 0);
    far.fetch_many(&[]).unwrap();

    drop(far);
    let alone = Store::open(tmp.0.join("far"), &StoreOptions::default()).unwrap();
    alone.fetch_many(&wanted).unwrap();
    for digest in wanted {
        assert_eq!(alone.get(digest).unwrap(), origin.get(digest).unwrap());
    }
}

#[test]
fn an_object_that_cannot_be_fetched_is_named_and_the_others_are_kept() {
    let tmp = TempDir::new("fetch-many-absent");
    let origin = store_at(&tmp, "origin", &StoreOptions::default());
    let there = small_objects(&origin, 20);
    let absent = digest_of(b"nowhere", Algorithm::Sha256).unwrap();
    let far = store_at(&tmp, "far", &reading_from(&origin, StoreOptions::default()));
    let wanted: Vec<_> = std::iter::once(absent).chain(there.clone()).collect();
    let err = far.fetch_many(&wanted).unwrap_err();
    assert!(matches!(err, StoreError::MissingObject { .. }), "{err}");
    assert!(err.to_string().contains(&absent.to_string()), "{err}");
    for digest in &there {
        assert!(far.engine().has_local(digest.as_bytes()));
    }

    // An erased object is never fetched again.
    let person = Subject::new(SubjectKind::Person, "tester").unwrap();
    far.erase(there[5], &person, "a test").unwrap();
    let err = far.fetch_many(&there).unwrap_err();
    assert!(matches!(err, StoreError::ErasedObject { .. }), "{err}");
    assert!(!far.engine().has_local(there[5].as_bytes()));
}

#[test]
fn an_object_in_a_folder_that_is_only_referred_to_stays_there() {
    let tmp = TempDir::new("fetch-many-reference");
    let origin = store_at(&tmp, "origin", &StoreOptions::default());
    let mut batch = origin.batch().unwrap();
    let loose = batch.put(&noise(10, 300_000)).unwrap();
    batch.commit().unwrap();
    let folder = FolderSource::new(origin.root(), FillPolicy::Reference);
    let options = StoreOptions {
        sources: vec![Source::Folder(folder)],
        ..StoreOptions::default()
    };
    let far = store_at(&tmp, "far", &options);
    far.fetch_many(&[loose]).unwrap();
    assert!(!far.engine().has_local(loose.as_bytes()));
    assert_eq!(far.fetch(loose, None).unwrap(), origin.path(loose).unwrap());
}

/// A lease costs a flush to the disk, and the seal lock already keeps a sweep away.
#[test]
fn one_object_is_saved_without_a_writer_lease() {
    let tmp = TempDir::new("fetch-no-lease");
    let origin = store_at(&tmp, "origin", &StoreOptions::default());
    let small = small_objects(&origin, 1)[0];
    let mut batch = origin.batch().unwrap();
    let large = batch.put(&noise(11, 300_000)).unwrap();
    batch.commit().unwrap();
    let far = store_at(&tmp, "far", &reading_from(&origin, StoreOptions::default()));
    // No lease can be written where a file has the name of their folder.
    let leases = far.root().join("index/writers");
    fs::remove_dir(&leases).unwrap();
    fs::write(&leases, "").unwrap();
    for digest in [small, large] {
        far.fetch(digest, None).unwrap();
        assert!(far.engine().has_local(digest.as_bytes()));
    }
}

#[test]
fn a_folder_is_placed_when_nothing_can_be_saved() {
    let tmp = TempDir::new("fetch-unsaved");
    let origin = store_at(&tmp, "origin", &StoreOptions::default());
    let folder = folder_of(&tmp, 30, 3);
    let tree = collect_in(&origin, &folder);
    let options = StoreOptions {
        index_lock_timeout: Duration::from_millis(1),
        ..reading_from(&origin, StoreOptions::default())
    };
    let far = store_at(&tmp, "far", &options);
    let other = Store::open(far.root(), &StoreOptions::default()).unwrap();
    let lock = other.engine().acquire_seal_lock().unwrap();
    let file = digest_of(&noise(8, 2000), Algorithm::Sha256).unwrap();
    let wanted = [file, tree].map(|digest| (*digest.as_bytes(), MIB as u64));
    fetched_group::fetch_together(far.engine(), wanted.into(), 4);
    lock.release();
    assert!(pack_files(&far).is_empty());
    assert_eq!(writers_left(&far), 0);
    place(&far, tree, &tmp.0.join("view")).unwrap();
    assert_same_files(&folder, &tmp.0.join("view"));
}

/// What a [`Flaky`] source does instead of sending a part of a pack.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
enum Fault {
    /// Half of the bytes, as from a source that does not check their number.
    CutShort,
    ServerError,
    Denied,
    Down,
}

/// A source that reads `origin`, counts the parts of packs it is asked for, and fails with
/// `fault` on those from `first` up to `last`.
struct Flaky {
    origin: LocalTier,
    asked: AtomicUsize,
    fault: Mutex<Option<(Fault, usize, usize)>>,
}

impl Flaky {
    fn new(origin: &Store, fault: Option<(Fault, usize, usize)>) -> Arc<Self> {
        Arc::new(Self {
            origin: LocalTier::new(origin.root(), DurabilityMode::Os, false),
            asked: AtomicUsize::new(0),
            fault: Mutex::new(fault),
        })
    }

    fn asked(&self) -> usize {
        self.asked.load(Ordering::Relaxed)
    }
}

impl Tier for Flaky {
    fn capabilities(&self) -> TierCapabilities {
        self.origin.capabilities()
    }

    fn get(&self, key: &str, grant: Option<&Grant>) -> Result<Vec<u8>> {
        self.origin.get(key, grant)
    }

    fn get_range(
        &self,
        key: &str,
        offset: u64,
        length: u64,
        grant: Option<&Grant>,
    ) -> Result<Vec<u8>> {
        let count = self.asked.fetch_add(1, Ordering::Relaxed) + 1;
        let fault = *self.fault.lock().unwrap();
        let fault = fault.filter(|(_, first, last)| (*first..=*last).contains(&count));
        let message = "a test".to_owned();
        match fault.map(|(fault, ..)| fault) {
            None => self.origin.get_range(key, offset, length, grant),
            Some(Fault::CutShort) => self.origin.get_range(key, offset, length / 2, grant),
            Some(Fault::ServerError) => Err(StoreError::Unreachable {
                status: Some(500),
                message,
            }),
            Some(Fault::Denied) => Err(StoreError::PolicyDenied {
                status: Some(403),
                message,
            }),
            Some(Fault::Down) => Err(StoreError::Unreachable {
                status: None,
                message,
            }),
        }
    }

    fn head(&self, key: &str, grant: Option<&Grant>) -> Result<ObjectMeta> {
        self.origin.head(key, grant)
    }

    fn list(&self, prefix: &str, grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        self.origin.list(prefix, grant)
    }

    fn put(&self, _: &str, _: &[u8], _: bool, _: Option<&Grant>) -> Result<bool> {
        unreachable!("a source is only read")
    }

    fn cas(&self, _: &str, _: Option<&[u8]>, _: &[u8], _: Option<&Grant>) -> Result<bool> {
        unreachable!("a source is only read")
    }

    fn remove(&self, _: &str, _: Option<&Grant>) -> Result<()> {
        unreachable!("a source is only read")
    }
}

/// Options of a store that reads through to `sources`, in that order.
fn reading_through(sources: &[&Arc<Flaky>]) -> StoreOptions {
    let extra_tiers = sources
        .iter()
        .map(|source| Arc::clone(source) as Arc<dyn Tier>)
        .collect();
    StoreOptions {
        extra_tiers,
        ..small_packs()
    }
}

#[test]
fn one_bad_reply_costs_only_its_own_request() {
    let tmp = TempDir::new("fetch-bad-reply");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(41, 12 * MIB);
    let root = store_chunked(&origin, &data);
    let good = Flaky::new(&origin, None);
    let far = store_at(&tmp, "good", &reading_through(&[&good]));
    assert!(write_out(&far, root, data.len(), tmp.0.join("out")).unwrap() == data);

    for fault in [Fault::CutShort, Fault::ServerError] {
        let source = Flaky::new(&origin, Some((fault, 5, 5)));
        let name = format!("{fault:?}");
        let far = store_at(&tmp, &name, &reading_through(&[&source]));
        assert!(write_out(&far, root, data.len(), tmp.0.join("again")).unwrap() == data);
        // The bad part has the chunks of one pack of a megabyte, and they are asked for alone.
        let more = source.asked() - good.asked();
        assert!(more < 40, "{fault:?}: {more} more than {}", good.asked());
    }
}

#[test]
fn a_denied_request_ends_the_checkout() {
    let tmp = TempDir::new("fetch-denied");
    let origin = store_at(&tmp, "origin", &small_packs());
    let tree = collect_in(&origin, &folder_of(&tmp, 50, 5));
    let denying = Flaky::new(&origin, Some((Fault::Denied, 2, usize::MAX)));
    let other = Flaky::new(&origin, None);
    let far = store_at(&tmp, "far", &reading_through(&[&denying, &other]));
    let view = tmp.0.join("view");
    let failure = place(&far, tree, &view).unwrap_err();
    assert!(
        matches!(failure, StoreError::PolicyDenied { .. }),
        "{failure}"
    );
    assert!(!view.exists());
    assert_eq!(other.asked(), 0);
}

#[test]
fn what_one_source_lacks_comes_from_the_next() {
    let tmp = TempDir::new("fetch-next");
    let folder = folder_of(&tmp, 60, 3);
    let some = store_at(&tmp, "some", &small_packs());
    collect_in(&some, &folder.join("part-1"));
    let all = store_at(&tmp, "all", &small_packs());
    let tree = collect_in(&all, &folder);
    let (first, second) = (Flaky::new(&some, None), Flaky::new(&all, None));
    let far = store_at(&tmp, "far", &reading_through(&[&first, &second]));
    place(&far, tree, &tmp.0.join("view")).unwrap();
    assert_same_files(&folder, &tmp.0.join("view"));
    assert!((1..=3).contains(&first.asked()), "{}", first.asked());
    assert!(second.asked() <= 8, "{}", second.asked());
}

#[test]
fn a_source_that_is_down_is_not_asked_for_each_file() {
    let tmp = TempDir::new("fetch-down");
    let origin = store_at(&tmp, "origin", &small_packs());
    let folder = folder_of(&tmp, 60, 3);
    let tree = collect_in(&origin, &folder);
    let down = Flaky::new(&origin, Some((Fault::Down, 1, usize::MAX)));
    let up = Flaky::new(&origin, None);
    let far = store_at(&tmp, "far", &reading_through(&[&down, &up]));
    place(&far, tree, &tmp.0.join("view")).unwrap();
    assert_same_files(&folder, &tmp.0.join("view"));
    assert!(down.asked() <= 3, "{}", down.asked());
}

#[test]
fn a_pack_that_is_gone_makes_the_list_be_read_again() {
    let tmp = TempDir::new("fetch-stale");
    let origin = store_at(&tmp, "origin", &small_packs());
    let folder = folder_of(&tmp, 60, 3);
    let tree = collect_in(&origin, &folder);
    let source = Flaky::new(&origin, None);
    let far = store_at(&tmp, "far", &reading_through(&[&source]));
    far.get(tree).unwrap();
    // Another pack has all objects now.
    collect_in(&origin, &folder_of(&tmp, 61, 3));
    origin.compact(&CompactOptions::default()).unwrap();
    assert_eq!(pack_files(&origin).len(), 1);
    let before = source.asked();
    place(&far, tree, &tmp.0.join("view")).unwrap();
    assert!(source.asked() - before <= 8, "{}", source.asked() - before);
}

#[test]
fn after_a_failed_save_no_group_is_fetched_for_a_while() {
    let tmp = TempDir::new("fetch-save-once");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(42, 3 * MIB);
    let root = store_chunked(&origin, &data);
    let source = Flaky::new(&origin, None);
    let options = StoreOptions {
        index_lock_timeout: Duration::from_millis(1),
        ..reading_through(&[&source])
    };
    let far = store_at(&tmp, "far", &options);
    let other = Store::open(far.root(), &small_packs()).unwrap();
    let lock = other.engine().acquire_seal_lock().unwrap();
    assert!(!far.engine().failed_to_save_lately());
    assert!(write_out(&far, root, data.len(), tmp.0.join("out")).unwrap() == data);
    assert!(far.engine().failed_to_save_lately());
    let before = source.asked();
    let wanted = [(*root.as_bytes(), MIB as u64)];
    fetched_group::fetch_together(far.engine(), wanted.into(), 1);
    assert_eq!(source.asked(), before);
    lock.release();
}
