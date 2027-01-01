"""Neutral deployment destinations ([[destinations.<kind>]]): refusals first."""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.forge.testing import FakeForge
from livery.workshop import _graph
from livery.workshop._ci_generate import generate
from livery.workshop._declaration import (
    DeclarationError,
    destination_contract_keys_of,
    destination_specs_of,
)
from livery.workshop._deploy_tasks import deploy_default, deploy_status
from livery.workshop._destinations import (
    LOCAL_FOLDER_PROVIDER,
    DeployPolicy,
    DestinationFieldSpec,
    DestinationKindSpec,
    DestinationProviderSpec,
    ResolvedDestination,
    deploy_destinations,
    deploy_local_folder,
    read_deploy_policy,
    register_destination_kind,
    register_destination_provider,
    resolve_destinations,
    skipped_destinations,
)
from livery.workshop._doctor import forge_findings
from livery.workshop._forge_config import CACHE_DIR_ENV
from livery.workshop._packages import Package
from livery.workshop_sdk import DeployResult

_FAILURES = (Failed, SystemExit)


def _write_ws(tmp_path: Path, body: str) -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(body, encoding="utf-8")
    return root


def _register_sample_kind_and_provider() -> None:
    register_destination_kind(
        DestinationKindSpec(
            kind="bundle",
            doc="static bundle target",
            fields=(
                DestinationFieldSpec(name="prefix", types=("str",), doc="prefix"),
                DestinationFieldSpec(
                    name="immutable", types=("strs",), doc="immutable globs"
                ),
                DestinationFieldSpec(name="last", types=("strs",), doc="pointer files"),
                DestinationFieldSpec(
                    name="delete-stale", types=("bool",), doc="delete stale files"
                ),
            ),
            extension="sample",
        )
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="cloud-a",
            kind="bundle",
            doc="production provider A",
            hosts=("github-actions",),
            isolated="sample._entry:deploy",
            isolated_package="sample-ext",
            isolated_args=("--strict",),
            environment="production",
            credentials=("CLOUD_A_TOKEN",),
            options=(
                DestinationFieldSpec(name="zone", types=("str",), doc="zone name"),
                DestinationFieldSpec(
                    name="tier",
                    types=("str",),
                    values=("standard", "premium"),
                    doc="service tier",
                ),
                DestinationFieldSpec(
                    name="regions",
                    types=("strs",),
                    values=("eu", "us"),
                    doc="target regions",
                ),
                DestinationFieldSpec(name="retries", types=("int",), doc="retry count"),
                DestinationFieldSpec(name="weight", types=("number",), doc="weight"),
                DestinationFieldSpec(name="purge", types=("bool",), doc="purge cache"),
                DestinationFieldSpec(name="tags", types=("list",), doc="raw tags"),
                DestinationFieldSpec(name="meta", types=("table",), doc="metadata"),
                DestinationFieldSpec(name="extra", types=("any",), doc="arbitrary"),
            ),
            extension="sample",
        )
    )


# 1. Declaration parsing refusals and happy paths.


def test_declaration_refuses_redeclaring_core_envelope_field(tmp_path: Path) -> None:
    path = tmp_path / "extension.toml"
    data = {
        "destinations": {
            "kinds": {
                "widget": {
                    "fields": {"name": {"types": ["str"], "doc": "bad override"}}
                }
            }
        }
    }
    with pytest.raises(DeclarationError, match="cannot redeclare core envelope"):
        destination_specs_of(data, path)


def test_declaration_refuses_unknown_field_type_and_missing_provider_kind(
    tmp_path: Path,
) -> None:
    path = tmp_path / "extension.toml"
    bad_field = {
        "destinations": {"kinds": {"widget": {"fields": {"bad": {"types": ["bogus"]}}}}}
    }
    with pytest.raises(DeclarationError, match="types must list"):
        destination_specs_of(bad_field, path)

    bad_provider = {"destinations": {"providers": {"p1": {"doc": "no kind"}}}}
    with pytest.raises(DeclarationError, match="must set 'kind'"):
        destination_specs_of(bad_provider, path)


def test_declaration_parses_kinds_providers_and_contract_keys(tmp_path: Path) -> None:
    path = tmp_path / "extension.toml"
    data = {
        "destinations": {
            "kinds": {
                "widget": {
                    "doc": "widget artifact",
                    "fields": {
                        "prefix": {"types": ["str"], "doc": "target prefix"},
                        "mode": {
                            "types": ["str"],
                            "values": ["fast", "safe"],
                            "doc": "sync mode",
                        },
                    },
                }
            },
            "providers": {
                "widget-cloud": {
                    "kind": "widget",
                    "doc": "cloud upload",
                    "local": False,
                    "hosts": ["github-actions", "gitlab-ci"],
                    "main": "ext.mod:run",
                    "isolated": "ext.entry:run",
                    "isolated-package": "ext-pkg",
                    "isolated-args": ["--flag"],
                    "environment": "widget-prod",
                    "credentials": ["WIDGET_TOKEN"],
                    "options": {"region": {"types": ["str"], "doc": "cloud region"}},
                }
            },
        }
    }
    kinds, providers = destination_specs_of(data, path, extension="widget-ext")
    assert len(kinds) == 1
    assert kinds[0].kind == "widget"
    assert kinds[0].extension == "widget-ext"
    assert [f.name for f in kinds[0].fields] == ["prefix", "mode"]
    assert len(providers) == 1
    prov = providers[0]
    assert prov.name == "widget-cloud"
    assert prov.hosts == ("github-actions", "gitlab-ci")
    assert prov.isolated == "ext.entry:run"
    assert prov.isolated_package == "ext-pkg"
    assert prov.isolated_args == ("--flag",)
    assert prov.credentials == ("WIDGET_TOKEN",)

    keys = {item.path: item for item in destination_contract_keys_of(data, path)}
    assert "destinations.widget" in keys
    assert "destinations.widget[].name" in keys
    assert "destinations.widget[].inputs" in keys
    assert keys["destinations.widget[].inputs"].types == ("strs",)
    assert "destinations.widget[].options.*" in keys
    assert keys["destinations.widget[].prefix"].types == ("str",)
    assert keys["destinations.widget[].mode"].values == ("fast", "safe")


# 2. Registration conflict refusals.


def test_identical_kind_schemas_merge_but_conflicting_schemas_refuse() -> None:
    s1 = DestinationKindSpec(
        kind="artifact",
        fields=(DestinationFieldSpec(name="prefix", types=("str",)),),
        extension="ext-a",
    )
    s2 = DestinationKindSpec(
        kind="artifact",
        fields=(DestinationFieldSpec(name="prefix", types=("str",)),),
        extension="ext-b",
    )
    conflict = DestinationKindSpec(
        kind="artifact",
        fields=(DestinationFieldSpec(name="prefix", types=("int",)),),
        extension="ext-c",
    )
    register_destination_kind(s1)
    register_destination_kind(s2)
    with pytest.raises(_FAILURES, match="conflicting schemas"):
        register_destination_kind(conflict)


def test_duplicate_provider_across_extensions_refuses() -> None:
    register_destination_provider(
        DestinationProviderSpec(name="dup-prov", kind="a", extension="ext-a")
    )
    with pytest.raises(_FAILURES, match="declared by both"):
        register_destination_provider(
            DestinationProviderSpec(name="dup-prov", kind="a", extension="ext-b")
        )


# 3. Resolution refusals.


def test_resolution_refuses_unknown_kind_missing_name_duplicate_and_bad_provider(
    tmp_path: Path,
) -> None:
    _register_sample_kind_and_provider()

    # Unknown kind caught by contract judge.
    root_unknown = _write_ws(
        tmp_path / "u",
        '[[destinations.nope]]\nname = "x"\n',
    )
    with pytest.raises(_FAILURES):
        resolve_destinations(root_unknown)

    # Missing name.
    root_noname = _write_ws(
        tmp_path / "nn",
        '[[destinations.bundle]]\npath = "dist"\nprovider = "cloud-a"\n',
    )
    with pytest.raises(_FAILURES, match="missing required 'name'"):
        resolve_destinations(root_noname)

    # Duplicate (kind, name).
    root_dup = _write_ws(
        tmp_path / "dup",
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n'
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n',
    )
    with pytest.raises(_FAILURES, match="duplicate destination name 'web'"):
        resolve_destinations(root_dup)

    # Unknown provider.
    root_prov = _write_ws(
        tmp_path / "up",
        '[[destinations.bundle]]\nname = "web"\nprovider = "missing"\n',
    )
    with pytest.raises(_FAILURES, match="unknown provider 'missing'"):
        resolve_destinations(root_prov)

    # Provider serving wrong kind.
    register_destination_provider(
        DestinationProviderSpec(name="other-kind-prov", kind="other", extension="ext-x")
    )
    root_wrong = _write_ws(
        tmp_path / "wk",
        '[[destinations.bundle]]\nname = "web"\nprovider = "other-kind-prov"\n',
    )
    with pytest.raises(_FAILURES, match="serves kind 'other', not 'bundle'"):
        resolve_destinations(root_wrong)


def test_resolution_refuses_unsupported_ci_host_and_invalid_options(
    tmp_path: Path,
) -> None:
    _register_sample_kind_and_provider()

    root_host = _write_ws(
        tmp_path / "host",
        '[forge]\nkind = "gitea"\nowner = "acme"\n'
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n',
    )
    with pytest.raises(_FAILURES, match="not supported on CI host 'gitea-actions'"):
        resolve_destinations(root_host)

    # Unknown provider option.
    root_opt = _write_ws(
        tmp_path / "opt",
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n'
        '[destinations.bundle.options]\nbogus = "x"\n',
    )
    with pytest.raises(_FAILURES, match="unknown option 'bogus'"):
        resolve_destinations(root_opt)

    # Wrong option type.
    root_type = _write_ws(
        tmp_path / "type",
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n'
        '[destinations.bundle.options]\nretries = "three"\n',
    )
    with pytest.raises(_FAILURES, match="expected int, got str"):
        resolve_destinations(root_type)

    # Disallowed string enum value.
    root_val = _write_ws(
        tmp_path / "val",
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n'
        '[destinations.bundle.options]\ntier = "ultra"\n',
    )
    with pytest.raises(_FAILURES, match="not one of standard, premium"):
        resolve_destinations(root_val)

    # Disallowed list enum value.
    root_lval = _write_ws(
        tmp_path / "lval",
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n'
        '[destinations.bundle.options]\nregions = ["eu", "ap"]\n',
    )
    with pytest.raises(_FAILURES, match="entries must be in eu, us"):
        resolve_destinations(root_lval)

    # Valid complex options and explicit cross-package inputs pass cleanly.
    root_ok = _write_ws(
        tmp_path / "ok",
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n'
        'inputs = [\n  "packages/*/pyproject.toml",\n'
        '  "packages/extensions/**/extension.toml",\n]\n'
        "[destinations.bundle.options]\n"
        'zone = "z1"\ntier = "standard"\nregions = ["eu"]\n'
        "retries = 2\nweight = 1.5\npurge = true\n"
        'tags = [1, "a"]\nextra = "anything"\n'
        '[destinations.bundle.options.meta]\nk = "v"\n',
    )
    (target,) = resolve_destinations(root_ok)
    assert target.options["retries"] == 2
    assert target.options["purge"] is True
    assert target.inputs == (
        "packages/*/pyproject.toml",
        "packages/extensions/**/extension.toml",
    )

    # Invalid inputs (non-list or escaping '..') refuse cleanly.
    root_bad_inputs = _write_ws(
        tmp_path / "bad_inputs",
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n'
        'inputs = ["../outside.toml"]\n',
    )
    with pytest.raises(_FAILURES, match=r"must not contain '\.' or '\.\.'"):
        resolve_destinations(root_bad_inputs)

    root_non_list_inputs = _write_ws(
        tmp_path / "non_list_inputs",
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n'
        'inputs = "packages/*/pyproject.toml"\n',
    )
    with pytest.raises(_FAILURES, match="inputs"):
        resolve_destinations(root_non_list_inputs)


def test_resolution_refuses_ambiguous_or_missing_provider_and_bad_local_override(
    tmp_path: Path,
) -> None:
    _register_sample_kind_and_provider()
    register_destination_provider(
        DestinationProviderSpec(name="cloud-b", kind="bundle", extension="sample")
    )
    root_ambig = _write_ws(
        tmp_path / "ambig",
        '[[destinations.bundle]]\nname = "web"\n',
    )
    with pytest.raises(_FAILURES, match="multiple providers serve 'bundle'"):
        resolve_destinations(root_ambig)

    # Under mode="local", [deploy.providers] pointing to non-local provider refuses.
    root_nonlocal = _write_ws(
        tmp_path / "nl",
        '[deploy]\nmode = "local"\n'
        '[deploy.providers]\nbundle = "cloud-a"\n'
        '[[destinations.bundle]]\nname = "web"\npath = "out"\n',
    )
    with pytest.raises(_FAILURES, match="not marked local = true"):
        resolve_destinations(root_nonlocal)

    # Under mode="local", multiple local providers without override refuse.
    register_destination_provider(
        DestinationProviderSpec(
            name="local-a", kind="bundle", local=True, extension="ext-a"
        )
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="local-b", kind="bundle", local=True, extension="ext-b"
        )
    )
    root_multilocal = _write_ws(
        tmp_path / "ml",
        '[deploy]\nmode = "local"\n'
        '[[destinations.bundle]]\nname = "web"\npath = "out"\n',
    )
    with pytest.raises(_FAILURES, match="multiple local providers registered"):
        resolve_destinations(root_multilocal)


def test_read_deploy_policy_refuses_invalid_mode_and_honours_ci_deploy_false() -> None:
    with pytest.raises(_FAILURES, match="must be one of normal, local, off"):
        read_deploy_policy({"deploy": {"mode": "turbo"}})
    assert read_deploy_policy({"ci": {"deploy": False}}) == DeployPolicy(mode="off")
    assert read_deploy_policy({}) == DeployPolicy(mode="normal")


# 4. Local folder sink (universal built-in provider) and portable fields.


def test_universal_local_folder_sink_copies_with_prefix_immutable_last_and_stale(
    tmp_path: Path,
) -> None:
    _register_sample_kind_and_provider()
    local_root = tmp_path / "deploys"
    root = _write_ws(
        tmp_path,
        '[workspace]\nname = "demo"\n'
        f'[deploy]\nmode = "local"\nlocal-root = "{local_root.as_posix()}"\n'
        'local-url = "http://localhost:8090"\n'
        "[[destinations.bundle]]\n"
        'name = "tools"\n'
        'path = "build"\n'
        'provider = "cloud-a"\n'
        'prefix = "v1"\n'
        'immutable = ["packs/**"]\n'
        'last = ["index.json"]\n'
        "delete-stale = true\n"
        "[destinations.bundle.options]\n"
        'zone = "ignored-in-local-mode"\n'
        'bogus-prod-only = "also-ignored"\n',
    )
    src = root / "build"
    (src / "packs").mkdir(parents=True)
    (src / "packs" / "a.tar").write_text("v1-pack", encoding="utf-8")
    (src / "index.json").write_text('{"v": 1}\n', encoding="utf-8")
    (src / "readme.txt").write_text("hello", encoding="utf-8")

    # Dry run does not write anything.
    (dry,) = deploy_destinations(root, dry_run=True)
    assert dry.dry_run is True
    assert dry.provider == LOCAL_FOLDER_PROVIDER
    assert dry.files_written == 3
    assert not (local_root / "demo" / "tools").exists()

    # First real deploy copies all 3 files and writes receipt manifest.
    (res1,) = deploy_destinations(root)
    assert res1.mode == "local"
    assert res1.files_written == 3
    assert res1.files_skipped == 0
    assert res1.files_deleted == 0
    assert res1.preview_url == "http://localhost:8090/demo/tools/"
    dest = local_root / "demo" / "tools" / "v1"
    assert (dest / "packs" / "a.tar").read_text("utf-8") == "v1-pack"
    assert (dest / "index.json").read_text("utf-8") == '{"v": 1}\n'
    manifest_file = local_root / ".manifests" / "demo" / "tools.json"
    manifest = json.loads(manifest_file.read_text("utf-8"))
    assert manifest["order_last"] == ["index.json"]
    assert manifest["files_written"] == 3

    # Second deploy: immutable pack is NOT overwritten, index updated, stale deleted.
    (src / "packs" / "a.tar").write_text("TAMPERED", encoding="utf-8")
    (src / "index.json").write_text('{"v": 2}\n', encoding="utf-8")
    (src / "readme.txt").unlink()
    (res2,) = deploy_destinations(root)
    assert res2.files_skipped == 1
    assert res2.files_written == 1
    assert res2.files_deleted == 1
    assert (dest / "packs" / "a.tar").read_text("utf-8") == "v1-pack"
    assert (dest / "index.json").read_text("utf-8") == '{"v": 2}\n'
    assert not (dest / "readme.txt").exists()


def test_local_folder_sink_single_file_and_refusals(tmp_path: Path) -> None:
    _register_sample_kind_and_provider()
    local_root = tmp_path / "deploys"
    root = _write_ws(
        tmp_path,
        '[workspace]\nname = "single"\n'
        f'[deploy]\nmode = "local"\nlocal-root = "{local_root.as_posix()}"\n'
        '[[destinations.bundle]]\nname = "bin"\npath = "out/app.bin"\n',
    )
    (root / "out").mkdir()
    (root / "out" / "app.bin").write_bytes(b"ELF")
    (res,) = deploy_destinations(root)
    assert res.files_written == 1
    assert (local_root / "single" / "bin" / "app.bin").read_bytes() == b"ELF"

    # Missing source path refuses.
    (root / "out" / "app.bin").unlink()
    with pytest.raises(_FAILURES, match="source path does not exist"):
        deploy_destinations(root)

    # Path traversal in prefix refuses.
    bad_target = ResolvedDestination(
        name="bad",
        kind="bundle",
        path="out",
        declared_provider="",
        effective_provider=LOCAL_FOLDER_PROVIDER,
        mode="local",
        fields={"prefix": "../escape"},
        local_dest=local_root / "single" / "bad",
    )
    with pytest.raises(_FAILURES, match="must not contain"):
        deploy_local_folder(root, bad_target)


# 5. Synthetic custom kind + local=true provider takeover & fail-closed skip.


def test_custom_local_provider_takes_over_and_non_file_kind_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, bool]] = []
    mod = types.ModuleType("_test_synth_deploy")

    def _run_local(
        root: Path, target: ResolvedDestination, *, dry_run: bool = False
    ) -> DeployResult:
        calls.append((target.name, dry_run))
        return DeployResult(
            target_name=target.name,
            kind=target.kind,
            provider="synth-local",
            mode="local",
            destination=str(root / "local-synth"),
            files_written=1,
            dry_run=dry_run,
        )

    mod.run_local = _run_local  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "_test_synth_deploy", mod)

    register_destination_kind(DestinationKindSpec(kind="webhook", extension="synth"))
    register_destination_kind(DestinationKindSpec(kind="dns", extension="synth"))
    register_destination_provider(
        DestinationProviderSpec(name="webhook-prod", kind="webhook", extension="synth")
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="synth-local",
            kind="webhook",
            local=True,
            main="_test_synth_deploy:run_local",
            extension="synth",
        )
    )
    register_destination_provider(
        DestinationProviderSpec(name="dns-prod", kind="dns", extension="synth")
    )

    root = _write_ws(
        tmp_path,
        '[deploy]\nmode = "local"\n'
        '[[destinations.webhook]]\nname = "hook-a"\nprovider = "webhook-prod"\n'
        '[[destinations.dns]]\nname = "apex"\nprovider = "dns-prod"\n',
    )
    resolved = {item.name: item for item in resolve_destinations(root)}
    assert resolved["hook-a"].mode == "local"
    assert resolved["hook-a"].effective_provider == "synth-local"
    assert resolved["apex"].mode == "skipped"
    assert "no local provider for kind 'dns'" in resolved["apex"].skip_reason

    results = deploy_destinations(root)
    assert len(results) == 2
    assert calls == [("hook-a", False)]
    by_name = {r.target_name: r for r in results}
    assert by_name["hook-a"].provider == "synth-local"
    assert by_name["apex"].mode == "skipped"


def test_ci_only_provider_and_unknown_selector_refuse(tmp_path: Path) -> None:
    _register_sample_kind_and_provider()
    root = _write_ws(
        tmp_path,
        '[[destinations.bundle]]\nname = "web"\nprovider = "cloud-a"\n',
    )
    with pytest.raises(_FAILURES, match="runs only on CI"):
        deploy_destinations(root)
    with pytest.raises(_FAILURES, match="no declared destination matches"):
        deploy_destinations(root, target="nope")


# 6. Forge workshop-config [enforced.deploy] override.


def test_enforced_deploy_in_workshop_config_overrides_repo_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register_sample_kind_and_provider()
    local_root = tmp_path / "lodge-deploys"
    cache_root = tmp_path / "wc-cache"
    monkeypatch.setenv(CACHE_DIR_ENV, str(cache_root))
    root = _write_ws(
        tmp_path,
        '[workspace]\nname = "app"\n'
        '[forge]\nkind = "gitea"\nowner = "acme"\nurl = "http://localhost:3000"\n'
        '[deploy]\nmode = "normal"\n'
        '[[destinations.bundle]]\nname = "site"\npath = "dist"\nprovider = "cloud-a"\n',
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
            "http://localhost:3000/acme/app.git",
        ],
        check=True,
    )
    wc_dir = cache_root / "LOCALHOST_3000" / "acme" / "workshop-config"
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
    (target,) = resolve_destinations(root)
    assert target.mode == "local"
    assert target.effective_provider == LOCAL_FOLDER_PROVIDER
    assert target.preview_url == "http://localhost:3001/app/site/"


# 7. CI workflow generation honours destinations and deploy.mode.


def test_ci_generation_emits_deploy_jobs_for_normal_local_and_off(
    tmp_path: Path,
) -> None:
    _register_sample_kind_and_provider()

    # Normal mode emits standalone deploy-web.yml with Tier-1 isolated publish.
    root_normal = _write_ws(
        tmp_path / "n",
        '[workspace]\nname = "app"\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[destinations.bundle]]\nname = "web"\npath = "dist"\nprovider = "cloud-a"\n',
    )
    files_normal = generate(root_normal)
    assert "deploy-cloud-a:" not in files_normal[".github/workflows/ci.yml"]
    deploy_normal = files_normal[".github/workflows/deploy-web.yml"]
    assert "publish:" in deploy_normal
    assert "environment: production" in deploy_normal
    assert "deploy-local:" not in deploy_normal

    # Local mode suppresses production publish and emits local deploy job.
    root_local = _write_ws(
        tmp_path / "l",
        '[workspace]\nname = "app"\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[deploy]\nmode = "local"\nlocal-root = "/srv/deploys"\n'
        '[[destinations.bundle]]\nname = "web"\npath = "dist"\nprovider = "cloud-a"\n',
    )
    files_local = generate(root_local)
    deploy_local = files_local[".github/workflows/deploy-web.yml"]
    assert "deploy:" in deploy_local
    assert "fm ci.run --trigger=deploy-web --job=deploy" in deploy_local
    assert "environment: production" not in deploy_local

    # Off mode emits neither workflow nor deploy job.
    root_off = _write_ws(
        tmp_path / "o",
        '[workspace]\nname = "app"\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[deploy]\nmode = "off"\n'
        '[[destinations.bundle]]\nname = "web"\npath = "dist"\nprovider = "cloud-a"\n',
    )
    files_off = generate(root_off)
    assert ".github/workflows/deploy-web.yml" not in files_off
    ci_off = files_off[".github/workflows/ci.yml"]
    assert "deploy-cloud-a:" not in ci_off
    assert "deploy-local:" not in ci_off


def test_one_generation_builds_the_repository_graph_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every destination workflow reads one graph, and the next run builds its own."""
    _register_sample_kind_and_provider()
    root = _write_ws(
        tmp_path,
        '[workspace]\nname = "app"\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        + "".join(
            f'[[destinations.bundle]]\nname = "{name}"\n'
            f'path = "packages/{name}/dist"\nprovider = "cloud-a"\n'
            for name in ("one", "two", "three")
        ),
    )
    for name in ("one", "two", "three"):
        package = root / "packages" / name
        package.mkdir(parents=True)
        (package / "workshop.toml").write_text(f'name = "{name}"\n')
    built: list[int] = []
    build = _graph.build_repository_graph

    def counted(where: Path, packages: tuple[Package, ...]) -> _graph.RepositoryGraph:
        built.append(len(packages))
        return build(where, packages)

    monkeypatch.setattr(_graph, "build_repository_graph", counted)
    files = generate(root)
    assert {f".github/workflows/deploy-{n}.yml" for n in ("one", "two", "three")} <= (
        files.keys()
    )
    assert built == [3]
    assert generate(root) == files
    assert built == [3, 3]


# 8. Footman verbs (fm deploy / fm deploy.status) and doctor findings.


def test_deploy_tasks_and_doctor_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _register_sample_kind_and_provider()
    local_root = tmp_path / "deploys"
    root = _write_ws(
        tmp_path,
        '[workspace]\nname = "app"\n'
        f'[deploy]\nmode = "local"\nlocal-root = "{local_root.as_posix()}"\n'
        'local-url = "http://localhost:8090"\n'
        '[[destinations.bundle]]\nname = "site"\npath = "dist"\nprovider = "cloud-a"\n'
        '[[destinations.bundle]]\nname = "no-path"\nprovider = "cloud-a"\n',
    )
    (root / "dist").mkdir()
    (root / "dist" / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    monkeypatch.chdir(root)

    deploy_status()
    out_status = capsys.readouterr().out
    assert "Deploy policy: mode=local" in out_status
    assert "bundle/site: local via cloud-a -> local-folder" in out_status
    assert "http://localhost:8090/app/site/" in out_status
    assert "bundle/no-path: skipped" in out_status

    deploy_default()
    out_deploy = capsys.readouterr().out
    assert "bundle/site (local-folder, local): 1 written" in out_deploy
    assert "skip bundle/no-path:" in out_deploy

    skipped = skipped_destinations(root)
    assert [item.name for item in skipped] == ["no-path"]

    findings = [f.what for f in forge_findings(FakeForge(), root)]
    assert any("deploy policy: mode=local" in line for line in findings)
    assert any("destination skipped: bundle/no-path" in line for line in findings)

    # Empty workspace status & deploy output.
    empty = _write_ws(tmp_path / "empty", '[workspace]\nname = "empty"\n')
    monkeypatch.chdir(empty)
    deploy_status()
    assert "(none declared)" in capsys.readouterr().out
    deploy_default()
    assert "no [[destinations.*]] targets declared" in capsys.readouterr().out

    # Outside a workspace refuses cleanly.
    outside = tmp_path / "no-ws"
    outside.mkdir()
    monkeypatch.chdir(outside)
    with pytest.raises(_FAILURES, match="no workspace"):
        deploy_default()
    with pytest.raises(_FAILURES, match="no workspace"):
        deploy_status()


def test_extra_branches_disabled_off_local_override_callable_and_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.workshop._destinations import with_extension_tag

    _register_sample_kind_and_provider()
    local_root = tmp_path / "deploys"
    mod = types.ModuleType("_test_extra_deploy")

    def _run_plain(
        root: Path, target: ResolvedDestination, *, dry_run: bool = False
    ) -> object:
        del root, target, dry_run
        return None

    mod.run_plain = _run_plain  # type: ignore[attr-defined]
    mod.not_callable = 123  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "_test_extra_deploy", mod)

    register_destination_provider(
        DestinationProviderSpec(
            name="local-override",
            kind="bundle",
            local=True,
            main="_test_extra_deploy:run_plain",
            extension="ext-lo",
        )
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="bad-ref",
            kind="bundle",
            main="not_a_ref",
            extension="ext-br",
        )
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="bad-call",
            kind="bundle",
            main="_test_extra_deploy:not_callable",
            extension="ext-bc",
        )
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="wrong-local",
            kind="other",
            local=True,
            extension="ext-wl",
        )
    )

    # Disabled target + off mode.
    root_off = _write_ws(
        tmp_path / "off",
        '[workspace]\nname = "app"\n'
        '[deploy]\nmode = "off"\n'
        '[[destinations.bundle]]\nname = "a"\nenabled = false\n'
        '[[destinations.bundle]]\nname = "b"\nprovider = "cloud-a"\n',
    )
    res_off = {r.name: r for r in resolve_destinations(root_off)}
    assert "enabled = false" in res_off["a"].skip_reason
    assert "mode = 'off'" in res_off["b"].skip_reason

    # Local mode with explicit [deploy.providers] override + non-DeployResult return.
    root_lo = _write_ws(
        tmp_path / "lo",
        '[workspace]\nname = "app"\n'
        f'[deploy]\nmode = "local"\nlocal-root = "{local_root.as_posix()}"\n'
        '[deploy.providers]\nbundle = "local-override"\n'
        '[[destinations.bundle]]\nname = "a"\npath = "dist"\nprovider = "cloud-a"\n',
    )
    monkeypatch.chdir(root_lo)
    deploy_status()
    assert str(local_root / "app" / "a") in capsys.readouterr().out
    (res_lo,) = deploy_destinations(root_lo)
    assert res_lo.provider == "local-override"

    # [deploy.providers] in local mode: unknown provider and wrong-kind provider.
    root_bad_p = _write_ws(
        tmp_path / "bp",
        '[deploy]\nmode = "local"\n[deploy.providers]\nbundle = "ghost"\n'
        '[[destinations.bundle]]\nname = "a"\n',
    )
    with pytest.raises(_FAILURES, match="unknown provider 'ghost'"):
        resolve_destinations(root_bad_p)

    root_wrong_p = _write_ws(
        tmp_path / "wp",
        '[deploy]\nmode = "local"\n[deploy.providers]\nbundle = "wrong-local"\n'
        '[[destinations.bundle]]\nname = "a"\n',
    )
    with pytest.raises(_FAILURES, match="serves kind 'other', not 'bundle'"):
        resolve_destinations(root_wrong_p)

    # Normal status prints [env: production].
    root_norm = _write_ws(
        tmp_path / "norm",
        '[workspace]\nname = "app"\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[destinations.bundle]]\nname = "a"\npath = "dist"\nprovider = "cloud-a"\n',
    )
    monkeypatch.chdir(root_norm)
    deploy_status()
    assert "[env: production]" in capsys.readouterr().out

    # Invalid callable ref & non-callable ref refuse cleanly.
    root_br = _write_ws(
        tmp_path / "br",
        '[[destinations.bundle]]\nname = "a"\nprovider = "bad-ref"\n',
    )
    with pytest.raises(_FAILURES, match="invalid deploy provider callable"):
        deploy_destinations(root_br)
    root_bc = _write_ws(
        tmp_path / "bc",
        '[[destinations.bundle]]\nname = "a"\nprovider = "bad-call"\n',
    )
    with pytest.raises(_FAILURES, match="is not callable"):
        deploy_destinations(root_bc)

    # deploy_local_folder guards: missing path and missing local_dest.
    with pytest.raises(_FAILURES, match="no 'path' declared"):
        deploy_local_folder(
            tmp_path,
            ResolvedDestination("x", "bundle", "", "", LOCAL_FOLDER_PROVIDER, "local"),
        )
    with pytest.raises(_FAILURES, match="local-root is not configured"):
        deploy_local_folder(
            tmp_path,
            ResolvedDestination(
                "x", "bundle", "out", "", LOCAL_FOLDER_PROVIDER, "local"
            ),
        )

    # with_extension_tag attaches extension names.
    ks, ps = with_extension_tag(
        (DestinationKindSpec(kind="k"),),
        (DestinationProviderSpec(name="p", kind="k"),),
        "my-ext",
    )
    assert ks[0].extension == "my-ext" and ps[0].extension == "my-ext"


def test_merge_synthesizes_package_build_jobs_vars_and_extra_collects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml

    from livery.workshop._contract import load_contract_unjudged
    from livery.workshop._steps import StepRecord
    from livery.workshop._triggers import (
        Job,
        Trigger,
        _destination_build_slug,
        _owner_buildable_package,
        schedule,
        verify_triggers,
    )

    register_destination_kind(DestinationKindSpec(kind="site", doc="static site"))
    register_destination_provider(
        DestinationProviderSpec(
            name="cloud-site",
            kind="site",
            doc="isolated cloud site publisher",
            isolated="livery.workshop._govern_entry",
            isolated_package="livery-workshop",
            environment="site-prod",
            credentials=("SITE_TOKEN",),
            vars=("CLOUD_ACCOUNT_ID",),
        )
    )

    # Pure-workshop fake build extensions: tree-side (isolated=False) vs release-only.
    tree_step = StepRecord(
        step="fake-site",
        phase="build",
        run=lambda _ctx: None,
        extension="fake-site",
        isolated=False,
    )
    iso_step = StepRecord(
        step="fake-wheel",
        phase="build",
        run=lambda _ctx: None,
        extension="fake-wheel",
        isolated=True,
    )
    monkeypatch.setattr(
        "livery.workshop._phases.phase_steps",
        lambda phase, members, _lookup: (
            (tree_step,)
            if phase == "build" and "fake-site" in members
            else ((iso_step,) if phase == "build" and "fake-wheel" in members else ())
        ),
    )
    monkeypatch.setattr(
        "livery.workshop._composition.extension_set",
        lambda pkg: tuple(pkg.extensions),
    )

    root = _write_ws(
        tmp_path / "pkg-build",
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[destinations.site]]\nname = "main-site"\npath = "packages/site/dist"\n'
        'provider = "cloud-site"\n'
        '[[destinations.site]]\nname = "docs-site"\npath = "packages/sub/site/dist"\n'
        'provider = "cloud-site"\n'
        '[[destinations.site]]\nname = "plain-pkg"\npath = "packages/lib/static"\n'
        'provider = "cloud-site"\n'
        '[[destinations.site]]\nname = "bare-pkg"\npath = "packages/bare/out"\n'
        'provider = "cloud-site"\n',
    )
    for rel, _exts in (
        ("packages/site", ("fake-site",)),
        ("packages/sub/site", ("fake-site",)),
        ("packages/lib", ("fake-wheel",)),
        ("packages/bare", ()),
    ):
        pdir = root / rel
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "workshop.toml").write_text(
            f'name = "{rel.replace("/", "-")}"\n',
            encoding="utf-8",
        )
    # Provide fake derived extension sets while rendering CI.
    from dataclasses import replace as _replace

    from livery.workshop import _contract as contract_mod
    from livery.workshop import _packages as packages_mod

    fake_ext_map = {
        "packages/site": ("fake-site",),
        "packages/sub/site": ("fake-site",),
        "packages/lib": ("fake-wheel",),
        "packages/bare": (),
    }
    orig_discover = packages_mod.discover_packages
    monkeypatch.setattr(
        packages_mod,
        "discover_packages",
        lambda ws: tuple(
            _replace(pkg, extensions=fake_ext_map.get(pkg.path, pkg.extensions))
            for pkg in orig_discover(ws)
        ),
    )

    orig_load = contract_mod.load_contract
    monkeypatch.setattr(
        contract_mod,
        "load_contract",
        lambda path, **kw: (
            orig_load(path, raw=True)
            if path == root / "workshop.toml"
            else contract_mod.parse_contract(path.read_text("utf-8"), where=str(path))
        ),
    )

    files = generate(root)
    main_wf = yaml.safe_load(files[".github/workflows/deploy-main-site.yml"])
    docs_wf = yaml.safe_load(files[".github/workflows/deploy-docs-site.yml"])
    plain_wf = yaml.safe_load(files[".github/workflows/deploy-plain-pkg.yml"])
    bare_wf = yaml.safe_load(files[".github/workflows/deploy-bare-pkg.yml"])

    # Both tree-build packages synthesize Build -> Publish; release-only & bare do not.
    assert list(main_wf["jobs"]) == ["build", "publish"]
    assert list(docs_wf["jobs"]) == ["build", "publish"]
    assert list(plain_wf["jobs"]) == ["publish"]
    assert list(bare_wf["jobs"]) == ["publish"]
    assert "fm ci.run --trigger=deploy-main-site --job=build" in str(
        main_wf["jobs"]["build"]
    )

    deploy = main_wf["jobs"]["publish"]
    assert deploy["needs"] == "build"
    dl_steps = [
        step
        for step in deploy["steps"]
        if "download-artifact" in str(step.get("uses", ""))
    ]
    assert {(s["with"]["name"], s["with"]["path"]) for s in dl_steps} == {
        ("dest-deploy-main-site", "packages/site/dist"),
    }
    entry_step = next(
        step
        for step in deploy["steps"]
        if "livery.workshop._govern_entry" in str(step.get("run", ""))
    )
    assert entry_step["env"]["CLOUD_ACCOUNT_ID"] == "${{ vars.CLOUD_ACCOUNT_ID }}"

    sched = schedule(root)
    build_entries = [
        (e.trigger, e.job, e.task, e.args) for e in sched if e.task == "build"
    ]
    assert (
        "deploy-main-site",
        "build",
        "build",
        ("packages/site",),
    ) in build_entries
    assert (
        "deploy-docs-site",
        "build",
        "build",
        ("packages/sub/site",),
    ) in build_entries

    # Local mode also binds deploy to build in standalone deploy-main-site.yml.
    (root / "workshop.toml").write_text(
        (root / "workshop.toml").read_text(encoding="utf-8")
        + '[deploy]\nmode = "local"\nlocal-root = "/srv/deploys"\n',
        encoding="utf-8",
    )
    local_wf = yaml.safe_load(generate(root)[".github/workflows/deploy-main-site.yml"])
    assert local_wf["jobs"]["deploy"]["needs"] == "build"

    # Helper edge cases: verify_triggers on extra_collects, slug collision,
    # no-pkg-roots, ValueError from discover_packages, _auth_clone_url fallback,
    # and refresh=True.
    bad_pt = Trigger(
        "m",
        "m.yml",
        ("push",),
        (
            Job("a", publishes="art-a", paths=("x",)),
            Job("b", needs=("a",), collects="art-a", extra_collects=("missing",)),
        ),
    )
    with pytest.raises(_FAILURES, match="which no job of the trigger publishes"):
        verify_triggers((bad_pt,))

    used: set[str] = set()
    assert _destination_build_slug("packages/app", used) == "app"
    assert _destination_build_slug("packages/other/app", used) == "packages-other-app"

    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    assert _owner_buildable_package(empty_root, "packages/a/dist") == ""
    monkeypatch.setattr(
        "livery.workshop._packages.discover_packages",
        lambda _r: (_ for _ in ()).throw(ValueError("bad pkg")),
    )
    assert _owner_buildable_package(root, "packages/site/dist") == ""

    # Provider vars parsed from TOML declarations.
    _k, parsed_provs = destination_specs_of(
        {
            "destinations": {
                "providers": {
                    "p-vars": {
                        "kind": "site",
                        "vars": ["MY_ORG_VAR"],
                    }
                }
            }
        },
        Path("ext.toml"),
    )
    assert parsed_provs[0].vars == ("MY_ORG_VAR",)

    # _forge_config never embeds tokens into clone URLs.
    from livery.workshop import _forge_config

    assert not hasattr(_forge_config, "_auth_clone_url")

    # load_contract_unjudged(..., refresh=True) refreshes uncached workshop-config.
    refreshed: list[Path] = []

    def _fake_refresh(p: Path, **_k: object) -> None:
        refreshed.append(p)

    monkeypatch.setattr(
        "livery.workshop._forge_config.resolve_forge_config", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "livery.workshop._forge_config.refresh_forge_config",
        _fake_refresh,
    )
    loaded = load_contract_unjudged(root / "workshop.toml", refresh=True)
    assert loaded["workspace"]["name"] == "demo"
    assert refreshed == [root]


def test_extension_enabled_false_skips_destination_and_omits_ci_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``[<ext>] enabled = false`` skips destinations and omits deploy CI jobs."""
    import yaml

    from livery.workshop._ci_generate import generate

    register_destination_kind(DestinationKindSpec(kind="site"))
    register_destination_provider(
        DestinationProviderSpec(
            name="cloud-ssh",
            kind="site",
            extension="cloudssh",
            isolated="livery.workshop._govern_entry",
            environment="cloud-ssh",
        )
    )
    root = _write_ws(
        tmp_path / "ext-off",
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        "[cloudssh]\nenabled = false\n"
        '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "cloud-ssh"\n',
    )
    monkeypatch.setattr("livery.workshop._contract_keys.judge", lambda *_a, **_k: ())
    monkeypatch.setattr(
        "livery.workshop._forge_config.resolve_forge_config", lambda *_a, **_k: None
    )

    resolved = resolve_destinations(root, kind="site")
    assert len(resolved) == 1
    assert resolved[0].mode == "skipped"
    assert "[cloudssh] enabled = false" in resolved[0].skip_reason

    ci = yaml.safe_load(generate(root)[".github/workflows/ci.yml"])
    assert "deploy-cloud-ssh" not in ci["jobs"]


def test_resolve_destinations_refuses_path_traversal_in_name_and_prefix(
    tmp_path: Path,
) -> None:
    """Core destination resolution refuses traversal in name and prefix."""
    import json

    _register_sample_kind_and_provider()

    for bad_name in ("../../outside", "..", ".", "sub/dir", "sub\\dir"):
        ws = _write_ws(
            tmp_path / f"bad-name-{abs(hash(bad_name))}",
            f"[[destinations.bundle]]\nname = {json.dumps(bad_name)}\n"
            'path = "dist"\nprovider = "cloud-a"\n',
        )
        with pytest.raises(_FAILURES, match="must be a single path segment"):
            resolve_destinations(ws)

    for bad_prefix in ("../../outside", "ok/../escape", "./sub"):
        ws = _write_ws(
            tmp_path / f"bad-prefix-{abs(hash(bad_prefix))}",
            '[[destinations.bundle]]\nname = "docs"\n'
            f'path = "dist"\nprovider = "cloud-a"\nprefix = {json.dumps(bad_prefix)}\n',
        )
        with pytest.raises(_FAILURES, match=r"must not contain '\.' or '\.\.'"):
            resolve_destinations(ws)


def test_destination_hosts_trigger_and_build_task_validation(tmp_path: Path) -> None:
    """Validate target-level trigger, build-task, and hosts allowlist."""
    _register_sample_kind_and_provider()

    ws_bad_trigger = _write_ws(
        tmp_path / "bad-trigger",
        '[[destinations.bundle]]\nname = "s"\npath = "dist"\n'
        'provider = "cloud-a"\ntrigger = "pull-request"\n',
    )
    with pytest.raises(_FAILURES, match="merge, scheduled"):
        resolve_destinations(ws_bad_trigger)

    ws_bad_task = _write_ws(
        tmp_path / "bad-task",
        '[[destinations.bundle]]\nname = "s"\npath = "dist"\n'
        'provider = "cloud-a"\nbuild-task = "status collect"\n',
    )
    with pytest.raises(_FAILURES, match="single dotted task name"):
        resolve_destinations(ws_bad_task)

    ws_bad_host = _write_ws(
        tmp_path / "bad-host",
        '[[destinations.bundle]]\nname = "s"\npath = "dist"\n'
        'provider = "cloud-a"\nhosts = ["bitbucket"]\n',
    )
    with pytest.raises(_FAILURES, match="bitbucket"):
        resolve_destinations(ws_bad_host)

    register_destination_provider(
        DestinationProviderSpec(name="cloud-all", kind="bundle")
    )
    ws_hosts = _write_ws(
        tmp_path / "host-filter",
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "gitlab"\nowner = "acme"\n'
        '[ci]\nhost = "gitlab-ci"\n'
        '[[destinations.bundle]]\nname = "gh-only"\npath = "dist/site"\n'
        'provider = "cloud-all"\nhosts = ["github-actions"]\n'
        '[[destinations.bundle]]\nname = "all-forges"\npath = "dist/status"\n'
        'provider = "cloud-all"\ntrigger = "scheduled"\n'
        'build-task = "status.collect"\n',
    )
    by_name = {item.name: item for item in resolve_destinations(ws_hosts)}
    assert by_name["gh-only"].mode == "skipped"
    assert "gitlab-ci" in by_name["gh-only"].skip_reason
    assert by_name["all-forges"].mode == "normal"
    assert by_name["all-forges"].trigger == "scheduled"
    assert by_name["all-forges"].build_task == "status.collect"


def test_scheduled_destination_with_build_task_renders_standalone_workflows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Destinations compile into standalone per-target Build -> Publish workflows."""
    import yaml

    from livery.workshop._ci_generate import generate

    register_destination_kind(DestinationKindSpec(kind="bucket"))
    register_destination_provider(
        DestinationProviderSpec(
            name="cloud-r2",
            kind="bucket",
            isolated="livery.extensions.cloudflare._entry",
            isolated_package="livery-extensions-cloudflare",
            isolated_args=("--kind=r2",),
            environment="cloudflare",
            credentials=("CLOUDFLARE_API_TOKEN",),
            vars=("CLOUDFLARE_ACCOUNT_ID",),
        )
    )
    monkeypatch.setattr("livery.workshop._contract_keys.judge", lambda *_a, **_k: ())
    monkeypatch.setattr(
        "livery.workshop._forge_config.resolve_forge_config", lambda *_a, **_k: None
    )

    body = (
        '[[destinations.bucket]]\nname = "site"\npath = "dist/site"\n'
        'provider = "cloud-r2"\nhosts = ["github-actions"]\n'
        '[[destinations.bucket]]\nname = "status"\npath = "dist/status"\n'
        'provider = "cloud-r2"\ntrigger = "scheduled"\nbuild-task = "status.collect"\n'
    )
    gh_root = _write_ws(
        tmp_path / "gh",
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n' + body,
    )
    gh_files = generate(gh_root)
    assert ".github/workflows/scheduled.yml" not in gh_files
    gh_site = yaml.safe_load(gh_files[".github/workflows/deploy-site.yml"])
    gh_status = yaml.safe_load(gh_files[".github/workflows/deploy-status.yml"])

    # Push-triggered destination workflow deploys only --target=site (not status),
    # and watches its compiled self-path + Tier-1 pin path.
    site_on = gh_site.get("on") or gh_site.get(True)
    assert ".github/workflows/deploy-site.yml" in site_on["push"]["paths"]
    assert ".workshop-pins/livery-extensions-cloudflare.txt" in site_on["push"]["paths"]
    site_publish = gh_site["jobs"]["publish"]
    assert any(
        "--target=site" in str(step.get("run", "")) for step in site_publish["steps"]
    )
    assert not any(
        "--target=status" in str(step.get("run", "")) for step in site_publish["steps"]
    )

    # Scheduled destination workflow has real cron, unprivileged build, Tier-1 publish.
    status_on = gh_status.get("on") or gh_status.get(True)
    assert "schedule" in status_on
    build_job = gh_status["jobs"]["build"]
    build_yaml = yaml.safe_dump(build_job)
    assert build_job["permissions"] == {"contents": "read"}
    assert build_job["env"]["FORGE_TOKEN"] == "${{ github.token }}"
    assert "CLOUDFLARE_API_TOKEN" not in build_yaml
    assert "dest-deploy-status" in build_yaml
    assert "dist/status" in build_yaml

    publish_job = gh_status["jobs"]["publish"]
    assert publish_job["needs"] == "build"
    assert publish_job["environment"] == "cloudflare"
    publish_yaml = yaml.safe_dump(publish_job)
    assert "CLOUDFLARE_API_TOKEN" in publish_yaml
    assert "--kind=r2 --target=status" in publish_yaml
    assert "dest-deploy-status" in publish_yaml

    # GitLab skips github-actions-only 'site' and renders status build/publish cleanly.
    gl_root = _write_ws(
        tmp_path / "gl",
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "gitlab"\nowner = "acme"\n'
        '[ci]\nhost = "gitlab-ci"\n' + body,
    )
    gl_docs = list(yaml.safe_load_all(generate(gl_root)[".gitlab-ci.yml"]))
    gl_doc = gl_docs[-1]
    assert "deploy-site.yml:publish" not in gl_doc
    assert "deploy-status.yml:build" in gl_doc
    assert (
        gl_doc["deploy-status.yml:build"]["variables"]["FORGE_TOKEN"] == "$CI_JOB_TOKEN"
    )
    assert "deploy-status.yml:publish" in gl_doc
    assert any(
        "--target=status" in str(line)
        for line in gl_doc["deploy-status.yml:publish"]["script"]
    )


def test_resolution_refuses_more_than_one_active_host_native_destination(
    tmp_path: Path,
) -> None:
    """At most one active normal-mode destination may use a host-native provider."""
    register_destination_kind(DestinationKindSpec(kind="site", doc="static site"))
    register_destination_provider(
        DestinationProviderSpec(
            name="native-pages",
            kind="site",
            hosts=("github-actions", "gitlab-ci"),
            environment="github-pages",
            host_native="pages",
            extension="pages-ext",
        )
    )
    register_destination_provider(
        DestinationProviderSpec(
            name="cdn-site",
            kind="site",
            environment="cdn",
            extension="cdn-ext",
        )
    )

    # 1. Two active host-native targets refuse clearly.
    ws_two = _write_ws(
        tmp_path / "two-native",
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[destinations.site]]\nname = "docs"\npath = "site"\n'
        'provider = "native-pages"\n'
        '[[destinations.site]]\nname = "web"\npath = "dist"\n'
        'provider = "native-pages"\n',
    )
    with pytest.raises(
        _FAILURES,
        match=r"multiple active destinations resolve to host-native 'pages'.*docs, web",
    ):
        resolve_destinations(ws_two)

    # 2. One active + one disabled (enabled = false) succeeds.
    ws_one_disabled = _write_ws(
        tmp_path / "one-disabled",
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[destinations.site]]\nname = "docs"\npath = "site"\n'
        'provider = "native-pages"\n'
        '[[destinations.site]]\nname = "web"\npath = "dist"\n'
        'provider = "native-pages"\nenabled = false\n',
    )
    resolved = resolve_destinations(ws_one_disabled)
    assert [(r.name, r.mode) for r in resolved] == [
        ("docs", "normal"),
        ("web", "skipped"),
    ]

    # 3. Two targets on disjoint CI hosts succeed because only one is active per host.
    ws_disjoint_hosts = _write_ws(
        tmp_path / "disjoint-hosts",
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[destinations.site]]\nname = "gh-docs"\npath = "site"\n'
        'provider = "native-pages"\nhosts = ["github-actions"]\n'
        '[[destinations.site]]\nname = "gl-docs"\npath = "public"\n'
        'provider = "native-pages"\nhosts = ["gitlab-ci"]\n',
    )
    resolved_gh = resolve_destinations(ws_disjoint_hosts)
    assert [(r.name, r.mode) for r in resolved_gh] == [
        ("gh-docs", "normal"),
        ("gl-docs", "skipped"),
    ]

    # 4. One host-native + one non-host-native site target succeeds.
    ws_mixed = _write_ws(
        tmp_path / "mixed",
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[destinations.site]]\nname = "docs"\npath = "site"\n'
        'provider = "native-pages"\n'
        '[[destinations.site]]\nname = "web"\npath = "dist"\nprovider = "cdn-site"\n',
    )
    assert len(resolve_destinations(ws_mixed)) == 2

    # 5. Under [deploy] mode = "local", multiple targets use local-folder cleanly.
    local_root = tmp_path / "deploys"
    ws_local = _write_ws(
        tmp_path / "local-two",
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        f'[deploy]\nmode = "local"\nlocal-root = "{local_root.as_posix()}"\n'
        '[[destinations.site]]\nname = "docs"\npath = "site"\n'
        'provider = "native-pages"\n'
        '[[destinations.site]]\nname = "web"\npath = "dist"\n'
        'provider = "native-pages"\n',
    )
    resolved_local = resolve_destinations(ws_local)
    assert [r.mode for r in resolved_local] == ["local", "local"]
