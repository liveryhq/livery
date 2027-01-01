//! Flat directory tree codec (`SRT1`), algebraic `KIND_CONFLICT` simplification, and
//! zero-allocation borrowed [`TreeRef`] / [`EntryRef`] (`spec/tree.md`).

use std::collections::BTreeMap;
use std::fmt;

use livery_cbor::{ArrayWriter, ItemKind, Reader, Writer};

use crate::cbor_util::{read_uint, sort_by_canonical_key, validate_cbor};
use crate::digest::DIGEST_SIZE;
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::{Profile, validate_name};
use crate::nfc::is_nfc;

/// 4-byte CBOR magic tag identifying a flat directory tree (`b"SRT1"`).
pub const MAGIC_TREE: &[u8; 4] = b"SRT1";
/// Maximum entry count allowed in a flat `SRT1` tree (`256`); larger directories spill to
/// `SRP1` (`MapKind::Directory`).
pub const MAX_FLAT_TREE_ENTRIES: usize = 256;
/// Maximum encoded byte length allowed for a flat `SRT1` tree (`16 KiB`).
pub const MAX_FLAT_TREE_BYTES: usize = 16_384;

/// Discriminant tag for an entry inside an `SRT1` tree or `SRP1` directory leaf.
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[repr(u8)]
#[non_exhaustive]
pub enum EntryKind {
    /// Regular non-executable file (`0`).
    Blob = 0,
    /// Executable regular file (`1`).
    Executable = 1,
    /// Nested flat `SRT1` directory (`2`).
    Tree = 2,
    /// Relative UTF-8 NFC symbolic link (`3`).
    Symlink = 3,
    /// Sub-version pointer (`4`).
    Version = 4,
    /// Nested `SRP1` (`MapKind::Directory`) large directory (`5`).
    LargeDir = 5,
    /// Algebraic multiset merge conflict (`6`).
    Conflict = 6,
    /// `SRR1` chunked non-executable regular file (`7`).
    ChunkedBlob = 7,
    /// `SRR1` chunked executable regular file (`8`).
    ChunkedExecutable = 8,
    /// Block device node (`16`).
    BlockDev = 16,
    /// Character device node (`17`).
    CharDev = 17,
    /// Named pipe / FIFO (`18`).
    Fifo = 18,
    /// Unix domain socket marker (`19`).
    Socket = 19,
    /// Overlay whiteout marker (`20`).
    Whiteout = 20,
}

impl EntryKind {
    /// Convert a wire integer into an [`EntryKind`].
    pub fn from_u64(raw: u64) -> Result<Self> {
        match raw {
            0 => Ok(Self::Blob),
            1 => Ok(Self::Executable),
            2 => Ok(Self::Tree),
            3 => Ok(Self::Symlink),
            4 => Ok(Self::Version),
            5 => Ok(Self::LargeDir),
            6 => Ok(Self::Conflict),
            7 => Ok(Self::ChunkedBlob),
            8 => Ok(Self::ChunkedExecutable),
            16 => Ok(Self::BlockDev),
            17 => Ok(Self::CharDev),
            18 => Ok(Self::Fifo),
            19 => Ok(Self::Socket),
            20 => Ok(Self::Whiteout),
            _ => Err(StoreError::format(
                FormatErrorKind::UnknownKind,
                format!("unknown tree entry kind {raw}"),
            )),
        }
    }

    /// Return the numeric wire discriminant.
    #[inline]
    pub const fn to_u8(self) -> u8 {
        self as u8
    }

    /// Return the lowercase diagnostic name of this entry kind.
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Blob => "blob",
            Self::Executable => "executable",
            Self::Tree => "tree",
            Self::Symlink => "symlink",
            Self::Version => "version",
            Self::LargeDir => "large_dir",
            Self::Conflict => "conflict",
            Self::ChunkedBlob => "chunked_blob",
            Self::ChunkedExecutable => "chunked_executable",
            Self::BlockDev => "block_dev",
            Self::CharDev => "char_dev",
            Self::Fifo => "fifo",
            Self::Socket => "socket",
            Self::Whiteout => "whiteout",
        }
    }

    /// Return `true` when entries of this kind carry `(size, digest, ?aliases)` and
    /// contribute to `Tree::byte_total`.
    #[inline]
    pub const fn is_sized(self) -> bool {
        matches!(
            self,
            Self::Blob
                | Self::Executable
                | Self::Tree
                | Self::Version
                | Self::LargeDir
                | Self::ChunkedBlob
                | Self::ChunkedExecutable
        )
    }

    /// Return `true` when this entry represents a regular or chunked file (`Blob`,
    /// `Executable`, `ChunkedBlob`, or `ChunkedExecutable`).
    #[inline]
    pub const fn is_file(self) -> bool {
        matches!(
            self,
            Self::Blob | Self::Executable | Self::ChunkedBlob | Self::ChunkedExecutable
        )
    }

    /// Return `true` when this entry names an `SRR1` chunked recipe (`ChunkedBlob` or
    /// `ChunkedExecutable`).
    #[inline]
    pub const fn is_chunked(self) -> bool {
        matches!(self, Self::ChunkedBlob | Self::ChunkedExecutable)
    }

    /// Return `true` when this entry carries the executable bit (`Executable` or
    /// `ChunkedExecutable`).
    #[inline]
    pub const fn is_executable(self) -> bool {
        matches!(self, Self::Executable | Self::ChunkedExecutable)
    }

    /// Return `true` when this entry kind is stored in trees without materialising a
    /// working-tree filesystem node (`Version`, devices, and markers).
    #[inline]
    pub const fn is_parked(self) -> bool {
        matches!(
            self,
            Self::Version
                | Self::BlockDev
                | Self::CharDev
                | Self::Fifo
                | Self::Socket
                | Self::Whiteout
        )
    }

    /// Return `true` when entries of this kind carry `(major, minor)` device numbers.
    #[inline]
    pub const fn is_device(self) -> bool {
        matches!(self, Self::BlockDev | Self::CharDev)
    }

    /// Return `true` when entries of this kind carry no payload fields beyond `name`.
    #[inline]
    pub const fn is_marker(self) -> bool {
        matches!(self, Self::Fifo | Self::Socket | Self::Whiteout)
    }
}

impl fmt::Display for EntryKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Validate a relative Unicode NFC symlink target with no NUL bytes.
pub(crate) fn check_symlink_target(target: &str) -> Result<&str> {
    if target.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            "symlink target is empty",
        ));
    }
    if target.bytes().any(|b| b == 0) {
        return Err(StoreError::format(
            FormatErrorKind::ForbiddenChar,
            "symlink target contains NUL",
        ));
    }
    if target.starts_with('/') {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            format!("symlink target {target:?} is absolute"),
        ));
    }
    if !is_nfc(target) {
        return Err(StoreError::format(
            FormatErrorKind::NotNfc,
            format!("symlink target {target:?} is not in Unicode NFC"),
        ));
    }
    Ok(target)
}

#[derive(Copy, Clone)]
pub(crate) struct ParsedTailRef<'a> {
    pub(crate) size: u64,
    pub(crate) digest: Option<&'a [u8; DIGEST_SIZE]>,
    pub(crate) target: Option<&'a str>,
    pub(crate) major: u64,
    pub(crate) minor: u64,
    pub(crate) aliases_raw: Option<&'a [u8]>,
}

/// Validate and borrow the remaining fields of a non-conflict entry array in zero heap
/// allocations. `remaining_elems` is the count of elements after `kind` (and `name`, if
/// named).
pub(crate) fn parse_non_conflict_tail_ref<'a>(
    kind: EntryKind,
    arr: &mut livery_cbor::ArrayReader<'_, 'a>,
    prefix: &str,
) -> Result<ParsedTailRef<'a>> {
    let rem = arr.remaining();
    match kind {
        EntryKind::Blob
        | EntryKind::Executable
        | EntryKind::Tree
        | EntryKind::Version
        | EntryKind::LargeDir
        | EntryKind::ChunkedBlob
        | EntryKind::ChunkedExecutable => {
            if rem != 2 && rem != 3 {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    format!("sized {prefix} has wrong number of fields"),
                ));
            }
            let size = read_uint(arr.item().expect("sized size slot"), prefix)?;
            let digest_elem = arr.item().expect("sized digest slot");
            if digest_elem.peek_kind().ok() != Some(ItemKind::Bytes) {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidDigest,
                    format!("{prefix}.digest must be 32 bytes"),
                ));
            }
            let digest_slice = digest_elem.read_bytes().expect("validated digest bytes");
            let Ok(digest_arr) = <&[u8; DIGEST_SIZE]>::try_from(digest_slice) else {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidDigest,
                    format!(
                        "{prefix}.digest must be {DIGEST_SIZE} bytes (got {})",
                        digest_slice.len()
                    ),
                ));
            };
            let mut aliases_raw = None;
            if rem == 3 {
                let alias_elem = arr.item().expect("sized aliases slot");
                if alias_elem.peek_kind().ok() != Some(ItemKind::Map) {
                    return Err(StoreError::format(
                        FormatErrorKind::EmptyCollection,
                        format!("{prefix}.aliases must be a non-empty CBOR map"),
                    ));
                }
                let raw_slice = alias_elem.read_raw().expect("validated aliases raw");
                let mut map_check = Reader::new(raw_slice);
                let mut map = map_check.read_map().expect("validated aliases map");
                if map.is_empty() {
                    return Err(StoreError::format(
                        FormatErrorKind::EmptyCollection,
                        format!("{prefix}.aliases must be a non-empty CBOR map"),
                    ));
                }
                while let Some((k, v)) = map.next_entry().expect("validated aliases entry") {
                    if k.is_empty() || v.peek_kind().ok() != Some(ItemKind::Bytes) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            format!("{prefix}.aliases entries must be (non-empty str -> bytes)"),
                        ));
                    }
                    let _ = v.read_bytes().expect("validated alias bytes");
                }
                map.finish().expect("validated aliases finish");
                aliases_raw = Some(raw_slice);
            }
            Ok(ParsedTailRef {
                size,
                digest: Some(digest_arr),
                target: None,
                major: 0,
                minor: 0,
                aliases_raw,
            })
        }
        EntryKind::Symlink => {
            if rem != 1 {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    format!("symlink {prefix} must carry a single string target"),
                ));
            }
            let target_elem = arr.item().expect("symlink target slot");
            if target_elem.peek_kind().ok() != Some(ItemKind::Text) {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    format!("symlink {prefix} must carry a single string target"),
                ));
            }
            let target = target_elem.read_str().expect("validated symlink target");
            check_symlink_target(target)?;
            Ok(ParsedTailRef {
                size: 0,
                digest: None,
                target: Some(target),
                major: 0,
                minor: 0,
                aliases_raw: None,
            })
        }
        EntryKind::BlockDev | EntryKind::CharDev => {
            if rem != 2 {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    format!("device {prefix} must carry major and minor integers"),
                ));
            }
            let major = read_uint(arr.item().expect("device major slot"), prefix)?;
            let minor = read_uint(arr.item().expect("device minor slot"), prefix)?;
            Ok(ParsedTailRef {
                size: 0,
                digest: None,
                target: None,
                major,
                minor,
                aliases_raw: None,
            })
        }
        EntryKind::Fifo | EntryKind::Socket | EntryKind::Whiteout | EntryKind::Conflict => {
            debug_assert_ne!(kind, EntryKind::Conflict);
            if rem != 0 {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    format!("marker {prefix} must not carry extra fields"),
                ));
            }
            Ok(ParsedTailRef {
                size: 0,
                digest: None,
                target: None,
                major: 0,
                minor: 0,
                aliases_raw: None,
            })
        }
    }
}

/// Validate a single nameless `ConflictTerm` array slice `&'a [u8]` in zero heap
/// allocations.
pub(crate) fn validate_conflict_term_raw(term_raw: &[u8]) -> Result<()> {
    let mut r = Reader::new(term_raw);
    if r.peek_kind().ok() != Some(ItemKind::Array) {
        return Err(StoreError::format(
            FormatErrorKind::WrongArity,
            "conflict term must be a non-empty CBOR array",
        ));
    }
    let mut arr = r.read_array().expect("validated term array");
    if arr.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::WrongArity,
            "conflict term must be a non-empty CBOR array",
        ));
    }
    let kind_elem = arr.item().expect("term kind slot");
    let kind_u64 = read_uint(kind_elem, "term.kind")?;
    let kind = EntryKind::from_u64(kind_u64)?;
    if kind == EntryKind::Conflict {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            "conflict term cannot have KIND_CONFLICT",
        ));
    }
    let _ = parse_non_conflict_tail_ref(kind, &mut arr, "term")?;
    arr.finish().expect("validated term array finish");
    r.finish().expect("validated term finish");
    Ok(())
}

/// Validate `(removes_raw, adds_raw)` CBOR array slices for `KIND_CONFLICT` in zero heap
/// allocations (verifying valid terms, arity, non-decreasing canonical CBOR order, and
/// disjoint multisets).
pub(crate) fn validate_conflict_arrays_raw(
    removes_array_raw: &[u8],
    adds_array_raw: &[u8],
    prefix: &str,
) -> Result<()> {
    let mut rem_count = 0u64;
    {
        let mut r = Reader::new(removes_array_raw);
        let mut arr = r.read_array().expect("validated removes array");
        let mut prev: Option<&[u8]> = None;
        while let Some(elem) = arr.next_item().expect("validated removes item") {
            let term_raw = elem.read_raw().expect("validated removes term raw");
            validate_conflict_term_raw(term_raw)?;
            if let Some(p) = prev
                && term_raw < p
            {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    format!("{prefix} conflict terms must be sorted by canonical CBOR encoding"),
                ));
            }
            prev = Some(term_raw);
            rem_count += 1;
        }
        arr.finish().expect("validated removes finish");
    }

    let mut add_count = 0u64;
    {
        let mut r = Reader::new(adds_array_raw);
        let mut arr = r.read_array().expect("validated adds array");
        let mut prev: Option<&[u8]> = None;
        while let Some(elem) = arr.next_item().expect("validated adds item") {
            let term_raw = elem.read_raw().expect("validated adds term raw");
            validate_conflict_term_raw(term_raw)?;
            if let Some(p) = prev
                && term_raw < p
            {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    format!("{prefix} conflict terms must be sorted by canonical CBOR encoding"),
                ));
            }
            prev = Some(term_raw);
            add_count += 1;
        }
        arr.finish().expect("validated adds finish");
    }

    if add_count < 1 {
        return Err(StoreError::format(
            FormatErrorKind::WrongArity,
            format!("{prefix} requires at least one add term"),
        ));
    }
    if rem_count + add_count < 2 {
        return Err(StoreError::format(
            FormatErrorKind::WrongArity,
            format!("{prefix} requires at least two total terms"),
        ));
    }

    // Two-pointer disjointness check on the two sorted arrays (zero heap allocations).
    let mut r_rem = Reader::new(removes_array_raw);
    let mut a_rem = r_rem.read_array().expect("validated removes array");
    let mut r_add = Reader::new(adds_array_raw);
    let mut a_add = r_add.read_array().expect("validated adds array");

    let mut cur_rem = a_rem
        .next_item()
        .expect("validated removes item")
        .map(|item| item.read_raw().expect("validated removes raw"));
    let mut cur_add = a_add
        .next_item()
        .expect("validated adds item")
        .map(|item| item.read_raw().expect("validated adds raw"));

    while let (Some(rem_s), Some(add_s)) = (cur_rem, cur_add) {
        if rem_s == add_s {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("{prefix} removes and adds must be disjoint"),
            ));
        }
        if rem_s < add_s {
            cur_rem = a_rem
                .next_item()
                .expect("validated removes item")
                .map(|item| item.read_raw().expect("validated removes raw"));
        } else {
            cur_add = a_add
                .next_item()
                .expect("validated adds item")
                .map(|item| item.read_raw().expect("validated adds raw"));
        }
    }
    Ok(())
}

fn decode_aliases_owned(aliases_raw: Option<&[u8]>) -> BTreeMap<String, Vec<u8>> {
    let Some(raw) = aliases_raw else {
        return BTreeMap::new();
    };
    let mut reader = Reader::new(raw);
    let mut map = reader.read_map().expect("validated aliases map");
    let mut out = BTreeMap::new();
    while let Some((k, v)) = map.next_entry().expect("validated aliases entry") {
        let b = v.read_bytes().expect("validated alias bytes");
        out.insert(k.to_owned(), b.to_vec());
    }
    map.finish().expect("validated aliases finish");
    out
}

#[expect(clippy::too_many_arguments)]
fn write_non_conflict_tail_elements(
    arr: &mut ArrayWriter<'_>,
    kind: EntryKind,
    size: u64,
    digest: Option<&[u8; DIGEST_SIZE]>,
    target: Option<&str>,
    major: u64,
    minor: u64,
    aliases: &BTreeMap<String, Vec<u8>>,
) -> std::result::Result<(), livery_cbor::CodecError> {
    if kind.is_sized() {
        arr.write_u64(size)?;
        arr.write_bytes(digest.expect("sized digest"))?;
        if !aliases.is_empty() {
            let mut pairs: Vec<(&str, &[u8])> = aliases
                .iter()
                .map(|(k, v)| (k.as_str(), v.as_slice()))
                .collect();
            sort_by_canonical_key(&mut pairs);
            arr.write_map(pairs.len() as u64, |map| {
                for (k, v) in pairs {
                    map.write_bytes(k, v)?;
                }
                Ok(())
            })?;
        }
    } else if kind == EntryKind::Symlink {
        arr.write_str(target.expect("symlink target"))?;
    } else if kind.is_device() {
        arr.write_u64(major)?;
        arr.write_u64(minor)?;
    }
    Ok(())
}

#[inline]
fn non_conflict_tail_len(kind: EntryKind, has_aliases: bool) -> u64 {
    if kind.is_sized() {
        if has_aliases { 4 } else { 3 }
    } else if kind == EntryKind::Symlink {
        2
    } else if kind.is_device() {
        3
    } else {
        1
    }
}

fn validate_non_conflict_owned(
    kind: EntryKind,
    digest: Option<&[u8; DIGEST_SIZE]>,
    target: Option<&str>,
    aliases: &BTreeMap<String, Vec<u8>>,
    prefix: &str,
) -> Result<()> {
    if kind == EntryKind::Conflict {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{prefix} cannot have KIND_CONFLICT"),
        ));
    }
    if kind.is_sized() {
        if digest.is_none() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidDigest,
                format!("sized {prefix} requires a 32-byte digest"),
            ));
        }
        if target.is_some() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("sized {prefix} cannot carry target"),
            ));
        }
        for k in aliases.keys() {
            if k.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidKey,
                    format!("{prefix}.aliases keys must be non-empty strings"),
                ));
            }
        }
    } else if kind == EntryKind::Symlink {
        let Some(t) = target else {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("symlink {prefix} requires a string target"),
            ));
        };
        check_symlink_target(t)?;
        if digest.is_some() || !aliases.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("symlink {prefix} cannot carry digest or aliases"),
            ));
        }
    } else if (kind.is_device() || kind.is_marker())
        && (digest.is_some() || target.is_some() || !aliases.is_empty())
    {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("{prefix} cannot carry digest, target, or aliases"),
        ));
    }
    Ok(())
}

/// Nameless non-conflict tree entry payload used inside algebraic [`EntryKind::Conflict`]
/// terms.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct ConflictTerm {
    kind: EntryKind,
    size: u64,
    digest: Option<[u8; DIGEST_SIZE]>,
    target: Option<String>,
    major: u64,
    minor: u64,
    aliases: BTreeMap<String, Vec<u8>>,
}

impl ConflictTerm {
    /// Construct and validate a [`ConflictTerm`].
    pub fn new(
        kind: EntryKind,
        size: u64,
        digest: Option<[u8; DIGEST_SIZE]>,
        target: Option<String>,
        major: u64,
        minor: u64,
        aliases: BTreeMap<String, Vec<u8>>,
    ) -> Result<Self> {
        validate_non_conflict_owned(kind, digest.as_ref(), target.as_deref(), &aliases, "term")?;
        Ok(Self {
            kind,
            size,
            digest,
            target,
            major,
            minor,
            aliases,
        })
    }

    /// Convenience constructor for a sized term (`Blob`, `Executable`, `Tree`, `Version`,
    /// `LargeDir`).
    pub fn sized(kind: EntryKind, size: u64, digest: [u8; DIGEST_SIZE]) -> Result<Self> {
        Self::new(kind, size, Some(digest), None, 0, 0, BTreeMap::new())
    }

    /// Convenience constructor for a `Symlink` term.
    pub fn symlink(target: impl Into<String>) -> Result<Self> {
        Self::new(
            EntryKind::Symlink,
            0,
            None,
            Some(target.into()),
            0,
            0,
            BTreeMap::new(),
        )
    }

    /// Return the term's [`EntryKind`].
    #[inline]
    pub const fn kind(&self) -> EntryKind {
        self.kind
    }

    /// Return the term's byte size (`0` for unsized kinds).
    #[inline]
    pub const fn size(&self) -> u64 {
        self.size
    }

    /// Return the term's 32-byte digest when `kind.is_sized()`.
    #[inline]
    pub const fn digest(&self) -> Option<&[u8; DIGEST_SIZE]> {
        self.digest.as_ref()
    }

    /// Return the term's symlink target when `kind == EntryKind::Symlink`.
    #[inline]
    pub fn target(&self) -> Option<&str> {
        self.target.as_deref()
    }

    /// Return the term's major device number.
    #[inline]
    pub const fn major(&self) -> u64 {
        self.major
    }

    /// Return the term's minor device number.
    #[inline]
    pub const fn minor(&self) -> u64 {
        self.minor
    }

    /// Borrow secondary digest aliases.
    #[inline]
    pub const fn aliases(&self) -> &BTreeMap<String, Vec<u8>> {
        &self.aliases
    }

    pub(crate) fn write_cbor(
        &self,
        writer: &mut Writer<'_>,
    ) -> std::result::Result<(), livery_cbor::CodecError> {
        let len = non_conflict_tail_len(self.kind, !self.aliases.is_empty());
        writer.write_array(len, |arr| {
            arr.write_u64(u64::from(self.kind.to_u8()))?;
            write_non_conflict_tail_elements(
                arr,
                self.kind,
                self.size,
                self.digest.as_ref(),
                self.target.as_deref(),
                self.major,
                self.minor,
                &self.aliases,
            )
        })
    }

    /// Return the deterministic CBOR bytes of this nameless term for canonical ordering
    /// and multiset cancellation.
    pub fn canonical_key(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(48);
        let mut writer = Writer::new(&mut out);
        self.write_cbor(&mut writer).expect("conflict term");
        writer.finish().expect("canonical_key finish");
        out
    }

    pub(crate) fn read_cbor(reader: &mut Reader<'_>) -> Result<Self> {
        if reader.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "conflict term must be a non-empty CBOR array",
            ));
        }
        let mut arr = reader.read_array().expect("validated term array");
        if arr.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "conflict term must be a non-empty CBOR array",
            ));
        }
        let kind_u64 = read_uint(arr.item().expect("term kind slot"), "term.kind")?;
        let kind = EntryKind::from_u64(kind_u64)?;
        if kind == EntryKind::Conflict {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "conflict term cannot have KIND_CONFLICT",
            ));
        }
        let parsed = parse_non_conflict_tail_ref(kind, &mut arr, "term")?;
        arr.finish().expect("validated term finish");
        let aliases = decode_aliases_owned(parsed.aliases_raw);
        Self::new(
            kind,
            parsed.size,
            parsed.digest.copied(),
            parsed.target.map(str::to_owned),
            parsed.major,
            parsed.minor,
            aliases,
        )
    }

    /// Materialise this nameless term into a named [`TreeEntry`].
    pub fn to_tree_entry(&self, name: impl Into<String>) -> Result<TreeEntry> {
        TreeEntry::new_non_conflict(
            self.kind,
            name.into(),
            self.size,
            self.digest,
            self.target.clone(),
            self.major,
            self.minor,
            self.aliases.clone(),
        )
    }

    /// Extract a nameless [`ConflictTerm`] from a non-conflict [`TreeEntry`].
    pub fn from_tree_entry(entry: &TreeEntry) -> Result<Self> {
        if entry.kind == EntryKind::Conflict {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "cannot convert KIND_CONFLICT entry to ConflictTerm",
            ));
        }
        Self::new(
            entry.kind,
            entry.size,
            entry.digest,
            entry.target.clone(),
            entry.major,
            entry.minor,
            entry.aliases.clone(),
        )
    }
}

/// Canonical outcome of algebraic 1-for-1 conflict multiset cancellation.
#[derive(Clone, Debug, PartialEq, Eq)]
#[non_exhaustive]
pub enum SimplifiedConflict {
    /// No positive terms remain (deleted or pure removal).
    Deleted,
    /// Conflict simplified to a single surviving non-conflict entry.
    Resolved(ConflictTerm),
    /// True multi-term conflict sorted by `canonical_key()` with disjoint multisets.
    Conflict {
        /// Negative (`removes`) terms.
        removes: Vec<ConflictTerm>,
        /// Positive (`adds`) terms.
        adds: Vec<ConflictTerm>,
    },
}

/// Cancel matching conflict terms 1-for-1 and return the canonical [`SimplifiedConflict`].
pub fn simplify_conflict_terms(
    removes: &[ConflictTerm],
    adds: &[ConflictTerm],
) -> SimplifiedConflict {
    let mut by_key: BTreeMap<Vec<u8>, (ConflictTerm, isize)> = BTreeMap::new();
    for term in removes {
        let key = term.canonical_key();
        by_key
            .entry(key)
            .and_modify(|(_, net)| *net -= 1)
            .or_insert_with(|| (term.clone(), -1));
    }
    for term in adds {
        let key = term.canonical_key();
        by_key
            .entry(key)
            .and_modify(|(_, net)| *net += 1)
            .or_insert_with(|| (term.clone(), 1));
    }
    let mut rem_out = Vec::new();
    let mut add_out = Vec::new();
    for (_key, (term, net)) in by_key {
        if net > 0 {
            for _ in 0..(net as usize) {
                add_out.push(term.clone());
            }
        } else if net < 0 {
            for _ in 0..((-net) as usize) {
                rem_out.push(term.clone());
            }
        }
    }
    if add_out.is_empty() {
        SimplifiedConflict::Deleted
    } else if rem_out.is_empty() && add_out.len() == 1 {
        SimplifiedConflict::Resolved(add_out.into_iter().next().expect("single add"))
    } else {
        SimplifiedConflict::Conflict {
            removes: rem_out,
            adds: add_out,
        }
    }
}

/// Validate canonical [`EntryKind::Conflict`] `removes` and `adds` term lists.
pub(crate) fn validate_conflict_terms(
    removes: &[ConflictTerm],
    adds: &[ConflictTerm],
    prefix: &str,
) -> Result<()> {
    if adds.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::WrongArity,
            format!("{prefix} requires at least one add term"),
        ));
    }
    if removes.len() + adds.len() < 2 {
        return Err(StoreError::format(
            FormatErrorKind::WrongArity,
            format!("{prefix} requires at least two total terms"),
        ));
    }
    let rem_keys: Vec<Vec<u8>> = removes.iter().map(ConflictTerm::canonical_key).collect();
    let add_keys: Vec<Vec<u8>> = adds.iter().map(ConflictTerm::canonical_key).collect();
    for win in rem_keys.windows(2) {
        if win[1] < win[0] {
            return Err(StoreError::format(
                FormatErrorKind::UnsortedEntries,
                format!("{prefix} conflict terms must be sorted by canonical CBOR encoding"),
            ));
        }
    }
    for win in add_keys.windows(2) {
        if win[1] < win[0] {
            return Err(StoreError::format(
                FormatErrorKind::UnsortedEntries,
                format!("{prefix} conflict terms must be sorted by canonical CBOR encoding"),
            ));
        }
    }
    for rk in &rem_keys {
        if add_keys.binary_search(rk).is_ok() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("{prefix} removes and adds must be disjoint"),
            ));
        }
    }
    Ok(())
}

/// Owned entry inside an `SRT1` flat tree or `SRP1` (`MapKind::Directory`) leaf.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct TreeEntry {
    kind: EntryKind,
    name: String,
    size: u64,
    digest: Option<[u8; DIGEST_SIZE]>,
    target: Option<String>,
    removes: Vec<ConflictTerm>,
    adds: Vec<ConflictTerm>,
    major: u64,
    minor: u64,
    aliases: BTreeMap<String, Vec<u8>>,
}

impl TreeEntry {
    /// Construct a general non-conflict [`TreeEntry`].
    #[expect(clippy::too_many_arguments)]
    pub fn new_non_conflict(
        kind: EntryKind,
        name: String,
        size: u64,
        digest: Option<[u8; DIGEST_SIZE]>,
        target: Option<String>,
        major: u64,
        minor: u64,
        aliases: BTreeMap<String, Vec<u8>>,
    ) -> Result<Self> {
        validate_name(&name, Profile::Permissive)?;
        validate_non_conflict_owned(kind, digest.as_ref(), target.as_deref(), &aliases, "entry")?;
        Ok(Self {
            kind,
            name,
            size,
            digest,
            target,
            removes: Vec::new(),
            adds: Vec::new(),
            major,
            minor,
            aliases,
        })
    }

    /// Construct a sized entry (`Blob`, `Executable`, `Tree`, `Version`, `LargeDir`).
    pub fn sized(
        kind: EntryKind,
        name: impl Into<String>,
        size: u64,
        digest: [u8; DIGEST_SIZE],
    ) -> Result<Self> {
        Self::new_non_conflict(
            kind,
            name.into(),
            size,
            Some(digest),
            None,
            0,
            0,
            BTreeMap::new(),
        )
    }

    /// Construct a regular file (`EntryKind::Blob`) entry.
    pub fn blob(name: impl Into<String>, size: u64, digest: [u8; DIGEST_SIZE]) -> Result<Self> {
        Self::sized(EntryKind::Blob, name, size, digest)
    }

    /// Construct an executable file (`EntryKind::Executable`) entry.
    pub fn executable(
        name: impl Into<String>,
        size: u64,
        digest: [u8; DIGEST_SIZE],
    ) -> Result<Self> {
        Self::sized(EntryKind::Executable, name, size, digest)
    }

    /// Construct an `SRR1` chunked regular file (`EntryKind::ChunkedBlob`) entry.
    pub fn chunked_blob(
        name: impl Into<String>,
        size: u64,
        digest: [u8; DIGEST_SIZE],
    ) -> Result<Self> {
        Self::sized(EntryKind::ChunkedBlob, name, size, digest)
    }

    /// Construct an `SRR1` chunked executable file (`EntryKind::ChunkedExecutable`) entry.
    pub fn chunked_executable(
        name: impl Into<String>,
        size: u64,
        digest: [u8; DIGEST_SIZE],
    ) -> Result<Self> {
        Self::sized(EntryKind::ChunkedExecutable, name, size, digest)
    }

    /// Construct a relative symlink (`EntryKind::Symlink`) entry.
    pub fn symlink(name: impl Into<String>, target: impl Into<String>) -> Result<Self> {
        Self::new_non_conflict(
            EntryKind::Symlink,
            name.into(),
            0,
            None,
            Some(target.into()),
            0,
            0,
            BTreeMap::new(),
        )
    }

    /// Construct a device (`BlockDev` or `CharDev`) entry.
    pub fn device(
        kind: EntryKind,
        name: impl Into<String>,
        major: u64,
        minor: u64,
    ) -> Result<Self> {
        if !kind.is_device() {
            return Err(StoreError::format(
                FormatErrorKind::UnknownKind,
                format!("expected device entry kind, got {kind}"),
            ));
        }
        Self::new_non_conflict(
            kind,
            name.into(),
            0,
            None,
            None,
            major,
            minor,
            BTreeMap::new(),
        )
    }

    /// Construct a marker (`Fifo`, `Socket`, `Whiteout`) entry.
    pub fn marker(kind: EntryKind, name: impl Into<String>) -> Result<Self> {
        if !kind.is_marker() {
            return Err(StoreError::format(
                FormatErrorKind::UnknownKind,
                format!("expected marker entry kind, got {kind}"),
            ));
        }
        Self::new_non_conflict(kind, name.into(), 0, None, None, 0, 0, BTreeMap::new())
    }

    /// Construct an algebraic [`EntryKind::Conflict`] entry.
    pub fn conflict(
        name: impl Into<String>,
        removes: Vec<ConflictTerm>,
        adds: Vec<ConflictTerm>,
    ) -> Result<Self> {
        let name = name.into();
        validate_name(&name, Profile::Permissive)?;
        validate_conflict_terms(&removes, &adds, "entry")?;
        Ok(Self {
            kind: EntryKind::Conflict,
            name,
            size: 0,
            digest: None,
            target: None,
            removes,
            adds,
            major: 0,
            minor: 0,
            aliases: BTreeMap::new(),
        })
    }

    /// Return a copy of this entry with secondary `aliases` attached (sized kinds only).
    pub fn with_aliases(mut self, aliases: BTreeMap<String, Vec<u8>>) -> Result<Self> {
        validate_non_conflict_owned(
            self.kind,
            self.digest.as_ref(),
            self.target.as_deref(),
            &aliases,
            "entry",
        )?;
        self.aliases = aliases;
        Ok(self)
    }

    /// Return the entry's [`EntryKind`].
    #[inline]
    pub const fn kind(&self) -> EntryKind {
        self.kind
    }

    /// Return the entry's validated UTF-8 NFC name.
    #[inline]
    pub fn name(&self) -> &str {
        &self.name
    }

    /// Return the entry's byte size (`0` for unsized kinds).
    #[inline]
    pub const fn size(&self) -> u64 {
        self.size
    }

    /// Return the entry's 32-byte digest when `kind.is_sized()`.
    #[inline]
    pub const fn digest(&self) -> Option<&[u8; DIGEST_SIZE]> {
        self.digest.as_ref()
    }

    /// Return the symlink target when `kind == EntryKind::Symlink`.
    #[inline]
    pub fn target(&self) -> Option<&str> {
        self.target.as_deref()
    }

    /// Return negative (`removes`) conflict terms.
    #[inline]
    pub fn removes(&self) -> &[ConflictTerm] {
        &self.removes
    }

    /// Return positive (`adds`) conflict terms.
    #[inline]
    pub fn adds(&self) -> &[ConflictTerm] {
        &self.adds
    }

    /// Return major device number.
    #[inline]
    pub const fn major(&self) -> u64 {
        self.major
    }

    /// Return minor device number.
    #[inline]
    pub const fn minor(&self) -> u64 {
        self.minor
    }

    /// Borrow secondary digest aliases.
    #[inline]
    pub const fn aliases(&self) -> &BTreeMap<String, Vec<u8>> {
        &self.aliases
    }

    pub(crate) fn write_cbor(
        &self,
        writer: &mut Writer<'_>,
    ) -> std::result::Result<(), livery_cbor::CodecError> {
        if self.kind == EntryKind::Conflict {
            return writer.write_array(4, |arr| {
                arr.write_u64(u64::from(self.kind.to_u8()))?;
                arr.write_str(&self.name)?;
                arr.write_array(self.removes.len() as u64, |r_arr| {
                    for term in &self.removes {
                        r_arr.write_item(|tw| term.write_cbor(tw))?;
                    }
                    Ok(())
                })?;
                arr.write_array(self.adds.len() as u64, |a_arr| {
                    for term in &self.adds {
                        a_arr.write_item(|tw| term.write_cbor(tw))?;
                    }
                    Ok(())
                })
            });
        }
        let len = non_conflict_tail_len(self.kind, !self.aliases.is_empty()) + 1;
        writer.write_array(len, |arr| {
            arr.write_u64(u64::from(self.kind.to_u8()))?;
            arr.write_str(&self.name)?;
            write_non_conflict_tail_elements(
                arr,
                self.kind,
                self.size,
                self.digest.as_ref(),
                self.target.as_deref(),
                self.major,
                self.minor,
                &self.aliases,
            )
        })
    }

    /// Encode the nameless entry tail (`[kind, ...]`) for `SRP1` (`MapKind::Directory`).
    pub fn encode_prolly_value(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(64);
        let mut writer = Writer::new(&mut out);
        self.write_prolly_value(&mut writer).expect("prolly value");
        writer.finish().expect("prolly value finish");
        out
    }

    pub(crate) fn write_prolly_value(
        &self,
        writer: &mut Writer<'_>,
    ) -> std::result::Result<(), livery_cbor::CodecError> {
        if self.kind == EntryKind::Conflict {
            return writer.write_array(3, |arr| {
                arr.write_u64(u64::from(self.kind.to_u8()))?;
                arr.write_array(self.removes.len() as u64, |r_arr| {
                    for term in &self.removes {
                        r_arr.write_item(|tw| term.write_cbor(tw))?;
                    }
                    Ok(())
                })?;
                arr.write_array(self.adds.len() as u64, |a_arr| {
                    for term in &self.adds {
                        a_arr.write_item(|tw| term.write_cbor(tw))?;
                    }
                    Ok(())
                })
            });
        }
        let len = non_conflict_tail_len(self.kind, !self.aliases.is_empty());
        writer.write_array(len, |arr| {
            arr.write_u64(u64::from(self.kind.to_u8()))?;
            write_non_conflict_tail_elements(
                arr,
                self.kind,
                self.size,
                self.digest.as_ref(),
                self.target.as_deref(),
                self.major,
                self.minor,
                &self.aliases,
            )
        })
    }

    pub(crate) fn read_cbor(reader: &mut Reader<'_>, profile: Profile) -> Result<Self> {
        if reader.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "tree entry must be an array of at least 2 elements",
            ));
        }
        let mut arr = reader.read_array().expect("validated entry array");
        if arr.len() < 2 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "tree entry must be an array of at least 2 elements",
            ));
        }
        let kind_u64 = read_uint(arr.item().expect("entry kind slot"), "entry.kind")?;
        let name_elem = arr.item().expect("entry name slot");
        if name_elem.peek_kind().ok() != Some(ItemKind::Text) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "tree entry name must be a string",
            ));
        }
        let name = name_elem.read_str().expect("validated entry name");
        validate_name(name, profile)?;
        let kind = EntryKind::from_u64(kind_u64)?;
        if kind == EntryKind::Conflict {
            if arr.len() != 4 {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "conflict entry must be [6, name, [removes...], [adds...]]",
                ));
            }
            let rem_elem = arr.item().expect("conflict removes slot");
            if rem_elem.peek_kind().ok() != Some(ItemKind::Array) {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "conflict entry removes must be an array",
                ));
            }
            let mut rem_arr = rem_elem.read_array().expect("validated removes array");
            let mut removes = Vec::with_capacity(rem_arr.bounded_capacity());
            while let Some(item) = rem_arr.next_item().expect("validated removes item") {
                removes.push(ConflictTerm::read_cbor(item)?);
            }
            rem_arr.finish().expect("validated removes finish");

            let add_elem = arr.item().expect("conflict adds slot");
            if add_elem.peek_kind().ok() != Some(ItemKind::Array) {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "conflict entry adds must be an array",
                ));
            }
            let mut add_arr = add_elem.read_array().expect("validated adds array");
            let mut adds = Vec::with_capacity(add_arr.bounded_capacity());
            while let Some(item) = add_arr.next_item().expect("validated adds item") {
                adds.push(ConflictTerm::read_cbor(item)?);
            }
            add_arr.finish().expect("validated adds finish");
            arr.finish().expect("validated conflict entry finish");
            return Self::conflict(name.to_owned(), removes, adds);
        }

        let parsed = parse_non_conflict_tail_ref(kind, &mut arr, "entry")?;
        arr.finish().expect("validated entry finish");
        let aliases = decode_aliases_owned(parsed.aliases_raw);
        Self::new_non_conflict(
            kind,
            name.to_owned(),
            parsed.size,
            parsed.digest.copied(),
            parsed.target.map(str::to_owned),
            parsed.major,
            parsed.minor,
            aliases,
        )
    }

    /// Decode a [`TreeEntry`] from an `SRP1` (`MapKind::Directory`) `(key, raw_value)`
    /// pair.
    pub fn decode_prolly_entry(key: &[u8], raw_value: &[u8], profile: Profile) -> Result<Self> {
        let name = std::str::from_utf8(key).map_err(|err| {
            StoreError::format(
                FormatErrorKind::InvalidUtf8,
                format!("directory prolly key is not UTF-8: {err}"),
            )
        })?;
        validate_name(name, profile)?;
        let mut reader = validate_cbor(raw_value, "directory prolly value")?;
        if reader.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "directory prolly value must be a non-empty array",
            ));
        }
        let mut arr = reader.read_array().expect("validated prolly value array");
        if arr.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "directory prolly value must be a non-empty array",
            ));
        }
        let kind_u64 = read_uint(arr.item().expect("prolly entry kind slot"), "entry.kind")?;
        let kind = EntryKind::from_u64(kind_u64)?;
        if kind == EntryKind::Conflict {
            if arr.len() != 3 {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "conflict prolly value must be [6, [removes...], [adds...]]",
                ));
            }
            let rem_elem = arr.item().expect("prolly removes slot");
            if rem_elem.peek_kind().ok() != Some(ItemKind::Array) {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "conflict prolly removes must be an array",
                ));
            }
            let mut rem_arr = rem_elem.read_array().expect("validated removes array");
            let mut removes = Vec::with_capacity(rem_arr.bounded_capacity());
            while let Some(item) = rem_arr.next_item().expect("validated removes item") {
                removes.push(ConflictTerm::read_cbor(item)?);
            }
            rem_arr.finish().expect("validated removes finish");

            let add_elem = arr.item().expect("prolly adds slot");
            if add_elem.peek_kind().ok() != Some(ItemKind::Array) {
                return Err(StoreError::format(
                    FormatErrorKind::WrongArity,
                    "conflict prolly adds must be an array",
                ));
            }
            let mut add_arr = add_elem.read_array().expect("validated adds array");
            let mut adds = Vec::with_capacity(add_arr.bounded_capacity());
            while let Some(item) = add_arr.next_item().expect("validated adds item") {
                adds.push(ConflictTerm::read_cbor(item)?);
            }
            add_arr.finish().expect("validated adds finish");
            arr.finish().expect("validated prolly conflict finish");
            reader.finish().expect("validated prolly reader finish");
            return Self::conflict(name.to_owned(), removes, adds);
        }

        let parsed = parse_non_conflict_tail_ref(kind, &mut arr, "entry")?;
        arr.finish().expect("validated prolly entry finish");
        reader.finish().expect("validated prolly reader finish");
        let aliases = decode_aliases_owned(parsed.aliases_raw);
        Self::new_non_conflict(
            kind,
            name.to_owned(),
            parsed.size,
            parsed.digest.copied(),
            parsed.target.map(str::to_owned),
            parsed.major,
            parsed.minor,
            aliases,
        )
    }
}

/// Validate an `SRP1` (`MapKind::Directory`) `(key, raw_value)` pair in zero heap
/// allocations.
pub(crate) fn validate_prolly_directory_entry_raw(
    key: &[u8],
    raw_value: &[u8],
    profile: Profile,
) -> Result<()> {
    let name = std::str::from_utf8(key).map_err(|err| {
        StoreError::format(
            FormatErrorKind::InvalidUtf8,
            format!("directory prolly key is not UTF-8: {err}"),
        )
    })?;
    validate_name(name, profile)?;
    let mut reader = Reader::new(raw_value);
    if reader.peek_kind().ok() != Some(ItemKind::Array) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            "directory prolly value must be a non-empty array",
        ));
    }
    let mut arr = reader.read_array().expect("validated prolly value array");
    if arr.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            "directory prolly value must be a non-empty array",
        ));
    }
    let kind_u64 = read_uint(arr.item().expect("prolly entry kind slot"), "entry.kind")?;
    let kind = EntryKind::from_u64(kind_u64)?;
    if kind == EntryKind::Conflict {
        if arr.len() != 3 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "conflict prolly value must be [6, [removes...], [adds...]]",
            ));
        }
        let rem_elem = arr.item().expect("prolly removes slot");
        if rem_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "conflict prolly removes must be an array",
            ));
        }
        let rem_raw = rem_elem.read_raw().expect("validated removes raw");
        let add_elem = arr.item().expect("prolly adds slot");
        if add_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "conflict prolly adds must be an array",
            ));
        }
        let add_raw = add_elem.read_raw().expect("validated adds raw");
        arr.finish().expect("validated prolly conflict finish");
        validate_conflict_arrays_raw(rem_raw, add_raw, "entry")?;
        return Ok(());
    }
    let _ = parse_non_conflict_tail_ref(kind, &mut arr, "entry")?;
    arr.finish().expect("validated prolly entry finish");
    Ok(())
}

/// Owned flat sorted directory tree (`SRT1`).
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct Tree {
    entries: Vec<TreeEntry>,
    byte_total: u64,
}

impl Tree {
    /// Construct a [`Tree`] from strictly UTF-8-sorted `entries` (`<= 256`).
    pub fn new(entries: Vec<TreeEntry>) -> Result<Self> {
        if entries.len() > MAX_FLAT_TREE_ENTRIES {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                format!(
                    "flat tree has {} entries (max {MAX_FLAT_TREE_ENTRIES})",
                    entries.len()
                ),
            ));
        }
        let mut prev: Option<&[u8]> = None;
        let mut byte_total = 0u64;
        for entry in &entries {
            let key = entry.name.as_bytes();
            if let Some(p) = prev
                && key <= p
            {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "tree entries must be strictly sorted by UTF-8 name bytes",
                ));
            }
            prev = Some(key);
            if entry.kind.is_sized() {
                byte_total = byte_total.saturating_add(entry.size);
            }
        }
        Ok(Self {
            entries,
            byte_total,
        })
    }

    /// Sort `entries` by UTF-8 name bytes and construct a validated [`Tree`].
    pub fn from_unsorted(mut entries: Vec<TreeEntry>) -> Result<Self> {
        entries.sort_by(|a, b| a.name.as_bytes().cmp(b.name.as_bytes()));
        Self::new(entries)
    }

    /// Return the slice of sorted [`TreeEntry`] values.
    #[inline]
    pub fn entries(&self) -> &[TreeEntry] {
        &self.entries
    }

    /// Return the number of entries in this tree.
    #[inline]
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    /// Return `true` when this tree has zero entries.
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    /// Return the sum of `size` across all sized entry kinds in this tree.
    #[inline]
    pub const fn byte_total(&self) -> u64 {
        self.byte_total
    }

    /// Look up `name` in `O(log N)` using binary search.
    pub fn get(&self, name: &str) -> Option<&TreeEntry> {
        let idx = self
            .entries
            .binary_search_by(|e| e.name.as_bytes().cmp(name.as_bytes()))
            .ok()?;
        self.entries.get(idx)
    }

    /// Encode this flat tree as deterministic `SRT1` CBOR bytes, which must
    /// not exceed `16384` bytes.
    pub fn encode(&self) -> Result<Vec<u8>> {
        let mut out = Vec::with_capacity(32 + self.entries.len() * 48);
        let mut writer = Writer::new(&mut out);
        writer
            .write_array(4, |arr| {
                arr.write_bytes(MAGIC_TREE)?;
                arr.write_u64(self.entries.len() as u64)?;
                arr.write_u64(self.byte_total)?;
                arr.write_array(self.entries.len() as u64, |e_arr| {
                    for entry in &self.entries {
                        e_arr.write_item(|ew| entry.write_cbor(ew))?;
                    }
                    Ok(())
                })
            })
            .expect("tree array");
        writer.finish().expect("tree writer finish");
        if out.len() > MAX_FLAT_TREE_BYTES {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                format!(
                    "flat tree encodes to {} bytes (max {MAX_FLAT_TREE_BYTES})",
                    out.len()
                ),
            ));
        }
        Ok(out)
    }

    /// Decode and validate an `SRT1` flat tree under `profile`.
    pub fn decode(data: &[u8], profile: Profile) -> Result<Self> {
        if data.len() > MAX_FLAT_TREE_BYTES {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                format!(
                    "flat tree exceeds {MAX_FLAT_TREE_BYTES} bytes ({})",
                    data.len()
                ),
            ));
        }
        let mut reader = validate_cbor(data, "tree")?;
        if reader.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "tree must be a 4-element CBOR array",
            ));
        }
        let mut arr = reader.read_array().expect("validated tree array");
        if arr.len() != 4 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "tree must be a 4-element CBOR array",
            ));
        }
        let magic_elem = arr.item().expect("tree magic slot");
        if magic_elem.peek_kind().ok() != Some(ItemKind::Bytes)
            || magic_elem.read_bytes().expect("validated tree magic") != MAGIC_TREE
        {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "tree magic tag must be b\"SRT1\"",
            ));
        }
        let entry_count = read_uint(
            arr.item().expect("tree entry_count slot"),
            "tree.entry_count",
        )?;
        let declared_byte_total =
            read_uint(arr.item().expect("tree byte_total slot"), "tree.byte_total")?;
        let entries_elem = arr.item().expect("tree entries slot");
        if entries_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "tree.entries must be an array",
            ));
        }
        let mut e_arr = entries_elem.read_array().expect("validated tree entries");
        if e_arr.len() != entry_count {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                format!(
                    "tree.entry_count {entry_count} != entries length {}",
                    e_arr.len()
                ),
            ));
        }
        let mut entries = Vec::with_capacity(e_arr.bounded_capacity());
        while let Some(item) = e_arr.next_item().expect("validated tree entry item") {
            entries.push(TreeEntry::read_cbor(item, profile)?);
        }
        e_arr.finish().expect("validated tree entries finish");
        arr.finish().expect("validated tree array finish");
        reader.finish().expect("validated tree finish");

        let tree = Self::new(entries)?;
        if declared_byte_total != tree.byte_total {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                format!(
                    "tree.byte_total {declared_byte_total} != size sum {}",
                    tree.byte_total
                ),
            ));
        }
        Ok(tree)
    }
}

/// Zero-copy borrowed entry view over an encoded `SRT1` slice `&'a [u8]`.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub struct EntryRef<'a> {
    raw: &'a [u8],
    kind: EntryKind,
    name: &'a str,
    size: u64,
    digest: Option<&'a [u8; DIGEST_SIZE]>,
    target: Option<&'a str>,
    major: u64,
    minor: u64,
    aliases_raw: Option<&'a [u8]>,
    removes_raw: Option<&'a [u8]>,
    adds_raw: Option<&'a [u8]>,
}

impl<'a> EntryRef<'a> {
    /// Return the entry's [`EntryKind`].
    #[inline]
    pub const fn kind(&self) -> EntryKind {
        self.kind
    }

    /// Return the borrowed UTF-8 entry name.
    #[inline]
    pub const fn name(&self) -> &'a str {
        self.name
    }

    /// Return the byte size (`0` for unsized kinds).
    #[inline]
    pub const fn size(&self) -> u64 {
        self.size
    }

    /// Return the borrowed 32-byte digest when `kind.is_sized()`.
    #[inline]
    pub const fn digest(&self) -> Option<&'a [u8; DIGEST_SIZE]> {
        self.digest
    }

    /// Return the borrowed symlink target when `kind == EntryKind::Symlink`.
    #[inline]
    pub const fn target(&self) -> Option<&'a str> {
        self.target
    }

    /// Return major device number.
    #[inline]
    pub const fn major(&self) -> u64 {
        self.major
    }

    /// Return minor device number.
    #[inline]
    pub const fn minor(&self) -> u64 {
        self.minor
    }

    /// Return the raw canonical CBOR map slice for secondary aliases, if present.
    #[inline]
    pub const fn aliases_raw(&self) -> Option<&'a [u8]> {
        self.aliases_raw
    }

    /// Return the raw canonical CBOR array slice for conflict `removes`, if `Conflict`.
    #[inline]
    pub const fn removes_raw(&self) -> Option<&'a [u8]> {
        self.removes_raw
    }

    /// Return the raw canonical CBOR array slice for conflict `adds`, if `Conflict`.
    #[inline]
    pub const fn adds_raw(&self) -> Option<&'a [u8]> {
        self.adds_raw
    }

    /// Decode this borrowed entry into an owned [`TreeEntry`].
    pub fn to_owned_entry(&self) -> Result<TreeEntry> {
        TreeEntry::read_cbor(&mut Reader::new(self.raw), Profile::Permissive)
    }
}

fn decode_entry_ref_at<'a>(entry_raw: &'a [u8], profile: Option<Profile>) -> Result<EntryRef<'a>> {
    let mut r = Reader::new(entry_raw);
    if r.peek_kind().ok() != Some(ItemKind::Array) {
        return Err(StoreError::format(
            FormatErrorKind::WrongArity,
            "tree entry must be an array of at least 2 elements",
        ));
    }
    let mut arr = r.read_array().expect("validated entry array");
    if arr.len() < 2 {
        return Err(StoreError::format(
            FormatErrorKind::WrongArity,
            "tree entry must be an array of at least 2 elements",
        ));
    }
    let kind_u64 = read_uint(arr.item().expect("entry kind slot"), "entry.kind")?;
    let name_elem = arr.item().expect("entry name slot");
    if name_elem.peek_kind().ok() != Some(ItemKind::Text) {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            "tree entry name must be a string",
        ));
    }
    let name = name_elem.read_str().expect("validated entry name");
    if let Some(prof) = profile {
        validate_name(name, prof)?;
    }
    let kind = EntryKind::from_u64(kind_u64)?;
    if kind == EntryKind::Conflict {
        if arr.len() != 4 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "conflict entry must be [6, name, [removes...], [adds...]]",
            ));
        }
        let rem_elem = arr.item().expect("conflict removes slot");
        if rem_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "conflict entry removes must be an array",
            ));
        }
        let rem_raw = rem_elem.read_raw().expect("validated removes raw");
        let add_elem = arr.item().expect("conflict adds slot");
        if add_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "conflict entry adds must be an array",
            ));
        }
        let add_raw = add_elem.read_raw().expect("validated adds raw");
        arr.finish().expect("validated conflict entry finish");
        if profile.is_some() {
            validate_conflict_arrays_raw(rem_raw, add_raw, "entry")?;
        }
        return Ok(EntryRef {
            raw: entry_raw,
            kind,
            name,
            size: 0,
            digest: None,
            target: None,
            major: 0,
            minor: 0,
            aliases_raw: None,
            removes_raw: Some(rem_raw),
            adds_raw: Some(add_raw),
        });
    }
    let parsed = parse_non_conflict_tail_ref(kind, &mut arr, "entry")?;
    arr.finish().expect("validated entry finish");
    Ok(EntryRef {
        raw: entry_raw,
        kind,
        name,
        size: parsed.size,
        digest: parsed.digest,
        target: parsed.target,
        major: parsed.major,
        minor: parsed.minor,
        aliases_raw: parsed.aliases_raw,
        removes_raw: None,
        adds_raw: None,
    })
}

#[inline]
fn peek_entry_name_in_raw(raw_entry: &[u8]) -> &str {
    let mut r = Reader::new(raw_entry);
    let mut arr = r.read_array().expect("validated entry array");
    let _ = arr.item().expect("validated kind").read_u64();
    arr.item()
        .expect("validated name slot")
        .read_str()
        .expect("validated UTF-8 name")
}

/// Zero-allocation forward iterator over [`EntryRef`] items in a [`TreeRef`].
#[derive(Copy, Clone, Debug)]
pub struct TreeRefIter<'a> {
    slice: &'a [u8],
    remaining: usize,
}

impl<'a> Iterator for TreeRefIter<'a> {
    type Item = EntryRef<'a>;

    fn next(&mut self) -> Option<Self::Item> {
        if self.remaining == 0 {
            return None;
        }
        let mut r = Reader::new(self.slice);
        let raw = r.read_raw().expect("pre-validated tree entry raw");
        self.slice = &self.slice[raw.len()..];
        self.remaining -= 1;
        Some(decode_entry_ref_at(raw, None).expect("pre-validated entry"))
    }

    fn size_hint(&self) -> (usize, Option<usize>) {
        (self.remaining, Some(self.remaining))
    }
}

impl ExactSizeIterator for TreeRefIter<'_> {}

/// Zero-copy, zero-heap-allocation borrowed view over an encoded `SRT1` tree slice
/// `&'a [u8]` using sequential CBOR scanning with early exit once `entry_name >= target`.
#[derive(Copy, Clone, Debug)]
pub struct TreeRef<'a> {
    data: &'a [u8],
    entries_start: usize,
    entries_end: usize,
    entry_count: usize,
    byte_total: u64,
}

impl<'a> TreeRef<'a> {
    /// Validate `data` as an `SRT1` tree under `profile` with zero heap allocations.
    pub fn new(data: &'a [u8], profile: Profile) -> Result<Self> {
        if data.len() > MAX_FLAT_TREE_BYTES {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "flat tree exceeds 16384 bytes",
            ));
        }
        let mut reader = validate_cbor(data, "tree")?;
        if reader.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "tree must be a 4-element CBOR array",
            ));
        }
        let mut arr = reader.read_array().expect("validated tree array");
        if arr.len() != 4 {
            return Err(StoreError::format(
                FormatErrorKind::WrongArity,
                "tree must be a 4-element CBOR array",
            ));
        }
        let magic_elem = arr.item().expect("tree magic slot");
        if magic_elem.peek_kind().ok() != Some(ItemKind::Bytes)
            || magic_elem.read_bytes().expect("validated tree magic") != MAGIC_TREE
        {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "tree magic tag must be b\"SRT1\"",
            ));
        }
        let declared_count = read_uint(
            arr.item().expect("tree entry_count slot"),
            "tree.entry_count",
        )?;
        let declared_bytes =
            read_uint(arr.item().expect("tree byte_total slot"), "tree.byte_total")?;
        let entries_elem = arr.item().expect("tree entries slot");
        if entries_elem.peek_kind().ok() != Some(ItemKind::Array) {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "tree.entries must be an array",
            ));
        }
        let mut e_arr = entries_elem.read_array().expect("validated tree entries");
        if e_arr.len() != declared_count || declared_count > (MAX_FLAT_TREE_ENTRIES as u64) {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "tree.entry_count mismatch or exceeds 256",
            ));
        }
        let count = declared_count as usize;
        let mut entries_start = 0usize;
        let mut entries_end = 0usize;
        let mut prev_name: Option<&[u8]> = None;
        let mut computed_bytes = 0u64;
        let mut idx = 0usize;

        while let Some(elem) = e_arr.next_item().expect("validated tree entry item") {
            let start = elem.offset();
            let raw_entry = elem.read_raw().expect("validated tree entry raw");
            if idx == 0 {
                entries_start = start;
            }
            entries_end = start + raw_entry.len();
            let entry_ref = decode_entry_ref_at(raw_entry, Some(profile))?;
            if let Some(prev) = prev_name
                && entry_ref.name.as_bytes() <= prev
            {
                return Err(StoreError::format(
                    FormatErrorKind::UnsortedEntries,
                    "tree entries must be strictly sorted by UTF-8 name bytes",
                ));
            }
            prev_name = Some(entry_ref.name.as_bytes());
            if entry_ref.kind.is_sized() {
                computed_bytes = computed_bytes.saturating_add(entry_ref.size);
            }
            idx += 1;
        }
        e_arr.finish().expect("validated tree entries finish");
        arr.finish().expect("validated tree array finish");
        reader.finish().expect("validated tree finish");

        if computed_bytes != declared_bytes {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                "tree.byte_total does not match sum of sized entries",
            ));
        }
        Ok(Self {
            data,
            entries_start,
            entries_end,
            entry_count: count,
            byte_total: declared_bytes,
        })
    }

    /// Return the entry count (`0..=256`).
    #[inline]
    pub const fn len(&self) -> usize {
        self.entry_count
    }

    /// Return `true` when this tree has zero entries.
    #[inline]
    pub const fn is_empty(&self) -> bool {
        self.entry_count == 0
    }

    /// Return the sum of `size` across sized entries.
    #[inline]
    pub const fn byte_total(&self) -> u64 {
        self.byte_total
    }

    /// Return the entry at `index` with zero heap allocations.
    pub fn get_index(&self, index: usize) -> Option<EntryRef<'a>> {
        if index >= self.entry_count {
            return None;
        }
        self.iter().nth(index)
    }

    /// Look up `name` by scanning the borrowed CBOR entry slice sequentially with zero
    /// heap allocations and early exit once `entry_name >= name`.
    pub fn lookup(&self, name: &str) -> Option<EntryRef<'a>> {
        let target = name.as_bytes();
        let mut slice = &self.data[self.entries_start..self.entries_end];
        let mut rem = self.entry_count;
        while rem > 0 {
            let mut r = Reader::new(slice);
            let raw = r.read_raw().expect("pre-validated tree entry raw");
            slice = &slice[raw.len()..];
            rem -= 1;
            let entry_name = peek_entry_name_in_raw(raw);
            match entry_name.as_bytes().cmp(target) {
                std::cmp::Ordering::Less => continue,
                std::cmp::Ordering::Equal => {
                    return Some(decode_entry_ref_at(raw, None).expect("pre-validated entry"));
                }
                std::cmp::Ordering::Greater => return None,
            }
        }
        None
    }

    /// Iterate over all [`EntryRef`] entries in sorted order with zero heap allocations.
    #[inline]
    pub fn iter(&self) -> TreeRefIter<'a> {
        TreeRefIter {
            slice: &self.data[self.entries_start..self.entries_end],
            remaining: self.entry_count,
        }
    }

    #[cfg(feature = "fs")]
    #[inline]
    pub(crate) const fn raw_bounds(&self) -> (usize, usize, usize) {
        (self.entries_start, self.entries_end, self.entry_count)
    }
}

#[cfg(feature = "fs")]
#[inline]
pub(crate) fn next_validated_tree_entry(slice: &[u8]) -> (EntryRef<'_>, usize) {
    let mut r = Reader::new(slice);
    let raw = r.read_raw().expect("pre-validated tree entry raw");
    let entry = decode_entry_ref_at(raw, None).expect("pre-validated entry");
    (entry, raw.len())
}
