//! The filters that decide what a walk over a directory takes.

use std::path::Path;

use livery_strongroom::{DiskEntryKind, FilterDecision, GlobWalkFilter, WalkFilter};
use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::PyString;

use crate::convert::{disk_kind_str, parse_disk_kind, repr_of, to_py_path, unknown_variant};
use crate::error::py_err_to_store;

/// The decision of a `WalkFilter` to leave out a path and report it.
#[pyclass(
    name = "Quarantine",
    module = "livery.strongroom_rust",
    frozen,
    eq,
    hash,
    get_all
)]
#[derive(Clone, PartialEq, Eq, Hash)]
pub(crate) struct PyQuarantine {
    /// Why the path is left out.
    reason: String,
}

#[pymethods]
impl PyQuarantine {
    #[new]
    fn new(reason: String) -> Self {
        Self { reason }
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf, "Quarantine", &["reason"])
    }
}

/// A `WalkFilter` that decides by pattern and size.
#[pyclass(name = "GlobWalkFilter", module = "livery.strongroom_rust", frozen)]
pub(crate) struct PyGlobWalkFilter(GlobWalkFilter);

#[pymethods]
impl PyGlobWalkFilter {
    #[new]
    #[pyo3(signature = (ignore = Vec::new(), *, quarantine = Vec::new(), max_blob_bytes = None))]
    fn new(
        ignore: Vec<String>,
        quarantine: Vec<(String, String)>,
        max_blob_bytes: Option<(u64, String)>,
    ) -> Self {
        let mut filter = GlobWalkFilter::new(ignore);
        for (pattern, reason) in quarantine {
            filter = filter.with_quarantine_glob(pattern, reason);
        }
        if let Some((limit, reason)) = max_blob_bytes {
            filter = filter.with_max_blob_bytes(limit, reason);
        }
        Self(filter)
    }

    /// Do nothing.
    ///
    /// The patterns are the same in every directory.
    #[expect(clippy::unused_self)]
    fn enter_dir(&self, rel_dir: &str, dir_path: std::path::PathBuf) {
        let _ = (rel_dir, dir_path);
    }

    /// Do nothing.
    #[expect(clippy::unused_self)]
    fn leave_dir(&self) {}

    /// Decide on one path.
    fn classify<'py>(
        &self,
        py: Python<'py>,
        rel_path: &str,
        name: &str,
        kind: &str,
        size: u64,
    ) -> PyResult<Bound<'py, PyAny>> {
        match self
            .0
            .classify(rel_path, name, parse_disk_kind(kind)?, size)
        {
            FilterDecision::Include => Ok(PyString::intern(py, "include").into_any()),
            FilterDecision::Ignore => Ok(PyString::intern(py, "ignore").into_any()),
            FilterDecision::Quarantine { reason } => {
                Ok(Bound::new(py, PyQuarantine { reason })?.into_any())
            }
            other => Err(unknown_variant(&other)),
        }
    }
}

/// A filter argument, taken apart before the GIL is released.
pub(crate) enum FilterArg {
    Glob(GlobWalkFilter),
    Python(PythonFilter),
}

impl FilterArg {
    pub(crate) fn new(object: Option<&Bound<'_, PyAny>>) -> PyResult<Option<Self>> {
        let Some(object) = object else {
            return Ok(None);
        };
        if let Ok(glob) = object.cast::<PyGlobWalkFilter>() {
            return Ok(Some(Self::Glob(glob.get().0.clone())));
        }
        if !object.hasattr("classify")? {
            return Err(PyTypeError::new_err(format!(
                "{} is no WalkFilter: it has no classify method",
                object.get_type().qualname()?
            )));
        }
        Ok(Some(Self::Python(PythonFilter {
            has_enter: object.hasattr("enter_dir")?,
            has_leave: object.hasattr("leave_dir")?,
            object: object.clone().unbind(),
            raised: std::sync::Mutex::new(None),
        })))
    }

    pub(crate) fn as_dyn(&mut self) -> &mut dyn WalkFilter {
        match self {
            Self::Glob(filter) => filter,
            Self::Python(filter) => filter,
        }
    }

    /// The exception that the filter raised, if it raised one.
    pub(crate) fn into_raised(self) -> Option<PyErr> {
        match self {
            Self::Glob(_) => None,
            Self::Python(filter) => filter
                .raised
                .into_inner()
                .unwrap_or_else(std::sync::PoisonError::into_inner),
        }
    }
}

/// A filter written in Python.
///
/// Only `enter_dir` can stop a walk. An exception from another method is kept: the rest of the
/// walk ignores everything, the next directory stops it, and the caller raises the exception.
pub(crate) struct PythonFilter {
    object: Py<PyAny>,
    has_enter: bool,
    has_leave: bool,
    raised: std::sync::Mutex<Option<PyErr>>,
}

impl PythonFilter {
    fn slot(&self) -> std::sync::MutexGuard<'_, Option<PyErr>> {
        self.raised
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    fn has_raised(&self) -> bool {
        self.slot().is_some()
    }

    fn keep(&self, raised: PyErr) {
        self.slot().get_or_insert(raised);
    }
}

fn decision(answer: &Bound<'_, PyAny>) -> PyResult<FilterDecision> {
    if let Ok(quarantine) = answer.cast::<PyQuarantine>() {
        return Ok(FilterDecision::Quarantine {
            reason: quarantine.get().reason.clone(),
        });
    }
    match answer.extract::<&str>() {
        Ok("include") => Ok(FilterDecision::Include),
        Ok("ignore") => Ok(FilterDecision::Ignore),
        _ => Err(PyTypeError::new_err(format!(
            "classify must return 'include', 'ignore' or a Quarantine, got {}",
            answer.repr()?
        ))),
    }
}

impl WalkFilter for PythonFilter {
    fn enter_dir(&mut self, rel_dir: &str, dir_path: &Path) -> livery_strongroom::Result<()> {
        Python::attach(|py| {
            if let Some(raised) = self.slot().as_ref() {
                return Err(py_err_to_store(py, raised.clone_ref(py), "walk", rel_dir));
            }
            if !self.has_enter {
                return Ok(());
            }
            to_py_path(py, dir_path)
                .and_then(|path| {
                    self.object
                        .bind(py)
                        .call_method1("enter_dir", (rel_dir, path))
                })
                .map(drop)
                .map_err(|raised| {
                    let err = py_err_to_store(py, raised.clone_ref(py), "walk", rel_dir);
                    self.keep(raised);
                    err
                })
        })
    }

    fn leave_dir(&mut self) {
        if !self.has_leave || self.has_raised() {
            return;
        }
        Python::attach(|py| {
            if let Err(raised) = self.object.bind(py).call_method0("leave_dir") {
                self.keep(raised);
            }
        });
    }

    fn classify(
        &self,
        rel_path: &str,
        name: &str,
        kind: DiskEntryKind,
        size: u64,
    ) -> FilterDecision {
        if self.has_raised() {
            return FilterDecision::Ignore;
        }
        Python::attach(|py| {
            let args = (rel_path, name, disk_kind_str(kind), size);
            self.object
                .bind(py)
                .call_method1("classify", args)
                .and_then(|answer| decision(&answer))
                .unwrap_or_else(|raised| {
                    self.keep(raised);
                    FilterDecision::Ignore
                })
        })
    }
}
