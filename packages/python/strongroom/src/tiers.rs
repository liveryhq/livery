//! Storage back ends, mirrors, and HTTP requests.

use std::hash::Hash;
use std::io::Read;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, PoisonError};

use livery_strongroom::{
    FetchedResponse, FolderSource, Grant, HttpSource, HttpTier, HttpTierOptions, LocalTier,
    MemoryTier, ObjectMeta, OriginHint, Source, SourceLimits, StoreError, Tier, TierCapabilities,
    TierReadRequest, TierWrite,
};
use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::buffer::extract_bytes;
use crate::convert::{
    parse_durability, parse_fill_policy, parse_http_method, repr_of, seconds, to_py_path,
    unknown_variant,
};
use crate::digest::PyDigest;
use crate::error::{map_store, py_err_to_store, store_err_to_py};
use crate::policy::PyManifest;
use crate::records::PyTierListing;

/// What a `Tier` can do.
#[pyclass(
    name = "TierCapabilities",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Copy, Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyTierCapabilities(pub(crate) TierCapabilities);

#[pymethods]
impl PyTierCapabilities {
    #[new]
    #[pyo3(signature = (
        *, random_read = true, conditional_put = true, cas = true, list_prefix = true,
        local_path = false, network_fs = false
    ))]
    #[expect(clippy::fn_params_excessive_bools)]
    fn new(
        random_read: bool,
        conditional_put: bool,
        cas: bool,
        list_prefix: bool,
        local_path: bool,
        network_fs: bool,
    ) -> Self {
        let mut capabilities = TierCapabilities::default();
        capabilities.random_read = random_read;
        capabilities.conditional_put = conditional_put;
        capabilities.cas = cas;
        capabilities.list_prefix = list_prefix;
        capabilities.local_path = local_path;
        capabilities.network_fs = network_fs;
        Self(capabilities)
    }

    /// Whether it can read a part of an object.
    #[getter]
    fn random_read(&self) -> bool {
        self.0.random_read
    }

    /// Whether `put` can keep an existing object in one step.
    #[getter]
    fn conditional_put(&self) -> bool {
        self.0.conditional_put
    }

    /// Whether it has `cas`.
    #[getter]
    fn cas(&self) -> bool {
        self.0.cas
    }

    /// Whether it has `list`.
    #[getter]
    fn list_prefix(&self) -> bool {
        self.0.list_prefix
    }

    /// Whether objects are files on this computer.
    #[getter]
    fn local_path(&self) -> bool {
        self.0.local_path
    }

    /// Whether the files are on another computer.
    #[getter]
    fn network_fs(&self) -> bool {
        self.0.network_fs
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = [
            "random_read",
            "conditional_put",
            "cas",
            "list_prefix",
            "local_path",
            "network_fs",
        ];
        repr_of(slf, "TierCapabilities", &fields)
    }
}

/// HTTP headers that give access to a server.
///
/// They are not sent to other servers.
#[pyclass(name = "Grant", module = "livery.strongroom_rust", frozen, eq, hash)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyGrant(pub(crate) Grant);

#[pymethods]
impl PyGrant {
    #[new]
    fn new(headers: Vec<(String, String)>) -> Self {
        Self(Grant::new(headers))
    }

    /// The pairs of a name and a value.
    #[getter]
    fn headers(&self) -> Vec<(String, String)> {
        self.0.headers().to_vec()
    }

    fn __len__(&self) -> usize {
        self.0.len()
    }

    fn __repr__(&self) -> String {
        let names: Vec<&str> = self
            .0
            .headers()
            .iter()
            .map(|(name, _)| name.as_str())
            .collect();
        format!("<Grant of {names:?}>")
    }
}

/// The key and size of something in a tier.
#[pyclass(
    name = "ObjectMeta",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyObjectMeta(pub(crate) ObjectMeta);

#[pymethods]
impl PyObjectMeta {
    #[new]
    fn new(key: String, size: u64) -> Self {
        Self(ObjectMeta::new(key, size))
    }

    /// The key.
    #[getter]
    fn key(&self) -> &str {
        self.0.key()
    }

    /// The size in bytes.
    #[getter]
    fn size(&self) -> u64 {
        self.0.size()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "ObjectMeta", &["key", "size"])
    }
}

/// The most bytes that a store accepts from a source in one answer.
#[pyclass(
    name = "SourceLimits",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Copy, Clone, PartialEq, Eq, Hash)]
pub(crate) struct PySourceLimits(pub(crate) SourceLimits);

#[pymethods]
impl PySourceLimits {
    #[new]
    #[pyo3(signature = (*, object_bytes = None, index_bytes = None, origin_bytes = None))]
    fn new(object_bytes: Option<u64>, index_bytes: Option<u64>, origin_bytes: Option<u64>) -> Self {
        let mut limits = SourceLimits::default();
        limits.object_bytes = object_bytes.unwrap_or(limits.object_bytes);
        limits.index_bytes = index_bytes.unwrap_or(limits.index_bytes);
        limits.origin_bytes = origin_bytes.unwrap_or(limits.origin_bytes);
        Self(limits)
    }

    /// The limit for a loose object, which is read into memory as a whole.
    #[getter]
    fn object_bytes(&self) -> u64 {
        self.0.object_bytes
    }

    /// The limit for a listing and for a pack index.
    #[getter]
    fn index_bytes(&self) -> u64 {
        self.0.index_bytes
    }

    /// The limit for an object from the URL of an `OriginHint`.
    #[getter]
    fn origin_bytes(&self) -> u64 {
        self.0.origin_bytes
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(
            slf,
            "SourceLimits",
            &["object_bytes", "index_bytes", "origin_bytes"],
        )
    }
}

/// A mirror in a folder that has the layout of a store.
#[pyclass(
    name = "FolderSource",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyFolderSource(pub(crate) FolderSource);

#[pymethods]
impl PyFolderSource {
    #[new]
    #[pyo3(signature = (path, fill = "copy"))]
    fn new(path: PathBuf, fill: &str) -> PyResult<Self> {
        Ok(Self(FolderSource::new(path, parse_fill_policy(fill)?)))
    }

    /// The folder.
    #[getter]
    fn path<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py_path(py, self.0.path())
    }

    /// Whether objects are copied or used where they are.
    #[getter]
    fn fill(&self) -> &'static str {
        self.0.fill().as_str()
    }

    /// Return the text that progress messages use.
    fn describe(&self) -> String {
        self.0.describe()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "FolderSource", &["path", "fill"])
    }
}

/// A mirror on an HTTP server that serves the files of a store.
#[pyclass(
    name = "HttpSource",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyHttpSource(pub(crate) HttpSource);

#[pymethods]
impl PyHttpSource {
    #[new]
    #[pyo3(signature = (base_url, *, connect_timeout = 3.0, transfer_timeout = 60.0))]
    fn new(
        py: Python<'_>,
        base_url: String,
        connect_timeout: f64,
        transfer_timeout: f64,
    ) -> PyResult<Self> {
        let connect = seconds(connect_timeout, "connect_timeout")?;
        let transfer = seconds(transfer_timeout, "transfer_timeout")?;
        map_store(py, HttpSource::with_timeouts(base_url, connect, transfer)).map(Self)
    }

    /// The URL of the root of the store.
    #[getter]
    fn base_url(&self) -> &str {
        self.0.base_url()
    }

    /// The longest wait for a connection in seconds.
    #[getter]
    fn connect_timeout(&self) -> f64 {
        self.0.connect_timeout().as_secs_f64()
    }

    /// The longest wait for an answer, and then for its next bytes, in seconds.
    #[getter]
    fn transfer_timeout(&self) -> f64 {
        self.0.transfer_timeout().as_secs_f64()
    }

    /// Return the URL of a file of the store.
    fn url(&self, relative: &str) -> String {
        self.0.url(relative)
    }

    /// Return the text that progress messages use.
    fn describe(&self) -> String {
        self.0.describe()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = ["base_url", "connect_timeout", "transfer_timeout"];
        repr_of(slf, "HttpSource", &fields)
    }
}

/// A URL that has one object, by its digest.
#[pyclass(
    name = "OriginHint",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyOriginHint(pub(crate) OriginHint);

#[pymethods]
impl PyOriginHint {
    #[new]
    #[pyo3(signature = (digest, url, *, connect_timeout = 3.0, transfer_timeout = 60.0))]
    fn new(
        py: Python<'_>,
        digest: PyDigest,
        url: String,
        connect_timeout: f64,
        transfer_timeout: f64,
    ) -> PyResult<Self> {
        let connect = seconds(connect_timeout, "connect_timeout")?;
        let transfer = seconds(transfer_timeout, "transfer_timeout")?;
        map_store(
            py,
            OriginHint::with_timeouts(digest.0, url, connect, transfer),
        )
        .map(Self)
    }

    /// The digest of the object.
    #[getter]
    fn digest(&self) -> PyDigest {
        PyDigest(self.0.digest())
    }

    /// The URL.
    #[getter]
    fn url(&self) -> &str {
        self.0.url()
    }

    /// The longest wait for a connection in seconds.
    #[getter]
    fn connect_timeout(&self) -> f64 {
        self.0.connect_timeout().as_secs_f64()
    }

    /// The longest wait for an answer, and then for its next bytes, in seconds.
    #[getter]
    fn transfer_timeout(&self) -> f64 {
        self.0.transfer_timeout().as_secs_f64()
    }

    /// Return the text that progress messages use.
    fn describe(&self) -> String {
        self.0.describe()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = ["digest", "url", "connect_timeout", "transfer_timeout"];
        repr_of(slf, "OriginHint", &fields)
    }
}

/// One mirror, of any of the three kinds.
pub(crate) fn to_source(object: &Bound<'_, PyAny>) -> PyResult<Source> {
    if let Ok(source) = object.cast::<PyFolderSource>() {
        return Ok(Source::Folder(source.get().0.clone()));
    }
    if let Ok(source) = object.cast::<PyHttpSource>() {
        return Ok(Source::Http(source.get().0.clone()));
    }
    if let Ok(source) = object.cast::<PyOriginHint>() {
        return Ok(Source::Origin(source.get().0.clone()));
    }
    Err(PyTypeError::new_err(format!(
        "expected a FolderSource, HttpSource or OriginHint, got {}",
        object.get_type().qualname()?
    )))
}

pub(crate) fn from_source<'py>(py: Python<'py>, source: &Source) -> PyResult<Bound<'py, PyAny>> {
    Ok(match source.clone() {
        Source::Folder(source) => Bound::new(py, PyFolderSource(source))?.into_any(),
        Source::Http(source) => Bound::new(py, PyHttpSource(source))?.into_any(),
        Source::Origin(source) => Bound::new(py, PyOriginHint(source))?.into_any(),
        other => return Err(unknown_variant(&other)),
    })
}

/// A tier whose methods are compiled.
///
/// See `Tier` for what each method must do.
#[pyclass(
    name = "_NativeTier",
    module = "livery.strongroom_rust._native",
    subclass,
    frozen
)]
pub(crate) struct PyNativeTier {
    pub(crate) tier: Arc<dyn Tier>,
}

#[pymethods]
impl PyNativeTier {
    /// Say what the tier can do.
    fn capabilities(&self) -> PyTierCapabilities {
        PyTierCapabilities(self.tier.capabilities())
    }

    /// Return all bytes of *key*.
    #[pyo3(signature = (key, *, grant = None))]
    fn get<'py>(
        &self,
        py: Python<'py>,
        key: &str,
        grant: Option<PyGrant>,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let data = py.detach(|| self.tier.get(key, grant.as_ref().map(|grant| &grant.0)));
        Ok(PyBytes::new(py, &map_store(py, data)?))
    }

    /// Return all bytes of *key*, or refuse more than *max_length*.
    #[pyo3(signature = (key, max_length, *, grant = None))]
    fn get_at_most<'py>(
        &self,
        py: Python<'py>,
        key: &str,
        max_length: u64,
        grant: Option<PyGrant>,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let data = py.detach(|| {
            self.tier
                .get_at_most(key, max_length, grant.as_ref().map(|grant| &grant.0))
        });
        Ok(PyBytes::new(py, &map_store(py, data)?))
    }

    /// Return *length* bytes of *key* from *offset*.
    #[pyo3(signature = (key, offset, length, *, grant = None))]
    fn get_range<'py>(
        &self,
        py: Python<'py>,
        key: &str,
        offset: u64,
        length: u64,
        grant: Option<PyGrant>,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let data = py.detach(|| {
            self.tier
                .get_range(key, offset, length, grant.as_ref().map(|grant| &grant.0))
        });
        Ok(PyBytes::new(py, &map_store(py, data)?))
    }

    /// Return several parts of *key*, each given as its offset and length.
    #[pyo3(signature = (key, ranges, *, grant = None))]
    fn get_ranges<'py>(
        &self,
        py: Python<'py>,
        key: &str,
        ranges: Vec<(u64, u64)>,
        grant: Option<PyGrant>,
    ) -> PyResult<Vec<Bound<'py, PyBytes>>> {
        let parts = py.detach(|| {
            self.tier
                .get_ranges(key, &ranges, grant.as_ref().map(|grant| &grant.0))
        });
        let parts = map_store(py, parts)?;
        Ok(parts.iter().map(|part| PyBytes::new(py, part)).collect())
    }

    /// Return the size of *key* without its bytes.
    #[pyo3(signature = (key, *, grant = None))]
    fn head(&self, py: Python<'_>, key: &str, grant: Option<PyGrant>) -> PyResult<PyObjectMeta> {
        let meta = py.detach(|| self.tier.head(key, grant.as_ref().map(|grant| &grant.0)));
        map_store(py, meta).map(PyObjectMeta)
    }

    /// Return every key that starts with *prefix*, in order.
    #[pyo3(signature = (prefix, *, grant = None))]
    fn list(
        &self,
        py: Python<'_>,
        prefix: &str,
        grant: Option<PyGrant>,
    ) -> PyResult<Vec<PyObjectMeta>> {
        let metas = py.detach(|| self.tier.list(prefix, grant.as_ref().map(|grant| &grant.0)));
        Ok(map_store(py, metas)?
            .into_iter()
            .map(PyObjectMeta)
            .collect())
    }

    /// Write *data* to *key*.
    ///
    /// With *if_none_match*, keep an existing object and return `False`.
    #[pyo3(signature = (key, data, *, if_none_match = false, grant = None))]
    fn put(
        &self,
        py: Python<'_>,
        key: &str,
        data: &Bound<'_, PyAny>,
        if_none_match: bool,
        grant: Option<PyGrant>,
    ) -> PyResult<bool> {
        let data = extract_bytes(py, data)?;
        let written = py.detach(|| {
            let grant = grant.as_ref().map(|grant| &grant.0);
            self.tier.put(key, data.as_slice(), if_none_match, grant)
        });
        map_store(py, written)
    }

    /// Write *new_data* if *key* still has the bytes *expected*.
    ///
    /// Return whether it did. `None` expects that there is no such key.
    #[pyo3(signature = (key, expected, new_data, *, grant = None))]
    fn cas(
        &self,
        py: Python<'_>,
        key: &str,
        expected: Option<&[u8]>,
        new_data: &Bound<'_, PyAny>,
        grant: Option<PyGrant>,
    ) -> PyResult<bool> {
        let new_data = extract_bytes(py, new_data)?;
        let swapped = py.detach(|| {
            let grant = grant.as_ref().map(|grant| &grant.0);
            self.tier.cas(key, expected, new_data.as_slice(), grant)
        });
        map_store(py, swapped)
    }

    /// Remove *key*.
    ///
    /// A key that is not there is no error.
    #[pyo3(signature = (key, *, grant = None))]
    fn remove(&self, py: Python<'_>, key: &str, grant: Option<PyGrant>) -> PyResult<()> {
        let removed = py.detach(|| self.tier.remove(key, grant.as_ref().map(|grant| &grant.0)));
        map_store(py, removed)
    }

    /// Return the file that has the bytes of *key*, or `None`.
    fn local_path<'py>(&self, py: Python<'py>, key: &str) -> PyResult<Option<Bound<'py, PyAny>>> {
        let path = map_store(py, py.detach(|| self.tier.local_path(key)))?;
        path.map(|path| to_py_path(py, &path)).transpose()
    }
}

/// A tier that keeps objects as files in a directory.
#[pyclass(name = "LocalTier", module = "livery.strongroom_rust", extends = PyNativeTier, frozen)]
pub(crate) struct PyLocalTier(LocalTier);

#[pymethods]
impl PyLocalTier {
    #[new]
    #[pyo3(signature = (root, *, durability = "full", network_fs = false))]
    fn new(root: PathBuf, durability: &str, network_fs: bool) -> PyResult<(Self, PyNativeTier)> {
        let tier = LocalTier::new(root, parse_durability(durability)?, network_fs);
        let base = PyNativeTier {
            tier: Arc::new(tier.clone()),
        };
        Ok((Self(tier), base))
    }

    /// The directory.
    #[getter]
    fn root<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py_path(py, self.0.root())
    }

    /// How far a write goes before it counts as done.
    #[getter]
    fn durability(&self) -> &'static str {
        self.0.durability().as_str()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "LocalTier", &["root", "durability"])
    }
}

/// Something that was read from a `MemoryTier` and was not there.
#[pyclass(
    name = "TierReadRequest",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash,
    get_all
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyTierReadRequest {
    /// The key that was read.
    key: String,
    range: Option<(u64, u64)>,
}

#[pymethods]
impl PyTierReadRequest {
    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "TierReadRequest", &["key", "range"])
    }
}

impl From<TierReadRequest> for PyTierReadRequest {
    fn from(request: TierReadRequest) -> Self {
        Self {
            key: request.key,
            range: request.range,
        }
    }
}

/// A change that a store made to a `MemoryTier`.
#[pyclass(name = "TierWrite", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq, Eq)]
pub(crate) struct PyTierWrite(TierWrite);

#[pymethods]
impl PyTierWrite {
    /// The method that made the change.
    #[getter]
    fn op(&self) -> &'static str {
        match self.0 {
            TierWrite::Put { .. } => "put",
            TierWrite::Cas { .. } => "cas",
            TierWrite::Remove { .. } => "remove",
        }
    }

    /// The key that changed.
    #[getter]
    fn key(&self) -> &str {
        match &self.0 {
            TierWrite::Put { key, .. } | TierWrite::Cas { key, .. } | TierWrite::Remove { key } => {
                key
            }
        }
    }

    /// The new bytes, or `None` for a removed key.
    #[getter]
    fn data<'py>(&self, py: Python<'py>) -> Option<Bound<'py, PyBytes>> {
        match &self.0 {
            TierWrite::Put { data, .. } | TierWrite::Cas { new_data: data, .. } => {
                Some(PyBytes::new(py, data))
            }
            TierWrite::Remove { .. } => None,
        }
    }

    /// The bytes that `cas` expected, or `None`.
    #[getter]
    fn expected<'py>(&self, py: Python<'py>) -> Option<Bound<'py, PyBytes>> {
        match &self.0 {
            TierWrite::Cas { expected, .. } => {
                expected.as_ref().map(|bytes| PyBytes::new(py, bytes))
            }
            _ => None,
        }
    }

    /// Whether `put` was asked to keep an existing object.
    #[getter]
    fn if_none_match(&self) -> bool {
        matches!(
            self.0,
            TierWrite::Put {
                if_none_match: true,
                ..
            }
        )
    }

    fn __repr__(&self) -> String {
        format!("<TierWrite {} {:?}>", self.op(), self.key())
    }
}

/// A tier that keeps objects in memory.
///
/// It also records what was missing and what changed, so a program can do the real reads and writes
/// itself.
#[pyclass(name = "MemoryTier", module = "livery.strongroom_rust", extends = PyNativeTier, frozen)]
pub(crate) struct PyMemoryTier(Arc<MemoryTier>);

#[pymethods]
impl PyMemoryTier {
    #[new]
    #[pyo3(signature = (capabilities = None))]
    fn new(capabilities: Option<PyTierCapabilities>) -> (Self, PyNativeTier) {
        let tier = Arc::new(capabilities.map_or_else(MemoryTier::new, |capabilities| {
            MemoryTier::with_capabilities(capabilities.0)
        }));
        let base = PyNativeTier {
            tier: Arc::clone(&tier) as Arc<dyn Tier>,
        };
        (Self(tier), base)
    }

    /// Add an object without recording a change.
    fn seed(&self, py: Python<'_>, key: &str, data: &[u8]) -> PyResult<()> {
        map_store(py, self.0.seed(key, data))
    }

    /// Add a part of an object of *total_size* bytes without recording a change.
    fn seed_range(
        &self,
        py: Python<'_>,
        key: &str,
        offset: u64,
        total_size: u64,
        data: &[u8],
    ) -> PyResult<()> {
        map_store(
            py,
            self.0.seed_range(key, offset, total_size, data.to_vec()),
        )
    }

    /// Return the reads that found nothing since the last call.
    fn take_missing_reads(&self) -> Vec<PyTierReadRequest> {
        self.0
            .take_missing_reads()
            .into_iter()
            .map(Into::into)
            .collect()
    }

    /// Return the changes since the last call.
    fn take_writes(&self) -> Vec<PyTierWrite> {
        self.0.take_writes().into_iter().map(PyTierWrite).collect()
    }
}

/// A tier that reads a store from an HTTP server.
///
/// It cannot write.
#[pyclass(name = "HttpTier", module = "livery.strongroom_rust", extends = PyNativeTier, frozen)]
pub(crate) struct PyHttpTier(Arc<HttpTier>);

#[pymethods]
impl PyHttpTier {
    #[new]
    #[pyo3(signature = (
        base_url, *, connect_timeout = 10.0, transfer_timeout = 10.0, grant = None,
        max_redirects = 5, coalesce_gap = 4096, max_body_bytes = None
    ))]
    #[expect(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        base_url: String,
        connect_timeout: f64,
        transfer_timeout: f64,
        grant: Option<PyGrant>,
        max_redirects: usize,
        coalesce_gap: u64,
        max_body_bytes: Option<u64>,
    ) -> PyResult<(Self, PyNativeTier)> {
        let mut options = HttpTierOptions::default();
        options.connect_timeout = seconds(connect_timeout, "connect_timeout")?;
        options.transfer_timeout = seconds(transfer_timeout, "transfer_timeout")?;
        options.grant = grant.map(|grant| grant.0);
        options.max_redirects = max_redirects;
        options.coalesce_gap = coalesce_gap;
        options.max_body_bytes = max_body_bytes.unwrap_or(options.max_body_bytes);
        let tier = Arc::new(map_store(py, HttpTier::new(base_url, &options))?);
        let base = PyNativeTier {
            tier: Arc::clone(&tier) as Arc<dyn Tier>,
        };
        Ok((Self(tier), base))
    }

    /// The URL of the root of the store.
    #[getter]
    fn base_url(&self) -> &str {
        self.0.base_url()
    }

    /// Read the manifest of the store.
    ///
    /// The tier remembers it.
    #[pyo3(signature = (*, grant = None))]
    fn read_manifest(&self, py: Python<'_>, grant: Option<PyGrant>) -> PyResult<PyManifest> {
        let manifest = py.detach(|| self.0.read_manifest(grant.as_ref().map(|grant| &grant.0)));
        map_store(py, manifest).map(PyManifest)
    }

    /// Read the listing at *key*.
    ///
    /// The tier remembers it.
    #[pyo3(signature = (key = "listing.cbor", *, grant = None))]
    fn read_listing(
        &self,
        py: Python<'_>,
        key: &str,
        grant: Option<PyGrant>,
    ) -> PyResult<PyTierListing> {
        let listing = py.detach(|| {
            self.0
                .read_listing(key, grant.as_ref().map(|grant| &grant.0))
        });
        map_store(py, listing).map(PyTierListing)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "HttpTier", &["base_url"])
    }
}

/// A tier written in Python.
///
/// The store calls it from threads that do not hold the GIL, so each method takes the GIL for
/// the time of the call.
struct PythonTier {
    object: Py<PyAny>,
    capabilities: TierCapabilities,
}

impl PythonTier {
    fn call<T>(
        &self,
        op: &'static str,
        key: &str,
        act: impl FnOnce(Python<'_>, &Bound<'_, PyAny>) -> PyResult<T>,
    ) -> livery_strongroom::Result<T> {
        Python::attach(|py| {
            act(py, self.object.bind(py)).map_err(|raised| py_err_to_store(py, raised, op, key))
        })
    }

    fn has(&self, method: &str) -> bool {
        Python::attach(|py| self.object.bind(py).hasattr(method).unwrap_or(false))
    }
}

fn grant_kwargs<'py>(
    py: Python<'py>,
    grant: Option<&Grant>,
) -> PyResult<Bound<'py, pyo3::types::PyDict>> {
    let kwargs = pyo3::types::PyDict::new(py);
    kwargs.set_item("grant", grant.cloned().map(PyGrant))?;
    Ok(kwargs)
}

fn returned_bytes(py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
    Ok(extract_bytes(py, data)?.as_slice().to_vec())
}

impl Tier for PythonTier {
    fn capabilities(&self) -> TierCapabilities {
        self.capabilities
    }

    fn get(&self, key: &str, grant: Option<&Grant>) -> livery_strongroom::Result<Vec<u8>> {
        self.call("get", key, |py, tier| {
            let kwargs = grant_kwargs(py, grant)?;
            returned_bytes(py, &tier.call_method("get", (key,), Some(&kwargs))?)
        })
    }

    fn get_at_most(
        &self,
        key: &str,
        max_len: u64,
        grant: Option<&Grant>,
    ) -> livery_strongroom::Result<Vec<u8>> {
        let data = if self.has("get_at_most") {
            self.call("get_at_most", key, |py, tier| {
                let kwargs = grant_kwargs(py, grant)?;
                let data = tier.call_method("get_at_most", (key, max_len), Some(&kwargs))?;
                returned_bytes(py, &data)
            })?
        } else {
            self.get(key, grant)?
        };
        if data.len() as u64 > max_len {
            return Err(StoreError::format(
                livery_strongroom::FormatErrorKind::OutOfRange,
                format!("object {key:?} is longer than the limit of {max_len} bytes"),
            ));
        }
        Ok(data)
    }

    fn get_range(
        &self,
        key: &str,
        offset: u64,
        length: u64,
        grant: Option<&Grant>,
    ) -> livery_strongroom::Result<Vec<u8>> {
        self.call("get_range", key, |py, tier| {
            let kwargs = grant_kwargs(py, grant)?;
            let data = tier.call_method("get_range", (key, offset, length), Some(&kwargs))?;
            returned_bytes(py, &data)
        })
    }

    fn get_ranges(
        &self,
        key: &str,
        ranges: &[(u64, u64)],
        grant: Option<&Grant>,
    ) -> livery_strongroom::Result<Vec<Vec<u8>>> {
        if !self.has("get_ranges") {
            return ranges
                .iter()
                .map(|&(offset, length)| self.get_range(key, offset, length, grant))
                .collect();
        }
        self.call("get_ranges", key, |py, tier| {
            let kwargs = grant_kwargs(py, grant)?;
            let parts = tier.call_method("get_ranges", (key, ranges.to_vec()), Some(&kwargs))?;
            parts
                .try_iter()?
                .map(|part| returned_bytes(py, &part?))
                .collect()
        })
    }

    fn head(&self, key: &str, grant: Option<&Grant>) -> livery_strongroom::Result<ObjectMeta> {
        self.call("head", key, |py, tier| {
            let kwargs = grant_kwargs(py, grant)?;
            let meta = tier.call_method("head", (key,), Some(&kwargs))?;
            Ok(meta.extract::<PyObjectMeta>()?.0)
        })
    }

    fn list(
        &self,
        prefix: &str,
        grant: Option<&Grant>,
    ) -> livery_strongroom::Result<Vec<ObjectMeta>> {
        self.call("list", prefix, |py, tier| {
            let kwargs = grant_kwargs(py, grant)?;
            let metas = tier.call_method("list", (prefix,), Some(&kwargs))?;
            metas
                .try_iter()?
                .map(|meta| Ok(meta?.extract::<PyObjectMeta>()?.0))
                .collect()
        })
    }

    fn put(
        &self,
        key: &str,
        data: &[u8],
        if_none_match: bool,
        grant: Option<&Grant>,
    ) -> livery_strongroom::Result<bool> {
        self.call("put", key, |py, tier| {
            let kwargs = grant_kwargs(py, grant)?;
            kwargs.set_item("if_none_match", if_none_match)?;
            tier.call_method("put", (key, PyBytes::new(py, data)), Some(&kwargs))?
                .extract()
        })
    }

    fn cas(
        &self,
        key: &str,
        expected: Option<&[u8]>,
        new_data: &[u8],
        grant: Option<&Grant>,
    ) -> livery_strongroom::Result<bool> {
        self.call("cas", key, |py, tier| {
            let kwargs = grant_kwargs(py, grant)?;
            let expected = expected.map(|bytes| PyBytes::new(py, bytes));
            let args = (key, expected, PyBytes::new(py, new_data));
            tier.call_method("cas", args, Some(&kwargs))?.extract()
        })
    }

    fn remove(&self, key: &str, grant: Option<&Grant>) -> livery_strongroom::Result<()> {
        self.call("remove", key, |py, tier| {
            let kwargs = grant_kwargs(py, grant)?;
            tier.call_method("remove", (key,), Some(&kwargs)).map(drop)
        })
    }

    fn local_path(&self, key: &str) -> livery_strongroom::Result<Option<PathBuf>> {
        if !self.has("local_path") {
            return Ok(None);
        }
        self.call("local_path", key, |_, tier| {
            tier.call_method1("local_path", (key,))?.extract()
        })
    }
}

/// The tier behind a Python object: a tier of this package itself, or a Python object with the
/// methods of `Tier`.
pub(crate) fn to_tier(object: &Bound<'_, PyAny>) -> PyResult<Arc<dyn Tier>> {
    if let Ok(native) = object.cast::<PyNativeTier>() {
        return Ok(Arc::clone(&native.get().tier));
    }
    let required = [
        "capabilities",
        "get",
        "get_range",
        "head",
        "list",
        "put",
        "cas",
        "remove",
    ];
    for method in required {
        if !object.hasattr(method)? {
            return Err(PyTypeError::new_err(format!(
                "{} is no Tier: it has no {method} method",
                object.get_type().qualname()?
            )));
        }
    }
    let capabilities: PyTierCapabilities = object.call_method0("capabilities")?.extract()?;
    Ok(Arc::new(PythonTier {
        object: object.clone().unbind(),
        capabilities: capabilities.0,
    }))
}

/// The answer to an HTTP request, with a body to read.
#[pyclass(name = "FetchedResponse", module = "livery.strongroom_rust", frozen)]
pub(crate) struct PyFetchedResponse {
    status: u16,
    headers: Vec<(String, String)>,
    body: Mutex<FetchedResponse>,
}

#[pymethods]
impl PyFetchedResponse {
    /// The HTTP status.
    #[getter]
    fn status(&self) -> u16 {
        self.status
    }

    /// The headers as pairs of a lowercase name and a value.
    #[getter]
    fn headers(&self) -> Vec<(String, String)> {
        self.headers.clone()
    }

    /// Return the value of a header, or `None`.
    ///
    /// Case does not matter.
    fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(key, _)| key.eq_ignore_ascii_case(name))
            .map(|(_, value)| value.as_str())
    }

    /// Return up to *size* bytes of the body.
    ///
    /// A negative *size* returns the rest.
    #[pyo3(signature = (size = None))]
    fn read<'py>(&self, py: Python<'py>, size: Option<isize>) -> PyResult<Bound<'py, PyBytes>> {
        let data = py.detach(|| -> std::io::Result<Vec<u8>> {
            let mut body = self.body.lock().unwrap_or_else(PoisonError::into_inner);
            let mut data = Vec::new();
            match size.and_then(|size| u64::try_from(size).ok()) {
                Some(limit) => (&mut *body).take(limit).read_to_end(&mut data)?,
                None => body.read_to_end(&mut data)?,
            };
            Ok(data)
        });
        match data {
            Ok(data) => Ok(PyBytes::new(py, &data)),
            Err(err) => Err(store_err_to_py(
                py,
                &StoreError::Unreachable {
                    status: None,
                    message: format!("reading the response failed: {err}"),
                },
            )),
        }
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "FetchedResponse", &["status", "headers"])
    }
}

/// Send an HTTP request, follow its redirects, and return the answer.
#[pyfunction]
#[pyo3(signature = (
    url, method = "GET", *, connect_timeout = 10.0, transfer_timeout = 60.0, headers = Vec::new()
))]
pub(crate) fn fetch_url(
    py: Python<'_>,
    url: &str,
    method: &str,
    connect_timeout: f64,
    transfer_timeout: f64,
    headers: Vec<(String, String)>,
) -> PyResult<PyFetchedResponse> {
    let method = parse_http_method(method)?;
    let connect = seconds(connect_timeout, "connect_timeout")?;
    let transfer = seconds(transfer_timeout, "transfer_timeout")?;
    let response =
        py.detach(|| livery_strongroom::fetch_url(url, method, connect, transfer, &headers));
    let response = map_store(py, response)?;
    Ok(PyFetchedResponse {
        status: response.status(),
        headers: response.headers().to_vec(),
        body: Mutex::new(response),
    })
}
