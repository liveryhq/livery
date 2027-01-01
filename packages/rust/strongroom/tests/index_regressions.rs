//! The index stays true to the objects on disk when a writer dies part way through a write
//! and when several handles write to one store.

#![cfg(feature = "fs")]

use std::collections::BTreeMap;
use std::fs;
use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use livery_os::remove_sealed_all;
use livery_strongroom::{
    Algorithm, Digest, DurabilityMode, Grant, MemoryTier, Namespace, NamespaceConfig, ObjectMeta,
    RefCommitOptions, RefExpect, Result, Store, StoreOptions, SweepOptions, Tier, TierCapabilities,
    Tree, Version,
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

/// A [`MemoryTier`] that runs a hook once, right after it has read `index/midx.log`.
struct HookedTier {
    inner: Arc<MemoryTier>,
    after_log_read: Mutex<Option<Hook>>,
}

impl Tier for HookedTier {
    fn capabilities(&self) -> TierCapabilities {
        self.inner.capabilities()
    }
    fn get(&self, key: &str, grant: Option<&Grant>) -> Result<Vec<u8>> {
        let out = self.inner.get(key, grant);
        if key == "index/midx.log" {
            let hook = self.after_log_read.lock().unwrap().take();
            if let Some(run) = hook {
                run();
            }
        }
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
        self.inner.remove(key, grant)
    }
}

#[test]
fn a_commit_during_an_index_read_is_not_hidden_from_that_handle() {
    let memory = Arc::new(MemoryTier::new());
    let writer = Arc::new(
        Store::create_in(
            Arc::clone(&memory) as Arc<dyn Tier>,
            Algorithm::Sha256,
            &options(),
        )
        .unwrap(),
    );
    commit_ref(&writer, "one", b"first");
    let hooked = Arc::new(HookedTier {
        inner: memory,
        after_log_read: Mutex::new(None),
    });
    let reader = Store::open_in(Arc::clone(&hooked) as Arc<dyn Tier>, &options()).unwrap();

    // The reader's copy of the index is out of date, so its next lookup reads the files,
    // and a third commit lands in the middle of that.
    let two = commit_ref(&writer, "two", b"second");
    let during = Arc::new(Mutex::new(None));
    let (w, slot) = (Arc::clone(&writer), Arc::clone(&during));
    *hooked.after_log_read.lock().unwrap() = Some(Box::new(move || {
        *slot.lock().unwrap() = Some(commit_ref(&w, "three", b"third"));
    }));

    assert_eq!(reader.get(two).unwrap(), b"second");
    let three = during.lock().unwrap().expect("the hook ran");
    assert_eq!(reader.get(three).unwrap(), b"third");
}
