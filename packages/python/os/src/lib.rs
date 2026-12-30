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

use livery_os::{CloneOptions, Host};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyTuple};

use crate::buffer::extract_bytes;
use crate::error::{map_os, parse_durability, parse_pid_u32, to_py_path};
use crate::handles::{PyAtomicDir, PyAtomicFile, PyCloneCache, PyHost, PyLockFile, PySharedFile};

fn build_clone_options(
    writable: bool,
    allow_clone: Option<bool>,
    allow_hardlink: Option<bool>,
    allow_copy: Option<bool>,
) -> CloneOptions {
    let mut opts = CloneOptions::for_writable(writable);
    if let Some(v) = allow_clone {
        opts.allow_clone = v;
    }
    if let Some(v) = allow_hardlink {
        opts.allow_hardlink = v;
    }
    if let Some(v) = allow_copy {
        opts.allow_copy = v;
    }
    opts
}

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

/// Materialise file `src` at `dst` using the cheapest allowed rung (`"clone"`, `"hardlink"`, or `"copy"`).
#[pyfunction]
#[pyo3(signature = (src, dst, *, writable = true, allow_clone = None, allow_hardlink = None, allow_copy = None, cache = None))]
#[expect(clippy::too_many_arguments)]
fn clone_file(
    py: Python<'_>,
    src: PathBuf,
    dst: PathBuf,
    writable: bool,
    allow_clone: Option<bool>,
    allow_hardlink: Option<bool>,
    allow_copy: Option<bool>,
    cache: Option<&Bound<'_, PyCloneCache>>,
) -> PyResult<&'static str> {
    let opts = build_clone_options(writable, allow_clone, allow_hardlink, allow_copy);
    let res = match cache {
        Some(c) => {
            let cache_ref = c.get();
            py.detach(|| livery_os::clone_file_with_cache(&src, &dst, opts, &cache_ref.inner))
        }
        None => py.detach(|| livery_os::clone_file(&src, &dst, opts)),
    };
    Ok(map_os(py, res)?.as_str())
}

/// Materialise a file or directory tree `src` at `dst` using the cheapest allowed rung.
#[pyfunction]
#[pyo3(signature = (src, dst, *, writable = true, allow_clone = None, allow_hardlink = None, allow_copy = None, cache = None))]
#[expect(clippy::too_many_arguments)]
fn clone_tree(
    py: Python<'_>,
    src: PathBuf,
    dst: PathBuf,
    writable: bool,
    allow_clone: Option<bool>,
    allow_hardlink: Option<bool>,
    allow_copy: Option<bool>,
    cache: Option<&Bound<'_, PyCloneCache>>,
) -> PyResult<&'static str> {
    let opts = build_clone_options(writable, allow_clone, allow_hardlink, allow_copy);
    let res = match cache {
        Some(c) => {
            let cache_ref = c.get();
            py.detach(|| livery_os::clone_tree_with_cache(&src, &dst, opts, &cache_ref.inner))
        }
        None => py.detach(|| livery_os::clone_tree(&src, &dst, opts)),
    };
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

/// Detect and return the canonical Livery host key for the running machine.
#[pyfunction]
#[pyo3(signature = (*, env_prefix = None))]
fn current_host(py: Python<'_>, env_prefix: Option<&str>) -> PyResult<&'static str> {
    let host = map_os(py, py.detach(|| Host::detect_with_override(env_prefix)))?;
    Ok(host.as_str())
}

/// Resolve a platform-native application data directory honoring `<PREFIX>_DATA_DIR` first.
#[pyfunction]
fn resolve_platform_data_dir<'py>(
    py: Python<'py>,
    env_prefix: &str,
    app_name: &str,
) -> PyResult<Bound<'py, PyAny>> {
    map_os(
        py,
        py.detach(|| livery_os::resolve_platform_data_dir(env_prefix, app_name)),
    )
    .and_then(|resolved| to_py_path(py, &resolved))
}

/// Resolve an XDG data directory honoring `<PREFIX>_DATA_DIR` and `$XDG_DATA_HOME`.
#[pyfunction]
fn resolve_xdg_data_dir<'py>(
    py: Python<'py>,
    env_prefix: &str,
    app_name: &str,
) -> PyResult<Bound<'py, PyAny>> {
    map_os(
        py,
        py.detach(|| livery_os::resolve_xdg_data_dir(env_prefix, app_name)),
    )
    .and_then(|resolved| to_py_path(py, &resolved))
}

/// Resolve an XDG cache directory honoring `<PREFIX>_CACHE_DIR` and `$XDG_CACHE_HOME`.
#[pyfunction]
fn resolve_xdg_cache_dir<'py>(
    py: Python<'py>,
    env_prefix: &str,
    app_name: &str,
) -> PyResult<Bound<'py, PyAny>> {
    map_os(
        py,
        py.detach(|| livery_os::resolve_xdg_cache_dir(env_prefix, app_name)),
    )
    .and_then(|resolved| to_py_path(py, &resolved))
}

/// Resolve an XDG config directory honoring `<PREFIX>_CONFIG_DIR` and `$XDG_CONFIG_HOME`.
#[pyfunction]
fn resolve_xdg_config_dir<'py>(
    py: Python<'py>,
    env_prefix: &str,
    app_name: &str,
) -> PyResult<Bound<'py, PyAny>> {
    map_os(
        py,
        py.detach(|| livery_os::resolve_xdg_config_dir(env_prefix, app_name)),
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
    m.add("MAX_LOCK_TOKEN_LEN", livery_os::MAX_LOCK_TOKEN_LEN)?;
    m.add("REFS_MAX_CHUNK_BYTES", livery_os::REFS_MAX_CHUNK_BYTES)?;

    m.add_class::<PySharedFile>()?;
    m.add_class::<PyAtomicFile>()?;
    m.add_class::<PyAtomicDir>()?;
    m.add_class::<PyCloneCache>()?;
    m.add_class::<PyLockFile>()?;
    m.add_class::<PyHost>()?;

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
    m.add_function(wrap_pyfunction!(current_host, m)?)?;
    m.add_function(wrap_pyfunction!(resolve_platform_data_dir, m)?)?;
    m.add_function(wrap_pyfunction!(resolve_xdg_data_dir, m)?)?;
    m.add_function(wrap_pyfunction!(resolve_xdg_cache_dir, m)?)?;
    m.add_function(wrap_pyfunction!(resolve_xdg_config_dir, m)?)?;
    m.add_function(wrap_pyfunction!(set_background_qos, m)?)?;
    Ok(())
}
