//! The index stays true to the objects on disk when a writer dies part way through a write
//! and when several handles write to one store.

#![cfg(feature = "fs")]

use std::collections::BTreeMap;
use std::fs;
use std::io::Write as _;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime};

use livery_os::{LockFile, LockOptions, remove_sealed_all};
use livery_strongroom::{
    Algorithm, CompactOptions, Digest, DurabilityMode, ExportOptions, FillPolicy, FolderSource,
    Grant, HistoryMode, MemoryTier, MergeMode, MutationMode, Namespace, NamespaceConfig,
    ObjectMeta, ObjectState, Profile, RefCommitOptions, RefExpect, Result, Source, StatusOptions,
    StoragePolicy, Store, StoreOptions, Subject, SubjectKind, SweepOptions, Tier, TierCapabilities,
    Tree, TreeEntry, Version, ViewOptions,
};

static TMP_COUNTER: AtomicU64 = AtomicU64::new(1);

struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Self {
        let id = TMP_COUNTER.fetch_add(1, Ordering::Relaxed);
        let dir =
            std::env::temp_dir().join(format!("livery-sr-idx-{label}-{}-{id}", std::process::id()));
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

fn options() -> StoreOptions {
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    opts.namespaces = vec![Namespace::new("live", NamespaceConfig::default()).unwrap()];
    opts
}

fn commit_ref(store: &Store, key: &str, data: &[u8]) -> Digest {
    let mut b = store.batch().unwrap();
    let d = b.put(data).unwrap();
    b.set_ref(key, d, BTreeMap::new(), RefExpect::Any).unwrap();
    b.commit_refs("live", &RefCommitOptions::default()).unwrap();
    d
}

/// Leave the start of a record at the end of `log`, as a writer that died does.
fn tear(log: &Path) {
    let mut f = fs::OpenOptions::new().append(true).open(log).unwrap();
    f.write_all(&[1, 0, 69, b'a', b'b']).unwrap();
}

#[test]
fn commits_after_a_partial_midx_log_record_are_visible_to_other_handles() {
    let tmp = TempDir::new("torn-midx");
    let root = tmp.path().join("store");
    let first = Store::create(&root, Algorithm::Sha256, &options()).unwrap();
    let one = commit_ref(&first, "one", b"first");
    drop(first);
    tear(&root.join("index/midx.log"));

    let writer = Store::open(&root, &options()).unwrap();
    let two = commit_ref(&writer, "two", b"second");

    let other = Store::open(&root, &options()).unwrap();
    assert_eq!(other.get(one).unwrap(), b"first");
    assert_eq!(other.get(two).unwrap(), b"second");
    assert_eq!(other.refs("live", None).unwrap().len(), 2);
    let report = other.sweep(&SweepOptions::default()).unwrap();
    assert!(report.reclaimed_digests.is_empty());
    commit_ref(&other, "three", b"third");
}

#[test]
fn versions_after_a_partial_dag_log_record_keep_their_ancestry() {
    let tmp = TempDir::new("torn-dag");
    let root = tmp.path().join("store");
    let store = Store::create(&root, Algorithm::Sha256, &options()).unwrap();
    let mut b = store.batch().unwrap();
    let tree = b.put_tree(&Tree::new(vec![]).unwrap()).unwrap();
    b.commit().unwrap();
    let commit = |store: &Store, parents: Vec<Digest>| {
        let raw = parents.iter().map(|d| *d.as_bytes()).collect();
        let v = Version::new(*tree.as_bytes(), raw, BTreeMap::new(), None, vec![]).unwrap();
        let mut b = store.batch().unwrap();
        let d = b.put_version(&v).unwrap();
        b.commit().unwrap();
        d
    };
    let v1 = commit(&store, vec![]);
    let v2 = commit(&store, vec![v1]);
    drop(store);
    let log = root.join("index/dag.log");
    assert!(log.is_file(), "the second version goes to the log");
    tear(&log);

    let writer = Store::open(&root, &options()).unwrap();
    let v3 = commit(&writer, vec![v2]);
    let v4 = commit(&writer, vec![v3]);

    let raw = fs::read(&log).unwrap();
    assert!(
        !raw.windows(5).any(|w| w == [1, 0, 69, b'a', b'b']),
        "the partial record is cut off before the next append"
    );
    let other = Store::open(&root, &options()).unwrap();
    assert_eq!(other.merge_base(v4, v2).unwrap(), [v2]);
}

type Hook = Box<dyn FnOnce() + Send>;

/// A [`MemoryTier`] that can run a hook once, at the first operation that matches.
struct HookedTier {
    inner: Arc<MemoryTier>,
    armed: Mutex<Option<(&'static str, &'static str, usize, Hook)>>,
}

impl HookedTier {
    fn new(inner: Arc<MemoryTier>) -> Arc<Self> {
        Arc::new(Self {
            inner,
            armed: Mutex::new(None),
        })
    }

    /// Run `hook` at the `nth` operation `op` on a key that contains `part`: before a
    /// `"put"` or `"remove"`, after a `"get"`.
    fn arm(&self, op: &'static str, part: &'static str, nth: usize, hook: Hook) {
        *self.armed.lock().unwrap() = Some((op, part, nth, hook));
    }

    fn fired(&self) -> bool {
        self.armed.lock().unwrap().is_none()
    }

    fn reached(&self, op: &str, key: &str) {
        let hook = {
            let mut armed = self.armed.lock().unwrap();
            match armed.as_mut() {
                Some((want, part, nth, _)) if *want == op && key.contains(*part) => {
                    *nth -= 1;
                    if *nth > 0 {
                        return;
                    }
                }
                _ => return,
            }
            armed.take()
        };
        if let Some((_, _, _, run)) = hook {
            run();
        }
    }
}

impl Tier for HookedTier {
    fn capabilities(&self) -> TierCapabilities {
        self.inner.capabilities()
    }
    fn get(&self, key: &str, grant: Option<&Grant>) -> Result<Vec<u8>> {
        let out = self.inner.get(key, grant);
        self.reached("get", key);
        out
    }
    fn get_range(&self, key: &str, at: u64, len: u64, grant: Option<&Grant>) -> Result<Vec<u8>> {
        self.inner.get_range(key, at, len, grant)
    }
    fn head(&self, key: &str, grant: Option<&Grant>) -> Result<ObjectMeta> {
        self.inner.head(key, grant)
    }
    fn list(&self, prefix: &str, grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        self.inner.list(prefix, grant)
    }
    fn put(&self, key: &str, data: &[u8], absent: bool, grant: Option<&Grant>) -> Result<bool> {
        self.reached("put", key);
        self.inner.put(key, data, absent, grant)
    }
    fn cas(
        &self,
        key: &str,
        expected: Option<&[u8]>,
        data: &[u8],
        grant: Option<&Grant>,
    ) -> Result<bool> {
        self.inner.cas(key, expected, data, grant)
    }
    fn remove(&self, key: &str, grant: Option<&Grant>) -> Result<()> {
        self.reached("remove", key);
        self.inner.remove(key, grant)
    }
}

/// Two handles on one in-memory store. The first one's tier can run a hook.
fn hooked_pair(opts: &StoreOptions) -> (Arc<HookedTier>, Store, Arc<Store>) {
    let memory = Arc::new(MemoryTier::new());
    let other = Store::create_in(
        Arc::clone(&memory) as Arc<dyn Tier>,
        Algorithm::Sha256,
        opts,
    )
    .unwrap();
    let hooked = HookedTier::new(memory);
    let store = Store::open_in(Arc::clone(&hooked) as Arc<dyn Tier>, opts).unwrap();
    (hooked, store, Arc::new(other))
}

#[test]
fn a_commit_during_an_index_read_is_not_hidden_from_that_handle() {
    let (hooked, reader, writer) = hooked_pair(&options());
    commit_ref(&writer, "one", b"first");
    assert_eq!(reader.refs("live", None).unwrap().len(), 1);

    // The reader's copy of the index is out of date, so its next lookup reads the files,
    // and a third commit lands in the middle of that.
    let two = commit_ref(&writer, "two", b"second");
    let during = Arc::new(Mutex::new(None));
    let slot = Arc::clone(&during);
    hooked.arm(
        "get",
        "index/midx.log",
        1,
        Box::new(move || {
            *slot.lock().unwrap() = Some(commit_ref(&writer, "three", b"third"));
        }),
    );

    assert_eq!(reader.get(two).unwrap(), b"second");
    let three = during.lock().unwrap().expect("the hook ran");
    assert_eq!(reader.get(three).unwrap(), b"third");
}

/// Sweep options under which the age of an object protects nothing.
fn sweep_ignoring_age() -> SweepOptions {
    let mut opts = SweepOptions::default();
    opts.grace_ns = -60_000_000_000;
    opts
}

/// Options under which every object is stored loose.
fn loose_options() -> StoreOptions {
    let mut opts = options();
    opts.policy = StoragePolicy::new(0, 1 << 20, 5, 3, NamespaceConfig::default(), None).unwrap();
    opts
}

fn put(store: &Store, data: &[u8]) -> Digest {
    let mut b = store.batch().unwrap();
    let d = b.put(data).unwrap();
    b.commit().unwrap();
    d
}

fn tree_of(name: &str, blob: Digest, len: usize) -> Tree {
    Tree::new(vec![
        TreeEntry::blob(name, len as u64, *blob.as_bytes()).unwrap(),
    ])
    .unwrap()
}

fn set_ref(store: &Store, key: &str, target: Digest) -> Result<Digest> {
    let mut b = store.batch().unwrap();
    b.set_ref(key, target, BTreeMap::new(), RefExpect::Any)?;
    b.commit_refs("live", &RefCommitOptions::default())
}

#[test]
fn a_commit_fails_when_a_sweep_took_the_object_it_points_at() {
    let (hooked, store, other) = hooked_pair(&options());
    commit_ref(&other, "base", b"base");
    let unnamed = put(&other, b"nothing names this yet");

    // The sweep runs after the batch has seen the object and before it has written down
    // that it needs it.
    let sweeper = Arc::clone(&other);
    let mut b = store.batch().unwrap();
    b.set_ref("late", unnamed, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    hooked.arm(
        "put",
        ".roots",
        1,
        Box::new(move || {
            let report = sweeper.sweep(&sweep_ignoring_age()).unwrap();
            assert!(report.reclaimed_digests.contains(&unnamed));
        }),
    );
    let err = b
        .commit_refs("live", &RefCommitOptions::default())
        .unwrap_err();
    assert!(hooked.fired());
    assert_eq!(err.code(), "object_missing");
    assert_eq!(other.refs("live", None).unwrap().len(), 1);
}

#[test]
fn a_sweep_keeps_what_a_staged_tree_names() {
    let tmp = TempDir::new("staged-tree");
    let store = Store::create(tmp.path().join("s"), Algorithm::Sha256, &options()).unwrap();
    let blob = put(&store, b"payload");
    let other = Store::open(tmp.path().join("s"), &options()).unwrap();

    let mut b = store.batch().unwrap();
    let tree = b.put_tree(&tree_of("f", blob, 7)).unwrap();
    b.set_ref("t", tree, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    other.sweep(&sweep_ignoring_age()).unwrap();
    b.commit_refs("live", &RefCommitOptions::default()).unwrap();

    assert_eq!(store.get(blob).unwrap(), b"payload");
    other.sweep(&sweep_ignoring_age()).unwrap();
    assert_eq!(other.get(blob).unwrap(), b"payload");
}

#[test]
fn a_lost_index_does_not_make_sweep_forget_what_loose_trees_name() {
    let tmp = TempDir::new("rebuilt");
    let root = tmp.path().join("s");
    let store = Store::create(&root, Algorithm::Sha256, &loose_options()).unwrap();
    let blob = put(&store, b"payload");
    let mut b = store.batch().unwrap();
    let tree = b.put_tree(&tree_of("f", blob, 7)).unwrap();
    b.commit().unwrap();
    set_ref(&store, "t", tree).unwrap();
    drop(store);
    remove_sealed_all(root.join("index")).unwrap();

    let store = Store::open(&root, &loose_options()).unwrap();
    store.sweep(&sweep_ignoring_age()).unwrap();
    assert_eq!(store.get(blob).unwrap(), b"payload");
}

#[test]
fn bytes_stored_as_a_blob_and_then_as_a_tree_count_as_a_tree() {
    for opts in [options(), loose_options()] {
        let tmp = TempDir::new("relabel");
        let root = tmp.path().join("s");
        let store = Store::create(&root, Algorithm::Sha256, &opts).unwrap();
        let blob = put(&store, b"payload");
        let tree = tree_of("f", blob, 7);
        let as_blob = put(&store, &tree.encode().unwrap());
        let mut b = store.batch().unwrap();
        let as_tree = b.put_tree(&tree).unwrap();
        b.commit().unwrap();
        assert_eq!(as_blob, as_tree);
        set_ref(&store, "t", as_tree).unwrap();

        let report = store.sweep(&sweep_ignoring_age()).unwrap();
        assert!(report.live_digests.contains(&blob));
        // The label survives a compaction and the loss of the index.
        let mut copts = CompactOptions::default();
        copts.live_digests = Some(report.live_digests);
        store.compact(&copts).unwrap();
        drop(store);
        remove_sealed_all(root.join("index")).unwrap();
        let store = Store::open(&root, &opts).unwrap();
        store.sweep(&sweep_ignoring_age()).unwrap();
        assert_eq!(store.get(blob).unwrap(), b"payload");
    }
}

#[test]
fn a_tree_that_arrives_labelled_as_a_blob_keeps_what_it_names() {
    // From a pack: the sender stored the tree's bytes with `put`.
    let sender = Store::create_in(
        Arc::new(MemoryTier::new()) as Arc<dyn Tier>,
        Algorithm::Sha256,
        &options(),
    )
    .unwrap();
    let blob = put(&sender, b"payload");
    let tree = put(&sender, &tree_of("f", blob, 7).encode().unwrap());
    let pack = sender
        .export_pack(&[blob, tree], &[], &ExportOptions::default())
        .unwrap();

    // From the loose files of a source.
    let tmp = TempDir::new("arrives");
    let origin_root = tmp.path().join("origin");
    let origin = Store::create(&origin_root, Algorithm::Sha256, &loose_options()).unwrap();
    let loose_blob = put(&origin, b"payload");
    let mut b = origin.batch().unwrap();
    let loose_tree = b.put_tree(&tree_of("f", loose_blob, 7)).unwrap();
    b.commit().unwrap();
    let mut with_source = options();
    with_source.sources = vec![Source::Folder(FolderSource::new(
        &origin_root,
        FillPolicy::Copy,
    ))];

    for (name, opts) in [("import", options()), ("fetch", with_source)] {
        let store = Store::create(tmp.path().join(name), Algorithm::Sha256, &opts).unwrap();
        if name == "import" {
            store.import_pack(&pack).unwrap();
        } else {
            store.get(loose_blob).unwrap();
            store.get(loose_tree).unwrap();
        }
        set_ref(&store, "t", tree).unwrap();
        let report = store.sweep(&sweep_ignoring_age()).unwrap();
        assert!(report.live_digests.contains(&blob), "{name}");
        assert_eq!(store.state(blob).unwrap(), ObjectState::Present, "{name}");
    }
}

#[cfg(feature = "zstd")]
#[test]
fn compact_keeps_a_delta_target_whose_base_is_erased_meanwhile() {
    let (hooked, store, other) = hooked_pair(&options());
    let mut state = 7u64;
    let base: Vec<u8> = (0..40_000)
        .map(|_| {
            state = state
                .wrapping_mul(6_364_136_223_846_793_005)
                .wrapping_add(1);
            (state >> 33) as u8
        })
        .collect();
    let mut target = base.clone();
    target[100] ^= 1;
    let base_d = put(&other, &base);
    let target_d = put(&other, &target);
    set_ref(&other, "keep", target_d).unwrap();

    // Compact reads the packs in name order. Erase the base while it reads the last one,
    // so the base must be in an earlier one.
    let base_pack = other.stat(base_d).unwrap().pack_name().unwrap().to_owned();
    let pack_keys = || -> Vec<String> {
        let mut keys: Vec<String> = store
            .tier()
            .list("objects/pack/", None)
            .unwrap()
            .iter()
            .map(|m| m.key().to_owned())
            .filter(|k| k.ends_with(".pack"))
            .collect();
        keys.sort();
        keys
    };
    let mut filler = 0u32;
    while pack_keys().last().unwrap().ends_with(&base_pack) {
        put(&other, &filler.to_be_bytes());
        filler += 1;
    }
    let packs = pack_keys().len();
    let eraser = Arc::clone(&other);
    hooked.arm(
        "get",
        ".pack",
        packs,
        Box::new(move || {
            let by = Subject::new(SubjectKind::Code, format!("sha256:{}", "0".repeat(64))).unwrap();
            eraser.erase(base_d, &by, "asked to").unwrap();
        }),
    );
    let mut opts = CompactOptions::default();
    opts.delta_pairs.insert(target_d, base_d);
    store.compact(&opts).unwrap();

    assert!(hooked.fired());
    let fresh = Store::open_in(Arc::clone(&hooked) as Arc<dyn Tier>, &options()).unwrap();
    assert_eq!(fresh.get(target_d).unwrap(), target);
    assert_eq!(fresh.state(base_d).unwrap(), ObjectState::Erased);
}

#[test]
fn a_sweep_during_a_checkout_keeps_the_objects_of_the_new_view() {
    let tmp = TempDir::new("checkout");
    let root = tmp.path().join("s");
    let far = Arc::new(MemoryTier::new());
    let origin = Store::create_in(
        Arc::clone(&far) as Arc<dyn Tier>,
        Algorithm::Sha256,
        &options(),
    )
    .unwrap();
    let remote = put(&origin, b"remote");

    let hooked = HookedTier::new(far);
    let mut opts = options();
    opts.extra_tiers = vec![Arc::clone(&hooked) as Arc<dyn Tier>];
    let store = Store::create(&root, Algorithm::Sha256, &opts).unwrap();
    let mut b = store.batch().unwrap();
    let local = b.put(b"local").unwrap();
    let tree = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("a", 5, *local.as_bytes()).unwrap(),
                TreeEntry::blob("b", 6, *remote.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    b.commit().unwrap();

    // The checkout asks the source for `b`, and a sweep runs before it gets an answer.
    hooked.arm(
        "get",
        "objects/",
        1,
        Box::new(move || {
            let sweeper = Store::open(&root, &options()).unwrap();
            sweeper.sweep(&sweep_ignoring_age()).unwrap();
        }),
    );
    let at = tmp.path().join("work");
    let mut vopts = ViewOptions::default();
    vopts.max_workers = 1;
    let (view, _) = store.view(tree, &at, &vopts).unwrap();
    assert!(hooked.fired());
    assert_eq!(fs::read(at.join("b")).unwrap(), b"remote");
    assert!(
        view.status(&mut StatusOptions::default())
            .unwrap()
            .is_clean()
    );
    store.sweep(&sweep_ignoring_age()).unwrap();
    assert_eq!(store.state(local).unwrap(), ObjectState::Present);
}

#[test]
fn a_read_through_a_source_succeeds_when_the_bytes_cannot_be_saved() {
    let tmp = TempDir::new("unsaved");
    let origin_root = tmp.path().join("origin");
    let origin = Store::create(&origin_root, Algorithm::Sha256, &options()).unwrap();
    let blob = put(&origin, b"payload");
    let mut opts = options();
    opts.index_lock_timeout = Duration::from_millis(50);
    opts.sources = vec![Source::Folder(FolderSource::new(
        &origin_root,
        FillPolicy::Copy,
    ))];
    let store = Store::create(tmp.path().join("s"), Algorithm::Sha256, &opts).unwrap();

    let held = LockFile::acquire(
        store.root().join("index/seal.lock"),
        &LockOptions::default(),
    );
    assert_eq!(store.get(blob).unwrap(), b"payload");
    // `fetch` promises a path in this store, so it must not hide that there is none.
    assert!(store.fetch(blob, None).is_err());
    assert_eq!(store.state(blob).unwrap(), ObjectState::Absent);
    drop(held);
    store.fetch(blob, None).unwrap();
    assert_eq!(store.state(blob).unwrap(), ObjectState::Present);
}

#[test]
fn a_sweep_keeps_only_the_history_cuts_that_still_end_a_history() {
    for name in ["short".to_owned(), "n".repeat(100)] {
        let tmp = TempDir::new("cuts");
        let config = NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::Conflict,
            HistoryMode::Window,
            Some(2),
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap();
        let mut opts = options();
        opts.namespaces = vec![Namespace::new(&name, config).unwrap()];
        let store = Store::create(tmp.path().join("s"), Algorithm::Sha256, &opts).unwrap();
        let cuts = || {
            fs::read_dir(store.root().join("index/pruned"))
                .unwrap()
                .count()
        };
        let commit = |n: u8| {
            let mut b = store.batch().unwrap();
            let d = b.put(&[n; 20]).unwrap();
            b.set_ref("k", d, BTreeMap::new(), RefExpect::Any).unwrap();
            b.commit_refs(&name, &RefCommitOptions::default()).unwrap();
        };
        for n in 0..8 {
            commit(n);
        }
        assert!(cuts() > 1);
        let before = store.namespace_history(&name, None).unwrap();

        store.sweep(&sweep_ignoring_age()).unwrap();
        assert_eq!(cuts(), 1);
        assert_eq!(store.namespace_history(&name, None).unwrap(), before);
        commit(8);
        store.sweep(&sweep_ignoring_age()).unwrap();
        assert_eq!(cuts(), 1);
        assert_eq!(
            store.namespace_history(&name, None).unwrap().len(),
            before.len()
        );
    }
}

#[test]
fn a_sweep_removes_the_staging_files_of_killed_writers() {
    let tmp = TempDir::new("staging");
    let store = Store::create(tmp.path().join("s"), Algorithm::Sha256, &options()).unwrap();
    put(&store, b"payload");
    let stage = |rel: &str, age: Duration| {
        let path = store.root().join(rel);
        let file = fs::File::create(&path).unwrap();
        file.set_modified(SystemTime::now() - age).unwrap();
        path
    };
    let day = Duration::from_secs(24 * 60 * 60);
    let old = [
        stage("index/writers/.stage-gone-0.part", day * 2),
        stage("objects/pack/.x.pack.1.2.part", day * 2),
    ];
    let recent = stage("index/writers/.stage-busy-0.part", day / 2);

    store.sweep(&SweepOptions::default()).unwrap();
    assert!(old.iter().all(|p| !p.exists()));
    assert!(recent.exists());
}

#[test]
fn erase_reads_only_the_packs_that_have_the_object() {
    let (hooked, store, _) = hooked_pair(&options());
    let erased = put(&store, b"to erase");
    put(&store, b"another pack");
    let other_pack = store
        .tier()
        .list("objects/pack/", None)
        .unwrap()
        .into_iter()
        .map(|m| m.key().to_owned())
        .filter(|key| key.ends_with(".pack"))
        .find(|key| {
            let raw = store.tier().get(key, None).unwrap();
            raw.windows(12).any(|w| w == b"another pack")
        })
        .unwrap();
    hooked.arm("get", other_pack.leak(), 1, Box::new(|| {}));
    let by = Subject::new(SubjectKind::Person, "tester").unwrap();
    store.erase(erased, &by, "test").unwrap();
    assert!(!hooked.fired());
}

#[test]
fn erase_keeps_the_newest_label_of_the_other_objects_in_a_pack() {
    let (_, store, _) = hooked_pair(&options());
    let blob = put(&store, b"payload");
    let tree = tree_of("f", blob, 7);
    let mut b = store.batch().unwrap();
    let erased = b.put(b"to erase").unwrap();
    let as_blob = b.put(&tree.encode().unwrap()).unwrap();
    b.commit().unwrap();
    let mut b = store.batch().unwrap();
    assert_eq!(b.put_tree(&tree).unwrap(), as_blob);
    b.commit().unwrap();
    set_ref(&store, "t", as_blob).unwrap();

    let by = Subject::new(SubjectKind::Person, "tester").unwrap();
    store.erase(erased, &by, "test").unwrap();
    store.sweep(&sweep_ignoring_age()).unwrap();
    assert_eq!(store.get(blob).unwrap(), b"payload");
}

#[test]
fn compact_leaves_packs_alone_that_are_compact_already() {
    let mut opts = options();
    opts.policy =
        StoragePolicy::new(64 << 10, 256 << 10, 5, 3, NamespaceConfig::default(), None).unwrap();
    let (hooked, store, _) = hooked_pair(&opts);
    let mut state = 1u64;
    for _ in 0..100 {
        let noise: Vec<u8> = std::iter::repeat_with(|| {
            state = state
                .wrapping_mul(6_364_136_223_846_793_005)
                .wrapping_add(1);
            (state >> 56) as u8
        })
        .take(10_000)
        .collect();
        put(&store, &noise);
    }
    let first = store.compact(&CompactOptions::default()).unwrap();
    assert!(first.packs_before == 100 && first.packs_after > 2);

    hooked.arm("put", "objects/pack", 1, Box::new(|| {}));
    let second = store.compact(&CompactOptions::default()).unwrap();
    assert!(!hooked.fired());
    assert_eq!(second.packs_after, first.packs_after);
    assert_eq!(second.bytes_after, first.bytes_after);
}

#[test]
fn a_panic_in_a_tier_does_not_stop_later_commits() {
    let (hooked, store, _) = hooked_pair(&options());
    hooked.arm("put", "objects/pack", 1, Box::new(|| panic!("from a tier")));
    let outcome = catch_unwind(AssertUnwindSafe(|| put(&store, b"lost")));
    assert!(outcome.is_err() && hooked.fired());
    let blob = put(&store, b"stored");
    assert_eq!(store.get(blob).unwrap(), b"stored");
}

#[test]
fn compact_and_erase_work_after_a_writer_died_before_the_idx() {
    for erase in [false, true] {
        let tmp = TempDir::new("no-idx");
        let store = Store::create(tmp.path().join("s"), Algorithm::Sha256, &options()).unwrap();
        let erased = put(&store, b"to erase");
        let kept = put(&store, b"kept");
        for entry in fs::read_dir(store.root().join("objects/pack")).unwrap() {
            let path = entry.unwrap().path();
            if path.extension().is_some_and(|e| e == "idx") {
                remove_sealed_all(path).unwrap();
            }
        }
        if erase {
            let by = Subject::new(SubjectKind::Person, "tester").unwrap();
            store.erase(erased, &by, "test").unwrap();
        } else {
            store.compact(&CompactOptions::default()).unwrap();
        }
        let store = Store::open(store.root(), &options()).unwrap();
        assert_eq!(store.get(kept).unwrap(), b"kept");
        assert_eq!(store.get(erased).is_err(), erase);
    }
}

#[test]
fn compact_goes_on_when_another_process_compacts_first() {
    let (hooked, store, other) = hooked_pair(&options());
    let blobs: Vec<_> = (0..4u8).map(|n| put(&other, &[n; 30])).collect();
    hooked.arm(
        "get",
        ".pack",
        1,
        Box::new(move || {
            other.compact(&CompactOptions::default()).unwrap();
        }),
    );
    store.compact(&CompactOptions::default()).unwrap();
    assert!(hooked.fired());
    for (n, blob) in (0..4u8).zip(blobs) {
        assert_eq!(store.get(blob).unwrap(), [n; 30]);
    }
}

fn window(steps: u32) -> NamespaceConfig {
    NamespaceConfig::new(
        MutationMode::Volatile,
        MergeMode::Conflict,
        HistoryMode::Window,
        Some(steps.into()),
        DurabilityMode::None,
        Profile::Portable,
        Vec::new(),
    )
    .unwrap()
}

#[test]
fn a_sweep_that_dies_leaves_no_object_in_the_index_without_its_file() {
    for (op, key, nth, left) in [
        ("put", "index/midx", 2, 4),
        ("remove", "objects/pack/", 1, 4),
        ("remove", "objects/pack/", 2, 3),
    ] {
        let (hooked, store, other) = hooked_pair(&options());
        commit_ref(&other, "base", b"base");
        let dead = put(&other, b"small dead object");
        store.objects().unwrap();
        hooked.arm(op, key, nth, Box::new(|| panic!("killed")));
        let died = catch_unwind(AssertUnwindSafe(|| store.sweep(&sweep_ignoring_age())));
        assert!(died.is_err() && hooked.fired());
        drop(store);

        // The files that are still there go with the next sweep.
        let packs = || hooked.inner.list("objects/pack/", None).unwrap().len();
        assert_eq!(packs(), left, "{op}");
        other.sweep(&sweep_ignoring_age()).unwrap();
        assert_eq!(packs(), 2, "{op}");

        assert_eq!(commit_ref(&other, "dead", b"small dead object"), dead);
        assert_eq!(other.get(dead).unwrap(), b"small dead object");
    }
}

#[test]
fn storing_an_object_again_repairs_an_index_that_lists_a_lost_pack() {
    let tmp = TempDir::new("lost-pack");
    let root = tmp.path().join("s");
    let store = Store::create(&root, Algorithm::Sha256, &options()).unwrap();
    commit_ref(&store, "base", b"base");
    let lost = put(&store, b"small object");
    let pack = store.stat(lost).unwrap().pack_name().unwrap().to_owned();
    drop(store);
    let pack = root.join("objects").join("pack").join(pack);
    remove_sealed_all(&pack).unwrap();
    remove_sealed_all(pack.with_extension("idx")).unwrap();

    let store = Store::open(&root, &options()).unwrap();
    assert_eq!(commit_ref(&store, "again", b"small object"), lost);
    assert_eq!(store.get(lost).unwrap(), b"small object");
}

#[test]
fn a_sweep_works_with_a_ref_to_a_version_whose_history_was_cut_since() {
    for pins in ["live", "pins"] {
        for sweep_before_pin in [false, true] {
            let tmp = TempDir::new("pinned");
            let mut opts = options();
            opts.namespaces = vec![
                Namespace::new("live", window(2)).unwrap(),
                Namespace::new("pins", NamespaceConfig::default()).unwrap(),
            ];
            let store = Store::create(tmp.path().join("s"), Algorithm::Sha256, &opts).unwrap();
            for n in 0..5u8 {
                commit_ref(&store, "k", &[n; 20]);
            }
            if sweep_before_pin {
                store.sweep(&sweep_ignoring_age()).unwrap();
            }
            let head = store.head_version("live").unwrap().unwrap();
            let mut batch = store.batch().unwrap();
            batch
                .set_ref("snap", head, BTreeMap::new(), RefExpect::Any)
                .unwrap();
            batch
                .commit_refs(pins, &RefCommitOptions::default())
                .unwrap();
            for n in 5..12u8 {
                commit_ref(&store, "k", &[n; 20]);
                store.sweep(&sweep_ignoring_age()).unwrap();
            }
            assert_eq!(store.state(head).unwrap(), ObjectState::Present);
        }
    }
}
