use core::fmt;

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
/// The [`Display`](fmt::Display) message includes the rule phrase that identifies why
/// encoding or decoding refused the input.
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
                "not the shortest form: {argument} in {width} bytes at offset {offset}"
            ),
            Self::IndefiniteLength { offset } => {
                write!(f, "indefinite length at offset {offset}")
            }
            Self::ReservedAdditionalInfo { info, offset } => {
                write!(
                    f,
                    "reserved additional information {info} at offset {offset}"
                )
            }
            Self::TagRefused { tag, offset } => {
                write!(f, "tag {tag} at offset {offset}: tags are refused")
            }
            Self::SimpleValueRefused { value, offset } => {
                write!(f, "simple value {value} is refused at offset {offset}")
            }
            Self::FloatNotShortest { width, offset } => {
                write!(
                    f,
                    "float is not in its shortest form: {width} bytes at offset {offset}"
                )
            }
            Self::NonCanonicalNan { offset } => {
                write!(f, "NaN is not the canonical NaN f97e00 at offset {offset}")
            }
            Self::MapKeyNotText { offset } => {
                write!(f, "map key is not a text string at offset {offset}")
            }
            Self::MapKeysNotSorted { offset } => {
                write!(f, "map keys are not sorted at offset {offset}")
            }
            Self::DuplicateMapKey { offset } => {
                write!(f, "duplicate map key at offset {offset}")
            }
            Self::InvalidUtf8 { offset } => {
                write!(f, "not valid UTF-8 at offset {offset}")
            }
            Self::Truncated {
                wanted,
                left,
                offset,
            } => write!(
                f,
                "truncated: {wanted} bytes wanted at offset {offset}, {left} left"
            ),
            Self::TrailingBytes { offset } => {
                write!(f, "trailing bytes after the item at offset {offset}")
            }
            Self::IntegerOutOfRange { value } => {
                write!(f, "integer past 64 bits: {value}")
            }
            Self::MaxDepthExceeded { limit } => {
                write!(f, "nesting deeper than {limit}")
            }
            Self::UnexpectedKind {
                expected,
                found,
                offset,
            } => write!(f, "expected {expected}, found {found} at offset {offset}"),
            Self::IntegerNarrowing {
                target,
                value,
                offset,
            } => write!(
                f,
                "integer {value} out of range for {target} at offset {offset}"
            ),
            Self::ContainerLengthMismatch { expected, actual } => write!(
                f,
                "container length mismatch: expected {expected} items, got {actual}"
            ),
        }
    }
}

impl core::error::Error for CodecError {}
