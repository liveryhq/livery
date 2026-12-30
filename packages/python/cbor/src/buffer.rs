use livery_cbor::CodecError;
use pyo3::buffer::PyBuffer;
use pyo3::exceptions::{PyBufferError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::{PyByteArray, PyBytes, PyMemoryView};

use crate::error::{codec_err_to_py, custom_codec_err};

pub(crate) enum InputBytes<'a> {
    Borrowed(&'a [u8]),
    Owned(Vec<u8>),
}

impl InputBytes<'_> {
    #[inline]
    pub(crate) fn as_slice(&self) -> &[u8] {
        match self {
            Self::Borrowed(slice) => slice,
            Self::Owned(vec) => vec.as_slice(),
        }
    }
}

pub(crate) fn type_name(obj: &Bound<'_, PyAny>) -> String {
    obj.get_type()
        .qualname()
        .map_or_else(|_| "unknown".to_owned(), |name| name.to_string())
}

pub(crate) fn read_memoryview_bytes(
    py: Python<'_>,
    mv: &Bound<'_, PyMemoryView>,
) -> PyResult<Vec<u8>> {
    if let Ok(buf) = PyBuffer::<u8>::get(mv.as_any()) {
        let out = buf.to_vec(py);
        buf.release(py);
        return out;
    }
    let raw = mv.call_method0("tobytes")?;
    let bytes = raw.cast::<PyBytes>()?;
    Ok(bytes.as_bytes().to_vec())
}

pub(crate) fn extract_input_bytes<'a>(
    py: Python<'_>,
    obj: &'a Bound<'_, PyAny>,
) -> PyResult<InputBytes<'a>> {
    if let Ok(bytes) = obj.cast_exact::<PyBytes>() {
        return Ok(InputBytes::Borrowed(bytes.as_bytes()));
    }
    if let Ok(bytearray) = obj.cast_exact::<PyByteArray>() {
        return Ok(InputBytes::Owned(bytearray.to_vec()));
    }
    if let Ok(mv) = obj.cast_exact::<PyMemoryView>() {
        return Ok(InputBytes::Owned(read_memoryview_bytes(py, mv)?));
    }
    Err(custom_codec_err(
        py,
        format!(
            "cannot decode {}: expected bytes, bytearray, or memoryview",
            type_name(obj)
        ),
        "unsupported_type",
        None,
    ))
}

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

pub(crate) fn extract_backing_bytes(
    py: Python<'_>,
    obj: &Bound<'_, PyAny>,
) -> PyResult<BackingBytes> {
    if let Ok(bytes) = obj.cast_exact::<PyBytes>() {
        return Ok(BackingBytes::Py(PyBackedBytes::from(bytes.clone())));
    }
    if let Ok(bytearray) = obj.cast_exact::<PyByteArray>() {
        return Ok(BackingBytes::Rust(bytearray.to_vec()));
    }
    if let Ok(mv) = obj.cast_exact::<PyMemoryView>() {
        return Ok(BackingBytes::Rust(read_memoryview_bytes(py, mv)?));
    }
    Err(custom_codec_err(
        py,
        format!(
            "cannot decode {}: expected bytes, bytearray, or memoryview",
            type_name(obj)
        ),
        "unsupported_type",
        None,
    ))
}

pub(crate) fn write_to_py_buffer(
    py: Python<'_>,
    buffer_obj: &Bound<'_, PyAny>,
    offset: isize,
    payload: &[u8],
) -> PyResult<usize> {
    if offset < 0 {
        return Err(PyValueError::new_err(format!(
            "buffer offset must be non-negative, got {offset}"
        )));
    }
    let off = offset as usize;
    let buf = PyBuffer::<u8>::get(buffer_obj)?;
    if buf.readonly() {
        buf.release(py);
        return Err(PyTypeError::new_err("destination buffer is read-only"));
    }
    let Some(cells) = buf.as_mut_slice(py) else {
        buf.release(py);
        return Err(PyBufferError::new_err(
            "destination buffer must be C-contiguous",
        ));
    };
    if off > cells.len() {
        let len = cells.len();
        buf.release(py);
        return Err(PyValueError::new_err(format!(
            "buffer offset {off} exceeds destination buffer length {len}"
        )));
    }
    let avail = cells.len() - off;
    if avail < payload.len() {
        buf.release(py);
        return Err(codec_err_to_py(
            py,
            &CodecError::BufferTooSmall {
                needed: payload.len(),
                capacity: avail,
            },
        ));
    }
    for (cell, &byte) in cells[off..off + payload.len()].iter().zip(payload) {
        cell.set(byte);
    }
    buf.release(py);
    Ok(payload.len())
}
