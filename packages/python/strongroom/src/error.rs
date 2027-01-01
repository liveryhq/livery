//! Conversion between [`StoreError`] and the Python exceptions of `_errors.py`, both ways.

use std::io;
use std::path::PathBuf;

use livery_strongroom::{FormatErrorKind, StoreError};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;

static ERROR_BUILDER: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static ERROR_CLASS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// Every sub-code of a format error, to read a code back from a Python exception.
const FORMAT_KINDS: &[FormatErrorKind] = &[
    FormatErrorKind::BadMagic,
    FormatErrorKind::CompressionError,
    FormatErrorKind::DirtyView,
    FormatErrorKind::DuplicateEntry,
    FormatErrorKind::EmptyCollection,
    FormatErrorKind::EmptyRecipe,
    FormatErrorKind::ForbiddenChar,
    FormatErrorKind::InvalidCbor,
    FormatErrorKind::InvalidChunkSize,
    FormatErrorKind::InvalidDigest,
    FormatErrorKind::InvalidEscape,
    FormatErrorKind::InvalidFormat,
    FormatErrorKind::InvalidKey,
    FormatErrorKind::InvalidName,
    FormatErrorKind::InvalidPath,
    FormatErrorKind::InvalidPolicy,
    FormatErrorKind::InvalidUtf8,
    FormatErrorKind::MaxDepth,
    FormatErrorKind::MergeConflict,
    FormatErrorKind::MissingAnnotation,
    FormatErrorKind::MissingNode,
    FormatErrorKind::MissingRefTarget,
    FormatErrorKind::NameTooLong,
    FormatErrorKind::NotNfc,
    FormatErrorKind::OutOfRange,
    FormatErrorKind::ReservedName,
    FormatErrorKind::SizeMismatch,
    FormatErrorKind::SymlinkEscape,
    FormatErrorKind::TooManyEntries,
    FormatErrorKind::TrailerMismatch,
    FormatErrorKind::TrailingBytes,
    FormatErrorKind::Truncated,
    FormatErrorKind::UnknownAlgorithm,
    FormatErrorKind::UnknownEncoding,
    FormatErrorKind::UnknownKind,
    FormatErrorKind::UnknownProfile,
    FormatErrorKind::UnresolvedConflict,
    FormatErrorKind::UnsortedEntries,
    FormatErrorKind::UnsupportedFlags,
    FormatErrorKind::UnsupportedLayout,
    FormatErrorKind::ViewExists,
    FormatErrorKind::ViewMismatch,
    FormatErrorKind::ViewMissing,
    FormatErrorKind::WrongArity,
];

/// The sub-codes of a format error, for the test that compares them with the Python literal.
#[pyfunction]
pub(crate) fn _format_error_codes() -> Vec<&'static str> {
    FORMAT_KINDS.iter().map(|kind| kind.as_str()).collect()
}

fn errors_attr<'py>(
    py: Python<'py>,
    cell: &'static PyOnceLock<Py<PyAny>>,
    name: &str,
) -> PyResult<&'py Bound<'py, PyAny>> {
    let object = cell.get_or_try_init(py, || -> PyResult<Py<PyAny>> {
        let module = py.import("livery.strongroom_rust._errors")?;
        Ok(module.getattr(name)?.unbind())
    })?;
    Ok(object.bind(py))
}

/// The Python exception for `err`.
///
/// An exception that Python code raised inside a callback comes back as itself.
pub(crate) fn store_err_to_py(py: Python<'_>, err: &StoreError) -> PyErr {
    if let StoreError::Io { source, .. } = err
        && let Some(raised) = source
            .get_ref()
            .and_then(|inner| inner.downcast_ref::<PyErr>())
    {
        return raised.clone_ref(py);
    }
    let status = match err {
        StoreError::Unreachable { status, .. } | StoreError::PolicyDenied { status, .. } => *status,
        _ => None,
    };
    let (path, errno) = match err {
        StoreError::Io { path, source, .. } => (Some(path), source.raw_os_error()),
        StoreError::LockTimeout { path, .. } => (Some(path), None),
        _ => (None, None),
    };
    let path = path.map(|path| path.to_string_lossy().into_owned());
    errors_attr(py, &ERROR_BUILDER, "_rebuild")
        .and_then(|builder| builder.call1((err.to_string(), err.code(), status, path, errno)))
        .map_or_else(|failed| failed, PyErr::from_value)
}

/// Turn a crate result into a Python one.
pub(crate) fn map_store<T>(py: Python<'_>, result: livery_strongroom::Result<T>) -> PyResult<T> {
    result.map_err(|err| store_err_to_py(py, &err))
}

/// The [`StoreError`] for an exception that a Python callback raised while `op` ran on `key`.
///
/// An instance of the package's `StoreError` keeps its code, because the store decides by it:
/// a missing object is looked for elsewhere. Any other exception travels inside an I/O error
/// and reaches the caller unchanged.
pub(crate) fn py_err_to_store(
    py: Python<'_>,
    raised: PyErr,
    op: &'static str,
    key: &str,
) -> StoreError {
    let coded = errors_attr(py, &ERROR_CLASS, "StoreError")
        .and_then(|class| raised.value(py).is_instance(class))
        .unwrap_or(false)
        .then(|| coded_error(py, &raised))
        .flatten();
    coded.unwrap_or_else(|| StoreError::Io {
        op,
        path: PathBuf::from(key),
        source: io::Error::other(raised),
    })
}

fn coded_error(py: Python<'_>, raised: &PyErr) -> Option<StoreError> {
    let value = raised.value(py);
    let code: String = value.getattr("code").ok()?.extract().ok()?;
    let message = value.str().ok()?.to_string();
    let status = || {
        value
            .getattr("status")
            .ok()?
            .extract::<Option<u16>>()
            .ok()?
    };
    Some(match code.as_str() {
        "store_error" => StoreError::Store { message },
        "manifest_error" => StoreError::Manifest { message },
        "digest_mismatch" => StoreError::Integrity { message },
        "object_missing" => StoreError::MissingObject { message },
        "object_erased" => StoreError::ErasedObject { message },
        "ref_conflict" => StoreError::RefConflict { message },
        "write_once_refused" => StoreError::WriteOnceRefused { message },
        "not_fast_forward" => StoreError::NotFastForward { message },
        "ref_protected" => StoreError::RefProtected { message },
        "source_unavailable" => StoreError::Unreachable {
            status: status(),
            message,
        },
        "policy_denied" => StoreError::PolicyDenied {
            status: status(),
            message,
        },
        other => {
            let kind = FORMAT_KINDS.iter().find(|kind| kind.as_str() == other)?;
            StoreError::format(*kind, message)
        }
    })
}
