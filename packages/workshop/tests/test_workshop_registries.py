"""The unified [[registries.<kind>]] destination ladder, every rung and refusal."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.forge.testing import FakeForge
from livery.workshop._contract import toml_string
from livery.workshop._registries import (
    RegistryTarget,
    resolve_registries,
    resolve_registry,
)
from workshop_installed import ensure_example_registries

_FAILURES = (BaseException,)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    ensure_example_registries("conan", "container")
    for name in (
        "PYTHON_REGISTRY_URL",
        "PYTHON_PUBLISH_INDEX",
        "PYTHON_REGISTRY_TOKEN",
        "CONAN_REMOTE_URL",
        "CONTAINER_REGISTRY",
        "CARGO_REGISTRY_URL",
        "CARGO_PUBLISH_REGISTRY",
        "CARGO_REGISTRY_TOKEN",
        "FORGE_TOKEN",
        "CUSTOM_TOK_1",
        "CUSTOM_TOK_2",
    ):
        monkeypatch.delenv(name, raising=False)


def _workspace(
    tmp_path: Path,
    contract: str = "[workspace]\n",
) -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(contract, encoding="utf-8")
    return root


# Refusals first, then each rung from the bottom up.


def test_an_unknown_kind_refuses_naming_the_vocabulary(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    with pytest.raises(_FAILURES, match="conan, container, python"):
        resolve_registry(root, "npm")
    from livery.workshop._registries import registry

    with pytest.raises(_FAILURES, match="conan, container, python"):
        registry(root, "npm")


def test_undeclared_registry_kind_in_contract_refuses(tmp_path: Path) -> None:
    root = _workspace(
        tmp_path,
        '[workspace]\n[[registries.pyton]]\nurl = "https://idx.example/simple"\n',
    )
    with pytest.raises(_FAILURES, match="pyton"):
        resolve_registries(root, "python")


def test_reserved_registry_kind_names_refuse_in_extension_toml(tmp_path: Path) -> None:
    from livery.workshop._declaration import DeclarationError, registry_specs_of

    for reserved in ("source", "oidc"):
        with pytest.raises(DeclarationError, match="reserved policy key name"):
            registry_specs_of(
                {"registries": {reserved: {}}}, tmp_path / "extension.toml"
            )


def test_no_rung_answering_refuses_teaching_the_declaration(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path)
    with pytest.raises(_FAILURES, match="local folder included"):
        resolve_registry(root, "conan")


def test_legacy_bare_string_and_single_table_declarations_refuse_showing_array_form(
    tmp_path: Path,
) -> None:
    root1 = _workspace(
        tmp_path / "str",
        '[workspace]\n[registries]\nconan = "https://artifactory.example/conan"\n',
    )
    with pytest.raises(_FAILURES, match=r"registries\.conan.*list"):
        resolve_registries(root1, "conan")

    root2 = _workspace(
        tmp_path / "tbl",
        '[workspace]\n[registries.python]\nurl = "https://idx.example/simple"\n',
    )
    with pytest.raises(_FAILURES, match=r"registries\.python.*list"):
        resolve_registries(root2, "python")


def test_python_falls_through_to_ecosystem_default(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    assert resolve_registry(root, "python") == RegistryTarget(
        kind="python",
        url="https://pypi.org/simple",
        publish_url="https://upload.pypi.org/legacy/",
    )


def test_the_contract_array_declares_any_host_and_preserves_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeForge()
    repo = fake.repository("acme", "ws")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository", lambda _root: repo
    )
    root = _workspace(
        tmp_path,
        "[workspace]\n"
        '[[registries.python]]\nurl = "https://one.example/simple"\n'
        'publish = "https://one.example/upload"\ntoken-env = "CUSTOM_TOK_1"\n'
        '[[registries.python]]\nurl = "https://two.example/simple"\n'
        'token-env = "CUSTOM_TOK_2"\n'
        '[[registries.python]]\nstore = "releases"\n'
        '[[registries.conan]]\nurl = "https://artifactory.example/api/conan/team"\n'
        '[[registries.container]]\nurl = "harbor.example/acme"\n',
    )
    monkeypatch.setenv("CUSTOM_TOK_1", "tok-1")
    monkeypatch.setenv("CUSTOM_TOK_2", "tok-2")
    monkeypatch.setenv("PYTHON_REGISTRY_TOKEN", "kind-tok")

    targets = resolve_registries(root, "python")
    assert len(targets) == 3
    assert targets[0].url == "https://one.example/simple"
    assert targets[0].publish_url == "https://one.example/upload"
    assert targets[0].token == "tok-1"
    assert targets[1].url == "https://two.example/simple"
    assert targets[1].token == "tok-2"
    assert targets[2].releases is True
    assert targets[2].read_only is False

    assert resolve_registry(root, "conan").url == (
        "https://artifactory.example/api/conan/team"
    )
    container = resolve_registry(root, "container")
    assert container.url == "harbor.example/acme" and not container.local


def test_the_kinds_variable_serves_one_entry_and_not_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHON_REGISTRY_TOKEN", "kind-tok")
    one = _workspace(
        tmp_path / "one",
        '[workspace]\n[[registries.python]]\nurl = "https://one.example/simple"\n',
    )
    assert resolve_registries(one, "python")[0].token == "kind-tok"

    two = _workspace(
        tmp_path / "two",
        "[workspace]\n"
        '[[registries.python]]\nurl = "https://one.example/simple"\n'
        '[[registries.python]]\nurl = "https://two.example/simple"\n',
    )
    assert [t.token for t in resolve_registries(two, "python")] == ["", ""]


def test_store_and_address_conflict_and_foreign_release_is_read_only(
    tmp_path: Path,
) -> None:
    both = _workspace(
        tmp_path / "both",
        "[workspace]\n"
        '[[registries.python]]\nstore = "releases"\nurl = "https://idx.example"\n',
    )
    with pytest.raises(_FAILURES, match="cannot combine store"):
        resolve_registries(both, "python")

    bad_store = _workspace(
        tmp_path / "bad-store",
        '[workspace]\n[[registries.python]]\nstore = "s3"\n',
    )
    with pytest.raises(_FAILURES, match=r"releases"):
        resolve_registries(bad_store, "python")

    foreign = _workspace(
        tmp_path / "foreign",
        "[workspace]\n"
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[registries.python]]\nstore = "releases"\nrepository = "other/widgets"\n',
    )
    (target,) = resolve_registries(foreign, "python")
    assert target.releases is True
    assert target.read_only is True
    assert target.repository == "other/widgets"
    assert target.url == "https://github.com/other/widgets"


def test_a_folder_declaration_is_first_class(tmp_path: Path) -> None:
    share = tmp_path / "share" / "registry"
    root = _workspace(
        tmp_path,
        f"[workspace]\n[[registries.conan]]\nurl = {toml_string(str(share))}\n",
    )
    target = resolve_registry(root, "conan")
    assert target.local and target.url == str(share)
    root2 = _workspace(
        tmp_path / "two",
        '[workspace]\n[[registries.container]]\nurl = "file:///mnt/registry/acme"\n',
    )
    target2 = resolve_registry(root2, "container")
    assert target2.local and target2.url == "/mnt/registry/acme"


def test_the_env_declaration_wins_and_replaces_declared_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(
        tmp_path,
        "[workspace]\n"
        '[[registries.conan]]\nurl = "https://committed-1.example/conan"\n'
        '[[registries.conan]]\nurl = "https://committed-2.example/conan"\n',
    )
    monkeypatch.setenv("CONAN_REMOTE_URL", "https://machine.example/conan")
    resolved = resolve_registries(root, "conan")
    assert len(resolved) == 1
    assert resolved[0].url == "https://machine.example/conan"


def test_a_python_declaration_splits_read_and_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHON_REGISTRY_URL", "https://idx.example/simple")
    monkeypatch.setenv("PYTHON_PUBLISH_INDEX", "https://idx.example/pypi")
    root = _workspace(tmp_path)
    target = resolve_registry(root, "python")
    assert target.url == "https://idx.example/simple"
    assert target.publish_url == "https://idx.example/pypi"


def test_the_forge_rung_serves_when_nothing_is_declared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(
        tmp_path,
        '[workspace]\n[forge]\nkind = "gitea"\nowner = "acme"\n',
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge", lambda _root: FakeForge()
    )
    python = resolve_registry(root, "python")
    assert python.url == "https://fake.example/api/packages/acme/pypi/simple"
    assert python.publish_url == "https://fake.example/api/packages/acme/pypi"
    assert resolve_registry(root, "container").url == "registry.fake.example/acme"


def test_an_anonymous_resolution_carries_no_token(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    assert resolve_registry(root, "python").token == ""


def test_the_env_token_rides_whatever_rung_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHON_REGISTRY_TOKEN", "env-token")
    root = _workspace(tmp_path)
    target = resolve_registry(root, "python")
    assert target.url == "https://pypi.org/simple"
    assert target.token == "env-token"


def test_the_forge_rung_carries_the_lane_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(
        tmp_path,
        '[workspace]\n[forge]\nkind = "gitea"\nowner = "acme"\n',
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge", lambda _root: FakeForge()
    )
    monkeypatch.setenv("FORGE_TOKEN", "lane-token")
    target = resolve_registry(root, "python")
    assert target.url == "https://fake.example/api/packages/acme/pypi/simple"
    assert target.token == "lane-token"


def test_the_forge_rung_carries_the_connections_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(
        tmp_path,
        '[workspace]\n[forge]\nkind = "gitea"\nowner = "acme"\n',
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge",
        lambda _root: FakeForge(token="dialect-token"),
    )
    monkeypatch.delenv("FORGE_TOKEN", raising=False)
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    assert resolve_registry(root, "python").token == "dialect-token"


def test_a_declared_forge_address_keeps_the_lane_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(
        tmp_path,
        "[workspace]\n"
        '[forge]\nkind = "gitea"\nowner = "acme"\n'
        "[[registries.python]]\n"
        'url = "https://fake.example/api/packages/acme/pypi/simple"\n'
        'publish = "https://fake.example/api/packages/acme/pypi"\n',
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge", lambda _root: FakeForge()
    )
    monkeypatch.setenv("FORGE_TOKEN", "lane-token")
    target = resolve_registry(root, "python")
    assert target.publish_url == "https://fake.example/api/packages/acme/pypi"
    assert target.token == "lane-token"


def test_a_foreign_declared_address_never_inherits_the_lane_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(
        tmp_path,
        "[workspace]\n"
        '[forge]\nkind = "gitea"\nowner = "acme"\n'
        "[[registries.python]]\n"
        'url = "https://mirror.example/simple"\n',
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge", lambda _root: FakeForge()
    )
    monkeypatch.setenv("FORGE_TOKEN", "lane-token")
    assert resolve_registry(root, "python").token == ""


def test_the_declared_token_wins_over_the_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(
        tmp_path,
        '[workspace]\n[forge]\nkind = "gitea"\nowner = "acme"\n',
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge", lambda _root: FakeForge()
    )
    monkeypatch.setenv("FORGE_TOKEN", "lane-token")
    monkeypatch.setenv("PYTHON_REGISTRY_TOKEN", "declared-token")
    assert resolve_registry(root, "python").token == "declared-token"


def test_an_unreachable_forge_is_a_silent_rung_not_a_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("GITEA_URL", "GITEA_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    root = _workspace(
        tmp_path,
        '[workspace]\n[forge]\nkind = "gitea"\nowner = "acme"\n',
    )
    target = resolve_registry(root, "python")
    assert target.url == "https://pypi.org/simple"
    assert "did not answer" in capsys.readouterr().out


def test_custom_extension_registry_and_forge_source_policy_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Synthetic [registries.npm] resolves via Gitea under source='forge'."""
    from livery.forge import GiteaForge, GithubForge
    from livery.workshop._declaration import (
        registry_contract_keys_of,
        registry_specs_of,
    )
    from livery.workshop._registries import (
        register_registry_kind,
        trusted_publishing_audiences,
    )

    ext_data = {
        "registries": {
            "npm": {
                "protocol": "npm",
                "doc": "npm package registry destinations",
                "env-vars": ["NPM_REGISTRY_URL"],
                "credential-var": "NPM_TOKEN",
                "ecosystem-read": "https://registry.npmjs.org/",
                "ecosystem-publish": "https://registry.npmjs.org/",
            },
            "custom-unsupported": {
                "protocol": "not-on-gitea",
                "ecosystem-read": "https://public.example/",
            },
        }
    }
    specs = registry_specs_of(ext_data, tmp_path / "extension.toml")
    keys = registry_contract_keys_of(ext_data, tmp_path / "extension.toml")
    assert any(item.path == "registries.npm" for item in keys)
    for spec in specs:
        register_registry_kind(spec)

    root = _workspace(
        tmp_path,
        "[workspace]\n"
        '[forge]\nkind = "gitea"\nowner = "livery"\nurl = "http://localhost:51234"\n'
        "[registries]\n"
        'source = "forge"\n'
        "oidc = false\n"
        '[[registries.python]]\nurl = "https://pypi.org/simple"\n'
        'publish = "https://upload.pypi.org/legacy/"\noidc = true\n',
    )
    gitea = GiteaForge(api_base="http://localhost:51234/api/v1", token="lodge-tok")
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _r: gitea)

    # source="forge" ignores committed pypi.org and resolves python + npm to Gitea.
    py_target = resolve_registry(root, "python")
    assert py_target.url == "http://localhost:51234/api/packages/livery/pypi/simple"
    assert py_target.publish_url == "http://localhost:51234/api/packages/livery/pypi"
    assert py_target.oidc is False
    assert py_target.token == "lodge-tok"

    npm_target = resolve_registry(root, "npm")
    assert npm_target.url == "http://localhost:51234/api/packages/livery/npm"
    assert npm_target.token == "lodge-tok"

    # oidc = false suppresses OIDC trusted publishing cleanly on Gitea.
    assert trusted_publishing_audiences(root) == ()

    # Fail closed: when the forge does not host the protocol, never leak publicly.
    with pytest.raises(_FAILURES, match="public ecosystem defaults are disabled"):
        resolve_registry(root, "custom-unsupported")

    # On GitHub (no pypi registry), source="forge" refuses rather than hitting PyPI.
    gh = GithubForge("https://api.github.com", token="gh-tok")
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _r: gh)
    with pytest.raises(_FAILURES, match="public ecosystem defaults are disabled"):
        resolve_registry(root, "python")


@pytest.mark.parametrize(
    ("table", "refusal"),
    [
        (
            {"url": "https://index.example"},
            "not a registry target: the table has no kind, which every"
            " registry target holds",
        ),
        (
            {"kind": "python"},
            "not a registry target: the table has no url, which every"
            " registry target holds",
        ),
        (
            {"kind": "python", "url": 8080},
            "not a registry target: url takes a str, and the table's url is"
            " of type int",
        ),
        (
            {"kind": "conan", "url": "/srv/conan", "local": "yes"},
            "not a registry target: local takes a bool, and the table's local"
            " is of type str",
        ),
        (
            {"kind": "python", "url": "https://index.example", "publish-url": "x"},
            "not a registry target: the table holds publish-url; a registry"
            " target holds kind, url, publish_url, local, token, releases,"
            " read_only, repository, token_env, oidc, audience,"
            " verify_scheme, verify_signers, verify_principal,"
            " verify_issuer, verify_workflow",
        ),
    ],
    ids=["no-kind", "no-url", "url-not-str", "local-not-bool", "unknown-key"],
)
def test_a_table_that_is_not_a_registry_target_refuses_naming_what_it_takes(
    table: dict[str, object], refusal: str
) -> None:
    from livery.workshop_sdk import RegistryTarget as PublicTarget

    with pytest.raises(ValueError) as refused:
        PublicTarget.from_table(table)
    assert str(refused.value) == refusal


def test_a_refused_token_names_its_type_and_never_its_value() -> None:
    table: dict[str, object] = {"kind": "python", "url": "u", "token": b"s3cret"}
    with pytest.raises(ValueError) as refused:
        RegistryTarget.from_table(table)
    assert "token takes a str" in str(refused.value)
    assert "s3cret" not in str(refused.value)


def test_the_table_the_engine_writes_reads_back_as_its_target() -> None:
    from livery.workshop._registries import target_table
    from livery.workshop_sdk import RegistryTarget as PublicTarget

    assert PublicTarget is RegistryTarget
    target = RegistryTarget(
        kind="conan",
        url="https://forge.example/acme/ws",
        publish_url="https://upload.example",
        local=True,
        token="lane",
        releases=True,
        read_only=False,
        repository="",
        token_env="CONAN_TOK",
        oidc=False,
        audience="",
    )
    assert RegistryTarget.from_table(target_table(target)) == target
    assert RegistryTarget.from_table({"kind": "python", "url": "u"}) == (
        RegistryTarget(kind="python", url="u")
    )


def test_python_bootstrap_and_runtime_registry_work_without_extensions_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Base ``contract.toml`` declares python so bootstrap works standalone."""
    from livery.workshop._contract import load_contract
    from livery.workshop._contract_keys import declarations
    from livery.workshop._registries import (
        RegistryKindSpec,
        all_registry_specs,
        register_registry_kind,
        restore,
    )

    monkeypatch.setattr("livery.footman.installed_entry_points", lambda _group: ())
    restore({})
    declarations.cache_clear()
    try:
        assert "python" in all_registry_specs()
        root = _workspace(
            tmp_path / "py",
            '[workspace]\n[[registries.python]]\nurl = "https://idx.example/simple"\n',
        )
        assert load_contract(root / "workshop.toml")["registries"]["python"] == [
            {"url": "https://idx.example/simple"}
        ]
        assert resolve_registry(root, "python").url == "https://idx.example/simple"

        register_registry_kind(RegistryKindSpec(kind="custom", protocol="custom"))
        custom_root = _workspace(
            tmp_path / "custom",
            '[workspace]\n[[registries.custom]]\nurl = "https://custom.example"\n',
        )
        assert resolve_registry(custom_root, "custom").url == "https://custom.example"
    finally:
        declarations.cache_clear()


def test_store_forge_resolves_multi_target_respects_token_env_and_refuses_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``store = "forge"`` resolves forge registries and refuses invalid combos."""
    from livery.forge import GiteaForge, GithubForge
    from livery.workshop._registries import RegistryKindSpec, register_registry_kind

    register_registry_kind(
        RegistryKindSpec(
            kind="cargo",
            protocol="cargo",
            env_vars=("CARGO_REGISTRY_INDEX", "CARGO_REGISTRY_PUBLISH_URL"),
            credential_var="CARGO_REGISTRY_TOKEN",
            ecosystem_read="https://index.crates.io/",
            ecosystem_publish="https://crates.io",
            oidc_audience="crates.io",
            oidc_reads_as="CARGO_ID_TOKEN",
            releases_fallback=False,
        )
    )

    # 1. Invalid combinations refuse clearly before resolving.
    for suffix, extra in (
        ("with-url", 'url = "https://idx.example/"\n'),
        ("with-publish", 'publish = "https://idx.example/"\n'),
        ("with-repo", 'repository = "other/repo"\n'),
        ("with-verify", 'verify-scheme = "ssh"\n'),
    ):
        bad = _workspace(
            tmp_path / f"bad-{suffix}",
            "[workspace]\n"
            '[forge]\nkind = "gitea"\nowner = "acme"\n'
            f'[[registries.cargo]]\nstore = "forge"\n{extra}',
        )
        with pytest.raises(_FAILURES):
            resolve_registries(bad, "cargo")

    # 2. Missing [forge] owner refuses clearly.
    no_owner = _workspace(
        tmp_path / "no-owner",
        '[workspace]\n[[registries.cargo]]\nstore = "forge"\n',
    )
    with pytest.raises(_FAILURES, match="requires \\[forge\\] owner"):
        resolve_registries(no_owner, "cargo")

    # 3. GitHub hosts no Cargo registry -> store = "forge" refuses naming forge & kind.
    gh_root = _workspace(
        tmp_path / "gh",
        "[workspace]\n"
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[registries.cargo]]\nstore = "forge"\n',
    )
    gh = GithubForge("https://api.github.com", token="gh-tok")
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _r: gh)
    with pytest.raises(_FAILURES, match=r"github hosts no cargo"):
        resolve_registries(gh_root, "cargo")

    # 4. [registries] source = "forge" on GitHub refuses Cargo rather than crates.io.
    gh_source_forge = _workspace(
        tmp_path / "gh-src-forge",
        "[workspace]\n"
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[registries]\nsource = "forge"\n',
    )
    with pytest.raises(_FAILURES, match=r"hosts no cargo registry"):
        resolve_registries(gh_source_forge, "cargo")

    # 5. Multi-target crates.io + Artifactory + store="forge" on Gitea resolves all.
    gitea = GiteaForge(api_base="http://localhost:51234/api/v1", token="gitea-lane-tok")
    monkeypatch.setattr("livery.workshop._forge_lane.this_forge", lambda _r: gitea)
    monkeypatch.setenv("CARGO_REGISTRY_TOKEN", "crates-tok")
    monkeypatch.setenv("CUSTOM_TOK_1", "art-tok")
    monkeypatch.setenv("CUSTOM_TOK_2", "custom-forge-tok")

    multi = _workspace(
        tmp_path / "multi",
        "[workspace]\n"
        '[forge]\nkind = "gitea"\nowner = "livery"\nurl = "http://localhost:51234"\n'
        "[registries]\n"
        "[[registries.cargo]]\n"
        'url = "https://index.crates.io/"\n'
        'publish = "https://crates.io"\n'
        'token-env = "CARGO_REGISTRY_TOKEN"\n'
        "[[registries.cargo]]\n"
        'url = "https://artifactory.example/api/cargo/team/index/"\n'
        'publish = "https://artifactory.example/api/cargo/team"\n'
        'token-env = "CUSTOM_TOK_1"\n'
        "[[registries.cargo]]\n"
        'store = "forge"\n',
    )
    targets = resolve_registries(multi, "cargo")
    assert len(targets) == 3
    assert targets[0].url == "https://index.crates.io/"
    assert targets[0].publish_url == "https://crates.io"
    assert targets[0].token == "crates-tok"
    assert targets[1].publish_url == "https://artifactory.example/api/cargo/team"
    assert targets[1].token == "art-tok"
    assert targets[2].url == "http://localhost:51234/api/packages/livery/cargo"
    assert targets[2].publish_url == "http://localhost:51234/api/packages/livery/cargo"
    assert targets[2].token == "gitea-lane-tok"

    # 6. token-env on store = "forge" overrides the lane token cleanly.
    tok_override = _workspace(
        tmp_path / "tok-override",
        "[workspace]\n"
        '[forge]\nkind = "gitea"\nowner = "livery"\nurl = "http://localhost:51234"\n'
        '[[registries.cargo]]\nstore = "forge"\ntoken-env = "CUSTOM_TOK_2"\n',
    )
    (forge_target,) = resolve_registries(tok_override, "cargo")
    assert forge_target.token == "custom-forge-tok"
    assert forge_target.token_env == "CUSTOM_TOK_2"
    assert (
        forge_target.publish_url == "http://localhost:51234/api/packages/livery/cargo"
    )
