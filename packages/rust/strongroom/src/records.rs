//! Control and index CBOR record codecs: `Subject`, `Tombstone`, `TierListing`,
//! `WriterLease`, `PrunedCut`, `ViewConflict`, `ViewMarker`, `ViewRecord`, and `StatCache`
//! (`spec/records.md`).

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::str::FromStr;

use livery_cbor::{ItemKind, MapWriter, Reader, Writer, is_canonical_key_order};

use crate::annotation::validate_prefix;
use crate::cbor_util::{
    read_digest32, read_text, read_uint, skip_unknown_key, sort_by_canonical_key, validate_cbor,
};
use crate::digest::{Algorithm, DIGEST_SIZE, Digest, STORE_ID_SIZE};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::Profile;
use crate::tree::{ConflictTerm, validate_conflict_terms};

const _: () = assert!(is_canonical_key_order(&[
    "at_ns",
    "digest",
    "reason",
    "by_kind",
    "by_value",
    "superseded_by",
]));

const _: () = assert!(is_canonical_key_order(&[
    "loose",
    "packs",
    "store_id",
    "pack_sizes",
]));

const _: () = assert!(is_canonical_key_order(&[
    "pid",
    "token",
    "epoch_ns",
    "writer_id",
    "proc_start",
]));

const _: () = assert!(is_canonical_key_order(&[
    "namespace",
    "pruned_at_ns",
    "version_digest",
]));

const _: () = assert!(is_canonical_key_order(&[
    "adds",
    "removes",
    "marker_digest",
]));

const _: () = assert!(is_canonical_key_order(&[
    "root",
    "paths",
    "profile",
    "view_id",
    "store_id",
    "writable",
    "conflicts",
    "materialize_sides",
]));

const _: () = assert!(is_canonical_key_order(&[
    "at",
    "id",
    "tree",
    "paths",
    "profile",
    "writable",
    "conflicts",
    "materialize_sides",
]));

const _: () = assert!(is_canonical_key_order(&["entries", "synced_at_ns"]));

/// Identity slot discriminant carried by a [`Subject`] or [`Tombstone`].
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum SubjectKind {
    /// Human operator or author (`"person"`).
    Person,
    /// Automation / RPC invocation key (`"call"`).
    Call,
    /// Verified execution receipt digest (`"receipt"`).
    Receipt,
    /// Code / tool digest (`"code"`).
    Code,
}

impl SubjectKind {
    /// Return the canonical wire spelling (`"person"`, `"call"`, `"receipt"`, `"code"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Person => "person",
            Self::Call => "call",
            Self::Receipt => "receipt",
            Self::Code => "code",
        }
    }

    /// Parse `"person"`, `"call"`, `"receipt"`, or `"code"`.
    pub fn parse(s: &str) -> Result<Self> {
        match s {
            "person" => Ok(Self::Person),
            "call" => Ok(Self::Call),
            "receipt" => Ok(Self::Receipt),
            "code" => Ok(Self::Code),
            _ => Err(StoreError::format(
                FormatErrorKind::UnknownKind,
                format!("subject.kind {s:?} is not one of person, call, receipt, code"),
            )),
        }
    }
}

impl fmt::Display for SubjectKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for SubjectKind {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

/// Validated actor/provenance identity slot.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct Subject {
    kind: SubjectKind,
    value: String,
}

impl Subject {
    /// Construct and validate a [`Subject`].
    pub fn new(kind: SubjectKind, value: impl Into<String>) -> Result<Self> {
        let value = value.into();
        if value.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::EmptyCollection,
                "subject.value is empty",
            ));
        }
        if matches!(kind, SubjectKind::Receipt | SubjectKind::Code) {
            let _ = Digest::parse(&value)?;
        }
        Ok(Self { kind, value })
    }

    /// Return the subject's [`SubjectKind`].
    #[inline]
    pub const fn kind(&self) -> SubjectKind {
        self.kind
    }

    /// Return the subject's identifier string.
    #[inline]
    pub fn value(&self) -> &str {
        &self.value
    }
}

/// Authoritative erasure record placed beside a physically removed object.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct Tombstone {
    digest: [u8; DIGEST_SIZE],
    at_ns: u64,
    by_kind: SubjectKind,
    by_value: String,
    reason: String,
    superseded_by: Option<[u8; DIGEST_SIZE]>,
}

impl Tombstone {
    /// Construct and validate a [`Tombstone`].
    pub(crate) fn new(
        digest: [u8; DIGEST_SIZE],
        at_ns: u64,
        by_kind: SubjectKind,
        by_value: impl Into<String>,
        reason: impl Into<String>,
        superseded_by: Option<[u8; DIGEST_SIZE]>,
    ) -> Result<Self> {
        let by_value = by_value.into();
        let reason = reason.into();
        if by_value.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "tombstone.by_value is empty",
            ));
        }
        if reason.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "tombstone.reason is empty",
            ));
        }
        Ok(Self {
            digest,
            at_ns,
            by_kind,
            by_value,
            reason,
            superseded_by,
        })
    }

    /// Borrow the 32-byte erased object digest.
    #[inline]
    pub const fn digest(&self) -> &[u8; DIGEST_SIZE] {
        &self.digest
    }

    /// Return the erasure timestamp in Unix epoch nanoseconds.
    #[inline]
    pub const fn at_ns(&self) -> u64 {
        self.at_ns
    }

    /// Return the actor's [`SubjectKind`].
    #[inline]
    pub const fn by_kind(&self) -> SubjectKind {
        self.by_kind
    }

    /// Return the actor's identifier value.
    #[inline]
    pub fn by_value(&self) -> &str {
        &self.by_value
    }

    /// Return the human-readable erasure reason.
    #[inline]
    pub fn reason(&self) -> &str {
        &self.reason
    }

    /// Return the optional replacement digest.
    #[inline]
    pub const fn superseded_by(&self) -> Option<&[u8; DIGEST_SIZE]> {
        self.superseded_by.as_ref()
    }

    /// Encode this tombstone as deterministic CBOR bytes.
    pub fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(160);
        let count = if self.superseded_by.is_some() { 6 } else { 5 };
        let mut writer = Writer::new(&mut out);
        writer
            .write_map(count, |map| {
                map.write_u64("at_ns", self.at_ns)?;
                map.write_bytes("digest", &self.digest)?;
                map.write_str("reason", &self.reason)?;
                map.write_str("by_kind", self.by_kind.as_str())?;
                map.write_str("by_value", &self.by_value)?;
                if let Some(sup) = &self.superseded_by {
                    map.write_bytes("superseded_by", sup)?;
                }
                Ok(())
            })
            .expect("tombstone map");
        writer.finish().expect("tombstone writer finish");
        out
    }

    /// Decode and validate a [`Tombstone`].
    pub fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "tombstone")?;
        if reader.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "tombstone must be a CBOR map",
            ));
        }
        let mut map = reader.read_map().expect("validated tombstone map");

        let mut at_ns = None;
        let mut digest = None;
        let mut reason = None;
        let mut by_kind = None;
        let mut by_value = None;
        let mut superseded_by = None;

        while let Some((key, val)) = map.next_entry().expect("validated tombstone entry") {
            match key {
                "at_ns" => at_ns = Some(read_uint(val, "tombstone.at_ns")?),
                "digest" => digest = Some(read_digest32(val, "tombstone.digest")?),
                "reason" => reason = Some(read_text(val, "tombstone.reason", false)?.to_owned()),
                "by_kind" => {
                    let s = read_text(val, "tombstone.by_kind", false)?;
                    by_kind = Some(SubjectKind::parse(s)?);
                }
                "by_value" => {
                    by_value = Some(read_text(val, "tombstone.by_value", false)?.to_owned());
                }
                "superseded_by" => {
                    superseded_by = Some(read_digest32(val, "tombstone.superseded_by")?);
                }
                other => skip_unknown_key(other, val, "tombstone")?,
            }
        }
        map.finish().expect("validated tombstone map finish");
        reader.finish().expect("validated tombstone reader finish");

        let (Some(d), Some(at), Some(bk), Some(bv), Some(rsn)) =
            (digest, at_ns, by_kind, by_value, reason)
        else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                "tombstone is missing required keys",
            ));
        };
        Self::new(d, at, bk, bv, rsn, superseded_by)
    }
}

/// Static remote tier listing of published `.pack`/`.idx` stems and loose object digests.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct TierListing {
    store_id: [u8; STORE_ID_SIZE],
    packs: Vec<String>,
    loose: Vec<[u8; DIGEST_SIZE]>,
    pack_sizes: BTreeMap<String, u64>,
}

impl TierListing {
    /// Construct and validate a [`TierListing`].
    pub fn new(
        store_id: [u8; STORE_ID_SIZE],
        packs: Vec<String>,
        loose: Vec<[u8; DIGEST_SIZE]>,
        pack_sizes: BTreeMap<String, u64>,
    ) -> Result<Self> {
        let mut prev_p: Option<&str> = None;
        let mut pack_set = BTreeSet::new();
        for name in &packs {
            if name.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    "listing.packs entries must be non-empty strings",
                ));
            }
            if let Some(p) = prev_p
                && name.as_str() <= p
            {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "listing.packs must be strictly sorted and unique",
                ));
            }
            prev_p = Some(name.as_str());
            pack_set.insert(name.as_str());
        }
        let mut prev_l: Option<&[u8; DIGEST_SIZE]> = None;
        for d in &loose {
            if let Some(p) = prev_l
                && d <= p
            {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "listing.loose must be strictly sorted and unique",
                ));
            }
            prev_l = Some(d);
        }
        for name in pack_sizes.keys() {
            if !pack_set.contains(name.as_str()) {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidKey,
                    format!("listing.pack_sizes key {name:?} is not listed in listing.packs"),
                ));
            }
        }
        Ok(Self {
            store_id,
            packs,
            loose,
            pack_sizes,
        })
    }

    /// Borrow the 16-byte `store_id`.
    #[inline]
    pub const fn store_id(&self) -> &[u8; STORE_ID_SIZE] {
        &self.store_id
    }

    /// Borrow strictly sorted pack names.
    #[inline]
    pub fn packs(&self) -> &[String] {
        &self.packs
    }

    /// Borrow strictly sorted loose digests.
    #[inline]
    pub fn loose(&self) -> &[[u8; DIGEST_SIZE]] {
        &self.loose
    }

    /// Borrow optional `.pack` byte sizes keyed by pack filename.
    #[inline]
    pub const fn pack_sizes(&self) -> &BTreeMap<String, u64> {
        &self.pack_sizes
    }

    /// Encode this listing as deterministic CBOR bytes.
    pub fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(128 + self.loose.len() * 34);
        let count = if self.pack_sizes.is_empty() { 3 } else { 4 };
        let mut writer = Writer::new(&mut out);
        writer
            .write_map(count, |map| {
                map.write_array("loose", self.loose.len() as u64, |arr| {
                    for d in &self.loose {
                        arr.write_bytes(d)?;
                    }
                    Ok(())
                })?;
                map.write_array("packs", self.packs.len() as u64, |arr| {
                    for p in &self.packs {
                        arr.write_str(p)?;
                    }
                    Ok(())
                })?;
                map.write_bytes("store_id", &self.store_id)?;
                if !self.pack_sizes.is_empty() {
                    let mut pairs: Vec<(&str, u64)> = self
                        .pack_sizes
                        .iter()
                        .map(|(k, v)| (k.as_str(), *v))
                        .collect();
                    sort_by_canonical_key(&mut pairs);
                    map.write_map("pack_sizes", pairs.len() as u64, |smap| {
                        for (k, v) in pairs {
                            smap.write_u64(k, v)?;
                        }
                        Ok(())
                    })?;
                }
                Ok(())
            })
            .expect("listing map");
        writer.finish().expect("listing writer finish");
        out
    }

    /// Decode and validate a [`TierListing`].
    pub fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "listing")?;
        if reader.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "listing must be a CBOR map",
            ));
        }
        let mut map = reader.read_map().expect("validated listing map");

        let mut store_id = None;
        let mut packs = None;
        let mut loose = None;
        let mut pack_sizes = BTreeMap::new();

        while let Some((key, val)) = map.next_entry().expect("validated listing entry") {
            match key {
                "loose" => {
                    if val.peek_kind().ok() != Some(ItemKind::Array) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "listing.loose must be a list",
                        ));
                    }
                    let mut arr = val.read_array().expect("validated listing.loose");
                    let mut items = Vec::with_capacity(arr.bounded_capacity());
                    while let Some(elem) = arr.next_item().expect("validated listing.loose item") {
                        items.push(read_digest32(elem, "listing.loose[]")?);
                    }
                    arr.finish().expect("validated listing.loose finish");
                    loose = Some(items);
                }
                "packs" => {
                    if val.peek_kind().ok() != Some(ItemKind::Array) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "listing.packs must be a list",
                        ));
                    }
                    let mut arr = val.read_array().expect("validated listing.packs");
                    let mut items = Vec::with_capacity(arr.bounded_capacity());
                    while let Some(elem) = arr.next_item().expect("validated listing.packs item") {
                        items.push(read_text(elem, "listing.packs[]", false)?.to_owned());
                    }
                    arr.finish().expect("validated listing.packs finish");
                    packs = Some(items);
                }
                "store_id" => {
                    if val.peek_kind().ok() != Some(ItemKind::Bytes) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "listing.store_id must be bytes",
                        ));
                    }
                    let b = val.read_bytes().expect("validated listing.store_id");
                    let arr = <[u8; STORE_ID_SIZE]>::try_from(b).map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::InvalidDigest,
                            "listing.store_id must be 16 bytes",
                        )
                    })?;
                    store_id = Some(arr);
                }
                "pack_sizes" => {
                    if val.peek_kind().ok() != Some(ItemKind::Map) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "listing.pack_sizes must be a CBOR map",
                        ));
                    }
                    let mut smap = val.read_map().expect("validated listing.pack_sizes");
                    while let Some((k, v)) = smap
                        .next_entry()
                        .expect("validated listing.pack_sizes entry")
                    {
                        if k.is_empty() {
                            return Err(StoreError::format(
                                FormatErrorKind::InvalidFormat,
                                "listing.pack_sizes key is empty",
                            ));
                        }
                        pack_sizes.insert(k.to_owned(), read_uint(v, "listing.pack_sizes[]")?);
                    }
                    smap.finish().expect("validated listing.pack_sizes finish");
                }
                other => skip_unknown_key(other, val, "listing")?,
            }
        }
        map.finish().expect("validated listing map finish");
        reader.finish().expect("validated listing reader finish");

        let (Some(sid), Some(pks), Some(lse)) = (store_id, packs, loose) else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                "listing is missing required keys",
            ));
        };
        Self::new(sid, pks, lse, pack_sizes)
    }
}

/// Active writer epoch lease recorded under `index/writers/<writer_id>.cbor`.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) struct WriterLease {
    writer_id: String,
    pid: u64,
    epoch_ns: u64,
    token: String,
    proc_start: Option<u64>,
}

impl WriterLease {
    /// Construct and validate a [`WriterLease`].
    pub(crate) fn new(
        writer_id: impl Into<String>,
        pid: u64,
        epoch_ns: u64,
        token: impl Into<String>,
        proc_start: Option<u64>,
    ) -> Result<Self> {
        let writer_id = writer_id.into();
        let token = token.into();
        if writer_id.is_empty() || token.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "lease.writer_id and lease.token must be non-empty strings",
            ));
        }
        Ok(Self {
            writer_id,
            pid,
            epoch_ns,
            token,
            proc_start,
        })
    }

    /// Return `writer_id`.
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) fn writer_id(&self) -> &str {
        &self.writer_id
    }

    /// Return OS process identifier `pid`.
    #[cfg(feature = "fs")]
    #[inline]
    pub(crate) const fn pid(&self) -> u64 {
        self.pid
    }

    /// Return lease registration timestamp in Unix epoch nanoseconds.
    #[inline]
    pub(crate) const fn epoch_ns(&self) -> u64 {
        self.epoch_ns
    }

    /// Return random lease ownership token.
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) fn token(&self) -> &str {
        &self.token
    }

    /// Return optional OS process start-time fingerprint (`livery_os::process_start_time`).
    #[cfg(feature = "fs")]
    #[inline]
    pub(crate) const fn proc_start(&self) -> Option<u64> {
        self.proc_start
    }

    /// Encode this lease as deterministic CBOR bytes.
    pub(crate) fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(128);
        let count = if self.proc_start.is_some() { 5 } else { 4 };
        let mut writer = Writer::new(&mut out);
        writer
            .write_map(count, |map| {
                map.write_u64("pid", self.pid)?;
                map.write_str("token", &self.token)?;
                map.write_u64("epoch_ns", self.epoch_ns)?;
                map.write_str("writer_id", &self.writer_id)?;
                if let Some(ps) = self.proc_start {
                    map.write_u64("proc_start", ps)?;
                }
                Ok(())
            })
            .expect("lease map");
        writer.finish().expect("lease writer finish");
        out
    }

    /// Decode and validate a [`WriterLease`].
    pub(crate) fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "lease")?;
        if reader.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "lease must be a CBOR map",
            ));
        }
        let mut map = reader.read_map().expect("validated lease map");

        let mut pid = None;
        let mut token = None;
        let mut epoch_ns = None;
        let mut writer_id = None;
        let mut proc_start = None;

        while let Some((key, val)) = map.next_entry().expect("validated lease entry") {
            match key {
                "pid" => pid = Some(read_uint(val, "lease.pid")?),
                "token" => token = Some(read_text(val, "lease.token", false)?.to_owned()),
                "epoch_ns" => epoch_ns = Some(read_uint(val, "lease.epoch_ns")?),
                "writer_id" => {
                    writer_id = Some(read_text(val, "lease.writer_id", false)?.to_owned());
                }
                "proc_start" => proc_start = Some(read_uint(val, "lease.proc_start")?),
                other => skip_unknown_key(other, val, "lease")?,
            }
        }
        map.finish().expect("validated lease map finish");
        reader.finish().expect("validated lease reader finish");

        let (Some(wid), Some(p), Some(ep), Some(tok)) = (writer_id, pid, epoch_ns, token) else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                "lease is missing required keys",
            ));
        };
        Self::new(wid, p, ep, tok, proc_start)
    }
}

/// Local shallow-history cut marker stored under
/// `index/pruned/<ns_hex>--<ver_hex>.cbor`.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) struct PrunedCut {
    version_digest: [u8; DIGEST_SIZE],
    namespace: String,
    pruned_at_ns: u64,
}

impl PrunedCut {
    /// Construct and validate a [`PrunedCut`].
    pub(crate) fn new(
        version_digest: [u8; DIGEST_SIZE],
        namespace: impl Into<String>,
        pruned_at_ns: u64,
    ) -> Result<Self> {
        let namespace = namespace.into();
        if namespace.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "pruned.namespace is empty",
            ));
        }
        Ok(Self {
            version_digest,
            namespace,
            pruned_at_ns,
        })
    }

    /// Borrow the 32-byte boundary `SRV1` digest whose parents were cut locally.
    #[inline]
    pub(crate) const fn version_digest(&self) -> &[u8; DIGEST_SIZE] {
        &self.version_digest
    }

    /// Return the namespace name.
    #[inline]
    pub(crate) fn namespace(&self) -> &str {
        &self.namespace
    }

    /// Return the cut timestamp in Unix epoch nanoseconds.
    #[cfg(all(test, feature = "fs"))]
    #[inline]
    pub(crate) const fn pruned_at_ns(&self) -> u64 {
        self.pruned_at_ns
    }

    /// Encode this pruned-cut marker as deterministic CBOR bytes.
    pub(crate) fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(96);
        let mut writer = Writer::new(&mut out);
        writer
            .write_map(3, |map| {
                map.write_str("namespace", &self.namespace)?;
                map.write_u64("pruned_at_ns", self.pruned_at_ns)?;
                map.write_bytes("version_digest", &self.version_digest)
            })
            .expect("pruned map");
        writer.finish().expect("pruned writer finish");
        out
    }

    /// Decode and validate a [`PrunedCut`].
    pub(crate) fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "pruned")?;
        if reader.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "pruned must be a CBOR map",
            ));
        }
        let mut map = reader.read_map().expect("validated pruned map");

        let mut namespace = None;
        let mut pruned_at_ns = None;
        let mut version_digest = None;

        while let Some((key, val)) = map.next_entry().expect("validated pruned entry") {
            match key {
                "namespace" => {
                    namespace = Some(read_text(val, "pruned.namespace", false)?.to_owned());
                }
                "pruned_at_ns" => pruned_at_ns = Some(read_uint(val, "pruned.pruned_at_ns")?),
                "version_digest" => {
                    version_digest = Some(read_digest32(val, "pruned.version_digest")?);
                }
                other => skip_unknown_key(other, val, "pruned")?,
            }
        }
        map.finish().expect("validated pruned map finish");
        reader.finish().expect("validated pruned reader finish");

        let (Some(vd), Some(ns), Some(at)) = (version_digest, namespace, pruned_at_ns) else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                "pruned is missing required keys",
            ));
        };
        Self::new(vd, ns, at)
    }
}

/// Checkout metadata for an unresolved algebraic `KIND_CONFLICT` entry inside a view.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct ViewConflict {
    removes: Vec<ConflictTerm>,
    adds: Vec<ConflictTerm>,
    marker_digest: Option<[u8; DIGEST_SIZE]>,
}

impl ViewConflict {
    /// Construct and validate a [`ViewConflict`].
    pub(crate) fn new(
        removes: Vec<ConflictTerm>,
        adds: Vec<ConflictTerm>,
        marker_digest: Option<[u8; DIGEST_SIZE]>,
    ) -> Result<Self> {
        validate_conflict_terms(&removes, &adds, "view_conflict")?;
        Ok(Self {
            removes,
            adds,
            marker_digest,
        })
    }

    /// Borrow negative (`removes`) conflict terms.
    #[inline]
    pub fn removes(&self) -> &[ConflictTerm] {
        &self.removes
    }

    /// Borrow positive (`adds`) conflict terms.
    #[inline]
    pub fn adds(&self) -> &[ConflictTerm] {
        &self.adds
    }

    /// Return the digest of the synthesized `diff3` text conflict marker file, if one was
    /// written to disk.
    #[inline]
    pub const fn marker_digest(&self) -> Option<&[u8; DIGEST_SIZE]> {
        self.marker_digest.as_ref()
    }

    fn write_cbor(
        &self,
        writer: &mut Writer<'_>,
    ) -> std::result::Result<(), livery_cbor::CodecError> {
        let count = if self.marker_digest.is_some() { 3 } else { 2 };
        writer.write_map(count, |map| {
            map.write_array("adds", self.adds.len() as u64, |arr| {
                for term in &self.adds {
                    arr.write_item(|tw| term.write_cbor(tw))?;
                }
                Ok(())
            })?;
            map.write_array("removes", self.removes.len() as u64, |arr| {
                for term in &self.removes {
                    arr.write_item(|tw| term.write_cbor(tw))?;
                }
                Ok(())
            })?;
            if let Some(md) = &self.marker_digest {
                map.write_bytes("marker_digest", md)?;
            }
            Ok(())
        })
    }

    fn read_cbor(reader: &mut Reader<'_>, where_ctx: &str) -> Result<Self> {
        if reader.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("{where_ctx} must be a CBOR map"),
            ));
        }
        let mut map = reader.read_map().expect("validated view_conflict map");
        let mut adds = None;
        let mut removes = None;
        let mut marker_digest = None;

        while let Some((key, val)) = map.next_entry().expect("validated view_conflict entry") {
            match key {
                "adds" => {
                    if val.peek_kind().ok() != Some(ItemKind::Array) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            format!("{where_ctx}.adds must be a list"),
                        ));
                    }
                    let mut arr = val.read_array().expect("validated view_conflict.adds");
                    let mut items = Vec::with_capacity(arr.bounded_capacity());
                    while let Some(elem) =
                        arr.next_item().expect("validated view_conflict.adds item")
                    {
                        items.push(ConflictTerm::read_cbor(elem)?);
                    }
                    arr.finish().expect("validated view_conflict.adds finish");
                    adds = Some(items);
                }
                "removes" => {
                    if val.peek_kind().ok() != Some(ItemKind::Array) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            format!("{where_ctx}.removes must be a list"),
                        ));
                    }
                    let mut arr = val.read_array().expect("validated view_conflict.removes");
                    let mut items = Vec::with_capacity(arr.bounded_capacity());
                    while let Some(elem) = arr
                        .next_item()
                        .expect("validated view_conflict.removes item")
                    {
                        items.push(ConflictTerm::read_cbor(elem)?);
                    }
                    arr.finish()
                        .expect("validated view_conflict.removes finish");
                    removes = Some(items);
                }
                "marker_digest" => {
                    marker_digest =
                        Some(read_digest32(val, &format!("{where_ctx}.marker_digest"))?);
                }
                other => skip_unknown_key(other, val, where_ctx)?,
            }
        }
        map.finish().expect("validated view_conflict map finish");

        let (Some(r), Some(a)) = (removes, adds) else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                format!("{where_ctx} is missing required keys"),
            ));
        };
        Self::new(r, a, marker_digest)
    }
}

/// Longest view identifier in bytes.
const MAX_VIEW_ID_LEN: usize = 64;

/// Validate a view identifier: 1 to 64 characters of `[A-Za-z0-9_-]`.
///
/// The identifier is the file name of the view's record, so it cannot hold a separator.
pub(crate) fn validate_view_id(id: &str) -> Result<()> {
    let allowed = |b: u8| b.is_ascii_alphanumeric() || b == b'_' || b == b'-';
    if id.is_empty() || id.len() > MAX_VIEW_ID_LEN || !id.bytes().all(allowed) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("view id {id:?} must be 1 to {MAX_VIEW_ID_LEN} characters of [A-Za-z0-9_-]"),
        ));
    }
    Ok(())
}

fn check_sparse_paths(paths: &[String], where_ctx: &str) -> Result<()> {
    let mut prev: Option<&[u8]> = None;
    for entry in paths {
        if entry.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPath,
                format!("{where_ctx} entries must be non-empty relative paths"),
            ));
        }
        validate_prefix(entry)?;
        let raw = entry.as_bytes();
        if let Some(p) = prev
            && raw <= p
        {
            return Err(StoreError::format(
                FormatErrorKind::UnsortedEntries,
                format!("{where_ctx} must be strictly sorted by UTF-8 bytes"),
            ));
        }
        prev = Some(raw);
    }
    Ok(())
}

fn check_conflicts_map(conflicts: &BTreeMap<String, ViewConflict>, where_ctx: &str) -> Result<()> {
    for rel_path in conflicts.keys() {
        if rel_path.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPath,
                format!("{where_ctx} keys must be non-empty relative paths"),
            ));
        }
        validate_prefix(rel_path)?;
    }
    Ok(())
}

fn read_sparse_paths(reader: &mut Reader<'_>, where_ctx: &str) -> Result<Vec<String>> {
    if reader.peek_kind().ok() != Some(ItemKind::Array) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{where_ctx} must be a list of relative paths"),
        ));
    }
    let mut arr = reader.read_array().expect("validated sparse paths");
    let mut items = Vec::with_capacity(arr.bounded_capacity());
    while let Some(elem) = arr.next_item().expect("validated sparse path item") {
        items.push(read_text(elem, where_ctx, false)?.to_owned());
    }
    arr.finish().expect("validated sparse paths finish");
    Ok(items)
}

fn read_conflicts_map(
    reader: &mut Reader<'_>,
    where_ctx: &str,
) -> Result<BTreeMap<String, ViewConflict>> {
    if reader.peek_kind().ok() != Some(ItemKind::Map) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{where_ctx} must be a CBOR map"),
        ));
    }
    let mut map = reader.read_map().expect("validated conflicts map");
    let mut out = BTreeMap::new();
    while let Some((k, v)) = map.next_entry().expect("validated conflicts entry") {
        if k.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPath,
                format!("{where_ctx} keys must be non-empty relative paths"),
            ));
        }
        let vc = ViewConflict::read_cbor(v, where_ctx)?;
        out.insert(k.to_owned(), vc);
    }
    map.finish().expect("validated conflicts map finish");
    Ok(out)
}

fn write_conflicts_map(
    writer: &mut Writer<'_>,
    conflicts: &BTreeMap<String, ViewConflict>,
) -> std::result::Result<(), livery_cbor::CodecError> {
    let mut pairs: Vec<(&str, &ViewConflict)> =
        conflicts.iter().map(|(k, v)| (k.as_str(), v)).collect();
    sort_by_canonical_key(&mut pairs);
    writer.write_map(pairs.len() as u64, |map| {
        for (k, vc) in pairs {
            map.write_entry(k, |vw| vc.write_cbor(vw))?;
        }
        Ok(())
    })
}

/// How a view was made, as its marker and its record both store it.
///
/// Every later operation on the view follows these settings. Only
/// [`View::update`](crate::View::update) changes one of them: `paths`.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub struct ViewSettings {
    /// Whether the files and directories are writable.
    pub writable: bool,
    /// The profile that decides how names are written to disk and read back.
    pub profile: Profile,
    /// Whether conflicts without a form on disk get a sidecar file for each side.
    pub materialize_sides: bool,
    /// Normalized sparse checkout prefixes, strictly sorted (empty for a full view).
    pub paths: Vec<String>,
}

impl ViewSettings {
    /// Construct the settings of a full view without sidecar files.
    #[cfg(all(test, feature = "fs"))]
    pub(crate) const fn new(writable: bool, profile: Profile) -> Self {
        Self {
            writable,
            profile,
            materialize_sides: false,
            paths: Vec::new(),
        }
    }

    /// Return the number of keys that store these settings.
    fn key_count(&self) -> u64 {
        if self.paths.is_empty() { 3 } else { 4 }
    }

    fn write_paths(
        &self,
        map: &mut MapWriter<'_>,
    ) -> std::result::Result<(), livery_cbor::CodecError> {
        if self.paths.is_empty() {
            return Ok(());
        }
        map.write_array("paths", self.paths.len() as u64, |arr| {
            for p in &self.paths {
                arr.write_str(p)?;
            }
            Ok(())
        })
    }
}

/// Read a boolean from an already-validated [`Reader`].
fn read_bool(reader: &mut Reader<'_>, where_ctx: &str) -> Result<bool> {
    if reader.peek_kind().ok() != Some(ItemKind::Bool) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{where_ctx} must be a bool"),
        ));
    }
    reader
        .read_bool()
        .map_err(|err| StoreError::invalid_cbor(where_ctx, err))
}

/// The [`ViewSettings`] keys read so far from a marker or record.
#[derive(Default)]
struct SettingsReader {
    writable: Option<bool>,
    profile: Option<Profile>,
    materialize_sides: Option<bool>,
    paths: Vec<String>,
}

impl SettingsReader {
    /// Read the value of `key`, or skip or refuse a key that no marker or record has.
    fn read(&mut self, key: &str, val: &mut Reader<'_>, where_ctx: &str) -> Result<()> {
        let field = format!("{where_ctx}.{key}");
        match key {
            "writable" => self.writable = Some(read_bool(val, &field)?),
            "profile" => self.profile = Some(Profile::parse(read_text(val, &field, false)?)?),
            "materialize_sides" => self.materialize_sides = Some(read_bool(val, &field)?),
            "paths" => self.paths = read_sparse_paths(val, &field)?,
            other => skip_unknown_key(other, val, where_ctx)?,
        }
        Ok(())
    }

    /// Return the settings, or `None` when a required key is missing.
    fn finish(self) -> Option<ViewSettings> {
        Some(ViewSettings {
            writable: self.writable?,
            profile: self.profile?,
            materialize_sides: self.materialize_sides?,
            paths: self.paths,
        })
    }
}

/// Identity marker stored inside every materialised view at `.strongroom-view`.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct ViewMarker {
    view_id: String,
    root: [u8; DIGEST_SIZE],
    store_id: [u8; STORE_ID_SIZE],
    settings: ViewSettings,
    conflicts: BTreeMap<String, ViewConflict>,
}

impl ViewMarker {
    /// Construct and validate a [`ViewMarker`].
    pub(crate) fn new(
        view_id: impl Into<String>,
        root: [u8; DIGEST_SIZE],
        store_id: [u8; STORE_ID_SIZE],
        settings: ViewSettings,
        conflicts: BTreeMap<String, ViewConflict>,
    ) -> Result<Self> {
        let view_id = view_id.into();
        validate_view_id(&view_id)?;
        check_sparse_paths(&settings.paths, "view_marker.paths")?;
        check_conflicts_map(&conflicts, "view_marker.conflicts")?;
        Ok(Self {
            view_id,
            root,
            store_id,
            settings,
            conflicts,
        })
    }

    /// Return `view_id`.
    #[inline]
    pub fn view_id(&self) -> &str {
        &self.view_id
    }

    /// Borrow the 32-byte materialised root tree/prolly digest.
    #[inline]
    pub const fn root(&self) -> &[u8; DIGEST_SIZE] {
        &self.root
    }

    /// Borrow the 16-byte owning `store_id`.
    #[inline]
    pub const fn store_id(&self) -> &[u8; STORE_ID_SIZE] {
        &self.store_id
    }

    /// Borrow the settings the view was made with.
    #[inline]
    pub const fn settings(&self) -> &ViewSettings {
        &self.settings
    }

    /// Return whether the view was materialised as writable.
    #[inline]
    pub const fn writable(&self) -> bool {
        self.settings.writable
    }

    /// Return the profile that decides how names are written to disk and read back.
    #[inline]
    pub const fn profile(&self) -> Profile {
        self.settings.profile
    }

    /// Return whether conflicts without a form on disk get a sidecar file for each side.
    #[inline]
    pub const fn materialize_sides(&self) -> bool {
        self.settings.materialize_sides
    }

    /// Borrow normalized sparse checkout prefixes (empty for a full view).
    #[inline]
    pub fn paths(&self) -> &[String] {
        &self.settings.paths
    }

    /// Borrow recorded unresolved conflicts keyed by logical relative path.
    #[inline]
    pub const fn conflicts(&self) -> &BTreeMap<String, ViewConflict> {
        &self.conflicts
    }

    /// Encode this view marker as deterministic CBOR bytes.
    pub fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(160);
        let mut count = 3 + self.settings.key_count();
        if !self.conflicts.is_empty() {
            count += 1;
        }
        let mut writer = Writer::new(&mut out);
        writer
            .write_map(count, |map| {
                map.write_bytes("root", &self.root)?;
                self.settings.write_paths(map)?;
                map.write_str("profile", self.settings.profile.as_str())?;
                map.write_str("view_id", &self.view_id)?;
                map.write_bytes("store_id", &self.store_id)?;
                map.write_bool("writable", self.settings.writable)?;
                if !self.conflicts.is_empty() {
                    map.write_entry("conflicts", |w| write_conflicts_map(w, &self.conflicts))?;
                }
                map.write_bool("materialize_sides", self.settings.materialize_sides)
            })
            .expect("view_marker map");
        writer.finish().expect("view_marker writer finish");
        out
    }

    /// Decode and validate a [`ViewMarker`].
    pub fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "view_marker")?;
        if reader.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "view_marker must be a CBOR map",
            ));
        }
        let mut map = reader.read_map().expect("validated view_marker map");

        let mut root = None;
        let mut view_id = None;
        let mut store_id = None;
        let mut settings = SettingsReader::default();
        let mut conflicts = BTreeMap::new();

        while let Some((key, val)) = map.next_entry().expect("validated view_marker entry") {
            match key {
                "root" => root = Some(read_digest32(val, "view_marker.root")?),
                "view_id" => {
                    view_id = Some(read_text(val, "view_marker.view_id", false)?.to_owned());
                }
                "store_id" => {
                    if val.peek_kind().ok() != Some(ItemKind::Bytes) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "view_marker.store_id must be bytes",
                        ));
                    }
                    let b = val.read_bytes().expect("validated view_marker.store_id");
                    let arr = <[u8; STORE_ID_SIZE]>::try_from(b).map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::InvalidDigest,
                            "view_marker.store_id must be 16 bytes",
                        )
                    })?;
                    store_id = Some(arr);
                }
                "conflicts" => conflicts = read_conflicts_map(val, "view_marker.conflicts")?,
                other => settings.read(other, val, "view_marker")?,
            }
        }
        map.finish().expect("validated view_marker map finish");
        reader
            .finish()
            .expect("validated view_marker reader finish");

        let (Some(vid), Some(rt), Some(sid), Some(settings)) =
            (view_id, root, store_id, settings.finish())
        else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                "view_marker is missing required keys",
            ));
        };
        Self::new(vid, rt, sid, settings, conflicts)
    }
}

/// Store-side record of a materialised view persisted under `index/views/<id>.cbor`.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct ViewRecord {
    id: String,
    at: String,
    tree: Digest,
    settings: ViewSettings,
    conflicts: BTreeMap<String, ViewConflict>,
}

impl ViewRecord {
    /// Construct and validate a [`ViewRecord`].
    pub(crate) fn new(
        id: impl Into<String>,
        at: impl Into<String>,
        tree: Digest,
        settings: ViewSettings,
        conflicts: BTreeMap<String, ViewConflict>,
    ) -> Result<Self> {
        let id = id.into();
        validate_view_id(&id)?;
        check_sparse_paths(&settings.paths, "view_record.paths")?;
        check_conflicts_map(&conflicts, "view_record.conflicts")?;
        Ok(Self {
            id,
            at: at.into(),
            tree,
            settings,
            conflicts,
        })
    }

    /// Return the view `id`.
    #[inline]
    pub fn id(&self) -> &str {
        &self.id
    }

    /// Return the target checkout directory string `at`.
    #[inline]
    pub fn at(&self) -> &str {
        &self.at
    }

    /// Return the materialised root `tree` [`Digest`].
    #[inline]
    pub const fn tree(&self) -> Digest {
        self.tree
    }

    /// Borrow the settings the view was made with.
    #[inline]
    pub const fn settings(&self) -> &ViewSettings {
        &self.settings
    }

    /// Return whether the view was materialised as writable.
    #[inline]
    pub const fn writable(&self) -> bool {
        self.settings.writable
    }

    /// Return the profile that decides how names are written to disk and read back.
    #[inline]
    pub const fn profile(&self) -> Profile {
        self.settings.profile
    }

    /// Return whether conflicts without a form on disk get a sidecar file for each side.
    #[inline]
    pub const fn materialize_sides(&self) -> bool {
        self.settings.materialize_sides
    }

    /// Borrow normalized sparse checkout prefixes.
    #[inline]
    pub fn paths(&self) -> &[String] {
        &self.settings.paths
    }

    /// Borrow unresolved conflicts keyed by logical relative path.
    #[inline]
    pub const fn conflicts(&self) -> &BTreeMap<String, ViewConflict> {
        &self.conflicts
    }

    /// Encode this view record as deterministic CBOR bytes.
    pub fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(256);
        let mut count = 3 + self.settings.key_count();
        if !self.conflicts.is_empty() {
            count += 1;
        }
        let mut writer = Writer::new(&mut out);
        writer
            .write_map(count, |map| {
                map.write_str("at", &self.at)?;
                map.write_str("id", &self.id)?;
                map.write_bytes("tree", self.tree.as_bytes())?;
                self.settings.write_paths(map)?;
                map.write_str("profile", self.settings.profile.as_str())?;
                map.write_bool("writable", self.settings.writable)?;
                if !self.conflicts.is_empty() {
                    map.write_entry("conflicts", |w| write_conflicts_map(w, &self.conflicts))?;
                }
                map.write_bool("materialize_sides", self.settings.materialize_sides)
            })
            .expect("view_record map");
        writer.finish().expect("view_record writer finish");
        out
    }

    /// Decode and validate a [`ViewRecord`] using `algorithm` for its raw 32-byte `tree`
    /// digest.
    pub fn decode(data: &[u8], algorithm: Algorithm) -> Result<Self> {
        let mut reader = validate_cbor(data, "view record")?;
        if reader.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "view record must be a CBOR map",
            ));
        }
        let mut map = reader.read_map().expect("validated view record map");

        let mut at = None;
        let mut id = None;
        let mut tree = None;
        let mut settings = SettingsReader::default();
        let mut conflicts = BTreeMap::new();

        while let Some((key, val)) = map.next_entry().expect("validated view record entry") {
            match key {
                "at" => at = Some(read_text(val, "view_record.at", true)?.to_owned()),
                "id" => id = Some(read_text(val, "view_record.id", true)?.to_owned()),
                "tree" => {
                    let bytes = read_digest32(val, "view_record.tree")?;
                    tree = Some(Digest::from_array_unchecked(algorithm, bytes));
                }
                "conflicts" => conflicts = read_conflicts_map(val, "view_record.conflicts")?,
                other => settings.read(other, val, "view_record")?,
            }
        }
        map.finish().expect("validated view record map finish");
        reader
            .finish()
            .expect("validated view record reader finish");

        let (Some(vid), Some(at_s), Some(tr), Some(settings)) = (id, at, tree, settings.finish())
        else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                "view record is missing required keys",
            ));
        };
        Self::new(vid, at_s, tr, settings, conflicts)
    }
}

/// Racy-clean per-file stat snapshot stored inside `index/stat/<sha256(at)>.cbor`.
#[cfg(any(feature = "fs", test))]
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) struct StatCacheEntry {
    /// File size in bytes.
    pub size: u64,
    /// Modification timestamp in nanoseconds.
    pub mtime_ns: i128,
    /// Metadata change timestamp in nanoseconds (`0` when unavailable).
    pub ctime_ns: i128,
    /// Filesystem inode / file index (`0` when unavailable).
    pub ino: u64,
    /// Cached 32-byte blob or `SRR1` recipe digest.
    pub digest: [u8; DIGEST_SIZE],
    /// Cached executable bit.
    pub executable: bool,
    /// Cached `SRR1` chunked-recipe flag (`EntryKind::ChunkedBlob` / `ChunkedExecutable`).
    pub chunked: bool,
}

/// Racy-clean stat cache persisted at `index/stat/<sha256(resolved_at)>.cbor`.
#[cfg(any(feature = "fs", test))]
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct StatCache {
    /// Cache write barrier timestamp in nanoseconds.
    pub synced_at_ns: u64,
    /// Per-file entries keyed by relative POSIX path.
    pub entries: BTreeMap<String, StatCacheEntry>,
}

#[cfg(any(feature = "fs", test))]
impl StatCache {
    /// Encode this stat cache as deterministic CBOR bytes.
    pub(crate) fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(64 + self.entries.len() * 80);
        let mut writer = Writer::new(&mut out);
        let mut pairs: Vec<(&str, &StatCacheEntry)> =
            self.entries.iter().map(|(k, v)| (k.as_str(), v)).collect();
        sort_by_canonical_key(&mut pairs);
        writer
            .write_map(2, |map| {
                map.write_map("entries", pairs.len() as u64, |emap| {
                    for (rel, row) in pairs {
                        let flags = u64::from(row.executable) | (u64::from(row.chunked) << 1);
                        emap.write_array(rel, 6, |arr| {
                            arr.write_u64(row.size)?;
                            arr.write_i128(row.mtime_ns)?;
                            arr.write_i128(row.ctime_ns)?;
                            arr.write_u64(row.ino)?;
                            arr.write_bytes(&row.digest)?;
                            arr.write_u64(flags)
                        })?;
                    }
                    Ok(())
                })?;
                map.write_u64("synced_at_ns", self.synced_at_ns)
            })
            .expect("stat_cache map");
        writer.finish().expect("stat_cache writer finish");
        out
    }

    /// Best-effort decode of a stat cache snapshot, returning `None` on malformed or
    /// incompatible contents so callers fall back cleanly to re-hashing.
    pub(crate) fn decode_lossy(data: &[u8]) -> Option<Self> {
        let mut reader = validate_cbor(data, "stat_cache").ok()?;
        let mut map = reader.read_map().ok()?;
        let mut synced_at_ns: Option<u64> = None;
        let mut entries = BTreeMap::new();

        while let Some((key, val)) = map.next_entry().ok()? {
            match key {
                "synced_at_ns" => synced_at_ns = val.read_u64().ok(),
                "entries" => {
                    let mut emap = val.read_map().ok()?;
                    while let Some((rel, row_r)) = emap.next_entry().ok()? {
                        let Ok(mut arr) = row_r.read_array() else {
                            let _ = row_r.skip();
                            continue;
                        };
                        if arr.len() != 6 {
                            return None;
                        }
                        let size = arr.item().ok()?.read_u64().ok()?;
                        let mtime_ns = arr.item().ok()?.read_i128().ok()?;
                        let ctime_ns = arr.item().ok()?.read_i128().ok()?;
                        let ino = arr.item().ok()?.read_u64().ok()?;
                        let d_bytes = arr.item().ok()?.read_bytes().ok()?;
                        let flag_item = arr.item().ok()?;
                        let (executable, chunked) = match flag_item.peek_kind().ok()? {
                            ItemKind::Bool => (flag_item.read_bool().ok()?, false),
                            ItemKind::Int => {
                                let bits = flag_item.read_u64().ok()?;
                                if bits > 3 {
                                    return None;
                                }
                                ((bits & 1) != 0, (bits & 2) != 0)
                            }
                            _ => return None,
                        };
                        arr.finish().ok()?;
                        if let Ok(digest) = <[u8; DIGEST_SIZE]>::try_from(d_bytes) {
                            entries.insert(
                                rel.to_owned(),
                                StatCacheEntry {
                                    size,
                                    mtime_ns,
                                    ctime_ns,
                                    ino,
                                    digest,
                                    executable,
                                    chunked,
                                },
                            );
                        }
                    }
                    emap.finish().ok()?;
                }
                _ => {
                    val.skip().ok()?;
                }
            }
        }
        map.finish().ok()?;
        Some(Self {
            synced_at_ns: synced_at_ns?,
            entries,
        })
    }
}
