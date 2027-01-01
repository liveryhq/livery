"""The provenance partition: every tracked file classifies.

The classifier must answer for anything in the tree, with "yours"
the honest default, and the channels must land where the workspace
knows they belong.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery.workshop._provenance import classify, classify_many, emitted_paths

ROOT = Path(__file__).resolve().parents[1]
STARTERS = ROOT / "packages/workshop/src/livery/workshop/content/once/root"


@pytest.fixture(scope="module")
def emitted() -> frozenset[str]:
    """The emitters' paths for this workspace: one render of every workflow."""
    return emitted_paths(ROOT)


def _tracked() -> list[Path]:
    listing = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    )
    return [Path(line) for line in listing.stdout.splitlines()]


def test_every_tracked_file_classifies(emitted: frozenset[str]) -> None:
    # One emission and one workspace provenance scan for the whole tree:
    # classifying hundreds of paths must not re-render workflows or re-read
    # extension fragments hundreds of times.
    answers = classify_many(ROOT, _tracked(), emitted=emitted)
    for path, answer in answers.items():
        assert answer.channel and answer.source and answer.edit, path


def test_the_channels_land_where_the_workspace_knows_them(
    emitted: frozenset[str],
) -> None:
    ci_workflow = next(p for p in emitted if p.endswith("/workflows/ci.yml"))
    codeowners = next(p for p in emitted if p.endswith("/CODEOWNERS"))
    expect = {
        "pyproject.toml": "composed",
        "tasks.py": "composed",
        ".gitignore": "composed",
        ".gitattributes": "composed",
        ci_workflow: "generated",
        codeowners: "generated",
        "workshop.toml": "contract",
        "packages/forge/workshop.toml": "contract",
        ".workshop-rendered": "receipts",
        "packages/forge/cliff.toml": "composed",
        "packages/forge/README.md": "yours",
        "uv.lock": "toolchain",
        "overrides/main.html": "computed",
        "AGENTS.md": "yours",
        "notes/20260830-development-workflows.md": "yours",
        "LICENSE-MIT": "starter",
        "LICENSE-APACHE": "starter",
        (
            "packages/workshop/src/livery/workshop/content/"
            "fragments/interaction-voice.md"
        ): "extension-content",
    }
    answers = classify_many(ROOT, (Path(p) for p in expect), emitted=emitted)
    for path, channel in expect.items():
        assert answers[Path(path)].channel == channel, path


def test_the_starter_list_matches_the_project_starters() -> None:
    from livery.workshop._scaffolding import PROJECT_STARTERS

    names = set()
    for path in STARTERS.rglob("*"):
        if path.is_file():
            names.add(path.relative_to(STARTERS).as_posix().removesuffix(".jinja"))
    assert names == set(PROJECT_STARTERS)


def test_a_precomputed_emission_renders_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Judging hundreds of paths must not render the workflows hundreds
    # of times: with the emitters' set in hand, classify never emits.
    from livery.workshop import _ci_generate

    def _never(root: Path) -> dict[str, str]:
        raise AssertionError("the emission was precomputed; classify must not render")

    monkeypatch.setattr(_ci_generate, "generate", _never)
    emitted = frozenset({".github/workflows/ci.yml"})
    assert classify(ROOT, Path("workshop.toml"), emitted=emitted).channel == "contract"
    assert classify(
        ROOT, Path(".github/workflows/ci.yml"), emitted=emitted
    ).channel == ("generated")
