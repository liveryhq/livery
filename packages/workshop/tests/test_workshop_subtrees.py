"""Subtree prefix inheritance for CODEOWNERS, runners, layering, and CLI targets.

Refusals are tested first, followed by O(domains) CODEOWNERS, subtree runner
inheritance, layering boundaries, and subtree directory-prefix targeting.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop import (
    discover_packages,
)
from livery.workshop._governance import (
    _raw_listed_extensions,
    codeowners_file,
    contract_changed,
    governance_entries,
    governance_paths,
    privileged_paths,
)
from livery.workshop._packages import (
    RuleContext,
    enclosing_subtrees,
    forbidden_import_match,
    graph_problems,
    load_subtrees,
    match_posix_glob,
    rule_problems,
    verify_graph,
    verify_workspace,
    write_edges,
)
from livery.workshop._runners import (
    effective_package_runners,
    filter_packages_for_leg,
    package_all_runners,
    package_runs_on_leg,
    platform_runners,
    targeted_optional_runners,
    test_file_runs_on_leg,
)
from workshop_installed import skip_unless_installed


def _write_root(
    root: Path,
    *,
    package_roots_toml: str = '["apps", "libs", "domains"]',
    extensions: tuple[str, ...] = ("python",),
    extra: str = "",
) -> None:
    ext_list = ", ".join(f'"{ext}"' for ext in extensions)
    lines = [
        "[workspace]",
        'name = "demo"',
        f"extensions = [{ext_list}]",
        f"package-roots = {package_roots_toml}",
        "",
        "[forge]",
        'kind = "github"',
        'owner = "acme"',
    ]
    if extra:
        lines.extend(["", extra])
    (root / "workshop.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )


def _write_package(
    root: Path,
    rel_path: str,
    *,
    name: str | None = None,
    module: str | None = None,
    extensions: tuple[str, ...] = ("python",),
    dependencies: tuple[str, ...] = (),
    contract_extra: str = "",
    src_body: str = '"""Demo module."""\n',
    with_tests: bool = False,
) -> Path:
    directory = root / rel_path
    directory.mkdir(parents=True, exist_ok=True)
    dist_name = name or "demo-" + rel_path.replace("/", "-")
    mod_name = module or dist_name.replace("-", "_")
    ext_list = ", ".join(f'"{ext}"' for ext in extensions)
    (directory / "workshop.toml").write_text(
        f'extensions = [{ext_list}]\nname = "{dist_name}"\n{contract_extra}',
        encoding="utf-8",
    )
    if "python" in extensions:
        deps = ", ".join(f'"{dep}"' for dep in dependencies)
        (directory / "pyproject.toml").write_text(
            f'[project]\nname = "{dist_name}"\nversion = "0.1.0"\n'
            f"dependencies = [{deps}]\n",
            encoding="utf-8",
        )
        mod_dir = directory / "src" / mod_name
        mod_dir.mkdir(parents=True, exist_ok=True)
        (mod_dir / "__init__.py").write_text(src_body, encoding="utf-8")
    if with_tests:
        tests_dir = directory / "tests"
        tests_dir.mkdir(parents=True, exist_ok=True)
        (tests_dir / "test_smoke.py").write_text(
            "def test_ok() -> None:\n    assert True\n",
            encoding="utf-8",
        )
    return directory


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


# --- Refusals first ---


def test_refuses_subtree_prefix_outside_package_roots(tmp_path: Path) -> None:
    _write_root(
        tmp_path,
        package_roots_toml='["apps", "libs"]',
        extra='[subtrees."unknown/foo".owners]\nusers = ["alice"]\n',
    )
    with pytest.raises(ValueError, match=r"package-roots"):
        load_subtrees(tmp_path)
    problems = graph_problems(tmp_path, discover_packages(tmp_path))
    assert any("package-roots" in p and "unknown/foo" in p for p in problems)
    with pytest.raises(ValueError, match=r"package-roots"):
        verify_graph(tmp_path)


@pytest.mark.parametrize(
    "bad_prefix",
    [
        "",
        "/apps/billing",
        "apps//billing",
        "apps/../libs",
        "apps/./billing",
        "apps/*",
        "apps/bill?",
        "C:/apps",
    ],
)
def test_refuses_malformed_subtree_prefixes(tmp_path: Path, bad_prefix: str) -> None:
    _write_root(
        tmp_path,
        package_roots_toml='["apps", "libs"]',
    )
    with pytest.raises(ValueError):
        load_subtrees(
            tmp_path,
            contract={
                "workspace": {"package-roots": ["apps", "libs"]},
                "subtrees": {bad_prefix: {"ci": {"runners": ["linux"]}}},
            },
        )


def test_refuses_duplicate_normalized_subtree_prefixes(tmp_path: Path) -> None:
    _write_root(tmp_path, package_roots_toml='["apps"]')
    with pytest.raises(ValueError, match=r"more than once"):
        load_subtrees(
            tmp_path,
            contract={
                "workspace": {"package-roots": ["apps"]},
                "subtrees": {
                    "apps/billing": {"ci": {"runners": ["linux"]}},
                    "apps/billing/": {"ci": {"runners": ["linux"]}},
                },
            },
        )


def test_refuses_invalid_subtree_field_values(tmp_path: Path) -> None:
    _write_root(tmp_path, package_roots_toml='["apps"]')
    base = {"workspace": {"package-roots": ["apps"]}}
    bad_subtrees: list[object] = [
        "not-a-table",
        {"apps": "not-a-table"},
        {"apps": {"owners": "not-a-table"}},
        {"apps": {"owners": {"users": "alice"}}},
        {"apps": {"owners": {"users": [""]}}},
        {"apps": {"owners": {"approvals": -1}}},
        {"apps": {"owners": {"approvals": True}}},
        {"apps": {"platform-runners": "bad"}},
        {"apps": {"platform-runners": {"linux": []}}},
        {"apps": {"platform-runners": {"bad runner": "ubuntu-latest"}}},
        {"apps": {"forbid-imports-from": "apps/**"}},
        {"apps": {"forbid-imports-from": [""]}},
        {"apps": {"forbid-imports-from": ["/abs/**"]}},
        {"apps": {"forbid-imports-from": ["../escape/**"]}},
        {"apps": {"ci": "not-a-table"}},
        {"apps": {"ci": {"platform-neutral": "yes"}}},
    ]
    for subtrees in bad_subtrees:
        with pytest.raises(ValueError):
            load_subtrees(tmp_path, contract={**base, "subtrees": subtrees})


def test_refuses_conflicting_platform_runners_between_root_and_subtree(
    tmp_path: Path,
) -> None:
    contract_conflict_root = {
        "ci": {"platform-runners": {"linux-gpu": "gpu-a"}},
        "subtrees": {"domains/gpu": {"platform-runners": {"linux-gpu": "gpu-b"}}},
    }
    with pytest.raises(Failed, match=r"conflicts"):
        platform_runners(contract_conflict_root)

    contract_conflict_subtrees = {
        "subtrees": {
            "domains/a": {"platform-runners": {"linux-gpu": "gpu-a"}},
            "domains/b": {"platform-runners": {"linux-gpu": "gpu-b"}},
        },
    }
    with pytest.raises(Failed, match=r"conflicts"):
        platform_runners(contract_conflict_subtrees)


def test_refuses_undeclared_subtree_runner(tmp_path: Path) -> None:
    _write_root(
        tmp_path,
        package_roots_toml='["domains"]',
        extra=(
            '[ci]\nrunners = ["linux"]\n\n'
            '[subtrees."domains/gpu".ci]\nrunners = ["linux-gpu"]\n'
        ),
    )
    _write_package(tmp_path, "domains/gpu/trainer")
    (pkg,) = discover_packages(tmp_path)
    with pytest.raises(Failed, match=r"linux-gpu"):
        effective_package_runners(pkg, {"runners": ["linux"]})
    problems = graph_problems(tmp_path, (pkg,))
    assert any("linux-gpu" in p for p in problems)


def test_layering_graph_refuses_forbidden_depends_edge(tmp_path: Path) -> None:
    _write_root(
        tmp_path,
        package_roots_toml='["apps", "libs"]',
        extra=(
            '[subtrees."libs"]\n'
            'forbid-imports-from = ["apps/**"]\n\n'
            '[subtrees."libs/auth".owners]\n'
            'users = ["alice"]\n'
        ),
    )
    _write_package(tmp_path, "apps/web", name="demo-web")
    _write_package(
        tmp_path,
        "libs/core",
        name="demo-core",
        dependencies=("demo-web>=0.1.0",),
        contract_extra=(
            '\n[[depends]]\npath = "apps/web"\nkind = "runtime"\nfloor = "0.1.0"\n'
        ),
    )
    # Deeper subtree setting only owners must still inherit parent forbid-imports-from.
    _write_package(
        tmp_path,
        "libs/auth/tokens",
        name="demo-tokens",
        dependencies=("demo-web>=0.1.0",),
        contract_extra=(
            '\n[[depends]]\npath = "apps/web"\nkind = "runtime"\nfloor = "0.1.0"\n'
        ),
    )
    problems = graph_problems(tmp_path, discover_packages(tmp_path))
    assert any(
        "libs/core" in p
        and "apps/web" in p
        and '[subtrees."libs"]' in p
        and "forbid-imports-from" in p
        for p in problems
    )
    assert any(
        "libs/auth/tokens" in p
        and "apps/web" in p
        and '[subtrees."libs"]' in p
        and "forbid-imports-from" in p
        for p in problems
    )
    with pytest.raises(ValueError, match=r"forbid-imports-from"):
        verify_graph(tmp_path)


def test_sibling_references_refuses_forbidden_python_import_without_depends(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _write_root(
        tmp_path,
        package_roots_toml='["apps", "libs"]',
        extra='[subtrees."libs"]\nforbid-imports-from = ["apps/**"]\n',
    )
    _write_package(tmp_path, "apps/web", name="demo-web", module="demo_web")
    _write_package(
        tmp_path,
        "libs/core",
        name="demo-core",
        module="demo_core",
        src_body="import demo_web\n\nVALUE = demo_web\n",
    )
    packages = discover_packages(tmp_path)
    problems = rule_problems("sibling-references", tmp_path, packages)
    assert len(problems) == 1
    assert "libs/core/src/demo_core/__init__.py" in problems[0]
    assert "demo_web" in problems[0]
    assert "apps/web" in problems[0]
    assert '[subtrees."libs"] forbid-imports-from' in problems[0]
    with pytest.raises(ValueError, match=r"forbid-imports-from"):
        verify_workspace(tmp_path)
    # Auto-fix must never write a forbidden edge.
    assert write_edges(tmp_path) == []


def test_sibling_references_enforces_forbid_imports_even_when_edge_declared(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    _write_root(
        tmp_path,
        package_roots_toml='["apps", "libs"]',
        extra='[subtrees."libs"]\nforbid-imports-from = ["apps/**"]\n',
    )
    _write_package(tmp_path, "apps/web", name="demo-web", module="demo_web")
    _write_package(
        tmp_path,
        "libs/core",
        name="demo-core",
        module="demo_core",
        dependencies=("demo-web>=0.1.0",),
        contract_extra=(
            '\n[[depends]]\npath = "apps/web"\nkind = "runtime"\nfloor = "0.1.0"\n'
        ),
        src_body="import demo_web\nimport demo_web as w\n",
    )
    packages = discover_packages(tmp_path)
    ctx = RuleContext(root=tmp_path, packages=packages)
    assert len(ctx.packages_in_scope()) == 2
    problems = rule_problems("sibling-references", tmp_path, packages)
    assert len(problems) == 1
    assert "demo_web" in problems[0] and "apps/web" in problems[0]


# --- Happy paths ---


def test_codeowners_is_o_domains_for_50_packages_with_one_override_and_governance_last(
    tmp_path: Path,
) -> None:
    _write_root(
        tmp_path,
        package_roots_toml='["domains"]',
        extra=(
            '[owners]\nusers = ["sec-lead"]\napprovals = 2\n\n'
            '[subtrees."domains/billing".owners]\n'
            'teams = ["billing-eng"]\napprovals = 1\n'
        ),
    )
    for idx in range(48):
        _write_package(tmp_path, f"domains/billing/svc-{idx:02d}")
    # One package repeating identical owners as its subtree -> deduplicated.
    _write_package(
        tmp_path,
        "domains/billing/svc-same",
        contract_extra='\n[owners]\nteams = ["billing-eng"]\napprovals = 1\n',
    )
    # One package overriding owners -> emits exactly one override line.
    _write_package(
        tmp_path,
        "domains/billing/pci-vault",
        contract_extra='\n[owners]\nusers = ["pci-officer"]\napprovals = 2\n',
    )

    entries = governance_entries(tmp_path)
    non_gov = [entry for entry in entries if entry.section != "governance"]
    gov = [entry for entry in entries if entry.section == "governance"]

    assert [(e.path, e.owners, e.min_approvals) for e in non_gov] == [
        ("/domains/billing/**", ("acme/billing-eng",), 1),
        ("/domains/billing/pci-vault/", ("pci-officer",), 2),
    ]
    assert gov
    paths = [e.path for e in entries]
    # Subtree rule first, package override second, governance guard last.
    assert paths.index("/domains/billing/**") < paths.index(
        "/domains/billing/pci-vault/"
    )
    assert paths.index("/domains/billing/pci-vault/") < paths.index("/workshop.toml")

    rendered = codeowners_file(tmp_path)
    assert rendered is not None
    assert rendered.path == ".github/CODEOWNERS"
    assert "/domains/billing/** @acme/billing-eng" in rendered.content
    assert "/domains/billing/pci-vault/ @pci-officer" in rendered.content
    assert "/domains/billing/svc-00/" not in rendered.content
    assert "/domains/billing/svc-same/" not in rendered.content
    assert "/workshop.toml @sec-lead" in rendered.content


def test_codeowners_orders_nested_subtrees_shallowest_to_deepest(
    tmp_path: Path,
) -> None:
    _write_root(
        tmp_path,
        package_roots_toml='["domains"]',
        extra=(
            '[subtrees."domains".owners]\nusers = ["platform"]\n\n'
            '[subtrees."domains/billing".owners]\nusers = ["billing"]\n\n'
            '[subtrees."domains/auth".owners]\nusers = ["auth"]\n'
        ),
    )
    _write_package(tmp_path, "domains/billing/api")
    entries = governance_entries(tmp_path)
    assert [e.path for e in entries] == [
        "/domains/**",
        "/domains/auth/**",
        "/domains/billing/**",
    ]


def test_governance_helpers_handle_multi_root_without_packages_dir(
    tmp_path: Path,
) -> None:
    _write_root(
        tmp_path,
        package_roots_toml='["apps", "libs"]',
        extra=(
            '[owners]\nusers = ["alice"]\n\n'
            '[ci]\nrunners = ["linux"]\noptional-runners = ["linux-gpu"]\n'
        ),
    )
    _write_package(
        tmp_path,
        "apps/ml/trainer",
        contract_extra='\n[ci]\nrunners = ["linux-gpu"]\n',
    )
    _write_package(tmp_path, "libs/core")
    assert not (tmp_path / "packages").exists()

    priv = privileged_paths(tmp_path)
    assert "/.workshop-governance.toml" in priv
    assert "/apps/ml/trainer/workshop.toml" not in priv
    assert "/libs/core/workshop.toml" not in priv

    from livery.workshop._governance import governance_manifest_file

    manifest = governance_manifest_file(tmp_path)
    assert manifest is not None
    assert '[package-ci."apps/ml/trainer"]' in manifest
    assert 'runners = ["linux-gpu"]' in manifest

    gov_paths = governance_paths(tmp_path)
    assert "workshop.toml" in gov_paths
    assert ".workshop-governance.toml" in gov_paths
    assert "apps/**/workshop.toml" not in gov_paths
    assert "libs/**/workshop.toml" not in gov_paths

    assert "python" in _raw_listed_extensions(tmp_path)

    # Multi-root contract_changed detects edits to .workshop-governance.toml
    # (benign package workshop.toml edits stay unprivileged).
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@l")
    _git(tmp_path, "config", "user.name", "T")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "chore: init")
    (tmp_path / "apps" / "ml" / "trainer" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-apps-ml-trainer"\n'
        '\n[owners]\nusers = ["bob"]\n',
        encoding="utf-8",
    )
    _git(tmp_path, "commit", "-am", "feat: add owner")
    assert contract_changed(tmp_path) == ()
    (tmp_path / ".workshop-governance.toml").write_text(
        manifest + "\n# updated\n", encoding="utf-8"
    )
    _git(tmp_path, "add", ".workshop-governance.toml")
    _git(tmp_path, "commit", "-m", "chore: sync governance manifest")
    assert contract_changed(tmp_path) == (".workshop-governance.toml",)


def test_subtree_runners_and_platform_runners_inheritance_and_override(
    tmp_path: Path,
) -> None:
    _write_root(
        tmp_path,
        package_roots_toml='["domains", "libs"]',
        extra=(
            '[ci]\nrunners = ["linux"]\noptional-runners = ["linux-gpu", "macos"]\n\n'
            '[subtrees."domains/gpu".ci]\n'
            'runners = ["linux-gpu"]\n'
            '[subtrees."domains/gpu".platform-runners]\n'
            'linux-gpu = ["self-hosted", "linux", "gpu"]\n\n'
            '[subtrees."domains/gpu/mac".ci]\n'
            'runners = ["macos"]\n'
        ),
    )
    _write_package(tmp_path, "domains/gpu/trainer")
    _write_package(
        tmp_path,
        "domains/gpu/override",
        contract_extra='\n[ci]\nrunners = ["linux"]\n',
    )
    _write_package(tmp_path, "domains/gpu/mac/metal")
    _write_package(tmp_path, "libs/plain")

    packages = discover_packages(tmp_path)
    by_path = {p.path: p for p in packages}
    root_ci = {"runners": ["linux"], "optional-runners": ["linux-gpu", "macos"]}

    assert effective_package_runners(by_path["domains/gpu/trainer"], root_ci) == (
        "linux-gpu",
    )
    assert effective_package_runners(by_path["domains/gpu/override"], root_ci) == (
        "linux",
    )
    assert effective_package_runners(by_path["domains/gpu/mac/metal"], root_ci) == (
        "macos",
    )
    assert effective_package_runners(by_path["libs/plain"], root_ci) == ("linux",)

    assert package_all_runners(by_path["domains/gpu/trainer"], root_ci) == (
        "linux-gpu",
    )
    assert targeted_optional_runners(tmp_path, packages, root_ci) == (
        "linux-gpu",
        "macos",
    )

    from livery.workshop._contract import load_contract

    mapping = platform_runners(load_contract(tmp_path / "workshop.toml"))
    assert mapping["linux-gpu"] == ("self-hosted", "linux", "gpu")
    assert mapping["linux"] == ("ubuntu-latest",)

    # CI leg filtering respects inherited subtree runners.
    assert package_runs_on_leg(
        by_path["domains/gpu/trainer"],
        root_ci,
        run=None,
        leg="check-linux-gpu-3.14",
    )
    assert not package_runs_on_leg(
        by_path["domains/gpu/trainer"],
        root_ci,
        run=None,
        leg="check-linux-3.14",
    )
    # Local host filtering respects inherited subtree OS family.
    assert not package_runs_on_leg(
        by_path["domains/gpu/mac/metal"],
        root_ci,
        run=None,
        local_os="linux",
        runner_mapping=mapping,
    )
    assert not test_file_runs_on_leg(
        by_path["domains/gpu/mac/metal"],
        "tests/test_smoke.py",
        root_ci,
        run=None,
        local_os="linux",
        runner_mapping=mapping,
    )
    kept = filter_packages_for_leg(
        tmp_path, packages, run=None, local_os="linux", announce=True
    )
    assert by_path["domains/gpu/mac/metal"] not in kept
    assert by_path["domains/gpu/trainer"] in kept
    assert by_path["libs/plain"] in kept


def test_match_posix_glob_and_enclosing_subtrees_helpers(tmp_path: Path) -> None:
    assert match_posix_glob("apps/web", "apps/**")
    assert match_posix_glob("./apps/web", "./apps/**")
    assert match_posix_glob("apps/billing/api", "apps/**")
    assert not match_posix_glob("apps2/web", "apps/**")
    assert match_posix_glob("apps/internal", "apps/**/internal")
    assert match_posix_glob("apps/billing/internal", "apps/**/internal")
    assert match_posix_glob("apps/web", "**")
    assert not match_posix_glob("", "apps/**")

    # Missing root contract returns empty subtrees cleanly.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert load_subtrees(empty) == {}

    _write_root(
        tmp_path,
        package_roots_toml='["libs"]',
        extra=(
            '[subtrees."libs"]\n'
            'forbid-imports-from = ["./apps/**"]\n'
            '[subtrees."libs".platform-runners]\n'
            'linux-fast = "ubuntu-fast"\n\n'
            '[subtrees."libs/core"]\nforbid-imports-from = ["services/**"]\n'
        ),
    )
    subtrees = load_subtrees(tmp_path)
    assert subtrees["libs"].platform_runners == {"linux-fast": ("ubuntu-fast",)}
    assert [c.prefix for c in enclosing_subtrees("libs/core/util", subtrees)] == [
        "libs",
        "libs/core",
    ]
    assert forbidden_import_match("libs/core/util", "apps/web", subtrees) == (
        "libs",
        "apps/**",
    )
    assert forbidden_import_match("libs/core/util", "services/pay", subtrees) == (
        "libs/core",
        "services/**",
    )
    assert forbidden_import_match("libs/core/util", "libs/other", subtrees) is None


def test_subtree_edge_cases_for_optional_imports_files_scope_and_runners(
    tmp_path: Path,
) -> None:
    from livery.workshop._packages import Package

    _write_root(
        tmp_path,
        package_roots_toml='["apps", "libs"]',
        extra='[subtrees."libs"]\nforbid-imports-from = ["apps/**"]\n',
    )
    _write_package(tmp_path, "apps/web", name="demo-web", module="demo_web")
    _write_package(
        tmp_path,
        "libs/core",
        name="demo-core",
        module="demo_core",
        src_body=(
            "try:\n    import demo_web\nexcept ImportError:\n    demo_web = None\n"
        ),
    )
    packages = discover_packages(tmp_path)
    # Optional guarded import does not trip forbid-imports-from.
    assert rule_problems("sibling-references", tmp_path, packages) == []
    # Narrowed files scope pointing at a non-matching file also stays clean.
    assert (
        rule_problems(
            "sibling-references",
            tmp_path,
            packages,
            files=frozenset({"libs/core/src/demo_core/other.py"}),
        )
        == []
    )
    # Synthetic Package with invalid root or missing root contract falls back to base.
    detached = Package(
        directory=tmp_path / "nowhere",
        path="libs/missing",
        name="demo-missing",
        depends=(),
    )
    assert effective_package_runners(detached, {"runners": ["linux"]}) == ("linux",)
    no_contract = tmp_path / "no-contract" / "libs" / "solo"
    no_contract.mkdir(parents=True)
    solo = Package(
        directory=no_contract,
        path="libs/solo",
        name="demo-solo",
        depends=(),
    )
    assert effective_package_runners(solo, {"runners": ["linux"]}) == ("linux",)
    # Non-mapping subtree table in platform_runners is ignored gracefully.
    assert platform_runners({"subtrees": {"libs": "ignored"}})["linux"] == (
        "ubuntu-latest",
    )


def test_subtree_directory_prefix_cli_targeting_selects_only_subtree_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop import _quality

    _write_root(
        tmp_path,
        package_roots_toml='["apps", "libs"]',
        extensions=("python", "pytest"),
    )
    _write_package(tmp_path, "apps/billing/api", with_tests=True)
    _write_package(tmp_path, "apps/billing/worker", with_tests=True)
    _write_package(tmp_path, "apps/storefront/web", with_tests=True)
    _write_package(tmp_path, "libs/core", with_tests=True)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(_quality, "workspace_root", lambda: tmp_path)
    captured: list[tuple[str, ...]] = []

    def _fake_walk(ctx: object, **_: object) -> None:
        subset = getattr(ctx, "subset", ())
        captured.append(tuple(p.path for p in subset))

    monkeypatch.setattr(_quality, "walk", _fake_walk)
    _quality._check_files(
        ("apps/billing",),
        fix=False,
        safe=False,
        trigger="",
        only=frozenset({"test.pytest"}),
    )
    assert captured == [("apps/billing/api", "apps/billing/worker")]
