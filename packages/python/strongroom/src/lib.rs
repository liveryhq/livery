//! PyO3 native extension module for `livery-strongroom`.
//!
//! Wraps the public API of the crate for CPython (`abi3-py311` and free-threaded builds with
//! `gil_used = false`). Every call that can read or write releases the GIL.

#![forbid(unsafe_code)]
#![deny(missing_docs)]

mod buffer;
mod convert;
mod digest;
mod error;
mod filter;
mod functions;
mod policy;
mod records;
mod reports;
mod store;
mod tiers;
mod tree;

use pyo3::prelude::*;
use pyo3::types::PyBytes;

/// Bind `livery.strongroom_rust._native` without re-enabling the GIL on free-threaded builds.
#[pymodule(name = "_native", gil_used = false)]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = m.py();

    m.add(
        "DEFAULT_CHUNK_THRESHOLD",
        livery_strongroom::DEFAULT_CHUNK_THRESHOLD,
    )?;
    m.add("DIGEST_SIZE", livery_strongroom::DIGEST_SIZE)?;
    m.add("MANIFEST_NAME", livery_strongroom::MANIFEST_NAME)?;
    m.add(
        "MAX_FLAT_TREE_BYTES",
        livery_strongroom::MAX_FLAT_TREE_BYTES,
    )?;
    m.add(
        "MAX_FLAT_TREE_ENTRIES",
        livery_strongroom::MAX_FLAT_TREE_ENTRIES,
    )?;
    m.add("STORE_ID_SIZE", livery_strongroom::STORE_ID_SIZE)?;
    m.add("VIEW_MARKER_NAME", livery_strongroom::VIEW_MARKER_NAME)?;
    m.add(
        "MAGIC_ANNOTATION",
        PyBytes::new(py, livery_strongroom::MAGIC_ANNOTATION),
    )?;
    m.add(
        "MAGIC_PROLLY",
        PyBytes::new(py, livery_strongroom::MAGIC_PROLLY),
    )?;
    m.add(
        "MAGIC_TREE",
        PyBytes::new(py, livery_strongroom::MAGIC_TREE),
    )?;
    m.add(
        "MAGIC_VERSION",
        PyBytes::new(py, livery_strongroom::MAGIC_VERSION),
    )?;

    m.add_class::<digest::PyDigest>()?;
    m.add_class::<filter::PyGlobWalkFilter>()?;
    m.add_class::<filter::PyQuarantine>()?;
    m.add_class::<policy::PyManifest>()?;
    m.add_class::<policy::PyNamespace>()?;
    m.add_class::<policy::PyNamespaceConfig>()?;
    m.add_class::<policy::PyStoragePolicy>()?;
    m.add_class::<records::PyAnnotation>()?;
    m.add_class::<records::PyAnnotationRule>()?;
    m.add_class::<records::PyMapMutation>()?;
    m.add_class::<records::PyNamespaceOp>()?;
    m.add_class::<records::PyRefCandidate>()?;
    m.add_class::<records::PyRefEntry>()?;
    m.add_class::<records::PySubject>()?;
    m.add_class::<records::PyTierListing>()?;
    m.add_class::<records::PyTombstone>()?;
    m.add_class::<records::PyVersion>()?;
    m.add_class::<records::PyViewConflict>()?;
    m.add_class::<records::PyViewMarker>()?;
    m.add_class::<records::PyViewRecord>()?;
    m.add_class::<records::PyViewSettings>()?;
    m.add_class::<reports::PyBackingSlice>()?;
    m.add_class::<reports::PyCollectedTree>()?;
    m.add_class::<reports::PyCompactReport>()?;
    m.add_class::<reports::PyDiffEntry>()?;
    m.add_class::<reports::PyImportReport>()?;
    m.add_class::<reports::PyMergeResult>()?;
    m.add_class::<reports::PyObjectStat>()?;
    m.add_class::<reports::PyQuarantinedPath>()?;
    m.add_class::<reports::PyScrubReport>()?;
    m.add_class::<reports::PySweepReport>()?;
    m.add_class::<reports::PyTreeDiffEntry>()?;
    m.add_class::<reports::PyViewStats>()?;
    m.add_class::<reports::PyViewStatus>()?;
    m.add_class::<store::PyMap>()?;
    m.add_class::<store::PyObjectReader>()?;
    m.add_class::<store::PyStore>()?;
    m.add_class::<store::PyView>()?;
    m.add_class::<store::PyWriteBatch>()?;
    m.add_class::<tiers::PyFetchedResponse>()?;
    m.add_class::<tiers::PyFolderSource>()?;
    m.add_class::<tiers::PyGrant>()?;
    m.add_class::<tiers::PyHttpSource>()?;
    m.add_class::<tiers::PyHttpTier>()?;
    m.add_class::<tiers::PyLocalTier>()?;
    m.add_class::<tiers::PyMemoryTier>()?;
    m.add_class::<tiers::PyNativeTier>()?;
    m.add_class::<tiers::PyObjectMeta>()?;
    m.add_class::<tiers::PyOriginHint>()?;
    m.add_class::<tiers::PySourceLimits>()?;
    m.add_class::<tiers::PyTierCapabilities>()?;
    m.add_class::<tiers::PyTierReadRequest>()?;
    m.add_class::<tiers::PyTierWrite>()?;
    m.add_class::<tree::PyConflictTerm>()?;
    m.add_class::<tree::PyTree>()?;
    m.add_class::<tree::PyTreeEntry>()?;

    m.add_function(wrap_pyfunction!(digest::digest_of, m)?)?;
    m.add_function(wrap_pyfunction!(digest::digest_stream, m)?)?;
    m.add_function(wrap_pyfunction!(digest::validate_tier_key, m)?)?;
    m.add_function(wrap_pyfunction!(error::_format_error_codes, m)?)?;
    m.add_function(wrap_pyfunction!(functions::escape_siblings, m)?)?;
    m.add_function(wrap_pyfunction!(functions::resolve_annotation_claims, m)?)?;
    m.add_function(wrap_pyfunction!(functions::unescape_name, m)?)?;
    m.add_function(wrap_pyfunction!(tiers::fetch_url, m)?)?;
    Ok(())
}
