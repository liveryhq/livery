"""The `[toolroom]` table: read from `workshop.toml` or `toolroom.toml`, and its schema."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from livery.toolroom import (
    HOSTS,
    MODES,
    SCHEMA_FRAGMENT,
    TABLE,
    TableError,
    parse_hosts,
    read_table,
)

# --- the refusals ---------------------------------------------------------------


def test_a_file_that_is_not_toml_refuses_naming_it(tmp_path: Path) -> None:
    (tmp_path / "toolroom.toml").write_text("[toolroom\n", encoding="utf-8")
    with pytest.raises(TableError, match=r"toolroom\.toml: not TOML: "):
        read_table(tmp_path)


def test_a_toolroom_key_that_is_no_table_refuses_naming_the_file(
    tmp_path: Path,
) -> None:
    (tmp_path / "workshop.toml").write_text('toolroom = "ruff"\n', encoding="utf-8")
    with pytest.raises(
        TableError, match=r"workshop\.toml: \[toolroom\] is str; it must be a table"
    ):
        read_table(tmp_path)


def test_both_workshop_and_toolroom_toml_refuse_naming_both(tmp_path: Path) -> None:
    (tmp_path / "toolroom.toml").write_text(
        '[toolroom]\nrequires = ["ruff"]\n', encoding="utf-8"
    )
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nrequires = ["git"]\n', encoding="utf-8"
    )
    with pytest.raises(
        TableError, match=r"both workshop\.toml and toolroom\.toml exist"
    ):
        read_table(tmp_path)


def test_unknown_key_and_wrong_types_refuse_in_standalone_toolroom_toml(
    tmp_path: Path,
) -> None:
    config = tmp_path / "toolroom.toml"
    config.write_text('[toolroom]\nunknown = "x"\n', encoding="utf-8")
    with pytest.raises(
        TableError, match=r"toolroom\.toml: \[toolroom\]: unknown key 'unknown'"
    ):
        read_table(tmp_path)

    config.write_text('[toolroom]\nrequires = "ruff"\n', encoding="utf-8")
    with pytest.raises(TableError, match=r"requires must be a list of strings"):
        read_table(tmp_path)

    config.write_text("[toolroom]\nindex = 42\n", encoding="utf-8")
    with pytest.raises(TableError, match=r"index is int; it must be a string"):
        read_table(tmp_path)

    config.write_text('[toolroom]\nmodes = "link"\n', encoding="utf-8")
    with pytest.raises(TableError, match=r"modes is str; it must be a table"):
        read_table(tmp_path)

    config.write_text('[toolroom.modes]\nruff = "symlink"\n', encoding="utf-8")
    with pytest.raises(
        TableError, match=r"modes\.ruff is 'symlink'; expected one of link, path, none"
    ):
        read_table(tmp_path)


def test_explicit_config_path_reads_that_file_and_refuses_when_missing(
    tmp_path: Path,
) -> None:
    (tmp_path / "workshop.toml").write_text("[workspace]\n", encoding="utf-8")
    custom = tmp_path / "custom.toml"
    custom.write_text(
        '[toolroom]\nrecords = "local/recs"\noverrides = ["git"]\n', encoding="utf-8"
    )
    assert read_table(tmp_path, path=custom) == {
        "records": "local/recs",
        "overrides": ["git"],
    }
    with pytest.raises(
        TableError, match=r"missing\.toml: configuration file not found"
    ):
        read_table(tmp_path, path=tmp_path / "missing.toml")


# --- the reader -----------------------------------------------------------------


def test_a_directory_with_neither_file_has_an_empty_table(tmp_path: Path) -> None:
    assert read_table(tmp_path) == {}
    (tmp_path / "toolroom.toml").write_text("[other]\nkey = 1\n", encoding="utf-8")
    assert read_table(tmp_path) == {}


def test_toolroom_toml_holds_the_table_where_there_is_no_workshop_toml(
    tmp_path: Path,
) -> None:
    (tmp_path / "toolroom.toml").write_text(
        '[toolroom]\nindex = "records"\nrequires = ["ruff>=0.16"]\n'
        'hosts = ["macos", "linux-x64"]\n',
        encoding="utf-8",
    )
    assert read_table(tmp_path) == {
        "index": "records",
        "requires": ["ruff>=0.16"],
        "hosts": ["macos", "linux-x64"],
    }


def test_parse_hosts_reads_scope_tokens_and_refuses_invalid_values() -> None:
    assert parse_hosts({}) == HOSTS
    assert parse_hosts({"hosts": ["macos", "linux-x64"]}) == (
        "macos-arm",
        "macos-x64",
        "linux-x64",
    )
    assert parse_hosts({"hosts": ["!windows-arm"]}) == tuple(
        h for h in HOSTS if h != "windows-arm"
    )
    with pytest.raises(TableError, match="is empty"):
        parse_hosts({"hosts": []})
    with pytest.raises(TableError, match="must be a list of strings"):
        parse_hosts({"hosts": "linux-x64"})
    with pytest.raises(TableError, match="leaves no host"):
        parse_hosts({"hosts": ["!linux", "!macos", "!windows"]})
    with pytest.raises(TableError, match="is neither"):
        parse_hosts({"hosts": ["bsd"]})


# --- the schema fragment --------------------------------------------------------


def test_the_fragment_declares_the_table_alone_in_each_contract() -> None:
    declared = tomllib.loads(SCHEMA_FRAGMENT.read_text(encoding="utf-8"))
    assert set(declared) == {"contract"}
    assert set(declared["contract"]) == {"root", "package", "extension"}
    for tables in declared["contract"].values():
        assert set(tables) == {TABLE}


def test_the_modes_the_fragment_names_are_the_ones_the_store_reads() -> None:
    declared = tomllib.loads(SCHEMA_FRAGMENT.read_text(encoding="utf-8"))
    modes = declared["contract"]["root"][TABLE]["modes"]["*"]["values"]
    assert tuple(modes) == tuple(MODES)


def test_parse_exclude_newer_durations_timestamps_and_refusals() -> None:
    from datetime import UTC, datetime

    from livery.toolroom import parse_exclude_newer

    anchor = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    assert parse_exclude_newer("30d", now=anchor) == datetime(
        2026, 11, 7, 12, 0, 0, tzinfo=UTC
    )
    assert parse_exclude_newer("4w", now=anchor) == datetime(
        2026, 11, 9, 12, 0, 0, tzinfo=UTC
    )
    assert parse_exclude_newer("72h", now=anchor) == datetime(
        2026, 12, 4, 12, 0, 0, tzinfo=UTC
    )
    assert parse_exclude_newer("2026-11-01") == datetime(
        2026, 11, 1, 0, 0, 0, tzinfo=UTC
    )
    assert parse_exclude_newer("2026-11-01T06:30:00Z") == datetime(
        2026, 11, 1, 6, 30, 0, tzinfo=UTC
    )
    assert parse_exclude_newer("2026-11-01T08:30:00+02:00") == datetime(
        2026, 11, 1, 6, 30, 0, tzinfo=UTC
    )

    with pytest.raises(TableError, match="empty value"):
        parse_exclude_newer("   ")
    with pytest.raises(TableError, match="unsupported duration unit"):
        parse_exclude_newer("1m")
    with pytest.raises(TableError, match="must be positive"):
        parse_exclude_newer("0d")
    with pytest.raises(TableError, match="invalid date"):
        parse_exclude_newer("2026-02-30")
    with pytest.raises(TableError, match="invalid value"):
        parse_exclude_newer("last-month")
    with pytest.raises(TableError, match="must include a timezone"):
        parse_exclude_newer("2026-11-01T12:00:00")


def test_parse_stub_targets_and_eager_validation(tmp_path: Path) -> None:
    from livery.toolroom import normalize_stub_relpath, parse_stub_targets

    assert normalize_stub_relpath("", where="w") == ""
    assert normalize_stub_relpath(r".\gen\py\stubs/", where="w") == "gen/py/stubs"
    assert parse_stub_targets({}) == {}
    assert parse_stub_targets({"stubs": {"python": "typings"}}) == {"python": "typings"}

    with pytest.raises(TableError, match="must be a table"):
        parse_stub_targets({"stubs": "typings"})
    with pytest.raises(TableError, match="unknown stub target 'rust'"):
        parse_stub_targets({"stubs": {"rust": "out"}})
    with pytest.raises(TableError, match="must be a string"):
        parse_stub_targets({"stubs": {"python": 1}})

    config = tmp_path / "toolroom.toml"
    config.write_text('[toolroom.stubs]\nrust = "out"\n', encoding="utf-8")
    with pytest.raises(TableError, match="unknown stub target 'rust'"):
        read_table(tmp_path)
    config.write_text('[toolroom.stubs]\npython = "../outside"\n', encoding="utf-8")
    with pytest.raises(TableError, match="must not traverse outside"):
        read_table(tmp_path)
    config.write_text('[toolroom.stubs]\npython = "."\n', encoding="utf-8")
    with pytest.raises(TableError, match="must name a subdirectory"):
        read_table(tmp_path)
    config.write_text('[toolroom.stubs]\npython = "/abs"\n', encoding="utf-8")
    with pytest.raises(TableError, match="must be relative"):
        read_table(tmp_path)
