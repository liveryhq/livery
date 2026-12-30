use livery_cbor::CodecError;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;

static CODEC_ERROR_BUILDER: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

fn error_builder(py: Python<'_>) -> PyResult<&Bound<'_, PyAny>> {
    let builder = CODEC_ERROR_BUILDER.get_or_try_init(py, || -> PyResult<Py<PyAny>> {
        let module = py.import("livery.cbor._errors")?;
        Ok(module.getattr("_rebuild_codec_error")?.unbind())
    })?;
    Ok(builder.bind(py))
}

pub(crate) fn custom_codec_err(
    py: Python<'_>,
    message: impl AsRef<str>,
    code: &'static str,
    offset: Option<usize>,
) -> PyErr {
    error_builder(py)
        .and_then(|builder| builder.call1((message.as_ref(), code, offset)))
        .map_or_else(|err| err, PyErr::from_value)
}

pub(crate) fn codec_err_to_py(py: Python<'_>, err: &CodecError) -> PyErr {
    custom_codec_err(py, err.to_string(), err.code(), err.offset())
}

pub(crate) fn shift_codec_err_to_py(py: Python<'_>, err: &CodecError, base: usize) -> PyErr {
    if base == 0 {
        return codec_err_to_py(py, err);
    }
    let shifted_offset = err.offset().map(|off| base.saturating_add(off));
    let shifted = match *err {
        CodecError::NotShortestForm {
            argument,
            width,
            offset,
        } => CodecError::NotShortestForm {
            argument,
            width,
            offset: base.saturating_add(offset),
        },
        CodecError::IndefiniteLength { offset } => CodecError::IndefiniteLength {
            offset: base.saturating_add(offset),
        },
        CodecError::ReservedAdditionalInfo { info, offset } => CodecError::ReservedAdditionalInfo {
            info,
            offset: base.saturating_add(offset),
        },
        CodecError::TagRefused { tag, offset } => CodecError::TagRefused {
            tag,
            offset: base.saturating_add(offset),
        },
        CodecError::SimpleValueRefused { value, offset } => CodecError::SimpleValueRefused {
            value,
            offset: base.saturating_add(offset),
        },
        CodecError::FloatNotShortest { width, offset } => CodecError::FloatNotShortest {
            width,
            offset: base.saturating_add(offset),
        },
        CodecError::NonCanonicalNan { offset } => CodecError::NonCanonicalNan {
            offset: base.saturating_add(offset),
        },
        CodecError::MapKeyNotText { offset } => CodecError::MapKeyNotText {
            offset: base.saturating_add(offset),
        },
        CodecError::MapKeysNotSorted { offset } => CodecError::MapKeysNotSorted {
            offset: base.saturating_add(offset),
        },
        CodecError::DuplicateMapKey { offset } => CodecError::DuplicateMapKey {
            offset: base.saturating_add(offset),
        },
        CodecError::InvalidUtf8 { offset } => CodecError::InvalidUtf8 {
            offset: base.saturating_add(offset),
        },
        CodecError::Truncated {
            expected,
            actual,
            offset,
        } => CodecError::Truncated {
            expected,
            actual,
            offset: base.saturating_add(offset),
        },
        CodecError::UnexpectedKind {
            expected,
            actual,
            offset,
        } => CodecError::UnexpectedKind {
            expected,
            actual,
            offset: base.saturating_add(offset),
        },
        _ => return custom_codec_err(py, err.to_string(), err.code(), shifted_offset),
    };
    codec_err_to_py(py, &shifted)
}
