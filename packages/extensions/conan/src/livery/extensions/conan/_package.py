"""A conan package's recipe, its build into the conan cache, and its release.

The recipe, ``conanfile.py``, declares the version and the
requirements. ``conan create`` builds the package into the conan
cache. A release saves the cache per host and uploads it to a conan
remote, or attaches it to the member's release on a forge that hosts no
conan registry, and a consumer restores it from there. The workspace's
conan members resolve one another from their sources through the conan
workspace file at the root (``WORKSPACE_FILE``), the fragment this
extension declares.
"""

from __future__ import annotations

import json
import os
import platform
import re
import tempfile
import threading
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, cast

import livery.toolroom.tools as tools
from livery.footman import fail

if TYPE_CHECKING:
    from livery.toolroom.tools import Result
    from livery.workshop import ManifestEdge, ManifestIdentity, Package, RegistryTarget


def conan_requirements(conanfile: Path) -> dict[str, str]:
    """The conan references a recipe declares, name to version text.

    Reads the ``requires`` class attribute (a string or a tuple) and
    ``self.requires("...")`` calls, without importing conan: the
    recipe is parsed as source. ``"acme-native/[>=0.1.0]"`` answers
    ``{"acme-native": "[>=0.1.0]"}``.
    """
    import ast

    refs: list[str] = []
    tree = ast.parse(conanfile.read_text("utf-8"))

    def _constants(node: ast.AST) -> list[str]:
        found = []
        for inner in ast.walk(node):
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                found.append(inner.value)
        return found

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "requires":
                    refs.extend(_constants(node.value))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "requires"
        ):
            refs.extend(_constants(node.args[0]) if node.args else [])
    entries: dict[str, str] = {}
    for ref in refs:
        name, _, version = ref.partition("/")
        if name and version:
            entries[name] = version
    return entries


def _new_consumer_recipe(package: Package, reference: str) -> str:
    """Create a minimal consumer ``conanfile.py`` declaring *reference*."""
    from livery.workshop import extension_set

    exts = extension_set(package)
    generator = (
        "PkgConfigDeps" if "rust" in exts and "cmake" not in exts else "CMakeDeps"
    )
    return (
        f'"""Compile-time Conan requirements for {package.name}."""\n\n'
        "from conan import ConanFile\n\n\n"
        "class ConsumerConan(ConanFile):\n"
        '    """Conan dependencies consumed at build time."""\n\n'
        '    settings = "os", "compiler", "build_type", "arch"\n'
        f'    generators = "{generator}"\n'
        f"    requires = ({reference},)\n"
    )


def declare_requirement(
    package: Package, dependency: Package, floor: str
) -> list[str] | None:
    """Add ``<dependency>/[>=<floor>]`` to the recipe's requires; the files changed.

    The conan extension's requirement writer, its answer to the
    ``requirement-writers`` query. It takes a sibling that is a conan
    package (`is_conan_package`), and returns None for any other
    sibling, which it leaves to another writer of the package's set.
    The reference joins the recipe's ``requires`` tuple as text, so the
    recipe's own layout stays, and a recipe that declares no
    requirement gets the tuple, among the attributes of its recipe
    class. When *package* has no ``conanfile.py`` yet (for example a
    ``rust`` + ``conan`` consumer crate adding its first C/C++ sibling),
    creates a consumer recipe with ``requires = (<ref>,)``. A recipe
    that declares its requirements another way (``self.requires`` calls,
    a single string) refuses naming the line to add, rather than
    guessing where a method body wants it. Already declared means
    nothing to write.
    """
    if not is_conan_package(dependency):
        return None
    conanfile = package.directory / RECIPE_FILE
    reference = f'"{dependency.name}/[^{floor}]"'
    if not conanfile.is_file():
        conanfile.write_text(_new_consumer_recipe(package, reference), encoding="utf-8")
        return [RECIPE_FILE]
    declared = conan_requirements(conanfile)
    if dependency.name in declared:
        return []
    text = conanfile.read_text("utf-8")
    match = re.search(r"^(\s*)requires = \((.*?)\)$", text, flags=re.M | re.S)
    if match is not None:
        indent, inner = match.group(1), match.group(2).strip()
        items = [item.strip() for item in inner.split(",") if item.strip()]
        items.append(reference)
        body = ", ".join(items) + ("," if len(items) == 1 else "")
        text = (
            text[: match.start()] + f"{indent}requires = ({body})" + text[match.end() :]
        )
    elif declared:
        fail(
            f"{conanfile} declares its requirements without a `requires = (...)`"
            f" tuple to add {reference} to; add the requirement by hand"
        )
    else:
        text = _opened_requires(conanfile, text, reference)
    conanfile.write_text(text, encoding="utf-8")
    return [RECIPE_FILE]


def _opened_requires(conanfile: Path, text: str, reference: str) -> str:
    """*text*, the recipe *conanfile*, with a ``requires`` tuple holding *reference*.

    The tuple goes into the recipe class, the class that derives from
    ``ConanFile``. It follows the last statement before the class's
    first method, which is the class's docstring or an attribute. In a
    class whose first statement is a method, the tuple comes first,
    with a blank line before the method.

    Raises:
        Failed: when *text* defines no recipe class with its body on
            lines of its own, naming the requirement to add by hand.
    """
    import ast

    recipe = next(
        (
            node
            for node in ast.parse(text).body
            if isinstance(node, ast.ClassDef)
            and any(
                (isinstance(base, ast.Name) and base.id == "ConanFile")
                or (isinstance(base, ast.Attribute) and base.attr == "ConanFile")
                for base in node.bases
            )
        ),
        None,
    )
    if recipe is None or recipe.body[0].lineno == recipe.lineno:
        fail(
            f"{conanfile} defines no recipe class with its body on lines of its"
            f" own to open a `requires = (...)` tuple in for {reference}; add the"
            " requirement by hand"
        )
    methods = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    leading: list[ast.stmt] = []
    for statement in recipe.body:
        if isinstance(statement, methods):
            break
        leading.append(statement)
    lines = text.splitlines(keepends=True)
    first = lines[recipe.body[0].lineno - 1]
    opened = f"{first[: len(first) - len(first.lstrip())]}requires = ({reference},)\n"
    if leading:
        end = leading[-1].end_lineno or leading[-1].lineno
        lines[end - 1] = lines[end - 1].rstrip("\n") + "\n"
        lines.insert(end, opened)
    else:
        method = cast(
            "ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef", recipe.body[0]
        )
        top = min(node.lineno for node in (method, *method.decorator_list))
        lines.insert(top - 1, opened + "\n")
    return "".join(lines)


def _conan_edge_refs(conanfile: Path) -> list[tuple[str, str, str]]:
    """Return ``(name, version_range, kind)`` tuples from a Conan recipe."""
    import ast

    attr_kinds = {
        "requires": "runtime",
        "test_requires": "test",
        "tool_requires": "build",
    }
    raw_refs: list[tuple[str, str]] = []
    tree = ast.parse(conanfile.read_text("utf-8"))

    def _constants(node: ast.AST) -> list[str]:
        return [
            inner.value
            for inner in ast.walk(node)
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str)
        ]

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in attr_kinds:
                    kind = attr_kinds[target.id]
                    raw_refs.extend((ref, kind) for ref in _constants(node.value))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in attr_kinds
            and node.args
        ):
            kind = attr_kinds[node.func.attr]
            raw_refs.extend((ref, kind) for ref in _constants(node.args[0]))
    entries: list[tuple[str, str, str]] = []
    for ref, kind in raw_refs:
        name, _, version = ref.partition("/")
        if name and version:
            entries.append((name.strip(), version.strip(), kind))
    return entries


def _conan_floor(version_range: str) -> str:
    """Extract a clean SemVer floor from a Conan version expression."""
    match = re.search(r"(\d+(?:\.\d+)*)", version_range)
    return match.group(1) if match else ""


def manifest_edges(package: Package) -> tuple[ManifestEdge, ...]:
    """Extract sibling Conan edges from *package*'s ``conanfile.py``."""
    from livery.workshop import ManifestEdge, extension_set, raw_packages

    conanfile = package.directory / RECIPE_FILE
    if not conanfile.is_file():
        return ()
    try:
        siblings = raw_packages(package.root)
    except ValueError:
        return ()
    by_name = {
        sib.name: sib
        for sib in siblings
        if sib.path != package.path and EXTENSION in extension_set(sib)
    }
    edges: list[ManifestEdge] = []
    seen: set[tuple[str, str, str]] = set()
    for name, version_range, kind in _conan_edge_refs(conanfile):
        sib = by_name.get(name)
        if sib is None:
            continue
        floor = _conan_floor(version_range)
        key = (sib.path, kind, floor)
        if key not in seen:
            seen.add(key)
            edges.append(ManifestEdge(target=sib.path, kind=kind, floor=floor))
    return tuple(edges)


def declared_requirements(package: Package) -> dict[str, str]:
    """The conan references the package's recipe declares.

    The layering lint compares these against the contract's
    ``[[depends]]`` edges; a package without a conanfile declares
    nothing.
    """
    conanfile = package.directory / "conanfile.py"
    if not conanfile.is_file():
        return {}
    return conan_requirements(conanfile)


def current_version(package: Package) -> str:
    """The version the recipe's ``version`` attribute declares."""
    text = (package.directory / "conanfile.py").read_text("utf-8")
    match = re.search(r'^\s*version = "([^"]+)"$', text, re.M)
    return match.group(1) if match else "0.1.0"


def recipe_identity_from_text(text: str) -> ManifestIdentity | None:
    """Parse ``ManifestIdentity`` from a publishing Conan recipe's source text.

    Returns ``None`` for consumer-only recipes that do not declare both
    ``name`` and ``version`` string attributes on their ``ConanFile`` class
    (or at module top level).
    """
    import ast

    from livery.workshop import ManifestIdentity

    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    attrs: dict[str, str] = {}

    def _collect(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if (
                isinstance(stmt, ast.Assign)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and target.id in (
                        "name",
                        "version",
                        "description",
                    ):
                        attrs[target.id] = stmt.value.value.strip()

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        is_recipe = any(
            (isinstance(base, ast.Name) and base.id == "ConanFile")
            or (isinstance(base, ast.Attribute) and base.attr == "ConanFile")
            for base in node.bases
        )
        if not is_recipe:
            continue
        _collect(node.body)
        break
    if not attrs.get("name") or not attrs.get("version"):
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                _collect(node.body)
        _collect(tree.body)
    if not attrs.get("name") or not attrs.get("version"):
        return None
    return ManifestIdentity(
        name=attrs["name"],
        description=attrs.get("description", ""),
        publish=True,
    )


def recipe_identity(package: Package) -> ManifestIdentity | None:
    """Read ``ManifestIdentity`` from *package*'s ``conanfile.py`` (or ``None``)."""
    recipe = package.directory / RECIPE_FILE
    if recipe.is_file():
        return recipe_identity_from_text(recipe.read_text("utf-8"))
    try:
        ws_root = package.root
    except ValueError:
        return None
    from livery.workshop import package_file_bytes

    raw = package_file_bytes(ws_root, package.directory, RECIPE_FILE)
    if raw is None:
        return None
    return recipe_identity_from_text(raw.decode("utf-8", errors="replace"))


def names_a_reference(package: Package) -> bool:
    """Whether *package*'s recipe declares both ``name`` and ``version``.

    A recipe that does is a conan package, which the workspace resolves
    from its source; one that declares neither, a consumer's recipe
    with requirements alone, is what conan installs for, never a
    workspace package.
    """
    return recipe_identity(package) is not None


def is_conan_package(member: Package) -> bool:
    """Whether *member* holds conan and its recipe names a reference.

    Such a member is a conan package: the conan workspace resolves it
    from its source, and a sibling's recipe requires it by its
    reference. A member that holds conan through a consumer's recipe,
    one that names no reference, is not one.
    """
    from livery.workshop import extension_set

    return EXTENSION in extension_set(member) and names_a_reference(member)


def raise_floors(package: Package, floors: Mapping[str, str]) -> list[str]:
    """Raise each requirement on a member released with *package*; the files changed.

    *floors* names each such member by its path, to the version it
    releases at. A reference to that member in the recipe in the range
    form a requirement writer writes, ``"<name>/[>=<floor>]"``, takes
    that version, in a recipe that names a reference and in a
    consumer's alike. Empty for no floors, for a package with no
    recipe, and for a recipe that names none of them.
    """
    recipe = package.directory / RECIPE_FILE
    if not floors or not recipe.is_file():
        return []
    from livery.workshop import discover_packages

    names = {
        member.name: floors[member.path]
        for member in discover_packages(package.root)
        if member.path in floors and member.path != package.path
    }
    text = original = recipe.read_text("utf-8")
    for name, version in names.items():
        text = re.sub(
            rf'("{re.escape(name)}/\[)(?:\^|>=)[^\]"]+(\]")',
            rf"\g<1>^{version}\g<2>",
            text,
        )
    if text == original:
        return []
    recipe.write_text(text, encoding="utf-8")
    return [RECIPE_FILE]


def stamp_version(package: Package) -> _Stamper:
    """Where a conan package's version lives, ready to stamp."""
    return _Stamper(package)


class _Stamper:
    """Stamp a version into the recipe's ``version``, idempotently."""

    def __init__(self, package: Package) -> None:
        self._package = package

    def homes(self) -> list[Path]:
        """The recipe, the one file the version lives in."""
        return [self._package.directory / "conanfile.py"]

    def stamp(self, version: str) -> list[str]:
        """Write *version* into ``conanfile.py``; what changed."""
        conanfile = self._package.directory / "conanfile.py"
        text = conanfile.read_text("utf-8")
        stamped, count = re.subn(
            r'^(\s*)version = "[^"]+"$',
            rf'\g<1>version = "{version}"',
            text,
            count=1,
            flags=re.M,
        )
        if count != 1:
            fail(f"{conanfile} has no version line to stamp")
        if stamped == text:
            return []
        conanfile.write_text(stamped, encoding="utf-8")
        return ["conanfile.py"]


#: The variables a process reads its temp directory from: ``TMPDIR`` on
#: POSIX, ``TEMP`` and ``TMP`` on Windows. Python's
#: ``tempfile.gettempdir()`` reads all three, in that order.
TEMP_VARIABLES = ("TMPDIR", "TEMP", "TMP")


def _conan(package_dir: Path, *args: str, env: dict[str, str] | None = None) -> Result:
    """One conan invocation through the store's handle, in a temp directory of its own.

    *env* adds to this process's environment rather than replacing
    it: a handle passes what it is given as the child's whole
    environment, never a merge over the parent's.

    Each call gets a fresh temp directory, named to conan in every
    variable of `TEMP_VARIABLES` and removed after the call, whether
    conan succeeds, fails, or cannot start. conan writes some temp
    files at a fixed name: ``conan cache save`` writes
    ``pkglist.json`` straight into ``tempfile.gettempdir()``, adds it
    to the archive and removes it. Two conan processes sharing a temp
    directory, two gates on one machine say, write and remove that one
    file, and the second to read it raises ``FileNotFoundError``. A
    separate conan home does not separate the temp directory.

    Raises:
        Failed: when conan is not deployed on this machine, naming
            the sync that supplies it.
    """
    child_env = {**os.environ, **(env or {})}
    if tools.Tool.is_live(tools.conan):
        from livery.toolroom.env import DEFAULT_ENV_DIR, LEGACY_ENV_DIR
        from livery.workshop import deployed_tool, undeployed, workspace_root

        ws_root = next(
            (
                p
                for p in (package_dir, *package_dir.parents)
                if (p / DEFAULT_ENV_DIR).is_dir() or (p / LEGACY_ENV_DIR).is_dir()
            ),
            None,
        ) or workspace_root(package_dir)
        if ws_root is None:
            undeployed("conan")
        conan_bin = deployed_tool(ws_root, "conan")
        existing = child_env.get("PATH", "")
        child_env["PATH"] = (
            f"{conan_bin.parent}{os.pathsep}{existing}"
            if existing
            else str(conan_bin.parent)
        )
    with tempfile.TemporaryDirectory(prefix="conan-") as temp:
        own = dict.fromkeys(TEMP_VARIABLES, temp)
        try:
            return tools.conan.opts(
                cwd=package_dir,
                env={**child_env, **own},
                nofail=True,
                recorded=False,
            )(*args)
        except OSError:
            from livery.workshop import undeployed

            undeployed("conan")


#: The remote name the workshop configures on the conan client. One
#: name, always re-pointed at the resolved target, so a stale remote
#: from an earlier workspace cannot swallow an upload.
CONAN_REMOTE = "workshop"


#: How a saved cache is named, per package version and host: the
#: asset name on the release, and the file name in ``dist/``. The
#: host key is the store's (``linux-x64``), so a consumer asks for
#: its own host's file by name alone.
CACHE_NAME = "{name}-{version}-{host}.tgz"


def cache_name(name: str, version: str, host: str = "") -> str:
    """The saved-cache file name for *name* at *version* on *host*.

    *host* defaults to the machine running this, as the store keys
    hosts.
    """
    from livery.toolroom.env import host_key

    return CACHE_NAME.format(
        name=name,
        version=version,
        host=host or host_key(platform.system(), platform.machine()),
    )


#: The recipe a conan member holds, the one file its reference is read from.
RECIPE_FILE = "conanfile.py"

#: The conan workspace file at the workspace root, which conan reads
#: from any directory below it.
WORKSPACE_FILE = "conanws.yml"


#: The name a package lists this extension by.
EXTENSION = "conan"


def workspace_file(root: Path, *, absolute: bool = False) -> str:
    """The conan workspace file for *root*: each conan member, from its source.

    The fragment this extension declares: the workshop writes it at
    the root while a package's set holds conan and withdraws it with
    the last package that did. A package that lists conan, or an
    extension that requires it, holds it
    ([livery.workshop.extension_set][]). The members are
    listed in path order.

    Conan finds the file by walking up from the directory a command
    runs in, so a command inside the workspace resolves each member
    from its source tree, and one outside resolves it from the cache
    or a remote. Nothing is registered in the conan home, so a
    workspace leaves nothing behind, and each checkout of a repository
    resolves to its own sources. An entry names its member by path
    alone: conan reads the reference from the recipe's ``name`` and
    ``version``, so the file stays right when a release stamps the
    version.

    A member whose recipe names no reference is left out: conan
    deduces a workspace package's reference from the recipe's ``name``
    and ``version``, and a consumer's recipe, requirements alone, is
    what conan installs for, never a workspace package.

    Args:
        root: The workspace root, whose members the file lists.
        absolute: Whether each entry is the member's absolute POSIX
            path, for a copy placed outside the root: a Linux build
            container mounts the root at its host path and reads such
            a copy beside the package it builds. False writes the
            paths relative to the root, for the file the root holds.
    """
    from livery.workshop import discover_packages

    entries = [
        f"  - path: {(root / member.path).as_posix()}"
        if absolute
        else f"  - path: {member.path}"
        for member in discover_packages(root)
        if is_conan_package(member)
    ]
    # An empty list, spelled: a bare key reads as nothing, and conan's
    # loader fails iterating it, while a workspace of consumers alone
    # is a workspace with no package.
    lines = [
        "# The conan workspace: a conan command run inside this folder",
        "# resolves each package below from its source tree. Rendered from",
        "# the members packaged with conan; the gate keeps it matching.",
        *(["packages:", *entries] if entries else ["packages: []"]),
    ]
    return "\n".join(lines) + "\n"


#: Serializes and refcounts nested ``workspace_aside`` blocks per resolved root.
_WORKSPACE_ASIDE_LOCK = threading.RLock()
_WORKSPACE_ASIDE_COUNTS: dict[Path, int] = {}


@contextmanager
def workspace_aside(root: Path) -> Generator[None]:
    """Hide *root*'s conan workspace for the block, so members resolve from the cache.

    A release leg builds what the release ships: a member's
    ``conan create`` and an extension's wheel resolve a sibling to the
    package the leg created, never to its source tree. Conan finds the
    workspace from the directory a command runs in and has no switch
    to ignore it, so the file moves aside for the block and comes back
    after it, a failure included. A leg killed inside the block leaves
    the file aside, and the next ``sync`` writes it again.
    """
    resolved = root.resolve()
    path = resolved / WORKSPACE_FILE
    aside = path.with_name(f"{WORKSPACE_FILE}.aside")
    entered = False
    with _WORKSPACE_ASIDE_LOCK:
        depth = _WORKSPACE_ASIDE_COUNTS.get(resolved, 0)
        if depth > 0 or path.is_file():
            if depth == 0:
                os.replace(path, aside)
            _WORKSPACE_ASIDE_COUNTS[resolved] = depth + 1
            entered = True
    if not entered:
        yield
        return
    try:
        yield
    finally:
        with _WORKSPACE_ASIDE_LOCK:
            remaining = _WORKSPACE_ASIDE_COUNTS[resolved] - 1
            if remaining == 0:
                del _WORKSPACE_ASIDE_COUNTS[resolved]
                if aside.is_file():
                    os.replace(aside, path)
            else:
                _WORKSPACE_ASIDE_COUNTS[resolved] = remaining


def save_cache(package: Package, version: str, into: Path) -> Path:
    """Save this host's built package out of the conan cache; the file.

    The release matrix runs one leg per wheel platform: each leg
    creates the package for its own host and saves it here, the
    collection gathers every leg's file, and the wave attaches them
    all to the member's release. ``conan cache restore`` reads one
    back on any machine.

    Raises:
        Failed: when conan refuses the save; the message carries its
            output.
    """
    into.mkdir(parents=True, exist_ok=True)
    archive = into / cache_name(package.name, version)
    result = _conan(
        package.directory,
        "cache",
        "save",
        f"{package.name}/{version}:*",
        "--file",
        str(archive),
    )
    if result.code != 0:
        fail(
            f"conan cache save ({package.name}/{version}) exited"
            f" {result.code}:\n{result.stdout[-3000:]}{result.stderr[-2000:]}"
        )
    return archive


def restore_cache(archive: Path, *, cwd: Path) -> None:
    """Restore the package a saved cache file holds into the conan cache.

    ``conan cache restore`` reads *archive*, a file `save_cache` wrote
    on any machine, and puts its package where a build resolves it and
    an upload reads it. Conan runs in *cwd*.

    Raises:
        Failed: when conan refuses the restore; the message carries its
            output.
    """
    result = _conan(cwd, "cache", "restore", str(archive))
    if result.code != 0:
        fail(
            f"conan cache restore ({archive.name}) exited {result.code}:\n"
            f"{result.stdout[-3000:]}{result.stderr[-2000:]}"
        )


def collected_caches(package: Package, version: str) -> list[Path]:
    """The saved caches in *package*'s ``dist/`` for *version*, in name order.

    One file per host. A saved cache is the file `save_cache` names for
    a host the store knows, ``<name>-<version>-<host>.tgz``, so a file
    for another version is never among them. Both routes that ship the collected
    caches read this: the releases route attaches them, and the folder
    and remote routes restore them before the upload.
    """
    from livery.toolroom.env import HOSTS

    dist = package.directory / "dist"
    named = (dist / cache_name(package.name, version, host) for host in HOSTS)
    return sorted(path for path in named if path.is_file())


def restore_collected(package: Package, version: str) -> None:
    """Restore every saved cache the run collected for *version* into the conan cache.

    A job of the release creates the package on each of its legs and
    saves it per host (`save_cache`), and the publish job collects every
    leg's file into ``dist/``. The publish job's conan cache is its own
    and starts without the package. Each host's file is restored, in
    name order, so the upload, which reads that cache, sends every
    host's binary the run collected: the same hosts the releases route
    attaches (`collected_caches`). A file for another version is not
    restored.

    Raises:
        Failed: when ``dist/`` holds no saved cache for *version*,
            naming the member, the version and the files ``dist/``
            holds; and when conan refuses a restore, before anything
            uploads.
    """
    caches = collected_caches(package, version)
    if not caches:
        dist = package.directory / "dist"
        held = sorted(path.name for path in dist.iterdir()) if dist.is_dir() else []
        fail(
            f"{package.name}: dist/ holds no saved conan cache for {version}; it"
            f" holds {', '.join(held) or 'nothing'}. Each leg of the job that"
            f" builds {package.name} saves one, named like"
            f" {cache_name(package.name, version)}: re-run the release so that"
            " job saves them before the wave."
        )
    for cache in caches:
        restore_cache(cache, cwd=package.directory)
        print(f"  conan: {package.name}/{version} restored from dist/{cache.name}")


def publish_artifact(
    package: Package,
    root: Path,
    *,
    version: str,
    target: RegistryTarget,
    prebuilt: bool = False,
) -> bool:
    """Publish the package to the resolved target: conan's publish step calls it.

    Three routes, by what the ladder resolved: the forge's own
    releases, a folder, or a conan remote. On the remote route conan
    logs in with the target's token, the forge lane's token for a
    forge's own registry, unless conan's own variables are set
    (``publish``).

    *prebuilt* says a job of the run built the package and the run
    collected the saved caches into ``dist/``, so this job built
    nothing. The folder and remote routes read the conan cache, and
    restore every host's file into it first (`restore_collected`), so
    the upload sends every host's binary the run collected. The
    releases route attaches the same files themselves and restores
    nothing.
    """
    if target.releases:
        return publish_to_releases(package, root, version=version)
    if prebuilt:
        restore_collected(package, version)
    return publish(
        package, target.url, version=version, local=target.local, token=target.token
    )


def changelog_entry(package: Package, version: str) -> str:
    """The changelog section for *version*; empty when there is none.

    The body of the release the caches ride on, so a person reading
    the release page sees what changed, not a bare tag.
    """
    changelog = package.directory / "CHANGELOG.md"
    if not changelog.is_file():
        return ""
    lines = changelog.read_text("utf-8").splitlines()
    heads = [
        index
        for index, line in enumerate(lines)
        if line.startswith("## ") and version in line
    ]
    if not heads:
        return ""
    start = heads[0] + 1
    end = next(
        (index for index in range(start, len(lines)) if lines[index].startswith("## ")),
        len(lines),
    )
    return "\n".join(lines[start:end]).strip()


def publish_to_releases(package: Package, root: Path, *, version: str) -> bool:
    """Attach every host's saved cache and a sealed manifest to the member's release.

    The route for a forge that hosts no conan registry or a workspace declaring
    ``store = "releases"``: the release of the receipt tag carries the per-host
    caches and a sealed release manifest. Write-once and idempotent: matching
    assets walk past, differing bytes refuse loudly.

    Returns:
        True when this call attached anything; False when the release already
        carried every cache and an identical manifest.

    Raises:
        Failed: when ``dist/`` holds no saved cache for *version*, when
            already-attached bytes differ, or when the forge refuses.
    """
    from livery.workshop import upload_release_assets

    caches = collected_caches(package, version)
    if not caches:
        fail(
            f"{package.name}: no saved conan cache in dist/ for {version}."
            " Each wheel platform's leg saves one"
            f" ({cache_name(package.name, version)}) and the collection"
            " brings them here, so this wave ran without the matrix."
        )
    return upload_release_assets(
        root,
        package=package,
        version=version,
        files=caches,
        body=changelog_entry(package, version),
        content_types={cache.name: "application/gzip" for cache in caches},
    )


def publish(
    package: Package, target_url: str, *, version: str, local: bool, token: str = ""
) -> bool:
    """Upload the recipe to the resolved target; False when already there.

    A remote target gets ``conan upload`` through the ``workshop``
    remote (re-pointed at *target_url* first, so the name never
    drifts). A folder target gets ``conan cache save``: the saved
    tarball lands as ``<dir>/<name>-<version>.tgz``, and
    ``conan cache restore`` reads it back on any machine.

    The upload logs in with *token* when conan's own variables are
    unset: ``CONAN_LOGIN_USERNAME`` and ``CONAN_PASSWORD``, or the
    pair scoped to the ``workshop`` remote. Set, they win. With
    neither, the upload is anonymous, and the refusal teaches the
    variables when the remote wants a login.
    """
    ref = f"{package.name}/{version}"
    if local:
        directory = Path(target_url)
        directory.mkdir(parents=True, exist_ok=True)
        archive = directory / f"{package.name}-{version}.tgz"
        result = _conan(
            package.directory,
            "cache",
            "save",
            f"{ref}:*",
            "--file",
            str(archive),
        )
        if result.code != 0:
            fail(
                f"conan cache save ({ref}) exited {result.code}:\n"
                f"{result.stdout[-3000:]}{result.stderr[-2000:]}"
            )
        return True
    added = _conan(
        package.directory,
        "remote",
        "add",
        CONAN_REMOTE,
        target_url,
        "--force",
    )
    if added.code != 0:
        fail(
            f"conan remote add {CONAN_REMOTE} {target_url} exited"
            f" {added.code}:\n{added.stdout}{added.stderr}"
        )
    result = _conan(
        package.directory,
        "upload",
        ref,
        "-r",
        CONAN_REMOTE,
        "--confirm",
        env=_login_env(token),
    )
    if result.code != 0:
        output = f"{result.stdout}{result.stderr}"
        if "already" in output.lower() and "exist" in output.lower():
            print(f"  {package.name}: already uploaded; walking past")
            return False
        hint = ""
        if "401" in output or "auth" in output.lower():
            hint = (
                "\n  the remote wants credentials: set"
                " CONAN_LOGIN_USERNAME and CONAN_PASSWORD (conan's own"
                " variables) and re-run"
            )
        fail(f"conan upload ({ref}) exited {result.code}:\n{output[-3000:]}{hint}")
    return True


#: The user conan logs in as with a registry's token. A forge's own
#: registry authenticates the token and ignores the name.
TOKEN_USER = "workshop"


def _login_env(token: str) -> dict[str, str]:
    """Conan's login for the ``workshop`` remote from *token*; empty to add none.

    Empty when there is no token, and when conan's own variables are
    set, generic or scoped to the remote: those win. Otherwise the
    pair scoped to the remote, so no other remote sees the token.
    """
    scope = CONAN_REMOTE.upper()
    own = (
        "CONAN_LOGIN_USERNAME",
        "CONAN_PASSWORD",
        f"CONAN_LOGIN_USERNAME_{scope}",
        f"CONAN_PASSWORD_{scope}",
    )
    if not token or any(os.environ.get(name) for name in own):
        return {}
    ci_job_token = os.environ.get("CI_JOB_TOKEN", "")
    user = "ci_job_token" if ci_job_token and token == ci_job_token else TOKEN_USER
    return {
        f"CONAN_LOGIN_USERNAME_{scope}": user,
        f"CONAN_PASSWORD_{scope}": token,
    }


class ConanRegistry:
    """The wave's probe against a conan target; fits the Registry seam.

    Three routes, matching the publisher's: the forge's releases
    answer from each member's release assets, a remote answers from
    ``conan list``, and a folder answers from the saved tarball
    names in the directory.
    """

    def __init__(self, target: RegistryTarget, *, root: Path) -> None:
        self._target = target
        self._url = target.url
        self._local = target.local
        self._cwd = root
        self._root = root
        self._release_probe: object | None = None

    def versions(self, name: str) -> tuple[str, ...]:
        """The published versions of *name* at the target."""
        if self._target.releases:
            return self._released_versions(name)
        if self._local:
            directory = Path(self._url)
            prefix = f"{name}-"
            return tuple(
                sorted(
                    path.name[len(prefix) : -len(".tgz")]
                    for path in directory.glob(f"{prefix}*.tgz")
                )
            )
        import json

        _conan(self._cwd, "remote", "add", CONAN_REMOTE, self._url, "--force")
        login = _login_env(self._target.token)
        result = _conan(
            self._cwd,
            "list",
            f"{name}/*",
            "-r",
            CONAN_REMOTE,
            "--format=json",
            **({"env": login} if login else {}),
        )
        if result.code != 0:
            return ()
        try:
            data = json.loads(result.stdout)
        except ValueError:
            return ()
        listed = data.get(CONAN_REMOTE, {})
        versions = []
        for ref in listed:
            _, _, version = str(ref).partition("/")
            if version:
                versions.append(version)
        return tuple(sorted(versions))

    def _released_versions(self, name: str) -> tuple[str, ...]:
        """The versions whose release is sealed by a valid manifest for *name*."""
        from livery.workshop import ReleaseRegistry

        if not isinstance(self._release_probe, ReleaseRegistry):
            self._release_probe = ReleaseRegistry(self._root, target=self._target)
        return self._release_probe.versions(name)


def restore_from_releases(root: Path, name: str, version: str, *, cwd: Path) -> None:
    """Restore *name* at *version* from a verified release store into the conan cache.

    Resolves ``store = "releases"`` entries in ``[[registries.conan]]`` (both
    this workspace's own release store and foreign ``repository = "owner/repo"``
    entries), verifies the release manifest and downloaded bytes, and runs
    ``conan cache restore``.

    Raises:
        Failed: when no release entry serves *name* at *version*, the manifest
            or bytes fail verification, or the release carries no cache for
            this host.
    """
    from livery.workshop import restore_release_assets

    wanted = cache_name(name, version)
    with tempfile.TemporaryDirectory() as scratch:
        (archive,) = restore_release_assets(
            root,
            kind="conan",
            package_name=name,
            version=version,
            dest=Path(scratch),
            wanted_names=(wanted,),
        )
        restore_cache(archive, cwd=cwd)
    print(f"  conan: {name}/{version} restored from releases")


def verify_digest(name: str, data: bytes, digest: str) -> None:
    """Check *data* against the forge's *digest*; a mismatch refuses.

    An empty digest is a forge that reports none: the bytes are used
    and the line says they were not checked, which is the honest
    state rather than a silent pass.

    Raises:
        Failed: when the digest is a sha256 the bytes do not match,
            or names an algorithm this does not know.
    """
    import hashlib

    if not digest:
        print(f"  conan: {name} carries no digest on the release; not verified")
        return
    algorithm, _, expected = digest.partition(":")
    if algorithm != "sha256":
        fail(
            f"{name}: the release reports a {algorithm or 'nameless'} digest,"
            " and the restore verifies sha256; upload it again from a"
            " forge that reports one"
        )
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        fail(
            f"{name}: the downloaded cache does not match the release's"
            f" digest (wanted {expected}, read {actual}); the release asset"
            " changed under the tag"
        )


def profile_path(environ: Mapping[str, str]) -> Path:
    """Conan's default profile file: under ``CONAN_HOME``, else ``~/.conan2``."""
    home = environ.get("CONAN_HOME") or str(Path.home() / ".conan2")
    return Path(home) / "profiles" / "default"


def profile_names_compiler(path: Path) -> bool:
    """Whether the profile file at *path* names a compiler under ``[settings]`` itself.

    A plain read, no process: the answer a sync wants on every job
    whose profile is already detected. False when the file is not
    there or names no compiler in its own lines; an ``include`` may
    name one, and conan is asked then.
    """
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section != "settings" or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == "compiler" and value.strip():
            return True
    return False


#: Held while one call checks and makes the default profile. The
#: release wave builds members side by side, each conan build makes the
#: profile first, and two ``conan profile detect`` runs against one conan
#: home race.
_PROFILE_LOCK = threading.Lock()


def ensure_profile(cwd: Path, *, env: Mapping[str, str] | None = None) -> list[str]:
    """Make conan's default profile name a compiler; a line when it was replaced.

    `conan create` refuses a profile that names no compiler. The
    cmake-conan provider writes the default profile itself when there
    is none, from inside CMake's configure, where conan's detection
    finds no compiler, and every later conan call keeps that profile.
    So a missing profile is detected here before anything configures,
    and one that names no compiler is detected again, which replaces
    it. A profile that names a compiler is kept as it is, and when its
    file says so no conan process starts: this runs before every
    install, on every job. Calls in one process take turns, so no two
    detections run at once, and a call that waited finds the profile
    the one before it made.

    Returns:
        The line saying the profile was detected again; empty when it
        named a compiler already, or was missing and is detected now.

    Raises:
        Failed: when conan cannot detect or show the profile, in its
            own words, or when detection finds no compiler here.
    """
    child_env = dict(env) if env is not None else None
    profile_env = os.environ if env is None else env
    with _PROFILE_LOCK:
        if profile_names_compiler(profile_path(profile_env)):
            return []
        _detect_profile(cwd, "--exist-ok", env=child_env)
        if "compiler" in _host_settings(cwd, env=child_env):
            return []
        _detect_profile(cwd, "--force", env=child_env)
        settings = _host_settings(cwd, env=child_env)
    compiler = settings.get("compiler")
    if compiler is None:
        fail(
            "conan's default profile names no compiler, and `conan profile"
            " detect` found none on this machine: install a C and C++"
            " compiler, or name one with CC and CXX, then re-run"
        )
    named = f"{compiler} {settings.get('compiler.version', '')}".rstrip()
    return [f"  conan: the default profile named no compiler; detected again: {named}"]


def _detect_profile(cwd: Path, mode: str, *, env: dict[str, str] | None = None) -> None:
    """Run ``conan profile detect`` with *mode*, ``--exist-ok`` or ``--force``."""
    result = _conan(cwd, "profile", "detect", mode, env=env)
    if result.code != 0:
        fail(
            f"conan profile detect exited {result.code}:\n"
            f"{result.stdout}{result.stderr}"
        )


def _host_settings(cwd: Path, *, env: dict[str, str] | None = None) -> dict[str, str]:
    """The host settings of conan's default profile, read from its JSON."""
    result = _conan(cwd, "profile", "show", "--format=json", env=env)
    if result.code != 0:
        fail(
            f"conan profile show exited {result.code}:\n{result.stdout}{result.stderr}"
        )
    settings: dict[str, str] = json.loads(result.stdout)["host"]["settings"]
    return settings


def build(package: Package, root: Path, *, epoch: int = 0) -> Path:
    """Package *package* through ``conan create``; the conan cache dir.

    ``conan create`` exports the recipe, builds in the cache, and
    packages the result there; publishing uploads from the cache, so
    nothing lands in a ``dist/`` directory. Conan's default profile is
    made to name a compiler first (``ensure_profile``). Returns the
    package's ``build`` directory, for the caller to inspect. Every
    backend's build takes *epoch*; conan writes its own metadata, so
    this one does not read it.
    """
    del epoch
    from livery.extensions.conan import _consumer
    from livery.workshop import extension_set

    _consumer.check_rust_staticlib_closure(package.directory, root)
    build_env = (
        _consumer.rust_build_env(root) if _consumer._workspace_has_rust(root) else None
    )
    create_args: list[str] = ["create", "."]
    if "cmake" in extension_set(package) and _consumer._ninja_available(
        root, build_env if build_env is not None else os.environ
    ):
        create_args.extend(["-c", "tools.cmake.cmaketoolchain:generator=Ninja"])
    with workspace_aside(root):
        if build_env is not None:
            for line in ensure_profile(package.directory, env=build_env):
                print(line)
            result = _conan(package.directory, *create_args, env=build_env)
        else:
            for line in ensure_profile(package.directory):
                print(line)
            result = _conan(package.directory, *create_args)
    if result.code != 0:
        fail(
            f"conan create ({package.name}) exited {result.code}:\n"
            f"{result.stdout[-4000:]}{result.stderr[-2000:]}"
        )
    return package.directory / "build"
