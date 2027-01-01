"""Which leg runs a step, and which proofs count, by what the step varies over."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop._ci_context import RunContext
from livery.workshop._proved import HermeticDescriptor, Platform, leg_platform
from livery.workshop._runners import RUNNER_VARIABLE
from livery.workshop._variants import leg_share, runner_values

CI = """\
[workspace]
name = "acme"

[ci]
runners = ["ubuntu-latest", "macos-latest"]
optional-runners = ["gpu-box"]
python-versions = ["3.13", "3.14"]

[ci.variants.gpu]
gpu-box = "cuda"
"""


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A CI leg names its own runner, and each test here names the leg it means.
    monkeypatch.delenv(RUNNER_VARIABLE, raising=False)
    (tmp_path / "workshop.toml").write_text(CI, encoding="utf-8")
    return tmp_path


def _runs(root: Path, leg: str, *variants: str) -> bool:
    run = RunContext("github", "1", "pull_request", "refs/pull/1/merge", leg=leg)
    return leg_share(root, run=run).runs(variants)


def _legs_running(root: Path, *variants: str) -> list[str]:
    return [
        f"{runner}-{python}"
        for runner in ("ubuntu-latest", "macos-latest", "gpu-box")
        for python in ("3.14", "3.13")
        if _runs(root, f"test-{runner}-{python}", *variants)
    ]


def test_away_from_ci_every_step_runs(root: Path) -> None:
    share = leg_share(root, run=None)
    assert share.runs(())
    assert share.runs(("os",))


def test_a_leg_whose_runner_nothing_names_runs_every_step(root: Path) -> None:
    assert _runs(root, "docs")


def test_each_combination_of_a_steps_dimensions_runs_on_one_leg(root: Path) -> None:
    assert _legs_running(root) == ["ubuntu-latest-3.14"]
    assert _legs_running(root, "os") == [
        "ubuntu-latest-3.14",
        "macos-latest-3.14",
        "gpu-box-3.14",
    ]
    assert _legs_running(root, "python") == ["ubuntu-latest-3.14", "ubuntu-latest-3.13"]
    assert len(_legs_running(root, "os", "python")) == 6


def test_a_declared_dimension_runs_once_for_each_value(root: Path) -> None:
    # The runners without a gpu share one verdict, and gpu-box has its own.
    assert _legs_running(root, "gpu") == ["ubuntu-latest-3.14", "gpu-box-3.14"]


def test_a_dimension_naming_an_unlisted_runner_refuses() -> None:
    ci = {"runners": ["ubuntu-latest"], "variants": {"gpu": {"gpu-bx": "cuda"}}}
    with pytest.raises(Failed, match=r"ci\.variants\.gpu.*gpu-bx"):
        runner_values(ci, "ubuntu-latest")


@pytest.mark.parametrize(
    ("other", "variants", "matches"),
    [
        (Platform("macOS", "", "3.13.1"), (), True),
        (Platform("macOS", "", "3.14.1"), ("os",), False),
        (Platform("Linux", "", "3.13.1"), ("os",), True),
        (Platform("macOS", "", "3.14.9"), ("python",), True),
        (Platform("Linux", "", "3.13.1"), ("python",), False),
        (Platform("Linux", "", "3.14.1", values=[("gpu", "cuda")]), ("os",), True),
        (Platform("Linux", "", "3.14.1", values=[("gpu", "cuda")]), ("gpu",), False),
    ],
)
def test_a_proof_counts_where_the_steps_dimensions_agree(
    other: Platform, variants: tuple[str, ...], matches: bool
) -> None:
    mine = Platform("Linux", "", "3.14.2")
    assert mine.matches(other, exact_image=False, variants=variants) is matches


def test_an_exact_match_reads_the_image_only_for_a_step_varying_over_the_os() -> None:
    mine = Platform("Linux", "image-1", "3.14.2")
    other = Platform("Linux", "image-2", "3.14.2")
    assert not mine.matches(other, exact_image=True, variants=("os",))
    assert mine.matches(other, exact_image=True, variants=("python",))


def test_a_legs_values_ride_its_platform_and_its_stored_descriptor(root: Path) -> None:
    gpu = leg_platform(root, "gpu-box", "3.14")
    assert gpu.values == (("gpu", "cuda"),)
    assert leg_platform(root, "ubuntu-latest", "3.14").values == ()
    assert Platform.from_dict(gpu.to_dict()) == gpu
    held = HermeticDescriptor.capture(root, platform=gpu, installed_dists={})
    assert HermeticDescriptor.decode_cbor(held.encode_cbor()).platform == gpu
