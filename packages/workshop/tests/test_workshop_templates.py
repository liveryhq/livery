"""The render gate: byte-honest, drift-naming, namespace-clean.

The monorepo's own render is judged by the gate's `drift.check` on every
leg, never here: a second render of the whole workspace per leg bought
nothing but time.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.workshop._templates import (
    apply_project,
    project_drift,
)
from workshop_composed import IDENTITY, compose_into, seed_into

# The site's and pages' jobs are their extensions', added as the mount adds them.
from workshop_docs_declared import docs_jobs, pages_jobs  # noqa: F401
from workshop_installed import skip_unless_installed
from workshop_seeds import Seeds, _seed_home, seed_copier  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]


def _sample_project_facts() -> dict[str, object]:
    """Static project facts so template tests do not scan the monorepo root."""
    return {
        "project_name": "livery",
        "project_description": "The livery monorepo (virtual root).",
        "author_name": "Acme Author",
        "author_email": "author@acme.example",
        "copyright_year": "2026",
        "namespace_package": "livery",
        "packages": [],
    }


def _template_instance(tmp_path: Path) -> Path:
    """A scratch workspace with this repository's identity."""
    (tmp_path / "workshop.toml").write_text(
        "[workspace]\n" + IDENTITY + "extensions = []\n"
        "\n"
        "[forge]\n"
        'kind = "github"\n'
        'owner = "owner"\n'
        "\n"
        "[ci]\n"
        'runners = ["ubuntu-latest"]\n'
        'required-context = "gate"\n'
    )
    return tmp_path


def _contract_root(
    tmp_path: Path,
    kind: str,
    *,
    url: str = "",
    runners: list[str] | None = None,
    floor: str = "3.11",
) -> Path:
    """A scratch workspace whose contract carries the CI facts."""
    root = tmp_path / f"contract-{kind}"
    root.mkdir(exist_ok=True)
    lines = [
        "[workspace]",
        "extensions = []",
        "",
        "[forge]",
        f'kind = "{kind}"',
        'owner = "owner"',
    ]
    if url:
        lines.append(f'url = "{url}"')
    labels = ", ".join(f'"{label}"' for label in (runners or ["ubuntu-latest"]))
    lines += ["", "[ci]", f"runners = [{labels}]", 'required-context = "gate"']
    (root / "workshop.toml").write_text("\n".join(lines) + "\n")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "scratch"\nrequires-python = ">={floor}"\n'
    )
    return root


def test_a_members_seeds_are_never_judged(tmp_path: Path) -> None:
    # The seeds must NOT be judged: a package writes its own README
    # and changelog the moment it is born, and reporting those as
    # drift would ask a living package to revert to its stub.
    root = _template_instance(tmp_path)
    apply_project(root)
    package = root / "packages" / "thing"
    package.mkdir(parents=True)
    (package / "workshop.toml").write_text('name = "livery-thing"\n')
    (package / "pyproject.toml").write_text('[project]\nname = "livery-thing"\n')
    from livery.workshop._shipped_files import deliver, shipped_drift

    deliver(root)
    assert shipped_drift(root) == []
    assert deliver(root) == []  # idempotent
    # A README and a history the package's authors wrote are not the
    # base's to keep.
    (package / "README.md").write_text("# thing\n\nWritten by its authors.\n")
    (package / "CHANGELOG.md").write_text("# Changelog\n\n## [0.1.0]\n\n- Born.\n")
    assert shipped_drift(root) == []


def test_apply_settles_and_drift_names_the_file(tmp_path: Path) -> None:
    root = _template_instance(tmp_path)
    changed = apply_project(root)
    assert "pyproject.toml" in changed
    # The contract is a birth-time seed: no render owns it.
    assert "workshop.toml" not in changed
    assert project_drift(root) == []
    assert apply_project(root) == []  # idempotent: a clean tree changes nothing
    from livery.workshop._shipped_files import shipped_drift

    (root / "tasks.py").write_text("# doctored\n")
    # The composed tasks.py, doctored, is the engine's drift.
    assert (
        "tasks.py: differs from what livery.workshop:tasks.py render"
        in shipped_drift(root)
    )


def _composed(tmp_path: Path, name: str, extensions: tuple[str, ...] = ()) -> str:
    """*name* as the engine composes it into a workspace listing *extensions*."""
    from livery.workshop._shipped_files import outputs

    workspace = tmp_path / "composed"
    workspace.mkdir(exist_ok=True)
    listed = ", ".join(f'"{extension}"' for extension in extensions)
    # A listed extension's templates read the project's identity, which
    # a named workspace has.
    named = 'name = "composed"\n' if extensions else ""
    (workspace / "workshop.toml").write_text(
        f"[workspace]\n{named}extensions = [{listed}]\n"
    )
    (output,) = [o for o in outputs(workspace) if o.path == name]
    return output.body.decode()


def _render_kind(tmp_path: Path, forge_kind: str, **extra: object) -> Path:
    destination = tmp_path / forge_kind
    answers = _sample_project_facts()
    answers.update({"kind": "project", "forge_kind": forge_kind}, **extra)
    answers.update(extra)
    seed_into(destination, "project", answers)
    return compose_into(destination)


def test_each_forge_kind_generates_a_ci_definition_that_lints(
    tmp_path: Path,
) -> None:
    # Contract: generate over template. The workflow files are emitted
    # from the answers, never rendered, so the template must produce
    # none and the emitters must produce valid, gate-carrying YAML for
    # every kind.
    import yaml

    from livery.workshop._ci_generate import generate

    skip_unless_installed("docs")

    github = _render_kind(tmp_path, "github")
    assert not (github / ".github").exists()  # nothing templated remains
    assert not (github / ".gitea").exists()
    assert not (github / ".gitlab-ci.yml").exists()
    files = generate(_contract_root(tmp_path, "github"))
    ci = yaml.safe_load(files[".github/workflows/ci.yml"])
    assert "gate" in ci["jobs"]
    release = yaml.safe_load(files[".github/workflows/release.yml"])
    assert "publish" in release["jobs"]
    # Direct release trigger: fires on .release-manifests/** pushes to main or dispatch.
    trigger = release[True] if True in release else release["on"]
    assert list(trigger) == ["push", "workflow_dispatch"]
    assert trigger["push"]["paths"] == [".release-manifests/**"]

    files = generate(_contract_root(tmp_path, "gitea", url="https://forge.example.com"))
    ci = yaml.safe_load(files[".gitea/workflows/ci.yml"])
    assert "gate" in ci["jobs"]
    release = yaml.safe_load(files[".gitea/workflows/release.yml"])
    assert "publish" in release["jobs"]

    files = generate(_contract_root(tmp_path, "gitlab"))
    pipeline = list(yaml.safe_load_all(files[".gitlab-ci.yml"]))[-1]
    assert "gate" in pipeline and "publish" in pipeline
    assert pipeline["workflow"]["rules"]

    gitea = _render_kind(tmp_path, "gitea", forge_url="https://forge.example.com")
    gitlab = _render_kind(tmp_path, "gitlab")
    for rendered in (github, gitea, gitlab):
        # The contract is a birth-time seed the verb fills, never a
        # rendered file.
        assert not (rendered / "workshop.toml").exists()


def test_a_package_renders_namespace_clean(tmp_path: Path) -> None:
    skip_unless_installed("docs")
    destination = tmp_path / "scratch"
    answers = _sample_project_facts()
    seed_into(
        destination,
        "python-library",
        {
            "package_name": "livery-scratch",
            "package_description": "livery-scratch: a livery workspace package.",
            "namespace_package": "livery",
            "author_name": answers["author_name"],
            "author_email": answers["author_email"],
            "copyright_year": answers["copyright_year"],
            "project_name": answers["project_name"],
        },
    )
    module = destination / "src" / "livery" / "scratch"
    assert (module / "__init__.py").is_file()
    assert (module / "py.typed").is_file()
    assert (destination / "tests" / "test_scratch_package.py").is_file()
    # The namespace stays PEP 420: no livery/__init__.py, ever.
    assert not (destination / "src" / "livery" / "__init__.py").exists()
    assert "livery-scratch" in (destination / "pyproject.toml").read_text()


def test_the_emitters_call_the_running_brand(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import re

    import livery.footman as footman
    from livery.workshop._ci_generate import generate

    monkeypatch.setattr(footman, "prog", lambda: "hse")
    for kind in ("github", "gitea", "gitlab"):
        for path, content in generate(_contract_root(tmp_path, kind)).items():
            # Tier-1 isolated govern.yml invokes
            # `python -I -m livery.workshop._govern_entry` rather than the
            # workspace CLI; all other workflows speak the brand.
            if not path.endswith("/govern.yml"):
                spoken = (
                    "hse check" in content
                    or "hse ci." in content
                    or "hse workflow" in content
                    or "hse sync" in content
                )
                assert spoken, path
            # No emitted word spells fm under a brand: the meter is
            # env-armed, so not even a module spelling remains.
            # The trace's file name is footman's own, fixed under every
            # brand, so it is the one `fm` a branded emission may carry.
            assert re.search(r"\bfm\b(?!-(profile|gate)\.json)", content) is None, path


def test_the_default_brand_emits_fm(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    gate = generate(_contract_root(tmp_path, "github"))[".github/workflows/ci.yml"]
    assert "fm ci.run --trigger=pull-request --job=gate" in gate


def test_a_gate_leg_is_one_verb_and_uploads_no_trace(tmp_path: Path) -> None:
    # A leg's raw profile trace is never uploaded as an artifact; the leg
    # runs one verb and uploads only its ephemeral run-legs bundle (even
    # when red, 1-day retention) for the gate job.
    import yaml

    from livery.workshop._ci_generate import generate

    lanes = (
        ("github", ".github/workflows/ci.yml"),
        ("gitea", ".gitea/workflows/ci.yml"),
    )
    for kind, path in lanes:
        rendered = generate(_contract_root(tmp_path, kind))[path]
        assert "fm-profile.json" not in rendered, kind
        check = yaml.safe_load(rendered)
        steps = check["jobs"]["test"]["steps"]
        spelled = "fm ci.run --trigger=pull-request --job=test"
        gates = [step for step in steps if spelled in step.get("run", "")]
        assert len(gates) == 1, kind
        uploads = [
            step for step in steps if "upload-artifact" in str(step.get("uses", ""))
        ]
        assert len(uploads) == 1, kind
        assert uploads[0]["if"] == "always()", kind
        assert uploads[0]["with"]["path"].strip() == ".workshop/run-legs", kind
        assert uploads[0]["with"]["retention-days"] == 1, kind
        assert steps.index(gates[0]) < steps.index(uploads[0]), kind


def test_the_gitea_shell_is_one_verb_per_job_and_only_event_filters(
    tmp_path: Path,
) -> None:
    # Phase 3's shape on the gitea lane: every job's work is reached
    # through `fm ci.run`, the docs deploy and governance are merge
    # jobs of ci.yml, and #286's census finds only event filters,
    # plus the verdict job's always().
    import yaml

    from livery.workshop._ci_generate import generate

    skip_unless_installed("docs")

    files = generate(_contract_root(tmp_path, "gitea"))
    assert set(files) >= {
        ".gitea/workflows/ci.yml",
        ".gitea/workflows/govern.yml",
        ".gitea/workflows/audit.yml",
        ".gitea/workflows/maintenance.yml",
        ".gitea/workflows/release.yml",
    }
    assert ".gitea/workflows/scheduled.yml" not in files
    # Audit and maintenance replace scheduled.yml with role-named workflows.
    audit = yaml.safe_load(files[".gitea/workflows/audit.yml"])
    assert sorted(audit[True] if True in audit else audit["on"]) == [
        "schedule",
        "workflow_dispatch",
    ]
    assert list(audit["jobs"]) == ["check-head", "suite", "audit-verdict"]
    suite_job = audit["jobs"]["suite"]
    verbs = [
        step["run"] for step in suite_job["steps"] if "ci.run" in step.get("run", "")
    ]
    assert len(verbs) == 1 and "--trigger=audit --job=suite" in verbs[0]
    assert suite_job["steps"][0]["with"]["fetch-depth"] == 0
    assert ".gitea/workflows/governance.yml" not in files
    assert ".gitea/workflows/docs.yml" not in files
    workflow = yaml.safe_load(files[".gitea/workflows/ci.yml"])
    jobs = workflow["jobs"]
    assert list(jobs) == ["test", "gate"]
    check_step = next(s for s in jobs["test"]["steps"] if s.get("name") == "Check")
    assert "fm ci.run --trigger=pull-request --job=test" in check_step["run"]
    assert jobs["gate"]["if"] == "always()"
    assert jobs["gate"]["steps"][0]["with"]["fetch-depth"] == 0
    govern = yaml.safe_load(files[".gitea/workflows/govern.yml"])
    gov_job = govern["jobs"]["govern"]
    assert gov_job["steps"][0]["with"]["fetch-depth"] == 2
    assert any(
        "livery.workshop._govern_entry" in str(s.get("run", ""))
        for s in gov_job["steps"]
    )
    # Direct release trigger fires on .release-manifests/** pushes or workflow_dispatch.
    release = yaml.safe_load(files[".gitea/workflows/release.yml"])
    assert list(release[True] if True in release else release["on"]) == [
        "push",
        "workflow_dispatch",
    ]
    assert "if" not in release["jobs"]["publish"]
    assert "inputs.ref" in files[".gitea/workflows/release.yml"]
    assert "merge_commit_sha" not in files[".gitea/workflows/release.yml"]
    gh_files = generate(_contract_root(tmp_path, "github"))
    gh_release = gh_files[".github/workflows/release.yml"]
    assert "merge_commit_sha" not in gh_release
    assert "pull_request" not in gh_release and "startsWith(" not in gh_release
    assert "inputs.ref" in gh_release
    for step in release["jobs"]["publish"]["steps"]:
        if step.get("uses", "").startswith("actions/checkout"):
            assert "FORGE_TOKEN" in step["with"]["token"]


def test_the_github_shell_is_one_verb_per_job_for_the_gate_point(
    tmp_path: Path,
) -> None:
    import yaml

    from livery.workshop._ci_generate import generate

    skip_unless_installed("docs")

    files = generate(_contract_root(tmp_path, "github"))
    assert set(files) >= {
        ".github/workflows/ci.yml",
        ".github/workflows/govern.yml",
        ".github/workflows/warm-cache.yml",
        ".github/workflows/audit.yml",
        ".github/workflows/maintenance.yml",
        ".github/workflows/release.yml",
    }
    assert ".github/workflows/scheduled.yml" not in files
    assert ".github/workflows/governance.yml" not in files
    assert ".github/workflows/docs.yml" not in files
    workflow = yaml.safe_load(files[".github/workflows/ci.yml"])
    jobs = workflow["jobs"]
    assert list(jobs) == ["test", "gate"]
    audit = yaml.safe_load(files[".github/workflows/audit.yml"])
    assert sorted(audit[True] if True in audit else audit["on"]) == [
        "schedule",
        "workflow_dispatch",
    ]
    assert list(audit["jobs"]) == ["check-head", "suite", "audit-verdict"]
    suite_job = audit["jobs"]["suite"]
    verbs = [
        step["run"] for step in suite_job["steps"] if "ci.run" in step.get("run", "")
    ]
    assert len(verbs) == 1 and "--trigger=audit --job=suite" in verbs[0]
    assert suite_job["steps"][0]["with"]["fetch-depth"] == 0
    for name, job in jobs.items():
        runs = [step["run"] for step in job["steps"] if "run" in step]
        verbs = [run for run in runs if "ci.run" in run]
        assert len(verbs) >= 1, name
        assert all("setup.sh" in run or "ci.run" in run for run in runs), (
            name,
            runs,
        )
    # Standalone warm-cache.yml warms caches with fm ci.cache.prepare.
    warm = yaml.safe_load(files[".github/workflows/warm-cache.yml"])["jobs"][
        "warm-cache"
    ]
    assert any(s.get("run") == "fm ci.cache.prepare" for s in warm["steps"])
    # Standalone govern.yml runs Tier-1 isolated _govern_entry with FORGE_ADMIN_TOKEN.
    gov_text = files[".github/workflows/govern.yml"]
    gov = yaml.safe_load(gov_text)["jobs"]["govern"]
    assert gov["steps"][0]["with"]["fetch-depth"] == 2
    assert any(
        "livery.workshop._govern_entry" in str(s.get("run", "")) for s in gov["steps"]
    )
    assert "FORGE_ADMIN_TOKEN" in gov_text
    assert "FORGE_ADMIN_TOKEN" not in files[".github/workflows/ci.yml"]
    # Collapsed test runs read-only; gate holds contents: write.
    test_job = jobs["test"]
    gate = jobs["gate"]
    assert test_job["permissions"] == {"contents": "read"}
    assert gate["permissions"] == {"contents": "write"}
    assert gate["steps"][0]["with"]["fetch-depth"] == 0
    assert "COVERAGE_PROCESS_START" not in files[".github/workflows/ci.yml"]


def test_every_rendered_project_mounts_the_profiler(tmp_path: Path) -> None:
    # The emitted legs run `fm --profile`; the flag exists where
    # footman.profile mounts, which footman declares as a built-in of
    # every project depending on it directly: the render names footman
    # in its dev group, and the trace a local run writes is ignored like
    # the coverage data beside it.
    from importlib.metadata import entry_points

    skip_unless_installed("docs")

    rendered = _render_kind(tmp_path, "github")
    assert '"livery-footman' in (rendered / "pyproject.toml").read_text()
    builtins = {entry.name for entry in entry_points(group="footman.builtin")}
    assert "footman.profile" in builtins
    assert "plugin(" not in (rendered / "tasks.py").read_text()
    # One trace per entry, so the rule is a pattern.
    ignored = _composed(tmp_path, ".gitignore")
    assert "fm-profile*.json" in ignored
    # The assembled traces land in a directory of their own, and the
    # ignore list follows the constant that names it rather than a
    # copy of it: a run that leaves an untracked directory behind
    # makes every working tree dirty.
    from livery.workshop._traces import INTO_DEFAULT

    root = INTO_DEFAULT.split("/", 1)[0]
    lines = ignored.splitlines()
    assert f"{root}/*" in lines or f"{root}/" in lines


def test_the_rendered_notes_merge_by_union(tmp_path: Path) -> None:
    # Every change appends to a plan note's decision record, so two
    # changes in flight collide at the same tail; the rendered
    # attributes make git take both sides' lines there instead of
    # stopping the integrate on a conflict.
    attributes = _composed(tmp_path, ".gitattributes")
    assert "notes/*.md merge=union" in attributes
    assert "notes/**/*.md merge=union" in attributes


def test_the_rendered_attributes_check_out_lf_whatever_autocrlf_says(
    tmp_path: Path,
) -> None:
    """Git for Windows' autocrlf default would check out CRLF; the attributes win."""
    import subprocess

    repo = tmp_path / "checkout"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q")
    git("config", "core.autocrlf", "true")
    git("config", "commit.gpgsign", "false")
    (repo / ".gitattributes").write_text(_composed(tmp_path, ".gitattributes"))
    (repo / "a.py").write_bytes(b"one\ntwo\n")
    (repo / "run.cmd").write_bytes(b"@echo off\n")
    git("add", ".")
    git("commit", "-qm", "init")
    for name in ("a.py", "run.cmd"):
        (repo / name).unlink()
    git("checkout", "--", ".")
    assert (repo / "a.py").read_bytes() == b"one\ntwo\n"
    assert (repo / "run.cmd").read_bytes() == b"@echo off\r\n"


def test_the_rendered_prose_spells_the_brand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("docs")
    answers = _sample_project_facts()
    destination = tmp_path / "branded"
    seed_into(destination, "project", {**answers, "runner_prog": "hse"})
    # The composed tasks.py takes the brand from the running process.
    monkeypatch.setattr("livery.footman.prog", lambda: "hse")
    tasks = (compose_into(destination) / "tasks.py").read_text()
    assert "Run with ``hse <task>``" in tasks
    assert "``hse check``" in tasks


def test_the_rendered_answers_never_store_the_brand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed("docs")
    answers = _sample_project_facts()
    destination = tmp_path / "branded"
    seed_into(destination, "project", {**answers, "runner_prog": "hse"})
    # The brand belongs to the process: a birth stores no answers at
    # all, so nothing pins the instance to the CLI that wrote it.
    assert not (destination / ".copier-answers.yml").exists()  # no answers file
    # The composed project file takes the brand from the process, as the
    # render does.
    monkeypatch.setattr("livery.footman.prog", lambda: "hse")
    compose_into(destination)
    assert "# Composed by `hse sync`" in (destination / "pyproject.toml").read_text()


def test_the_shell_and_completion_lines_run_the_brand() -> None:
    from livery.workshop._env_tasks import _COMPLETION_HOOK, _COMPLETION_PWSH
    from livery.workshop._shell import _POSIX_ENTER, _PWSH_ENTER

    for template in (_POSIX_ENTER, _PWSH_ENTER):
        line = template.format(prog="hse", root="'/w s'")
        assert "hse -C=" in line and "fm -C" not in line
    posix = _COMPLETION_HOOK.format(prog="hse")
    assert "$(hse --setup-completion)" in posix
    pwsh = _COMPLETION_PWSH.format(prog="hse")
    assert "Get-Command hse" in pwsh
    assert "(hse --setup-completion=pwsh" in pwsh
    assert "{" in pwsh and "}" in pwsh  # the braces survived the format


def test_the_gitignore_header_speaks_the_brand() -> None:
    from livery.workshop._fragment_engine import (
        _IGNORE_HEADER,  # pyright: ignore[reportPrivateUsage]
    )

    assert "`hse sync`" in _IGNORE_HEADER.format(prog="hse")


def _build_instance(base: Path) -> None:
    """A born instance under the default brand, committed.

    A seed build: the seeds, the composed files and the git processes
    cost the same whoever asks.
    """
    import subprocess

    instance = base / "instance"
    answers = _sample_project_facts()
    seed_into(instance, "project", {**answers, "runner_prog": "fm"})
    # The contract stands in for the birth verb's.
    (instance / "workshop.toml").write_text(
        "[workspace]\n" + IDENTITY + "extensions = []\n"
        '\n[forge]\nkind = "github"\nowner = "owner"\n'
        '\n[ci]\nrunners = ["ubuntu-latest"]\nrequired-context = "gate"\n'
    )
    compose_into(instance)
    subprocess.run(["git", "init", "-q"], cwd=instance, check=True)
    subprocess.run(["git", "add", "-A"], cwd=instance, check=True)
    subprocess.run(["git", "commit", "-qm", "seed"], cwd=instance, check=True)


def test_a_write_under_a_brand_rebrands_and_reemits(
    seeds: Seeds, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Rebranding an instance is exactly a write of its composed and
    # generated files under the branded CLI: they take the running brand.
    import livery.footman as footman
    from livery.workshop._templates import apply_project

    skip_unless_installed("docs")

    instance = seeds("born-instance", _build_instance) / "instance"
    assert "Run with ``fm <task>``" in (instance / "tasks.py").read_text()
    monkeypatch.setattr(footman, "prog", lambda: "hse")
    changed = apply_project(instance)
    assert changed  # the write reported work
    tasks = (instance / "tasks.py").read_text()
    assert "Run with ``hse <task>``" in tasks and "``fm <task>``" not in tasks
    gate = (instance / ".github/workflows/ci.yml").read_text()
    assert (
        "hse ci.run --trigger=pull-request --job=gate" in gate
    )  # the workflows re-emitted branded


def test_no_runtime_string_spells_the_default_brand() -> None:
    # The teachings speak the running brand; a literal `fm verb` in a
    # non-docstring string is a regression this pin catches. The
    # docstrings document with the default spelling on purpose.
    import ast
    import io
    import tokenize

    source_dir = ROOT / "packages" / "workshop" / "src" / "livery" / "workshop"
    offenders: list[str] = []
    for path in sorted(source_dir.rglob("*.py")):
        source = path.read_text()
        if "`fm " not in source and "    fm " not in source:
            continue
        docstrings: set[tuple[int, int]] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                body = node.body
                if body and isinstance(body[0], ast.Expr):
                    value = body[0].value
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        docstrings.add((value.lineno, value.col_offset))
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if (
                tok.type == tokenize.STRING
                and "`fm " in tok.string
                and (tok.start[0], tok.start[1]) not in docstrings
            ):
                offenders.append(f"{path.name}:{tok.start[0]}")
            # FSTRING_MIDDLE arrived with 3.12's f-string tokens; on
            # an older tokenize the STRING arm above already covers
            # f-strings whole.
            middle = getattr(tokenize, "FSTRING_MIDDLE", None)
            if middle is not None and tok.type == middle and "`fm " in tok.string:
                offenders.append(f"{path.name}:{tok.start[0]}")
    assert offenders == [], offenders


def _wheel_instance(tmp_path: Path, listed: str = "python") -> Path:
    """A workspace that takes everything from the installed extensions.

    Its root lists *listed*, which a template it creates a package from
    needs.
    """
    root = tmp_path / "instance"
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "instance"\n'
        'namespace = "acme"\n'
        'authors = [{ name = "A", email = "a@example.com" }]\n'
        'copyright-year = "2026"\n'
        f'extensions = ["{listed}"]\n'
        '\n[forge]\nkind = "github"\nowner = "owner"\n'
        '\n[ci]\nrunners = ["ubuntu-latest"]\nrequired-context = "gate"\n'
    )
    # A born instance's project file is the one the engine composed.
    return compose_into(root)


def test_wiring_a_package_that_does_not_exist_refuses_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._new_project import new_wire

    root = _wheel_instance(tmp_path)
    monkeypatch.setattr(
        "livery.workshop._templates.workspace_root", lambda start=None: root
    )
    with pytest.raises(BaseException, match="packages/ghost holds no package"):
        new_wire("ghost")
    with pytest.raises(BaseException, match="package name"):
        new_wire("../ghost")


def test_a_seeded_package_without_a_runner_to_wire_it_names_the_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The seeds are written; the environment has no runner of its own
    # to wire them with, and the refusal names the verb that finishes.
    from workshop_members import template_verb

    skip_unless_installed("python")
    root = _wheel_instance(tmp_path)
    monkeypatch.setattr(
        "livery.workshop._templates.workspace_root", lambda start=None: root
    )
    with pytest.raises(BaseException) as caught:
        template_verb(root, "python-library")("thing")
    assert "environment has no fm to wire packages/thing" in str(caught.value)
    assert "`fm new.wire thing`" in str(caught.value)
    assert (root / "packages" / "thing" / "pyproject.toml").is_file()
    assert not (root / "packages" / "thing" / "workshop.toml").exists()


def test_new_package_writes_the_installed_seeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The member's seeds come from the installed extensions, and the
    # runner the workspace's environment holds wires it.
    from workshop_members import template_verb, wired_here

    skip_unless_installed("python")
    root = _wheel_instance(tmp_path)
    monkeypatch.setattr(
        "livery.workshop._templates.workspace_root", lambda start=None: root
    )
    synced: list[str] = []
    monkeypatch.setattr(
        "livery.workshop._uv.run_uv", lambda *args, root: synced.append(args[0])
    )
    monkeypatch.setattr(
        "livery.workshop._tool_tasks.sync_tools", lambda root, **kwargs: None
    )
    handed = wired_here(monkeypatch, root)
    template_verb(root, "python-library")("thing")
    assert [argv[1:] for argv in handed] == [["new.wire", "thing"]]
    assert (root / "packages" / "thing" / "README.md").is_file()
    assert (root / "packages" / "thing" / "pyproject.toml").is_file()
    assert (root / "packages" / "thing" / "docs" / "index.md").is_file()
    assert synced == ["lock", "sync"]
    # The member reached the composed project file.
    assert "acme-thing" in (root / "pyproject.toml").read_text()


def test_a_member_is_wired_by_a_runner_started_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The root lists nanobind before the member is created, as a
    # creation installs nothing, so the process that creates it mounted
    # nanobind, whose mount adds the release's wheels job. A runner
    # started after the member wires it, and the next command renders
    # what the wiring wrote.
    skip_unless_installed("nanobind")
    from livery.workshop import _steps
    from livery.workshop._shipped_files import shipped_drift
    from workshop_docs_declared import jobs_restored
    from workshop_members import mounted_now, template_verb, wired_here

    root = _wheel_instance(tmp_path, "nanobind")
    monkeypatch.setattr(
        "livery.workshop._templates.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.workshop._uv.run_uv", lambda *args, root: None)
    monkeypatch.setattr(
        "livery.workshop._tool_tasks.sync_tools", lambda root, **kwargs: None
    )
    release = root / ".github" / "workflows" / "release.yml"
    state = _steps.snapshot()
    try:
        with jobs_restored():
            assert "nanobind" in mounted_now(root)
            handed = wired_here(monkeypatch, root, starting=lambda: mounted_now(root))
            template_verb(root, "nanobind-module")("ext")
            # The next command mounts nanobind too, and nothing drifts.
            assert "nanobind" in mounted_now(root)
            assert shipped_drift(root) + project_drift(root) == []
            assert "\n  wheels:\n" in release.read_text()
            assert len(handed) == 1
    finally:
        _steps.restore(state)


def test_the_release_baseline_reads_the_contract_or_stays_empty(tmp_path):
    # The fallbacks first: no contract, then a contract without the
    # table, both answer empty and a template reading it keeps its own
    # default.
    from livery.workshop._templates import _release_baseline

    package = tmp_path / "packages" / "thing"
    package.mkdir(parents=True)
    assert _release_baseline(package) == ""
    (package / "workshop.toml").write_text('name = "thing"\n')
    assert _release_baseline(package) == ""
    (package / "workshop.toml").write_text(
        'name = "thing"\n[release]\nbaseline = "0.6.1"\n'
    )
    assert _release_baseline(package) == "0.6.1"


def test_the_registry_injections_read_the_contract_or_stay_empty(
    tmp_path: Path,
) -> None:
    # The fallbacks first: no [registries] table, then one without a
    # python entry, both inject nothing and uv keeps the ecosystem
    # default.
    from livery.workshop._templates import registry_injections
    from workshop_installed import ensure_example_registries

    ensure_example_registries("conan")
    empty = {"python_registry": "", "python_registries": [], "python_prerelease": ""}
    root = tmp_path
    (root / "workshop.toml").write_text("[workspace]\nextensions = []\n")
    assert registry_injections(root) == empty
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["conan"]\n[[registries.conan]]\nurl = "x"\n'
    )
    assert registry_injections(root) == empty
    # The [[registries.python]] array form declares ordered read indexes.
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        "extensions = []\n"
        "[[registries.python]]\n"
        'url = "http://gitea:3000/api/packages/livery/pypi/simple"\n'
    )
    assert registry_injections(root) == {
        "python_registry": "http://gitea:3000/api/packages/livery/pypi/simple",
        "python_registries": [
            {
                "name": "workshop",
                "url": "http://gitea:3000/api/packages/livery/pypi/simple",
            }
        ],
        "python_prerelease": "",
    }
    # Multiple entries preserve declaration order and skip store = "releases".
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        "extensions = []\n"
        "[[registries.python]]\n"
        'url = "http://gitea:3000/api/packages/livery/pypi/simple"\n'
        'prerelease = "allow"\n'
        "[[registries.python]]\n"
        'store = "releases"\n'
        "[[registries.python]]\n"
        'url = "https://mirror.example/simple"\n'
    )
    assert registry_injections(root) == {
        "python_registry": "http://gitea:3000/api/packages/livery/pypi/simple",
        "python_registries": [
            {
                "name": "workshop",
                "url": "http://gitea:3000/api/packages/livery/pypi/simple",
            },
            {
                "name": "workshop-2",
                "url": "https://mirror.example/simple",
            },
        ],
        "python_prerelease": "allow",
    }


def test_a_declared_registry_renders_into_the_root_pyproject(
    tmp_path: Path,
) -> None:
    # A roster change re-renders pyproject, and only a rendered index
    # survives that: the contract's declaration must reach the bytes,
    # or the next render locks the workspace back to the default
    # index.
    import tomllib

    root = _template_instance(tmp_path)
    contract = root / "workshop.toml"
    contract.write_text(
        contract.read_text()
        + "\n[[registries.python]]\n"
        + 'url = "http://gitea:3000/api/packages/livery/pypi/simple"\n'
        + 'prerelease = "allow"\n'
    )
    apply_project(root)
    parsed = tomllib.loads((root / "pyproject.toml").read_text())
    assert parsed["tool"]["uv"]["index"] == [
        {
            "name": "workshop",
            "url": "http://gitea:3000/api/packages/livery/pypi/simple",
        }
    ]
    assert parsed["tool"]["uv"]["prerelease"] == "allow"
    # The scalar stays inside [tool.uv] and the members survive: a
    # misplaced insert would hand both to the index table silently.
    assert parsed["tool"]["uv"]["package"] is False
    assert "members" in parsed["tool"]["uv"]["workspace"]


def test_the_check_jobs_fetch_history_for_the_merge_base(tmp_path: Path) -> None:
    import yaml

    from livery.workshop._ci_generate import generate

    for kind, path in (
        ("gitea", ".gitea/workflows/ci.yml"),
        ("github", ".github/workflows/ci.yml"),
    ):
        (tmp_path / kind).mkdir()
        root = _contract_root(tmp_path / kind, kind)
        workflow = yaml.safe_load(generate(root)[path])
        checkout = workflow["jobs"]["test"]["steps"][0]
        assert checkout["with"]["fetch-depth"] == 0, kind


def test_the_gitea_lane_meters_its_legs_and_unions_them_in_the_gate_job(
    tmp_path: Path,
) -> None:
    import yaml

    from livery.workshop._ci_generate import generate

    skip_unless_installed("docs")

    root = _contract_root(tmp_path, "gitea")
    workflow = yaml.safe_load(generate(root)[".gitea/workflows/ci.yml"])
    check = workflow["jobs"]["test"]["steps"]
    run = next(step for step in check if step.get("name") == "Check")
    assert str(run.get("env", {}).get("WORKSHOP_COLLAPSED_CHECK", "")) == "1"
    # The leg uploads its ephemeral run-legs bundle (1-day retention, always).
    uploads = [step for step in check if "artifact" in step.get("uses", "")]
    assert len(uploads) == 1
    assert uploads[0]["with"]["path"].strip() == ".workshop/run-legs"
    gate = workflow["jobs"]["gate"]["steps"]
    # The gate job collects run-legs always.
    carried = [step for step in gate if "artifact" in step.get("uses", "")]
    assert [(s.get("if", ""), s["with"]["pattern"]) for s in carried] == [
        ("", "run-legs-*"),
    ]
    # The union is a gate entry, never a YAML line: the shell stays plumbing.
    assert "coverage combine" not in generate(root)[".gitea/workflows/ci.yml"]


def test_a_github_job_restores_caches_read_only_and_warms_on_main(
    tmp_path: Path,
) -> None:
    import yaml

    from livery.toolroom import CACHE_DIRS, LAYOUT_VERSION
    from livery.workshop._ci_generate import generate

    version = f"v{LAYOUT_VERSION}"
    assert "tools" not in CACHE_DIRS
    files = generate(_contract_root(tmp_path, "github"))
    ci = files[".github/workflows/ci.yml"]
    doc = yaml.safe_load(ci)
    assert "uses: actions/cache@" not in ci
    assert "actions/cache/restore@" in ci
    assert "actions/cache/save@" not in ci
    expected_paths = "\n".join(
        f"${{{{ runner.temp }}}}/footman/toolroom/{name}" for name in CACHE_DIRS
    )
    test_steps = doc["jobs"]["test"]["steps"]
    tool_restore = next(
        s
        for s in test_steps
        if str(s.get("uses", "")).startswith("actions/cache/restore@")
        and "footman/toolroom" in str(s.get("with", {}).get("path", ""))
    )
    assert tool_restore["with"]["path"].strip() == expected_paths
    assert "${{ runner.temp }}/footman/toolroom/tools" not in ci
    assert (
        f"key: toolroom-{version}-${{{{ runner.os }}}}-${{{{ runner.arch }}}}-"
        "${{ hashFiles('toolroom.lock') }}" in ci
    )
    assert (
        f"restore-keys: toolroom-{version}-${{{{ runner.os }}}}-${{{{ runner.arch }}}}-"
        in ci
    )
    # Test job restores uv + toolroom read-only before entering the workspace
    # and never saves.
    enter_idx = next(
        idx
        for idx, s in enumerate(test_steps)
        if s.get("name") == "Enter the workspace"
    )
    pre_enter_restores = [
        idx
        for idx, s in enumerate(test_steps)
        if str(s.get("uses", "")).startswith("actions/cache/restore@")
        and idx < enter_idx
    ]
    assert len(pre_enter_restores) == 2
    assert not any(
        str(s.get("uses", "")).startswith("actions/cache/save@") for s in test_steps
    )
    # Standalone warm-cache.yml saves caches on lockfile changes.
    warm_ci = files[".github/workflows/warm-cache.yml"]
    assert "actions/cache@" in warm_ci
    # Control-plane gate skips toolroom cache and sets WORKSHOP_SKIP_TOOLS=1.
    cp_steps = doc["jobs"]["gate"]["steps"]
    assert not any(
        "footman/toolroom" in str(s.get("with", {}).get("path", "")) for s in cp_steps
    )
    cp_enter = next(s for s in cp_steps if s.get("name") == "Enter the workspace")
    assert str(cp_enter["env"]["WORKSHOP_SKIP_TOOLS"]) == "1"


def test_the_other_lanes_emit_no_cache_action(tmp_path: Path) -> None:
    # Gitea's act runner and the GitLab lane have no cache action wired;
    # a step that would fail there is emitted for neither.
    from livery.workshop._ci_generate import generate

    gitea = generate(_contract_root(tmp_path, "gitea", url="https://forge.example.com"))
    gitlab = generate(_contract_root(tmp_path, "gitlab"))
    for files in (gitea, gitlab):
        for content in files.values():
            assert "actions/cache" not in content


def test_removing_a_member_needs_only_sync(tmp_path: Path) -> None:
    skip_unless_installed("python")
    # The composed project file follows discovery: a deleted member's
    # directory takes its every line with it on the next compose. And
    # the runner's handoff enters the environment without syncing, so
    # the stale file cannot fail the `fm sync` that rewrites it.
    import tomllib

    root = tmp_path / "ws"
    root.mkdir(parents=True)
    from workshop_composed import IDENTITY

    (root / "workshop.toml").write_text(
        "[workspace]\n" + IDENTITY + 'extensions = ["python"]\n'
    )
    for name in ("alpha", "beta"):
        member = root / "packages" / name
        member.mkdir(parents=True)
        (member / "workshop.toml").write_text(f'name = "livery-{name}"\n')
        (member / "pyproject.toml").write_text(f'[project]\nname = "livery-{name}"\n')
    compose_into(root)
    composed = (root / "pyproject.toml").read_text()
    assert '"packages/beta"' in composed and "livery-beta" in composed
    assert tomllib.loads(composed)["tool"]["footman"]["uv-handoff"] == "enter"
    import shutil

    shutil.rmtree(root / "packages" / "beta")
    compose_into(root)
    composed = (root / "pyproject.toml").read_text()
    assert "beta" not in composed
    assert '"packages/alpha"' in composed


def test_gitignore_and_render_injections_follow_toolroom_stubs(tmp_path: Path) -> None:
    from livery.footman import Failed
    from livery.workshop._templates import render_injections

    root = _template_instance(tmp_path)
    default_ignored = _composed(tmp_path, ".gitignore").splitlines()
    assert "typings/" in default_ignored
    assert "custom/stubs/" not in default_ignored

    contract = root / "workshop.toml"
    contract.write_text(
        contract.read_text() + '\n[toolroom.stubs]\npython = "custom/stubs"\n'
    )
    assert render_injections(root, _sample_project_facts())["stub_targets"] == {
        "python": "custom/stubs"
    }
    from livery.workshop._shipped_files import outputs

    (gitignore,) = [o for o in outputs(root) if o.path == ".gitignore"]
    lines = gitignore.body.decode().splitlines()
    assert "typings/" in lines
    assert "custom/stubs/" in lines
    assert lines.count("custom/stubs/") == 1

    contract.write_text(
        "[workspace]\n" + IDENTITY + "extensions = []\n"
        '\n[toolroom.stubs]\nunknown = "out"\n'
    )
    with pytest.raises(Failed):
        render_injections(root, _sample_project_facts())
