//! The store, and the handles it gives out.
//!
//! A batch, view or map borrows its store in Rust. Here each of them owns a reference to the
//! store next to the borrowing value, so a handle keeps its store open.

use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;
use std::sync::{Arc, Mutex, PoisonError, RwLock, TryLockError};

use livery_strongroom::{
    Algorithm, CollectOptions, CompactOptions, DiffOptions, Digest, ExportOptions, Map,
    MapMutation, MergeOptions, ObjectReader, ProgressSink, RefCommitOptions, RefExpect,
    StatusOptions, Store, StoreOptions, SweepOptions, View, ViewOptions, WriteBatch,
};
use pyo3::exceptions::{PyRuntimeError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyString, PyType};
use self_cell::self_cell;

use crate::buffer::{copy_into_writable_buffer, extract_bytes, inspect_writable_buffer_len};
use crate::convert::{
    DigestArg, from_value, parse_algorithm, parse_choice, parse_durability, parse_evict_scope,
    parse_map_kind, parse_optional, parse_profile, parse_unescape, repr_of, resolve_all,
    resolve_map, seconds, to_headers, to_py_path, to_value, to_value_map,
};
use crate::digest::{PyDigest, PyReader};
use crate::error::map_store;
use crate::filter::FilterArg;
use crate::policy::{PyManifest, PyNamespace, PyStoragePolicy};
use crate::records::{
    PyAnnotation, PyMapMutation, PyNamespaceOp, PyRefCandidate, PyRefEntry, PySubject,
    PyTierListing, PyTombstone, PyVersion, PyViewConflict, PyViewRecord,
};
use crate::reports::{
    PyBackingSlice, PyCollectedTree, PyCompactReport, PyDiffEntry, PyImportReport, PyMergeResult,
    PyObjectStat, PyScrubReport, PySweepReport, PyTreeDiffEntry, PyViewStats, PyViewStatus,
};
use crate::tiers::{PyNativeTier, PyOriginHint, PySourceLimits, from_source, to_source, to_tier};
use crate::tree::PyTree;

type Digests = Vec<DigestArg>;
type MapItem<'py> = (Bound<'py, PyBytes>, Bound<'py, PyAny>);

type BatchSlot<'a> = Option<WriteBatch<'a>>;
type ViewSlot<'a> = Option<View<'a>>;

self_cell!(
    struct BatchCell {
        owner: Arc<Store>,
        #[not_covariant]
        dependent: BatchSlot,
    }
);

self_cell!(
    struct ViewCell {
        owner: Arc<Store>,
        #[covariant]
        dependent: ViewSlot,
    }
);

self_cell!(
    struct MapCell {
        owner: Arc<Store>,
        #[covariant]
        dependent: Map,
    }
);

fn busy(what: &str) -> PyErr {
    PyRuntimeError::new_err(format!("this {what} is in use by another call"))
}

/// Why a call on a handle did not run.
enum Refused {
    Busy,
    Finished,
}

impl Refused {
    fn to_py(&self, what: &str) -> PyErr {
        match self {
            Self::Busy => busy(what),
            Self::Finished => PyValueError::new_err(format!("this {what} is finished")),
        }
    }
}

/// Call a progress callback. Its exceptions cannot stop the store, so they are reported like
/// those of a destructor.
fn progress_sink(callback: Py<PyAny>) -> ProgressSink {
    Arc::new(move |line: &str| {
        Python::attach(|py| {
            if let Err(raised) = callback.call1(py, (line,)) {
                raised.write_unraisable(py, Some(callback.bind(py)));
            }
        });
    })
}

/// The arguments that creating and opening a store have in common.
struct OptionArgs<'a, 'py> {
    namespaces: Vec<PyNamespace>,
    sources: Vec<Bound<'py, PyAny>>,
    extra_tiers: Vec<Bound<'py, PyAny>>,
    offline: bool,
    progress: Option<Bound<'py, PyAny>>,
    policy: Option<PyStoragePolicy>,
    profile: Option<&'a str>,
    durability: Option<&'a str>,
    ref_lock_timeout: f64,
    index_lock_timeout: f64,
    max_pack_entry_bytes: Option<u64>,
    source_limits: Option<PySourceLimits>,
    clock_ns: Option<Bound<'py, PyAny>>,
}

impl OptionArgs<'_, '_> {
    fn build(self) -> PyResult<StoreOptions> {
        let mut options = StoreOptions::new();
        options.namespaces = self.namespaces.into_iter().map(|item| item.0).collect();
        options.sources = self
            .sources
            .iter()
            .map(to_source)
            .collect::<PyResult<_>>()?;
        options.extra_tiers = self
            .extra_tiers
            .iter()
            .map(to_tier)
            .collect::<PyResult<_>>()?;
        options.offline = self.offline;
        options.progress = self
            .progress
            .map(|callback| progress_sink(callback.unbind()));
        if let Some(policy) = self.policy {
            options.policy = policy.0;
        }
        options.profile = parse_optional(self.profile, parse_profile)?;
        options.durability = parse_optional(self.durability, parse_durability)?;
        options.ref_lock_timeout = seconds(self.ref_lock_timeout, "ref_lock_timeout")?;
        options.index_lock_timeout = seconds(self.index_lock_timeout, "index_lock_timeout")?;
        if let Some(limit) = self.max_pack_entry_bytes {
            options.max_pack_entry_bytes = limit;
        }
        if let Some(limits) = self.source_limits {
            options.source_limits = limits.0;
        }
        if let Some(clock) = self.clock_ns {
            // A first call finds a clock that cannot work before the store depends on it.
            let last = Mutex::new(clock.call0()?.extract::<u64>()?);
            let clock = clock.unbind();
            options = options.with_clock_ns(move || {
                let answer = Python::attach(|py| {
                    clock
                        .call0(py)
                        .and_then(|now| now.extract::<u64>(py))
                        .map_err(|raised| raised.write_unraisable(py, Some(clock.bind(py))))
                });
                let mut last = last.lock().unwrap_or_else(PoisonError::into_inner);
                if let Ok(now) = answer {
                    *last = now;
                }
                *last
            });
        }
        Ok(options)
    }
}

/// A content-addressed store for files, directories and versioned data.
///
/// One store can be used from several threads. Use it in a `with` statement to close it at the end
/// of the block.
#[pyclass(name = "Store", module = "livery.strongroom_rust", frozen)]
pub(crate) struct PyStore {
    store: Mutex<Option<Arc<Store>>>,
    /// Whether the store is a directory, which is when it has paths.
    on_disk: bool,
    /// The object given as the tier, to give back.
    tier: Option<Py<PyAny>>,
}

impl PyStore {
    fn wrap(store: Store, on_disk: bool, tier: Option<Py<PyAny>>) -> Self {
        Self {
            store: Mutex::new(Some(Arc::new(store))),
            on_disk,
            tier,
        }
    }

    fn get_store(&self) -> PyResult<Arc<Store>> {
        self.store
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .as_ref()
            .map(Arc::clone)
            .ok_or_else(|| PyValueError::new_err("this store is closed"))
    }

    /// Run `act` on the store without holding the GIL.
    fn run<T: Send>(
        &self,
        py: Python<'_>,
        act: impl FnOnce(&Store) -> livery_strongroom::Result<T> + Send,
    ) -> PyResult<T> {
        let store = self.get_store()?;
        let result = py.detach(move || {
            let result = act(&store);
            drop(store);
            result
        });
        map_store(py, result)
    }

    fn needs_disk(&self, what: &str) -> PyResult<()> {
        if self.on_disk {
            return Ok(());
        }
        Err(PyValueError::new_err(format!(
            "{what} needs a store in a directory, and this one is in a tier"
        )))
    }
}

macro_rules! store_options {
    ($($name:ident),* $(,)?) => { OptionArgs { $($name),* }.build()? };
}

#[pymethods]
impl PyStore {
    /// Create a store in the directory *root*.
    #[classmethod]
    #[pyo3(signature = (
        root, algorithm = "sha256", *, namespaces = Vec::new(), sources = Vec::new(),
        extra_tiers = Vec::new(), offline = false, progress = None, policy = None,
        profile = None, durability = None, ref_lock_timeout = 60.0, index_lock_timeout = 60.0,
        max_pack_entry_bytes = None, source_limits = None, clock_ns = None
    ))]
    #[expect(clippy::too_many_arguments)]
    fn create<'py>(
        _cls: &Bound<'py, PyType>,
        py: Python<'py>,
        root: PathBuf,
        algorithm: &str,
        namespaces: Vec<PyNamespace>,
        sources: Vec<Bound<'py, PyAny>>,
        extra_tiers: Vec<Bound<'py, PyAny>>,
        offline: bool,
        progress: Option<Bound<'py, PyAny>>,
        policy: Option<PyStoragePolicy>,
        profile: Option<&str>,
        durability: Option<&str>,
        ref_lock_timeout: f64,
        index_lock_timeout: f64,
        max_pack_entry_bytes: Option<u64>,
        source_limits: Option<PySourceLimits>,
        clock_ns: Option<Bound<'py, PyAny>>,
    ) -> PyResult<Self> {
        let algorithm = parse_algorithm(algorithm)?;
        let options = store_options!(
            namespaces,
            sources,
            extra_tiers,
            offline,
            progress,
            policy,
            profile,
            durability,
            ref_lock_timeout,
            index_lock_timeout,
            max_pack_entry_bytes,
            source_limits,
            clock_ns,
        );
        let store = py.detach(|| Store::create(root, algorithm, &options));
        Ok(Self::wrap(map_store(py, store)?, true, None))
    }

    /// Open the store in the directory *root*.
    #[classmethod]
    #[pyo3(signature = (
        root, *, namespaces = Vec::new(), sources = Vec::new(), extra_tiers = Vec::new(),
        offline = false, progress = None, policy = None, profile = None, durability = None,
        ref_lock_timeout = 60.0, index_lock_timeout = 60.0, max_pack_entry_bytes = None,
        source_limits = None, clock_ns = None
    ))]
    #[expect(clippy::too_many_arguments)]
    fn open<'py>(
        _cls: &Bound<'py, PyType>,
        py: Python<'py>,
        root: PathBuf,
        namespaces: Vec<PyNamespace>,
        sources: Vec<Bound<'py, PyAny>>,
        extra_tiers: Vec<Bound<'py, PyAny>>,
        offline: bool,
        progress: Option<Bound<'py, PyAny>>,
        policy: Option<PyStoragePolicy>,
        profile: Option<&str>,
        durability: Option<&str>,
        ref_lock_timeout: f64,
        index_lock_timeout: f64,
        max_pack_entry_bytes: Option<u64>,
        source_limits: Option<PySourceLimits>,
        clock_ns: Option<Bound<'py, PyAny>>,
    ) -> PyResult<Self> {
        let options = store_options!(
            namespaces,
            sources,
            extra_tiers,
            offline,
            progress,
            policy,
            profile,
            durability,
            ref_lock_timeout,
            index_lock_timeout,
            max_pack_entry_bytes,
            source_limits,
            clock_ns,
        );
        let store = py.detach(|| Store::open(root, &options));
        Ok(Self::wrap(map_store(py, store)?, true, None))
    }

    /// Create a store in a `Tier`.
    #[classmethod]
    #[pyo3(signature = (
        tier, algorithm = "sha256", *, namespaces = Vec::new(), sources = Vec::new(),
        extra_tiers = Vec::new(), offline = false, progress = None, policy = None,
        profile = None, durability = None, ref_lock_timeout = 60.0, index_lock_timeout = 60.0,
        max_pack_entry_bytes = None, source_limits = None, clock_ns = None
    ))]
    #[expect(clippy::too_many_arguments)]
    fn create_in<'py>(
        _cls: &Bound<'py, PyType>,
        py: Python<'py>,
        tier: Bound<'py, PyAny>,
        algorithm: &str,
        namespaces: Vec<PyNamespace>,
        sources: Vec<Bound<'py, PyAny>>,
        extra_tiers: Vec<Bound<'py, PyAny>>,
        offline: bool,
        progress: Option<Bound<'py, PyAny>>,
        policy: Option<PyStoragePolicy>,
        profile: Option<&str>,
        durability: Option<&str>,
        ref_lock_timeout: f64,
        index_lock_timeout: f64,
        max_pack_entry_bytes: Option<u64>,
        source_limits: Option<PySourceLimits>,
        clock_ns: Option<Bound<'py, PyAny>>,
    ) -> PyResult<Self> {
        let algorithm = parse_algorithm(algorithm)?;
        let options = store_options!(
            namespaces,
            sources,
            extra_tiers,
            offline,
            progress,
            policy,
            profile,
            durability,
            ref_lock_timeout,
            index_lock_timeout,
            max_pack_entry_bytes,
            source_limits,
            clock_ns,
        );
        let inner = to_tier(&tier)?;
        let store = py.detach(|| Store::create_in(inner, algorithm, &options));
        Ok(Self::wrap(
            map_store(py, store)?,
            false,
            Some(tier.unbind()),
        ))
    }

    /// Open the store in a `Tier`.
    #[classmethod]
    #[pyo3(signature = (
        tier, *, namespaces = Vec::new(), sources = Vec::new(), extra_tiers = Vec::new(),
        offline = false, progress = None, policy = None, profile = None, durability = None,
        ref_lock_timeout = 60.0, index_lock_timeout = 60.0, max_pack_entry_bytes = None,
        source_limits = None, clock_ns = None
    ))]
    #[expect(clippy::too_many_arguments)]
    fn open_in<'py>(
        _cls: &Bound<'py, PyType>,
        py: Python<'py>,
        tier: Bound<'py, PyAny>,
        namespaces: Vec<PyNamespace>,
        sources: Vec<Bound<'py, PyAny>>,
        extra_tiers: Vec<Bound<'py, PyAny>>,
        offline: bool,
        progress: Option<Bound<'py, PyAny>>,
        policy: Option<PyStoragePolicy>,
        profile: Option<&str>,
        durability: Option<&str>,
        ref_lock_timeout: f64,
        index_lock_timeout: f64,
        max_pack_entry_bytes: Option<u64>,
        source_limits: Option<PySourceLimits>,
        clock_ns: Option<Bound<'py, PyAny>>,
    ) -> PyResult<Self> {
        let options = store_options!(
            namespaces,
            sources,
            extra_tiers,
            offline,
            progress,
            policy,
            profile,
            durability,
            ref_lock_timeout,
            index_lock_timeout,
            max_pack_entry_bytes,
            source_limits,
            clock_ns,
        );
        let inner = to_tier(&tier)?;
        let store = py.detach(|| Store::open_in(inner, &options));
        Ok(Self::wrap(
            map_store(py, store)?,
            false,
            Some(tier.unbind()),
        ))
    }

    /// Let go of the store.
    ///
    /// Batches, views, maps and readers that are open keep working.
    fn close(&self, py: Python<'_>) {
        let store = self
            .store
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        py.detach(move || drop(store));
    }

    /// Whether `close` or `remove` was called.
    #[getter]
    fn closed(&self) -> bool {
        self.get_store().is_err()
    }

    fn __enter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __exit__(
        &self,
        py: Python<'_>,
        _exc_type: &Bound<'_, PyAny>,
        _exc: &Bound<'_, PyAny>,
        _traceback: &Bound<'_, PyAny>,
    ) {
        self.close(py);
    }

    /// Delete the store with everything in it, and close it.
    ///
    /// Refused while a batch, view or map of the store is open.
    fn remove(&self, py: Python<'_>) -> PyResult<()> {
        let store = {
            let mut slot = self.store.lock().unwrap_or_else(PoisonError::into_inner);
            let store = slot
                .take()
                .ok_or_else(|| PyValueError::new_err("this store is closed"))?;
            match Arc::try_unwrap(store) {
                Ok(store) => store,
                Err(shared) => {
                    *slot = Some(shared);
                    return Err(busy("store"));
                }
            }
        };
        map_store(py, py.detach(move || store.remove()))
    }

    /// The tier that keeps the objects.
    #[getter]
    fn tier<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        if let Some(tier) = &self.tier {
            return Ok(tier.bind(py).clone());
        }
        let tier = Arc::clone(self.get_store()?.tier());
        Ok(Bound::new(py, PyNativeTier { tier })?.into_any())
    }

    /// The directory of the store, or `None` for a store in a tier.
    ///
    /// `create_in` and `open_in` give stores in a tier.
    #[getter]
    fn root<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        if !self.on_disk {
            return Ok(None);
        }
        to_py_path(py, self.get_store()?.root()).map(Some)
    }

    /// The description of the store.
    #[getter]
    fn manifest(&self) -> PyResult<PyManifest> {
        Ok(PyManifest(*self.get_store()?.manifest()))
    }

    /// The hash function of the store.
    #[getter]
    fn algorithm(&self) -> PyResult<&'static str> {
        Ok(self.get_store()?.algorithm().as_str())
    }

    /// How the store packs, compresses and splits objects.
    #[getter]
    fn policy(&self) -> PyResult<PyStoragePolicy> {
        Ok(PyStoragePolicy(self.get_store()?.policy().clone()))
    }

    /// The namespaces that the store was opened with, by name.
    #[getter]
    fn namespaces(&self) -> PyResult<BTreeMap<String, PyNamespace>> {
        let store = self.get_store()?;
        let items = store.namespaces().iter();
        Ok(items
            .map(|(name, item)| (name.clone(), PyNamespace(item.clone())))
            .collect())
    }

    /// The mirrors that the store reads from.
    #[getter]
    fn sources<'py>(&self, py: Python<'py>) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let store = self.get_store()?;
        store
            .sources()
            .iter()
            .map(|source| from_source(py, source))
            .collect()
    }

    /// Whether the store may not use the network.
    #[getter]
    fn offline(&self) -> PyResult<bool> {
        Ok(self.get_store()?.offline())
    }

    /// Start a batch of writes.
    ///
    /// In a `with` statement, the batch is committed at the end of the block, or dropped when the
    /// block raises.
    fn batch(&self, py: Python<'_>) -> PyResult<PyWriteBatch> {
        let store = self.get_store()?;
        let algorithm = store.algorithm();
        let cell = py.detach(|| BatchCell::try_new(store, |store| store.batch().map(Some)));
        Ok(PyWriteBatch {
            cell: Mutex::new(Some(map_store(py, cell)?)),
            algorithm,
        })
    }

    /// Return the bytes of an object, after checking them.
    ///
    /// For a file in chunks these are the bytes of its recipe.
    fn get<'py>(&self, py: Python<'py>, digest: DigestArg) -> PyResult<Bound<'py, PyBytes>> {
        let digest = digest.resolve(py, self.get_store()?.algorithm())?;
        let data = self.run(py, move |store| store.get(digest))?;
        Ok(PyBytes::new(py, &data))
    }

    /// Open an object to read parts of it.
    fn open_object(&self, py: Python<'_>, digest: DigestArg) -> PyResult<PyObjectReader> {
        let digest = digest.resolve(py, self.get_store()?.algorithm())?;
        self.run(py, move |store| store.open_object(digest))
            .map(PyObjectReader)
    }

    /// Open a file that is stored in chunks, to read parts of it.
    ///
    /// *digest* names its recipe.
    fn open_recipe(&self, py: Python<'_>, digest: DigestArg) -> PyResult<PyObjectReader> {
        let digest = digest.resolve(py, self.get_store()?.algorithm())?;
        self.run(py, move |store| store.open_recipe(digest))
            .map(PyObjectReader)
    }

    /// Return the size of an object and where the store keeps it.
    fn stat(&self, py: Python<'_>, digest: DigestArg) -> PyResult<PyObjectStat> {
        let digest = digest.resolve(py, self.get_store()?.algorithm())?;
        Ok((&self.run(py, move |store| store.stat(digest))?).into())
    }

    /// Return whether the store has an object.
    fn state(&self, py: Python<'_>, digest: DigestArg) -> PyResult<&'static str> {
        let digest = digest.resolve(py, self.get_store()?.algorithm())?;
        Ok(self.run(py, move |store| store.state(digest))?.as_str())
    }

    /// Return a read-only file with the bytes of an object, after checking them.
    fn path<'py>(&self, py: Python<'py>, digest: DigestArg) -> PyResult<Bound<'py, PyAny>> {
        self.needs_disk("the path of an object")?;
        let digest = digest.resolve(py, self.get_store()?.algorithm())?;
        to_py_path(py, &self.run(py, move |store| store.path(digest))?)
    }

    /// Return a read-only file with the bytes of an object.
    ///
    /// An object that the store does not have comes from a mirror or from *origin*.
    #[pyo3(signature = (digest, origin = None))]
    fn fetch<'py>(
        &self,
        py: Python<'py>,
        digest: DigestArg,
        origin: Option<PyOriginHint>,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.needs_disk("fetching an object")?;
        let digest = digest.resolve(py, self.get_store()?.algorithm())?;
        let path = self.run(py, move |store| {
            store.fetch(digest, origin.as_ref().map(|origin| &origin.0))
        })?;
        to_py_path(py, &path)
    }

    /// Return the digests of all objects in order.
    fn objects(&self, py: Python<'_>) -> PyResult<Vec<PyDigest>> {
        Ok(digests(self.run(py, Store::objects)?))
    }

    /// Return the digests of all objects that *root* needs, and *root* itself.
    fn reachable(&self, py: Python<'_>, root: DigestArg) -> PyResult<BTreeSet<PyDigest>> {
        let root = root.resolve(py, self.get_store()?.algorithm())?;
        let found = self.run(py, move |store| store.reachable(root))?;
        Ok(found.into_iter().map(PyDigest).collect())
    }

    /// Open the map with the root *root*.
    fn map(&self, py: Python<'_>, root: DigestArg) -> PyResult<PyMap> {
        let store = self.get_store()?;
        let root = root.resolve(py, store.algorithm())?;
        let cell = py.detach(|| MapCell::try_new(store, |store| store.map(root)));
        map_store(py, cell).map(PyMap)
    }

    /// Return the refs of a namespace by name, or those that start with *prefix*.
    #[pyo3(signature = (namespace, prefix = None))]
    fn refs(
        &self,
        py: Python<'_>,
        namespace: &str,
        prefix: Option<&str>,
    ) -> PyResult<BTreeMap<String, PyRefEntry>> {
        let refs = self.run(py, |store| store.refs(namespace, prefix))?;
        Ok(refs
            .into_iter()
            .map(|(key, entry)| (key, PyRefEntry(entry)))
            .collect())
    }

    /// Return one ref, or `None`.
    fn ref_entry(
        &self,
        py: Python<'_>,
        namespace: &str,
        key: &str,
    ) -> PyResult<Option<PyRefEntry>> {
        let entry = self.run(py, |store| store.ref_entry(namespace, key))?;
        Ok(entry.map(PyRefEntry))
    }

    /// Return the digest of the current version of a namespace.
    ///
    /// `None` when the namespace has no refs yet.
    fn head_version(&self, py: Python<'_>, namespace: &str) -> PyResult<Option<PyDigest>> {
        let head = self.run(py, |store| store.head_version(namespace))?;
        Ok(head.map(PyDigest))
    }

    /// Return the steps that changed a namespace, the newest first.
    #[pyo3(signature = (namespace, limit = None))]
    fn namespace_history(
        &self,
        py: Python<'_>,
        namespace: &str,
        limit: Option<usize>,
    ) -> PyResult<Vec<PyNamespaceOp>> {
        let history = self.run(py, |store| store.namespace_history(namespace, limit))?;
        Ok(history.into_iter().map(PyNamespaceOp).collect())
    }

    /// Return the newest versions that both *ours* and *theirs* descend from.
    fn merge_base(
        &self,
        py: Python<'_>,
        ours: DigestArg,
        theirs: DigestArg,
    ) -> PyResult<Vec<PyDigest>> {
        let algorithm = self.get_store()?.algorithm();
        let (ours, theirs) = (ours.resolve(py, algorithm)?, theirs.resolve(py, algorithm)?);
        Ok(digests(
            self.run(py, move |store| store.merge_base(ours, theirs))?,
        ))
    }

    /// Return whether *version* may have changed something at *rel_path*.
    ///
    /// `False` is certain: nothing changed there or under it. This compares no trees, so it is
    /// fast.
    fn first_parent_may_touch(
        &self,
        py: Python<'_>,
        version: DigestArg,
        rel_path: &str,
    ) -> PyResult<bool> {
        let version = version.resolve(py, self.get_store()?.algorithm())?;
        self.run(py, |store| store.first_parent_may_touch(version, rel_path))
    }

    /// Return the paths that differ between two trees, in order.
    ///
    /// `None` stands for an empty tree.
    #[pyo3(signature = (old_tree, new_tree, *, paths = None, max_entries = None))]
    fn diff_trees(
        &self,
        py: Python<'_>,
        old_tree: Option<DigestArg>,
        new_tree: Option<DigestArg>,
        paths: Option<Vec<String>>,
        max_entries: Option<usize>,
    ) -> PyResult<Vec<PyTreeDiffEntry>> {
        let algorithm = self.get_store()?.algorithm();
        let old = old_tree
            .map(|digest| digest.resolve(py, algorithm))
            .transpose()?;
        let new = new_tree
            .map(|digest| digest.resolve(py, algorithm))
            .transpose()?;
        let mut options = DiffOptions::default();
        options.paths = paths;
        options.max_entries = max_entries;
        let entries = self.run(py, |store| store.diff_trees(old, new, &options))?;
        Ok(entries.into_iter().map(Into::into).collect())
    }

    /// Merge two trees that both started from *base_tree*, and keep the result.
    ///
    /// Conflicts are entries of the merged tree, so a merge always succeeds.
    #[pyo3(signature = (base_tree, ours_tree, theirs_tree, *, text_merge = false))]
    fn merge_trees(
        &self,
        py: Python<'_>,
        base_tree: Option<DigestArg>,
        ours_tree: DigestArg,
        theirs_tree: DigestArg,
        text_merge: bool,
    ) -> PyResult<PyMergeResult> {
        let algorithm = self.get_store()?.algorithm();
        let base = base_tree
            .map(|digest| digest.resolve(py, algorithm))
            .transpose()?;
        let (ours, theirs) = (
            ours_tree.resolve(py, algorithm)?,
            theirs_tree.resolve(py, algorithm)?,
        );
        let options = MergeOptions::new().with_text_merge(text_merge);
        let merged = self.run(py, |store| store.merge_trees(base, ours, theirs, &options))?;
        Ok(merged.into())
    }

    /// Merge the trees of two versions, starting from their common ancestor.
    #[pyo3(signature = (ours_version, theirs_version, *, text_merge = false))]
    fn merge_versions(
        &self,
        py: Python<'_>,
        ours_version: DigestArg,
        theirs_version: DigestArg,
        text_merge: bool,
    ) -> PyResult<PyMergeResult> {
        let algorithm = self.get_store()?.algorithm();
        let (ours, theirs) = (
            ours_version.resolve(py, algorithm)?,
            theirs_version.resolve(py, algorithm)?,
        );
        let options = MergeOptions::new().with_text_merge(text_merge);
        let merged = self.run(py, |store| store.merge_versions(ours, theirs, &options))?;
        Ok(merged.into())
    }

    /// Return the objects that *want_roots* need and *have_roots* do not.
    ///
    /// Each comes after the objects that it needs.
    #[pyo3(signature = (want_roots, have_roots = Vec::new()))]
    fn missing_objects(
        &self,
        py: Python<'_>,
        want_roots: Digests,
        have_roots: Digests,
    ) -> PyResult<Vec<PyDigest>> {
        let algorithm = self.get_store()?.algorithm();
        let want = resolve_all(py, want_roots, algorithm)?;
        let have = resolve_all(py, have_roots, algorithm)?;
        Ok(digests(
            self.run(py, |store| store.missing_objects(&want, &have))?,
        ))
    }

    /// Return the objects that *want_roots* need and *have_roots* do not, as a pack.
    ///
    /// A *thin* pack is smaller, and only a store that has *have_roots* can import it.
    #[pyo3(signature = (
        want_roots, have_roots = Vec::new(), *, thin = false, max_delta_base_bytes = None
    ))]
    fn export_pack<'py>(
        &self,
        py: Python<'py>,
        want_roots: Digests,
        have_roots: Digests,
        thin: bool,
        max_delta_base_bytes: Option<u64>,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let algorithm = self.get_store()?.algorithm();
        let want = resolve_all(py, want_roots, algorithm)?;
        let have = resolve_all(py, have_roots, algorithm)?;
        let mut options = ExportOptions::new();
        options.thin = thin;
        options.max_delta_base_bytes = max_delta_base_bytes.unwrap_or(options.max_delta_base_bytes);
        let pack = self.run(py, |store| store.export_pack(&want, &have, &options))?;
        Ok(PyBytes::new(py, &pack))
    }

    /// Check every object in a pack and add it to the store.
    fn import_pack(&self, py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<PyImportReport> {
        let data = extract_bytes(py, data)?;
        Ok(self
            .run(py, |store| store.import_pack(data.as_slice()))?
            .into())
    }

    /// Write *tree* to the directory *at* and remember it as a view.
    ///
    /// Files share their blocks with the store when the file system can do that.
    #[pyo3(signature = (
        tree, at, *, writable = true, profile = None, max_workers = 4, paths = None,
        materialize_sides = false, id = None
    ))]
    #[expect(clippy::too_many_arguments)]
    fn view(
        &self,
        py: Python<'_>,
        tree: DigestArg,
        at: PathBuf,
        writable: bool,
        profile: Option<&str>,
        max_workers: usize,
        paths: Option<Vec<String>>,
        materialize_sides: bool,
        id: Option<String>,
    ) -> PyResult<(PyView, PyViewStats)> {
        self.needs_disk("a view")?;
        let store = self.get_store()?;
        let tree = tree.resolve(py, store.algorithm())?;
        let mut options = ViewOptions::new();
        options.writable = writable;
        options.profile = parse_optional(profile, parse_profile)?;
        options.max_workers = max_workers;
        options.paths = paths;
        options.materialize_sides = materialize_sides;
        options.id = id;
        let mut stats = None;
        let cell = py.detach(|| {
            ViewCell::try_new(store, |store| {
                let (view, made) = store.view(tree, at, &options)?;
                stats = Some(made);
                Ok(Some(view))
            })
        });
        let view = PyView(RwLock::new(map_store(py, cell)?));
        Ok((view, stats.unwrap_or_default().into()))
    }

    /// Open a view by its id or its directory.
    fn open_view(&self, py: Python<'_>, id_or_path: PathBuf) -> PyResult<PyView> {
        self.needs_disk("a view")?;
        let store = self.get_store()?;
        let cell =
            py.detach(|| ViewCell::try_new(store, |store| store.open_view(id_or_path).map(Some)));
        Ok(PyView(RwLock::new(map_store(py, cell)?)))
    }

    /// Forget a view and leave its directory.
    ///
    /// Return whether there was one.
    fn forget_view(&self, py: Python<'_>, id: &str) -> PyResult<bool> {
        self.run(py, |store| store.forget_view(id))
    }

    /// Return the record of every view.
    fn views(&self, py: Python<'_>) -> PyResult<Vec<PyViewRecord>> {
        Ok(self
            .run(py, Store::views)?
            .into_iter()
            .map(PyViewRecord)
            .collect())
    }

    /// Get the directories of *tree* without its files.
    ///
    /// Return how many there are.
    #[pyo3(signature = (tree, paths = None))]
    fn prefetch(
        &self,
        py: Python<'_>,
        tree: DigestArg,
        paths: Option<Vec<String>>,
    ) -> PyResult<usize> {
        let tree = tree.resolve(py, self.get_store()?.algorithm())?;
        self.run(py, |store| store.prefetch(tree, paths.as_deref()))
    }

    /// Remove the copies of an object that the store can get again.
    ///
    /// Return whether there were any.
    #[pyo3(signature = (digest, scope = "loose_only"))]
    fn evict(&self, py: Python<'_>, digest: DigestArg, scope: &str) -> PyResult<bool> {
        let digest = digest.resolve(py, self.get_store()?.algorithm())?;
        let scope = parse_evict_scope(scope)?;
        self.run(py, move |store| store.evict(digest, scope))
    }

    /// Remove an object for good, and leave a tombstone with the reason.
    ///
    /// The store refuses the object from then on.
    fn erase(
        &self,
        py: Python<'_>,
        digest: DigestArg,
        by: PySubject,
        reason: &str,
    ) -> PyResult<PyTombstone> {
        let digest = digest.resolve(py, self.get_store()?.algorithm())?;
        self.run(py, |store| store.erase(digest, &by.0, reason))
            .map(PyTombstone)
    }

    /// Remove the objects that no ref, view, open batch or *extra_roots* needs.
    ///
    /// Objects that are younger than *grace_ns* nanoseconds stay.
    #[pyo3(signature = (
        *, extra_roots = Vec::new(), dry_run = false, grace_ns = 0, forget_missing_views = false
    ))]
    fn sweep(
        &self,
        py: Python<'_>,
        extra_roots: Digests,
        dry_run: bool,
        grace_ns: i64,
        forget_missing_views: bool,
    ) -> PyResult<PySweepReport> {
        let mut options = SweepOptions::new();
        options.extra_roots = resolve_all(py, extra_roots, self.get_store()?.algorithm())?;
        options.dry_run = dry_run;
        options.grace_ns = grace_ns;
        options.forget_missing_views = forget_missing_views;
        self.run(py, |store| store.sweep(&options))
            .map(PySweepReport)
    }

    /// Write the packs again without the removed objects.
    ///
    /// This can also improve their compression.
    #[pyo3(signature = (
        *, live_digests = None, train_dict = false, delta_pairs = Vec::new(), auto_delta = false,
        delta_window = None, dict_size = None, grace_ns = 0, cutoff_ns = None
    ))]
    #[expect(clippy::too_many_arguments)]
    fn compact(
        &self,
        py: Python<'_>,
        live_digests: Option<Bound<'_, PyAny>>,
        train_dict: bool,
        delta_pairs: Vec<(DigestArg, DigestArg)>,
        auto_delta: bool,
        delta_window: Option<usize>,
        dict_size: Option<usize>,
        grace_ns: i64,
        cutoff_ns: Option<i128>,
    ) -> PyResult<PyCompactReport> {
        let algorithm = self.get_store()?.algorithm();
        let mut options = CompactOptions::default();
        if let Some(live) = live_digests {
            let live = live
                .try_iter()?
                .map(|digest| digest?.extract::<DigestArg>()?.resolve(py, algorithm))
                .collect::<PyResult<BTreeSet<Digest>>>()?;
            options.live_digests = Some(live);
        }
        options.train_dict = train_dict;
        options.delta_pairs = delta_pairs
            .into_iter()
            .map(|(target, base)| {
                Ok((target.resolve(py, algorithm)?, base.resolve(py, algorithm)?))
            })
            .collect::<PyResult<_>>()?;
        options.auto_delta = auto_delta;
        options.delta_window = delta_window.unwrap_or(options.delta_window);
        options.dict_size = dict_size.unwrap_or(options.dict_size);
        options.grace_ns = grace_ns;
        options.cutoff_ns = cutoff_ns;
        Ok(self.run(py, |store| store.compact(&options))?.into())
    }

    /// Read and check every object, and report the damaged ones.
    fn scrub(&self, py: Python<'_>) -> PyResult<PyScrubReport> {
        Ok(self.run(py, Store::scrub)?.into())
    }

    /// Write a listing of the store to *key* and return it.
    #[pyo3(signature = (key = "listing.cbor", *, include_pack_sizes = false))]
    fn build_listing(
        &self,
        py: Python<'_>,
        key: &str,
        include_pack_sizes: bool,
    ) -> PyResult<PyTierListing> {
        self.run(py, |store| store.build_listing(key, include_pack_sizes))
            .map(PyTierListing)
    }

    /// Write a listing of the store to *key* and return its file.
    #[pyo3(signature = (key = "listing.cbor", *, include_pack_sizes = false))]
    fn write_listing<'py>(
        &self,
        py: Python<'py>,
        key: &str,
        include_pack_sizes: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        self.needs_disk("the path of a listing")?;
        let path = self.run(py, |store| store.write_listing(key, include_pack_sizes))?;
        to_py_path(py, &path)
    }

    /// Raise `FormatError` unless every file of *tree* has all *required_keys*.
    fn check_required_annotations(
        &self,
        py: Python<'_>,
        tree: DigestArg,
        annotation: PyAnnotation,
        required_keys: Vec<String>,
    ) -> PyResult<()> {
        let tree = tree.resolve(py, self.get_store()?.algorithm())?;
        self.run(py, |store| {
            store.check_required_annotations(tree, &annotation.0, &required_keys)
        })
    }

    fn __repr__(&self) -> String {
        match self.get_store() {
            Ok(store) if self.on_disk => format!("<Store at '{}'>", store.root().display()),
            Ok(_) => "<Store in a tier>".to_owned(),
            Err(_) => "<Store closed>".to_owned(),
        }
    }
}

fn digests(items: Vec<Digest>) -> Vec<PyDigest> {
    items.into_iter().map(PyDigest).collect()
}

/// `"any"`, `"absent"`, a digest, or a digest with its metadata.
fn to_expect(
    py: Python<'_>,
    expect: &Bound<'_, PyAny>,
    algorithm: Algorithm,
) -> PyResult<RefExpect> {
    if let Ok(text) = expect.cast::<PyString>() {
        return match text.to_str()? {
            "any" => Ok(RefExpect::Any),
            "absent" => Ok(RefExpect::Absent),
            other => Err(PyValueError::new_err(format!(
                "invalid expect {other:?}: expected 'any', 'absent', a Digest or a RefCandidate"
            ))),
        };
    }
    if let Ok(candidate) = expect.cast::<PyRefCandidate>() {
        let candidate = &candidate.get().0;
        return Ok(RefExpect::Exact {
            target: candidate.target,
            meta: candidate.meta.clone(),
        });
    }
    let digest: DigestArg = expect.extract().map_err(|_| {
        PyTypeError::new_err("expect must be 'any', 'absent', a Digest or a RefCandidate")
    })?;
    Ok(RefExpect::Target(digest.resolve(py, algorithm)?))
}

/// Writes that become visible together when the batch is committed.
///
/// One thread can use a batch at a time.
#[pyclass(name = "WriteBatch", module = "livery.strongroom_rust", frozen)]
pub(crate) struct PyWriteBatch {
    cell: Mutex<Option<BatchCell>>,
    algorithm: Algorithm,
}

impl PyWriteBatch {
    /// Run `act` on the batch without holding the GIL.
    ///
    /// A second call at the same time is refused and does not wait. A callback that calls its
    /// own batch would wait for itself.
    fn run<T: Send>(
        &self,
        py: Python<'_>,
        act: impl FnOnce(&mut WriteBatch<'_>) -> livery_strongroom::Result<T> + Send,
    ) -> PyResult<T> {
        let result = py.detach(|| {
            let mut guard = match self.cell.try_lock() {
                Ok(guard) => guard,
                Err(TryLockError::Poisoned(poisoned)) => poisoned.into_inner(),
                Err(TryLockError::WouldBlock) => return Err(Refused::Busy),
            };
            let cell = guard.as_mut().ok_or(Refused::Finished)?;
            cell.with_dependent_mut(|_, slot| slot.as_mut().map(act))
                .ok_or(Refused::Finished)
        });
        map_store(py, result.map_err(|refused| refused.to_py("batch"))?)
    }

    /// Take the batch to finish it, and let go of the store afterwards.
    fn finish<T: Send>(
        &self,
        py: Python<'_>,
        act: impl FnOnce(WriteBatch<'_>) -> livery_strongroom::Result<T> + Send,
    ) -> PyResult<T> {
        let result = py.detach(|| {
            let mut guard = match self.cell.try_lock() {
                Ok(guard) => guard,
                Err(TryLockError::Poisoned(poisoned)) => poisoned.into_inner(),
                Err(TryLockError::WouldBlock) => return Err(Refused::Busy),
            };
            let mut cell = guard.take().ok_or(Refused::Finished)?;
            cell.with_dependent_mut(|_, slot| slot.take().map(act))
                .ok_or(Refused::Finished)
        });
        map_store(py, result.map_err(|refused| refused.to_py("batch"))?)
    }
}

impl Drop for PyWriteBatch {
    fn drop(&mut self) {
        let cell = self
            .cell
            .get_mut()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        if let Some(cell) = cell {
            // Dropping the batch deletes its lease, which a tier written in Python also does.
            Python::attach(|py| py.detach(move || drop(cell)));
        }
    }
}

#[pymethods]
impl PyWriteBatch {
    /// Add bytes and return their digest.
    fn put(&self, py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<PyDigest> {
        let data = extract_bytes(py, data)?;
        self.run(py, |batch| batch.put(data.as_slice()))
            .map(PyDigest)
    }

    /// Check and add an encoded tree, map, version, recipe or annotation.
    fn put_structured(&self, py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<PyDigest> {
        let data = extract_bytes(py, data)?;
        self.run(py, |batch| batch.put_structured(data.as_slice()))
            .map(PyDigest)
    }

    /// Add a tree.
    fn put_tree(&self, py: Python<'_>, tree: PyTree) -> PyResult<PyDigest> {
        self.run(py, |batch| batch.put_tree(&tree.0)).map(PyDigest)
    }

    /// Add a version.
    fn put_version(&self, py: Python<'_>, version: PyVersion) -> PyResult<PyDigest> {
        self.run(py, |batch| batch.put_version(&version.0))
            .map(PyDigest)
    }

    /// Add an annotation.
    fn put_annotation(&self, py: Python<'_>, annotation: PyAnnotation) -> PyResult<PyDigest> {
        self.run(py, |batch| batch.put_annotation(&annotation.0))
            .map(PyDigest)
    }

    /// Add everything that *reader* returns, without keeping it in memory.
    fn put_reader(&self, py: Python<'_>, reader: &Bound<'_, PyAny>) -> PyResult<PyDigest> {
        let mut reader = PyReader::new(reader)?;
        self.run(py, |batch| batch.put_reader(&mut reader))
            .map(PyDigest)
    }

    /// Add the contents of a file.
    fn put_file(&self, py: Python<'_>, path: PathBuf) -> PyResult<PyDigest> {
        self.run(py, |batch| batch.put_file(path)).map(PyDigest)
    }

    /// Add a directory with everything in it, and return its tree.
    #[pyo3(signature = (
        path, *, filter = None, names = None, executable = Vec::new(), profile = None,
        use_stat_cache = true, unescape = "auto", chunk_threshold = None,
        allow_conflicts = false, skip_unstorable = false
    ))]
    #[expect(clippy::too_many_arguments)]
    fn collect(
        &self,
        py: Python<'_>,
        path: PathBuf,
        filter: Option<&Bound<'_, PyAny>>,
        names: Option<Vec<String>>,
        executable: Vec<String>,
        profile: Option<&str>,
        use_stat_cache: bool,
        unescape: &str,
        chunk_threshold: Option<u64>,
        allow_conflicts: bool,
        skip_unstorable: bool,
    ) -> PyResult<PyCollectedTree> {
        let mut filter = FilterArg::new(filter)?;
        let profile = parse_optional(profile, parse_profile)?;
        let unescape = parse_unescape(unescape)?;
        let collected = self.run(py, |batch| {
            let mut options = CollectOptions::new();
            options.filter = filter.as_mut().map(FilterArg::as_dyn);
            options.names = names;
            options.executable = executable;
            options.profile = profile;
            options.use_stat_cache = use_stat_cache;
            options.unescape = unescape;
            options.chunk_threshold = chunk_threshold;
            options.allow_conflicts = allow_conflicts;
            options.skip_unstorable = skip_unstorable;
            batch.collect(path, &mut options)
        });
        match filter.and_then(FilterArg::into_raised) {
            Some(raised) => Err(raised),
            None => collected.map(Into::into),
        }
    }

    /// Add a map with *entries* and return its root.
    fn build_map(
        &self,
        py: Python<'_>,
        map_kind: &str,
        entries: Vec<(Vec<u8>, Bound<'_, PyAny>)>,
    ) -> PyResult<PyDigest> {
        let map_kind = parse_map_kind(map_kind)?;
        let entries = entries
            .into_iter()
            .map(|(key, value)| Ok((key, to_value(&value)?)))
            .collect::<PyResult<Vec<_>>>()?;
        self.run(py, |batch| batch.build_map(map_kind, entries))
            .map(PyDigest)
    }

    /// Change a map and return its new root.
    ///
    /// `None` starts from an empty map.
    fn edit_map(
        &self,
        py: Python<'_>,
        root: Option<DigestArg>,
        map_kind: &str,
        mutations: Vec<PyMapMutation>,
    ) -> PyResult<PyDigest> {
        let root = root
            .map(|digest| digest.resolve(py, self.algorithm))
            .transpose()?;
        let map_kind = parse_map_kind(map_kind)?;
        let mutations: Vec<MapMutation> = mutations.into_iter().map(|item| item.0).collect();
        self.run(py, |batch| batch.edit_map(root, map_kind, &mutations))
            .map(PyDigest)
    }

    /// Merge two trees that both started from *base_tree*.
    ///
    /// The result is part of this batch.
    #[pyo3(signature = (base_tree, ours_tree, theirs_tree, *, text_merge = false))]
    fn merge_trees(
        &self,
        py: Python<'_>,
        base_tree: Option<DigestArg>,
        ours_tree: DigestArg,
        theirs_tree: DigestArg,
        text_merge: bool,
    ) -> PyResult<PyMergeResult> {
        let base = base_tree
            .map(|digest| digest.resolve(py, self.algorithm))
            .transpose()?;
        let (ours, theirs) = (
            ours_tree.resolve(py, self.algorithm)?,
            theirs_tree.resolve(py, self.algorithm)?,
        );
        let options = MergeOptions::new().with_text_merge(text_merge);
        let merged = self.run(py, |batch| batch.merge_trees(base, ours, theirs, &options))?;
        Ok(merged.into())
    }

    /// Merge the trees of two versions, starting from their common ancestor.
    ///
    /// The versions can be in this batch, and the result is part of it.
    #[pyo3(signature = (ours_version, theirs_version, *, text_merge = false))]
    fn merge_versions(
        &self,
        py: Python<'_>,
        ours_version: DigestArg,
        theirs_version: DigestArg,
        text_merge: bool,
    ) -> PyResult<PyMergeResult> {
        let (ours, theirs) = (
            ours_version.resolve(py, self.algorithm)?,
            theirs_version.resolve(py, self.algorithm)?,
        );
        let options = MergeOptions::new().with_text_merge(text_merge);
        let merged = self.run(py, |batch| batch.merge_versions(ours, theirs, &options))?;
        Ok(merged.into())
    }

    /// Point a ref to *target* when `commit_refs` is called.
    ///
    /// *expect* says what the ref must be at that time.
    #[pyo3(signature = (key, target, *, meta = None, expect = None))]
    fn set_ref(
        &self,
        py: Python<'_>,
        key: String,
        target: DigestArg,
        meta: Option<&Bound<'_, PyDict>>,
        expect: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<()> {
        let target = target.resolve(py, self.algorithm)?;
        let meta = to_value_map(meta)?;
        let expect = self.expect(py, expect)?;
        self.run(py, |batch| batch.set_ref(key, target, meta, expect))
    }

    /// Remove a ref when `commit_refs` is called.
    ///
    /// *expect* says what the ref must be at that time.
    #[pyo3(signature = (key, *, expect = None))]
    fn remove_ref(
        &self,
        py: Python<'_>,
        key: String,
        expect: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<()> {
        let expect = self.expect(py, expect)?;
        self.run(py, |batch| batch.remove_ref(key, expect))
    }

    /// Point a ref in conflict to *target* when `commit_refs` is called.
    #[pyo3(signature = (key, target, *, meta = None))]
    fn resolve_ref(
        &self,
        py: Python<'_>,
        key: String,
        target: DigestArg,
        meta: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<()> {
        let target = target.resolve(py, self.algorithm)?;
        let meta = to_value_map(meta)?;
        self.run(py, |batch| batch.resolve_ref(key, target, meta))
    }

    /// Make the objects of the batch part of the store, and finish the batch.
    fn commit(&self, py: Python<'_>) -> PyResult<()> {
        self.finish(py, |batch| batch.commit())
    }

    /// Commit the objects, and change the refs of *namespace* in one step.
    ///
    /// This finishes the batch. Return the digest of the new version of the namespace.
    #[pyo3(signature = (
        namespace, *, base_version = None, headers = Vec::new(), attachments = BTreeMap::new(),
        receipt = None, restore_version = None
    ))]
    #[expect(clippy::too_many_arguments)]
    fn commit_refs(
        &self,
        py: Python<'_>,
        namespace: &str,
        base_version: Option<DigestArg>,
        headers: Vec<(String, Bound<'_, PyAny>)>,
        attachments: BTreeMap<String, DigestArg>,
        receipt: Option<DigestArg>,
        restore_version: Option<DigestArg>,
    ) -> PyResult<PyDigest> {
        let resolve = |digest: Option<DigestArg>| {
            digest
                .map(|digest| digest.resolve(py, self.algorithm))
                .transpose()
        };
        let mut options = RefCommitOptions::new();
        options.base_version = resolve(base_version)?;
        options.headers = to_headers(headers)?;
        options.attachments = resolve_map(py, attachments, self.algorithm)?;
        options.receipt = resolve(receipt)?;
        options.restore_version = resolve(restore_version)?;
        self.finish(py, |batch| batch.commit_refs(namespace, &options))
            .map(PyDigest)
    }

    /// Drop everything in the batch and finish it.
    fn abort(&self, py: Python<'_>) -> PyResult<()> {
        self.finish(py, |batch| {
            batch.abort();
            Ok(())
        })
    }

    /// Whether the batch was committed or dropped.
    #[getter]
    fn finished(&self) -> bool {
        match self.cell.try_lock() {
            Ok(guard) => guard.is_none(),
            Err(TryLockError::Poisoned(poisoned)) => poisoned.into_inner().is_none(),
            Err(TryLockError::WouldBlock) => false,
        }
    }

    fn __enter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    /// Commit an unfinished batch, or abort it when the block raised.
    fn __exit__(
        &self,
        py: Python<'_>,
        exc_type: &Bound<'_, PyAny>,
        _exc: &Bound<'_, PyAny>,
        _traceback: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        if self.finished() {
            return Ok(());
        }
        if exc_type.is_none() {
            self.commit(py)
        } else {
            self.abort(py)
        }
    }

    fn __repr__(&self) -> &'static str {
        if self.finished() {
            "<WriteBatch finished>"
        } else {
            "<WriteBatch open>"
        }
    }
}

impl PyWriteBatch {
    fn expect(&self, py: Python<'_>, expect: Option<&Bound<'_, PyAny>>) -> PyResult<RefExpect> {
        expect.map_or(Ok(RefExpect::Any), |expect| {
            to_expect(py, expect, self.algorithm)
        })
    }
}

/// An open object.
///
/// Several threads can read it at the same time.
#[pyclass(name = "ObjectReader", module = "livery.strongroom_rust", frozen)]
pub(crate) struct PyObjectReader(ObjectReader);

impl PyObjectReader {
    fn read_up_to(&self, offset: u64, size: usize) -> livery_strongroom::Result<Vec<u8>> {
        let left = self.0.len().saturating_sub(offset);
        let size = usize::try_from(left).map_or(size, |left| size.min(left));
        let mut data = vec![0; size];
        let mut filled = 0;
        while filled < size {
            let count = self
                .0
                .read_at(offset + filled as u64, &mut data[filled..])?;
            if count == 0 {
                break;
            }
            filled += count;
        }
        data.truncate(filled);
        Ok(data)
    }
}

#[pymethods]
impl PyObjectReader {
    fn __len__(&self) -> PyResult<usize> {
        usize::try_from(self.0.len())
            .map_err(|_| PyValueError::new_err("the object is too large for len(), use size"))
    }

    /// The size in bytes.
    #[getter]
    fn size(&self) -> u64 {
        self.0.len()
    }

    /// Return up to *size* bytes from *offset*.
    ///
    /// Fewer bytes come back only at the end.
    fn read_at<'py>(
        &self,
        py: Python<'py>,
        offset: u64,
        size: usize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let data = py.detach(|| self.read_up_to(offset, size));
        Ok(PyBytes::new(py, &map_store(py, data)?))
    }

    /// Fill *buffer* with the bytes from *offset*.
    ///
    /// Return how many there were.
    fn read_into_at(
        &self,
        py: Python<'_>,
        offset: u64,
        buffer: &Bound<'_, PyAny>,
    ) -> PyResult<usize> {
        let size = inspect_writable_buffer_len(py, buffer)?;
        let data = map_store(py, py.detach(|| self.read_up_to(offset, size)))?;
        copy_into_writable_buffer(py, buffer, &data)
    }

    /// Return the file that has the bytes, or `None`.
    ///
    /// There is none when the object is compressed.
    fn backing_file(&self, py: Python<'_>) -> Option<PyBackingSlice> {
        py.detach(|| self.0.backing_file()).map(PyBackingSlice)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "ObjectReader", &["size"])
    }
}

/// A sorted map from bytes to values, which stays fast when it is large.
///
/// It cannot change. `edit` makes a new map that shares most of its parts.
#[pyclass(name = "Map", module = "livery.strongroom_rust", frozen)]
pub(crate) struct PyMap(MapCell);

impl PyMap {
    fn run<T: Send>(
        &self,
        py: Python<'_>,
        act: impl FnOnce(&Map<'_>) -> livery_strongroom::Result<T> + Send,
    ) -> PyResult<T> {
        map_store(py, py.detach(|| act(self.0.borrow_dependent())))
    }
}

fn item<'py>(
    py: Python<'py>,
    (key, value): &(Vec<u8>, livery_strongroom::Value),
) -> PyResult<MapItem<'py>> {
    Ok((PyBytes::new(py, key), from_value(py, value)?))
}

#[pymethods]
impl PyMap {
    /// The digest of the map.
    #[getter]
    fn root(&self) -> PyDigest {
        PyDigest(self.0.borrow_dependent().root())
    }

    /// What the map is used for.
    #[getter]
    fn map_kind(&self) -> &'static str {
        self.0.borrow_dependent().map_kind().as_str()
    }

    fn __len__(&self, py: Python<'_>) -> PyResult<usize> {
        let count = self.run(py, |map| map.len())?;
        usize::try_from(count).map_err(|_| PyValueError::new_err("the map is too large for len()"))
    }

    /// Return the value of *key*, or *default*.
    #[pyo3(signature = (key, default = None))]
    fn get<'py>(
        &self,
        py: Python<'py>,
        key: &[u8],
        default: Option<Bound<'py, PyAny>>,
    ) -> PyResult<Option<Bound<'py, PyAny>>> {
        match self.run(py, |map| map.get(key))? {
            Some(value) => from_value(py, &value).map(Some),
            None => Ok(default),
        }
    }

    fn __contains__(&self, py: Python<'_>, key: &[u8]) -> PyResult<bool> {
        Ok(self.run(py, |map| map.get(key))?.is_some())
    }

    /// Return the keys and values from *start* up to, and without, *end*.
    #[pyo3(signature = (start = None, end = None))]
    fn range<'py>(
        &self,
        py: Python<'py>,
        start: Option<&[u8]>,
        end: Option<&[u8]>,
    ) -> PyResult<Vec<MapItem<'py>>> {
        let items = self.run(py, |map| map.range(start, end))?;
        items.iter().map(|pair| item(py, pair)).collect()
    }

    /// Return the key and value at position *index*, or `None`.
    fn rank<'py>(&self, py: Python<'py>, index: u64) -> PyResult<Option<MapItem<'py>>> {
        let found = self.run(py, |map| map.rank(index))?;
        found.as_ref().map(|pair| item(py, pair)).transpose()
    }

    /// Return the keys that differ in *other*.
    ///
    /// Parts that both maps share are skipped.
    fn diff(&self, py: Python<'_>, other: &Bound<'_, Self>) -> PyResult<Vec<PyDiffEntry>> {
        let other = other.get();
        let entries = self.run(py, |map| map.diff(other.0.borrow_dependent()))?;
        Ok(entries.into_iter().map(PyDiffEntry).collect())
    }

    /// Change the map in *batch* and return the root of the new map.
    fn edit(
        &self,
        py: Python<'_>,
        batch: &Bound<'_, PyWriteBatch>,
        mutations: Vec<PyMapMutation>,
    ) -> PyResult<PyDigest> {
        let map = self.0.borrow_dependent();
        let mutations: Vec<MapMutation> = mutations.into_iter().map(|item| item.0).collect();
        batch
            .get()
            .run(py, |batch| map.edit(batch, &mutations))
            .map(PyDigest)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "Map", &["root", "map_kind"])
    }
}

/// A tree that is written to a directory.
///
/// Several threads can read a view, and one can change it.
#[pyclass(name = "View", module = "livery.strongroom_rust", frozen)]
pub(crate) struct PyView(RwLock<ViewCell>);

impl PyView {
    /// Read the view. Any number of reads can run at the same time.
    fn read<T: Send>(
        &self,
        py: Python<'_>,
        act: impl FnOnce(&View<'_>) -> T + Send,
    ) -> PyResult<T> {
        let result = py.detach(|| {
            let guard = match self.0.try_read() {
                Ok(guard) => guard,
                Err(TryLockError::Poisoned(poisoned)) => poisoned.into_inner(),
                Err(TryLockError::WouldBlock) => return Err(Refused::Busy),
            };
            guard
                .borrow_dependent()
                .as_ref()
                .map(act)
                .ok_or(Refused::Finished)
        });
        result.map_err(|refused| refused.to_py("view"))
    }

    /// Change the view, alone.
    fn write<T: Send>(
        &self,
        py: Python<'_>,
        act: impl FnOnce(&mut Option<View<'_>>) -> Option<livery_strongroom::Result<T>> + Send,
    ) -> PyResult<T> {
        let result = py.detach(|| {
            let mut guard = match self.0.try_write() {
                Ok(guard) => guard,
                Err(TryLockError::Poisoned(poisoned)) => poisoned.into_inner(),
                Err(TryLockError::WouldBlock) => return Err(Refused::Busy),
            };
            guard
                .with_dependent_mut(|_, slot| act(slot))
                .ok_or(Refused::Finished)
        });
        map_store(py, result.map_err(|refused| refused.to_py("view"))?)
    }
}

#[pymethods]
impl PyView {
    /// The id of the view.
    #[getter]
    fn id(&self, py: Python<'_>) -> PyResult<String> {
        self.read(py, |view| view.id().to_owned())
    }

    /// The directory.
    #[getter]
    fn path<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py_path(py, &self.read(py, |view| view.path().to_path_buf())?)
    }

    /// The digest of the tree in the view.
    #[getter]
    fn tree(&self, py: Python<'_>) -> PyResult<PyDigest> {
        self.read(py, |view| view.tree()).map(PyDigest)
    }

    /// Whether the files are writable.
    #[getter]
    fn writable(&self, py: Python<'_>) -> PyResult<bool> {
        self.read(py, |view| view.writable())
    }

    /// The paths that a partial view has.
    ///
    /// Empty for a full view.
    #[getter]
    fn paths(&self, py: Python<'_>) -> PyResult<Vec<String>> {
        self.read(py, |view| view.paths().to_vec())
    }

    /// The unresolved conflicts by path.
    #[getter]
    fn conflicts(&self, py: Python<'_>) -> PyResult<BTreeMap<String, PyViewConflict>> {
        let conflicts = self.read(py, |view| view.conflicts().clone())?;
        Ok(conflicts
            .into_iter()
            .map(|(path, conflict)| (path, PyViewConflict(conflict)))
            .collect())
    }

    /// What the store remembers about the view.
    #[getter]
    fn record(&self, py: Python<'_>) -> PyResult<PyViewRecord> {
        self.read(py, |view| view.record().clone())
            .map(PyViewRecord)
    }

    /// Compare the files on disk with the tree.
    #[pyo3(signature = (*, filter = None))]
    fn status(&self, py: Python<'_>, filter: Option<&Bound<'_, PyAny>>) -> PyResult<PyViewStatus> {
        let mut filter = FilterArg::new(filter)?;
        let status = self.read(py, |view| {
            let mut options = StatusOptions::new();
            options.filter = filter.as_mut().map(FilterArg::as_dyn);
            view.status(&mut options)
        })?;
        match filter.and_then(FilterArg::into_raised) {
            Some(raised) => Err(raised),
            None => map_store(py, status).map(Into::into),
        }
    }

    /// Change the directory to another tree.
    ///
    /// Raises `FormatError` with the code `dirty_view` when files were changed, unless *force* is
    /// true.
    #[pyo3(signature = (tree, *, paths = None, force = false))]
    fn update(
        &self,
        py: Python<'_>,
        tree: DigestArg,
        paths: Option<Vec<String>>,
        force: bool,
    ) -> PyResult<PyViewStats> {
        let algorithm = self.read(py, |view| view.tree().algorithm())?;
        let tree = tree.resolve(py, algorithm)?;
        let stats = self.write(py, |slot| {
            slot.as_mut()
                .map(|view| view.update(tree, paths.as_deref(), force))
        })?;
        Ok(stats.into())
    }

    /// Resolve the conflict at *rel_path* with *choice*.
    fn resolve_conflict(
        &self,
        py: Python<'_>,
        rel_path: &str,
        choice: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        let choice = parse_choice(choice)?;
        self.write(py, |slot| {
            slot.as_mut()
                .map(|view| view.resolve_conflict(rel_path, choice))
        })
    }

    /// Write each side of the conflict at *rel_path* to a file next to it.
    fn materialize_conflict_sides(&self, py: Python<'_>, rel_path: &str) -> PyResult<()> {
        let result = self.read(py, |view| view.materialize_conflict_sides(rel_path))?;
        map_store(py, result)
    }

    /// Delete the directory and forget the view.
    fn remove(&self, py: Python<'_>) -> PyResult<()> {
        self.write(py, |slot| slot.take().map(View::remove))
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        if slf.get().read(slf.py(), |_| ()).is_err() {
            return Ok("<View in use or removed>".to_owned());
        }
        repr_of(slf, "View", &["id", "path", "tree"])
    }
}
