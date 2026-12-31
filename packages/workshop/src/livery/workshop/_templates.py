"""The workspace's generated files: the drift check, the writer, new members.

The listed extensions' files are composed by the fragment engine
(`livery.workshop._shipped_files`); the CI files and the codeowners file
are generated from the contract. `drift_check` judges both against the
repository as the gate's `fm drift.check`; `apply_project` writes both,
and `fm sync` runs it, which is the recovery for drift.

Each installed template is a verb, ``fm new.package.<template> <name>
--<option>=<answer>``, made from its declaration by
`generate_template_verbs` when the plugin loads. It writes a member
born from the template into ``packages/<name>`` through
`render_member` (`livery.workshop._scaffolding`), the one function every
creation calls, and a fresh runner adds the member to the project
files.
"""

from __future__ import annotations

import inspect
import re
import weakref
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

import livery.footman as footman
from livery.footman import Group, doc, fail
from livery.workshop._contract import contract_eval_cache, load_contract
from livery.workshop._extensions import (
    stack_entries,
    workspace_root,
)
from livery.workshop._identity import default_description, identity, python_dirs
from livery.workshop._pythons import python_floor, runner_script

if TYPE_CHECKING:
    from livery.workshop._declaration import DeclaredTemplate, TemplateOption
    from livery.workshop._packages import Package

#: What ``fm new`` does, and what ``fm new.package`` does.
NEW_HELP = (
    "Create a project from the extensions' starter files, or a package from a preset"
)
PACKAGE_HELP = "Create a package from an installed template: one task per template"


def _root() -> Path:
    """The workspace root, or fail."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    return root


def _requirement_name(spec: str) -> str:
    """The distribution a requirement spec names, extras and floors cut."""
    return re.split(r"[\[<>=!~; ]", spec.strip(), maxsplit=1)[0]


def registry_injections(
    root: Path, *, contract: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The contract's ``[[registries.python]]`` entries, as render inputs.

    Only the committed ``[[registries.python]]`` array feeds a render:
    the resolution ladder's environment rung is machine truth, and a
    rendered file must derive from the repository alone or the drift
    check would judge each machine differently. Release-store entries
    are omitted from uv's HTTP index list.
    """
    loaded = contract if contract is not None else load_contract(root / "workshop.toml")
    table = loaded.get("registries") or {}
    raw = table.get("python") if isinstance(table, dict) else None
    indexes: list[dict[str, str]] = []
    prerelease = ""
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            if not prerelease and entry.get("prerelease"):
                prerelease = str(entry["prerelease"])
            if entry.get("store") == "releases":
                continue
            url = str(entry.get("url") or entry.get("publish") or "").strip()
            if not url:
                continue
            name = "workshop" if not indexes else f"workshop-{len(indexes) + 1}"
            indexes.append({"name": name, "url": url})
    primary = indexes[0]["url"] if indexes else ""
    return {
        "python_registry": primary,
        "python_registries": indexes,
        "python_prerelease": prerelease,
    }


def render_injections(
    root: Path,
    answers: dict[str, Any],
    *,
    packages: tuple[Package, ...] | None = None,
) -> dict[str, Any]:
    """The render-time values no answer stores.

    Identity is answered, configuration is declared: the runner's
    name belongs to the process, the Python floor to the root
    ``pyproject.toml``, the extensions and the registry to
    ``workshop.toml``. Every project render mixes these in, so the
    answers hold identity and the ``packages`` roster alone.
    """
    entries = stack_entries(root)
    if not entries:
        fail(
            "workshop.toml declares no [workspace] extensions: the render"
            " needs the stack (the base extension is livery.workshop)"
        )
    members = {
        _requirement_name(str(entry.get("dev", "")))
        for entry in answers.get("packages", [])
        if isinstance(entry, dict)
    }
    from livery.workshop._dependencies import dependency_injections
    from livery.workshop._packages import (
        discover_packages,
        is_sparse_checkout,
        package_roots,
    )
    from livery.workshop._queries import EDITOR_EXTENSIONS, answer, workspace_answers
    from livery.workshop._steps import render_step_options
    from livery.workshop._tools import locked_tool_versions
    from livery.workshop._variables import workspace_variables

    roots = package_roots(root)
    raw_packages = [
        entry for entry in answers.get("packages", []) if isinstance(entry, dict)
    ]
    if packages is not None:
        discovered = packages
    elif raw_packages and (
        any((root / r).is_dir() for r in roots) or is_sparse_checkout(root)
    ):
        discovered = discover_packages(root)
    else:
        discovered = ()
    by_key = {(pkg.member, pkg.name): pkg.path for pkg in discovered}
    enriched_packages = [
        {
            **entry,
            "path": by_key.get(
                (str(entry.get("dir", "")), str(entry.get("name", ""))),
                f"packages/{entry.get('dir', '')}",
            ),
        }
        for entry in raw_packages
    ]
    contract_path = root / "workshop.toml"
    root_contract = load_contract(contract_path) if contract_path.is_file() else {}
    from livery.toolroom import TableError, parse_stub_targets

    toolroom_table = root_contract.get("toolroom")
    try:
        stub_targets = (
            parse_stub_targets(toolroom_table, where="workshop.toml: [toolroom] stubs")
            if isinstance(toolroom_table, Mapping)
            else {}
        )
    except TableError as error:
        fail(str(error))
    ws_answers = workspace_answers(root)
    ext_reqs = _extension_requirements(
        entries,
        members,
        github_app=_workspace_uses_github_app(root, contract=root_contract),
    )
    extra_reqs: list[str] = []
    for query_name in ("python.dev-group", "python.docs-group"):
        raw_reqs = ws_answers.get(query_name)
        if isinstance(raw_reqs, (list, tuple)):
            extra_reqs.extend(str(item) for item in raw_reqs)
    step_defaults, step_overrides = render_step_options(root, packages=discovered)
    ws_env = [
        {
            "name": var.name,
            "always": var.always,
            "value_posix": var.render(""),
            "value_windows": var.render("", devnull="NUL"),
        }
        for var in workspace_variables(root)
        if not var.placed
    ]
    injected: dict[str, Any] = {
        "runner_prog": footman.prog(),
        "data_dir_var": footman.directory_variable("DATA_DIR"),
        "contract": root_contract,
        "tool_versions": locked_tool_versions(root),
        "workspace_env": ws_env,
        "python_floor": python_floor(root),
        # The root-relative directories holding workspace packages.
        "package_roots": list(roots),
        "packages": enriched_packages,
        # Workspace-level step option defaults and per-package boolean overrides.
        "step_options": step_defaults,
        "step_option_overrides": step_overrides,
        # Configured toolroom stub directories by language target.
        "stub_targets": stub_targets,
        # The workspace's own tests directory, which the checkers and
        # the test runner read only while it exists: a newborn has none.
        "root_tests": ["tests"] if (root / "tests").is_dir() else [],
        # Each python member's src and tests that hold a python file: a
        # checker such as mypy refuses a named directory with none, and
        # an extension's src may hold data alone.
        "python_dirs": python_dirs(root, packages=discovered),
        # The workspace-level queries' answers, by name, each answered
        # when a template reads it: the dev group's tool lines, the docs
        # group's lines, pytest's addopts. A listed extension's answer
        # lands here, and an unlisted one's leaves with it.
        "queries": ws_answers,
        "extension_imports": [import_path for import_path, _ in entries],
        # One line per distribution: a wheel may ship several extensions.
        "extension_requirements": ext_reqs,
        # The editor extension ids the listed extensions answer.
        "extensions": list(answer(root, EDITOR_EXTENSIONS)),
        **registry_injections(root, contract=root_contract),
        **dependency_injections(
            root,
            extension_requirements=ext_reqs,
            extra_requirements=extra_reqs,
        ),
    }
    injected["fragments"] = compose_fragments(
        {**answers, **injected}, owners=tuple(name for name, _ in entries)
    )
    return injected


def _workspace_uses_github_app(
    root: Path, *, contract: Mapping[str, Any] | None = None
) -> bool:
    """Whether any ``[forge.identity.<role>]`` declares ``source = "app"``."""
    if contract is None:
        path = root / "workshop.toml"
        if not path.is_file():
            return False
        loaded: Mapping[str, Any] = load_contract(path)
    else:
        loaded = contract
    forge_table = loaded.get("forge")
    if not isinstance(forge_table, Mapping):
        return False
    identities = forge_table.get("identity")
    if not isinstance(identities, Mapping):
        return False
    return any(
        isinstance(entry, Mapping) and str(entry.get("source", "")).strip() == "app"
        for entry in identities.values()
    )


def _attach_requirement_extra(spec: str, extra: str) -> str:
    """Attach PEP 508 *extra* to distribution requirement *spec* if not present."""
    name = _requirement_name(spec)
    tail = spec[len(name) :]
    if tail.startswith("["):
        end = tail.find("]")
        if end != -1:
            existing = [item.strip() for item in tail[1:end].split(",") if item.strip()]
            if extra not in existing:
                existing.append(extra)
            return f"{name}[{','.join(existing)}]{tail[end + 1 :]}"
    return f"{name}[{extra}]{tail}"


def _extension_requirements(
    entries: tuple[tuple[str, str], ...],
    members: set[str],
    *,
    github_app: bool = False,
) -> list[str]:
    """The dev group's line for each stack distribution that is not a member.

    One line per distribution, since a wheel may ship several
    extensions. When *github_app* is true, ``livery-workshop`` carries the
    ``[github-app]`` extra so ``uv.lock`` and Tier 1 pin files include PyCA
    ``cryptography`` automatically.
    """
    found: list[str] = []
    for _name, dist in entries:
        dist_name = _requirement_name(dist)
        if dist_name in members:
            continue
        if github_app and dist_name == "livery-workshop":
            dist = _attach_requirement_extra(dist, "github-app")
        found.append(dist)
    return list(dict.fromkeys(found))


def compose_fragments(
    data: dict[str, Any], *, owners: Collection[str] | None = None
) -> dict[str, str]:
    """The step records' fragments composed per rendered file over *data*."""
    from livery.workshop._fragment_engine import compose_project

    return compose_project(fragment_data(data), owners=owners)


def fragment_data(data: dict[str, Any]) -> dict[str, Any]:
    """*data* with what the step records' fragments read beside it.

    The roster is split the way the project file splits it, ``py`` for
    the members with a dev entry and ``native`` for the rest, and the
    per-file ignores the claims render are added for the sets of
    extensions the members hold, each entry's ``extensions``. A roster
    with no member renders the ignores of the
    workspace's own unit alone. The fragment engine reads the step
    records' fragments through this.
    """
    from livery.workshop._steps import per_file_ignores

    roster = [entry for entry in data.get("packages", []) if isinstance(entry, dict)]
    held = {
        tuple(str(name) for name in entry.get("extensions", ())) for entry in roster
    }
    return {
        **data,
        "py": [entry for entry in roster if entry.get("dev")],
        "native": [entry for entry in roster if not entry.get("dev")],
        # The per-file ignores the claims render, for the sets present.
        "per_file_ignores": per_file_ignores(sorted(held)),
    }


def package_injections(
    root: Path,
    *,
    contract: Mapping[str, Any] | None = None,
    project_identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The render-time values a package render takes from the contract.

    The forge facts feed the changelog's link bases; asking them per
    package would let one workspace's packages disagree about where
    they live.
    """
    loaded = contract if contract is not None else load_contract(root / "workshop.toml")
    forge_table = loaded.get("forge") or {}
    proj = project_identity if project_identity is not None else identity(root)

    return {
        "runner_prog": footman.prog(),
        "python_floor": python_floor(root),
        "forge_kind": str(forge_table.get("kind", "github")),
        "forge_owner": str(forge_table.get("owner", "")),
        "forge_url": str(forge_table.get("url", "")),
        "project_name": proj["project_name"],
    }


def _lf(data: bytes) -> bytes:
    """The bytes with LF endings, whatever the platform wrote.

    Git holds LF, and a file written on Windows may carry CRLF, so both
    sides normalise before any compare or write. Without this the
    Windows gate drifts on every file.
    """
    return data.replace(b"\r\n", b"\n")


def project_drift(root: Path) -> list[str]:
    """The drift report: generated files (CI, codeowners) that disagree with *root*.

    Empty when every generated file matches the repository byte for
    byte.
    """
    drift: list[str] = []
    from livery.workshop._ci_generate import generated_files, retired_files
    from livery.workshop._governance import (
        GOVERNANCE_MANIFEST,
        codeowners_file,
        governance_manifest_file,
    )

    with contract_eval_cache():
        ci_generated = dict(generated_files(root))
        generated = dict(ci_generated)
        rendered_owners = codeowners_file(root)
        if rendered_owners is not None:
            from livery.workshop._provenance import generated_header

            generated[root / rendered_owners.path] = (
                generated_header("#") + rendered_owners.content
            )
        rendered_manifest = governance_manifest_file(root)
        manifest_path = root / GOVERNANCE_MANIFEST
        if rendered_manifest is not None:
            from livery.workshop._provenance import generated_header

            generated[manifest_path] = generated_header("#") + rendered_manifest
        elif manifest_path.is_file():
            drift.append(
                f"{GOVERNANCE_MANIFEST}: retired, still present; the apply deletes it"
            )
        for path, content in generated.items():
            relative_generated = path.relative_to(root).as_posix()
            if not path.is_file():
                drift.append(
                    f"{relative_generated}: generated, but missing from the repository"
                )
            elif _lf(path.read_bytes()) != _lf(content.encode()):
                drift.append(f"{relative_generated}: differs from its generation")
        owned_ci = {path.relative_to(root).as_posix() for path in ci_generated}
        for path in retired_files(root, owned=owned_ci):
            drift.append(
                f"{path.relative_to(root).as_posix()}: retired, still present;"
                " the apply deletes it"
            )
    return drift


def _release_baseline(directory: Path) -> str:
    """The [release] baseline a package's contract declares, or empty.

    A migrated distribution's version line predates this workspace;
    the baseline names the version it continues from, and a package
    template reads it as ``release_baseline`` to anchor the first
    release on it.
    """
    data = load_contract(directory / "workshop.toml")
    return str((data.get("release") or {}).get("baseline", ""))


def _release_exclude(directory: Path) -> tuple[str, ...]:
    """The [release] exclude paths a package's contract declares, or empty."""
    data = load_contract(directory / "workshop.toml")
    raw = (data.get("release") or {}).get("exclude", [])
    if not isinstance(raw, list):
        return ()
    return tuple(str(path).strip("/") for path in raw if str(path).strip("/"))


def apply_project(root: Path) -> list[str]:
    """Write the composed and generated files over *root*; the files that changed.

    The fragment engine composes the project file, the editor files, the
    ignore and attribute lines, so a new member reaches `pyproject.toml`
    here; the CI files and the codeowners file are generated after.
    """
    changed: list[str] = []
    from livery.workshop._shipped_files import deliver

    for line in deliver(root):
        verb, _, rest = line.strip().partition(" ")
        path = rest.partition(":")[0].split(" ")[0]
        if path.startswith((".workshop/", ".claude/", ".agents/")):
            continue  # this checkout's own, not the project's render
        if verb in ("wrote", "updated", "removed"):
            changed.append(path)
        else:
            print(line)
    changed.extend(apply_generated(root))
    return changed


def apply_generated(root: Path) -> list[str]:
    """Write the emitted artifacts (CI files, codeowners); what changed.

    The fragment engine's delivery and this together are apply_project,
    which an update runs, so an instance's generated workflows move
    with its workshop.
    """
    changed: list[str] = []
    from livery.workshop._ci_generate import generated_files, retired_files
    from livery.workshop._governance import (
        GOVERNANCE_MANIFEST,
        codeowners_file,
        governance_manifest_file,
    )

    with contract_eval_cache():
        ci_generated = dict(generated_files(root))
        generated = dict(ci_generated)
        rendered_owners = codeowners_file(root)
        if rendered_owners is not None:
            from livery.workshop._provenance import generated_header

            generated[root / rendered_owners.path] = (
                generated_header("#") + rendered_owners.content
            )
        rendered_manifest = governance_manifest_file(root)
        manifest_path = root / GOVERNANCE_MANIFEST
        if rendered_manifest is not None:
            from livery.workshop._provenance import generated_header

            generated[manifest_path] = generated_header("#") + rendered_manifest
        elif manifest_path.is_file():
            manifest_path.unlink()
            changed.append(f"{GOVERNANCE_MANIFEST} (retired)")
        for path, content in generated.items():
            body = _lf(content.encode())
            if not path.is_file() or _lf(path.read_bytes()) != body:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
                changed.append(path.relative_to(root).as_posix())
        owned_ci = {path.relative_to(root).as_posix() for path in ci_generated}
        for path in retired_files(root, owned=owned_ci):
            path.unlink()
            changed.append(f"{path.relative_to(root).as_posix()} (retired)")
    return changed


def drift_check(files: frozenset[str] | None = None) -> None:
    """Fail when a composed or generated file drifts from what writes it.

    The gate's drift check, `fm drift.check`. `fm sync` writes both
    kinds of file, so it is the recovery for every line this names.
    Full rendering already runs for both shipped and generated files, so
    every drifted file is reported even when *files* names a subset.
    """
    from livery.workshop._shipped_files import shipped_drift

    del files
    root = _root()
    with contract_eval_cache():
        drift = shipped_drift(root) + project_drift(root)
    if not drift:
        return
    fail(
        "committed files drift from what writes them:\n  "
        + "\n  ".join(drift)
        + f"\n  run `{footman.prog()} sync`, which writes them again"
    )


#: The package's target path, which every template's verb takes first. Module
#: level, where footman reads a task's annotations.
_Name = Annotated[
    str, doc("package path under a configured package root (e.g. scratch or apps/web)")
]

#: Each verb the generator made, to what it was made from: the template
#: and the options its verb offers.
_MADE: weakref.WeakKeyDictionary[
    Callable[..., None], tuple[DeclaredTemplate, tuple[TemplateOption, ...]]
] = weakref.WeakKeyDictionary()


def generate_template_verbs(
    templates: Mapping[str, DeclaredTemplate], into: Group | None = None
) -> None:
    """Make a verb per template, ``fm new.package.<template>``, from *templates*.

    *templates* are the installed ones by name: the base's, and those
    of each extension of the installed set an installed distribution
    declares, as the mount read them. Each verb takes the package's
    name, then each option the template's chain offers as a keyword
    option (`livery.workshop._scaffolding.verb_options`): choices as a
    `Literal`, the doc as its help line, the default as its default,
    and an option without a default required. Nothing else is read, so
    the command line, its help and its completion follow from the
    declarations alone.

    Run again after the installed set changed, it makes the verb of a
    new template, remakes a verb whose template or options changed, and
    removes the verb of a template that is gone. A task at a template's
    address that the generator did not make is left alone.
    """
    from livery.footman import root_group
    from livery.workshop._scaffolding import verb_options

    parent = _package_group(into if into is not None else root_group)
    for key, task in list(parent.tasks.items()):
        if _made(task) is not None and key not in templates:
            del parent.tasks[key]
    for name, template in templates.items():
        options = verb_options(name, templates)
        existing = parent.tasks.get(name)
        if existing is not None:
            made = _made(existing)
            if made is None or made == (template, options):
                continue
            del parent.tasks[name]
        parent.task(name=name)(_template_verb(template, options))


def _package_group(target: Group) -> Group:
    """The ``new.package`` group under *target*, made when it is missing."""
    held = target.groups.get("new")
    if held is None:
        held = target.group("new", help=NEW_HELP)
    found = held.groups.get("package")
    if found is None:
        found = held.group("package", help=PACKAGE_HELP)
    return found


def _made(
    task: Callable[..., object],
) -> tuple[DeclaredTemplate, tuple[TemplateOption, ...]] | None:
    """What the generator made *task* from; None for a task it did not make."""
    return _MADE.get(inspect.unwrap(task))


def _template_verb(
    template: DeclaredTemplate, options: Sequence[TemplateOption]
) -> Callable[..., None]:
    """The verb that creates a package from *template*, offering *options*."""
    born = template.name

    def verb(name: str, **answers: object) -> None:
        _create(born, name, answers)

    parameters = [
        inspect.Parameter(
            "name", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=_Name
        ),
        *(_parameter(option) for option in options),
    ]
    # footman reads a verb's parameters through inspect.signature, which
    # answers with __signature__ when a function carries one: the options
    # are data, so the signature is built here.
    vars(verb)["__signature__"] = inspect.Signature(parameters, return_annotation=None)
    verb.__doc__ = _verb_doc(template)
    _MADE[verb] = (template, tuple(options))
    return verb


def _parameter(option: TemplateOption) -> inspect.Parameter:
    """*option* as a keyword option of its template's verb."""
    from livery.workshop._declaration import OPTION_TYPES

    answer: Any = OPTION_TYPES[option.type]
    if option.choices:
        # The choices are data, so the Literal is built at run time.
        answer = cast("Any", Literal)[option.choices]
    return inspect.Parameter(
        option.variable,
        inspect.Parameter.KEYWORD_ONLY,
        default=inspect.Parameter.empty if option.default is None else option.default,
        annotation=cast("Any", Annotated)[answer, doc(option.doc)],
    )


def _verb_doc(template: DeclaredTemplate) -> str:
    """The help of *template*'s verb: its doc first, then what a creation does.

    The first line is the summary listings show, so it stays one line;
    the paragraphs after it are wrapped as a docstring is, since footman
    prints a verb's help as written.
    """
    import textwrap

    extends = (
        f", after the files of {template.extends} and each template it extends"
        if template.extends
        else ""
    )
    paragraphs = (
        "Writes the package starter files, then the files of the template"
        f" {template.name}{extends}, into packages/<name>, with the"
        " distribution named <namespace>-<name> and the contract listing"
        " the template's extensions. Each option's answer is checked"
        " before anything is written, and renders the files; nothing"
        " stores it.",
        "A creation installs nothing: a template that needs an extension"
        " the workspace's lists do not hold, or that no installed"
        " distribution declares yet, refuses before anything is written,"
        " naming each. Then the runner the workspace's environment holds"
        " wires the member, run as `new.wire <name>`: it writes the"
        " project files again, and locks and syncs the environment and"
        " the tools.",
    )
    wrapped = (
        textwrap.fill(paragraph, 72, break_on_hyphens=False) for paragraph in paragraphs
    )
    return "\n\n".join((f"Create {template.doc}.", *wrapped))


#: Valid lowercase path segment in a scaffolded package target.
_SEGMENT_RE = re.compile(r"[a-z][a-z0-9-]*")


def _has_explicit_package_roots(root: Path) -> bool:
    """Whether *root*'s contract explicitly declares ``[workspace] package-roots``."""
    contract = root / "workshop.toml"
    if not contract.is_file():
        return False
    from livery.workshop._toml import TOMLDecodeError, open_toml

    try:
        view = open_toml(contract)
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return False
    workspace = view.get("workspace")
    return isinstance(workspace, Mapping) and "package-roots" in workspace


def resolve_member_target(root: Path, name: str) -> tuple[str, str, str]:
    """Resolve a target *name* into ``(pkg_root, member_rel, pkg_path)``.

    Bare names default to the first configured package root. Multi-segment
    paths starting with a configured package root resolve directly under it;
    otherwise workspaces that configure ``[workspace] package-roots`` refuse,
    while default ``packages`` workspaces preserve multi-segment group paths.
    """
    from livery.workshop._packages import PACKAGES_DIR, package_roots

    if (
        not name
        or "\\" in name
        or name.startswith("/")
        or name.endswith("/")
        or "//" in name
    ):
        fail(
            f"package name {name!r}: use lowercase letters, digits, hyphens,"
            " and '/' path segments"
        )
    segments = name.split("/")
    if any(not _SEGMENT_RE.fullmatch(segment) for segment in segments):
        fail(
            f"package name {name!r}: use lowercase letters, digits, hyphens,"
            " and '/' path segments"
        )
    roots = package_roots(root)
    matched = ""
    for candidate in roots:
        if name.startswith(f"{candidate}/") and len(candidate) > len(matched):
            matched = candidate
    if matched:
        return matched, name.removeprefix(f"{matched}/"), name
    if "/" not in name:
        pkg_root = roots[0]
        return pkg_root, name, f"{pkg_root}/{name}"
    if roots != (PACKAGES_DIR,) or _has_explicit_package_roots(root):
        configured = ", ".join(roots)
        fail(
            f"package path {name!r}: root {segments[0]!r} is not in"
            f" [workspace] package-roots ({configured})"
        )
    return PACKAGES_DIR, name, f"{PACKAGES_DIR}/{name}"


def _create(template: str, name: str, answers: Mapping[str, object]) -> None:
    """Create the member at *name* from *template* with *answers*, then wire it.

    The body of every template's verb: the render (`render_member`),
    then the wiring in the runner the workspace's environment holds, a
    fresh process whose mount holds the member's extensions.
    """
    root = _root()
    _pkg_root, _member_rel, pkg_path = resolve_member_target(root, name)
    render_member(root, name, template, answers)
    prog = footman.prog()
    runner = runner_script(root / ".venv")
    if not runner.is_file():
        fail(
            f"{runner} is missing: {root}'s environment has no {prog} to wire"
            f" {pkg_path} with. `uv sync` in {root} installs it; then run"
            f" `{prog} new.wire {name}` there"
        )
    print(f"  {pkg_path}: seeded; the wiring continues with {runner}")
    footman.run([str(runner), "new.wire", name], cwd=root, capture=False)


def render_member(
    root: Path,
    name: str,
    template: str,
    answers: Mapping[str, object] | None = None,
) -> str:
    """Write a member born from *template* into its target path; the import path.

    The one function behind every creation: each template's verb, ``fm
    ci.scale``, and ``fm new.project --extension`` call it. Writes the
    package starter files and the files of the template's chain
    (`livery.workshop._scaffolding.create_package`), rendered with *answers*,
    each answer to one of the chain's options by its variable, and the
    files the records compose for the member. The member's own contract
    is one of the template's files, and discovery finds the member
    through it, so the roster needs no write. The project files, the
    lock and the install are the caller's: `wire_member` runs them for
    one member, and a caller adding many members runs them once after
    the last. Refuses an existing directory, naming it, a template the
    birth cannot take, and an answer the template's options refuse,
    before anything is written.
    """
    from livery.workshop._packages import (
        PACKAGES_DIR,
        _root_is_package_predicate,  # pyright: ignore[reportPrivateUsage]
    )

    pkg_root, _member_rel, pkg_path = resolve_member_target(root, name)
    destination = root / pkg_path
    if destination.exists():
        fail(f"{destination} already exists")
    root_dir = root / pkg_root
    is_pkg = _root_is_package_predicate(root)
    ancestor = destination.parent
    while ancestor != root_dir and ancestor != root:
        if (ancestor / "workshop.toml").is_file() or (
            is_pkg is not None and is_pkg(ancestor)
        ):
            fail(f"{ancestor} is a package: a group directory has no workshop.toml")
        ancestor = ancestor.parent
    facts = identity(root)
    namespace = str(facts.get("namespace_package", ""))
    prefix = namespace.replace(".", "-")
    pkg_dir = (
        pkg_path.removeprefix(f"{PACKAGES_DIR}/")
        if pkg_path.startswith(f"{PACKAGES_DIR}/")
        else pkg_path
    )
    flat = pkg_dir.replace("/", "-")
    package_name = f"{prefix}-{flat}" if prefix else flat
    data: dict[str, Any] = {
        **facts,
        # The forge facts ride the contract: a package's changelog
        # links its own pull requests on the workspace's forge.
        **package_injections(root),
        "package_dir": pkg_dir,
        "package_path": pkg_path,
        "package_name": package_name,
        "package_description": default_description(
            package_name, str(facts.get("project_name", ""))
        ),
    }
    from livery.workshop._scaffolding import create_package, derived

    create_package(root, destination, template, data, answers)
    from livery.workshop._shipped_files import deliver

    deliver(root)
    effective_name = str((answers or {}).get("dist_name") or package_name)
    effective_module = str((answers or {}).get("module") or "")
    return derived(
        {**data, "package_name": effective_name, "module": effective_module}
    )["import_path"]
