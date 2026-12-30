use std::fmt;
use std::io;
use std::path::PathBuf;
use std::time::Duration;

/// Convenience result alias for [`livery-os`](crate) operations.
pub type Result<T> = std::result::Result<T, OsError>;

/// Structured error returned by [`livery-os`](crate) primitives.
///
/// [`OsError::code`] returns a closed `snake_case` machine-readable error code mapping
/// 1:1 to every variant, [`OsError::io_error`] exposes any underlying [`std::io::Error`],
/// and [`Display`](fmt::Display) renders rich syscall and path context.
#[non_exhaustive]
#[derive(Debug)]
pub enum OsError {
    /// Single-path OS or filesystem operation failed.
    Io {
        /// Syscall or operation name (for example `"open_readonly_shared"` or `"fsync"`).
        op: &'static str,
        /// Target filesystem path or handle label.
        path: PathBuf,
        /// Underlying OS I/O error.
        source: io::Error,
    },
    /// Two-path OS or filesystem operation (such as rename, clone, or hardlink) failed.
    IoPair {
        /// Syscall or operation name (for example `"replace_atomic"` or `"hard_link"`).
        op: &'static str,
        /// Source path.
        src: PathBuf,
        /// Destination path.
        dst: PathBuf,
        /// Underlying OS I/O error.
        source: io::Error,
    },
    /// Random-offset [`read_exact_at`](crate::read_exact_at) hit EOF before filling the buffer.
    ShortRead {
        /// Requested starting byte offset.
        offset: u64,
        /// Total bytes requested.
        expected: usize,
        /// Bytes actually read before EOF.
        actual: usize,
    },
    /// File offset plus read length overflowed `u64`.
    OffsetOverflow {
        /// Starting byte offset.
        offset: u64,
        /// Requested read length.
        len: usize,
    },
    /// Supplied path is structurally invalid for the requested operation.
    InvalidPath {
        /// Operation name.
        op: &'static str,
        /// Offending path.
        path: PathBuf,
        /// Static explanation of why the path was rejected.
        reason: &'static str,
    },
    /// Target path already exists when non-overwriting creation was requested.
    DestinationExists {
        /// Existing destination path.
        path: PathBuf,
    },
    /// Cross-process lock acquisition timed out while held by a live owner.
    LockTimeout {
        /// Contended lockfile path.
        path: PathBuf,
        /// Total duration waited before timing out.
        waited: Duration,
    },
    /// Caller-supplied lock owner token failed validation.
    InvalidLockToken {
        /// Static explanation of why the token was rejected.
        reason: &'static str,
    },
    /// Host key, platform, architecture, or Linux libc could not be mapped to Livery's 8 hosts.
    UnsupportedHost {
        /// Descriptive diagnostic of the unrecognised host metadata.
        detail: String,
    },
    /// Base home or platform data directory could not be resolved from the environment.
    MissingHomeDir {
        /// Primary environment variable that was expected (for example `"HOME"`).
        var: &'static str,
    },
    /// UTC timestamp string or Unix-seconds value failed 20-byte `YYYY-MM-DDTHH:MM:SSZ` validation.
    InvalidTimestamp {
        /// Offending input string or formatted numeric value.
        value: String,
        /// Static explanation of why validation failed.
        reason: &'static str,
    },
}

impl OsError {
    /// Return the closed `snake_case` machine-readable error code for this variant.
    #[inline]
    pub const fn code(&self) -> &'static str {
        match self {
            Self::Io { .. } => "io",
            Self::IoPair { .. } => "io_pair",
            Self::ShortRead { .. } => "short_read",
            Self::OffsetOverflow { .. } => "offset_overflow",
            Self::InvalidPath { .. } => "invalid_path",
            Self::DestinationExists { .. } => "destination_exists",
            Self::LockTimeout { .. } => "lock_timeout",
            Self::InvalidLockToken { .. } => "invalid_lock_token",
            Self::UnsupportedHost { .. } => "unsupported_host",
            Self::MissingHomeDir { .. } => "missing_home_dir",
            Self::InvalidTimestamp { .. } => "invalid_timestamp",
        }
    }

    /// Return a reference to the underlying [`std::io::Error`], if this error wraps one.
    #[inline]
    pub const fn io_error(&self) -> Option<&io::Error> {
        match self {
            Self::Io { source, .. } | Self::IoPair { source, .. } => Some(source),
            Self::ShortRead { .. }
            | Self::OffsetOverflow { .. }
            | Self::InvalidPath { .. }
            | Self::DestinationExists { .. }
            | Self::LockTimeout { .. }
            | Self::InvalidLockToken { .. }
            | Self::UnsupportedHost { .. }
            | Self::MissingHomeDir { .. }
            | Self::InvalidTimestamp { .. } => None,
        }
    }

    pub(crate) fn io(op: &'static str, path: impl Into<PathBuf>, source: io::Error) -> Self {
        Self::Io {
            op,
            path: path.into(),
            source,
        }
    }

    pub(crate) fn io_pair(
        op: &'static str,
        src: impl Into<PathBuf>,
        dst: impl Into<PathBuf>,
        source: io::Error,
    ) -> Self {
        Self::IoPair {
            op,
            src: src.into(),
            dst: dst.into(),
            source,
        }
    }
}

pub(crate) fn map_io<T>(res: io::Result<T>, op: &'static str, path: &std::path::Path) -> Result<T> {
    match res {
        Ok(val) => Ok(val),
        Err(err) => Err(OsError::io(op, path, err)),
    }
}

pub(crate) fn map_io_pair<T>(
    res: io::Result<T>,
    op: &'static str,
    src: &std::path::Path,
    dst: &std::path::Path,
) -> Result<T> {
    match res {
        Ok(val) => Ok(val),
        Err(err) => Err(OsError::io_pair(op, src, dst, err)),
    }
}

impl fmt::Display for OsError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io { op, path, source } => {
                write!(f, "{op} failed at {}: {source}", path.display())
            }
            Self::IoPair {
                op,
                src,
                dst,
                source,
            } => write!(
                f,
                "{op} failed from {} to {}: {source}",
                src.display(),
                dst.display()
            ),
            Self::ShortRead {
                offset,
                expected,
                actual,
            } => write!(
                f,
                "short read at offset {offset}: expected {expected} byte(s), read {actual} byte(s)"
            ),
            Self::OffsetOverflow { offset, len } => {
                write!(f, "read offset {offset} plus length {len} overflows u64")
            }
            Self::InvalidPath { op, path, reason } => {
                write!(f, "{op} rejected path {}: {reason}", path.display())
            }
            Self::DestinationExists { path } => {
                write!(f, "destination {} already exists", path.display())
            }
            Self::LockTimeout { path, waited } => write!(
                f,
                "timed out after {waited:?} waiting for lock {}",
                path.display()
            ),
            Self::InvalidLockToken { reason } => {
                write!(f, "invalid lock owner token: {reason}")
            }
            Self::UnsupportedHost { detail } => {
                write!(f, "unsupported host: {detail}")
            }
            Self::MissingHomeDir { var } => {
                write!(
                    f,
                    "cannot resolve user data directory: environment variable {var} is unset"
                )
            }
            Self::InvalidTimestamp { value, reason } => {
                write!(f, "invalid UTC timestamp {value:?}: {reason}")
            }
        }
    }
}

impl std::error::Error for OsError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Io { source, .. } | Self::IoPair { source, .. } => Some(source),
            Self::ShortRead { .. }
            | Self::OffsetOverflow { .. }
            | Self::InvalidPath { .. }
            | Self::DestinationExists { .. }
            | Self::LockTimeout { .. }
            | Self::InvalidLockToken { .. }
            | Self::UnsupportedHost { .. }
            | Self::MissingHomeDir { .. }
            | Self::InvalidTimestamp { .. } => None,
        }
    }
}
