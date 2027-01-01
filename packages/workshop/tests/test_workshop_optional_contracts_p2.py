"""Phase 2 acceptance tests: contractless readers, mutating verbs, and scaffolding."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from livery import git
from livery.workshop import (
    Package,
    discover_packages,
    load_contract,
    load_contract_unjudged,
    read_contract,
    read_package_contract,
)
from livery.workshop._balance import _apply_selection_plan, selection_proposal
from livery.workshop._contract import (
    is_empty_contract_toml,
    rewrite_package_scalar,
    write_or_unlink_package_contract,
)
from livery.workshop._identity import package_facts, roster
from livery.workshop._packages import (
    declare_edge,
    package_identity_problems,
    remove_edge,
)
from livery.workshop._sync import sweep_residue
from livery.workshop._templates import apply_project, render_member
from workshop_installed import skip_unless_installed


def _init_git(root: Path) -> None:
    git.run(root, "init", "-b", "main")
    with (root / ".git" / "config").open("a", encoding="utf-8") as cfg:
        cfg.write(
            "[user]\n\tname = Test User\n\temail = test@acme.test\n"
            "[commit]\n\tgpgsign = false\n"
        )
    git.commit_all(root, "initial")


def _write_root(
    root: Path,
    extensions: tuple[str, ...],
    *,
    extra: str = "",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    listed = ", ".join(f'"{ext}"' for ext in extensions)
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'description = "Acme workspace"\n'
        'namespace = "acme"\n'
        'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
        'copyright-year = "2026"\n'
        f"extensions = [{listed}]\n"
        f"{extra}",
        encoding="utf-8",
    )
    return root


def _write_py_pkg(
    root: Path,
    rel: str,
    name: str,
    *,
    description: str = "",
    extras: dict[str, list[str]] | None = None,
    with_tests: bool = True,
) -> Path:
    pkg_dir = root / rel
    (pkg_dir / "src" / name.replace("-", "_")).mkdir(parents=True, exist_ok=True)
    (pkg_dir / "src" / name.replace("-", "_") / "__init__.py").write_text(
        '"""Sample module."""\n', encoding="utf-8"
    )
    if with_tests:
        (pkg_dir / "tests").mkdir(parents=True, exist_ok=True)
        (pkg_dir / "tests" / "test_ok.py").write_text(
            "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
        )
    extra_lines: list[str] = []
    if extras:
        extra_lines.append("\n[project.optional-dependencies]")
        for group, reqs in extras.items():
            spelled = ", ".join(json.dumps(r) for r in reqs)
            extra_lines.append(f"{group} = [{spelled}]")
    desc_line = f'description = "{description}"\n' if description else ""
    (pkg_dir / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["uv_build>=0.11"]\n'
        'build-backend = "uv_build"\n\n'
        "[project]\n"
        f'name = "{name}"\n'
        'version = "0.1.0"\n'
        f"{desc_line}"
        'requires-python = ">=3.14"\n'
        + "\n".join(extra_lines)
        + ("\n" if extra_lines else ""),
        encoding="utf-8",
    )
    return pkg_dir


def test_absent_package_contract_returns_empty_while_root_missing_raises(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    root = _write_root(tmp_path / "ws", ("python",))
    pkg_dir = _write_py_pkg(root, "packages/alpha", "acme-alpha", description="Alpha")
    assert not (pkg_dir / "workshop.toml").exists()
    assert load_contract(pkg_dir / "workshop.toml") == {}
    assert load_contract(pkg_dir / "workshop.toml", raw=True) == {}
    assert load_contract_unjudged(pkg_dir / "workshop.toml") == {}
    assert read_contract(pkg_dir) == {}
    (pkg,) = discover_packages(root)
    assert read_package_contract(pkg) == {}
    # Synthetic out-of-root Package without workshop.toml also returns {}.
    synthetic = Package(
        directory=tmp_path / "outside", path="packages/out", name="out", depends=()
    )
    assert read_package_contract(synthetic) == {}
    # A package copied out of its workspace keeps its contract, a key only a
    # package's may hold included: nothing beside the copy judges it.
    synthetic.directory.mkdir()
    (synthetic.directory / "workshop.toml").write_text('name = "out"\n', "utf-8")
    assert read_package_contract(synthetic) == {"name": "out"}
    # A package at the root has the root's contract, judged as one.
    at_root = Package(directory=root, path=".", name="acme", depends=())
    assert read_package_contract(at_root) == read_contract(root)
    # Missing root workshop.toml MUST still raise FileNotFoundError.
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(FileNotFoundError):
        read_contract(empty)
    with pytest.raises(FileNotFoundError):
        load_contract_unjudged(empty / "workshop.toml")


def test_roster_default_dev_extras_and_package_facts_from_native_manifest(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    root = _write_root(tmp_path / "ws", ("python",))
    _write_py_pkg(
        root,
        "packages/a-test",
        "acme-a-test",
        description="Has test extra",
        extras={"test": ["pytest>=8"]},
    )
    _write_py_pkg(
        root,
        "packages/b-dev",
        "acme-b-dev",
        description="Has dev extra",
        extras={"dev": ["ruff>=0.9"]},
    )
    _write_py_pkg(
        root,
        "packages/c-both",
        "acme-c-both",
        description="Has both extras",
        extras={"dev": ["ruff>=0.9"], "test": ["pytest>=8"], "other": ["x"]},
    )
    override_dir = _write_py_pkg(
        root,
        "packages/d-override",
        "acme-d-override",
        description="Explicit empty override",
        extras={"test": ["pytest>=8"]},
    )
    (override_dir / "workshop.toml").write_text("dev-extras = []\n", encoding="utf-8")
    entries = {entry["name"]: entry["dev"] for entry in roster(root)}
    assert entries == {
        "acme-a-test": "acme-a-test[test]",
        "acme-b-dev": "acme-b-dev[dev]",
        "acme-c-both": "acme-c-both[test,dev]",
        "acme-d-override": "acme-d-override",
    }
    facts = package_facts(root, root / "packages" / "a-test")
    assert facts["package_name"] == "acme-a-test"
    assert facts["package_description"] == "Has test extra"


def test_sync_leftover_sweep_and_contractless_ci_balance_and_edges(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python")
    root = _write_root(tmp_path / "ws", ("python",))
    alpha_dir = _write_py_pkg(
        root, "packages/alpha", "acme-alpha", description="Alpha package"
    )
    beta_dir = _write_py_pkg(
        root, "packages/beta", "acme-beta", description="Beta package"
    )
    _init_git(root)
    # Leftover sweep leaves contractless packages untouched.
    assert sweep_residue(root) == []
    assert alpha_dir.is_dir() and beta_dir.is_dir()
    # Applying project files succeeds on contractless workspace.
    apply_project(root)
    pyproject_text = (root / "pyproject.toml").read_text("utf-8")
    assert "acme-alpha" in pyproject_text
    assert "acme-beta" in pyproject_text

    # Empty contract helper semantics.
    assert is_empty_contract_toml("") is True
    assert is_empty_contract_toml("# just a comment\n\n[tests]\n") is True
    assert is_empty_contract_toml('[tests]\nselection = "on"\n') is False

    # Mutating scalar creates on demand and unlinks when last key cleared.
    contract_path = alpha_dir / "workshop.toml"
    assert not contract_path.exists()
    assert rewrite_package_scalar(contract_path, "tests", "selection", None) is False
    assert not contract_path.exists()
    assert rewrite_package_scalar(contract_path, "tests", "selection", '"on"') is True
    assert tomllib.loads(contract_path.read_text("utf-8")) == {
        "tests": {"selection": "on"}
    }
    # Removing the last key deletes the file.
    assert rewrite_package_scalar(contract_path, "tests", "selection", None) is False
    assert not contract_path.exists()

    # _apply_selection_plan creates and unlinks cleanly.
    _apply_selection_plan(
        root,
        root_value=None,
        enable_paths=("packages/alpha",),
        clear_paths=(),
    )
    assert tomllib.loads(contract_path.read_text("utf-8"))["tests"]["selection"] == "on"
    _apply_selection_plan(
        root,
        root_value=None,
        enable_paths=(),
        clear_paths=("packages/alpha",),
    )
    assert not contract_path.exists()
    # selection_proposal handles contractless members cleanly (no FileNotFoundError).
    assert selection_proposal(root, [], affected_enabled=True, measures=()) is None

    # declare_edge (tool kind) creates on demand; remove_edge unlinks when empty.
    alpha_pkg, beta_pkg = discover_packages(root)
    assert declare_edge(alpha_pkg, beta_pkg, kind="tool", floor="0.1.0") == [
        "workshop.toml"
    ]
    assert contract_path.is_file()
    assert "packages/beta" in contract_path.read_text("utf-8")
    assert remove_edge(alpha_pkg, "packages/beta", kind="tool") == ["workshop.toml"]
    assert not contract_path.exists()
    assert remove_edge(alpha_pkg, "packages/beta", kind="tool") == []
    # write_or_unlink_package_contract preserves non-empty text.
    assert write_or_unlink_package_contract(contract_path, "[coverage]\nfloor = 90\n")
    assert contract_path.is_file()
    assert write_or_unlink_package_contract(contract_path, "# empty\n") is False
    assert not contract_path.exists()


def test_new_package_presets_update_root_and_omit_empty_contracts(
    tmp_path: Path,
) -> None:
    skip_unless_installed(
        "python",
        "rust",
        "conan",
        "cmake",
        "cpp",
        "maturin",
    )
    root = _write_root(tmp_path / "ws", ())
    # 1. python-library from empty root extensions: updates root, omits contract.
    render_member(root, "py-lib", "python-library")
    assert not (root / "packages" / "py-lib" / "workshop.toml").exists()
    root_exts = tomllib.loads((root / "workshop.toml").read_text("utf-8"))["workspace"][
        "extensions"
    ]
    assert "python" in root_exts

    # 2. rust-library, rust-binary, rust-c-library: zero member workshop.toml.
    render_member(root, "rs-lib", "rust-library")
    render_member(root, "rs-bin", "rust-binary")
    render_member(root, "rs-ffi", "rust-c-library")
    for name in ("rs-lib", "rs-bin", "rs-ffi"):
        assert not (root / "packages" / name / "workshop.toml").exists()
    root_exts = tomllib.loads((root / "workshop.toml").read_text("utf-8"))["workspace"][
        "extensions"
    ]
    assert "rust" in root_exts
    assert "conan" in root_exts

    # 3. maturin-module: writes ONLY [maturin] wheel-platforms.
    render_member(root, "mat-mod", "maturin-module")
    mat_contract = root / "packages" / "mat-mod" / "workshop.toml"
    assert mat_contract.is_file()
    mat_data = tomllib.loads(mat_contract.read_text("utf-8"))
    assert set(mat_data) == {"maturin"}
    assert "wheel-platforms" in mat_data["maturin"]
    root_exts = tomllib.loads((root / "workshop.toml").read_text("utf-8"))["workspace"][
        "extensions"
    ]
    assert "maturin" in root_exts

    # 4. cmake-package (manifestless): writes name + description, NO extensions.
    render_member(root, "cmake-only", "cmake-package")
    cmake_contract = root / "packages" / "cmake-only" / "workshop.toml"
    assert cmake_contract.is_file()
    cmake_data = tomllib.loads(cmake_contract.read_text("utf-8"))
    assert "extensions" not in cmake_data
    assert cmake_data["name"]
    assert cmake_data["description"]

    # Zero identity/extension problems across all newly scaffolded packages.
    packages = discover_packages(root)
    assert package_identity_problems(root, packages) == []


def test_materialise_test_env_translates_env_error_to_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import Failed
    from livery.toolroom import Catalogue, Env, EnvError
    from livery.workshop import _tools
    from livery.workshop.testing import materialise_test_env

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "workshop.toml").write_text('[workspace]\nname = "acme"\n', encoding="utf-8")
    (src / "toolroom.lock").write_text("schema = 1\n", encoding="utf-8")
    monkeypatch.setattr(_tools, "current_lock", lambda _root: object())
    monkeypatch.setattr(_tools, "tool_receipts", lambda _root: {})
    monkeypatch.setattr(
        Catalogue, "from_table", classmethod(lambda *_a, **_kw: object())
    )

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise EnvError("store unavailable offline", code="supply_failed")

    monkeypatch.setattr(Env, "create", _boom)
    with pytest.raises(Failed, match="store unavailable offline"):
        materialise_test_env(dst, src, ("fake-tool",), offline=True)
