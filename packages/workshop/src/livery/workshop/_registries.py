"""Where each artifact kind's destinations live: ``[[registries.<kind>]]`` ladder.

One resolution for every artifact kind the ecosystem publishes or probes,
driven by extension ``[registries.<kind>]`` declarations and optional
runtime registrations so no caller derives a registry address on its own.

The ladder, per kind:
1. Environment cascade variables (machine truth; replaces the declared list).
2. When ``[registries] source = "forge"``, resolve strictly against the
   active forge's hosted registry (or forge releases when
   ``releases-fallback = true``) and fail closed rather than falling
   through to public ecosystem defaults.
3. Committed ``[[registries.<kind>]]`` array-of-tables in ``workshop.toml``
   (supporting multiple ordered targets, local folders, ``store = "releases"``,
   read-only foreign ``repository = "owner/repo"`` release stores, per-entry
   ``token-env``, and ``oidc = true`` trusted publishing).
4. The forge's own hosted registry of that kind (or the repository's own
   release store for kinds configured with ``releases-fallback = true``).
5. The ecosystem default where one exists (honouring ``[<kind>] trusted-publishing``).
6. Refusal naming the kind and every rung tried.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import MISSING, dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery.footman import fail
from livery.workshop._contract import load_contract

if TYPE_CHECKING:
    from livery.ci import OidcAudience


@dataclass(frozen=True)
class RegistryKindSpec:
    """Data-driven metadata for one artifact registry kind."""

    kind: str
    env_vars: tuple[str, ...] = ()
    protocol: str = ""
    doc: str = ""
    credential_var: str = ""
    ecosystem_read: str = ""
    ecosystem_publish: str = ""
    oidc_audience: str = ""
    oidc_reads_as: str = ""
    forge_simple_suffix: bool = False
    releases_fallback: bool = False
    prerelease: bool = False

    @property
    def forge_protocol(self) -> str:
        """Forge package protocol identifier (defaults to ``kind``)."""
        return self.protocol or self.kind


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
        "verify-scheme",
        "verify-signers",
        "verify-principal",
        "verify-issuer",
        "verify-workflow",
    }
)

#: Policy keys reserved on ``[registries]`` that are not artifact kind arrays.
RESERVED_REGISTRY_KEYS: frozenset[str] = frozenset({"source", "oidc"})

#: Runtime-registered registry kind specs (from mounts and tests).
_RUNTIME_SPECS: dict[str, RegistryKindSpec] = {}


def _clear_declaration_cache() -> None:
    from livery.workshop._contract_keys import declarations

    declarations.cache_clear()


def snapshot(*, initial: bool = False) -> dict[str, RegistryKindSpec]:
    """Snapshot runtime registry kind registrations for test isolation."""
    return {} if initial else dict(_RUNTIME_SPECS)


def restore(state: dict[str, RegistryKindSpec]) -> None:
    """Restore runtime registry kind registrations to *state*."""
    changed = state != _RUNTIME_SPECS
    _RUNTIME_SPECS.clear()
    _RUNTIME_SPECS.update(state)
    if changed:
        _clear_declaration_cache()


def _base_specs() -> dict[str, RegistryKindSpec]:
    """Read ``[registries.<kind>]`` specs from the base ``contract.toml``."""
    from livery.workshop._contract_keys import BASE_FILE, base_contract
    from livery.workshop._declaration import registry_specs_of

    return {spec.kind: spec for spec in registry_specs_of(base_contract(), BASE_FILE)}


def _extension_specs(
    within: frozenset[str] | None = None,
) -> dict[str, RegistryKindSpec]:
    """Read ``[registries.<kind>]`` specs from installed extensions (pure TOML)."""
    from livery.footman import installed_entry_points
    from livery.workshop._declaration import registry_specs

    found = _base_specs()
    owners: dict[str, str] = dict.fromkeys(found, "workshop")
    for entry in installed_entry_points("workshop.extensions"):
        if within is not None and entry.name not in within:
            continue
        for spec in registry_specs(entry.value):
            existing = found.get(spec.kind)
            if existing is not None and existing != spec:
                fail(
                    f"registry kind {spec.kind!r} is declared inconsistently by"
                    f" both {owners[spec.kind]} and {entry.name}"
                )
            found[spec.kind] = spec
            owners[spec.kind] = entry.name
    return found


def runtime_registry_specs() -> tuple[RegistryKindSpec, ...]:
    """Return runtime-registered `RegistryKindSpec` objects."""
    return tuple(_RUNTIME_SPECS.values())


def all_registry_specs(
    within: frozenset[str] | None = None,
) -> dict[str, RegistryKindSpec]:
    """All known registry kind specs (base + installed extensions + runtime)."""
    merged = _extension_specs(within)
    merged.update(_RUNTIME_SPECS)
    return merged


def _workspace_registry_scope(root: Path) -> frozenset[str]:
    """Active extension names in *root* for scoping registry-spec reads."""
    from livery.workshop._extensions import extension_names

    return frozenset(extension_names(root))


def register_registry_kind(spec: RegistryKindSpec) -> None:
    """Register or replace metadata for an artifact registry kind."""
    _RUNTIME_SPECS[spec.kind] = spec
    _clear_declaration_cache()


def registry_kind_spec(kind: str) -> RegistryKindSpec | None:
    """Return the registered `RegistryKindSpec` for *kind*, or None."""
    return all_registry_specs().get(kind)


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
    from livery.ci import backend, default_backend

    forge_kind = str((contract.get("forge") or {}).get("kind", "")).strip()
    if ci_host_kind:
        host = ci_host_kind
    else:
        ci_override = str((contract.get("ci") or {}).get("host", "")).strip()
        host = ci_override or (default_backend(forge_kind).kind if forge_kind else "")
    if host and not backend(host).supports("oidc"):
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
    verify_scheme: str = "",
    verify_signers: str = "",
    verify_principal: str = "",
    verify_issuer: str = "",
    verify_workflow: str = "",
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
                verify_scheme=verify_scheme,
                verify_signers=verify_signers,
                verify_principal=verify_principal,
                verify_issuer=verify_issuer,
                verify_workflow=verify_workflow,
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
        verify_scheme=verify_scheme,
        verify_signers=verify_signers,
        verify_principal=verify_principal,
        verify_issuer=verify_issuer,
        verify_workflow=verify_workflow,
    )


def _resolve_declared_entries(
    root: Path,
    contract: Mapping[str, Any],
    spec: RegistryKindSpec,
    raw_entries: list[Any],
    *,
    kind_token: str,
    oidc_disabled: bool = False,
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
            forge_pair = _forge_registry(root, spec)
            forge_probed = True
        return forge_pair

    for index, raw_entry in enumerate(raw_entries, start=1):
        where = f"[[registries.{kind}]] (entry {index})"
        if not isinstance(raw_entry, Mapping):
            fail(
                f"{where}: expected a table; use [[registries.{kind}]] with"
                ' url, publish, store = "forge", or store = "releases"'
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
        oidc = False if oidc_disabled else bool(raw_entry.get("oidc", False))
        audience = "" if not oidc else str(raw_entry.get("audience", "")).strip()
        verify_scheme = str(raw_entry.get("verify-scheme", "")).strip()
        verify_signers = str(raw_entry.get("verify-signers", "")).strip()
        verify_principal = str(raw_entry.get("verify-principal", "")).strip()
        verify_issuer = str(raw_entry.get("verify-issuer", "")).strip()
        verify_workflow = str(raw_entry.get("verify-workflow", "")).strip()

        if oidc:
            _check_oidc_supported(contract, where=where)
            if not audience:
                audience = spec.oidc_audience

        has_verify = bool(
            verify_scheme
            or verify_signers
            or verify_principal
            or verify_issuer
            or verify_workflow
        )
        if store:
            if store not in ("releases", "forge"):
                fail(
                    f"{where}: store {store!r} is not supported; use"
                    ' store = "releases" or store = "forge"'
                )
            if read_url or pub_url:
                fail(
                    f"{where}: cannot combine store = {store!r} with url or"
                    " publish; declare them as separate [[registries."
                    f"{kind}]] entries"
                )
            if store == "forge":
                if has_verify:
                    fail(
                        f'{where}: verify-* keys are only valid with store = "releases"'
                    )
                if repo_name:
                    fail(
                        f"{where}: repository = {repo_name!r} is only valid with"
                        ' store = "releases"'
                    )
                resolved = _forge_once()
                if resolved is None:
                    forge_table = contract.get("forge") or {}
                    forge_kind = (
                        str(forge_table.get("kind", "")).strip() or "this forge"
                    )
                    owner = str(forge_table.get("owner", "")).strip()
                    if not owner:
                        fail(
                            f'{where}: store = "forge" requires [forge] owner'
                            " in workshop.toml"
                        )
                    fail(
                        f'{where}: store = "forge" failed: {forge_kind} hosts no'
                        f" {kind} ({spec.forge_protocol}) registry"
                    )
                forge_url, lane_token = resolved
                if token_env:
                    entry_token = os.environ.get(token_env, "")
                elif lone and kind_token:
                    entry_token = kind_token
                else:
                    entry_token = ""
                if not entry_token and not oidc and not token_env:
                    entry_token = lane_token
                targets.append(
                    _forge_target(
                        spec,
                        forge_url,
                        entry_token,
                        kind_token="",
                        token_env=token_env,
                        oidc=oidc,
                        audience=audience,
                    )
                )
                continue
            if verify_scheme and verify_scheme not in ("ssh", "sigstore"):
                fail(
                    f"{where}: verify-scheme {verify_scheme!r} is not supported;"
                    " use 'ssh' or 'sigstore'"
                )
            if (verify_signers or verify_principal) and verify_scheme != "ssh":
                fail(
                    f"{where}: verify-signers and verify-principal require"
                    " verify-scheme = 'ssh'"
                )
            if (verify_issuer or verify_workflow) and verify_scheme != "sigstore":
                fail(
                    f"{where}: verify-issuer and verify-workflow require"
                    " verify-scheme = 'sigstore'"
                )
            if verify_scheme == "sigstore" and (
                not verify_issuer or not verify_workflow
            ):
                missing = [
                    k
                    for k, v in (
                        ("verify-issuer", verify_issuer),
                        ("verify-workflow", verify_workflow),
                    )
                    if not v
                ]
                fail(
                    f"{where}: verify-scheme = 'sigstore' requires"
                    f" {' and '.join(missing)}"
                )
            targets.append(
                _resolve_release_entry(
                    root,
                    kind,
                    repository_name=repo_name,
                    token_env=token_env,
                    verify_scheme=verify_scheme,
                    verify_signers=verify_signers,
                    verify_principal=verify_principal,
                    verify_issuer=verify_issuer,
                    verify_workflow=verify_workflow,
                )
            )
            continue

        if has_verify:
            fail(f'{where}: verify-* keys are only valid with store = "releases"')

        if repo_name:
            fail(
                f"{where}: repository = {repo_name!r} is only valid with"
                ' store = "releases"'
            )
        if not read_url and not pub_url:
            fail(
                f"{where}: entry must declare url, publish,"
                ' store = "forge", or store = "releases"'
            )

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


def _forge_target(
    spec: RegistryKindSpec,
    forge_url: str,
    lane_token: str,
    *,
    kind_token: str,
    token_env: str = "",
    oidc: bool = False,
    audience: str = "",
) -> RegistryTarget:
    token = kind_token or lane_token
    if spec.forge_simple_suffix:
        return RegistryTarget(
            kind=spec.kind,
            url=f"{forge_url}/simple",
            publish_url=forge_url,
            token=token,
            token_env=token_env,
            oidc=oidc,
            audience=audience,
        )
    return RegistryTarget(
        kind=spec.kind,
        url=forge_url,
        publish_url=forge_url,
        token=token,
        token_env=token_env,
        oidc=oidc,
        audience=audience,
    )


def resolve_registries(root: Path, kind: str) -> tuple[RegistryTarget, ...]:
    """Resolve all ordered destinations for *kind* through the unified ladder."""
    specs = all_registry_specs(_workspace_registry_scope(root))
    spec = specs.get(kind)
    if spec is None:
        specs = all_registry_specs()
        spec = specs.get(kind)
    if spec is None:
        known = ", ".join(sorted(specs))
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
            resolved = _forge_registry(root, spec)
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
    policy_source = (
        str(table.get("source", "") or "").strip() if isinstance(table, Mapping) else ""
    ) or "default"
    oidc_disabled = isinstance(table, Mapping) and table.get("oidc") is False

    if policy_source == "forge":
        resolved = _forge_registry(root, spec)
        if resolved is not None:
            forge_url, lane_token = resolved
            return (_forge_target(spec, forge_url, lane_token, kind_token=kind_token),)
        if spec.releases_fallback:
            return (_resolve_release_entry(root, kind),)
        forge_label = (
            str((contract.get("forge") or {}).get("kind", "")).strip() or "this forge"
        )
        fail(
            f"no {kind} registry resolves on {forge_label}"
            " ([registries] source = 'forge'):"
            f" {forge_label} hosts no {spec.forge_protocol} registry"
            " (public ecosystem defaults are disabled)"
        )

    entry = table.get(kind) if isinstance(table, Mapping) else None
    if entry is not None:
        if isinstance(entry, (str, Mapping)):
            fail(
                f"[registries] {kind} must be an array of tables"
                f" ([[registries.{kind}]]), not a bare string or single table"
            )
        if isinstance(entry, list) and entry:
            return _resolve_declared_entries(
                root,
                contract,
                spec,
                entry,
                kind_token=kind_token,
                oidc_disabled=oidc_disabled,
            )

    resolved = _forge_registry(root, spec)
    if resolved is None and spec.releases_fallback:
        return (_resolve_release_entry(root, kind),)
    if resolved is not None:
        forge_url, lane_token = resolved
        return (_forge_target(spec, forge_url, lane_token, kind_token=kind_token),)

    if spec.ecosystem_read:
        oidc = False if oidc_disabled else _kind_trusted_publishing(contract, kind)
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
    that lacks OIDC support (such as Gitea Actions), unless ``[registries]
    oidc = false`` disables OIDC workspace-wide.
    """
    from livery.workshop._triggers import WorkshopOidcAudience

    contract = load_contract(root / "workshop.toml")
    registries = contract.get("registries") or {}
    if isinstance(registries, Mapping) and registries.get("oidc") is False:
        return ()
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
                WorkshopOidcAudience(audience=aud, reads_as=reads_as, extension=ext)
            )

    specs = all_registry_specs(_workspace_registry_scope(root))
    needs_unscoped = (
        isinstance(registries, Mapping)
        and any(key != "oidc" and key not in specs for key in registries)
    ) or any(
        key not in specs
        and isinstance(table, Mapping)
        and bool(table.get("trusted-publishing", False))
        for key, table in contract.items()
    )
    if needs_unscoped:
        specs = all_registry_specs()

    for kind, spec in specs.items():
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


def _forge_registry(root: Path, spec: RegistryKindSpec) -> tuple[str, str] | None:
    """The forge's registry for *spec* and the lane token, or None."""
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
    try:
        url = forge.registry_url(spec.forge_protocol, owner)
    except Unsupported:
        return None
    forge_kind = str(forge_table.get("kind", ""))
    lane_token, _ = forge_token(forge_kind, str(forge_table.get("url", "")))
    if not lane_token:
        lane_token = forge.token
    return url, lane_token
