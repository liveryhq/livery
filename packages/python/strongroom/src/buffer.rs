use pyo3::buffer::PyBuffer;
use pyo3::exceptions::{PyBufferError, PyTypeError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::{PyByteArray, PyBytes};

pub(crate) enum BackingBytes {
    Py(PyBackedBytes),
    Rust(Vec<u8>),
}

impl BackingBytes {
    #[inline]
    pub(crate) fn as_slice(&self) -> &[u8] {
        match self {
            Self::Py(b) => b.as_ref(),
            Self::Rust(v) => v.as_slice(),
        }
    }
}

pub(crate) fn extract_bytes(py: Python<'_>, obj: &Bound<'_, PyAny>) -> PyResult<BackingBytes> {
    if let Ok(bytes) = obj.cast::<PyBytes>() {
        return Ok(BackingBytes::Py(PyBackedBytes::from(bytes.clone())));
    }
    if let Ok(bytearray) = obj.cast::<PyByteArray>() {
        return Ok(BackingBytes::Py(PyBackedBytes::from(bytearray.clone())));
    }
    if let Ok(buf) = PyBuffer::<u8>::get(obj) {
        let vec_res = buf.to_vec(py);
        buf.release(py);
        return Ok(BackingBytes::Rust(vec_res?));
    }
    let ty = obj.get_type().qualname()?.to_string();
    Err(PyTypeError::new_err(format!(
        "expected a bytes-like buffer, got {ty}"
    )))
}

pub(crate) fn inspect_writable_buffer_len(
    py: Python<'_>,
    buffer_obj: &Bound<'_, PyAny>,
) -> PyResult<usize> {
    let buf = PyBuffer::<u8>::get(buffer_obj)?;
    if buf.readonly() {
        buf.release(py);
        return Err(PyTypeError::new_err("destination buffer is read-only"));
    }
    if buf.as_mut_slice(py).is_none() {
        buf.release(py);
        return Err(PyBufferError::new_err(
            "destination buffer must be C-contiguous",
        ));
    }
    let len = buf.item_count();
    buf.release(py);
    Ok(len)
}

pub(crate) fn copy_into_writable_buffer(
    py: Python<'_>,
    buffer_obj: &Bound<'_, PyAny>,
    payload: &[u8],
) -> PyResult<usize> {
    let buf = PyBuffer::<u8>::get(buffer_obj)?;
    let cells = buf
        .as_mut_slice(py)
        .expect("validated C-contiguous writable buffer");
    let count = payload.len().min(cells.len());
    for (cell, &byte) in cells[..count].iter().zip(&payload[..count]) {
        cell.set(byte);
    }
    buf.release(py);
    Ok(count)
}
