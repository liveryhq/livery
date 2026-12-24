# Filesystem Profiles and `%XX` Escaping

Strongroom defines two entry-name profiles (default `portable`):

- `portable`: rejects empty names, `.`, `..`, `/`, NUL, non-NFC strings, names
  over `255` UTF-8 bytes, `\`, ASCII control characters (`0x00..0x1f`,
  `0x7f`), `:*?"<>|`, trailing space or dot, and Windows reserved device names
  (`CON`, `PRN`, `AUX`, `NUL`, `COM1..9`, `LPT1..9`, superscript `1..3`).
- `permissive`: rejects only empty names, `.`, `..`, `/`, NUL, non-NFC strings,
  and names over `255` UTF-8 bytes.

When materialising onto a host that cannot represent a name directly (or when
siblings collide case-insensitively), strongroom applies deterministic
uppercase `%XX` UTF-8 byte escaping. Decoding rejects truncated escapes,
lowercase hex, `%00`, `%2F`, invalid UTF-8, and non-NFC results.
