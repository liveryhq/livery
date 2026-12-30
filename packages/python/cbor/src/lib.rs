//! PyO3 native extension module for `livery-cbor`.
//!
//! Wraps the pure-Rust `livery_cbor` deterministic RFC 8949 section 4.2.1 codec
//! for CPython (including `abi3-py311` and free-threaded builds with `gil_used = false`).

#![forbid(unsafe_code)]
#![deny(missing_docs)]

mod buffer;
mod codec;
mod error;
mod raw;
mod reader;
mod writer;

use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::PyBytes;

use crate::raw::PyRaw;
use crate::reader::{PyArrayReader, PyMapReader, PyReader};
use crate::writer::{PyArrayWriter, PyMapWriter, PyWriter};

/// Encode a Python value or `Raw` handle into canonical CBOR bytes.
#[pyfunction]
fn encode<'py>(py: Python<'py>, value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyBytes>> {
    codec::encode_py(py, value)
}

/// Encode a Python value or `Raw` handle into a mutable byte buffer starting at `offset`.
#[pyfunction]
#[pyo3(signature = (value, buffer, *, offset = 0))]
fn encode_into(
    py: Python<'_>,
    value: &Bound<'_, PyAny>,
    buffer: &Bound<'_, PyAny>,
    offset: isize,
) -> PyResult<usize> {
    codec::encode_into_py(py, value, buffer, offset)
}

/// Compute the exact canonical encoded byte length of a Python value or `Raw` handle.
#[pyfunction]
fn encoded_len(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<usize> {
    codec::encoded_len_py(py, value, 0)
}

/// Decode exactly one deterministically encoded CBOR item from `bytes`, `bytearray`, or `memoryview`.
#[pyfunction]
fn decode(py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    codec::decode_py(py, data)
}

/// Validate that `data` holds exactly one canonical CBOR item with no trailing bytes.
#[pyfunction]
fn validate(py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<()> {
    codec::validate_py(py, data)
}

/// Compare two text map keys in RFC 8949 canonical order (`-1`, `0`, or `1`).
#[pyfunction]
fn canonical_key_cmp(
    py: Python<'_>,
    lhs: &Bound<'_, PyAny>,
    rhs: &Bound<'_, PyAny>,
) -> PyResult<i8> {
    codec::canonical_key_cmp_py(py, lhs, rhs)
}

/// Return `True` when `keys` are strictly sorted and duplicate-free in canonical order.
#[pyfunction]
fn is_canonical_key_order(py: Python<'_>, keys: &Bound<'_, PyAny>) -> PyResult<bool> {
    codec::is_canonical_key_order_py(py, keys)
}

/// Sort `keys` in RFC 8949 canonical order, refusing duplicate or non-text keys.
#[pyfunction]
fn canonical_sort_keys(py: Python<'_>, keys: &Bound<'_, PyAny>) -> PyResult<Vec<PyBackedStr>> {
    codec::canonical_sort_keys_py(py, keys)
}

/// Bind `livery.cbor._native` without re-enabling the GIL on free-threaded builds.
#[pymodule(name = "_native", gil_used = false)]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("MAX_DEPTH", livery_cbor::MAX_DEPTH)?;
    m.add("INT_MIN", livery_cbor::INT_MIN)?;
    m.add("INT_MAX", livery_cbor::INT_MAX)?;
    m.add("CANONICAL_NAN", PyBytes::new(m.py(), &[0xf9, 0x7e, 0x00]))?;

    m.add_class::<PyRaw>()?;
    m.add_class::<PyReader>()?;
    m.add_class::<PyArrayReader>()?;
    m.add_class::<PyMapReader>()?;
    m.add_class::<PyWriter>()?;
    m.add_class::<PyArrayWriter>()?;
    m.add_class::<PyMapWriter>()?;

    m.add_function(wrap_pyfunction!(encode, m)?)?;
    m.add_function(wrap_pyfunction!(encode_into, m)?)?;
    m.add_function(wrap_pyfunction!(encoded_len, m)?)?;
    m.add_function(wrap_pyfunction!(decode, m)?)?;
    m.add_function(wrap_pyfunction!(validate, m)?)?;
    m.add_function(wrap_pyfunction!(canonical_key_cmp, m)?)?;
    m.add_function(wrap_pyfunction!(is_canonical_key_order, m)?)?;
    m.add_function(wrap_pyfunction!(canonical_sort_keys, m)?)?;
    Ok(())
}
