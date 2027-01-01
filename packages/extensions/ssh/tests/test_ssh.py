"""Tests for livery-extensions-ssh: refusals first, then transport and CI wiring."""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

import livery.extensions.ssh as ssh_pkg
from livery.extensions.ssh import (
    DEFAULT_ENVIRONMENT,
    DEFAULT_HOST_KEY_CHECKING,
    DEFAULT_KEY_ENV,
    DEFAULT_PORT,
    SshError,
    SshSiteTarget,
    build_metadata_payload,
    build_site_tar,
    decode_private_key,
    deploy_ssh_site,
    is_ci,
    parse_ssh_config,
    read_ssh_config,
    redact_secrets,
    ssh_enabled,
)
from livery.extensions.ssh import _entry as entry_mod
from livery.extensions.ssh import _tasks as tasks_mod
from livery.footman import Failed
from livery.footman import _registry as registry
from livery.workshop import (
    deploy_destinations,
    resolve_destinations,
)
from livery.workshop._ci_generate import generate
from livery.workshop._credentials import all_credentials
from livery.workshop._destinations import LOCAL_FOLDER_PROVIDER
from livery.workshop._extensions import mount_extensions
from livery.workshop._forge_config import CACHE_DIR_ENV
from livery.workshop._governance import extension_governance
from livery.workshop.testing import CLAUSES, Clause, Subject

_FAKE_PEM = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n"
    "QyNTUxOQAAACBSECRETKEYPAYLOADFORTESTINGONLY1234567890AAAA==\n"
    "-----END OPENSSH PRIVATE KEY-----\n"
)
_FAKE_PEM_B64 = base64.b64encode(_FAKE_PEM.encode("utf-8")).decode("ascii")
_FAKE_KNOWN_HOSTS = "docs.example.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITESTHOSTKEY"


def _write_workspace(
    root: Path,
    extra_toml: str = "",
    *,
    extensions: tuple[str, ...] = ("ssh",),
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    ext_list = ", ".join(f'"{ext}"' for ext in extensions)
    (root / "workshop.toml").write_text(
        f'[workspace]\nname = "demo"\nextensions = [{ext_list}]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[ci]\nrunners = ["ubuntu-latest"]\npython-versions = ["3.13"]\n'
        f"{extra_toml}",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.2.3"\n'
        'description = "Demo project"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    return root


def _mount(root: Path) -> None:
    with registry.capture():
        mount_extensions(root)


def _make_fake_bin(tmp_path: Path, name: str, script_body: str) -> str:
    """Create a cross-platform fake CLI executable (POSIX script or Windows .cmd)."""
    py_path = tmp_path / f"{name}.py"
    if os.name == "nt":
        py_path.write_text(script_body, encoding="utf-8")
        cmd_path = tmp_path / f"{name}.cmd"
        cmd_path.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_path}" %*\r\n',
            encoding="utf-8",
        )
        return str(cmd_path)
    py_path.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
    os.chmod(py_path, 0o755)
    return str(py_path)


def _fake_ssh_harness(
    tmp_path: Path,
    *,
    fail_on_call: int = 0,
    fail_stderr: str = "remote command error",
    name: str = "fake_ssh",
) -> tuple[str, Path]:
    """Create a fake ssh executable recording args, stdin, key mode, and key path."""
    log_dir = tmp_path / f"{name}_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    body = f"""
import json
import os
import stat
import sys
from pathlib import Path

log_dir = Path({str(log_dir)!r})
calls_file = log_dir / "calls.jsonl"
existing = (
    calls_file.read_text(encoding="utf-8").splitlines()
    if calls_file.exists()
    else []
)
idx = len(existing) + 1
args = sys.argv[1:]
stdin_bytes = sys.stdin.buffer.read()
stdin_path = log_dir / f"stdin_{{idx}}.bin"
stdin_path.write_bytes(stdin_bytes)

key_path = ""
key_mode = None
kh_path = ""
kh_content = ""
for i, arg in enumerate(args):
    if arg == "-i" and i + 1 < len(args):
        key_path = args[i + 1]
        if os.path.isfile(key_path):
            key_mode = stat.S_IMODE(os.stat(key_path).st_mode) & 0o777
    if arg.startswith("UserKnownHostsFile="):
        kh_path = arg.split("=", 1)[1]
        if os.path.isfile(kh_path):
            kh_content = Path(kh_path).read_text(encoding="utf-8")

record = {{
    "call": idx,
    "args": args,
    "remote_cmd": args[-1] if args else "",
    "stdin_file": str(stdin_path),
    "stdin_size": len(stdin_bytes),
    "key_path": key_path,
    "key_mode": key_mode,
    "kh_path": kh_path,
    "kh_content": kh_content,
}}
with calls_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\\n")

fail_on = {fail_on_call!r}
if fail_on and idx == fail_on:
    sys.stderr.write({fail_stderr!r})
    raise SystemExit(23)
"""
    exe = _make_fake_bin(tmp_path, name, body)
    return exe, log_dir


def _fake_keyscan_harness(
    tmp_path: Path,
    *,
    stdout_text: str = f"{_FAKE_KNOWN_HOSTS}\n",
    exit_code: int = 0,
    stderr_text: str = "",
    name: str = "fake_keyscan",
) -> tuple[str, Path]:
    log_file = tmp_path / f"{name}_args.json"
    body = f"""
import json
import sys
from pathlib import Path

Path({str(log_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
sys.stdout.write({stdout_text!r})
sys.stderr.write({stderr_text!r})
raise SystemExit({exit_code!r})
"""
    return _make_fake_bin(tmp_path, name, body), log_file


def _read_calls(log_dir: Path) -> list[dict[str, object]]:
    calls_file = log_dir / "calls.jsonl"
    if not calls_file.is_file():
        return []
    return [
        json.loads(line)
        for line in calls_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# 1. Extension conformance and public exports.


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_ssh_extension_conformance(clause: Clause, tmp_path: Path) -> None:
    root = _write_workspace(tmp_path / "conf")
    _mount(root)
    subject = Subject("livery.extensions.ssh", steps=())
    assert clause.judge(subject) == []


def test_public_surface_and_lazy_getattr() -> None:
    for name in ssh_pkg.__all__:
        assert hasattr(ssh_pkg, name), name
    with pytest.raises(AttributeError, match="no_such_attr"):
        ssh_pkg.no_such_attr  # noqa: B018


# 2. Contract parsing and refusals FIRST.


def test_contract_refusals_and_validation() -> None:
    # Bad root [ssh] fields.
    with pytest.raises(Failed, match="must not start with '-'"):
        parse_ssh_config({"ssh": {"host": "-oProxyCommand=evil"}})
    with pytest.raises(Failed, match="whitespace or control"):
        parse_ssh_config({"ssh": {"host": "bad host"}})
    with pytest.raises(Failed, match="whitespace or control"):
        parse_ssh_config({"ssh": {"user": "bad\nuser"}})
    with pytest.raises(Failed, match=r"1\.\.65535"):
        parse_ssh_config({"ssh": {"port": 0}})
    with pytest.raises(Failed, match=r"1\.\.65535"):
        parse_ssh_config({"ssh": {"port": 70000}})
    with pytest.raises(Failed, match=r"1\.\.65535"):
        parse_ssh_config({"ssh": {"port": True}})
    with pytest.raises(Failed, match="absolute POSIX path"):
        parse_ssh_config({"ssh": {"remote-root": "srv/docs"}})
    with pytest.raises(Failed, match="control characters"):
        parse_ssh_config({"ssh": {"remote-root": "/srv/docs\n"}})
    with pytest.raises(Failed, match="must not contain"):
        parse_ssh_config({"ssh": {"remote-root": "/srv/../etc"}})
    with pytest.raises(Failed, match="refusing to target filesystem root"):
        parse_ssh_config({"ssh": {"remote-root": "/"}})
    with pytest.raises(Failed, match="environment variable name"):
        parse_ssh_config({"ssh": {"key-env": "BAD VAR"}})
    with pytest.raises(Failed, match="must be one of strict, accept-new"):
        parse_ssh_config({"ssh": {"host-key-checking": "no"}})
    with pytest.raises(Failed, match="expected a boolean"):
        parse_ssh_config({"ssh": {"atomic": "yes"}})
    with pytest.raises(Failed, match="expected a boolean"):
        parse_ssh_config({"ssh": {"metadata": "yes"}})
    with pytest.raises(Failed, match="expected a boolean"):
        parse_ssh_config({"ssh": {"enabled": "yes"}})
    with pytest.raises(Failed, match="NUL bytes"):
        parse_ssh_config({"ssh": {"post-command": "echo hi\x00"}})

    # Bad [[destinations.site]] shapes and entries.
    with pytest.raises(Failed, match="expected an array of tables"):
        parse_ssh_config({"destinations": {"site": "bad"}})
    with pytest.raises(Failed, match="expected a table"):
        parse_ssh_config({"destinations": {"site": ["bad"]}})
    with pytest.raises(Failed, match="missing required 'name'"):
        parse_ssh_config({"destinations": {"site": [{"provider": "ssh", "path": "s"}]}})
    with pytest.raises(Failed, match="missing required 'path'"):
        parse_ssh_config({"destinations": {"site": [{"provider": "ssh", "name": "d"}]}})
    with pytest.raises(Failed, match="expected a table"):
        parse_ssh_config(
            {
                "destinations": {
                    "site": [
                        {
                            "provider": "ssh",
                            "name": "d",
                            "path": "site",
                            "options": "bad",
                        }
                    ]
                }
            }
        )
    with pytest.raises(Failed, match="duplicate SSH site target name"):
        parse_ssh_config(
            {
                "ssh": {"host": "h", "user": "u", "remote-root": "/srv/docs"},
                "workspace": {"name": "app"},
                "destinations": {
                    "site": [
                        {"provider": "ssh", "name": "docs", "path": "site"},
                        {"provider": "ssh", "name": "docs", "path": "site2"},
                    ]
                },
            }
        )

    # Missing host / user / remote-path and traversal refusals on target options.
    with pytest.raises(Failed, match="missing required 'host'"):
        parse_ssh_config(
            {"destinations": {"site": [{"provider": "ssh", "name": "d", "path": "s"}]}}
        )
    with pytest.raises(Failed, match="missing required 'user'"):
        parse_ssh_config(
            {
                "ssh": {"host": "docs.example.com"},
                "destinations": {
                    "site": [{"provider": "ssh", "name": "d", "path": "s"}]
                },
            }
        )
    with pytest.raises(Failed, match="missing 'remote-path'"):
        parse_ssh_config(
            {
                "ssh": {"host": "docs.example.com", "user": "deploy"},
                "destinations": {
                    "site": [{"provider": "ssh", "name": "d", "path": "s"}]
                },
            }
        )
    with pytest.raises(Failed, match="workspace name is unknown"):
        parse_ssh_config(
            {
                "ssh": {
                    "host": "docs.example.com",
                    "user": "deploy",
                    "remote-root": "/srv/docs",
                },
                "destinations": {
                    "site": [{"provider": "ssh", "name": "d", "path": "s"}]
                },
            }
        )
    with pytest.raises(Failed, match="requires \\[ssh\\] remote-root"):
        parse_ssh_config(
            {
                "ssh": {"host": "docs.example.com", "user": "deploy"},
                "destinations": {
                    "site": [
                        {
                            "provider": "ssh",
                            "name": "d",
                            "path": "s",
                            "options": {"remote-path": "my-app"},
                        }
                    ]
                },
            }
        )
    with pytest.raises(Failed, match="must not contain"):
        parse_ssh_config(
            {
                "ssh": {
                    "host": "docs.example.com",
                    "user": "deploy",
                    "remote-root": "/srv/docs",
                },
                "destinations": {
                    "site": [
                        {
                            "provider": "ssh",
                            "name": "d",
                            "path": "s",
                            "options": {"remote-path": "../escape"},
                        }
                    ]
                },
            }
        )
    with pytest.raises(Failed, match="control characters"):
        parse_ssh_config(
            {
                "ssh": {
                    "host": "docs.example.com",
                    "user": "deploy",
                    "remote-root": "/srv/docs",
                },
                "destinations": {
                    "site": [
                        {
                            "provider": "ssh",
                            "name": "d",
                            "path": "s",
                            "options": {"remote-path": "app\x00bad"},
                        }
                    ]
                },
            }
        )
    with pytest.raises(Failed, match="relative remote path cannot be empty"):
        parse_ssh_config(
            {
                "ssh": {
                    "host": "docs.example.com",
                    "user": "deploy",
                    "remote-root": "/srv/docs",
                },
                "workspace": {"name": "///"},
                "destinations": {
                    "site": [{"provider": "ssh", "name": "d", "path": "s"}]
                },
            }
        )
    with pytest.raises(Failed, match="refusing to target filesystem root"):
        parse_ssh_config(
            {
                "ssh": {"host": "docs.example.com", "user": "deploy"},
                "destinations": {
                    "site": [
                        {
                            "provider": "ssh",
                            "name": "d",
                            "path": "s",
                            "options": {"remote-path": "/"},
                        }
                    ]
                },
            }
        )


def test_contract_inheritance_overrides_and_read_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = parse_ssh_config(
        {
            "workspace": {"name": "scanner"},
            "ssh": {
                "host": "docs.example.com",
                "user": "deploy",
                "port": 2222,
                "remote-root": "/srv/docs",
                "environment": "internal-docs",
                "key-env": "DOCS_SSH_KEY",
                "known-hosts": _FAKE_KNOWN_HOSTS,
                "known-hosts-env": "DOCS_KNOWN_HOSTS",
                "host-key-checking": "strict",
                "atomic": True,
                "post-command": "python3 {remote_root}/gen.py {remote_path}",
                "metadata": True,
            },
            "destinations": {
                "site": [
                    # Non-ssh provider and disabled entries are ignored.
                    {"name": "gh", "path": "site", "provider": "pages"},
                    {
                        "name": "off",
                        "path": "site",
                        "provider": "ssh",
                        "enabled": False,
                    },
                    # Omitted remote-path joins remote-root + workspace name.
                    {"name": "default-target", "path": "site", "provider": "ssh"},
                    # Relative remote-path joins remote-root + relative.
                    {
                        "name": "rel-target",
                        "path": "dist",
                        "provider": "ssh",
                        "options": {"remote-path": "custom/sub"},
                    },
                    # Absolute remote-path stands alone and overrides all options.
                    {
                        "name": "abs-target",
                        "path": "out",
                        "provider": "ssh",
                        "environment": "staging-ssh",
                        "options": {
                            "host": "alt.example.com",
                            "user": "altuser",
                            "port": 2200,
                            "remote-path": "/var/www/alt/",
                            "key-env": "ALT_KEY",
                            "known-hosts": "",
                            "known-hosts-env": "ALT_KH",
                            "host-key-checking": "accept-new",
                            "atomic": False,
                            "post-command": "echo done",
                            "metadata": False,
                        },
                    },
                ]
            },
        }
    )
    assert cfg.enabled is True
    assert cfg.port == 2222
    assert cfg.environment == "internal-docs"
    assert len(cfg.targets) == 3

    t0, t1, t2 = cfg.targets
    assert t0.remote_path == "/srv/docs/scanner"
    assert t0.host == "docs.example.com"
    assert t0.user == "deploy"
    assert t0.port == 2222
    assert t0.key_env == "DOCS_SSH_KEY"
    assert t0.metadata is True
    assert t0.atomic is True

    assert t1.remote_path == "/srv/docs/custom/sub"

    assert t2.remote_path == "/var/www/alt"
    assert t2.host == "alt.example.com"
    assert t2.user == "altuser"
    assert t2.port == 2200
    assert t2.key_env == "ALT_KEY"
    assert t2.known_hosts == ""
    assert t2.known_hosts_env == "ALT_KH"
    assert t2.host_key_checking == "accept-new"
    assert t2.atomic is False
    assert t2.post_command == "echo done"
    assert t2.metadata is False
    assert t2.environment == "staging-ssh"

    # Explicit enabled=false and fallback workspace name when [workspace] has no name.
    disabled = parse_ssh_config(
        {"workspace": {}, "ssh": {"enabled": False}},
        default_workspace_name="fallback-ws",
    )
    assert disabled.enabled is False
    assert disabled.environment == DEFAULT_ENVIRONMENT
    assert disabled.key_env == DEFAULT_KEY_ENV
    assert disabled.port == DEFAULT_PORT
    assert disabled.host_key_checking == DEFAULT_HOST_KEY_CHECKING

    # Empty [workspace] table falls back to default_workspace_name for remote-path.
    fallback_cfg = parse_ssh_config(
        {
            "workspace": {},
            "ssh": {"host": "h", "user": "u", "remote-root": "/srv/docs"},
            "destinations": {
                "site": [{"name": "docs", "path": "site", "provider": "ssh"}]
            },
        },
        default_workspace_name="fallback-ws",
    )
    assert fallback_cfg.targets[0].remote_path == "/srv/docs/fallback-ws"

    # read_ssh_config inherits [defaults.ssh] from <org>/workshop-config!
    cache_root = tmp_path / "wc-cache"
    monkeypatch.setenv(CACHE_DIR_ENV, str(cache_root))
    root = _write_workspace(
        tmp_path / "repo-a",
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "ssh"\n'
        ),
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "repo-a"\nextensions = ["ssh"]\n\n'
        '[forge]\nkind = "gitea"\nowner = "humain"\nurl = "http://localhost:3000"\n\n'
        '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "ssh"\n',
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(root)], check=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "add",
            "origin",
            "http://localhost:3000/humain/repo-a.git",
        ],
        check=True,
    )
    wc_dir = cache_root / "LOCALHOST_3000" / "humain" / "workshop-config"
    wc_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(wc_dir)], check=True
    )
    subprocess.run(["git", "-C", str(wc_dir), "config", "user.name", "T"], check=True)
    subprocess.run(
        ["git", "-C", str(wc_dir), "config", "user.email", "t@e.invalid"], check=True
    )
    subprocess.run(
        ["git", "-C", str(wc_dir), "config", "commit.gpgsign", "false"], check=True
    )
    (wc_dir / "config.toml").write_text(
        "[defaults.ssh]\n"
        'host = "docs.humain-studios.com"\n'
        'user = "docs"\n'
        'remote-root = "/srv/docs"\n'
        f'known-hosts = "{_FAKE_KNOWN_HOSTS}"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(wc_dir), "add", "config.toml"], check=True)
    subprocess.run(["git", "-C", str(wc_dir), "commit", "-q", "-m", "seed"], check=True)

    loaded = read_ssh_config(root)
    assert loaded.enabled is True
    assert ssh_enabled(root) is True
    assert loaded.targets[0].host == "docs.humain-studios.com"
    assert loaded.targets[0].remote_path == "/srv/docs/repo-a"


# 3. Key decoding, secret redaction, metadata, and tar builder tests.


def test_key_decoding_redaction_metadata_and_tar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Refusals first: empty, truncated PEM, invalid base64, base64 of non-PEM.
    with pytest.raises(SshError, match="empty"):
        decode_private_key("   ")
    with pytest.raises(SshError, match="END marker"):
        decode_private_key("-----BEGIN OPENSSH PRIVATE KEY-----\nSUPERSECRET123")
    with pytest.raises(SshError, match="neither a PEM"):
        decode_private_key("not!!valid!!base64@@")
    non_pem_b64 = base64.b64encode(b"plain text secret").decode("ascii")
    with pytest.raises(SshError, match="not a valid PEM"):
        decode_private_key(non_pem_b64)

    # Ensure key material is never echoed in errors.
    with pytest.raises(SshError) as exc_info:
        decode_private_key("-----BEGIN OPENSSH PRIVATE KEY-----\nLEAKME_TOKEN_999")
    assert "LEAKME_TOKEN_999" not in str(exc_info.value)

    # Raw PEM (with CRLF) and multiline base64 PEM both normalize cleanly.
    crlf_pem = _FAKE_PEM.replace("\n", "\r\n")
    assert decode_private_key(crlf_pem) == _FAKE_PEM.encode("utf-8")
    multiline_b64 = _FAKE_PEM_B64[:40] + "\n  " + _FAKE_PEM_B64[40:]
    assert decode_private_key(multiline_b64) == _FAKE_PEM.encode("utf-8")

    # Secret redaction removes full secret, trimmed secret, and inner PEM lines.
    leaked = (
        f"err: {_FAKE_PEM_B64} and"
        " QyNTUxOQAAACBSECRETKEYPAYLOADFORTESTINGONLY1234567890AAAA=="
    )
    cleaned = redact_secrets(leaked, ["", f" {_FAKE_PEM_B64} ", _FAKE_PEM])
    assert _FAKE_PEM_B64 not in cleaned
    assert "SECRETKEYPAYLOADFORTESTINGONLY" not in cleaned
    assert "<redacted>" in cleaned

    # is_ci checks CI env vars and defaults to os.environ.
    assert is_ci({}) is False
    assert is_ci({"GITHUB_ACTIONS": "true"}) is True
    assert is_ci({"GITEA_ACTIONS": "true"}) is True
    assert is_ci({"GITLAB_CI": "true"}) is True
    monkeypatch.setenv("CI", "1")
    assert is_ci() is True
    monkeypatch.delenv("CI")

    # Metadata payload across GitHub Actions, GitLab CI, and fallback/corrupt TOML.
    target = SshSiteTarget(
        name="docs",
        path="site",
        host="docs.example.com",
        user="deploy",
        remote_path="/srv/docs/demo",
        metadata=True,
    )
    ws = _write_workspace(tmp_path / "meta-ws")
    gh_meta = build_metadata_payload(
        ws,
        target,
        environ={
            "GITHUB_SERVER_URL": "https://gitea.example.com/",
            "GITHUB_REPOSITORY": "humain/demo",
            "GITHUB_SHA": "abc123def",
        },
    )
    assert gh_meta["name"] == "demo"
    assert gh_meta["version"] == "1.2.3"
    assert gh_meta["description"] == "Demo project"
    assert (
        gh_meta["commit_url"]
        == "https://gitea.example.com/humain/demo/commit/abc123def"
    )
    assert gh_meta["last_updated"].endswith("Z")

    gl_meta = build_metadata_payload(
        None,
        target,
        environ={
            "CI_PROJECT_URL": "https://gitlab.example.com/acme/demo",
            "CI_COMMIT_SHA": "deadbeef",
        },
    )
    assert gl_meta["name"] == "docs"
    assert gl_meta["version"] == "0.0.0"
    assert (
        gl_meta["commit_url"]
        == "https://gitlab.example.com/acme/demo/-/commit/deadbeef"
    )

    corrupt_ws = tmp_path / "corrupt-ws"
    corrupt_ws.mkdir()
    (corrupt_ws / "workshop.toml").write_text("[[[not toml", encoding="utf-8")
    fallback_meta = build_metadata_payload(corrupt_ws, target, environ={})
    assert fallback_meta["commit_url"] == ""
    assert fallback_meta["name"] == "docs"

    # build_site_tar refuses missing directory, skips .git, injects metadata in memory.
    with pytest.raises(SshError, match="does not exist"):
        build_site_tar(tmp_path / "missing-site")

    site_dir = tmp_path / "site"
    (site_dir / ".git").mkdir(parents=True)
    (site_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (site_dir / "assets").mkdir()
    (site_dir / "index.html").write_text("<h1>Hello</h1>", encoding="utf-8")
    (site_dir / "assets" / "app.css").write_text("body{}", encoding="utf-8")
    (site_dir / "metadata.json").write_text('{"old": true}\n', encoding="utf-8")

    tar_bytes, count = build_site_tar(site_dir, metadata=gh_meta)
    assert count == 3  # index.html, assets/app.css, injected metadata.json
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r") as tf:
        names = tf.getnames()
        assert names == ["assets/app.css", "index.html", "metadata.json"]
        extracted_meta = tf.extractfile("metadata.json")
        assert extracted_meta is not None
        parsed_meta = json.loads(extracted_meta.read().decode("utf-8"))
        assert parsed_meta["version"] == "1.2.3"
    # Local source directory metadata.json was NOT mutated!
    assert json.loads((site_dir / "metadata.json").read_text("utf-8")) == {"old": True}


# 4. Transport refusals and happy paths with fake ssh / ssh-keyscan harness.


def test_transport_refusals_host_key_ci_key_and_remote_failures(
    tmp_path: Path,
) -> None:
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<h1>Hi</h1>", encoding="utf-8")

    # 1. Strict mode with key in env and NO known-hosts refuses before connecting.
    strict_target = SshSiteTarget(
        name="docs",
        path="site",
        host="docs.example.com",
        user="deploy",
        remote_path="/srv/docs/demo",
        host_key_checking="strict",
    )
    ssh_exe, log_dir = _fake_ssh_harness(tmp_path, name="ssh_strict_refuse")
    with pytest.raises(SshError, match="requires 'known-hosts' or 'known-hosts-env'"):
        deploy_ssh_site(
            site,
            strict_target,
            environ={"SSH_DEPLOY_KEY": _FAKE_PEM_B64},
            ssh_bin=ssh_exe,
        )
    assert _read_calls(log_dir) == []

    # 2. Missing key in CI refuses before connecting.
    with pytest.raises(SshError, match="SSH private key is required in CI"):
        deploy_ssh_site(
            site,
            strict_target,
            environ={"CI": "true"},
            ssh_bin=ssh_exe,
        )
    assert _read_calls(log_dir) == []

    # 3. Missing ssh binary raises SshError cleanly.
    target_with_kh = SshSiteTarget(
        name="docs",
        path="site",
        host="docs.example.com",
        user="deploy",
        remote_path="/srv/docs/demo",
        known_hosts=_FAKE_KNOWN_HOSTS,
    )
    with pytest.raises(SshError, match="failed to execute ssh"):
        deploy_ssh_site(
            site,
            target_with_kh,
            environ={"SSH_DEPLOY_KEY": _FAKE_PEM},
            ssh_bin=str(tmp_path / "no-such-ssh-binary"),
        )

    # 4. Failing ssh-keyscan under accept-new refuses before ssh.
    bad_ks, _ = _fake_keyscan_harness(
        tmp_path,
        stdout_text="",
        exit_code=1,
        stderr_text="connection refused",
        name="bad_ks",
    )
    accept_target = SshSiteTarget(
        name="docs",
        path="site",
        host="docs.example.com",
        user="deploy",
        remote_path="/srv/docs/demo",
        port=2222,
        host_key_checking="accept-new",
    )
    with pytest.raises(SshError, match=r"ssh-keyscan failed.*connection refused"):
        deploy_ssh_site(
            site,
            accept_target,
            environ={"SSH_DEPLOY_KEY": _FAKE_PEM_B64},
            ssh_bin=ssh_exe,
            keyscan_bin=bad_ks,
        )
    assert _read_calls(log_dir) == []

    # 5. Atomic staging unpack failure aborts BEFORE swap, cleans staging, redacts key!
    fail_unpack_exe, fail_unpack_logs = _fake_ssh_harness(
        tmp_path,
        fail_on_call=1,
        fail_stderr=f"disk full {_FAKE_PEM_B64}",
        name="ssh_fail_unpack",
    )
    with pytest.raises(SshError) as exc_info:
        deploy_ssh_site(
            site,
            target_with_kh,
            environ={"SSH_DEPLOY_KEY": _FAKE_PEM_B64},
            ssh_bin=fail_unpack_exe,
        )
    err_msg = str(exc_info.value)
    assert "remote staging unpack failed (exit 23)" in err_msg
    assert _FAKE_PEM_B64 not in err_msg
    assert "<redacted>" in err_msg
    calls = _read_calls(fail_unpack_logs)
    # Call 1 = staging unpack; Call 2 = staging cleanup (NO swap call!).
    assert len(calls) == 2
    assert "tar -xf - -C" in str(calls[0]["remote_cmd"])
    assert str(calls[1]["remote_cmd"]).startswith("rm -rf ")
    assert "mv " not in str(calls[1]["remote_cmd"])
    # Temp key file was deleted on error exit!
    assert not Path(str(calls[0]["key_path"])).exists()

    # 6. Atomic swap failure raises SshError.
    fail_swap_exe, _ = _fake_ssh_harness(
        tmp_path, fail_on_call=2, fail_stderr="mv denied", name="ssh_fail_swap"
    )
    with pytest.raises(SshError, match=r"remote atomic swap failed.*mv denied"):
        deploy_ssh_site(
            site,
            target_with_kh,
            environ={"SSH_DEPLOY_KEY": _FAKE_PEM},
            ssh_bin=fail_swap_exe,
        )

    # 7. Post-command failure raises SshError after swap.
    post_target = SshSiteTarget(
        name="docs",
        path="site",
        host="docs.example.com",
        user="deploy",
        remote_path="/srv/docs/demo",
        known_hosts=_FAKE_KNOWN_HOSTS,
        post_command="python3 /srv/docs/gen.py",
    )
    fail_post_exe, _ = _fake_ssh_harness(
        tmp_path, fail_on_call=3, fail_stderr="", name="ssh_fail_post"
    )
    with pytest.raises(SshError, match=r"remote post-command failed \(exit 23\)$"):
        deploy_ssh_site(
            site,
            post_target,
            environ={"SSH_DEPLOY_KEY": _FAKE_PEM},
            ssh_bin=fail_post_exe,
        )


def test_transport_happy_paths_atomic_inplace_accept_new_and_ambient(
    tmp_path: Path,
) -> None:
    root = _write_workspace(tmp_path / "ws")
    site = root / "site"
    site.mkdir()
    (site / "index.html").write_text("<h1>Docs</h1>", encoding="utf-8")

    # 1. Dry-run builds tar + metadata without invoking ssh.
    dry_ssh, dry_logs = _fake_ssh_harness(tmp_path, name="ssh_dry")
    atomic_target = SshSiteTarget(
        name="docs",
        path="site",
        host="docs.example.com",
        user="deploy",
        remote_path="/srv/docs/demo",
        remote_root="/srv/docs",
        port=2222,
        key_env="DOCS_SSH_KEY",
        known_hosts_env="DOCS_KNOWN_HOSTS",
        atomic=True,
        post_command="python3 {remote_root}/generate-index.py {remote_path}",
        metadata=True,
    )
    dry_res = deploy_ssh_site(
        site,
        atomic_target,
        root=root,
        environ={},
        dry_run=True,
        ssh_bin=dry_ssh,
    )
    assert dry_res.dry_run is True
    assert dry_res.files_count == 2  # index.html + metadata.json
    assert dry_res.total_bytes > 0
    assert dry_res.metadata_written is True
    assert dry_res.post_command_ran is False
    assert _read_calls(dry_logs) == []

    # 2. Full atomic deploy with base64 key + known_hosts_env + metadata + post-command.
    ssh_exe, log_dir = _fake_ssh_harness(tmp_path, name="ssh_atomic")
    res = deploy_ssh_site(
        site,
        atomic_target,
        root=root,
        environ={
            "DOCS_SSH_KEY": _FAKE_PEM_B64,
            "DOCS_KNOWN_HOSTS": _FAKE_KNOWN_HOSTS,
            "GITHUB_SERVER_URL": "https://gitea.humain-studios.com",
            "GITHUB_REPOSITORY": "humain/demo",
            "GITHUB_SHA": "0123456789abcdef",
        },
        ssh_bin=ssh_exe,
    )
    assert res.dry_run is False
    assert res.files_count == 2
    assert res.atomic is True
    assert res.metadata_written is True
    assert res.post_command_ran is True
    calls = _read_calls(log_dir)
    assert len(calls) == 3

    # Verify ssh flags, 0o600 key perms (on POSIX), known_hosts, and temp cleanup.
    args0 = calls[0]["args"]
    assert isinstance(args0, list)
    assert "-o" in args0 and "BatchMode=yes" in args0
    assert "-p" in args0 and "2222" in args0
    assert "IdentitiesOnly=yes" in args0
    assert "StrictHostKeyChecking=yes" in args0
    assert calls[0]["kh_content"] == f"{_FAKE_KNOWN_HOSTS}\n"
    if os.name != "nt":
        assert calls[0]["key_mode"] == 0o600
    assert not Path(str(calls[0]["key_path"])).exists()
    assert not Path(str(calls[0]["kh_path"])).exists()

    # Verify streamed tar archive received on stdin of call 1!
    stdin_file = Path(str(calls[0]["stdin_file"]))
    with tarfile.open(fileobj=io.BytesIO(stdin_file.read_bytes()), mode="r") as tf:
        assert tf.getnames() == ["index.html", "metadata.json"]
        meta_fh = tf.extractfile("metadata.json")
        assert meta_fh is not None
        meta_doc = json.loads(meta_fh.read().decode("utf-8"))
        assert meta_doc["name"] == "demo"
        assert (
            meta_doc["commit_url"]
            == "https://gitea.humain-studios.com/humain/demo/commit/0123456789abcdef"
        )
    # Local site dir was NOT mutated with metadata.json!
    assert not (site / "metadata.json").exists()

    # Verify atomic command ordering: staging unpack -> swap -> post-command.
    assert ".livery-staging-" in str(calls[0]["remote_cmd"])
    assert "tar -xf - -C" in str(calls[0]["remote_cmd"])
    assert ".livery-prev-" in str(calls[1]["remote_cmd"])
    assert "mv " in str(calls[1]["remote_cmd"])
    assert str(calls[2]["remote_cmd"]) == (
        "python3 /srv/docs/generate-index.py /srv/docs/demo"
    )

    # 3. In-place (atomic = False) + accept-new with fake ssh-keyscan.
    ks_exe, ks_args_file = _fake_keyscan_harness(tmp_path, name="ok_ks")
    ip_ssh, ip_logs = _fake_ssh_harness(tmp_path, name="ssh_inplace")
    inplace_target = SshSiteTarget(
        name="docs",
        path="site",
        host="docs.example.com",
        user="deploy",
        remote_path="/srv/docs/demo",
        port=2222,
        host_key_checking="accept-new",
        atomic=False,
        post_command="echo static-cmd",
    )
    res_ip = deploy_ssh_site(
        site,
        inplace_target,
        environ={"SSH_DEPLOY_KEY": _FAKE_PEM},
        ssh_bin=ip_ssh,
        keyscan_bin=ks_exe,
    )
    assert res_ip.atomic is False
    assert res_ip.post_command_ran is True
    assert json.loads(ks_args_file.read_text("utf-8")) == [
        "-H",
        "-p",
        "2222",
        "docs.example.com",
    ]
    ip_calls = _read_calls(ip_logs)
    assert len(ip_calls) == 2
    ip_args = ip_calls[0]["args"]
    assert isinstance(ip_args, list)
    assert "StrictHostKeyChecking=accept-new" in ip_args
    assert (
        "rm -rf /srv/docs/demo && mkdir -p /srv/docs/demo"
        " && tar -xf - -C /srv/docs/demo"
    ) in str(ip_calls[0]["remote_cmd"])
    assert str(ip_calls[1]["remote_cmd"]) == "echo static-cmd"

    # 3b. accept-new on default port 22 omits -p from ssh-keyscan.
    ks22_exe, ks22_args_file = _fake_keyscan_harness(tmp_path, name="ok_ks22")
    ip22_ssh, _ = _fake_ssh_harness(tmp_path, name="ssh_inplace22")
    res_ks22 = deploy_ssh_site(
        site,
        SshSiteTarget(
            name="docs",
            path="site",
            host="docs.example.com",
            user="deploy",
            remote_path="/srv/docs/demo",
            port=22,
            host_key_checking="accept-new",
            atomic=False,
        ),
        environ={"SSH_DEPLOY_KEY": _FAKE_PEM},
        ssh_bin=ip22_ssh,
        keyscan_bin=ks22_exe,
    )
    assert res_ks22.port == 22
    assert json.loads(ks22_args_file.read_text("utf-8")) == ["-H", "docs.example.com"]

    # 4. Ambient local fallback (no key in env, not in CI): invokes ssh without -i.
    amb_ssh, amb_logs = _fake_ssh_harness(tmp_path, name="ssh_ambient")
    amb_target = SshSiteTarget(
        name="docs",
        path="site",
        host="docs.example.com",
        user="deploy",
        remote_path="/srv/docs/demo",
        atomic=False,
    )
    res_amb = deploy_ssh_site(site, amb_target, environ={}, ssh_bin=amb_ssh)
    assert res_amb.files_count == 1
    amb_calls = _read_calls(amb_logs)
    assert len(amb_calls) == 1
    amb_args = amb_calls[0]["args"]
    assert isinstance(amb_args, list)
    assert "-i" not in amb_args
    assert "StrictHostKeyChecking=yes" in amb_args


# 5. Entry CLI, tasks, fm deploy, lodge local-folder takeover, and CI generation.


def test_entry_cli_tasks_and_deploy_destination_seam(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Missing and unreadable workshop.toml refuse cleanly.
    empty_dir = tmp_path / "no-ws"
    empty_dir.mkdir()
    assert entry_mod.main(["--root", str(empty_dir)]) == 1
    assert "no workshop.toml" in capsys.readouterr().err

    bad_ws = tmp_path / "bad-toml"
    bad_ws.mkdir()
    (bad_ws / "workshop.toml").write_text("[[[invalid", encoding="utf-8")
    assert entry_mod.main(["--root", str(bad_ws)]) == 1
    assert "cannot read" in capsys.readouterr().err

    # Deploy policy mode = "off" and mode = "local" skip SSH connections.
    for mode in ("off", "local"):
        pol_ws = _write_workspace(
            tmp_path / f"pol-{mode}",
            extra_toml=(
                f'\n[deploy]\nmode = "{mode}"\n\n'
                '[ssh]\nhost = "h"\nuser = "u"\nremote-root = "/srv/docs"\n'
                '[[destinations.site]]\nname = "docs"\n'
                'path = "site"\nprovider = "ssh"\n'
            ),
        )
        assert entry_mod.deploy_ssh_targets(pol_ws) == ()
        assert f"mode = '{mode}'" in capsys.readouterr().out

    # [ssh] enabled = false skips cleanly.
    off_ws = _write_workspace(
        tmp_path / "ssh-off",
        extra_toml=(
            "\n[ssh]\nenabled = false\n"
            'host = "h"\nuser = "u"\nremote-root = "/srv/docs"\n'
            '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "ssh"\n'
        ),
    )
    assert entry_mod.deploy_ssh_targets(off_ws) == ()
    assert "enabled = false" in capsys.readouterr().out

    # No ssh targets configured prints message and exits 0.
    no_targets_ws = _write_workspace(tmp_path / "no-targets")
    assert entry_mod.main(["--root", str(no_targets_ws)]) == 0
    assert "no ssh site targets configured" in capsys.readouterr().out

    # Full workspace with two targets (atomic and in-place).
    root = _write_workspace(
        tmp_path / "full-ws",
        extra_toml=(
            "\n[ssh]\n"
            'host = "docs.example.com"\n'
            'user = "deploy"\n'
            'remote-root = "/srv/docs"\n'
            f'known-hosts = "{_FAKE_KNOWN_HOSTS}"\n\n'
            '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "ssh"\n\n'
            '[[destinations.site]]\nname = "raw"\npath = "raw"\nprovider = "ssh"\n'
            '[destinations.site.options]\nremote-path = "raw"\natomic = false\n'
        ),
    )
    (root / "site").mkdir()
    (root / "site" / "index.html").write_text("<h1>Docs</h1>", encoding="utf-8")
    (root / "raw").mkdir()
    (root / "raw" / "index.html").write_text("<h1>Raw</h1>", encoding="utf-8")

    # Dry-run CLI succeeds without credentials.
    assert entry_mod.main(["--root", str(root), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "ssh docs (ssh://deploy@docs.example.com:22/srv/docs/demo): dry-run" in out
    assert "ssh raw (ssh://deploy@docs.example.com:22/srv/docs/raw): dry-run" in out

    # Unknown target refuses.
    assert entry_mod.main(["--root", str(root), "--target", "nope"]) == 1
    assert "unknown SSH site target 'nope'" in capsys.readouterr().err

    # Missing source dir turns SshError into Failed / exit 1.
    missing_src_ws = _write_workspace(
        tmp_path / "missing-src",
        extra_toml=(
            '\n[ssh]\nhost = "h"\nuser = "u"\nremote-root = "/srv/docs"\n'
            '[[destinations.site]]\nname = "docs"\npath = "nope"\nprovider = "ssh"\n'
        ),
    )
    assert entry_mod.main(["--root", str(missing_src_ws), "--dry-run"]) == 1
    assert "does not exist" in capsys.readouterr().err

    # Live deploy_ssh_targets and deploy_destination with fake ssh.
    ssh_exe, _ = _fake_ssh_harness(tmp_path, name="ssh_entry")
    live_res = entry_mod.deploy_ssh_targets(
        root,
        environ={"SSH_DEPLOY_KEY": _FAKE_PEM_B64},
        ssh_bin=ssh_exe,
    )
    assert len(live_res) == 2
    out = capsys.readouterr().out
    assert "(atomic)" in out and "(in-place)" in out

    # deploy_destination seam: happy path, skipped path, unsupported provider refusal.
    from livery.workshop_sdk import DeployTarget

    _mount(root)
    by_name = {item.name: item for item in resolve_destinations(root)}
    sdk_docs = DeployTarget(
        name=by_name["docs"].name,
        provider=by_name["docs"].effective_provider,
        path=by_name["docs"].path,
    )
    dest_res = entry_mod.deploy_destination(
        sdk_docs,
        root=root,
        environ={"SSH_DEPLOY_KEY": _FAKE_PEM_B64},
        ssh_bin=ssh_exe,
    )
    assert dest_res.url == "ssh://deploy@docs.example.com:22/srv/docs/demo"
    assert dest_res.uploaded == 1

    # Calling deploy_destination when [ssh] enabled = false returns skipped.
    skipped_res = entry_mod.deploy_destination(sdk_docs, root=off_ws, dry_run=True)
    assert skipped_res.message.startswith("skipped:")

    wrong_target = DeployTarget(name="docs", provider="other", path="site")
    with pytest.raises(Failed, match="unsupported SSH destination provider"):
        entry_mod.deploy_destination(wrong_target, root=root)

    # fm deploy (`deploy_destinations`) dispatches to provider = "ssh" dry-run cleanly.
    (fm_res,) = deploy_destinations(root, target="docs", dry_run=True)
    assert fm_res.provider == "ssh"
    assert fm_res.dry_run is True
    assert fm_res.destination == "ssh://deploy@docs.example.com:22/srv/docs/demo"

    # Tasks: ssh.status and ssh.deploy.
    monkeypatch.setattr(tasks_mod, "workspace_root", lambda: None)
    with pytest.raises(Failed, match="no workspace"):
        tasks_mod.ssh_status()
    with pytest.raises(Failed, match="no workspace"):
        tasks_mod.ssh_deploy()

    monkeypatch.setattr(tasks_mod, "workspace_root", lambda: no_targets_ws)
    monkeypatch.delenv("SSH_DEPLOY_KEY", raising=False)
    tasks_mod.ssh_status()
    status_empty = capsys.readouterr().out
    assert "SSH destination: inactive" in status_empty
    assert "targets:     (none)" in status_empty

    monkeypatch.setattr(tasks_mod, "workspace_root", lambda: root)
    monkeypatch.setenv("SSH_DEPLOY_KEY", _FAKE_PEM_B64)
    tasks_mod.ssh_status()
    status_out = capsys.readouterr().out
    assert "SSH destination: enabled" in status_out
    assert "key (SSH_DEPLOY_KEY): set" in status_out
    assert (
        "docs: site -> ssh://deploy@docs.example.com:22/srv/docs/demo (atomic)"
        in status_out
    )
    assert (
        "raw: raw -> ssh://deploy@docs.example.com:22/srv/docs/raw (in-place)"
        in status_out
    )
    assert _FAKE_PEM_B64 not in status_out

    called: list[tuple[Path, str, bool]] = []

    def _fake_deploy(
        r: Path, *, target_name: str = "", dry_run: bool = False
    ) -> tuple[()]:
        called.append((r, target_name, dry_run))
        return ()

    from livery.footman import Context, use_context

    monkeypatch.setattr(tasks_mod, "deploy_ssh_targets", _fake_deploy)
    with use_context(Context(dry_run=True)):
        tasks_mod.ssh_deploy(target="docs")
    assert called == [(root, "docs", True)]


def test_lodge_local_mode_takeover_and_ci_workflow_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. [enforced.deploy] mode = "local" redirects provider = "ssh" to local-folder
    #    with zero SSH credentials or network access!
    local_root = tmp_path / "lodge-deploys"
    cache_root = tmp_path / "wc-cache"
    monkeypatch.setenv(CACHE_DIR_ENV, str(cache_root))
    lodge_ws = tmp_path / "lodge-ws"
    lodge_ws.mkdir()
    (lodge_ws / "workshop.toml").write_text(
        '[workspace]\nname = "scanner"\nextensions = ["ssh"]\n\n'
        '[forge]\nkind = "gitea"\nowner = "humain"\nurl = "http://localhost:3000"\n\n'
        '[ssh]\nhost = "docs.humain-studios.com"\nuser = "docs"\n'
        'remote-root = "/srv/docs"\n\n'
        '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "ssh"\n',
        encoding="utf-8",
    )
    (lodge_ws / "site").mkdir()
    (lodge_ws / "site" / "index.html").write_text("<h1>Lodge</h1>", encoding="utf-8")
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(lodge_ws)], check=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(lodge_ws),
            "remote",
            "add",
            "origin",
            "http://localhost:3000/humain/scanner.git",
        ],
        check=True,
    )
    wc_dir = cache_root / "LOCALHOST_3000" / "humain" / "workshop-config"
    wc_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(wc_dir)], check=True
    )
    subprocess.run(["git", "-C", str(wc_dir), "config", "user.name", "T"], check=True)
    subprocess.run(
        ["git", "-C", str(wc_dir), "config", "user.email", "t@e.invalid"], check=True
    )
    subprocess.run(
        ["git", "-C", str(wc_dir), "config", "commit.gpgsign", "false"], check=True
    )
    (wc_dir / "config.toml").write_text(
        "[enforced.deploy]\n"
        'mode = "local"\n'
        f'local-root = "{local_root.as_posix()}"\n'
        'local-url = "http://localhost:3001"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(wc_dir), "add", "config.toml"], check=True)
    subprocess.run(["git", "-C", str(wc_dir), "commit", "-q", "-m", "seed"], check=True)

    _mount(lodge_ws)
    monkeypatch.delenv("SSH_DEPLOY_KEY", raising=False)
    (resolved,) = resolve_destinations(lodge_ws)
    assert resolved.mode == "local"
    assert resolved.effective_provider == LOCAL_FOLDER_PROVIDER
    assert resolved.options == {}
    (local_res,) = deploy_destinations(lodge_ws)
    assert local_res.provider == LOCAL_FOLDER_PROVIDER
    assert local_res.files_written == 1
    assert (local_root / "scanner" / "docs" / "index.html").read_text("utf-8") == (
        "<h1>Lodge</h1>"
    )

    # 2. CI workflow generation with extensions = ["docs", "ssh"]:
    #    - emits Tier-1 isolated deploy-ssh job on merge
    #    - wires SSH_DEPLOY_KEY secret and ssh-deploy governance environment
    #    - automatically collects the "site" artifact published by docs!
    ci_ws = _write_workspace(
        tmp_path / "ci-ws",
        extensions=("docs", "ssh"),
        extra_toml=(
            "\n[ssh]\n"
            'host = "docs.humain-studios.com"\n'
            'user = "docs"\n'
            'remote-root = "/srv/docs"\n'
            'environment = "internal-docs"\n\n'
            '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "ssh"\n'
        ),
    )
    _mount(ci_ws)
    creds = {c.name: c for c in all_credentials(ci_ws)}
    assert "ssh-deploy" in creds
    assert creds["ssh-deploy"].secret == "SSH_DEPLOY_KEY"
    envs = {e.name: e for e in extension_governance(ci_ws).environments}
    assert "internal-docs" in envs

    rendered = generate(ci_ws)
    assert (
        "deploy-ssh" not in yaml.safe_load(rendered[".github/workflows/ci.yml"])["jobs"]
    )
    deploy_doc = yaml.safe_load(rendered[".github/workflows/deploy-docs.yml"])
    deploy_job = deploy_doc["jobs"]["publish"]
    assert deploy_job["environment"] == "internal-docs"
    from livery.workshop._extensions import ships_declaration

    steps = deploy_job["steps"]
    if ships_declaration("docs"):
        assert deploy_job["needs"] == "build" or "build" in deploy_job["needs"]
        assert any(
            "download-artifact" in str(step.get("uses", ""))
            and step.get("with", {}).get("path") == "site"
            for step in steps
        )
    entry_step = next(
        step
        for step in steps
        if "livery.extensions.ssh._entry" in str(step.get("run", ""))
    )
    assert "livery.extensions.ssh._entry" in entry_step["run"]
    assert deploy_job["env"]["SSH_DEPLOY_KEY"] == "${{ secrets.SSH_DEPLOY_KEY }}"

    # 3. Under [deploy] mode = "local" with docs + ssh: deploy job replaces
    #    isolated publish on deploy-docs.yml and collects the built site artifact.
    ci_local_ws = _write_workspace(
        tmp_path / "ci-local-ws",
        extensions=("docs", "ssh"),
        extra_toml=(
            '\n[deploy]\nmode = "local"\nlocal-root = "/srv/local-deploys"\n\n'
            '[ssh]\nhost = "h"\nuser = "u"\nremote-root = "/srv/docs"\n\n'
            '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "ssh"\n'
        ),
    )
    _mount(ci_local_ws)
    local_doc = yaml.safe_load(
        generate(ci_local_ws)[".github/workflows/deploy-docs.yml"]
    )
    assert "publish" not in local_doc["jobs"]
    local_job = local_doc["jobs"]["deploy"]
    if ships_declaration("docs"):
        assert local_job["needs"] == "build" or "build" in local_job["needs"]
        assert any(
            "download-artifact" in str(step.get("uses", ""))
            and step.get("with", {}).get("path") == "site"
            for step in local_job["steps"]
        )


def test_ssh_entry_in_ci_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    assert entry_mod._in_ci() is True
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITEA_ACTIONS", raising=False)
    monkeypatch.delenv("GITLAB_CI", raising=False)
    assert entry_mod._in_ci() is False


def test_ssh_disabled_skips_host_validation_and_respects_deploy_providers(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # [ssh] enabled = false with [[destinations.site]] provider = "ssh" does not
    # require host/user/remote-root (e.g. GitHub workshop-config disabling SSH).
    disabled_cfg = parse_ssh_config(
        {
            "workspace": {"name": "demo"},
            "ssh": {"enabled": False},
            "destinations": {
                "site": [{"name": "docs", "path": "site", "provider": "ssh"}]
            },
        }
    )
    assert disabled_cfg.enabled is False
    assert disabled_cfg.targets == ()

    # [deploy.providers] site = "ssh" activates targets without an inline provider.
    routed_cfg = parse_ssh_config(
        {
            "workspace": {"name": "demo"},
            "deploy": {"providers": {"site": "ssh"}},
            "ssh": {"host": "docs.example", "user": "bot", "remote-root": "/srv/docs"},
            "destinations": {"site": [{"name": "docs", "path": "site"}]},
        }
    )
    assert routed_cfg.enabled is True
    assert len(routed_cfg.targets) == 1
    assert routed_cfg.targets[0].remote_path == "/srv/docs/demo"

    # [deploy.providers] site = "pages" redirects away from SSH targets.
    redirected_cfg = parse_ssh_config(
        {
            "workspace": {"name": "demo"},
            "deploy": {"providers": {"site": "pages"}},
            "ssh": {"host": "docs.example", "user": "bot", "remote-root": "/srv/docs"},
            "destinations": {
                "site": [{"name": "docs", "path": "site", "provider": "ssh"}]
            },
        }
    )
    assert redirected_cfg.enabled is False
    assert redirected_cfg.targets == ()

    # Entry point prints disabled cleanly without host/user when [ssh] enabled = false.
    ws = _write_workspace(
        tmp_path / "ssh-off-no-host",
        extra_toml=(
            "\n[ssh]\nenabled = false\n"
            '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "ssh"\n'
        ),
    )
    assert entry_mod.deploy_ssh_targets(ws) == ()
    assert "enabled = false" in capsys.readouterr().out
