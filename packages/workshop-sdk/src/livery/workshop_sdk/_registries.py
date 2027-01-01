"""Where an artifact kind is published, and the probe over several of those places."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import MISSING, dataclass, fields
from typing import Protocol

from livery.workshop_sdk._records import value_record


@value_record
@dataclass(frozen=True)
class RegistryTarget:
    """One resolved destination for one artifact kind.

    Attributes:
        kind: Artifact registry kind.
        url: Read address, remote, reference prefix, or local path.
        publish_url: Upload endpoint (where distinct from ``url``).
        local: True when the target is a local folder or share.
        token: Resolved credential for reads/uploads; empty for anonymous
            or OIDC trusted publishing.
        releases: True when artifacts ride forge releases.
        read_only: True for a foreign ``repository`` release store that
            this workspace reads from but never publishes to.
        repository: Foreign ``owner/repo`` name when ``read_only`` is True.
        token_env: Environment variable name configured via ``token-env``.
        oidc: True when OIDC trusted publishing is enabled for this target.
        audience: OIDC audience (for example ``pypi`` or ``crates-io``).
        verify_scheme: Required release-manifest signature scheme
            (``""`` for integrity-only, ``"ssh"``, or ``"sigstore"``).
        verify_signers: Path to the consumer's ``allowed_signers`` file
            when ``verify_scheme == "ssh"`` (never fetched from the release).
        verify_principal: Optional expected signer principal (identity)
            when ``verify_scheme == "ssh"``.
        verify_issuer: Expected OIDC issuer URL when
            ``verify_scheme == "sigstore"``.
        verify_workflow: Expected workflow identity
            (``<owner>/<repo>/<workflow-path>``) when
            ``verify_scheme == "sigstore"``.
    """

    kind: str
    url: str
    publish_url: str = ""
    local: bool = False
    token: str = ""
    releases: bool = False
    read_only: bool = False
    repository: str = ""
    token_env: str = ""
    oidc: bool = False
    audience: str = ""
    verify_scheme: str = ""
    verify_signers: str = ""
    verify_principal: str = ""
    verify_issuer: str = ""
    verify_workflow: str = ""

    @classmethod
    def from_table(cls, table: Mapping[str, object]) -> RegistryTarget:
        """Read a ``registry-target`` table back into a `RegistryTarget`.

        Raises:
            ValueError: when required keys are missing, types mismatch, or
                unknown keys are present (never naming any value).
        """
        names = tuple(field.name for field in fields(cls))
        unknown = [name for name in table if name not in names]
        if unknown:
            raise ValueError(
                f"not a registry target: the table holds {', '.join(unknown)};"
                f" a registry target holds {', '.join(names)}"
            )
        for field in fields(cls):
            if field.default is MISSING and field.name not in table:
                raise ValueError(
                    f"not a registry target: the table has no {field.name},"
                    " which every registry target holds"
                )
        return cls(
            kind=_text(table, "kind"),
            url=_text(table, "url"),
            publish_url=_text(table, "publish_url"),
            local=_flag(table, "local"),
            token=_text(table, "token"),
            releases=_flag(table, "releases"),
            read_only=_flag(table, "read_only"),
            repository=_text(table, "repository"),
            token_env=_text(table, "token_env"),
            oidc=_flag(table, "oidc"),
            audience=_text(table, "audience"),
            verify_scheme=_text(table, "verify_scheme"),
            verify_signers=_text(table, "verify_signers"),
            verify_principal=_text(table, "verify_principal"),
            verify_issuer=_text(table, "verify_issuer"),
            verify_workflow=_text(table, "verify_workflow"),
        )

    def to_table(self) -> dict[str, object]:
        """Serialize this target as the ``publish`` phase's ``registry-target``."""
        return {
            "kind": self.kind,
            "url": self.url,
            "publish_url": self.publish_url,
            "local": self.local,
            "token": self.token,
            "releases": self.releases,
            "read_only": self.read_only,
            "repository": self.repository,
            "token_env": self.token_env,
            "oidc": self.oidc,
            "audience": self.audience,
            "verify_scheme": self.verify_scheme,
            "verify_signers": self.verify_signers,
            "verify_principal": self.verify_principal,
            "verify_issuer": self.verify_issuer,
            "verify_workflow": self.verify_workflow,
        }


def _text(table: Mapping[str, object], name: str) -> str:
    value = table.get(name, "")
    if not isinstance(value, str):
        raise ValueError(_wrong_type(name, "str", value))
    return value


def _flag(table: Mapping[str, object], name: str) -> bool:
    value = table.get(name, False)
    if not isinstance(value, bool):
        raise ValueError(_wrong_type(name, "bool", value))
    return value


def _wrong_type(name: str, wanted: str, value: object) -> str:
    return (
        f"not a registry target: {name} takes a {wanted}, and the table's"
        f" {name} is of type {type(value).__name__}"
    )


class VersionProbe(Protocol):
    """Read which versions of a distribution one place serves."""

    def versions(self, name: str) -> tuple[str, ...]:
        """Every version of *name* the place serves."""
        ...


class CompositeRegistry:
    """Probe that requires every wrapped place to serve a version."""

    def __init__(self, registries: Sequence[VersionProbe]) -> None:
        self._registries = tuple(registries)

    def versions(self, name: str) -> tuple[str, ...]:
        """Intersection of versions served by every wrapped place."""
        if not self._registries:
            return ()
        common: set[str] | None = None
        for reg in self._registries:
            served = set(reg.versions(name))
            common = served if common is None else (common & served)
            if not common:
                return ()
        return tuple(sorted(common or ()))
