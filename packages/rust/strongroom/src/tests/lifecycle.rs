//! Batches that run while a sweep is at a chosen point.

use super::*;
use std::collections::BTreeMap;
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
