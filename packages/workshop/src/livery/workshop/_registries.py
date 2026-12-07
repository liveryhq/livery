"""Where each artifact kind's destinations live: ``[[registries.<kind>]]`` ladder.

One resolution for every artifact kind the ecosystem publishes or probes,
driven by ``registries.toml`` and optional extension registrations so no
caller derives a registry address on its own.

The ladder, per kind:
1. Environment cascade variables (machine truth; replaces the declared list).
2. Committed ``[[registries.<kind>]]`` array-of-tables in ``workshop.toml``
   (supporting multiple ordered targets, local folders, ``store = "releases"``,
   read-only foreign ``repository = "owner/repo"`` release stores, per-entry
   ``token-env``, and ``oidc = true`` trusted publishing).
3. The forge's own hosted registry of that kind (or the repository's own
   release store for kinds configured with ``releases-fallback = true``).
4. The ecosystem default where one exists (honouring ``[<kind>] trusted-publishing``).
5. Refusal naming the kind and every rung tried.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import MISSING, dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from livery.footman import fail
from livery.workshop._contract import load_contract

if TYPE_CHECKING:
    from livery.forge import OidcAudience, RegistryKind


@dataclass(frozen=True)
class RegistryKindSpec:
    """Data-driven metadata for one artifact registry kind."""

    kind: str
    env_vars: tuple[str, ...]
    credential_var: str = ""
    ecosystem_read: str = ""
    ecosystem_publish: str = ""
    oidc_audience: str = ""
    oidc_reads_as: str = ""
    forge_simple_suffix: bool = False
    releases_fallback: bool = False


_REGISTRIES_FILE = Path(__file__).with_name("registries.toml")

_ALLOWED_ENTRY_KEYS: frozenset[str] = frozenset(
    {
        "url",
        "publish",
        "store",
        "repository",
        "token-env",
        "oidc",
        "audience",
        "prerelease",
    }
)


def _load_builtin_specs() -> dict[str, RegistryKindSpec]:
    raw = tomllib.loads(_REGISTRIES_FILE.read_text("utf-8"))
    specs: dict[str, RegistryKindSpec] = {}
    for kind, table in raw.items():
        if not isinstance(table, dict):
            continue
        specs[kind] = RegistryKindSpec(
            kind=kind,
            env_vars=tuple(str(v) for v in table.get("env-vars", ())),
            credential_var=str(table.get("credential-var", "")),
            ecosystem_read=str(table.get("ecosystem-read", "")),
            ecosystem_publish=str(table.get("ecosystem-publish", "")),
            oidc_audience=str(table.get("oidc-audience", "")),
            oidc_reads_as=str(table.get("oidc-reads-as", "")),
            forge_simple_suffix=bool(table.get("forge-simple-suffix", False)),
            releases_fallback=bool(table.get("releases-fallback", False)),
        )
    return specs


_SPECS: dict[str, RegistryKindSpec] = _load_builtin_specs()

#: Compatibility map of kind -> env cascade declaration variables.
_ENV_VARS: dict[str, tuple[str, ...]] = {
    kind: spec.env_vars for kind, spec in _SPECS.items()
}

#: Compatibility map of kind -> ecosystem default ``(read_url, publish_url)``.
_ECOSYSTEM: dict[str, tuple[str, str]] = {
    kind: (spec.ecosystem_read, spec.ecosystem_publish)
    for kind, spec in _SPECS.items()
    if spec.ecosystem_read
}


def register_registry_kind(spec: RegistryKindSpec) -> None:
    """Register or replace metadata for an artifact registry kind."""
    _SPECS[spec.kind] = spec
    _ENV_VARS[spec.kind] = spec.env_vars
    if spec.ecosystem_read:
        _ECOSYSTEM[spec.kind] = (spec.ecosystem_read, spec.ecosystem_publish)


def registry_kind_spec(kind: str) -> RegistryKindSpec | None:
    """Return the registered `RegistryKindSpec` for *kind*, or None."""
    return _SPECS.get(kind)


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


def target_table(target: RegistryTarget) -> dict[str, object]:
    """*target* as the ``publish`` phase's ``registry-target`` table."""
    return target.to_table()


def _is_local(value: str) -> bool:
    if value.startswith("file://"):
        return True
    return "://" not in value and (value.startswith(("/", "./", "~")) or ":\\" in value)


def _normalise(value: str) -> str:
    if value.startswith("file://"):
        return value.removeprefix("file://")
    return value


def _check_oidc_supported(
    contract: Mapping[str, Any], *, where: str, ci_host_kind: str = ""
) -> None:
    """Refuse OIDC trusted publishing when targeting a host without OIDC (Gitea)."""
    from livery.forge import ci_host, default_ci_host

    forge_kind = str((contract.get("forge") or {}).get("kind", "")).strip()
    if ci_host_kind:
        host = ci_host_kind
    else:
        ci_override = str((contract.get("ci") or {}).get("host", "")).strip()
        host = ci_override or (default_ci_host(forge_kind) if forge_kind else "")
    if host and not ci_host(host).supports("oidc"):
        fail(
            f"{where}: OIDC trusted publishing is not supported on {host}"
            " (capability: oidc); use a stored token instead"
        )


def _kind_trusted_publishing(contract: Mapping[str, Any], kind: str) -> bool:
    section = contract.get(kind)
    return isinstance(section, Mapping) and bool(section.get("trusted-publishing"))


def _resolve_release_entry(
    root: Path,
    kind: str,
    *,
    repository_name: str = "",
    token_env: str = "",
) -> RegistryTarget:
    """Resolve one ``store = 'releases'`` target (this or a foreign repo)."""
    from livery.workshop._forge_lane import forge_repository, this_repository
    from livery.workshop._tokens import forge_token

    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    forge_kind = str(forge_table.get("kind", ""))
    forge_owner = str(forge_table.get("owner", ""))
    forge_url = str(forge_table.get("url", ""))
    explicit_token = os.environ.get(token_env, "") if token_env else ""

    if repository_name:
        own_repo = ""
        try:
            own_repo = f"{forge_owner}/{forge_repository(root)}" if forge_owner else ""
        except BaseException:
            own_repo = ""
        is_foreign = not own_repo or repository_name.casefold() != own_repo.casefold()
        if is_foreign:
            base = forge_url.rstrip("/") or (
                f"https://{forge_kind}.com"
                if forge_kind in ("github", "gitlab")
                else "releases://"
            )
            url = (
                f"{base}/{repository_name}"
                if not base.endswith("://")
                else f"{base}{repository_name}"
            )
            return RegistryTarget(
                kind=kind,
                url=url,
                token=explicit_token,
                releases=True,
                read_only=True,
                repository=repository_name,
                token_env=token_env,
            )

    try:
        repository = this_repository(root)
    except BaseException as error:
        fail(
            f"no {kind} registry resolves: nothing declared (env or"
            f" [[registries.{kind}]]), and this forge's releases did not"
            f" answer either ({error}). Declare [[registries.{kind}]] in"
            " workshop.toml, a local folder included."
        )
    lane_token, _ = forge_token(forge_kind, forge_url)
    return RegistryTarget(
        kind=kind,
        url=repository.web_url(),
        releases=True,
        token=explicit_token or lane_token,
        token_env=token_env,
    )


def _resolve_declared_entries(
    root: Path,
    contract: Mapping[str, Any],
    spec: RegistryKindSpec,
    raw_entries: list[Any],
    *,
    kind_token: str,
) -> tuple[RegistryTarget, ...]:
    """Validate and resolve a ``[[registries.<kind>]]`` array-of-tables declaration."""
    kind = spec.kind
    targets: list[RegistryTarget] = []
    lone = len(raw_entries) == 1
    forge_pair: tuple[str, str] | None = None
    forge_probed = False

    def _forge_once() -> tuple[str, str] | None:
        nonlocal forge_pair, forge_probed
        if not forge_probed:
            forge_pair = _forge_registry(root, kind)
            forge_probed = True
        return forge_pair

    for index, raw_entry in enumerate(raw_entries, start=1):
        where = f"[[registries.{kind}]] (entry {index})"
        if not isinstance(raw_entry, Mapping):
            fail(
                f"{where}: expected a table; use [[registries.{kind}]] with"
                ' url / publish or store = "releases"'
            )
        unknown_keys = sorted(set(raw_entry) - _ALLOWED_ENTRY_KEYS)
        if unknown_keys:
            allowed = ", ".join(sorted(_ALLOWED_ENTRY_KEYS))
            fail(
                f"{where}: unknown key(s) {', '.join(unknown_keys)};"
                f" allowed keys: {allowed}"
            )
        store = str(raw_entry.get("store", "")).strip()
        read_url = str(raw_entry.get("url", "")).strip()
        pub_url = str(raw_entry.get("publish", "")).strip()
        repo_name = str(raw_entry.get("repository", "")).strip()
        token_env = str(raw_entry.get("token-env", "")).strip()
        oidc = bool(raw_entry.get("oidc", False))
        audience = str(raw_entry.get("audience", "")).strip()

        if oidc:
            _check_oidc_supported(contract, where=where)
            if not audience:
                audience = spec.oidc_audience

        if store:
            if store != "releases":
                fail(
                    f'{where}: store {store!r} is not supported; use store = "releases"'
                )
            if read_url or pub_url:
                fail(
                    f'{where}: cannot combine store = "releases" with url or'
                    " publish; declare them as separate [[registries."
                    f"{kind}]] entries"
                )
            targets.append(
                _resolve_release_entry(
                    root, kind, repository_name=repo_name, token_env=token_env
                )
            )
            continue

        if repo_name:
            fail(
                f"{where}: repository = {repo_name!r} is only valid with"
                ' store = "releases"'
            )
        if not read_url and not pub_url:
            fail(f'{where}: entry must declare url, publish, or store = "releases"')

        effective_read = read_url or pub_url
        if token_env:
            entry_token = os.environ.get(token_env, "")
        elif lone and kind_token:
            entry_token = kind_token
        else:
            entry_token = ""

        if not entry_token and not oidc:
            resolved = _forge_once()
            if resolved is not None:
                forge_url, lane_token = resolved
                if forge_url and (
                    effective_read.startswith(forge_url)
                    or pub_url.startswith(forge_url)
                ):
                    entry_token = lane_token

        targets.append(
            RegistryTarget(
                kind=kind,
                url=_normalise(effective_read),
                publish_url=_normalise(pub_url),
                local=_is_local(effective_read),
                token=entry_token,
                token_env=token_env,
                oidc=oidc,
                audience=audience,
            )
        )
    return tuple(targets)


def resolve_registries(root: Path, kind: str) -> tuple[RegistryTarget, ...]:
    """Resolve all ordered destinations for *kind* through the unified ladder."""
    spec = _SPECS.get(kind)
    if spec is None:
        known = ", ".join(_SPECS)
        fail(f"{kind!r} is not an artifact registry kind: {known}")

    kind_token = os.environ.get(spec.credential_var, "") if spec.credential_var else ""
    declared_read = os.environ.get(spec.env_vars[0], "") if spec.env_vars else ""
    declared_publish = (
        os.environ.get(spec.env_vars[1], "") if len(spec.env_vars) > 1 else ""
    )
    if declared_read or declared_publish:
        read = declared_read or declared_publish
        token = kind_token
        if not token:
            resolved = _forge_registry(root, kind)
            if resolved is not None:
                forge_url, lane_token = resolved
                if forge_url and (
                    read.startswith(forge_url) or declared_publish.startswith(forge_url)
                ):
                    token = lane_token
        return (
            RegistryTarget(
                kind=kind,
                url=_normalise(read),
                publish_url=_normalise(declared_publish),
                local=_is_local(read),
                token=token,
            ),
        )

    contract = load_contract(root / "workshop.toml")
    table = contract.get("registries") or {}
    entry = table.get(kind) if isinstance(table, Mapping) else None
    if entry is not None:
        if isinstance(entry, (str, Mapping)):
            fail(
                f"[registries] {kind} must be an array of tables"
                f" ([[registries.{kind}]]), not a bare string or single table"
            )
        if isinstance(entry, list) and entry:
            return _resolve_declared_entries(
                root, contract, spec, entry, kind_token=kind_token
            )

    resolved = _forge_registry(root, kind)
    if resolved is None and spec.releases_fallback:
        return (_resolve_release_entry(root, kind),)
    if resolved is not None:
        forge_url, lane_token = resolved
        if spec.forge_simple_suffix:
            return (
                RegistryTarget(
                    kind=kind,
                    url=f"{forge_url}/simple",
                    publish_url=forge_url,
                    token=kind_token or lane_token,
                ),
            )
        return (
            RegistryTarget(kind=kind, url=forge_url, token=kind_token or lane_token),
        )

    if spec.ecosystem_read:
        oidc = _kind_trusted_publishing(contract, kind)
        audience = ""
        if oidc:
            _check_oidc_supported(contract, where=f"[{kind}] trusted-publishing")
            audience = spec.oidc_audience
        return (
            RegistryTarget(
                kind=kind,
                url=spec.ecosystem_read,
                publish_url=spec.ecosystem_publish,
                token=kind_token,
                oidc=oidc,
                audience=audience,
            ),
        )

    fail(
        f"no {kind} registry resolves: nothing declared (env or"
        f" [[registries.{kind}]]), this forge hosts none, and the kind has"
        " no ecosystem default. Declare one, a local folder included."
    )


def resolve_registry(root: Path, kind: str) -> RegistryTarget:
    """First resolved destination for *kind* through the unified ladder."""
    return resolve_registries(root, kind)[0]


def registry(root: Path, kind: str) -> RegistryTarget:
    """The primary registry the workspace at *root* uses for *kind* artifacts.

    Calls `resolve_registries` and returns the primary (first) target.
    """
    return resolve_registries(root, kind)[0]


def trusted_publishing_audiences(
    root: Path, *, ci_host_kind: str = ""
) -> tuple[OidcAudience, ...]:
    """OIDC audiences active for *root* from trusted-publishing or registry oidc.

    Refuses explicitly if OIDC trusted publishing is requested on a CI host
    that lacks OIDC support (such as Gitea Actions).
    """
    from livery.forge import OidcAudience

    contract = load_contract(root / "workshop.toml")
    registries = contract.get("registries") or {}
    audiences: list[OidcAudience] = []
    seen: set[tuple[str, str]] = set()

    def _add(aud: str, reads_as: str, ext: str, *, where: str) -> None:
        _check_oidc_supported(contract, where=where, ci_host_kind=ci_host_kind)
        if not aud or not reads_as:
            return
        pair = (aud, reads_as)
        if pair not in seen:
            seen.add(pair)
            audiences.append(
                OidcAudience(audience=aud, reads_as=reads_as, extension=ext)
            )

    for kind, spec in _SPECS.items():
        if _kind_trusted_publishing(contract, kind):
            _add(
                spec.oidc_audience,
                spec.oidc_reads_as,
                kind,
                where=f"[{kind}] trusted-publishing",
            )
        entries = registries.get(kind) if isinstance(registries, Mapping) else None
        if isinstance(entries, list):
            for idx, entry in enumerate(entries, start=1):
                if isinstance(entry, Mapping) and bool(entry.get("oidc", False)):
                    aud = str(entry.get("audience", "")).strip() or spec.oidc_audience
                    reads_as = spec.oidc_reads_as or f"{kind.upper()}_ID_TOKEN"
                    _add(
                        aud,
                        reads_as,
                        kind,
                        where=f"[[registries.{kind}]] (entry {idx}) oidc",
                    )
    return tuple(audiences)


def _forge_registry(root: Path, kind: str) -> tuple[str, str] | None:
    """The forge's registry of *kind* and the lane token, or None."""
    from livery.forge import Unsupported
    from livery.workshop._forge_lane import this_forge
    from livery.workshop._tokens import forge_token

    contract = load_contract(root / "workshop.toml")
    forge_table = contract.get("forge") or {}
    owner = str(forge_table.get("owner", ""))
    if not owner:
        return None
    try:
        forge = this_forge(root)
    except BaseException as error:
        print(f"  the forge rung did not answer: {error}")
        return None
    registry_kind = cast("RegistryKind", kind)
    try:
        url = forge.registry_url(registry_kind, owner)
    except Unsupported:
        return None
    forge_kind = str(forge_table.get("kind", ""))
    lane_token, _ = forge_token(forge_kind, str(forge_table.get("url", "")))
    if not lane_token:
        lane_token = forge.token
    return url, lane_token
