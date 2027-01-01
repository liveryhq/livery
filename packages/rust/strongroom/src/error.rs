//! Structured errors (`StoreError` and `FormatErrorKind`) matching `spec/errors.md`.

use std::fmt;
use std::io;
use std::path::PathBuf;

use livery_cbor::CodecError;
#[cfg(feature = "fs")]
use livery_os::OsError;

/// Crate result alias returning [`StoreError`].
pub type Result<T> = std::result::Result<T, StoreError>;

/// Fine-grained format validation sub-code carried by [`StoreError::Format`].
///
/// Each variant maps 1:1 to a closed `snake_case` code in `spec/errors.md`.
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum FormatErrorKind {
    /// Missing or wrong format magic tag.
    BadMagic,
    /// Zstd compression, decompression, or dictionary training failure.
    CompressionError,
    /// Materialised view contains uncollected local modifications.
    DirtyView,
    /// Duplicate entry, digest, parent, or annotation key.
    DuplicateEntry,
    /// Required non-empty array, map, or subject value is empty.
    EmptyCollection,
    /// `SRR1` recipe contains no segments.
    EmptyRecipe,
    /// Name or prefix contains a character forbidden by the profile.
    ForbiddenChar,
    /// Embedded CBOR payload failed deterministic decoding.
    InvalidCbor,
    /// Fixed or FastCDC chunker parameters are invalid.
    InvalidChunkSize,
    /// Digest is wrong length, wrong type, non-hex, or mismatched.
    InvalidDigest,
    /// `%XX` escape sequence is truncated, lowercase, or forbidden.
    InvalidEscape,
    /// Default structural or type mismatch against format schema.
    InvalidFormat,
    /// Unexpected, missing, empty, or wrong-typed map, ref, or header key.
    InvalidKey,
    /// Empty, `.`, `..`, or otherwise malformed entry name.
    InvalidName,
    /// Path is absolute, escapes root, contains `..`, or is not a directory.
    InvalidPath,
    /// Namespace or storage policy field value is invalid.
    InvalidPolicy,
    /// Non-UTF-8 bytes or lone UTF-16 surrogates in text or entry name.
    InvalidUtf8,
    /// Pack delta reference chain exceeded depth limit.
    MaxDepth,
    /// Unresolvable 3-way merge conflict in `ProllyMap`.
    MergeConflict,
    /// Required annotation key missing from tree entry.
    MissingAnnotation,
    /// Referenced `SRP1` prolly node not found in block store.
    MissingNode,
    /// Pack dict or delta `ref_digest` missing or unresolvable.
    MissingRefTarget,
    /// Entry name exceeds 255 UTF-8 bytes (including post-`%XX` escaping).
    NameTooLong,
    /// Text or name is not in Unicode NFC normalization form.
    NotNfc,
    /// Integer or size parameter falls outside allowed bounds.
    OutOfRange,
    /// Entry name collides with a Windows reserved device name.
    ReservedName,
    /// Declared count, byte total, or decoded size disagrees with payload.
    SizeMismatch,
    /// Symlink target escapes the view root after real-path resolution.
    SymlinkEscape,
    /// A result has more entries than the caller allowed.
    TooManyEntries,
    /// Pack, idx, or midx trailer digest mismatch.
    TrailerMismatch,
    /// Unconsumed bytes follow the end of a pack body.
    TrailingBytes,
    /// Input ended before the header, record, or payload completed.
    Truncated,
    /// Unrecognized, disabled, or mismatched hash algorithm name.
    UnknownAlgorithm,
    /// Unrecognized pack entry encoding byte.
    UnknownEncoding,
    /// Unrecognized tree entry, subject, recipe segment, or prolly schema kind.
    UnknownKind,
    /// Unrecognized filesystem profile name.
    UnknownProfile,
    /// Operation refused because tree contains unresolved conflict entries.
    UnresolvedConflict,
    /// Entries, keys, candidates, fanout, or paths are not strictly sorted.
    UnsortedEntries,
    /// Non-zero or unsupported binary header or row flags.
    UnsupportedFlags,
    /// Root manifest `layout` value is unsupported.
    UnsupportedLayout,
    /// Materialisation destination already exists.
    ViewExists,
    /// `.strongroom-view` `view_id` does not match expected view.
    ViewMismatch,
    /// View marker file or recorded view entry is absent.
    ViewMissing,
    /// CBOR array length does not match schema requirement.
    WrongArity,
}

impl FormatErrorKind {
    /// Return the closed `snake_case` diagnostic code for this format failure.
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::BadMagic => "bad_magic",
            Self::CompressionError => "compression_error",
            Self::DirtyView => "dirty_view",
            Self::DuplicateEntry => "duplicate_entry",
            Self::EmptyCollection => "empty_collection",
            Self::EmptyRecipe => "empty_recipe",
            Self::ForbiddenChar => "forbidden_char",
            Self::InvalidCbor => "invalid_cbor",
            Self::InvalidChunkSize => "invalid_chunk_size",
            Self::InvalidDigest => "invalid_digest",
            Self::InvalidEscape => "invalid_escape",
            Self::InvalidFormat => "invalid_format",
            Self::InvalidKey => "invalid_key",
            Self::InvalidName => "invalid_name",
            Self::InvalidPath => "invalid_path",
            Self::InvalidPolicy => "invalid_policy",
            Self::InvalidUtf8 => "invalid_utf8",
            Self::MaxDepth => "max_depth",
            Self::MergeConflict => "merge_conflict",
            Self::MissingAnnotation => "missing_annotation",
            Self::MissingNode => "missing_node",
            Self::MissingRefTarget => "missing_ref_target",
            Self::NameTooLong => "name_too_long",
            Self::NotNfc => "not_nfc",
            Self::OutOfRange => "out_of_range",
            Self::ReservedName => "reserved_name",
            Self::SizeMismatch => "size_mismatch",
            Self::SymlinkEscape => "symlink_escape",
            Self::TooManyEntries => "too_many_entries",
            Self::TrailerMismatch => "trailer_mismatch",
            Self::TrailingBytes => "trailing_bytes",
            Self::Truncated => "truncated",
            Self::UnknownAlgorithm => "unknown_algorithm",
            Self::UnknownEncoding => "unknown_encoding",
            Self::UnknownKind => "unknown_kind",
            Self::UnknownProfile => "unknown_profile",
            Self::UnresolvedConflict => "unresolved_conflict",
            Self::UnsortedEntries => "unsorted_entries",
            Self::UnsupportedFlags => "unsupported_flags",
            Self::UnsupportedLayout => "unsupported_layout",
            Self::ViewExists => "view_exists",
            Self::ViewMismatch => "view_mismatch",
            Self::ViewMissing => "view_missing",
            Self::WrongArity => "wrong_arity",
        }
    }
}

impl fmt::Display for FormatErrorKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Primary Strongroom error enum across format codecs, tiers, refs, and views.
#[derive(Debug)]
#[non_exhaustive]
pub enum StoreError {
    /// Generic store refusal (`"store_error"`).
    Store {
        /// Human-readable refusal explanation.
        message: String,
    },
    /// Missing, malformed, or mismatched `strongroom.cbor` (`"manifest_error"`).
    Manifest {
        /// Human-readable manifest failure detail.
        message: String,
    },
    /// Content bytes or CRC32C checksum did not match expected digest (`"digest_mismatch"`).
    Integrity {
        /// Human-readable integrity failure detail.
        message: String,
    },
    /// Object digest is not present in the store (`"object_missing"`).
    MissingObject {
        /// Human-readable missing-object diagnostic.
        message: String,
    },
    /// Object was physically erased and has a tombstone (`"object_erased"`).
    ErasedObject {
        /// Human-readable erased-object diagnostic.
        message: String,
    },
    /// Namespace was not declared when opening the store (`"unknown_namespace"`).
    UnknownNamespace {
        /// Unrecognized namespace name.
        namespace: String,
    },
    /// Compare-and-swap lost or ref is not in conflict (`"ref_conflict"`).
    RefConflict {
        /// Human-readable ref conflict explanation.
        message: String,
    },
    /// Write-once ref already names a different digest (`"write_once_refused"`).
    WriteOnceRefused {
        /// Human-readable write-once refusal detail.
        message: String,
    },
    /// Monotone ref target does not descend from current head (`"not_fast_forward"`).
    NotFastForward {
        /// Human-readable fast-forward refusal detail.
        message: String,
    },
    /// Live lock was not released before timeout (`"lock_timeout"`).
    LockTimeout {
        /// Locked file path.
        path: PathBuf,
        /// Human-readable lock timeout detail.
        message: String,
    },
    /// Namespace mutation mode forbids removing the ref (`"ref_protected"`).
    RefProtected {
        /// Human-readable ref protection detail.
        message: String,
    },
    /// Encoded bytes or arguments violate a Strongroom format specification.
    Format {
        /// Fine-grained format error sub-code.
        kind: FormatErrorKind,
        /// Data-tailored human-readable explanation.
        message: String,
    },
    /// Remote tier failed to answer for an object (`"source_unavailable"`).
    Unreachable {
        /// Optional HTTP status code answered by the remote server.
        status: Option<u16>,
        /// Human-readable transport diagnostic.
        message: String,
    },
    /// Remote tier rejected access with HTTP 401/403/451 (`"policy_denied"`).
    PolicyDenied {
        /// Optional HTTP status code (`401`, `403`, or `451`).
        status: Option<u16>,
        /// Human-readable policy denial diagnostic.
        message: String,
    },
    /// Local filesystem I/O failure (`"io"`).
    Io {
        /// Operation label.
        op: &'static str,
        /// Target filesystem path.
        path: PathBuf,
        /// Underlying OS error.
        source: io::Error,
    },
}

impl StoreError {
    /// Construct a [`StoreError::Format`] with the given sub-code and message.
    #[inline]
    pub fn format(kind: FormatErrorKind, message: impl Into<String>) -> Self {
        Self::Format {
            kind,
            message: message.into(),
        }
    }

    /// Construct a [`StoreError::Format`] wrapping a deterministic CBOR [`CodecError`].
    #[inline]
    pub fn invalid_cbor(where_ctx: &str, err: CodecError) -> Self {
        Self::Format {
            kind: FormatErrorKind::InvalidCbor,
            message: format!("{where_ctx} CBOR is invalid: {err}"),
        }
    }

    /// Construct a [`StoreError::Io`] from an operation label, path, and `io::Error`.
    #[inline]
    pub fn io(op: &'static str, path: impl Into<PathBuf>, source: io::Error) -> Self {
        Self::Io {
            op,
            path: path.into(),
            source,
        }
    }

    /// Return the closed `snake_case` diagnostic code for this error.
    #[inline]
    pub const fn code(&self) -> &'static str {
        match self {
            Self::Store { .. } => "store_error",
            Self::Manifest { .. } => "manifest_error",
            Self::Integrity { .. } => "digest_mismatch",
            Self::MissingObject { .. } => "object_missing",
            Self::ErasedObject { .. } => "object_erased",
            Self::UnknownNamespace { .. } => "unknown_namespace",
            Self::RefConflict { .. } => "ref_conflict",
            Self::WriteOnceRefused { .. } => "write_once_refused",
            Self::NotFastForward { .. } => "not_fast_forward",
            Self::LockTimeout { .. } => "lock_timeout",
            Self::RefProtected { .. } => "ref_protected",
            Self::Format { kind, .. } => kind.as_str(),
            Self::Unreachable { .. } => "source_unavailable",
            Self::PolicyDenied { .. } => "policy_denied",
            Self::Io { .. } => "io",
        }
    }
}

impl fmt::Display for StoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Store { message }
            | Self::Manifest { message }
            | Self::Integrity { message }
            | Self::MissingObject { message }
            | Self::ErasedObject { message }
            | Self::RefConflict { message }
            | Self::WriteOnceRefused { message }
            | Self::NotFastForward { message }
            | Self::RefProtected { message }
            | Self::Format { message, .. }
            | Self::Unreachable { message, .. }
            | Self::PolicyDenied { message, .. } => f.write_str(message),
            Self::UnknownNamespace { namespace } => {
                write!(f, "unknown namespace {namespace:?}")
            }
            Self::LockTimeout { message, .. } => f.write_str(message),
            Self::Io { op, path, source } => {
                write!(f, "{op} failed at {}: {source}", path.display())
            }
        }
    }
}

impl std::error::Error for StoreError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Io { source, .. } => Some(source),
            _ => None,
        }
    }
}

#[cfg(feature = "fs")]
impl From<OsError> for StoreError {
    fn from(err: OsError) -> Self {
        match err {
            OsError::LockTimeout { path, waited } => Self::LockTimeout {
                message: format!("timed out waiting {waited:?} for lock {}", path.display()),
                path,
            },
            OsError::InvalidPath { op, path, reason } => Self::Format {
                kind: FormatErrorKind::InvalidPath,
                message: format!("invalid path for {op} at {}: {reason}", path.display()),
            },
            OsError::DestinationExists { path } => Self::Format {
                kind: FormatErrorKind::ViewExists,
                message: format!("destination already exists at {}", path.display()),
            },
            OsError::Io { op, path, source } => Self::Io { op, path, source },
            OsError::IoPair {
                op, dst, source, ..
            } => Self::Io {
                op,
                path: dst,
                source,
            },
            other => Self::Store {
                message: other.to_string(),
            },
        }
    }
}
