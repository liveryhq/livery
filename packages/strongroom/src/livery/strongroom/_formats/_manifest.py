"""Root manifest codec (`strongroom.cbor`) for strongroom v2."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from livery.strongroom import cbor
from livery.strongroom._canonical import FormatError

MANIFEST_NAME: Final = "strongroom.cbor"
LAYOUT_VERSION: Final = 1
STORE_ID_SIZE: Final = 16

AlgorithmName = Literal["sha256", "blake3"]
ALGORITHMS: Final[tuple[AlgorithmName, ...]] = ("sha256", "blake3")

ProfileName = Literal["portable", "permissive"]
PROFILES: Final[tuple[ProfileName, ...]] = ("portable", "permissive")


@dataclass(frozen=True)
class Manifest:
    """The store root manifest stored at `strongroom.cbor`."""

    algorithm: AlgorithmName
    layout: int
    store_id: bytes
    profile: ProfileName | None = None

    def __post_init__(self) -> None:
        if self.algorithm not in ALGORITHMS:
            allowed = ", ".join(ALGORITHMS)
            raise FormatError(
                f"manifest.algorithm {self.algorithm!r} is not one of {allowed}"
            )
        if type(self.layout) is not int or self.layout != LAYOUT_VERSION:
            raise FormatError(
                f"manifest.layout {self.layout!r} is unsupported"
                f" (expected {LAYOUT_VERSION})"
            )
        if type(self.store_id) is not bytes or len(self.store_id) != STORE_ID_SIZE:
            raise FormatError(
                f"manifest.store_id must be exactly {STORE_ID_SIZE} bytes"
            )
        if self.profile is not None and self.profile not in PROFILES:
            raise FormatError(
                f"manifest.profile {self.profile!r} is not one of {', '.join(PROFILES)}"
            )

    @property
    def effective_profile(self) -> ProfileName:
        """The active filesystem profile, defaulting to `portable`."""
        return "portable" if self.profile is None else self.profile

    def encode(self) -> bytes:
        """Encode the manifest as deterministic CBOR."""
        payload: dict[str, cbor.Value] = {
            "algorithm": self.algorithm,
            "layout": self.layout,
            "store_id": self.store_id,
        }
        if self.profile is not None:
            payload["profile"] = self.profile
        return cbor.encode(payload)

    @classmethod
    def decode(cls, data: bytes) -> Manifest:
        """Decode and validate a `strongroom.cbor` manifest."""
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(f"manifest CBOR is invalid: {error}") from None
        if type(raw) is not dict:
            raise FormatError("manifest must be a CBOR map")
        keys = set(raw)
        required = {"algorithm", "layout", "store_id"}
        allowed = required | {"profile"}
        if not required.issubset(keys) or not keys.issubset(allowed):
            raise FormatError("manifest has invalid keys")
        algorithm = raw["algorithm"]
        layout = raw["layout"]
        store_id = raw["store_id"]
        profile = raw.get("profile")
        if type(algorithm) is not str or algorithm not in ALGORITHMS:
            raise FormatError(f"manifest.algorithm {algorithm!r} is invalid")
        if type(layout) is not int:
            raise FormatError("manifest.layout must be an integer")
        if type(store_id) is not bytes:
            raise FormatError("manifest.store_id must be a byte string")
        if profile is not None and (
            type(profile) is not str or profile not in PROFILES
        ):
            raise FormatError(f"manifest.profile {profile!r} is invalid")
        return cls(
            algorithm=algorithm, layout=layout, store_id=store_id, profile=profile
        )
