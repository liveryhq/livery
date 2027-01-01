//! Orthogonal namespace configuration and store-level storage policy codecs
//! (`spec/policy.md`).

use std::collections::BTreeSet;
use std::fmt;
use std::str::FromStr;

use livery_cbor::{ItemKind, MapWriter, Reader, Writer, is_canonical_key_order};
#[cfg(feature = "fs")]
use livery_os::Durability;

use crate::cbor_util::validate_cbor;
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::Profile;

/// Default size ceiling (`64 KiB`) below which objects pack into `.pack` files.
pub const DEFAULT_PACK_THRESHOLD: u64 = 65_536;
/// Default rolling output `.pack` size target (`64 MiB`) during compaction.
pub const DEFAULT_PACK_TARGET: u64 = 64 * 1024 * 1024;
/// Recommended opt-in `collect()` FastCDC `SRR1` chunking threshold (`4 MiB`).
pub const DEFAULT_CHUNK_THRESHOLD: u64 = 4 * 1024 * 1024;
/// Default minimum zstd compression savings percentage (`5%`).
pub const DEFAULT_MIN_SAVINGS_PCT: u8 = 5;
/// Default zstd compression level (`3`).
pub const DEFAULT_ZSTD_LEVEL: i32 = 3;

const _: () = assert!(is_canonical_key_order(&[
    "merge",
    "history",
    "profile",
    "mutation",
    "durability",
    "history_window",
    "required_annotations",
]));

const _: () = assert!(is_canonical_key_order(&[
    "zstd_level",
    "pack_target",
    "pack_threshold",
    "chunk_threshold",
    "min_savings_pct",
    "default_namespace",
]));

/// Mutation rule governing ref updates inside a namespace.
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum MutationMode {
    /// Ref key may be bound once; rebinding to a different digest is refused.
    WriteOnce,
    /// Ref updates must fast-forward from the current version head.
    #[default]
    Monotone,
    /// Arbitrary compare-and-swap updates and deletions are permitted.
    Volatile,
}

impl MutationMode {
    /// Return the canonical wire spelling (`"write-once"`, `"monotone"`, `"volatile"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::WriteOnce => "write-once",
            Self::Monotone => "monotone",
            Self::Volatile => "volatile",
        }
    }

    /// Parse a wire string using `unknown_kind` on mismatch.
    pub fn parse(s: &str) -> Result<Self> {
        Self::parse_with_kind(s, FormatErrorKind::UnknownKind)
    }

    pub(crate) fn parse_with_kind(s: &str, err_kind: FormatErrorKind) -> Result<Self> {
        match s {
            "write-once" => Ok(Self::WriteOnce),
            "monotone" => Ok(Self::Monotone),
            "volatile" => Ok(Self::Volatile),
            _ => Err(StoreError::format(
                err_kind,
                format!("namespace.mutation {s:?} is invalid"),
            )),
        }
    }
}

impl fmt::Display for MutationMode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for MutationMode {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

/// Merge strategy applied when concurrent ref updates race on a namespace.
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum MergeMode {
    /// Last-writer-wins over the namespace `ProllyMap`.
    Lww,
    /// Record sorted conflict digest lists on concurrent collisions.
    #[default]
    Conflict,
    /// Union disjoint ref keys and refuse or merge overlapping keys.
    MapUnion,
}

impl MergeMode {
    /// Return the canonical wire spelling (`"lww"`, `"conflict"`, `"map-union"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Lww => "lww",
            Self::Conflict => "conflict",
            Self::MapUnion => "map-union",
        }
    }

    /// Parse a wire string using `unknown_kind` on mismatch.
    pub fn parse(s: &str) -> Result<Self> {
        Self::parse_with_kind(s, FormatErrorKind::UnknownKind)
    }

    pub(crate) fn parse_with_kind(s: &str, err_kind: FormatErrorKind) -> Result<Self> {
        match s {
            "lww" => Ok(Self::Lww),
            "conflict" => Ok(Self::Conflict),
            "map-union" => Ok(Self::MapUnion),
            _ => Err(StoreError::format(
                err_kind,
                format!("namespace.merge {s:?} is invalid"),
            )),
        }
    }
}

impl fmt::Display for MergeMode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for MergeMode {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

/// Version-history retention policy for a namespace.
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum HistoryMode {
    /// Keep the full `SRV1` parent DAG.
    #[default]
    Full,
    /// Retain `history_window` ancestors and record local `PrunedCut` markers beyond it.
    Window,
    /// Emit parentless `SRV1` versions for immediate reclamation on `sweep`.
    None,
}

impl HistoryMode {
    /// Return the canonical wire spelling (`"full"`, `"window"`, `"none"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Full => "full",
            Self::Window => "window",
            Self::None => "none",
        }
    }

    /// Parse a wire string using `unknown_kind` on mismatch.
    pub fn parse(s: &str) -> Result<Self> {
        Self::parse_with_kind(s, FormatErrorKind::UnknownKind)
    }

    pub(crate) fn parse_with_kind(s: &str, err_kind: FormatErrorKind) -> Result<Self> {
        match s {
            "full" => Ok(Self::Full),
            "window" => Ok(Self::Window),
            "none" => Ok(Self::None),
            _ => Err(StoreError::format(
                err_kind,
                format!("namespace.history {s:?} is invalid"),
            )),
        }
    }
}

impl fmt::Display for HistoryMode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for HistoryMode {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

/// Flush and fsync durability policy applied on store writes.
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum DurabilityMode {
    /// Full hardware flush (`F_FULLFSYNC` on macOS, `fsync` + parent dir sync elsewhere).
    #[default]
    Full,
    /// OS buffer flush without hardware barrier (`Durability::Os`).
    Os,
    /// Skip explicit fsync barriers for ephemeral scratch workloads.
    None,
}

impl DurabilityMode {
    /// Return the canonical wire spelling (`"full"`, `"os"`, `"none"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Full => "full",
            Self::Os => "os",
            Self::None => "none",
        }
    }

    /// Map this mode to the lower-level [`livery_os::Durability`] used for atomic files.
    #[cfg(feature = "fs")]
    #[inline]
    pub const fn to_os_durability(self) -> Durability {
        match self {
            Self::Full => Durability::Full,
            Self::Os | Self::None => Durability::Os,
        }
    }

    /// Parse a wire string using `unknown_kind` on mismatch.
    pub fn parse(s: &str) -> Result<Self> {
        Self::parse_with_kind(s, FormatErrorKind::UnknownKind)
    }

    pub(crate) fn parse_with_kind(s: &str, err_kind: FormatErrorKind) -> Result<Self> {
        match s {
            "full" => Ok(Self::Full),
            "os" => Ok(Self::Os),
            "none" => Ok(Self::None),
            _ => Err(StoreError::format(
                err_kind,
                format!("namespace.durability {s:?} is invalid"),
            )),
        }
    }
}

impl fmt::Display for DurabilityMode {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for DurabilityMode {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

/// Orthogonal mutation, merge, history, durability, profile, and annotation policy for
/// one ref namespace.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct NamespaceConfig {
    mutation: MutationMode,
    merge: MergeMode,
    history: HistoryMode,
    history_window: Option<u64>,
    durability: DurabilityMode,
    profile: Profile,
    required_annotations: Vec<String>,
}

impl Default for NamespaceConfig {
    fn default() -> Self {
        Self {
            mutation: MutationMode::Monotone,
            merge: MergeMode::Conflict,
            history: HistoryMode::Full,
            history_window: None,
            durability: DurabilityMode::Full,
            profile: Profile::Portable,
            required_annotations: Vec::new(),
        }
    }
}

impl NamespaceConfig {
    /// Construct and validate a [`NamespaceConfig`].
    pub fn new(
        mutation: MutationMode,
        merge: MergeMode,
        history: HistoryMode,
        history_window: Option<u64>,
        durability: DurabilityMode,
        profile: Profile,
        required_annotations: Vec<String>,
    ) -> Result<Self> {
        match (history, history_window) {
            (HistoryMode::Window, Some(w)) if w >= 1 => {}
            (HistoryMode::Window, _) => {
                return Err(StoreError::format(
                    FormatErrorKind::OutOfRange,
                    "namespace.history_window must be >= 1 when history is \"window\"",
                ));
            }
            (_, Some(_)) => {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidKey,
                    "namespace.history_window is only valid when history is \"window\"",
                ));
            }
            (_, None) => {}
        }
        let mut seen = BTreeSet::new();
        for key in &required_annotations {
            if key.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidPolicy,
                    "namespace.required_annotations entries must be non-empty strings",
                ));
            }
            if !seen.insert(key.as_str()) {
                return Err(StoreError::format(
                    FormatErrorKind::DuplicateEntry,
                    format!("namespace.required_annotations contains duplicate {key:?}"),
                ));
            }
        }
        Ok(Self {
            mutation,
            merge,
            history,
            history_window,
            durability,
            profile,
            required_annotations,
        })
    }

    /// Return the namespace [`MutationMode`].
    #[inline]
    pub const fn mutation(&self) -> MutationMode {
        self.mutation
    }

    /// Return the namespace [`MergeMode`].
    #[inline]
    pub const fn merge(&self) -> MergeMode {
        self.merge
    }

    /// Return the namespace [`HistoryMode`].
    #[inline]
    pub const fn history(&self) -> HistoryMode {
        self.history
    }

    /// Return `history_window` when `history == HistoryMode::Window`.
    #[inline]
    pub const fn history_window(&self) -> Option<u64> {
        self.history_window
    }

    /// Return the namespace [`DurabilityMode`].
    #[inline]
    pub const fn durability(&self) -> DurabilityMode {
        self.durability
    }

    /// Return the namespace entry-name [`Profile`].
    #[inline]
    pub const fn profile(&self) -> Profile {
        self.profile
    }

    /// Return required annotation claim keys.
    #[inline]
    pub fn required_annotations(&self) -> &[String] {
        &self.required_annotations
    }

    pub(crate) fn write_cbor(
        &self,
        writer: &mut Writer<'_>,
    ) -> std::result::Result<(), livery_cbor::CodecError> {
        let mut count = 5u64;
        if self.history_window.is_some() {
            count += 1;
        }
        if !self.required_annotations.is_empty() {
            count += 1;
        }
        writer.write_map(count, |map| self.write_fields(map))
    }

    fn write_fields(
        &self,
        map: &mut MapWriter<'_>,
    ) -> std::result::Result<(), livery_cbor::CodecError> {
        map.write_str("merge", self.merge.as_str())?;
        map.write_str("history", self.history.as_str())?;
        map.write_str("profile", self.profile.as_str())?;
        map.write_str("mutation", self.mutation.as_str())?;
        map.write_str("durability", self.durability.as_str())?;
        if let Some(w) = self.history_window {
            map.write_u64("history_window", w)?;
        }
        if !self.required_annotations.is_empty() {
            let mut sorted: Vec<&str> = self
                .required_annotations
                .iter()
                .map(String::as_str)
                .collect();
            sorted.sort_unstable();
            map.write_array("required_annotations", sorted.len() as u64, |arr| {
                for item in sorted {
                    arr.write_str(item)?;
                }
                Ok(())
            })?;
        }
        Ok(())
    }

    /// Encode this namespace configuration as deterministic CBOR bytes.
    pub fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(128);
        let mut writer = Writer::new(&mut out);
        self.write_cbor(&mut writer).expect("namespace map");
        writer.finish().expect("namespace writer finish");
        out
    }

    pub(crate) fn read_cbor(reader: &mut Reader<'_>) -> Result<Self> {
        if reader.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "namespace config must be a CBOR map",
            ));
        }
        let mut map = reader.read_map().expect("validated namespace config map");

        let mut mutation: Option<MutationMode> = None;
        let mut merge: Option<MergeMode> = None;
        let mut history: Option<HistoryMode> = None;
        let mut durability: Option<DurabilityMode> = None;
        let mut profile: Option<Profile> = None;
        let mut history_window: Option<u64> = None;
        let mut has_window_key = false;
        let mut required_annotations: Vec<String> = Vec::new();

        while let Some((key, val)) = map.next_entry().expect("validated namespace config entry") {
            match key {
                "merge" => {
                    if val.peek_kind().ok() != Some(ItemKind::Text) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidPolicy,
                            "namespace.merge must be a string",
                        ));
                    }
                    let s = val.read_str().expect("validated namespace.merge");
                    merge = Some(MergeMode::parse_with_kind(
                        s,
                        FormatErrorKind::InvalidPolicy,
                    )?);
                }
                "history" => {
                    if val.peek_kind().ok() != Some(ItemKind::Text) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidPolicy,
                            "namespace.history must be a string",
                        ));
                    }
                    let s = val.read_str().expect("validated namespace.history");
                    history = Some(HistoryMode::parse_with_kind(
                        s,
                        FormatErrorKind::InvalidPolicy,
                    )?);
                }
                "profile" => {
                    if val.peek_kind().ok() != Some(ItemKind::Text) {
                        return Err(StoreError::format(
                            FormatErrorKind::UnknownProfile,
                            "namespace.profile must be a string",
                        ));
                    }
                    let s = val.read_str().expect("validated namespace.profile");
                    profile = Some(Profile::parse(s)?);
                }
                "mutation" => {
                    if val.peek_kind().ok() != Some(ItemKind::Text) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidPolicy,
                            "namespace.mutation must be a string",
                        ));
                    }
                    let s = val.read_str().expect("validated namespace.mutation");
                    mutation = Some(MutationMode::parse_with_kind(
                        s,
                        FormatErrorKind::InvalidPolicy,
                    )?);
                }
                "durability" => {
                    if val.peek_kind().ok() != Some(ItemKind::Text) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidPolicy,
                            "namespace.durability must be a string",
                        ));
                    }
                    let s = val.read_str().expect("validated namespace.durability");
                    durability = Some(DurabilityMode::parse_with_kind(
                        s,
                        FormatErrorKind::InvalidPolicy,
                    )?);
                }
                "history_window" => {
                    has_window_key = true;
                    if val.peek_kind().ok() != Some(ItemKind::Int) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidPolicy,
                            "namespace.history_window must be an integer",
                        ));
                    }
                    let w = val.read_u64().map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::OutOfRange,
                            "namespace.history_window must be >= 1",
                        )
                    })?;
                    history_window = Some(w);
                }
                "required_annotations" => {
                    if val.peek_kind().ok() != Some(ItemKind::Array) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidPolicy,
                            "namespace.required_annotations must be a list",
                        ));
                    }
                    let mut arr = val
                        .read_array()
                        .expect("validated namespace.required_annotations");
                    let mut items: Vec<String> = Vec::with_capacity(arr.bounded_capacity());
                    while let Some(elem) = arr
                        .next_item()
                        .expect("validated namespace.required_annotations item")
                    {
                        if elem.peek_kind().ok() != Some(ItemKind::Text) {
                            return Err(StoreError::format(
                                FormatErrorKind::InvalidPolicy,
                                "namespace.required_annotations items must be strings",
                            ));
                        }
                        let s = elem
                            .read_str()
                            .expect("validated namespace.required_annotations str");
                        if let Some(prev) = items.last()
                            && s < prev.as_str()
                        {
                            return Err(StoreError::format(
                                FormatErrorKind::UnsortedEntries,
                                "namespace.required_annotations must be sorted",
                            ));
                        }
                        items.push(s.to_owned());
                    }
                    arr.finish()
                        .expect("validated namespace.required_annotations finish");
                    required_annotations = items;
                }
                other => {
                    return Err(StoreError::format(
                        FormatErrorKind::InvalidKey,
                        format!("namespace config has invalid key {other:?}"),
                    ));
                }
            }
        }
        map.finish().expect("validated namespace config map finish");

        let (Some(mut_m), Some(mrg_m), Some(hist_m), Some(dur_m), Some(prof)) =
            (mutation, merge, history, durability, profile)
        else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                "namespace config is missing required keys",
            ));
        };
        if has_window_key && hist_m != HistoryMode::Window {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                "namespace.history_window is only valid when history is \"window\"",
            ));
        }
        Self::new(
            mut_m,
            mrg_m,
            hist_m,
            history_window,
            dur_m,
            prof,
            required_annotations,
        )
    }

    /// Decode and validate a CBOR-encoded [`NamespaceConfig`].
    pub fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "namespace config")?;
        let cfg = Self::read_cbor(&mut reader)?;
        reader.finish().expect("validated namespace config finish");
        Ok(cfg)
    }
}

/// Store-level packing, compression, FastCDC chunking, and default namespace policy.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct StoragePolicy {
    pack_threshold: u64,
    pack_target: u64,
    min_savings_pct: u8,
    zstd_level: i32,
    default_namespace: NamespaceConfig,
    chunk_threshold: Option<u64>,
}

impl Default for StoragePolicy {
    fn default() -> Self {
        Self {
            pack_threshold: DEFAULT_PACK_THRESHOLD,
            pack_target: DEFAULT_PACK_TARGET,
            min_savings_pct: DEFAULT_MIN_SAVINGS_PCT,
            zstd_level: DEFAULT_ZSTD_LEVEL,
            default_namespace: NamespaceConfig::default(),
            chunk_threshold: None,
        }
    }
}

impl StoragePolicy {
    /// Construct and validate a [`StoragePolicy`].
    pub fn new(
        pack_threshold: u64,
        pack_target: u64,
        min_savings_pct: u8,
        zstd_level: i32,
        default_namespace: NamespaceConfig,
        chunk_threshold: Option<u64>,
    ) -> Result<Self> {
        if pack_target < 4096 {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("policy.pack_target ({pack_target}) must be >= 4096"),
            ));
        }
        if min_savings_pct > 100 {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("policy.min_savings_pct ({min_savings_pct}) must be <= 100"),
            ));
        }
        if !(1..=22).contains(&zstd_level) {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("policy.zstd_level ({zstd_level}) must be in 1..=22"),
            ));
        }
        if matches!(chunk_threshold, Some(0)) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPolicy,
                "policy.chunk_threshold must be >= 1 when set",
            ));
        }
        Ok(Self {
            pack_threshold,
            pack_target,
            min_savings_pct,
            zstd_level,
            default_namespace,
            chunk_threshold,
        })
    }

    /// Return `pack_threshold`: the largest size in bytes of an object that goes in a
    /// pack (`65536` by default).
    ///
    /// The chunks and recipes of a chunked file go in packs whatever their size.
    #[inline]
    pub const fn pack_threshold(&self) -> u64 {
        self.pack_threshold
    }

    /// Return `pack_target`: how many bytes of payload a pack has at most (`64 MiB` by
    /// default).
    ///
    /// A single larger object has a pack of its own. An open batch keeps up to this many
    /// bytes in memory before it writes a pack.
    #[inline]
    pub const fn pack_target(&self) -> u64 {
        self.pack_target
    }

    /// Return the least percentage that compression must save, `0..=100` (`5` by default).
    /// Content that saves less is stored uncompressed.
    #[inline]
    pub const fn min_savings_pct(&self) -> u8 {
        self.min_savings_pct
    }

    /// Return the zstd compression level, `1..=22` (`3` by default).
    #[inline]
    pub const fn zstd_level(&self) -> i32 {
        self.zstd_level
    }

    /// Borrow the default [`NamespaceConfig`].
    #[inline]
    pub const fn default_namespace(&self) -> &NamespaceConfig {
        &self.default_namespace
    }

    /// Return the size in bytes from which files are split into chunks, or `None` (the default)
    /// when none are. [`DEFAULT_CHUNK_THRESHOLD`] is the recommended size.
    #[inline]
    pub const fn chunk_threshold(&self) -> Option<u64> {
        self.chunk_threshold
    }

    /// Encode this storage policy as deterministic CBOR bytes.
    pub fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(256);
        let count = if self.chunk_threshold.is_some() { 6 } else { 5 };
        let mut writer = Writer::new(&mut out);
        writer
            .write_map(count, |map| {
                map.write_i64("zstd_level", i64::from(self.zstd_level))?;
                map.write_u64("pack_target", self.pack_target)?;
                map.write_u64("pack_threshold", self.pack_threshold)?;
                if let Some(ct) = self.chunk_threshold {
                    map.write_u64("chunk_threshold", ct)?;
                }
                map.write_u64("min_savings_pct", u64::from(self.min_savings_pct))?;
                map.write_entry("default_namespace", |vw| {
                    self.default_namespace.write_cbor(vw)
                })
            })
            .expect("policy map");
        writer.finish().expect("policy writer finish");
        out
    }

    /// Decode and validate a CBOR-encoded [`StoragePolicy`].
    pub fn decode(data: &[u8]) -> Result<Self> {
        let mut reader = validate_cbor(data, "storage policy")?;
        if reader.peek_kind().ok() != Some(ItemKind::Map) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "storage policy must be a CBOR map",
            ));
        }
        let mut map = reader.read_map().expect("validated storage policy map");

        let mut zstd_level: Option<i32> = None;
        let mut pack_target: Option<u64> = None;
        let mut pack_threshold: Option<u64> = None;
        let mut chunk_threshold: Option<u64> = None;
        let mut min_savings_pct: Option<u8> = None;
        let mut default_namespace: Option<NamespaceConfig> = None;

        while let Some((key, val)) = map.next_entry().expect("validated storage policy entry") {
            match key {
                "zstd_level" => {
                    if val.peek_kind().ok() != Some(ItemKind::Int) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "policy.zstd_level must be an integer",
                        ));
                    }
                    let v = val.read_i64().map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::OutOfRange,
                            "policy.zstd_level out of range",
                        )
                    })?;
                    let lvl = i32::try_from(v).map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::OutOfRange,
                            "policy.zstd_level out of range",
                        )
                    })?;
                    zstd_level = Some(lvl);
                }
                "pack_target" => {
                    if val.peek_kind().ok() != Some(ItemKind::Int) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "policy.pack_target must be an integer",
                        ));
                    }
                    let v = val.read_u64().map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::OutOfRange,
                            "policy.pack_target must be >= 4096",
                        )
                    })?;
                    pack_target = Some(v);
                }
                "pack_threshold" => {
                    if val.peek_kind().ok() != Some(ItemKind::Int) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "policy.pack_threshold must be an integer",
                        ));
                    }
                    let v = val.read_u64().map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::OutOfRange,
                            "policy.pack_threshold must be >= 0",
                        )
                    })?;
                    pack_threshold = Some(v);
                }
                "chunk_threshold" => {
                    if val.peek_kind().ok() != Some(ItemKind::Int) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidPolicy,
                            "policy.chunk_threshold must be a positive integer",
                        ));
                    }
                    let v = val.read_u64().map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::InvalidPolicy,
                            "policy.chunk_threshold must be a positive integer",
                        )
                    })?;
                    chunk_threshold = Some(v);
                }
                "min_savings_pct" => {
                    if val.peek_kind().ok() != Some(ItemKind::Int) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "policy.min_savings_pct must be an integer",
                        ));
                    }
                    let v = val.read_i64().map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::OutOfRange,
                            "policy.min_savings_pct must be in 0..=100",
                        )
                    })?;
                    let pct = u8::try_from(v).map_err(|_| {
                        StoreError::format(
                            FormatErrorKind::OutOfRange,
                            "policy.min_savings_pct must be in 0..=100",
                        )
                    })?;
                    min_savings_pct = Some(pct);
                }
                "default_namespace" => {
                    default_namespace = Some(NamespaceConfig::read_cbor(val)?);
                }
                other => {
                    return Err(StoreError::format(
                        FormatErrorKind::InvalidKey,
                        format!("storage policy has invalid key {other:?}"),
                    ));
                }
            }
        }
        map.finish().expect("validated storage policy map finish");
        reader.finish().expect("validated storage policy finish");

        let (Some(pt), Some(ptarg), Some(msp), Some(zl), Some(dns)) = (
            pack_threshold,
            pack_target,
            min_savings_pct,
            zstd_level,
            default_namespace,
        ) else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                "storage policy is missing required keys",
            ));
        };
        Self::new(pt, ptarg, msp, zl, dns, chunk_threshold)
    }
}
