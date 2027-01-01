//! NFC checks that give the Unicode 16.0.0 answer with every version of the
//! `unicode-normalization` tables (`spec/profiles.md`).
//!
//! Unicode never changes how an assigned character normalises. A later version can only
//! assign characters that 16.0.0 leaves unassigned, and 16.0.0 treats an unassigned
//! character as one that never reorders and never combines with its neighbours.

/// Characters that Unicode 17.0.0 or 18.0.0 assigns with a non-zero combining class, as
/// inclusive ranges in ascending order. Unicode 16.0.0 leaves all of them unassigned.
///
/// The test `nfc_answers_match_unicode_16` fails when the resolved tables hold a character
/// that belongs here and is missing.
const COMBINING_AFTER_16_0_0: &[(char, char)] = &[
    ('\u{5C8}', '\u{5C9}'),
    ('\u{1ACF}', '\u{1AF0}'),
    ('\u{10ECB}', '\u{10ECF}'),
    ('\u{10EF0}', '\u{10EFB}'),
    ('\u{1D127}', '\u{1D128}'),
    ('\u{1D250}', '\u{1D252}'),
    ('\u{1D25B}', '\u{1D25C}'),
    ('\u{1D25F}', '\u{1D25F}'),
    ('\u{1D280}', '\u{1D281}'),
    ('\u{1E6E3}', '\u{1E6E3}'),
    ('\u{1E6E6}', '\u{1E6E6}'),
    ('\u{1E6EE}', '\u{1E6EF}'),
    ('\u{1E6F5}', '\u{1E6F5}'),
];

/// Return `true` when Unicode 16.0.0 leaves `ch` unassigned and a later version makes it a
/// combining mark.
fn is_inert_in_16_0_0(ch: char) -> bool {
    COMBINING_AFTER_16_0_0
        .iter()
        .any(|&(lo, hi)| (lo..=hi).contains(&ch))
}

/// Return `true` when `text` is in Unicode 16.0.0 NFC form.
///
/// An inert character never interacts with its neighbours, so `text` is in NFC form when
/// every part between two inert characters is.
pub(crate) fn is_nfc(text: &str) -> bool {
    text.is_ascii()
        || text
            .split(is_inert_in_16_0_0)
            .all(unicode_normalization::is_nfc)
}

#[cfg(test)]
mod tests {
    use sha2::{Digest as _, Sha256};
    use unicode_normalization::char::{canonical_combining_class, decompose_canonical};

    use super::{is_inert_in_16_0_0, is_nfc};

    #[test]
    fn unordered_marks_are_refused_and_later_marks_are_inert() {
        // U+0323 has class 220 and U+0301 class 230, so only one order is canonical.
        assert!(!is_nfc("q\u{301}\u{323}"));
        assert!(!is_nfc("e\u{301}"));
        assert!(!is_nfc("\u{1ACF}e\u{301}"));
        assert!(is_nfc("q\u{323}\u{301}"));
        assert!(is_nfc("\u{E9}"));
        // Unicode 17.0.0 gives U+1ACF class 230 and U+1ADD class 220.
        assert!(is_nfc("q\u{1ACF}\u{1ADD}"));
        assert!(is_nfc("q\u{1ACF}\u{323}"));
    }

    #[test]
    fn nfc_answers_match_unicode_16() {
        let mut hasher = Sha256::new();
        for ch in '\0'..=char::MAX {
            let mut single = String::from(ch);
            let class = if is_inert_in_16_0_0(ch) {
                0
            } else {
                canonical_combining_class(ch)
            };
            let normal = is_nfc(&single);
            single.clear();
            decompose_canonical(ch, |part| single.push(part));
            if class != 0 || !normal || !single.chars().eq([ch]) {
                hasher.update(u32::from(ch).to_be_bytes());
                hasher.update([class, u8::from(normal)]);
                hasher.update(single.as_bytes());
                hasher.update([0xFF]);
            }
        }
        assert_eq!(
            crate::digest::hex_encode(&hasher.finalize()),
            "46dff92e56b22826bb631c026a46d712d4b052e928c3f95b31b194873a3b143c"
        );
    }
}
