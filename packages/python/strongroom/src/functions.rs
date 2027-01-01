//! Functions that work without a store.

use std::collections::BTreeMap;

use pyo3::prelude::*;
use pyo3::types::PyDict;

use crate::convert::from_value_map;
use crate::error::map_store;
use crate::records::PyAnnotation;

/// Return the escaped form of each name in a directory.
///
/// Names that differ only by case get different forms.
#[pyfunction]
pub(crate) fn escape_siblings(
    py: Python<'_>,
    names: Vec<String>,
) -> PyResult<BTreeMap<String, String>> {
    map_store(py, livery_strongroom::escape_siblings(&names))
}

/// Turn an escaped name back into the original.
#[pyfunction]
pub(crate) fn unescape_name(py: Python<'_>, escaped: &str) -> PyResult<String> {
    map_store(py, livery_strongroom::unescape_name(escaped))
}

/// Return the claims about *rel_path*.
///
/// For each claim, the rule with the longest prefix wins.
#[pyfunction]
pub(crate) fn resolve_annotation_claims<'py>(
    py: Python<'py>,
    annotation: PyAnnotation,
    rel_path: &str,
) -> PyResult<Bound<'py, PyDict>> {
    let claims = livery_strongroom::resolve_annotation_claims(&annotation.0, rel_path);
    from_value_map(py, &map_store(py, claims)?)
}
