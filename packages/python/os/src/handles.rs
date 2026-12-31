use std::collections::hash_map::DefaultHasher;
use std::fs::File;
use std::hash::{Hash, Hasher};
use std::io::Write;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, PoisonError};

use livery_os::{AtomicDir, AtomicFile, Host, LockFile, LockOptions, UtcTimestamp};
use pyo3::basic::CompareOp;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes};

use crate::buffer::{copy_into_writable_buffer, extract_bytes, inspect_writable_buffer_len};
use crate::error::{
    map_os, parse_durability, parse_duration_secs, parse_linux_libc, parse_non_negative_u64,
    parse_non_negative_usize, to_py_path,
};

fn closed_err(message: &'static str) -> PyErr {
    PyValueError::new_err(message)
}

/// Shared read-only file handle supporting lock-free random-offset reads.
#[pyclass(name = "SharedFile", module = "livery.os", frozen)]
pub(crate) struct PySharedFile {
    path: PathBuf,
    file: Mutex<Option<Arc<File>>>,
}

impl PySharedFile {
    pub(crate) fn open_path(py: Python<'_>, path: PathBuf) -> PyResult<Self> {
        let opened = map_os(py, py.detach(|| livery_os::open_readonly_shared(&path)))?;
        Ok(Self {
            path,
            file: Mutex::new(Some(Arc::new(opened))),
        })
    }

    fn clone_handle(&self) -> PyResult<Arc<File>> {
        let guard = self.file.lock().unwrap_or_else(PoisonError::into_inner);
        match guard.as_ref() {
            Some(arc) => Ok(Arc::clone(arc)),
            None => Err(closed_err("I/O operation on closed SharedFile")),
        }
    }
}

#[pymethods]
impl PySharedFile {
    #[new]
    fn new(py: Python<'_>, path: PathBuf) -> PyResult<Self> {
        Self::open_path(py, path)
    }

    #[getter]
    fn path<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py_path(py, &self.path)
    }

    #[getter]
    fn closed(&self) -> bool {
        self.file
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .is_none()
    }

    fn read_at<'py>(
        &self,
        py: Python<'py>,
        offset: i128,
        size: isize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let off = parse_non_negative_u64(offset, "offset")?;
        let len = parse_non_negative_usize(size, "size")?;
        let handle = self.clone_handle()?;
        map_os(
            py,
            py.detach(|| -> livery_os::Result<(Vec<u8>, usize)> {
                let mut tmp = vec![0_u8; len];
                let n = livery_os::read_at(&handle, off, &mut tmp)?;
                Ok((tmp, n))
            }),
        )
        .map(|(buf, n)| PyBytes::new(py, &buf[..n]))
    }

    fn read_exact_at<'py>(
        &self,
        py: Python<'py>,
        offset: i128,
        size: isize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let off = parse_non_negative_u64(offset, "offset")?;
        let len = parse_non_negative_usize(size, "size")?;
        let handle = self.clone_handle()?;
        let buf = map_os(
            py,
            py.detach(|| -> livery_os::Result<Vec<u8>> {
                let mut tmp = vec![0_u8; len];
                livery_os::read_exact_at(&handle, off, &mut tmp)?;
                Ok(tmp)
            }),
        )?;
        Ok(PyBytes::new(py, &buf))
    }

    fn read_into_at(
        &self,
        py: Python<'_>,
        offset: i128,
        buffer: &Bound<'_, PyAny>,
    ) -> PyResult<usize> {
        let off = parse_non_negative_u64(offset, "offset")?;
        let len = inspect_writable_buffer_len(py, buffer)?;
        let handle = self.clone_handle()?;
        map_os(
            py,
            py.detach(|| -> livery_os::Result<(Vec<u8>, usize)> {
                let mut scratch = vec![0_u8; len];
                let n = livery_os::read_at(&handle, off, &mut scratch)?;
                Ok((scratch, n))
            }),
        )
        .and_then(|(tmp, n)| copy_into_writable_buffer(py, buffer, &tmp[..n]))
    }

    fn read_exact_into_at(
        &self,
        py: Python<'_>,
        offset: i128,
        buffer: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        let off = parse_non_negative_u64(offset, "offset")?;
        let len = inspect_writable_buffer_len(py, buffer)?;
        let handle = self.clone_handle()?;
        let tmp = map_os(
            py,
            py.detach(|| -> livery_os::Result<Vec<u8>> {
                let mut scratch = vec![0_u8; len];
                livery_os::read_exact_at(&handle, off, &mut scratch)?;
                Ok(scratch)
            }),
        )?;
        let _ = copy_into_writable_buffer(py, buffer, &tmp)?;
        Ok(())
    }

    fn close(&self, py: Python<'_>) {
        let taken = self
            .file
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        if let Some(arc) = taken {
            py.detach(|| drop(arc));
        }
    }

    fn __enter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    #[pyo3(signature = (exc_type = None, exc_val = None, exc_tb = None))]
    fn __exit__(
        &self,
        py: Python<'_>,
        exc_type: Option<&Bound<'_, PyAny>>,
        exc_val: Option<&Bound<'_, PyAny>>,
        exc_tb: Option<&Bound<'_, PyAny>>,
    ) -> bool {
        let _ = (exc_type, exc_val, exc_tb);
        self.close(py);
        false
    }

    fn __repr__(&self) -> String {
        let state = if self.closed() { "closed" } else { "open" };
        format!("SharedFile({:?}, {state})", self.path)
    }
}

/// Same-filesystem staged `.part` file publishing atomically on commit.
#[pyclass(name = "AtomicFile", module = "livery.os", frozen)]
pub(crate) struct PyAtomicFile {
    target: PathBuf,
    staging: PathBuf,
    inner: Mutex<Option<AtomicFile>>,
}

impl PyAtomicFile {
    fn take_open(&self) -> PyResult<AtomicFile> {
        self.inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take()
            .ok_or_else(|| closed_err("I/O operation on closed AtomicFile"))
    }
}

#[pymethods]
impl PyAtomicFile {
    #[new]
    #[pyo3(signature = (target, *, durability = "os"))]
    fn new(py: Python<'_>, target: PathBuf, durability: &str) -> PyResult<Self> {
        let dur = parse_durability(durability)?;
        let staged = map_os(py, py.detach(|| AtomicFile::new(&target, dur)))?;
        let staging = staged.staging_path().to_path_buf();
        let resolved_target = staged.target_path().to_path_buf();
        Ok(Self {
            target: resolved_target,
            staging,
            inner: Mutex::new(Some(staged)),
        })
    }

    #[getter]
    fn staging_path<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py_path(py, &self.staging)
    }

    #[getter]
    fn target_path<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py_path(py, &self.target)
    }

    #[getter]
    fn closed(&self) -> bool {
        self.inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .is_none()
    }

    fn write(&self, py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<usize> {
        let bytes = extract_bytes(py, data)?;
        let mut af = self.take_open()?;
        let (returned_af, write_res) = py.detach(|| {
            let slice = bytes.as_slice();
            let res = af.write_all(slice).map(|()| slice.len());
            (af, res)
        });
        *self.inner.lock().unwrap_or_else(PoisonError::into_inner) = Some(returned_af);
        write_res.map_err(PyErr::from)
    }

    fn flush(&self, py: Python<'_>) -> PyResult<()> {
        let mut af = self.take_open()?;
        let (returned_af, flush_res) = py.detach(|| {
            let res = af.flush();
            (af, res)
        });
        *self.inner.lock().unwrap_or_else(PoisonError::into_inner) = Some(returned_af);
        flush_res.map_err(PyErr::from)
    }

    fn commit(&self, py: Python<'_>) -> PyResult<()> {
        let taken = self.take_open()?;
        map_os(py, py.detach(|| taken.commit()))
    }

    fn commit_if_absent(&self, py: Python<'_>) -> PyResult<bool> {
        let taken = self.take_open()?;
        map_os(py, py.detach(|| taken.commit_if_absent()))
    }

    fn abort(&self, py: Python<'_>) {
        let taken = self
            .inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        if let Some(af) = taken {
            py.detach(|| drop(af));
        }
    }

    fn __enter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    #[pyo3(signature = (exc_type = None, exc_val = None, exc_tb = None))]
    fn __exit__(
        &self,
        py: Python<'_>,
        exc_type: Option<&Bound<'_, PyAny>>,
        exc_val: Option<&Bound<'_, PyAny>>,
        exc_tb: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<bool> {
        let _ = (exc_val, exc_tb);
        if exc_type.is_some() {
            self.abort(py);
            return Ok(false);
        }
        let taken = self
            .inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        if let Some(af) = taken {
            map_os(py, py.detach(|| af.commit()))?;
        }
        Ok(false)
    }

    fn __repr__(&self) -> String {
        let state = if self.closed() { "closed" } else { "staging" };
        format!("AtomicFile({:?}, {state})", self.target)
    }
}

/// Same-filesystem staged `.part` directory publishing atomically on commit.
#[pyclass(name = "AtomicDir", module = "livery.os", frozen)]
pub(crate) struct PyAtomicDir {
    target: PathBuf,
    staging: PathBuf,
    replace: bool,
    inner: Mutex<Option<AtomicDir>>,
}

impl PyAtomicDir {
    fn take_open(&self) -> PyResult<AtomicDir> {
        self.inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take()
            .ok_or_else(|| closed_err("AtomicDir is already closed"))
    }
}

#[pymethods]
impl PyAtomicDir {
    #[new]
    #[pyo3(signature = (target, *, replace = true, durability = "os"))]
    fn new(py: Python<'_>, target: PathBuf, replace: bool, durability: &str) -> PyResult<Self> {
        let dur = parse_durability(durability)?;
        let staged = map_os(py, py.detach(|| AtomicDir::new(&target, dur)))?;
        let staging = staged.staging_path().to_path_buf();
        let resolved_target = staged.target_path().to_path_buf();
        Ok(Self {
            target: resolved_target,
            staging,
            replace,
            inner: Mutex::new(Some(staged)),
        })
    }

    #[getter]
    fn staging_path<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py_path(py, &self.staging)
    }

    #[getter]
    fn target_path<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py_path(py, &self.target)
    }

    #[getter]
    fn closed(&self) -> bool {
        self.inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .is_none()
    }

    fn commit(&self, py: Python<'_>) -> PyResult<()> {
        let taken = self.take_open()?;
        let replace = self.replace;
        map_os(
            py,
            py.detach(|| {
                if replace {
                    taken.commit_replace()
                } else {
                    taken.commit_new()
                }
            }),
        )
    }

    fn commit_new(&self, py: Python<'_>) -> PyResult<()> {
        let taken = self.take_open()?;
        map_os(py, py.detach(|| taken.commit_new()))
    }

    fn commit_replace(&self, py: Python<'_>) -> PyResult<()> {
        let taken = self.take_open()?;
        map_os(py, py.detach(|| taken.commit_replace()))
    }

    fn abort(&self, py: Python<'_>) {
        let taken = self
            .inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        if let Some(ad) = taken {
            py.detach(|| drop(ad));
        }
    }

    fn __enter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    #[pyo3(signature = (exc_type = None, exc_val = None, exc_tb = None))]
    fn __exit__(
        &self,
        py: Python<'_>,
        exc_type: Option<&Bound<'_, PyAny>>,
        exc_val: Option<&Bound<'_, PyAny>>,
        exc_tb: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<bool> {
        let _ = (exc_val, exc_tb);
        if exc_type.is_some() {
            self.abort(py);
            return Ok(false);
        }
        let taken = self
            .inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        match taken {
            Some(ad) => {
                let replace = self.replace;
                map_os(
                    py,
                    py.detach(|| {
                        if replace {
                            ad.commit_replace()
                        } else {
                            ad.commit_new()
                        }
                    }),
                )
                .map(|()| false)
            }
            None => Ok(false),
        }
    }

    fn __repr__(&self) -> String {
        let state = if self.closed() { "closed" } else { "staging" };
        format!("AtomicDir({:?}, {state})", self.target)
    }
}

/// Kernel-backed cross-process lockfile (`std::fs::File::try_lock`).
#[pyclass(name = "LockFile", module = "livery.os", frozen)]
pub(crate) struct PyLockFile {
    path: PathBuf,
    token: Box<[u8]>,
    inner: Mutex<Option<LockFile>>,
}

impl PyLockFile {
    fn acquire_impl(
        py: Python<'_>,
        path: PathBuf,
        token: Option<&Bound<'_, PyAny>>,
        timeout: f64,
        initial_backoff: f64,
        max_backoff: f64,
    ) -> PyResult<Self> {
        let opts = LockOptions {
            timeout: parse_duration_secs(timeout, "timeout")?,
            initial_backoff: parse_duration_secs(initial_backoff, "initial_backoff")?,
            max_backoff: parse_duration_secs(max_backoff, "max_backoff")?,
        };
        let explicit_tok = match token {
            Some(obj) => Some(extract_bytes(py, obj)?),
            None => None,
        };

        let guard = map_os(
            py,
            py.detach(|| match &explicit_tok {
                Some(tok) => LockFile::acquire_with_token(&path, tok.as_slice(), &opts),
                None => LockFile::acquire(&path, &opts),
            }),
        )?;

        let resolved_path = guard.path().to_path_buf();
        let saved_token = guard.token().to_vec().into_boxed_slice();
        Ok(Self {
            path: resolved_path,
            token: saved_token,
            inner: Mutex::new(Some(guard)),
        })
    }
}

#[pymethods]
impl PyLockFile {
    #[new]
    #[pyo3(signature = (path, *, token = None, timeout = 5.0, initial_backoff = 0.002, max_backoff = 0.05))]
    fn new(
        py: Python<'_>,
        path: PathBuf,
        token: Option<&Bound<'_, PyAny>>,
        timeout: f64,
        initial_backoff: f64,
        max_backoff: f64,
    ) -> PyResult<Self> {
        Self::acquire_impl(py, path, token, timeout, initial_backoff, max_backoff)
    }

    #[staticmethod]
    #[pyo3(signature = (path, *, token = None, timeout = 5.0, initial_backoff = 0.002, max_backoff = 0.05))]
    fn acquire(
        py: Python<'_>,
        path: PathBuf,
        token: Option<&Bound<'_, PyAny>>,
        timeout: f64,
        initial_backoff: f64,
        max_backoff: f64,
    ) -> PyResult<Self> {
        Self::acquire_impl(py, path, token, timeout, initial_backoff, max_backoff)
    }

    #[getter]
    fn path<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_py_path(py, &self.path)
    }

    #[getter]
    fn token<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.token)
    }

    #[getter]
    fn released(&self) -> bool {
        self.inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .is_none()
    }

    fn release(&self, py: Python<'_>) -> PyResult<bool> {
        let taken = self
            .inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        match taken {
            Some(guard) => map_os(py, py.detach(|| guard.release())),
            None => Ok(false),
        }
    }

    fn __enter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    #[pyo3(signature = (exc_type = None, exc_val = None, exc_tb = None))]
    fn __exit__(
        &self,
        py: Python<'_>,
        exc_type: Option<&Bound<'_, PyAny>>,
        exc_val: Option<&Bound<'_, PyAny>>,
        exc_tb: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<bool> {
        let _ = (exc_type, exc_val, exc_tb);
        let _ = self.release(py)?;
        Ok(false)
    }

    fn __repr__(&self) -> String {
        let state = if self.released() { "released" } else { "held" };
        format!("LockFile({:?}, {state})", self.path)
    }
}

/// Canonical Livery 8-host target classification.
#[pyclass(name = "Host", module = "livery.os", frozen)]
pub(crate) struct PyHost {
    pub(crate) inner: Host,
}

#[pymethods]
impl PyHost {
    #[new]
    fn new(py: Python<'_>, key: &str) -> PyResult<Self> {
        let inner = map_os(py, Host::parse(key))?;
        Ok(Self { inner })
    }

    #[staticmethod]
    fn parse(py: Python<'_>, key: &str) -> PyResult<Self> {
        let inner = map_os(py, Host::parse(key))?;
        Ok(Self { inner })
    }

    #[staticmethod]
    #[pyo3(signature = (*, env_prefix = None))]
    fn detect(py: Python<'_>, env_prefix: Option<&str>) -> PyResult<Self> {
        let inner = map_os(py, py.detach(|| Host::detect_with_override(env_prefix)))?;
        Ok(Self { inner })
    }

    #[staticmethod]
    #[pyo3(signature = (platform, arch, *, linux_libc = None))]
    fn from_parts(
        py: Python<'_>,
        platform: &str,
        arch: &str,
        linux_libc: Option<&str>,
    ) -> PyResult<Self> {
        let libc = parse_linux_libc(linux_libc)?;
        let inner = map_os(py, Host::from_parts(platform, arch, libc))?;
        Ok(Self { inner })
    }

    #[getter]
    fn platform(&self) -> &'static str {
        self.inner.platform().as_str()
    }

    #[getter]
    fn arch(&self) -> &'static str {
        self.inner.arch().as_str()
    }

    #[getter]
    fn linux_libc(&self) -> Option<&'static str> {
        match self.inner.linux_libc() {
            Some(l) => Some(l.as_str()),
            None => None,
        }
    }

    #[getter]
    fn is_musl(&self) -> bool {
        self.inner.is_musl()
    }

    fn __str__(&self) -> &'static str {
        self.inner.as_str()
    }

    fn __repr__(&self) -> String {
        format!("Host('{}')", self.inner.as_str())
    }

    fn __hash__(&self) -> u64 {
        let mut hasher = DefaultHasher::new();
        self.inner.as_str().hash(&mut hasher);
        hasher.finish()
    }

    fn __richcmp__(&self, py: Python<'_>, other: &Bound<'_, PyAny>, op: CompareOp) -> Py<PyAny> {
        let Ok(other_host) = other.cast_exact::<PyHost>() else {
            return py.NotImplemented();
        };
        let eq = self.inner == other_host.borrow().inner;
        match op {
            CompareOp::Eq => PyBool::new(py, eq).to_owned().into_any().unbind(),
            CompareOp::Ne => PyBool::new(py, !eq).to_owned().into_any().unbind(),
            _ => py.NotImplemented(),
        }
    }
}

/// Canonical 20-byte ASCII RFC 3339 UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ`).
#[pyclass(name = "UtcTimestamp", module = "livery.os", frozen, eq, ord, hash)]
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub(crate) struct PyUtcTimestamp {
    pub(crate) inner: UtcTimestamp,
}

#[pymethods]
impl PyUtcTimestamp {
    #[classattr]
    const LEN: usize = UtcTimestamp::LEN;

    #[classattr]
    const MIN_UNIX_SECS: i64 = UtcTimestamp::MIN_UNIX_SECS;

    #[classattr]
    const MAX_UNIX_SECS: i64 = UtcTimestamp::MAX_UNIX_SECS;

    #[new]
    fn new(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Self> {
        Self::parse(py, value)
    }

    #[staticmethod]
    fn parse(py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Self> {
        if let Ok(s) = value.extract::<&str>() {
            let inner = map_os(py, UtcTimestamp::parse(s))?;
            return Ok(Self { inner });
        }
        let bytes = extract_bytes(py, value)
            .map_err(|_| PyTypeError::new_err("expected str or bytes-like buffer"))?;
        let inner = map_os(py, UtcTimestamp::from_bytes(bytes.as_slice()))?;
        Ok(Self { inner })
    }

    #[staticmethod]
    fn from_bytes(py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<Self> {
        let bytes = extract_bytes(py, data)?;
        let inner = map_os(py, UtcTimestamp::from_bytes(bytes.as_slice()))?;
        Ok(Self { inner })
    }

    #[staticmethod]
    fn now(py: Python<'_>) -> PyResult<Self> {
        let inner = map_os(py, UtcTimestamp::now())?;
        Ok(Self { inner })
    }

    #[staticmethod]
    fn from_unix_secs(py: Python<'_>, secs: i64) -> PyResult<Self> {
        let inner = map_os(py, UtcTimestamp::from_unix_secs(secs))?;
        Ok(Self { inner })
    }

    #[getter]
    fn year(&self) -> u16 {
        self.inner.year()
    }

    #[getter]
    fn month(&self) -> u8 {
        self.inner.month()
    }

    #[getter]
    fn day(&self) -> u8 {
        self.inner.day()
    }

    #[getter]
    fn hour(&self) -> u8 {
        self.inner.hour()
    }

    #[getter]
    fn minute(&self) -> u8 {
        self.inner.minute()
    }

    #[getter]
    fn second(&self) -> u8 {
        self.inner.second()
    }

    #[getter]
    fn unix_secs(&self) -> i64 {
        self.inner.to_unix_secs()
    }

    fn add_secs(&self, py: Python<'_>, delta_secs: i64) -> PyResult<Self> {
        let inner = map_os(py, self.inner.checked_add_secs(delta_secs))?;
        Ok(Self { inner })
    }

    fn __str__(&self) -> &str {
        self.inner.as_str()
    }

    fn __repr__(&self) -> String {
        format!("UtcTimestamp('{}')", self.inner.as_str())
    }

    fn __bytes__<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.inner.as_bytes())
    }

    fn __int__(&self) -> i64 {
        self.inner.to_unix_secs()
    }

    fn __reduce__<'py>(&self, py: Python<'py>) -> PyResult<(Bound<'py, PyAny>, (String,))> {
        let cls = py.import("livery.os")?.getattr("UtcTimestamp")?;
        Ok((cls, (self.inner.as_str().to_owned(),)))
    }
}
