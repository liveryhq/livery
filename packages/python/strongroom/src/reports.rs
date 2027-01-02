//! What store operations return: plain values with attributes.

use std::collections::{BTreeMap, BTreeSet};

use livery_strongroom::{
    BackingSlice, CollectedTree, CompactReport, DiffEntry, Digest, ImportReport, MergeResult,
    ObjectStat, QuarantinedPath, ScrubReport, SweepReport, TreeDiffEntry, ViewStats, ViewStatus,
};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::convert::{diff_kind_str, dir_kind_str, from_value, repr_of, to_py_path};
use crate::digest::PyDigest;
use crate::tree::PyTreeEntry;

macro_rules! report {
    (
        $(#[$meta:meta])*
        $ty:ident = $name:literal { $($(#[$field_meta:meta])* $field:ident: $field_ty:ty),* $(,)? }
    ) => {
        $(#[$meta])*
        #[pyclass(name = $name, module = "livery.strongroom_rust", frozen, eq)]
        #[derive(Clone, PartialEq)]
        pub(crate) struct $ty { $($(#[$field_meta])* #[pyo3(get)] $field: $field_ty),* }

        #[pymethods]
        impl $ty {
            fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
                repr_of(slf, $name, &[$(stringify!($field)),*])
            }
        }
    };
}

fn digest_set(digests: BTreeSet<Digest>) -> BTreeSet<PyDigest> {
    digests.into_iter().map(PyDigest).collect()
}

report! {
    /// The size of an object and where the store keeps it.
    PyObjectStat = "ObjectStat" {
        /// The digest of the object.
        digest: PyDigest,
        /// The size in bytes before compression, or 0 for an absent object.
        size: u64,
        /// Where the store keeps the object.
        location: &'static str,
        /// The name of the pack that has the object, or `None`.
        pack_name: Option<String>,
        /// Whether the store has the object.
        is_present: bool,
    }
}

impl From<&ObjectStat> for PyObjectStat {
    fn from(stat: &ObjectStat) -> Self {
        Self {
            digest: PyDigest(stat.digest()),
            size: stat.size(),
            location: stat.location().as_str(),
            pack_name: stat.pack_name().map(str::to_owned),
            is_present: stat.location().is_present(),
        }
    }
}

/// The part of a file on disk that has the bytes of an object.
#[pyclass(
    name = "BackingSlice",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyBackingSlice(pub(crate) BackingSlice);

#[pymethods]
impl PyBackingSlice {
    /// The file.
    #[getter]
    fn path<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py_path(py, self.0.path())
    }

    /// The position of the first byte.
    #[getter]
    fn offset(&self) -> u64 {
        self.0.offset()
    }

    /// The number of bytes.
    #[getter]
    fn length(&self) -> u64 {
        self.0.len()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "BackingSlice", &["path", "offset", "length"])
    }
}

report! {
    /// What a merge made.
    PyMergeResult = "MergeResult" {
        /// The digest of the merged directory.
        tree: PyDigest,
        /// How the merged directory is stored.
        kind: &'static str,
        /// The kind of a tree entry for the merged directory.
        entry_kind: &'static str,
        /// The paths with a conflict, in order.
        ///
        /// Empty when the merge is clean.
        conflicts: Vec<String>,
    }
}

impl From<MergeResult> for PyMergeResult {
    fn from(result: MergeResult) -> Self {
        Self {
            tree: PyDigest(result.tree),
            kind: dir_kind_str(result.kind),
            entry_kind: result.kind.to_entry_kind().as_str(),
            conflicts: result.conflicts,
        }
    }
}

report! {
    /// One path that differs between two trees.
    PyTreeDiffEntry = "TreeDiffEntry" {
        /// The path from the root of the trees.
        path: String,
        /// What happened to the path.
        kind: &'static str,
        /// The entry before, or `None` for an added path.
        old: Option<PyTreeEntry>,
        /// The entry after, or `None` for a removed path.
        new: Option<PyTreeEntry>,
    }
}

impl From<TreeDiffEntry> for PyTreeDiffEntry {
    fn from(entry: TreeDiffEntry) -> Self {
        Self {
            path: entry.path,
            kind: diff_kind_str(entry.kind),
            old: entry.old.map(PyTreeEntry),
            new: entry.new.map(PyTreeEntry),
        }
    }
}

/// One key that differs between two maps.
#[pyclass(name = "DiffEntry", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq)]
pub(crate) struct PyDiffEntry(pub(crate) DiffEntry);

#[pymethods]
impl PyDiffEntry {
    /// The key.
    #[getter]
    fn key<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.0.key)
    }

    /// What happened to the key.
    #[getter]
    fn kind(&self) -> &'static str {
        diff_kind_str(self.0.kind)
    }

    /// The value before.
    ///
    /// `None` for an added key.
    #[getter]
    fn old_value<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        self.0
            .old_value
            .as_ref()
            .map(|v| from_value(py, v))
            .transpose()
    }

    /// The value after.
    ///
    /// `None` for a removed key.
    #[getter]
    fn new_value<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        self.0
            .new_value
            .as_ref()
            .map(|v| from_value(py, v))
            .transpose()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "DiffEntry", &["key", "kind", "old_value", "new_value"])
    }
}

report! {
    /// What an import added.
    PyImportReport = "ImportReport" { imported: usize, pack_name: Option<String> }
}

impl From<ImportReport> for PyImportReport {
    fn from(report: ImportReport) -> Self {
        Self {
            imported: report.imported,
            pack_name: report.pack_name,
        }
    }
}

report! {
    /// What a check of all objects found.
    PyScrubReport = "ScrubReport" { checked: usize, corrupt: Vec<PyDigest> }
}

impl From<ScrubReport> for PyScrubReport {
    fn from(report: ScrubReport) -> Self {
        Self {
            checked: report.checked,
            corrupt: report.corrupt.into_iter().map(PyDigest).collect(),
        }
    }
}

report! {
    /// What a rewrite of the packs changed.
    PyCompactReport = "CompactReport" {
        /// The number of packs before.
        packs_before: usize,
        /// The number of packs after.
        packs_after: usize,
        /// The size of all packs and their indexes before.
        bytes_before: u64,
        /// The size of all packs and their indexes after.
        bytes_after: u64,
        /// The digest of the new compression dictionary, or `None`.
        ///
        /// A dictionary is kept only when it makes the packs smaller.
        dict_digest: Option<PyDigest>,
    }
}

impl From<CompactReport> for PyCompactReport {
    fn from(report: CompactReport) -> Self {
        Self {
            packs_before: report.packs_before,
            packs_after: report.packs_after,
            bytes_before: report.bytes_before,
            bytes_after: report.bytes_after,
            dict_digest: report.dict_digest.map(PyDigest),
        }
    }
}

/// What a sweep removed.
#[pyclass(name = "SweepReport", module = "livery.strongroom_rust", frozen, eq)]
#[derive(Clone, PartialEq)]
pub(crate) struct PySweepReport(pub(crate) SweepReport);

#[pymethods]
impl PySweepReport {
    /// The number of objects that are still in use.
    #[getter]
    fn reachable_objects(&self) -> usize {
        self.0.reachable_objects
    }

    /// The number of loose objects that were removed, or would be in a dry run.
    #[getter]
    fn deleted_loose(&self) -> usize {
        self.0.deleted_loose
    }

    /// The number of packs that were removed, or would be in a dry run.
    #[getter]
    fn deleted_packs(&self) -> usize {
        self.0.deleted_packs
    }

    /// The space that was freed in bytes, or would be in a dry run.
    #[getter]
    fn bytes_reclaimed(&self) -> u64 {
        self.0.bytes_reclaimed
    }

    /// The digests of the objects that are still in use.
    #[getter]
    fn live_digests(&self) -> BTreeSet<PyDigest> {
        digest_set(self.0.live_digests.clone())
    }

    /// The digests of the objects that the store still has after the sweep.
    #[getter]
    fn kept_digests(&self) -> BTreeSet<PyDigest> {
        digest_set(self.0.kept_digests.clone())
    }

    /// The digests of the removed objects.
    #[getter]
    fn reclaimed_digests(&self) -> BTreeSet<PyDigest> {
        digest_set(self.0.reclaimed_digests.clone())
    }

    /// The ids of the views that are not in their directory any more.
    #[getter]
    fn missing_views(&self) -> Vec<String> {
        self.0.missing_views.clone()
    }

    /// The counts alone, because a store can have millions of digests.
    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        let fields = [
            "reachable_objects",
            "deleted_loose",
            "deleted_packs",
            "bytes_reclaimed",
            "missing_views",
        ];
        repr_of(slf, "SweepReport", &fields)
    }
}

report! {
    /// How the files of a view were made.
    PyViewStats = "ViewStats" {
        /// The number of entries that were written.
        entries: usize,
        /// The number of files that share their blocks with the store.
        cloned: usize,
        /// The number of files that are hard links to the store.
        hardlinked: usize,
        /// The number of files that were copied or unpacked.
        copied: usize,
        /// The number of symbolic links.
        symlinks: usize,
        /// The number of conflicts.
        conflicts: usize,
        /// The number of entries that are only in the record, such as devices.
        parked: usize,
        /// The path on disk of each entry whose name had to be escaped.
        escaped: BTreeMap<String, String>,
        /// The paths on disk with more than 260 bytes.
        ///
        /// Windows refuses them by default.
        over_limit: Vec<String>,
    }
}

impl From<ViewStats> for PyViewStats {
    fn from(stats: ViewStats) -> Self {
        Self {
            entries: stats.entries,
            cloned: stats.cloned,
            hardlinked: stats.hardlinked,
            copied: stats.copied,
            symlinks: stats.symlinks,
            conflicts: stats.conflicts,
            parked: stats.parked,
            escaped: stats.escaped,
            over_limit: stats.over_limit,
        }
    }
}

report! {
    /// A path that is on disk and that a tree leaves out.
    PyQuarantinedPath = "QuarantinedPath" { path: String, reason: String }
}

impl From<QuarantinedPath> for PyQuarantinedPath {
    fn from(path: QuarantinedPath) -> Self {
        Self {
            path: path.path,
            reason: path.reason,
        }
    }
}

report! {
    /// How a view on disk differs from its tree.
    PyViewStatus = "ViewStatus" {
        /// The paths that are only on disk.
        added: Vec<String>,
        /// The paths with other contents or another kind on disk.
        modified: Vec<String>,
        /// The paths that are only in the tree.
        removed: Vec<String>,
        /// The paths with an unresolved conflict.
        conflicts: Vec<String>,
        /// The paths that `WriteBatch.collect` would leave out or refuse.
        quarantined: Vec<PyQuarantinedPath>,
        /// Whether all lists are empty.
        is_clean: bool,
    }
}

impl From<ViewStatus> for PyViewStatus {
    fn from(status: ViewStatus) -> Self {
        Self {
            is_clean: status.is_clean(),
            added: status.added,
            modified: status.modified,
            removed: status.removed,
            conflicts: status.conflicts,
            quarantined: status.quarantined.into_iter().map(Into::into).collect(),
        }
    }
}

report! {
    /// The tree that was made from a directory.
    PyCollectedTree = "CollectedTree" {
        /// The digest of the tree.
        digest: PyDigest,
        /// How the tree is stored.
        kind: &'static str,
        /// The kind of a tree entry for this tree.
        entry_kind: &'static str,
        /// The paths that are on disk and **not in the tree**.
        ///
        /// Look at them before you delete the directory.
        quarantined: Vec<PyQuarantinedPath>,
    }
}

impl From<CollectedTree> for PyCollectedTree {
    fn from(tree: CollectedTree) -> Self {
        Self {
            digest: PyDigest(tree.digest),
            kind: dir_kind_str(tree.kind),
            entry_kind: tree.kind.to_entry_kind().as_str(),
            quarantined: tree.quarantined.into_iter().map(Into::into).collect(),
        }
    }
}
