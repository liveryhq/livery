"""The extension walk reads the contract and mounts only what it names."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.workshop import extension_names, workspace_root
from livery.workshop._extensions import mount_extensions
from workshop_installed import skip_unless_installed

ROOT = Path(__file__).resolve().parents[3]


# The refusals first.


def test_a_contract_without_extensions_refuses_printing_the_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.footman import _registry as registry
    from livery.workshop._extensions import closure_problems

    (tmp_path / "workshop.toml").write_text('[workspace]\n\n[forge]\nkind = "github"\n')
    # The gate refuses it, printing the line to add.
    (problem,) = closure_problems(tmp_path)
    assert "[workspace] extensions is required" in problem
    assert "\n  extensions = []\n" in problem
    # The mount names it and goes on: every command mounts, the sync
    # that repairs an environment among them.
    assert extension_names(tmp_path) == ()
    with registry.capture():
        assert mount_extensions(tmp_path) == ()
    assert "[workspace] extensions is required" in capsys.readouterr().err


def test_an_uninstalled_extension_is_named_and_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.footman import _registry as registry
    from livery.workshop._extensions import closure_problems

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["acme.missing"]\n'
    )
    with registry.capture():
        assert mount_extensions(tmp_path) == ()
    err = capsys.readouterr().err
    assert "'acme.missing'" in err and "workshop.extensions" in err
    assert "(acme-missing by its name)" in err
    assert closure_problems(tmp_path) == [
        "[workspace] extensions lists acme.missing, which no installed"
        " distribution declares in workshop.extensions"
    ]


def test_a_package_listing_an_uninstalled_extension_brings_its_distribution_into_the_dev_group(  # noqa: E501
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.footman import _registry as registry
    from livery.workshop._extensions import distribution_of, unmounted
    from workshop_composed import IDENTITY, composed_groups
    from workshop_extension_fakes import package_contract, withheld
    from workshop_installed import skip_unless_installed

    skip_unless_installed("cmake")
    install = withheld(monkeypatch, "cmake")
    (tmp_path / "workshop.toml").write_text(
        "[workspace]\n" + IDENTITY + "extensions = []\n"
    )
    package_contract(tmp_path, "geometry", '["cmake"]')
    # Not installed: the mount names it with the package's list, the sync
    # is told to install it, and its distribution, by its name, joins the
    # dev group the lock reads.
    with registry.capture():
        mount_extensions(tmp_path)
    assert (
        "extension 'cmake' is listed in the `extensions` of packages/geometry,"
        " and no installed distribution declares it"
    ) in capsys.readouterr().err
    assert unmounted(tmp_path) == ("cmake",)
    assert "livery-extensions-cmake" in composed_groups(tmp_path)["dev"]
    # Installed, as the sync installs it: the mount finds it, and the dev
    # group names the distribution that declares it.
    install()
    with registry.capture():
        mount_extensions(tmp_path)
    assert unmounted(tmp_path) == ()
    assert distribution_of("cmake") in composed_groups(tmp_path)["dev"]


def test_a_test_needing_an_extension_not_installed_skips_naming_its_distribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.workshop import _extensions
    from workshop_installed import skip_unless_installed

    # One extension stands installed, whatever this environment holds.
    real = _extensions.installed_declaration

    def installed(name: str) -> object:
        return object() if name == "acme.present" else real(name)

    monkeypatch.setattr(_extensions, "installed_declaration", installed)
    # A short name nothing installs is taken at the family's
    # distribution, and an import path at its own.
    with pytest.raises(pytest.skip.Exception) as skipped:
        skip_unless_installed("acme.present", "no-such-extension", "acme.missing")
    assert str(skipped.value) == (
        "not installed here: no-such-extension"
        " (livery-extensions-no-such-extension), acme.missing (acme-missing)"
    )
    # Every extension installed: the test runs on.
    skip_unless_installed("acme.present")


def test_a_branded_builtin_extension_is_the_apps_to_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A brand mounts its builtin set as the cascade's base rung, and
    # mount_extensions runs inside that very mount, so re-mounting a
    # sibling builtin would claim the same tasks twice in one rung.
    # The extension does not even exist here: skipped means never
    # looked up, which is the proof.
    from livery.footman import _paths  # pyright: ignore[reportPrivateUsage]

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["acme.missing"]\n'
    )
    monkeypatch.setattr(_paths, "_builtin", ("livery.workshop", "acme.missing"))
    assert mount_extensions(tmp_path) == ()
    assert capsys.readouterr().err == ""
    # Off the builtin set, the same absent extension is named.
    monkeypatch.setattr(_paths, "_builtin", ())
    assert mount_extensions(tmp_path) == ()
    assert "acme.missing" in capsys.readouterr().err


# Then the walk.


def test_this_workspace_lists_its_extensions_and_never_the_base() -> None:
    from workshop_installed import skip_unless_installed

    assert workspace_root(ROOT / "packages") == ROOT
    # docs is in the set through mkdocstrings' declaration.
    skip_unless_installed("mkdocstrings")
    # The installed set, in composition order: the root's set, docs
    # through mkdocstrings among it, and python, which the packages' sets
    # hold.
    assert extension_names(ROOT) == (
        "agents",
        "astro",
        "basedpyright",
        "changelog",
        "clang-format",
        "clang-tidy",
        "cloudflare",
        "coverage",
        "docs",
        "mkdocstrings",
        "mypy",
        "observatory",
        "pages",
        "pyrefly",
        "pytest",
        "python",
        "queue",
        "ruff",
        "toolroom-registry",
        "ty",
        "workflow",
        "issues",
    )


def test_outside_a_workspace_there_are_no_extensions(tmp_path: Path) -> None:
    assert workspace_root(tmp_path) is None
    assert extension_names(tmp_path) == ()
    assert mount_extensions(tmp_path) == ()


def test_the_git_plugin_mount_tolerates_a_missing_entry_point_and_mounts_otherwise(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import livery.footman as footman
    from livery.footman import _registry as registry
    from livery.workshop._extensions import mount_git_plugin

    # A checkout that just moved past the plugin's arrival has no entry
    # point until it syncs: the mount says so and lets the sync run.
    def refuse(source: str) -> None:
        raise ValueError(f"plugin({source!r}): no 'footman.tasks' entry point matches")

    with monkeypatch.context() as patched:
        patched.setattr(footman, "plugin", refuse)
        why = mount_git_plugin()
    assert "the git plugin is not mounted (plugin('livery.git')" in why
    assert "sync` installs it" in why
    assert "note: the git plugin is not mounted" in capsys.readouterr().err
    # Installed, it mounts into the captured tree with nothing to say.
    with registry.capture():
        assert mount_git_plugin() == ""


def test_the_listed_extensions_mount_and_the_base_never_does(tmp_path: Path) -> None:
    from livery.footman import _registry as registry

    # A scratch contract naming nothing mounts nothing: the base is never
    # listed, and the workshop's wheel ships no extension.
    contract = tmp_path / "workshop.toml"
    contract.write_text("[workspace]\nextensions = []\n")
    with registry.capture():
        assert mount_extensions(tmp_path) == ()
    # The mount lands in a captured tree, never the process global.
    skip_unless_installed("python")
    contract.write_text('[workspace]\nextensions = ["python"]\n')
    with registry.capture():
        assert mount_extensions(tmp_path) == ("python",)
    # With cpp beside it, in composition order, whatever the list's.
    skip_unless_installed("cpp")
    contract.write_text('[workspace]\nextensions = ["python", "cpp"]\n')
    with registry.capture():
        assert mount_extensions(tmp_path) == ("cpp", "python")
    # An extension mounts with every extension it requires.
    skip_unless_installed("conan")
    contract.write_text('[workspace]\nextensions = ["conan"]\n')
    with registry.capture():
        assert mount_extensions(tmp_path) == ("cpp", "conan")


def test_entries_are_names_or_tables_with_their_distribution(tmp_path: Path) -> None:
    from livery.workshop._extensions import extension_entries, stack_entries

    skip_unless_installed("python")
    (tmp_path / "workshop.toml").write_text(
        "[workspace]\n"
        "extensions = [\n"
        '  "livery.forge",\n'
        '  { name = "python", without = [] },\n'
        "]\n"
    )
    # The distribution is the one whose entry point declares the name,
    # in composition order.
    assert extension_entries(tmp_path) == (
        ("livery.forge", "livery-forge"),
        ("python", "livery-extensions-python"),
    )
    # The stack is the base, then the installed set.
    assert stack_entries(tmp_path)[0] == ("livery.workshop", "livery-workshop")
    assert extension_names(tmp_path) == ("livery.forge", "python")


def test_render_injections_deduplicate_member_extensions(tmp_path: Path) -> None:
    from livery.workshop._templates import render_injections

    skip_unless_installed("python")
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["livery.forge", "python"]\n'
    )
    answers = {
        "packages": [
            {"dir": "forge", "name": "livery-forge", "dev": "livery-forge[extra]"}
        ]
    }
    injections = render_injections(tmp_path, answers)
    # A member rides the roster's spelling, and each other extension is
    # the requirement of the distribution that ships it, after the base's.
    assert injections["extension_requirements"] == [
        "livery-workshop",
        "livery-extensions-python",
    ]
    assert injections["extension_imports"] == [
        "livery.workshop",
        "livery.forge",
        "python",
    ]


def test_declared_but_unmounted_extensions_teach_the_rerender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A run that has the base's verbs without the workshop's plugin load
    # mounts no listed extension; the gap teaches instead of silently
    # narrowing the tree.
    from livery.workshop import _extensions
    from livery.workshop._env_tasks import _warn_unmounted_extensions

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["acme.brand"]\n'
    )
    monkeypatch.setattr(_extensions, "MOUNTED", False)
    _warn_unmounted_extensions(tmp_path)
    err = capsys.readouterr().err
    assert "acme.brand" in err
    assert "sync` to compose tasks.py and install the environment again" in err
    # Mounted, or an empty list: silence.
    monkeypatch.setattr(_extensions, "MOUNTED", True)
    _warn_unmounted_extensions(tmp_path)
    (tmp_path / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    monkeypatch.setattr(_extensions, "MOUNTED", False)
    _warn_unmounted_extensions(tmp_path)
    assert capsys.readouterr().err == ""


def test_an_uninstalled_extension_is_taken_at_the_family_s_distribution() -> None:
    from livery.workshop._extensions import distribution_of

    # A short name is one of the base's family, never the index's
    # package of that bare name; an import path folds its dots.
    assert distribution_of("not-installed-anywhere") == (
        "livery-extensions-not-installed-anywhere"
    )
    assert distribution_of("acme.thing") == "acme-thing"
    assert distribution_of("ruff") == "livery-extensions-ruff"


def test_an_entry_point_whose_metadata_moved_is_taken_at_the_convention(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import shutil
    from importlib.metadata import PathDistribution

    from livery.workshop import _extensions
    from livery.workshop._extensions import GROUP, distribution_of

    # The entry points are read from a dist-info directory, then an
    # install moves the distribution to another: the entry point still
    # names a distribution, and that distribution's metadata reads
    # nothing, so its name is None.
    info = tmp_path / "livery_extensions_x-0.0.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: livery-extensions-x\nVersion: 0.0.0\n")
    (info / "entry_points.txt").write_text(
        f"[{GROUP}]\nx = livery.extensions.x:plugin\nacme.x = acme.x:plugin\n"
    )
    entries = {entry.name: entry for entry in PathDistribution(info).entry_points}
    shutil.rmtree(info)
    monkeypatch.setattr(_extensions, "_declared", lambda: entries)
    assert entries["x"].dist is not None and entries["x"].dist.name is None
    assert distribution_of("x") == "livery-extensions-x"
    assert distribution_of("acme.x") == "acme-x"


@pytest.fixture
def registry_state():
    from livery.workshop import _steps

    state = _steps.snapshot()
    yield
    _steps.restore(state)


def test_scoped_metadata_scans_do_not_open_unrelated_extension_declarations(
    tmp_path: Path,
) -> None:
    """Scoped workspace scans never open unrelated extensions' extension.toml files."""
    import os
    import sys

    from livery.footman import _registry as registry
    from livery.workshop import _contract_keys, _declaration, _phases, _queries
    from livery.workshop._contract import read_contract
    from livery.workshop._extensions import (
        _named_by_steps,
        composes_per_package,
        installed_set,
    )
    from livery.workshop._queries import SUBMIT_ARM, answer, workspace_answers
    from livery.workshop._scaffolding import available_templates

    skip_unless_installed("queue", "conan")

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n', encoding="utf-8"
    )

    _phases.declared_phases.cache_clear()
    _queries.declared_queries.cache_clear()
    _contract_keys.declarations.cache_clear()
    _declaration._CACHE.clear()

    opened: set[str] = set()
    active = True

    def hook(event: str, args: tuple[object, ...]) -> None:
        if not active or event != "open" or not args:
            return
        raw = args[0]
        if isinstance(raw, (str, bytes, os.PathLike)):
            text = os.fsdecode(raw).replace("\\", "/")
            if text.endswith("/extension.toml"):
                opened.add(text)

    sys.addaudithook(hook)
    try:
        scope = installed_set(root)
        assert scope == ("queue",)
        read_contract(root)
        scoped_set = frozenset(scope)
        _phases.declared_phases(scoped_set)
        _queries.declared_queries(scoped_set)
        assert composes_per_package("queue", within=scope) is False
        _named_by_steps(within=scope)
        available_templates(within=scope)
        answer(root, SUBMIT_ARM)
        workspace_answers(root)
        with registry.capture():
            mount_extensions(root)
    finally:
        active = False

    unrelated = [path for path in sorted(opened) if "/queue/extension.toml" not in path]
    assert unrelated == [], f"opened unrelated extension.toml files: {unrelated}"
    assert composes_per_package("queue") is False


def test_scoped_schema_templates_registries_and_forge_config_stay_scoped(
    tmp_path: Path,
) -> None:
    """Schema files, templates, registries, forge config, and mount stay scoped."""
    import os
    import sys

    from livery.footman import _registry as registry
    from livery.workshop import (
        _contract_keys,
        _declaration,
        _forge_config,
        _phases,
        _queries,
        _registries,
        _scaffolding,
        _schema,
    )
    from livery.workshop._extensions import contributing, installed_set

    skip_unless_installed("docs", "python", "ssh", "ty")

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["docs", "python", "ssh"]\n', encoding="utf-8"
    )

    _phases.declared_phases.cache_clear()
    _queries.declared_queries.cache_clear()
    _contract_keys.declarations.cache_clear()
    _declaration._CACHE.clear()

    opened: set[str] = set()
    active = True

    def hook(event: str, args: tuple[object, ...]) -> None:
        if not active or event != "open" or not args:
            return
        raw = args[0]
        if isinstance(raw, (str, bytes, os.PathLike)):
            text = os.fsdecode(raw).replace("\\", "/")
            if text.endswith("/extension.toml"):
                opened.add(text)

    sys.addaudithook(hook)
    try:
        scope = installed_set(root)
        allowed = set(scope)
        _schema.schema_files(root)
        contributing(root)
        _scaffolding.installed_templates(root)
        assert [
            t.name for t in _scaffolding.resolved_chain(root, "python-library")
        ] == ["python-library"]
        _registries.resolve_registries(root, "python")
        _registries.trusted_publishing_audiences(root)
        _forge_config.merge_forge_config(
            {"workspace": {"extensions": ["docs", "python", "ssh"]}},
            _forge_config.ActiveForgeConfig(
                forge_url="https://example.invalid",
                qualifier="example.invalid",
                owner="acme",
                repo_url="https://example.invalid/acme/workshop-config",
                sha="a" * 40,
                pinned=True,
                source=root / "workshop-config.toml",
                defaults={"docs": {"title": "Docs"}},
                enforced={},
            ),
            listed=frozenset(scope),
        )
        with registry.capture():
            mount_extensions(root)
    finally:
        active = False

    # Neither unrelated extensions nor unreferenced [for.<target>] targets
    # (like pytest for python's [for.pytest]) should be opened when unlisted.
    allowed = set(scope)
    unrelated = [
        path
        for path in sorted(opened)
        if not any(f"/{name}/extension.toml" in path for name in allowed)
    ]
    assert unrelated == [], f"opened unrelated extension.toml files: {unrelated}"
    # Unknown-key refusal still falls back to identify unlisted extensions.
    refusals = _contract_keys.judge(
        {"ty": {}},
        contract="root",
        where=str(root / "workshop.toml"),
        listed=frozenset({_contract_keys.BASE, *scope}),
    )
    assert any("ty" in line for line in refusals)


def test_requires_and_phase_helpers_skip_extension_source_and_unrelated_declarations(
    tmp_path: Path,
) -> None:
    """Composition skips extension .py files and helpers stay scoped."""
    import os
    import sys

    from livery.footman import Failed
    from livery.workshop import (
        _composition,
        _declaration,
        _phases,
        _queries,
        _steps,
    )
    from livery.workshop._extensions import installed_set, root_set
    from livery.workshop._packages import Package

    skip_unless_installed("docs", "python", "pytest", "ty")

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["docs", "python"]\n', encoding="utf-8"
    )
    pkg = Package(
        directory=root / "packages" / "demo",
        path="packages/demo",
        name="demo",
        depends=(),
        extensions=("python",),
    )

    _declaration._REQUIRES_CACHE.clear()
    _declaration._CACHE.clear()
    _composition._SETS.clear()
    _phases.declared_phases.cache_clear()
    _queries.declared_queries.cache_clear()

    opened_tomls: set[str] = set()
    opened_ext_pys: set[str] = set()
    active = True

    def hook(event: str, args: tuple[object, ...]) -> None:
        if not active or event != "open" or not args:
            return
        raw = args[0]
        if isinstance(raw, (str, bytes, os.PathLike)):
            text = os.fsdecode(raw).replace("\\", "/")
            if text.endswith("/extension.toml"):
                opened_tomls.add(text)
            elif "/livery/extensions/" in text and text.endswith(".py"):
                opened_ext_pys.add(text)

    sys.addaudithook(hook)
    try:
        # Composition helpers read only extension.toml, never extension .py files.
        scope = installed_set(root)
        assert root_set(root) == scope
        assert _composition.extension_set(pkg) == ("python",)
        assert opened_ext_pys == set(), f"opened extension .py files: {opened_ext_pys}"

        # Phase, query, and step helpers resolve via hints without full scans.
        pkg_docs = Package(
            directory=root / "packages" / "demo-docs",
            path="packages/demo-docs",
            name="demo-docs",
            depends=(),
            extensions=("docs",),
        )
        assert _phases.phase_spec("docs") is not None
        assert _queries.query_spec("docs.theme") is not None
        assert _steps.step_option("lint.doclinks", pkg_docs, "enabled") is True
        assert _steps.step_enabled(root, "lint.doclinks") is True
        _steps.register_step(
            _steps.StepRecord(
                step="probe",
                phase="deploy",
                run=lambda _ctx: None,
                scope=_steps.WORKSPACE,
                extension="docs",
            )
        )
        _steps.unregister_step("deploy.probe")
    finally:
        active = False

    allowed = set(scope)
    unrelated = [
        path
        for path in sorted(opened_tomls)
        if not any(f"/{name}/extension.toml" in path for name in allowed)
    ]
    assert unrelated == [], f"opened unrelated extension.toml files: {unrelated}"

    # Refusal / missing-name paths still work cleanly after scoped lookup misses.
    with pytest.raises(_phases.PhaseError, match="not a declared phase"):
        _phases.phase_spec("no-such-phase")
    with pytest.raises(_queries.QueryError, match="not a declared query"):
        _queries.query_spec("no-such-query")
    with pytest.raises(Failed, match="not a declared phase"):
        _steps.register_step(
            _steps.StepRecord(
                step="probe",
                phase="no-such-phase",
                run=lambda _ctx: None,
                scope=_steps.WORKSPACE,
                extension="docs",
            )
        )


def test_dormant_mount_wakers_and_owned_query_stay_scoped(tmp_path: Path) -> None:
    """Mounting a dormant extension and owned queries skip unrelated declarations."""
    import os
    import sys

    from livery.footman import _registry as registry
    from livery.workshop import _declaration, _extensions, _queries

    skip_unless_installed("coverage", "pytest", "ty")

    root = tmp_path / "dormant-ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["coverage"]\n', encoding="utf-8"
    )

    _declaration._FOR_TARGETS_CACHE.clear()
    _declaration._CACHE.clear()
    _queries.declared_queries.cache_clear()

    opened_tomls: set[str] = set()
    opened_ext_pys: set[str] = set()
    active = True

    def hook(event: str, args: tuple[object, ...]) -> None:
        if not active or event != "open" or not args:
            return
        raw = args[0]
        if isinstance(raw, (str, bytes, os.PathLike)):
            text = os.fsdecode(raw).replace("\\", "/")
            if text.endswith("/extension.toml"):
                opened_tomls.add(text)
            elif "/livery/extensions/" in text and text.endswith(".py"):
                opened_ext_pys.add(text)

    sys.addaudithook(hook)
    try:
        # Mounting a dormant extension alone never scans unlisted wakers.
        with registry.capture():
            mount_extensions(root)
        # An owned query resolves from its owner without scanning all extensions.
        extra: _queries.Query[tuple[object, ...]] = _queries.Query(
            "python.test.extra-reads", owner="pytest"
        )
        assert _queries.answer(root, extra) == ()
        # Only coverage, pytest, and their direct [for.*]/query targets (docs, python)
        # may be opened; unrelated extensions like ty, ssh, or conan must never open.
        unrelated_before_wakers = [
            path
            for path in sorted(opened_tomls)
            if not any(
                f"/{name}/extension.toml" in path
                for name in ("coverage", "docs", "pytest", "python")
            )
        ]
        assert unrelated_before_wakers == []

        # _wakers checks TOML [for.*] tables without opening extension .py sources.
        opened_ext_pys.clear()
        wakers = _extensions._wakers("coverage")
        assert "pytest" in wakers
        assert opened_ext_pys == set(), f"opened extension .py files: {opened_ext_pys}"
    finally:
        active = False


def test_runtime_declaration_reads_skip_symbol_ast_scans_and_judge_scopes_top_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runtime reads skip extension .py scans; strict declaration() still verifies."""
    import os
    import sys

    from livery.workshop import _contract_keys, _declaration, _extensions
    from workshop_extension_fakes import fake_extensions

    skip_unless_installed("coverage", "docs", "python", "ty")

    _declaration._CACHE.clear()
    _declaration._META_CACHE.clear()
    _declaration._JOBS_CACHE.clear()
    _contract_keys.declarations.cache_clear()

    opened_tomls: set[str] = set()
    opened_ext_pys: set[str] = set()
    active = True

    def hook(event: str, args: tuple[object, ...]) -> None:
        if not active or event != "open" or not args:
            return
        raw = args[0]
        if isinstance(raw, (str, bytes, os.PathLike)):
            text = os.fsdecode(raw).replace("\\", "/")
            if text.endswith("/extension.toml"):
                opened_tomls.add(text)
            elif "/livery/extensions/" in text and text.endswith(".py"):
                opened_ext_pys.add(text)

    sys.addaudithook(hook)
    try:
        # Lightweight metadata/job/template readers never open extension .py sources.
        assert _extensions._installed_meta("python") is not None
        assert _extensions._installed_meta("docs") is not None
        assert _declaration.job_declarations("docs", "livery.extensions.docs")
        assert _declaration.template_declarations("python", "livery.extensions.python")
        assert opened_ext_pys == set(), f"opened extension .py files: {opened_ext_pys}"

        # Judging contracts with top-level extension tables stays scoped.
        opened_tomls.clear()
        assert (
            _contract_keys.judge(
                {"name": "demo", "extensions": ["python"], "coverage": {"floor": 90}},
                contract="package",
                where="packages/demo/workshop.toml",
                listed=None,
            )
            == []
        )
        refusals = _contract_keys.judge(
            {"docs": {}},
            contract="root",
            where="workshop.toml",
            listed=frozenset({_contract_keys.BASE}),
        )
        assert any("docs" in line for line in refusals)
        unrelated = [
            path
            for path in sorted(opened_tomls)
            if not any(
                f"/{name}/extension.toml" in path
                for name in ("coverage", "docs", "python")
            )
        ]
        assert unrelated == [], f"opened unrelated extension.toml files: {unrelated}"
    finally:
        active = False

    # A cached metadata read never masks strict symbol checking in declaration().
    fake_extensions(
        tmp_path,
        monkeypatch,
        bad=(
            '[extension]\ndescription = "bad"\napi-version = 1\n'
            '[phases.lint.bad]\nmain = "{package}._steps:missing_symbol"\n'
        ),
    )
    assert _extensions._installed_meta("acme.bad") is not None
    with pytest.raises(
        _declaration.DeclarationError, match="does not define at its top level"
    ):
        _extensions.declaration("acme.bad")


def test_queries_composition_and_categories_skip_source_ast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Query answers, composition, and categories never open extension .py files."""
    import os
    import sys

    from livery.workshop import (
        _categories,
        _composition,
        _declaration,
        _extensions,
        _queries,
    )
    from workshop_extension_fakes import fake_extensions

    skip_unless_installed("docs", "python", "queue")

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nextensions = ["docs", "python", "queue"]\n',
        encoding="utf-8",
    )

    _declaration._CACHE.clear()
    _declaration._QUERY_ANSWERS_CACHE.clear()
    _declaration._COMPOSITION_META_CACHE.clear()
    _declaration._QUERY_DECLS_LIGHT_CACHE.clear()
    _queries.declared_queries.cache_clear()

    opened_ext_pys: set[str] = set()
    active = True

    def hook(event: str, args: tuple[object, ...]) -> None:
        if not active or event != "open" or not args:
            return
        raw = args[0]
        if isinstance(raw, (str, bytes, os.PathLike)):
            text = os.fsdecode(raw).replace("\\", "/")
            if "/livery/extensions/" in text and text.endswith(".py"):
                opened_ext_pys.add(text)

    sys.addaudithook(hook)
    try:
        scope = ("docs", "python", "queue")
        assert isinstance(
            _queries.answer(ws, _queries.Query("python.dev-group")), tuple
        )
        ws_queries = _queries.workspace_answers(ws)
        assert "python.dev-group" in ws_queries
        assert isinstance(ws_queries["python.dev-group"], tuple)
        assert "no-such-query" not in ws_queries
        with pytest.raises(KeyError):
            _ = ws_queries["no-such-query"]
        assert _extensions.composes_per_package("python", within=scope) is True
        assert _extensions.composes_per_package("queue", within=scope) is False
        assert _extensions._named_by_steps(within=scope)
        assert _extensions.why_inert("queue", within=scope) != ""
        assert "python" in _composition.closure(
            ("python", "docs"), _extensions.installed_declaration
        )
        assert _categories.category_rules(("python",))
        assert opened_ext_pys == set(), f"opened extension .py files: {opened_ext_pys}"
    finally:
        active = False

    # Strict declared_queries() still verifies combine symbols at top level.
    fake_extensions(
        tmp_path,
        monkeypatch,
        badq=(
            '[extension]\ndescription = "badq"\napi-version = 1\n'
            '[queries."acme.bad"]\ncombine = "{package}._steps:missing_combine"\n'
        ),
    )
    _queries.declared_queries.cache_clear()
    assert (
        _queries.query_spec("acme.bad", within=frozenset({"acme.badq"})).name
        == "acme.bad"
    )
    with pytest.raises(
        _declaration.DeclarationError, match="does not define at its top level"
    ):
        _queries.declared_queries(frozenset({"acme.badq"}))
