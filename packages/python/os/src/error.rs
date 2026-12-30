use std::path::Path;
use std::time::Duration;

use livery_os::{CloneMode, DirKind, DirLayout, Durability, LinuxLibc, OsError};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;

static OS_ERROR_BUILDER: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static PATHLIB_PATH: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

fn error_builder(py: Python<'_>) -> PyResult<&Bound<'_, PyAny>> {
    let builder = OS_ERROR_BUILDER.get_or_try_init(py, || -> PyResult<Py<PyAny>> {
        let module = py.import("livery.os._errors")?;
        Ok(module.getattr("_rebuild_os_error")?.unbind())
    })?;
    Ok(builder.bind(py))
}

fn pathlib_path(py: Python<'_>) -> PyResult<&Bound<'_, PyAny>> {
    let cls = PATHLIB_PATH.get_or_try_init(py, || -> PyResult<Py<PyAny>> {
        let module = py.import("pathlib")?;
        Ok(module.getattr("Path")?.unbind())
    })?;
    Ok(cls.bind(py))
}

pub(crate) fn to_py_path<'py>(py: Python<'py>, path: &Path) -> PyResult<Bound<'py, PyAny>> {
    pathlib_path(py)?.call1((path,))
}

fn extract_error_paths(err: &OsError) -> (Option<&Path>, Option<&Path>) {
    match err {
        OsError::Io { path, .. }
        | OsError::InvalidPath { path, .. }
        | OsError::DestinationExists { path }
        | OsError::LockTimeout { path, .. } => (Some(path.as_path()), None),
        OsError::IoPair { src, dst, .. } => (Some(src.as_path()), Some(dst.as_path())),
        _ => (None, None),
    }
}

pub(crate) fn os_err_to_py(py: Python<'_>, err: &OsError) -> PyErr {
    let errno = err.io_error().and_then(std::io::Error::raw_os_error);
    let (p1, p2) = extract_error_paths(err);
    let filename = p1.map(|p| p.to_string_lossy().into_owned());
    let filename2 = p2.map(|p| p.to_string_lossy().into_owned());
    let message = err.to_string();
    let code = err.code();

    error_builder(py)
        .and_then(|builder| builder.call1((message, code, errno, filename, filename2)))
        .map_or_else(|e| e, PyErr::from_value)
}

pub(crate) fn map_os<T>(py: Python<'_>, res: livery_os::Result<T>) -> PyResult<T> {
    match res {
        Ok(val) => Ok(val),
        Err(err) => Err(os_err_to_py(py, &err)),
    }
}

pub(crate) fn parse_durability(value: &str) -> PyResult<Durability> {
    match value {
        "os" => Ok(Durability::Os),
        "full" => Ok(Durability::Full),
        _ => Err(PyValueError::new_err(format!(
            "invalid durability {value:?}: expected 'os' or 'full'"
        ))),
    }
}

pub(crate) fn parse_clone_mode(value: &str) -> PyResult<CloneMode> {
    match value {
        "readonly" => Ok(CloneMode::ReadOnly),
        "readonly_executable" => Ok(CloneMode::ReadOnlyExecutable),
        "writable" => Ok(CloneMode::Writable),
        _ => Err(PyValueError::new_err(format!(
            "invalid clone mode {value:?}: expected 'readonly', 'readonly_executable', or 'writable'"
        ))),
    }
}

pub(crate) fn parse_dir_kind(value: &str) -> PyResult<DirKind> {
    match value {
        "data" => Ok(DirKind::Data),
        "cache" => Ok(DirKind::Cache),
        "config" => Ok(DirKind::Config),
        _ => Err(PyValueError::new_err(format!(
            "invalid dir kind {value:?}: expected 'data', 'cache', or 'config'"
        ))),
    }
}

pub(crate) fn parse_dir_layout(value: &str) -> PyResult<DirLayout> {
    match value {
        "platform" => Ok(DirLayout::Platform),
        "xdg" => Ok(DirLayout::Xdg),
        _ => Err(PyValueError::new_err(format!(
            "invalid dir layout {value:?}: expected 'platform' or 'xdg'"
        ))),
    }
}

pub(crate) fn parse_linux_libc(value: Option<&str>) -> PyResult<Option<LinuxLibc>> {
    match value {
        None => Ok(None),
        Some("glibc") => Ok(Some(LinuxLibc::Glibc)),
        Some("musl") => Ok(Some(LinuxLibc::Musl)),
        Some(other) => Err(PyValueError::new_err(format!(
            "invalid linux_libc {other:?}: expected 'glibc', 'musl', or None"
        ))),
    }
}

pub(crate) fn parse_non_negative_u64(value: i128, name: &str) -> PyResult<u64> {
    if value < 0 {
        return Err(PyValueError::new_err(format!(
            "{name} must be non-negative, got {value}"
        )));
    }
    if value > i128::from(u64::MAX) {
        return Err(PyValueError::new_err(format!(
            "{name} {value} exceeds u64::MAX"
        )));
    }
    Ok(value as u64)
}

pub(crate) fn parse_non_negative_usize(value: isize, name: &str) -> PyResult<usize> {
    if value < 0 {
        return Err(PyValueError::new_err(format!(
            "{name} must be non-negative, got {value}"
        )));
    }
    Ok(value as usize)
}

pub(crate) fn parse_pid_u32(value: i64) -> PyResult<u32> {
    if value < 0 || value > i64::from(u32::MAX) {
        return Err(PyValueError::new_err(format!(
            "pid must be in 0..={}, got {value}",
            u32::MAX
        )));
    }
    Ok(value as u32)
}

pub(crate) fn parse_duration_secs(secs: f64, name: &str) -> PyResult<Duration> {
    if !secs.is_finite() || secs < 0.0 {
        return Err(PyValueError::new_err(format!(
            "{name} must be a finite non-negative number of seconds, got {secs}"
        )));
    }
    match Duration::try_from_secs_f64(secs) {
        Ok(dur) => Ok(dur),
        Err(_) => Err(PyValueError::new_err(format!(
            "{name} {secs} overflows Duration"
        ))),
    }
}
