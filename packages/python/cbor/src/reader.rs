use std::cmp::Ordering;
use std::sync::{Arc, Mutex};

use livery_cbor::{CodecError, MAX_DEPTH, Reader, canonical_key_cmp_bytes};
use pyo3::exceptions::PyStopIteration;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::buffer::{BackingBytes, extract_backing_bytes};
use crate::codec::{cbor_int_to_py, decode_slice};
use crate::error::{codec_err_to_py, shift_codec_err_to_py};
use crate::raw::{PyRaw, kind_name};

struct ReadFrame {
    id: u64,
    is_map: bool,
    len: u64,
    remaining: u64,
    prev_key_range: Option<(usize, usize)>,
    awaiting_value: bool,
}

struct ReaderState {
    backing: BackingBytes,
    pos: usize,
    frames: Vec<ReadFrame>,
    next_frame_id: u64,
    top_consumed: bool,
    poisoned_incomplete: bool,
}

impl ReaderState {
    fn alloc_frame_id(&mut self) -> u64 {
        self.next_frame_id += 1;
        self.next_frame_id
    }

    fn ensure_scope(
        &self,
        py: Python<'_>,
        expected_depth: usize,
        expected_id: u64,
    ) -> PyResult<()> {
        if self.poisoned_incomplete
            || self.frames.len() != expected_depth
            || (expected_depth > 0 && self.frames[expected_depth - 1].id != expected_id)
        {
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: expected_depth as u64,
                    actual: self.frames.len() as u64,
                },
            ));
        }
        Ok(())
    }

    fn ensure_value_ready(
        &mut self,
        py: Python<'_>,
        expected_depth: usize,
        expected_id: u64,
    ) -> PyResult<()> {
        self.ensure_scope(py, expected_depth, expected_id)?;
        if expected_depth == 0 {
            if self.top_consumed {
                return Err(codec_err_to_py(
                    py,
                    &CodecError::ContainerLengthMismatch {
                        expected: 1,
                        actual: 0,
                    },
                ));
            }
            return Ok(());
        }
        let frame = &self.frames[expected_depth - 1];
        if frame.is_map {
            if !frame.awaiting_value {
                return Err(codec_err_to_py(
                    py,
                    &CodecError::ContainerLengthMismatch {
                        expected: 1,
                        actual: 0,
                    },
                ));
            }
        } else if frame.remaining == 0 {
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: frame.len,
                    actual: frame.len.saturating_add(1),
                },
            ));
        }
        Ok(())
    }

    fn mark_value_consumed(&mut self) {
        if let Some(frame) = self.frames.last_mut() {
            frame.remaining -= 1;
            if frame.is_map {
                frame.awaiting_value = false;
            }
        } else {
            self.top_consumed = true;
        }
    }

    fn peek_kind(
        &mut self,
        py: Python<'_>,
        expected_depth: usize,
        expected_id: u64,
    ) -> PyResult<&'static str> {
        self.ensure_value_ready(py, expected_depth, expected_id)?;
        let pos = self.pos;
        let sub = Reader::new(&self.backing.as_slice()[pos..]);
        let kind = sub
            .peek_kind()
            .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
        Ok(kind_name(kind))
    }

    fn with_reader<T, F>(
        &mut self,
        py: Python<'_>,
        expected_depth: usize,
        expected_id: u64,
        op: F,
    ) -> PyResult<T>
    where
        F: FnOnce(&mut Reader<'_>, usize) -> PyResult<(T, usize)>,
    {
        self.ensure_value_ready(py, expected_depth, expected_id)?;
        let pos = self.pos;
        let (val, consumed) = op(&mut Reader::new(&self.backing.as_slice()[pos..]), pos)?;
        self.pos = pos + consumed;
        self.mark_value_consumed();
        Ok(val)
    }

    fn read_null(&mut self, py: Python<'_>, depth: usize, id: u64) -> PyResult<()> {
        self.with_reader(py, depth, id, |r, pos| {
            r.read_null()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            Ok(((), r.offset()))
        })
    }

    fn read_bool(&mut self, py: Python<'_>, depth: usize, id: u64) -> PyResult<bool> {
        self.with_reader(py, depth, id, |r, pos| {
            let v = r
                .read_bool()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            Ok((v, r.offset()))
        })
    }

    fn read_int(&mut self, py: Python<'_>, depth: usize, id: u64) -> PyResult<Py<PyAny>> {
        self.with_reader(py, depth, id, |r, pos| {
            let ci = r
                .read_cbor_int()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            Ok((cbor_int_to_py(py, ci)?, r.offset()))
        })
    }

    fn read_float(&mut self, py: Python<'_>, depth: usize, id: u64) -> PyResult<f64> {
        self.with_reader(py, depth, id, |r, pos| {
            let v = r
                .read_f64()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            Ok((v, r.offset()))
        })
    }

    fn read_bytes<'py>(
        &mut self,
        py: Python<'py>,
        depth: usize,
        id: u64,
    ) -> PyResult<Bound<'py, PyBytes>> {
        self.with_reader(py, depth, id, |r, pos| {
            let slice = r
                .read_bytes()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            Ok((PyBytes::new(py, slice), r.offset()))
        })
    }

    fn read_bytes_exact<'py>(
        &mut self,
        py: Python<'py>,
        depth: usize,
        id: u64,
        length: usize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        self.with_reader(py, depth, id, |r, pos| {
            let slice = r
                .read_bytes()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            if slice.len() != length {
                return Err(codec_err_to_py(
                    py,
                    &CodecError::UnexpectedByteLength {
                        expected: length,
                        actual: slice.len(),
                        offset: pos,
                    },
                ));
            }
            Ok((PyBytes::new(py, slice), r.offset()))
        })
    }

    fn read_str(&mut self, py: Python<'_>, depth: usize, id: u64) -> PyResult<String> {
        self.with_reader(py, depth, id, |r, pos| {
            let s = r
                .read_str()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            Ok((s.to_owned(), r.offset()))
        })
    }

    fn read_value(&mut self, py: Python<'_>, depth: usize, id: u64) -> PyResult<Py<PyAny>> {
        self.with_reader(py, depth, id, |r, pos| {
            let raw = r
                .read_raw_item()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            let consumed = r.offset();
            let val = decode_slice(py, raw, depth, pos)?;
            Ok((val, consumed))
        })
    }

    fn read_raw(&mut self, py: Python<'_>, depth: usize, id: u64) -> PyResult<PyRaw> {
        self.with_reader(py, depth, id, |r, pos| {
            let raw = r
                .read_raw_item()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            let consumed = r.offset();
            let wrapped = PyRaw::from_validated_vec(py, raw.to_vec())?;
            Ok((wrapped, consumed))
        })
    }

    fn skip_item(&mut self, py: Python<'_>, depth: usize, id: u64) -> PyResult<()> {
        self.with_reader(py, depth, id, |r, pos| {
            r.skip_item()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            Ok(((), r.offset()))
        })
    }

    fn enter_array(
        &mut self,
        py: Python<'_>,
        depth: usize,
        id: u64,
        arc: &Arc<Mutex<ReaderState>>,
    ) -> PyResult<PyArrayReader> {
        if depth >= MAX_DEPTH {
            return Err(codec_err_to_py(
                py,
                &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
            ));
        }
        let len = self.with_reader(py, depth, id, |r, pos| {
            let arr = r
                .read_array()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            let count = arr.len();
            drop(arr);
            Ok((count, r.offset()))
        })?;
        let frame_id = self.alloc_frame_id();
        self.frames.push(ReadFrame {
            id: frame_id,
            is_map: false,
            len,
            remaining: len,
            prev_key_range: None,
            awaiting_value: false,
        });
        Ok(PyArrayReader {
            state: Arc::clone(arc),
            depth: depth + 1,
            frame_id,
            len,
        })
    }

    fn enter_map(
        &mut self,
        py: Python<'_>,
        depth: usize,
        id: u64,
        arc: &Arc<Mutex<ReaderState>>,
    ) -> PyResult<PyMapReader> {
        if depth >= MAX_DEPTH {
            return Err(codec_err_to_py(
                py,
                &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
            ));
        }
        let len = self.with_reader(py, depth, id, |r, pos| {
            let map = r
                .read_map()
                .map_err(|err| shift_codec_err_to_py(py, &err, pos))?;
            let count = map.len();
            drop(map);
            Ok((count, r.offset()))
        })?;
        let frame_id = self.alloc_frame_id();
        self.frames.push(ReadFrame {
            id: frame_id,
            is_map: true,
            len,
            remaining: len,
            prev_key_range: None,
            awaiting_value: false,
        });
        Ok(PyMapReader {
            state: Arc::clone(arc),
            depth: depth + 1,
            frame_id,
            len,
        })
    }

    fn next_map_key(&mut self, py: Python<'_>, depth: usize, id: u64) -> PyResult<Option<String>> {
        self.ensure_scope(py, depth, id)?;
        let frame = &self.frames[depth - 1];
        if frame.awaiting_value {
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: 1,
                    actual: 0,
                },
            ));
        }
        if frame.remaining == 0 {
            return Ok(None);
        }
        let prev_range = frame.prev_key_range;
        let pos = self.pos;
        let backing = self.backing.as_slice();
        let mut r = Reader::new(&backing[pos..]);
        let key_str = r.read_str().map_err(|err| match err {
            CodecError::UnexpectedKind { offset, .. } => codec_err_to_py(
                py,
                &CodecError::MapKeyNotText {
                    offset: pos.saturating_add(offset),
                },
            ),
            other => shift_codec_err_to_py(py, &other, pos),
        })?;
        let key_bytes = key_str.as_bytes();
        let key_len = key_bytes.len();
        let consumed = r.offset();
        let payload_end = pos + consumed;
        let payload_start = payload_end - key_len;
        if let Some((ps, pe)) = prev_range {
            match canonical_key_cmp_bytes(&backing[ps..pe], key_bytes) {
                Ordering::Less => {}
                Ordering::Equal => {
                    return Err(codec_err_to_py(
                        py,
                        &CodecError::DuplicateMapKey { offset: pos },
                    ));
                }
                Ordering::Greater => {
                    return Err(codec_err_to_py(
                        py,
                        &CodecError::MapKeysNotSorted { offset: pos },
                    ));
                }
            }
        }
        let owned = key_str.to_owned();
        self.pos = payload_end;
        let frame = &mut self.frames[depth - 1];
        frame.prev_key_range = Some((payload_start, payload_end));
        frame.awaiting_value = true;
        Ok(Some(owned))
    }

    fn finish_container(&mut self, py: Python<'_>, depth: usize, id: u64) -> PyResult<()> {
        self.ensure_scope(py, depth, id)?;
        let frame = self.frames.pop().unwrap();
        if frame.is_map && frame.awaiting_value {
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: 1,
                    actual: 0,
                },
            ));
        }
        if frame.remaining != 0 {
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: frame.len,
                    actual: frame.len - frame.remaining,
                },
            ));
        }
        Ok(())
    }

    fn abort_container(&mut self, depth: usize, id: u64) {
        if self.frames.len() >= depth && self.frames[depth - 1].id == id {
            self.frames.truncate(depth - 1);
            self.poisoned_incomplete = true;
        }
    }

    fn finish_root(&mut self, py: Python<'_>) -> PyResult<()> {
        self.ensure_scope(py, 0, 0)?;
        if !self.top_consumed {
            if self.pos == 0 && self.backing.as_slice().is_empty() {
                return Err(codec_err_to_py(
                    py,
                    &CodecError::Truncated {
                        wanted: 1,
                        left: 0,
                        offset: 0,
                    },
                ));
            }
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: 1,
                    actual: 0,
                },
            ));
        }
        if self.pos != self.backing.as_slice().len() {
            return Err(codec_err_to_py(
                py,
                &CodecError::TrailingBytes { offset: self.pos },
            ));
        }
        Ok(())
    }
}

/// Streaming pull cursor over deterministically encoded CBOR bytes.
#[pyclass(name = "Reader", module = "livery.cbor", frozen)]
pub(crate) struct PyReader {
    state: Arc<Mutex<ReaderState>>,
}

#[pymethods]
impl PyReader {
    #[new]
    fn new(py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<Self> {
        let backing = extract_backing_bytes(py, data)?;
        Ok(Self {
            state: Arc::new(Mutex::new(ReaderState {
                backing,
                pos: 0,
                frames: Vec::new(),
                next_frame_id: 0,
                top_consumed: false,
                poisoned_incomplete: false,
            })),
        })
    }

    #[getter]
    fn offset(&self) -> usize {
        self.state.lock().unwrap().pos
    }

    #[getter]
    fn remaining<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        let guard = self.state.lock().unwrap();
        PyBytes::new(py, &guard.backing.as_slice()[guard.pos..])
    }

    #[getter]
    fn is_eof(&self) -> bool {
        let guard = self.state.lock().unwrap();
        guard.pos >= guard.backing.as_slice().len()
    }

    fn peek_kind(&self, py: Python<'_>) -> PyResult<&'static str> {
        self.state.lock().unwrap().peek_kind(py, 0, 0)
    }

    fn read_null(&self, py: Python<'_>) -> PyResult<()> {
        self.state.lock().unwrap().read_null(py, 0, 0)
    }

    fn read_bool(&self, py: Python<'_>) -> PyResult<bool> {
        self.state.lock().unwrap().read_bool(py, 0, 0)
    }

    fn read_int(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.state.lock().unwrap().read_int(py, 0, 0)
    }

    fn read_float(&self, py: Python<'_>) -> PyResult<f64> {
        self.state.lock().unwrap().read_float(py, 0, 0)
    }

    fn read_bytes<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        self.state.lock().unwrap().read_bytes(py, 0, 0)
    }

    fn read_bytes_exact<'py>(
        &self,
        py: Python<'py>,
        length: usize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        self.state
            .lock()
            .unwrap()
            .read_bytes_exact(py, 0, 0, length)
    }

    fn read_str(&self, py: Python<'_>) -> PyResult<String> {
        self.state.lock().unwrap().read_str(py, 0, 0)
    }

    fn read_value(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.state.lock().unwrap().read_value(py, 0, 0)
    }

    fn read_raw(&self, py: Python<'_>) -> PyResult<PyRaw> {
        self.state.lock().unwrap().read_raw(py, 0, 0)
    }

    fn skip_item(&self, py: Python<'_>) -> PyResult<()> {
        self.state.lock().unwrap().skip_item(py, 0, 0)
    }

    fn read_array(&self, py: Python<'_>) -> PyResult<PyArrayReader> {
        let mut guard = self.state.lock().unwrap();
        guard.enter_array(py, 0, 0, &self.state)
    }

    fn read_map(&self, py: Python<'_>) -> PyResult<PyMapReader> {
        let mut guard = self.state.lock().unwrap();
        guard.enter_map(py, 0, 0, &self.state)
    }

    fn finish(&self, py: Python<'_>) -> PyResult<()> {
        self.state.lock().unwrap().finish_root(py)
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
            return Ok(false);
        }
        self.finish(py)?;
        Ok(false)
    }
}

/// Streaming cursor over the elements of a definite-length CBOR array.
#[pyclass(name = "ArrayReader", module = "livery.cbor", frozen)]
pub(crate) struct PyArrayReader {
    state: Arc<Mutex<ReaderState>>,
    depth: usize,
    frame_id: u64,
    len: u64,
}

#[pymethods]
impl PyArrayReader {
    #[getter]
    fn len(&self) -> u64 {
        self.len
    }

    #[getter]
    fn remaining(&self) -> u64 {
        let guard = self.state.lock().unwrap();
        if guard.frames.len() >= self.depth && guard.frames[self.depth - 1].id == self.frame_id {
            guard.frames[self.depth - 1].remaining
        } else {
            0
        }
    }

    #[getter]
    fn is_empty(&self) -> bool {
        self.len == 0
    }

    fn peek_kind(&self, py: Python<'_>) -> PyResult<&'static str> {
        self.state
            .lock()
            .unwrap()
            .peek_kind(py, self.depth, self.frame_id)
    }

    fn read_null(&self, py: Python<'_>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .read_null(py, self.depth, self.frame_id)
    }

    fn read_bool(&self, py: Python<'_>) -> PyResult<bool> {
        self.state
            .lock()
            .unwrap()
            .read_bool(py, self.depth, self.frame_id)
    }

    fn read_int(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.state
            .lock()
            .unwrap()
            .read_int(py, self.depth, self.frame_id)
    }

    fn read_float(&self, py: Python<'_>) -> PyResult<f64> {
        self.state
            .lock()
            .unwrap()
            .read_float(py, self.depth, self.frame_id)
    }

    fn read_bytes<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        self.state
            .lock()
            .unwrap()
            .read_bytes(py, self.depth, self.frame_id)
    }

    fn read_bytes_exact<'py>(
        &self,
        py: Python<'py>,
        length: usize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        self.state
            .lock()
            .unwrap()
            .read_bytes_exact(py, self.depth, self.frame_id, length)
    }

    fn read_str(&self, py: Python<'_>) -> PyResult<String> {
        self.state
            .lock()
            .unwrap()
            .read_str(py, self.depth, self.frame_id)
    }

    fn read_value(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.state
            .lock()
            .unwrap()
            .read_value(py, self.depth, self.frame_id)
    }

    fn read_raw(&self, py: Python<'_>) -> PyResult<PyRaw> {
        self.state
            .lock()
            .unwrap()
            .read_raw(py, self.depth, self.frame_id)
    }

    fn skip_item(&self, py: Python<'_>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .skip_item(py, self.depth, self.frame_id)
    }

    fn skip_remaining(&self, py: Python<'_>) -> PyResult<()> {
        let mut guard = self.state.lock().unwrap();
        loop {
            guard.ensure_scope(py, self.depth, self.frame_id)?;
            if guard.frames[self.depth - 1].remaining == 0 {
                return Ok(());
            }
            guard.skip_item(py, self.depth, self.frame_id)?;
        }
    }

    fn read_array(&self, py: Python<'_>) -> PyResult<PyArrayReader> {
        let mut guard = self.state.lock().unwrap();
        guard.enter_array(py, self.depth, self.frame_id, &self.state)
    }

    fn read_map(&self, py: Python<'_>) -> PyResult<PyMapReader> {
        let mut guard = self.state.lock().unwrap();
        guard.enter_map(py, self.depth, self.frame_id, &self.state)
    }

    fn finish(&self, py: Python<'_>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .finish_container(py, self.depth, self.frame_id)
    }

    fn __len__(&self) -> usize {
        self.len as usize
    }

    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __next__(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let mut guard = self.state.lock().unwrap();
        guard.ensure_scope(py, self.depth, self.frame_id)?;
        if guard.frames[self.depth - 1].remaining == 0 {
            return Err(PyStopIteration::new_err(()));
        }
        guard.read_value(py, self.depth, self.frame_id)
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
            self.state
                .lock()
                .unwrap()
                .abort_container(self.depth, self.frame_id);
            return Ok(false);
        }
        let mut guard = self.state.lock().unwrap();
        let res = guard.finish_container(py, self.depth, self.frame_id);
        if res.is_err() {
            guard.abort_container(self.depth, self.frame_id);
        }
        res?;
        Ok(false)
    }
}

/// Streaming cursor over the entries of a definite-length CBOR map.
#[pyclass(name = "MapReader", module = "livery.cbor", frozen)]
pub(crate) struct PyMapReader {
    state: Arc<Mutex<ReaderState>>,
    depth: usize,
    frame_id: u64,
    len: u64,
}

#[pymethods]
impl PyMapReader {
    #[getter]
    fn len(&self) -> u64 {
        self.len
    }

    #[getter]
    fn remaining(&self) -> u64 {
        let guard = self.state.lock().unwrap();
        if guard.frames.len() >= self.depth && guard.frames[self.depth - 1].id == self.frame_id {
            guard.frames[self.depth - 1].remaining
        } else {
            0
        }
    }

    #[getter]
    fn is_empty(&self) -> bool {
        self.len == 0
    }

    fn next_key(&self, py: Python<'_>) -> PyResult<Option<String>> {
        self.state
            .lock()
            .unwrap()
            .next_map_key(py, self.depth, self.frame_id)
    }

    fn peek_kind(&self, py: Python<'_>) -> PyResult<&'static str> {
        self.state
            .lock()
            .unwrap()
            .peek_kind(py, self.depth, self.frame_id)
    }

    fn read_null(&self, py: Python<'_>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .read_null(py, self.depth, self.frame_id)
    }

    fn read_bool(&self, py: Python<'_>) -> PyResult<bool> {
        self.state
            .lock()
            .unwrap()
            .read_bool(py, self.depth, self.frame_id)
    }

    fn read_int(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.state
            .lock()
            .unwrap()
            .read_int(py, self.depth, self.frame_id)
    }

    fn read_float(&self, py: Python<'_>) -> PyResult<f64> {
        self.state
            .lock()
            .unwrap()
            .read_float(py, self.depth, self.frame_id)
    }

    fn read_bytes<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        self.state
            .lock()
            .unwrap()
            .read_bytes(py, self.depth, self.frame_id)
    }

    fn read_bytes_exact<'py>(
        &self,
        py: Python<'py>,
        length: usize,
    ) -> PyResult<Bound<'py, PyBytes>> {
        self.state
            .lock()
            .unwrap()
            .read_bytes_exact(py, self.depth, self.frame_id, length)
    }

    fn read_str(&self, py: Python<'_>) -> PyResult<String> {
        self.state
            .lock()
            .unwrap()
            .read_str(py, self.depth, self.frame_id)
    }

    fn read_value(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        self.state
            .lock()
            .unwrap()
            .read_value(py, self.depth, self.frame_id)
    }

    fn read_raw(&self, py: Python<'_>) -> PyResult<PyRaw> {
        self.state
            .lock()
            .unwrap()
            .read_raw(py, self.depth, self.frame_id)
    }

    fn skip_item(&self, py: Python<'_>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .skip_item(py, self.depth, self.frame_id)
    }

    fn skip_remaining(&self, py: Python<'_>) -> PyResult<()> {
        let mut guard = self.state.lock().unwrap();
        loop {
            guard.ensure_scope(py, self.depth, self.frame_id)?;
            let frame = &guard.frames[self.depth - 1];
            if frame.awaiting_value {
                guard.skip_item(py, self.depth, self.frame_id)?;
                continue;
            }
            if frame.remaining == 0 {
                return Ok(());
            }
            let _ = guard.next_map_key(py, self.depth, self.frame_id)?;
            guard.skip_item(py, self.depth, self.frame_id)?;
        }
    }

    fn read_array(&self, py: Python<'_>) -> PyResult<PyArrayReader> {
        let mut guard = self.state.lock().unwrap();
        guard.enter_array(py, self.depth, self.frame_id, &self.state)
    }

    fn read_map(&self, py: Python<'_>) -> PyResult<PyMapReader> {
        let mut guard = self.state.lock().unwrap();
        guard.enter_map(py, self.depth, self.frame_id, &self.state)
    }

    fn finish(&self, py: Python<'_>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .finish_container(py, self.depth, self.frame_id)
    }

    fn __len__(&self) -> usize {
        self.len as usize
    }

    fn __iter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    fn __next__(&self, py: Python<'_>) -> PyResult<(String, Py<PyAny>)> {
        let mut guard = self.state.lock().unwrap();
        let Some(key) = guard.next_map_key(py, self.depth, self.frame_id)? else {
            return Err(PyStopIteration::new_err(()));
        };
        let value = guard.read_value(py, self.depth, self.frame_id)?;
        Ok((key, value))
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
            self.state
                .lock()
                .unwrap()
                .abort_container(self.depth, self.frame_id);
            return Ok(false);
        }
        let mut guard = self.state.lock().unwrap();
        let res = guard.finish_container(py, self.depth, self.frame_id);
        if res.is_err() {
            guard.abort_container(self.depth, self.frame_id);
        }
        res?;
        Ok(false)
    }
}
