//! Conversions between Python arguments and the types of the crate.

use std::collections::BTreeMap;
use std::path::Path;
use std::time::Duration;

use livery_strongroom::{
    Algorithm, ConflictChoice, DIGEST_SIZE, DiffKind, Digest, DirKind, DiskEntryKind,
    DurabilityMode, EntryKind, EvictScope, FillPolicy, HistoryMode, HttpMethod, MapKind, MergeMode,
    MutationMode, Profile, STORE_ID_SIZE, SubjectKind, UnescapeMode, Value,
};
use pyo3::exceptions::{PyRuntimeError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString};

use crate::digest::PyDigest;

static PATHLIB_PATH: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// `path` as a `pathlib.Path`.
pub(crate) fn to_py_path<'py>(py: Python<'py>, path: &Path) -> PyResult<Bound<'py, PyAny>> {
    let class = PATHLIB_PATH.get_or_try_init(py, || -> PyResult<Py<PyAny>> {
        Ok(py.import("pathlib")?.getattr("Path")?.unbind())
    })?;
    class.bind(py).call1((path,))
}

fn one_of<T: Copy>(
    value: &str,
    what: &str,
    choices: &[T],
    name: impl Fn(T) -> &'static str,
) -> PyResult<T> {
    if let Some(found) = choices.iter().copied().find(|item| name(*item) == value) {
        return Ok(found);
    }
    let expected: Vec<String> = choices.iter().map(|c| format!("'{}'", name(*c))).collect();
    Err(PyValueError::new_err(format!(
        "invalid {what} {value:?}: expected one of {}",
        expected.join(", ")
    )))
}

macro_rules! named_enum {
    ($($parse:ident, $ty:ident, $what:literal, [$($variant:ident),* $(,)?];)*) => {$(
        pub(crate) fn $parse(value: &str) -> PyResult<$ty> {
            one_of(value, $what, &[$($ty::$variant),*], |item| item.as_str())
        }
    )*};
}

named_enum! {
    parse_algorithm, Algorithm, "algorithm", [Sha256, Blake3];
    parse_profile, Profile, "profile", [Portable, Permissive];
    parse_mutation, MutationMode, "mutation mode", [WriteOnce, Monotone, Volatile];
    parse_merge, MergeMode, "merge mode", [Lww, Conflict, MapUnion];
    parse_history, HistoryMode, "history mode", [Full, Window, None];
    parse_durability, DurabilityMode, "durability", [Full, Os, None];
    parse_subject_kind, SubjectKind, "subject kind", [Person, Call, Receipt, Code];
    parse_map_kind, MapKind, "map kind", [Generic, Directory, Refs, BlobMap];
    parse_evict_scope, EvictScope, "evict scope", [LooseOnly, All];
    parse_fill_policy, FillPolicy, "fill policy", [Copy, Reference];
    parse_http_method, HttpMethod, "method", [Get, Head];
    parse_entry_kind, EntryKind, "entry kind", [
        Blob, Executable, Tree, Symlink, Version, LargeDir, Conflict, ChunkedBlob,
        ChunkedExecutable, BlockDev, CharDev, Fifo, Socket, Whiteout,
    ];
}

pub(crate) fn parse_optional<T>(
    value: Option<&str>,
    parse: impl Fn(&str) -> PyResult<T>,
) -> PyResult<Option<T>> {
    value.map(parse).transpose()
}

pub(crate) fn parse_unescape(value: &str) -> PyResult<UnescapeMode> {
    one_of(
        value,
        "unescape mode",
        &[
            UnescapeMode::Auto,
            UnescapeMode::Always,
            UnescapeMode::Never,
        ],
        |mode| match mode {
            UnescapeMode::Auto => "auto",
            UnescapeMode::Always => "always",
            UnescapeMode::Never => "never",
            _ => "unknown",
        },
    )
}

pub(crate) const fn disk_kind_str(kind: DiskEntryKind) -> &'static str {
    match kind {
        DiskEntryKind::File => "file",
        DiskEntryKind::Executable => "executable",
        DiskEntryKind::Symlink => "symlink",
        DiskEntryKind::Directory => "directory",
        DiskEntryKind::Other => "other",
        _ => "unknown",
    }
}

pub(crate) fn parse_disk_kind(value: &str) -> PyResult<DiskEntryKind> {
    one_of(
        value,
        "disk entry kind",
        &[
            DiskEntryKind::File,
            DiskEntryKind::Executable,
            DiskEntryKind::Symlink,
            DiskEntryKind::Directory,
            DiskEntryKind::Other,
        ],
        disk_kind_str,
    )
}

/// `"working"`, `"base"`, `"delete"`, or the index of a side.
pub(crate) fn parse_choice(value: &Bound<'_, PyAny>) -> PyResult<ConflictChoice> {
    if let Ok(text) = value.cast::<PyString>() {
        return one_of(
            text.to_str()?,
            "conflict choice",
            &[
                ConflictChoice::Working,
                ConflictChoice::Base,
                ConflictChoice::Delete,
            ],
            |choice| match choice {
                ConflictChoice::Base => "base",
                ConflictChoice::Delete => "delete",
                ConflictChoice::Working => "working",
                _ => "side",
            },
        );
    }
    if value.is_exact_instance_of::<PyInt>() {
        return Ok(ConflictChoice::Side(value.extract()?));
    }
    Err(PyTypeError::new_err(format!(
        "a conflict choice is a name or the index of a side, got {}",
        value.get_type().qualname()?
    )))
}

pub(crate) const fn dir_kind_str(kind: DirKind) -> &'static str {
    kind.as_str()
}

pub(crate) const fn diff_kind_str(kind: DiffKind) -> &'static str {
    kind.as_str()
}

/// A duration from a number of seconds.
pub(crate) fn seconds(value: f64, name: &str) -> PyResult<Duration> {
    Duration::try_from_secs_f64(value).map_err(|_| {
        PyValueError::new_err(format!(
            "{name} must be a finite non-negative number of seconds, got {value}"
        ))
    })
}

/// A store id from 16 bytes.
pub(crate) fn store_id(value: &[u8]) -> PyResult<[u8; STORE_ID_SIZE]> {
    value.try_into().map_err(|_| {
        PyValueError::new_err(format!(
            "a store id has {STORE_ID_SIZE} bytes, got {}",
            value.len()
        ))
    })
}

fn raw_digest_bytes(value: &[u8]) -> PyResult<[u8; DIGEST_SIZE]> {
    value.try_into().map_err(|_| {
        PyValueError::new_err(format!(
            "a digest has {DIGEST_SIZE} bytes, got {}",
            value.len()
        ))
    })
}

/// A digest argument: a `Digest`, or its 32 bytes as tree entries and versions have them.
#[derive(Copy, Clone)]
pub(crate) enum DigestArg {
    Full(Digest),
    Raw([u8; DIGEST_SIZE]),
}

impl DigestArg {
    /// The digest, where plain bytes are of `algorithm`.
    pub(crate) fn resolve(self, py: Python<'_>, algorithm: Algorithm) -> PyResult<Digest> {
        match self {
            Self::Full(digest) => Ok(digest),
            Self::Raw(bytes) => crate::error::map_store(py, Digest::from_array(algorithm, bytes)),
        }
    }

    pub(crate) const fn raw(self) -> [u8; DIGEST_SIZE] {
        match self {
            Self::Full(digest) => digest.into_bytes(),
            Self::Raw(bytes) => bytes,
        }
    }
}

impl<'a, 'py> FromPyObject<'a, 'py> for DigestArg {
    type Error = PyErr;

    fn extract(obj: Borrowed<'a, 'py, PyAny>) -> PyResult<Self> {
        if let Ok(digest) = obj.cast::<PyDigest>() {
            return Ok(Self::Full(digest.get().0));
        }
        if let Ok(bytes) = obj.cast::<PyBytes>() {
            return Ok(Self::Raw(raw_digest_bytes(bytes.as_bytes())?));
        }
        Err(PyTypeError::new_err(format!(
            "expected a Digest or its bytes, got {}",
            obj.get_type().qualname()?
        )))
    }
}

pub(crate) fn resolve_all(
    py: Python<'_>,
    digests: Vec<DigestArg>,
    algorithm: Algorithm,
) -> PyResult<Vec<Digest>> {
    digests
        .into_iter()
        .map(|digest| digest.resolve(py, algorithm))
        .collect()
}

pub(crate) fn resolve_map(
    py: Python<'_>,
    digests: BTreeMap<String, DigestArg>,
    algorithm: Algorithm,
) -> PyResult<BTreeMap<String, Digest>> {
    digests
        .into_iter()
        .map(|(name, digest)| Ok((name, digest.resolve(py, algorithm)?)))
        .collect()
}

/// A Python object as a CBOR value.
pub(crate) fn to_value(obj: &Bound<'_, PyAny>) -> PyResult<Value> {
    value_at(obj, 0)
}

fn value_at(obj: &Bound<'_, PyAny>, depth: usize) -> PyResult<Value> {
    if depth > livery_cbor::MAX_DEPTH {
        return Err(PyValueError::new_err(format!(
            "a value may nest {} levels deep at most",
            livery_cbor::MAX_DEPTH
        )));
    }
    if obj.is_none() {
        return Ok(Value::Null);
    }
    if let Ok(flag) = obj.cast::<PyBool>() {
        return Ok(Value::Bool(flag.is_true()));
    }
    if let Ok(number) = obj.cast::<PyInt>() {
        let number: i128 = number.extract()?;
        return Value::try_int(number).map_err(|err| PyValueError::new_err(err.to_string()));
    }
    if let Ok(number) = obj.cast::<PyFloat>() {
        return Ok(Value::Float(number.value()));
    }
    if let Ok(bytes) = obj.cast::<PyBytes>() {
        return Ok(Value::Bytes(bytes.as_bytes().to_vec()));
    }
    if let Ok(text) = obj.cast::<PyString>() {
        return Ok(Value::Text(text.to_str()?.to_owned()));
    }
    if let Ok(list) = obj.cast::<PyList>() {
        let items: PyResult<Vec<Value>> =
            list.iter().map(|item| value_at(&item, depth + 1)).collect();
        return Ok(Value::Array(items?));
    }
    if let Ok(dict) = obj.cast::<PyDict>() {
        let mut map = livery_cbor::Map::with_capacity(dict.len());
        for (key, item) in dict.iter() {
            let key: String = key.extract()?;
            map.insert(key, value_at(&item, depth + 1)?);
        }
        return Ok(Value::Map(map));
    }
    Err(PyTypeError::new_err(format!(
        "no CBOR form for {}",
        obj.get_type().qualname()?
    )))
}

/// A CBOR value as a Python object.
pub(crate) fn from_value<'py>(py: Python<'py>, value: &Value) -> PyResult<Bound<'py, PyAny>> {
    Ok(match value {
        Value::Null => py.None().into_bound(py),
        Value::Bool(flag) => PyBool::new(py, *flag).to_owned().into_any(),
        Value::Int(number) => number.into_pyobject(py)?.into_any(),
        Value::Float(number) => PyFloat::new(py, *number).into_any(),
        Value::Bytes(bytes) => PyBytes::new(py, bytes).into_any(),
        Value::Text(text) => PyString::new(py, text).into_any(),
        Value::Array(items) => {
            let list = PyList::empty(py);
            for item in items {
                list.append(from_value(py, item)?)?;
            }
            list.into_any()
        }
        Value::Map(map) => {
            let dict = PyDict::new(py);
            for (key, item) in map.iter() {
                dict.set_item(key, from_value(py, item)?)?;
            }
            dict.into_any()
        }
    })
}

/// A `dict` of CBOR values, such as the metadata of a ref.
pub(crate) fn to_value_map(dict: Option<&Bound<'_, PyDict>>) -> PyResult<BTreeMap<String, Value>> {
    let Some(dict) = dict else {
        return Ok(BTreeMap::new());
    };
    dict.iter()
        .map(|(key, value)| Ok((key.extract()?, to_value(&value)?)))
        .collect()
}

pub(crate) fn from_value_map<'py>(
    py: Python<'py>,
    map: &BTreeMap<String, Value>,
) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    for (key, value) in map {
        dict.set_item(key, from_value(py, value)?)?;
    }
    Ok(dict)
}

/// Headers, which keep the order they are given in.
pub(crate) fn to_headers(
    headers: Vec<(String, Bound<'_, PyAny>)>,
) -> PyResult<Vec<(String, Value)>> {
    headers
        .into_iter()
        .map(|(key, value)| Ok((key, to_value(&value)?)))
        .collect()
}

pub(crate) fn from_headers<'py>(
    py: Python<'py>,
    headers: &[(String, Value)],
) -> PyResult<Vec<(String, Bound<'py, PyAny>)>> {
    headers
        .iter()
        .map(|(key, value)| Ok((key.clone(), from_value(py, value)?)))
        .collect()
}

/// `Name(field=value, ...)` from the attributes `fields` of `object`.
pub(crate) fn repr_of<T>(object: &Bound<'_, T>, name: &str, fields: &[&str]) -> PyResult<String> {
    let object = object.as_any();
    let mut parts = Vec::with_capacity(fields.len());
    for field in fields {
        parts.push(format!("{field}={}", object.getattr(*field)?.repr()?));
    }
    Ok(format!("{name}({})", parts.join(", ")))
}

/// The error for a value that a newer `livery-strongroom` has and this package does not know.
pub(crate) fn unknown_variant(value: &impl std::fmt::Debug) -> PyErr {
    PyRuntimeError::new_err(format!(
        "livery-strongroom returned an unknown value: {value:?}"
    ))
}
