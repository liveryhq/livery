"""Write the starter files a birth starts with, owned by the workspace afterwards.

A workspace's birth writes the written-once root files (``content/once/root/``).
A package's birth writes the written-once package files
(``content/once/package/``), then the files of the template or preset the
package is born from. Every extension of the workspace's stack adds the
written-once files it ships: the base holds the docs page and its nav, and a
listed extension such as changelog adds its own.

A template is declared under ``[templates.<name>]`` by an installed
extension's ``extension.toml``, or by the base's ``contract.toml``: its
``doc``, the ``extensions`` a package born from it lists, and
``extends``, the template whose files the birth writes first. Its files
live under ``content/templates/<name>/`` beside the file that declares
it.

A template declares creation options under
``[templates.<name>.options.<option>]``: a ``doc``, either ``choices`` or
a ``type``, and a ``default``; one without a default is required. A
template that extends another takes the other's options too, and its
``fixes`` table gives an answer to an option of a template it extends,
which a birth from it then takes no answer for. ``fm
new.package.<template> <name> --<option>=<answer>`` answers them
(`livery.workshop._templates.generate_template_verbs` makes the
verb), and every answer is checked before anything is written
(`answered`). Each answer renders the
files as a template variable, the option's name with its hyphens as
underscores (``--package-type`` is ``package_type``). Nothing stores the
answers: a later step that needs one reads the file the answer wrote.

A workspace offers the base's templates and those of the extensions
its installed set holds. A birth needs every extension the template's
chain names in the installed set and installed, and it refuses
otherwise, naming what to list or that ``fm sync`` installs it: a
creation installs nothing. Each template of the chain lists only
extensions that compose something in a package, as a package's list
does, or the birth refuses naming the entry. A template is read at a
birth alone: nothing records which one a package came from.

`create` writes a ``.jinja`` file rendered with minijinja, its suffix
dropped, and any other file byte for byte; path names render too
(``src/{{ source_path }}/...``). A ``.jinja`` file that renders to
whitespace alone is not written, so a file depends on an answer by
wrapping its whole body in ``{% if <variable> %}`` and ``{% endif %}``.
A file that exists is never touched, and nothing is receipted: once
written, a file belongs to the workspace, and no step judges it.

For one path, a template's file wins over written-once starter files and
over the files of the template it extends. The fragment engine keeps the
composed files current; this module writes these once.
"""

from __future__ import annotations

import functools
import keyword
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from livery.footman import Failed, fail, prog
from livery.workshop._extensions import extension_content, stack_names
from livery.workshop._fragment_engine import Fragment

if TYPE_CHECKING:
    from livery.workshop._declaration import Answer, DeclaredTemplate, TemplateOption

TEMPLATES = "templates"
"""The `content/` subdirectory a template's files live under, by its name."""

PRESETS = "presets"
"""The `content/` subdirectory for a preset's extension-less files, by name."""

TEMPLATE = ".jinja"
"""The suffix of a file rendered with minijinja; any other is copied."""

PROJECT = "project"
"""The tree a workspace's birth writes."""

PACKAGE_BASE = "package-base"
"""The tree every package's birth writes before its preset's files."""

#: The base's project starter files, which `fm explain` names as starters.
PROJECT_STARTERS = ("docs/index.md", "README.md", "LICENSE")


def app_option(directory: Path) -> str:
    """Read the ``app`` birth option back from the extension's project file scripts."""
    from livery.workshop._shipped_files import PROJECT_FILE
    from livery.workshop._toml import TOMLDecodeError, read_toml_section

    manifest = directory / PROJECT_FILE
    if not manifest.is_file():
        return ""
    try:
        scripts = read_toml_section(manifest, "project.scripts", default={})
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return ""
    if not isinstance(scripts, dict):
        return ""
    for name, target in scripts.items():
        if isinstance(target, str) and target.endswith("._app:main"):
            return str(name)
    return ""


#: Valid dotted lowercase module path for ``--module``.
_MODULE_RE = re.compile(r"[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)*")

#: Valid lowercase distribution name for ``--dist-name``.
_DIST_NAME_RE = re.compile(r"[a-z][a-z0-9-]*")


def _validate_module(value: str) -> None:
    """Refuse an invalid ``--module`` dotted import path."""
    if not _MODULE_RE.fullmatch(value) or any(
        keyword.iskeyword(segment) for segment in value.split(".")
    ):
        fail(
            f"invalid --module {value!r}: use dotted lowercase module identifiers"
            " (e.g. acme.checkout_api or checkout_api)"
        )


def _validate_dist_name(value: str) -> None:
    """Refuse an invalid ``--dist-name`` distribution name."""
    if not _DIST_NAME_RE.fullmatch(value):
        fail(
            f"invalid --dist-name {value!r}: use lowercase letters, digits,"
            " and hyphens (e.g. acme-checkout-api)"
        )


def derived(facts: Mapping[str, Any]) -> dict[str, str]:
    """The names a package's templates derive from its name and its namespace.

    An explicit ``module`` answer overrides the path derivation so a deep
    organizational folder never forces a deep import path. Otherwise the
    distribution name decides the import path, as it does in this
    repository: each hyphen after the namespace's own prefix is one
    namespace level (`acme-tools-store` in `acme` imports as
    `acme.tools.store`). `project_slug` is the last level, `source_path`
    the directory under `src/` and `tests/`, and `import_path` the dotted
    import.
    """
    explicit_module = str(facts.get("module", "")).strip()
    if explicit_module:
        parts = explicit_module.split(".")
        return {
            "project_slug": parts[-1],
            "source_path": "/".join(parts),
            "import_path": explicit_module,
        }
    namespace = str(facts.get("namespace_package", ""))
    name = str(facts.get("package_name", ""))
    prefix = namespace.replace(".", "-") + "-" if namespace else ""
    levels = name.removeprefix(prefix).split("-")
    if not namespace:
        # A workspace without a namespace keeps one top-level module.
        levels = ["_".join(levels)]
    module = [*namespace.split("."), *levels] if namespace else levels
    return {
        "project_slug": levels[-1],
        "source_path": "/".join(module),
        "import_path": ".".join(module),
    }


def template_files(template: DeclaredTemplate) -> Path:
    """The directory *template*'s own files live in, beside the file declaring it."""
    content = template.path.resolve().parent / "content"
    if template.is_preset:
        return content / PRESETS / template.name
    preset_dir = content / PRESETS / template.name
    if preset_dir.is_dir():
        return preset_dir
    return content / TEMPLATES / template.name


@functools.cache
def base_templates() -> dict[str, DeclaredTemplate]:
    """The presets and templates the base declares in its contract file, by name.

    Read from the one parse of the file its other readers share.

    Raises:
        Failed: for a template off its shape, naming the file and the key.
    """
    from livery.workshop._contract_keys import BASE_FILE, base_contract
    from livery.workshop._declaration import DeclarationError, template_specs_of
    from livery.workshop._extensions import SELF

    try:
        return template_specs_of(
            base_contract(), BASE_FILE, extension=SELF, package=SELF
        )
    except DeclarationError as error:
        fail(str(error))


def available_templates(
    *, within: Iterable[str] | None = None
) -> dict[str, DeclaredTemplate]:
    """Every template the base or an installed distribution declares, by name.

    Read from the declaration files alone, without judging the rest of
    an extension's file or importing anything, and whatever the
    workspace lists (or only extensions in *within* when given): a birth
    from a template the workspace does not offer names the extension that
    declares it. `installed_templates` is the ones a workspace offers.

    Raises:
        Failed: for a template two extensions declare, naming both, and
            for a template off its shape, naming the file and the key.
    """
    from livery.workshop._declaration import (
        DeclarationError,
        template_declarations,
    )
    from livery.workshop._extensions import (
        extension_package,
        installed_extensions,
    )

    allowed = None if within is None else frozenset(within)
    found = list(base_templates().values())
    try:
        for extension in installed_extensions():
            if allowed is not None and extension not in allowed:
                continue
            found += template_declarations(extension, extension_package(extension))
    except DeclarationError as error:
        fail(str(error))
    by_name: dict[str, list[DeclaredTemplate]] = {}
    for template in found:
        by_name.setdefault(template.name, []).append(template)
    for name, held in sorted(by_name.items()):
        if len(held) > 1:
            owners = sorted(template.extension for template in held)
            named = (
                f"both {owners[0]} and {owners[1]}"
                if len(owners) == 2
                else f"{', '.join(owners[:-1])} and {owners[-1]}"
            )
            fail(
                f"the template {name} is declared by {named}; one extension"
                " declares a template, so one of them renames it"
            )
    return {name: held[0] for name, held in sorted(by_name.items())}


def installed_templates(start: Path | None = None) -> dict[str, DeclaredTemplate]:
    """The templates the workspace at or above *start* offers, by name.

    The base's, and those of each extension the workspace's installed
    set holds that an installed distribution declares. Outside a
    workspace, the base's alone. Each has a verb,
    ``fm new.package.<template>``, which the mount makes from the
    declarations it reads, and a refusal naming the installed templates
    names these.

    Raises:
        Failed: as `available_templates` does.
    """
    from livery.workshop._extensions import SELF, installed_set

    held = {SELF, *installed_set(start)}
    return {
        name: template
        for name, template in available_templates(within=held).items()
        if template.extension in held
    }


def described(templates: Mapping[str, DeclaredTemplate]) -> str:
    """Each of *templates* on a line of its own, its name then its doc."""
    return "\n".join(
        f"  {name}: {template.doc}" for name, template in sorted(templates.items())
    )


def template_chain(
    name: str,
    templates: Mapping[str, DeclaredTemplate] | None = None,
    *,
    offered: Mapping[str, DeclaredTemplate] | None = None,
) -> tuple[DeclaredTemplate, ...]:
    """The templates a birth from *name* writes, in order: the one extended first.

    *name* is last, after the template it extends and that template's
    own chain. The chain is read from *templates*, every available one
    when None, and a refusal names *offered* as the installed
    templates, *templates* when None.

    Raises:
        Failed: for a name no installed extension declares, an
            ``extends`` that names one, and an ``extends`` that leads
            back to a template of the chain; each refusal names the
            installed templates or the cycle.
    """
    known = available_templates() if templates is None else templates
    listed = known if offered is None else offered
    if name not in known:
        fail(
            f"no installed template is named {name}; the installed templates"
            f" are:\n{described(listed)}"
        )
    chain: list[DeclaredTemplate] = []
    current = name
    while current:
        names = [template.name for template in chain]
        if current in names:
            loop = [*names[names.index(current) :], current]
            fail(
                f"the template {name} reaches an extends cycle:"
                f" {' extends '.join(loop)}; each template extends one that does"
                " not lead back to it"
            )
        template = known.get(current)
        if template is None:
            fail(
                f"the template {chain[-1].name} extends {current}, which no"
                " installed extension declares; the installed templates are:"
                f"\n{described(listed)}"
            )
        chain.append(template)
        current = template.extends
    return tuple(reversed(chain))


def chain_needs(chain: Sequence[DeclaredTemplate]) -> tuple[str, ...]:
    """The extensions a birth from *chain* needs, first met first.

    Each template's ``extensions``, then the extension that declares
    it, the base aside, from the template extended first to the one
    born: a workspace offers a template while its installed set holds
    the extension that declares it, and the template it extends with
    it.
    """
    from livery.workshop._extensions import SELF

    found: dict[str, None] = {}
    for template in chain:
        found.update(dict.fromkeys(template.extensions))
        if template.extension != SELF:
            found[template.extension] = None
    return tuple(found)


def chain_options(
    chain: Sequence[DeclaredTemplate],
) -> tuple[dict[str, TemplateOption], dict[str, Answer]]:
    """The options a birth from *chain* takes, and the answers its templates fix.

    Each template of the chain, the one extended first, adds the options
    it declares and fixes the answers its ``fixes`` names: a fixed option
    is no longer one the birth takes.

    Returns:
        The options by name, in declaration order, and the fixed answers
        by option name.

    Raises:
        Failed: for a template that fixes an option no template it
            extends declares, a fixed answer that does not answer the
            option, and an option a template of the chain declares again.
    """
    options: dict[str, TemplateOption] = {}
    owners: dict[str, str] = {}
    fixed: dict[str, Answer] = {}
    for template in chain:
        for name, answer in template.fixes:
            option = options.pop(name, None)
            if option is None:
                fail(
                    f"the template {template.name} fixes {name}, which no template"
                    f" it extends declares as an option; it fixes only those"
                )
            if refusal := option.refusal(answer):
                fail(
                    f"the template {template.name} fixes an answer the option"
                    f" refuses: {refusal}"
                )
            fixed[name] = answer
        for option in template.options:
            owner = owners.get(option.name)
            if owner is not None:
                fail(
                    f"the template {template.name} declares the option"
                    f" {option.name}, which {owner} declares; a template takes"
                    " the options of the one it extends, and fixes an answer"
                    " with fixes"
                )
            options[option.name] = option
            owners[option.name] = template.name
    return options, fixed


def described_options(options: Mapping[str, TemplateOption]) -> str:
    """Each of *options* as ``--<option>``, for a refusal; ``none`` for none."""
    return ", ".join(f"--{name}" for name in options) or "none"


def answered(
    chain: Sequence[DeclaredTemplate], answers: Mapping[str, object]
) -> dict[str, Answer]:
    """The template variables a birth from *chain* renders with, each answer checked.

    *answers* holds an answer by each option's variable (`package_type`
    for ``--package-type``), as the template's verb passes them. An option
    without an answer takes its default, and a fixed option the answer
    its template fixes.

    Raises:
        Failed: for an answer to an option the born template does not
            take, a required option without an answer, and an answer
            outside an option's choices or of the wrong type; each
            refusal names the option and what it takes.
    """
    options, fixed = chain_options(chain)
    born = chain[-1].name
    by_variable = {option.variable: option for option in options.values()}
    for key in answers:
        if key not in by_variable:
            fail(
                f"the template {born} takes no option --{key.replace('_', '-')};"
                f" it takes: {described_options(options)}"
            )
    variables: dict[str, Answer] = {}
    for option in options.values():
        if option.variable not in answers:
            if option.default is None:
                takes = (
                    f"one of {', '.join(option.choices)}"
                    if option.choices
                    else f"a {option.type}"
                )
                fail(
                    f"the template {born} needs --{option.name}, {option.doc}:"
                    f" give `--{option.name}=<answer>`, {takes}"
                )
            variables[option.variable] = option.default
            continue
        answer = answers[option.variable]
        if refusal := option.refusal(answer):
            fail(f"the template {born} takes no such answer: {refusal}")
        variables[option.variable] = cast("Answer", answer)
    for name, answer in fixed.items():
        variables[name.replace("-", "_")] = answer
    return variables


def verb_options(
    name: str, templates: Mapping[str, DeclaredTemplate]
) -> tuple[TemplateOption, ...]:
    """The options the verb of the template *name* offers, read from *templates*.

    The options of its chain less the answers the chain fixes, as a
    birth takes them (`chain_options`). A chain that *templates* do not
    resolve, or whose options disagree, offers the options *name*
    declares itself: its verb exists all the same, and running it
    refuses as a birth from it refuses.
    """
    try:
        return tuple(chain_options(template_chain(name, templates))[0].values())
    except Failed:
        return templates[name].options


def resolved_chain(root: Path, name: str) -> tuple[DeclaredTemplate, ...]:
    """The chain of *name* in the workspace at *root*, from the installed declarations.

    Refuses as `birth_chain` does for a template no installed extension
    declares, and for a chain that does not resolve; the extensions the
    chain needs are `birth_chain`'s to judge.

    A template that extends one no installed extension declares, while
    the part of its chain that resolves needs an extension the
    workspace's lists do not hold, refuses naming that extension: listed
    and synced, its distribution may declare the template extended, as
    python's declares the ``python-library`` the base's
    ``workshop-extension`` extends.

    Raises:
        Failed: for a template, or a template it extends, that no
            installed extension declares, naming ``fm sync`` while the
            installed set holds an extension no installed distribution
            declares yet, each extension the resolved part of the chain
            needs that the lists do not hold, and the installed templates
            otherwise, and for an ``extends`` cycle.
    """
    from livery.workshop._extensions import installed_extensions, installed_set

    held = installed_set(root)
    scoped = available_templates(within=held)
    if not _first_unknown(name, scoped):
        return template_chain(name, scoped, offered=scoped)
    available = available_templates()
    unknown = _first_unknown(name, available)
    present = set(installed_extensions())
    waiting = [extension for extension in held if extension not in present]
    if unknown and waiting:
        what = (
            f"no installed extension declares the template {name}"
            if unknown == name
            else f"the template {name} extends {unknown}, which no installed"
            " extension declares"
        )
        fail(
            f"{what}, and the workspace's lists hold {_with_distributions(waiting)},"
            f" which no installed distribution declares yet: {_sync(waiting)}"
        )
    if unknown and unknown != name:
        outside = [
            extension
            for extension in chain_needs(_resolved_part(name, available))
            if extension not in held
        ]
        if outside:
            them = "it" if len(outside) == 1 else "them"
            fail(
                f"the template {name} extends {unknown}, which no installed"
                f" extension declares, and needs {_with_distributions(outside)},"
                f" which the workspace's lists do not hold: list {them} in"
                f" [workspace] extensions and run `{prog()} sync`, then create"
                " the package again"
            )
    return template_chain(name, available, offered=installed_templates(root))


def birth_chain(root: Path, name: str) -> tuple[DeclaredTemplate, ...]:
    """The chain a birth from *name* writes in the workspace at *root*, once judged.

    A birth needs every extension the chain names (`chain_needs`) in
    the workspace's installed set, and each of them, with what it
    requires, installed: a creation installs nothing, so a refusal
    says what to list, and that ``fm sync`` installs it. This writes
    nothing.

    Raises:
        Failed: in this order: for a template, or a template it
            extends, that no installed extension declares while the
            installed set holds an extension no installed distribution
            declares yet, naming each and ``fm sync``; for a template
            that extends one no installed extension declares while the
            resolved part of its chain needs an extension the lists do
            not hold, naming each with its distribution; for a template
            no installed extension declares, naming the installed
            templates; for a chain that does not resolve; for an
            extension the chain needs that the installed set does not
            hold, naming each with its distribution, ``[workspace]
            extensions`` and ``fm sync``; and for one it holds that no
            installed distribution declares yet, naming each and ``fm
            sync``.
    """
    from livery.workshop._composition import closure
    from livery.workshop._extensions import (
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        installed_extensions,
        installed_set,
    )

    chain = resolved_chain(root, name)
    held = set(installed_set(root))
    present = set(installed_extensions())
    needs = chain_needs(chain)
    missing = [
        extension
        for extension in closure(needs, _requires_lookup())
        if extension not in present
    ]
    if missing:
        outside = [extension for extension in needs if extension not in held]
        if outside:
            them = "it" if len(outside) == 1 else "them"
            fail(
                f"the template {name} needs {_with_distributions(outside)}, which the"
                f" workspace's lists do not hold: list {them} in [workspace] extensions"
                f" and run `{prog()} sync`, then create the package again"
            )
        fail(
            f"the template {name} needs {_with_distributions(missing)}, which no"
            f" installed distribution declares yet: {_sync(missing)}"
        )
    return chain


def _resolved_part(
    name: str, known: Mapping[str, DeclaredTemplate]
) -> tuple[DeclaredTemplate, ...]:
    """The templates of *name*'s chain that *known* holds, up to the first it lacks.

    From *name* down the ``extends`` it names, in that order; a template
    met twice ends the walk.
    """
    found: list[DeclaredTemplate] = []
    current = name
    while current and current not in {template.name for template in found}:
        template = known.get(current)
        if template is None:
            break
        found.append(template)
        current = template.extends
    return tuple(found)


def _first_unknown(name: str, known: Mapping[str, DeclaredTemplate]) -> str:
    """The first template of *name*'s chain that *known* lacks; empty for none.

    A chain that leads back to a template of it ends the walk, and
    `template_chain` names the cycle.
    """
    seen: set[str] = set()
    current = name
    while current and current not in seen:
        seen.add(current)
        template = known.get(current)
        if template is None:
            return current
        current = template.extends
    return ""


def _with_distributions(extensions: Sequence[str]) -> str:
    """*extensions*, each with its distribution, as a sentence lists them."""
    from livery.workshop._extensions import (
        _spoken,  # pyright: ignore[reportPrivateUsage]
        distribution_of,
    )

    return _spoken([f"{name} ({distribution_of(name)})" for name in extensions])


def _sync(extensions: Sequence[str]) -> str:
    """The end of a refusal while *extensions* are held and not installed yet."""
    them = "it" if len(extensions) == 1 else "them"
    return f"run `{prog()} sync`, which installs {them}, then create the package again"


def _judged(
    chain: Sequence[DeclaredTemplate], *, within: Iterable[str] | None = None
) -> tuple[str, ...]:
    """The canonical list of the born template, the last of *chain*, once judged.

    Each template of the chain lists only extensions that compose
    something in a package, itself or through what it requires: a
    package's list refuses any other, so a birth from such a template
    refuses instead of writing a list the gate refuses. An entry
    another entry requires is left out of the list, and not judged.

    Raises:
        Failed: for a template of the chain whose directory of files is
            missing, for a list whose requirements order no start, and
            for a template of the chain listing an extension that
            composes nothing in a package, naming what it does instead.
    """
    from livery.workshop._composition import OrderCycle, canonical, closure, implied
    from livery.workshop._declaration import DeclarationError
    from livery.workshop._extensions import (
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        why_inert,
    )

    for template in chain:
        files = template_files(template)
        if not template.is_preset and not files.is_dir():
            fail(
                f"the template {template.name} has no files: {files} is missing"
                f" beside {template.path.name}, which declares it"
            )
    born = chain[-1]
    scope = (
        None if within is None else frozenset(within) | frozenset(chain_needs(chain))
    )
    lookup = _requires_lookup()
    try:
        listed = canonical(born.extensions, lookup)
    except (DeclarationError, OrderCycle) as error:
        fail(f"the template {born.name}: {error}")
    # The birth's judges read every declaration the chain names already.
    for template in chain:
        members = closure(template.extensions, lookup)
        required = implied(members, lookup)
        for name in dict.fromkeys(template.extensions):
            why = "" if name in required else why_inert(name, within=scope)
            if why:
                fail(
                    f"the template {template.name} lists {name}, which composes"
                    f" nothing in a package: {why}; a package's list refuses it,"
                    f" so {template.extension}, which declares the template, drops"
                    " it from the template's extensions"
                )
    return listed


def _shipped(order: Sequence[str], tree: str) -> list[Fragment]:
    """Each listed extension's written-once fragments for *tree*.

    Reads `content/once/root/` for ``project`` and `content/once/package/`
    for ``package-base``, with any ``[fragments."<target>"]`` `when` guard
    overlay applied.
    """
    from livery.workshop._fragment_engine import PACKAGE_PREFIX
    from livery.workshop._shipped_files import (
        ONCE_CONTENT,
        PACKAGE_CONTENT,
        ROOT_CONTENT,
        _fragment_overlays,  # pyright: ignore[reportPrivateUsage]
    )

    once_sub = ROOT_CONTENT if tree == PROJECT else PACKAGE_CONTENT
    target_prefix = "" if tree == PROJECT else PACKAGE_PREFIX
    found: list[Fragment] = []
    for extension in order:
        content = extension_content(extension)
        if content is None:
            continue
        overlays = _fragment_overlays(extension, ())
        base = content / ONCE_CONTENT / once_sub
        named = f"{ONCE_CONTENT}/{once_sub}"
        for frag in _fragments(extension, base, named, once=True):
            _once, when = overlays.get(f"{target_prefix}{frag.target}", (True, ""))
            if when:
                frag = Fragment(
                    frag.owner,
                    frag.name,
                    frag.target,
                    source=frag.source,
                    once=True,
                    when=when,
                )
            found.append(frag)
    return found


def _fragments(
    owner: str,
    base: Path,
    named: str,
    *,
    once: bool = False,
    when_map: Mapping[str, str] | None = None,
) -> list[Fragment]:
    """Each file under *base*, a fragment of *owner* named under *named*."""
    if not base.is_dir():
        return []
    guards = dict(when_map or {})
    found: list[Fragment] = []
    for source in sorted(base.rglob("*"), key=lambda p: p.as_posix()):
        if not source.is_file() or "__pycache__" in source.parts:
            continue
        relative = source.relative_to(base).as_posix().removesuffix(TEMPLATE)
        found.append(
            Fragment(
                owner,
                f"{named}/{relative}",
                relative,
                source=source,
                once=once,
                when=guards.get(relative, ""),
            )
        )
    return found


def plan(
    root: Path,
    tree: str,
    data: Mapping[str, Any],
    *,
    templates: Sequence[DeclaredTemplate] = (),
) -> dict[str, Fragment]:
    """Each file's path, rendered, to the fragment that writes it.

    The written-once fragments of *tree* that the stack ships come
    first, then each of *templates* in order; a preset's file takes a
    path from extensions and from presets before it.

    Raises:
        Failed: for two unrelated extensions shipping one path with no
            declaration between them, a declaration naming a fragment no
            listed extension ships, and one naming a fragment of an
            extension the declaring one does not require.
    """
    from livery.workshop._fragment_engine import (
        _render,  # pyright: ignore[reportPrivateUsage]
        _resolve,  # pyright: ignore[reportPrivateUsage]
    )
    from livery.workshop._shipped_files import ownership_overrides

    def rendered(fragment: Fragment) -> str:
        return _render(
            Fragment(fragment.owner, f"{fragment.name} (path)", "", fragment.target),
            data,
        )

    order = list(stack_names(root))
    overrides = ownership_overrides(order)
    rank = {name: index for index, name in enumerate(order)}
    chosen: dict[str, Fragment] = {}
    starters = _shipped(order, tree)
    for fragment in _resolve(starters, order):
        path = rendered(fragment)
        held = chosen.get(path)
        if held is not None and held.owner != fragment.owner:
            low, high = sorted((held, fragment), key=lambda f: rank[f.owner])
            if low.owner not in overrides.get(high.owner, frozenset()):
                fail(
                    f"{path} has one owner, and {low.ref} and {high.ref} both"
                    " provide it; neither requires the other"
                )
            chosen[path] = high
        else:
            chosen[path] = fragment
    for template in templates:
        named = f"{PRESETS if template.is_preset else TEMPLATES}/{template.name}"
        for fragment in _fragments(
            template.extension,
            template_files(template),
            named,
            once=True,
            when_map=dict(template.when),
        ):
            chosen[rendered(fragment)] = fragment
    return chosen


def create(
    root: Path,
    destination: Path,
    tree: str,
    data: Mapping[str, Any],
    *,
    templates: Sequence[DeclaredTemplate] = (),
) -> list[str]:
    """Write the written-once fragments of *tree* and *templates* into *destination*.

    Uses the unified fragment engine (`plan` + `apply`) so written-once
    files are recorded in *destination*'s receipt and stay deleted if
    removed later.

    Args:
        root: The workspace whose stack ships the fragments.
        destination: Where the files land: the root for a project, the
            member's directory for a package.
        tree: The tree, ``project`` or ``package-base``.
        data: What the files read when they render.
        templates: The presets/templates whose files come after, in
            order: a later one wins for a path.

    Returns:
        The paths written, relative to *destination*.
    """
    from livery.workshop._fragment_engine import (
        apply as engine_apply,
    )
    from livery.workshop._fragment_engine import (
        plan as engine_plan,
    )
    from livery.workshop._shipped_files import ownership_overrides

    order = list(stack_names(root))
    overrides = ownership_overrides(order)
    fragments: list[Fragment] = list(_shipped(order, tree))
    full_order = list(order)
    prior_owners: set[str] = set(order)
    for template in templates:
        preset_owner = f"__preset__:{template.name}"
        full_order.append(preset_owner)
        overrides[preset_owner] = frozenset(prior_owners)
        prior_owners.add(preset_owner)
        named = f"{PRESETS if template.is_preset else TEMPLATES}/{template.name}"
        fragments += _fragments(
            preset_owner,
            template_files(template),
            named,
            once=True,
            when_map=dict(template.when),
        )
    outputs = engine_plan(destination, fragments, full_order, data, overrides=overrides)
    lines = engine_apply(destination, outputs, write_local=False)
    return [
        line.strip().split(" ", 1)[1]
        for line in lines
        if line.strip().startswith("wrote ")
    ]


def _ensure_root_extensions(root: Path, required: Sequence[str]) -> bool:
    """Add any missing *required* extensions to root ``[workspace] extensions``.

    Preserves existing inline table entries (e.g. ``{ name = ..., without = [...] }``)
    and reduces plain string entries via ``canonical`` so redundant transitive
    dependencies are not duplicated. Returns ``True`` if root ``workshop.toml``
    was updated.
    """
    from livery.workshop._balance import rewrite_scalar
    from livery.workshop._composition import canonical
    from livery.workshop._contract import (
        _root_tables,  # pyright: ignore[reportPrivateUsage]
        forget_contracts,
        toml_string,
    )
    from livery.workshop._extensions import (
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        root_set,
    )

    contract_path = root / "workshop.toml"
    if not contract_path.is_file() or not required:
        return False
    current_set = set(root_set(root))
    missing = [ext for ext in required if ext not in current_set]
    if not missing:
        return False
    raw_ws = _root_tables(contract_path).get("workspace")
    raw_entries = raw_ws.get("extensions", []) if isinstance(raw_ws, Mapping) else []
    kept_tables: list[dict[str, Any]] = []
    plain_names: list[str] = []
    for entry in raw_entries if isinstance(raw_entries, list) else ():
        if isinstance(entry, str) and entry.strip():
            plain_names.append(entry.strip())
        elif isinstance(entry, Mapping):
            kept_tables.append(dict(entry))
    table_names = {
        str(entry.get("name", "")).strip() for entry in kept_tables if entry.get("name")
    }
    lookup = _requires_lookup()
    combined_plain = list(
        canonical([*plain_names, *missing, *sorted(table_names)], lookup)
    )
    # Keep table entries verbatim; emit plain names that aren't already in a table.
    rendered_items: list[str] = []
    for entry in kept_tables:
        name = str(entry.get("name", ""))
        parts = [f"name = {toml_string(name)}"]
        without = entry.get("without")
        if isinstance(without, list):
            w_spelled = ", ".join(toml_string(str(w)) for w in without)
            parts.append(f"without = [{w_spelled}]")
        rendered_items.append("{ " + ", ".join(parts) + " }")
    for name in combined_plain:
        if name not in table_names:
            rendered_items.append(toml_string(name))
    spelled = "[" + ", ".join(rendered_items) + "]"
    text = contract_path.read_text(encoding="utf-8")
    updated = rewrite_scalar(text, "workspace", "extensions", spelled)
    contract_path.write_text(updated, encoding="utf-8", newline="\n")
    forget_contracts()
    return True


def _write_package_contract(
    root: Path,
    destination: Path,
    chain: Sequence[DeclaredTemplate],
    full: Mapping[str, Any],
    *,
    listed: tuple[str, ...] = (),
) -> bool:
    """Write ``workshop.toml`` into *destination* only when needed; whether written.

    - If a template in *chain* ships its own ``workshop.toml`` or
      ``workshop.toml.jinja``, that file renders the contract.
    - If an active extension answers ``package.identity`` from the member's
      native manifest: write NO file when the chain has no ``contract`` extras,
      or ONLY those ``contract`` extras (zero ``extensions``, ``name``, or
      ``description``).
    - If no extension answers ``package.identity`` (manifestless package):
      write ``name`` and ``description`` (plus ``contract`` extras if any),
      including ``extensions`` only when ``package.detect`` does not already
      derive the package's extensions from disk (such as synthetic test fixtures).
    """
    from livery.workshop._contract import toml_string
    from livery.workshop._fragment_engine import (
        _render,  # pyright: ignore[reportPrivateUsage]
    )
    from livery.workshop._packages import (
        Package,
        _derive_package_extensions,  # pyright: ignore[reportPrivateUsage]
        _root_detector_entries,  # pyright: ignore[reportPrivateUsage]
    )
    from livery.workshop._queries import PACKAGE_IDENTITY, QueryError, answer

    target = destination / "workshop.toml"
    if target.exists():
        return False
    destination.mkdir(parents=True, exist_ok=True)
    custom: Fragment | None = None
    for template in chain:
        files = template_files(template)
        for suffix in (TEMPLATE, ""):
            candidate = files / f"workshop.toml{suffix}"
            if candidate.is_file():
                custom = Fragment(
                    template.extension,
                    f"{template.name}/workshop.toml",
                    "workshop.toml",
                    source=candidate,
                    once=True,
                )
    if custom is not None:
        source = custom.source
        if source is not None and not source.name.endswith(TEMPLATE):
            body = source.read_bytes()
        else:
            body = _render(custom, full).encode("utf-8")
        target.write_bytes(body)
        return True
    extras = [t.contract.strip() for t in chain if t.contract.strip()]
    rel_path = str(full.get("package_path", f"packages/{destination.name}"))
    probe = Package(
        directory=destination,
        path=rel_path,
        name="",
        depends=(),
        extensions=listed,
    )
    ident = None
    if listed:
        try:
            ident = answer(probe, PACKAGE_IDENTITY)
        except QueryError:
            ident = None
    if ident is not None:
        if not extras:
            return False
        text = "\n\n".join(extras) + "\n"
        target.write_text(text, encoding="utf-8", newline="\n")
        return True
    born = chain[-1].name
    name = str(full.get("package_name", destination.name))
    description = str(full.get("package_description", ""))
    lines = [
        f"# Seeded from the {born} preset at birth; this file is the",
        "# workspace's own. Edit it directly: nothing rewrites it.",
    ]
    detected: tuple[str, ...] = ()
    if listed and (root / "workshop.toml").is_file():
        entries = _root_detector_entries(root)
        detectors = {ext: pred for ext, _manifests, pred in entries}
        detected, _err = _derive_package_extensions(
            destination.name,
            destination,
            detectors,
            detector_entries=entries,
        )
    if listed and not detected:
        extensions_spelled = str(full.get("package_extensions", "[]"))
        lines.append(f"extensions = {extensions_spelled}")
    lines.append(f"name = {toml_string(name)}")
    lines.append(f"description = {toml_string(description)}")
    text = "\n".join(lines) + "\n"
    if extras:
        text += "\n" + "\n\n".join(extras) + "\n"
    target.write_text(text, encoding="utf-8", newline="\n")
    return True


def create_package(
    root: Path,
    destination: Path,
    template: str,
    data: Mapping[str, Any],
    answers: Mapping[str, object] | None = None,
) -> list[str]:
    """Create a package born from *template* in *destination*; the paths written.

    Writes the package's contract (`workshop.toml`), records any
    traceless birth answers in the package's `.workshop-rendered`
    receipt, and runs the unified fragment engine over the package's
    owners (base, workspace-level extensions, and the preset's
    extensions) plus any preset-only files.

    Raises:
        Failed: for a template the workspace cannot take
            (`birth_chain`), a template whose files are missing, a born
            template whose list's requirements order no start, a
            template of the chain listing an extension that composes
            nothing in a package, an answer the chain's options refuse
            (`answered`), and an option whose variable *data* holds
            already; each refusal names what to change.
    """
    from livery.workshop._composition import closure, order_or_sorted
    from livery.workshop._contract import spelled_list
    from livery.workshop._extensions import (
        SELF,
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        composes_per_package,
        installed_set,
        root_set,
    )
    from livery.workshop._fragment_engine import (
        PACKAGE_PREFIX,
        write_answers,
    )
    from livery.workshop._fragment_engine import (
        apply as engine_apply,
    )
    from livery.workshop._fragment_engine import (
        plan as engine_plan,
    )
    from livery.workshop._shipped_files import (
        ONCE_CONTENT,
        PACKAGE_CONTENT,
        _fragment_overlays,  # pyright: ignore[reportPrivateUsage]
        ownership_overrides,
    )

    chain = birth_chain(root, template)
    pkg_lookup = _requires_lookup()
    scope = installed_set(root)
    judge_scope = frozenset(scope) | frozenset(closure(chain_needs(chain), pkg_lookup))
    listed = _judged(chain, within=judge_scope)
    variables = answered(chain, answers or {})
    raw_module = variables.get("module")
    if isinstance(raw_module, str) and raw_module:
        _validate_module(raw_module)
    raw_dist = variables.get("dist_name")
    if isinstance(raw_dist, str) and raw_dist:
        _validate_dist_name(raw_dist)
    for variable in variables:
        if variable in data or variable == "package_extensions":
            fail(
                f"the template {template} has an option whose variable is"
                f" {variable}, which every birth sets already; the extension"
                " that declares it renames the option"
            )
    from livery.workshop._identity import default_description, is_born, project_facts
    from livery.workshop._templates import package_injections

    try:
        rel_path = destination.relative_to(root).as_posix()
    except ValueError:
        rel_path = f"packages/{destination.name}"
    defaults: dict[str, Any] = {
        "prog": prog(),
        "runner_prog": prog(),
        "package_dir": destination.name,
        "package_path": rel_path,
        "release_baseline": "",
        "release_exclude": (),
    }
    if is_born(root):
        defaults.update(project_facts(root))
        defaults.update(package_injections(root))
    full: dict[str, Any] = {
        **defaults,
        **data,
        **variables,
        "package_extensions": spelled_list(listed),
    }
    has_dist = isinstance(raw_dist, str) and bool(raw_dist)
    has_module = isinstance(raw_module, str) and bool(raw_module)
    if has_dist:
        assert isinstance(raw_dist, str)
        orig_name = str(full.get("package_name", ""))
        project_name = str(full.get("project_name", ""))
        full["package_name"] = raw_dist
        if "package_description" not in data or full.get(
            "package_description"
        ) == default_description(orig_name, project_name):
            full["package_description"] = default_description(raw_dist, project_name)
    if has_dist or has_module:
        full.update(derived(full))
    else:
        for key, val in derived(full).items():
            full.setdefault(key, val)
    full.setdefault("prog", str(full.get("runner_prog", prog())))
    _ensure_root_extensions(root, (*chain_needs(chain), *listed))
    scope = installed_set(root)
    written: list[str] = []

    # Active owners for this package: base, workspace-level extensions,
    # and the extensions this package's template lists (plus requirements).
    workspace_wide = [
        ext for ext in root_set(root) if not composes_per_package(ext, within=scope)
    ]
    pkg_exts = list(order_or_sorted(closure(listed, pkg_lookup), pkg_lookup))
    full["member_extensions"] = tuple(pkg_exts)
    owners = list(dict.fromkeys([SELF, *workspace_wide, *pkg_exts]))
    overrides = ownership_overrides(owners)

    fragments: list[Fragment] = []
    for ext in owners:
        content = extension_content(ext)
        if content is None:
            continue
        overlays = _fragment_overlays(ext, ())
        # Kept package fragments (e.g. cmake's .gitignore, changelog's cliff.toml)
        kept_dir = content / PACKAGE_CONTENT
        if kept_dir.is_dir():
            for source in sorted(kept_dir.rglob("*"), key=lambda p: p.as_posix()):
                if not source.is_file() or "__pycache__" in source.parts:
                    continue
                relative = (
                    source.relative_to(kept_dir).as_posix().removesuffix(TEMPLATE)
                )
                once, when = overlays.get(f"{PACKAGE_PREFIX}{relative}", (False, ""))
                fragments.append(
                    Fragment(
                        ext,
                        relative,
                        relative,
                        source=source,
                        once=once,
                        when=when,
                    )
                )
        # Written-once package fragments (extensions' starter files)
        base_dir = content / ONCE_CONTENT / PACKAGE_CONTENT
        tag = f"{ONCE_CONTENT}/"
        if base_dir.is_dir():
            for source in sorted(base_dir.rglob("*"), key=lambda p: p.as_posix()):
                if not source.is_file() or "__pycache__" in source.parts:
                    continue
                relative = (
                    source.relative_to(base_dir).as_posix().removesuffix(TEMPLATE)
                )
                _once_flag, when = overlays.get(
                    f"{PACKAGE_PREFIX}{relative}", (True, "")
                )
                fragments.append(
                    Fragment(
                        ext,
                        f"{tag}{relative}",
                        relative,
                        source=source,
                        once=True,
                        when=when,
                    )
                )

    # Preset-only files (files belonging to no extension, e.g. workshop-extension)
    full_order = list(owners)
    prior_owners: set[str] = set(owners)
    for item in chain:
        preset_owner = f"__preset__:{item.name}"
        full_order.append(preset_owner)
        overrides[preset_owner] = frozenset(prior_owners)
        prior_owners.add(preset_owner)
        named = f"{PRESETS if item.is_preset else TEMPLATES}/{item.name}"
        for frag in _fragments(
            preset_owner,
            template_files(item),
            named,
            once=True,
            when_map=dict(item.when),
        ):
            if frag.target == "workshop.toml":
                continue  # written below only when needed
            fragments.append(frag)

    outputs = engine_plan(destination, fragments, full_order, full, overrides=overrides)
    lines = engine_apply(destination, outputs, write_local=False)
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("wrote "):
            written.append(stripped.split(" ", 1)[1])

    # Record birth answers that leave no file trace (options without `read`)
    # in the package's committed receipt.
    options, _fixed = chain_options(chain)
    traceless = {
        option.variable: variables[option.variable]
        for option in options.values()
        if option.read is None and option.variable in variables
    }
    if traceless:
        write_answers(destination, traceless)

    if _write_package_contract(root, destination, chain, full, listed=listed):
        written.append("workshop.toml")
    return sorted(written)
