//! Unified high-level [`Store`] facade composing [`WriteBatch`], [`ObjectReader`],
//! [`Map`], and (under `#[cfg(feature = "fs")]`) [`View`] over content-addressed `.pack`
//! storage, incremental `index/midx`, disposable `index/dag`, and wait-free MVCC ref
//! namespaces.

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
#[cfg(feature = "fs")]
use std::fs;
#[cfg(feature = "fs")]
use std::path::{Path, PathBuf};
use std::str::FromStr;
use std::sync::Arc;
use std::time::Duration;

#[cfg(feature = "fs")]
use livery_os::{open_readonly_shared, read_bytes_retry, remove_sealed_all};

use crate::annotation::Annotation;
use crate::batch::WriteBatch;
use crate::bundle::{ExportOptions, ImportReport, export_pack, import_pack, missing_objects};
use crate::compact::{CompactOptions, CompactReport, compact};
use crate::compression::DEFAULT_MAX_PACK_ENTRY_BYTES;
use crate::dag::{first_parent_may_touch, merge_base};
use crate::diff::{DiffOptions, TreeDiffEntry, check_required_annotations, diff_trees, prefetch};
#[cfg(feature = "fs")]
use crate::digest::digest_stream;
use crate::digest::{Algorithm, DIGEST_SIZE, Digest};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::{Profile, validate_name};
#[cfg(feature = "fs")]
use crate::fetched_group::{MAX_GROUP_LEN, fetch_together};
#[cfg(all(feature = "fs", feature = "http"))]
use crate::http::fetch_url;
#[cfg(feature = "http")]
use crate::http::{HttpTier, HttpTierOptions};
use crate::manifest::{MANIFEST_NAME, Manifest};
use crate::map::Map;
use crate::merge::{MergeOptions, MergeResult};
use crate::objects::{
    ClockFn, EngineLimits, EvictScope, ObjectEngine, ObjectLocation, ObjectReader, ObjectStat,
    default_clock_fn,
};
use crate::policy::{DurabilityMode, NamespaceConfig, StoragePolicy};
use crate::records::{Subject, TierListing, Tombstone};
#[cfg(feature = "fs")]
use crate::records::{ViewRecord, validate_view_id};
use crate::refs::{DEFAULT_REF_LOCK_TIMEOUT, NamespaceOp, RefEngine, RefEntry};
use crate::sweep::{ProcStartProbe, SweepOptions, SweepReport, WalkTag, sweep, walk_reachable};
#[cfg(all(feature = "fs", feature = "http"))]
use crate::tier::too_long_error;
#[cfg(feature = "fs")]
use crate::tier::{FillPolicy, LocalTier, OriginHint};
use crate::tier::{Grant, HttpSource, ObjectMeta, Source, SourceLimits, Tier, TierCapabilities};
#[cfg(feature = "fs")]
use crate::views::{
    View, ViewOptions, ViewStats, canonicalize_view_target_path, check_same_view,
    check_view_objects, create_view_at, has_view_marker, object_path_or_extract, read_view_marker,
    view_record_key,
};

/// Thread-safe callback receiving human-readable diagnostics when a remote or mirror source
/// is skipped or unreachable.
pub type ProgressSink = Arc<dyn Fn(&str) + Send + Sync>;

/// Lifecycle presence state of an object [`Digest`] inside a [`Store`].
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum ObjectState {
    /// Object is locally present (packed or loose).
    Present,
    /// Object is not locally present and has no tombstone.
    Absent,
    /// Object was permanently erased and carries a [`Tombstone`].
    Erased,
}

impl ObjectState {
    /// Return the lowercase string tag (`"present"`, `"absent"`, or `"erased"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Present => "present",
            Self::Absent => "absent",
            Self::Erased => "erased",
        }
    }

    /// Parse `"present"`, `"absent"`, or `"erased"`.
    pub fn parse(s: &str) -> Result<Self> {
        match s {
            "present" => Ok(Self::Present),
            "absent" => Ok(Self::Absent),
            "erased" => Ok(Self::Erased),
            _ => Err(StoreError::format(
                FormatErrorKind::UnknownKind,
                format!("unknown object state {s:?}"),
            )),
        }
    }
}

impl fmt::Display for ObjectState {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ObjectState {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

/// Declared namespace name paired with its orthogonal [`NamespaceConfig`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Namespace {
    name: String,
    config: NamespaceConfig,
}

impl Namespace {
    /// Construct and validate a [`Namespace`].
    pub fn new(name: impl Into<String>, config: NamespaceConfig) -> Result<Self> {
        let name = name.into();
        if name.is_empty() || name.contains('/') || name.contains('\0') {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                format!("invalid namespace name {name:?}"),
            ));
        }
        validate_name(&name, Profile::Portable)?;
        Ok(Self { name, config })
    }

    /// Borrow the namespace name.
    #[inline]
    pub fn name(&self) -> &str {
        &self.name
    }

    /// Borrow the namespace policy configuration.
    #[inline]
    pub const fn config(&self) -> &NamespaceConfig {
        &self.config
    }
}

/// Configuration options passed to [`Store::create_in`], [`Store::open_in`], and (under
/// `#[cfg(feature = "fs")]`) [`Store::create`] / [`Store::open`].
#[derive(Clone)]
#[non_exhaustive]
pub struct StoreOptions {
    /// Declared ref namespaces and their policies.
    pub namespaces: Vec<Namespace>,
    /// Ordered read-through and origin sources consulted on cache misses and `fetch`.
    pub sources: Vec<Source>,
    /// Additional custom [`Tier`] instances appended after `sources`.
    pub extra_tiers: Vec<Arc<dyn Tier>>,
    /// When `true`, origin network URLs are never consulted.
    pub offline: bool,
    /// Optional diagnostic callback notified when a source is unreachable or lacks an object.
    pub progress: Option<ProgressSink>,
    /// Storage packing, compression, FastCDC, and default namespace policy.
    pub policy: StoragePolicy,
    /// Optional manifest filename portability profile (`create` / `create_in` only).
    pub profile: Option<Profile>,
    /// Optional explicit filesystem durability override.
    pub durability: Option<DurabilityMode>,
    /// Maximum wait time when acquiring `refs/<namespace>.lock` (`60s` by default).
    pub ref_lock_timeout: Duration,
    /// Maximum wait time when acquiring `index/seal.lock` (`60s` by default).
    ///
    /// Commits, sweeps, compactions and erasures take this lock in turn. A compaction holds
    /// it while it writes its packs, so a store with much to compact needs a longer wait. A
    /// commit that gives up loses what its batch staged.
    pub index_lock_timeout: Duration,
    /// Maximum uncompressed byte size permitted for any single `.pack` entry during pack
    /// reads and `import_pack` (`256 MiB` on native targets, `32 MiB` on `wasm32`).
    pub max_pack_entry_bytes: u64,
    /// Most bytes accepted from [`StoreOptions::sources`] and [`StoreOptions::extra_tiers`] in
    /// one reply.
    pub source_limits: SourceLimits,
    pub(crate) clock: Option<ClockFn>,
}

impl fmt::Debug for StoreOptions {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("StoreOptions")
            .field("namespaces", &self.namespaces)
            .field("sources", &self.sources)
            .field("extra_tiers_len", &self.extra_tiers.len())
            .field("offline", &self.offline)
            .field("has_progress", &self.progress.is_some())
            .field("policy", &self.policy)
            .field("profile", &self.profile)
            .field("durability", &self.durability)
            .field("ref_lock_timeout", &self.ref_lock_timeout)
            .field("index_lock_timeout", &self.index_lock_timeout)
            .field("max_pack_entry_bytes", &self.max_pack_entry_bytes)
            .field("source_limits", &self.source_limits)
            .field("has_custom_clock", &self.clock.is_some())
            .finish()
    }
}

impl Default for StoreOptions {
    fn default() -> Self {
        Self {
            namespaces: Vec::new(),
            sources: Vec::new(),
            extra_tiers: Vec::new(),
            offline: false,
            progress: None,
            policy: StoragePolicy::default(),
            profile: None,
            durability: None,
            ref_lock_timeout: DEFAULT_REF_LOCK_TIMEOUT,
            index_lock_timeout: crate::objects::DEFAULT_LOCK_TIMEOUT,
            max_pack_entry_bytes: DEFAULT_MAX_PACK_ENTRY_BYTES,
            source_limits: SourceLimits::default(),
            clock: None,
        }
    }
}

impl StoreOptions {
    /// Construct default [`StoreOptions`].
    pub fn new() -> Self {
        Self::default()
    }

    fn engine_limits(&self) -> Result<EngineLimits> {
        let threshold = self.policy.pack_threshold();
        if threshold > self.max_pack_entry_bytes {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPolicy,
                format!(
                    "pack_threshold {threshold} is over max_pack_entry_bytes {}, so the store \
                     could not read its own packs",
                    self.max_pack_entry_bytes
                ),
            ));
        }
        Ok(EngineLimits {
            max_pack_entry_bytes: self.max_pack_entry_bytes,
            lock_timeout: self.index_lock_timeout,
            sources: self.source_limits,
        })
    }

    /// Inject a custom host clock returning Unix epoch nanoseconds for writer leases,
    /// window cuts, and tombstones (required for non-zero timestamps on
    /// `wasm32-unknown-unknown`, and useful for deterministic tests).
    pub fn with_clock_ns<F>(mut self, clock: F) -> Self
    where
        F: Fn() -> u64 + Send + Sync + 'static,
    {
        self.clock = Some(Arc::new(clock));
        self
    }

    pub(crate) fn resolved_clock(&self) -> ClockFn {
        self.clock.clone().unwrap_or_else(default_clock_fn)
    }
}

/// Outcome report returned by [`Store::scrub`].
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub struct ScrubReport {
    /// Number of indexed objects verified end-to-end.
    pub checked: usize,
    /// Digests whose stored bytes failed hash or CRC verification.
    pub corrupt: Vec<Digest>,
}

struct ReportingTier {
    label: String,
    http_source: Option<HttpSource>,
    inner: Arc<dyn Tier>,
    progress: ProgressSink,
}

impl ReportingTier {
    fn report_unreachable(&self, err: &StoreError) {
        (self.progress)(&format!("{}: {err}", self.label));
    }

    fn report_get(&self, key: &str, reply: Result<Vec<u8>>) -> Result<Vec<u8>> {
        match reply {
            Ok(b) => Ok(b),
            Err(err @ StoreError::MissingObject { .. }) => {
                if let Some(ref http) = self.http_source {
                    (self.progress)(&format!("{}: HTTP 404", http.url(key)));
                }
                Err(err)
            }
            Err(err @ StoreError::Unreachable { .. }) => {
                self.report_unreachable(&err);
                Err(err)
            }
            Err(other) => Err(other),
        }
    }
}

impl Tier for ReportingTier {
    fn capabilities(&self) -> TierCapabilities {
        self.inner.capabilities()
    }

    fn get(&self, key: &str, grant: Option<&Grant>) -> Result<Vec<u8>> {
        self.report_get(key, self.inner.get(key, grant))
    }

    fn get_at_most(&self, key: &str, max_len: u64, grant: Option<&Grant>) -> Result<Vec<u8>> {
        self.report_get(key, self.inner.get_at_most(key, max_len, grant))
    }

    fn get_range(
        &self,
        key: &str,
        offset: u64,
        length: u64,
        grant: Option<&Grant>,
    ) -> Result<Vec<u8>> {
        match self.inner.get_range(key, offset, length, grant) {
            Ok(b) => Ok(b),
            Err(err @ StoreError::Unreachable { .. }) => {
                self.report_unreachable(&err);
                Err(err)
            }
            Err(other) => Err(other),
        }
    }

    fn get_ranges(
        &self,
        key: &str,
        ranges: &[(u64, u64)],
        grant: Option<&Grant>,
    ) -> Result<Vec<Vec<u8>>> {
        match self.inner.get_ranges(key, ranges, grant) {
            Ok(b) => Ok(b),
            Err(err @ StoreError::Unreachable { .. }) => {
                self.report_unreachable(&err);
                Err(err)
            }
            Err(other) => Err(other),
        }
    }

    fn head(&self, key: &str, grant: Option<&Grant>) -> Result<ObjectMeta> {
        match self.inner.head(key, grant) {
            Ok(m) => Ok(m),
            Err(err @ StoreError::Unreachable { .. }) => {
                self.report_unreachable(&err);
                Err(err)
            }
            Err(other) => Err(other),
        }
    }

    fn list(&self, prefix: &str, grant: Option<&Grant>) -> Result<Vec<ObjectMeta>> {
        match self.inner.list(prefix, grant) {
            Ok(m) => Ok(m),
            Err(err @ StoreError::Unreachable { .. }) => {
                self.report_unreachable(&err);
                Err(err)
            }
            Err(other) => Err(other),
        }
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

    #[cfg(feature = "fs")]
    fn local_path(&self, key: &str) -> Result<Option<PathBuf>> {
        self.inner.local_path(key)
    }
}

pub(crate) fn build_backends(
    sources: &[Source],
    extra_tiers: &[Arc<dyn Tier>],
    durability: DurabilityMode,
    progress: Option<&ProgressSink>,
) -> Result<Vec<Arc<dyn Tier>>> {
    #[cfg(not(feature = "fs"))]
    let _ = durability;
    let mut out: Vec<Arc<dyn Tier>> = Vec::new();
    for src in sources {
        match src {
            #[cfg(feature = "fs")]
            Source::Folder(folder) => {
                let backend: Arc<dyn Tier> =
                    Arc::new(LocalTier::new(folder.path(), durability, false));
                if let Some(sink) = progress {
                    out.push(Arc::new(ReportingTier {
                        label: folder.describe(),
                        http_source: None,
                        inner: backend,
                        progress: Arc::clone(sink),
                    }));
                } else {
                    out.push(backend);
                }
            }
            Source::Http(http) => {
                #[cfg(feature = "http")]
                {
                    let options = HttpTierOptions {
                        connect_timeout: http.connect_timeout(),
                        transfer_timeout: http.transfer_timeout(),
                        ..HttpTierOptions::default()
                    };
                    let backend: Arc<dyn Tier> =
                        Arc::new(HttpTier::new(http.base_url(), &options)?);
                    if let Some(sink) = progress {
                        out.push(Arc::new(ReportingTier {
                            label: http.describe(),
                            http_source: Some(http.clone()),
                            inner: backend,
                            progress: Arc::clone(sink),
                        }));
                    } else {
                        out.push(backend);
                    }
                }
                #[cfg(not(feature = "http"))]
                {
                    let _ = http;
                    return Err(StoreError::Unreachable {
                        status: None,
                        message: "http support is disabled in this build".to_owned(),
                    });
                }
            }
            Source::Origin(_) => {}
        }
    }
    for extra in extra_tiers {
        if let Some(sink) = progress {
            out.push(Arc::new(ReportingTier {
                label: "tier".to_owned(),
                http_source: None,
                inner: Arc::clone(extra),
                progress: Arc::clone(sink),
            }));
        } else {
            out.push(Arc::clone(extra));
        }
    }
    Ok(out)
}

/// Order the failures of several mirrors by how much they tell the caller: wrong bytes, a
/// denied request, a mirror that did not answer, and last a mirror without the object.
#[cfg(feature = "fs")]
fn fetch_failure_rank(err: &StoreError) -> u8 {
    match err {
        StoreError::Integrity { .. } | StoreError::Format { .. } => 3,
        StoreError::PolicyDenied { .. } => 2,
        StoreError::Unreachable {
            status: Some(404 | 410),
            ..
        }
        | StoreError::MissingObject { .. } => 0,
        _ => 1,
    }
}

/// Content-addressed store for files, directory trees and versioned data.
///
/// `Store` is the read, inspection, maintenance, and factory handle of the 5-handle API:
/// - All object, tree, map, and ref mutations go through [`Store::batch`] -> [`WriteBatch`].
/// - Random-access object reads and loose passthrough backing go through
///   [`Store::open_object`] / [`Store::open_recipe`] -> [`ObjectReader`].
/// - Sorted `SRP1` map queries go through [`Store::map`] -> [`Map`].
/// - Zero-copy host checkouts (`#[cfg(feature = "fs")]`) go through [`Store::view`] /
///   [`Store::open_view`] -> [`View`].
///
/// Dropping a `Store` releases in-memory handles without deleting files; call
/// [`Store::remove`] to remove the store's persisted keys or directory.
pub struct Store {
    engine: Arc<ObjectEngine>,
    ref_engine: RefEngine,
    namespaces: BTreeMap<String, Namespace>,
    sources: Vec<Source>,
    offline: bool,
    #[cfg_attr(not(feature = "fs"), allow(dead_code))]
    progress: Option<ProgressSink>,
}

impl fmt::Debug for Store {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let mut s = f.debug_struct("Store");
        #[cfg(feature = "fs")]
        if let Some(lt) = self.engine.local_tier() {
            s.field("root", &lt.root());
        }
        s.field("manifest", &self.engine.manifest())
            .field("namespaces", &self.namespaces.keys().collect::<Vec<_>>())
            .field("offline", &self.offline)
            .finish_non_exhaustive()
    }
}

impl Store {
    fn from_parts(engine: Arc<ObjectEngine>, options: &StoreOptions) -> Result<Self> {
        let mut ns_map = BTreeMap::new();
        let mut cfg_map = BTreeMap::new();
        for ns in &options.namespaces {
            cfg_map.insert(ns.name().to_owned(), ns.config().clone());
            ns_map.insert(ns.name().to_owned(), ns.clone());
        }
        let ref_engine =
            RefEngine::with_lock_timeout(Arc::clone(&engine), cfg_map, options.ref_lock_timeout)?;
        Ok(Self {
            engine,
            ref_engine,
            namespaces: ns_map,
            sources: options.sources.clone(),
            offline: options.offline,
            progress: options.progress.clone(),
        })
    }

    /// Create a new Strongroom store inside any [`Tier`] (such as [`crate::MemoryTier`],
    /// [`crate::LocalTier`], or a custom OPFS/R2 `Tier`).
    ///
    /// The store has no lock files here, so only one handle may write to `tier` at a time.
    /// Two handles that write can overwrite each other's index and refs. Threads can share
    /// one handle.
    pub fn create_in(
        tier: Arc<dyn Tier>,
        algorithm: Algorithm,
        options: &StoreOptions,
    ) -> Result<Self> {
        algorithm.ensure_enabled()?;
        let eff_durability = options
            .durability
            .unwrap_or_else(|| options.policy.default_namespace().durability());
        let backends = build_backends(
            &options.sources,
            &options.extra_tiers,
            eff_durability,
            options.progress.as_ref(),
        )?;
        let engine = Arc::new(ObjectEngine::create_in(
            tier,
            #[cfg(feature = "fs")]
            None,
            algorithm,
            options.profile,
            options.policy.clone(),
            backends,
            options.durability,
            options.engine_limits()?,
            options.resolved_clock(),
        )?);
        Self::from_parts(engine, options)
    }

    /// Open an existing Strongroom store inside any [`Tier`].
    ///
    /// The store has no lock files here, so only one handle may write to `tier` at a time.
    /// Two handles that write can overwrite each other's index and refs. Threads can share
    /// one handle.
    pub fn open_in(tier: Arc<dyn Tier>, options: &StoreOptions) -> Result<Self> {
        let raw = tier.get(MANIFEST_NAME, None).map_err(|err| match err {
            StoreError::MissingObject { .. } => StoreError::Manifest {
                message: format!("no {MANIFEST_NAME} in tier"),
            },
            other => other,
        })?;
        let manifest = Manifest::decode(&raw).map_err(|err| match err {
            StoreError::Format {
                kind: FormatErrorKind::UnknownAlgorithm,
                ..
            } => err,
            other => StoreError::Manifest {
                message: other.to_string(),
            },
        })?;
        manifest.algorithm().ensure_enabled()?;
        let eff_durability = options
            .durability
            .unwrap_or_else(|| options.policy.default_namespace().durability());
        let backends = build_backends(
            &options.sources,
            &options.extra_tiers,
            eff_durability,
            options.progress.as_ref(),
        )?;
        let engine = Arc::new(ObjectEngine::open_in(
            tier,
            #[cfg(feature = "fs")]
            None,
            manifest,
            options.policy.clone(),
            backends,
            options.durability,
            options.engine_limits()?,
            options.resolved_clock(),
        )?);
        Self::from_parts(engine, options)
    }

    /// Create a new host-filesystem Strongroom store at `root`.
    #[cfg(feature = "fs")]
    pub fn create(
        root: impl AsRef<Path>,
        algorithm: Algorithm,
        options: &StoreOptions,
    ) -> Result<Self> {
        algorithm.ensure_enabled()?;
        let eff_durability = options
            .durability
            .unwrap_or_else(|| options.policy.default_namespace().durability());
        let backends = build_backends(
            &options.sources,
            &options.extra_tiers,
            eff_durability,
            options.progress.as_ref(),
        )?;
        let local = LocalTier::new(root.as_ref(), eff_durability, false);
        let tier: Arc<dyn Tier> = Arc::new(local.clone());
        let engine = Arc::new(ObjectEngine::create_in(
            tier,
            Some(local),
            algorithm,
            options.profile,
            options.policy.clone(),
            backends,
            options.durability,
            options.engine_limits()?,
            options.resolved_clock(),
        )?);
        Self::from_parts(engine, options)
    }

    /// Open an existing host-filesystem Strongroom store at `root`.
    #[cfg(feature = "fs")]
    pub fn open(root: impl AsRef<Path>, options: &StoreOptions) -> Result<Self> {
        let root_buf = root.as_ref().to_path_buf();
        let manifest_path = root_buf.join(MANIFEST_NAME);
        if !manifest_path.is_file() {
            return Err(StoreError::Manifest {
                message: format!("no {MANIFEST_NAME} in {}", root_buf.display()),
            });
        }
        let raw = read_bytes_retry(&manifest_path)?;
        let manifest = Manifest::decode(&raw).map_err(|err| match err {
            StoreError::Format {
                kind: FormatErrorKind::UnknownAlgorithm,
                ..
            } => err,
            other => StoreError::Manifest {
                message: other.to_string(),
            },
        })?;
        manifest.algorithm().ensure_enabled()?;
        let eff_durability = options
            .durability
            .unwrap_or_else(|| options.policy.default_namespace().durability());
        let backends = build_backends(
            &options.sources,
            &options.extra_tiers,
            eff_durability,
            options.progress.as_ref(),
        )?;
        let local = LocalTier::new(root_buf, eff_durability, false);
        let tier: Arc<dyn Tier> = Arc::new(local.clone());
        let engine = Arc::new(ObjectEngine::open_in(
            tier,
            Some(local),
            manifest,
            options.policy.clone(),
            backends,
            options.durability,
            options.engine_limits()?,
            options.resolved_clock(),
        )?);
        Self::from_parts(engine, options)
    }

    /// Close this handle and delete all store data (using [`livery_os::remove_sealed_all`]
    /// on `LocalTier`, or removing all listed keys on a generic [`Tier`]).
    pub fn remove(self) -> Result<()> {
        #[cfg(feature = "fs")]
        if let Some(lt) = self.engine.local_tier() {
            let root = lt.root().to_path_buf();
            self.engine.clear_caches();
            drop(self);
            if fs::symlink_metadata(&root).is_ok() {
                remove_sealed_all(&root)?;
            }
            return Ok(());
        }

        let tier = Arc::clone(self.engine.tier());
        self.engine.clear_caches();
        drop(self);
        for meta in tier.list("", None)? {
            tier.remove(meta.key(), None)?;
        }
        Ok(())
    }

    /// Borrow the primary backing [`Tier`] of this store.
    #[inline]
    pub fn tier(&self) -> &Arc<dyn Tier> {
        self.engine.tier()
    }

    /// Borrow the store root directory path (panics only if called on a non-`LocalTier`
    /// store created via [`Store::create_in`]).
    #[cfg(feature = "fs")]
    #[inline]
    pub fn root(&self) -> &Path {
        self.engine.root()
    }

    /// Borrow the store [`Manifest`].
    #[inline]
    pub fn manifest(&self) -> &Manifest {
        self.engine.manifest()
    }

    /// Return the store hash [`Algorithm`].
    #[inline]
    pub fn algorithm(&self) -> Algorithm {
        self.engine.manifest().algorithm()
    }

    /// Borrow the store [`StoragePolicy`].
    #[inline]
    pub fn policy(&self) -> &StoragePolicy {
        self.engine.policy()
    }

    /// Borrow declared [`Namespace`] definitions keyed by name.
    #[inline]
    pub const fn namespaces(&self) -> &BTreeMap<String, Namespace> {
        &self.namespaces
    }

    /// Borrow configured [`Source`] descriptors.
    #[inline]
    pub fn sources(&self) -> &[Source] {
        &self.sources
    }

    /// Return `true` when origin network fetches are disabled.
    #[inline]
    pub const fn offline(&self) -> bool {
        self.offline
    }

    #[inline]
    pub(crate) const fn engine(&self) -> &Arc<ObjectEngine> {
        &self.engine
    }

    #[inline]
    pub(crate) const fn ref_engine(&self) -> &RefEngine {
        &self.ref_engine
    }

    fn raw_digest(&self, digest: Digest) -> Result<[u8; DIGEST_SIZE]> {
        let expected_alg = self.algorithm();
        if digest.algorithm() != expected_alg {
            return Err(StoreError::format(
                FormatErrorKind::UnknownAlgorithm,
                format!(
                    "digest {digest} uses algorithm {:?}, expected {:?}",
                    digest.algorithm().as_str(),
                    expected_alg.as_str()
                ),
            ));
        }
        Ok(*digest.as_bytes())
    }

    #[inline]
    fn to_digest(&self, raw: [u8; DIGEST_SIZE]) -> Digest {
        Digest::from_array_unchecked(self.algorithm(), raw)
    }

    // ---- WriteBatch transaction factory ----

    /// Open a new private-staging [`WriteBatch`] protected by an active writer lease and
    /// append-only `index/writers/<id>.roots` deduplication log.
    pub fn batch(&self) -> Result<WriteBatch<'_>> {
        WriteBatch::new(self)
    }

    // ---- Object read, inspection, and fetch operations ----

    /// Read and verify the full raw uncompressed byte payload of `digest` without
    /// auto-expanding `SRR1` recipes.
    ///
    /// An object that is not here is read from the configured sources, in order, and saved.
    /// It is held in memory as a whole, and [`StoreOptions::source_limits`] sets how large it
    /// may be.
    pub fn get(&self, digest: Digest) -> Result<Vec<u8>> {
        let raw = self.raw_digest(digest)?;
        self.engine.get(&raw, None)
    }

    /// Open a verified raw random-access [`ObjectReader`] over `digest` (verifying `blake3`
    /// Bao slices on loose objects without auto-expanding `SRR1` recipe payloads; use
    /// [`Store::open_recipe`] to read logical bytes through an `SRR1` recipe).
    pub fn open_object(&self, digest: Digest) -> Result<ObjectReader> {
        let raw = self.raw_digest(digest)?;
        self.engine.open_object(&raw)
    }

    /// Open a verified logical random-access [`ObjectReader`] binary-searching an explicit
    /// `SRR1` `Recipe` object (`EntryKind::ChunkedBlob` /
    /// `EntryKind::ChunkedExecutable`).
    pub fn open_recipe(&self, digest: Digest) -> Result<ObjectReader> {
        let raw = self.raw_digest(digest)?;
        self.engine.open_recipe(&raw)
    }

    /// Inspect the local [`ObjectStat`] (`location`, `size`, `pack_name`) of `digest`.
    pub fn stat(&self, digest: Digest) -> Result<ObjectStat> {
        let raw = self.raw_digest(digest)?;
        Ok(self.engine.stat_for_reading(&raw))
    }

    /// Return the high-level [`ObjectState`] (`Present`, `Absent`, or `Erased`) of `digest`.
    pub fn state(&self, digest: Digest) -> Result<ObjectState> {
        let st = self.stat(digest)?;
        Ok(match st.location() {
            ObjectLocation::Erased => ObjectState::Erased,
            ObjectLocation::Absent => ObjectState::Absent,
            ObjectLocation::Packed | ObjectLocation::Loose => ObjectState::Present,
        })
    }

    #[cfg(feature = "fs")]
    fn try_reference_folder_path(&self, raw: &[u8; DIGEST_SIZE]) -> Result<Option<PathBuf>> {
        let rel_key = self.engine.loose_key(raw);
        let alg = self.algorithm();
        for src in &self.sources {
            if let Source::Folder(folder) = src
                && folder.fill() == FillPolicy::Reference
            {
                let candidate = folder.path().join(&rel_key);
                if candidate.is_file() {
                    let mut fh = open_readonly_shared(&candidate)?;
                    let actual = digest_stream(&mut fh, alg)?;
                    if actual.as_bytes() == raw {
                        return Ok(Some(candidate));
                    }
                }
            }
        }
        Ok(None)
    }

    /// Return a verified local read-only file path for `digest`.
    ///
    /// - Loose objects resolve directly to `objects/<algorithm>/<xx>/<rest>`.
    /// - Packed objects, which include the chunks of a chunked file, extract on demand into
    ///   `index/extracted/<hex>` (`0o444`, zero `.x` suffix on any OS).
    /// - Reference [`crate::FolderSource`] mirrors answer directly without copying.
    #[cfg(feature = "fs")]
    pub fn path(&self, digest: Digest) -> Result<PathBuf> {
        let raw = self.raw_digest(digest)?;
        let loc = self.engine.stat_raw(&raw).location();
        if loc == ObjectLocation::Erased {
            return Err(StoreError::ErasedObject {
                message: format!("object {digest} is erased"),
            });
        }
        if loc == ObjectLocation::Absent
            && let Some(ref_path) = self.try_reference_folder_path(&raw)?
        {
            return Ok(ref_path);
        }
        object_path_or_extract(&self.engine, &raw)
    }

    /// Ensure `digest` is verified and locally addressable, consulting configured
    /// [`crate::FolderSource`] / [`HttpSource`] mirrors and (when `!offline`) matching
    /// [`OriginHint`]s, returning its local read-only file path.
    #[cfg(feature = "fs")]
    pub fn fetch(&self, digest: Digest, origin: Option<&OriginHint>) -> Result<PathBuf> {
        let raw = self.raw_digest(digest)?;
        match self.engine.stat_raw(&raw).location() {
            ObjectLocation::Erased => {
                return Err(StoreError::ErasedObject {
                    message: format!("object {digest} is erased"),
                });
            }
            ObjectLocation::Packed | ObjectLocation::Loose => {
                return self.path(digest);
            }
            ObjectLocation::Absent => {}
        }

        if let Some(ref_path) = self.try_reference_folder_path(&raw)? {
            return Ok(ref_path);
        }

        self.fetch_missing(digest, &raw, origin)?;
        self.path(digest)
    }

    /// Bring all of `digests` into this store, in fewer requests than a [`Store::fetch`] of
    /// each.
    ///
    /// Use it before reading many objects that a source has. Objects that lie close together
    /// in a pack of the source come in one request, and what was fetched is saved together.
    /// [`Store::get`] and [`Store::path`] then find the objects here. An object that is here
    /// already costs no request.
    ///
    /// Of a chunked file this fetches the recipe and not the chunks. An object in a
    /// [`crate::FolderSource`] with [`FillPolicy::Reference`] stays there, as with
    /// [`Store::fetch`].
    ///
    /// # Errors
    ///
    /// Fails for the first object in `digests` that was erased, that no source has, or that
    /// cannot be saved. The objects that were fetched before that stay in the store.
    #[cfg(feature = "fs")]
    pub fn fetch_many(&self, digests: &[Digest]) -> Result<()> {
        /// How many requests are sent at the same time.
        const WORKERS: usize = 4;

        // A longer object is saved as a loose file, and comes in a request of its own.
        let max_len = self.engine.policy().pack_threshold();
        for group in digests.chunks(MAX_GROUP_LEN) {
            let mut missing = Vec::new();
            let mut index = self.engine.index_snapshot();
            for &digest in group {
                let raw = self.raw_digest(digest)?;
                if !index.has(&raw) && self.try_reference_folder_path(&raw)?.is_none() {
                    missing.push((digest, raw));
                }
            }
            let wanted = missing.iter().map(|(_, raw)| (*raw, max_len)).collect();
            fetch_together(&self.engine, wanted, WORKERS);
            let mut index = self.engine.index_snapshot();
            for (digest, raw) in missing {
                if self.engine.is_erased(&raw) {
                    return Err(StoreError::ErasedObject {
                        message: format!("object {digest} is erased"),
                    });
                }
                if !index.has(&raw) {
                    self.fetch_missing(digest, &raw, None)?;
                }
            }
        }
        Ok(())
    }

    /// Save an object that is not here, from a source or from an origin that has it.
    #[cfg(feature = "fs")]
    fn fetch_missing(
        &self,
        digest: Digest,
        raw: &[u8; DIGEST_SIZE],
        origin: Option<&OriginHint>,
    ) -> Result<()> {
        let mut failure = match self.engine.ensure_local(raw) {
            Ok(()) => return Ok(()),
            Err(StoreError::MissingObject { .. }) => None,
            Err(
                err @ (StoreError::Integrity { .. }
                | StoreError::Format { .. }
                | StoreError::Unreachable { .. }),
            ) => Some(err),
            Err(other) => return Err(other),
        };

        if !self.offline {
            let configured = self.sources.iter().filter_map(|source| match source {
                Source::Origin(hint) => Some(hint),
                _ => None,
            });
            let hints = origin
                .into_iter()
                .chain(configured)
                .filter(|hint| hint.digest() == digest);
            for hint in hints {
                let Some(err) = self.fetch_origin(raw, hint)? else {
                    return Ok(());
                };
                if let Some(ref sink) = self.progress {
                    sink(&format!("{}: {err}", hint.url()));
                }
                let known = failure.as_ref().map_or(0, fetch_failure_rank);
                if fetch_failure_rank(&err) > known {
                    failure = Some(err);
                }
            }
        }

        Err(failure.unwrap_or_else(|| StoreError::MissingObject {
            message: format!("object {digest} is absent"),
        }))
    }

    /// Store the object behind one origin URL. Returns what was wrong with the origin, if
    /// anything, so that the caller can ask the next one. A failure of the store itself is an
    /// `Err`.
    #[cfg(all(feature = "fs", feature = "http"))]
    fn fetch_origin(
        &self,
        digest: &[u8; DIGEST_SIZE],
        hint: &OriginHint,
    ) -> Result<Option<StoreError>> {
        /// Remembers the error that ended a response body, which tells it apart from an
        /// error of the local disk.
        struct Body {
            response: crate::http::FetchedResponse,
            /// Bytes that may still arrive.
            left: u64,
            error: Option<BodyError>,
        }

        enum BodyError {
            Broken(String),
            TooLong,
        }

        impl std::io::Read for Body {
            fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
                let read = self.response.read(buf);
                match &read {
                    Ok(count) => match self.left.checked_sub(*count as u64) {
                        Some(left) => self.left = left,
                        None => {
                            self.error = Some(BodyError::TooLong);
                            return Err(std::io::Error::other("the body is too long"));
                        }
                    },
                    Err(err) if err.kind() != std::io::ErrorKind::Interrupted => {
                        self.error = Some(BodyError::Broken(err.to_string()));
                    }
                    Err(_) => {}
                }
                read
            }
        }

        let response = match fetch_url(
            hint.url(),
            hint.connect_timeout(),
            hint.transfer_timeout(),
            &[],
        ) {
            Ok(response) => response,
            Err(err) => return Ok(Some(err)),
        };
        let max_len = self.engine.source_limits().origin_bytes;
        let mut body = Body {
            response,
            left: max_len,
            error: None,
        };
        let mut batch = self.batch()?;
        let stored = batch.put_unchunked_stream(&mut body, Some(digest));
        match stored {
            Ok(_) => {
                batch.commit()?;
                Ok(None)
            }
            Err(err @ StoreError::Integrity { .. }) => Ok(Some(err)),
            Err(err) => match body.error {
                Some(BodyError::Broken(reason)) => Ok(Some(StoreError::Unreachable {
                    status: None,
                    message: format!("{}: body ended early: {reason}", hint.url()),
                })),
                Some(BodyError::TooLong) => Ok(Some(too_long_error(hint.url(), max_len))),
                None => Err(err),
            },
        }
    }

    #[cfg(all(feature = "fs", not(feature = "http")))]
    #[expect(clippy::unused_self, clippy::unnecessary_wraps)]
    fn fetch_origin(
        &self,
        _digest: &[u8; DIGEST_SIZE],
        _hint: &OriginHint,
    ) -> Result<Option<StoreError>> {
        Ok(Some(StoreError::Unreachable {
            status: None,
            message: "http support is disabled in this build".to_owned(),
        }))
    }

    /// Return all indexed local object [`Digest`]s in sorted order.
    pub fn objects(&self) -> Result<Vec<Digest>> {
        let midx = self.engine.load_or_sync_full_midx()?;
        Ok(midx.digests().iter().map(|d| self.to_digest(*d)).collect())
    }

    /// Return the set of all object [`Digest`]s reachable from `root` (tolerating absent
    /// leaf blobs).
    pub fn reachable(&self, root: Digest) -> Result<BTreeSet<Digest>> {
        let raw_root = self.raw_digest(root)?;
        let (live, _) = walk_reachable(
            &self.engine,
            &[(raw_root, WalkTag::UntypedRoot)],
            &BTreeSet::new(),
            None,
            true,
        )?;
        Ok(live.into_iter().map(|d| self.to_digest(d)).collect())
    }

    // ---- Sorted Map handle ----

    /// Open a read-only [`Map`] handle over an `SRP1` prolly map `root`.
    pub fn map(&self, root: Digest) -> Result<Map<'_>> {
        Map::open(self, root)
    }

    // ---- Wait-free MVCC Ref queries ----

    /// List [`RefEntry`] records in `namespace` matching optional `prefix` wait-free.
    pub fn refs(
        &self,
        namespace: &str,
        prefix: Option<&str>,
    ) -> Result<BTreeMap<String, RefEntry>> {
        self.ref_engine.list_refs(namespace, prefix)
    }

    /// Read one [`RefEntry`] (`target`, `meta`, `candidates`) in `namespace` wait-free.
    pub fn ref_entry(&self, namespace: &str, key: &str) -> Result<Option<RefEntry>> {
        self.ref_engine.ref_entry(namespace, key)
    }

    /// Return the current 32-byte `SRV1` head [`Digest`] of `namespace` wait-free.
    pub fn head_version(&self, namespace: &str) -> Result<Option<Digest>> {
        Ok(self
            .ref_engine
            .head_version_digest(namespace)?
            .map(|d| self.to_digest(d)))
    }

    /// Return `namespace` operation history in deduplicated BFS order from the current
    /// head, stopping cleanly at per-namespace `index/pruned/*.cbor` window boundaries.
    pub fn namespace_history(
        &self,
        namespace: &str,
        limit: Option<usize>,
    ) -> Result<Vec<NamespaceOp>> {
        self.ref_engine.namespace_history(namespace, limit)
    }

    // ---- DAG, diff, merge, and pack-transfer operations ----

    /// Return sorted maximal lowest common ancestors of `SRV1` versions `v1` and `v2`.
    pub fn merge_base(&self, v1: Digest, v2: Digest) -> Result<Vec<Digest>> {
        let r1 = self.raw_digest(v1)?;
        let r2 = self.raw_digest(v2)?;
        Ok(merge_base(&self.engine, &r1, &r2)?
            .into_iter()
            .map(|d| self.to_digest(d))
            .collect())
    }

    /// Test in `O(1)` via `index/dag`'s first-parent changed-path Bloom filter whether
    /// `version`'s first-parent diff (`diff_trees(p0.tree, version.tree)`) may have
    /// touched `rel_path` (or any descendant under `rel_path`).
    pub fn first_parent_may_touch(&self, version: Digest, rel_path: &str) -> Result<bool> {
        let raw_v = self.raw_digest(version)?;
        first_parent_may_touch(&self.engine, &raw_v, rel_path)
    }

    /// Compute the recursive structural diff transforming `old_tree` into `new_tree`, in path
    /// order.
    ///
    /// A few objects can name a directory many times, so the result can be far larger than
    /// the trees. [`DiffOptions::max_entries`] limits it.
    pub fn diff_trees(
        &self,
        old_tree: Option<Digest>,
        new_tree: Option<Digest>,
        options: &DiffOptions,
    ) -> Result<Vec<TreeDiffEntry>> {
        let old_raw = old_tree.map(|d| self.raw_digest(d)).transpose()?;
        let new_raw = new_tree.map(|d| self.raw_digest(d)).transpose()?;
        diff_trees(&self.engine, old_raw.as_ref(), new_raw.as_ref(), options)
    }

    /// Perform a conflict-preserving algebraic 3-way merge of directory trees and commit
    /// any newly synthesized tree/text objects durably into the store.
    pub fn merge_trees(
        &self,
        base_tree: Option<Digest>,
        ours_tree: Digest,
        theirs_tree: Digest,
        options: &MergeOptions,
    ) -> Result<MergeResult> {
        let mut batch = self.batch()?;
        let res = batch.merge_trees(base_tree, ours_tree, theirs_tree, options)?;
        batch.commit()?;
        Ok(res)
    }

    /// Merge two `SRV1` versions using [`Store::merge_base`] and [`Store::merge_trees`],
    /// committing any newly synthesized tree/text objects durably into the store.
    pub fn merge_versions(
        &self,
        ours_version: Digest,
        theirs_version: Digest,
        options: &MergeOptions,
    ) -> Result<MergeResult> {
        let mut batch = self.batch()?;
        let res = batch.merge_versions(ours_version, theirs_version, options)?;
        batch.commit()?;
        Ok(res)
    }

    /// Return post-order object [`Digest`]s reachable from `want_roots` minus the
    /// transitive closure of locally present `have_roots`.
    pub fn missing_objects(
        &self,
        want_roots: &[Digest],
        have_roots: &[Digest],
    ) -> Result<Vec<Digest>> {
        let raw_want: Vec<[u8; DIGEST_SIZE]> = want_roots
            .iter()
            .map(|d| self.raw_digest(*d))
            .collect::<Result<_>>()?;
        let raw_have: Vec<[u8; DIGEST_SIZE]> = have_roots
            .iter()
            .map(|d| self.raw_digest(*d))
            .collect::<Result<_>>()?;
        Ok(missing_objects(&self.engine, &raw_want, &raw_have)?
            .into_iter()
            .map(|d| self.to_digest(d))
            .collect())
    }

    /// Export a `.pack` stream containing the post-order closure of `want_roots` minus
    /// `have_roots` according to `opts` (`thin = false` self-contained or `thin = true`
    /// wire-only thin pack).
    pub fn export_pack(
        &self,
        want_roots: &[Digest],
        have_roots: &[Digest],
        opts: &ExportOptions,
    ) -> Result<Vec<u8>> {
        let raw_want: Vec<[u8; DIGEST_SIZE]> = want_roots
            .iter()
            .map(|d| self.raw_digest(*d))
            .collect::<Result<_>>()?;
        let raw_have: Vec<[u8; DIGEST_SIZE]> = have_roots
            .iter()
            .map(|d| self.raw_digest(*d))
            .collect::<Result<_>>()?;
        export_pack(&self.engine, &raw_want, &raw_have, opts)
    }

    /// Verify end-to-end and import a self-contained (`flags == 0`) or wire-only thin
    /// (`PACK_FLAG_THIN`) `.pack` payload into this store, thickening thin packs on
    /// landing.
    pub fn import_pack(&self, pack_bytes: &[u8]) -> Result<ImportReport> {
        import_pack(self, pack_bytes)
    }

    // ---- Zero-copy Views (`#[cfg(feature = "fs")]`) ----

    #[cfg(feature = "fs")]
    pub(crate) fn save_view_record(&self, rec: &ViewRecord) -> Result<()> {
        let rel_key = view_record_key(rec.id());
        self.engine
            .tier()
            .put(&rel_key, &rec.encode(), false, None)?;
        Ok(())
    }

    /// Materialise `tree` at checkout path `at` using parallel staged zero-copy placement,
    /// record a canonical absolute path in `index/views/<id>.cbor`, and return
    /// `(View, ViewStats)`.
    ///
    /// The view appears at `at` complete or not at all. Its files are not flushed to the
    /// disk, whatever [`StoreOptions::durability`] says, because the store has them. After a
    /// power loss, remove a view that was placed shortly before, and place it again.
    ///
    /// # Errors
    ///
    /// Refuses, before `at` exists, a malformed or used [`ViewOptions::id`], a root entry
    /// named like the view marker, and a symlink that leads out of the view.
    #[cfg(feature = "fs")]
    pub fn view(
        &self,
        tree: Digest,
        at: impl AsRef<Path>,
        opts: &ViewOptions,
    ) -> Result<(View<'_>, ViewStats)> {
        let raw_root = self.raw_digest(tree)?;
        let canon_at = canonicalize_view_target_path(at.as_ref())?;
        if let Some(id) = opts.id.as_deref() {
            self.check_new_view_id(id, &canon_at)?;
        }
        let profile = opts
            .profile
            .or_else(|| self.manifest().profile())
            .unwrap_or(Profile::Portable);
        // The view's record is what keeps its objects, and it is written last.
        let _lease = self.keep_during_view(raw_root)?;
        let (marker, stats) = create_view_at(&self.engine, &raw_root, &canon_at, profile, opts)?;
        let rec = ViewRecord::new(
            marker.view_id(),
            canon_at.to_string_lossy(),
            tree,
            marker.settings().clone(),
            marker.conflicts().clone(),
        )?;
        self.save_view_record(&rec)?;
        Ok((View::new(self, rec), stats))
    }

    /// Refuse a caller's view `id` that is malformed or belongs to a view elsewhere.
    ///
    /// The record is read by key, so an id that differs only by case also counts as in use
    /// where the store's file system ignores case.
    #[cfg(feature = "fs")]
    fn check_new_view_id(&self, id: &str, at: &Path) -> Result<()> {
        validate_view_id(id)?;
        let Some(raw) = self.engine.tier_get_optional(&view_record_key(id))? else {
            return Ok(());
        };
        let rec = ViewRecord::decode(&raw, self.algorithm())?;
        if rec.id() == id && Path::new(rec.at()) == at {
            return Ok(());
        }
        Err(StoreError::format(
            FormatErrorKind::ViewExists,
            format!(
                "view id {id:?} is in use by the view at {}; remove or forget that view, or \
                 pick another id",
                rec.at()
            ),
        ))
    }

    /// Refuse to open the directory `found` under `rec` while the view is still at the path
    /// that `rec` has.
    ///
    /// A copy of a view directory carries the marker of the original. Every operation on the
    /// handle would act on one of the two, and the caller cannot tell which. Without the
    /// original the directory was moved.
    #[cfg(feature = "fs")]
    fn check_not_a_copy(&self, rec: &ViewRecord, found: &Path) -> Result<()> {
        let recorded = Path::new(rec.at());
        let original = match fs::canonicalize(recorded) {
            Ok(original) if original != found => original,
            Ok(_) => return Ok(()),
            Err(err)
                if matches!(
                    err.kind(),
                    std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
                ) =>
            {
                return Ok(());
            }
            Err(err) => return Err(StoreError::io("canonicalize", recorded, err)),
        };
        match read_view_marker(&self.engine, &original) {
            Ok(marker) if marker.view_id() == rec.id() => Err(StoreError::format(
                FormatErrorKind::ViewMismatch,
                format!(
                    "{} is a copy of view {:?}, which is at {}",
                    found.display(),
                    rec.id(),
                    original.display()
                ),
            )),
            Ok(_) => Ok(()),
            Err(err) if matches!(err.code(), "view_missing" | "view_mismatch") => Ok(()),
            Err(err) => Err(err),
        }
    }

    /// Return the record of the view whose marker is in the directory `at`, and save it when
    /// the store has none or an older one.
    #[cfg(feature = "fs")]
    fn record_of_marked_dir(&self, at: &Path) -> Result<ViewRecord> {
        let id = read_view_marker(&self.engine, at)?.view_id().to_owned();
        let saved = match self.engine.tier_get_optional(&view_record_key(&id))? {
            Some(raw) => Some(ViewRecord::decode(&raw, self.algorithm())?),
            None => None,
        };
        // An update writes the marker before the record. Read in the other order, the marker
        // is never the older one.
        let marker = read_view_marker(&self.engine, at)?;
        let current = ViewRecord::new(
            marker.view_id(),
            at.to_string_lossy(),
            self.to_digest(*marker.root()),
            marker.settings().clone(),
            marker.conflicts().clone(),
        )?;
        let Some(saved) = saved else {
            // Nothing kept the objects of this view, and the new record has to.
            let _lease = self.keep_during_view(*marker.root())?;
            check_view_objects(&self.engine, &marker).map_err(|err| match err {
                StoreError::MissingObject { message } => StoreError::MissingObject {
                    message: format!(
                        "the view at {} has no record in this store, and {message}; collect can \
                         still store its files",
                        at.display()
                    ),
                },
                other => other,
            })?;
            self.save_view_record(&current)?;
            return Ok(current);
        };
        check_same_view(&marker, &saved)?;
        self.check_not_a_copy(&saved, at)?;
        if current != saved {
            self.save_view_record(&current)?;
        }
        Ok(current)
    }

    /// Keep `tree` and what it names until the returned batch is dropped.
    ///
    /// A sweep that started earlier is over when this returns, so an object it deleted is
    /// absent before the view reads it, not after.
    #[cfg(feature = "fs")]
    pub(crate) fn keep_during_view(&self, tree: [u8; DIGEST_SIZE]) -> Result<WriteBatch<'_>> {
        let mut lease = self.batch()?;
        let _ = lease.record_and_verify_existing_local(tree)?;
        Ok(lease)
    }

    /// Open an existing tracked [`View`] by checkout directory path or view ID.
    ///
    /// A view whose directory was moved is opened at its new path, which the record then
    /// keeps. A view that has no record in this store gets one again when everything it shows
    /// is still stored.
    ///
    /// # Errors
    ///
    /// Fails with [`FormatErrorKind::ViewMismatch`] when the directory belongs to another
    /// store, is a copy of a view that is still in place, or does not have the settings that
    /// were recorded, and when several views are recorded at a path that has none. Fails with
    /// [`StoreError::MissingObject`] when the view has no record and an object it shows is no
    /// longer stored.
    #[cfg(feature = "fs")]
    pub fn open_view(&self, id_or_path: impl AsRef<Path>) -> Result<View<'_>> {
        let p = id_or_path.as_ref();
        if has_view_marker(p) {
            let canon_p =
                fs::canonicalize(p).map_err(|err| StoreError::io("canonicalize", p, err))?;
            return Ok(View::new(self, self.record_of_marked_dir(&canon_p)?));
        }

        let key = p.to_string_lossy();
        if validate_view_id(&key).is_ok()
            && let Some(raw) = self.engine.tier_get_optional(&view_record_key(&key))?
        {
            let rec = ViewRecord::decode(&raw, self.algorithm())?;
            if rec.id() == key {
                return Ok(View::new(self, rec));
            }
        }
        let canon_opt = canonicalize_view_target_path(p)
            .ok()
            .map(|cp| cp.to_string_lossy().into_owned());
        let mut found = self.views()?;
        found.retain(|rec| rec.at() == key || canon_opt.as_deref() == Some(rec.at()));
        if found.len() > 1 {
            let ids: Vec<&str> = found.iter().map(ViewRecord::id).collect();
            return Err(StoreError::format(
                FormatErrorKind::ViewMismatch,
                format!(
                    "{} is no view, and the views {} are recorded there; open one by its id",
                    p.display(),
                    ids.join(", ")
                ),
            ));
        }
        found.pop().map(|rec| View::new(self, rec)).ok_or_else(|| {
            StoreError::format(
                FormatErrorKind::ViewMissing,
                format!("no view recorded at {}", p.display()),
            )
        })
    }

    /// Delete the record of view `id` and return whether there was one.
    ///
    /// The directory of the view stays as it is. Its objects are no longer kept, so the next
    /// [`Store::sweep`] can delete them. Use this for a view in
    /// [`SweepReport::missing_views`] that is gone for good, and [`View::remove`] to delete a
    /// view with its directory.
    #[cfg(feature = "fs")]
    pub fn forget_view(&self, id: &str) -> Result<bool> {
        validate_view_id(id)?;
        let key = view_record_key(id);
        // Not a read of the key: where case is ignored, that also finds another id.
        let records = self.engine.tier().list("index/views/", None)?;
        if !records.iter().any(|meta| meta.key() == key) {
            return Ok(false);
        }
        self.engine.tier().remove(&key, None)?;
        Ok(true)
    }

    /// List all tracked [`ViewRecord`]s recorded under `index/views/*.cbor`.
    #[cfg(feature = "fs")]
    pub fn views(&self) -> Result<Vec<ViewRecord>> {
        let mut keys: Vec<String> = self
            .engine
            .tier()
            .list("index/views/", None)?
            .into_iter()
            .filter_map(|m| {
                let name = m.key().strip_prefix("index/views/")?;
                (!name.contains('/') && !name.starts_with('.') && name.ends_with(".cbor"))
                    .then_some(m.key().to_owned())
            })
            .collect();
        keys.sort();
        let alg = self.algorithm();
        let mut out = Vec::with_capacity(keys.len());
        for k in keys {
            let Some(raw) = self.engine.tier_get_optional(&k)? else {
                continue;
            };
            out.push(ViewRecord::decode(&raw, alg)?);
        }
        Ok(out)
    }

    // ---- Lifecycle, cache eviction, erasure, and integrity maintenance ----

    /// Fetch only structured directory nodes under `tree` (optionally scoped to sparse
    /// `paths`), returning the number of distinct directory nodes visited.
    pub fn prefetch(&self, tree: Digest, paths: Option<&[String]>) -> Result<usize> {
        let raw = self.raw_digest(tree)?;
        prefetch(&self.engine, &raw, paths)
    }

    /// Remove local copies of `digest` that another copy can replace, returning `Ok(true)` if
    /// any local file or packed entry was removed.
    ///
    /// Before it removes anything, this asks the configured sources whether one of them has
    /// the object now:
    ///
    /// - A copy in a pack of the source is read and verified.
    /// - A loose copy in the source only has to have the right size. Its bytes are not read,
    ///   so a source that damaged the file without changing its length goes unnoticed.
    /// - A source that does not answer, denies the request, or has a `strongroom.cbor` that
    ///   cannot be read does not count.
    ///
    /// With [`EvictScope::LooseOnly`] a copy in a local pack is enough, if it can be read and
    /// verified. Without another copy nothing is removed and the result is `Ok(false)`.
    ///
    /// Nothing keeps the source from deleting its copy afterwards, so evict only what the
    /// source will keep, for example because a ref there needs it.
    ///
    /// Many evictions in a row read the listing of a source about once in 5 seconds and not
    /// once for each object. An object that a source with such a recent listing received
    /// since then can therefore be kept.
    ///
    /// # Errors
    ///
    /// Fails if `digest` is erased, and if a source is this store.
    pub fn evict(&self, digest: Digest, scope: EvictScope) -> Result<bool> {
        let raw = self.raw_digest(digest)?;
        self.engine.evict(&raw, scope)
    }

    /// Physically erase `digest` from loose storage, caches, `index/extracted/<hex>`,
    /// `index/dag`, and all local packs, persisting a permanent [`Tombstone`].
    pub fn erase(&self, digest: Digest, by: &Subject, reason: &str) -> Result<Tombstone> {
        let raw = self.raw_digest(digest)?;
        self.engine.erase(&raw, by.kind(), by.value(), reason, None)
    }

    /// Mark live objects from namespace heads, `opts.extra_roots`, tracked views, and
    /// active `index/writers/*.roots` leases, reclaiming unreachable objects and packs.
    ///
    /// A view whose directory does not exist keeps its objects and is listed in
    /// [`SweepReport::missing_views`], unless [`SweepOptions::forget_missing_views`] is set.
    ///
    /// # Errors
    ///
    /// Fails without reclaiming anything when a ref, a writer lease, a view record or a view
    /// directory cannot be read, because what they keep alive is then unknown.
    pub fn sweep(&self, opts: &SweepOptions) -> Result<SweepReport> {
        self.sweep_with_probe(opts, None)
    }

    pub(crate) fn sweep_with_probe(
        &self,
        opts: &SweepOptions,
        proc_start_probe: Option<ProcStartProbe<'_>>,
    ) -> Result<SweepReport> {
        let mut raw_roots = Vec::with_capacity(opts.extra_roots.len());
        for d in &opts.extra_roots {
            raw_roots.push(self.raw_digest(*d)?);
        }
        sweep(
            &self.engine,
            &self.ref_engine,
            opts.grace_ns,
            &raw_roots,
            opts.dry_run,
            opts.forget_missing_views,
            proc_start_probe,
        )
    }

    /// Repack fragmented or partially dead `.pack` files with `pack_target` rollover and
    /// optional `zstd` dictionary training or raw-prefix delta compression.
    pub fn compact(&self, opts: &CompactOptions) -> Result<CompactReport> {
        compact(&self.engine, Some(&self.ref_engine), opts)
    }

    /// Verify every indexed object and `.pack`/`.idx` pair directly from the underlying
    /// [`Tier`] (bypassing in-memory plain caches), reporting all corrupt digests without
    /// aborting early at the first bad pack.
    pub fn scrub(&self) -> Result<ScrubReport> {
        self.engine.scrub()
    }

    /// Build and write a [`TierListing`] (`listing.cbor` by default) into the store's
    /// [`Tier`] for listless HTTP mirrors.
    pub fn build_listing(&self, key: &str, include_pack_sizes: bool) -> Result<TierListing> {
        self.engine.write_listing_to_tier(key, include_pack_sizes)
    }

    /// Write a [`TierListing`] (`listing.cbor` by default) enumerating local loose objects
    /// and packs for listless HTTP mirrors, returning its local filesystem path.
    #[cfg(feature = "fs")]
    pub fn write_listing(&self, key: &str, include_pack_sizes: bool) -> Result<PathBuf> {
        self.engine.write_listing(key, include_pack_sizes)
    }

    /// Verify that every file entry (`Blob`, `Executable`, `ChunkedBlob`,
    /// `ChunkedExecutable`) under `tree` resolves all `required_keys` via `annotation`.
    pub fn check_required_annotations(
        &self,
        tree: Digest,
        annotation: &Annotation,
        required_keys: &[String],
    ) -> Result<()> {
        let raw = self.raw_digest(tree)?;
        check_required_annotations(&self.engine, &raw, annotation, required_keys)
    }
}
