use std::cmp::Ordering;
use std::sync::{Arc, Mutex};

use livery_cbor::{CodecError, MAX_DEPTH, canonical_key_cmp};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyFloat, PyInt, PyString};

use crate::buffer::{extract_input_bytes, type_name, write_to_py_buffer};
use crate::codec::{
    encode_float_to_vec, encode_int_to_vec, encode_py_to_vec, extract_cbor_i128, extract_utf8,
    push_head, push_sized,
};
use crate::error::{codec_err_to_py, custom_codec_err};
use crate::raw::PyRaw;

struct WriteFrame {
    id: u64,
    is_map: bool,
    checkpoint: usize,
    expected: u64,
    remaining: u64,
    prev_key: Option<String>,
    awaiting_value: bool,
}

struct WriterState {
    buf: Vec<u8>,
    frames: Vec<WriteFrame>,
    next_frame_id: u64,
    top_written: bool,
    finished: bool,
}

impl WriterState {
    fn alloc_frame_id(&mut self) -> u64 {
        self.next_frame_id += 1;
        self.next_frame_id
    }

    fn ensure_scope(&self, py: Python<'_>, depth: usize, frame_id: u64) -> PyResult<()> {
        if self.finished
            || self.frames.len() != depth
            || (depth > 0 && self.frames[depth - 1].id != frame_id)
        {
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: depth as u64,
                    actual: self.frames.len() as u64,
                },
            ));
        }
        Ok(())
    }

    fn ensure_value_slot(&self, py: Python<'_>, depth: usize, frame_id: u64) -> PyResult<()> {
        self.ensure_scope(py, depth, frame_id)?;
        if depth == 0 {
            if self.top_written {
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
        let frame = &self.frames[depth - 1];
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
                    expected: frame.expected,
                    actual: frame.expected.saturating_add(1),
                },
            ));
        }
        Ok(())
    }

    fn mark_value_written(&mut self) {
        if let Some(frame) = self.frames.last_mut() {
            frame.remaining -= 1;
            if frame.is_map {
                frame.awaiting_value = false;
            }
        } else {
            self.top_written = true;
        }
    }

    fn write_null(&mut self, py: Python<'_>, depth: usize, frame_id: u64) -> PyResult<()> {
        self.ensure_value_slot(py, depth, frame_id)?;
        self.buf.push(0xf6);
        self.mark_value_written();
        Ok(())
    }

    fn write_bool(
        &mut self,
        py: Python<'_>,
        depth: usize,
        frame_id: u64,
        value: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.ensure_value_slot(py, depth, frame_id)?;
        let Ok(flag) = value.cast_exact::<PyBool>() else {
            return Err(custom_codec_err(
                py,
                format!("no canonical CBOR form for {}", type_name(value)),
                "unsupported_type",
                None,
            ));
        };
        self.buf.push(if flag.is_true() { 0xf5 } else { 0xf4 });
        self.mark_value_written();
        Ok(())
    }

    fn write_int(
        &mut self,
        py: Python<'_>,
        depth: usize,
        frame_id: u64,
        value: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.ensure_value_slot(py, depth, frame_id)?;
        let Ok(int_obj) = value.cast_exact::<PyInt>() else {
            return Err(custom_codec_err(
                py,
                format!("no canonical CBOR form for {}", type_name(value)),
                "unsupported_type",
                None,
            ));
        };
        let n = extract_cbor_i128(py, int_obj)?;
        encode_int_to_vec(n, &mut self.buf);
        self.mark_value_written();
        Ok(())
    }

    fn write_float(
        &mut self,
        py: Python<'_>,
        depth: usize,
        frame_id: u64,
        value: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.ensure_value_slot(py, depth, frame_id)?;
        let Ok(float_obj) = value.cast_exact::<PyFloat>() else {
            return Err(custom_codec_err(
                py,
                format!("no canonical CBOR form for {}", type_name(value)),
                "unsupported_type",
                None,
            ));
        };
        encode_float_to_vec(float_obj.value(), &mut self.buf);
        self.mark_value_written();
        Ok(())
    }

    fn write_bytes(
        &mut self,
        py: Python<'_>,
        depth: usize,
        frame_id: u64,
        value: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.ensure_value_slot(py, depth, frame_id)?;
        let input = extract_input_bytes(py, value)?;
        push_sized(&mut self.buf, 2, input.as_slice());
        self.mark_value_written();
        Ok(())
    }

    fn write_str(
        &mut self,
        py: Python<'_>,
        depth: usize,
        frame_id: u64,
        value: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.ensure_value_slot(py, depth, frame_id)?;
        let Ok(str_obj) = value.cast_exact::<PyString>() else {
            return Err(custom_codec_err(
                py,
                format!("no canonical CBOR form for {}", type_name(value)),
                "unsupported_type",
                None,
            ));
        };
        let text = extract_utf8(py, str_obj)?;
        push_sized(&mut self.buf, 3, text.as_bytes());
        self.mark_value_written();
        Ok(())
    }

    fn write_value(
        &mut self,
        py: Python<'_>,
        depth: usize,
        frame_id: u64,
        value: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.ensure_value_slot(py, depth, frame_id)?;
        encode_py_to_vec(py, value, &mut self.buf, depth)?;
        self.mark_value_written();
        Ok(())
    }

    fn write_raw(
        &mut self,
        py: Python<'_>,
        depth: usize,
        frame_id: u64,
        raw_obj: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.ensure_value_slot(py, depth, frame_id)?;
        let Ok(raw_ref) = raw_obj.cast_exact::<PyRaw>() else {
            return Err(custom_codec_err(
                py,
                format!("expected Raw, got {}", type_name(raw_obj)),
                "unsupported_type",
                None,
            ));
        };
        let raw = raw_ref.borrow();
        if depth.saturating_add(usize::from(raw.max_depth())) > MAX_DEPTH {
            return Err(codec_err_to_py(
                py,
                &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
            ));
        }
        self.buf.extend_from_slice(raw.as_bytes());
        self.mark_value_written();
        Ok(())
    }

    fn write_array(
        &mut self,
        py: Python<'_>,
        depth: usize,
        frame_id: u64,
        length: u64,
        arc: &Arc<Mutex<WriterState>>,
    ) -> PyResult<PyArrayWriter> {
        self.ensure_value_slot(py, depth, frame_id)?;
        if depth >= MAX_DEPTH {
            return Err(codec_err_to_py(
                py,
                &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
            ));
        }
        let checkpoint = self.buf.len();
        push_head(&mut self.buf, 4, length);
        self.mark_value_written();
        let next_id = self.alloc_frame_id();
        self.frames.push(WriteFrame {
            id: next_id,
            is_map: false,
            checkpoint,
            expected: length,
            remaining: length,
            prev_key: None,
            awaiting_value: false,
        });
        Ok(PyArrayWriter {
            state: Arc::clone(arc),
            depth: depth + 1,
            frame_id: next_id,
            length,
        })
    }

    fn write_map(
        &mut self,
        py: Python<'_>,
        depth: usize,
        frame_id: u64,
        length: u64,
        arc: &Arc<Mutex<WriterState>>,
    ) -> PyResult<PyMapWriter> {
        self.ensure_value_slot(py, depth, frame_id)?;
        if depth >= MAX_DEPTH {
            return Err(codec_err_to_py(
                py,
                &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
            ));
        }
        let checkpoint = self.buf.len();
        push_head(&mut self.buf, 5, length);
        self.mark_value_written();
        let next_id = self.alloc_frame_id();
        self.frames.push(WriteFrame {
            id: next_id,
            is_map: true,
            checkpoint,
            expected: length,
            remaining: length,
            prev_key: None,
            awaiting_value: false,
        });
        Ok(PyMapWriter {
            state: Arc::clone(arc),
            depth: depth + 1,
            frame_id: next_id,
            length,
        })
    }

    fn write_key(
        &mut self,
        py: Python<'_>,
        depth: usize,
        frame_id: u64,
        key_obj: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        self.ensure_scope(py, depth, frame_id)?;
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
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: frame.expected,
                    actual: frame.expected.saturating_add(1),
                },
            ));
        }
        let Ok(str_obj) = key_obj.cast_exact::<PyString>() else {
            return Err(custom_codec_err(
                py,
                format!(
                    "CBOR map key is not an exact text string: {}",
                    type_name(key_obj)
                ),
                "map_key_not_text",
                Some(self.buf.len()),
            ));
        };
        let key_str = extract_utf8(py, str_obj)?;
        let offset = self.buf.len();
        if let Some(prev) = &frame.prev_key {
            match canonical_key_cmp(prev, key_str) {
                Ordering::Less => {}
                Ordering::Equal => {
                    return Err(codec_err_to_py(py, &CodecError::DuplicateMapKey { offset }));
                }
                Ordering::Greater => {
                    return Err(codec_err_to_py(
                        py,
                        &CodecError::MapKeysNotSorted { offset },
                    ));
                }
            }
        }
        let owned = key_str.to_owned();
        push_sized(&mut self.buf, 3, key_str.as_bytes());
        let frame = &mut self.frames[depth - 1];
        frame.prev_key = Some(owned);
        frame.awaiting_value = true;
        Ok(())
    }

    fn rollback_parent_slot(&mut self) {
        if let Some(frame) = self.frames.last_mut() {
            frame.remaining += 1;
            if frame.is_map {
                frame.awaiting_value = true;
            }
        } else {
            self.top_written = false;
        }
    }

    fn finish_container(&mut self, py: Python<'_>, depth: usize, frame_id: u64) -> PyResult<()> {
        self.ensure_scope(py, depth, frame_id)?;
        let frame = self.frames.pop().unwrap();
        if frame.is_map && frame.awaiting_value {
            self.buf.truncate(frame.checkpoint);
            self.rollback_parent_slot();
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: 1,
                    actual: 0,
                },
            ));
        }
        if frame.remaining != 0 {
            self.buf.truncate(frame.checkpoint);
            self.rollback_parent_slot();
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: frame.expected,
                    actual: frame.expected - frame.remaining,
                },
            ));
        }
        Ok(())
    }

    fn abort_container(&mut self, depth: usize, frame_id: u64) {
        if self.frames.len() >= depth && self.frames[depth - 1].id == frame_id {
            let checkpoint = self.frames[depth - 1].checkpoint;
            self.frames.truncate(depth - 1);
            self.buf.truncate(checkpoint);
            self.rollback_parent_slot();
        }
    }

    fn finalize_bytes(&mut self, py: Python<'_>) -> PyResult<Vec<u8>> {
        self.ensure_scope(py, 0, 0)?;
        if !self.top_written {
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: 1,
                    actual: 0,
                },
            ));
        }
        self.finished = true;
        Ok(std::mem::take(&mut self.buf))
    }
}

/// Streaming, transactional canonical CBOR encoder.
#[pyclass(name = "Writer", module = "livery.cbor", frozen)]
pub(crate) struct PyWriter {
    state: Arc<Mutex<WriterState>>,
}

#[pymethods]
impl PyWriter {
    #[new]
    fn new() -> Self {
        Self {
            state: Arc::new(Mutex::new(WriterState {
                buf: Vec::new(),
                frames: Vec::new(),
                next_frame_id: 0,
                top_written: false,
                finished: false,
            })),
        }
    }

    #[getter]
    fn bytes_written(&self) -> usize {
        self.state.lock().unwrap().buf.len()
    }

    fn write_null(&self, py: Python<'_>) -> PyResult<()> {
        self.state.lock().unwrap().write_null(py, 0, 0)
    }

    fn write_bool(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state.lock().unwrap().write_bool(py, 0, 0, value)
    }

    fn write_int(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state.lock().unwrap().write_int(py, 0, 0, value)
    }

    fn write_float(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state.lock().unwrap().write_float(py, 0, 0, value)
    }

    fn write_bytes(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state.lock().unwrap().write_bytes(py, 0, 0, value)
    }

    fn write_str(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state.lock().unwrap().write_str(py, 0, 0, value)
    }

    fn write_value(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state.lock().unwrap().write_value(py, 0, 0, value)
    }

    fn write_raw(&self, py: Python<'_>, raw: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state.lock().unwrap().write_raw(py, 0, 0, raw)
    }

    fn write_array(&self, py: Python<'_>, length: u64) -> PyResult<PyArrayWriter> {
        let mut guard = self.state.lock().unwrap();
        guard.write_array(py, 0, 0, length, &self.state)
    }

    fn write_map(&self, py: Python<'_>, length: u64) -> PyResult<PyMapWriter> {
        let mut guard = self.state.lock().unwrap();
        guard.write_map(py, 0, 0, length, &self.state)
    }

    fn finish<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        let bytes = self.state.lock().unwrap().finalize_bytes(py)?;
        Ok(PyBytes::new(py, &bytes))
    }

    fn finish_raw(&self, py: Python<'_>) -> PyResult<PyRaw> {
        let bytes = self.state.lock().unwrap().finalize_bytes(py)?;
        PyRaw::from_validated_vec(py, bytes)
    }

    #[pyo3(signature = (buffer, *, offset = 0))]
    fn finish_into(
        &self,
        py: Python<'_>,
        buffer: &Bound<'_, PyAny>,
        offset: isize,
    ) -> PyResult<usize> {
        let mut guard = self.state.lock().unwrap();
        guard.ensure_scope(py, 0, 0)?;
        if !guard.top_written {
            return Err(codec_err_to_py(
                py,
                &CodecError::ContainerLengthMismatch {
                    expected: 1,
                    actual: 0,
                },
            ));
        }
        let written = write_to_py_buffer(py, buffer, offset, &guard.buf)?;
        guard.finished = true;
        guard.buf.clear();
        Ok(written)
    }

    fn __enter__(slf: PyRef<'_, Self>) -> PyRef<'_, Self> {
        slf
    }

    #[pyo3(signature = (exc_type = None, exc_val = None, exc_tb = None))]
    fn __exit__(
        &self,
        exc_type: Option<&Bound<'_, PyAny>>,
        exc_val: Option<&Bound<'_, PyAny>>,
        exc_tb: Option<&Bound<'_, PyAny>>,
    ) -> bool {
        let _ = (exc_val, exc_tb);
        if exc_type.is_some() {
            let mut guard = self.state.lock().unwrap();
            guard.frames.clear();
            guard.buf.clear();
            guard.finished = true;
        }
        false
    }
}

/// Transactional writer scope for a definite-length CBOR array.
#[pyclass(name = "ArrayWriter", module = "livery.cbor", frozen)]
pub(crate) struct PyArrayWriter {
    state: Arc<Mutex<WriterState>>,
    depth: usize,
    frame_id: u64,
    length: u64,
}

#[pymethods]
impl PyArrayWriter {
    #[getter]
    fn length(&self) -> u64 {
        self.length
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

    fn write_null(&self, py: Python<'_>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_null(py, self.depth, self.frame_id)
    }

    fn write_bool(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_bool(py, self.depth, self.frame_id, value)
    }

    fn write_int(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_int(py, self.depth, self.frame_id, value)
    }

    fn write_float(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_float(py, self.depth, self.frame_id, value)
    }

    fn write_bytes(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_bytes(py, self.depth, self.frame_id, value)
    }

    fn write_str(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_str(py, self.depth, self.frame_id, value)
    }

    fn write_value(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_value(py, self.depth, self.frame_id, value)
    }

    fn write_raw(&self, py: Python<'_>, raw: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_raw(py, self.depth, self.frame_id, raw)
    }

    fn write_array(&self, py: Python<'_>, length: u64) -> PyResult<PyArrayWriter> {
        let mut guard = self.state.lock().unwrap();
        guard.write_array(py, self.depth, self.frame_id, length, &self.state)
    }

    fn write_map(&self, py: Python<'_>, length: u64) -> PyResult<PyMapWriter> {
        let mut guard = self.state.lock().unwrap();
        guard.write_map(py, self.depth, self.frame_id, length, &self.state)
    }

    fn finish(&self, py: Python<'_>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .finish_container(py, self.depth, self.frame_id)
    }

    fn __len__(&self) -> usize {
        self.length as usize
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
        self.finish(py)?;
        Ok(false)
    }
}

/// Transactional writer scope for a definite-length canonical CBOR map.
#[pyclass(name = "MapWriter", module = "livery.cbor", frozen)]
pub(crate) struct PyMapWriter {
    state: Arc<Mutex<WriterState>>,
    depth: usize,
    frame_id: u64,
    length: u64,
}

#[pymethods]
impl PyMapWriter {
    #[getter]
    fn length(&self) -> u64 {
        self.length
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

    fn write_key(&self, py: Python<'_>, key: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_key(py, self.depth, self.frame_id, key)
    }

    fn write_null(&self, py: Python<'_>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_null(py, self.depth, self.frame_id)
    }

    fn write_bool(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_bool(py, self.depth, self.frame_id, value)
    }

    fn write_int(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_int(py, self.depth, self.frame_id, value)
    }

    fn write_float(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_float(py, self.depth, self.frame_id, value)
    }

    fn write_bytes(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_bytes(py, self.depth, self.frame_id, value)
    }

    fn write_str(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_str(py, self.depth, self.frame_id, value)
    }

    fn write_value(&self, py: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_value(py, self.depth, self.frame_id, value)
    }

    fn write_raw(&self, py: Python<'_>, raw: &Bound<'_, PyAny>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .write_raw(py, self.depth, self.frame_id, raw)
    }

    fn write_entry(
        &self,
        py: Python<'_>,
        key: &Bound<'_, PyAny>,
        value: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        let mut guard = self.state.lock().unwrap();
        guard.ensure_scope(py, self.depth, self.frame_id)?;
        let checkpoint = guard.buf.len();
        let prev_key_saved = guard.frames[self.depth - 1].prev_key.clone();
        guard.write_key(py, self.depth, self.frame_id, key)?;
        if let Err(err) = guard.write_value(py, self.depth, self.frame_id, value) {
            guard.buf.truncate(checkpoint);
            let frame = &mut guard.frames[self.depth - 1];
            frame.prev_key = prev_key_saved;
            frame.awaiting_value = false;
            return Err(err);
        }
        Ok(())
    }

    fn write_array(&self, py: Python<'_>, length: u64) -> PyResult<PyArrayWriter> {
        let mut guard = self.state.lock().unwrap();
        guard.write_array(py, self.depth, self.frame_id, length, &self.state)
    }

    fn write_map(&self, py: Python<'_>, length: u64) -> PyResult<PyMapWriter> {
        let mut guard = self.state.lock().unwrap();
        guard.write_map(py, self.depth, self.frame_id, length, &self.state)
    }

    fn finish(&self, py: Python<'_>) -> PyResult<()> {
        self.state
            .lock()
            .unwrap()
            .finish_container(py, self.depth, self.frame_id)
    }

    fn __len__(&self) -> usize {
        self.length as usize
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
        self.finish(py)?;
        Ok(false)
    }
}
