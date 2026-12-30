use livery_cbor::{ItemKind, Token, WalkReader};
use pyo3::basic::CompareOp;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};

use crate::buffer::extract_input_bytes;
use crate::codec::decode_slice;
use crate::error::codec_err_to_py;

pub(crate) fn kind_name(kind: ItemKind) -> &'static str {
    match kind {
        ItemKind::Null => "null",
        ItemKind::Bool => "bool",
        ItemKind::Int => "int",
        ItemKind::Float => "float",
        ItemKind::Bytes => "bytes",
        ItemKind::Text => "text",
        ItemKind::Array => "array",
        ItemKind::Map => "map",
    }
}

pub(crate) fn inspect_raw_bytes(data: &[u8]) -> Result<(ItemKind, u16), livery_cbor::CodecError> {
    let mut walker = WalkReader::new(data);
    let mut root_kind = ItemKind::Null;
    let mut has_root = false;
    let mut max_depth: usize = 0;
    let mut open: Vec<u64> = Vec::new();

    while let Some(token) = walker.next_token()? {
        let cur_depth = open.len();
        let (token_kind, push_count) = match token {
            Token::Null => (ItemKind::Null, 0),
            Token::Bool(_) => (ItemKind::Bool, 0),
            Token::Int(_) => (ItemKind::Int, 0),
            Token::Float(_) => (ItemKind::Float, 0),
            Token::Bytes(_) => (ItemKind::Bytes, 0),
            Token::Text(_) => (ItemKind::Text, 0),
            Token::Array { len, .. } => {
                max_depth = max_depth.max(cur_depth + 1);
                (ItemKind::Array, len)
            }
            Token::Map { len, .. } => {
                max_depth = max_depth.max(cur_depth + 1);
                (ItemKind::Map, len)
            }
            Token::MapKey(_) => continue,
        };
        if !has_root {
            root_kind = token_kind;
            has_root = true;
        }
        if push_count > 0 {
            open.push(push_count);
            continue;
        }
        while let Some(rem) = open.last_mut() {
            *rem -= 1;
            if *rem > 0 {
                break;
            }
            open.pop();
        }
    }
    Ok((root_kind, max_depth as u16))
}

/// Immutable, pre-validated canonical CBOR item slice.
#[pyclass(name = "Raw", module = "livery.cbor", frozen)]
pub(crate) struct PyRaw {
    bytes: Box<[u8]>,
    kind: ItemKind,
    max_depth: u16,
}

impl PyRaw {
    pub(crate) fn from_validated_vec(py: Python<'_>, data: Vec<u8>) -> PyResult<Self> {
        let (kind, max_depth) = py
            .detach(|| inspect_raw_bytes(&data))
            .map_err(|err| codec_err_to_py(py, &err))?;
        Ok(Self {
            bytes: data.into_boxed_slice(),
            kind,
            max_depth,
        })
    }

    #[inline]
    pub(crate) fn as_bytes(&self) -> &[u8] {
        &self.bytes
    }

    #[inline]
    pub(crate) fn max_depth(&self) -> u16 {
        self.max_depth
    }
}

#[pymethods]
impl PyRaw {
    #[new]
    fn new(py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<Self> {
        let input = extract_input_bytes(py, data)?;
        Self::from_validated_vec(py, input.as_slice().to_vec())
    }

    #[getter]
    fn data<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.bytes)
    }

    #[getter]
    fn kind(&self) -> &'static str {
        kind_name(self.kind)
    }

    fn decode(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        decode_slice(py, &self.bytes, 0, 0)
    }

    fn __bytes__<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.bytes)
    }

    fn __len__(&self) -> usize {
        self.bytes.len()
    }

    fn __repr__(&self, py: Python<'_>) -> PyResult<String> {
        let py_bytes = PyBytes::new(py, &self.bytes);
        let repr = py_bytes.as_any().repr()?;
        Ok(format!("Raw({repr})"))
    }

    fn __hash__(&self) -> u64 {
        let mut hasher = DefaultHasher::new();
        self.bytes.hash(&mut hasher);
        hasher.finish()
    }

    fn __richcmp__(&self, py: Python<'_>, other: &Bound<'_, PyAny>, op: CompareOp) -> Py<PyAny> {
        let Ok(other_raw) = other.cast_exact::<PyRaw>() else {
            return py.NotImplemented();
        };
        let eq = self.bytes == other_raw.borrow().bytes;
        match op {
            CompareOp::Eq => eq.into_pyobject(py).unwrap().to_owned().into_any().unbind(),
            CompareOp::Ne => (!eq)
                .into_pyobject(py)
                .unwrap()
                .to_owned()
                .into_any()
                .unbind(),
            _ => py.NotImplemented(),
        }
    }
}
