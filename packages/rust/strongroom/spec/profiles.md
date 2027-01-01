# Filesystem Profiles and `%XX` Escaping

Strongroom defines two entry-name profiles (default `portable`), pinned to
Unicode `16.0.0` NFC normalization and Unicode `16.0.0` full case-folding
(`C + F` mappings from `CaseFolding-16.0.0.txt`):

- `portable`: rejects empty names, `.`, `..`, `/`, NUL, non-NFC strings,
  lone UTF-16 surrogates (`invalid_utf8`), names over `255` UTF-8 bytes, `\`,
  ASCII control characters (`0x00..0x1f`, `0x7f`), `:*?"<>|`, trailing space or
  dot, and Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`,
  `COM1..9`, `LPT1..9`, superscript `1..3`).
- `permissive`: rejects only empty names, `.`, `..`, `/`, NUL, non-NFC strings,
  lone surrogates (`invalid_utf8`), and names over `255` UTF-8 bytes.

When materialising onto a host that cannot represent a name directly (or when
siblings collide under Unicode `16.0.0` full case-folding), Strongroom applies
deterministic uppercase `%XX` UTF-8 byte escaping. When `case_collision = true`,
characters whose Unicode `16.0.0` full case-fold differs from the character
itself (including Greek final/medial sigma pairs and multi-character folds such
as `ß -> ss`) are escaped so colliding siblings stay distinct. The `255` UTF-8
byte ceiling is enforced *after* `%XX` escaping (`FormatError(code="name_too_long")`).

Decoding rejects truncated escapes, lowercase hex, `%00`, `%2F`, invalid
UTF-8, and non-NFC results. Non-UTF-8 directory entries observed on disk map to
`FormatError(code="invalid_utf8")`.
