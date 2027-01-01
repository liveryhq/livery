//! Version object codec (`SRV1`, `spec/version.md`).

use std::collections::{BTreeMap, HashSet};

use livery_cbor::{ItemKind, Value, Writer};

use crate::cbor_util::{read_digest32, sort_by_canonical_key, validate_cbor, write_value_checked};
use crate::digest::DIGEST_SIZE;
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::{Profile, validate_name};

/// 4-byte CBOR magic tag identifying a version object (`b"SRV1"`).
pub const MAGIC_VERSION: &[u8; 4] = b"SRV1";

/// Version object (`SRV1`) pointing at a root tree/prolly node, parent DAG, named
/// attachments, optional receipt digest, and ordered metadata headers.
#[derive(Clone, Debug, PartialEq)]
pub struct Version {
    tree: [u8; DIGEST_SIZE],
    parents: Vec<[u8; DIGEST_SIZE]>,
    attachments: BTreeMap<String, [u8; DIGEST_SIZE]>,
    receipt: Option<[u8; DIGEST_SIZE]>,
    headers: Vec<(String, Value)>,
}

impl Version {
    /// Construct and validate a [`Version`].
    pub fn new(
        tree: [u8; DIGEST_SIZE],
        parents: Vec<[u8; DIGEST_SIZE]>,
        attachments: BTreeMap<String, [u8; DIGEST_SIZE]>,
        receipt: Option<[u8; DIGEST_SIZE]>,
        headers: Vec<(String, Value)>,
    ) -> Result<Self> {
        let mut seen_parents = HashSet::with_capacity(parents.len());
        for parent in &parents {
            if !seen_parents.insert(*parent) {
                return Err(StoreError::format(
                    FormatErrorKind::DuplicateEntry,
                    "version.parents contains duplicate digest",
                ));
            }
        }
        for name in attachments.keys() {
            validate_name(name, Profile::Permissive)?;
        }
        for (key, _) in &headers {
            if key.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidKey,
                    "version.headers keys must be non-empty strings",
                ));
            }
        }
        Ok(Self {
            tree,
            parents,
            attachments,
            receipt,
            headers,
        })
    }

    /// Borrow the 32-byte root tree/prolly digest.
    #[inline]
    pub const fn tree(&self) -> &[u8; DIGEST_SIZE] {
        &self.tree
    }

    /// Borrow parent `SRV1` digests in declared order.
    #[inline]
    pub fn parents(&self) -> &[[u8; DIGEST_SIZE]] {
        &self.parents
    }

    /// Borrow named attachment digests (such as `"ref_meta"`).
    #[inline]
    pub const fn attachments(&self) -> &BTreeMap<String, [u8; DIGEST_SIZE]> {
        &self.attachments
    }

    /// Return optional 32-byte receipt digest.
    #[inline]
    pub const fn receipt(&self) -> Option<&[u8; DIGEST_SIZE]> {
        self.receipt.as_ref()
    }

    /// Borrow ordered `(key, value)` version headers.
    #[inline]
    pub fn headers(&self) -> &[(String, Value)] {
        &self.headers
    }

    /// Encode this version as deterministic `SRV1` CBOR bytes.
    pub fn encode(&self) -> Result<Vec<u8>> {
        let mut out = Vec::with_capacity(128 + self.parents.len() * 34);
        let mut writer = Writer::new(&mut out);
        let mut err_slot: Option<StoreError> = None;
        writer
            .write_array(6, |arr| {
                arr.write_bytes(MAGIC_VERSION)?;
                arr.write_bytes(&self.tree)?;
                arr.write_array(self.parents.len() as u64, |p_arr| {
                    for p in &self.parents {
                        p_arr.write_bytes(p)?;
                    }
                    Ok(())
                })?;
                let mut pairs: Vec<(&str, &[u8; DIGEST_SIZE])> = self
                    .attachments
                    .iter()
                    .map(|(k, v)| (k.as_str(), v))
                    .collect();
                sort_by_canonical_key(&mut pairs);
                arr.write_map(pairs.len() as u64, |map| {
                    for (k, v) in pairs {
                        map.write_bytes(k, v)?;
                    }
                    Ok(())
                })?;
                match &self.receipt {
                    Some(r) => arr.write_bytes(r)?,
                    None => arr.write_null()?,
                }
                arr.write_array(self.headers.len() as u64, |h_arr| {
                    for (k, v) in &self.headers {
                        h_arr.write_array(2, |pair| {
                            pair.write_str(k)?;
                            pair.write_item(|vw| {
                                match write_value_checked(vw, v, "version.headers") {
                                    Ok(()) => Ok(()),
                                    Err(e) => {
                                        err_slot = Some(e);
                                        vw.write_null()
                                    }
                                }
                            })
                        })?;
                    }
                    Ok(())
                })
            })
            .expect("version array");
        if let Some(err) = err_slot {
            return Err(err);
        }
        writer.finish().expect("version writer finish");
        Ok(out)
    }

    /// Decode and validate an `SRV1` version object.
    pub fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "version")?;
        if reader.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "version must be a 6-element CBOR array",
            ));
        }
        let mut arr = reader.read_array().expect("validated version array");
        if arr.len() != 6 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "version must be a 6-element CBOR array",
            ));
        }
        let magic_elem = arr.item().expect("validated version magic");
        if magic_elem.peek_kind().ok() != Some(ItemKind::Bytes)
            || magic_elem.read_bytes().expect("validated version magic") != MAGIC_VERSION
        {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "version magic tag must be b\"SRV1\"",
            ));
        }
        let tree = read_digest32(arr.item().expect("version.tree"), "version.tree")?;

        let parents_elem = arr.item().expect("version.parents");
        if parents_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "version.parents must be an array",
            ));
        }
        let mut p_arr = parents_elem
            .read_array()
            .expect("validated version.parents");
        let mut parents = Vec::with_capacity(p_arr.bounded_capacity());
        while let Some(item) = p_arr.next_item().expect("validated version.parents item") {
            parents.push(read_digest32(item, "version.parents[]")?);
        }
        p_arr.finish().expect("validated version.parents finish");

        let att_elem = arr.item().expect("version.attachments");
        if att_elem.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "version.attachments must be a CBOR map",
            ));
        }
        let mut att_map = att_elem.read_map().expect("validated version.attachments");
        let mut attachments = BTreeMap::new();
        while let Some((k, v)) = att_map
            .next_entry()
            .expect("validated version.attachments entry")
        {
            let d = read_digest32(v, "version.attachments[]")?;
            attachments.insert(k.to_owned(), d);
        }
        att_map
            .finish()
            .expect("validated version.attachments finish");

        let rec_elem = arr.item().expect("version.receipt");
        let receipt = if rec_elem.peek_kind().ok() == Some(ItemKind::Null) {
            rec_elem.read_null().expect("validated version.receipt");
            None
        } else {
            Some(read_digest32(rec_elem, "version.receipt")?)
        };

        let hdr_elem = arr.item().expect("version.headers");
        if hdr_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "version.headers must be an array",
            ));
        }
        let mut h_arr = hdr_elem.read_array().expect("validated version.headers");
        let mut headers = Vec::with_capacity(h_arr.bounded_capacity());
        while let Some(item) = h_arr.next_item().expect("validated version.headers item") {
            if item.peek_kind().ok() != Some(ItemKind::Array) {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "version header entry must be [str, value]",
                ));
            }
            let mut pair = item.read_array().expect("validated version header pair");
            if pair.len() != 2 {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "version header entry must be [str, value]",
                ));
            }
            let k_elem = pair.item().expect("validated version header key");
            if k_elem.peek_kind().ok() != Some(ItemKind::Text) {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "version header entry must be [str, value]",
                ));
            }
            let k = k_elem
                .read_str()
                .expect("validated version header key")
                .to_owned();
            let v = pair
                .item()
                .expect("validated version header val")
                .read_value()
                .expect("validated version header val");
            pair.finish().expect("validated version header pair finish");
            headers.push((k, v));
        }
        h_arr.finish().expect("validated version.headers finish");
        arr.finish().expect("validated version array finish");
        reader.finish().expect("validated version reader finish");

        Self::new(tree, parents, attachments, receipt, headers)
    }
}
