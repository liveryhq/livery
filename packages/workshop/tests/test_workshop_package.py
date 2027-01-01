"""The package skeleton holds together."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

import livery.forge as forge_module
import livery.workshop as workshop_module
import livery.workshop_sdk as sdk_module


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    # Against the installed metadata, never a literal: the release
    # train stamps the version, and a spelled copy here would need a
    # hand edit every release.
    assert workshop_module.__version__ == version("livery-workshop")


def test_the_namespace_is_shared_and_stays_pep420() -> None:
    # Both distributions serve one namespace; an __init__.py at
    # livery/ in either wheel would break the other.
    import livery

    assert forge_module.__name__ == "livery.forge"
    assert workshop_module.__name__ == "livery.workshop"
    assert getattr(livery, "__file__", None) is None


def test_the_workshop_wheel_ships_the_base_alone(tmp_path: Path) -> None:
    import tomllib
    import zipfile
    from importlib.metadata import distribution

    import livery.tools as tools

    # It declares no extension: every extension ships in a distribution
    # of its own, and the wheel's one footman plugin is the base's.
    entries = distribution("livery-workshop").entry_points
    assert [entry for entry in entries if entry.group == "workshop.extensions"] == []
    plugins = [entry.name for entry in entries if entry.group == "footman.tasks"]
    assert plugins == ["livery.workshop"]
    # What an extension that left needed goes with it: griffelib, which
    # the API reference's check reads sources with, and Pygments and its
    # stubs, which the coverage pages highlight with, are none of the
    # wheel's requirements, in any extra.
    required = distribution("livery-workshop").requires or []
    assert [
        line for line in required if "griffelib" in line or "pygments" in line
    ] == []
    # The build ships the base and its PEP 420 namespace test guard.
    member = Path(__file__).resolve().parents[1]
    project = tomllib.loads((member / "pyproject.toml").read_text("utf-8"))
    backend = project["tool"]["uv"]["build-backend"]
    assert backend == {
        "module-name": ["livery.workshop", "livery.workshop_guard"],
        "namespace": True,
    }
    # The wheel the build writes holds livery/workshop/, livery/workshop_guard/,
    # and its metadata, and nothing else.
    built = tools.uv.opts(cwd=member, nofail=True, recorded=False)(
        "build", "--wheel", "--out-dir", str(tmp_path)
    )
    assert built.code == 0, built.stdout + built.stderr
    (wheel,) = tmp_path.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        roots = {
            "/".join(entry.filename.split("/")[:2])
            for entry in archive.infolist()
            if not entry.is_dir() and ".dist-info/" not in entry.filename
        }
    assert roots == {"livery/workshop", "livery/workshop_guard"}
    with zipfile.ZipFile(wheel) as archive:
        files = {entry.filename for entry in archive.infolist()}
    for extracted in (
        "livery/workshop/_e2e.py",
        "livery/workshop/_e2e_rows.py",
        "livery/workshop/_devenv.py",
        "livery/workshop/_scale.py",
        "livery/workshop/_submit.py",
        "livery/workshop/_start.py",
        "livery/workshop/_release_driver.py",
    ):
        assert extracted not in files, f"{extracted} must not ship in livery-workshop"


def test_the_surface_is_declared() -> None:
    assert workshop_module.__all__ == sorted(
        workshop_module.__all__,
        key=lambda n: (
            0
            if n.isupper()
            else (1 if n[0].isupper() else (2 if n.startswith("__") else 3)),
            n,
        ),
    )
    assert "CHANGE_SEND" not in workshop_module.__all__
    assert "SYNC_BRANCH_HOOK" not in workshop_module.__all__
    assert "send_change" not in workshop_module.__all__
    assert "follow" in workshop_module.__all__
    assert "main_check_policy" in workshop_module.__all__
    assert "trigger_runs" not in workshop_module.__all__
    assert "POINT_VARIABLE" not in workshop_module.__all__
    assert "point_runs" not in workshop_module.__all__
    assert "RELEASE_MANIFEST" not in workshop_module.__all__
    assert "MANIFESTS_DIR" in workshop_module.__all__
    assert "release_manifest_path" in workshop_module.__all__
    assert "start_context" not in workshop_module.__all__
    assert "submit_body_context" not in workshop_module.__all__
    for name in workshop_module.__all__:
        assert getattr(workshop_module, name) is not None


#: The names an extension that runs python and judges its sources reads
#: of the SDK. Neither the SDK nor the workshop depends on pytest, so none
#: of them may need it.
PYTHON_READS = (
    "Neighbours",
    "ReferencedName",
    "SourceReferences",
    "graph_changed",
    "is_example",
    "neighbours",
    "scripts_dir",
    "venv_python",
)

#: A fresh interpreter's preamble: every import of pytest fails, and
#: what the interpreter's start-up loaded of it is forgotten first.
_WITHOUT_PYTEST = """\
import importlib.abc, sys

BLOCKED = ("pytest", "_pytest")


class Blocked(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] in BLOCKED:
            raise ImportError(f"{name} is blocked")
        return None


for loaded in [m for m in sys.modules if m.partition(".")[0] in BLOCKED]:
    del sys.modules[loaded]
sys.meta_path.insert(0, Blocked())
"""


def _without_pytest(body: str) -> subprocess.CompletedProcess[str]:
    """Run *body* in a fresh interpreter in which importing pytest fails."""
    return subprocess.run(
        [sys.executable, "-c", _WITHOUT_PYTEST + body],
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_names_python_reads_need_no_pytest() -> None:
    # The block bites first: importing pytest fails in that interpreter,
    # so any workshop API that touches pytest would fail there.
    refused = _without_pytest("import pytest\n")
    assert refused.returncode != 0
    assert "ImportError: pytest is blocked" in refused.stderr
    found = _without_pytest(
        "import livery.workshop\n"
        "import livery.workshop_sdk as sdk\n"
        f"for name in {PYTHON_READS!r}:\n"
        "    getattr(sdk, name)\n"
        "print(sorted(m for m in sys.modules if m.partition('.')[0] in BLOCKED))\n"
    )
    assert found.returncode == 0, found.stderr
    assert found.stdout == "[]\n"
    assert set(PYTHON_READS) <= set(sdk_module.__all__)


#: What the pytest extension's plugins read of the SDK.
PLUGINS_READ = (
    "is_example",
    "package_directories",
)


def test_the_workshop_ships_no_pytest_plugins_or_pytest_imports() -> None:
    import tomllib
    from importlib.metadata import entry_points

    member = Path(__file__).resolve().parents[1]
    project = tomllib.loads((member / "pyproject.toml").read_text(encoding="utf-8"))
    ep_table = project.get("project", {}).get("entry-points", {})
    assert "pytest11" not in ep_table
    workshop_pytest11 = [
        ep
        for ep in entry_points(group="pytest11")
        if ep.value == "livery.workshop" or ep.value.startswith("livery.workshop.")
    ]
    assert workshop_pytest11 == []

    source_dir = Path(workshop_module.__file__).parent
    for py_file in sorted(source_dir.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        # An import names its module on the line of its keyword, so a file
        # with no such line needs no parse.
        if not re.search(r"\b(?:import|from)\b.*\bpytest\b", text):
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "pytest" and not alias.name.startswith(
                        "pytest."
                    ), (py_file, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module != "pytest" and not node.module.startswith(
                    "pytest."
                ), (py_file, node.module)
    assert set(PLUGINS_READ) <= set(sdk_module.__all__)


def test_cycle_breaking_imports_stay_absent() -> None:
    source_dir = Path(workshop_module.__file__).parent

    def _runtime_imported_modules(filename: str) -> set[str]:
        tree = ast.parse((source_dir / filename).read_text(encoding="utf-8"))
        found: set[str] = set()

        def _walk(stmts: list[ast.stmt]) -> None:
            for node in stmts:
                if (
                    isinstance(node, ast.If)
                    and isinstance(node.test, ast.Name)
                    and node.test.id == "TYPE_CHECKING"
                ):
                    continue
                if isinstance(node, ast.Import):
                    found.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    found.add(node.module)
                else:
                    for field in ("body", "orelse", "finalbody"):
                        children = getattr(node, field, None)
                        if isinstance(children, list):
                            _walk([c for c in children if isinstance(c, ast.stmt)])
                    for handler in getattr(node, "handlers", ()):
                        _walk(handler.body)

        _walk(tree.body)
        return found

    assert "livery.workshop._tool_tasks" not in _runtime_imported_modules(
        "_templates.py"
    )
    assert "livery.workshop._registries" not in _runtime_imported_modules(
        "_lifecycle.py"
    )


def test_the_names_the_pytest_plugins_read_need_no_pytest() -> None:
    # The workshop reads them outside a test run too: the gate job keys
    # its timing rows by a test's package, and a verb reads its point.
    found = _without_pytest(
        "import livery.workshop_sdk as sdk\n"
        f"for name in {PLUGINS_READ!r}:\n"
        "    getattr(sdk, name)\n"
        "from livery.workshop import _metrics\n"
        "print(_metrics._package_of('packages/extensions/ruff/tests/test_x.py::t'))\n"
        "print(sorted(m for m in sys.modules if m.partition('.')[0] in BLOCKED))\n"
    )
    assert found.returncode == 0, found.stderr
    assert found.stdout == "extensions/ruff\n[]\n"


def test_the_workshop_serves_no_nav_block_helper() -> None:
    # A generator writes its nav block as data, the file the docs
    # extension reads; the workshop serves no code for it.
    with pytest.raises(AttributeError, match="rewrite_nav_block"):
        workshop_module.rewrite_nav_block  # noqa: B018  # pyright: ignore[reportAttributeAccessIssue]


def test_the_api_serves_its_testing_kit_on_first_use_and_refuses_an_unknown_name() -> (
    None
):
    import importlib

    assert workshop_module.testing is importlib.import_module("livery.workshop.testing")
    with pytest.raises(AttributeError, match="has no attribute 'nothing_here'"):
        workshop_module.nothing_here  # noqa: B018  # pyright: ignore[reportAttributeAccessIssue]
