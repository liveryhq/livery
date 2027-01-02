//! Versions, annotations, refs, views and the other records of a store.

use std::collections::BTreeMap;
use std::hash::Hash;

use livery_strongroom::{
    Annotation, AnnotationRule, ConflictTerm, DIGEST_SIZE, MapMutation, NamespaceOp, RefCandidate,
    RefEntry, Subject, TierListing, Tombstone, Version, ViewConflict, ViewMarker, ViewRecord,
    ViewSettings,
};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};

use crate::convert::{
    DigestArg, from_headers, from_value, from_value_map, parse_algorithm, parse_subject_kind,
    repr_of, to_headers, to_value, to_value_map,
};
use crate::digest::PyDigest;
use crate::error::map_store;
use crate::policy::id_bytes;
use crate::tree::PyConflictTerm;

type StoreId = [u8; livery_strongroom::STORE_ID_SIZE];
type Headers<'py> = Vec<(String, Bound<'py, PyAny>)>;

fn bytes_list<'py>(py: Python<'py>, items: &[[u8; DIGEST_SIZE]]) -> Vec<Bound<'py, PyBytes>> {
    items.iter().map(|item| PyBytes::new(py, item)).collect()
}

fn raw_digests(items: Vec<DigestArg>) -> Vec<[u8; DIGEST_SIZE]> {
    items.into_iter().map(DigestArg::raw).collect()
}

fn py_terms(terms: &[ConflictTerm]) -> Vec<PyConflictTerm> {
    terms.iter().cloned().map(PyConflictTerm).collect()
}

fn py_conflicts(map: &BTreeMap<String, ViewConflict>) -> BTreeMap<String, PyViewConflict> {
    map.iter()
        .map(|(path, conflict)| (path.clone(), PyViewConflict(conflict.clone())))
        .collect()
}

/// Claims about the paths under a prefix.
#[pyclass(name = "AnnotationRule", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq)]
pub(crate) struct PyAnnotationRule(pub(crate) AnnotationRule);

#[pymethods]
impl PyAnnotationRule {
    #[new]
    fn new(py: Python<'_>, prefix: String, claims: &Bound<'_, PyDict>) -> PyResult<Self> {
        let claims = to_value_map(Some(claims))?;
        map_store(py, AnnotationRule::new(prefix, claims)).map(Self)
    }

    /// The path that the claims are about, with everything under it.
    ///
    /// Empty for all paths.
    #[getter]
    fn prefix(&self) -> &str {
        self.0.prefix()
    }

    /// The claims by name.
    #[getter]
    fn claims<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        from_value_map(py, self.0.claims())
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "AnnotationRule", &["prefix", "claims"])
    }
}

/// Claims about the files of a tree, such as their licence or origin.
#[pyclass(name = "Annotation", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq)]
pub(crate) struct PyAnnotation(pub(crate) Annotation);

#[pymethods]
impl PyAnnotation {
    #[new]
    fn new(py: Python<'_>, target: DigestArg, rules: Vec<PyAnnotationRule>) -> PyResult<Self> {
        let rules = rules.into_iter().map(|rule| rule.0).collect();
        map_store(py, Annotation::new(target.raw(), rules)).map(Self)
    }

    /// The 32-byte digest of the tree.
    #[getter]
    fn target<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.0.target())
    }

    /// The rules.
    #[getter]
    fn rules(&self) -> Vec<PyAnnotationRule> {
        self.0
            .rules()
            .iter()
            .cloned()
            .map(PyAnnotationRule)
            .collect()
    }

    /// Return the encoded bytes.
    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        Ok(PyBytes::new(py, &map_store(py, self.0.encode())?))
    }

    /// Read the value from its encoded bytes.
    #[staticmethod]
    fn decode(py: Python<'_>, data: &[u8]) -> PyResult<Self> {
        map_store(py, Annotation::decode(data)).map(Self)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "Annotation", &["target", "rules"])
    }
}

/// A tree with its history: the versions before it, and what is known about it.
#[pyclass(name = "Version", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq)]
pub(crate) struct PyVersion(pub(crate) Version);

#[pymethods]
impl PyVersion {
    #[new]
    #[pyo3(signature = (
        tree, *, parents = Vec::new(), attachments = BTreeMap::new(), receipt = None,
        headers = Vec::new()
    ))]
    fn new(
        py: Python<'_>,
        tree: DigestArg,
        parents: Vec<DigestArg>,
        attachments: BTreeMap<String, DigestArg>,
        receipt: Option<DigestArg>,
        headers: Headers<'_>,
    ) -> PyResult<Self> {
        let attachments = attachments
            .into_iter()
            .map(|(name, digest)| (name, digest.raw()))
            .collect();
        let version = Version::new(
            tree.raw(),
            raw_digests(parents),
            attachments,
            receipt.map(DigestArg::raw),
            to_headers(headers)?,
        );
        map_store(py, version).map(Self)
    }

    /// The 32-byte digest of the tree.
    #[getter]
    fn tree<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.0.tree())
    }

    /// The digests of the versions before this one.
    #[getter]
    fn parents<'py>(&self, py: Python<'py>) -> Vec<Bound<'py, PyBytes>> {
        bytes_list(py, self.0.parents())
    }

    /// The digests of other objects that belong to the version, by name.
    #[getter]
    fn attachments<'py>(&self, py: Python<'py>) -> BTreeMap<String, Bound<'py, PyBytes>> {
        self.0
            .attachments()
            .iter()
            .map(|(name, digest)| (name.clone(), PyBytes::new(py, digest)))
            .collect()
    }

    /// The digest of the receipt, or `None`.
    #[getter]
    fn receipt<'py>(&self, py: Python<'py>) -> Option<Bound<'py, PyBytes>> {
        self.0.receipt().map(|digest| PyBytes::new(py, digest))
    }

    /// The names and values that the writer added, in order.
    #[getter]
    fn headers<'py>(&self, py: Python<'py>) -> PyResult<Headers<'py>> {
        from_headers(py, self.0.headers())
    }

    /// Return the encoded bytes.
    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        Ok(PyBytes::new(py, &map_store(py, self.0.encode())?))
    }

    /// Read the value from its encoded bytes.
    #[staticmethod]
    fn decode(py: Python<'_>, data: &[u8]) -> PyResult<Self> {
        map_store(py, Version::decode(data)).map(Self)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = ["tree", "parents", "attachments", "receipt", "headers"];
        repr_of(slf, "Version", &fields)
    }
}

/// Who or what did something, such as a person or a program.
#[pyclass(name = "Subject", module = "livery.strongroom_rust", frozen, eq, hash)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PySubject(pub(crate) Subject);

#[pymethods]
impl PySubject {
    #[new]
    fn new(py: Python<'_>, kind: &str, value: String) -> PyResult<Self> {
        let kind = parse_subject_kind(kind)?;
        map_store(py, Subject::new(kind, value)).map(Self)
    }

    /// What the subject is.
    #[getter]
    fn kind(&self) -> &'static str {
        self.0.kind().as_str()
    }

    /// The name of the subject.
    #[getter]
    fn value(&self) -> &str {
        self.0.value()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "Subject", &["kind", "value"])
    }
}

/// The record that an object was erased.
#[pyclass(
    name = "Tombstone",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyTombstone(pub(crate) Tombstone);

#[pymethods]
impl PyTombstone {
    /// The 32-byte digest of the erased object.
    #[getter]
    fn digest<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.0.digest())
    }

    /// When it was erased, in nanoseconds since 1970.
    #[getter]
    fn at_ns(&self) -> u64 {
        self.0.at_ns()
    }

    /// What the subject is that erased it.
    #[getter]
    fn by_kind(&self) -> &'static str {
        self.0.by_kind().as_str()
    }

    /// The name of the subject that erased it.
    #[getter]
    fn by_value(&self) -> &str {
        self.0.by_value()
    }

    /// Why it was erased.
    #[getter]
    fn reason(&self) -> &str {
        self.0.reason()
    }

    /// The digest of the object that replaces it, or `None`.
    #[getter]
    fn superseded_by<'py>(&self, py: Python<'py>) -> Option<Bound<'py, PyBytes>> {
        self.0
            .superseded_by()
            .map(|digest| PyBytes::new(py, digest))
    }

    /// Return the encoded bytes.
    fn encode<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.0.encode())
    }

    /// Read the value from its encoded bytes.
    #[staticmethod]
    fn decode(py: Python<'_>, data: &[u8]) -> PyResult<Self> {
        map_store(py, Tombstone::decode(data)).map(Self)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = [
            "digest",
            "at_ns",
            "by_kind",
            "by_value",
            "reason",
            "superseded_by",
        ];
        repr_of(slf, "Tombstone", &fields)
    }
}

/// The names of all packs and loose objects of a store.
///
/// Servers that cannot list files need it.
#[pyclass(
    name = "TierListing",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyTierListing(pub(crate) TierListing);

#[pymethods]
impl PyTierListing {
    #[new]
    #[pyo3(signature = (store_id, packs, loose, pack_sizes = BTreeMap::new()))]
    fn new(
        py: Python<'_>,
        #[pyo3(from_py_with = id_bytes)] store_id: StoreId,
        packs: Vec<String>,
        loose: Vec<DigestArg>,
        pack_sizes: BTreeMap<String, u64>,
    ) -> PyResult<Self> {
        let listing = TierListing::new(store_id, packs, raw_digests(loose), pack_sizes);
        map_store(py, listing).map(Self)
    }

    /// The 16 bytes that identify the store.
    #[getter]
    fn store_id<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.0.store_id())
    }

    /// The names of the packs.
    #[getter]
    fn packs(&self) -> Vec<String> {
        self.0.packs().to_vec()
    }

    /// The digests of the loose objects.
    #[getter]
    fn loose<'py>(&self, py: Python<'py>) -> Vec<Bound<'py, PyBytes>> {
        bytes_list(py, self.0.loose())
    }

    /// The size of each pack in bytes, if the listing has them.
    #[getter]
    fn pack_sizes(&self) -> BTreeMap<String, u64> {
        self.0.pack_sizes().clone()
    }

    /// Return the encoded bytes.
    fn encode<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.0.encode())
    }

    /// Read the value from its encoded bytes.
    #[staticmethod]
    fn decode(py: Python<'_>, data: &[u8]) -> PyResult<Self> {
        map_store(py, TierListing::decode(data)).map(Self)
    }

    fn __repr__(&self) -> String {
        format!(
            "<TierListing of {} packs and {} loose objects>",
            self.0.packs().len(),
            self.0.loose().len()
        )
    }
}

/// A conflict in a view that is not resolved yet.
#[pyclass(
    name = "ViewConflict",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyViewConflict(pub(crate) ViewConflict);

#[pymethods]
impl PyViewConflict {
    /// The versions that the sides started from.
    #[getter]
    fn removes(&self) -> Vec<PyConflictTerm> {
        py_terms(self.0.removes())
    }

    /// The sides.
    #[getter]
    fn adds(&self) -> Vec<PyConflictTerm> {
        py_terms(self.0.adds())
    }

    /// The digest of the text file with both sides, if one was written.
    #[getter]
    fn marker_digest<'py>(&self, py: Python<'py>) -> Option<Bound<'py, PyBytes>> {
        self.0
            .marker_digest()
            .map(|digest| PyBytes::new(py, digest))
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "ViewConflict", &["removes", "adds", "marker_digest"])
    }
}

/// The settings that a view keeps.
#[pyclass(
    name = "ViewSettings",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyViewSettings(pub(crate) ViewSettings);

#[pymethods]
impl PyViewSettings {
    /// Whether the files are writable.
    #[getter]
    fn writable(&self) -> bool {
        self.0.writable
    }

    /// The profile that decides how names are written to disk.
    #[getter]
    fn profile(&self) -> &'static str {
        self.0.profile.as_str()
    }

    /// Whether each side of a conflict is written to a file next to it.
    #[getter]
    fn materialize_sides(&self) -> bool {
        self.0.materialize_sides
    }

    /// The paths that a partial view has.
    ///
    /// Empty for a full view.
    #[getter]
    fn paths(&self) -> Vec<String> {
        self.0.paths.clone()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = ["writable", "profile", "materialize_sides", "paths"];
        repr_of(slf, "ViewSettings", &fields)
    }
}

/// The contents of the `.strongroom-view` file in the root of a view.
#[pyclass(
    name = "ViewMarker",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyViewMarker(pub(crate) ViewMarker);

#[pymethods]
impl PyViewMarker {
    /// The id of the view.
    #[getter]
    fn view_id(&self) -> &str {
        self.0.view_id()
    }

    /// The 32-byte digest of the tree in the view.
    #[getter]
    fn root<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.0.root())
    }

    /// The 16 bytes that identify the store of the view.
    #[getter]
    fn store_id<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.0.store_id())
    }

    /// The settings that the view was made with.
    #[getter]
    fn settings(&self) -> PyViewSettings {
        PyViewSettings(self.0.settings().clone())
    }

    /// The unresolved conflicts by path.
    #[getter]
    fn conflicts(&self) -> BTreeMap<String, PyViewConflict> {
        py_conflicts(self.0.conflicts())
    }

    /// Return the encoded bytes.
    fn encode<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.0.encode())
    }

    /// Read the value from its encoded bytes.
    #[staticmethod]
    fn decode(py: Python<'_>, data: &[u8]) -> PyResult<Self> {
        map_store(py, ViewMarker::decode(data)).map(Self)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = ["view_id", "root", "store_id", "settings", "conflicts"];
        repr_of(slf, "ViewMarker", &fields)
    }
}

/// What a store remembers about a view.
#[pyclass(
    name = "ViewRecord",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyViewRecord(pub(crate) ViewRecord);

#[pymethods]
impl PyViewRecord {
    /// The id of the view.
    #[getter]
    fn id(&self) -> &str {
        self.0.id()
    }

    /// The directory of the view.
    #[getter]
    fn at(&self) -> &str {
        self.0.at()
    }

    /// The digest of the tree in the view.
    #[getter]
    fn tree(&self) -> PyDigest {
        PyDigest(self.0.tree())
    }

    /// The settings that the view was made with.
    #[getter]
    fn settings(&self) -> PyViewSettings {
        PyViewSettings(self.0.settings().clone())
    }

    /// The unresolved conflicts by path.
    #[getter]
    fn conflicts(&self) -> BTreeMap<String, PyViewConflict> {
        py_conflicts(self.0.conflicts())
    }

    /// Return the encoded bytes.
    fn encode<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.0.encode())
    }

    /// Read a record from its bytes.
    ///
    /// *algorithm* is the hash function of the store.
    #[staticmethod]
    #[pyo3(signature = (data, algorithm = "sha256"))]
    fn decode(py: Python<'_>, data: &[u8], algorithm: &str) -> PyResult<Self> {
        let algorithm = parse_algorithm(algorithm)?;
        map_store(py, ViewRecord::decode(data, algorithm)).map(Self)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(
            slf,
            "ViewRecord",
            &["id", "at", "tree", "settings", "conflicts"],
        )
    }
}

/// One target of a ref, with its metadata.
#[pyclass(name = "RefCandidate", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq)]
pub(crate) struct PyRefCandidate(pub(crate) RefCandidate);

#[pymethods]
impl PyRefCandidate {
    #[new]
    #[pyo3(signature = (target, meta = None))]
    fn new(target: PyDigest, meta: Option<&Bound<'_, PyDict>>) -> PyResult<Self> {
        Ok(Self(RefCandidate::with_meta(target.0, to_value_map(meta)?)))
    }

    /// The digest that the ref points to.
    #[getter]
    fn target(&self) -> PyDigest {
        PyDigest(self.0.target)
    }

    /// The metadata.
    ///
    /// Empty when there is none.
    #[getter]
    fn meta<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        from_value_map(py, &self.0.meta)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "RefCandidate", &["target", "meta"])
    }
}

/// A ref.
///
/// It has one candidate, or several when writers disagree.
#[pyclass(name = "RefEntry", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq)]
pub(crate) struct PyRefEntry(pub(crate) RefEntry);

#[pymethods]
impl PyRefEntry {
    /// The name of the ref in its namespace.
    #[getter]
    fn key(&self) -> &str {
        self.0.key()
    }

    /// The candidates in order.
    #[getter]
    fn candidates(&self) -> Vec<PyRefCandidate> {
        self.0
            .candidates()
            .iter()
            .cloned()
            .map(PyRefCandidate)
            .collect()
    }

    /// Whether there is more than one candidate.
    #[getter]
    fn is_conflict(&self) -> bool {
        self.0.is_conflict()
    }

    /// The digest that the ref points to.
    ///
    /// Raises `RefConflict` for a ref in conflict.
    #[getter]
    fn target(&self, py: Python<'_>) -> PyResult<PyDigest> {
        map_store(py, self.0.target()).map(PyDigest)
    }

    /// The metadata of the ref.
    ///
    /// Raises `RefConflict` for a ref in conflict.
    #[getter]
    fn meta<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        from_value_map(py, map_store(py, self.0.meta())?)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "RefEntry", &["key", "candidates"])
    }
}

/// One step in the history of a namespace.
#[pyclass(name = "NamespaceOp", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq)]
pub(crate) struct PyNamespaceOp(pub(crate) NamespaceOp);

#[pymethods]
impl PyNamespaceOp {
    /// The digest of the version that the step made.
    #[getter]
    fn version(&self) -> PyDigest {
        PyDigest(self.0.version)
    }

    /// The digests of the versions before it.
    #[getter]
    fn parents(&self) -> Vec<PyDigest> {
        self.0.parents.iter().copied().map(PyDigest).collect()
    }

    /// The digest of the map with all refs after the step.
    #[getter]
    fn refs_root(&self) -> PyDigest {
        PyDigest(self.0.refs_root)
    }

    /// The digests of other objects that belong to the step, by name.
    #[getter]
    fn attachments(&self) -> BTreeMap<String, PyDigest> {
        self.0
            .attachments
            .iter()
            .map(|(name, digest)| (name.clone(), PyDigest(*digest)))
            .collect()
    }

    /// The digest of the receipt, or `None`.
    #[getter]
    fn receipt(&self) -> Option<PyDigest> {
        self.0.receipt.map(PyDigest)
    }

    /// The names and values that the writer added, in order.
    #[getter]
    fn headers<'py>(&self, py: Python<'py>) -> PyResult<Headers<'py>> {
        from_headers(py, &self.0.headers)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = [
            "version",
            "parents",
            "refs_root",
            "attachments",
            "receipt",
            "headers",
        ];
        repr_of(slf, "NamespaceOp", &fields)
    }
}

/// One change to a map.
#[pyclass(name = "MapMutation", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq)]
pub(crate) struct PyMapMutation(pub(crate) MapMutation);

#[pymethods]
impl PyMapMutation {
    /// Give *key* the value *value*.
    #[staticmethod]
    fn set(key: &[u8], value: &Bound<'_, PyAny>) -> PyResult<Self> {
        Ok(Self(MapMutation::set(key, to_value(value)?)))
    }

    /// Remove *key*.
    #[staticmethod]
    fn remove(key: &[u8]) -> Self {
        Self(MapMutation::remove(key))
    }

    /// The key that changes.
    #[getter]
    fn key<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.0.key())
    }

    /// Whether the change removes the key.
    #[getter]
    fn is_remove(&self) -> bool {
        matches!(self.0, MapMutation::Remove { .. })
    }

    /// The new value.
    ///
    /// `None` for a change that removes the key.
    #[getter]
    fn value<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        match &self.0 {
            MapMutation::Set { value, .. } => from_value(py, value),
            _ => Ok(py.None().into_bound(py)),
        }
    }

    fn __repr__(&self, py: Python<'_>) -> PyResult<String> {
        let key = self.key(py).repr()?;
        if self.is_remove() {
            return Ok(format!("MapMutation.remove({key})"));
        }
        Ok(format!(
            "MapMutation.set({key}, {})",
            self.value(py)?.repr()?
        ))
    }
}
