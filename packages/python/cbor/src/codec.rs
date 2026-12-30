use std::cmp::Ordering;

use livery_cbor::{CodecError, MAX_DEPTH, Reader, Token, WalkReader, Writer, canonical_key_cmp};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyBool, PyBytes, PyDict, PyFloat, PyInt, PyList, PySequence, PyString};

use crate::buffer::{extract_backing_bytes, extract_input_bytes, type_name, write_to_py_buffer};
use crate::error::{codec_err_to_py, custom_codec_err, shift_codec_err_to_py};
use crate::raw::PyRaw;

const KEY_CACHE_SLOTS: usize = 32;
const KEY_CACHE_MAX_LEN: usize = 24;

fn cbor_head_bytes(major: u8, argument: u64) -> ([u8; 9], usize) {
    let mut scratch = [0_u8; 9];
    let mut writer = Writer::new_slice(&mut scratch);
    let _ = writer.write_u64(argument);
    let len = writer.finish().unwrap_or(1);
    scratch[0] |= major << 5;
    (scratch, len)
}

fn cbor_head_len(argument: u64) -> usize {
    cbor_head_bytes(0, argument).1
}

pub(crate) fn push_head(out: &mut Vec<u8>, major: u8, argument: u64) {
    let (buf, len) = cbor_head_bytes(major, argument);
    out.extend_from_slice(&buf[..len]);
}

pub(crate) fn push_sized(out: &mut Vec<u8>, major: u8, payload: &[u8]) {
    push_head(out, major, payload.len() as u64);
    out.extend_from_slice(payload);
}

pub(crate) fn extract_cbor_i128(py: Python<'_>, int_obj: &Bound<'_, PyInt>) -> PyResult<i128> {
    if let Ok(v) = int_obj.extract::<i64>() {
        return Ok(i128::from(v));
    }
    if let Ok(v) = int_obj.extract::<u64>() {
        return Ok(i128::from(v));
    }
    if let Ok(v) = int_obj.extract::<i128>()
        && (livery_cbor::INT_MIN..=livery_cbor::INT_MAX).contains(&v)
    {
        return Ok(v);
    }
    Err(custom_codec_err(
        py,
        format!("integer {int_obj} exceeds CBOR 65-bit range (-2^64..=2^64 - 1)"),
        "integer_out_of_range",
        None,
    ))
}

pub(crate) fn extract_utf8<'a>(
    py: Python<'_>,
    text_obj: &'a Bound<'_, PyString>,
) -> PyResult<&'a str> {
    text_obj.to_str().map_err(|_| {
        custom_codec_err(
            py,
            "not valid UTF-8: surrogates not allowed",
            "invalid_utf8",
            None,
        )
    })
}

pub(crate) fn encode_int_to_vec(value: i128, out: &mut Vec<u8>) {
    let mut scratch = [0_u8; 9];
    let mut writer = Writer::new_slice(&mut scratch);
    let _ = writer.write_i128(value);
    let written = writer.finish().unwrap_or(0);
    out.extend_from_slice(&scratch[..written]);
}

pub(crate) fn encode_float_to_vec(value: f64, out: &mut Vec<u8>) {
    let mut scratch = [0_u8; 9];
    let mut writer = Writer::new_slice(&mut scratch);
    let _ = writer.write_f64(value);
    let written = writer.finish().unwrap_or(0);
    out.extend_from_slice(&scratch[..written]);
}

fn extract_backed_utf8(py: Python<'_>, text_obj: &Bound<'_, PyString>) -> PyResult<PyBackedStr> {
    PyBackedStr::try_from(text_obj.clone()).map_err(|_| {
        custom_codec_err(
            py,
            "not valid UTF-8: surrogates not allowed",
            "invalid_utf8",
            None,
        )
    })
}

fn collect_sorted_dict_entries<'py>(
    py: Python<'py>,
    dict: &Bound<'py, PyDict>,
) -> PyResult<Vec<(PyBackedStr, Bound<'py, PyAny>)>> {
    let mut entries: Vec<(PyBackedStr, Bound<'py, PyAny>)> = Vec::with_capacity(dict.len());
    let mut sorted = true;
    for (key, val) in dict.iter() {
        let Ok(key_str_obj) = key.cast_exact::<PyString>() else {
            return Err(custom_codec_err(
                py,
                format!(
                    "CBOR map key is not an exact text string: {}",
                    type_name(&key)
                ),
                "map_key_not_text",
                None,
            ));
        };
        let key_str = extract_backed_utf8(py, key_str_obj)?;
        if sorted
            && let Some((prev, _)) = entries.last()
            && canonical_key_cmp(prev.as_bytes(), key_str.as_bytes()) != Ordering::Less
        {
            sorted = false;
        }
        entries.push((key_str, val));
    }
    if !sorted {
        entries.sort_by(|lhs, rhs| canonical_key_cmp(lhs.0.as_bytes(), rhs.0.as_bytes()));
    }
    Ok(entries)
}

enum PyEncodeFrame<'py> {
    List {
        items: Vec<Bound<'py, PyAny>>,
        index: usize,
    },
    Dict {
        entries: Vec<(PyBackedStr, Bound<'py, PyAny>)>,
        index: usize,
    },
}

enum EncodedAtom<'a, 'py> {
    Null,
    Bool(bool),
    Int(i128),
    Float(f64),
    Bytes(&'a [u8]),
    Text(&'a str),
    Raw(PyRef<'py, PyRaw>),
    List(Vec<Bound<'py, PyAny>>),
    Dict(Vec<(PyBackedStr, Bound<'py, PyAny>)>),
}

fn classify_encodable<'a, 'py>(
    py: Python<'py>,
    obj: &'a Bound<'py, PyAny>,
) -> PyResult<EncodedAtom<'a, 'py>> {
    if obj.is_none() {
        return Ok(EncodedAtom::Null);
    }
    if let Ok(flag) = obj.cast_exact::<PyBool>() {
        return Ok(EncodedAtom::Bool(flag.is_true()));
    }
    if let Ok(int_obj) = obj.cast_exact::<PyInt>() {
        return Ok(EncodedAtom::Int(extract_cbor_i128(py, int_obj)?));
    }
    if let Ok(float_obj) = obj.cast_exact::<PyFloat>() {
        return Ok(EncodedAtom::Float(float_obj.value()));
    }
    if let Ok(bytes_obj) = obj.cast_exact::<PyBytes>() {
        return Ok(EncodedAtom::Bytes(bytes_obj.as_bytes()));
    }
    if let Ok(text_obj) = obj.cast_exact::<PyString>() {
        return Ok(EncodedAtom::Text(extract_utf8(py, text_obj)?));
    }
    if let Ok(raw_ref) = obj.cast_exact::<PyRaw>() {
        return Ok(EncodedAtom::Raw(raw_ref.borrow()));
    }
    if let Ok(list_obj) = obj.cast_exact::<PyList>() {
        let mut items = Vec::with_capacity(list_obj.len());
        for item in list_obj.iter() {
            items.push(item);
        }
        return Ok(EncodedAtom::List(items));
    }
    if let Ok(dict_obj) = obj.cast_exact::<PyDict>() {
        return Ok(EncodedAtom::Dict(collect_sorted_dict_entries(
            py, dict_obj,
        )?));
    }
    Err(custom_codec_err(
        py,
        format!("no canonical CBOR form for {}", type_name(obj)),
        "unsupported_type",
        None,
    ))
}

fn raw_depth_check(py: Python<'_>, current_depth: usize, raw: &PyRaw) -> PyResult<()> {
    if current_depth.saturating_add(usize::from(raw.max_depth())) > MAX_DEPTH {
        return Err(codec_err_to_py(
            py,
            &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
        ));
    }
    Ok(())
}

pub(crate) fn encode_py_to_vec<'py>(
    py: Python<'py>,
    root: &Bound<'py, PyAny>,
    out: &mut Vec<u8>,
    base_depth: usize,
) -> PyResult<()> {
    let checkpoint = out.len();
    let res = (|| -> PyResult<()> {
        let mut stack: Vec<PyEncodeFrame<'py>> = Vec::new();
        let mut current = root.clone();

        loop {
            match classify_encodable(py, &current)? {
                EncodedAtom::Null => out.push(0xf6),
                EncodedAtom::Bool(false) => out.push(0xf4),
                EncodedAtom::Bool(true) => out.push(0xf5),
                EncodedAtom::Int(n) => encode_int_to_vec(n, out),
                EncodedAtom::Float(v) => encode_float_to_vec(v, out),
                EncodedAtom::Bytes(bytes) => push_sized(out, 2, bytes),
                EncodedAtom::Text(text) => push_sized(out, 3, text.as_bytes()),
                EncodedAtom::Raw(raw) => {
                    raw_depth_check(py, base_depth + stack.len(), &raw)?;
                    out.extend_from_slice(raw.as_bytes());
                }
                EncodedAtom::List(items) => {
                    if base_depth + stack.len() >= MAX_DEPTH {
                        return Err(codec_err_to_py(
                            py,
                            &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
                        ));
                    }
                    push_head(out, 4, items.len() as u64);
                    if let Some(first) = items.first().cloned() {
                        stack.push(PyEncodeFrame::List { items, index: 1 });
                        current = first;
                        continue;
                    }
                }
                EncodedAtom::Dict(entries) => {
                    if base_depth + stack.len() >= MAX_DEPTH {
                        return Err(codec_err_to_py(
                            py,
                            &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
                        ));
                    }
                    push_head(out, 5, entries.len() as u64);
                    if let Some((key, val)) = entries.first() {
                        push_sized(out, 3, key.as_bytes());
                        let next_val = val.clone();
                        stack.push(PyEncodeFrame::Dict { entries, index: 1 });
                        current = next_val;
                        continue;
                    }
                }
            }

            loop {
                let Some(top) = stack.last_mut() else {
                    return Ok(());
                };
                match top {
                    PyEncodeFrame::List { items, index } => {
                        if let Some(next_item) = items.get(*index).cloned() {
                            *index += 1;
                            current = next_item;
                            break;
                        }
                        stack.pop();
                    }
                    PyEncodeFrame::Dict { entries, index } => {
                        if let Some((key, val)) = entries.get(*index) {
                            push_sized(out, 3, key.as_bytes());
                            *index += 1;
                            current = val.clone();
                            break;
                        }
                        stack.pop();
                    }
                }
            }
        }
    })();

    if res.is_err() {
        out.truncate(checkpoint);
    }
    res
}

pub(crate) fn encoded_len_py<'py>(
    py: Python<'py>,
    root: &Bound<'py, PyAny>,
    base_depth: usize,
) -> PyResult<usize> {
    let mut total: u64 = 0;
    let mut stack: Vec<PyEncodeFrame<'py>> = Vec::new();
    let mut current = root.clone();

    loop {
        match classify_encodable(py, &current)? {
            EncodedAtom::Null | EncodedAtom::Bool(_) => total = total.saturating_add(1),
            EncodedAtom::Int(n) => {
                let mut scratch = [0_u8; 9];
                let mut w = Writer::new_slice(&mut scratch);
                let _ = w.write_i128(n);
                let len = w.finish().unwrap_or(0);
                total = total.saturating_add(len as u64);
            }
            EncodedAtom::Float(v) => {
                let mut scratch = [0_u8; 9];
                let mut w = Writer::new_slice(&mut scratch);
                let _ = w.write_f64(v);
                let len = w.finish().unwrap_or(0);
                total = total.saturating_add(len as u64);
            }
            EncodedAtom::Bytes(bytes) => {
                let n = bytes.len() as u64;
                total = total.saturating_add((cbor_head_len(n) as u64).saturating_add(n));
            }
            EncodedAtom::Text(text) => {
                let n = text.len() as u64;
                total = total.saturating_add((cbor_head_len(n) as u64).saturating_add(n));
            }
            EncodedAtom::Raw(raw) => {
                raw_depth_check(py, base_depth + stack.len(), &raw)?;
                total = total.saturating_add(raw.as_bytes().len() as u64);
            }
            EncodedAtom::List(items) => {
                if base_depth + stack.len() >= MAX_DEPTH {
                    return Err(codec_err_to_py(
                        py,
                        &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
                    ));
                }
                total = total.saturating_add(cbor_head_len(items.len() as u64) as u64);
                if let Some(first) = items.first().cloned() {
                    stack.push(PyEncodeFrame::List { items, index: 1 });
                    current = first;
                    continue;
                }
            }
            EncodedAtom::Dict(entries) => {
                if base_depth + stack.len() >= MAX_DEPTH {
                    return Err(codec_err_to_py(
                        py,
                        &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
                    ));
                }
                total = total.saturating_add(cbor_head_len(entries.len() as u64) as u64);
                if let Some((key, val)) = entries.first() {
                    let kn = key.len() as u64;
                    total = total.saturating_add((cbor_head_len(kn) as u64).saturating_add(kn));
                    let next_val = val.clone();
                    stack.push(PyEncodeFrame::Dict { entries, index: 1 });
                    current = next_val;
                    continue;
                }
            }
        }

        loop {
            let Some(top) = stack.last_mut() else {
                return Ok(total as usize);
            };
            match top {
                PyEncodeFrame::List { items, index } => {
                    if let Some(next_item) = items.get(*index).cloned() {
                        *index += 1;
                        current = next_item;
                        break;
                    }
                    stack.pop();
                }
                PyEncodeFrame::Dict { entries, index } => {
                    if let Some((key, val)) = entries.get(*index) {
                        let kn = key.len() as u64;
                        total = total.saturating_add((cbor_head_len(kn) as u64).saturating_add(kn));
                        *index += 1;
                        current = val.clone();
                        break;
                    }
                    stack.pop();
                }
            }
        }
    }
}

pub(crate) fn i128_to_py(py: Python<'_>, val: i128) -> PyResult<Py<PyAny>> {
    if let Ok(v) = i64::try_from(val) {
        return Ok(v.into_pyobject(py)?.into_any().unbind());
    }
    if let Ok(v) = u64::try_from(val) {
        return Ok(v.into_pyobject(py)?.into_any().unbind());
    }
    Ok(val.into_pyobject(py)?.into_any().unbind())
}

#[inline]
fn key_cache_slot(bytes: &[u8]) -> usize {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for &b in bytes {
        h ^= u64::from(b);
        h = h.wrapping_mul(0x0100_0000_01b3);
    }
    (h as usize) & (KEY_CACHE_SLOTS - 1)
}

fn cached_py_key<'a, 'py>(
    py: Python<'py>,
    key: &'a str,
    cache: &mut [Option<(&'a str, Bound<'py, PyString>)>; KEY_CACHE_SLOTS],
) -> Bound<'py, PyString> {
    if key.len() <= KEY_CACHE_MAX_LEN && key.is_ascii() {
        let slot = key_cache_slot(key.as_bytes());
        if let Some((cached, py_str)) = &cache[slot]
            && *cached == key
        {
            return py_str.clone();
        }
        let created = PyString::new(py, key);
        cache[slot] = Some((key, created.clone()));
        return created;
    }
    PyString::new(py, key)
}

enum BuildContainer<'py> {
    Array {
        items: Vec<Py<PyAny>>,
        remaining: u64,
    },
    Map {
        dict: Bound<'py, PyDict>,
        remaining: u64,
    },
}

pub(crate) fn decode_slice<'a>(
    py: Python<'_>,
    data: &'a [u8],
    base_depth: usize,
    base_offset: usize,
) -> PyResult<Py<PyAny>> {
    let mut walker = WalkReader::new(data);
    let mut stack: Vec<BuildContainer<'_>> = Vec::new();
    let mut pending_keys: Vec<Bound<'_, PyString>> = Vec::new();
    let mut key_cache: [Option<(&'a str, Bound<'_, PyString>)>; KEY_CACHE_SLOTS] =
        std::array::from_fn(|_| None);
    let mut result: Option<Py<PyAny>> = None;

    while let Some(token) = walker
        .next_token()
        .map_err(|err| shift_codec_err_to_py(py, &err, base_offset))?
    {
        let value: Py<PyAny> = match token {
            Token::MapKey(key) => {
                pending_keys.push(cached_py_key(py, key, &mut key_cache));
                continue;
            }
            Token::Array {
                len,
                bounded_capacity,
            } => {
                if base_depth + stack.len() >= MAX_DEPTH {
                    return Err(codec_err_to_py(
                        py,
                        &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
                    ));
                }
                if len > 0 {
                    stack.push(BuildContainer::Array {
                        items: Vec::with_capacity(bounded_capacity),
                        remaining: len,
                    });
                    continue;
                }
                PyList::empty(py).into_any().unbind()
            }
            Token::Map { len, .. } => {
                if base_depth + stack.len() >= MAX_DEPTH {
                    return Err(codec_err_to_py(
                        py,
                        &CodecError::MaxDepthExceeded { limit: MAX_DEPTH },
                    ));
                }
                if len > 0 {
                    stack.push(BuildContainer::Map {
                        dict: PyDict::new(py),
                        remaining: len,
                    });
                    continue;
                }
                PyDict::new(py).into_any().unbind()
            }
            Token::Null => py.None(),
            Token::Bool(flag) => PyBool::new(py, flag).to_owned().into_any().unbind(),
            Token::Int(val) => i128_to_py(py, val)?,
            Token::Float(val) => PyFloat::new(py, val).into_any().unbind(),
            Token::Bytes(bytes) => PyBytes::new(py, bytes).into_any().unbind(),
            Token::Text(text) => PyString::new(py, text).into_any().unbind(),
        };

        let mut completed = value;
        loop {
            let Some(mut top) = stack.pop() else {
                result = Some(completed);
                break;
            };
            match &mut top {
                BuildContainer::Array { items, remaining } => {
                    items.push(completed);
                    *remaining -= 1;
                    if *remaining > 0 {
                        stack.push(top);
                        break;
                    }
                }
                BuildContainer::Map { dict, remaining } => {
                    let key = pending_keys.pop().unwrap();
                    dict.set_item(key, completed)?;
                    *remaining -= 1;
                    if *remaining > 0 {
                        stack.push(top);
                        break;
                    }
                }
            }
            completed = match top {
                BuildContainer::Array { items, .. } => PyList::new(py, items)?.into_any().unbind(),
                BuildContainer::Map { dict, .. } => dict.into_any().unbind(),
            };
        }
    }
    Ok(result.unwrap_or_else(|| py.None()))
}

pub(crate) fn encode_py<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyBytes>> {
    let mut out = Vec::new();
    encode_py_to_vec(py, value, &mut out, 0)?;
    Ok(PyBytes::new(py, &out))
}

pub(crate) fn encode_into_py(
    py: Python<'_>,
    value: &Bound<'_, PyAny>,
    buffer: &Bound<'_, PyAny>,
    offset: isize,
) -> PyResult<usize> {
    let mut out = Vec::new();
    encode_py_to_vec(py, value, &mut out, 0)?;
    write_to_py_buffer(py, buffer, offset, &out)
}

pub(crate) fn decode_py(py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let input = extract_input_bytes(py, data)?;
    decode_slice(py, input.as_slice(), 0, 0)
}

pub(crate) fn validate_py(py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<()> {
    let backing = extract_backing_bytes(py, data)?;
    py.detach(|| -> Result<(), CodecError> {
        let mut reader = Reader::new(backing.as_slice());
        reader.skip()?;
        reader.finish()
    })
    .map_err(|err| codec_err_to_py(py, &err))
}

pub(crate) fn canonical_key_cmp_py(
    py: Python<'_>,
    lhs: &Bound<'_, PyAny>,
    rhs: &Bound<'_, PyAny>,
) -> PyResult<i8> {
    let Ok(lhs_str_obj) = lhs.cast_exact::<PyString>() else {
        return Err(custom_codec_err(
            py,
            format!("key is not an exact text string: {}", type_name(lhs)),
            "map_key_not_text",
            None,
        ));
    };
    let Ok(rhs_str_obj) = rhs.cast_exact::<PyString>() else {
        return Err(custom_codec_err(
            py,
            format!("key is not an exact text string: {}", type_name(rhs)),
            "map_key_not_text",
            None,
        ));
    };
    let l = extract_utf8(py, lhs_str_obj)?;
    let r = extract_utf8(py, rhs_str_obj)?;
    Ok(match canonical_key_cmp(l.as_bytes(), r.as_bytes()) {
        Ordering::Less => -1,
        Ordering::Equal => 0,
        Ordering::Greater => 1,
    })
}

pub(crate) fn is_canonical_key_order_py(py: Python<'_>, keys: &Bound<'_, PyAny>) -> PyResult<bool> {
    let seq = keys.cast::<PySequence>()?;
    let len = seq.len()?;
    let mut prev: Option<PyBackedStr> = None;
    for idx in 0..len {
        let item = seq.get_item(idx)?;
        let Ok(str_obj) = item.cast_exact::<PyString>() else {
            return Err(custom_codec_err(
                py,
                format!("key is not an exact text string: {}", type_name(&item)),
                "map_key_not_text",
                None,
            ));
        };
        let text = extract_backed_utf8(py, str_obj)?;
        if let Some(prev_key) = &prev
            && canonical_key_cmp(prev_key.as_bytes(), text.as_bytes()) != Ordering::Less
        {
            return Ok(false);
        }
        prev = Some(text);
    }
    Ok(true)
}

pub(crate) fn canonical_sort_keys_py(
    py: Python<'_>,
    keys: &Bound<'_, PyAny>,
) -> PyResult<Vec<PyBackedStr>> {
    let mut collected: Vec<PyBackedStr> = Vec::new();
    for item_res in keys.try_iter()? {
        let item = item_res?;
        let Ok(str_obj) = item.cast_exact::<PyString>() else {
            return Err(custom_codec_err(
                py,
                format!("key is not an exact text string: {}", type_name(&item)),
                "map_key_not_text",
                None,
            ));
        };
        collected.push(extract_backed_utf8(py, str_obj)?);
    }
    collected.sort_by(|lhs, rhs| canonical_key_cmp(lhs.as_bytes(), rhs.as_bytes()));
    for pair in collected.windows(2) {
        if *pair[0] == *pair[1] {
            return Err(custom_codec_err(
                py,
                format!("duplicate CBOR map key {:?}", &*pair[1]),
                "duplicate_map_key",
                None,
            ));
        }
    }
    Ok(collected)
}
