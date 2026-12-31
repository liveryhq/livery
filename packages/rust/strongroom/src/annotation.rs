//! Detached path-scoped Annotation codec (`SRA1`) and longest-prefix claim resolver
//! (`spec/annotation.md`).

use std::collections::BTreeMap;

use livery_cbor::{ItemKind, Value, Writer};
use unicode_normalization::is_nfc;

use crate::cbor_util::{read_digest32, sort_by_canonical_key, validate_cbor, write_value_checked};
use crate::digest::DIGEST_SIZE;
use crate::error::{FormatErrorKind, Result, StoreError};

/// 4-byte CBOR magic tag identifying an annotation object (`b"SRA1"`).
pub const MAGIC_ANNOTATION: &[u8; 4] = b"SRA1";

/// Validate a canonical relative path prefix (`""` or `"a/b"`).
pub fn validate_prefix(prefix: &str) -> Result<&str> {
    if prefix.is_empty() {
        return Ok(prefix);
    }
    if prefix.bytes().any(|b| b == 0) {
        return Err(StoreError::format(
            FormatErrorKind::ForbiddenChar,
            "annotation prefix contains NUL",
        ));
    }
    if !is_nfc(prefix) {
        return Err(StoreError::format(
            FormatErrorKind::NotNfc,
            format!("annotation prefix {prefix:?} is not in Unicode NFC"),
        ));
    }
    if prefix.starts_with('/') || prefix.ends_with('/') {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            format!("annotation prefix {prefix:?} starts or ends with '/'"),
        ));
    }
    for part in prefix.split('/') {
        if part.is_empty() || part == "." || part == ".." {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPath,
                format!("annotation prefix {prefix:?} has invalid segment {part:?}"),
            ));
        }
    }
    Ok(prefix)
}

/// One prefix-scoped claim map inside an `SRA1` [`Annotation`].
#[derive(Clone, Debug, PartialEq)]
pub struct AnnotationRule {
    prefix: String,
    claims: BTreeMap<String, Value>,
}

impl AnnotationRule {
    /// Construct and validate an [`AnnotationRule`].
    pub fn new(prefix: impl Into<String>, claims: BTreeMap<String, Value>) -> Result<Self> {
        let prefix = prefix.into();
        validate_prefix(&prefix)?;
        if claims.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::EmptyCollection,
                "annotation rule claims must be non-empty",
            ));
        }
        for key in claims.keys() {
            if key.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidKey,
                    "annotation claim keys must be non-empty strings",
                ));
            }
        }
        Ok(Self { prefix, claims })
    }

    /// Return the relative path prefix (`""` applies to the whole tree).
    #[inline]
    pub fn prefix(&self) -> &str {
        &self.prefix
    }

    /// Borrow the rule's claim map.
    #[inline]
    pub const fn claims(&self) -> &BTreeMap<String, Value> {
        &self.claims
    }
}

/// Detached path-scoped provenance/licence claims bound to a target tree digest (`SRA1`).
#[derive(Clone, Debug, PartialEq)]
pub struct Annotation {
    target: [u8; DIGEST_SIZE],
    rules: Vec<AnnotationRule>,
}

impl Annotation {
    /// Construct and validate an [`Annotation`] with rules strictly sorted by UTF-8
    /// `prefix`.
    pub fn new(target: [u8; DIGEST_SIZE], rules: Vec<AnnotationRule>) -> Result<Self> {
        let mut prev: Option<&[u8]> = None;
        for rule in &rules {
            let key = rule.prefix.as_bytes();
            if let Some(p) = prev
                && key <= p
            {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "annotation rules must be strictly sorted by UTF-8 prefix",
                ));
            }
            prev = Some(key);
        }
        Ok(Self { target, rules })
    }

    /// Borrow the 32-byte target tree/prolly digest.
    #[inline]
    pub const fn target(&self) -> &[u8; DIGEST_SIZE] {
        &self.target
    }

    /// Borrow the strictly sorted [`AnnotationRule`] slice.
    #[inline]
    pub fn rules(&self) -> &[AnnotationRule] {
        &self.rules
    }

    /// Encode this annotation as deterministic `SRA1` CBOR bytes.
    pub fn encode(&self) -> Result<Vec<u8>> {
        let mut out = Vec::with_capacity(64 + self.rules.len() * 48);
        let mut writer = Writer::new(&mut out);
        let mut err_slot: Option<StoreError> = None;
        writer
            .write_array(3, |arr| {
                arr.write_bytes(MAGIC_ANNOTATION)?;
                arr.write_bytes(&self.target)?;
                arr.write_array(self.rules.len() as u64, |r_arr| {
                    for rule in &self.rules {
                        r_arr.write_array(2, |pair| {
                            pair.write_str(&rule.prefix)?;
                            let mut claims: Vec<(&str, &Value)> =
                                rule.claims.iter().map(|(k, v)| (k.as_str(), v)).collect();
                            sort_by_canonical_key(&mut claims);
                            pair.write_map(claims.len() as u64, |map| {
                                for (k, v) in claims {
                                    map.write_entry(k, |vw| {
                                        match write_value_checked(vw, v, "annotation.claims") {
                                            Ok(()) => Ok(()),
                                            Err(e) => {
                                                err_slot = Some(e);
                                                vw.write_null()
                                            }
                                        }
                                    })?;
                                }
                                Ok(())
                            })
                        })?;
                    }
                    Ok(())
                })
            })
            .expect("annotation array");
        if let Some(err) = err_slot {
            return Err(err);
        }
        writer.finish().expect("annotation writer finish");
        Ok(out)
    }

    /// Decode and validate an `SRA1` annotation.
    pub fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "annotation")?;
        if reader.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "annotation must be a 3-element CBOR array",
            ));
        }
        let mut arr = reader.read_array().expect("validated annotation array");
        if arr.len() != 3 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "annotation must be a 3-element CBOR array",
            ));
        }
        let magic_elem = arr.item().expect("validated annotation magic");
        if magic_elem.peek_kind().ok() != Some(ItemKind::Bytes)
            || magic_elem.read_bytes().expect("validated annotation magic") != MAGIC_ANNOTATION
        {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "annotation magic tag must be b\"SRA1\"",
            ));
        }
        let target = read_digest32(
            arr.item().expect("validated annotation.target"),
            "annotation.target",
        )?;
        let rules_elem = arr.item().expect("validated annotation.rules");
        if rules_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "annotation.rules must be an array",
            ));
        }
        let mut r_arr = rules_elem
            .read_array()
            .expect("validated annotation.rules array");
        let mut rules = Vec::with_capacity(r_arr.bounded_capacity());
        while let Some(item) = r_arr.next_item().expect("validated annotation rule") {
            if item.peek_kind().ok() != Some(ItemKind::Array) {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "annotation rule must be [prefix, claims]",
                ));
            }
            let mut pair = item.read_array().expect("validated annotation rule pair");
            if pair.len() != 2 {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "annotation rule must be [prefix, claims]",
                ));
            }
            let p_elem = pair.item().expect("validated annotation rule prefix");
            if p_elem.peek_kind().ok() != Some(ItemKind::Text) {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    "annotation rule must be [str, map]",
                ));
            }
            let prefix = p_elem
                .read_str()
                .expect("validated annotation rule prefix")
                .to_owned();
            let c_elem = pair.item().expect("validated annotation rule claims");
            if c_elem.peek_kind().ok() != Some(ItemKind::Map) {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    "annotation rule must be [str, map]",
                ));
            }
            let mut c_map = c_elem.read_map().expect("validated annotation.claims map");
            let mut claims = BTreeMap::new();
            while let Some((k, v)) = c_map.next_entry().expect("validated annotation claim") {
                let val = v.read_value().expect("validated annotation claim value");
                claims.insert(k.to_owned(), val);
            }
            c_map.finish().expect("validated annotation.claims finish");
            pair.finish().expect("validated annotation rule finish");
            rules.push(AnnotationRule::new(prefix, claims)?);
        }
        r_arr.finish().expect("validated annotation.rules finish");
        arr.finish().expect("validated annotation array finish");
        reader.finish().expect("validated annotation reader finish");

        Self::new(target, rules)
    }
}

/// Resolve longest-prefix per-key claims covering `rel_path`.
///
/// Because `annotation.rules()` are strictly sorted by UTF-8 `prefix`, every ancestor
/// prefix (`""`, `"src"`, `"src/vendor"`) appears before its longer descendants, so
/// iterating in order naturally applies more specific overrides last.
pub fn resolve_annotation_claims(
    annotation: &Annotation,
    rel_path: &str,
) -> Result<BTreeMap<String, Value>> {
    validate_prefix(rel_path)?;
    let mut resolved = BTreeMap::new();
    for rule in annotation.rules() {
        let p = rule.prefix();
        let matches = p.is_empty()
            || rel_path == p
            || (rel_path.len() > p.len()
                && rel_path.starts_with(p)
                && rel_path.as_bytes()[p.len()] == b'/');
        if matches {
            for (k, v) in rule.claims() {
                resolved.insert(k.clone(), v.clone());
            }
        }
    }
    Ok(resolved)
}
