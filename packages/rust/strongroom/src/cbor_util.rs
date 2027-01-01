//! Internal zero-allocation CBOR validation and canonical map helpers.

use livery_cbor::{ItemKind, Reader, Value, Writer, canonical_key_cmp};

use crate::error::{FormatErrorKind, Result, StoreError};

/// Validate that `data` is a single complete deterministic CBOR item with zero trailing
/// bytes, performing zero heap allocations, and return a fresh [`Reader`] positioned at
/// byte 0.
#[inline]
pub(crate) fn validate_cbor<'a>(data: &'a [u8], where_ctx: &str) -> Result<Reader<'a>> {
    let mut check = Reader::new(data);
    check
        .skip()
        .map_err(|err| StoreError::invalid_cbor(where_ctx, err))?;
    check
        .finish()
        .map_err(|err| StoreError::invalid_cbor(where_ctx, err))?;
    Ok(Reader::new(data))
}

/// Read a raw 32-byte digest from an already-validated [`Reader`], mapping non-bytes or
/// wrong length to `invalid_digest`.
#[inline]
pub(crate) fn read_digest32(reader: &mut Reader<'_>, where_ctx: &str) -> Result<[u8; 32]> {
    if reader.peek_kind().ok() != Some(ItemKind::Bytes) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidDigest,
            format!("{where_ctx} must be a 32-byte digest"),
        ));
    }
    let bytes = reader
        .read_bytes()
        .map_err(|err| StoreError::invalid_cbor(where_ctx, err))?;
    <[u8; 32]>::try_from(bytes).map_err(|_| {
        StoreError::format(
            FormatErrorKind::InvalidDigest,
            format!("{where_ctx} must be 32 bytes (got {} bytes)", bytes.len()),
        )
    })
}

/// Read a non-negative `u64` from an already-validated [`Reader`], mapping non-int or
/// negative integers to `invalid_format`.
#[inline]
pub(crate) fn read_uint(reader: &mut Reader<'_>, where_ctx: &str) -> Result<u64> {
    if reader.peek_kind().ok() != Some(ItemKind::Int) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{where_ctx} must be a non-negative integer"),
        ));
    }
    reader.read_u64().map_err(|_| {
        StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{where_ctx} must be a non-negative integer fitting in u64"),
        )
    })
}

/// Read a positive `u64` (`>= 1`) from an already-validated [`Reader`], mapping non-int
/// or `<= 0` to `invalid_format`.
#[inline]
pub(crate) fn read_pos_uint(reader: &mut Reader<'_>, where_ctx: &str) -> Result<u64> {
    let v = read_uint(reader, where_ctx)?;
    if v == 0 {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{where_ctx} must be >= 1"),
        ));
    }
    Ok(v)
}

/// Read a UTF-8 string from an already-validated [`Reader`], requiring non-empty unless
/// `allow_empty` is `true`.
#[inline]
pub(crate) fn read_text<'a>(
    reader: &mut Reader<'a>,
    where_ctx: &str,
    allow_empty: bool,
) -> Result<&'a str> {
    if reader.peek_kind().ok() != Some(ItemKind::Text) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{where_ctx} must be a UTF-8 string"),
        ));
    }
    let s = reader
        .read_str()
        .map_err(|err| StoreError::invalid_cbor(where_ctx, err))?;
    if !allow_empty && s.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{where_ctx} must not be empty"),
        ));
    }
    Ok(s)
}

/// Start of the name of a record key that a reader may skip when it does not know it.
const SKIPPABLE_KEY_PREFIX: &str = "opt_";

/// Deal with the `key` that a record has and this version does not know: skip its value when
/// the name says that this is safe, else refuse the record (`spec/records.md`).
pub(crate) fn skip_unknown_key(key: &str, value: &mut Reader<'_>, where_ctx: &str) -> Result<()> {
    if !key.starts_with(SKIPPABLE_KEY_PREFIX) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidKey,
            format!("{where_ctx} has the key {key:?}, which this version does not know"),
        ));
    }
    value
        .skip()
        .map_err(|err| StoreError::invalid_cbor(where_ctx, err))
}

/// Sort string-keyed entries into canonical RFC 8949 section 4.2.1 CBOR map-key order.
pub(crate) fn sort_by_canonical_key<V>(entries: &mut [(&str, V)]) {
    entries.sort_by(|(a, _), (b, _)| canonical_key_cmp(a.as_bytes(), b.as_bytes()));
}

/// Extract a 32-byte raw digest from `Value::Bytes`, returning `None` for all other CBOR
/// items or byte lengths.
#[inline]
pub(crate) fn value_digest_32(v: &Value) -> Option<[u8; 32]> {
    match v {
        Value::Bytes(b) => <[u8; 32]>::try_from(b.as_slice()).ok(),
        _ => None,
    }
}

/// Encode a `Value` map or arbitrary `Value` via [`Writer`], panicking only if an
/// in-memory `Value` violates depth/integer bounds.
#[inline]
pub(crate) fn write_value_checked(
    writer: &mut Writer<'_>,
    value: &Value,
    where_ctx: &str,
) -> Result<()> {
    writer.write_value(value).map_err(|err| {
        StoreError::format(
            FormatErrorKind::InvalidCbor,
            format!("{where_ctx} failed deterministic CBOR encoding: {err}"),
        )
    })
}
