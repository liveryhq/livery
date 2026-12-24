"""Schema mirroring, non-inheritable refusals, and effective_package_contract tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from livery.workshop import (
    Package,
    discover_packages,
    effective_package_contract,
    load_contract,
)
from livery.workshop._contract_keys import (
    _subtree_mirrored,
    base_keys,
    declarations,
    judge,
)
from livery.workshop._declaration import DeclarationError, contract_keys_of
from livery.workshop._packages import load_subtrees
from livery.workshop._steps import (
    StepRecord,
    disabled_in,
    option_problems,
    register_step,
    unregister_step,
)


def _write_root(
    root: Path,
    *,
    extensions: tuple[str, ...] = ("python",),
    package_roots: str = '["packages", "domains"]',
    extra: str = "",
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    ext_list = ", ".join(f'"{ext}"' for ext in extensions)
    text = (
        "[workspace]\n"
        'name = "demo"\n'
        f"extensions = [{ext_list}]\n"
        f"package-roots = {package_roots}\n"
    )
    if extra:
        text += f"\n{extra}\n"
    (root / "workshop.toml").write_text(text, encoding="utf-8")


def _write_py_pkg(root: Path, rel_path: str, *, contract: str = "") -> Path:
    directory = root / rel_path
    slug = directory.name.replace("-", "_")
    (directory / "src" / slug).mkdir(parents=True, exist_ok=True)
    (directory / "src" / slug / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (directory / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["uv_build>=0.11"]\nbuild-backend = "uv_build"\n\n'
        f'[project]\nname = "demo-{directory.name}"\nversion = "0.1.0"\n'
        'requires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    if contract:
        (directory / "workshop.toml").write_text(contract, encoding="utf-8")
    return directory


def test_declaration_rejects_invalid_inheritable_metadata(tmp_path: Path) -> None:
    fake = tmp_path / "extension.toml"
    with pytest.raises(DeclarationError, match="inheritable is a bool"):
        contract_keys_of(
            {
                "contract": {
                    "package": {"demo": {"types": ["table"], "inheritable": "yes"}}
                }
            },
            fake,
        )
    with pytest.raises(DeclarationError, match=r"\[contract\.package\]"):
        contract_keys_of(
            {"contract": {"root": {"demo": {"types": ["table"], "inheritable": True}}}},
            fake,
        )
    with pytest.raises(DeclarationError, match=r"\[contract\.package\]"):
        contract_keys_of(
            {
                "contract": {
                    "extension": {"demo": {"types": ["table"], "inheritable": True}}
                }
            },
            fake,
            contracts=("root", "package", "extension"),
        )


def test_base_and_extension_inheritable_keys_mirror_under_subtrees() -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed(
        "coverage", "docs", "python", "nanobind", "scikit-build-core", "maturin"
    )
    mirrored = {item.path for item in _subtree_mirrored(base_keys())}
    for expected in (
        "subtrees.*.categories",
        "subtrees.*.categories.*",
        "subtrees.*.ci",
        "subtrees.*.ci.platform-neutral",
        "subtrees.*.ci.runners",
        "subtrees.*.owners",
        "subtrees.*.owners.approvals",
        "subtrees.*.owners.teams",
        "subtrees.*.owners.users",
        "subtrees.*.phases",
        "subtrees.*.phases.*",
        "subtrees.*.phases.*.*",
        "subtrees.*.phases.*.*.*",
        "subtrees.*.release",
        "subtrees.*.release.prove",
        "subtrees.*.release.publish",
        "subtrees.*.tests",
        "subtrees.*.tests.selection",
    ):
        assert expected in mirrored
    decls = declarations()
    assert ("root", "subtrees.*.docs.prefix") in decls
    assert decls[("root", "subtrees.*.docs.prefix")].owner == "docs"
    assert decls[("root", "subtrees.*.docs")].owner == "docs"


@pytest.mark.parametrize(
    ("subtree_entry", "listed"),
    [
        ({"runners": ["linux"]}, frozenset({"livery.workshop", "python"})),
        ({"name": "demo"}, frozenset({"livery.workshop", "python"})),
        ({"description": "bad"}, frozenset({"livery.workshop", "python"})),
        ({"extensions": ["python"]}, frozenset({"livery.workshop", "python"})),
        (
            {"depends": [{"path": "packages/a"}]},
            frozenset({"livery.workshop", "python"}),
        ),
        (
            {"toolroom": {"requires": ["cmake"]}},
            frozenset({"livery.workshop", "livery.toolroom.env", "python"}),
        ),
        (
            {"release": {"baseline": "1.0.0"}},
            frozenset({"livery.workshop", "python"}),
        ),
        (
            {"release": {"exclude": ["docs/**"]}},
            frozenset({"livery.workshop", "python"}),
        ),
        (
            {"ci": {"trigger": [{"name": "t", "task": "x"}]}},
            frozenset({"livery.workshop", "python"}),
        ),
        (
            {"ci": {"test-routes": [{"paths": ["tests/**"], "runners": ["linux"]}]}},
            frozenset({"livery.workshop", "python"}),
        ),
        (
            {"tests": {"reads": ["data/**"]}},
            frozenset({"livery.workshop", "python"}),
        ),
        ({"dev-extras": ["test"]}, frozenset({"livery.workshop", "python"})),
        (
            {"scikit-build-core": {"kind": "library"}},
            frozenset({"livery.workshop", "python", "scikit-build-core"}),
        ),
        (
            {"docs": {"name": "a.b"}},
            frozenset({"livery.workshop", "python", "docs"}),
        ),
        (
            {"docs": {"generators": ["foo.gen"]}},
            frozenset({"livery.workshop", "python", "docs"}),
        ),
        (
            {"docs": {"coverage": [{"label": "c", "path": "htmlcov"}]}},
            frozenset({"livery.workshop", "python", "docs"}),
        ),
        (
            {"docs": {"extra-css": ["a.css"]}},
            frozenset({"livery.workshop", "python", "docs"}),
        ),
        (
            {"docs": {"extra-javascript": ["a.js"]}},
            frozenset({"livery.workshop", "python", "docs"}),
        ),
    ],
)
def test_schema_rejects_every_non_inheritable_key_under_subtrees(
    subtree_entry: dict[str, Any], listed: frozenset[str]
) -> None:
    data = {
        "workspace": {"name": "demo", "extensions": ["python"]},
        "subtrees": {"packages": subtree_entry},
    }
    problems = judge(data, contract="root", where="workshop.toml", listed=listed)
    assert problems, f"expected refusal for {subtree_entry!r}"


@pytest.mark.parametrize(
    ("ext_key", "payload"),
    [
        ("coverage", {"floor": 80}),
        ("docs", {"prefix": "acme.libs"}),
        ("wheels", {"abi": "stable"}),
        ("nanobind", {"wheel-platforms": ["ubuntu-latest"]}),
        ("scikit-build-core", {"wheel-platforms": ["ubuntu-latest"]}),
        ("maturin", {"wheel-platforms": ["ubuntu-latest"]}),
    ],
)
def test_x_owner_refuses_unlisted_extension_key_under_subtrees(
    ext_key: str, payload: dict[str, Any]
) -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python", "python" if ext_key == "wheels" else ext_key)
    data = {
        "workspace": {"name": "demo", "extensions": []},
        "subtrees": {"packages": {ext_key: payload}},
    }
    problems = judge(
        data,
        contract="root",
        where="workshop.toml",
        listed=frozenset({"livery.workshop"}),
    )
    assert problems
    assert any(
        ext_key in line and "[workspace] extensions does not list" in line
        for line in problems
    ), problems


def test_effective_package_contract_cascade_and_merge_invariants(
    tmp_path: Path,
) -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed("coverage", "docs", "python")
    root = tmp_path / "ws"
    _write_root(
        root,
        extensions=("python", "coverage"),
        extra=(
            "[coverage]\n"
            "floor = 100\n"
            "epsilon = 0.5\n\n"
            "[release]\n"
            'prove = ["floor", "latest"]\n\n'
            "[tests]\n"
            'selection = "shadow"\n\n'
            "[owners]\n"
            'users = ["sec-guard"]\n'
            "approvals = 2\n\n"
            '[subtrees."domains"]\n'
            '[subtrees."domains".owners]\n'
            'teams = ["platform"]\n'
            "approvals = 1\n"
            '[subtrees."domains".ci]\n'
            "platform-neutral = true\n"
            '[subtrees."domains".coverage]\n'
            "floor = 80\n"
            '[subtrees."domains".release]\n'
            "publish = false\n"
            '[subtrees."domains".tests]\n'
            'selection = "on"\n'
            '[subtrees."domains".categories]\n'
            'extra = ["data/**"]\n'
            '[subtrees."domains".phases.lint.ruff]\n'
            "enabled = false\n"
            "extra-opt = 1\n\n"
            '[subtrees."domains/billing"]\n'
            '[subtrees."domains/billing".owners]\n'
            "approvals = 2\n"
            '[subtrees."domains/billing".coverage]\n'
            "floor = 90\n"
            '[subtrees."domains/billing".phases.lint]\n'
            "enabled = true\n"
            '[subtrees."domains/billing".phases.lint.only-step]\n'
            "flag = true\n"
        ),
    )
    _write_py_pkg(root, "domains/billing/api")
    _write_py_pkg(
        root,
        "domains/billing/custom",
        contract=(
            '[owners]\nusers = ["alice"]\n\n'
            "[coverage]\nrequired = false\n\n"
            "[release]\npublish = true\n\n"
            "[ci]\nplatform-neutral = false\n"
        ),
    )
    pkgs = {pkg.path: pkg for pkg in discover_packages(root)}
    api = pkgs["domains/billing/api"]
    custom = pkgs["domains/billing/custom"]

    # Contractless package inherits outer -> inner cascade (never root [owners]).
    assert api.platform_neutral is True
    assert api.publish is False
    assert api.test_selection == "on"
    assert ("extra", ("data/**",)) in api.categories

    eff_api = effective_package_contract(root, api)
    assert eff_api["owners"] == {"teams": ["platform"], "approvals": 2}
    assert eff_api["coverage"] == {"floor": 90, "epsilon": 0.5}
    assert eff_api["release"] == {"prove": ["floor", "latest"], "publish": False}
    # Inner phase scalar cleared matching step key while preserving other step key.
    assert eff_api["phases"]["lint"]["enabled"] is True
    assert eff_api["phases"]["lint"]["ruff"] == {"extra-opt": 1}
    assert eff_api["phases"]["lint"]["only-step"] == {"flag": True}

    # Package override replaces owners whole, clears inherited floor on required=false.
    assert custom.platform_neutral is False
    assert custom.publish is True
    eff_custom = effective_package_contract(root, custom)
    assert eff_custom["owners"] == {"users": ["alice"]}
    assert eff_custom["coverage"] == {"epsilon": 0.5, "required": False}

    # include_package=False omits package layer.
    pre_custom = effective_package_contract(root, custom, include_package=False)
    assert pre_custom["owners"] == {"teams": ["platform"], "approvals": 2}
    assert pre_custom["coverage"] == {"floor": 90, "epsilon": 0.5}

    # Edge cases: root=None infers from package; detached package gets empty dict.
    assert effective_package_contract(None, api)["coverage"]["floor"] == 90
    detached = Package(
        directory=tmp_path / "detached", path="domains/x", name="x", depends=()
    )
    assert effective_package_contract(None, detached) == {}

    # Direct root_contract edge cases: non-string/blank/non-dict subtrees,
    # non-dict phases value, required=false -> floor opt-back-in, and step drop.
    merged = effective_package_contract(
        None,
        detached,
        root_contract={
            "subtrees": {
                "": {"owners": {"users": ["bad"]}},
                "domains": {
                    "phases": {"lint": "ignored", "check": {"step": {"flag": False}}},
                    "coverage": {"required": False},
                },
                "domains/x": {
                    "phases": {"check": {"flag": True}},
                    "coverage": {"floor": 75},
                },
                "other": "not-a-table",
            }
        },
        package_contract={},
    )
    assert merged["coverage"] == {"floor": 75}
    assert merged["phases"]["check"] == {"flag": True}
    assert "lint" not in merged["phases"]

    # Subtree load validates ci.platform-neutral and ci table type.
    loaded_st = load_subtrees(root)
    assert loaded_st["domains"].platform_neutral is True
    assert load_contract(root / "workshop.toml")["subtrees"]["domains"]["ci"] == {
        "platform-neutral": True
    }


def test_subtree_option_problems_and_disabled_in(tmp_path: Path) -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python")
    root = tmp_path / "ws"
    record = StepRecord(
        phase="lint",
        step="subtree-demo",
        run=lambda _ctx: None,
        extension="livery.workshop",
    )
    register_step(record)
    try:
        _write_root(
            root,
            extensions=("python",),
            extra=(
                '[subtrees."packages"]\n'
                '[subtrees."packages".phases.lint.subtree-demo]\n'
                "enabled = false\n"
                "unknown-key = 1\n"
            ),
        )
        _write_py_pkg(root, "packages/inherited")
        _write_py_pkg(
            root,
            "packages/overridden",
            contract="[phases.lint.subtree-demo]\nenabled = false\n",
        )
        pkgs = {pkg.path: pkg for pkg in discover_packages(root)}
        problems = option_problems(tuple(pkgs.values()), root=root)
        assert any('workshop.toml [subtrees."packages"]' in p for p in problems)
        assert not any("packages/inherited/workshop.toml" in p for p in problems)

        assert disabled_in(record, pkgs["packages/inherited"]) == "workshop.toml"
        assert (
            disabled_in(record, pkgs["packages/overridden"])
            == "packages/overridden/workshop.toml"
        )
    finally:
        unregister_step(record.name)
