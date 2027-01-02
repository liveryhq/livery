//! Directory trees and their entries.

use std::collections::BTreeMap;
use std::hash::Hash;

use livery_strongroom::{ConflictTerm, EntryKind, Tree, TreeEntry};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyIterator, PyList};

use crate::convert::{DigestArg, parse_entry_kind, parse_profile, repr_of};
use crate::error::map_store;

type Aliases = BTreeMap<String, Vec<u8>>;

fn digest_bytes<'py>(
    py: Python<'py>,
    digest: Option<&[u8; livery_strongroom::DIGEST_SIZE]>,
) -> Option<Bound<'py, PyBytes>> {
    digest.map(|bytes| PyBytes::new(py, bytes))
}

/// One side of a conflict: a tree entry without a name.
#[pyclass(
    name = "ConflictTerm",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyConflictTerm(pub(crate) ConflictTerm);

#[pymethods]
impl PyConflictTerm {
    #[new]
    #[pyo3(signature = (
        kind, *, size = 0, digest = None, target = None, major = 0, minor = 0,
        aliases = Aliases::new()
    ))]
    #[expect(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        kind: &str,
        size: u64,
        digest: Option<DigestArg>,
        target: Option<String>,
        major: u64,
        minor: u64,
        aliases: Aliases,
    ) -> PyResult<Self> {
        let kind = parse_entry_kind(kind)?;
        let digest = digest.map(DigestArg::raw);
        let term = ConflictTerm::new(kind, size, digest, target, major, minor, aliases);
        map_store(py, term).map(Self)
    }

    /// Create a term for a kind that has a size and a digest.
    #[staticmethod]
    fn sized(py: Python<'_>, kind: &str, size: u64, digest: DigestArg) -> PyResult<Self> {
        let kind = parse_entry_kind(kind)?;
        map_store(py, ConflictTerm::sized(kind, size, digest.raw())).map(Self)
    }

    /// Create a term for a symbolic link.
    #[staticmethod]
    fn symlink(py: Python<'_>, target: String) -> PyResult<Self> {
        map_store(py, ConflictTerm::symlink(target)).map(Self)
    }

    /// Create a term from an entry that is no conflict.
    #[staticmethod]
    fn from_tree_entry(py: Python<'_>, entry: PyTreeEntry) -> PyResult<Self> {
        map_store(py, ConflictTerm::from_tree_entry(&entry.0)).map(Self)
    }

    /// Return the term as an entry with *name*.
    fn to_tree_entry(&self, py: Python<'_>, name: String) -> PyResult<PyTreeEntry> {
        map_store(py, self.0.to_tree_entry(name)).map(PyTreeEntry)
    }

    /// What the term is.
    #[getter]
    fn kind(&self) -> &'static str {
        self.0.kind().as_str()
    }

    /// The size in bytes. 0 for a kind without a size.
    #[getter]
    fn size(&self) -> u64 {
        self.0.size()
    }

    /// The 32-byte digest, or `None` for a kind without one.
    #[getter]
    fn digest<'py>(&self, py: Python<'py>) -> Option<Bound<'py, PyBytes>> {
        digest_bytes(py, self.0.digest())
    }

    /// The target of a symbolic link, or `None`.
    #[getter]
    fn target(&self) -> Option<&str> {
        self.0.target()
    }

    /// The major number of a device.
    #[getter]
    fn major(&self) -> u64 {
        self.0.major()
    }

    /// The minor number of a device.
    #[getter]
    fn minor(&self) -> u64 {
        self.0.minor()
    }

    /// More digests of the same contents, by hash function.
    #[getter]
    fn aliases(&self) -> Aliases {
        self.0.aliases().clone()
    }

    /// Return the encoded bytes that sort terms and tell whether two are equal.
    fn canonical_key<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.0.canonical_key())
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = [
            "kind", "size", "digest", "target", "major", "minor", "aliases",
        ];
        repr_of(slf, "ConflictTerm", &fields)
    }
}

/// One name in a directory, and what it stands for.
#[pyclass(
    name = "TreeEntry",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyTreeEntry(pub(crate) TreeEntry);

#[pymethods]
impl PyTreeEntry {
    #[new]
    #[pyo3(signature = (
        kind, name, *, size = 0, digest = None, target = None, major = 0, minor = 0,
        aliases = Aliases::new()
    ))]
    #[expect(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        kind: &str,
        name: String,
        size: u64,
        digest: Option<DigestArg>,
        target: Option<String>,
        major: u64,
        minor: u64,
        aliases: Aliases,
    ) -> PyResult<Self> {
        let kind = parse_entry_kind(kind)?;
        let digest = digest.map(DigestArg::raw);
        let entry =
            TreeEntry::new_non_conflict(kind, name, size, digest, target, major, minor, aliases);
        map_store(py, entry).map(Self)
    }

    /// Create an entry for a kind that has a size and a digest.
    #[staticmethod]
    fn sized(
        py: Python<'_>,
        kind: &str,
        name: String,
        size: u64,
        digest: DigestArg,
    ) -> PyResult<Self> {
        let kind = parse_entry_kind(kind)?;
        map_store(py, TreeEntry::sized(kind, name, size, digest.raw())).map(Self)
    }

    /// Create an entry for a file.
    #[staticmethod]
    fn blob(py: Python<'_>, name: String, size: u64, digest: DigestArg) -> PyResult<Self> {
        map_store(py, TreeEntry::blob(name, size, digest.raw())).map(Self)
    }

    /// Create an entry for an executable file.
    #[staticmethod]
    fn executable(py: Python<'_>, name: String, size: u64, digest: DigestArg) -> PyResult<Self> {
        map_store(py, TreeEntry::executable(name, size, digest.raw())).map(Self)
    }

    /// Create an entry for a file that is stored in chunks.
    ///
    /// *digest* names its recipe.
    #[staticmethod]
    fn chunked_blob(py: Python<'_>, name: String, size: u64, digest: DigestArg) -> PyResult<Self> {
        map_store(py, TreeEntry::chunked_blob(name, size, digest.raw())).map(Self)
    }

    /// Create an entry for an executable file that is stored in chunks.
    #[staticmethod]
    fn chunked_executable(
        py: Python<'_>,
        name: String,
        size: u64,
        digest: DigestArg,
    ) -> PyResult<Self> {
        map_store(py, TreeEntry::chunked_executable(name, size, digest.raw())).map(Self)
    }

    /// Create an entry for a symbolic link with a relative *target*.
    #[staticmethod]
    fn symlink(py: Python<'_>, name: String, target: String) -> PyResult<Self> {
        map_store(py, TreeEntry::symlink(name, target)).map(Self)
    }

    /// Create an entry for a block or character device.
    #[staticmethod]
    fn device(py: Python<'_>, kind: &str, name: String, major: u64, minor: u64) -> PyResult<Self> {
        let kind = parse_entry_kind(kind)?;
        map_store(py, TreeEntry::device(kind, name, major, minor)).map(Self)
    }

    /// Create an entry of a kind that has nothing but a name.
    #[staticmethod]
    fn marker(py: Python<'_>, kind: &str, name: String) -> PyResult<Self> {
        let kind = parse_entry_kind(kind)?;
        map_store(py, TreeEntry::marker(kind, name)).map(Self)
    }

    /// Create an entry for a conflict.
    ///
    /// *adds* has its sides, and *removes* has what they started from.
    #[staticmethod]
    fn conflict(
        py: Python<'_>,
        name: String,
        removes: Vec<PyConflictTerm>,
        adds: Vec<PyConflictTerm>,
    ) -> PyResult<Self> {
        let removes = removes.into_iter().map(|term| term.0).collect();
        let adds = adds.into_iter().map(|term| term.0).collect();
        map_store(py, TreeEntry::conflict(name, removes, adds)).map(Self)
    }

    /// Return a copy that also has the digests *aliases*, by hash function.
    fn with_aliases(&self, py: Python<'_>, aliases: Aliases) -> PyResult<Self> {
        map_store(py, self.0.clone().with_aliases(aliases)).map(Self)
    }

    /// What the entry is.
    #[getter]
    fn kind(&self) -> &'static str {
        self.0.kind().as_str()
    }

    /// The name.
    #[getter]
    fn name(&self) -> &str {
        self.0.name()
    }

    /// The size in bytes. 0 for a kind without a size.
    #[getter]
    fn size(&self) -> u64 {
        self.0.size()
    }

    /// The 32-byte digest, or `None` for a kind without one.
    #[getter]
    fn digest<'py>(&self, py: Python<'py>) -> Option<Bound<'py, PyBytes>> {
        digest_bytes(py, self.0.digest())
    }

    /// The target of a symbolic link, or `None`.
    #[getter]
    fn target(&self) -> Option<&str> {
        self.0.target()
    }

    /// The versions that the sides of a conflict started from.
    #[getter]
    fn removes(&self) -> Vec<PyConflictTerm> {
        self.0
            .removes()
            .iter()
            .cloned()
            .map(PyConflictTerm)
            .collect()
    }

    /// The sides of a conflict.
    #[getter]
    fn adds(&self) -> Vec<PyConflictTerm> {
        self.0.adds().iter().cloned().map(PyConflictTerm).collect()
    }

    /// The major number of a device.
    #[getter]
    fn major(&self) -> u64 {
        self.0.major()
    }

    /// The minor number of a device.
    #[getter]
    fn minor(&self) -> u64 {
        self.0.minor()
    }

    /// More digests of the same contents, by hash function.
    #[getter]
    fn aliases(&self) -> Aliases {
        self.0.aliases().clone()
    }

    /// Whether the kind has a size and a digest.
    #[getter]
    fn is_sized(&self) -> bool {
        self.0.kind().is_sized()
    }

    /// Whether this is a file, of any of the four kinds.
    #[getter]
    fn is_file(&self) -> bool {
        self.0.kind().is_file()
    }

    /// Whether the file is stored in chunks.
    #[getter]
    fn is_chunked(&self) -> bool {
        self.0.kind().is_chunked()
    }

    /// Whether the file is executable.
    #[getter]
    fn is_executable(&self) -> bool {
        self.0.kind().is_executable()
    }

    /// Whether a view keeps the entry in its record and writes nothing to disk.
    #[getter]
    fn is_parked(&self) -> bool {
        self.0.kind().is_parked()
    }

    /// Whether this is a block or character device.
    #[getter]
    fn is_device(&self) -> bool {
        self.0.kind().is_device()
    }

    /// Whether the entry has nothing but a name.
    #[getter]
    fn is_marker(&self) -> bool {
        self.0.kind().is_marker()
    }

    /// Return the entry without its name, as a directory map stores it.
    fn encode_prolly_value<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.0.encode_prolly_value())
    }

    /// Read an entry from the key and the value in a directory map.
    #[staticmethod]
    #[pyo3(signature = (key, raw_value, profile = "portable"))]
    fn decode_prolly_entry(
        py: Python<'_>,
        key: &[u8],
        raw_value: &[u8],
        profile: &str,
    ) -> PyResult<Self> {
        let profile = parse_profile(profile)?;
        map_store(py, TreeEntry::decode_prolly_entry(key, raw_value, profile)).map(Self)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields: &[&str] = match slf.get().0.kind() {
            EntryKind::Conflict => &["kind", "name", "removes", "adds"],
            _ => &[
                "kind", "name", "size", "digest", "target", "major", "minor", "aliases",
            ],
        };
        repr_of(slf, "TreeEntry", fields)
    }
}

/// A directory: entries in the order of their names.
#[pyclass(name = "Tree", module = "livery.strongroom_rust", frozen, eq, hash)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyTree(pub(crate) Tree);

fn plain(entries: Vec<PyTreeEntry>) -> Vec<TreeEntry> {
    entries.into_iter().map(|entry| entry.0).collect()
}

#[pymethods]
impl PyTree {
    #[new]
    #[pyo3(signature = (entries = Vec::new()))]
    fn new(py: Python<'_>, entries: Vec<PyTreeEntry>) -> PyResult<Self> {
        map_store(py, Tree::new(plain(entries))).map(Self)
    }

    /// Create a tree from entries in any order.
    #[staticmethod]
    fn from_unsorted(py: Python<'_>, entries: Vec<PyTreeEntry>) -> PyResult<Self> {
        map_store(py, Tree::from_unsorted(plain(entries))).map(Self)
    }

    /// The entries in order.
    #[getter]
    fn entries(&self) -> Vec<PyTreeEntry> {
        self.0.entries().iter().cloned().map(PyTreeEntry).collect()
    }

    /// The sum of the sizes of all entries.
    #[getter]
    fn byte_total(&self) -> u64 {
        self.0.byte_total()
    }

    /// Return the entry with *name*, or `None`.
    fn get(&self, name: &str) -> Option<PyTreeEntry> {
        self.0.get(name).cloned().map(PyTreeEntry)
    }

    /// Return the bytes that a store keeps.
    ///
    /// A tree that is too large is refused.
    fn encode<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        Ok(PyBytes::new(py, &map_store(py, self.0.encode())?))
    }

    /// Read a tree from its bytes and check every name under *profile*.
    #[staticmethod]
    #[pyo3(signature = (data, profile = "portable"))]
    fn decode(py: Python<'_>, data: &[u8], profile: &str) -> PyResult<Self> {
        let profile = parse_profile(profile)?;
        map_store(py, Tree::decode(data, profile)).map(Self)
    }

    fn __len__(&self) -> usize {
        self.0.len()
    }

    fn __iter__<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyIterator>> {
        PyList::new(py, self.entries())?.try_iter()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "Tree", &["entries"])
    }
}
