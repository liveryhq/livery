//! The configuration of stores and namespaces.

use std::hash::Hash;

use livery_strongroom::{Manifest, Namespace, NamespaceConfig, StoragePolicy};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::convert::{
    parse_durability, parse_history, parse_merge, parse_mutation, parse_profile, repr_of, store_id,
};
use crate::error::map_store;

/// The rules for the refs of one namespace.
#[pyclass(
    name = "NamespaceConfig",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyNamespaceConfig(pub(crate) NamespaceConfig);

#[pymethods]
impl PyNamespaceConfig {
    #[new]
    #[pyo3(signature = (
        *, mutation = "monotone", merge = "conflict", history = "full", history_window = None,
        durability = "full", profile = "portable", required_annotations = Vec::new()
    ))]
    #[expect(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        mutation: &str,
        merge: &str,
        history: &str,
        history_window: Option<u64>,
        durability: &str,
        profile: &str,
        required_annotations: Vec<String>,
    ) -> PyResult<Self> {
        let config = NamespaceConfig::new(
            parse_mutation(mutation)?,
            parse_merge(merge)?,
            parse_history(history)?,
            history_window,
            parse_durability(durability)?,
            parse_profile(profile)?,
            required_annotations,
        );
        map_store(py, config).map(Self)
    }

    /// How refs may change.
    #[getter]
    fn mutation(&self) -> &'static str {
        self.0.mutation().as_str()
    }

    /// What happens when two writers change the same ref.
    #[getter]
    fn merge(&self) -> &'static str {
        self.0.merge().as_str()
    }

    /// How much history the namespace keeps.
    #[getter]
    fn history(&self) -> &'static str {
        self.0.history().as_str()
    }

    /// How many versions to keep when `history` is `"window"`.
    #[getter]
    fn history_window(&self) -> Option<u64> {
        self.0.history_window()
    }

    /// How far a write goes before it counts as done.
    #[getter]
    fn durability(&self) -> &'static str {
        self.0.durability().as_str()
    }

    /// Which file names the trees of the namespace may have.
    #[getter]
    fn profile(&self) -> &'static str {
        self.0.profile().as_str()
    }

    /// The claims that every file must have before a ref may point to it.
    #[getter]
    fn required_annotations(&self) -> Vec<String> {
        self.0.required_annotations().to_vec()
    }

    /// Return the encoded bytes.
    fn encode<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.0.encode())
    }

    /// Read the value from its encoded bytes.
    #[staticmethod]
    fn decode(py: Python<'_>, data: &[u8]) -> PyResult<Self> {
        map_store(py, NamespaceConfig::decode(data)).map(Self)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = [
            "mutation",
            "merge",
            "history",
            "history_window",
            "durability",
            "profile",
            "required_annotations",
        ];
        repr_of(slf, "NamespaceConfig", &fields)
    }
}

/// How a store packs, compresses and splits objects.
#[pyclass(
    name = "StoragePolicy",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyStoragePolicy(pub(crate) StoragePolicy);

#[pymethods]
impl PyStoragePolicy {
    #[new]
    #[pyo3(signature = (
        *, pack_threshold = None, pack_target = None, min_savings_pct = None, zstd_level = None,
        default_namespace = None, chunk_threshold = None
    ))]
    fn new(
        py: Python<'_>,
        pack_threshold: Option<u64>,
        pack_target: Option<u64>,
        min_savings_pct: Option<u8>,
        zstd_level: Option<i32>,
        default_namespace: Option<PyNamespaceConfig>,
        chunk_threshold: Option<u64>,
    ) -> PyResult<Self> {
        let base = StoragePolicy::default();
        let policy = StoragePolicy::new(
            pack_threshold.unwrap_or_else(|| base.pack_threshold()),
            pack_target.unwrap_or_else(|| base.pack_target()),
            min_savings_pct.unwrap_or_else(|| base.min_savings_pct()),
            zstd_level.unwrap_or_else(|| base.zstd_level()),
            default_namespace.map_or_else(|| base.default_namespace().clone(), |config| config.0),
            chunk_threshold,
        );
        map_store(py, policy).map(Self)
    }

    /// The largest object that is stored in a pack, in bytes.
    ///
    /// Larger ones get their own file.
    #[getter]
    fn pack_threshold(&self) -> u64 {
        self.0.pack_threshold()
    }

    /// The size in bytes at which a pack is full and the next one starts.
    #[getter]
    fn pack_target(&self) -> u64 {
        self.0.pack_target()
    }

    /// The least percentage that compression must save.
    ///
    /// Objects that save less are not compressed.
    #[getter]
    fn min_savings_pct(&self) -> u8 {
        self.0.min_savings_pct()
    }

    /// The level of the compression, from 1 to 22.
    #[getter]
    fn zstd_level(&self) -> i32 {
        self.0.zstd_level()
    }

    /// The rules for a namespace that has none of its own.
    #[getter]
    fn default_namespace(&self) -> PyNamespaceConfig {
        PyNamespaceConfig(self.0.default_namespace().clone())
    }

    /// The size in bytes from which files are split into chunks.
    ///
    /// `None` splits no files. `DEFAULT_CHUNK_THRESHOLD` is the recommended size.
    #[getter]
    fn chunk_threshold(&self) -> Option<u64> {
        self.0.chunk_threshold()
    }

    /// Return the encoded bytes.
    fn encode<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.0.encode())
    }

    /// Read the value from its encoded bytes.
    #[staticmethod]
    fn decode(py: Python<'_>, data: &[u8]) -> PyResult<Self> {
        map_store(py, StoragePolicy::decode(data)).map(Self)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = [
            "pack_threshold",
            "pack_target",
            "min_savings_pct",
            "zstd_level",
            "default_namespace",
            "chunk_threshold",
        ];
        repr_of(slf, "StoragePolicy", &fields)
    }
}

/// A namespace: a name and the rules for its refs.
#[pyclass(name = "Namespace", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq, Eq)]
pub(crate) struct PyNamespace(pub(crate) Namespace);

#[pymethods]
impl PyNamespace {
    #[new]
    #[pyo3(signature = (name, config = None))]
    fn new(py: Python<'_>, name: String, config: Option<PyNamespaceConfig>) -> PyResult<Self> {
        let config = config.map_or_else(NamespaceConfig::default, |config| config.0);
        map_store(py, Namespace::new(name, config)).map(Self)
    }

    /// The name.
    #[getter]
    fn name(&self) -> &str {
        self.0.name()
    }

    /// The rules.
    #[getter]
    fn config(&self) -> PyNamespaceConfig {
        PyNamespaceConfig(self.0.config().clone())
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "Namespace", &["name", "config"])
    }
}

/// The description of a store, as its `strongroom.cbor` file has it.
#[pyclass(name = "Manifest", module = "livery.strongroom_rust", frozen, eq, hash)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyManifest(pub(crate) Manifest);

#[pymethods]
impl PyManifest {
    /// The hash function of the store.
    #[getter]
    fn algorithm(&self) -> &'static str {
        self.0.algorithm().as_str()
    }

    /// The version of the directory layout.
    #[getter]
    fn layout(&self) -> u64 {
        self.0.layout()
    }

    /// The 16 random bytes that identify the store.
    #[getter]
    fn store_id<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.0.store_id())
    }

    /// The profile in the file, or `None` when the file has none.
    #[getter]
    fn profile(&self) -> Option<&'static str> {
        self.0.profile().map(livery_strongroom::Profile::as_str)
    }

    /// The profile that applies, which is `"portable"` when the file has none.
    #[getter]
    fn effective_profile(&self) -> &'static str {
        self.0.effective_profile().as_str()
    }

    /// Return the encoded bytes.
    fn encode<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.0.encode())
    }

    /// Read the value from its encoded bytes.
    #[staticmethod]
    fn decode(py: Python<'_>, data: &[u8]) -> PyResult<Self> {
        map_store(py, Manifest::decode(data)).map(Self)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(
            slf,
            "Manifest",
            &["algorithm", "layout", "store_id", "profile"],
        )
    }
}

pub(crate) fn id_bytes(
    value: &Bound<'_, PyAny>,
) -> PyResult<[u8; livery_strongroom::STORE_ID_SIZE]> {
    store_id(value.cast::<PyBytes>()?.as_bytes())
}
