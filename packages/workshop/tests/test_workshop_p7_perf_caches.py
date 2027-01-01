"""Phase P7 hot-path caching, invalidation, and regression tests."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any

import pytest

from livery.footman import Failed, _entries
from livery.workshop import (
    _ci_generate,
    _contract,
    _declaration,
    _extensions,
    _fragment_engine,
    _graph,
    _influence,
    _lifecycle,
    _packages,
    _phases,
    _proved,
    _roots,
    _runners,
    _shipped_files,
    _steps,
    _templates,
)
from livery.workshop._packages import Package, discover_packages
from livery.workshop._phases import PhaseContext
from workshop_installed import skip_unless_installed


def _bump_mtime(path: Path, delta_ns: int = 2_000_000_000) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + delta_ns))


def _init_git(root: Path) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@acme.invalid",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@acme.invalid",
    }
    for args in (
        ("init", "-q", "-b", "main"),
        ("add", "-A"),
        ("commit", "-q", "-m", "seed"),
    ):
        subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )


def test_filter_packages_for_leg_caches_and_invalidates_on_contract_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`filter_packages_for_leg` loads root contract once, caches, and invalidates."""
    _contract.forget_contracts()
    root = tmp_path / "ws"
    root.mkdir()
    root_toml = root / "workshop.toml"
    root_toml.write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n"
        'package-roots = ["packages", "domains"]\n\n'
        "[ci]\n"
        'runners = ["linux", "macos"]\n'
        'optional-runners = ["linux-gpu"]\n\n'
        '[subtrees."domains/gpu".ci]\n'
        'runners = ["linux-gpu"]\n',
        encoding="utf-8",
    )
    for rel, body in (
        ("packages/a", 'name = "demo-a"\n'),
        (
            "packages/mac",
            'name = "demo-mac"\n[ci]\nrunners = ["macos"]\n',
        ),
        ("domains/gpu/trainer", 'name = "demo-trainer"\n'),
        ("domains/gpu/eval", 'name = "demo-eval"\n'),
    ):
        pkg_dir = root / rel
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "workshop.toml").write_text(body, encoding="utf-8")

    pkgs = discover_packages(root)
    assert len(pkgs) == 4

    contract_calls = 0
    subtree_calls = 0
    real_load_contract = _contract.load_contract
    real_load_subtrees = _packages.load_subtrees

    def counting_load_contract(path: Path, **kwargs: Any) -> dict[str, Any]:
        nonlocal contract_calls
        contract_calls += 1
        return real_load_contract(path, **kwargs)

    def counting_load_subtrees(
        ws_root: Path, **kwargs: Any
    ) -> dict[str, _packages.SubtreeConfig]:
        nonlocal subtree_calls
        subtree_calls += 1
        return real_load_subtrees(ws_root, **kwargs)

    monkeypatch.setattr(_runners, "load_contract", counting_load_contract)
    monkeypatch.setattr(_packages, "load_subtrees", counting_load_subtrees)

    # First call loads root contract and subtrees once (never 2N+1 times).
    kept_linux = _runners.filter_packages_for_leg(root, pkgs, leg="check-linux-3.14")
    assert [p.path for p in kept_linux] == ["packages/a"]
    assert contract_calls == 1
    assert subtree_calls == 1

    # Second call with identical inputs hits cache with zero contract/subtree loads.
    kept_linux_again = _runners.filter_packages_for_leg(
        root, pkgs, leg="check-linux-3.14"
    )
    assert kept_linux_again == kept_linux
    assert contract_calls == 1
    assert subtree_calls == 1

    # Local OS filtering with announce=True prints skip notices on both miss and hit.
    kept_local = _runners.filter_packages_for_leg(
        root, pkgs, local_os="linux", announce=True
    )
    out1 = capsys.readouterr().out
    assert "skip: packages/mac" in out1
    assert [p.path for p in kept_local] == [
        "domains/gpu/eval",
        "domains/gpu/trainer",
        "packages/a",
    ]
    calls_after_local = contract_calls
    kept_local_again = _runners.filter_packages_for_leg(
        root, pkgs, local_os="linux", announce=True
    )
    out2 = capsys.readouterr().out
    assert kept_local_again == kept_local
    assert out2 == out1
    assert contract_calls == calls_after_local

    # Editing root workshop.toml invalidates cache immediately.
    root_toml.write_text(
        "[workspace]\n"
        'name = "demo"\n'
        "extensions = []\n"
        'package-roots = ["packages", "domains"]\n\n'
        "[ci]\n"
        'runners = ["linux", "macos"]\n'
        'optional-runners = ["linux-gpu"]\n\n'
        '[subtrees."domains/gpu".ci]\n'
        'runners = ["linux"]\n',
        encoding="utf-8",
    )
    _bump_mtime(root_toml)
    kept_after_edit = _runners.filter_packages_for_leg(
        root, pkgs, leg="check-linux-3.14"
    )
    assert [p.path for p in kept_after_edit] == [
        "domains/gpu/eval",
        "domains/gpu/trainer",
        "packages/a",
    ]
    assert contract_calls == calls_after_local + 1

    # Changing a package's runners invalidates cache without touching root contract.
    updated_pkgs = tuple(
        Package(
            directory=p.directory,
            path=p.path,
            name=p.name,
            depends=p.depends,
            runners=("linux",) if p.path == "packages/mac" else p.runners,
            test_routes=p.test_routes,
        )
        for p in pkgs
    )
    kept_pkg_change = _runners.filter_packages_for_leg(
        root, updated_pkgs, leg="check-linux-3.14"
    )
    assert "packages/mac" in [p.path for p in kept_pkg_change]

    # Changing a package's platform_neutral flag invalidates cache without
    # touching root, and suite-* vs check-* never conflate cache entries.
    neutral_pkgs = tuple(
        Package(
            directory=p.directory,
            path=p.path,
            name=p.name,
            depends=p.depends,
            runners=p.runners,
            test_routes=p.test_routes,
            platform_neutral=True if p.path == "packages/a" else p.platform_neutral,
        )
        for p in pkgs
    )
    assert "packages/a" in [
        p.path
        for p in _runners.filter_packages_for_leg(root, pkgs, leg="check-macos-3.14")
    ]
    assert "packages/a" not in [
        p.path
        for p in _runners.filter_packages_for_leg(
            root, neutral_pkgs, leg="check-macos-3.14"
        )
    ]
    assert "packages/a" in [
        p.path
        for p in _runners.filter_packages_for_leg(
            root, neutral_pkgs, leg="suite-macos-3.14"
        )
    ]


def test_contract_eval_cache_reuses_root_key_inside_scope_and_invalidates_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`contract_eval_cache` computes root `_contract_key` once per walk."""
    _contract.forget_contracts()
    root = tmp_path / "ws"
    (root / "packages" / "a").mkdir(parents=True)
    root_toml = root / "workshop.toml"
    pkg_toml = root / "packages" / "a" / "workshop.toml"
    root_toml.write_text('[workspace]\nname = "demo"\nextensions = []\n')
    pkg_toml.write_text('name = "demo-a"\n')

    listing_calls = 0
    real_listing = _contract._contract_path_strings  # pyright: ignore[reportPrivateUsage]

    def counting_listing(
        root_str: str, *, sparse_stamp: tuple[object, ...] | None = None
    ) -> tuple[str, ...]:
        nonlocal listing_calls
        listing_calls += 1
        return real_listing(root_str, sparse_stamp=sparse_stamp)

    monkeypatch.setattr(_contract, "_contract_path_strings", counting_listing)

    with _contract.contract_eval_cache():
        first = _contract.load_contract(root_toml)
        second = _contract.load_contract(root_toml)
        third = _contract.load_contract(root_toml)
    assert first == second == third
    assert listing_calls == 1

    # Outside the scope, editing a member contract invalidates immediately.
    pkg_toml.write_text('name = "demo-a"\n# edited\n')
    _bump_mtime(pkg_toml)
    _contract.load_contract(root_toml)
    assert listing_calls == 2


def test_a_requires_lookup_finds_each_declaration_file_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replaced `ships_declaration` is obeyed; otherwise one search answers."""
    skip_unless_installed("python")
    with monkeypatch.context() as patch:
        patch.setattr(_extensions, "ships_declaration", lambda _name: False)
        assert _extensions._installed_requires("python") is None

    searched: list[str] = []
    find = _declaration.declaration_file

    def counted(package: str) -> Path | None:
        searched.append(package)
        return find(package)

    monkeypatch.setattr(_declaration, "declaration_file", counted)
    monkeypatch.setattr(_extensions, "declaration_file", counted)
    assert _extensions._installed_requires("python") is not None
    assert len(searched) == 1


def test_a_declaration_s_text_is_read_again_only_after_the_file_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file written within the clock's tick is never kept; an older one is."""
    monkeypatch.setattr(_declaration, "_TEXTS", {})
    path = tmp_path / "extension.toml"
    path.write_text("one = 1\n", encoding="utf-8")
    written = path.stat().st_mtime_ns
    clock = [written]
    monkeypatch.setattr(time, "time_ns", lambda: clock[0])

    # Within the tick a second write may keep the modification time.
    assert _declaration._text(path) == "one = 1\n"
    path.write_text("two = 2\n", encoding="utf-8")
    os.utime(path, ns=(written, written))
    assert _declaration._text(path) == "two = 2\n"

    clock[0] = written + _declaration._RACY_MTIME_WINDOW_NS
    assert _declaration._text(path) == "two = 2\n"
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", _refused)
        assert _declaration._text(path) == "two = 2\n"
    path.write_text("six = 6\n", encoding="utf-8")
    _bump_mtime(path)
    assert _declaration._text(path) == "six = 6\n"


def test_held_declarations_ask_the_disk_once_and_drop_what_they_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open block keeps each file and each absence; the next one asks again."""
    path = tmp_path / _declaration.FILE
    path.write_text("one = 1\n", encoding="utf-8")
    located: list[str] = []
    read: list[Path] = []
    checked = _declaration._checked_text

    def locate(package: str) -> Path | None:
        located.append(package)
        return tmp_path if package == "present" else None

    def counted(file: Path) -> str:
        read.append(file)
        return checked(file)

    monkeypatch.setattr(_declaration, "directory", locate)
    monkeypatch.setattr(_declaration, "_checked_text", counted)

    with _declaration.held_declarations():
        # A block inside another shares its answers and leaves it open.
        with _declaration.held_declarations():
            assert _declaration.declaration_file("present") == path
            assert _declaration.declaration_file("absent") is None
            assert _declaration._text(path) == "one = 1\n"
        path.write_text("three = 3\n", encoding="utf-8")
        assert _declaration.declaration_file("present") == path
        assert _declaration.declaration_file("absent") is None
        assert _declaration._text(path) == "one = 1\n"
    assert located == ["present", "absent"]
    assert read == [path]

    assert _declaration._text(path) == "three = 3\n"
    path.unlink()
    assert _declaration.declaration_file("present") is None
    assert located == ["present", "absent", "present"]


def test_a_contract_evaluation_holds_the_declarations_until_it_ends() -> None:
    """A walk that raises still drops what it read."""
    assert _declaration._HELD is None
    with pytest.raises(KeyError), _contract.contract_eval_cache():
        assert _declaration._HELD is not None
        raise KeyError("the walk failed")
    assert _declaration._HELD is None


def test_a_walk_searches_once_for_the_workspace_a_path_belongs_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An absence and a relative path are searched each time, a found root once."""
    inside = tmp_path / "ws" / "src"
    inside.mkdir(parents=True)
    searched: list[Path] = []
    search = _extensions._search_root

    def counted(start: Path) -> Path | None:
        searched.append(start)
        return search(start)

    monkeypatch.setattr(_extensions, "_search_root", counted)
    root = tmp_path.resolve() / "ws"
    contract = root / "workshop.toml"
    with _declaration.held_declarations():
        assert _extensions.workspace_root(inside) is None
        contract.write_text("[workspace]\nextensions = []\n", encoding="utf-8")
        # Written inside the block: the absence was not kept.
        assert _extensions.workspace_root(inside) == root
        assert _extensions.workspace_root(inside) == root
        assert searched == [inside, inside]

        monkeypatch.chdir(inside)
        assert _extensions.workspace_root(Path()) == root
        monkeypatch.chdir(tmp_path)
        assert _extensions.workspace_root(Path()) is None
        assert searched == [inside, inside, Path(), Path()]

    contract.unlink()
    assert _extensions.workspace_root(inside) is None
    assert searched[-1] == inside and len(searched) == 5


def _refused(path: Path, *_args: Any, **_kwargs: Any) -> str:
    raise AssertionError(f"{path} was read again")


def test_the_affected_packages_and_the_neighbours_come_from_one_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each consumer's references need every member's roots, asked once for all."""
    skip_unless_installed("python")
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n', encoding="utf-8"
    )
    names = ("base", "one", "two", "three")
    for name in names:
        package = root / "packages" / name
        (package / "src" / name).mkdir(parents=True)
        (package / "src" / name / "__init__.py").write_text("", encoding="utf-8")
        (package / "tests").mkdir()
        (package / "tests" / f"test_{name}.py").write_text(
            "import base\n", encoding="utf-8"
        )
        extra = (
            ""
            if name == "base"
            else '[project.optional-dependencies]\ntest = ["base"]\n'
        )
        (package / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.1.0"\n{extra}',
            encoding="utf-8",
        )
    packages = discover_packages(root)
    assert {pkg.name for pkg in packages} == set(names)

    scans: list[Path] = []
    walk = _roots.package_directories

    def counted(where: Path, *args: Any, **kwargs: Any) -> Any:
        scans.append(where)
        return walk(where, *args, **kwargs)

    asked: list[str] = []
    roots = _lifecycle.module_roots

    def asking(package: Package) -> tuple[str, ...]:
        asked.append(package.path)
        return roots(package)

    monkeypatch.setattr(_roots, "package_directories", counted)
    monkeypatch.setattr(_lifecycle, "module_roots", asking)
    scope = _graph.affected_from_paths(
        root, packages, ["packages/base/src/base/__init__.py"]
    )
    assert scope is not None
    assert {pkg.path for pkg in scope.packages} == {f"packages/{n}" for n in names}
    assert len(scans) <= 1
    assert sorted(asked) == sorted(set(asked))

    # Outside a scope nothing is held: each call asks the members again.
    asked.clear()
    assert _packages.neighbours(packages) == _packages.neighbours(packages)
    assert len(asked) == 2 * len(names)

    # Inside one, the same packages in a new tuple are asked once, and a
    # host that keeps its packages asks again in its next scope.
    memo = (_packages.WatchedPackageMemo(), _packages.WatchedPackageMemo())
    for _scope in range(2):
        asked.clear()
        with _packages.hold_package_memo(memo):
            _packages.neighbours(packages)
            _packages.neighbours((*packages,))
        assert len(asked) == len(names)


def test_one_lock_text_is_parsed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every cached job of a workflow asks for the same lock's hash."""
    _graph.uv_external_lock_hash.cache_clear()
    parses: list[str] = []

    from livery.workshop_sdk import _lock_closures

    parse = _lock_closures.parse_lock

    def counted(text: str) -> dict[str, Any] | None:
        parses.append(text)
        return parse(text)

    monkeypatch.setattr(_graph, "parse_lock", counted)
    locks = [
        f'version = 1\n[[package]]\nname = "x"\nversion = "{version}"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        for version in ("1", "2")
    ]
    first = [_graph.uv_external_lock_hash(text) for text in locks]
    assert first[0] != first[1]
    assert [_graph.uv_external_lock_hash(text) for text in locks] == first
    assert parses == locks


def test_fragment_plan_avoids_redundant_template_reads_renders_and_splices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`plan` reads templates once, scopes render vars, and skips unused splices."""
    root = tmp_path / "ws"
    root.mkdir()
    tmpl_dir = tmp_path / "templates"
    tmpl_dir.mkdir()
    shared_tmpl = tmpl_dir / "LICENSE.jinja"
    shared_tmpl.write_text("Copyright {{ copyright_year }} {{ author_name }}\n")
    pkg_tmpl = tmpl_dir / "INFO.txt.jinja"
    pkg_tmpl.write_text("pkg={{ package_name }}\n")
    once_tmpl = tmpl_dir / "README.md.jinja"
    once_tmpl.write_text("# {{ package_name }}\n")
    region_tmpl = tmpl_dir / "CONFIG.toml.jinja"
    region_tmpl.write_text(
        "[section]\n"
        'name = "{{ project_name }}"\n'
        "# -- workshop: region custom, yours to edit; the render keeps it --\n"
        "# -- workshop: end custom --\n"
    )
    (root / "CONFIG.toml").write_text(
        "[section]\n"
        'name = "demo"\n'
        "# -- workshop: region custom, yours to edit; the render keeps it --\n"
        "custom = 42\n"
        "# -- workshop: end custom --\n"
    )

    pkgs = {f"packages/p{i}": ("base",) for i in range(6)}
    pkg_data = {f"packages/p{i}": {"package_name": f"demo-p{i}"} for i in range(6)}
    for rel in pkgs:
        (root / rel).mkdir(parents=True)
        (root / rel / "LICENSE").write_text("Copyright 2026 Acme\n")

    fragments = (
        _fragment_engine.Fragment(
            "base", "license", "package/LICENSE", source=shared_tmpl
        ),
        _fragment_engine.Fragment("base", "info", "package/INFO.txt", source=pkg_tmpl),
        _fragment_engine.Fragment(
            "base", "readme", "package/README.md", source=once_tmpl, once=True
        ),
        _fragment_engine.Fragment("base", "cfg", "CONFIG.toml", source=region_tmpl),
    )
    root_data = {
        "project_name": "demo",
        "copyright_year": "2026",
        "author_name": "Acme",
        "huge_roster": [{"name": f"pkg-{i}"} for i in range(200)],
    }

    read_counts: dict[Path, int] = {}
    real_read_text = Path.read_text

    def counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        read_counts[self] = read_counts.get(self, 0) + 1
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)

    # Full plan: each shipped template file read once across all 6 packages,
    # and region-less committed files (LICENSE) are never opened for _splice.
    full = _fragment_engine.plan(
        root,
        fragments,
        ("base",),
        root_data,
        packages=pkgs,
        package_data=pkg_data,
    )
    by_path = {out.path: out for out in full}
    assert read_counts.get(shared_tmpl, 0) == 1
    assert read_counts.get(pkg_tmpl, 0) == 1
    assert read_counts.get(once_tmpl, 0) == 1
    assert read_counts.get(root / "packages/p0/LICENSE", 0) == 0
    assert read_counts.get(root / "CONFIG.toml", 0) == 1
    assert b"custom = 42\n" in by_path["CONFIG.toml"].body
    assert by_path["packages/p3/INFO.txt"].body == b"pkg=demo-p3\n"
    assert by_path["packages/p3/README.md"].body == b"# demo-p3\n"

    # Self-shadowed `{% set x = x | default(...) %}` still reads caller-provided `x`.
    shadow_tmpl = tmpl_dir / "SHADOW.txt.jinja"
    shadow_tmpl.write_text(
        '{% set package_type = package_type | default("library") -%}'
        "kind={{ package_type }}\n"
    )
    shadow_out = _fragment_engine.plan(
        root,
        (
            _fragment_engine.Fragment(
                "base", "shadow", "package/SHADOW.txt", source=shadow_tmpl
            ),
        ),
        ("base",),
        {},
        packages={
            "packages/p0": ("base",),
            "packages/p1": ("base",),
            "packages/p2": ("base",),
        },
        package_data={
            "packages/p0": {"package_type": "application"},
            "packages/p1": {"package_type": "header-library"},
            "packages/p2": {},
        },
    )
    shadow_by_path = {out.path: out.body for out in shadow_out}
    assert shadow_by_path["packages/p0/SHADOW.txt"] == b"kind=application\n"
    assert shadow_by_path["packages/p1/SHADOW.txt"] == b"kind=header-library\n"
    assert shadow_by_path["packages/p2/SHADOW.txt"] == b"kind=library\n"

    # include_once=False skips reading/rendering once templates while keeping metadata.
    read_counts.clear()
    no_once = _fragment_engine.plan(
        root,
        fragments,
        ("base",),
        root_data,
        packages=pkgs,
        package_data=pkg_data,
        include_once=False,
    )
    no_once_by_path = {out.path: out for out in no_once}
    assert read_counts.get(once_tmpl, 0) == 0
    assert no_once_by_path["packages/p3/README.md"].once is True
    assert no_once_by_path["packages/p3/README.md"].body == b""
    assert no_once_by_path["packages/p3/INFO.txt"].body == b"pkg=demo-p3\n"
    assert no_once_by_path["CONFIG.toml"].body == by_path["CONFIG.toml"].body


def test_project_drift_runs_ci_generate_once_and_preserves_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`project_drift` calls `_ci_generate.generate` once and reports stale/retired."""
    skip_unless_installed("python")
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        'namespace = "demo"\n'
        'authors = [{ name = "Demo", email = "demo@acme.invalid" }]\n'
        'copyright-year = "2026"\n'
        'extensions = ["python"]\n',
        encoding="utf-8",
    )
    _shipped_files.deliver(root)
    _templates.apply_generated(root)
    _init_git(root)

    generate_calls = 0
    real_generate = _ci_generate.generate

    def counting_generate(ws_root: Path) -> dict[str, str]:
        nonlocal generate_calls
        generate_calls += 1
        return real_generate(ws_root)

    monkeypatch.setattr(_ci_generate, "generate", counting_generate)
    monkeypatch.setattr(_templates, "_root", lambda: root)

    # Clean tree: generate called once for project_drift / drift_check.
    assert _templates.project_drift(root) == []
    assert generate_calls == 1

    _templates.drift_check()
    assert generate_calls == 2
    _templates.drift_check(files=frozenset({"setup.sh"}))
    assert generate_calls == 3

    # Retired generated workflow file is still detected with a single generate() call.
    from livery.workshop._provenance import generated_header

    retired = root / ".github" / "workflows" / "obsolete.yml"
    retired.write_text(generated_header("#") + "name: obsolete\n", encoding="utf-8")
    drift_lines = _templates.project_drift(root)
    assert generate_calls == 4
    assert any("obsolete.yml" in line and "retired" in line for line in drift_lines)

    with pytest.raises(Failed, match=r"obsolete\.yml"):
        _templates.drift_check(files=frozenset({"setup.sh"}))


def test_layering_graph_computes_installed_provides_once_and_invalidates_on_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`composition_problems` calls `installed_provides` once and invalidates."""
    skip_unless_installed("python", "astro", "ruff")
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        'namespace = "demo"\n'
        'extensions = ["python", "astro", "ruff"]\n',
        encoding="utf-8",
    )
    for idx in range(6):
        pkg_dir = root / "packages" / f"p{idx}"
        pkg_dir.mkdir(parents=True)
        if idx < 3:
            (pkg_dir / "pyproject.toml").write_text(
                f'[project]\nname = "demo-p{idx}"\nversion = "0.1.0"\n'
                'requires-python = ">=3.11"\n',
                encoding="utf-8",
            )
        else:
            (pkg_dir / "package.json").write_text(
                f'{{"name": "demo-p{idx}", "version": "0.1.0",'
                ' "dependencies": {"astro": "^5.0.0"}}\n',
                encoding="utf-8",
            )

    _declaration.clear_declaration_caches()
    provides_calls = 0
    phase_problem_calls = 0
    real_installed_provides = _declaration.installed_provides
    real_phase_problems = _phases.phase_problems

    def counting_provides(
        *, within: frozenset[str] | None = None
    ) -> dict[str, frozenset[str]]:
        nonlocal provides_calls
        provides_calls += 1
        return real_installed_provides(within=within)

    def counting_phase_problems(*args: Any, **kwargs: Any) -> list[str]:
        nonlocal phase_problem_calls
        phase_problem_calls += 1
        return real_phase_problems(*args, **kwargs)

    monkeypatch.setattr(_declaration, "installed_provides", counting_provides)
    monkeypatch.setattr(_phases, "phase_problems", counting_phase_problems)

    problems = _extensions.composition_problems(root)
    # 6 packages with 2 distinct derived extension sets: installed_provides runs ONCE.
    assert provides_calls == 1
    lifecycle_count = len(
        _phases.lifecycle_phases(within=frozenset(_extensions.installed_set(root)))
    )
    assert phase_problem_calls == 2 * lifecycle_count
    assert problems == []

    # Verify _declaration.installed_provides invalidates when extension.toml edits.
    monkeypatch.setattr(_declaration, "installed_provides", real_installed_provides)
    _declaration.clear_declaration_caches()
    ext_site = tmp_path / "ext-site"
    ext_pkg = ext_site / "acme_p7_ext"
    ext_pkg.mkdir(parents=True)
    (ext_pkg / "__init__.py").write_text("", encoding="utf-8")
    ext_toml = ext_pkg / "extension.toml"
    ext_toml.write_text(
        "[extension]\n"
        "api-version = 1\n"
        'doc = "p7 test ext"\n\n'
        "[phases.build.p7step]\n"
        'main = "echo ok"\n'
        "[phases.build.p7step.provides]\n"
        'alpha-key = "str"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "path", [str(ext_site), *sys.path])
    fake_ep = EntryPoint(name="p7ext", value="acme_p7_ext", group="workshop.extensions")
    monkeypatch.setattr(
        _entries, "_SCAN", (*_entries.installed_entry_points(), fake_ep)
    )

    first_provides = _declaration.installed_provides(within=frozenset({"p7ext"}))
    assert "alpha-key" in first_provides.get("build", frozenset())

    # Second call hits stat cache without re-reading extension.toml.
    ext_reads = 0
    real_read_text = Path.read_text

    def counting_ext_read(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal ext_reads
        if self == ext_toml:
            ext_reads += 1
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_ext_read)
    assert (
        _declaration.installed_provides(within=frozenset({"p7ext"})) == first_provides
    )
    assert ext_reads == 0

    # Editing extension.toml invalidates cache immediately.
    ext_toml.write_text(
        "[extension]\n"
        "api-version = 1\n"
        'doc = "p7 test ext"\n\n'
        "[phases.build.p7step]\n"
        'main = "echo ok"\n'
        "[phases.build.p7step.provides]\n"
        'beta-key = "str"\n',
        encoding="utf-8",
    )
    _bump_mtime(ext_toml)
    updated_provides = _declaration.installed_provides(within=frozenset({"p7ext"}))
    assert ext_reads == 1
    assert "beta-key" in updated_provides.get("build", frozenset())
    assert "alpha-key" not in updated_provides.get("build", frozenset())


def test_step_fingerprint_caches_providers_distributions_and_closure_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`step_fingerprint` reuses provider, distribution, option, and closure caches."""
    skip_unless_installed("python", "ruff", "mypy")
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        'namespace = "demo"\n'
        'extensions = ["python", "ruff", "mypy"]\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
        '[tool.uv.workspace]\nmembers = ["packages/base", "packages/app"]\n'
        '[dependency-groups]\ndev = ["demo-base", "demo-app"]\n',
        encoding="utf-8",
    )
    (root / "toolroom.lock").write_text(
        'schema = 1\nhosts = []\n\n[tools.ruff]\nversion = "0.16.0"\n'
        '\n[tools.mypy]\nversion = "1.15.0"\n',
        encoding="utf-8",
    )
    for name, dep in (("base", ""), ("app", "packages/base")):
        pkg_dir = root / "packages" / name
        (pkg_dir / "src" / name).mkdir(parents=True)
        (pkg_dir / "src" / name / "__init__.py").write_text(
            f'VALUE = "{name}"\n', encoding="utf-8"
        )
        dep_toml = (
            f'\n[[depends]]\npath = "{dep}"\nkind = "runtime"\nfloor = "0.1.0"\n'
            if dep
            else ""
        )
        if dep_toml:
            (pkg_dir / "workshop.toml").write_text(dep_toml.lstrip(), encoding="utf-8")
        (pkg_dir / "pyproject.toml").write_text(
            f'[project]\nname = "demo-{name}"\nversion = "0.1.0"\n'
            'requires-python = ">=3.11"\n',
            encoding="utf-8",
        )
    _init_git(root)

    state = _steps.snapshot()
    try:
        for ext in ("python", "ruff", "mypy"):
            decl = _extensions.declaration(ext)
            assert decl is not None
            _extensions.register_declared(ext, decl.additions)

        pkgs = discover_packages(root)
        ctx = PhaseContext(root=root, packages=pkgs)
        targets = (
            (_steps.step_for("lint.ruff"), "packages/app"),
            (_steps.step_for("typecheck.mypy"), "packages/app"),
            (_steps.step_for("layering.graph"), "."),
        )

        # Reference fingerprints computed with independent fresh contexts.
        expected = {
            (rec.name, target): _proved.step_fingerprint(rec, ctx, target)
            for rec, target in targets
        }

        provider_calls = 0
        dist_calls = 0
        root_opt_calls = 0
        pyproject_calls = 0
        real_provider_of = _influence.provider_of
        real_distribution_of = _extensions.distribution_of
        real_root_step_options = _steps.root_step_options
        real_pyproject_digest = _proved._pyproject_closure_digest  # pyright: ignore[reportPrivateUsage]

        def counting_provider(
            extension: str,
            packages: tuple[Package, ...],
            *,
            resolved_packages: Any = None,
        ) -> str:
            nonlocal provider_calls
            provider_calls += 1
            return real_provider_of(
                extension, packages, resolved_packages=resolved_packages
            )

        def counting_dist(extension: str) -> str:
            nonlocal dist_calls
            dist_calls += 1
            return real_distribution_of(extension)

        def counting_root_opts(ws_root: Path) -> Any:
            nonlocal root_opt_calls
            root_opt_calls += 1
            return real_root_step_options(ws_root)

        def counting_pyproject(*args: Any, **kwargs: Any) -> str:
            nonlocal pyproject_calls
            pyproject_calls += 1
            return real_pyproject_digest(*args, **kwargs)

        monkeypatch.setattr(_influence, "provider_of", counting_provider)
        monkeypatch.setattr(_extensions, "distribution_of", counting_dist)
        monkeypatch.setattr(_steps, "root_step_options", counting_root_opts)
        monkeypatch.setattr(_proved, "_pyproject_closure_digest", counting_pyproject)

        shared = _proved.FingerprintContext.for_root(root, pkgs)
        # First pass populates every per-context cache.
        for rec, target in targets:
            actual = _proved.step_fingerprint(rec, ctx, target, cache=shared)
            assert actual == expected[(rec.name, target)]

        pass1_providers = provider_calls
        pass1_dists = dist_calls
        assert root_opt_calls == 1
        assert pyproject_calls == 2
        assert provider_calls <= len(shared._extension_providers)  # pyright: ignore[reportPrivateUsage]

        # Second pass over all steps makes zero additional cached lookups.
        for rec, target in targets:
            actual = _proved.step_fingerprint(rec, ctx, target, cache=shared)
            assert actual == expected[(rec.name, target)]

        assert root_opt_calls == 1
        assert pyproject_calls == 2
        assert provider_calls == pass1_providers
        assert dist_calls == pass1_dists

        # Editing an upstream dependency moves mypy's fingerprint on a fresh context.
        (root / "packages" / "base" / "src" / "base" / "__init__.py").write_text(
            'VALUE = "changed"\n', encoding="utf-8"
        )
        mypy_rec = _steps.step_for("typecheck.mypy")
        assert (
            _proved.step_fingerprint(mypy_rec, ctx, "packages/app")
            != expected[("typecheck.mypy", "packages/app")]
        )
    finally:
        _steps.restore(state)


def test_the_installed_distributions_are_read_again_only_after_an_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan asks several times, and one answer parses every distribution."""
    import importlib.metadata

    site = tmp_path / "site"

    def install(name: str, version: str) -> None:
        info = site / f"{name}-{version}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")

    install("Acme_Kit", "1.0")
    monkeypatch.setattr(sys, "path", [str(tmp_path / "absent"), str(site)])
    reads: list[int] = []
    listing = importlib.metadata.distributions

    def counted() -> Any:
        reads.append(1)
        return listing()

    monkeypatch.setattr(importlib.metadata, "distributions", counted)
    answer = _proved._installed_distributions()
    assert answer == {"acme-kit": "1.0"}
    answer.clear()
    assert _proved._installed_distributions() == {"acme-kit": "1.0"}
    assert len(reads) == 1

    install("acme_other", "2.0")
    _bump_mtime(site)
    assert _proved._installed_distributions() == {
        "acme-kit": "1.0",
        "acme-other": "2.0",
    }
    assert len(reads) == 2


def test_the_longest_prefix_owns_a_name() -> None:
    """Members share a namespace, and a longer name is no child of a shorter one."""
    around = _packages.Neighbours(
        owners={
            "acme": "packages/base",
            "acme.kit": "packages/kit",
            "acme.kit.extra": "packages/extra",
        },
        by_path={},
    )
    assert around.owner_of("other.kit") == ""
    assert around.owner_of("") == ""
    assert around.owner_of("acme.kitten.Cat") == "packages/base"
    assert around.owner_of("acme.kit") == "packages/kit"
    assert around.owner_of("acme.kit.tool") == "packages/kit"
    assert around.owner_of("acme.kit.extra.deep.Name") == "packages/extra"


def test_a_new_scan_of_the_same_entries_is_compared_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rescan that finds the same extensions takes the held set's place.

    Later calls then know the scan by identity. One that finds another set,
    or a set with a distribution hidden, is a new set with a token of its own.
    """
    one = EntryPoint("one", "acme.one", _extensions.GROUP)
    two = EntryPoint("two", "acme.two", _extensions.GROUP)
    offered = [one]
    scan: list[tuple[EntryPoint, ...]] = [tuple(offered)]
    monkeypatch.setattr(_extensions, "_DECLARED_CACHE", None)
    monkeypatch.setattr("livery.footman.installed_entry_points", lambda _group: scan[0])
    monkeypatch.delenv(_extensions.HIDDEN_DISTS_VARIABLE, raising=False)
    entries = _extensions._ensure_declared()[2]
    token = _extensions._ships_cache_token()

    again = tuple(offered)
    assert again is not scan[0]
    scan[0] = again
    held = _extensions._ensure_declared()
    assert held[0] is again
    assert held[2] is entries
    assert _extensions._ensure_declared() is held
    assert _extensions._ships_cache_token() == token

    scan[0] = (two,)
    assert _extensions._ensure_declared()[2] == {"two": two}
    other = _extensions._ships_cache_token()
    assert other != token

    monkeypatch.setenv(_extensions.HIDDEN_DISTS_VARIABLE, "acme-elsewhere")
    assert _extensions._ensure_declared()[2] == {"two": two}
    assert _extensions._ships_cache_token() not in (token, other)
