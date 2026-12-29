"""Detached path-scoped Annotation codec (`SRA1`) and prefix resolver."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Final

from livery.strongroom import cbor
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._check import check_digest as _check_digest

MAGIC_ANNOTATION: Final = b"SRA1"


def validate_prefix(prefix: str) -> str:
    """Validate a canonical relative path prefix (`""` or `"a/b"`)."""
    if type(prefix) is not str:
        raise FormatError("annotation prefix must be a string", code="invalid_path")
    if prefix == "":
        return prefix
    if "\x00" in prefix:
        raise FormatError("annotation prefix contains NUL", code="forbidden_char")
    if unicodedata.normalize("NFC", prefix) != prefix:
        raise FormatError(
            f"annotation prefix {prefix!r} is not in Unicode NFC", code="not_nfc"
        )
    if prefix.startswith("/") or prefix.endswith("/"):
        raise FormatError(
            f"annotation prefix {prefix!r} starts or ends with '/'",
            code="invalid_path",
        )
    for part in prefix.split("/"):
        if not part or part in (".", ".."):
            raise FormatError(
                f"annotation prefix {prefix!r} has invalid segment {part!r}",
                code="invalid_path",
            )
    return prefix


@dataclass(frozen=True)
class AnnotationRule:
    """One prefix-scoped claim map inside an `SRA1` annotation."""

    prefix: str
    claims: dict[str, cbor.Value]

    def __post_init__(self) -> None:
        validate_prefix(self.prefix)
        if not self.claims:
            raise FormatError(
                "annotation rule claims must be non-empty", code="empty_collection"
            )
        for key in self.claims:
            if type(key) is not str or not key:
                raise FormatError(
                    "annotation claim keys must be non-empty strings",
                    code="invalid_key",
                )


@dataclass(frozen=True)
class Annotation:
    """Detached path-scoped provenance/licence claims bound to a tree digest."""

    target: bytes
    rules: tuple[AnnotationRule, ...]

    def __post_init__(self) -> None:
        _check_digest(self.target, "annotation.target")
        prev: bytes | None = None
        for rule in self.rules:
            key = rule.prefix.encode("utf-8")
            if prev is not None and key <= prev:
                raise FormatError(
                    "annotation rules must be strictly sorted by UTF-8 prefix",
                    code="unsorted_entries",
                )
            prev = key

    def encode(self) -> bytes:
        """Encode the annotation as deterministic `SRA1` CBOR bytes."""
        return cbor.encode(
            [
                MAGIC_ANNOTATION,
                self.target,
                [[rule.prefix, dict(rule.claims)] for rule in self.rules],
            ]
        )

    @classmethod
    def decode(cls, data: bytes) -> Annotation:
        """Decode and validate an `SRA1` annotation."""
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(
                f"annotation CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        if type(raw) is not list or len(raw) != 3:
            raise FormatError(
                "annotation must be a 3-element CBOR array", code="wrong_arity"
            )
        if raw[0] != MAGIC_ANNOTATION:
            raise FormatError("annotation magic tag must be b'SRA1'", code="bad_magic")
        target = _check_digest(raw[1], "annotation.target")
        rules_raw = raw[2]
        if type(rules_raw) is not list:
            raise FormatError(
                "annotation.rules must be an array", code="invalid_format"
            )
        rules: list[AnnotationRule] = []
        for item in rules_raw:
            if type(item) is not list or len(item) != 2:
                raise FormatError(
                    "annotation rule must be [prefix, claims]", code="wrong_arity"
                )
            prefix = item[0]
            claims_raw = item[1]
            if type(prefix) is not str or type(claims_raw) is not dict:
                raise FormatError(
                    "annotation rule must be [str, map]", code="invalid_format"
                )
            claims: dict[str, cbor.Value] = {}
            for key, val in claims_raw.items():
                claims[key] = val
            rules.append(AnnotationRule(prefix=prefix, claims=claims))
        return cls(target=target, rules=tuple(rules))


def resolve_annotation_claims(
    annotation: Annotation, rel_path: str
) -> dict[str, cbor.Value]:
    """Resolve longest-prefix per-key claims covering *rel_path*."""
    validate_prefix(rel_path)
    resolved: dict[str, cbor.Value] = {}
    for rule in annotation.rules:
        p = rule.prefix
        if p == "" or rel_path == p or rel_path.startswith(p + "/"):
            resolved.update(rule.claims)
    return resolved
