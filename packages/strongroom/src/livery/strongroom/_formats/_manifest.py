"""Root manifest codec (`strongroom.cbor`) for strongroom (`layout = 1`)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from livery.strongroom import cbor
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._check import decode_map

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
                f"manifest.algorithm {self.algorithm!r} is not one of {allowed}",
                code="unknown_algorithm",
            )
        if type(self.layout) is not int or self.layout != LAYOUT_VERSION:
            raise FormatError(
                f"manifest.layout {self.layout!r} is unsupported"
                f" (expected {LAYOUT_VERSION})",
                code="unsupported_layout",
            )
        if type(self.store_id) is not bytes or len(self.store_id) != STORE_ID_SIZE:
            raise FormatError(
                f"manifest.store_id must be exactly {STORE_ID_SIZE} bytes",
                code="invalid_digest",
            )
        if self.profile is not None and self.profile not in PROFILES:
            raise FormatError(
                f"manifest.profile {self.profile!r} is not one of"
                f" {', '.join(PROFILES)}",
                code="unknown_profile",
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
        required = {"algorithm", "layout", "store_id"}
        allowed = required | {"profile"}
        raw = decode_map(data, required, "manifest", allowed=allowed)
        algorithm = raw["algorithm"]
        layout = raw["layout"]
        store_id = raw["store_id"]
        profile = raw.get("profile")
        if type(algorithm) is not str or algorithm not in ALGORITHMS:
            raise FormatError(
                f"manifest.algorithm {algorithm!r} is invalid",
                code="unknown_algorithm",
            )
        if type(layout) is not int:
            raise FormatError(
                "manifest.layout must be an integer", code="unsupported_layout"
            )
        if type(store_id) is not bytes:
            raise FormatError(
                "manifest.store_id must be a byte string", code="invalid_digest"
            )
        if profile is not None and (
            type(profile) is not str or profile not in PROFILES
        ):
            raise FormatError(
                f"manifest.profile {profile!r} is invalid", code="unknown_profile"
            )
        return cls(
            algorithm=algorithm, layout=layout, store_id=store_id, profile=profile
        )
