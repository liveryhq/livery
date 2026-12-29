"""The CI render, byte for byte, of three workspaces on every forge.

A workspace with a nanobind member renders every workflow file on
GitHub, Gitea and GitLab, a workspace with none renders its release,
and a workspace that lists ruff alone renders every workflow file with
no coverage entry at any point; each file is compared with its golden
under ``fixtures/``. The render reads the builtin points, and for the
native workspace the jobs nanobind's declaration adds, as the mount
adds them for a workspace whose packages hold nanobind, with the
runner named ``fm``:
the jobs an earlier mount in the worker contributed and the name a
host started the runner under are no part of a golden, so a golden is
the same bytes on every host. A render that moves fails here until
its golden moves with it, in the same change.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

import livery.footman as footman
from livery.workshop._ci_generate import generate
from workshop_docs_declared import jobs_restored
from workshop_goldens import FIXTURES, match

# The wheels job is nanobind's, added as the mount adds it.
from workshop_nanobind_declared import nanobind_jobs  # noqa: F401

FORGES = ("github", "gitea", "gitlab")

#: A nanobind member that lists nothing and names the runners its
#: wheels build on, beside a C++ library that lists cmake and conan.
NATIVE = {
    "native": (
        'name = "acme-native"\n\n'
        "[nanobind]\n"
        'wheel-platforms = ["ubuntu-latest", "macos-latest"]\n'
    ),
    "lib": 'name = "acme-lib"\n',
}

#: One python member, whose one wheel installs everywhere.
PURE = {"pure": 'name = "acme-pure"\n'}


@pytest.fixture(autouse=True)
def builtin_points(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Render the builtin points alone, under the runner name ``fm``."""
    from livery.workshop import _triggers

    monkeypatch.setattr(footman, "prog", lambda: "fm")
    with jobs_restored():
        _triggers.restore(_triggers.snapshot(initial=True))
        yield


def _workspace(
    root: Path, forge: str, members: dict[str, str], extensions: str = ""
) -> Path:
    """A workspace at *root* on *forge* with *members*, each directory to its contract.

    The check runners are not the wheel platforms, so a golden shows
    which of the two each job fans out to. *extensions* is the list's
    entries, spelled as the contract spells them.
    """
    root.mkdir()
    (root / "workshop.toml").write_text(
        f"[workspace]\nextensions = [{extensions}]\n\n[forge]\n"
        f'kind = "{forge}"\nowner = "acme"\n\n[ci]\n'
        'runners = ["ubuntu-latest", "windows-latest"]\n'
        'python-versions = ["3.13", "3.14"]\n'
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "acme"\nrequires-python = ">=3.11"\n'
    )
    for directory, contract in members.items():
        member = root / "packages" / directory
        (member / "src").mkdir(parents=True)
        (member / "workshop.toml").write_text(contract)
        (member / "pyproject.toml").write_text(
            f'[project]\nname = "acme-{directory}"\n'
        )
    return root


def _workflows(root: Path) -> dict[str, str]:
    """Each workflow file the render writes for *root*, by its file name."""
    return {
        Path(path).name: text
        for path, text in generate(root).items()
        if path == ".gitlab-ci.yml"
        or path.startswith((".github/workflows/", ".gitea/workflows/"))
    }


@pytest.mark.parametrize("forge", FORGES)
def test_a_pure_workspace_releases_through_the_publish_job_alone(
    tmp_path: Path, forge: str
) -> None:
    # No package holds nanobind, so the mount adds no wheels job and the
    # publish job collects nothing.
    root = _workspace(tmp_path / "workspace", forge, PURE)
    # GitLab's one document carries the release's jobs beside every other.
    name = ".gitlab-ci.yml" if forge == "gitlab" else "release.yml"
    rendered = {name: _workflows(root)[name]}
    match(rendered, FIXTURES / "release-pure" / forge, tmp_path / "render")


@pytest.mark.usefixtures("nanobind_jobs")
@pytest.mark.parametrize("forge", FORGES)
def test_a_native_workspace_renders_every_workflow_as_its_golden(
    tmp_path: Path, forge: str
) -> None:
    root = _workspace(
        tmp_path / "workspace", forge, NATIVE, '"cmake", "conan", "nanobind"'
    )
    native = root / "packages" / "native"
    (native / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["scikit-build-core>=0.10", "nanobind>=2.5"]\n'
        'build-backend = "scikit_build_core.build"\n\n'
        '[project]\nname = "acme-native"\n'
    )
    (native / "CMakeLists.txt").write_text("project(native)\n")
    lib = root / "packages" / "lib"
    (lib / "pyproject.toml").unlink()
    (lib / "CMakeLists.txt").write_text("project(lib)\n")
    (lib / "conanfile.py").write_text(
        'from conan import ConanFile\nclass Lib(ConanFile):\n    name = "acme-lib"\n'
    )
    match(_workflows(root), FIXTURES / "release-native" / forge, tmp_path / "render")


@pytest.mark.parametrize("forge", FORGES)
def test_a_workspace_listing_ruff_alone_renders_no_coverage_entry(
    tmp_path: Path, forge: str
) -> None:
    # The ruff extension is a distribution of its own: a run of this
    # wheel alone has none, and the test skips.
    pytest.importorskip("livery.extensions.ruff")
    from livery.workshop import _triggers
    from livery.workshop._extensions import declaration, register_jobs

    root = _workspace(tmp_path / "workspace", forge, PURE, '"ruff"')
    # The mount adds the jobs of what the workspace lists: ruff alone.
    found = declaration("ruff")
    assert found is not None
    register_jobs("ruff", found.additions.jobs)
    for point in _triggers.trigger_by_name(root):
        for job in _triggers.jobs_of(root, point):
            tasks = [entry.task for entry in _triggers.entries_for(root, point, job)]
            assert not [task for task in tasks if task.startswith("coverage.")]
    rendered = _workflows(root)
    assert not [name for name, text in rendered.items() if "coverage." in text]
    match(rendered, FIXTURES / "ruff-alone" / forge, tmp_path / "render")


@pytest.mark.usefixtures("nanobind_jobs")
@pytest.mark.parametrize("forge", FORGES)
def test_mixed_workspace_gates_auxiliary_wheel_jobs(tmp_path: Path, forge: str) -> None:
    import re
    import subprocess
    import textwrap

    from livery.workshop._ci_generate import release_plan_job_outputs

    mixed = {
        "native": (
            'name = "acme-native"\n\n'
            "[nanobind]\n"
            'wheel-platforms = ["ubuntu-latest", "macos-latest"]\n'
        ),
        "pure": 'name = "acme-pure"\n',
    }
    root = _workspace(
        tmp_path / "workspace", forge, mixed, '"cmake", "conan", "nanobind"'
    )
    native = root / "packages" / "native"
    (native / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["scikit-build-core>=0.10", "nanobind>=2.5"]\n'
        'build-backend = "scikit_build_core.build"\n\n'
        '[project]\nname = "acme-native"\n'
    )
    (native / "CMakeLists.txt").write_text("project(native)\n")
    rendered = _workflows(root)
    assert release_plan_job_outputs(
        '{"members":[{"dir":"packages/pure","version":"0.1.0"}]}',
        {"run_wheels": ("native", "packages/native")},
    ) == {"run_wheels": False}
    assert release_plan_job_outputs(
        '{"members":[{"dir":"native","version":"0.1.0"}]}',
        {"run_wheels": ("native", "packages/native")},
    ) == {"run_wheels": True}
    assert release_plan_job_outputs(
        "not json",
        {"run_wheels": ("native", "packages/native")},
    ) == {"run_wheels": False}
    assert release_plan_job_outputs("", {"run_wheels": ("native",)}) == {
        "run_wheels": False
    }
    assert release_plan_job_outputs("[]", {"run_wheels": ("native",)}) == {
        "run_wheels": False
    }
    assert release_plan_job_outputs(
        '{"members": "bad"}', {"run_wheels": ("native",)}
    ) == {"run_wheels": False}
    assert release_plan_job_outputs(
        '{"members": [123, {}, {"dir": "native"}]}',
        {"run_wheels": ("", "native")},
    ) == {"run_wheels": True}

    if forge == "gitlab":
        gitlab = rendered[".gitlab-ci.yml"]
        assert "needs: [build, wheels]" in gitlab
        assert "Plan release jobs" not in gitlab
        return

    yml = rendered["release.yml"]
    assert "  plan:\n" in yml
    assert "Plan release jobs" in yml
    assert "run_wheels: ${{ steps.plan.outputs.run_wheels }}" in yml
    assert "if: needs.plan.outputs.run_wheels == 'true'" in yml
    assert "needs: plan" in yml
    assert (
        "if: always() && needs.build.result == 'success' &&"
        " (needs.wheels.result == 'success' || needs.wheels.result == 'skipped')"
    ) in yml
    if forge == "github":
        assert (
            "if: always() && needs.build.result == 'success' &&"
            " needs.publish.result == 'success' &&"
            " needs.publish.outputs.pending_receipts == 'true'"
        ) in yml

    match_script = re.search(
        r"(python3 - <<'PY' >> \"\$GITHUB_OUTPUT\"\n.*?PY)", yml, re.S
    )
    assert match_script is not None
    raw_lines = match_script.group(1).splitlines()
    body = textwrap.dedent("\n".join(raw_lines[1:])).splitlines()
    script = "\n".join([raw_lines[0], *body])

    repo = tmp_path / "git-repo"
    repo.mkdir()
    out_file = tmp_path / "gh_output"

    def _run_git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    _run_git("init", "-b", "main")
    _run_git("config", "user.email", "t@livery.local")
    _run_git("config", "user.name", "Test")
    manifests = repo / ".release-manifests"
    manifests.mkdir()

    def _eval_plan() -> str:
        out_file.write_text("", encoding="utf-8")
        subprocess.run(
            ["bash", "-c", script],
            cwd=repo,
            check=True,
            capture_output=True,
            env={
                "GITHUB_OUTPUT": str(out_file),
                "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
            },
        )
        return out_file.read_text(encoding="utf-8").strip()

    # (d) No manifest on commit.
    (repo / "README.md").write_text("seed\n")
    _run_git("add", ".")
    _run_git("commit", "-m", "chore: seed")
    assert _eval_plan() == "run_wheels=false"

    # (a) .release-manifests/pure.json -> false.
    (manifests / "pure.json").write_text(
        '{"members":[{"dir":"packages/pure","version":"0.1.0"}]}'
    )
    _run_git("add", ".")
    _run_git("commit", "-m", "chore(release): pure")
    assert _eval_plan() == "run_wheels=false"

    # (b) .release-manifests/native.json -> true.
    (manifests / "native.json").write_text(
        '{"members":[{"dir":"packages/native","version":"0.1.0"}]}'
    )
    _run_git("add", ".")
    _run_git("commit", "-m", "chore(release): native")
    assert _eval_plan() == "run_wheels=true"

    # (c) Release-Manifest trailer -> true.
    (repo / "note.txt").write_text("trailer\n")
    _run_git("add", ".")
    trailer = (
        "chore(release): trailer\n\n"
        'Release-Manifest: {"members":[{"dir":"native","version":"0.2.0"}]}'
    )
    _run_git("commit", "-m", trailer)
    assert _eval_plan() == "run_wheels=true"
