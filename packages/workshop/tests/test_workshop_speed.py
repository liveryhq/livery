"""Leg, shard, and display-name helpers in `livery.workshop._speed`."""

from __future__ import annotations

from livery.workshop import _speed

UBUNTU = "check (ubuntu-latest, 3.14)"
LEG = "check-ubuntu-latest-3.14"


def test_a_rows_own_label_names_the_leg_before_the_display_name() -> None:
    # GitLab names the check job by its key alone, so the display name
    # says nothing of the runner; the leg's row carries its label.
    assert _speed.leg_of("check", {"scope": {"leg": LEG}}) == LEG
    assert _speed.leg_of("check", {}) == "check"
    assert _speed.leg_of("check", {"scope": "full"}) == "check"
    assert _speed.leg_of(UBUNTU, {}) == LEG


def test_leg_label_reads_a_matrix_display_name_and_keeps_a_plain_one() -> None:
    assert _speed.leg_label(UBUNTU) == LEG
    assert _speed.leg_label("check (macos-latest, 3.11)") == "check-macos-latest-3.11"
    # A shard leg's display name has a third part, its shard.
    assert (
        _speed.leg_label("check (windows-latest, 3.14, 2of4)")
        == "check-windows-latest-3.14-2of4"
    )
    assert _speed.leg_label("nightly (3.14)") == "nightly (3.14)"
    assert _speed.leg_label("docs") == "docs"


def test_a_display_name_spells_its_shard_on_every_forge_and_its_platform_without() -> (
    None
):
    from livery.workshop._shard import ONE, Shard

    # No shard spelled, and a third value that is no shard, read as one
    # of one, so a matrix with another third value breaks nothing.
    assert _speed.display_shard(UBUNTU) == ONE
    assert _speed.display_shard("check") == ONE
    assert _speed.display_shard("check (ubuntu-latest, 3.14, extra)") == ONE
    assert _speed.display_shard("check (ubuntu-latest, 3.14, 0of2)") == ONE
    assert _speed.display_shard("check (windows-latest, 3.14, 2of4)") == Shard(2, 4)
    assert _speed.display_shard("check: [2of4]") == Shard(2, 4)
    assert _speed.platform_display("check (windows-latest, 3.14, 2of4)") == (
        "check (windows-latest, 3.14)"
    )
    assert _speed.platform_display("check: [2of4]") == "check"
    assert _speed.platform_display(UBUNTU) == UBUNTU
    assert _speed.platform_display("check") == "check"
    # The forge's own row of a shard: no scope and a shard spelled.
    assert _speed.forge_shard_row("check (windows-latest, 3.14, 2of4)", {})
    assert _speed.forge_shard_row("check: [2of4]", {"conclusion": "success"})
    assert not _speed.forge_shard_row(UBUNTU, {})
    assert not _speed.forge_shard_row(
        "check (windows-latest, 3.14, 2of4)", {"scope": {"scope": "full"}}
    )
