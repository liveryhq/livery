"""Nobody imports an extension but the extensions that require or cooperate with it.

The workshop mounts an extension through its entry point, which no
import names, and a package talks to an extension through data: the
contracts, and the files the extension reads. An extension imports
another only when its extension.toml requires it or declares a
``[for.<target>]`` cooperation table for it. A member's source is
held to that, the workshop's base among them; tests are exempt, as the
reach test exempts them.

An extension is the module a member's ``workshop.extensions`` entry
point names; its own modules are the ones under that module's
directory, and its name is the entry point's.
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _extensions(root: Path) -> dict[str, tuple[str, Path, frozenset[str]]]:
    """Each extension's module, to its name, its directory and what it requires."""
    found: dict[str, tuple[str, Path, frozenset[str]]] = {}
    manifests = [*root.glob("packages/*/pyproject.toml")]
    manifests += root.glob("packages/*/*/pyproject.toml")
    for manifest in sorted(manifests):
        project = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]
        points = project.get("entry-points", {}).get("workshop.extensions", {})
        for name, module in points.items():
            directory = manifest.parent / "src" / Path(*str(module).split("."))
            declaration = directory / "extension.toml"
            requires: frozenset[str] = frozenset()
            if declaration.is_file():
                data = tomllib.loads(declaration.read_text(encoding="utf-8"))
                identity = data.get("extension", {})
                for_tables = data.get("for", {})
                targets = for_tables.keys() if isinstance(for_tables, dict) else ()
                requires = frozenset(
                    str(other) for other in (*identity.get("requires", ()), *targets)
                )
            found[str(module)] = (str(name), directory, requires)
    return found


def _statements(tree: ast.Module) -> Iterator[ast.AST]:
    """Every statement of *tree* at any depth, and no expression: where imports are."""
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        yield node
        for block in ("body", "orelse", "finalbody", "handlers", "cases"):
            pending += getattr(node, block, ())


def _imported(tree: ast.Module) -> list[tuple[str, int]]:
    """Every module path *tree* imports with its line: a module, each name from it."""
    found: list[tuple[str, int]] = []
    for node in _statements(tree):
        if isinstance(node, ast.Import):
            found += [(alias.name, node.lineno) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.module, node.lineno))
            found += [
                (f"{node.module}.{alias.name}", node.lineno) for alias in node.names
            ]
    return found


def _and_above(name: str) -> Iterator[str]:
    """The dotted *name*, then each package above it."""
    while name:
        yield name
        name = name.rpartition(".")[0]


def scan(root: Path) -> list[str]:
    """Each import of an extension from outside it that the rule refuses, by place."""
    extensions = _extensions(root)
    # An import of an extension spells its module, or takes its last name
    # from the package that holds it.
    modules = "|".join(map(re.escape, extensions))
    holders = "|".join({re.escape(module.rpartition(".")[0]) for module in extensions})
    spelled = re.compile(rf"{modules}|from[\s\\]+(?:{holders})[\s\\]+import")
    owners = {directory: module for module, (_, directory, _) in extensions.items()}
    sources = [*root.glob("packages/*/src"), *root.glob("packages/*/*/src")]
    problems: dict[tuple[str, int, str], str] = {}
    for src in sorted(sources):
        for path in sorted(src.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            importer = next(
                (owners[parent] for parent in path.parents if parent in owners), None
            )
            # An extension may name itself. Only a file naming another is parsed.
            others = (
                re.sub(rf"\b{re.escape(importer)}\b", "", text) if importer else text
            )
            if not spelled.search(others):
                continue
            try:
                tree = ast.parse(text, filename=str(path))
            except SyntaxError:
                continue  # the syntax gate names it; the scan reads what parses
            place = path.relative_to(root).as_posix()
            for name, line in _imported(tree):
                target = next(
                    (above for above in _and_above(name) if above in extensions), None
                )
                if target is None or target == importer:
                    continue
                wanted = extensions[target][0]
                if importer is not None and wanted in extensions[importer][2]:
                    continue
                problems[place, line, target] = (
                    f"{place}:{line}: imports the extension {wanted} ({target});"
                    " only the workshop mounts an extension, through its entry"
                    " point, and an extension imports another only when its"
                    " extension.toml requires it"
                )
    return [problems[key] for key in sorted(problems)]


def _member(
    root: Path,
    name: str,
    *,
    extension: str = "",
    requires: tuple[str, ...] = (),
    cooperates: tuple[str, ...] = (),
    files: dict[str, str],
) -> None:
    directory = root / "packages" / name
    directory.mkdir(parents=True)
    points = ""
    if extension:
        points = (
            f'\n[project.entry-points."workshop.extensions"]\n{name} = "{extension}"\n'
        )
        declaration = directory / "src" / Path(*extension.split(".")) / "extension.toml"
        declaration.parent.mkdir(parents=True)
        listed = ", ".join(f'"{other}"' for other in requires)
        for_lines = "".join(f"\n[for.{target}]\n" for target in cooperates)
        declaration.write_text(
            f"[extension]\napi-version = 1\nrequires = [{listed}]\n{for_lines}",
            encoding="utf-8",
        )
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "acme-{name}"\n{points}', encoding="utf-8"
    )
    for relative, text in files.items():
        path = directory / "src" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _workspace(root: Path) -> Path:
    _member(
        root,
        "site",
        extension="acme.extensions.site",
        files={
            "acme/extensions/site/_pages.py": "from acme.extensions.site import _x\n"
        },
    )
    _member(
        root,
        "theme",
        extension="acme.extensions.theme",
        requires=("site",),
        files={
            "acme/extensions/theme/_tasks.py": (
                "from acme.extensions.site._pages import pages\n"
            )
        },
    )
    _member(
        root,
        "lint",
        extension="acme.extensions.lint",
        files={
            "acme/extensions/lint/_steps.py": "import acme.extensions.site._pages\n"
        },
    )
    _member(
        root,
        "coop",
        extension="acme.extensions.coop",
        cooperates=("site",),
        files={"acme/extensions/coop/_hooks.py": "from acme.extensions import site\n"},
    )
    _member(
        root,
        "bench",
        files={
            "acme/bench/__init__.py": (
                "from acme.extensions import site\n"
                "from acme.extensions.site._pages import pages\n"
            )
        },
    )
    return root


# The refusals first: a package's import of an extension, and an
# extension's import of one it does not require.


def test_an_import_of_an_extension_from_outside_it_refuses_naming_its_place(
    tmp_path: Path,
) -> None:
    assert scan(_workspace(tmp_path)) == [
        "packages/bench/src/acme/bench/__init__.py:1: imports the extension site"
        " (acme.extensions.site); only the workshop mounts an extension, through"
        " its entry point, and an extension imports another only when its"
        " extension.toml requires it",
        "packages/bench/src/acme/bench/__init__.py:2: imports the extension site"
        " (acme.extensions.site); only the workshop mounts an extension, through"
        " its entry point, and an extension imports another only when its"
        " extension.toml requires it",
        "packages/lint/src/acme/extensions/lint/_steps.py:1: imports the extension"
        " site (acme.extensions.site); only the workshop mounts an extension,"
        " through its entry point, and an extension imports another only when its"
        " extension.toml requires it",
    ]


def test_an_extension_imports_its_own_modules_and_one_it_requires(
    tmp_path: Path,
) -> None:
    # site reads its own modules, theme requires site, coop declares [for.site].
    problems = scan(_workspace(tmp_path))
    assert not [
        line
        for line in problems
        if "/site/" in line or "/theme/" in line or "/coop/" in line
    ]


def test_no_member_imports_an_extension_it_may_not() -> None:
    assert scan(ROOT) == []


CONFIG_ONLY_EXTENSIONS: tuple[str, ...] = (
    "basedpyright",
    "clang-format",
    "clang-tidy",
    "clippy",
    "launchers",
    "mypy",
    "pages",
    "pyrefly",
    "ruff",
    "rumdl",
    "rustfmt",
    "ty",
    "typos",
)

SDK_EXTENSIONS: tuple[str, ...] = (
    "agents",
    "astro",
    "benchmarks",
    "changelog",
    "cloudflare",
    "cmake",
    "conan",
    "coverage",
    "cpp",
    "criterion",
    "docs",
    "kani",
    "lfs",
    "maturin",
    "mkdocstrings",
    "nanobind",
    "nextest",
    "observatory",
    "pytest",
    "python",
    "rust",
    "scikit-build-core",
    "ssh",
)

#: The extensions that change a repository and its forge, which is the
#: workshop's own work, so they import it.
WORKSHOP_EXTENSIONS: tuple[str, ...] = ("issues", "queue", "workflow")

DECOUPLED_EXTENSIONS: tuple[str, ...] = (
    *CONFIG_ONLY_EXTENSIONS,
    *SDK_EXTENSIONS,
)


#: The one module that parses TOML itself: a plugin pytest loads in every
#: session, among them those where the SDK is hidden from the import path.
#: It emits the audit events the SDK's reader would.
RAW_TOML_MODULE = "packages/extensions/pytest/src/livery/extensions/pytest/_layout.py"


def _req_dist_name(requirement: str) -> str:
    head = requirement.strip()
    for sep in (">=", "<=", "==", "!=", "~=", ">", "<", ";", "[", " ", "@"):
        if sep in head:
            head = head.split(sep, 1)[0].strip()
    return head.lower().replace("_", "-")


def test_every_extension_but_three_has_no_workshop_dependency_or_import() -> None:
    """36 of the 39 extensions neither depend on livery-workshop nor import it."""
    assert len(CONFIG_ONLY_EXTENSIONS) == 13
    assert len(SDK_EXTENSIONS) == 23
    assert len(set(DECOUPLED_EXTENSIONS)) == 36
    assert {
        manifest.parent.name
        for manifest in ROOT.glob("packages/extensions/*/pyproject.toml")
    } == {*DECOUPLED_EXTENSIONS, *WORKSHOP_EXTENSIONS}

    problems: list[str] = []
    for ext in DECOUPLED_EXTENSIONS:
        pkg_dir = ROOT / "packages" / "extensions" / ext
        pyproject = tomllib.loads(
            (pkg_dir / "pyproject.toml").read_text(encoding="utf-8")
        )
        runtime_deps = pyproject.get("project", {}).get("dependencies", [])
        for req in runtime_deps:
            dist_name = _req_dist_name(str(req))
            if dist_name == "livery-workshop":
                problems.append(
                    f"packages/extensions/{ext}/pyproject.toml: runtime dependency"
                    f" on livery-workshop ({req!r})"
                )
            if ext in CONFIG_ONLY_EXTENSIONS and dist_name == "livery-workshop-sdk":
                problems.append(
                    f"packages/extensions/{ext}/pyproject.toml: config-only"
                    f" extension must not depend on livery-workshop-sdk ({req!r})"
                )

        ws_toml = pkg_dir / "workshop.toml"
        if ws_toml.is_file():
            ws_data = tomllib.loads(ws_toml.read_text(encoding="utf-8"))
            for edge in ws_data.get("depends", ()):
                if (
                    isinstance(edge, dict)
                    and edge.get("path") == "packages/workshop"
                    and edge.get("kind", "runtime") == "runtime"
                ):
                    problems.append(
                        f"packages/extensions/{ext}/workshop.toml: runtime"
                        " [[depends]] edge to packages/workshop"
                    )

        src_dir = pkg_dir / "src"
        if src_dir.is_dir():
            for py_file in sorted(src_dir.rglob("*.py")):
                rel = py_file.relative_to(ROOT).as_posix()
                tree = ast.parse(
                    py_file.read_text(encoding="utf-8"), filename=str(py_file)
                )
                for imported_mod, lineno in _imported(tree):
                    if imported_mod == "livery.workshop" or imported_mod.startswith(
                        "livery.workshop."
                    ):
                        problems.append(
                            f"{rel}:{lineno}: imports {imported_mod!r} under src/"
                        )
                    if rel != RAW_TOML_MODULE and (
                        imported_mod == "tomllib" or imported_mod.startswith("tomllib.")
                    ):
                        problems.append(
                            f"{rel}:{lineno}: imports stdlib tomllib under src/"
                        )

    assert problems == []


#: What ``livery.workshop`` exports, each name read by a source outside
#: ``packages/workshop``. A name an extension needs that is not here belongs
#: in the SDK, unless the extension changes the repository or its forge.
WORKSHOP_EXPORTS: tuple[str, ...] = (
    "CONTRACT",
    "CONVENTIONAL_TITLE_RE",
    "CONVENTIONAL_TYPES",
    "CURRENT_VERSION",
    "DIAGNOSTICS_SERIES",
    "DRIVER_DIST",
    "EXIT_BEHIND",
    "EXIT_CI_FAILED",
    "EXIT_CLOSED",
    "EXIT_CONFLICTS",
    "EXIT_DISARMED",
    "EXIT_STALLED",
    "EXIT_TIMEOUT",
    "EXIT_UNREACHABLE",
    "GOVERNED_PATHS",
    "JOB_BUILT_MEMBERS",
    "MANIFESTS_DIR",
    "METRICS_SERIES",
    "NO_RELEASE_NOTES_PROVIDER",
    "ONE",
    "PROVED_FAMILY",
    "QUEUE_BRANCH_PREFIX",
    "RECENT_RUNS",
    "RENDERED_MANIFEST",
    "SCHEDULE_PREFIX",
    "SECURITY_SENSITIVE_LABEL",
    "SECURITY_WARNING_MARKER",
    "SKIP_RUNNERS_VAR",
    "START_PATH_VARIABLE",
    "STATUS_VERDICT",
    "SUBMIT_ARM",
    "TRIGGER_VARIABLE",
    "WORKSPACE_LOCKS",
    "AboutRun",
    "ArmHandler",
    "BatchProvenance",
    "ChangeRequest",
    "ChangeResult",
    "ChangeSender",
    "FollowTimedOut",
    "ForgeUnreachable",
    "JobWatch",
    "Package",
    "Pending",
    "PhaseContext",
    "ProvedTree",
    "SyncBranchHook",
    "TOMLDecodeError",
    "Transient",
    "Verdict",
    "VerdictContributor",
    "__version__",
    "admin_repository",
    "answer",
    "apply_project",
    "apply_security_warning_banner",
    "assert_configuration",
    "base_proved",
    "build_release",
    "build_release_dists",
    "cancel_superseded_runs",
    "changelog_at",
    "check_workspace",
    "ci_run",
    "coding_agent",
    "collected",
    "configure_ci_git_push_token",
    "connect_role_github_app",
    "continue_on_moved_code",
    "contract_changed",
    "contract_config",
    "current_version",
    "derive_version",
    "discover_packages",
    "discover_release",
    "distributions",
    "drop_chain",
    "drop_run",
    "effective_package_contract",
    "ensure_fresh_desk_mirror",
    "event_payload",
    "explain_privileged_diff",
    "flaky_failing_units",
    "follow",
    "follow_run",
    "forge_kind",
    "forge_token",
    "fork_context",
    "format_duration",
    "format_manifest_trailer",
    "gate_pythons_unjudged",
    "governance_entries",
    "governance_paths",
    "has_isolated_test",
    "index_target",
    "installed_declaration",
    "is_tree_proved",
    "isolated_test",
    "latest_released",
    "launch_shell",
    "listing",
    "load_contract",
    "load_contract_unjudged",
    "main_check_policy",
    "manifest_at",
    "manifest_from_message",
    "manifest_paths_in_commit",
    "merge_branch",
    "merge_in_progress",
    "mirrored_prefixes",
    "mirrored_series",
    "optional_runners",
    "order_topologically",
    "package_registry",
    "package_roots",
    "parse_degraded_runners",
    "parse_toml_text",
    "place_secret",
    "platform_leg",
    "prepare_merge_commit",
    "probe_upgrade_exclude_newer_args",
    "promote_proved_tree_to_main",
    "proved_decision",
    "publish_package",
    "publish_release",
    "pull_request_for",
    "read_batch_provenance",
    "read_contract",
    "read_manifest",
    "read_package_contract",
    "read_proved_tree",
    "read_rendered",
    "read_toml_file",
    "receipt_member",
    "receipts_from",
    "reconcile_schedules",
    "record_about",
    "record_about_runs",
    "record_diagnostic",
    "record_stack",
    "release_manifest_path",
    "release_notes",
    "release_pathspecs",
    "release_tag",
    "remove_secret",
    "required_context_string",
    "resolve_registries",
    "resolve_registry",
    "restack",
    "resync_after_move",
    "root_runners",
    "run_phase_over",
    "run_uv",
    "runs_about",
    "say_skipped",
    "stack",
    "stale_locks",
    "stamp_package",
    "state_store",
    "store_lines",
    "testing",
    "this_forge",
    "this_repository",
    "unjudged",
    "validate_workshop_version",
    "verified_branch",
    "verify_package",
    "verify_release",
    "version_files",
    "workspace_root",
    "workspace_suite",
    "workspace_variables",
    "write_batch_provenance",
)

#: The exports no source in this repository reads, and who reads them.
EXPORTS_READ_ELSEWHERE: dict[str, str] = {
    "PhaseContext": "an extension outside this repository whose step takes it",
    "__version__": "anyone who asks which workshop is installed",
    "apply_project": "the program the update driver starts, as text",
    "run_phase_over": "a script outside this repository that runs one package",
    "testing": "the tests of an extension outside this repository",
}


def _workshop_exports(source: str) -> tuple[list[str], list[str], list[str]]:
    """What the package's root lists, declares to a checker, and serves, sorted."""
    listed: list[str] = []
    declared: list[str] = []
    served: list[str] = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id == "__all__":
                listed = list(ast.literal_eval(node.value))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == "_EXPORTS" and node.value is not None:
                served = list(ast.literal_eval(node.value))
        elif isinstance(node, ast.If):
            declared = [
                alias.asname or alias.name
                for inner in node.body
                if isinstance(inner, ast.ImportFrom)
                for alias in inner.names
            ]
    return sorted(listed), sorted(declared), sorted(served)


def _names_read(root: Path, *, outside: str, module: str) -> set[str]:
    """Every name of *module* that a source outside the package *outside* reads."""
    found: set[str] = set()
    parent, _, leaf = module.rpartition(".")
    sources = [*root.glob("packages/*/src"), *root.glob("packages/*/*/src")]
    for src in sources:
        if src.is_relative_to(root / outside):
            continue
        for path in src.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            aliases: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    aliases |= {
                        str(alias.asname)
                        for alias in node.names
                        if alias.name == module and alias.asname
                    }
                elif isinstance(node, ast.ImportFrom) and node.module == module:
                    found |= {alias.name for alias in node.names}
                elif isinstance(node, ast.ImportFrom) and node.module == parent:
                    aliases |= {
                        alias.asname or alias.name
                        for alias in node.names
                        if alias.name == leaf
                    }
            found |= {
                node.attr
                for node in ast.walk(tree)
                if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in aliases
            }
    return found


def test_the_workshop_exports_what_sources_outside_it_read_and_no_more() -> None:
    """The list is pinned, and each name on it has a reader."""
    source = (ROOT / "packages/workshop/src/livery/workshop/__init__.py").read_text(
        encoding="utf-8"
    )
    listed, declared, served = _workshop_exports(source)
    assert listed == sorted(WORKSHOP_EXPORTS)
    assert sorted([*declared, "__version__"]) == listed
    assert sorted([*served, "__version__", "testing"]) == listed
    read = _names_read(ROOT, outside="packages/workshop", module="livery.workshop")
    assert set(listed) - read == set(EXPORTS_READ_ELSEWHERE)
