use core::fmt;

/// Canonical 65-bit CBOR integer preserving its major-type representation.
///
/// Storing major type 0 and major type 1 separately lets callers and FFI bindings
/// convert values directly to `u64` or `i64` without 128-bit arithmetic on the hot path.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum CborInt {
    /// Major type 0 unsigned integer (`0 ..= 2^64 - 1`).
    Uint(u64),
    /// Major type 1 negative integer (`-1 - i128::from(n)`, spanning `-2^64 ..= -1`).
    Nint(u64),
}

impl CborInt {
    /// Return the exact integer value as `i128`.
    #[inline]
    pub const fn as_i128(self) -> i128 {
        match self {
            Self::Uint(u) => u as i128,
            Self::Nint(n) => -1_i128 - (n as i128),
        }
    }

    /// Return the value as `u64` when it is non-negative (major type 0).
    #[inline]
    pub const fn as_u64(self) -> Option<u64> {
        match self {
            Self::Uint(u) => Some(u),
            Self::Nint(_) => None,
        }
    }

    /// Return the value as `i64` when it fits in `i64::MIN..=i64::MAX`.
    #[inline]
    pub const fn as_i64(self) -> Option<i64> {
        match self {
            Self::Uint(u) => {
                if u <= i64::MAX as u64 {
                    Some(u as i64)
                } else {
                    None
                }
            }
            Self::Nint(n) => {
                if n <= i64::MAX as u64 {
                    Some(-1_i64 - (n as i64))
                } else {
                    None
                }
            }
        }
    }
}

/// Logical kind of a CBOR data item in the deterministic subset.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum ItemKind {
    /// `null` (`0xf6`).
    Null,
    /// `false` or `true` (`0xf4` or `0xf5`).
    Bool,
    /// Integer in `-2^64 ..= 2^64 - 1` (major types 0 and 1).
    Int,
    /// IEEE 754 floating-point number (`f16`, `f32`, or `f64`).
    Float,
    /// Definite-length byte string (major type 2).
    Bytes,
    /// Definite-length valid UTF-8 text string (major type 3).
    Text,
    /// Definite-length array (major type 4).
    Array,
    /// Definite-length map with text keys (major type 5).
    Map,
}

impl fmt::Display for ItemKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let name = match self {
            Self::Null => "null",
            Self::Bool => "bool",
            Self::Int => "int",
            Self::Float => "float",
            Self::Bytes => "bytes",
            Self::Text => "text",
            Self::Array => "array",
            Self::Map => "map",
        };
        f.write_str(name)
    }
}

/// Error returned when a value has no deterministic encoding or input bytes are invalid.
///
/// [`CodecError::code`] returns a closed `snake_case` machine-readable code mapping 1:1
/// to each variant, [`CodecError::offset`] reports the byte offset when applicable, and
/// [`Display`](fmt::Display) renders a descriptive English diagnostic tailored to the
/// offending input data.
#[non_exhaustive]
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum CodecError {
    /// An argument used more bytes than the shortest encoding requires.
    NotShortestForm {
        /// Decoded argument value.
        argument: u64,
        /// Byte width used by the argument.
        width: usize,
        /// Byte offset of the item head.
        offset: usize,
    },
    /// An indefinite-length item or standalone break byte (`0xff`) appeared.
    IndefiniteLength {
        /// Byte offset of the item head.
        offset: usize,
    },
    /// Additional information 28, 29, 30, or invalid 31 appeared.
    ReservedAdditionalInfo {
        /// The 5-bit additional information field.
        info: u8,
        /// Byte offset of the item head.
        offset: usize,
    },
    /// A CBOR tag (major type 6) appeared.
    TagRefused {
        /// Decoded tag number.
        tag: u64,
        /// Byte offset of the item head.
        offset: usize,
    },
    /// A simple value other than `false`, `true`, or `null` appeared.
    SimpleValueRefused {
        /// Decoded simple value byte.
        value: u8,
        /// Byte offset of the item head.
        offset: usize,
    },
    /// A float was encoded in more bytes than needed to represent it exactly.
    FloatNotShortest {
        /// Byte width used by the float payload (4 or 8).
        width: usize,
        /// Byte offset of the item head.
        offset: usize,
    },
    /// A `NaN` bit pattern other than canonical `f97e00` appeared.
    NonCanonicalNan {
        /// Byte offset of the item head.
        offset: usize,
    },
    /// A map key was not a text string (major type 3).
    MapKeyNotText {
        /// Byte offset of the key head.
        offset: usize,
    },
    /// A map key sorted before the previous key in canonical encoded byte order.
    MapKeysNotSorted {
        /// Byte offset of the out-of-order key head.
        offset: usize,
    },
    /// A map contained the same text key more than once.
    DuplicateMapKey {
        /// Byte offset of the duplicate key head.
        offset: usize,
    },
    /// A text string contained invalid UTF-8 bytes.
    InvalidUtf8 {
        /// Byte offset of the text payload start.
        offset: usize,
    },
    /// Input ended before the item or declared payload finished.
    Truncated {
        /// Number of bytes required.
        wanted: u64,
        /// Number of bytes remaining in the input.
        left: usize,
        /// Byte offset where the bytes were expected.
        offset: usize,
    },
    /// Unconsumed bytes remained after decoding one top-level item.
    TrailingBytes {
        /// Byte offset of the first trailing byte.
        offset: usize,
    },
    /// An integer fell outside `-2^64 ..= 2^64 - 1`.
    IntegerOutOfRange {
        /// The offending integer value.
        value: i128,
    },
    /// Containers nested deeper than [`crate::MAX_DEPTH`].
    MaxDepthExceeded {
        /// Configured nesting depth limit.
        limit: usize,
    },
    /// The next CBOR item had a different [`ItemKind`] than requested.
    UnexpectedKind {
        /// Expected item kind.
        expected: ItemKind,
        /// Actual item kind found in the input.
        found: ItemKind,
        /// Byte offset of the item head.
        offset: usize,
    },
    /// A decoded integer did not fit in the requested narrower Rust integer type.
    IntegerNarrowing {
        /// Name of the target Rust integer type (such as `"u64"` or `"i64"`).
        target: &'static str,
        /// Decoded integer value.
        value: i128,
        /// Byte offset of the item head.
        offset: usize,
    },
    /// A streaming cursor produced or consumed a different number of items than declared.
    ContainerLengthMismatch {
        /// Declared or required item count.
        expected: u64,
        /// Actual item count observed.
        actual: u64,
    },
    /// The canonical encoded byte length exceeded the platform allocation limit (`isize::MAX`).
    LengthOverflow {
        /// Computed (or saturated) canonical encoded length in bytes.
        total: u64,
    },
    /// A caller-supplied destination slice did not have enough remaining capacity.
    BufferTooSmall {
        /// Total bytes required in the destination buffer.
        needed: usize,
        /// Total capacity of the destination buffer.
        capacity: usize,
    },
    /// A byte string had a different byte length than required by `read_byte_array`.
    UnexpectedByteLength {
        /// Required byte length.
        expected: usize,
        /// Actual byte length found.
        actual: usize,
        /// Byte offset of the item head.
        offset: usize,
    },
}

impl CodecError {
    /// Return the closed `snake_case` machine-readable error code for this variant.
    pub const fn code(&self) -> &'static str {
        match self {
            Self::NotShortestForm { .. } => "not_shortest_form",
            Self::IndefiniteLength { .. } => "indefinite_length",
            Self::ReservedAdditionalInfo { .. } => "reserved_additional_info",
            Self::TagRefused { .. } => "tag_refused",
            Self::SimpleValueRefused { .. } => "simple_value_refused",
            Self::FloatNotShortest { .. } => "float_not_shortest",
            Self::NonCanonicalNan { .. } => "non_canonical_nan",
            Self::MapKeyNotText { .. } => "map_key_not_text",
            Self::MapKeysNotSorted { .. } => "map_keys_not_sorted",
            Self::DuplicateMapKey { .. } => "duplicate_map_key",
            Self::InvalidUtf8 { .. } => "invalid_utf8",
            Self::Truncated { .. } => "truncated",
            Self::TrailingBytes { .. } => "trailing_bytes",
            Self::IntegerOutOfRange { .. } => "integer_out_of_range",
            Self::MaxDepthExceeded { .. } => "max_depth_exceeded",
            Self::UnexpectedKind { .. } => "unexpected_kind",
            Self::IntegerNarrowing { .. } => "integer_narrowing",
            Self::ContainerLengthMismatch { .. } => "container_length_mismatch",
            Self::LengthOverflow { .. } => "length_overflow",
            Self::BufferTooSmall { .. } => "buffer_too_small",
            Self::UnexpectedByteLength { .. } => "unexpected_byte_length",
        }
    }

    /// Return the offending byte offset within the input slice, if applicable.
    pub const fn offset(&self) -> Option<usize> {
        match self {
            Self::NotShortestForm { offset, .. }
            | Self::IndefiniteLength { offset }
            | Self::ReservedAdditionalInfo { offset, .. }
            | Self::TagRefused { offset, .. }
            | Self::SimpleValueRefused { offset, .. }
            | Self::FloatNotShortest { offset, .. }
            | Self::NonCanonicalNan { offset }
            | Self::MapKeyNotText { offset }
            | Self::MapKeysNotSorted { offset }
            | Self::DuplicateMapKey { offset }
            | Self::InvalidUtf8 { offset }
            | Self::Truncated { offset, .. }
            | Self::TrailingBytes { offset }
            | Self::UnexpectedKind { offset, .. }
            | Self::IntegerNarrowing { offset, .. }
            | Self::UnexpectedByteLength { offset, .. } => Some(*offset),
            Self::IntegerOutOfRange { .. }
            | Self::MaxDepthExceeded { .. }
            | Self::ContainerLengthMismatch { .. }
            | Self::LengthOverflow { .. }
            | Self::BufferTooSmall { .. } => None,
        }
    }
}

impl fmt::Display for CodecError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NotShortestForm {
                argument,
                width,
                offset,
            } => write!(
                f,
                "CBOR argument {argument} uses non-shortest {width}-byte encoding at offset {offset}"
            ),
            Self::IndefiniteLength { offset } => write!(
                f,
                "indefinite-length CBOR header or break byte (0xff) at offset {offset} (definite length required)"
            ),
            Self::ReservedAdditionalInfo { info, offset } => write!(
                f,
                "reserved CBOR additional information {info} (0x{info:02x}) at offset {offset}"
            ),
            Self::TagRefused { tag, offset } => write!(
                f,
                "CBOR tag {tag} refused at offset {offset} (tags are outside the deterministic subset)"
            ),
            Self::SimpleValueRefused { value, offset } => write!(
                f,
                "CBOR simple value {value} (0x{value:02x}) refused at offset {offset} (only false, true, and null are allowed)"
            ),
            Self::FloatNotShortest { width, offset } => write!(
                f,
                "{width}-byte IEEE 754 float at offset {offset} has a shorter exact representation"
            ),
            Self::NonCanonicalNan { offset } => write!(
                f,
                "non-canonical IEEE 754 NaN bit pattern at offset {offset} (canonical NaN is 0xf97e00)"
            ),
            Self::MapKeyNotText { offset } => write!(
                f,
                "CBOR map key at offset {offset} is not a UTF-8 text string (major type 3)"
            ),
            Self::MapKeysNotSorted { offset } => write!(
                f,
                "CBOR map key at offset {offset} sorts before previous key in canonical encoded byte order"
            ),
            Self::DuplicateMapKey { offset } => {
                write!(f, "duplicate CBOR map key at offset {offset}")
            }
            Self::InvalidUtf8 { offset } => write!(
                f,
                "invalid UTF-8 in CBOR text payload starting at offset {offset}"
            ),
            Self::Truncated {
                wanted,
                left,
                offset,
            } => write!(
                f,
                "truncated CBOR input at offset {offset}: needed {wanted} byte(s), only {left} remaining"
            ),
            Self::TrailingBytes { offset } => write!(
                f,
                "trailing unconsumed byte(s) starting at offset {offset} after top-level CBOR item"
            ),
            Self::IntegerOutOfRange { value } => write!(
                f,
                "integer {value} exceeds CBOR 65-bit range (-2^64..=2^64 - 1)"
            ),
            Self::MaxDepthExceeded { limit } => {
                write!(f, "CBOR container nesting exceeds maximum depth of {limit}")
            }
            Self::UnexpectedKind {
                expected,
                found,
                offset,
            } => write!(
                f,
                "expected CBOR {expected}, found {found} at offset {offset}"
            ),
            Self::IntegerNarrowing {
                target,
                value,
                offset,
            } => write!(
                f,
                "CBOR integer {value} at offset {offset} overflows target type {target}"
            ),
            Self::ContainerLengthMismatch { expected, actual } => write!(
                f,
                "CBOR container item count mismatch: declared {expected}, observed {actual}"
            ),
            Self::LengthOverflow { total } => write!(
                f,
                "canonical CBOR encoded length {total} exceeds platform allocation limit ({})",
                isize::MAX
            ),
            Self::BufferTooSmall { needed, capacity } => write!(
                f,
                "destination buffer of {capacity} byte(s) is too small (need at least {needed} byte(s))"
            ),
            Self::UnexpectedByteLength {
                expected,
                actual,
                offset,
            } => write!(
                f,
                "expected {expected}-byte CBOR byte string at offset {offset}, found {actual} byte(s)"
            ),
        }
    }
}

impl core::error::Error for CodecError {}
