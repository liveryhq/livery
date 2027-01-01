"""Small workspaces for the sparse-checkout tests."""

from __future__ import annotations

from pathlib import Path

from livery import git

WORKSPACE_TOML = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
    'extensions = ["python"]\n'
)


def init_git(root: Path) -> None:
    """Initialize a clean git repo with local test identity and commit."""
    git.run(root, "init", "-b", "main")
    with (root / ".git" / "config").open("a", encoding="utf-8") as cfg:
        cfg.write(
            "[user]\n\tname = Test User\n\temail = test@acme.test\n"
            "[commit]\n\tgpgsign = false\n"
        )
    git.commit_all(root, "initial")


def write_simple_pkg(
    root: Path,
    rel_path: str,
    dist_name: str,
    *,
    depends: tuple[str, ...] = (),
    with_pyproject: bool = False,
    dep_dists: tuple[str, ...] = (),
) -> Path:
    """Create a minimal package under *root/rel_path*."""
    directory = root / rel_path
    mod = dist_name.replace("-", "_")
    (directory / "src" / mod).mkdir(parents=True, exist_ok=True)
    (directory / "tests").mkdir(parents=True, exist_ok=True)
    imports = "\n".join(f"import {d.replace('-', '_')}" for d in dep_dists)
    val_expr = " + ".join(["1", *(f"{d.replace('-', '_')}.VALUE" for d in dep_dists)])
    (directory / "src" / mod / "__init__.py").write_text(
        f"{imports}\nVALUE: int = {val_expr}\n", encoding="utf-8"
    )
    (directory / "tests" / f"test_{mod}.py").write_text(
        f"from {mod} import VALUE\n\n"
        f"def test_{mod}_value() -> None:\n"
        "    assert VALUE >= 1\n",
        encoding="utf-8",
    )
    edge_kind = "runtime" if with_pyproject else "tool"
    dep_blocks = "".join(
        f'\n[[depends]]\npath = "{dep}"\nkind = "{edge_kind}"\nfloor = "0.1.0"\n'
        for dep in depends
    )
    (directory / "workshop.toml").write_text(
        f'name = "{dist_name}"\n{dep_blocks}',
        encoding="utf-8",
    )
    if with_pyproject:
        deps_toml = ", ".join(f'"{d}>=0.1.0"' for d in dep_dists)
        (directory / "pyproject.toml").write_text(
            "[build-system]\n"
            'requires = ["uv_build>=0.11,<0.14"]\n'
            'build-backend = "uv_build"\n\n'
            "[project]\n"
            f'name = "{dist_name}"\n'
            'version = "0.1.0"\n'
            'requires-python = ">=3.11"\n'
            f"dependencies = [{deps_toml}]\n\n"
            "[tool.uv.build-backend]\n"
            f'module-name = "{mod}"\n',
            encoding="utf-8",
        )
    return directory


def write_root_pyproject(root: Path, members: list[tuple[str, str]]) -> None:
    """Write a virtual-root pyproject.toml listing *members* as ``(path, dist)``."""
    member_lines = "".join(f'    "{path}",\n' for path, _ in members)
    source_lines = "".join(f"{dist} = {{ workspace = true }}\n" for _, dist in members)
    dev_lines = "".join(f'    "{dist}",\n' for _, dist in members)
    (root / "pyproject.toml").write_text(
        "[project]\n"
        'name = "acme"\n'
        'version = "0.0.1"\n'
        'readme = "README.md"\n'
        'license-files = ["LICENSE"]\n'
        'requires-python = ">=3.11"\n\n'
        "[tool.uv]\n"
        "package = false\n"
        'default-groups = ["dev"]\n\n'
        "[tool.uv.workspace]\n"
        f"members = [\n{member_lines}]\n\n"
        "[tool.uv.sources]\n"
        f"{source_lines}\n"
        "[dependency-groups]\n"
        f"dev = [\n{dev_lines}]\n",
        encoding="utf-8",
    )
