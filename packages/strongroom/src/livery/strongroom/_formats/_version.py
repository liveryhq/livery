"""Version codec (`SRV1`) for strongroom (`layout = 1`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from livery.strongroom import cbor
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._check import check_digest as _check_digest
from livery.strongroom._formats._escape import validate_name

MAGIC_VERSION: Final = b"SRV1"


@dataclass(frozen=True)
class Version:
    """A version object (`SRV1`) pointing at a root tree/prolly node."""

    tree: bytes
    parents: tuple[bytes, ...] = ()
    attachments: dict[str, bytes] = field(default_factory=dict)
    receipt: bytes | None = None
    headers: tuple[tuple[str, cbor.Value], ...] = ()

    def __post_init__(self) -> None:
        _check_digest(self.tree, "version.tree")
        seen_parents: set[bytes] = set()
        for parent in self.parents:
            _check_digest(parent, "version.parents[]")
            if parent in seen_parents:
                raise FormatError(
                    "version.parents contains duplicate digest", code="duplicate_entry"
                )
            seen_parents.add(parent)
        for name, digest in self.attachments.items():
            if type(name) is not str:
                raise FormatError(
                    "version.attachments keys must be strings", code="invalid_key"
                )
            validate_name(name, profile="permissive")
            _check_digest(digest, f"version.attachments[{name!r}]")
        if self.receipt is not None:
            _check_digest(self.receipt, "version.receipt")
        for key, _val in self.headers:
            if type(key) is not str or not key:
                raise FormatError(
                    "version.headers keys must be non-empty strings", code="invalid_key"
                )

    def encode(self) -> bytes:
        """Encode the version as deterministic `SRV1` CBOR bytes."""
        attachments_map: dict[str, cbor.Value] = dict(self.attachments.items())
        return cbor.encode(
            [
                MAGIC_VERSION,
                self.tree,
                list(self.parents),
                attachments_map,
                self.receipt,
                [[key, value] for key, value in self.headers],
            ]
        )

    @classmethod
    def decode(cls, data: bytes) -> Version:
        """Decode and validate an `SRV1` version object."""
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(
                f"version CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        if type(raw) is not list or len(raw) != 6:
            raise FormatError(
                "version must be a 6-element CBOR array", code="wrong_arity"
            )
        if raw[0] != MAGIC_VERSION:
            raise FormatError("version magic tag must be b'SRV1'", code="bad_magic")
        tree = _check_digest(raw[1], "version.tree")
        parents_raw = raw[2]
        if type(parents_raw) is not list:
            raise FormatError("version.parents must be an array", code="invalid_format")
        parents = tuple(
            _check_digest(item, "version.parents[]") for item in parents_raw
        )
        att_raw = raw[3]
        if type(att_raw) is not dict:
            raise FormatError(
                "version.attachments must be a CBOR map", code="invalid_format"
            )
        attachments: dict[str, bytes] = {}
        for key, val in att_raw.items():
            attachments[key] = _check_digest(val, f"version.attachments[{key!r}]")
        receipt_raw = raw[4]
        receipt = (
            None
            if receipt_raw is None
            else _check_digest(receipt_raw, "version.receipt")
        )
        headers_raw = raw[5]
        if type(headers_raw) is not list:
            raise FormatError("version.headers must be an array", code="invalid_format")
        headers: list[tuple[str, cbor.Value]] = []
        for item in headers_raw:
            if type(item) is not list or len(item) != 2 or type(item[0]) is not str:
                raise FormatError(
                    "version header entry must be [str, value]", code="wrong_arity"
                )
            headers.append((item[0], item[1]))
        return cls(
            tree=tree,
            parents=parents,
            attachments=attachments,
            receipt=receipt,
            headers=tuple(headers),
        )
