"""Native Windows PE32+ trampoline: payload format, dispatch, and live execution."""

from __future__ import annotations

import hashlib
import io
import json
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from livery.toolroom.store import (
    Artifact,
    Home,
    Layout,
    Record,
    RecordDelta,
    Store,
    _engine,
    _trampoline,
    is_script_target,
    read_trampoline,
    write_trampoline,
)


def test_is_script_target_matches_windows_batch_suffixes() -> None:
    assert is_script_target(Path("basedpyright.cmd")) is True
    assert is_script_target(Path("TOOL.CMD")) is True
    assert is_script_target(Path("helper.bat")) is True
    assert is_script_target(Path("helper.BAT")) is True
    assert is_script_target(Path("git.exe")) is False
    assert is_script_target(Path("GIT.EXE")) is False
    assert is_script_target(Path("git")) is False


def test_format_command_prefix_quotes_target_and_args() -> None:
    target = Path(r"C:\Program Files\tool\bin\tool.exe")
    assert _trampoline.format_command_prefix(target) == f'"{target}"'
    assert (
        _trampoline.format_command_prefix(target, ("-c", 'print("hi there")'))
        == f'"{target}" -c "print(\\"hi there\\")"'
    )


def test_write_and_read_trampoline_round_trip_and_replace_existing(
    tmp_path: Path,
) -> None:
    target = tmp_path / "real" / "git.exe"
    target.parent.mkdir()
    target.write_bytes(b"real-binary")
    dest = tmp_path / "bin" / "git.exe"

    placed = write_trampoline(dest, target, ("--flag", "a b"))
    assert placed == dest
    raw = dest.read_bytes()
    assert raw[:2] == b"MZ"
    assert raw[-4:] == _trampoline.TRAILER_MAGIC
    parsed = read_trampoline(dest)
    assert parsed == (str(target), f'"{target}" --flag "a b"')

    # Overwriting an existing file or symlink replaces it cleanly without
    # modifying the previous symlink target.
    untouched = tmp_path / "untouched.bin"
    untouched.write_bytes(b"keep-me")
    link = tmp_path / "bin" / "linked.exe"
    try:
        link.symlink_to(untouched)
    except OSError:
        link.write_bytes(b"placeholder")
    write_trampoline(link, target)
    assert not link.is_symlink()
    assert untouched.read_bytes() == b"keep-me"
    assert read_trampoline(link) == (str(target), f'"{target}"')


def test_read_trampoline_rejects_invalid_and_malformed_trailers(tmp_path: Path) -> None:
    short = tmp_path / "short.exe"
    short.write_bytes(b"MZ123")
    assert read_trampoline(short) is None

    wrong_magic = tmp_path / "wrong_magic.exe"
    wrong_magic.write_bytes(b"MZ" + b"\x00" * 16 + b"NOPE")
    assert read_trampoline(wrong_magic) is None

    zero_len = tmp_path / "zero_len.exe"
    zero_len.write_bytes(b"MZ" + b"\x00" * 10 + struct.pack("<I", 0) + b"LSHM")
    assert read_trampoline(zero_len) is None

    oversized = tmp_path / "oversized.exe"
    oversized.write_bytes(b"MZ" + struct.pack("<I", 9999) + b"LSHM")
    assert read_trampoline(oversized) is None

    no_nul = tmp_path / "no_nul.exe"
    payload = b"missing-separator"
    no_nul.write_bytes(b"MZ" + payload + struct.pack("<I", len(payload)) + b"LSHM")
    assert read_trampoline(no_nul) is None

    empty_target = tmp_path / "empty_target.exe"
    payload = b"\x00prefix"
    empty_target.write_bytes(
        b"MZ" + payload + struct.pack("<I", len(payload)) + b"LSHM"
    )
    assert read_trampoline(empty_target) is None

    empty_prefix = tmp_path / "empty_prefix.exe"
    payload = b"target\x00"
    empty_prefix.write_bytes(
        b"MZ" + payload + struct.pack("<I", len(payload)) + b"LSHM"
    )
    assert read_trampoline(empty_prefix) is None

    bad_utf8 = tmp_path / "bad_utf8.exe"
    payload = b"\xff\xfe\x00prefix"
    bad_utf8.write_bytes(b"MZ" + payload + struct.pack("<I", len(payload)) + b"LSHM")
    assert read_trampoline(bad_utf8) is None


def test_engine_launcher_dispatches_trampoline_for_binaries_and_cmd_for_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    # Native binary gets an .exe trampoline and cleans any stale .cmd shim.
    stale_cmd = bin_dir / "git.cmd"
    stale_cmd.write_text("@echo off\r\n", encoding="utf-8")
    native_target = tmp_path / "store" / "git.exe"
    placed_exe = _engine._launcher(native_target, bin_dir / "git.exe")
    assert placed_exe == bin_dir / "git.exe"
    assert not stale_cmd.exists()
    assert read_trampoline(placed_exe) == (str(native_target), f'"{native_target}"')

    # Batch targets (.cmd / .bat) stay behind a .cmd wrapper.
    batch_target = tmp_path / "store" / "basedpyright.cmd"
    placed_cmd = _engine._launcher(batch_target, bin_dir / "basedpyright.cmd")
    assert placed_cmd == bin_dir / "basedpyright.cmd"
    assert placed_cmd.read_text(encoding="utf-8").startswith("@echo off")
    assert str(batch_target) in placed_cmd.read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="executes PE32+ binary on Windows")
def test_windows_trampoline_preserves_cmd_metacharacters_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows, a PE32+ trampoline delivers ^, %PATH%, &, and quotes unchanged."""
    script = tmp_path / "echo_argv.py"
    script.write_text(
        "import json, sys\n"
        "if sys.argv[1:2] == ['--exit']:\n"
        "    raise SystemExit(int(sys.argv[2]))\n"
        "print(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )

    tricky = [
        "origin/x^{commit}",
        'a^b %PATH% & "quoted"',
        'keep ^%USERNAME%^ & "a\\"b"',
        "",
        "plain",
    ]

    # 1. End-to-end Store.ensure + Store.link from a zip archive with symlinks refused.
    inner_exe = write_trampoline(
        tmp_path / "stage" / "echo-tool.exe", Path(sys.executable), (str(script),)
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("echo-tool-1.0.0/bin/echo-tool.exe", inner_exe.read_bytes())
    archive_bytes = buf.getvalue()
    sha = hashlib.sha256(archive_bytes).hexdigest()
    url = "https://example.invalid/echo-tool-1.0.0.zip"
    record = Record(
        "echo-tool",
        kind="download",
        hosts=("windows-x64",),
        layout=Layout(
            root="echo-tool-1.0.0",
            entry_points=("bin/echo-tool.exe",),
            paths=("bin",),
        ),
        deltas=(RecordDelta(1, "1.0.0", "", {"windows-x64": Artifact(url, sha)}),),
    )
    monkeypatch.setattr(_engine, "download", lambda _url: archive_bytes)

    def _refuse(_target: Path, _link: Path) -> None:
        raise OSError("symlinks refused here")

    monkeypatch.setattr(_engine, "symlink", _refuse)
    store = Store(Home(tmp_path / "home"), host="windows-x64")
    ensured = store.ensure(record, "1.0.0")
    (linked,) = store.link([ensured], tmp_path / "linked-bin")
    assert linked.name == "echo-tool.exe"
    assert read_trampoline(linked) is not None

    ran_linked = subprocess.run(
        [str(linked), *tricky],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran_linked.returncode == 0, ran_linked.stderr
    assert json.loads(ran_linked.stdout) == tricky

    # 2. Direct trampoline with no baked args.
    direct = write_trampoline(
        tmp_path / "bin" / "python-shim.exe", Path(sys.executable)
    )
    ran_direct = subprocess.run(
        [str(direct), str(script), *tricky],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran_direct.returncode == 0, ran_direct.stderr
    assert json.loads(ran_direct.stdout) == tricky

    # 3. No arguments passed at all.
    ran_empty = subprocess.run(
        [str(linked)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran_empty.returncode == 0, ran_empty.stderr
    assert json.loads(ran_empty.stdout) == []

    # 4. Non-zero exit code propagates unchanged.
    ran_fail = subprocess.run(
        [str(linked), "--exit", "42"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran_fail.returncode == 42
