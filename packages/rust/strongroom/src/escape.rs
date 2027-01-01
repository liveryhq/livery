//! Filesystem entry-name profiles (`portable` and `permissive`) and reversible `%XX`
//! escaping (`spec/profiles.md`).

use std::collections::{BTreeMap, HashMap};
use std::fmt;
use std::str::FromStr;

use crate::casefold::{casefold_str, char_changes_under_casefold};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::nfc::is_nfc;

/// Maximum UTF-8 byte length of a single directory entry name (before and after `%XX`
/// escaping).
pub(crate) const NAME_BUDGET: usize = 255;

/// Filesystem profile governing allowed directory entry names.
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum Profile {
    /// Cross-platform portable profile banning Windows device names, trailing space/dot,
    /// control bytes, and `\:*?"<>|`.
    #[default]
    Portable,
    /// Permissive POSIX profile banning only empty names, `.`, `..`, `/`, NUL, non-NFC,
    /// and names longer than `255` bytes of UTF-8.
    Permissive,
}

impl Profile {
    /// Return the lowercase wire name (`"portable"` or `"permissive"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Portable => "portable",
            Self::Permissive => "permissive",
        }
    }

    /// Parse `"portable"` or `"permissive"`.
    pub fn parse(s: &str) -> Result<Self> {
        match s {
            "portable" => Ok(Self::Portable),
            "permissive" => Ok(Self::Permissive),
            _ => Err(StoreError::format(
                FormatErrorKind::UnknownProfile,
                format!("unknown profile {s:?} (expected \"portable\" or \"permissive\")"),
            )),
        }
    }
}

impl fmt::Display for Profile {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Profile {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

#[inline]
fn is_portable_forbidden_char(ch: char) -> bool {
    let cp = ch as u32;
    cp < 0x20 || cp == 0x7F || matches!(ch, '\\' | ':' | '*' | '?' | '"' | '<' | '>' | '|')
}

pub(crate) fn is_windows_reserved_name(name: &str) -> bool {
    let stem = name.split('.').next().unwrap_or("").trim_end_matches(' ');
    if stem.is_empty() || stem.len() > 21 {
        return false;
    }
    let mut upper_buf = [0u8; 28];
    let mut pos = 0usize;
    for ch in stem.chars() {
        for uch in ch.to_uppercase() {
            let len = uch.len_utf8();
            if pos + len > upper_buf.len() {
                return false;
            }
            uch.encode_utf8(&mut upper_buf[pos..pos + len]);
            pos += len;
        }
    }
    let upper = core::str::from_utf8(&upper_buf[..pos]).expect("encoded chars are valid UTF-8");
    matches!(
        upper,
        "CON"
            | "CONIN$"
            | "CONOUT$"
            | "PRN"
            | "AUX"
            | "NUL"
            | "COM1"
            | "COM2"
            | "COM3"
            | "COM4"
            | "COM5"
            | "COM6"
            | "COM7"
            | "COM8"
            | "COM9"
            | "COM\u{00b9}"
            | "COM\u{00b2}"
            | "COM\u{00b3}"
            | "LPT1"
            | "LPT2"
            | "LPT3"
            | "LPT4"
            | "LPT5"
            | "LPT6"
            | "LPT7"
            | "LPT8"
            | "LPT9"
            | "LPT\u{00b9}"
            | "LPT\u{00b2}"
            | "LPT\u{00b3}"
    )
}

/// Validate a single directory entry name under `profile`.
pub(crate) fn validate_name(name: &str, profile: Profile) -> Result<&str> {
    if name.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::InvalidName,
            "entry name is empty",
        ));
    }
    if name == "." || name == ".." {
        return Err(StoreError::format(
            FormatErrorKind::InvalidName,
            format!("entry name {name:?} is a relative directory marker"),
        ));
    }
    if name.bytes().any(|b| b == b'/' || b == 0) {
        return Err(StoreError::format(
            FormatErrorKind::ForbiddenChar,
            format!("entry name {name:?} contains '/' or NUL"),
        ));
    }
    if !name.is_ascii() && !is_nfc(name) {
        return Err(StoreError::format(
            FormatErrorKind::NotNfc,
            format!("entry name {name:?} is not in Unicode NFC"),
        ));
    }
    if name.len() > NAME_BUDGET {
        return Err(StoreError::format(
            FormatErrorKind::NameTooLong,
            format!(
                "entry name {name:?} is longer than {NAME_BUDGET} UTF-8 bytes ({} bytes)",
                name.len()
            ),
        ));
    }
    if profile == Profile::Portable {
        for ch in name.chars() {
            if is_portable_forbidden_char(ch) {
                return Err(StoreError::format(
                    FormatErrorKind::ForbiddenChar,
                    format!("entry name {name:?} contains forbidden portable character {ch:?}"),
                ));
            }
        }
        if name.ends_with(' ') || name.ends_with('.') {
            return Err(StoreError::format(
                FormatErrorKind::ForbiddenChar,
                format!("entry name {name:?} ends in a space or dot"),
            ));
        }
        if is_windows_reserved_name(name) {
            return Err(StoreError::format(
                FormatErrorKind::ReservedName,
                format!("entry name {name:?} is a Windows-reserved device name"),
            ));
        }
    }
    Ok(name)
}

#[inline]
fn push_pct_encoded_char(out: &mut String, ch: char) {
    const HEX: &[u8; 16] = b"0123456789ABCDEF";
    let mut utf8 = [0u8; 4];
    for &b in ch.encode_utf8(&mut utf8).as_bytes() {
        out.push('%');
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0F) as usize] as char);
    }
}

/// Escape UTF-8 `raw` bytes into a reversible `%XX` form, rejecting invalid UTF-8
/// (including WTF-8 / CESU-8 lone surrogates) with `invalid_utf8`.
pub fn escape_name_bytes(raw: &[u8], case_collision: bool) -> Result<String> {
    let name = std::str::from_utf8(raw).map_err(|err| {
        StoreError::format(
            FormatErrorKind::InvalidUtf8,
            format!("entry name is not valid UTF-8: {err}"),
        )
    })?;
    escape_name(name, case_collision)
}

/// Escape `name` into a reversible Windows/POSIX-safe uppercase `%XX` form.
///
/// The escaped name has at most `255` bytes of UTF-8; a longer one is an error.
pub fn escape_name(name: &str, case_collision: bool) -> Result<String> {
    validate_name(name, Profile::Permissive)?;
    let reserved = is_windows_reserved_name(name);
    let mut out = String::with_capacity(name.len());
    let mut iter = name.char_indices().peekable();
    while let Some((byte_idx, ch)) = iter.next() {
        let is_last = iter.peek().is_none();
        let must_escape = ch == '%'
            || is_portable_forbidden_char(ch)
            || (is_last && (ch == ' ' || ch == '.'))
            || (reserved && byte_idx == 0)
            || (case_collision && char_changes_under_casefold(ch));
        if must_escape {
            push_pct_encoded_char(&mut out, ch);
        } else {
            out.push(ch);
        }
    }
    if out.len() > NAME_BUDGET {
        return Err(StoreError::format(
            FormatErrorKind::NameTooLong,
            format!(
                "escaped entry name {out:?} for {name:?} is {} UTF-8 bytes (max {NAME_BUDGET})",
                out.len()
            ),
        ));
    }
    Ok(out)
}

#[inline]
const fn decode_upper_hex_nibble(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

/// Reverse uppercase `%XX` escaping back into a validated NFC entry name.
pub fn unescape_name(escaped: &str) -> Result<String> {
    if escaped.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::InvalidEscape,
            "escaped name is empty",
        ));
    }
    let bytes = escaped.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut idx = 0usize;
    while idx < bytes.len() {
        if bytes[idx] == b'%' {
            if idx + 2 >= bytes.len() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidEscape,
                    format!("truncated percent-escape in {escaped:?}"),
                ));
            }
            let (Some(hi), Some(lo)) = (
                decode_upper_hex_nibble(bytes[idx + 1]),
                decode_upper_hex_nibble(bytes[idx + 2]),
            ) else {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidEscape,
                    format!("non-uppercase hex escape in {escaped:?}"),
                ));
            };
            let decoded_byte = (hi << 4) | lo;
            if decoded_byte == 0 || decoded_byte == b'/' {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidEscape,
                    format!(
                        "forbidden escaped byte %{}{} in {escaped:?}",
                        bytes[idx + 1] as char,
                        bytes[idx + 2] as char
                    ),
                ));
            }
            out.push(decoded_byte);
            idx += 3;
        } else {
            out.push(bytes[idx]);
            idx += 1;
        }
    }
    let decoded = String::from_utf8(out).map_err(|err| {
        StoreError::format(
            FormatErrorKind::InvalidUtf8,
            format!("escaped name {escaped:?} is not valid UTF-8: {err}"),
        )
    })?;
    validate_name(&decoded, Profile::Permissive)?;
    Ok(decoded)
}

/// Map each sibling entry name to its deterministic escaped filesystem name, detecting
/// case-folding collisions across siblings.
pub fn escape_siblings<S: AsRef<str>>(names: &[S]) -> Result<BTreeMap<String, String>> {
    let mut counts: HashMap<String, usize> = HashMap::with_capacity(names.len());
    let mut folded_per_idx: Vec<String> = Vec::with_capacity(names.len());
    for raw in names {
        let name = raw.as_ref();
        validate_name(name, Profile::Permissive)?;
        let folded = casefold_str(name);
        *counts.entry(folded.clone()).or_insert(0) += 1;
        folded_per_idx.push(folded);
    }
    let mut out = BTreeMap::new();
    for (raw, folded) in names.iter().zip(folded_per_idx.iter()) {
        let name = raw.as_ref();
        let collision = counts.get(folded).copied().unwrap_or(0) > 1;
        out.insert(name.to_owned(), escape_name(name, collision)?);
    }
    Ok(out)
}
