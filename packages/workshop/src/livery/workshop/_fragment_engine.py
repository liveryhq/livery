"""Compose, render and deliver the files the extensions keep current.

Every piece of content an extension delivers into a workspace is a
[livery.workshop._fragment_engine.Fragment][]: an owner, a name, a
target path and the template its content renders from. `plan` turns the
listed extensions' fragments into one
[livery.workshop._fragment_engine.Output][] per file, and `apply`
writes them and records what it wrote; `drift` compares them with the
committed files instead.

How the fragments of one target combine depends on the target's type:

- a TOML file joins its fragments' tables in extension order;
- an ignore or attribute file joins their lines, each line once, and
  puts the repository's regions after every extension's lines;
- a JSON file merges their objects key by key;
- any other file has one owner.

The fragments apply in the order the caller gives: for a sync, the base
first, then the extensions in composition order, each after the ones it
requires, and the repository's own fragments last. For a single-owner
file, when two extensions both render it, the extension that requires
the other wins, and unrelated owners refuse naming both.

A target is a path at the root, or `package/<path>` for that path in
every package whose extensions include the owner.

The receipts in `.workshop-rendered`, at the root and in each package,
record the digest of each file as the engine last wrote it, its
regions left out, so an edit inside a region does not count as an
edit of the file. A file
whose fragments are gone is removed only while it still has those
bytes; a file edited since is kept and named as the repository's own,
and so is an edited file the engine would otherwise rewrite. Regions,
the repository's own lines between marker comments, are read from the
committed file and written back in place on every render.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

from livery.footman import fail, prog

PACKAGE_PREFIX = "package/"
"""The target prefix that names a path inside each package of the owner."""

PROJECT_FILES = ("pyproject.toml", ".vscode/settings.json", ".vscode/extensions.json")
"""The root project files a step's `[phases.<phase>.<step>.fragments]` may address."""

RENDERED_MANIFEST = ".workshop-rendered"
"""The receipt file, name to digest, at the root and in each package."""

ONCE_KEY = "$once"
"""The receipt key recording written-once files delivered in this directory."""

ANSWERS_KEY = "$answers"
"""The receipt key recording birth answers with no file trace in this directory."""

FORGE_CONFIG_KEY = "$workshop-config"
"""The receipt key pinning the synced ``workshop-config`` commit."""

AnswerValue = str | int | bool
"""A scalar birth answer recorded in a receipt."""

Composition = Literal["tables", "lines", "json", "whole"]
"""How the fragments of one target combine."""


@dataclass
class Receipts:
    """The committed receipts in one directory's `.workshop-rendered` file.

    Attributes:
        rendered: Kept rendered files in this directory, path to digest.
        once: Written-once files already delivered in this directory; a
            user-deleted file listed here is never written again.
        answers: Birth answers with no file trace recorded for this
            directory, option variable name to scalar value.
    """

    rendered: dict[str, str] = field(default_factory=dict)
    once: set[str] = field(default_factory=set)
    answers: dict[str, AnswerValue] = field(default_factory=dict)
    forge_config: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Fragment:
    """One piece of content an extension delivers.

    Exactly one of *content*, *source* and *dynamic* carries the
    template.

    Attributes:
        owner: The extension that ships it, by its listed name.
        name: The fragment's name, unique within its owner.
        target: The path it renders into, relative to the root, or
            `package/<path>` for every package of the owner.
        content: The template source as a string.
        source: A file in the extension's wheel holding the template.
        dynamic: A function of the render data returning the template
            source, for content no static template can express.
        contributes: Whether the fragment is data for its target's one
            template rather than text: its rendered content is a JSON
            object, merged by key with every other contribution to the
            target, and the template reads the result.
        once: Whether the fragment is written once: delivered when
            absent and not yet recorded in the directory's receipt, then
            owned by the workspace and never rewritten or compared.
        when: Optional guard expression over render data / birth answers
            (for example ``"command"`` or ``'package_type == "application"'``).
            When false, the fragment is skipped and not recorded.
    """

    owner: str
    name: str
    target: str
    content: str = ""
    source: Path | None = None
    dynamic: Callable[[Mapping[str, Any]], str] | None = field(
        default=None, compare=False
    )
    contributes: bool = False
    once: bool = False
    when: str = ""
    executable: bool = False
    extensions: tuple[str, ...] = ()
    step: str = ""

    @property
    def file(self) -> str:
        """Target path without the ``package/`` prefix."""
        return self.target.removeprefix(PACKAGE_PREFIX)

    @property
    def text(self) -> str:
        """Inline template source alias for step-contributed fragments."""
        return self.content

    @property
    def ref(self) -> str:
        """The fragment as errors and receipts name it: `<owner>:<name>`."""
        return f"{self.owner}:{self.name}"

    def template(self, data: Mapping[str, Any]) -> str:
        """The template source this fragment renders from."""
        if self.dynamic is not None:
            return self.dynamic(data)
        if self.source is not None:
            return self.source.read_text(encoding="utf-8")
        return self.content


@dataclass(frozen=True)
class Output:
    """One file as the engine renders it.

    Attributes:
        path: The file, relative to the workspace root, with `/`.
        body: The bytes the file should hold.
        owners: The fragments it was composed from, as `<owner>:<name>`,
            in the order they applied.
        link: The shipped file or directory the output links to instead
            of holding bytes; None for a written file.
        local: Whether the output belongs to this checkout alone and is
            never committed: a link into an installed wheel, a copy the
            agent reads. Its receipt is the checkout's own.
        once: Whether the output is written once: delivered when absent
            and unrecorded in `$once`, then owned by the workspace.
        executable: Whether the file is marked executable on POSIX
            (execute bits alongside read bits).
    """

    path: str
    body: bytes
    owners: tuple[str, ...]
    link: Path | None = None
    local: bool = False
    once: bool = False
    executable: bool = False


def composition(target: str) -> Composition:
    """How the fragments of *target* combine, by the file's type."""
    name = PurePosixPath(target).name
    if name.endswith(".toml"):
        return "tables"
    if name in (".gitignore", ".gitattributes") or name.endswith("ignore"):
        return "lines"
    if name.endswith(".json"):
        return "json"
    return "whole"


def _requires_transitive(
    owner: str, target: str, requires: Mapping[str, Sequence[str]]
) -> bool:
    """Whether *owner* requires *target*, transitively, per *requires*."""
    seen: set[str] = set()
    pending = list(requires.get(owner, ()))
    while pending:
        needed = pending.pop()
        if needed == target:
            return True
        if needed not in seen:
            seen.add(needed)
            pending.extend(requires.get(needed, ()))
    return False


def _nearest_owners(
    owners: Sequence[str], requires: Mapping[str, Sequence[str]]
) -> tuple[str, ...]:
    """Of *owners*, those no other listed owner requires, transitively."""
    implied: set[str] = set()
    for owner in owners:
        pending = list(requires.get(owner, ()))
        while pending:
            needed = pending.pop()
            if needed not in implied:
                implied.add(needed)
                pending.extend(requires.get(needed, ()))
    return tuple(owner for owner in dict.fromkeys(owners) if owner not in implied)


def _resolve(fragments: Sequence[Fragment], order: Sequence[str]) -> list[Fragment]:
    """Validate *fragments* against *order* and return them."""
    rank = {owner: index for index, owner in enumerate(order)}
    by_ref: dict[str, Fragment] = {}
    for fragment in fragments:
        if fragment.owner not in rank:
            fail(
                f"fragment {fragment.ref}: {fragment.owner} is not a listed"
                f" extension; the order is {', '.join(order)}"
            )
        if fragment.ref in by_ref:
            fail(
                f"fragment {fragment.ref} is shipped twice; a name is unique per owner"
            )
        by_ref[fragment.ref] = fragment
    return list(fragments)


def step_fragment(
    file: str,
    text: str,
    extensions: tuple[str, ...] = (),
    *,
    owner: str = "",
    step: str = "",
) -> Fragment:
    """Build a `Fragment` from a ``[phases.<phase>.<step>.fragments]`` entry."""
    target = f"{PACKAGE_PREFIX}{file}" if extensions else file
    contributes = not extensions and file in (
        ".vscode/settings.json",
        ".vscode/extensions.json",
    )
    when = f"step_enabled[{step!r}]" if step else ""
    return Fragment(
        owner=owner,
        name=f"step {step} {file}" if step else file,
        target=target,
        content=text,
        contributes=contributes,
        when=when,
        extensions=extensions,
        step=step,
    )


def verify_step_fragments(fragments: tuple[Fragment, ...], step: str) -> None:
    """Refuse a step fragment naming a file the render does not write.

    Raises:
        ValueError: naming the step, the file, and the files a step
            fragment may address.
    """
    for fragment in fragments:
        raw_file = fragment.file
        if raw_file in PROJECT_FILES:
            if fragment.extensions:
                raise ValueError(
                    f"step {step!r}: a fragment for {raw_file} applies to"
                    " the whole workspace and names no extension"
                )
            continue
        if fragment.extensions:
            continue
        raise ValueError(
            f"step {step!r}: a fragment for {raw_file!r} names a file the"
            f" render does not write; the project files are"
            f" {', '.join(PROJECT_FILES)}, and a fragment that names extensions is"
            " rendered in each package whose set holds one"
        )


def normalize_step_fragments(
    fragments: tuple[Fragment, ...], *, owner: str, step: str
) -> tuple[Fragment, ...]:
    """Bind *owner*, *step*, and ``step_enabled[...]`` guard onto step fragments."""
    return tuple(
        step_fragment(
            fragment.file,
            fragment.content,
            extensions=fragment.extensions,
            owner=owner,
            step=step,
        )
        for fragment in fragments
    )


def _render_lenient(text: str, data: Mapping[str, Any]) -> str:
    """Render *text* with *data* using lenient undefined handling for probes."""
    import minijinja

    from livery.workshop._queries import materialize_for_template

    environment = minijinja.Environment(
        keep_trailing_newline=True, undefined_behavior="lenient"
    )
    plain = json.loads(json.dumps(materialize_for_template(data, text), default=str))
    return environment.render_str(text, **plain)


def compose_project(
    data: Mapping[str, Any], *, owners: Collection[str] | None = None
) -> dict[str, str]:
    """Each project file's composed step fragments, by file, in step-name order."""
    from livery.workshop._steps import steps_by_name

    found: dict[str, str] = dict.fromkeys(PROJECT_FILES, "")
    steps = steps_by_name()
    for name in sorted(steps):
        record = steps[name]
        if owners is not None and record.extension not in owners:
            continue
        for fragment in record.fragments:
            if not fragment.extensions and fragment.file in PROJECT_FILES:
                rendered = _render_lenient(fragment.content, data)
                if found[fragment.file] and not found[fragment.file].endswith("\n\n"):
                    found[fragment.file] += "\n"
                found[fragment.file] += rendered
    return found


def package_files() -> tuple[str, ...]:
    """The per-package files the registered steps' fragments render, sorted."""
    from livery.workshop._steps import steps_by_name

    return tuple(
        sorted(
            {
                fragment.file
                for record in steps_by_name().values()
                for fragment in record.fragments
                if fragment.extensions
            }
        )
    )


def package_fragment(
    extensions: tuple[str, ...],
    file: str,
    *,
    owners: Collection[str] | None = None,
) -> tuple[str, str] | None:
    """Fragment text and step name rendered as *file* for a package's *extensions*."""
    from livery.workshop._steps import steps_by_name

    held = set(extensions)
    steps = steps_by_name()
    for name in sorted(steps):
        record = steps[name]
        if owners is not None and record.extension not in owners:
            continue
        for fragment in record.fragments:
            if fragment.file == file and held & set(fragment.extensions):
                return fragment.content, name
    return None


def compose_package(
    extensions: tuple[str, ...], file: str, data: Mapping[str, Any]
) -> str | None:
    """*file* rendered for a package holding *extensions*; None when no step owns it."""
    found = package_fragment(extensions, file)
    if found is None:
        return None
    text, _step = found
    return _render_lenient(text, data)


def _targets(
    fragment: Fragment,
    packages: Mapping[str, Sequence[str]],
    member_extensions: Mapping[str, Sequence[str]] | None = None,
) -> list[str]:
    """The root-relative paths *fragment* renders into."""
    if not fragment.target.startswith(PACKAGE_PREFIX):
        return [fragment.target]
    inner = fragment.target.removeprefix(PACKAGE_PREFIX)
    if fragment.extensions:
        source_map = packages if member_extensions is None else member_extensions
        wanted = frozenset(fragment.extensions)
        return [
            f"{package}/{inner}"
            for package, extensions in sorted(source_map.items())
            if wanted.intersection(extensions)
        ]
    return [
        f"{package}/{inner}"
        for package, extensions in sorted(packages.items())
        if fragment.owner in extensions
    ]


def _package_of(path: str, packages: Mapping[str, Sequence[str]]) -> str:
    """The package *path* lies in, or empty for the root."""
    if not packages or "/" not in path:
        return ""
    idx = path.rfind("/")
    while idx > 0:
        candidate = path[:idx]
        if candidate in packages:
            return candidate
        idx = path.rfind("/", 0, idx)
    return ""


def _digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


_ENVIRONMENT: Any = None
_COMPILED: set[str] = set()
_TEMPLATE_VARS: dict[str, frozenset[str] | None] = {}
_CACHE: dict[tuple[str, str | tuple[tuple[str, str], ...]], str] = {}
_REGION_SENTINEL = "-- workshop: region "
_REGION_SENTINEL_BYTES = b"-- workshop: region "
_JINJA_TAG_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)
_TAG_IDENT_RE = re.compile(r"(?<!\.)\b([A-Za-z_][A-Za-z0-9_]*)\b")


def _tag_identifiers(source: str) -> set[str]:
    """Identifiers appearing outside attribute accesses inside Jinja tags.

    MiniJinja's ``undeclared_variables_in_template`` omits variables that
    a template self-shadows with ``{% set x = x | default(...) %}``.
    Unioning top-level identifiers found in Jinja tags guarantees those
    inputs stay in the render scope and cache key.
    """
    names: set[str] = set()
    for match in _JINJA_TAG_RE.finditer(source):
        names.update(_TAG_IDENT_RE.findall(match.group(0)))
    return names


def _normalize_for_render(value: Any) -> Any:
    """Convert *value* into JSON-compatible primitives for minijinja directly."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _normalize_for_render(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_render(item) for item in value]
    return str(value)


def _has_jinja_syntax(source: str) -> bool:
    """Whether *source* contains any Jinja expression, statement, or comment tag."""
    return "{{" in source or "{%" in source or "{#" in source


def _compile_template(
    fragment: Fragment, source: str
) -> tuple[str, frozenset[str] | None]:
    """Compile *source* once and return ``(source_digest, undeclared_vars)``."""
    global _ENVIRONMENT
    source_digest = _digest(source.encode())
    if source_digest in _COMPILED:
        return source_digest, _TEMPLATE_VARS[source_digest]
    import minijinja

    if _ENVIRONMENT is None:
        _ENVIRONMENT = minijinja.Environment(
            keep_trailing_newline=True, undefined_behavior="strict"
        )
    try:
        _ENVIRONMENT.add_template(source_digest, source)
    except minijinja.TemplateError as error:
        fail(_template_error(fragment, error))
    found_vars = cast(
        "set[str]", _ENVIRONMENT.undeclared_variables_in_template(source_digest)
    )
    found_vars.update(_tag_identifiers(source))
    needed: frozenset[str] | None = (
        None if "debug" in found_vars else frozenset(found_vars)
    )
    _COMPILED.add(source_digest)
    _TEMPLATE_VARS[source_digest] = needed
    return source_digest, needed


def _digest_normalized(value: Any) -> str:
    """Stable SHA-256 digest of a JSON-normalized value."""
    return _digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


class _PlanRenderState:
    """Per-`plan` cache for template sources and normalized per-key data digests."""

    def __init__(
        self,
        data: Mapping[str, Any],
        package_data: Mapping[str, Mapping[str, Any]] | None,
    ) -> None:
        self.data = data
        self.package_data = package_data or {}
        self._sources: dict[Path, str] = {}
        self._base_plain: dict[str, Any] = {}
        self._base_digest: dict[str, str] = {}
        self._pkg_plain: dict[str, dict[str, Any]] = {}
        self._pkg_digest: dict[tuple[str, str], str] = {}
        self._seen_cache: dict[str, dict[str, Any]] = {}

    def template_source(self, fragment: Fragment, package: str) -> str:
        """Read *fragment*'s template source, caching wheel reads across packages."""
        if fragment.dynamic is not None:
            return fragment.dynamic(self.full_seen(package))
        if fragment.source is not None:
            cached = self._sources.get(fragment.source)
            if cached is None:
                cached = fragment.source.read_text(encoding="utf-8")
                self._sources[fragment.source] = cached
            return cached
        return fragment.content

    def full_seen(self, package: str) -> dict[str, Any]:
        """Full merged data mapping for *package* (or root when empty), built once."""
        cached = self._seen_cache.get(package)
        if cached is None:
            cached = (
                {**self.data, **self.package_data.get(package, {}), "package": package}
                if package
                else dict(self.data)
            )
            self._seen_cache[package] = cached
        return cached

    def _pkg_overlay(self, package: str) -> dict[str, Any]:
        cached = self._pkg_plain.get(package)
        if cached is None:
            raw = self.package_data.get(package)
            overlay: dict[str, Any] = (
                {k: _normalize_for_render(v) for k, v in raw.items()} if raw else {}
            )
            overlay["package"] = package
            self._pkg_plain[package] = overlay
            cached = overlay
        return cached

    def _base_value_and_digest(self, key: str) -> tuple[bool, Any, str]:
        if key not in self.data:
            return False, None, ""
        digest = self._base_digest.get(key)
        if digest is None:
            plain = _normalize_for_render(self.data[key])
            digest = _digest_normalized(plain)
            self._base_plain[key] = plain
            self._base_digest[key] = digest
            return True, plain, digest
        return True, self._base_plain[key], digest

    def render(
        self,
        fragment: Fragment,
        package: str,
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> str:
        """Render *fragment* for *package* using only the variables it references."""
        from livery.workshop._queries import materialize_for_template

        source = self.template_source(fragment, package)
        if not _has_jinja_syntax(source):
            return source
        source_digest, needed = _compile_template(fragment, source)
        if needed is None:
            seen = self.full_seen(package)
            if extra:
                seen = {**seen, **extra}
            return _render(fragment, seen, source=source)

        key_parts: list[tuple[str, str]] = []
        render_values: dict[str, Any] = {}
        pkg_overlay = self._pkg_overlay(package) if package else None
        for var in sorted(needed):
            if extra is not None and var in extra:
                plain_val = _normalize_for_render(extra[var])
                key_parts.append((var, _digest_normalized(plain_val)))
                render_values[var] = plain_val
            elif var == "queries" and "queries" in self.data:
                mat = materialize_for_template(
                    {"queries": self.data["queries"]}, source
                )
                plain_q = _normalize_for_render(mat.get("queries", {}))
                key_parts.append((var, _digest_normalized(plain_q)))
                render_values[var] = plain_q
            elif pkg_overlay is not None and var in pkg_overlay:
                p_key = (package, var)
                p_digest = self._pkg_digest.get(p_key)
                if p_digest is None:
                    p_digest = _digest_normalized(pkg_overlay[var])
                    self._pkg_digest[p_key] = p_digest
                key_parts.append((var, p_digest))
                render_values[var] = pkg_overlay[var]
            else:
                present, base_val, base_digest = self._base_value_and_digest(var)
                if present:
                    key_parts.append((var, base_digest))
                    render_values[var] = base_val

        scoped_key = (source_digest, tuple(key_parts))
        cached = _CACHE.get(scoped_key)
        if cached is not None:
            return cached
        import minijinja

        try:
            text = cast(
                "str", _ENVIRONMENT.render_template(source_digest, **render_values)
            )
        except minijinja.TemplateError as error:
            fail(_template_error(fragment, error))
        _CACHE[scoped_key] = text
        return text


#: What a template error's kind means, in a refusal's words. A kind not
#: named here is printed by its own name.
_TEMPLATE_ERRORS = {
    "SyntaxError": "the template does not parse",
    "UndefinedError": "the template uses a value its data does not have",
    "UnknownFilter": "the template uses a filter that does not exist",
    "UnknownTest": "the template uses a test that does not exist",
    "UnknownFunction": "the template calls a function that does not exist",
    "UnknownMethod": "the template calls a method that does not exist",
    "InvalidOperation": "the template does an operation its values do not allow",
}


def _template_error(fragment: Fragment, error: Any) -> str:
    """The refusal for a template that does not compile or render.

    Built from the error's ``kind`` and ``line``, the fields minijinja
    keeps stable; its message text changes between releases. Its
    ``detail``, where it gives one, follows in parentheses.
    """
    # The template is registered under its digest, which says nothing
    # to a reader; the fragment's name and the line do.
    kind = str(error.kind)
    said = _TEMPLATE_ERRORS.get(kind, kind)
    detail = f" ({error.detail})" if error.detail else ""
    return f"fragment {fragment.ref}, line {error.line}: {said}{detail}"


def _render(
    fragment: Fragment,
    data: Mapping[str, Any],
    *,
    source: str | None = None,
) -> str:
    """*fragment*'s text under *data*, rendered once per content and data."""
    from livery.workshop._queries import materialize_for_template

    text_source = fragment.template(data) if source is None else source
    if not _has_jinja_syntax(text_source):
        return text_source
    source_digest, needed = _compile_template(fragment, text_source)
    if needed is not None:
        key_parts: list[tuple[str, str]] = []
        render_values: dict[str, Any] = {}
        for var in sorted(needed):
            if var not in data:
                continue
            if var == "queries":
                mat = materialize_for_template(
                    {"queries": data["queries"]}, text_source
                )
                plain_val = _normalize_for_render(mat.get("queries", {}))
            else:
                plain_val = _normalize_for_render(data[var])
            key_parts.append((var, _digest_normalized(plain_val)))
            render_values[var] = plain_val
        scoped_key = (source_digest, tuple(key_parts))
        cached_scoped = _CACHE.get(scoped_key)
        if cached_scoped is not None:
            return cached_scoped
        import minijinja

        try:
            text = cast(
                "str", _ENVIRONMENT.render_template(source_digest, **render_values)
            )
        except minijinja.TemplateError as error:
            fail(_template_error(fragment, error))
        _CACHE[scoped_key] = text
        return text

    materialized = materialize_for_template(data, text_source)
    normalized = cast("dict[str, Any]", _normalize_for_render(materialized))
    key = (source_digest, _digest_normalized(normalized))
    if key in _CACHE:
        return _CACHE[key]
    import minijinja

    try:
        text = cast("str", _ENVIRONMENT.render_template(source_digest, **normalized))
    except minijinja.TemplateError as error:
        fail(_template_error(fragment, error))
    _CACHE[key] = text
    return text


def _merge(
    into: dict[str, Any],
    part: Mapping[str, Any],
    owners: dict[str, str],
    ref: str,
    *,
    requires: Mapping[str, Sequence[str]] | None = None,
) -> None:
    """Merge *part* into *into* by key; requiring owner wins, unrelated refuse."""
    reqs: Mapping[str, Sequence[str]] = requires or {}

    def walk(target: dict[str, Any], incoming: Mapping[str, Any], prefix: str) -> None:
        for key, value in incoming.items():
            where = f"{prefix}{key}"
            if key not in target:
                target[key] = value
                owners[where] = ref
            elif isinstance(target[key], dict) and isinstance(value, Mapping):
                walk(
                    cast("dict[str, Any]", target[key]),
                    cast("Mapping[str, Any]", value),
                    f"{where}.",
                )
            elif isinstance(target[key], list) and isinstance(value, list):
                merged = cast("list[Any]", target[key])
                merged.extend(item for item in value if item not in merged)
            elif target[key] != value:
                # A value arrives inside the object that first carried
                # it, so its owner is the nearest owned ancestor's.
                path = where.split(".")
                first = next(
                    owners[".".join(path[:end])]
                    for end in range(len(path), 0, -1)
                    if ".".join(path[:end]) in owners
                )
                first_owner = first.partition(":")[0]
                incoming_owner = ref.partition(":")[0]
                if _requires_transitive(incoming_owner, first_owner, reqs):
                    target[key] = value
                    owners[where] = ref
                elif _requires_transitive(first_owner, incoming_owner, reqs):
                    continue
                else:
                    fail(
                        f"{where} is set by both {first} and {ref};"
                        " neither requires the other"
                    )

    walk(into, part, "")


def _regions_apart(text: str) -> tuple[list[str], list[str]]:
    """*text*'s lines outside its regions, and its regions' lines.

    A region is the repository's, and it comes after every extension's
    content, whichever fragment carries the markers. The comment lines
    directly above a region's opening marker travel with it, since they
    explain it.
    """
    if _REGION_SENTINEL not in text:
        return text.splitlines(), []
    from livery.workshop._regions import regions_in

    lines = text.splitlines()
    moving: set[int] = set()
    for region in regions_in(text):
        first = region.first
        while first > 1 and lines[first - 2].lstrip().startswith(("#", "//")):
            first -= 1
        moving.update(range(first, region.last + 1))
    outside = [line for n, line in enumerate(lines, start=1) if n not in moving]
    inside = [line for n, line in enumerate(lines, start=1) if n in moving]
    return outside, inside


def _compose(
    path: str,
    parts: list[tuple[Fragment, str]],
    *,
    requires: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """The text of *path* from its rendered *parts*, in the order they apply."""
    kind = composition(path)
    if kind == "whole":
        if len(parts) > 1:
            names = " and ".join(fragment.ref for fragment, _text in parts)
            fail(
                f"{path} has one owner, and {names} both render it;"
                " neither requires the other"
            )
        return parts[0][1]
    if kind == "tables":
        from livery.workshop._toml import TOMLDecodeError, parse_toml_text

        kept: list[str] = []
        tail: list[str] = []
        for _fragment, text in parts:
            outside, inside = _regions_apart(text)
            kept.append("\n".join(outside).strip("\n") + "\n")
            tail.extend(inside)
        text = "\n".join(kept)
        if tail:
            text += "\n" + "\n".join(tail) + "\n"
        try:
            parse_toml_text(text)
        except TOMLDecodeError as error:
            names = ", ".join(fragment.ref for fragment, _text in parts)
            fail(f"{path}: the tables of {names} do not compose: {error}")
        return text
    if kind == "lines":
        seen: set[str] = set()
        lines: list[str] = []
        regions: list[str] = []
        for _fragment, text in parts:
            outside, inside = _regions_apart(text)
            regions.extend(inside)
            for line in outside:
                keyed = line.strip()
                if keyed and not keyed.startswith("#"):
                    if keyed in seen:
                        continue
                    seen.add(keyed)
                lines.append(line)
        return "\n".join([*lines, *regions]) + "\n"
    merged: dict[str, Any] = {}
    owners: dict[str, str] = {}
    for fragment, text in parts:
        try:
            part = json.loads(text)
        except ValueError as error:
            fail(f"{path}: fragment {fragment.ref} is not JSON: {error}")
        if not isinstance(part, dict):
            fail(f"{path}: fragment {fragment.ref} is not a JSON object")
        _merge(
            merged,
            cast("dict[str, Any]", part),
            owners,
            fragment.ref,
            requires=requires,
        )
    return json.dumps(merged, indent=2) + "\n"


def _collects(
    fragment: Fragment,
    data: Mapping[str, Any],
    *,
    source: str | None = None,
) -> bool:
    """Whether *fragment* is the template its target's contributions render into.

    It reads ``contributed`` or ``contributed_entries``. With nothing
    contributed it still renders, from an empty merge: composed as a
    plain part instead, its comments would read as broken JSON. A
    dynamic fragment is never asked, so it renders once.
    """
    if fragment.dynamic is not None:
        return False
    text = fragment.template(data) if source is None else source
    return "contributed" in text


def _entries(merged: Mapping[str, Any]) -> str:
    """*merged* as the members of a JSON object, two spaces in, each with its comma."""
    lines: list[str] = []
    for key, value in merged.items():
        body = json.dumps(value, indent=2).replace("\n", "\n  ")
        lines.append(f"  {json.dumps(key)}: {body},\n")
    return "".join(lines)


def _contributed(
    path: str,
    contributions: list[Fragment],
    data: Mapping[str, Any],
    *,
    requires: Mapping[str, Sequence[str]] | None = None,
    state: _PlanRenderState | None = None,
    package: str = "",
) -> dict[str, Any]:
    """The contributions to *path* merged by key, in the order they apply."""
    merged: dict[str, Any] = {}
    owners: dict[str, str] = {}
    for fragment in contributions:
        text = (
            state.render(fragment, package)
            if state is not None
            else _render(fragment, data)
        )
        try:
            part = json.loads(text)
        except ValueError as error:
            fail(f"{path}: contribution {fragment.ref} is not JSON: {error}")
        if not isinstance(part, dict):
            fail(f"{path}: contribution {fragment.ref} is not a JSON object")
        _merge(
            merged,
            cast("dict[str, Any]", part),
            owners,
            fragment.ref,
            requires=requires,
        )
    return merged


def _splice(rendered: str, committed: str) -> str:
    """*rendered* with each region's content taken from *committed*."""
    from livery.workshop._regions import regions_in

    kept = {region.name: region.content for region in regions_in(committed)}
    lines = rendered.split("\n")
    out: list[str] = []
    cursor = 0
    for region in regions_in(rendered):
        out.extend(lines[cursor : region.first])
        body = kept.get(region.name, region.content)
        out.extend(body.split("\n")[:-1] if body else [])
        cursor = region.last - 1
    out.extend(lines[cursor:])
    return "\n".join(out)


def _evaluate_when(
    expr: str,
    data: Mapping[str, Any],
    ref: str,
    *,
    kind: str = "fragment",
) -> bool:
    """Evaluate a `when` guard expression against *data*.

    Supports bare answer/variable names (kebab-case normalised to
    snake_case), subscript lookups on mappings and sequences, ``not`` /
    ``!``, ``and`` / ``or``, and comparisons (``==``, ``!=``, ``in``,
    ``not in``) against scalar, dict, or tuple/list literals. Missing
    variables and missing subscript keys evaluate to ``None`` (falsy).
    """
    text = expr.strip()
    if not text:
        return True
    # Normalise a bare kebab-case name or negated kebab-case name such
    # as "package-type" or "!my-flag" before AST parsing.
    negated = text.startswith("!")
    candidate = text[1:].strip() if negated else text
    if candidate.replace("-", "_").isidentifier():
        value = data.get(candidate.replace("-", "_"))
        return (not bool(value)) if negated else bool(value)
    if negated:
        text = f"not ({candidate})"
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as error:
        fail(f"{kind} {ref}: invalid `when` guard {expr!r}: {error.msg}")

    def eval_node(node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return data.get(node.id)
        if isinstance(node, ast.Subscript):
            base = eval_node(node.value)
            key = eval_node(node.slice)
            if isinstance(base, Mapping):
                return base.get(key)
            if isinstance(base, tuple | list) and isinstance(key, int):
                return base[key] if -len(base) <= key < len(base) else None
            return None
        if isinstance(node, ast.Dict):
            return {
                eval_node(k): eval_node(v)
                for k, v in zip(node.keys, node.values, strict=True)
                if k is not None
            }
        if isinstance(node, ast.Tuple | ast.List):
            return tuple(eval_node(item) for item in node.elts)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not bool(eval_node(node.operand))
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                last_and: Any = True
                for v in node.values:
                    last_and = eval_node(v)
                    if not last_and:
                        return last_and
                return last_and
            if isinstance(node.op, ast.Or):
                last_or: Any = False
                for v in node.values:
                    last_or = eval_node(v)
                    if last_or:
                        return last_or
                return last_or
        if isinstance(node, ast.Compare):
            left = eval_node(node.left)
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                right = eval_node(comparator)
                if isinstance(op, ast.Eq):
                    ok = left == right
                elif isinstance(op, ast.NotEq):
                    ok = left != right
                elif isinstance(op, ast.In):
                    if isinstance(right, str):
                        ok = isinstance(left, str) and left in right
                    elif isinstance(right, tuple | list):
                        ok = left in cast("tuple[object, ...] | list[object]", right)
                    elif isinstance(right, Mapping):
                        ok = left in right
                    else:
                        ok = False
                elif isinstance(op, ast.NotIn):
                    if isinstance(right, str):
                        ok = not (isinstance(left, str) and left in right)
                    elif isinstance(right, tuple | list):
                        ok = left not in cast(
                            "tuple[object, ...] | list[object]", right
                        )
                    elif isinstance(right, Mapping):
                        ok = left not in right
                    else:
                        ok = True
                else:
                    fail(f"{kind} {ref}: unsupported operator in `when` guard {expr!r}")
                if not ok:
                    return False
                left = right
            return True
        fail(f"{kind} {ref}: unsupported expression in `when` guard {expr!r}")

    return bool(eval_node(tree.body))


def _resolve_once_members(
    path: str,
    members: list[Fragment],
    overrides: Mapping[str, frozenset[str]],
) -> Fragment:
    """Choose the winning written-once fragment for *path*, refusing unrelated clashes.

    A fragment whose owner requires (or is a preset layered over) an
    earlier fragment's owner wins over that earlier fragment, and a
    later fragment from the same owner (such as a preset file over an
    extension's own starter) wins too. Two unrelated owners refuse,
    naming both.
    """
    winners: list[Fragment] = []
    for candidate in members:
        allowed = overrides.get(candidate.owner, frozenset())
        remaining: list[Fragment] = []
        for prior in winners:
            if prior.owner == candidate.owner or prior.owner in allowed:
                continue
            remaining.append(prior)
        remaining.append(candidate)
        winners = remaining
    if len(winners) > 1:
        names = " and ".join(fragment.ref for fragment in winners)
        fail(
            f"{path} has one owner, and {names} both render it;"
            " neither requires the other"
        )
    return winners[0]


def _render_path(
    fragment: Fragment,
    raw_path: str,
    data: Mapping[str, Any],
    *,
    state: _PlanRenderState | None = None,
    package: str = "",
) -> str:
    """Render template variables inside *raw_path* when it contains jinja markers."""
    if "{{" not in raw_path and "{%" not in raw_path:
        return raw_path
    path_fragment = Fragment(fragment.owner, f"{fragment.name} (path)", "", raw_path)
    if state is not None:
        return state.render(path_fragment, package)
    return _render(path_fragment, data)


def plan(
    root: Path,
    fragments: Sequence[Fragment],
    order: Sequence[str],
    data: Mapping[str, Any],
    *,
    packages: Mapping[str, Sequence[str]] | None = None,
    member_extensions: Mapping[str, Sequence[str]] | None = None,
    package_data: Mapping[str, Mapping[str, Any]] | None = None,
    overrides: Mapping[str, frozenset[str]] | None = None,
    requires: Mapping[str, Sequence[str]] | None = None,
    include_once: bool = True,
) -> tuple[Output, ...]:
    """Every file the listed fragments render, composed and with its regions kept.

    Args:
        root: The workspace root, where the committed files are read
            for their regions.
        fragments: What the listed extensions ship.
        order: The owners in the order they apply, the base first and
            the repository last.
        data: The render data every template sees. A package target
            also sees `package`, the package's path.
        packages: Each package's path, relative to the root, to the
            extensions it lists.
        member_extensions: Optional direct member extension map per package
            path used when targeting `extensions`-scoped step fragments.
        package_data: Render data for one package's files, by its
            path: what differs per package, such as its name and its
            release baseline.
        overrides: For written-once fragments, each owner to the lower
            owners its files may override (for example, extensions it
            requires, or extensions under a preset).
        requires: Each owner to the owners it requires, used to resolve
            single-owner file and JSON key conflicts by the
            requiring-extension-wins rule.
        include_once: Whether to render bodies of written-once (`once=True`)
            fragments. Pass False when callers discard written-once outputs
            (such as drift checks or local-only syncs) while preserving
            conflict checks and output ownership metadata.

    Returns:
        One output per file, sorted by path.

    Raises:
        Failed: for two unrelated owners of a one-owner file or JSON
            key, a template that does not render, and parts that do not
            compose.
    """
    packaged = dict(packages or {})
    override_map = dict(overrides or {})
    reqs: Mapping[str, Sequence[str]] = requires or {}
    rank = {owner: index for index, owner in enumerate(order)}
    state = _PlanRenderState(data, package_data)
    grouped: dict[str, list[Fragment]] = {}
    for fragment in _resolve(fragments, order):
        for raw_path in _targets(fragment, packaged, member_extensions):
            needs_when = bool(fragment.when)
            needs_path_render = "{{" in raw_path or "{%" in raw_path
            if needs_when or needs_path_render:
                package = _package_of(raw_path, packaged)
                seen = state.full_seen(package)
                if needs_when and not _evaluate_when(fragment.when, seen, fragment.ref):
                    continue
                path = _render_path(
                    fragment, raw_path, seen, state=state, package=package
                )
            else:
                path = raw_path
            grouped.setdefault(path, []).append(fragment)
    from livery.workshop._regions import regions_in

    outputs: list[Output] = []
    empty_contrib: dict[str, Any] = {"contributed": {}, "contributed_entries": ""}
    for path, members in sorted(grouped.items()):
        members.sort(key=lambda fragment: (rank[fragment.owner], fragment.step))
        package = _package_of(path, packaged)
        kept_members = [fragment for fragment in members if not fragment.once]
        once_members = [fragment for fragment in members if fragment.once]
        if once_members and not kept_members:
            winner = _resolve_once_members(path, once_members, override_map)
            if not include_once:
                outputs.append(
                    Output(
                        path,
                        b"",
                        (winner.ref,),
                        once=True,
                        executable=winner.executable,
                    )
                )
                continue
            source = winner.source
            if (
                source is not None
                and winner.dynamic is None
                and not source.name.endswith(".jinja")
            ):
                body = source.read_bytes()
            else:
                text = state.render(winner, package)
                if not winner.when and not text.strip():
                    continue
                body = text.encode("utf-8")
            outputs.append(
                Output(
                    path,
                    body,
                    (winner.ref,),
                    once=True,
                    executable=winner.executable,
                )
            )
            continue
        active = kept_members if kept_members else members
        committed = root / path
        committed_text: str | None = None
        committed_regions: dict[str, str] = {}
        contributions = [fragment for fragment in active if fragment.contributes]
        templates = [fragment for fragment in active if not fragment.contributes]
        needs_regions_var = any(
            "regions" in state.template_source(t, package)
            for t in templates
            if t.dynamic is None
        )
        if needs_regions_var and committed.is_file():
            committed_text = committed.read_text(encoding="utf-8")
            if _REGION_SENTINEL in committed_text:
                committed_regions = {
                    r.name: r.content for r in regions_in(committed_text)
                }
        single_template_source = (
            state.template_source(templates[0], package)
            if len(templates) == 1 and templates[0].dynamic is None
            else None
        )
        if contributions or (
            len(templates) == 1
            and _collects(
                templates[0],
                state.data,
                source=single_template_source,
            )
        ):
            if len(templates) != 1:
                fail(
                    f"{path}: contributions need one template to render them;"
                    f" it has {len(templates)}"
                )
            merged = _contributed(
                path,
                contributions,
                state.data,
                requires=reqs,
                state=state,
                package=package,
            )
            text = state.render(
                templates[0],
                package,
                extra={
                    "contributed": merged,
                    "contributed_entries": _entries(merged),
                    "regions": committed_regions,
                },
            )
        else:
            if composition(path) == "whole" and len(active) > 1:
                if all(f.step for f in active):
                    active = [min(active, key=lambda f: f.step)]
                else:
                    winners = _nearest_owners([f.owner for f in active], reqs)
                    winning = [f for f in active if f.owner in winners]
                    if len(winning) == 1:
                        active = winning
                    else:
                        competing = winning if winning else active
                        names = " and ".join(fragment.ref for fragment in competing)
                        fail(
                            f"{path} has one owner, and {names} both render it;"
                            " neither requires the other"
                        )
            render_extra = {**empty_contrib, "regions": committed_regions}
            parts = [
                (fragment, state.render(fragment, package, extra=render_extra))
                for fragment in active
            ]
            text = _compose(path, parts, requires=reqs)
        if _REGION_SENTINEL in text:
            if committed_text is None and committed.is_file():
                committed_text = committed.read_text(encoding="utf-8")
            if committed_text is not None:
                text = _splice(text, committed_text)
        outputs.append(
            Output(
                path,
                text.encode(),
                tuple(
                    f"{fragment.owner}:step {fragment.step} {package}"
                    if (fragment.step and fragment.extensions and package)
                    else fragment.ref
                    for fragment in active
                ),
                executable=any(fragment.executable for fragment in active),
            )
        )
    return tuple(outputs)


def _owned(body: bytes) -> str:
    """The digest of what the engine owns in *body*: everything but its regions.

    A region's lines are the repository's, so an edit inside one is not
    an edit of the engine's file, and a receipt never records them.
    """
    if _REGION_SENTINEL_BYTES not in body:
        return _digest(body)
    from livery.workshop._regions import regions_in

    text = body.decode("utf-8", errors="replace")
    regions = regions_in(text)
    if not regions:
        return _digest(body)
    lines = text.split("\n")
    inside = {n for r in regions for n in range(r.first + 1, r.last)}
    kept = [line for number, line in enumerate(lines, start=1) if number not in inside]
    return _digest("\n".join(kept).encode())


def _committed(path: Path) -> bytes:
    """*path*'s bytes with LF line endings, as the engine writes and compares them.

    A Windows checkout may hold CRLF where the repository has LF; the
    file is the same file, so neither an edit nor drift.
    """
    return path.read_bytes().replace(b"\r\n", b"\n")


def read_receipts(directory: Path) -> Receipts:
    """The receipt book in *directory*: kept digests, written-once paths, answers."""
    path = directory / RENDERED_MANIFEST
    return receipts_book_from(path.read_text("utf-8")) if path.is_file() else Receipts()


def receipts_book_from(text: str) -> Receipts:
    """Parse *text* into a `Receipts` book; empty for invalid or non-object JSON."""
    try:
        loaded = json.loads(text)
    except ValueError:
        return Receipts()
    if not isinstance(loaded, dict):
        return Receipts()
    rendered: dict[str, str] = {}
    once: set[str] = set()
    answers: dict[str, AnswerValue] = {}
    forge_config: dict[str, str] = {}
    for key, value in cast("dict[object, object]", loaded).items():
        name = str(key)
        if name == ONCE_KEY and isinstance(value, list):
            once = {str(item) for item in cast("list[object]", value)}
        elif name == ANSWERS_KEY and isinstance(value, dict):
            for ans_key, ans_val in cast("dict[object, object]", value).items():
                if isinstance(ans_val, str | int | bool):
                    answers[str(ans_key)] = ans_val
        elif name == FORGE_CONFIG_KEY and isinstance(value, dict):
            for cfg_key, cfg_val in cast("dict[object, object]", value).items():
                if isinstance(cfg_val, str):
                    forge_config[str(cfg_key)] = cfg_val
        elif not name.startswith("$") and isinstance(value, str):
            rendered[name] = value
    return Receipts(
        rendered=rendered, once=once, answers=answers, forge_config=forge_config
    )


def write_receipts(directory: Path, book: Receipts) -> None:
    """Write *book* into *directory*'s receipt file, removing it when empty."""
    path = directory / RENDERED_MANIFEST
    if (
        not book.rendered
        and not book.once
        and not book.answers
        and not book.forge_config
    ):
        if path.is_file():
            path.unlink()
        return
    payload: dict[str, Any] = {}
    if book.answers:
        payload[ANSWERS_KEY] = dict(sorted(book.answers.items()))
    if book.once:
        payload[ONCE_KEY] = sorted(book.once)
    if book.forge_config:
        payload[FORGE_CONFIG_KEY] = dict(sorted(book.forge_config.items()))
    for name, digest in sorted(book.rendered.items()):
        payload[name] = digest
    directory.mkdir(parents=True, exist_ok=True)
    _write_changed(path, (json.dumps(payload, indent=2) + "\n").encode())


def read_forge_config_pin(directory: Path) -> dict[str, str]:
    """Pinned ``workshop-config`` metadata (forge, owner, sha), empty when absent."""
    return read_receipts(directory).forge_config


def write_forge_config_pin(directory: Path, pin: Mapping[str, str] | None) -> None:
    """Record or clear the synced ``workshop-config`` pin in ``.workshop-rendered``."""
    book = read_receipts(directory)
    book.forge_config = dict(pin) if pin else {}
    write_receipts(directory, book)


def read_once(directory: Path) -> set[str]:
    """Written-once file paths already delivered in *directory*."""
    return read_receipts(directory).once


def read_answers(directory: Path) -> dict[str, AnswerValue]:
    """Recorded traceless birth answers in *directory*."""
    return read_receipts(directory).answers


def write_answers(directory: Path, answers: Mapping[str, AnswerValue]) -> None:
    """Record *answers* in *directory*'s receipt, preserving kept and once entries."""
    book = read_receipts(directory)
    book.answers = dict(answers)
    write_receipts(directory, book)


def read_rendered(directory: Path) -> dict[str, str]:
    """The kept file receipts in *directory*, name to digest; empty without any."""
    return read_receipts(directory).rendered


def receipts_from(text: str) -> dict[str, str]:
    """The kept file receipts *text* spells, name to digest; empty for anything else."""
    return receipts_book_from(text).rendered


def receipt_of(path: Path) -> str | None:
    """The receipt *path* earns as it stands, its regions left out; None if absent."""
    return _owned(_committed(path)) if path.is_file() else None


def merge_receipts(
    base: Mapping[str, str],
    ours: Mapping[str, str],
    theirs: Mapping[str, str],
    *,
    beside: Path,
) -> dict[str, str]:
    """Two sides' kept file receipts merged key by key, over the *base* they share.

    A receipt one side changed takes that side's digest, a removal
    included, and one both changed alike takes it too. One both
    changed differently takes the digest of its file as the merge left
    it in *beside*, the directory the receipts describe, and goes when
    the file did: a digest that does not match its file reads as the
    repository's edit, and the next render would keep that file instead
    of rewriting it.
    """
    merged: dict[str, str] = {}
    for name in sorted({*base, *ours, *theirs}):
        was, mine, yours = base.get(name), ours.get(name), theirs.get(name)
        if mine == yours or yours == was:
            chosen = mine
        elif mine == was:
            chosen = yours
        else:
            chosen = receipt_of(beside / name)
        if chosen is not None:
            merged[name] = chosen
    return merged


def merge_receipt_books(
    base: Receipts,
    ours: Receipts,
    theirs: Receipts,
    *,
    beside: Path,
) -> Receipts:
    """Three-way merge of two `Receipts` books over *base*, beside *beside*."""
    rendered = merge_receipts(
        base.rendered, ours.rendered, theirs.rendered, beside=beside
    )
    removed = (base.once - ours.once) | (base.once - theirs.once)
    once = (ours.once | theirs.once) - removed
    answers: dict[str, AnswerValue] = {}
    for name in sorted({*base.answers, *ours.answers, *theirs.answers}):
        was = base.answers.get(name)
        mine = ours.answers.get(name)
        yours = theirs.answers.get(name)
        if mine == yours or yours == was:
            chosen = mine
        elif mine == was:
            chosen = yours
        else:
            chosen = mine
        if chosen is not None:
            answers[name] = chosen
    forge_config = (
        dict(theirs.forge_config)
        if ours.forge_config == base.forge_config
        else dict(ours.forge_config)
    )
    return Receipts(
        rendered=rendered, once=once, answers=answers, forge_config=forge_config
    )


def write_rendered(directory: Path, receipts: Mapping[str, str]) -> None:
    """Write kept receipts, preserving `$once` and `$answers`, or remove when empty."""
    book = read_receipts(directory)
    book.rendered = dict(receipts)
    write_receipts(directory, book)


def _write_changed(path: Path, body: bytes) -> None:
    """Write *body* to *path*, unless the file already holds it.

    A sync that changes nothing then opens no receipt file for writing.
    A write of equal bytes still moves the file's modification time, and
    a workspace has one receipt file for each directory the engine writes
    into.
    """
    if path.is_file() and _committed(path) == body:
        return
    path.write_bytes(body)


def _ensure_executable(target: Path) -> None:
    """Set execute bits alongside read bits on POSIX; no-op on Windows."""
    if sys.platform == "win32":
        return
    mode = target.stat().st_mode
    want = mode | ((mode & 0o444) >> 2)
    if want != mode:
        target.chmod(want)


def _write(root: Path, output: Output, recorded: str | None) -> tuple[bool, str]:
    """Write *output* when its receipt allows; whether the file holds it, and the line.

    A missing file is written, and a file whose bytes are still what the
    engine last wrote, *recorded*, is rewritten. A file edited since is
    kept, and so is one with no receipt whose bytes differ: the file
    then does not hold the output, and the line names it. The line is
    empty when the file already holds the output.
    """
    target = root / output.path
    if not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(output.body)
        if output.executable:
            _ensure_executable(target)
        return True, f"  wrote {output.path}"
    existing = _committed(target)
    if existing == output.body:
        if output.executable:
            _ensure_executable(target)
        return True, ""
    if recorded is not None and _owned(existing) == recorded:
        target.write_bytes(output.body)
        if output.executable:
            _ensure_executable(target)
        return True, f"  updated {output.path}"
    return False, (
        f"  kept {output.path}: edited here, so it is not rewritten;"
        " delete it to take the rendered file"
    )


def write_root_file(root: Path, output: Output) -> list[str]:
    """Write one file at the root as `apply` writes it, and its receipt; the lines.

    *output* is a file a commit holds, at the root, never in a package.
    Every other file and receipt stays as it is: unlike `apply`, this
    withdraws nothing, so it writes one file while the rest of the
    delivery waits. A file edited here is kept and named, as `apply`
    keeps it.
    """
    receipts = read_rendered(root)
    held, line = _write(root, output, receipts.get(output.path))
    if held:
        receipts[output.path] = _owned(output.body)
        write_rendered(root, receipts)
    return [line] if line else []


def _prune_empty_parents(directory: Path, stop_at: Path) -> None:
    """Remove empty parent directories from *directory* up to (excluding) *stop_at*."""
    current = directory
    boundary = stop_at.resolve()
    while current.resolve() != boundary and boundary in current.resolve().parents:
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def apply(
    root: Path,
    outputs: Sequence[Output],
    *,
    packages: Sequence[str] = (),
    write_local: bool = True,
) -> list[str]:
    """Write *outputs*, withdraw what is gone, and say what changed.

    A kept file is written when it is missing, and rewritten when its
    bytes are still what the engine last wrote. A file edited since is
    kept and named, and so is a file the engine has no receipt for whose
    bytes differ. A receipted kept file no output renders any more is
    removed when unedited (along with any now-empty parent directories)
    and kept and named otherwise; either way its receipt goes, so a kept
    file is the repository's from then on.

    A written-once file (`output.once`) is written when absent and not
    yet recorded in `$once`, then recorded in `$once` and never written
    or removed again, so a user-deleted file stays deleted.

    Args:
        root: The workspace root.
        outputs: What `plan` rendered.
        packages: The package paths whose receipts the engine keeps,
            relative to the root.
        write_local: Whether to write checkout-local outputs and
            `.workshop/rendered/receipts.json`. Pass `False` when
            applying into a package directory rather than a workspace
            root.

    Returns:
        One line per file written, removed or kept, in path order.
    """
    lines = (
        _apply_local(root, [output for output in outputs if output.local])
        if write_local
        else []
    )
    outputs = [output for output in outputs if not output.local]
    homes = ["", *sorted(packages, key=len, reverse=True)]

    def home_of(path: str) -> str:
        for home in homes[1:]:
            if path.startswith(f"{home}/"):
                return home
        return ""

    books = {home: read_receipts(root / home) for home in homes}
    rendered: set[str] = set()
    for output in outputs:
        home = home_of(output.path)
        name = output.path.removeprefix(f"{home}/") if home else output.path
        if output.once:
            if name in books[home].once:
                continue
            target = root / output.path
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(output.body)
                lines.append(f"  wrote {output.path}")
            books[home].once.add(name)
            continue
        rendered.add(output.path)
        held, line = _write(root, output, books[home].rendered.get(name))
        if line:
            lines.append(line)
        if held:
            books[home].rendered[name] = _owned(output.body)
    for home in homes:
        home_dir = root / home
        for name, recorded in sorted(books[home].rendered.items()):
            path = f"{home}/{name}" if home else name
            if path in rendered:
                continue
            del books[home].rendered[name]
            target = root / path
            if not target.is_file():
                continue
            if _owned(_committed(target)) == recorded:
                target.unlink()
                _prune_empty_parents(target.parent, home_dir)
                lines.append(f"  removed {path}: no listed extension renders it")
            else:
                lines.append(
                    f"  kept {path}: no listed extension renders it, and it was"
                    " edited here, so it stays as the repository's own"
                )
        write_receipts(home_dir, books[home])
    return sorted(lines, key=lambda line: line.split()[1])


LOCAL_RECEIPT = ".workshop/rendered/receipts.json"
"""The checkout's own receipts: what the engine linked or copied for it alone.

Written by every delivery, empty when there is nothing of its own, so
its presence says the checkout's own files were delivered at all; a
checkout without it never had them, which the per-command repair reads
([livery.workshop._reconcile.current][]).
"""

_IGNORE_HEADER = (
    "# Managed by `{prog} sync`: the entries below are linked or copied from\n"
    "# the listed extensions. The list is self-scoped: an entry you add\n"
    "# yourself is not ignored and commits normally.\n"
)


def local_receipts(root: Path) -> dict[str, str]:
    """What the engine linked or copied for this checkout alone, path to receipt."""
    return _read_local(root)


def _read_local(root: Path) -> dict[str, str]:
    path = root / LOCAL_RECEIPT
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text("utf-8"))
    except ValueError:
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(k): str(v) for k, v in cast("dict[object, object]", loaded).items()}


def _write_local(root: Path, receipts: Mapping[str, str]) -> None:
    path = root / LOCAL_RECEIPT
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_changed(
        path, (json.dumps(dict(sorted(receipts.items())), indent=2) + "\n").encode()
    )


def apply_untracked(root: Path, outputs: Sequence[Output]) -> list[str]:
    """Write the local *outputs* git does not track, and nothing else.

    The write `fm sync --locked` makes: a checkout's own files (the
    agent's fragments, skills and settings) are made current, and no
    file a commit holds is written, removed or receipted. A local
    output git tracks is left as it is; the drift check names it.
    """
    # Even with nothing of its own, the delivery runs: it withdraws what
    # an earlier one wrote and leaves the receipt that says it ran.
    local = [output for output in outputs if output.local]
    tracked = set(tracked_local(root, local))
    return _apply_local(
        root, [output for output in local if output.path not in tracked]
    )


def tracked_local(root: Path, outputs: Sequence[Output]) -> list[str]:
    """The local outputs among *outputs* that git tracks, in path order.

    A local output is the checkout's own, written for it alone and
    ignored through its directory's managed `.gitignore`; a tracked one
    was committed before that, and stays tracked whatever the ignore
    file says. Empty when git cannot answer.
    """
    from livery import git

    local = [output.path for output in outputs if output.local]
    if not local:
        return []
    try:
        return sorted(set(git.ls_files(root, *local)) & set(local))
    except git.GitError:
        return []


def _apply_local(root: Path, outputs: Sequence[Output]) -> list[str]:
    """Link or write the checkout's own outputs, and withdraw what is gone.

    A link goes through the materialiser's mechanism: a relative symlink,
    a junction or a copy where links are refused, an identical copy
    reclaimed, an edited one kept as an override. Its receipt says `link`,
    or the copy's digest. A written local file follows the committed
    rule. A receipted entry nothing renders any more is removed while it
    is a link or an unedited copy, and kept and named otherwise. Each
    directory holding local entries outside `.workshop/` gets a
    self-scoped `.gitignore` naming them, so an override commits.
    """
    from livery.workshop import _materialise

    receipts = _read_local(root)
    lines: list[str] = []
    ours: dict[Path, list[str]] = {}
    seen: set[str] = set()
    for output in outputs:
        seen.add(output.path)
        target = root / output.path
        recorded = receipts.get(output.path)
        if output.link is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            overrides: list[str] = []
            reclaimed: list[str] = []
            copied = recorded if recorded not in (None, "link") else None
            mine, mode = _materialise._entry(
                target, output.link, overrides, reclaimed, copied_digest=copied
            )
            if not mine:
                lines.append(
                    f"  kept {output.path}: edited here, so it is not replaced;"
                    " delete it to take the shipped one"
                )
                receipts.pop(output.path, None)
                ours.setdefault(target.parent, [])
                continue
            if reclaimed:
                lines.append(f"  reclaimed {output.path}: a committed copy of it")
            elif mode:
                lines.append(f"  {mode} {output.path}")
            receipts[output.path] = (
                "link"
                if _materialise._is_link(target)
                else _materialise._digest(target)
            )
        else:
            if _materialise._is_link(target):
                # A link would take an editor's write into the wheel, so a
                # written local file is always a copy.
                _materialise._remove(target)
                target.write_bytes(output.body)
                lines.append(f"  wrote {output.path} in place of a link")
            elif not target.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(output.body)
                lines.append(f"  wrote {output.path}")
            elif (existing := _committed(target)) == output.body:
                pass
            elif recorded is not None and _owned(existing) == recorded:
                target.write_bytes(output.body)
                lines.append(f"  updated {output.path}")
            else:
                lines.append(
                    f"  kept {output.path}: edited here, so it is not rewritten;"
                    " delete it to take the rendered file"
                )
                receipts.pop(output.path, None)
                ours.setdefault(target.parent, [])
                continue
            receipts[output.path] = _owned(output.body)
        ours.setdefault(target.parent, []).append(target.name)
    for path, recorded in sorted(receipts.items()):
        if path in seen:
            continue
        del receipts[path]
        target = root / path
        if _materialise._is_link(target):
            _materialise._remove(target)
            lines.append(f"  removed {path}: no listed extension ships it")
        elif target.exists():
            if _materialise._digest(target) == recorded or (
                target.is_file() and _owned(_committed(target)) == recorded
            ):
                _materialise._remove(target)
                lines.append(f"  removed {path}: no listed extension ships it")
            else:
                lines.append(
                    f"  kept {path}: no listed extension ships it, and it was"
                    " edited here, so it stays as the repository's own"
                )
        ours.setdefault(target.parent, [])
    workshop = root / ".workshop"
    for directory, names in ours.items():
        if directory == workshop or workshop in directory.parents:
            continue
        ignore = directory / ".gitignore"
        if not names:
            if ignore.is_file() and ignore.read_text(encoding="utf-8").startswith(
                _IGNORE_HEADER.format(prog=prog())
            ):
                ignore.unlink()
            continue
        body = _IGNORE_HEADER.format(prog=prog()) + "".join(
            f"/{name}\n" for name in sorted(names)
        )
        body += "/.gitignore\n"
        if not ignore.is_file() or ignore.read_text(encoding="utf-8") != body:
            ignore.write_text(body, encoding="utf-8", newline="\n")
    _write_local(root, receipts)
    return lines


def drift(
    root: Path, outputs: Sequence[Output], *, packages: Sequence[str] = ()
) -> list[str]:
    """One line per file whose committed bytes are not what it renders.

    A receipted file no output renders any more is drift too while it is
    unedited, since the next apply removes it; an edited one is the
    repository's and says nothing.
    """
    lines: list[str] = []
    # What a checkout holds for itself alone is never committed, and
    # written-once files belong to the workspace once delivered, so the
    # gate judges neither.
    outputs = [output for output in outputs if not output.local and not output.once]
    rendered = {output.path for output in outputs}
    for home in ["", *packages]:
        for name, recorded in sorted(read_rendered(root / home).items()):
            path = f"{home}/{name}" if home else name
            target = root / path
            if path in rendered or not target.is_file():
                continue
            if _owned(_committed(target)) == recorded:
                lines.append(
                    f"  {path}: written for an owner no longer listed;"
                    f" `{prog()} sync` removes it"
                )
    for output in outputs:
        target = root / output.path
        if not target.is_file():
            lines.append(f"  {output.path}: missing; `{prog()} sync` writes it")
        elif _committed(target) != output.body:
            owners = ", ".join(output.owners)
            lines.append(f"  {output.path}: differs from what {owners} render")
    return lines
