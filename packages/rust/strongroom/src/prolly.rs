//! Prolly tree node codec (`SRP1`), rolling-hash boundary predicate, uniform
//! `MapKind::Refs` candidate codec, and zero-allocation borrowed [`ProllyNodeRef`]
//! (`spec/prolly.md`).

use std::collections::BTreeMap;
use std::fmt;

use livery_cbor::{ItemKind, Reader, Value, Writer};

use crate::cbor_util::{
    read_digest32, read_uint, sort_by_canonical_key, validate_cbor, write_value_checked,
};
use crate::digest::{DIGEST_SIZE, crc32_ieee};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::Profile;
use crate::nfc::is_nfc;
use crate::tree::validate_prolly_directory_entry_raw;

/// 4-byte CBOR magic tag identifying a prolly tree node (`b"SRP1"`).
pub const MAGIC_PROLLY: &[u8; 4] = b"SRP1";
/// Maximum internal prolly tree level (`255`).
pub(crate) const MAX_PROLLY_LEVEL: u8 = 255;
/// Default rolling-hash boundary mask (`0x3F`, average fanout `64`).
pub(crate) const DEFAULT_BOUNDARY_MASK: u32 = 0x3F;

/// Map kind discriminant (`0..=3`) stored inside every `SRP1` prolly node.
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[repr(u8)]
#[non_exhaustive]
pub enum MapKind {
    /// Generic sorted map (`bstr -> any`, `0`).
    Generic = 0,
    /// Large directory (`name_utf8 -> tree entry tail`, `1`).
    Directory = 1,
    /// Ref namespace (`ref_key_utf8 -> [+ [digest, ?meta]]`, `2`).
    Refs = 2,
    /// Blob map (`bstr -> 32-byte object digest`, `3`).
    BlobMap = 3,
}

impl MapKind {
    /// Convert a wire integer (`0..=3`) into a [`MapKind`].
    pub fn from_u64(raw: u64) -> Result<Self> {
        match raw {
            0 => Ok(Self::Generic),
            1 => Ok(Self::Directory),
            2 => Ok(Self::Refs),
            3 => Ok(Self::BlobMap),
            _ => Err(StoreError::format(
                FormatErrorKind::UnknownKind,
                format!("unknown prolly map_kind {raw}"),
            )),
        }
    }

    /// Return the wire integer (`0..=3`).
    #[inline]
    pub const fn to_u8(self) -> u8 {
        self as u8
    }

    /// Return the lowercase diagnostic name.
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Generic => "generic",
            Self::Directory => "directory",
            Self::Refs => "refs",
            Self::BlobMap => "blob_map",
        }
    }
}

impl fmt::Display for MapKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[inline]
pub(crate) const fn prolly_key_hash(key: &[u8]) -> u32 {
    let mut h = crc32_ieee(key);
    h ^= h >> 16;
    h = h.wrapping_mul(0x85EB_CA6B);
    h ^= h >> 13;
    h = h.wrapping_mul(0xC2B2_AE35);
    h ^= h >> 16;
    h
}

#[inline]
pub(crate) const fn is_prolly_boundary_hash(level: u8, h: u32, mask: u32) -> bool {
    if level == MAX_PROLLY_LEVEL || mask == 0 {
        return false;
    }
    let bits = 32 - mask.leading_zeros();
    let shift = (level as u32 + 1).saturating_mul(bits);
    if shift > 32 {
        return false;
    }
    let level_mask = if shift == 32 {
        u32::MAX
    } else {
        (1u32 << shift) - 1
    };
    (h & level_mask) == 0
}

/// Pure hierarchical `(level, key)` rolling-hash boundary predicate (IEEE CRC-32 +
/// Murmur3 `fmix32` with nested power-of-two bitmasks).
///
/// Every boundary at `level = L` (`L >= 1`) is also a boundary at all levels `0..L`.
#[inline]
pub const fn is_prolly_boundary(level: u8, key: &[u8], mask: u32) -> bool {
    if level == MAX_PROLLY_LEVEL || mask == 0 {
        return false;
    }
    let bits = 32 - mask.leading_zeros();
    let shift = (level as u32 + 1).saturating_mul(bits);
    if shift > 32 {
        return false;
    }
    is_prolly_boundary_hash(level, prolly_key_hash(key), mask)
}

/// Validate a UTF-8 ref namespace key (`a/b/c`, NFC, no empty, `.`, `..`, or NUL
/// segments).
pub(crate) fn validate_ref_key(key: &[u8]) -> Result<&str> {
    let text = std::str::from_utf8(key).map_err(|err| {
        StoreError::format(
            FormatErrorKind::InvalidUtf8,
            format!("ref key is not UTF-8: {err}"),
        )
    })?;
    if text.is_empty() || text.bytes().any(|b| b == 0) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            "ref key is empty or contains NUL",
        ));
    }
    if !is_nfc(text) {
        return Err(StoreError::format(
            FormatErrorKind::NotNfc,
            format!("ref key {text:?} is not in Unicode NFC"),
        ));
    }
    if text.starts_with('/') || text.ends_with('/') {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            format!("ref key {text:?} starts or ends with '/'"),
        ));
    }
    for part in text.split('/') {
        if part.is_empty() || part == "." || part == ".." {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPath,
                format!("ref key {text:?} contains invalid segment {part:?}"),
            ));
        }
    }
    Ok(text)
}

/// One metadata-preserving candidate `[digest: bstr(32), ?meta: non_empty_map]` stored inside
/// a `MapKind::Refs` (`map_kind = 2`) leaf entry.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct RawRefCandidate {
    pub(crate) target: [u8; DIGEST_SIZE],
    pub(crate) meta: BTreeMap<String, Value>,
}

impl RawRefCandidate {
    pub(crate) fn encode_cbor(&self) -> Result<Vec<u8>> {
        for k in self.meta.keys() {
            if k.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidKey,
                    "ref candidate metadata key must not be empty",
                ));
            }
        }
        let mut out = Vec::with_capacity(40 + self.meta.len() * 16);
        let mut writer = Writer::new(&mut out);
        let mut err_slot: Option<StoreError> = None;
        let len = if self.meta.is_empty() { 1 } else { 2 };
        writer
            .write_array(len, |arr| {
                arr.write_bytes(&self.target)?;
                if !self.meta.is_empty() {
                    let mut pairs: Vec<(&str, &Value)> =
                        self.meta.iter().map(|(k, v)| (k.as_str(), v)).collect();
                    sort_by_canonical_key(&mut pairs);
                    arr.write_map(pairs.len() as u64, |map| {
                        for (k, v) in pairs {
                            map.write_entry(k, |vw| {
                                match write_value_checked(vw, v, "ref candidate meta") {
                                    Ok(()) => Ok(()),
                                    Err(e) => {
                                        err_slot = Some(e);
                                        vw.write_null()
                                    }
                                }
                            })?;
                        }
                        Ok(())
                    })?;
                }
                Ok(())
            })
            .expect("ref candidate array");
        if let Some(err) = err_slot {
            return Err(err);
        }
        writer.finish().expect("ref candidate finish");
        Ok(out)
    }
}

/// Canonicalize (sort + deduplicate by canonical CBOR encoding) a non-empty list of
/// [`RawRefCandidate`]s and encode them as a deterministic CBOR `Array` (`[+ [digest, ?meta]]`).
pub(crate) fn encode_ref_candidates_bytes(candidates: &[RawRefCandidate]) -> Result<Vec<u8>> {
    if candidates.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::EmptyCollection,
            "ref value must contain at least one candidate",
        ));
    }
    let mut encoded_items: Vec<Vec<u8>> = Vec::with_capacity(candidates.len());
    for cand in candidates {
        encoded_items.push(cand.encode_cbor()?);
    }
    encoded_items.sort();
    encoded_items.dedup();

    let mut out = Vec::with_capacity(8 + encoded_items.iter().map(Vec::len).sum::<usize>());
    let mut writer = Writer::new(&mut out);
    writer
        .write_array(encoded_items.len() as u64, |arr| {
            for item in &encoded_items {
                arr.write_item(|w| w.write_raw(item))?;
            }
            Ok(())
        })
        .expect("ref candidates array");
    writer.finish().expect("ref candidates finish");
    Ok(out)
}

pub(crate) fn encode_ref_candidates_value(candidates: &[RawRefCandidate]) -> Result<Value> {
    let bytes = encode_ref_candidates_bytes(candidates)?;
    Ok(livery_cbor::decode(&bytes).expect("canonical ref candidates decode"))
}

/// Validate a `MapKind::Refs` value slice (`[+ [digest: bstr(32), ?meta: non_empty_map]]`)
/// in zero unnecessary allocations.
pub(crate) fn validate_ref_candidates_raw(raw_value: &[u8]) -> Result<()> {
    let mut r = Reader::new(raw_value);
    if r.peek_kind().ok() != Some(ItemKind::Array) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            "ref prolly value must be a non-empty array of [digest, ?meta] candidates",
        ));
    }
    let mut outer = r.read_array().expect("validated ref outer array");
    if outer.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::EmptyCollection,
            "ref candidate list must not be empty",
        ));
    }
    let mut prev_raw: Option<&[u8]> = None;
    while let Some(cand_elem) = outer.next_item().expect("validated ref candidate slot") {
        let cand_raw = cand_elem.read_raw().expect("validated ref candidate raw");
        if let Some(prev) = prev_raw
            && cand_raw <= prev
        {
            return Err(StoreError::format(
                FormatErrorKind::UnsortedEntries,
                "ref candidates must be strictly sorted and unique in canonical CBOR order",
            ));
        }
        let mut cr = Reader::new(cand_raw);
        if cr.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "ref candidate must be [digest] or [digest, meta]",
            ));
        }
        let mut carr = cr.read_array().expect("validated candidate array");
        let arity = carr.len();
        if arity != 1 && arity != 2 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "ref candidate must be [digest] or [digest, meta]",
            ));
        }
        let _ = read_digest32(
            carr.item().expect("candidate digest"),
            "ref candidate digest",
        )?;
        if arity == 2 {
            let meta_elem = carr.item().expect("candidate meta");
            if meta_elem.peek_kind().ok() != Some(ItemKind::Map) {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    "ref candidate metadata must be a non-empty CBOR map",
                ));
            }
            let mut map = meta_elem.read_map().expect("validated candidate meta map");
            if map.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::EmptyCollection,
                    "ref candidate metadata map must be non-empty when present",
                ));
            }
            while let Some((k, v)) = map.next_entry().expect("validated candidate meta entry") {
                if k.is_empty() {
                    return Err(StoreError::format(
                        FormatErrorKind::InvalidKey,
                        "ref candidate metadata key must not be empty",
                    ));
                }
                v.skip().expect("validated candidate meta value");
            }
            map.finish().expect("validated candidate meta finish");
        }
        carr.finish().expect("validated candidate finish");
        prev_raw = Some(cand_raw);
    }
    outer.finish().expect("validated ref outer finish");
    Ok(())
}

/// Decode a validated `MapKind::Refs` value slice into owned [`RawRefCandidate`] items.
pub(crate) fn decode_ref_candidates_raw(raw_value: &[u8]) -> Result<Vec<RawRefCandidate>> {
    validate_ref_candidates_raw(raw_value)?;
    let mut r = Reader::new(raw_value);
    let mut outer = r.read_array().expect("validated ref outer array");
    let mut out = Vec::with_capacity(outer.bounded_capacity());
    while let Some(cand_elem) = outer.next_item().expect("validated ref candidate") {
        let mut carr = cand_elem.read_array().expect("validated candidate array");
        let arity = carr.len();
        let target = *carr
            .item()
            .expect("digest")
            .read_byte_array::<DIGEST_SIZE>()
            .expect("validated 32-byte digest");
        let mut meta = BTreeMap::new();
        if arity == 2 {
            let mut map = carr
                .item()
                .expect("meta")
                .read_map()
                .expect("validated meta map");
            while let Some((k, v)) = map.next_entry().expect("validated meta entry") {
                let val = v.read_value().expect("validated meta value");
                meta.insert(k.to_owned(), val);
            }
            map.finish().expect("validated meta finish");
        }
        carr.finish().expect("validated candidate finish");
        out.push(RawRefCandidate { target, meta });
    }
    outer.finish().expect("validated outer finish");
    Ok(out)
}

fn validate_leaf_entry_raw(map_kind: MapKind, key: &[u8], raw_value: &[u8]) -> Result<()> {
    match map_kind {
        MapKind::Generic => Ok(()),
        MapKind::Directory => {
            validate_prolly_directory_entry_raw(key, raw_value, Profile::Permissive)
        }
        MapKind::Refs => {
            validate_ref_key(key)?;
            validate_ref_candidates_raw(raw_value)
        }
        MapKind::BlobMap => {
            let mut r = Reader::new(raw_value);
            let _ = read_digest32(&mut r, "blob-map prolly value")?;
            Ok(())
        }
    }
}

/// Internal node pointer carrying aggregate subtree entry count and byte size.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) struct ProllyChild {
    max_key: Vec<u8>,
    child: [u8; DIGEST_SIZE],
    subtree_count: u64,
    subtree_bytes: u64,
}

impl ProllyChild {
    /// Construct and validate a [`ProllyChild`].
    pub(crate) fn new(
        max_key: Vec<u8>,
        child: [u8; DIGEST_SIZE],
        subtree_count: u64,
        subtree_bytes: u64,
    ) -> Result<Self> {
        if subtree_count < 1 {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                "prolly child subtree_count must be >= 1",
            ));
        }
        Ok(Self {
            max_key,
            child,
            subtree_count,
            subtree_bytes,
        })
    }

    /// Borrow `max_key` (largest key present in `child`).
    #[inline]
    pub(crate) fn max_key(&self) -> &[u8] {
        &self.max_key
    }

    /// Borrow the 32-byte `child` node digest.
    #[inline]
    pub(crate) const fn child(&self) -> &[u8; DIGEST_SIZE] {
        &self.child
    }

    /// Return aggregate entry count across `child`'s subtree (`>= 1`).
    #[inline]
    pub(crate) const fn subtree_count(&self) -> u64 {
        self.subtree_count
    }

    /// Return aggregate byte total across `child`'s subtree.
    #[inline]
    pub(crate) const fn subtree_bytes(&self) -> u64 {
        self.subtree_bytes
    }
}

/// Owned level-0 `SRP1` leaf node holding strictly sorted `(key, value)` pairs.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ProllyLeaf {
    map_kind: MapKind,
    entries: Vec<(Vec<u8>, Value)>,
}

impl ProllyLeaf {
    /// Construct and validate a [`ProllyLeaf`].
    pub(crate) fn new(map_kind: MapKind, entries: Vec<(Vec<u8>, Value)>) -> Result<Self> {
        let mut prev: Option<&[u8]> = None;
        for (key, value) in &entries {
            if let Some(p) = prev
                && key.as_slice() <= p
            {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "prolly leaf keys must be strictly increasing",
                ));
            }
            if map_kind != MapKind::Generic {
                let encoded = livery_cbor::encode(value).map_err(|err| {
                    StoreError::format(
                        FormatErrorKind::InvalidCbor,
                        format!("prolly leaf value failed CBOR encoding: {err}"),
                    )
                })?;
                validate_leaf_entry_raw(map_kind, key, &encoded)?;
            }
            prev = Some(key.as_slice());
        }
        Ok(Self { map_kind, entries })
    }

    /// Return the leaf's [`MapKind`].
    #[inline]
    pub(crate) const fn map_kind(&self) -> MapKind {
        self.map_kind
    }

    /// Return the leaf level (`0`).
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) const fn level(&self) -> u8 {
        0
    }

    /// Return the sorted `(key, value)` entries.
    #[inline]
    pub(crate) fn entries(&self) -> &[(Vec<u8>, Value)] {
        &self.entries
    }

    /// Encode this leaf node as deterministic `SRP1` CBOR bytes.
    pub(crate) fn encode(&self) -> Result<Vec<u8>> {
        let mut out = Vec::with_capacity(32 + self.entries.len() * 48);
        let mut writer = Writer::new(&mut out);
        let mut err_slot: Option<StoreError> = None;
        writer
            .write_array(4, |arr| {
                arr.write_bytes(MAGIC_PROLLY)?;
                arr.write_u64(u64::from(self.map_kind.to_u8()))?;
                arr.write_u64(0)?;
                arr.write_array(self.entries.len() as u64, |e_arr| {
                    for (k, v) in &self.entries {
                        e_arr.write_array(2, |pair| {
                            pair.write_bytes(k)?;
                            pair.write_item(|vw| {
                                match write_value_checked(vw, v, "prolly leaf value") {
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
            .expect("prolly leaf array");
        if let Some(err) = err_slot {
            return Err(err);
        }
        writer.finish().expect("prolly leaf writer finish");
        Ok(out)
    }
}

/// Owned internal `SRP1` node (`level` in `1..=255`) holding sorted child pointers.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) struct ProllyInternal {
    map_kind: MapKind,
    level: u8,
    children: Vec<ProllyChild>,
}

impl ProllyInternal {
    /// Construct and validate a [`ProllyInternal`].
    pub(crate) fn new(map_kind: MapKind, level: u8, children: Vec<ProllyChild>) -> Result<Self> {
        if level == 0 {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                "prolly internal level must be in 1..=255",
            ));
        }
        if children.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::EmptyCollection,
                "prolly internal node must have at least one child",
            ));
        }
        let mut prev: Option<&[u8]> = None;
        for child in &children {
            if let Some(p) = prev
                && child.max_key() <= p
            {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "prolly child max_key values must be strictly increasing",
                ));
            }
            prev = Some(child.max_key());
        }
        Ok(Self {
            map_kind,
            level,
            children,
        })
    }

    /// Return the node's [`MapKind`].
    #[inline]
    pub(crate) const fn map_kind(&self) -> MapKind {
        self.map_kind
    }

    /// Return the node's level (`1..=255`).
    #[inline]
    pub(crate) const fn level(&self) -> u8 {
        self.level
    }

    /// Return the sorted child pointers.
    #[inline]
    pub(crate) fn children(&self) -> &[ProllyChild] {
        &self.children
    }

    /// Encode this internal node as deterministic `SRP1` CBOR bytes.
    pub(crate) fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(32 + self.children.len() * 64);
        let mut writer = Writer::new(&mut out);
        writer
            .write_array(4, |arr| {
                arr.write_bytes(MAGIC_PROLLY)?;
                arr.write_u64(u64::from(self.map_kind.to_u8()))?;
                arr.write_u64(u64::from(self.level))?;
                arr.write_array(self.children.len() as u64, |c_arr| {
                    for child in &self.children {
                        c_arr.write_array(4, |row| {
                            row.write_bytes(child.max_key())?;
                            row.write_bytes(child.child())?;
                            row.write_u64(child.subtree_count())?;
                            row.write_u64(child.subtree_bytes())
                        })?;
                    }
                    Ok(())
                })
            })
            .expect("prolly internal array");
        writer.finish().expect("prolly internal writer finish");
        out
    }
}

/// Decoded owned `SRP1` prolly node (leaf or internal).
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum ProllyNode {
    /// Level-0 leaf node.
    Leaf(ProllyLeaf),
    /// Level `1..=255` internal node.
    Internal(ProllyInternal),
}

impl ProllyNode {
    /// Return the node's [`MapKind`].
    #[inline]
    pub(crate) const fn map_kind(&self) -> MapKind {
        match self {
            Self::Leaf(leaf) => leaf.map_kind(),
            Self::Internal(internal) => internal.map_kind(),
        }
    }

    /// Return the node's level (`0` for leaf, `1..=255` for internal).
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) const fn level(&self) -> u8 {
        match self {
            Self::Leaf(_) => 0,
            Self::Internal(internal) => internal.level(),
        }
    }

    /// Encode this node as deterministic `SRP1` CBOR bytes.
    #[cfg(all(test, feature = "fs"))]
    pub(crate) fn encode(&self) -> Result<Vec<u8>> {
        match self {
            Self::Leaf(leaf) => leaf.encode(),
            Self::Internal(internal) => Ok(internal.encode()),
        }
    }
}

/// Decode and validate an `SRP1` leaf or internal node into an owned [`ProllyNode`].
pub(crate) fn decode_prolly_node(data: &[u8]) -> Result<ProllyNode> {
    Ok(ProllyNodeRef::new(data)?.to_node())
}

/// Copy the already validated node bytes in `view` into an owned [`ProllyNode`].
fn own_validated_node(view: &ProllyNodeRef<'_>) -> ProllyNode {
    let data = view.data;
    let map_kind = view.map_kind();
    let level = view.level();
    let mut reader = Reader::new(data);
    let mut arr = reader.read_array().expect("validated prolly node array");
    let _ = arr.item().expect("validated magic").read_bytes();
    let _ = arr.item().expect("validated map_kind").read_u64();
    let _ = arr.item().expect("validated level").read_u64();
    let mut p_arr = arr
        .item()
        .expect("validated payload")
        .read_array()
        .expect("validated payload array");

    if level == 0 {
        let mut entries = Vec::with_capacity(p_arr.bounded_capacity());
        while let Some(item) = p_arr.next_item().expect("validated leaf item") {
            let mut pair = item.read_array().expect("validated leaf pair");
            let key = pair
                .item()
                .expect("validated leaf key")
                .read_bytes()
                .expect("validated leaf key bytes")
                .to_vec();
            let val = pair
                .item()
                .expect("validated leaf value")
                .read_value()
                .expect("validated leaf cbor value");
            pair.finish().expect("validated leaf pair finish");
            entries.push((key, val));
        }
        p_arr.finish().expect("validated leaf payload finish");
        return ProllyNode::Leaf(ProllyLeaf { map_kind, entries });
    }

    let mut children = Vec::with_capacity(p_arr.bounded_capacity());
    while let Some(item) = p_arr.next_item().expect("validated internal item") {
        let mut row = item.read_array().expect("validated child row");
        let max_key = row
            .item()
            .expect("validated max_key")
            .read_bytes()
            .expect("validated max_key bytes")
            .to_vec();
        let child = *row
            .item()
            .expect("validated child digest")
            .read_byte_array::<DIGEST_SIZE>()
            .expect("validated 32-byte child digest");
        let count = row
            .item()
            .expect("validated count")
            .read_u64()
            .expect("validated u64 count");
        let bytes = row
            .item()
            .expect("validated bytes")
            .read_u64()
            .expect("validated u64 bytes");
        row.finish().expect("validated child row finish");
        children.push(ProllyChild {
            max_key,
            child,
            subtree_count: count,
            subtree_bytes: bytes,
        });
    }
    p_arr.finish().expect("validated internal payload finish");
    ProllyNode::Internal(ProllyInternal {
        map_kind,
        level,
        children,
    })
}

/// Zero-copy borrowed internal child pointer inside a [`ProllyNodeRef`].
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub struct ProllyChildRef<'a> {
    /// Largest key stored inside `child`.
    pub max_key: &'a [u8],
    /// 32-byte digest of the child `SRP1` node.
    pub child: &'a [u8; DIGEST_SIZE],
    /// Aggregate entry count across `child`'s subtree.
    pub subtree_count: u64,
    /// Aggregate byte count across `child`'s subtree.
    pub subtree_bytes: u64,
}

#[inline]
fn decode_leaf_pair_at(slice: &[u8]) -> (&[u8], &[u8], usize) {
    let mut r = Reader::new(slice);
    let raw_item = r.read_raw().expect("validated leaf pair");
    let consumed = raw_item.len();
    let mut pr = Reader::new(raw_item);
    let mut pair = pr.read_array().expect("validated 2-elem pair");
    let k = pair.item().expect("key").read_bytes().expect("key bytes");
    let v = pair.item().expect("val").read_raw().expect("val raw");
    (k, v, consumed)
}

#[inline]
fn decode_child_row_at(slice: &[u8]) -> (ProllyChildRef<'_>, usize) {
    let mut r = Reader::new(slice);
    let raw_item = r.read_raw().expect("validated child row");
    let consumed = raw_item.len();
    let mut cr = Reader::new(raw_item);
    let mut row = cr.read_array().expect("validated 4-elem child");
    let max_key = row
        .item()
        .expect("max_key")
        .read_bytes()
        .expect("max_key bytes");
    let child = row
        .item()
        .expect("child")
        .read_byte_array::<DIGEST_SIZE>()
        .expect("32-byte child digest");
    let subtree_count = row
        .item()
        .expect("subtree_count")
        .read_u64()
        .expect("u64 count");
    let subtree_bytes = row
        .item()
        .expect("subtree_bytes")
        .read_u64()
        .expect("u64 bytes");
    (
        ProllyChildRef {
            max_key,
            child,
            subtree_count,
            subtree_bytes,
        },
        consumed,
    )
}

/// Zero-allocation forward iterator over `(key, raw_cbor_value)` pairs in a level-0
/// [`ProllyNodeRef`].
#[derive(Copy, Clone, Debug)]
pub struct ProllyLeafIter<'a> {
    slice: &'a [u8],
    remaining: usize,
}

impl<'a> Iterator for ProllyLeafIter<'a> {
    type Item = (&'a [u8], &'a [u8]);

    fn next(&mut self) -> Option<Self::Item> {
        if self.remaining == 0 {
            return None;
        }
        let (k, v, consumed) = decode_leaf_pair_at(self.slice);
        self.slice = &self.slice[consumed..];
        self.remaining -= 1;
        Some((k, v))
    }

    fn size_hint(&self) -> (usize, Option<usize>) {
        (self.remaining, Some(self.remaining))
    }
}

impl ExactSizeIterator for ProllyLeafIter<'_> {}

/// Zero-allocation forward iterator over [`ProllyChildRef`] rows in an internal
/// [`ProllyNodeRef`].
#[derive(Copy, Clone, Debug)]
pub struct ProllyChildrenIter<'a> {
    slice: &'a [u8],
    remaining: usize,
}

impl<'a> Iterator for ProllyChildrenIter<'a> {
    type Item = ProllyChildRef<'a>;

    fn next(&mut self) -> Option<Self::Item> {
        if self.remaining == 0 {
            return None;
        }
        let (child, consumed) = decode_child_row_at(self.slice);
        self.slice = &self.slice[consumed..];
        self.remaining -= 1;
        Some(child)
    }

    fn size_hint(&self) -> (usize, Option<usize>) {
        (self.remaining, Some(self.remaining))
    }
}

impl ExactSizeIterator for ProllyChildrenIter<'_> {}

/// Zero-copy, zero-heap-allocation borrowed view over an encoded `SRP1` prolly node
/// slice `&'a [u8]` using sequential CBOR scanning with early exit once
/// `entry_key >= target_key`.
#[derive(Copy, Clone, Debug)]
pub struct ProllyNodeRef<'a> {
    data: &'a [u8],
    map_kind: MapKind,
    level: u8,
    count: usize,
    entries_start: usize,
    entries_end: usize,
}

impl<'a> ProllyNodeRef<'a> {
    /// Validate `data` as an `SRP1` leaf or internal node with zero heap allocations.
    pub fn new(data: &'a [u8]) -> Result<Self> {
        if u32::try_from(data.len()).is_err() {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                "prolly node exceeds 4 GiB",
            ));
        }
        let mut reader = validate_cbor(data, "prolly node")?;
        if reader.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "prolly node must be a 4-element CBOR array",
            ));
        }
        let mut arr = reader.read_array().expect("validated prolly array");
        if arr.len() != 4 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "prolly node must be a 4-element CBOR array",
            ));
        }
        let magic_elem = arr.item().expect("prolly magic slot");
        if magic_elem.peek_kind().ok() != Some(ItemKind::Bytes)
            || magic_elem.read_bytes().expect("validated magic bytes") != MAGIC_PROLLY
        {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "prolly node magic tag must be b\"SRP1\"",
            ));
        }
        let kind_elem = arr.item().expect("prolly map_kind slot");
        if kind_elem.peek_kind().ok() != Some(ItemKind::Int) {
            return Err(StoreError::format(
                FormatErrorKind::UnknownKind,
                "prolly map_kind must be an integer",
            ));
        }
        let kind_u64 = kind_elem.read_u64().map_err(|_| {
            StoreError::format(FormatErrorKind::UnknownKind, "prolly map_kind out of range")
        })?;
        let map_kind = MapKind::from_u64(kind_u64)?;

        let level_elem = arr.item().expect("prolly level slot");
        if level_elem.peek_kind().ok() != Some(ItemKind::Int) {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                "prolly node level must be in 0..=255",
            ));
        }
        let level_u64 = level_elem.read_u64().map_err(|_| {
            StoreError::format(
                FormatErrorKind::OutOfRange,
                "prolly node level must be in 0..=255",
            )
        })?;
        let Ok(level) = u8::try_from(level_u64) else {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("prolly node level {level_u64} must be in 0..={MAX_PROLLY_LEVEL}"),
            ));
        };

        let payload_elem = arr.item().expect("prolly payload slot");
        if payload_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "prolly node payload must be an array",
            ));
        }
        let mut p_arr = payload_elem.read_array().expect("validated payload array");
        let count = usize::try_from(p_arr.len()).unwrap_or(usize::MAX);
        if level > 0 && count == 0 {
            return Err(StoreError::format(
                FormatErrorKind::EmptyCollection,
                "prolly internal node must have at least one child",
            ));
        }
        let mut entries_start = 0usize;
        let mut prev_key: Option<&[u8]> = None;
        let mut idx = 0usize;

        if level == 0 {
            while let Some(item) = p_arr.next_item().expect("validated leaf item") {
                if idx == 0 {
                    entries_start = item.offset();
                }
                if item.peek_kind().ok() != Some(ItemKind::Array) {
                    return Err(StoreError::format(
                        FormatErrorKind::WrongArity,
                        "prolly leaf entry must be [key, value]",
                    ));
                }
                let mut pair = item.read_array().expect("validated leaf pair");
                if pair.len() != 2 {
                    return Err(StoreError::format(
                        FormatErrorKind::WrongArity,
                        "prolly leaf entry must be [key, value]",
                    ));
                }
                let key_elem = pair.item().expect("leaf key slot");
                if key_elem.peek_kind().ok() != Some(ItemKind::Bytes) {
                    return Err(StoreError::format(
                        FormatErrorKind::InvalidKey,
                        "prolly leaf key must be bytes",
                    ));
                }
                let key = key_elem.read_bytes().expect("validated leaf key bytes");
                if let Some(prev) = prev_key
                    && key <= prev
                {
                    return Err(StoreError::format(
                        FormatErrorKind::UnsortedEntries,
                        "prolly leaf keys must be strictly increasing",
                    ));
                }
                let val_raw = pair
                    .item()
                    .expect("leaf value slot")
                    .read_raw()
                    .expect("validated leaf value raw");
                pair.finish().expect("validated leaf pair finish");
                validate_leaf_entry_raw(map_kind, key, val_raw)?;
                prev_key = Some(key);
                idx += 1;
            }
        } else {
            while let Some(item) = p_arr.next_item().expect("validated internal item") {
                if idx == 0 {
                    entries_start = item.offset();
                }
                if item.peek_kind().ok() != Some(ItemKind::Array) {
                    return Err(StoreError::format(
                        FormatErrorKind::WrongArity,
                        "prolly child must be [max_key, child, subtree_count, subtree_bytes]",
                    ));
                }
                let mut row = item.read_array().expect("validated child row");
                if row.len() != 4 {
                    return Err(StoreError::format(
                        FormatErrorKind::WrongArity,
                        "prolly child must be [max_key, child, subtree_count, subtree_bytes]",
                    ));
                }
                let mk_elem = row.item().expect("child max_key slot");
                if mk_elem.peek_kind().ok() != Some(ItemKind::Bytes) {
                    return Err(StoreError::format(
                        FormatErrorKind::InvalidFormat,
                        "prolly child max_key must be bytes",
                    ));
                }
                let max_key = mk_elem.read_bytes().expect("validated max_key bytes");
                if let Some(prev) = prev_key
                    && max_key <= prev
                {
                    return Err(StoreError::format(
                        FormatErrorKind::UnsortedEntries,
                        "prolly child max_key values must be strictly increasing",
                    ));
                }
                let child_elem = row.item().expect("child digest slot");
                let _ = read_digest32(child_elem, "prolly child digest")?;
                let sub_count = read_uint(
                    row.item().expect("child subtree_count slot"),
                    "prolly child subtree_count",
                )?;
                if sub_count < 1 {
                    return Err(StoreError::format(
                        FormatErrorKind::OutOfRange,
                        "prolly child subtree_count must be >= 1",
                    ));
                }
                let _ = read_uint(
                    row.item().expect("child subtree_bytes slot"),
                    "prolly child subtree_bytes",
                )?;
                row.finish().expect("validated child row finish");
                prev_key = Some(max_key);
                idx += 1;
            }
        }
        p_arr.finish().expect("validated payload finish");
        arr.finish().expect("validated prolly array finish");
        let entries_end = reader.offset();
        if count == 0 {
            entries_start = entries_end;
        }
        reader.finish().expect("validated prolly cbor finish");

        Ok(Self {
            data,
            map_kind,
            level,
            count,
            entries_start,
            entries_end,
        })
    }

    /// Copy this node into an owned [`ProllyNode`].
    pub(crate) fn to_node(self) -> ProllyNode {
        own_validated_node(&self)
    }

    /// Return the node's [`MapKind`].
    #[inline]
    pub const fn map_kind(&self) -> MapKind {
        self.map_kind
    }

    /// Return the node's level (`0` for leaf, `1..=255` for internal).
    #[inline]
    pub const fn level(&self) -> u8 {
        self.level
    }

    /// Return the number of leaf entries or internal child pointers in this node.
    #[inline]
    pub const fn len(&self) -> usize {
        self.count
    }

    /// Return `true` when this node contains zero entries.
    #[inline]
    pub const fn is_empty(&self) -> bool {
        self.count == 0
    }

    /// Iterate over all `(key, raw_cbor_value)` pairs in a level-0 leaf node with zero
    /// heap allocations.
    #[inline]
    pub fn iter_leaf(&self) -> ProllyLeafIter<'a> {
        let remaining = if self.level == 0 { self.count } else { 0 };
        ProllyLeafIter {
            slice: &self.data[self.entries_start..self.entries_end],
            remaining,
        }
    }

    /// Iterate over all [`ProllyChildRef`] rows in an internal node (`level >= 1`) with
    /// zero heap allocations.
    #[inline]
    pub fn iter_children(&self) -> ProllyChildrenIter<'a> {
        let remaining = if self.level > 0 { self.count } else { 0 };
        ProllyChildrenIter {
            slice: &self.data[self.entries_start..self.entries_end],
            remaining,
        }
    }

    /// Look up `target_key` in a level-0 leaf node with zero heap allocations and early
    /// exit once `entry_key >= target_key`, returning the borrowed canonical CBOR value
    /// slice `&'a [u8]`.
    pub fn lookup_leaf(&self, target_key: &[u8]) -> Option<&'a [u8]> {
        if self.level != 0 || self.count == 0 {
            return None;
        }
        for (k, v) in self.iter_leaf() {
            match k.cmp(target_key) {
                std::cmp::Ordering::Less => continue,
                std::cmp::Ordering::Equal => return Some(v),
                std::cmp::Ordering::Greater => return None,
            }
        }
        None
    }

    /// Route `target_key` in an internal node (`level >= 1`) with zero heap allocations,
    /// returning the first child whose `max_key >= target_key` (or `None` if `target_key`
    /// exceeds all `max_key`s in this node).
    pub fn lookup_child(&self, target_key: &[u8]) -> Option<ProllyChildRef<'a>> {
        if self.level == 0 {
            return None;
        }
        self.iter_children()
            .find(|child| child.max_key >= target_key)
    }

    #[cfg(feature = "fs")]
    #[inline]
    pub(crate) const fn raw_bounds(&self) -> (usize, usize, usize) {
        (self.entries_start, self.entries_end, self.count)
    }
}

#[cfg(feature = "fs")]
#[inline]
pub(crate) fn next_validated_prolly_leaf(slice: &[u8]) -> (&[u8], &[u8], usize) {
    decode_leaf_pair_at(slice)
}

#[cfg(feature = "fs")]
#[inline]
pub(crate) fn next_validated_prolly_child(slice: &[u8]) -> (ProllyChildRef<'_>, usize) {
    decode_child_row_at(slice)
}
