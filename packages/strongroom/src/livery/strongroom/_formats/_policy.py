"""Orthogonal namespace configuration and storage policy CBOR codecs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from livery.strongroom import cbor
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._manifest import PROFILES, ProfileName

MutationMode = Literal["write-once", "monotone", "volatile"]
"""Mutation rule governing updates to refs inside a namespace."""
MergeMode = Literal["lww", "conflict", "map-union"]
"""Merge strategy applied when concurrent ref writes race on a namespace."""
HistoryMode = Literal["full", "window", "none"]
"""Version-history retention policy for a namespace."""
DurabilityMode = Literal["full", "os", "none"]
"""Flush and fsync durability policy applied on store writes."""

MUTATION_MODES: Final[tuple[MutationMode, ...]] = (
    "write-once",
    "monotone",
    "volatile",
)
MERGE_MODES: Final[tuple[MergeMode, ...]] = ("lww", "conflict", "map-union")
HISTORY_MODES: Final[tuple[HistoryMode, ...]] = ("full", "window", "none")
DURABILITY_MODES: Final[tuple[DurabilityMode, ...]] = ("full", "os", "none")

DEFAULT_PACK_THRESHOLD: Final = 65536
DEFAULT_PACK_TARGET: Final = 64 * 1024 * 1024
DEFAULT_CHUNK_THRESHOLD: Final = 4 * 1024 * 1024


@dataclass(frozen=True)
class NamespaceConfig:
    """Orthogonal mutation, merge, history, durability, and annotation policy."""

    mutation: MutationMode = "monotone"
    merge: MergeMode = "conflict"
    history: HistoryMode = "full"
    history_window: int | None = None
    durability: DurabilityMode = "full"
    profile: ProfileName = "portable"
    required_annotations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mutation not in MUTATION_MODES:
            raise FormatError(
                f"namespace.mutation {self.mutation!r} is invalid", code="unknown_kind"
            )
        if self.merge not in MERGE_MODES:
            raise FormatError(
                f"namespace.merge {self.merge!r} is invalid", code="unknown_kind"
            )
        if self.history not in HISTORY_MODES:
            raise FormatError(
                f"namespace.history {self.history!r} is invalid", code="unknown_kind"
            )
        if self.history == "window":
            if type(self.history_window) is not int or self.history_window < 1:
                raise FormatError(
                    "namespace.history_window must be positive when history='window'",
                    code="out_of_range",
                )
        elif self.history_window is not None:
            raise FormatError(
                "namespace.history_window is only valid when history='window'",
                code="invalid_key",
            )
        if self.durability not in DURABILITY_MODES:
            raise FormatError(
                f"namespace.durability {self.durability!r} is invalid",
                code="unknown_kind",
            )
        if self.profile not in PROFILES:
            raise FormatError(
                f"namespace.profile {self.profile!r} is invalid",
                code="unknown_profile",
            )
        if any(type(k) is not str or not k for k in self.required_annotations):
            raise FormatError(
                "namespace.required_annotations entries must be non-empty strings",
                code="invalid_policy",
            )
        if len(set(self.required_annotations)) != len(self.required_annotations):
            raise FormatError(
                "namespace.required_annotations contains duplicates",
                code="duplicate_entry",
            )

    def to_cbor_value(self) -> dict[str, cbor.Value]:
        """Convert to a deterministic CBOR-ready map."""
        out: dict[str, cbor.Value] = {
            "mutation": self.mutation,
            "merge": self.merge,
            "history": self.history,
            "durability": self.durability,
            "profile": self.profile,
        }
        if self.history_window is not None:
            out["history_window"] = self.history_window
        if self.required_annotations:
            out["required_annotations"] = sorted(self.required_annotations)
        return out

    def encode(self) -> bytes:
        """Encode the namespace configuration as deterministic CBOR."""
        return cbor.encode(self.to_cbor_value())

    @classmethod
    def from_cbor_value(cls, raw: cbor.Value) -> NamespaceConfig:
        """Decode and validate a namespace configuration from a CBOR value."""
        if type(raw) is not dict:
            raise FormatError(
                "namespace config must be a CBOR map", code="invalid_format"
            )
        required = {"mutation", "merge", "history", "durability", "profile"}
        allowed = required | {"history_window", "required_annotations"}
        keys = set(raw)
        if not required.issubset(keys) or not keys.issubset(allowed):
            raise FormatError("namespace config has invalid keys", code="invalid_key")
        mutation = raw["mutation"]
        merge = raw["merge"]
        history = raw["history"]
        durability = raw["durability"]
        profile = raw["profile"]
        window = raw.get("history_window")
        req_raw = raw.get("required_annotations")
        if type(mutation) is not str or mutation not in MUTATION_MODES:
            raise FormatError(
                f"namespace.mutation {mutation!r} is invalid", code="invalid_policy"
            )
        if type(merge) is not str or merge not in MERGE_MODES:
            raise FormatError(
                f"namespace.merge {merge!r} is invalid", code="invalid_policy"
            )
        if type(history) is not str or history not in HISTORY_MODES:
            raise FormatError(
                f"namespace.history {history!r} is invalid", code="invalid_policy"
            )
        if window is not None and type(window) is not int:
            raise FormatError(
                "namespace.history_window must be an integer", code="invalid_policy"
            )
        if type(durability) is not str or durability not in DURABILITY_MODES:
            raise FormatError(
                f"namespace.durability {durability!r} is invalid", code="invalid_policy"
            )
        if type(profile) is not str or profile not in PROFILES:
            raise FormatError(
                f"namespace.profile {profile!r} is invalid", code="unknown_profile"
            )
        req_keys: tuple[str, ...] = ()
        if req_raw is not None:
            if type(req_raw) is not list:
                raise FormatError(
                    "namespace.required_annotations must be a list",
                    code="invalid_policy",
                )
            items: list[str] = []
            for item in req_raw:
                if type(item) is not str:
                    raise FormatError(
                        "namespace.required_annotations items must be strings",
                        code="invalid_policy",
                    )
                items.append(item)
            if items != sorted(items):
                raise FormatError(
                    "namespace.required_annotations must be sorted",
                    code="unsorted_entries",
                )
            req_keys = tuple(items)
        return cls(
            mutation=mutation,
            merge=merge,
            history=history,
            history_window=window,
            durability=durability,
            profile=profile,
            required_annotations=req_keys,
        )

    @classmethod
    def decode(cls, data: bytes) -> NamespaceConfig:
        """Decode and validate a CBOR-encoded namespace configuration."""
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(
                f"namespace config CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        return cls.from_cbor_value(raw)


@dataclass(frozen=True)
class StoragePolicy:
    """Store-level packing, compression, and namespace defaults."""

    pack_threshold: int = DEFAULT_PACK_THRESHOLD
    pack_target: int = DEFAULT_PACK_TARGET
    min_savings_pct: int = 5
    zstd_level: int = 3
    default_namespace: NamespaceConfig = NamespaceConfig()
    chunk_threshold: int | None = None

    def __post_init__(self) -> None:
        if type(self.pack_threshold) is not int or self.pack_threshold < 0:
            raise FormatError(
                "policy.pack_threshold must be a non-negative integer",
                code="out_of_range",
            )
        if type(self.pack_target) is not int or self.pack_target < 4096:
            raise FormatError(
                "policy.pack_target must be an integer >= 4096", code="out_of_range"
            )
        if type(self.min_savings_pct) is not int or not (
            0 <= self.min_savings_pct <= 100
        ):
            raise FormatError(
                "policy.min_savings_pct must be between 0 and 100", code="out_of_range"
            )
        if type(self.zstd_level) is not int or not (1 <= self.zstd_level <= 22):
            raise FormatError(
                "policy.zstd_level must be between 1 and 22", code="out_of_range"
            )
        if self.chunk_threshold is not None and (
            type(self.chunk_threshold) is not int or self.chunk_threshold < 1
        ):
            raise FormatError(
                "policy.chunk_threshold must be a positive integer",
                code="invalid_policy",
            )

    def encode(self) -> bytes:
        """Encode the storage policy as deterministic CBOR."""
        payload: dict[str, cbor.Value] = {
            "pack_threshold": self.pack_threshold,
            "pack_target": self.pack_target,
            "min_savings_pct": self.min_savings_pct,
            "zstd_level": self.zstd_level,
            "default_namespace": self.default_namespace.to_cbor_value(),
        }
        if self.chunk_threshold is not None:
            payload["chunk_threshold"] = self.chunk_threshold
        return cbor.encode(payload)

    @classmethod
    def decode(cls, data: bytes) -> StoragePolicy:
        """Decode and validate a CBOR-encoded storage policy."""
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(
                f"storage policy CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        if type(raw) is not dict:
            raise FormatError(
                "storage policy must be a CBOR map", code="invalid_format"
            )
        required = {
            "pack_threshold",
            "pack_target",
            "min_savings_pct",
            "zstd_level",
            "default_namespace",
        }
        allowed = required | {"chunk_threshold"}
        keys = set(raw)
        if not required.issubset(keys) or not keys.issubset(allowed):
            raise FormatError("storage policy has invalid keys", code="invalid_key")
        pack_threshold = raw["pack_threshold"]
        pack_target = raw["pack_target"]
        min_savings_pct = raw["min_savings_pct"]
        zstd_level = raw["zstd_level"]
        chunk_threshold = raw.get("chunk_threshold")
        if (
            type(pack_threshold) is not int
            or type(pack_target) is not int
            or type(min_savings_pct) is not int
            or type(zstd_level) is not int
        ):
            raise FormatError(
                "storage policy integer fields must be integers", code="invalid_format"
            )
        if chunk_threshold is not None and type(chunk_threshold) is not int:
            raise FormatError(
                "policy.chunk_threshold must be a positive integer",
                code="invalid_policy",
            )
        default_ns = NamespaceConfig.from_cbor_value(raw["default_namespace"])
        return cls(
            pack_threshold=pack_threshold,
            pack_target=pack_target,
            min_savings_pct=min_savings_pct,
            zstd_level=zstd_level,
            default_namespace=default_ns,
            chunk_threshold=chunk_threshold,
        )
