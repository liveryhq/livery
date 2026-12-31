//! PyO3 native extension module for `livery-os`.
//!
//! Wraps the cross-platform `livery_os` filesystem, CoW/hardlink materialisation,
//! read-only sealing, PID-reuse-safe lockfile, and host/data-dir discovery primitives
//! for CPython (`abi3-py311` and free-threaded builds with `gil_used = false`).

#![forbid(unsafe_code)]
#![deny(missing_docs)]

mod buffer;
mod error;
mod handles;

use std::path::PathBuf;

use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyTuple};

use crate::buffer::extract_bytes;
use crate::error::{
    map_os, parse_clone_mode, parse_dir_kind, parse_dir_layout, parse_durability, parse_pid_u32,
    to_py_path,
};
use crate::handles::{PyAtomicDir, PyAtomicFile, PyHost, PyLockFile, PySharedFile, PyUtcTimestamp};

/// Open `path` read-only with full concurrent read, write, and delete sharing.
#[pyfunction]
fn open_readonly_shared(py: Python<'_>, path: PathBuf) -> PyResult<PySharedFile> {
    PySharedFile::open_path(py, path)
}

/// Atomically write `data` to `path` via a same-filesystem sibling `.part` file.
#[pyfunction]
#[pyo3(signature = (path, data, *, durability = "os"))]
fn atomic_write(
    py: Python<'_>,
    path: PathBuf,
    data: &Bound<'_, PyAny>,
    durability: &str,
) -> PyResult<()> {
    let dur = parse_durability(durability)?;
    let bytes = extract_bytes(py, data)?;
    map_os(
        py,
        py.detach(|| livery_os::atomic_write(&path, bytes.as_slice(), dur)),
    )
}

/// Atomically write `data` to `path` via `hard_link` only if `path` does not exist.
#[pyfunction]
#[pyo3(signature = (path, data, *, durability = "os"))]
fn atomic_write_if_absent(
    py: Python<'_>,
    path: PathBuf,
    data: &Bound<'_, PyAny>,
    durability: &str,
) -> PyResult<bool> {
    let dur = parse_durability(durability)?;
    let bytes = extract_bytes(py, data)?;
    map_os(
        py,
        py.detach(|| livery_os::atomic_write_if_absent(&path, bytes.as_slice(), dur)),
    )
}

/// Atomically replace `dst` with `src` on the same filesystem.
#[pyfunction]
fn replace_atomic(py: Python<'_>, src: PathBuf, dst: PathBuf) -> PyResult<()> {
    map_os(py, py.detach(|| livery_os::replace_atomic(&src, &dst)))
}

/// Read the entire contents of `path` using a shared read-only handle and Windows retries.
#[pyfunction]
fn read_bytes_retry<'py>(py: Python<'py>, path: PathBuf) -> PyResult<Bound<'py, PyBytes>> {
    let bytes = map_os(py, py.detach(|| livery_os::read_bytes_retry(&path)))?;
    Ok(PyBytes::new(py, &bytes))
}

/// Unlink `path`, returning `False` when already absent and retrying Windows sharing locks.
#[pyfunction]
fn unlink_retry(py: Python<'_>, path: PathBuf) -> PyResult<bool> {
    map_os(py, py.detach(|| livery_os::unlink_retry(&path)))
}

/// Materialise file `src` at `dst` using the cheapest rung permitted by `mode`.
#[pyfunction]
#[pyo3(signature = (src, dst, *, mode = "writable"))]
fn clone_file(py: Python<'_>, src: PathBuf, dst: PathBuf, mode: &str) -> PyResult<&'static str> {
    let parsed = parse_clone_mode(mode)?;
    let res = py.detach(|| livery_os::clone_file(&src, &dst, parsed));
    Ok(map_os(py, res)?.as_str())
}

/// Materialise a file or directory tree `src` at `dst` using the cheapest rung permitted by `mode`.
#[pyfunction]
#[pyo3(signature = (src, dst, *, mode = "writable"))]
fn clone_tree(py: Python<'_>, src: PathBuf, dst: PathBuf, mode: &str) -> PyResult<&'static str> {
    let parsed = parse_clone_mode(mode)?;
    let res = py.detach(|| livery_os::clone_tree(&src, &dst, parsed));
    Ok(map_os(py, res)?.as_str())
}

/// Recursively seal `path` read-only without following symlinks.
#[pyfunction]
fn seal_readonly(py: Python<'_>, path: PathBuf) -> PyResult<()> {
    map_os(py, py.detach(|| livery_os::seal_readonly(&path)))
}

/// Tear down a sealed file, symlink, or directory tree cleanly across macOS, Linux, and Windows.
#[pyfunction]
fn remove_sealed_all(py: Python<'_>, path: PathBuf) -> PyResult<()> {
    map_os(py, py.detach(|| livery_os::remove_sealed_all(&path)))
}

/// Return `True` if OS process `pid` currently exists and has not terminated.
#[pyfunction]
fn process_alive(py: Python<'_>, pid: i64) -> PyResult<bool> {
    let raw = parse_pid_u32(pid)?;
    Ok(py.detach(|| livery_os::process_alive(raw)))
}

/// Return an incarnation-specific start timestamp for `pid`, or `None` if unavailable.
#[pyfunction]
fn process_start_time(py: Python<'_>, pid: i64) -> PyResult<Option<u64>> {
    let raw = parse_pid_u32(pid)?;
    Ok(py.detach(|| livery_os::process_start_time(raw)))
}

/// Resolve a user data, cache, or configuration directory under `"platform"` or `"xdg"` layout.
#[pyfunction]
fn user_dir<'py>(
    py: Python<'py>,
    kind: &str,
    layout: &str,
    env_prefix: &str,
    app_name: &str,
) -> PyResult<Bound<'py, PyAny>> {
    let dk = parse_dir_kind(kind)?;
    let dl = parse_dir_layout(layout)?;
    map_os(
        py,
        py.detach(|| livery_os::user_dir(dk, dl, env_prefix, app_name)),
    )
    .and_then(|resolved| to_py_path(py, &resolved))
}

/// Lower the calling worker thread or process to polite background scheduling priority.
#[pyfunction]
fn set_background_qos(py: Python<'_>) -> PyResult<()> {
    map_os(py, py.detach(livery_os::set_background_qos))
}

/// Bind `livery.os._native` without re-enabling the GIL on free-threaded builds.
#[pymodule(name = "_native", gil_used = false)]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = m.py();
    let all_hosts = PyTuple::new(py, livery_os::ALL_HOSTS.iter().map(|h| h.as_str()))?;
    let default_hosts = PyTuple::new(py, livery_os::DEFAULT_HOSTS.iter().map(|h| h.as_str()))?;

    m.add("ALL_HOSTS", all_hosts)?;
    m.add("DEFAULT_HOSTS", default_hosts)?;

    m.add_class::<PySharedFile>()?;
    m.add_class::<PyAtomicFile>()?;
    m.add_class::<PyAtomicDir>()?;
    m.add_class::<PyLockFile>()?;
    m.add_class::<PyHost>()?;
    m.add_class::<PyUtcTimestamp>()?;

    m.add_function(wrap_pyfunction!(open_readonly_shared, m)?)?;
    m.add_function(wrap_pyfunction!(atomic_write, m)?)?;
    m.add_function(wrap_pyfunction!(atomic_write_if_absent, m)?)?;
    m.add_function(wrap_pyfunction!(replace_atomic, m)?)?;
    m.add_function(wrap_pyfunction!(read_bytes_retry, m)?)?;
    m.add_function(wrap_pyfunction!(unlink_retry, m)?)?;
    m.add_function(wrap_pyfunction!(clone_file, m)?)?;
    m.add_function(wrap_pyfunction!(clone_tree, m)?)?;
    m.add_function(wrap_pyfunction!(seal_readonly, m)?)?;
    m.add_function(wrap_pyfunction!(remove_sealed_all, m)?)?;
    m.add_function(wrap_pyfunction!(process_alive, m)?)?;
    m.add_function(wrap_pyfunction!(process_start_time, m)?)?;
    m.add_function(wrap_pyfunction!(user_dir, m)?)?;
    m.add_function(wrap_pyfunction!(set_background_qos, m)?)?;
    Ok(())
}
