//! Digests, and the functions that compute them.

use std::hash::Hash;
use std::io::{self, Read};

use livery_strongroom::Digest;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::buffer::extract_bytes;
use crate::convert::parse_algorithm;
use crate::error::map_store;

/// The name of an object: a hash function and the 32 bytes of the hash.
#[pyclass(
    name = "Digest",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    ord,
    hash
)]
#[derive(Copy, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub(crate) struct PyDigest(pub(crate) Digest);

#[pymethods]
impl PyDigest {
    #[new]
    #[pyo3(signature = (data, algorithm = "sha256"))]
    fn new(py: Python<'_>, data: &[u8], algorithm: &str) -> PyResult<Self> {
        let algorithm = parse_algorithm(algorithm)?;
        map_store(py, Digest::from_bytes(algorithm, data)).map(Self)
    }

    /// Read a digest from text such as `sha256:` and 64 lowercase hex digits.
    #[staticmethod]
    fn parse(py: Python<'_>, text: &str) -> PyResult<Self> {
        map_store(py, Digest::parse(text)).map(Self)
    }

    /// Create a digest from its 64 lowercase hex digits.
    #[staticmethod]
    #[pyo3(signature = (hex, algorithm = "sha256"))]
    fn from_hex(py: Python<'_>, hex: &str, algorithm: &str) -> PyResult<Self> {
        let algorithm = parse_algorithm(algorithm)?;
        map_store(py, Digest::from_parts(algorithm, hex)).map(Self)
    }

    /// The hash function.
    #[getter]
    fn algorithm(&self) -> &'static str {
        self.0.algorithm().as_str()
    }

    /// Return the hash as 64 lowercase hex digits.
    fn hex(&self) -> String {
        self.0.to_hex()
    }

    /// Return the three parts of the path of a loose object under `objects`.
    fn path_parts(&self) -> (&'static str, String, String) {
        self.0.path_parts()
    }

    fn __bytes__<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.0.as_bytes())
    }

    fn __str__(&self) -> String {
        self.0.to_string()
    }

    fn __repr__(&self) -> String {
        format!("Digest.parse('{}')", self.0)
    }

    fn __reduce__<'py>(&self, py: Python<'py>) -> PyResult<Reduced<'py>> {
        let class = py.get_type::<Self>().into_any();
        Ok((class, (self.__bytes__(py), self.algorithm())))
    }
}

/// What `pickle` needs to build a digest again: the class and its arguments.
type Reduced<'py> = (Bound<'py, PyAny>, (Bound<'py, PyBytes>, &'static str));

/// Reads from the `read` method of a Python binary file.
///
/// The thread that reads does not hold the GIL.
pub(crate) struct PyReader {
    object: Py<PyAny>,
}

impl PyReader {
    pub(crate) fn new(object: &Bound<'_, PyAny>) -> PyResult<Self> {
        if !object.hasattr("read")? {
            return Err(PyTypeError::new_err(format!(
                "expected a binary file with a read method, got {}",
                object.get_type().qualname()?
            )));
        }
        Ok(Self {
            object: object.clone().unbind(),
        })
    }
}

impl Read for PyReader {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        Python::attach(|py| {
            let data = self.object.bind(py).call_method1("read", (buf.len(),))?;
            let data = data.cast::<PyBytes>().map_err(|_| {
                PyTypeError::new_err("the read method of a binary file must return bytes")
            })?;
            let data = data.as_bytes();
            if data.len() > buf.len() {
                return Err(PyValueError::new_err(
                    "the read method returned more bytes than it was asked for",
                ));
            }
            buf[..data.len()].copy_from_slice(data);
            Ok(data.len())
        })
        .map_err(io::Error::other)
    }
}

/// Return the digest of *data*.
#[pyfunction]
#[pyo3(signature = (data, algorithm = "sha256"))]
pub(crate) fn digest_of(
    py: Python<'_>,
    data: &Bound<'_, PyAny>,
    algorithm: &str,
) -> PyResult<PyDigest> {
    let algorithm = parse_algorithm(algorithm)?;
    let data = extract_bytes(py, data)?;
    let digest = py.detach(|| livery_strongroom::digest_of(data.as_slice(), algorithm));
    map_store(py, digest).map(PyDigest)
}

/// Return the digest of everything that *reader* returns.
///
/// Only a small part is in memory at a time.
#[pyfunction]
#[pyo3(signature = (reader, algorithm = "sha256"))]
pub(crate) fn digest_stream(
    py: Python<'_>,
    reader: &Bound<'_, PyAny>,
    algorithm: &str,
) -> PyResult<PyDigest> {
    let algorithm = parse_algorithm(algorithm)?;
    let reader = PyReader::new(reader)?;
    let digest = py.detach(|| livery_strongroom::digest_stream(reader, algorithm));
    map_store(py, digest).map(PyDigest)
}

/// Return *key* if a tier accepts it, and raise `FormatError` otherwise.
#[pyfunction]
pub(crate) fn validate_tier_key(py: Python<'_>, key: &str) -> PyResult<String> {
    map_store(
        py,
        livery_strongroom::validate_tier_key(key).map(str::to_owned),
    )
}
