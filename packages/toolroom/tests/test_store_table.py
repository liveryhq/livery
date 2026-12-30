"""The `[toolroom]` table: read from `workshop.toml` or `toolroom.toml`, and its schema."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from livery.toolroom import (
    DEFAULT_HOSTS,
    HOSTS,
    MODES,
    SCHEMA_FRAGMENT,
    TABLE,
    TableError,
    parse_glibc,
    parse_hosts,
    read_table,
)

# --- the refusals ---------------------------------------------------------------


def test_a_file_that_is_not_toml_refuses_naming_it(tmp_path: Path) -> None:
    (tmp_path / "toolroom.toml").write_text("[toolroom\n", encoding="utf-8")
    with pytest.raises(TableError) as caught:
        read_table(tmp_path)
    assert caught.value.code == "invalid_toml"
    assert "toolroom.toml" in str(caught.value)


def test_a_toolroom_key_that_is_no_table_refuses_naming_the_file(
    tmp_path: Path,
) -> None:
    (tmp_path / "workshop.toml").write_text('toolroom = "ruff"\n', encoding="utf-8")
    with pytest.raises(TableError) as caught:
        read_table(tmp_path)
    assert caught.value.code == "invalid_type"
    assert "workshop.toml" in str(caught.value)
    assert "str" in str(caught.value)


def test_both_workshop_and_toolroom_toml_refuse_naming_both(tmp_path: Path) -> None:
    (tmp_path / "toolroom.toml").write_text(
        '[toolroom]\nrequires = ["ruff"]\n', encoding="utf-8"
    )
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\n\n[toolroom]\nrequires = ["git"]\n', encoding="utf-8"
    )
    with pytest.raises(TableError) as caught:
        read_table(tmp_path)
    assert caught.value.code == "conflicting_configs"
    assert "workshop.toml" in str(caught.value)
    assert "toolroom.toml" in str(caught.value)


def test_unknown_key_and_wrong_types_refuse_in_standalone_toolroom_toml(
    tmp_path: Path,
) -> None:
    config = tmp_path / "toolroom.toml"
    config.write_text('[toolroom]\nunknown = "x"\n', encoding="utf-8")
    with pytest.raises(TableError) as caught:
        read_table(tmp_path)
    assert caught.value.code == "unknown_key"
    assert "unknown" in str(caught.value)

    config.write_text('[toolroom]\nrequires = "ruff"\n', encoding="utf-8")
    with pytest.raises(TableError) as caught:
        read_table(tmp_path)
    assert caught.value.code == "invalid_type"
    assert "requires" in str(caught.value)

    config.write_text("[toolroom]\nindex = 42\n", encoding="utf-8")
    with pytest.raises(TableError) as caught:
        read_table(tmp_path)
    assert caught.value.code == "invalid_type"
    assert "index" in str(caught.value)

    config.write_text('[toolroom]\nmodes = "link"\n', encoding="utf-8")
    with pytest.raises(TableError) as caught:
        read_table(tmp_path)
    assert caught.value.code == "invalid_type"
    assert "modes" in str(caught.value)

    config.write_text('[toolroom.modes]\nruff = "symlink"\n', encoding="utf-8")
    with pytest.raises(TableError) as caught:
        read_table(tmp_path)
    assert caught.value.code == "invalid_value"
    assert "symlink" in str(caught.value)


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
    with pytest.raises(TableError) as caught:
        read_table(tmp_path, path=tmp_path / "missing.toml")
    assert caught.value.code == "missing_config"
    assert "missing.toml" in str(caught.value)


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
        'hosts = ["macos", "linux-x64"]\nglibc = "2.28"\n',
        encoding="utf-8",
    )
    assert read_table(tmp_path) == {
        "index": "records",
        "requires": ["ruff>=0.16"],
        "hosts": ["macos", "linux-x64"],
        "glibc": "2.28",
    }


def test_parse_glibc_accepts_versions_and_refuses_bad_values(tmp_path: Path) -> None:
    assert parse_glibc("2.28") == "2.28"
    assert parse_glibc(" 2.34.1 ") == "2.34.1"
    for bad in ("2", "glibc-2.28", "2.x", ""):
        with pytest.raises(TableError) as caught:
            parse_glibc(bad)
        assert caught.value.code == "invalid_glibc"
    config = tmp_path / "toolroom.toml"
    config.write_text('[toolroom]\nglibc = "bad"\n', encoding="utf-8")
    with pytest.raises(TableError) as caught:
        read_table(tmp_path)
    assert caught.value.code == "invalid_glibc"


def test_parse_hosts_reads_scope_tokens_and_refuses_invalid_values() -> None:
    assert parse_hosts({}) == DEFAULT_HOSTS
    assert parse_hosts({"hosts": ["all"]}) == HOSTS
    assert parse_hosts({"hosts": ["all", "!windows"]}) == (
        "linux-arm64",
        "linux-arm64-musl",
        "linux-x64",
        "linux-x64-musl",
        "macos-arm64",
        "macos-x64",
    )
    assert parse_hosts({"hosts": ["all", "!windows", "windows-x64"]}) == (
        "linux-arm64",
        "linux-arm64-musl",
        "linux-x64",
        "linux-x64-musl",
        "macos-arm64",
        "macos-x64",
    )
    assert parse_hosts({"hosts": ["macos", "linux-x64"]}) == (
        "linux-x64",
        "macos-arm64",
        "macos-x64",
    )
    assert parse_hosts({"hosts": ["linux-musl"]}) == (
        "linux-arm64-musl",
        "linux-x64-musl",
    )
    assert parse_hosts({"hosts": ["!windows-arm64"]}) == tuple(
        h for h in DEFAULT_HOSTS if h != "windows-arm64"
    )
    for bad_table, expected_code in (
        ({"hosts": []}, "empty_hosts"),
        ({"hosts": ["!all"]}, "empty_hosts"),
        ({"hosts": ["!all", "!windows"]}, "empty_hosts"),
        ({"hosts": "linux-x64"}, "invalid_type"),
        ({"hosts": [""]}, "invalid_host_token"),
        ({"hosts": ["!linux", "!macos", "!windows"]}, "empty_hosts"),
        ({"hosts": ["linux", "!linux"]}, "empty_hosts"),
        ({"hosts": ["all", "!linux", "!macos", "!windows"]}, "empty_hosts"),
        ({"hosts": ["bsd"]}, "invalid_host_token"),
    ):
        with pytest.raises(TableError) as caught:
            parse_hosts(bad_table)
        assert caught.value.code == expected_code, (bad_table, caught.value.code)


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

    for bad in (
        "   ",
        "1m",
        "0d",
        "2026-02-30",
        "last-month",
        "2026-11-01T12:00:00",
    ):
        with pytest.raises(TableError) as caught:
            parse_exclude_newer(bad)
        assert caught.value.code == "invalid_exclude_newer"


def test_parse_stub_targets_and_eager_validation(tmp_path: Path) -> None:
    from livery.toolroom import normalize_stub_relpath, parse_stub_targets

    assert normalize_stub_relpath("", where="w") == ""
    assert normalize_stub_relpath(r".\gen\py\stubs/", where="w") == "gen/py/stubs"
    assert parse_stub_targets({}) == {}
    assert parse_stub_targets({"stubs": {"python": "typings"}}) == {"python": "typings"}

    with pytest.raises(TableError) as caught_tbl:
        parse_stub_targets({"stubs": "typings"})
    assert caught_tbl.value.code == "invalid_type"
    with pytest.raises(TableError) as caught_tgt:
        parse_stub_targets({"stubs": {"rust": "out"}})
    assert caught_tgt.value.code == "unknown_stub_target"
    with pytest.raises(TableError) as caught_type:
        parse_stub_targets({"stubs": {"python": 1}})
    assert caught_type.value.code == "invalid_type"

    config = tmp_path / "toolroom.toml"
    for content, expected_code in (
        ('[toolroom.stubs]\nrust = "out"\n', "unknown_stub_target"),
        ('[toolroom.stubs]\npython = "../outside"\n', "invalid_stub_path"),
        ('[toolroom.stubs]\npython = "."\n', "invalid_stub_path"),
        ('[toolroom.stubs]\npython = "/abs"\n', "invalid_stub_path"),
        ('[toolroom.stubs]\npython = "   "\n', "invalid_stub_path"),
    ):
        config.write_text(content, encoding="utf-8")
        with pytest.raises(TableError) as caught:
            read_table(tmp_path)
        assert caught.value.code == expected_code, content
