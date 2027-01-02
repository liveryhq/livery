"""Read an extension's declaration file, ``extension.toml``, without importing it.

An extension declares itself in one ``extension.toml``, beside the
package its ``workshop.extensions`` entry point names: what it does, the
workshop API version it is written for, its plugin, the extensions it
requires, the
phases it declares and the steps it adds to a package's lifecycle
phases and to the gate's phases, the queries it declares and the ones
it answers, the tools it runs, its CI jobs, the contract keys it owns,
and what it adds to another extension while that one is listed. The file is
a contract, read as ``workshop.toml`` is: kebab-case keys, every key
judged, every refusal naming the file. Every extension is one kind:
the root's ``[workspace] extensions`` and a package's ``extensions``
both list any of them, so the file says nothing about where it is
listed.

A ``[phases.<phase>]`` table declares the phase when it carries
``level``, ``gated``, ``after``, ``verb`` or ``keys``
([livery.workshop._phases.PhaseSpec][]), in the grammar the base's own
contract file declares its phases in; a phase no declaration names
refuses naming the declared ones. Beside those keys the table holds
the phase's steps, and nothing else.

A ``[queries.<name>]`` table declares the query when it carries
``combine``, ``level``, ``default`` or ``values``
([livery.workshop._queries.QuerySpec][]), in the grammar the base's own
contract file declares its queries in; a table carrying ``value`` is a
literal answer, and ``<name> = "module:function"`` under ``[queries]``
answers by a function. An answer to a query no declaration names
refuses naming the declared ones. A ``[for.<target>.queries]`` table
answers in the same grammar, asked while the target is listed, and
declares no query. A ``[for.<target>.fragments]`` table writes its files
while the target is listed, and so are the files the extension ships
under ``content/for/<target>/``; a directory there for a target the file
declares no ``[for.<target>]`` table for refuses, naming both. A
``[for.<target>.toolroom]`` table's ``requires`` names the tools the
workspace requires while the table applies.

A ``[templates.<name>]`` table declares a template, which
``fm new.package.<name>`` creates a package from: its ``doc``, the
``extensions`` such a package lists, ``extends``, the template whose
files come first, its creation options under
``[templates.<name>.options.<option>]`` (``TemplateOption``), and
``fixes``, the answers it gives options of the templates it extends
(``DeclaredTemplate``). The base declares its own in the same grammar,
and a ``[for.<target>]`` table declares none: a template names the
extensions it needs in its own ``extensions``, and a workspace offers
it while its installed set holds the extension that declares it.

``[extension] dormant-until`` names, as a verb, what another extension
does for this one by declaring a ``[for.<this>]`` table: until a listed
extension does, this one is dormant
([livery.workshop._extensions.dormancy][]).

An ``[env.<NAME>]`` table declares an environment variable the
extension needs (``DeclaredVariable``): its ``value``, ``always``, and
its ``doc``. A ``[for.<target>]`` table declares none, since a variable
an extension needs does not depend on what else is listed.

A step is declared at ``[phases.<phase>.<step>]`` and reads into one
record whatever its phase's level
([livery.workshop._steps.StepRecord][]): a workspace-level phase's
steps register at mount, and a package-level phase's run over each
package whose set holds the extension. ``fm check`` runs the tree
side, so of a gated package-level phase, the build, a step serving
the tree side registers at mount as well, and one serving the
isolated side alone registers nothing. A step whose verdict is its
tool's exit code is its tool's words (``main`` as a template, with
``fix``, ``safe-fix``, ``env`` and ``matrix``), which the engine runs
([livery.workshop._words.Command][]). Other behaviour is a reference,
``"module:function"``, imported when it runs. The read imports
nothing. A reference whose module is not in the extension's package,
or whose module does not define the name at its top level, refuses
here, read from the module's source.
"""

from __future__ import annotations

import ast
import difflib
import importlib
import importlib.util
import keyword
import os
import re
import stat
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from livery.workshop_sdk import TOMLDecodeError, is_host_bound, parse_toml_text

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from livery.ci import (
        AccessLevel,
        OidcAudience,
        TrustLevel,
    )
    from livery.workshop._contract_keys import ContractKind, Declared, Type
    from livery.workshop._destinations import (
        DestinationFieldSpec,
        DestinationKindSpec,
        DestinationProviderSpec,
    )
    from livery.workshop._governance import GovernanceContribution
    from livery.workshop._influence import InputEntry, Inputs
    from livery.workshop._phases import PhaseContext, PhaseSpec
    from livery.workshop._queries import QuerySpec
    from livery.workshop._registries import RegistryKindSpec
    from livery.workshop._sdk_host import EcosystemQueryAnswer
    from livery.workshop._steps import StepRecord
    from livery.workshop._triggers import (
        CIHostKind,
        HostContribution,
        Input,
        JobContribution,
        TriggerContribution,
        WorkshopCredentialSpec,
        WorkshopOidcAudience,
    )
    from livery.workshop._words import Words

#: The declaration file's name, beside the package an entry point names.
FILE = "extension.toml"

#: Pattern every entry in ``[extension] tags`` must match: lowercase kebab-case.
TAG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _parse_tags(raw: Any, path: Path) -> tuple[str, ...]:
    """Validate and deduplicate ``[extension] tags`` entries."""
    if not raw:
        return ()
    seen: list[str] = []
    seen_set: set[str] = set()
    for item in raw:
        tag = str(item)
        if not TAG_PATTERN.match(tag):
            raise DeclarationError(
                f"{path}: [extension] tags entry {tag!r} must be lowercase kebab-case"
                f" (matching {TAG_PATTERN.pattern})"
            )
        if tag in seen_set:
            raise DeclarationError(
                f"{path}: [extension] tags lists {tag!r} more than once"
            )
        seen.append(tag)
        seen_set.add(tag)
    return tuple(seen)


def _parse_manifests(raw: Any, path: Path) -> tuple[str, ...]:
    """Validate and deduplicate ``[extension] manifests`` filename entries."""
    if not raw:
        return ()
    seen: list[str] = []
    seen_set: set[str] = set()
    for item in raw:
        name = str(item)
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise DeclarationError(
                f"{path}: [extension] manifests entry {name!r} must be a single"
                " relative filename with no path separators"
            )
        if name in seen_set:
            raise DeclarationError(
                f"{path}: [extension] manifests lists {name!r} more than once"
            )
        seen.append(name)
        seen_set.add(name)
    return tuple(seen)


#: The workshop API version a declaration takes when it names none.
API_VERSION = 1

#: The contracts an extension may declare keys in.
CONTRACTS = ("root", "package")


class DeclarationError(RuntimeError):
    """An extension's declaration file says something the workshop cannot take.

    The extension's own mistake, which no sync repairs: the message
    names the file, the key, and what it takes.
    """


@dataclass(frozen=True)
class Reference:
    """A function a declaration names, ``"module:function"``, imported when it runs.

    Attributes:
        module: The module that defines it, in the extension's package.
        name: The name the module defines it under, at its top level.
    """

    module: str
    name: str

    def resolve(self) -> Any:
        """The object the reference names, its module imported now."""
        return getattr(importlib.import_module(self.module), self.name)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Call the named function with *args* and *kwargs*, importing it first.

        The function may ask the SDK's host about its workspace, so a call
        from code that bound no host binds one for the call.
        """
        fn = self.resolve()
        if len(args) == 1 and not kwargs:
            from livery.workshop._phases import PhaseContext
            from livery.workshop._sdk_host import (
                _callable_expects_sdk_step,  # pyright: ignore[reportPrivateUsage]
                invoke_step_body,
            )

            if isinstance(args[0], PhaseContext) and _callable_expects_sdk_step(fn):
                ctx = args[0]
                from livery.workshop._steps import StepRecord, steps_by_name

                rec = ctx.declared_step() or steps_by_name().get(ctx.step)
                if rec is None:
                    ext_part = (
                        self.module.split(".")[2]
                        if self.module.startswith("livery.extensions.")
                        else ""
                    )
                    rec = StepRecord(
                        phase=ctx.phase or "run",
                        step=self.name,
                        run=self,
                        extension=ext_part,
                        scope="package" if ctx.package is not None else "workspace",
                    )
                invoke_step_body(ctx, rec, fn)
                return None
        if is_host_bound():
            return fn(*args, **kwargs)
        from livery.workshop._sdk_host import call_bound

        return call_bound(fn, self.module, *args, **kwargs)

    def __str__(self) -> str:
        """The reference as the declaration spells it."""
        return f"{self.module}:{self.name}"


@dataclass(frozen=True)
class CodedFix:
    """A step's rewrite in code with a safe mode of its own, run as the record's fix.

    Attributes:
        fix: The function run under ``--fix``.
        safe_fix: The function run under ``--safe-fix`` instead, which
            removes no code.
    """

    fix: Reference
    safe_fix: Reference

    def __call__(self, ctx: PhaseContext) -> None:
        """Run the mode the run asks for: the safe one under ``--safe-fix``."""
        (self.safe_fix if ctx.safe else self.fix)(ctx)

    def __str__(self) -> str:
        """Both references, as the declaration spells them."""
        return f"{self.fix} (safe-fix: {self.safe_fix})"


@dataclass(frozen=True)
class Additions:
    """What a declaration adds while it is mounted.

    Attributes:
        steps: The steps of the ``[phases.<phase>.<step>]`` tables the
            mount registers, as records under the extension's name:
            those of the workspace-level phases and those of the gated
            package-level phases, less each that serves the isolated
            side alone.
        jobs: The CI jobs it adds to the builtin triggers, with their entries.
    """

    steps: tuple[StepRecord, ...] = ()
    jobs: tuple[JobContribution, ...] = ()
    triggers: tuple[TriggerContribution, ...] = ()
    credentials: tuple[WorkshopCredentialSpec, ...] = ()
    oidc: tuple[WorkshopOidcAudience, ...] = ()
    hosts: tuple[HostContribution, ...] = ()
    registries: tuple[RegistryKindSpec, ...] = ()
    destination_kinds: tuple[DestinationKindSpec, ...] = ()
    destination_providers: tuple[DestinationProviderSpec, ...] = ()


@dataclass(frozen=True)
class DeclaredValue:
    """A literal answer to a query: ``[queries.<name>] value = ...``.

    Attributes:
        value: The answer, as the file spells it.
        when: Optional guard expression evaluated before answering.
    """

    value: object
    when: str = ""


@dataclass(frozen=True)
class DeclaredOutput:
    """A file an extension writes or configures: ``[fragments."<target>"]``.

    The file is written while the workspace's installed set holds the
    extension, the root's list or a package's set, and withdrawn when
    none does (unless written once).

    Attributes:
        target: The file's path from the workspace root (or
            ``package/<path>`` for a per-package shipped fragment); a
            path ending in ``/`` is a directory whose files the render
            names.
        render: The function the workshop calls with the workspace root,
            or None when this table configures a shipped file (with
            ``once`` and/or ``when``).
        local: Whether the files belong to this checkout alone and are
            never committed.
        once: Whether the fragment is written once (delivered when
            absent and recorded in the receipt, never rewritten or
            compared).
        when: Optional guard expression over render data and birth
            answers; when false, the fragment is not delivered.
        executable: Whether the delivered file is marked executable on
            POSIX (execute bits alongside read bits).
    """

    target: str
    render: Reference | None = None
    local: bool = False
    once: bool = False
    when: str = ""
    executable: bool = False


@dataclass(frozen=True)
class DeclaredVariable:
    """An environment variable an extension needs: an ``[env.<NAME>]`` table.

    The workshop sets it for every ``fm`` run, in a CI job's entry, in a
    pass of the loop and in the scale fixture.

    Attributes:
        name: The variable's name.
        value: Its value, as the file spells it. ``{place}`` in it
            stands for a directory of the variable's own, which each
            place the variable is set in names; no other brace form is
            taken.
        doc: What the variable is for.
        always: Whether the value beats one the environment already
            carries where an environment is formed for what runs inside
            it: a CI job's, by its entry, a loop pass's and the scale
            fixture's. Everywhere else, and without it, the
            environment's value wins.
        extension: The extension that declares it.
    """

    name: str
    value: str
    doc: str
    always: bool = False
    extension: str = ""
    sharing: Literal["job", "shared", "slot"] = "job"
    cache_key: str = ""

    @property
    def placed(self) -> bool:
        """Whether the value names ``{place}``, so it is set only where one is named."""
        from livery.workshop._variables import PLACE_WORD

        return PLACE_WORD in self.value

    def render(self, place: str, *, devnull: str | None = None) -> str:
        """Render *place* for ``{place}`` and the null sink for ``{devnull}``."""
        import os

        from livery.workshop._variables import DEVNULL_WORD, PLACE_WORD

        sink = os.devnull if devnull is None else devnull
        return self.value.replace(PLACE_WORD, place).replace(DEVNULL_WORD, sink)


_CACHE_SHARING_MODES: tuple[str, ...] = ("job", "shared", "slot")

_ECOSYSTEM_ACTION_TO_QUERY: Mapping[str, str] = {
    "release-notes": "release-notes",
    "requirement.write": "requirement-writers",
    "test-requirement.write": "test-requirement-writers",
    "registry.versions": "registry",
    "publish.isolated": "publish.isolated",
}

_KNOWN_ECOSYSTEM_ACTIONS: frozenset[str] = frozenset(
    {
        *_ECOSYSTEM_ACTION_TO_QUERY,
        "cache.prepare",
        "cache.prune",
        "lockfile.sync",
        "lockfile.affected",
    }
)


def _parse_capabilities(
    data: Mapping[str, Any], path: Path
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Parse and validate optional ``[capabilities]`` series names."""
    from livery.workshop_sdk import SdkError, validate_series_name

    cap_tbl = data.get("capabilities")
    if not isinstance(cap_tbl, dict) or not cap_tbl:
        return (), ()

    def _check_list(key: str) -> tuple[str, ...]:
        raw = cap_tbl.get(key, ())
        if not isinstance(raw, list):
            return ()
        out: list[str] = []
        for item in raw:
            try:
                checked = validate_series_name(str(item))
            except SdkError as err:
                raise DeclarationError(
                    f"{path}: [capabilities] {key} entry {item!r} is invalid: {err}"
                ) from err
            if checked not in out:
                out.append(checked)
        return tuple(out)

    return _check_list("store-read"), _check_list("store-write")


def _parse_ecosystem(
    data: Mapping[str, Any], *, reader: _Reader
) -> tuple[Reference | None, tuple[str, ...]]:
    """Parse optional ``[ecosystem]`` action entrypoint and action verbs."""
    eco_tbl = data.get("ecosystem")
    if not isinstance(eco_tbl, dict) or not eco_tbl:
        return None, ()
    raw_action = str(eco_tbl.get("action", "") or "").strip()
    if not raw_action:
        raise DeclarationError(
            f"{reader.path}: [ecosystem] action must be a non-empty"
            " 'module:function' reference"
        )
    action_ref = reader.reference(raw_action, ("ecosystem", "action"))
    raw_actions = eco_tbl.get("actions", ())
    actions: list[str] = []
    if isinstance(raw_actions, list):
        for item in raw_actions:
            verb = str(item).strip()
            if not verb:
                continue
            if verb not in _KNOWN_ECOSYSTEM_ACTIONS:
                allowed = ", ".join(sorted(_KNOWN_ECOSYSTEM_ACTIONS))
                raise DeclarationError(
                    f"{reader.path}: [ecosystem] actions entry {verb!r} is unknown;"
                    f" known actions: {allowed}"
                )
            if verb not in actions:
                actions.append(verb)
    return action_ref, tuple(actions)


@dataclass(frozen=True)
class DeclaredCache:
    """An extension-contributed CI job cache declared under ``[ci.cache]``."""

    key_prefix: str
    path: str
    hash_files: tuple[str, ...] = ()
    extension: str = ""
    env: str = ""
    sharing: Literal["job", "shared", "slot"] = "job"
    save_paths: tuple[str, ...] = ()
    prepare: Reference | None = None
    prune: Reference | None = None


def _parse_save_paths(raw: Any, path: Path) -> tuple[str, ...]:
    """Validate and deduplicate relative ``[ci.cache] save-paths`` entries."""
    if not isinstance(raw, list):
        return ()
    seen: list[str] = []
    seen_set: set[str] = set()
    for item in raw:
        entry = str(item).strip()
        if (
            not entry
            or entry.startswith(("/", "\\"))
            or entry in (".", "..")
            or ".." in entry.replace("\\", "/").split("/")
        ):
            raise DeclarationError(
                f"{path}: [ci.cache] save-paths entry {entry!r} must be a relative"
                " subpath with no leading separator or '..' segment"
            )
        if entry not in seen_set:
            seen.append(entry)
            seen_set.add(entry)
    return tuple(seen)


def _parse_ci_cache(
    data: Mapping[str, Any], *, reader: _Reader
) -> DeclaredCache | None:
    """Parse optional ``[ci.cache]`` table from an extension declaration."""
    from livery.workshop._variables import NAME

    path = reader.path
    ci_tbl = data.get("ci")
    if not isinstance(ci_tbl, dict):
        return None
    cache_tbl = ci_tbl.get("cache")
    if not isinstance(cache_tbl, dict) or not cache_tbl:
        return None
    key_prefix = str(cache_tbl.get("key-prefix", "") or "").strip()
    cache_path = str(cache_tbl.get("path", "") or "").strip()
    if not key_prefix:
        raise DeclarationError(
            f"{path}: [ci.cache] key-prefix must be a non-empty string"
        )
    if not cache_path:
        raise DeclarationError(f"{path}: [ci.cache] path must be a non-empty string")
    raw_files = cache_tbl.get("hash-files", ())
    hash_files = (
        tuple(str(item).strip() for item in raw_files if str(item).strip())
        if isinstance(raw_files, list)
        else ()
    )
    env_name = str(cache_tbl.get("env", "") or "").strip()
    if env_name:
        if not NAME.fullmatch(env_name):
            raise DeclarationError(
                f"{path}: [ci.cache] env {env_name!r} is not a valid shell"
                " variable name"
            )
        declared_env = data.get("env")
        if not isinstance(declared_env, dict) or env_name not in declared_env:
            raise DeclarationError(
                f"{path}: [ci.cache] env {env_name!r} must match a declared"
                f" [env.{env_name}] table"
            )
    raw_sharing = str(cache_tbl.get("sharing", "job") or "job").strip()
    if raw_sharing not in _CACHE_SHARING_MODES:
        allowed = ", ".join(_CACHE_SHARING_MODES)
        raise DeclarationError(
            f"{path}: [ci.cache] sharing {raw_sharing!r} must be one of {allowed}"
        )
    sharing = cast('Literal["job", "shared", "slot"]', raw_sharing)
    save_paths = _parse_save_paths(cache_tbl.get("save-paths", ()), path)
    raw_prepare = str(cache_tbl.get("prepare", "") or "").strip()
    prepare = (
        reader.reference(raw_prepare, ("ci", "cache", "prepare"))
        if raw_prepare
        else None
    )
    raw_prune = str(cache_tbl.get("prune", "") or "").strip()
    prune = reader.reference(raw_prune, ("ci", "cache", "prune")) if raw_prune else None
    return DeclaredCache(
        key_prefix=key_prefix,
        path=cache_path,
        hash_files=hash_files,
        extension=reader.extension,
        env=env_name,
        sharing=sharing,
        save_paths=save_paths,
        prepare=prepare,
        prune=prune,
    )


@dataclass(frozen=True)
class Declaration:
    """An extension's declaration file, read and judged.

    Attributes:
        extension: The name the extension is listed by.
        package: The package its entry point names, where its references live.
        path: The declaration file.
        description: What the extension does, in a sentence or two,
            which the agent's guidance and the site's development pages
            open its block with; empty for none.
        tags: Lowercase kebab-case keywords from ``[extension] tags``,
            in declared order.
        api_version: The workshop API version it is written for.
        plugin: The footman plugin carrying its verbs; empty for none.
        requires: The extensions it cannot work without.
        dormant_until: What another extension does for this one by
            declaring a ``[for.<this>]`` table, a verb; empty for an
            extension that is never dormant.
        tools: The tools it runs, its verbs' and its steps', as
            requirement strings.
        additions: What it adds whenever it is mounted.
        targets: What it adds to each target while the target is listed.
        target_tables: Each ``[for.<target>]`` table as the file holds it.
        tables: The file's top-level tables but ``[extension]`` and
            ``[for]``, as the file holds them.
        fragments: The files its code writes, by target.
        target_fragments: The files each ``[for.<target>]`` table's code
            writes, by target; a target whose table writes none is left
            out.
        target_tools: The tools each ``[for.<target>]`` table requires
            under ``[toolroom] requires``, by target, as requirement
            strings; a target whose table requires none is left out.
        phase_specs: The phases it declares, by name.
        phases: The steps its top-level ``[phases.<phase>.<step>]``
            tables add, by phase, each the one step record whatever
            the phase's level: a package-level phase's run through the
            walk of a package's phase
            ([livery.workshop._phases.walk_steps][]), and those the
            mount registers are among ``additions`` too.
        query_specs: The queries it declares, by name.
        queries: The queries it answers, each query's name to the
            function that answers it or to its literal answer.
        target_queries: The queries each ``[for.<target>]`` table
            answers, by target, in the shape of ``queries``; a target
            whose table answers none is left out.
        categories: The categories it gives its packages' paths, each
            category to the patterns it takes, relative to the package.
        templates: The templates it declares, by name, in the file's
            order.
        env: The environment variables it needs, in the file's order.
        governance: Static repository governance contributions declared
            under ``[governance]``, parsed without importing extension code.
        platform_neutral: Whether ``[ci] platform-neutral = true`` is declared
            so packages holding this extension default to single-runner CI on
            pull requests.
    """

    extension: str
    package: str
    path: Path
    description: str = ""
    tags: tuple[str, ...] = ()
    manifests: tuple[str, ...] = ()
    ci_cache: DeclaredCache | None = None
    api_version: int = API_VERSION
    plugin: str = ""
    requires: tuple[str, ...] = ()
    dormant_until: str = ""
    tools: tuple[str, ...] = ()
    tools_when: str = ""
    additions: Additions = Additions()
    targets: dict[str, Additions] = field(default_factory=dict[str, Additions])
    target_tables: dict[str, dict[str, Any]] = field(
        default_factory=dict[str, dict[str, Any]]
    )
    tables: dict[str, Any] = field(default_factory=dict[str, Any])
    fragments: tuple[DeclaredOutput, ...] = ()
    target_fragments: dict[str, tuple[DeclaredOutput, ...]] = field(
        default_factory=dict[str, tuple[DeclaredOutput, ...]]
    )
    target_tools: dict[str, tuple[str, ...]] = field(
        default_factory=dict[str, tuple[str, ...]]
    )
    target_tools_when: dict[str, str] = field(default_factory=dict[str, str])
    phase_specs: dict[str, PhaseSpec] = field(default_factory=dict[str, "PhaseSpec"])
    phases: dict[str, tuple[StepRecord, ...]] = field(
        default_factory=dict[str, tuple["StepRecord", ...]]
    )
    query_specs: dict[str, QuerySpec] = field(default_factory=dict[str, "QuerySpec"])
    queries: dict[str, Reference | DeclaredValue | EcosystemQueryAnswer] = field(
        default_factory=dict[str, "Reference | DeclaredValue | EcosystemQueryAnswer"]
    )
    target_queries: dict[
        str, dict[str, Reference | DeclaredValue | EcosystemQueryAnswer]
    ] = field(
        default_factory=dict[
            str, "dict[str, Reference | DeclaredValue | EcosystemQueryAnswer]"
        ]
    )
    categories: tuple[tuple[str, tuple[str, ...]], ...] = ()
    templates: dict[str, DeclaredTemplate] = field(
        default_factory=dict[str, "DeclaredTemplate"]
    )
    env: tuple[DeclaredVariable, ...] = ()
    governance: GovernanceContribution | None = None
    platform_neutral: bool = False
    store_read: tuple[str, ...] = ()
    store_write: tuple[str, ...] = ()
    ecosystem_action: Reference | None = None
    ecosystem_actions: tuple[str, ...] = ()


_LOCATED: dict[tuple[str, tuple[str, ...]], Path] = {}
_SYS_PATH_SNAPSHOT: tuple[list[str], tuple[str, ...]] | None = None


def _sys_path_tuple() -> tuple[str, ...]:
    global _SYS_PATH_SNAPSHOT
    cur = sys.path
    if _SYS_PATH_SNAPSHOT is not None and _SYS_PATH_SNAPSHOT[0] == cur:
        return _SYS_PATH_SNAPSHOT[1]
    snap = tuple(cur)
    _SYS_PATH_SNAPSHOT = (list(cur), snap)
    return snap


def directory(package: str) -> Path | None:
    """Where *package* lives, found without importing it; None when it is absent.

    The directory that carries the declaration file when several hold
    the package's parts, as a namespace's portions do. Found once per
    import path, since a mount asks for each extension's several times;
    an absence is never kept, so a package installed later is found.
    """
    key = (package, _sys_path_tuple())
    if key in _LOCATED:
        return _LOCATED[key]
    found = _locate(package)
    if found is not None:
        _LOCATED[key] = found
    return found


def _locate(package: str) -> Path | None:
    try:
        spec = importlib.util.find_spec(package)
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    locations = [Path(location) for location in spec.submodule_search_locations]
    for location in locations:
        if (location / FILE).is_file():
            return location
    return locations[0]


#: What an open `held_declarations` block has read: each package's
#: declaration file, None for one without, each file's text, and the
#: workspace each path belongs to. None while no block is open.
_HELD: tuple[dict[str, Path | None], dict[Path, str], dict[Path, Path]] | None = None


@contextmanager
def held_declarations() -> Generator[None]:
    """Ask the disk once for each declaration file while the block is open.

    Composing one workspace's extensions reads the same few dozen files
    thousands of times, and outside a block each read asks whether the
    file changed. Only a walk that writes no declaration opens one: a
    file changed inside the block is read as it was. A block inside
    another shares what the outer one read, and the outermost drops it.
    """
    global _HELD
    if _HELD is not None:
        yield
        return
    _HELD = ({}, {}, {})
    try:
        yield
    finally:
        _HELD = None


def held_roots() -> dict[Path, Path] | None:
    """The workspace each path belongs to, as found in the open block; None outside one.

    `livery.workshop._extensions.workspace_root` fills it. One walk asks for
    the same workspace hundreds of times, and each search resolves the path
    and looks for a contract in every directory above it.
    """
    held = _HELD
    return None if held is None else held[2]


def declaration_file(package: str) -> Path | None:
    """*package*'s declaration file; None when the package or its file is absent."""
    held = _HELD
    if held is not None and package in held[0]:
        return held[0][package]
    found = directory(package)
    file = found / FILE if found is not None and (found / FILE).is_file() else None
    if held is not None:
        held[0][package] = file
    return file


#: The tables whose keys the author names, a file or a query's answer or
#: a shipped file's reference or an environment variable: their keys are
#: data, never judged kebab-case.
_NAMED = (
    ("phases", "*", "*", "fragments"),
    ("for", "*", "phases", "*", "*", "fragments"),
    ("phases", "*", "*", "env"),
    ("for", "*", "phases", "*", "*", "env"),
    ("queries", "*", "default"),
    ("queries", "*", "value"),
    ("for", "*", "queries", "*", "value"),
    ("fragments",),
    ("for", "*", "fragments"),
    ("templates", "*", "when"),
    ("presets", "*", "when"),
    ("env",),
)


def _underscored(table: dict[str, Any], parts: tuple[str, ...] = ()) -> list[str]:
    """Each key under *table* spelled with an underscore that is not a name."""
    from livery.workshop._contract_keys import shown

    named = any(
        len(pattern) == len(parts)
        and all(want in ("*", part) for want, part in zip(pattern, parts, strict=True))
        for pattern in _NAMED
    )
    found: list[str] = []
    for key, value in table.items():
        path = (*parts, key)
        if "_" in key and not named:
            found.append(shown(path))
        if isinstance(value, dict):
            found += _underscored(cast("dict[str, Any]", value), path)
        elif isinstance(value, list):
            for item in cast("list[object]", value):
                if isinstance(item, dict):
                    found += _underscored(cast("dict[str, Any]", item), path)
    return found


#: Filesystem clock-tick guard (50 ms > 3x Windows 15.625 ms tick): an entry
#: read within this window of its st_mtime_ns is latched racy (Git racy-git
#: rule) and verifies text equality until observed past the tick window.
_RACY_MTIME_WINDOW_NS = 50_000_000

#: Each declaration file read so far, to the stat it had and its text.
_TEXTS: dict[Path, tuple[tuple[int, int, int], str]] = {}


def _text(path: Path) -> str:
    """*path*'s text, read again only after the file's stat changes.

    Composing the extensions of one workspace asks for the same few
    dozen files thousands of times. A file modified within a clock tick
    of its read is never kept, since a second write in that tick leaves
    its modification time as it was.
    """
    kept = _HELD
    if kept is None:
        return _checked_text(path)
    if path not in kept[1]:
        kept[1][path] = _checked_text(path)
    return kept[1][path]


def _checked_text(path: Path) -> str:
    """*path*'s text, the kept one while the file's stat is the one it had."""
    found = path.stat()
    stamp = (found.st_mtime_ns, found.st_size, found.st_ino)
    held = _TEXTS.get(path)
    if held is not None and held[0] == stamp:
        return held[1]
    started = time.time_ns()
    text = path.read_text("utf-8")
    if started - found.st_mtime_ns >= _RACY_MTIME_WINDOW_NS:
        _TEXTS[path] = (stamp, text)
    return text


_PARSED: dict[tuple[Path, str], dict[str, Any]] = {}


def _parsed(path: Path, text: str) -> dict[str, Any]:
    """*path*'s *text* parsed, its keys judged kebab-case; refused naming the file.

    Parsed once per content: the result is kept by the text itself,
    since a file rewritten within one tick of the clock keeps its
    modification time.
    """
    key = (path, text)
    if key not in _PARSED:
        _PARSED[key] = _parse(path, text)
    return _PARSED[key]


def _parse(path: Path, text: str) -> dict[str, Any]:
    try:
        data = parse_toml_text(text)
    except TOMLDecodeError as error:
        raise DeclarationError(f"{path}: not valid TOML: {error}") from error
    wrong = _underscored(data)
    if wrong:
        listed = ", ".join(
            f"{key} (spell it {key.rpartition('.')[2].replace('_', '-')})"
            for key in wrong
        )
        raise DeclarationError(f"{path}: keys are kebab-case; found {listed}")
    return data


_CACHE: dict[tuple[str, str, Path, str, frozenset[str]], Declaration] = {}


@dataclass(frozen=True)
class RequiresDecl:
    """Minimal declaration holding only ``[extension] requires`` for composition."""

    requires: tuple[str, ...]


_REQUIRES_CACHE: dict[tuple[Path, str], RequiresDecl] = {}


def requires_declaration(extension: str, package: str) -> RequiresDecl | None:
    """Read only ``[extension] requires`` for *extension* without scanning source files.

    Judges the file against the base extension schema (zero foreign
    ``extension.toml`` or Python source reads) so malformed declarations fail
    with the standard schema error, while avoiding ``top_level_names`` and
    ``defined_tasks`` when a caller only computes extension closure or order.
    """
    from livery.workshop._contract_keys import judge

    path = declaration_file(package)
    if path is None:
        return None
    text = _text(path)
    key = (path, text)
    found = _REQUIRES_CACHE.get(key)
    if found is not None:
        return found
    data = _parsed(path, text)
    problems = judge(data, contract="extension", where=str(path), listed=None)
    if problems:
        raise DeclarationError(
            f"{path}:\n" + "\n".join(f"  {line}" for line in problems)
        )
    identity = data.get("extension")
    raw = identity.get("requires", ()) if isinstance(identity, dict) else ()
    found = RequiresDecl(requires=tuple(str(n) for n in raw))
    _REQUIRES_CACHE[key] = found
    return found


_FOR_TARGETS_CACHE: dict[tuple[Path, str], frozenset[str]] = {}


def for_targets(extension: str, package: str) -> frozenset[str]:
    """The target names of ``[for.<target>]`` tables in *extension*'s declaration.

    Reads only the TOML table keys without judging references or opening Python
    source files; returns an empty set when the declaration is absent or invalid.
    """
    del extension
    path = declaration_file(package)
    if path is None:
        return frozenset()
    text = _text(path)
    key = (path, text)
    found = _FOR_TARGETS_CACHE.get(key)
    if found is not None:
        return found
    try:
        data = _parsed(path, text)
    except DeclarationError:
        return frozenset()
    raw_for = data.get("for")
    found = (
        frozenset(str(target) for target in raw_for)
        if isinstance(raw_for, dict)
        else frozenset()
    )
    _FOR_TARGETS_CACHE[key] = found
    return found


@dataclass(frozen=True)
class DeclMeta:
    """Pure-TOML metadata of an extension declaration (no source-file AST scans)."""

    path: Path
    requires: tuple[str, ...]
    dormant_until: str
    platform_neutral: bool
    tools: tuple[str, ...]
    target_tools: Mapping[str, tuple[str, ...]]
    for_targets: frozenset[str]
    categories: tuple[tuple[str, tuple[str, ...]], ...]
    env: tuple[DeclaredVariable, ...]
    fragments: tuple[DeclaredOutput, ...]
    target_fragments: Mapping[str, tuple[DeclaredOutput, ...]]
    description: str = ""
    tags: tuple[str, ...] = ()
    manifests: tuple[str, ...] = ()
    ci_cache: DeclaredCache | None = None
    tools_when: str = ""
    target_tools_when: Mapping[str, str] = field(default_factory=dict)
    store_read: tuple[str, ...] = ()
    store_write: tuple[str, ...] = ()


_META_CACHE: dict[tuple[str, str, Path, str], DeclMeta] = {}


def declaration_meta(extension: str, package: str) -> DeclMeta | None:
    """Read TOML metadata of *extension* without opening referenced ``.py`` files."""
    from livery.workshop._contract_keys import judge

    path = declaration_file(package)
    if path is None:
        return None
    text = _text(path)
    key = (extension, package, path, text)
    found = _META_CACHE.get(key)
    if found is not None:
        return found
    data = _parsed(path, text)
    problems = judge(data, contract="extension", where=str(path), listed=None)
    if problems:
        raise DeclarationError(
            f"{path}:\n" + "\n".join(f"  {line}" for line in problems)
        )
    reader = _Reader(extension, package, path, verify_symbols=False)
    identity = data.get("extension", {})
    raw_for = data.get("for", {})
    ci_cache = _parse_ci_cache(data, reader=reader)
    store_read, store_write = _parse_capabilities(data, path)
    found = DeclMeta(
        path=path,
        requires=tuple(str(name) for name in identity.get("requires", ())),
        dormant_until=str(identity.get("dormant-until", "")),
        platform_neutral=bool(data.get("ci", {}).get("platform-neutral", False)),
        tools=tuple(str(item) for item in data.get("toolroom", {}).get("requires", ())),
        tools_when=str(data.get("toolroom", {}).get("when", "")).strip(),
        target_tools={
            str(target): tuple(str(item) for item in held["toolroom"]["requires"])
            for target, held in raw_for.items()
            if isinstance(held, dict) and held.get("toolroom", {}).get("requires")
        },
        target_tools_when={
            str(target): str(held["toolroom"]["when"]).strip()
            for target, held in raw_for.items()
            if isinstance(held, dict)
            and str(held.get("toolroom", {}).get("when", "")).strip()
        },
        for_targets=frozenset(str(target) for target in raw_for),
        categories=tuple(
            (str(category), tuple(str(pattern) for pattern in patterns))
            for category, patterns in data.get("categories", {}).items()
        ),
        env=reader.variables(data, ci_cache=ci_cache),
        fragments=tuple(
            reader.output(str(target), table)
            for target, table in data.get("fragments", {}).items()
        ),
        target_fragments={
            str(target): tuple(
                reader.output(str(written), table, ("for", str(target)))
                for written, table in held["fragments"].items()
            )
            for target, held in raw_for.items()
            if isinstance(held, dict) and held.get("fragments")
        },
        description=str(identity.get("description", "")).strip(),
        tags=_parse_tags(identity.get("tags", ()), path),
        manifests=_parse_manifests(identity.get("manifests", ()), path),
        ci_cache=ci_cache,
        store_read=store_read,
        store_write=store_write,
    )
    _META_CACHE[key] = found
    return found


_JOBS_CACHE: dict[tuple[str, str, Path, str], tuple[JobContribution, ...]] = {}


def job_declarations(extension: str, package: str) -> tuple[JobContribution, ...]:
    """Read ``[ci.jobs.*]`` contributions without opening referenced ``.py`` files."""
    path = declaration_file(package)
    if path is None:
        return ()
    text = _text(path)
    key = (extension, package, path, text)
    found = _JOBS_CACHE.get(key)
    if found is not None:
        return found
    data = _parsed(path, text)
    reader = _Reader(extension, package, path, verify_symbols=False)
    from livery.workshop._categories import known_categories

    own_categories = {str(name) for name in data.get("categories", ())}
    for sub in data.get("for", {}).values():
        if isinstance(sub, dict):
            own_categories.update(str(name) for name in sub.get("categories", ()))
    reader.categories = set(known_categories()) | own_categories
    reader.variants = frozenset(str(name) for name in data.get("variants", {}))
    triggers = reader.ci_triggers(data, ())
    extra_triggers = {item.trigger.name: item.trigger for item in triggers}
    jobs: list[JobContribution] = []
    for trigger, named in data.get("ci", {}).get("jobs", {}).items():
        for name, entry in named.items():
            jobs.append(
                reader.job(
                    str(trigger),
                    str(name),
                    entry,
                    ("ci", "jobs"),
                    earlier=tuple(jobs),
                    extra_triggers=extra_triggers,
                )
            )
    result = tuple(jobs)
    _JOBS_CACHE[key] = result
    return result


@dataclass(frozen=True)
class QueryAnswers:
    """One extension's parsed answers for a single query (top-level and ``[for.*]``)."""

    queries: Mapping[str, Reference | DeclaredValue | EcosystemQueryAnswer]
    target_queries: Mapping[
        str, Mapping[str, Reference | DeclaredValue | EcosystemQueryAnswer]
    ]


_QUERY_ANSWERS_CACHE: dict[
    tuple[str, str, Path, str, str, frozenset[str]], QueryAnswers
] = {}


def query_answers_for(
    extension: str,
    package: str,
    query_name: str,
    spec: QuerySpec,
) -> QueryAnswers | None:
    """Read *extension*'s answers to *query_name* without AST-parsing ``.py`` files."""
    from livery.workshop._contract_keys import shown
    from livery.workshop._extensions import ships_declaration

    path = declaration_file(package)
    if path is None:
        return None
    text = _text(path)
    data = _parsed(path, text)
    raw_for = data.get("for")
    readable = (
        frozenset(str(target) for target in raw_for if ships_declaration(str(target)))
        if isinstance(raw_for, dict)
        else frozenset()
    )
    key = (extension, package, path, text, query_name, readable)
    found = _QUERY_ANSWERS_CACHE.get(key)
    if found is not None:
        return found

    top_queries = data.get("queries")
    top_entry = top_queries.get(query_name) if isinstance(top_queries, dict) else None
    has_top = top_entry is not None and (
        not _declares_query(top_entry)
        or (isinstance(top_entry, dict) and "answer" in top_entry)
    )
    eco_tbl = data.get("ecosystem")
    eco_actions = (
        tuple(str(a).strip() for a in eco_tbl.get("actions", ()))
        if isinstance(eco_tbl, dict) and isinstance(eco_tbl.get("actions"), list)
        else ()
    )
    has_eco = (
        not has_top
        and isinstance(eco_tbl, dict)
        and bool(str(eco_tbl.get("action", "") or "").strip())
        and any(
            _ECOSYSTEM_ACTION_TO_QUERY.get(act) == query_name for act in eco_actions
        )
    )
    for_hits: list[tuple[str, object]] = []
    if isinstance(raw_for, dict):
        for target, table in raw_for.items():
            tname = str(target)
            if tname not in readable or not isinstance(table, dict):
                continue
            sub_queries = table.get("queries")
            if isinstance(sub_queries, dict) and query_name in sub_queries:
                for_hits.append((tname, sub_queries[query_name]))

    if not has_top and not has_eco and not for_hits:
        empty = QueryAnswers(queries={}, target_queries={})
        _QUERY_ANSWERS_CACHE[key] = empty
        return empty

    reader = _Reader(extension, package, path, verify_symbols=False)
    reader.query_specs = {query_name: spec}
    reader.query_specs_stage = 2
    top_parsed: dict[str, Reference | DeclaredValue | EcosystemQueryAnswer] = {}
    if has_top and isinstance(top_queries, dict):
        raw_top = top_queries[query_name]
        if _declares_query(raw_top) and isinstance(raw_top, dict):
            top_parsed[query_name] = reader.reference(
                raw_top["answer"], ("queries", query_name, "answer")
            )
        else:
            top_parsed[query_name] = reader.query(query_name, raw_top, ())
    elif has_eco and isinstance(eco_tbl, dict):
        from livery.workshop._sdk_host import EcosystemQueryAnswer

        eco_ref = reader.reference(eco_tbl["action"], ("ecosystem", "action"))
        top_parsed[query_name] = EcosystemQueryAnswer(action=eco_ref, query=query_name)
    target_parsed: dict[
        str, dict[str, Reference | DeclaredValue | EcosystemQueryAnswer]
    ] = {}
    for tname, raw_val in for_hits:
        if _declares_query(raw_val):
            raise reader.refuse(
                ("for", tname, "queries", query_name),
                "declares a query, and a [for] table only answers one; declare"
                f" it at the top level, [{shown(('queries', query_name))}]",
            )
        target_parsed[tname] = {
            query_name: reader.query(query_name, raw_val, ("for", tname))
        }
    result = QueryAnswers(queries=top_parsed, target_queries=target_parsed)
    _QUERY_ANSWERS_CACHE[key] = result
    return result


@dataclass(frozen=True)
class CompositionMeta:
    """Pure-TOML composition summary of an extension (no source-file AST scans)."""

    top_step_phases: frozenset[str]
    top_step_extensions: tuple[str, ...]
    top_fragment_extensions: frozenset[str]
    top_step_count: int
    for_steps: tuple[tuple[str, bool, tuple[str, ...], frozenset[str]], ...]
    answered_queries: frozenset[str]
    has_categories: bool
    for_targets: frozenset[str]


_COMPOSITION_META_CACHE: dict[
    tuple[str, str, Path, str, frozenset[str]], CompositionMeta
] = {}


def _step_ext_names(entry: dict[str, Any]) -> tuple[tuple[str, ...], frozenset[str]]:
    raw_exts = entry.get("extensions", ())
    step_exts = (
        tuple(str(name) for name in raw_exts) if isinstance(raw_exts, list) else ()
    )
    frag_exts: set[str] = set()
    raw_frags = entry.get("fragments")
    if isinstance(raw_frags, dict):
        for value in raw_frags.values():
            if isinstance(value, dict):
                f_exts = value.get("extensions", ())
                if isinstance(f_exts, list):
                    frag_exts.update(str(name) for name in f_exts)
    return step_exts, frozenset(frag_exts)


def composition_meta(extension: str, package: str) -> CompositionMeta | None:
    """Read composition metadata of *extension* without opening ``.py`` files."""
    from livery.workshop._contract_keys import judge
    from livery.workshop._extensions import ships_declaration

    path = declaration_file(package)
    if path is None:
        return None
    text = _text(path)
    data = _parsed(path, text)
    raw_for = data.get("for")
    readable = (
        frozenset(str(target) for target in raw_for if ships_declaration(str(target)))
        if isinstance(raw_for, dict)
        else frozenset()
    )
    key = (extension, package, path, text, readable)
    found = _COMPOSITION_META_CACHE.get(key)
    if found is not None:
        return found
    problems = judge(data, contract="extension", where=str(path), listed=None)
    if problems:
        raise DeclarationError(
            f"{path}:\n" + "\n".join(f"  {line}" for line in problems)
        )

    top_step_phases: set[str] = set()
    top_step_extensions: dict[str, None] = {}
    top_fragment_extensions: set[str] = set()
    top_step_count = 0
    raw_phases = data.get("phases")
    if isinstance(raw_phases, dict):
        for phase, table in raw_phases.items():
            if not isinstance(table, dict):
                continue
            named = _step_tables(table)
            if not named:
                continue
            top_step_phases.add(str(phase))
            for entry in named.values():
                top_step_count += 1
                step_exts, frag_exts = _step_ext_names(entry)
                top_step_extensions.update(dict.fromkeys(step_exts))
                top_fragment_extensions.update(frag_exts)

    answered_queries: set[str] = set()
    raw_queries = data.get("queries")
    if isinstance(raw_queries, dict):
        for qname, val in raw_queries.items():
            if not _declares_query(val) or (isinstance(val, dict) and "answer" in val):
                answered_queries.add(str(qname))
    raw_eco = data.get("ecosystem")
    if isinstance(raw_eco, dict) and isinstance(raw_eco.get("actions"), list):
        for act in raw_eco["actions"]:
            mapped_q = _ECOSYSTEM_ACTION_TO_QUERY.get(str(act).strip())
            if mapped_q:
                answered_queries.add(mapped_q)

    has_categories = bool(data.get("categories"))
    for_steps: list[tuple[str, bool, tuple[str, ...], frozenset[str]]] = []
    if isinstance(raw_for, dict):
        for target, sub in raw_for.items():
            tname = str(target)
            if tname not in readable or not isinstance(sub, dict):
                continue
            if sub.get("categories"):
                has_categories = True
            sub_queries = sub.get("queries")
            if isinstance(sub_queries, dict):
                for qname, val in sub_queries.items():
                    if not _declares_query(val):
                        answered_queries.add(str(qname))
            sub_phases = sub.get("phases")
            if isinstance(sub_phases, dict):
                for phase, table in sub_phases.items():
                    if not isinstance(table, dict):
                        continue
                    for entry in _step_tables(table).values():
                        step_exts, frag_exts = _step_ext_names(entry)
                        for_steps.append(
                            (
                                str(phase),
                                entry.get("isolated") is True,
                                step_exts,
                                frag_exts,
                            )
                        )

    result = CompositionMeta(
        top_step_phases=frozenset(top_step_phases),
        top_step_extensions=tuple(top_step_extensions),
        top_fragment_extensions=frozenset(top_fragment_extensions),
        top_step_count=top_step_count,
        for_steps=tuple(for_steps),
        answered_queries=frozenset(answered_queries),
        has_categories=has_categories,
        for_targets=readable,
    )
    _COMPOSITION_META_CACHE[key] = result
    return result


_STAT_READ_CACHE: dict[
    tuple[
        str,
        str,
        Path,
        int,
        int,
        tuple[int, str],
        frozenset[str] | None,
    ],
    tuple[bool, str, Declaration],
] = {}


def read(
    extension: str,
    package: str,
    *,
    within: frozenset[str] | None = None,
) -> Declaration | None:
    """*extension*'s declaration, from the file beside *package*; None without one.

    A ``[for.<target>]`` table is read while an installed distribution
    ships the target's declaration, since its steps and answers name
    what the target declares; until then it adds nothing. Judged once
    per content and per set of targets read: the result is kept by the
    file's text and those targets.

    Raises:
        DeclarationError: when the file does not parse, a key is unknown
            or of the wrong type, or a reference does not resolve.
    """
    from livery.workshop._extensions import _ships_cache_token, ships_declaration

    if not _CACHE and _STAT_READ_CACHE:
        _STAT_READ_CACHE.clear()

    found_dir = directory(package)
    if found_dir is None:
        return None
    path = found_dir / FILE
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None

    ships_token = _ships_cache_token()
    stat_key: (
        tuple[
            str,
            str,
            Path,
            int,
            int,
            tuple[int, str],
            frozenset[str] | None,
        ]
        | None
    ) = None
    text: str | None = None
    read_started_ns = time.time_ns()
    if ships_token is not None:
        stat_key = (
            extension,
            package,
            path,
            st.st_mtime_ns,
            st.st_size,
            ships_token,
            within,
        )
        cached = _STAT_READ_CACHE.get(stat_key)
        if cached is not None:
            cached_racy, cached_text, cached_decl = cached
            if not cached_racy:
                return cached_decl
            read_started_ns = time.time_ns()
            text = path.read_text("utf-8")
            if text == cached_text:
                if (read_started_ns - st.st_mtime_ns) >= _RACY_MTIME_WINDOW_NS:
                    _STAT_READ_CACHE[stat_key] = (False, cached_text, cached_decl)
                return cached_decl

    if text is None:
        read_started_ns = time.time_ns()
        text = path.read_text("utf-8")
    readable = frozenset(
        str(target)
        for target in _parsed(path, text).get("for", {})
        if ships_declaration(str(target))
    )
    key = (extension, package, path, text, readable)
    found = _CACHE.get(key)
    if found is None or within is not None:
        found = _read(extension, package, path, text, readable, within=within)
        if within is None:
            _CACHE[key] = found
    if stat_key is not None:
        if within is None and not _CACHE:
            _CACHE[key] = found
        is_racy = (read_started_ns - st.st_mtime_ns) < _RACY_MTIME_WINDOW_NS
        _STAT_READ_CACHE[stat_key] = (is_racy, text, found)
    return found


def _read(
    extension: str,
    package: str,
    path: Path,
    text: str,
    readable: frozenset[str],
    *,
    within: frozenset[str] | None = None,
) -> Declaration:
    from livery.workshop._contract_keys import judge

    data = _parsed(path, text)
    reader = _Reader(extension, package, path)
    problems = judge(data, contract="extension", where=str(path), listed=None)
    if problems:
        raise DeclarationError(
            f"{path}:\n" + "\n".join(f"  {line}" for line in problems)
        )
    reader.shipped_for(data)
    from livery.workshop import _phases, _queries

    own = phase_specs_of(data, path, extension=extension)
    identity = data.get("extension", {})
    direct_scope = frozenset(
        (
            extension,
            *(str(name) for name in identity.get("requires", ())),
        )
    )
    scoped_within = (within | direct_scope) if within is not None else direct_scope
    reader.own_phases = own
    reader.direct_scope = scoped_within
    reader.target_scope = readable
    if own:
        reader.specs = _known_phases(own, path, within=scoped_within)
        reader.specs_stage = 1
    else:
        reader.specs = dict(_phases.base_phases())
        reader.specs_stage = 0
    own_queries = query_specs_of(data, path, extension=extension, package=package)
    reader.own_queries = own_queries
    if own_queries:
        reader.query_specs = _known_queries(own_queries, path, within=scoped_within)
        reader.query_specs_stage = 1
    else:
        reader.query_specs = dict(_queries.base_queries())
        reader.query_specs_stage = 0
    from livery.workshop._categories import known_categories

    own_categories = {str(name) for name in data.get("categories", ())}
    for sub in data.get("for", {}).values():
        if isinstance(sub, dict):
            own_categories.update(str(name) for name in sub.get("categories", ()))
    reader.categories = set(known_categories()) | own_categories
    reader.variants = frozenset(str(name) for name in data.get("variants", {}))
    identity = data.get("extension", {})
    phases = reader.steps(data, ())
    additions = reader.additions(data, (), steps=phases)
    # A [for.<target>] table names the phases and queries the target
    # declares, so it is read while an installed distribution ships the
    # target's declaration; until then it adds nothing.
    held = {
        str(target): table
        for target, table in data.get("for", {}).items()
        if str(target) in readable
    }
    targets = {
        target: reader.additions(table, ("for", target))
        for target, table in held.items()
    }
    contract_keys_of(data, path)  # judged here as well, so a mount names it
    templates = template_specs_of(data, path, extension=extension, package=package)
    store_read, store_write = _parse_capabilities(data, path)
    eco_action, eco_actions = _parse_ecosystem(data, reader=reader)
    queries = reader.answers(data, ())
    if eco_action is not None:
        from livery.workshop._sdk_host import EcosystemQueryAnswer

        for act in eco_actions:
            mapped_q = _ECOSYSTEM_ACTION_TO_QUERY.get(act)
            if mapped_q and mapped_q not in queries:
                queries[mapped_q] = EcosystemQueryAnswer(
                    action=eco_action, query=mapped_q
                )
    answered = {
        target: reader.answers(table, ("for", target)) for target, table in held.items()
    }
    if "executables" in queries and not phases.get("run"):
        raise reader.refuse(
            ("queries", "executables"),
            "names the executables fm run starts, and no [phases.run.<step>] starts"
            " them; add a step to the run phase",
        )
    from livery.workshop._governance import parse_governance

    try:
        governance = parse_governance(
            data.get("governance"), where=f"{path}: governance"
        )
        for target, table in held.items():
            if "governance" in table:
                parse_governance(
                    table.get("governance"),
                    where=f"{path}: for.{target}.governance",
                )
    except ValueError as error:
        raise DeclarationError(str(error)) from error
    return Declaration(
        extension,
        package,
        path,
        description=str(identity.get("description", "")).strip(),
        tags=_parse_tags(identity.get("tags", ()), path),
        manifests=_parse_manifests(identity.get("manifests", ()), path),
        api_version=int(identity.get("api-version", API_VERSION)),
        plugin=str(identity.get("plugin", "")),
        requires=tuple(str(name) for name in identity.get("requires", ())),
        dormant_until=str(identity.get("dormant-until", "")),
        tools=tuple(str(text) for text in data.get("toolroom", {}).get("requires", ())),
        tools_when=str(data.get("toolroom", {}).get("when", "")).strip(),
        additions=additions,
        targets=targets,
        target_tables={
            str(target): dict(table) for target, table in data.get("for", {}).items()
        },
        tables={
            key: value for key, value in data.items() if key not in ("extension", "for")
        },
        fragments=tuple(
            reader.output(str(target), table)
            for target, table in data.get("fragments", {}).items()
        ),
        target_fragments={
            str(target): tuple(
                reader.output(str(written), table, ("for", str(target)))
                for written, table in held["fragments"].items()
            )
            for target, held in data.get("for", {}).items()
            if held.get("fragments")
        },
        target_tools={
            str(target): tuple(str(text) for text in held["toolroom"]["requires"])
            for target, held in data.get("for", {}).items()
            if held.get("toolroom", {}).get("requires")
        },
        target_tools_when={
            str(target): str(held["toolroom"]["when"]).strip()
            for target, held in data.get("for", {}).items()
            if str(held.get("toolroom", {}).get("when", "")).strip()
        },
        phase_specs=own,
        phases=phases,
        query_specs=own_queries,
        queries=queries,
        target_queries={target: found for target, found in answered.items() if found},
        categories=tuple(
            (str(category), tuple(str(pattern) for pattern in patterns))
            for category, patterns in data.get("categories", {}).items()
        ),
        templates=templates,
        env=reader.variables(
            data, ci_cache=(ci_cache := _parse_ci_cache(data, reader=reader))
        ),
        governance=governance,
        platform_neutral=bool(data.get("ci", {}).get("platform-neutral", False)),
        ci_cache=ci_cache,
        store_read=store_read,
        store_write=store_write,
        ecosystem_action=eco_action,
        ecosystem_actions=eco_actions,
    )


class _Reader:
    """Build what one declaration file declares, refusing what does not resolve."""

    def __init__(
        self,
        extension: str,
        package: str,
        path: Path,
        *,
        verify_symbols: bool = True,
    ) -> None:
        self.extension = extension
        self.package = package
        self.path = path
        self.verify_symbols = verify_symbols
        #: The declared phases a table of this file may name: every
        #: installed declaration's and this file's own.
        self.specs: dict[str, PhaseSpec] = {}
        #: The declared queries an answer in this file may name, the
        #: same way.
        self.query_specs: dict[str, QuerySpec] = {}
        self.own_phases: dict[str, PhaseSpec] = {}
        self.own_queries: dict[str, QuerySpec] = {}
        self.direct_scope: frozenset[str] = frozenset()
        self.target_scope: frozenset[str] = frozenset()
        self.specs_stage: int = 0
        self.query_specs_stage: int = 0
        #: The category names an inputs entry in this file may name.
        self.categories: set[str] = set()
        #: The dimensions this file's ``[variants]`` table declares.
        self.variants: frozenset[str] = frozenset()

    def refuse(self, where: tuple[str, ...], text: str) -> DeclarationError:
        from livery.workshop._contract_keys import shown

        return DeclarationError(f"{self.path}: {shown(where)} {text}")

    def spec(self, name: str, prefix: tuple[str, ...]) -> PhaseSpec:
        """The declared phase *name* a ``[phases.<name>]`` table names.

        Refuses one no declaration names, naming the declared ones and
        the nearest spelling.
        """
        found = self.specs.get(name)
        if found is None and self.specs_stage < 1 and self.direct_scope:
            self.specs = _known_phases(
                self.own_phases, self.path, within=self.direct_scope
            )
            self.specs_stage = 1
            found = self.specs.get(name)
        if found is None and self.specs_stage < 2:
            hint_scope = self.direct_scope | self.target_scope
            if len(prefix) >= 2 and prefix[0] == "for":
                hint_scope |= {prefix[1]}
            owner = name.partition(".")[0]
            if owner:
                hint_scope |= {owner}
            if hint_scope != self.direct_scope:
                self.specs = _known_phases(
                    self.own_phases, self.path, within=hint_scope
                )
                found = self.specs.get(name)
        if found is None and self.specs_stage < 2:
            self.specs = _known_phases(self.own_phases, self.path)
            self.specs_stage = 2
            found = self.specs.get(name)
        if found is None:
            near = difflib.get_close_matches(name, list(self.specs), n=1)
            hint = f"; did you mean {near[0]!r}?" if near else ""
            raise self.refuse(
                (*prefix, "phases", name),
                f"names no phase; the phases are {', '.join(self.specs)}{hint}",
            )
        return found

    def additions(
        self,
        data: dict[str, Any],
        prefix: tuple[str, ...],
        *,
        steps: Mapping[str, tuple[StepRecord, ...]] | None = None,
    ) -> Additions:
        """What *data* adds: the gate phases' steps and jobs.

        The steps are those of the workspace-level phases among
        *steps*, read from *data* when none are given, and those of the
        gated package-level phases: the gate builds each package on the
        build phase's tree side, so a build step serving that side
        registers. A package-level phase the gate does not run, the
        release's stamp or publish, runs its steps through the walk of
        a package's phase and registers none. A step serving a phase's
        isolated side alone registers nothing either: the gate runs the
        tree side, and the release train runs that step through the
        walk of the package's phase.
        """
        from livery.workshop._phases import WORKSPACE_LEVEL

        found = steps if steps is not None else self.steps(data, prefix)
        registered = [
            record
            for phase, records in found.items()
            if self.specs[phase].level == WORKSPACE_LEVEL or self.specs[phase].gated
            for record in records
            if record.isolated is not True
        ]
        triggers = self.ci_triggers(data, prefix)
        credentials, cred_oidc = self.ci_credentials(data, prefix)
        oidc = (*cred_oidc, *self.ci_oidc(data, prefix))
        hosts = self.ci_hosts(data, prefix)
        registries = registry_specs_of(data, self.path) if not prefix else ()
        dest_kinds, dest_providers = (
            destination_specs_of(data, self.path, extension=self.extension)
            if not prefix
            else ((), ())
        )
        extra_triggers = {item.trigger.name: item.trigger for item in triggers}
        jobs: list[JobContribution] = []
        for trigger, named in data.get("ci", {}).get("jobs", {}).items():
            for name, entry in named.items():
                jobs.append(
                    self.job(
                        str(trigger),
                        str(name),
                        entry,
                        (*prefix, "ci", "jobs"),
                        earlier=tuple(jobs),
                        extra_triggers=extra_triggers,
                    )
                )
        return Additions(
            tuple(registered),
            tuple(jobs),
            triggers=triggers,
            credentials=credentials,
            oidc=oidc,
            hosts=hosts,
            registries=registries,
            destination_kinds=dest_kinds,
            destination_providers=dest_providers,
        )

    def ci_triggers(
        self, data: dict[str, Any], prefix: tuple[str, ...]
    ) -> tuple[TriggerContribution, ...]:
        """Parse ``[ci.triggers.<name>]`` declarations."""
        from livery.ci import ConcurrencySpec, WorkflowRunFilter
        from livery.workshop._triggers import (
            DECLARED,
            EVENT_NAMES,
            TRIGGER_NAME,
            Trigger,
            TriggerContribution,
        )

        builtin = {item.name for item in DECLARED}
        found: list[TriggerContribution] = []
        for name, table in data.get("ci", {}).get("triggers", {}).items():
            trig_name = str(name)
            where = (*prefix, "ci", "triggers", trig_name)
            if trig_name in builtin:
                raise self.refuse(
                    where,
                    f"{trig_name!r} is a builtin trigger and cannot be redeclared",
                )
            if not TRIGGER_NAME.match(trig_name):
                raise self.refuse(
                    where,
                    f"{trig_name!r} is not a valid trigger name"
                    " (lowercase letters, digits, dashes)",
                )
            events = tuple(str(e) for e in table.get("events", ()))
            if not events:
                raise self.refuse((*where, "events"), "must list at least one event")
            for event in events:
                if event not in EVENT_NAMES:
                    raise self.refuse(
                        (*where, "events"),
                        f"unknown event {event!r}; use one of {', '.join(EVENT_NAMES)}",
                    )
            wf_run: WorkflowRunFilter | None = None
            raw_wf_run = table.get("workflow-run")
            if isinstance(raw_wf_run, dict):
                wf_names = tuple(str(w) for w in raw_wf_run.get("workflows", ()))
                if not wf_names:
                    raise self.refuse(
                        (*where, "workflow-run", "workflows"),
                        "must name at least one upstream workflow",
                    )
                wf_types = tuple(
                    str(t)
                    for t in (
                        raw_wf_run.get("activities")
                        or raw_wf_run.get("types")
                        or ("completed",)
                    )
                )
                wf_branches = tuple(str(b) for b in raw_wf_run.get("branches", ()))
                wf_run = WorkflowRunFilter(
                    workflows=wf_names, types=wf_types, branches=wf_branches
                )
            if "workflow_run" in events and wf_run is None:
                raise self.refuse(
                    (*where, "workflow-run"),
                    "events includes 'workflow_run' but no [workflow-run]"
                    " filter is declared",
                )
            push_paths = tuple(
                str(p).strip() for p in table.get("push-paths", ()) if str(p).strip()
            )
            if push_paths and "push" not in events:
                raise self.refuse(
                    (*where, "push-paths"),
                    "push-paths requires 'push' in events",
                )
            concurrency: ConcurrencySpec | None = None
            raw_conc = table.get("concurrency")
            if isinstance(raw_conc, dict):
                group_name = str(raw_conc.get("group", "")).strip()
                if not group_name:
                    raise self.refuse(
                        (*where, "concurrency", "group"), "must be a non-empty string"
                    )
                concurrency = ConcurrencySpec(
                    group=group_name,
                    cancel_in_progress=bool(raw_conc.get("cancel-in-progress", False)),
                )
            pr_types = tuple(
                str(t)
                for t in (
                    table.get("pull-request-types")
                    or ("opened", "synchronize", "reopened")
                )
            )
            trust: TrustLevel = "untrusted" if "pull_request" in events else "trusted"
            trigger = Trigger(
                trig_name,
                str(table.get("workflow", f"{trig_name}.yml")),
                events,
                cron=str(table.get("cron", "")),
                trust=trust,
                workflow_run=wf_run,
                pull_request_types=pr_types,
                push_paths=push_paths,
                concurrency=concurrency,
                inputs=self._trigger_inputs(table, events, where),
                note=str(table.get("note", "")),
            )
            found.append(TriggerContribution(trigger, extension=self.extension))
        return tuple(found)

    def _trigger_inputs(
        self, table: dict[str, Any], events: tuple[str, ...], where: tuple[str, ...]
    ) -> tuple[Input, ...]:
        """Parse ``[ci.triggers.<name>.inputs.<input>]`` declarations."""
        from livery.workshop._triggers import INPUT_NAME, Input

        declared = table.get("inputs", {})
        if declared and "workflow_dispatch" not in events:
            raise self.refuse(
                (*where, "inputs"), "inputs requires 'workflow_dispatch' in events"
            )
        found: list[Input] = []
        for name, item in declared.items():
            if not INPUT_NAME.match(name):
                raise self.refuse(
                    (*where, "inputs", name),
                    f"{name!r} is not a valid input name: use one word of lower-case"
                    " letters and digits, and not one that entries already read, such"
                    " as os",
                )
            found.append(
                Input(
                    name,
                    str(item.get("description", "")),
                    required=bool(item.get("required", False)),
                    default=str(item.get("default", "")),
                )
            )
        return tuple(found)

    def _minutes(self, entry: dict[str, Any], where: tuple[str, ...]) -> int:
        """A job's own time limit, ``0`` for none."""
        minutes = int(entry.get("timeout-minutes", 0))
        if "timeout-minutes" in entry and minutes < 1:
            raise self.refuse(
                (*where, "timeout-minutes"), "must be a positive number of minutes"
            )
        return minutes

    def ci_credentials(
        self, data: dict[str, Any], prefix: tuple[str, ...]
    ) -> tuple[tuple[WorkshopCredentialSpec, ...], tuple[WorkshopOidcAudience, ...]]:
        """Parse ``[credentials.<name>]`` declarations."""
        from livery.workshop._triggers import (
            ACCESS_LEVELS,
            WorkshopCredentialSpec,
            WorkshopOidcAudience,
        )

        creds: list[WorkshopCredentialSpec] = []
        oidcs: list[WorkshopOidcAudience] = []
        for name, table in data.get("credentials", {}).items():
            cred_name = str(name)
            where = (*prefix, "credentials", cred_name)
            access = str(table.get("access", "write"))
            if access not in ACCESS_LEVELS:
                raise self.refuse(
                    (*where, "access"),
                    f"access {access!r} must be one of {', '.join(ACCESS_LEVELS)}",
                )
            if access == "minimal":
                raise self.refuse(
                    (*where, "access"),
                    "credentials cannot bind to 'minimal' access;"
                    " use 'write' or 'admin'",
                )
            creds.append(
                WorkshopCredentialSpec(
                    name=cred_name,
                    access=cast("AccessLevel", access),
                    reads_as=str(table.get("reads-as", "")),
                    secret=str(table.get("secret", "")),
                    optional=bool(table.get("optional", False)),
                    doc=str(table.get("doc", "")),
                    create=str(table.get("create", "")),
                    extension=self.extension,
                )
            )
            audience = str(table.get("audience", "")).strip()
            oidc_var = str(table.get("oidc-reads-as", "")).strip()
            if audience:
                if not oidc_var:
                    raise self.refuse(
                        (*where, "oidc-reads-as"),
                        "must name the environment variable when audience is set",
                    )
                oidcs.append(
                    WorkshopOidcAudience(
                        audience=audience,
                        reads_as=oidc_var,
                        extension=self.extension,
                    )
                )
        return tuple(creds), tuple(oidcs)

    def ci_oidc(
        self, data: dict[str, Any], prefix: tuple[str, ...]
    ) -> tuple[WorkshopOidcAudience, ...]:
        """Parse ``[ci.oidc.<name>]`` declarations."""
        from livery.workshop._triggers import WorkshopOidcAudience

        oidcs: list[WorkshopOidcAudience] = []
        for name, table in data.get("ci", {}).get("oidc", {}).items():
            where = (*prefix, "ci", "oidc", str(name))
            audience = str(table.get("audience", "")).strip()
            reads_as = str(table.get("reads-as", "")).strip()
            if not audience:
                raise self.refuse((*where, "audience"), "must be a non-empty string")
            if not reads_as:
                raise self.refuse((*where, "reads-as"), "must be a non-empty string")
            oidcs.append(
                WorkshopOidcAudience(
                    audience=audience, reads_as=reads_as, extension=self.extension
                )
            )
        return tuple(oidcs)

    def ci_hosts(
        self, data: dict[str, Any], prefix: tuple[str, ...]
    ) -> tuple[HostContribution, ...]:
        """Parse ``[ci.hosts.<host>.<access>]`` declarations."""
        from livery.ci import DEFAULT_BACKENDS
        from livery.workshop._triggers import (
            ACCESS_LEVELS,
            HostContribution,
            HostStepSpec,
        )

        valid_hosts = set(DEFAULT_BACKENDS.values())
        found: list[HostContribution] = []
        for host_name, by_access in data.get("ci", {}).get("hosts", {}).items():
            host = str(host_name)
            if host not in valid_hosts:
                allowed_hosts = ", ".join(sorted(valid_hosts))
                raise self.refuse(
                    (*prefix, "ci", "hosts", host),
                    f"unknown CI host {host!r}; use one of {allowed_hosts}",
                )
            for access_name, table in by_access.items():
                access = str(access_name)
                where = (*prefix, "ci", "hosts", host, access)
                if access not in ACCESS_LEVELS:
                    allowed_access = ", ".join(ACCESS_LEVELS)
                    raise self.refuse(
                        where,
                        f"unknown access {access!r}; use one of {allowed_access}",
                    )
                raw_perms = table.get("permissions") or {}
                perms = tuple((str(k), str(v)) for k, v in raw_perms.items())
                steps: list[HostStepSpec] = []
                for step_tbl in table.get("steps") or ():
                    raw_with = step_tbl.get("with") or {}
                    raw_env = step_tbl.get("env") or {}
                    steps.append(
                        HostStepSpec(
                            step_id=str(step_tbl.get("id", "")),
                            name=str(step_tbl.get("name", "")),
                            uses=str(step_tbl.get("uses", "")),
                            run=str(step_tbl.get("run", "")),
                            if_condition=str(step_tbl.get("if", "")),
                            with_inputs=tuple(
                                (str(k), str(v)) for k, v in raw_with.items()
                            ),
                            env=tuple((str(k), str(v)) for k, v in raw_env.items()),
                        )
                    )
                found.append(
                    HostContribution(
                        host=cast("CIHostKind", host),
                        access=access,
                        permissions=perms,
                        steps=tuple(steps),
                        extension=self.extension,
                    )
                )
        return tuple(found)

    def job(
        self,
        trigger: str,
        name: str,
        entry: dict[str, Any],
        prefix: tuple[str, ...],
        *,
        earlier: tuple[JobContribution, ...] = (),
        extra_triggers: dict[str, Any] | None = None,
    ) -> JobContribution:
        """The job *entry* adds to *trigger*, its functions resolved."""
        from livery.ci import DEFAULT_BACKENDS, ConcurrencySpec
        from livery.workshop._triggers import (
            ACCESS_LEVELS,
            DECLARED,
            Entry,
            HostContribution,
            HostStepSpec,
            Job,
            JobContribution,
            WorkshopOidcAudience,
            contributed_jobs,
            judges_refusal,
            trigger_has_job,
            verify_access,
        )

        where = (*prefix, trigger, name)
        known_triggers = {declared.name: declared for declared in DECLARED}
        if extra_triggers:
            known_triggers.update(extra_triggers)
        if trigger not in known_triggers:
            raise self.refuse(
                where,
                f"names the trigger {trigger!r}, which is not builtin; a job joins"
                f" one of {', '.join(known_triggers)}",
            )
        target_trigger = known_triggers[trigger]
        lineage = (trigger, target_trigger.inherits)
        joins = trigger_has_job(trigger, name, exclude_extension=self.extension) or any(
            item.trigger in lineage and item.job.name == name for item in earlier
        )
        if "judges" in entry and (why := judges_refusal(trigger, name)):
            raise self.refuse((*where, "judges"), why)
        if joins and entry.get("gates"):
            raise self.refuse(
                (*where, "gates"),
                f"joins the {trigger} trigger's {name} job and gates; a join adds"
                " entries and plumbing, and the verdict's needs stay the job's own",
            )
        own = {job.name for job in target_trigger.jobs}
        own |= {item.job.name for item in contributed_jobs(trigger)}
        own |= {
            item.job.name
            for item in earlier
            if item.trigger == trigger and not item.job.joins
        }
        if joins and "needs" in entry and name not in own:
            parent = target_trigger.inherits
            raise self.refuse(
                (*where, "needs"),
                f"joins the {name} job the {trigger} trigger inherits from the"
                f" {parent} trigger; that job waits for the {parent} trigger's jobs"
                " alone, so a join of it names no needs",
            )
        raw_access = str(entry.get("access", "minimal"))
        if raw_access not in ACCESS_LEVELS:
            raise self.refuse(
                (*where, "access"),
                f"access {raw_access!r} must be one of {', '.join(ACCESS_LEVELS)}",
            )
        oidc_list: list[OidcAudience] = []
        for oidc_tbl in entry.get("oidc") or ():
            oidc_list.append(
                WorkshopOidcAudience(
                    audience=str(oidc_tbl.get("audience", "")),
                    reads_as=str(oidc_tbl.get("reads-as", "")),
                    extension=self.extension,
                )
            )
        try:
            access = verify_access(
                trigger,
                raw_access,
                where=".".join(where),
                trust=target_trigger.trust,
                has_oidc=bool(oidc_list),
            )
        except Exception as err:
            raise self.refuse((*where, "access"), str(err)) from err

        valid_hosts = set(DEFAULT_BACKENDS.values())
        hosts_raw = tuple(str(h) for h in entry.get("hosts", ()))
        for host in hosts_raw:
            if host not in valid_hosts:
                allowed_hosts = ", ".join(sorted(valid_hosts))
                raise self.refuse(
                    (*where, "hosts"),
                    f"unknown CI host {host!r}; use one of {allowed_hosts}",
                )
        concurrency: ConcurrencySpec | None = None
        raw_conc = entry.get("concurrency")
        if isinstance(raw_conc, dict):
            group_name = str(raw_conc.get("group", "")).strip()
            if not group_name:
                raise self.refuse(
                    (*where, "concurrency", "group"), "must be a non-empty string"
                )
            concurrency = ConcurrencySpec(
                group=group_name,
                cancel_in_progress=bool(raw_conc.get("cancel-in-progress", False)),
            )

        per_host: list[HostContribution] = []
        raw_per_host = entry.get("per-host")
        if isinstance(raw_per_host, dict):
            for host_name, htbl in raw_per_host.items():
                host_str = str(host_name)
                if host_str == "github-actions":
                    host_kind: CIHostKind = "github-actions"
                elif host_str == "gitlab-ci":
                    host_kind = "gitlab-ci"
                elif host_str == "gitea-actions":
                    host_kind = "gitea-actions"
                else:
                    allowed_hosts = ", ".join(sorted(valid_hosts))
                    raise self.refuse(
                        (*where, "per-host", host_str),
                        f"unknown CI host {host_str!r}; use one of {allowed_hosts}",
                    )
                raw_perms = htbl.get("permissions") or {}
                perms = tuple((str(k), str(v)) for k, v in raw_perms.items())
                h_steps: list[HostStepSpec] = []
                for step_tbl in htbl.get("steps") or ():
                    raw_with = step_tbl.get("with") or {}
                    raw_env = step_tbl.get("env") or {}
                    h_steps.append(
                        HostStepSpec(
                            step_id=str(step_tbl.get("id", "")),
                            name=str(step_tbl.get("name", "")),
                            uses=str(step_tbl.get("uses", "")),
                            run=str(step_tbl.get("run", "")),
                            if_condition=str(step_tbl.get("if", "")),
                            with_inputs=tuple(
                                (str(k), str(v)) for k, v in raw_with.items()
                            ),
                            env=tuple((str(k), str(v)) for k, v in raw_env.items()),
                        )
                    )
                art_paths = tuple(str(p) for p in htbl.get("artifact-paths", ()))
                per_host.append(
                    HostContribution(
                        host=host_kind,
                        access=access,
                        permissions=perms,
                        steps=tuple(h_steps),
                        artifact_paths=art_paths,
                        extension=self.extension,
                    )
                )

        labels = (
            self.reference(entry["labels"], (*where, "labels"))
            if "labels" in entry
            else None
        )
        job = Job(
            name,
            matrix="runners" if labels is not None else "",
            labels=labels,
            needs=tuple(str(need) for need in entry.get("needs", ())),
            always=bool(entry.get("always", False)),
            fetch=str(entry.get("fetch", "")),
            access=access,
            token=str(entry.get("token", "")),
            writes=bool(entry.get("writes", False)),
            pushes=bool(entry.get("pushes", False)),
            installs=self.reference(entry["installs"], (*where, "installs"))
            if "installs" in entry
            else None,
            conan_cache=bool(entry.get("conan-cache", False)),
            cache_dir=str(entry.get("cache-dir", "")),
            publishes=str(entry.get("publishes", "")),
            paths=tuple(str(path) for path in entry.get("paths", ())),
            retention_days=int(entry.get("retention-days", 0)),
            runner_input=str(entry.get("runner-input", "")),
            timeout_minutes=self._minutes(entry, where),
            collects=str(entry.get("collects", "")),
            environment=str(entry.get("environment", "")),
            environment_url=str(entry.get("environment-url", "")),
            if_condition=str(entry.get("if", "")),
            host_only=bool(entry.get("host-only", False)),
            deploy=bool(entry.get("deploy", False)),
            when=self.reference(entry["when"], (*where, "when"))
            if "when" in entry
            else None,
            precheck=self.reference(entry["precheck"], (*where, "precheck"))
            if "precheck" in entry
            else None,
            per_host=tuple(per_host),
            isolated=str(entry.get("isolated", "")),
            isolated_args=tuple(str(a) for a in entry.get("isolated-args", ())),
            isolated_package=str(entry.get("isolated-package", "")),
            isolated_with=tuple(
                str(pkg).strip()
                for pkg in entry.get("isolated-with", ())
                if str(pkg).strip()
            ),
            inputs=self.inputs(entry["inputs"], (*where, "inputs"))
            if "inputs" in entry
            else None,
            oidc_audiences=tuple(oidc_list),
            concurrency=concurrency,
            hosts=cast("tuple[CIHostKind, ...]", hosts_raw),
            tools=tuple(str(t) for t in entry.get("tools", ())),
            note=str(entry.get("note", "")),
            joins=joins,
        )

        def _entry(raw: object, *, judges: bool = False) -> Entry:
            parts = str(raw).split()
            return Entry(
                trigger,
                name,
                parts[0] if parts else "",
                tuple(parts[1:]),
                source=self.extension,
                judges=judges,
                access=access,
            )

        return JobContribution(
            trigger,
            job,
            entries=tuple(_entry(task) for task in entry.get("entries", ()))
            + tuple(_entry(task, judges=True) for task in entry.get("judges", ())),
            gates=bool(entry.get("gates", False)),
            extension=self.extension,
        )

    def steps(
        self, data: dict[str, Any], prefix: tuple[str, ...]
    ) -> dict[str, tuple[StepRecord, ...]]:
        """Every step *data*'s ``[phases.<phase>.<step>]`` tables declare, by phase.

        A phase with no step is left out. A step of a package-level
        phase runs over the packages whose set holds the extension.
        """
        found: dict[str, tuple[StepRecord, ...]] = {}
        for phase, table in data.get("phases", {}).items():
            self.spec(str(phase), prefix)
            named = _step_tables(table)
            if not named:
                continue
            found[str(phase)] = tuple(
                self.step(str(phase), step, entry, (*prefix, "phases"))
                for step, entry in named.items()
            )
        return found

    def step(
        self, phase: str, step: str, entry: dict[str, Any], prefix: tuple[str, ...]
    ) -> StepRecord:
        """The step ``[phases.<phase>.<step>]`` declares: a record placing its paths.

        ``main`` is the body: a template, the tool's name as ``tools``
        names it then its arguments, or a reference to its code,
        ``module:function``; ``fix`` and ``safe-fix`` take the body's
        shape. A template narrows by the paths the run reaches when
        ``{paths}`` stands among its words and runs whole without it,
        and takes the words after ``--`` where ``{arguments}`` stands.
        A step in code places neither, so its record says what its code
        does: a workspace step that declares no ``inputs`` narrows by
        the packages the run reaches, which its code asks
        [livery.workshop._steps.scoped_packages][] for, and one with ``inputs``
        is selected by them and judges the whole; a step that names
        ``tools`` wraps them and takes the words after ``--``, and one
        that names none refuses them. ``isolated`` names the side of the
        phase the step serves, and refuses on a step of a phase whose
        declaration gives no ``isolated`` key.
        """
        from dataclasses import replace

        from livery.workshop._phases import ISOLATED, PACKAGE_LEVEL
        from livery.workshop._steps import (
            NONE,
            PACKAGE,
            PACKAGES,
            PATHS,
            UNIT,
            WORKSPACE,
        )

        where = (*prefix, phase, step)
        if "before-venv" in entry and phase != "sync":
            raise self.refuse(
                (*where, "before-venv"),
                f"is only read on a step of the sync phase, not {phase}",
            )
        if ISOLATED in entry and ISOLATED not in self.specs[phase].keys:
            raise self.refuse(
                (*where, ISOLATED),
                f"is not read on a step of the {phase} phase, which has one side:"
                " its declaration gives no isolated key",
            )
        run, fix, words = self.step_bodies(entry, where)
        provides, reads = self.context_keys(entry, where, "another step")
        record = self.record(step, phase, entry, where, run, fix, words)
        isolated = None if "isolated" not in entry else bool(entry["isolated"])
        if self.specs[phase].level == PACKAGE_LEVEL:
            # The phase's level says how often the step runs: once per
            # package whose set holds the extension.
            for key in ("scope", "extensions"):
                if key in entry:
                    raise self.refuse(
                        (*where, key),
                        f"is not read on a step of the {phase} phase, which runs"
                        " once per package whose set holds the extension, as the"
                        " phase's level says",
                    )
            record = replace(record, scope=PACKAGE, extensions=(self.extension,))
        if self.specs[phase].gated and isolated is not True and record.inputs is None:
            raise self.refuse(
                where,
                "names no inputs: every gated tree-side step declares"
                " inputs with reads or always = true",
            )
        if words is not None:
            named = words.placeholders()
            narrowing = (
                PATHS
                if "paths" in named
                else PACKAGES
                if bool(words.units_query)
                else NONE
            )
            arguments = "arguments" in named
        else:
            narrowing = (
                PACKAGES
                if record.scope in (WORKSPACE, UNIT)
                and (record.inputs is None or bool(record.extensions))
                else NONE
            )
            arguments = bool(record.tools)
        return replace(
            record,
            narrowing=narrowing,
            arguments=arguments,
            enabled=bool(entry.get("enabled", True)),
            provides=tuple(provides.items()),
            reads=reads,
            isolated=isolated,
        )

    def variants_of(
        self, entry: Mapping[str, Any], where: tuple[str, ...]
    ) -> tuple[str, ...]:
        """The dimensions a step table names, refusing one nothing declares."""
        from livery.workshop._variants import BUILTIN, DEFAULT

        if "variants" not in entry:
            return DEFAULT
        named = tuple(dict.fromkeys(str(name) for name in entry["variants"]))
        known = (*BUILTIN, *sorted(self.variants))
        for name in named:
            if name not in known:
                raise self.refuse(
                    (*where, "variants"),
                    f"names {name!r}, which is not a dimension; use one of"
                    f" {', '.join(known)}, or declare it in [variants.{name}]",
                )
        return named

    def record(
        self,
        step: str,
        phase: str,
        entry: dict[str, Any],
        where: tuple[str, ...],
        run: Callable[[PhaseContext], None],
        fix: Callable[[PhaseContext], None] | None,
        words: Words | None,
    ) -> StepRecord:
        """The record from a step table's shared keys, its body resolved.

        ``scope``, ``claims``, ``extensions``, ``options``, ``fragments``,
        ``inputs``, ``after``, ``tools``, ``tests-only``,
        ``reads-dependencies``, ``variants``, ``flags`` and ``outputs``;
        ``step`` sets the step's own fields after.
        """
        from livery.workshop._fragment_engine import verify_step_fragments
        from livery.workshop._steps import UNIT, Option, StepRecord, UnitsQuery

        inputs = (
            self.inputs(entry["inputs"], (*where, "inputs"))
            if "inputs" in entry
            else None
        )
        raw_scope = str(entry.get("scope", "workspace"))
        raw_units = entry.get("units")
        resolved_units: Any = None
        if isinstance(raw_units, str):
            resolved_units = self.reference(raw_units, (*where, "units"))
        elif isinstance(raw_units, dict):
            query_name = str(raw_units.get("query", "")).strip()
            if not query_name:
                raise self.refuse(
                    (*where, "units", "query"),
                    "must name a declared package-level query",
                )
            resolved_units = UnitsQuery(
                query=query_name,
                batch=bool(raw_units.get("batch", False)),
            )
        if raw_scope == UNIT and resolved_units is None:
            raise self.refuse(
                (*where, "units"),
                "is required when scope = 'unit': module:function or"
                " { query = '<name>' }",
            )
        step_name = f"{phase}.{step}"
        record = StepRecord(
            step,
            phase,
            run,
            scope=raw_scope,
            fix=fix,
            words=words,
            extensions=tuple(str(name) for name in entry.get("extensions", ())),
            tests_only=bool(entry.get("tests-only", False)),
            reads_dependencies=bool(entry.get("reads-dependencies", True)),
            dependency_surface=str(entry.get("dependency-surface", "source")),
            variants=self.variants_of(entry, where),
            before_venv=bool(entry.get("before-venv", False)),
            units=resolved_units,
            after=tuple(entry.get("after", ())),
            before=tuple(entry.get("before", ())),
            extension=self.extension,
            tools=tuple(entry.get("tools", ())),
            options=tuple(
                Option(
                    str(name),
                    str(option.get("type", "")),
                    option.get("default"),
                    str(option.get("doc", "")),
                )
                for name, option in entry.get("options", {}).items()
            ),
            fragments=self.fragments(
                entry.get("fragments", {}),
                (*where, "fragments"),
                step_name=step_name,
            ),
            flags=tuple(entry.get("flags", ())),
            inputs=inputs,
            outputs=self.outputs(entry.get("outputs", ()), (*where, "outputs")),
        )
        for option in record.options:
            if option.kind not in ("bool", "str", "int", "strs"):
                raise self.refuse(
                    (*where, "options", option.name, "type"),
                    "is required: bool, str, int or strs",
                )
        try:
            verify_step_fragments(record.fragments, record.name)
        except ValueError as error:
            raise self.refuse((*where, "fragments"), f"refuses: {error}") from error
        return record

    def outputs(self, listed: list[str], where: tuple[str, ...]) -> tuple[str, ...]:
        """The paths a step declares it writes, each below the root and never docs/.

        Refuses an output that leaves the root, names the root or a
        package itself, or names ``docs/`` itself, which holds the
        authored pages.
        """
        from livery.workshop._phases import output_refusal

        for output in listed:
            refusal = output_refusal(output)
            if refusal:
                raise self.refuse(where, refusal)
        return tuple(listed)

    def step_bodies(
        self, entry: dict[str, Any], where: tuple[str, ...]
    ) -> tuple[
        Callable[[PhaseContext], None],
        Callable[[PhaseContext], None] | None,
        Words | None,
    ]:
        """A step's main and fix, from its template or from references to its code.

        ``main`` is a list, the template, or a string, the reference;
        ``fix`` and ``safe-fix`` take its shape, and ``env`` and
        ``matrix`` vary a template's calls alone. ``{paths}`` and
        ``{arguments}`` each stand alone as one word of a template.
        """
        from livery.workshop._words import PATHS_WORD, PLACED, Command

        if "main" not in entry:
            raise self.refuse(
                where,
                "names no main: a step's body is a template, the tool's name then"
                " its arguments, or a reference to its code, module:function",
            )
        if isinstance(entry["main"], list):
            words = self.words(entry, where)
            spelled = [
                ("main", words.judge),
                ("fix", words.fix),
                ("safe-fix", words.safe_fix),
                ("env", tuple(value for _name, value in words.env)),
            ]
            for key, texts in spelled:
                for text in texts:
                    for placed in PLACED:
                        if placed in text and text != placed:
                            goes = (
                                "the run's paths"
                                if placed == PATHS_WORD
                                else "the words after --"
                            )
                            raise self.refuse(
                                (*where, key),
                                f"names {placed} in {text!r}; it stands alone as one"
                                f" word, where {goes} go",
                            )
            name = f"{where[-2]}.{where[-1]}"
            fixing = Command(words, name, fixing=True) if words.fix else None
            return Command(words, name), fixing, words
        for key in ("env", "matrix"):
            if key in entry:
                raise self.refuse(
                    (*where, key),
                    "belongs to a step in words, and this one runs code; declare"
                    " main as words, the tool's name then its arguments, or drop"
                    " the key",
                )
        for key in ("fix", "safe-fix"):
            if key in entry and not isinstance(entry[key], str):
                raise self.refuse(
                    (*where, key),
                    "is words, and main is a reference to code: a step that runs"
                    " code fixes with code, module:function",
                )
        if "safe-fix" in entry and "fix" not in entry:
            raise self.refuse(
                (*where, "safe-fix"),
                "is declared without fix: a step that fixes safely fixes too",
            )
        coded: Callable[[PhaseContext], None] | None = None
        if "fix" in entry:
            fix = self.reference(entry["fix"], (*where, "fix"))
            coded = fix
            if "safe-fix" in entry:
                coded = CodedFix(
                    fix, self.reference(entry["safe-fix"], (*where, "safe-fix"))
                )
        return self.reference(entry["main"], (*where, "main")), coded, None

    def words(self, entry: dict[str, Any], where: tuple[str, ...]) -> Words:
        """The words *entry* declares: its main, fix, safe-fix, env and matrix."""
        from livery.workshop._words import Words

        def argv(key: str) -> tuple[str, ...]:
            value = entry.get(key, [])
            if isinstance(value, str):
                raise self.refuse(
                    (*where, key),
                    f"is {value!r}, a reference to code; in a step in words,"
                    f" {key} is words: the tool's name, then its arguments",
                )
            return tuple(str(word) for word in value)

        judge, fix, safe_fix = argv("main"), argv("fix"), argv("safe-fix")
        if not judge:
            raise self.refuse((*where, "main"), "is empty: the tool's name comes first")
        if safe_fix and not fix:
            raise self.refuse(
                (*where, "safe-fix"),
                "is declared without fix: a step that fixes safely fixes too",
            )
        for key, value in (("fix", fix), ("safe-fix", safe_fix)):
            if value and value[0] != judge[0]:
                raise self.refuse(
                    (*where, key),
                    f"runs {value[0]}, and main runs {judge[0]}: a step runs one tool",
                )
        matrix: list[tuple[str, tuple[str, ...]]] = []
        for key, values in entry.get("matrix", {}).items():
            if not values:
                raise self.refuse(
                    (*where, "matrix", key),
                    "has no values: a matrix key runs one call per value",
                )
            matrix.append((str(key), tuple(str(value) for value in values)))
        env = tuple(
            (str(name), str(value)) for name, value in entry.get("env", {}).items()
        )
        units_query = ""
        units_batch = False
        raw_units = entry.get("units")
        if raw_units is not None:
            if not isinstance(raw_units, dict):
                raise self.refuse(
                    (*where, "units"),
                    "in a step in words is a table: { query = '<name>' }",
                )
            units_query = str(raw_units.get("query", "")).strip()
            if not units_query:
                raise self.refuse(
                    (*where, "units", "query"),
                    "must name a declared package-level query",
                )
            units_batch = bool(raw_units.get("batch", False))
        return Words(
            judge,
            fix,
            safe_fix,
            env,
            tuple(matrix),
            units_query=units_query,
            units_batch=units_batch,
        )

    def fragments(
        self,
        table: dict[str, Any],
        where: tuple[str, ...],
        *,
        step_name: str = "",
    ) -> tuple[Any, ...]:
        """A project file's fragment from its text; a package file's, its extensions."""
        from livery.workshop._fragment_engine import Fragment, step_fragment

        found: list[Fragment] = []
        for file, value in table.items():
            if isinstance(value, str):
                found.append(
                    step_fragment(
                        file,
                        value,
                        owner=self.extension,
                        step=step_name,
                    )
                )
                continue
            entry = cast("dict[str, Any]", value)
            if "text" not in entry or not entry.get("extensions"):
                raise self.refuse(
                    (*where, file),
                    "is a package file's fragment: its text, and the extensions"
                    " whose packages render it",
                )
            extensions = tuple(str(name) for name in entry["extensions"])
            found.append(
                step_fragment(
                    file,
                    str(entry["text"]),
                    extensions=extensions,
                    owner=self.extension,
                    step=step_name,
                )
            )
        return tuple(found)

    def output(
        self, target: str, table: dict[str, Any], prefix: tuple[str, ...] = ()
    ) -> DeclaredOutput:
        """The file *target* names, written by the render or configured by *table*.

        *prefix* is the ``[for.<target>]`` table the fragment is under,
        empty for the top level. A table without ``render`` must set
        ``once``, ``when``, or ``executable`` to configure a shipped file.
        """
        where = (*prefix, "fragments", target)
        once = bool(table.get("once", False))
        when = str(table.get("when", "")).strip()
        executable = bool(table.get("executable", False))
        if "render" not in table and not once and not when and not executable:
            raise self.refuse(
                where,
                "names no render; a fragment's code is render = 'module:function'",
            )
        render = (
            self.reference(table["render"], (*where, "render"))
            if "render" in table
            else None
        )
        return DeclaredOutput(
            target,
            render,
            local=bool(table.get("local", False)),
            once=once,
            when=when,
            executable=executable,
        )

    def variables(
        self,
        data: dict[str, Any],
        *,
        ci_cache: DeclaredCache | None = None,
    ) -> tuple[DeclaredVariable, ...]:
        """The environment variables *data*'s ``[env]`` table declares, in its order.

        The schema judged the types of ``value``, ``doc`` and ``always``
        before this read. Refuses a name no shell exports, a missing
        ``value`` or ``doc``, an empty ``doc``, a value holding a line
        break, and a brace form in the value other than ``{place}``,
        naming it: so a later placeholder never changes what a declared
        value means.
        """
        from livery.workshop._variables import (
            DEVNULL_WORD,
            NAME,
            PLACE_WORD,
            unanswered,
        )

        found: list[DeclaredVariable] = []
        for name, table in data.get("env", {}).items():
            where = ("env", str(name))
            if not NAME.fullmatch(str(name)):
                raise self.refuse(
                    where,
                    "is no variable name: letters, digits and underscores, not"
                    " starting with a digit, as a shell exports one",
                )
            entry = cast("dict[str, Any]", table)
            for key, what in (
                ("value", "the variable's value"),
                ("doc", "what the variable is for"),
            ):
                if key not in entry:
                    raise self.refuse((*where, key), f"is missing: {what}")
            value, doc = str(entry["value"]), str(entry["doc"]).strip()
            if not doc:
                raise self.refuse(
                    (*where, "doc"), "is empty: say what the variable is for"
                )
            if "\n" in value or "\r" in value:
                raise self.refuse(
                    (*where, "value"), "holds a line break, which no export can carry"
                )
            wrong = unanswered(value)
            if wrong:
                raise self.refuse(
                    (*where, "value"),
                    f"names {', '.join(wrong)}, which an [env] value does not"
                    f" answer; it answers {PLACE_WORD} (a directory of the"
                    f" variable's own) and {DEVNULL_WORD} (the host's null sink)",
                )
            var_name = str(name)
            matched_cache = (
                ci_cache if ci_cache is not None and ci_cache.env == var_name else None
            )
            found.append(
                DeclaredVariable(
                    var_name,
                    value,
                    doc,
                    always=bool(entry.get("always", False)),
                    extension=self.extension,
                    sharing=matched_cache.sharing if matched_cache else "job",
                    cache_key=matched_cache.key_prefix if matched_cache else "",
                )
            )
        return tuple(found)

    def shipped_for(self, data: dict[str, Any]) -> None:
        """Refuse ``content/for/<target>/`` for a target with no ``[for]`` table.

        The files under it are delivered while the extension contributes
        to the target, which a ``[for.<target>]`` table declares, so a
        directory for a target the file declares nothing for would never
        be delivered: a misspelled target, or a table that went.
        """
        from livery.workshop._contract_keys import shown

        shipped = self.path.parent / "content" / "for"
        if not shipped.is_dir():
            return
        declared = data.get("for", {})
        for held in sorted(shipped.iterdir()):
            if held.is_dir() and held.name not in declared:
                raise DeclarationError(
                    f"{self.path}: content/for/{held.name}/ ships files for"
                    f" {held.name}, and the file declares no"
                    f" [{shown(('for', held.name))}] table; declare one, or"
                    " move the files"
                )

    def context_keys(
        self, table: dict[str, Any], where: tuple[str, ...], provider: str
    ) -> tuple[dict[str, str], tuple[str, ...]]:
        """The context keys *table* provides, each to its type, and reads.

        A key in both refuses, naming *provider* as who provides what a
        step reads.
        """
        provides = {
            str(key): str(kind) for key, kind in table.get("provides", {}).items()
        }
        reads = tuple(str(key) for key in table.get("reads", ()))
        both = sorted(set(provides) & set(reads))
        if both:
            raise self.refuse(
                (*where, "reads"),
                f"names {', '.join(both)}, which its provides names too; a step"
                f" reads what {provider} provides",
            )
        return provides, reads

    def answers(
        self, data: dict[str, Any], prefix: tuple[str, ...]
    ) -> dict[str, Reference | DeclaredValue | EcosystemQueryAnswer]:
        """The queries *data*'s ``[queries]`` table answers, each to its answer.

        Under a ``[for.<target>]`` table, *prefix*, a table that declares
        a query refuses: a declaration holds whatever is listed, so it
        belongs to the file's top level.
        """
        from livery.workshop._contract_keys import shown

        found: dict[str, Reference | DeclaredValue | EcosystemQueryAnswer] = {}
        for name, value in data.get("queries", {}).items():
            if not _declares_query(value):
                found[str(name)] = self.query(str(name), value, prefix)
            elif prefix:
                raise self.refuse(
                    (*prefix, "queries", str(name)),
                    "declares a query, and a [for] table only answers one; declare"
                    f" it at the top level, [{shown(('queries', str(name)))}]",
                )
            elif isinstance(value, dict) and "answer" in value:
                found[str(name)] = self.reference(
                    value["answer"], ("queries", str(name), "answer")
                )
        return found

    def query(
        self, name: str, value: object, prefix: tuple[str, ...] = ()
    ) -> Reference | DeclaredValue:
        """The answer to the query *name*: a function, resolved, or a literal.

        The name is a declared query. A workspace-level query is asked
        of every extension the workspace mounts, a package-level one of
        each extension a package's set holds, so any extension answers
        either. A literal answer is one of the query's values when it
        declares them. *prefix* is the ``[for.<target>]`` table the
        answer is under, empty for the top level.
        """
        where = (*prefix, "queries", name)
        spec = self.query_specs.get(name)
        if spec is None and self.query_specs_stage < 1 and self.direct_scope:
            self.query_specs = _known_queries(
                self.own_queries, self.path, within=self.direct_scope
            )
            self.query_specs_stage = 1
            spec = self.query_specs.get(name)
        if spec is None and self.query_specs_stage < 2:
            hint_scope = self.direct_scope | self.target_scope
            if len(prefix) >= 2 and prefix[0] == "for":
                hint_scope |= {prefix[1]}
            if "." in name:
                hint_scope |= {name.partition(".")[0]}
            if hint_scope != self.direct_scope:
                self.query_specs = _known_queries(
                    self.own_queries, self.path, within=hint_scope
                )
                spec = self.query_specs.get(name)
        if spec is None and self.query_specs_stage < 2:
            self.query_specs = _known_queries(self.own_queries, self.path)
            self.query_specs_stage = 2
            spec = self.query_specs.get(name)
        if spec is None:
            near = difflib.get_close_matches(name, list(self.query_specs), n=1)
            hint = f"; did you mean {near[0]!r}?" if near else ""
            raise self.refuse(
                where,
                f"names no query; the queries are {', '.join(self.query_specs)}{hint}",
            )
        if isinstance(value, dict):
            table = cast("dict[str, Any]", value)
            if "value" not in table:
                raise self.refuse(
                    where,
                    "is a table without value; an answer is 'module:function', or"
                    " a table with value alone",
                )
            held: object = table["value"]
            if spec.values is not None and held not in spec.values:
                listed = ", ".join(repr(known) for known in spec.values)
                raise self.refuse(
                    (*where, "value"),
                    f"is {held!r}; the query's values are {listed}",
                )
            return DeclaredValue(held, when=str(table.get("when", "")).strip())
        return self.reference(value, where)

    def _input_entries(
        self,
        raw: list[Any],
        where: tuple[str, ...],
        *,
        allow_ignore: bool,
    ) -> tuple[InputEntry, ...]:
        """Parse and validate a ``reads`` or ``widens`` list of set entries."""
        from livery.workshop._categories import known_categories, known_channels
        from livery.workshop._influence import NAMED_SETS, InputEntry

        categories = self.categories or known_categories()
        channels = known_channels()
        entries: list[InputEntry] = []
        for index, item in enumerate(raw):
            at = (*where[:-1], f"{where[-1]}[{index}]")
            if not isinstance(item, dict):
                raise self.refuse(
                    at, "is not a table naming a category, channel, set or glob"
                )
            keys = [
                key for key in ("category", "channel", "set", "glob") if key in item
            ]
            if len(keys) != 1:
                raise self.refuse(
                    at,
                    "names "
                    + (
                        "none of category, channel, set or glob"
                        if not keys
                        else f"both {' and '.join(keys)}"
                    )
                    + ": name exactly one",
                )
            category = str(item.get("category", ""))
            channel = str(item.get("channel", ""))
            named_set = str(item.get("set", ""))
            glob = str(item.get("glob", ""))
            if named_set and named_set not in NAMED_SETS:
                listed = ", ".join(sorted(NAMED_SETS))
                raise self.refuse(
                    at,
                    f"names unknown set {named_set!r}; the named sets are {listed}",
                )
            if category and category not in categories:
                listed = ", ".join(sorted(categories))
                raise self.refuse(
                    at,
                    f"names unknown category {category!r}; known categories: {listed}",
                )
            if channel and channel not in channels:
                listed = ", ".join(sorted(channels))
                raise self.refuse(
                    at,
                    f"names unknown channel {channel!r}; known channels: {listed}",
                )
            if "glob" in item and (
                not glob or glob.startswith("/") or ".." in glob.split("/")
            ):
                raise self.refuse(
                    at,
                    f"names invalid glob {glob!r}; a glob is a non-empty"
                    " workspace-relative posix pattern",
                )
            suffixes = tuple(str(s) for s in item.get("suffixes", ()))
            for suffix in suffixes:
                if not suffix.startswith("."):
                    raise self.refuse(
                        at,
                        f"names suffix {suffix!r}; a suffix starts with a dot,"
                        f" {'.' + suffix!r}",
                    )
            ignore = tuple(str(code) for code in item.get("ignore", ()))
            if ignore and (not allow_ignore or not category):
                raise self.refuse(at, "sets ignore outside a category entry of reads")
            entries.append(
                InputEntry(
                    category=category,
                    channel=channel,
                    set=named_set,
                    glob=glob,
                    suffixes=suffixes,
                    ignore=ignore,
                )
            )
        return tuple(entries)

    def inputs(self, table: dict[str, Any], where: tuple[str, ...]) -> Inputs:
        """The file sets a step or CI job reads and widens on, from ``inputs``."""
        from livery.workshop._influence import Inputs

        always = bool(table.get("always", False))
        if not always and "reads" not in table:
            raise self.refuse(
                where,
                "names no reads: inputs name the files it reads, or set always = true",
            )
        if always and any(
            key in table for key in ("reads", "widens", "on-removal", "widen")
        ):
            raise self.refuse(
                where,
                "sets always = true alongside reads or widening rules:"
                " use one or the other",
            )
        return Inputs(
            reads=self._input_entries(
                table.get("reads", []), (*where, "reads"), allow_ignore=True
            ),
            per_file=bool(table.get("per-file", True)),
            widens=self._input_entries(
                table.get("widens", []), (*where, "widens"), allow_ignore=False
            ),
            on_removal=bool(table.get("on-removal", False)),
            widen=self.reference(table["widen"], (*where, "widen"))
            if "widen" in table
            else None,
            always=always,
        )

    def reference(self, text: object, where: tuple[str, ...]) -> Reference:
        """The reference *text* spells, resolved against the package's sources."""
        module, colon, name = str(text).partition(":")
        if not colon or not module or not name.isidentifier():
            raise self.refuse(where, f"is {text!r}; a reference is 'module:function'")
        if module != self.package and not module.startswith(f"{self.package}."):
            raise self.refuse(
                where,
                f"names {module}, outside the extension's package {self.package};"
                " a reference names the extension's own code",
            )
        source = self.source(module)
        if source is None:
            raise self.refuse(
                where, f"names {module}, which {self.package} does not contain"
            )
        if self.verify_symbols:
            defined = top_level_names(source)
            if name not in defined:
                near = difflib.get_close_matches(name, sorted(defined), n=1)
                hint = f"; did you mean {near[0]!r}?" if near else ""
                raise self.refuse(
                    where,
                    f"names {name}, which {module} does not define at its top"
                    f" level{hint}",
                )
        return Reference(module, name)

    def source(self, module: str) -> Path | None:
        """*module*'s source file beside the declaration; None when it is absent."""
        parts = [part for part in module[len(self.package) :].split(".") if part]
        base = self.path.parent.joinpath(*parts)
        candidates = [base / "__init__.py"]
        if parts:
            candidates.insert(0, base.with_suffix(".py"))
        return next((path for path in candidates if path.is_file()), None)


#: The keys that declare a phase in its ``[phases.<phase>]`` table,
#: beside which a sub-table is a step.
_DECLARATION_KEYS = ("level", "gated", "after", "verb", "keys")


def phase_specs_of(
    data: dict[str, Any], path: Path, *, extension: str
) -> dict[str, PhaseSpec]:
    """The phases *data*'s ``[phases.<phase>]`` tables declare, judged, by name.

    A table declares its phase when it carries ``level``, ``gated``,
    ``after``, ``verb`` or ``keys``; one that adds steps alone declares
    nothing. The same reader serves the base's contract file and an
    extension's declaration file, *extension* naming the declarer.

    Raises:
        DeclarationError: when a declaration is off its shape: a level
            that is not ``package`` or ``workspace``, a key of a type
            no context value has, or a value of the wrong type.
    """
    from livery.workshop._contract_keys import shown
    from livery.workshop._phases import LEVELS, PACKAGE_LEVEL, TYPES, PhaseSpec

    def refuse(where: tuple[str, ...], text: str) -> DeclarationError:
        return DeclarationError(f"{path}: {shown(where)} {text}")

    found: dict[str, PhaseSpec] = {}
    phases = data.get("phases")
    if not isinstance(phases, dict):
        return found
    for name, table in cast("dict[str, Any]", phases).items():
        if not isinstance(table, dict):
            continue
        entry = cast("dict[str, Any]", table)
        if not any(key in entry for key in _DECLARATION_KEYS):
            continue
        where = ("phases", name)
        level = entry.get("level", PACKAGE_LEVEL)
        if level not in LEVELS:
            raise refuse(
                (*where, "level"),
                f"is {level!r}; a phase runs at one of {', '.join(LEVELS)}",
            )
        for key in ("gated", "verb"):
            if not isinstance(entry.get(key, False), bool):
                raise refuse((*where, key), "is true or false")
        after = entry.get("after", [])
        if not isinstance(after, list) or not all(
            isinstance(item, str) for item in cast("list[object]", after)
        ):
            raise refuse((*where, "after"), "is a list of the phases this one follows")
        keys = entry.get("keys", {})
        if not isinstance(keys, dict):
            raise refuse(
                (*where, "keys"), "is a table of the engine's keys, each to its type"
            )
        typed = cast("dict[str, Any]", keys)
        for key, kind in typed.items():
            if kind not in TYPES:
                raise refuse(
                    (*where, "keys", key),
                    f"is {kind!r}; a key's type is one of {', '.join(TYPES)}",
                )
        found[name] = PhaseSpec(
            name,
            keys={key: str(kind) for key, kind in typed.items()},
            level=str(level),
            gated=bool(entry.get("gated", False)),
            after=tuple(str(item) for item in cast("list[object]", after)),
            verb=bool(entry.get("verb", False)),
            extension=extension,
        )
    return found


def phase_declarations(extension: str, package: str) -> tuple[PhaseSpec, ...]:
    """The phases the declaration beside *package* declares, for *extension*.

    Empty without a declaration file. Read without judging the rest of
    the file, and without importing anything, so every installed
    extension's phases are known before any declaration is judged.

    Raises:
        DeclarationError: when the file does not parse or a phase's
            declaration is off its shape.
    """
    path = declaration_file(package)
    if path is None:
        return ()
    data = _parsed(path, _text(path))
    return tuple(phase_specs_of(data, path, extension=extension).values())


#: The keys that declare a query in its ``[queries.<name>]`` table.
_QUERY_KEYS = ("combine", "level", "default", "values")


def _declares_query(entry: object) -> bool:
    """Whether a ``[queries.<name>]`` entry declares the query, not answers it."""
    return isinstance(entry, dict) and any(
        key in cast("dict[str, Any]", entry) for key in _QUERY_KEYS
    )


def query_specs_of(
    data: dict[str, Any],
    path: Path,
    *,
    extension: str,
    package: str,
    verify_symbols: bool = True,
) -> dict[str, QuerySpec]:
    """The queries *data*'s ``[queries.<name>]`` tables declare, judged, by name.

    A table declares its query when it carries ``combine``, ``level``,
    ``default`` or ``values``; one carrying ``value`` answers a query
    instead. The same reader serves the base's contract file and an
    extension's declaration file, *extension* naming the declarer and
    *package* the package a ``combine`` function lives in.

    Raises:
        DeclarationError: when a declaration is off its shape: a
            ``combine`` that is no rule and no reference, a level that
            is not ``package`` or ``workspace``, ``values`` that are no
            list, or a table that declares and answers at once.
    """
    from livery.workshop._queries import LEVELS, PACKAGE_LEVEL, RULES, UNION, QuerySpec

    reader = _Reader(extension, package, path, verify_symbols=verify_symbols)
    found: dict[str, QuerySpec] = {}
    queries = data.get("queries")
    if not isinstance(queries, dict):
        return found
    for name, table in cast("dict[str, Any]", queries).items():
        if not _declares_query(table):
            continue
        entry = cast("dict[str, Any]", table)
        where = ("queries", name)
        if "value" in entry:
            raise reader.refuse(
                where,
                "declares the query and answers it in one table; a declaration"
                " takes default for the answer while nobody answers",
            )
        rule = entry.get("combine", UNION)
        if isinstance(rule, str) and rule in RULES:
            combine: str | Reference = rule
        elif isinstance(rule, str) and ":" in rule:
            combine = reader.reference(rule, (*where, "combine"))
        else:
            rules = ", ".join(repr(known) for known in RULES)
            raise reader.refuse(
                (*where, "combine"),
                f"is {rule!r}; a query combines its answers by {rules}, or a"
                " function 'module:name'",
            )
        level = entry.get("level", PACKAGE_LEVEL)
        if level not in LEVELS:
            raise reader.refuse(
                (*where, "level"),
                f"is {level!r}; a query is asked at one of {', '.join(LEVELS)}",
            )
        values = entry.get("values")
        if values is not None and not isinstance(values, list):
            raise reader.refuse(
                (*where, "values"), "is a list of the answers the query takes"
            )
        found[name] = QuerySpec(
            name,
            combine,
            level=str(level),
            default=entry.get("default"),
            values=tuple(cast("list[object]", values)) if values is not None else None,
            extension=extension,
        )
    return found


_QUERY_DECLS_LIGHT_CACHE: dict[tuple[str, str, Path, str], tuple[QuerySpec, ...]] = {}


def query_declarations_light(extension: str, package: str) -> tuple[QuerySpec, ...]:
    """The queries *package* declares, without AST-parsing ``combine`` modules."""
    path = declaration_file(package)
    if path is None:
        return ()
    text = _text(path)
    key = (extension, package, path, text)
    found = _QUERY_DECLS_LIGHT_CACHE.get(key)
    if found is not None:
        return found
    data = _parsed(path, text)
    result = tuple(
        query_specs_of(
            data,
            path,
            extension=extension,
            package=package,
            verify_symbols=False,
        ).values()
    )
    _QUERY_DECLS_LIGHT_CACHE[key] = result
    return result


def query_declarations(extension: str, package: str) -> tuple[QuerySpec, ...]:
    """The queries the declaration beside *package* declares, for *extension*.

    Empty without a declaration file. Read without judging the rest of
    the file, and without importing anything, so every installed
    extension's queries are known before any declaration is judged.

    Raises:
        DeclarationError: when the file does not parse or a query's
            declaration is off its shape.
    """
    path = declaration_file(package)
    if path is None:
        return ()
    data = _parsed(path, _text(path))
    return tuple(
        query_specs_of(data, path, extension=extension, package=package).values()
    )


#: A template's name: the last word of its verb, ``fm new.package.<name>``.
_TEMPLATE_NAME = re.compile(r"[a-z][a-z0-9-]*")

#: The keys a ``[templates.<name>]`` or ``[presets.<name>]`` table takes.
_TEMPLATE_KEYS = (
    "doc",
    "extensions",
    "extends",
    "options",
    "fixes",
    "contract",
    "when",
)

#: The keys a ``[templates.<name>.options.<option>]`` table takes.
_OPTION_KEYS = ("doc", "choices", "type", "default", "read")

#: The types a template's option takes in place of choices, each to the
#: Python type of its answer.
OPTION_TYPES: dict[str, type] = {"str": str, "int": int, "bool": bool}

#: The option names a template's verb cannot take, each to the reason:
#: the verb's positional, and the flag footman reads on every line.
_TAKEN_OPTIONS = {
    "name": "the package's name, the word every template's verb takes first",
    "help": "footman's own flag, which shows the verb's help on any line",
}

Answer = str | int | bool
"""The answer to a template's option: a string, an integer or a boolean."""


@dataclass(frozen=True)
class TemplateOption:
    """A creation option: a ``[templates.<name>.options.<option>]`` table.

    ``fm new.package.<template> <name> --<option>=<answer>`` answers it,
    and the answer renders the template's files as the variable
    `variable`. A template that extends this one's template takes the
    option too, unless it fixes the answer under ``fixes``.

    Attributes:
        name: The option's name on the command line, in kebab-case.
        doc: One line saying what the answer decides.
        choices: The answers it takes; empty for an option with a type.
        type: The type of its answer, ``str``, ``int`` or ``bool``;
            ``str`` for an option with choices.
        default: The answer when the command line gives none; None for
            a required option.
        read: Optional callable reference ``module:function`` that reads
            this option's answer back from its file trace in a package
            directory; None when the option has no file trace and is
            recorded in the receipt at birth.
    """

    name: str
    doc: str
    choices: tuple[str, ...]
    type: str
    default: Answer | None
    read: Reference | None = None

    @property
    def variable(self) -> str:
        """The template variable the answer renders as: the name, snake-cased."""
        return self.name.replace("-", "_")

    @property
    def required(self) -> bool:
        """Whether a birth needs an answer: an option without a default does."""
        return self.default is None

    def refusal(self, answer: object) -> str:
        """Why *answer* does not answer this option; empty when it does."""
        if self.choices:
            if answer in self.choices:
                return ""
            return (
                f"--{self.name} is {answer!r}, which is not one of its choices:"
                f" {', '.join(self.choices)}"
            )
        wanted = OPTION_TYPES[self.type]
        if isinstance(answer, wanted) and (wanted is bool or type(answer) is not bool):
            return ""
        return f"--{self.name} is {answer!r}, which is no {self.type}"


@dataclass(frozen=True)
class DeclaredTemplate:
    """A template a declaration file declares under ``[templates.<name>]``.

    ``fm new.package.<name> <package>`` creates a package from it: the
    files of the template it extends first, then its own, which live
    under ``content/templates/<name>/`` beside the file that declares it.

    Attributes:
        name: The template's name, the last word of its verb.
        extension: The extension that declares it, or the base.
        doc: One line saying what a package born from it is.
        extensions: The extensions a package born from it lists.
        extends: The template whose files a birth writes first; empty
            for none.
        path: The file that declares it.
        options: The creation options it declares beside those of the
            templates it extends.
        fixes: Each option of a template it extends to the answer it
            gives it, in declaration order: a birth from this template
            takes no answer for it.
        contract: Extra TOML lines appended to the package's generated
            ``workshop.toml`` at birth.
        when: Guard expressions for preset-only files, relative target
            path to guard expression.
        is_preset: Whether declared under ``[presets.<name>]`` rather
            than ``[templates.<name>]``.
    """

    name: str
    extension: str
    doc: str
    extensions: tuple[str, ...]
    extends: str
    path: Path
    options: tuple[TemplateOption, ...] = ()
    fixes: tuple[tuple[str, Answer], ...] = ()
    contract: str = ""
    when: tuple[tuple[str, str], ...] = ()
    is_preset: bool = False


def _option_specs(
    reader: _Reader, where: tuple[str, ...], table: object
) -> tuple[TemplateOption, ...]:
    """The options a template's ``options`` table declares, judged.

    Raises:
        DeclarationError: for an option off its shape: a name that is not
            kebab-case, or that is a Python keyword as a variable, or that
            the template's verb takes for itself, a key it
            does not take, a missing or blank ``doc``, ``choices`` and
            ``type`` both or neither, choices that are not distinct
            strings, a type outside ``OPTION_TYPES``, and a ``default``
            that does not answer the option.
    """
    if table is None:
        return ()
    if not isinstance(table, dict):
        raise reader.refuse(
            (*where, "options"),
            "is a table of the template's creation options, each"
            " [templates.<name>.options.<option>]",
        )
    found: list[TemplateOption] = []
    for name, spec in cast("dict[str, Any]", table).items():
        at = (*where, "options", name)
        if not _TEMPLATE_NAME.fullmatch(name):
            raise reader.refuse(
                at,
                "is no option name: lower-case letters, digits and hyphens,"
                " starting with a letter, as --<option> spells it",
            )
        if keyword.iskeyword(name.replace("-", "_")):
            raise reader.refuse(
                at,
                "is a Python keyword once its hyphens are underscores, which"
                " the template variable it renders as cannot be",
            )
        if name in _TAKEN_OPTIONS:
            raise reader.refuse(
                at,
                f"is taken: --{name} is {_TAKEN_OPTIONS[name]}; rename the option",
            )
        if not isinstance(spec, dict):
            raise reader.refuse(at, "is a table: doc, choices or type, and default")
        entry = cast("dict[str, Any]", spec)
        for key in entry:
            if key not in _OPTION_KEYS:
                raise reader.refuse(
                    (*at, key),
                    "is not a key of a template's option: it takes doc, choices,"
                    " type, default and read",
                )
        doc = entry.get("doc")
        if not isinstance(doc, str) or not doc.strip():
            raise reader.refuse(
                (*at, "doc"),
                "is one line of text saying what the answer decides, which"
                " the template's verb shows in its help and completion",
            )
        choices = entry.get("choices")
        kind = entry.get("type")
        if (choices is None) == (kind is None):
            raise reader.refuse(
                at,
                "takes choices, the answers it takes, or type, one of"
                f" {', '.join(OPTION_TYPES)}: one of the two",
            )
        answer_type = "str"
        if choices is not None:
            listed = cast("list[object]", choices) if isinstance(choices, list) else []
            if (
                not listed
                or not all(isinstance(item, str) and item for item in listed)
                or len(set(map(str, listed))) != len(listed)
            ):
                raise reader.refuse(
                    (*at, "choices"), "is a list of the answers it takes, each once"
                )
        elif isinstance(kind, str) and kind in OPTION_TYPES:
            answer_type = kind
        else:
            raise reader.refuse((*at, "type"), f"is one of {', '.join(OPTION_TYPES)}")
        read_ref = (
            reader.reference(entry["read"], (*at, "read")) if "read" in entry else None
        )
        option = TemplateOption(
            name,
            doc.strip(),
            tuple(cast("list[str]", choices or [])),
            answer_type,
            None,
            read=read_ref,
        )
        if "default" in entry:
            default: object = entry["default"]
            if refusal := option.refusal(default):
                raise reader.refuse((*at, "default"), f"does not answer it: {refusal}")
            option = TemplateOption(
                option.name,
                option.doc,
                option.choices,
                option.type,
                cast("Answer", default),
                read=read_ref,
            )
        found.append(option)
    return tuple(found)


def _fix_specs(
    reader: _Reader, where: tuple[str, ...], table: object
) -> tuple[tuple[str, Answer], ...]:
    """The answers a template's ``fixes`` table gives, judged.

    Raises:
        DeclarationError: for a ``fixes`` that is not a table of option
            names to answers.
    """
    if table is None:
        return ()
    if not isinstance(table, dict):
        raise reader.refuse(
            (*where, "fixes"),
            "is a table: each option of a template this one extends, to the"
            " answer a package born from this one takes",
        )
    found: list[tuple[str, Answer]] = []
    for name, answer in cast("dict[str, Any]", table).items():
        if not isinstance(answer, str | int | bool):
            raise reader.refuse(
                (*where, "fixes", name),
                "is an answer: a string, an integer or a boolean",
            )
        found.append((name, answer))
    return tuple(found)


def _when_specs(
    reader: _Reader, where: tuple[str, ...], table: object
) -> tuple[tuple[str, str], ...]:
    """The file guard expressions a preset's ``when`` table gives, judged."""
    if table is None:
        return ()
    if not isinstance(table, dict):
        raise reader.refuse(
            (*where, "when"),
            "is a table of relative target paths to guard expressions",
        )
    found: list[tuple[str, str]] = []
    for target, expr in cast("dict[str, Any]", table).items():
        if not isinstance(expr, str) or not expr.strip():
            raise reader.refuse(
                (*where, "when", target),
                "is a non-empty guard expression",
            )
        found.append((target, expr.strip()))
    return tuple(found)


def template_specs_of(
    data: dict[str, Any],
    path: Path,
    *,
    extension: str,
    package: str = "",
    verify_symbols: bool = True,
) -> dict[str, DeclaredTemplate]:
    """The presets and templates *data* declares, judged, by name.

    Reads both ``[presets.<name>]`` and ``[templates.<name>]`` tables.
    The same reader serves the base's contract file and an extension's
    declaration file, *extension* naming the declarer. ``doc`` and
    ``extensions`` are required; ``extends``, ``options``, ``fixes``,
    ``contract`` and ``when`` are optional.

    Raises:
        DeclarationError: when a preset or template is off its shape: a
            name that is not lower-case letters, digits and hyphens, a
            key it does not take, a missing ``doc`` or ``extensions``, a
            value of the wrong type, or an option or a fixed answer off
            its shape.
    """
    reader = _Reader(
        extension, package or extension, path, verify_symbols=verify_symbols
    )
    found: dict[str, DeclaredTemplate] = {}
    for section, is_preset in (("presets", True), ("templates", False)):
        templates = data.get(section)
        if templates is None:
            continue
        if not isinstance(templates, dict):
            raise reader.refuse(
                (section,),
                f"is a table of {section}, each [{section}.<name>]",
            )
        for name, table in cast("dict[str, Any]", templates).items():
            where = (section, name)
            if not _TEMPLATE_NAME.fullmatch(name):
                raise reader.refuse(
                    where,
                    "is no template name: lower-case letters, digits and hyphens,"
                    " starting with a letter, as fm new.package.<template> spells it",
                )
            if name in found:
                raise reader.refuse(
                    where,
                    f"declares {name} twice (in both [presets] and [templates])",
                )
            if not isinstance(table, dict):
                raise reader.refuse(
                    where,
                    "is a table: doc, extensions, extends, options, fixes,"
                    " contract and when",
                )
            entry = cast("dict[str, Any]", table)
            for key in entry:
                if key not in _TEMPLATE_KEYS:
                    raise reader.refuse(
                        (*where, key),
                        "is not a key of a template: it takes doc, extensions,"
                        " extends, options, fixes, contract and when",
                    )
            doc = entry.get("doc")
            if doc is None:
                raise reader.refuse(
                    (*where, "doc"),
                    "is missing: one line saying what a package born from the"
                    " template is, which the template's verb shows as its help",
                )
            if not isinstance(doc, str) or not doc.strip():
                raise reader.refuse(
                    (*where, "doc"),
                    "is one line of text saying what a package born from the"
                    " template is",
                )
            listed = entry.get("extensions")
            if listed is None:
                raise reader.refuse(
                    (*where, "extensions"),
                    "is missing: the extensions a package born from the template"
                    " lists, [] for none",
                )
            if not isinstance(listed, list) or not all(
                isinstance(item, str) for item in cast("list[object]", listed)
            ):
                raise reader.refuse((*where, "extensions"), "is a list of extensions")
            extends = entry.get("extends", "")
            if not isinstance(extends, str):
                raise reader.refuse((*where, "extends"), "is a template's name")
            contract = entry.get("contract", "")
            if not isinstance(contract, str):
                raise reader.refuse((*where, "contract"), "is extra TOML text")
            found[name] = DeclaredTemplate(
                name,
                extension,
                doc.strip(),
                tuple(cast("list[str]", listed)),
                extends,
                path,
                _option_specs(reader, where, entry.get("options")),
                _fix_specs(reader, where, entry.get("fixes")),
                contract=contract,
                when=_when_specs(reader, where, entry.get("when")),
                is_preset=is_preset,
            )
    return found


def template_declarations(extension: str, package: str) -> tuple[DeclaredTemplate, ...]:
    """The presets and templates declared beside *package*, for *extension*.

    Empty without a declaration file. Read without judging the rest of
    the file, and without importing anything, so an installed
    extension's presets are known whether a workspace lists it or not.

    Raises:
        DeclarationError: when the file does not parse or a preset is
            off its shape.
    """
    path = declaration_file(package)
    if path is None:
        return ()
    data = _parsed(path, _text(path))
    return tuple(
        template_specs_of(
            data, path, extension=extension, package=package, verify_symbols=False
        ).values()
    )


def _known_queries(
    own: dict[str, QuerySpec],
    path: Path,
    *,
    within: frozenset[str] | None = None,
) -> dict[str, QuerySpec]:
    """Every declared query an answer in a file may name: the installed ones and *own*.

    Raises:
        DeclarationError: when *own* declares a query another extension
            declares.
    """
    from livery.workshop import _queries
    from livery.workshop._contract_keys import shown

    known = dict(
        _queries._declared_queries_in(  # pyright: ignore[reportPrivateUsage]
            within, verify_symbols=False
        )
    )
    for name, spec in own.items():
        held = known.get(name)
        if held is not None and held.extension != spec.extension:
            raise DeclarationError(
                f"{path}: {shown(('queries', name))} declares the {name} query, which"
                f" {held.extension} declares; one extension declares a query"
            )
        known[name] = spec
    return known


def _known_phases(
    own: dict[str, PhaseSpec],
    path: Path,
    *,
    within: frozenset[str] | None = None,
) -> dict[str, PhaseSpec]:
    """Every declared phase a file may name: the installed declarations' and *own*.

    Raises:
        DeclarationError: when *own* declares a phase another extension
            declares.
    """
    from livery.workshop import _phases

    known = dict(_phases.declared_phases(within))
    for name, spec in own.items():
        held = known.get(name)
        if held is not None and held.extension != spec.extension:
            raise DeclarationError(
                f"{path}: phases.{name} declares the {name} phase, which"
                f" {held.extension} declares; one extension declares a phase"
            )
        known[name] = spec
    return known


def _step_tables(table: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The steps under a phase's table: its sub-tables beside the declaration keys."""
    return {
        key: cast("dict[str, Any]", value)
        for key, value in table.items()
        if key not in _DECLARATION_KEYS and isinstance(value, dict)
    }


_PROVIDES_FILE_CACHE: dict[
    tuple[str, int, int, int, int, int], dict[str, frozenset[str]]
] = {}
_INSTALLED_PROVIDES_CACHE: dict[tuple[Any, ...], dict[str, frozenset[str]]] = {}
_INSTALLED_PROVIDES_MAX = 64


def clear_declaration_caches() -> None:
    """Clear stat-validated declaration summary caches in this process."""
    _PROVIDES_FILE_CACHE.clear()
    _INSTALLED_PROVIDES_CACHE.clear()


def _declaration_file_stamp(
    path: Path,
) -> tuple[str, int, int, int, int, int] | None:
    """Return ``(abspath, dev, ino, mtime_ns, ctime_ns, size)`` or None."""
    abs_path = os.path.abspath(str(path))
    try:
        found = os.stat(abs_path)
    except OSError:
        return None
    return (
        abs_path,
        found.st_dev,
        found.st_ino,
        found.st_mtime_ns,
        found.st_ctime_ns,
        found.st_size,
    )


def _file_provides(
    path: Path, stamp: tuple[str, int, int, int, int, int]
) -> dict[str, frozenset[str]]:
    """Output keys provided by the steps in one declaration file, cached by stat."""
    cached = _PROVIDES_FILE_CACHE.get(stamp)
    if cached is not None:
        return cached
    data = _parsed(path, _text(path))
    targets = data.get("for", {})
    tables = [data]
    if isinstance(targets, dict):
        tables += [
            cast("dict[str, Any]", table)
            for table in cast("dict[str, Any]", targets).values()
            if isinstance(table, dict)
        ]
    local: dict[str, set[str]] = {}
    for table in tables:
        held = table.get("phases", {})
        if not isinstance(held, dict):
            continue
        for phase, steps in cast("dict[str, Any]", held).items():
            if not isinstance(steps, dict):
                continue
            for _step, declared in _step_tables(cast("dict[str, Any]", steps)).items():
                provides = declared.get("provides", {})
                if isinstance(provides, dict) and provides:
                    local.setdefault(phase, set()).update(
                        cast("dict[str, Any]", provides)
                    )
    frozen = {phase: frozenset(keys) for phase, keys in local.items()}
    _PROVIDES_FILE_CACHE[stamp] = frozen
    return frozen


def installed_provides(
    *, within: frozenset[str] | None = None
) -> dict[str, frozenset[str]]:
    """Every output key an installed extension or the base provides, by phase.

    Reads builtin steps and every installed extension's ``extension.toml``
    (or only those in *within* when given) without importing anything.
    Used to distinguish a read no extension of any set could ever provide
    (refused statically) from one whose provider is merely absent from a
    given package's set (skipped cleanly at runtime and shown in
    ``fm explain``).

    Raises:
        DeclarationError: when a declaration file does not parse.
    """
    from livery.footman import installed_entry_points
    from livery.workshop._steps import snapshot

    matched_files: list[tuple[str, str, Path, tuple[str, int, int, int, int, int]]] = []
    for entry in installed_entry_points("workshop.extensions"):
        if within is not None and entry.name not in within:
            continue
        path = declaration_file(entry.value.partition(":")[0])
        if path is None:
            continue
        stamp = _declaration_file_stamp(path)
        if stamp is None:
            continue
        matched_files.append((entry.name, entry.value, path, stamp))

    cache_key: tuple[Any, ...] = (
        within,
        tuple((name, value, stamp) for name, value, _path, stamp in matched_files),
    )
    cached = _INSTALLED_PROVIDES_CACHE.get(cache_key)
    if cached is not None:
        return dict(cached)

    found: dict[str, set[str]] = {}
    for record in snapshot(initial=True).values():
        if record.provides:
            found.setdefault(record.phase, set()).update(
                key for key, _kind in record.provides
            )
    for _name, _value, path, stamp in matched_files:
        for phase, keys in _file_provides(path, stamp).items():
            found.setdefault(phase, set()).update(keys)
    result = {phase: frozenset(keys) for phase, keys in found.items()}
    if len(_INSTALLED_PROVIDES_CACHE) >= _INSTALLED_PROVIDES_MAX and (
        cache_key not in _INSTALLED_PROVIDES_CACHE
    ):
        _INSTALLED_PROVIDES_CACHE.pop(next(iter(_INSTALLED_PROVIDES_CACHE)))
    _INSTALLED_PROVIDES_CACHE[cache_key] = result
    return dict(result)


def installed_steps() -> dict[str, str]:
    """Every installed step, ``<owner>:<phase>.<step>``, to the scope it runs at.

    The base's own steps, then each installed extension's
    ``[phases.<phase>.<step>]`` tables, its ``[for.<target>]`` tables'
    among them, read without judging the rest of the file and without
    importing anything. A step of a package-level phase runs once per
    package; a step of a workspace-level phase at the scope its table
    names, the workspace when it names none.

    Raises:
        DeclarationError: when a declaration file does not parse.
    """
    from livery.footman import installed_entry_points
    from livery.workshop._phases import PACKAGE_LEVEL, declared_phases
    from livery.workshop._steps import PACKAGE, WORKSPACE, snapshot

    builtin = snapshot(initial=True)
    found = {
        f"{record.extension}:{record.name}": record.scope for record in builtin.values()
    }
    phases = declared_phases()
    for entry in installed_entry_points("workshop.extensions"):
        path = declaration_file(entry.value.partition(":")[0])
        if path is None:
            continue
        data = _parsed(path, _text(path))
        targets = data.get("for", {})
        tables = [data]
        if isinstance(targets, dict):
            tables += [
                cast("dict[str, Any]", table)
                for table in cast("dict[str, Any]", targets).values()
                if isinstance(table, dict)
            ]
        for table in tables:
            held = table.get("phases", {})
            if not isinstance(held, dict):
                continue
            for phase, steps in cast("dict[str, Any]", held).items():
                if not isinstance(steps, dict):
                    continue
                spec = phases.get(phase)
                per_package = spec is not None and spec.level == PACKAGE_LEVEL
                for step, declared in _step_tables(
                    cast("dict[str, Any]", steps)
                ).items():
                    scope = (
                        PACKAGE
                        if per_package
                        else str(declared.get("scope", WORKSPACE))
                    )
                    found[f"{entry.name}:{phase}.{step}"] = scope
    return found


_DEFINED: dict[tuple[Path, str], frozenset[str]] = {}


def top_level_names(path: Path) -> frozenset[str]:
    """The names *path*'s module defines at its top level, read from its source.

    Its functions, classes, assignments and imports, those inside a
    top-level ``if`` or ``try`` among them. Parsed once per content.
    """
    text = _text(path)
    key = (path, text)
    found = _DEFINED.get(key)
    if found is None:
        tree = ast.parse(text, filename=str(path))
        found = frozenset(_defined(tree.body))
        _DEFINED[key] = found
    return found


def _defined(body: list[ast.stmt]) -> set[str]:
    names: set[str] = set()
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                names |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(
            node.target, ast.Name
        ):
            names.add(node.target.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names |= {
                alias.asname or alias.name.partition(".")[0] for alias in node.names
            }
        elif isinstance(node, ast.If):
            names |= _defined(node.body) | _defined(node.orelse)
        elif isinstance(node, ast.Try):
            names |= _defined(node.body) | _defined(node.orelse)
            for handler in node.handlers:
                names |= _defined(handler.body)
    return names


def defined_tasks(directory: Path) -> frozenset[str]:
    """The tasks the modules under *directory* define, ``<group>.<task>``, read by AST.

    The names `task_docs` reads, without their doc lines.
    """
    return frozenset(task_docs(directory))


def task_docs(directory: Path) -> dict[str, str]:
    """Each task the modules under *directory* define to its doc line, read by AST.

    A task is named ``<group>.<task>``. Its doc line is the first line
    of the function's docstring, which footman shows as the verb's
    help; empty for a function without one. A module-level
    ``<name> = group("<group>")`` defines a group, and
    ``<name> = <parent>.group("<sub>")`` one beneath another. A function
    decorated ``@<name>.task`` defines a task in that group, named by
    the decorator's ``name=`` or else as footman names it: the
    function's name, a trailing underscore dropped, underscores as
    dashes. One decorated ``@<name>.default`` is what the group itself
    runs, and has the group's name. A group another module defines is followed through
    ``from ... import``. Nothing is imported.
    """
    package = ".".join(directory.parts[-1:])
    modules: dict[str, ast.Module] = {}
    for path in sorted(directory.rglob("*.py"), key=lambda p: p.as_posix()):
        relative = path.relative_to(directory).with_suffix("")
        dotted = ".".join(part for part in relative.parts if part != "__init__")
        modules[dotted] = ast.parse(path.read_text("utf-8"), filename=str(path))
    groups: dict[tuple[str, str], str] = {}
    for _round in range(3):
        for dotted, tree in modules.items():
            for node in tree.body:
                found = _group_assigned(node, dotted, groups)
                if found is not None:
                    groups[(dotted, found[0])] = found[1]
        for dotted, tree in modules.items():
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.module is not None:
                    source = node.module.rpartition(f"{package}.")[2]
                    for alias in node.names:
                        group = groups.get((source, alias.name))
                        if group is not None:
                            groups.setdefault(
                                (dotted, alias.asname or alias.name), group
                            )
    tasks: dict[str, str] = {}
    for dotted, tree in modules.items():
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                call = decorator if isinstance(decorator, ast.Call) else None
                target = call.func if call is not None else decorator
                if not (
                    isinstance(target, ast.Attribute)
                    and target.attr in ("task", "default")
                    and isinstance(target.value, ast.Name)
                ):
                    continue
                group = groups.get((dotted, target.value.id))
                if group is None:
                    continue
                named = next(
                    (
                        keyword.value.value
                        for keyword in (call.keywords if call is not None else ())
                        if keyword.arg == "name"
                        and isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, str)
                    ),
                    node.name.rstrip("_").replace("_", "-"),
                )
                doc = (ast.get_docstring(node) or "").strip()
                address = group if target.attr == "default" else f"{group}.{named}"
                tasks[address] = doc.splitlines()[0] if doc else ""
    return tasks


def _group_assigned(
    node: ast.stmt, module: str, groups: dict[tuple[str, str], str]
) -> tuple[str, str] | None:
    """The variable and group *node* assigns: ``group``, ``Group``, ``<g>.group``."""
    target: ast.expr | None = None
    value: ast.expr | None = None
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target, value = node.targets[0], node.value
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        target, value = node.target, node.value
    if not (
        isinstance(target, ast.Name)
        and isinstance(value, ast.Call)
        and value.args
        and isinstance(value.args[0], ast.Constant)
        and isinstance(value.args[0].value, str)
    ):
        return None
    name = value.args[0].value
    func = value.func
    if isinstance(func, ast.Name) and func.id in ("group", "Group"):
        return target.id, name
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "group"
        and isinstance(func.value, ast.Name)
        and (module, func.value.id) in groups
    ):
        return target.id, f"{groups[(module, func.value.id)]}.{name}"
    return None


def registry_specs(package: str) -> tuple[RegistryKindSpec, ...]:
    """The ``[registries.<kind>]`` specs declared beside *package*."""
    path = declaration_file(package)
    if path is None:
        return ()
    return registry_specs_of(_parsed(path, _text(path)), path)


def registry_specs_of(data: dict[str, Any], path: Path) -> tuple[RegistryKindSpec, ...]:
    """Parse ``[registries.<kind>]`` declarations from parsed *data*."""
    from livery.workshop._registries import RESERVED_REGISTRY_KEYS, RegistryKindSpec

    raw = data.get("registries")
    if not raw:
        return ()
    if not isinstance(raw, dict):
        raise DeclarationError(f"{path}: [registries] must be a table")
    specs: list[RegistryKindSpec] = []
    for kind_name, table in raw.items():
        kind = str(kind_name).strip()
        if not kind or kind in RESERVED_REGISTRY_KEYS:
            raise DeclarationError(
                f"{path}: [registries.{kind}] uses a reserved policy key name;"
                f" reserved: {', '.join(sorted(RESERVED_REGISTRY_KEYS))}"
            )
        if not isinstance(table, dict):
            raise DeclarationError(f"{path}: [registries.{kind}] must be a table")
        env_raw = table.get("env-vars", ())
        env_vars = (
            tuple(str(item) for item in env_raw) if isinstance(env_raw, list) else ()
        )
        specs.append(
            RegistryKindSpec(
                kind=kind,
                env_vars=env_vars,
                protocol=str(table.get("protocol", "") or "").strip(),
                doc=str(table.get("doc", "") or "").strip(),
                credential_var=str(table.get("credential-var", "") or "").strip(),
                ecosystem_read=str(table.get("ecosystem-read", "") or "").strip(),
                ecosystem_publish=str(table.get("ecosystem-publish", "") or "").strip(),
                oidc_audience=str(table.get("oidc-audience", "") or "").strip(),
                oidc_reads_as=str(table.get("oidc-reads-as", "") or "").strip(),
                forge_simple_suffix=bool(table.get("forge-simple-suffix", False)),
                releases_fallback=bool(table.get("releases-fallback", False)),
                prerelease=bool(table.get("prerelease", False)),
            )
        )
    return tuple(specs)


def _registry_contract_keys(specs: tuple[RegistryKindSpec, ...]) -> list[Declared]:
    """Generate root ``[[registries.<kind>]]`` contract keys from *specs*."""
    from livery.workshop._contract_keys import Declared

    found: list[Declared] = []
    for spec in specs:
        kind = spec.kind
        list_doc = (
            spec.doc or f"ordered {kind} registry destinations ([[registries.{kind}]])"
        )
        found.append(Declared("root", f"registries.{kind}", ("list",), (), list_doc))
        found.append(
            Declared(
                "root",
                f"registries.{kind}[]",
                ("table",),
                (),
                (
                    f"one {kind} registry destination: a URL, local folder,"
                    " store = 'forge', or store = 'releases'"
                ),
            )
        )
        prefix = f"registries.{kind}[]"
        found.extend(
            [
                Declared(
                    "root",
                    f"{prefix}.audience",
                    ("str",),
                    (),
                    "OIDC token audience override when oidc = true",
                ),
                Declared(
                    "root",
                    f"{prefix}.oidc",
                    ("bool",),
                    (),
                    (
                        f"whether this {kind} destination authenticates with"
                        " OIDC trusted publishing"
                    ),
                ),
                Declared(
                    "root",
                    f"{prefix}.publish",
                    ("str",),
                    (),
                    (
                        f"upload endpoint for this {kind} registry;"
                        " defaults to url when absent"
                    ),
                ),
                Declared(
                    "root",
                    f"{prefix}.repository",
                    ("str",),
                    (),
                    "owner/repo for a read-only release store when store = 'releases'",
                ),
                Declared(
                    "root",
                    f"{prefix}.store",
                    ("str",),
                    ("releases", "forge"),
                    (
                        "use 'releases' for forge releases or 'forge' for the"
                        " active forge's hosted package registry; cannot be"
                        " combined with url, publish, repository, or verify-*"
                    ),
                ),
                Declared(
                    "root",
                    f"{prefix}.token-env",
                    ("str",),
                    (),
                    "environment variable carrying this entry's credential",
                ),
                Declared(
                    "root",
                    f"{prefix}.url",
                    ("str",),
                    (),
                    f"{kind} registry read address or local folder",
                ),
                Declared(
                    "root",
                    f"{prefix}.verify-issuer",
                    ("str",),
                    (),
                    (
                        "expected OIDC issuer URL when verify-scheme = 'sigstore'"
                        " (for example https://token.actions.githubusercontent.com)"
                    ),
                ),
                Declared(
                    "root",
                    f"{prefix}.verify-principal",
                    ("str",),
                    (),
                    ("expected signer principal (identity) when verify-scheme = 'ssh'"),
                ),
                Declared(
                    "root",
                    f"{prefix}.verify-scheme",
                    ("str",),
                    ("ssh", "sigstore"),
                    (
                        "required signature verification scheme when"
                        " store = 'releases' ('ssh' or 'sigstore')"
                    ),
                ),
                Declared(
                    "root",
                    f"{prefix}.verify-signers",
                    ("str",),
                    (),
                    (
                        "path to consumer allowed_signers file when"
                        " verify-scheme = 'ssh' (never fetched from the release)"
                    ),
                ),
                Declared(
                    "root",
                    f"{prefix}.verify-workflow",
                    ("str",),
                    (),
                    (
                        "expected workflow identity '<owner>/<repo>/<workflow-path>'"
                        " when verify-scheme = 'sigstore'"
                    ),
                ),
            ]
        )
        if spec.prerelease:
            found.append(
                Declared(
                    "root",
                    f"{prefix}.prerelease",
                    ("str",),
                    (
                        "disallow",
                        "allow",
                        "if-necessary",
                        "explicit",
                        "if-necessary-or-explicit",
                    ),
                    (
                        "prerelease resolution policy for this registry;"
                        " tool default when absent"
                    ),
                )
            )
    return found


def _parse_field_specs(
    raw: object, *, where: str, path: Path
) -> tuple[DestinationFieldSpec, ...]:
    from livery.workshop._contract_keys import TYPES
    from livery.workshop._destinations import DestinationFieldSpec

    if not raw:
        return ()
    if not isinstance(raw, dict):
        raise DeclarationError(f"{path}: {where} must be a table")
    specs: list[DestinationFieldSpec] = []
    for field_name, table in raw.items():
        name = str(field_name).strip()
        if not name or "." in name:
            raise DeclarationError(f"{path}: {where}.{name}: invalid field name")
        if not isinstance(table, dict):
            raise DeclarationError(
                f"{path}: {where}.{name}: field declaration must be a table"
            )
        types = table.get("types")
        if not (
            isinstance(types, list) and types and all(item in TYPES for item in types)
        ):
            raise DeclarationError(
                f"{path}: {where}.{name}: types must list one or more of"
                f" {', '.join(TYPES)}"
            )
        values = table.get("values", [])
        doc = table.get("doc", "")
        if not isinstance(values, list) or not isinstance(doc, str):
            raise DeclarationError(
                f"{path}: {where}.{name}: values must be a list of strings, doc a str"
            )
        specs.append(
            DestinationFieldSpec(
                name=name,
                types=tuple(str(item) for item in types),
                values=tuple(str(item) for item in values),
                doc=doc,
            )
        )
    return tuple(specs)


def destination_specs(
    package: str, *, extension: str = ""
) -> tuple[tuple[DestinationKindSpec, ...], tuple[DestinationProviderSpec, ...]]:
    """The ``[destinations]`` kinds and providers declared beside *package*."""
    path = declaration_file(package)
    if path is None:
        return (), ()
    return destination_specs_of(_parsed(path, _text(path)), path, extension=extension)


def destination_specs_of(
    data: dict[str, Any], path: Path, *, extension: str = ""
) -> tuple[tuple[DestinationKindSpec, ...], tuple[DestinationProviderSpec, ...]]:
    """Parse ``[destinations.kinds.*]`` and ``[destinations.providers.*]``."""
    from livery.workshop._destinations import (
        ENVELOPE_KEYS,
        DestinationKindSpec,
        DestinationProviderSpec,
    )

    raw = data.get("destinations")
    if not raw:
        return (), ()
    if not isinstance(raw, dict):
        raise DeclarationError(f"{path}: [destinations] must be a table")

    kinds: list[DestinationKindSpec] = []
    raw_kinds = raw.get("kinds") or {}
    if not isinstance(raw_kinds, dict):
        raise DeclarationError(f"{path}: [destinations.kinds] must be a table")
    for kind_name, table in raw_kinds.items():
        kind = str(kind_name).strip()
        if not kind or "." in kind:
            raise DeclarationError(f"{path}: [destinations.kinds.{kind}]: invalid name")
        if not isinstance(table, dict):
            raise DeclarationError(
                f"{path}: [destinations.kinds.{kind}] must be a table"
            )
        fields_specs = _parse_field_specs(
            table.get("fields"),
            where=f"[destinations.kinds.{kind}.fields]",
            path=path,
        )
        overlap = sorted({item.name for item in fields_specs} & ENVELOPE_KEYS)
        if overlap:
            raise DeclarationError(
                f"{path}: [destinations.kinds.{kind}.fields] cannot redeclare"
                f" core envelope key(s): {', '.join(overlap)}"
            )
        kinds.append(
            DestinationKindSpec(
                kind=kind,
                doc=str(table.get("doc", "") or "").strip(),
                fields=fields_specs,
                extension=extension,
            )
        )

    providers: list[DestinationProviderSpec] = []
    raw_providers = raw.get("providers") or {}
    if not isinstance(raw_providers, dict):
        raise DeclarationError(f"{path}: [destinations.providers] must be a table")
    for prov_name, table in raw_providers.items():
        name = str(prov_name).strip()
        if not name or "." in name:
            raise DeclarationError(
                f"{path}: [destinations.providers.{name}]: invalid name"
            )
        if not isinstance(table, dict):
            raise DeclarationError(
                f"{path}: [destinations.providers.{name}] must be a table"
            )
        target_kind = str(table.get("kind", "") or "").strip()
        if not target_kind:
            raise DeclarationError(
                f"{path}: [destinations.providers.{name}] must set 'kind'"
            )
        hosts_raw = table.get("hosts", ())
        hosts = (
            tuple(str(item) for item in hosts_raw)
            if isinstance(hosts_raw, list)
            else ()
        )
        iso_args_raw = table.get("isolated-args", ())
        iso_args = (
            tuple(str(item) for item in iso_args_raw)
            if isinstance(iso_args_raw, list)
            else ()
        )
        creds_raw = table.get("credentials", ())
        creds = (
            tuple(str(item) for item in creds_raw)
            if isinstance(creds_raw, list)
            else ()
        )
        vars_raw = table.get("vars", ())
        vars_tuple = (
            tuple(str(item) for item in vars_raw) if isinstance(vars_raw, list) else ()
        )
        opt_specs = _parse_field_specs(
            table.get("options"),
            where=f"[destinations.providers.{name}.options]",
            path=path,
        )
        extra_kwargs: dict[str, Any] = {}
        if "host_native" in DestinationProviderSpec.__dataclass_fields__:
            extra_kwargs["host_native"] = str(
                table.get("host-native", "") or ""
            ).strip()
        providers.append(
            DestinationProviderSpec(
                name=name,
                kind=target_kind,
                doc=str(table.get("doc", "") or "").strip(),
                local=bool(table.get("local", False)),
                hosts=hosts,
                main=str(table.get("main", "") or "").strip(),
                isolated=str(table.get("isolated", "") or "").strip(),
                isolated_package=str(table.get("isolated-package", "") or "").strip(),
                isolated_args=iso_args,
                environment=str(table.get("environment", "") or "").strip(),
                credentials=creds,
                vars=vars_tuple,
                options=opt_specs,
                extension=extension,
                **extra_kwargs,
            )
        )
    return tuple(kinds), tuple(providers)


def destination_contract_keys(package: str) -> tuple[Declared, ...]:
    """Root ``[[destinations.<kind>]]`` contract keys declared beside *package*."""
    path = declaration_file(package)
    if path is None:
        return ()
    return destination_contract_keys_of(_parsed(path, _text(path)), path)


def destination_contract_keys_for_specs(
    kinds: tuple[DestinationKindSpec, ...],
) -> tuple[Declared, ...]:
    """Generate root ``[[destinations.<kind>]]`` contract keys from *kinds*."""
    from livery.workshop._contract_keys import Declared

    if not kinds:
        return ()
    found: list[Declared] = []
    for spec in kinds:
        kind = spec.kind
        list_doc = (
            spec.doc or f"declared {kind} deployment targets ([[destinations.{kind}]])"
        )
        prefix = f"destinations.{kind}[]"
        found.extend(
            [
                Declared("root", f"destinations.{kind}", ("list",), (), list_doc),
                Declared(
                    "root",
                    prefix,
                    ("table",),
                    (),
                    f"one {kind} deployment target",
                ),
                Declared(
                    "root",
                    f"{prefix}.name",
                    ("str",),
                    (),
                    "unique logical target name",
                ),
                Declared(
                    "root",
                    f"{prefix}.path",
                    ("str",),
                    (),
                    "local built output directory or file to deploy",
                ),
                Declared(
                    "root",
                    f"{prefix}.provider",
                    ("str",),
                    (),
                    "deployment provider name handling this target in normal mode",
                ),
                Declared(
                    "root",
                    f"{prefix}.environment",
                    ("str",),
                    (),
                    "optional protected CI deployment environment override",
                ),
                Declared(
                    "root",
                    f"{prefix}.enabled",
                    ("bool",),
                    (),
                    "whether this target is active; true when absent",
                ),
                Declared(
                    "root",
                    f"{prefix}.trigger",
                    ("str",),
                    ("merge", "scheduled"),
                    "CI trigger deploying this target: merge (default) or scheduled",
                ),
                Declared(
                    "root",
                    f"{prefix}.build-task",
                    ("str",),
                    (),
                    (
                        "optional dotted workspace task run unprivileged"
                        " to produce path before deploy"
                    ),
                ),
                Declared(
                    "root",
                    f"{prefix}.hosts",
                    ("strs",),
                    ("github-actions", "gitea-actions", "gitlab-ci"),
                    (
                        "optional CI host allowlist; targets on other hosts"
                        " resolve as skipped"
                    ),
                ),
                Declared(
                    "root",
                    f"{prefix}.inputs",
                    ("strs",),
                    (),
                    (
                        "optional additional workspace-relative path globs whose"
                        " changes rebuild and redeploy this target on merge;"
                        " package targets automatically watch their package and"
                        " [[depends]] closure"
                    ),
                ),
                Declared(
                    "root",
                    f"{prefix}.options",
                    ("table",),
                    (),
                    "provider-specific options (ignored in local mode)",
                ),
                Declared(
                    "root",
                    f"{prefix}.options.*",
                    ("any",),
                    (),
                    "provider-specific option key validated by the selected provider",
                ),
            ]
        )
        for field_spec in spec.fields:
            found.append(
                Declared(
                    "root",
                    f"{prefix}.{field_spec.name}",
                    cast("tuple[Type, ...]", field_spec.types),
                    field_spec.values,
                    field_spec.doc,
                )
            )
    return tuple(found)


def destination_contract_keys_of(
    data: dict[str, Any], path: Path
) -> tuple[Declared, ...]:
    """Generate root ``[[destinations.<kind>]]`` contract keys from *data*."""
    kinds, _ = destination_specs_of(data, path)
    return destination_contract_keys_for_specs(kinds)


def registry_contract_keys(package: str) -> tuple[Declared, ...]:
    """Root ``[[registries.<kind>]]`` contract keys declared beside *package*."""
    path = declaration_file(package)
    if path is None:
        return ()
    return registry_contract_keys_of(_parsed(path, _text(path)), path)


def registry_contract_keys_for_specs(
    specs: tuple[RegistryKindSpec, ...],
) -> tuple[Declared, ...]:
    """Generate root ``[[registries.<kind>]]`` contract keys for *specs*."""
    return tuple(_registry_contract_keys(specs))


def registry_contract_keys_of(data: dict[str, Any], path: Path) -> tuple[Declared, ...]:
    """Generate root ``[[registries.<kind>]]`` contract keys from *data*."""
    if not data.get("registries"):
        return ()
    return registry_contract_keys_for_specs(registry_specs_of(data, path))


def contract_keys(package: str) -> tuple[Declared, ...]:
    """The contract keys the declaration beside *package* owns; empty without one.

    Read without judging the rest of the file, and without importing
    anything: the contract judge asks every installed extension.

    Raises:
        DeclarationError: when the file does not parse or a key's
            declaration is malformed.
    """
    path = declaration_file(package)
    if path is None:
        return ()
    return contract_keys_of(_parsed(path, _text(path)), path)


def contract_keys_of(
    data: dict[str, Any], path: Path, *, contracts: tuple[str, ...] = CONTRACTS
) -> tuple[Declared, ...]:
    """The contract keys *data*'s ``[contract]`` tables declare, judged."""
    found: list[Declared] = []
    for contract, table in data.get("contract", {}).items():
        if contract not in contracts:
            raise DeclarationError(
                f"{path}: [contract.{contract}] names no contract; an extension"
                f" declares keys in {', '.join(contracts)}"
            )
        found += _keys(cast("ContractKind", contract), table, (), path)
    return tuple(found)


#: The keys a contract key's own declaration holds. Under one of these
#: names a table is a key of its own, declared beneath: a query's
#: ``values`` is a key of ``extension.toml``, and its declaration is a
#: table.
_OWN = ("types", "values", "doc", "inheritable")


def _keys(
    contract: ContractKind, table: dict[str, Any], parts: tuple[str, ...], path: Path
) -> list[Declared]:
    from livery.workshop._contract_keys import TYPES, Declared

    where = f"[contract.{contract}{''.join('.' + part for part in parts)}]"
    found: list[Declared] = []
    own = {key for key in _OWN if key in table and not isinstance(table[key], dict)}
    if own:
        types = table.get("types") if "types" in own else None
        if not (
            isinstance(types, list)
            and types
            and all(kind in TYPES for kind in cast("list[object]", types))
        ):
            raise DeclarationError(
                f"{path}: {where} types is {types!r}; it lists one or more of"
                f" {', '.join(TYPES)}"
            )
        values = table.get("values", []) if "values" in own else []
        doc = table.get("doc", "") if "doc" in own else ""
        if not isinstance(values, list) or not isinstance(doc, str):
            raise DeclarationError(
                f"{path}: {where}: values is a list of strings, doc a string"
            )
        inheritable = table.get("inheritable", False) if "inheritable" in own else False
        if not isinstance(inheritable, bool):
            raise DeclarationError(f"{path}: {where}: inheritable is a bool")
        if inheritable and contract != "package":
            raise DeclarationError(
                f"{path}: {where}: inheritable applies only to [contract.package]"
            )
        found.append(
            Declared(
                contract,
                ".".join(parts),
                cast(
                    "tuple[Type, ...]",
                    tuple(str(kind) for kind in cast("list[object]", types)),
                ),
                tuple(str(value) for value in cast("list[object]", values)),
                doc,
                inheritable=inheritable,
            )
        )
    for key, value in table.items():
        if key in own:
            continue
        if not isinstance(value, dict) or "." in key:
            raise DeclarationError(
                f"{path}: {where} {key} is not a key's declaration; a key is a"
                " table with types, and values and doc where it has them"
            )
        found += _keys(contract, cast("dict[str, Any]", value), (*parts, key), path)
    return found
