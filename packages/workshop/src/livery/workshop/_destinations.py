"""Ecosystem-neutral deployment destinations: ``[[destinations.<kind>]]`` seam.

Core owns only the neutral envelope (``name``, ``path``, ``provider``,
``environment``, ``enabled``, ``options``), the ``[deploy]`` policy table
(``mode``, ``local-root``, ``local-url``, ``providers``), provider resolution,
and one universal built-in local folder sink under ``mode = "local"``.

Extensions declare concrete destination kinds under
``[destinations.kinds.<kind>]`` and providers under
``[destinations.providers.<provider>]`` in their ``extension.toml`` files.
Under ``[deploy] mode = "local"`` (for example enforced by a forge's
``workshop-config``):
1. An explicit ``[deploy.providers]`` override (must be ``local = true``) wins.
2. Otherwise a listed extension's ``local = true`` provider for that kind runs.
3. Otherwise, when the target declares a built ``path`` and ``local-root`` is
   set, the built-in local folder sink copies ``path`` into
   ``<local-root>/<repo>/<name>/`` (ignoring production ``options`` and cloud
   credentials, honouring portable ``prefix`` / ``immutable`` / ``last`` /
   ``delete-stale`` fields when present).
4. Otherwise (no ``local = true`` provider and no ``path``/``local-root``), the
   target is skipped fail-closed with an explicit narrowing notice.
"""

from __future__ import annotations

import fnmatch
import importlib
import json
import shutil
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, cast

from livery.footman import fail
from livery.workshop._contract import load_contract

#: Mode values accepted by ``[deploy] mode``.
DeployMode = Literal["normal", "local", "off"]

#: Effective per-target deployment mode after policy resolution.
TargetMode = Literal["normal", "local", "skipped"]

#: Supported CI triggers for a ``[[destinations.<kind>]]`` target.
DestinationTrigger = Literal["merge", "scheduled"]
DESTINATION_TRIGGERS: tuple[DestinationTrigger, ...] = ("merge", "scheduled")

#: Known CI host names accepted by target-level ``hosts``.
KNOWN_DESTINATION_HOSTS: tuple[str, ...] = (
    "github-actions",
    "gitea-actions",
    "gitlab-ci",
)

#: Built-in universal local provider name for path-based targets.
LOCAL_FOLDER_PROVIDER = "local-folder"

#: Envelope keys owned by core on every ``[[destinations.<kind>]]`` entry.
ENVELOPE_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "path",
        "provider",
        "environment",
        "enabled",
        "options",
        "trigger",
        "build-task",
        "hosts",
        "inputs",
    }
)


@dataclass(frozen=True)
class DestinationFieldSpec:
    """One portable kind-level field or provider-specific option schema."""

    name: str
    types: tuple[str, ...]
    values: tuple[str, ...] = ()
    doc: str = ""


@dataclass(frozen=True)
class DestinationKindSpec:
    """Metadata for one extension-declared destination kind."""

    kind: str
    doc: str = ""
    fields: tuple[DestinationFieldSpec, ...] = ()
    extension: str = ""

    def schema_signature(
        self,
    ) -> tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]:
        """Canonical structural signature for conflict detection across extensions."""
        return tuple(
            sorted((item.name, item.types, item.values) for item in self.fields)
        )


@dataclass(frozen=True)
class DestinationProviderSpec:
    """Metadata for one extension-declared deployment provider."""

    name: str
    kind: str
    doc: str = ""
    local: bool = False
    hosts: tuple[str, ...] = ()
    main: str = ""
    isolated: str = ""
    isolated_package: str = ""
    isolated_args: tuple[str, ...] = ()
    environment: str = ""
    credentials: tuple[str, ...] = ()
    vars: tuple[str, ...] = ()
    options: tuple[DestinationFieldSpec, ...] = ()
    extension: str = ""
    host_native: str = ""
    concurrency_group: str = ""


@dataclass(frozen=True)
class DeployPolicy:
    """Resolved workspace/forge deployment policy from ``[deploy]`` and ``[ci]``."""

    mode: DeployMode = "normal"
    local_root: str = ""
    local_url: str = ""
    providers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedDestination:
    """One declared ``[[destinations.<kind>]]`` entry after policy resolution."""

    name: str
    kind: str
    path: str
    declared_provider: str
    effective_provider: str
    mode: TargetMode
    skip_reason: str = ""
    environment: str = ""
    fields: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    local_dest: Path | None = None
    preview_url: str = ""
    provider_spec: DestinationProviderSpec | None = None
    trigger: DestinationTrigger = "merge"
    build_task: str = ""
    hosts: tuple[str, ...] = ()
    inputs: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeployResult:
    """Outcome of deploying one resolved destination target."""

    target_name: str
    kind: str
    provider: str
    mode: TargetMode
    destination: str = ""
    preview_url: str = ""
    files_written: int = 0
    files_skipped: int = 0
    files_deleted: int = 0
    dry_run: bool = False
    skip_reason: str = ""


#: Runtime-registered destination kind and provider specs (from mounts and tests).
_RUNTIME_KINDS: dict[str, DestinationKindSpec] = {}
_RUNTIME_PROVIDERS: dict[str, DestinationProviderSpec] = {}


def snapshot(
    *, initial: bool = False
) -> tuple[dict[str, DestinationKindSpec], dict[str, DestinationProviderSpec]]:
    """Snapshot runtime destination registrations for test isolation."""
    if initial:
        return {}, {}
    return dict(_RUNTIME_KINDS), dict(_RUNTIME_PROVIDERS)


def runtime_destination_kinds() -> tuple[DestinationKindSpec, ...]:
    """Runtime-registered destination kind specs."""
    return tuple(_RUNTIME_KINDS.values())


def _invalidate_contract_cache() -> None:
    from livery.workshop._contract_keys import declarations

    declarations.cache_clear()


def restore(
    state: tuple[dict[str, DestinationKindSpec], dict[str, DestinationProviderSpec]],
) -> None:
    """Restore runtime destination registrations to *state*."""
    kinds, providers = state
    changed = kinds != _RUNTIME_KINDS
    _RUNTIME_KINDS.clear()
    _RUNTIME_KINDS.update(kinds)
    _RUNTIME_PROVIDERS.clear()
    _RUNTIME_PROVIDERS.update(providers)
    if changed:
        _invalidate_contract_cache()


def register_destination_kind(spec: DestinationKindSpec) -> None:
    """Register a destination kind, refusing conflicting field schemas."""
    existing = _RUNTIME_KINDS.get(spec.kind)
    if existing is not None and existing.schema_signature() != spec.schema_signature():
        fail(
            f"destination kind {spec.kind!r} has conflicting schemas in"
            f" {existing.extension or 'runtime'} and {spec.extension or 'runtime'}"
        )
    _RUNTIME_KINDS[spec.kind] = spec
    _invalidate_contract_cache()


def register_destination_provider(spec: DestinationProviderSpec) -> None:
    """Register a deployment provider, refusing duplicate conflicting names."""
    existing = _RUNTIME_PROVIDERS.get(spec.name)
    if (
        existing is not None
        and existing != spec
        and existing.extension != spec.extension
    ):
        fail(
            f"destination provider {spec.name!r} is declared by both"
            f" {existing.extension or 'runtime'} and {spec.extension or 'runtime'}"
        )
    _RUNTIME_PROVIDERS[spec.name] = spec


def _extension_destinations(
    within: frozenset[str] | None = None,
) -> tuple[dict[str, DestinationKindSpec], dict[str, DestinationProviderSpec]]:
    """Read ``[destinations]`` specs from installed extensions (pure TOML)."""
    from livery.footman import installed_entry_points
    from livery.workshop._declaration import destination_specs

    kinds: dict[str, DestinationKindSpec] = {}
    providers: dict[str, DestinationProviderSpec] = {}
    for entry in installed_entry_points("workshop.extensions"):
        if within is not None and entry.name not in within:
            continue
        ext_kinds, ext_providers = destination_specs(entry.value, extension=entry.name)
        for kind_spec in ext_kinds:
            existing = kinds.get(kind_spec.kind)
            if (
                existing is not None
                and existing.schema_signature() != kind_spec.schema_signature()
            ):
                fail(
                    f"destination kind {kind_spec.kind!r} has conflicting schemas"
                    f" in {existing.extension} and {entry.name}"
                )
            kinds[kind_spec.kind] = kind_spec
        for prov_spec in ext_providers:
            existing_prov = providers.get(prov_spec.name)
            if existing_prov is not None and existing_prov.extension != entry.name:
                fail(
                    f"destination provider {prov_spec.name!r} is declared by both"
                    f" {existing_prov.extension} and {entry.name}"
                )
            providers[prov_spec.name] = prov_spec
    return kinds, providers


def all_destination_kinds(
    *, within: frozenset[str] | None = None
) -> dict[str, DestinationKindSpec]:
    """All known destination kinds (installed extensions + runtime)."""
    kinds, _ = _extension_destinations(within=within)
    for name, spec in _RUNTIME_KINDS.items():
        existing = kinds.get(name)
        if (
            existing is not None
            and existing.schema_signature() != spec.schema_signature()
        ):
            fail(
                f"destination kind {name!r} has conflicting schemas in"
                f" {existing.extension or 'extension'} and"
                f" {spec.extension or 'runtime'}"
            )
        kinds[name] = spec
    return kinds


def all_destination_providers(
    *, within: frozenset[str] | None = None
) -> dict[str, DestinationProviderSpec]:
    """All known deployment providers (installed extensions + runtime)."""
    _, providers = _extension_destinations(within=within)
    providers.update(_RUNTIME_PROVIDERS)
    return providers


def _matches_type(value: object, expected: str) -> bool:
    if expected == "any":
        return True
    if expected == "bool":
        return isinstance(value, bool)
    if expected == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "str":
        return isinstance(value, str)
    if expected == "strs":
        return isinstance(value, list) and all(isinstance(x, str) for x in value)
    if expected == "list":
        return isinstance(value, list)
    if expected == "table":
        return isinstance(value, Mapping)
    return False


def _validate_options(
    options: Mapping[str, Any],
    spec: DestinationProviderSpec,
    *,
    where: str,
) -> None:
    if not options:
        return
    allowed = {item.name: item for item in spec.options}
    for key, value in options.items():
        field_spec = allowed.get(key)
        if field_spec is None:
            known = ", ".join(sorted(allowed)) or "(none)"
            fail(
                f"{where}.options: unknown option {key!r} for provider"
                f" {spec.name!r}; allowed: {known}"
            )
        if field_spec.types and not any(
            _matches_type(value, kind) for kind in field_spec.types
        ):
            expected = " or ".join(field_spec.types)
            fail(
                f"{where}.options.{key}: expected {expected},"
                f" got {type(value).__name__}"
            )
        if field_spec.values:
            if isinstance(value, str) and value not in field_spec.values:
                fail(
                    f"{where}.options.{key}: value {value!r} is not one of"
                    f" {', '.join(field_spec.values)}"
                )
            if isinstance(value, list) and any(
                item not in field_spec.values for item in value
            ):
                fail(
                    f"{where}.options.{key}: entries must be in"
                    f" {', '.join(field_spec.values)}"
                )


def _resolved_ci_host(contract: Mapping[str, Any], ci_host_kind: str) -> str:
    if ci_host_kind:
        return ci_host_kind
    ci_table = contract.get("ci")
    if isinstance(ci_table, Mapping):
        override = str(ci_table.get("host") or "").strip()
        if override:
            return override
    forge_table = contract.get("forge")
    if isinstance(forge_table, Mapping):
        forge_kind = str(forge_table.get("kind") or "").strip()
        if forge_kind:
            from livery.ci import default_backend

            return default_backend(forge_kind).kind
    return ""


def read_deploy_policy(contract: Mapping[str, Any]) -> DeployPolicy:
    """Extract effective `[deploy]` policy from a loaded contract."""
    deploy_table = contract.get("deploy")
    deploy_map: Mapping[str, Any] = (
        deploy_table if isinstance(deploy_table, Mapping) else {}
    )
    ci_table = contract.get("ci")
    ci_deploy = ci_table.get("deploy", True) if isinstance(ci_table, Mapping) else True

    raw_mode = str(deploy_map.get("mode") or "").strip()
    if raw_mode == "normal":
        mode: DeployMode = "normal"
    elif raw_mode == "local":
        mode = "local"
    elif raw_mode == "off":
        mode = "off"
    elif raw_mode:
        fail(f"[deploy] mode {raw_mode!r} must be one of normal, local, off")
    elif ci_deploy is False:
        mode = "off"
    else:
        mode = "normal"

    local_root = str(deploy_map.get("local-root") or "").strip()
    local_url = str(deploy_map.get("local-url") or "").strip().rstrip("/")
    raw_providers = deploy_map.get("providers")
    providers: dict[str, str] = {}
    if isinstance(raw_providers, Mapping):
        for k, v in raw_providers.items():
            if str(v).strip():
                providers[str(k).strip()] = str(v).strip()
    return DeployPolicy(
        mode=mode,
        local_root=local_root,
        local_url=local_url,
        providers=providers,
    )


def _repo_slug(root: Path, contract: Mapping[str, Any]) -> str:
    ws = contract.get("workspace")
    if isinstance(ws, Mapping):
        name = str(ws.get("name") or "").strip()
        if name:
            return name
    return root.resolve().name or "workspace"


def _listed_for(root: Path, contract: Mapping[str, Any]) -> frozenset[str]:
    from livery.workshop._contract_keys import listed_extensions
    from livery.workshop._extensions import installed_set

    return listed_extensions(dict(contract)) | set(installed_set(root))


def resolve_destinations(
    root: Path,
    *,
    live: bool = False,
    kind: str = "",
    target: str = "",
    ci_host_kind: str = "",
) -> tuple[ResolvedDestination, ...]:
    """Resolve all declared ``[[destinations.<kind>]]`` targets for *root*."""
    contract = load_contract(root / "workshop.toml", live=live)
    policy = read_deploy_policy(contract)
    dest_table = contract.get("destinations")
    if not isinstance(dest_table, Mapping) or not dest_table:
        return ()

    listed = _listed_for(root, contract)
    kinds = all_destination_kinds(within=listed)
    providers = all_destination_providers(within=listed)
    host_name = _resolved_ci_host(contract, ci_host_kind)
    repo_slug = _repo_slug(root, contract)

    resolved: list[ResolvedDestination] = []
    seen_names: set[tuple[str, str]] = set()

    for dest_kind, raw_entries in sorted(dest_table.items()):
        kind_name = str(dest_kind)
        if kind and kind_name != kind:
            continue
        kind_spec = kinds.get(kind_name)
        if kind_spec is None:
            known = ", ".join(sorted(kinds)) or "(none)"
            fail(f"unknown destination kind {kind_name!r}; declared kinds: {known}")
        if not isinstance(raw_entries, list):
            fail(
                f"[destinations] {kind_name} must be an array of tables"
                f" ([[destinations.{kind_name}]])"
            )
        allowed_fields = {item.name for item in kind_spec.fields}
        for idx, raw_entry in enumerate(raw_entries, start=1):
            where = f"[[destinations.{kind_name}]] (entry {idx})"
            if not isinstance(raw_entry, Mapping):
                fail(f"{where}: expected a table")
            name = str(raw_entry.get("name") or "").strip()
            if not name:
                fail(f"{where}: missing required 'name'")
            _validate_destination_name(name, where=where)
            pair = (kind_name, name)
            if pair in seen_names:
                fail(f"{where}: duplicate destination name {name!r} for {kind_name}")
            seen_names.add(pair)
            if target and name != target:
                continue

            unknown_keys = sorted(set(raw_entry) - ENVELOPE_KEYS - allowed_fields)
            if unknown_keys:
                fail(
                    f"{where}: unknown key(s) {', '.join(unknown_keys)};"
                    f" move provider-specific keys under [{where}.options]"
                )

            path_str = str(raw_entry.get("path") or "").strip()
            declared_provider = str(raw_entry.get("provider") or "").strip()
            env_override = str(raw_entry.get("environment") or "").strip()
            enabled_raw = raw_entry.get("enabled", True)
            if not isinstance(enabled_raw, bool):
                fail(f"{where}.enabled: expected a boolean")
            trigger_raw = raw_entry.get("trigger", "merge")
            if (
                not isinstance(trigger_raw, str)
                or trigger_raw not in DESTINATION_TRIGGERS
            ):
                allowed = ", ".join(DESTINATION_TRIGGERS)
                fail(f"{where}.trigger: expected one of {allowed}; got {trigger_raw!r}")
            trigger_val: DestinationTrigger = (
                "scheduled" if trigger_raw == "scheduled" else "merge"
            )
            build_task_raw = raw_entry.get("build-task", "")
            if not isinstance(build_task_raw, str):
                fail(f"{where}.build-task: expected a string")
            build_task = build_task_raw.strip()
            if build_task and any(ch.isspace() for ch in build_task):
                fail(
                    f"{where}.build-task: expected a single dotted task name"
                    f" (no whitespace); got {build_task!r}"
                )
            hosts_raw = raw_entry.get("hosts")
            target_hosts: tuple[str, ...] = ()
            if hosts_raw is not None:
                if not isinstance(hosts_raw, list) or not all(
                    isinstance(h, str) and h.strip() for h in hosts_raw
                ):
                    fail(f"{where}.hosts: expected a list of non-empty CI host names")
                cleaned_hosts = tuple(h.strip() for h in hosts_raw)
                bad_hosts = [
                    h for h in cleaned_hosts if h not in KNOWN_DESTINATION_HOSTS
                ]
                if bad_hosts:
                    known_h = ", ".join(KNOWN_DESTINATION_HOSTS)
                    fail(
                        f"{where}.hosts: unknown CI host(s) {', '.join(bad_hosts)};"
                        f" expected values from: {known_h}"
                    )
                target_hosts = cleaned_hosts
            inputs_raw = raw_entry.get("inputs")
            target_inputs: tuple[str, ...] = ()
            if inputs_raw is not None:
                if not isinstance(inputs_raw, list) or not all(
                    isinstance(item, str) and item.strip() for item in inputs_raw
                ):
                    fail(
                        f"{where}.inputs: expected a list of non-empty"
                        " workspace-relative path patterns"
                    )
                target_inputs = tuple(
                    _clean_rel(item, where=f"{where}.inputs") for item in inputs_raw
                )
            raw_opts = raw_entry.get("options")
            if raw_opts is None:
                opts: dict[str, Any] = {}
            elif isinstance(raw_opts, Mapping):
                opts = {str(k): v for k, v in raw_opts.items()}
            else:
                fail(f"{where}.options: expected a table")

            extra_fields = {
                k: raw_entry[k] for k in sorted(allowed_fields) if k in raw_entry
            }
            for prefix_owner, container in (
                (f"{where}.prefix", extra_fields),
                (f"{where}.options.prefix", opts),
            ):
                raw_prefix = container.get("prefix")
                if isinstance(raw_prefix, str) and raw_prefix.strip():
                    _clean_rel(raw_prefix, where=prefix_owner)

            if not enabled_raw:
                resolved.append(
                    ResolvedDestination(
                        name=name,
                        kind=kind_name,
                        path=path_str,
                        declared_provider=declared_provider,
                        effective_provider=declared_provider,
                        mode="skipped",
                        skip_reason="disabled (enabled = false)",
                        environment=env_override,
                        fields=extra_fields,
                        options=opts,
                        trigger=trigger_val,
                        build_task=build_task,
                        hosts=target_hosts,
                        inputs=target_inputs,
                    )
                )
                continue

            if target_hosts and host_name and host_name not in target_hosts:
                resolved.append(
                    ResolvedDestination(
                        name=name,
                        kind=kind_name,
                        path=path_str,
                        declared_provider=declared_provider,
                        effective_provider=declared_provider,
                        mode="skipped",
                        skip_reason=(
                            f"CI host {host_name!r} not in target hosts"
                            f" ({', '.join(target_hosts)})"
                        ),
                        environment=env_override,
                        fields=extra_fields,
                        options=opts,
                        trigger=trigger_val,
                        build_task=build_task,
                        hosts=target_hosts,
                        inputs=target_inputs,
                    )
                )
                continue

            if policy.mode == "off":
                resolved.append(
                    ResolvedDestination(
                        name=name,
                        kind=kind_name,
                        path=path_str,
                        declared_provider=declared_provider,
                        effective_provider=declared_provider,
                        mode="skipped",
                        skip_reason="deploy disabled ([deploy] mode = 'off')",
                        environment=env_override,
                        fields=extra_fields,
                        options=opts,
                        trigger=trigger_val,
                        build_task=build_task,
                        hosts=target_hosts,
                        inputs=target_inputs,
                    )
                )
                continue

            if policy.mode == "local":
                local_item = _resolve_local_target(
                    policy=policy,
                    providers=providers,
                    kind_name=kind_name,
                    name=name,
                    path_str=path_str,
                    declared_provider=declared_provider,
                    env_override=env_override,
                    extra_fields=extra_fields,
                    opts=opts,
                    repo_slug=repo_slug,
                    where=where,
                )
                resolved.append(
                    replace(
                        local_item,
                        trigger=trigger_val,
                        build_task=build_task,
                        hosts=target_hosts,
                        inputs=target_inputs,
                    )
                )
                continue

            normal_item = _resolve_normal_target(
                contract=contract,
                policy=policy,
                providers=providers,
                kind_name=kind_name,
                name=name,
                path_str=path_str,
                declared_provider=declared_provider,
                env_override=env_override,
                extra_fields=extra_fields,
                opts=opts,
                host_name=host_name,
                where=where,
            )
            resolved.append(
                replace(
                    normal_item,
                    trigger=trigger_val,
                    build_task=build_task,
                    hosts=target_hosts,
                    inputs=target_inputs,
                )
            )
    by_host_native: dict[str, list[ResolvedDestination]] = {}
    for item in resolved:
        if (
            item.mode == "normal"
            and item.provider_spec is not None
            and item.provider_spec.host_native
        ):
            by_host_native.setdefault(item.provider_spec.host_native, []).append(item)
    for native_kind, group in sorted(by_host_native.items()):
        if len(group) > 1:
            names = ", ".join(item.name for item in group)
            fail(
                f"multiple active destinations resolve to host-native"
                f" {native_kind!r} ({names}); at most one active"
                f" {native_kind!r} site is supported per repository"
            )
    return tuple(resolved)


def _resolve_local_target(
    *,
    policy: DeployPolicy,
    providers: Mapping[str, DestinationProviderSpec],
    kind_name: str,
    name: str,
    path_str: str,
    declared_provider: str,
    env_override: str,
    extra_fields: dict[str, Any],
    opts: dict[str, Any],
    repo_slug: str,
    where: str,
) -> ResolvedDestination:
    override_name = policy.providers.get(kind_name, "")
    if override_name:
        spec = providers.get(override_name)
        if spec is None:
            known = ", ".join(sorted(providers)) or "(none)"
            fail(
                f"[deploy.providers] {kind_name} names unknown provider"
                f" {override_name!r}; registered: {known}"
            )
        if not spec.local:
            fail(
                f"[deploy.providers] {kind_name} = {override_name!r} is not"
                " marked local = true; refusing under [deploy] mode = 'local'"
            )
        if spec.kind not in (kind_name, "*"):
            fail(
                f"[deploy.providers] {kind_name}: provider {override_name!r}"
                f" serves kind {spec.kind!r}, not {kind_name!r}"
            )
        dest_dir = (
            Path(policy.local_root) / repo_slug / name if policy.local_root else None
        )
        preview = f"{policy.local_url}/{repo_slug}/{name}/" if policy.local_url else ""
        return ResolvedDestination(
            name=name,
            kind=kind_name,
            path=path_str,
            declared_provider=declared_provider,
            effective_provider=spec.name,
            mode="local",
            environment="",
            fields=extra_fields,
            options={},
            local_dest=dest_dir,
            preview_url=preview,
            provider_spec=spec,
        )

    matching_local = [
        spec for spec in providers.values() if spec.local and spec.kind == kind_name
    ]
    if len(matching_local) == 1:
        chosen = matching_local[0]
        dest_dir = (
            Path(policy.local_root) / repo_slug / name if policy.local_root else None
        )
        preview = f"{policy.local_url}/{repo_slug}/{name}/" if policy.local_url else ""
        return ResolvedDestination(
            name=name,
            kind=kind_name,
            path=path_str,
            declared_provider=declared_provider,
            effective_provider=chosen.name,
            mode="local",
            environment="",
            fields=extra_fields,
            options={},
            local_dest=dest_dir,
            preview_url=preview,
            provider_spec=chosen,
        )
    if len(matching_local) > 1:
        names = ", ".join(sorted(item.name for item in matching_local))
        fail(
            f"{where}: multiple local providers registered for kind"
            f" {kind_name!r} ({names}); set [deploy.providers] {kind_name} = ..."
        )

    if path_str and policy.local_root:
        dest_dir = Path(policy.local_root) / repo_slug / name
        preview = f"{policy.local_url}/{repo_slug}/{name}/" if policy.local_url else ""
        return ResolvedDestination(
            name=name,
            kind=kind_name,
            path=path_str,
            declared_provider=declared_provider,
            effective_provider=LOCAL_FOLDER_PROVIDER,
            mode="local",
            environment="",
            fields=extra_fields,
            options={},
            local_dest=dest_dir,
            preview_url=preview,
            provider_spec=None,
        )

    reason = (
        f"no local provider for kind {kind_name!r}"
        if not path_str
        else (
            f"no local provider for kind {kind_name!r} and [deploy] local-root is unset"
        )
    )
    return ResolvedDestination(
        name=name,
        kind=kind_name,
        path=path_str,
        declared_provider=declared_provider,
        effective_provider="",
        mode="skipped",
        skip_reason=reason,
        environment=env_override,
        fields=extra_fields,
        options=opts,
    )


def _resolve_normal_target(
    *,
    contract: Mapping[str, Any],
    policy: DeployPolicy,
    providers: Mapping[str, DestinationProviderSpec],
    kind_name: str,
    name: str,
    path_str: str,
    declared_provider: str,
    env_override: str,
    extra_fields: dict[str, Any],
    opts: dict[str, Any],
    host_name: str,
    where: str,
) -> ResolvedDestination:
    provider_name = policy.providers.get(kind_name, "") or declared_provider
    if not provider_name:
        candidates = [
            spec
            for spec in providers.values()
            if not spec.local and spec.kind == kind_name
        ]
        if len(candidates) == 1:
            provider_name = candidates[0].name
        elif len(candidates) > 1:
            names = ", ".join(sorted(item.name for item in candidates))
            fail(
                f"{where}: missing 'provider' and multiple providers serve"
                f" {kind_name!r} ({names})"
            )
        else:
            fail(f"{where}: missing 'provider' and no provider serves {kind_name!r}")

    spec = providers.get(provider_name)
    if spec is None:
        known = ", ".join(sorted(providers)) or "(none)"
        fail(f"{where}: unknown provider {provider_name!r}; registered: {known}")
    if spec.kind not in (kind_name, "*"):
        fail(
            f"{where}: provider {provider_name!r} serves kind {spec.kind!r},"
            f" not {kind_name!r}"
        )
    _validate_options(opts, spec, where=where)
    ext_table = contract.get(spec.extension) if spec.extension else None
    ext_env = (
        str(ext_table.get("environment") or "").strip()
        if isinstance(ext_table, Mapping)
        else ""
    )
    environment = env_override or ext_env or spec.environment
    if isinstance(ext_table, Mapping) and ext_table.get("enabled") is False:
        return ResolvedDestination(
            name=name,
            kind=kind_name,
            path=path_str,
            declared_provider=declared_provider or provider_name,
            effective_provider=provider_name,
            mode="skipped",
            skip_reason=f"disabled ([{spec.extension}] enabled = false)",
            environment=environment,
            fields=extra_fields,
            options=opts,
            provider_spec=spec,
        )
    if host_name and spec.hosts and host_name not in spec.hosts:
        fail(
            f"{where}: provider {provider_name!r} is not supported on CI host"
            f" {host_name!r}; supported hosts: {', '.join(spec.hosts)}"
        )
    return ResolvedDestination(
        name=name,
        kind=kind_name,
        path=path_str,
        declared_provider=declared_provider or provider_name,
        effective_provider=provider_name,
        mode="normal",
        environment=environment,
        fields=extra_fields,
        options=opts,
        provider_spec=spec,
    )


def _validate_destination_name(name: str, *, where: str) -> None:
    """Refuse destination names that could escape a root directory or inject paths."""
    if (
        name in (".", "..")
        or "/" in name
        or "\\" in name
        or ":" in name
        or "\x00" in name
        or any(ord(ch) < 32 for ch in name)
    ):
        fail(
            f"{where}: destination name {name!r} must be a single path segment"
            " without '/', '\\\\', ':', or '..'"
        )


def _clean_rel(raw: str, *, where: str) -> str:
    if "\x00" in raw or ":" in raw or any(ord(ch) < 32 for ch in raw):
        fail(f"{where}: relative path {raw!r} contains forbidden characters")
    cleaned = raw.strip().replace("\\", "/").strip("/")
    parts = cleaned.split("/") if cleaned else []
    if ".." in parts or "." in parts:
        fail(f"{where}: relative path {raw!r} must not contain '.' or '..'")
    return cleaned


def _matches_immutable(rel: str, patterns: tuple[str, ...]) -> bool:
    for pattern in patterns:
        cleaned = pattern.strip().replace("\\", "/").strip("/")
        if not cleaned:
            continue
        if cleaned.endswith("/**"):
            prefix = cleaned[:-3].rstrip("/")
            if rel == prefix or rel.startswith(prefix + "/"):
                return True
        if fnmatch.fnmatch(rel, cleaned) or rel.startswith(cleaned + "/"):
            return True
    return False


def deploy_local_folder(
    root: Path,
    target: ResolvedDestination,
    *,
    dry_run: bool = False,
) -> DeployResult:
    """Universal local folder sink copying *target*'s built path into ``local_dest``."""
    if not target.path:
        fail(f"destination {target.name!r}: no 'path' declared for local folder sink")
    if target.local_dest is None:
        fail(f"destination {target.name!r}: [deploy] local-root is not configured")

    src = Path(target.path)
    if not src.is_absolute():
        src = root / src
    if not src.exists():
        fail(f"destination {target.name!r}: source path does not exist: {src}")

    raw_prefix = str(target.fields.get("prefix") or "").strip()
    prefix = _clean_rel(raw_prefix, where=f"destination {target.name!r}.prefix")
    base_dest = target.local_dest.resolve()
    dest_root = (target.local_dest / prefix).resolve() if prefix else base_dest
    if not dest_root.is_relative_to(base_dest):
        fail(
            f"destination {target.name!r}: resolved target {dest_root}"
            f" escapes local destination {base_dest}"
        )

    raw_immutable = target.fields.get("immutable") or ()
    immutable = (
        tuple(str(item) for item in raw_immutable)
        if isinstance(raw_immutable, (list, tuple))
        else ()
    )
    raw_last = target.fields.get("last") or ()
    last_list = (
        tuple(
            _clean_rel(str(item), where=f"destination {target.name!r}.last")
            for item in raw_last
            if str(item).strip()
        )
        if isinstance(raw_last, (list, tuple))
        else ()
    )
    last_set = set(last_list)
    delete_stale = bool(target.fields.get("delete-stale", False))

    if src.is_file():
        files_to_copy = [(src.name, src)]
    else:
        files_to_copy = [
            (item.relative_to(src).as_posix(), item)
            for item in sorted(src.rglob("*"), key=lambda p: p.as_posix())
            if item.is_file()
        ]

    regular: list[tuple[str, Path]] = []
    deferred: dict[str, Path] = {}
    for rel, file_path in files_to_copy:
        if rel in last_set:
            deferred[rel] = file_path
        else:
            regular.append((rel, file_path))
    ordered_last = [(rel, deferred[rel]) for rel in last_list if rel in deferred]

    written = 0
    skipped = 0
    deleted = 0
    present_rels: set[str] = set()

    if not dry_run:
        dest_root.mkdir(parents=True, exist_ok=True)

    for rel, file_path in (*regular, *ordered_last):
        present_rels.add(rel)
        dest_file = dest_root / rel
        if _matches_immutable(rel, immutable) and dest_file.is_file():
            skipped += 1
            continue
        if not dry_run:
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file_path, dest_file)
        written += 1

    if delete_stale and dest_root.is_dir():
        for existing in sorted(dest_root.rglob("*"), key=lambda p: p.as_posix()):
            if not existing.is_file():
                continue
            rel = existing.relative_to(dest_root).as_posix()
            if rel not in present_rels:
                if not dry_run:
                    existing.unlink()
                deleted += 1

    if not dry_run:
        manifest_dir = (
            target.local_dest.parent.parent
            / ".manifests"
            / target.local_dest.parent.name
        )
        manifest_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "name": target.name,
            "kind": target.kind,
            "provider": LOCAL_FOLDER_PROVIDER,
            "source": str(src),
            "destination": str(dest_root),
            "preview_url": target.preview_url,
            "files_written": written,
            "files_skipped": skipped,
            "files_deleted": deleted,
            "order_last": [rel for rel, _ in ordered_last],
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        (manifest_dir / f"{target.name}.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    return DeployResult(
        target_name=target.name,
        kind=target.kind,
        provider=LOCAL_FOLDER_PROVIDER,
        mode="local",
        destination=str(dest_root),
        preview_url=target.preview_url,
        files_written=written,
        files_skipped=skipped,
        files_deleted=deleted,
        dry_run=dry_run,
    )


def _load_callable(ref: str) -> Callable[..., DeployResult]:
    module_name, sep, attr = ref.partition(":")
    if not sep or not module_name or not attr:
        fail(f"invalid deploy provider callable reference {ref!r}")
    module = importlib.import_module(module_name)
    fn = getattr(module, attr, None)
    if not callable(fn):
        fail(f"deploy provider callable {ref!r} is not callable")
    return cast("Callable[..., DeployResult]", fn)


def deploy_destinations(
    root: Path,
    *,
    target: str = "",
    kind: str = "",
    dry_run: bool = False,
    live: bool = False,
) -> tuple[DeployResult, ...]:
    """Deploy all matching resolved destinations for *root*."""
    resolved = resolve_destinations(root, live=live, kind=kind, target=target)
    if not resolved:
        if target or kind:
            selector = ", ".join(
                part
                for part in (
                    f"target={target!r}" if target else "",
                    f"kind={kind!r}" if kind else "",
                )
                if part
            )
            fail(f"no declared destination matches {selector}")
        return ()

    results: list[DeployResult] = []
    for item in resolved:
        if item.mode == "skipped":
            results.append(
                DeployResult(
                    target_name=item.name,
                    kind=item.kind,
                    provider=item.effective_provider or item.declared_provider,
                    mode="skipped",
                    dry_run=dry_run,
                    skip_reason=item.skip_reason,
                )
            )
            continue
        if item.effective_provider == LOCAL_FOLDER_PROVIDER:
            results.append(deploy_local_folder(root, item, dry_run=dry_run))
            continue
        spec = item.provider_spec
        if spec is None:
            fail(
                f"destination {item.name!r}: provider {item.effective_provider!r}"
                " has no registered specification"
            )
        if spec.main:
            handler = _load_callable(spec.main)
            outcome = handler(root, item, dry_run=dry_run)
            results.append(
                outcome
                if isinstance(outcome, DeployResult)
                else DeployResult(
                    target_name=item.name,
                    kind=item.kind,
                    provider=spec.name,
                    mode=item.mode,
                    preview_url=item.preview_url,
                    dry_run=dry_run,
                )
            )
            continue
        fail(
            f"destination {item.name!r}: provider {spec.name!r} runs only on CI"
            " (no local callable 'main' declared)"
        )
    return tuple(results)


def skipped_destinations(root: Path) -> tuple[ResolvedDestination, ...]:
    """Return resolved destinations skipped by policy or missing local providers."""
    try:
        resolved = resolve_destinations(root)
    except Exception:
        return ()
    return tuple(item for item in resolved if item.mode == "skipped")


def with_extension_tag(
    specs: tuple[DestinationKindSpec, ...],
    providers: tuple[DestinationProviderSpec, ...],
    extension: str,
) -> tuple[tuple[DestinationKindSpec, ...], tuple[DestinationProviderSpec, ...]]:
    """Attach *extension* ownership to parsed kind and provider specs."""
    return (
        tuple(replace(item, extension=extension) for item in specs),
        tuple(replace(item, extension=extension) for item in providers),
    )
