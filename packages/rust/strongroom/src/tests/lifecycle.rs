//! Batches that run while a sweep is at a chosen point.

use super::*;
use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime};

struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Self {
        static COUNTER: AtomicU64 = AtomicU64::new(0);
        let id = COUNTER.fetch_add(1, Ordering::Relaxed);
        let pid = std::process::id();
        let dir = std::env::temp_dir().join(format!("livery-sr-life-{label}-{pid}-{id}"));
        let _ = livery_os::remove_sealed_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        Self(dir)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = livery_os::remove_sealed_all(&self.0);
    }
}

fn options() -> StoreOptions {
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    opts.namespaces = vec![Namespace::new("live", NamespaceConfig::default()).unwrap()];
    opts
}

/// Make every object in the store look an hour old.
fn age_objects(store: &Store) {
    let old = SystemTime::now() - Duration::from_secs(3600);
    let mut dirs = vec![store.root().join("objects")];
    while let Some(dir) = dirs.pop() {
        for entry in fs::read_dir(dir).unwrap() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                dirs.push(path);
                continue;
            }
            let data = fs::read(&path).unwrap();
            livery_os::remove_sealed_all(&path).unwrap();
            fs::write(&path, data).unwrap();
            let file = fs::File::options().write(true).open(&path).unwrap();
            file.set_modified(old).unwrap();
        }
    }
}

fn put(store: &Store, data: &[u8]) -> Digest {
    let mut batch = store.batch().unwrap();
    let digest = batch.put(data).unwrap();
    batch.commit().unwrap();
    digest
}

fn put_tree(store: &Store, tree: &Tree) -> Digest {
    let mut batch = store.batch().unwrap();
    let digest = batch.put_tree(tree).unwrap();
    batch.commit().unwrap();
    digest
}

/// Sweep `store`, and call `hook` when the sweep has the seal lock and has listed the
/// leases, before it looks at the refs again.
fn sweep_with_hook(store: &Store, hook: &dyn Fn()) -> SweepReport {
    let pid = u64::from(std::process::id());
    let now = store.engine().now_ns();
    let started = livery_os::process_start_time(std::process::id());
    let lease = WriterLease::new("zz-live", pid, now, "token", started).unwrap();
    let writers = store.root().join("index").join("writers");
    fs::create_dir_all(&writers).unwrap();
    fs::write(writers.join("zz-live.cbor"), lease.encode()).unwrap();
    // Each of the two scans asks once for every lease.
    let leases = fs::read_dir(&writers).unwrap().filter(|entry| {
        let path = entry.as_ref().unwrap().path();
        path.extension().is_some_and(|ext| ext == "cbor")
    });
    let last = 2 * leases.count() as u64;
    let asked = AtomicU64::new(0);
    let probe = |_pid: u64| {
        if asked.fetch_add(1, Ordering::SeqCst) + 1 == last {
            hook();
        }
        started
    };
    let report = store
        .sweep_with_probe(&SweepOptions::default(), Some(&probe))
        .unwrap();
    assert_eq!(asked.load(Ordering::SeqCst), last);
    report
}

fn commit_target(store: &Store, target: Digest) -> Result<Digest> {
    let mut batch = store.batch()?;
    batch.set_ref("t", target, BTreeMap::new(), RefExpect::Any)?;
    batch.commit_refs("live", &RefCommitOptions::default())
}

/// A file, and a tree that names it. Nothing leads to the tree, and it shares its pack with
/// an object that a ref keeps.
fn unnamed_tree(store: &Store) -> (Digest, Digest) {
    let file = put(store, b"child");
    let mut batch = store.batch().unwrap();
    let keep = batch.put(b"keep me").unwrap();
    let tree = Tree::new(vec![TreeEntry::blob("a", 5, *file.as_bytes()).unwrap()]).unwrap();
    let tree = batch.put_tree(&tree).unwrap();
    batch
        .set_ref("keep", keep, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    batch
        .commit_refs("live", &RefCommitOptions::default())
        .unwrap();
    age_objects(store);
    (file, tree)
}

#[test]
fn a_commit_fails_when_a_sweep_removed_a_file_below_the_tree_it_names() {
    let tmp = TempDir::new("below");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let (file, tree) = unnamed_tree(&store);
    let other = Store::open(tmp.0.join("s"), &options()).unwrap();
    let pending: Mutex<Option<WriteBatch<'_>>> = Mutex::new(None);
    sweep_with_hook(&store, &|| {
        let mut batch = other.batch().unwrap();
        batch
            .set_ref("t", tree, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        *pending.lock().unwrap() = Some(batch);
    });
    assert_eq!(other.state(tree).unwrap(), ObjectState::Present);
    assert_eq!(other.state(file).unwrap(), ObjectState::Absent);

    let batch = pending.lock().unwrap().take().unwrap();
    let refused = batch.commit_refs("live", &RefCommitOptions::default());
    assert_eq!(refused.unwrap_err().code(), "object_missing");
    // Trying again does not help either, until the file is back.
    assert_eq!(
        commit_target(&other, tree).unwrap_err().code(),
        "object_missing"
    );
    assert_eq!(put(&other, b"child"), file);
    commit_target(&other, tree).unwrap();
    store.sweep(&SweepOptions::default()).unwrap();
}

#[test]
fn a_damaged_list_of_unreached_objects_makes_a_commit_look_below_every_root() {
    let tmp = TempDir::new("unreached");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let (file, tree) = unnamed_tree(&store);
    sweep_with_hook(&store, &|| {});
    assert_eq!(store.state(file).unwrap(), ObjectState::Absent);
    let list = store.root().join("index").join("unreached");
    let mut raw = fs::read(&list).unwrap();
    raw[0] ^= 1;
    fs::write(&list, raw).unwrap();
    assert_eq!(
        commit_target(&store, tree).unwrap_err().code(),
        "object_missing"
    );
}

#[test]
fn a_store_with_sources_may_name_a_tree_without_its_files() {
    let tmp = TempDir::new("lazy");
    let origin = Store::create(tmp.0.join("origin"), Algorithm::Sha256, &options()).unwrap();
    drop(origin);
    let mut opts = options();
    opts.sources = vec![Source::Folder(FolderSource::new(
        tmp.0.join("origin"),
        FillPolicy::Copy,
    ))];
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &opts).unwrap();
    let (file, tree) = unnamed_tree(&store);
    sweep_with_hook(&store, &|| {});
    assert_eq!(store.state(file).unwrap(), ObjectState::Absent);
    commit_target(&store, tree).unwrap();
}

/// A tree that came without its subtree, the file of that subtree, and the subtree.
fn tree_without_subtree(store: &Store) -> (Digest, Digest, Tree) {
    let file = put(store, b"file");
    let subtree = Tree::new(vec![TreeEntry::blob("f", 4, *file.as_bytes()).unwrap()]).unwrap();
    let name = digest_of(&subtree.encode().unwrap(), Algorithm::Sha256).unwrap();
    let entry = TreeEntry::sized(EntryKind::Tree, "s", 0, *name.as_bytes()).unwrap();
    let tree = put_tree(store, &Tree::new(vec![entry]).unwrap());
    age_objects(store);
    (file, tree, subtree)
}

#[test]
fn a_subtree_that_arrives_during_a_sweep_keeps_what_it_names() {
    let tmp = TempDir::new("late");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let (file, tree, subtree) = tree_without_subtree(&store);
    let other = Store::open(tmp.0.join("s"), &options()).unwrap();
    let mut batch = other.batch().unwrap();
    batch
        .set_ref("t", tree, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    sweep_with_hook(&store, &|| {
        let raw = subtree.encode().unwrap();
        let path = loose_path(store.root(), &digest_of(&raw, Algorithm::Sha256).unwrap());
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, raw).unwrap();
    });
    assert_eq!(store.state(file).unwrap(), ObjectState::Present);
    batch
        .commit_refs("live", &RefCommitOptions::default())
        .unwrap();
}

#[test]
fn a_subtree_that_arrives_after_a_sweep_does_not_hide_the_file_that_is_gone() {
    let tmp = TempDir::new("after");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let (file, tree, subtree) = tree_without_subtree(&store);
    let other = Store::open(tmp.0.join("s"), &options()).unwrap();
    let mut batch = other.batch().unwrap();
    batch
        .set_ref("t", tree, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    sweep_with_hook(&store, &|| {});
    assert_eq!(store.state(file).unwrap(), ObjectState::Absent);
    put_tree(&store, &subtree);
    let refused = batch.commit_refs("live", &RefCommitOptions::default());
    assert_eq!(refused.unwrap_err().code(), "object_missing");
}

fn loose_path(root: &Path, digest: &Digest) -> PathBuf {
    let hex = digest.to_hex();
    let dir = root.join("objects").join("sha256");
    dir.join(&hex[..2]).join(&hex[2..])
}

#[test]
fn roots_without_a_lease_expire_after_a_day() {
    let tmp = TempDir::new("orphan");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let writers = store.root().join("index").join("writers");
    fs::create_dir_all(&writers).unwrap();
    let orphan = writers.join("killed.roots");
    fs::write(&orphan, b"part of a record").unwrap();
    assert!(store.sweep(&SweepOptions::default()).is_err());
    let old = SystemTime::now() - Duration::from_secs(25 * 3600);
    let file = fs::File::options().write(true).open(&orphan).unwrap();
    file.set_modified(old).unwrap();
    drop(file);
    store.sweep(&SweepOptions::default()).unwrap();
    assert!(!orphan.exists());
}

/// Return how often `work` asked whether the index changed, and how often it took the lock.
fn index_work(work: impl FnOnce()) -> (usize, usize) {
    INDEX_CHECKS.with(|n| n.set(0));
    SEAL_LOCKS.with(|n| n.set(0));
    work();
    (
        INDEX_CHECKS.with(std::cell::Cell::get),
        SEAL_LOCKS.with(std::cell::Cell::get),
    )
}

#[test]
fn a_packed_object_is_read_without_a_look_at_the_index_files() {
    let tmp = TempDir::new("recall");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let digest = put(&store, b"packed");
    let (checks, _) = index_work(|| {
        assert_eq!(store.get(digest).unwrap(), b"packed");
        assert_eq!(store.open_object(digest).unwrap().len(), 6);
        assert_eq!(store.state(digest).unwrap(), ObjectState::Present);
    });
    assert_eq!(checks, 0);
}

#[test]
fn a_second_handle_sees_what_the_first_one_removed() {
    let tmp = TempDir::new("recall-gone");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let swept = put(&store, b"swept");
    let erased = put(&store, b"erased");
    age_objects(&store);
    let other = Store::open(store.root(), &options()).unwrap();
    for digest in [swept, erased] {
        assert_eq!(other.state(digest).unwrap(), ObjectState::Present);
    }

    let by = Subject::new(SubjectKind::Person, "tester").unwrap();
    store.erase(erased, &by, "test").unwrap();
    store.sweep(&SweepOptions::default()).unwrap();
    assert_eq!(other.state(swept).unwrap(), ObjectState::Absent);
    assert_eq!(other.get(swept).unwrap_err().code(), "object_missing");
    assert_eq!(other.state(erased).unwrap(), ObjectState::Erased);
    assert_eq!(other.get(erased).unwrap_err().code(), "object_erased");

    // What the first handle stores later is found as well.
    let later = put(&store, b"later");
    assert_eq!(other.get(later).unwrap(), b"later");
}

#[test]
fn objects_found_as_a_group_are_kept_and_the_others_are_forgotten() {
    let tmp = TempDir::new("group");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let stored = put(&store, b"stored");
    let raw = *stored.as_bytes();
    let absent = [7; DIGEST_SIZE];
    age_objects(&store);

    let mut batch = store.batch().unwrap();
    let found = batch.record_stored([raw, absent, raw]).unwrap();
    assert_eq!(found, HashSet::from([raw]));
    store.sweep(&SweepOptions::default()).unwrap();
    assert_eq!(store.get(stored).unwrap(), b"stored");
    // The commit refuses a recorded object that is gone, and the absent one never was here.
    batch.commit().unwrap();

    let mut batch = store.batch().unwrap();
    batch.record_root_raw(absent).unwrap();
    assert!(batch.record_stored([absent]).unwrap().is_empty());
    assert_eq!(batch.commit().unwrap_err().code(), "object_missing");
}

#[test]
fn an_unchanged_folder_is_saved_with_a_fixed_number_of_locks_and_index_checks() {
    let tmp = TempDir::new("unchanged");
    let folders = [3, 150].map(|count: usize| {
        let root = tmp.0.join(format!("s{count}"));
        let store = Store::create(root, Algorithm::Sha256, &options()).unwrap();
        let folder = tmp.0.join(format!("folder{count}"));
        fs::create_dir(&folder).unwrap();
        for index in 0..count {
            fs::write(folder.join(format!("f{index:03}")), format!("file {index}")).unwrap();
        }
        (store, folder)
    });
    // The cache proves only a file that is older than the save.
    std::thread::sleep(Duration::from_millis(2100));
    let work = folders.map(|(store, folder)| {
        let save = || {
            let mut batch = store.batch().unwrap();
            let saved = batch.collect(&folder, &mut CollectOptions::new()).unwrap();
            batch.commit().unwrap();
            saved.digest
        };
        let first = save();
        let work = index_work(|| assert_eq!(save(), first));

        // Files whose objects are gone are read and stored again.
        age_objects(&store);
        store.sweep(&SweepOptions::default()).unwrap();
        let file = compute_digest_bytes(b"file 1", Algorithm::Sha256).unwrap();
        let file = Digest::from_array(Algorithm::Sha256, file).unwrap();
        assert_eq!(store.state(file).unwrap(), ObjectState::Absent);
        assert_eq!(save(), first);
        assert_eq!(store.get(file).unwrap(), b"file 1");
        work
    });
    assert_eq!(work[0], work[1]);
}

#[test]
fn what_can_be_made_again_is_not_flushed_and_a_lease_is() {
    let dir = TempDir::new("flushed");
    let mut opts = options();
    opts.durability = Some(DurabilityMode::Full);
    let store = Store::create(dir.0.join("s"), Algorithm::Sha256, &opts).unwrap();
    let tier = store.engine().local_tier().unwrap();
    for key in ["index/stat/a.cbor", "index/extracted/a"] {
        assert_eq!(tier.durability_of(key), livery_os::Durability::Os, "{key}");
    }
    for key in [
        "index/writers/a.cbor",
        "index/midx",
        "refs/main",
        "objects/pack/a.pack",
    ] {
        assert_eq!(
            tier.durability_of(key),
            livery_os::Durability::Full,
            "{key}"
        );
    }
}

/// A store whose `live` ref is a map with `count` values, of which half are needed.
fn store_with_garbage(at: &Path, count: usize) -> (Store, Vec<Digest>) {
    let store = Store::create(at, Algorithm::Sha256, &options()).unwrap();
    let digests: Vec<_> = (0..count / 20)
        .flat_map(|part| {
            let mut batch = store.batch().unwrap();
            let saved: Vec<_> = (0..20)
                .map(|index| batch.put(format!("{part} {index}").as_bytes()).unwrap())
                .collect();
            batch.commit().unwrap();
            saved
        })
        .collect();
    let entries: Vec<_> = digests
        .iter()
        .step_by(2)
        .map(|d| (d.as_bytes().to_vec(), Value::Bytes(d.as_bytes().to_vec())))
        .collect();
    let mut batch = store.batch().unwrap();
    let root = batch.build_map(MapKind::BlobMap, entries).unwrap();
    batch
        .set_ref("t", root, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    batch
        .commit_refs("live", &RefCommitOptions::default())
        .unwrap();
    age_objects(&store);
    // A new handle has nothing in memory.
    (Store::open(at, &options()).unwrap(), digests)
}

#[test]
fn a_clean_up_does_not_ask_the_file_system_about_every_object() {
    let tmp = TempDir::new("calls");
    let [fewer, more] = [1000, 3000].map(|count| {
        let (store, digests) = store_with_garbage(&tmp.0.join(format!("s{count}")), count);
        for calls in [&INDEX_CHECKS, &ERASED_CHECKS, &PACK_OPENS] {
            calls.with(|n| n.set(0));
        }
        let with = CompactOptions {
            live_digests: Some(store.sweep(&SweepOptions::default()).unwrap().live_digests),
            ..CompactOptions::default()
        };
        store.compact(&with).unwrap();
        let calls = [&INDEX_CHECKS, &ERASED_CHECKS, &PACK_OPENS]
            .map(|calls| calls.with(std::cell::Cell::get));
        let states: Vec<_> = digests[..2]
            .iter()
            .map(|d| store.state(*d).unwrap())
            .collect();
        assert_eq!(states, [ObjectState::Present, ObjectState::Absent]);
        calls
    });
    // The number of packs grew from 50 to 150, and the number of objects by 2,000.
    assert!(more[0] - fewer[0] < 300, "index checks: {fewer:?} {more:?}");
    assert!(
        more[1] - fewer[1] < 1000,
        "erased checks: {fewer:?} {more:?}"
    );
    assert!(more[2] - fewer[2] < 300, "pack opens: {fewer:?} {more:?}");
}

/// Digests that start with the same byte.
fn in_one_folder(count: u8) -> Vec<[u8; DIGEST_SIZE]> {
    (0..count)
        .map(|index| {
            let mut digest = [index; DIGEST_SIZE];
            digest[0] = 0xAB;
            digest
        })
        .collect()
}

fn erase(store: &Store, raw: [u8; DIGEST_SIZE]) {
    let by = Subject::new(SubjectKind::Person, "tester").unwrap();
    let digest = Digest::from_bytes(Algorithm::Sha256, &raw).unwrap();
    store.erase(digest, &by, "test").unwrap();
}

#[test]
fn erased_objects_are_found_one_by_one_and_from_a_list() {
    let tmp = TempDir::new("erased");
    let on_disk = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let memory: std::sync::Arc<dyn Tier> = std::sync::Arc::new(MemoryTier::new());
    let in_memory = Store::create_in(memory, Algorithm::Sha256, &options()).unwrap();
    for (store, asks) in [(on_disk, 2), (in_memory, 8)] {
        let digests = in_one_folder(8);
        let before = store.engine().erased_objects();
        assert!(digests.iter().all(|d| !before.has(d)));
        for erased in digests.iter().step_by(2) {
            erase(&store, *erased);
        }
        ERASED_CHECKS.with(|n| n.set(0));
        let erased = store.engine().erased_objects();
        let found: Vec<_> = digests.iter().map(|d| erased.has(d)).collect();
        assert_eq!(found, [true, false].repeat(4));
        assert_eq!(ERASED_CHECKS.with(std::cell::Cell::get), asks);
    }
}

#[test]
fn a_folder_that_cannot_be_listed_is_asked_for_each_object() {
    let tmp = TempDir::new("unlisted");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let objects = store.root().join("objects").join("sha256");
    fs::create_dir_all(&objects).unwrap();
    fs::write(objects.join("ab"), b"not a folder").unwrap();
    ERASED_CHECKS.with(|n| n.set(0));
    let erased = store.engine().erased_objects();
    assert!(in_one_folder(8).iter().all(|d| !erased.has(d)));
    assert_eq!(ERASED_CHECKS.with(std::cell::Cell::get), 8);
}

#[test]
fn an_object_erased_during_a_walk_is_left_out_and_a_missing_one_is_refused() {
    let tmp = TempDir::new("erased-late");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let engine = store.engine();
    let tree = put_tree(&store, &Tree::new(Vec::new()).unwrap());
    let roots = [(*tree.as_bytes(), WalkTag::Directory)];
    let erased = engine.erased_objects();
    // Two others in its folder, so that the third question lists it.
    for last in 0..3 {
        let mut asked = *tree.as_bytes();
        asked[DIGEST_SIZE - 1] = last;
        assert!(!erased.has(&asked));
    }
    let walk = |roots: &[([u8; DIGEST_SIZE], WalkTag)]| {
        walk_reachable_into(
            engine,
            &erased,
            roots,
            &std::collections::BTreeSet::new(),
            None,
            MissingNodes::Refuse,
            &mut None,
            &mut std::collections::BTreeSet::new(),
            &mut HashSet::new(),
            &mut WalkEnds::default(),
        )
    };
    walk(&roots).unwrap();
    erase(&store, *tree.as_bytes());
    assert!(!erased.has(tree.as_bytes()), "the list is from before");
    walk(&roots).unwrap();
    let missing = [([9; DIGEST_SIZE], WalkTag::Directory)];
    assert_eq!(walk(&missing).unwrap_err().code(), "object_missing");
}

/// A stored map of `kind` whose values are `count` stored objects. Nothing leads to it, and
/// its nodes share a pack with an object that a ref keeps.
fn unnamed_map(store: &Store, kind: MapKind, count: usize) -> (Digest, Vec<Digest>) {
    let mut batch = store.batch().unwrap();
    let values: Vec<_> = (0..count)
        .map(|index| batch.put(format!("value {index}").as_bytes()).unwrap())
        .collect();
    batch.commit().unwrap();
    let mut batch = store.batch().unwrap();
    let keep = batch.put(b"keep me").unwrap();
    let entries: Vec<_> = values.iter().enumerate().map(entry_of).collect();
    let root = batch.build_map(kind, entries).unwrap();
    batch
        .set_ref("keep", keep, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    batch
        .commit_refs("live", &RefCommitOptions::default())
        .unwrap();
    age_objects(store);
    (root, values)
}

fn entry_of((index, value): (usize, &Digest)) -> (Vec<u8>, Value) {
    (
        format!("key {index:05}").into_bytes(),
        Value::Bytes(value.as_bytes().to_vec()),
    )
}

/// Change one key of the map `root`, and queue a ref to the result.
fn edit_one(batch: &mut WriteBatch<'_>, root: Digest, kind: MapKind) -> Digest {
    let value = batch.put(b"another value").unwrap();
    let (key, value) = entry_of((7, &value));
    let edited = batch
        .edit_map(Some(root), kind, &[MapMutation::Set { key, value }])
        .unwrap();
    batch
        .set_ref("t", edited, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    edited
}

/// How many objects the open batches of `store` have recorded.
fn recorded(store: &Store) -> usize {
    fs::read_dir(store.root().join("index").join("writers"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "roots"))
        .map(|path| fs::read(path).unwrap().len() / DIGEST_SIZE)
        .sum()
}

#[test]
fn an_edit_records_the_old_map_and_a_sweep_keeps_what_it_names() {
    let tmp = TempDir::new("edit");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let (root, values) = unnamed_map(&store, MapKind::BlobMap, 2000);
    let other = Store::open(tmp.0.join("s"), &options()).unwrap();
    let mut batch = other.batch().unwrap();
    let edited = edit_one(&mut batch, root, MapKind::BlobMap);
    edit_one(&mut batch, edited, MapKind::BlobMap);
    assert_eq!(recorded(&store), 1);
    store.sweep(&SweepOptions::default()).unwrap();
    batch
        .commit_refs("live", &RefCommitOptions::default())
        .unwrap();
    store.sweep(&SweepOptions::default()).unwrap();
    for value in values.iter().enumerate().filter(|(index, _)| *index != 7) {
        assert_eq!(store.state(*value.1).unwrap(), ObjectState::Present);
    }
}

#[test]
fn a_commit_fails_when_a_sweep_removed_a_value_of_the_map_it_edited() {
    let tmp = TempDir::new("edit-late");
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let (root, values) = unnamed_map(&store, MapKind::BlobMap, 2000);
    let other = Store::open(tmp.0.join("s"), &options()).unwrap();
    let pending: Mutex<Option<WriteBatch<'_>>> = Mutex::new(None);
    sweep_with_hook(&store, &|| {
        let mut batch = other.batch().unwrap();
        // The sweep has the lock that `edit_map` takes to check the root.
        batch.record_root_raw(*root.as_bytes()).unwrap();
        *pending.lock().unwrap() = Some(batch);
    });
    assert_eq!(other.state(root).unwrap(), ObjectState::Present);
    assert_eq!(other.state(values[0]).unwrap(), ObjectState::Absent);
    let mut batch = pending.lock().unwrap().take().unwrap();
    edit_one(&mut batch, root, MapKind::BlobMap);
    let refused = batch.commit_refs("live", &RefCommitOptions::default());
    assert_eq!(refused.unwrap_err().code(), "object_missing");
}

#[test]
fn an_edit_records_each_value_that_a_sweep_does_not_find_through_the_old_map() {
    let tmp = TempDir::new("edit-each");
    // A sweep does not follow the values of a generic map.
    let store = Store::create(tmp.0.join("s"), Algorithm::Sha256, &options()).unwrap();
    let (root, values) = unnamed_map(&store, MapKind::Generic, 20);
    let mut batch = store.batch().unwrap();
    edit_one(&mut batch, root, MapKind::Generic);
    assert_eq!(recorded(&store), values.len());
    drop(batch);

    // It does not look into a map that was saved as a blob.
    let blobs = Store::create(tmp.0.join("b"), Algorithm::Sha256, &options()).unwrap();
    let (root, _) = unnamed_map(&store, MapKind::BlobMap, 20);
    for value in &values {
        put(&blobs, &store.get(*value).unwrap());
    }
    assert_eq!(put(&blobs, &store.get(root).unwrap()), root);
    age_objects(&blobs);
    let other = Store::open(blobs.root(), &options()).unwrap();
    let mut batch = other.batch().unwrap();
    edit_one(&mut batch, root, MapKind::BlobMap);
    assert_eq!(recorded(&blobs), values.len());
    blobs.sweep(&SweepOptions::default()).unwrap();
    batch
        .commit_refs("live", &RefCommitOptions::default())
        .unwrap();
    assert_eq!(blobs.state(values[0]).unwrap(), ObjectState::Present);
}
