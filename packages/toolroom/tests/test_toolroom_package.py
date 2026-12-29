"""The store's package contract: its surface and its version."""

from __future__ import annotations

from importlib.metadata import version

import livery.toolroom as package


def test_the_version_is_the_installed_distributions() -> None:
    assert package.__version__ == version("livery-toolroom")


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {
        "ARCHES",
        "ARCHIVE_SUFFIXES",
        "FORMATS",
        "GRAPH_FORMATS",
        "artifact_format",
        "attach_sk_sshsig",
        "attach_sshsig",
        "build_sk_sshsig_blob",
        "build_ssh_sshsig_blob",
        "DOWNLOAD_KINDS",
        "DEFAULT_ENV_DIR",
        "DEFAULT_INDEX",
        "DEFAULT_INDEX_KEY",
        "DEFAULT_INDEX_KEYS",
        "DEFAULT_WORKERS",
        "ENV_META",
        "ENV_SCHEMA",
        "Graph",
        "HOSTS",
        "KEYS_FILE",
        "KEYS_SCHEMA",
        "KEY_PREFIX",
        "KINDS",
        "KNOWN_STUB_TARGETS",
        "RUNTIMES",
        "LAYOUT_KEYS",
        "LAYOUT_VERSION",
        "LEGACY_ENV_DIR",
        "LEGACY_ENV_META",
        "OPTION_KEYS",
        "OPTION_NAME_RE",
        "OPTION_TYPES",
        "Option",
        "PACKAGE_VAR",
        "VERSION_VAR",
        "PLATFORMS",
        "POINTER",
        "POINTER_FILE",
        "POINTER_SCHEMA",
        "PYTHON_STUBS_PACKAGE",
        "RECEIPT_SCHEMA",
        "SURFACE_PLATFORMS",
        "RECORD_SUFFIX",
        "ROLE_KEYS",
        "ROLE_POINTER",
        "VERB_KEYS",
        "VERIFY_METHODS",
        "LINKS",
        "LOCK_FILE",
        "MODES",
        "STUBS_META",
        "STUBS_SCHEMA",
        "STUB_TARGETS",
        "TOOLS",
        "URLS",
        "CONFIG_FILES",
        "CONSTRAINT_OPS",
        "SCHEMA_FRAGMENT",
        "SIGNATURE_ALG",
        "SK_DEFAULT_APPLICATION",
        "SK_KEY_PREFIX",
        "SK_SIGNATURE_ALG",
        "SSH_SIGNATURE_ALG",
        "SSHSIG_KEYS_NAMESPACE",
        "SSHSIG_POINTER_NAMESPACE",
        "TABLE",
        "TableError",
        "read_table",
        "Artifact",
        "Catalogue",
        "CatalogueError",
        "Component",
        "Constraint",
        "DamagedView",
        "DelegatedKey",
        "Delta",
        "Deployment",
        "Ensured",
        "Env",
        "EnvError",
        "Event",
        "Fetched",
        "FetchError",
        "UnpackError",
        "api_headers",
        "fetch_bytes",
        "fetch_file",
        "fetch_json",
        "unpack",
        "Home",
        "Layout",
        "Listed",
        "Lock",
        "LockError",
        "Locked",
        "Materialised",
        "NameCollision",
        "Observation",
        "Progress",
        "Record",
        "RecordDelta",
        "RecordError",
        "Requirement",
        "Scope",
        "SignatureError",
        "Spec",
        "SpecError",
        "Store",
        "StoreError",
        "StubTarget",
        "Stubbed",
        "SupplyRequest",
        "SupplyResult",
        "Surface",
        "SurfaceObservation",
        "ToolReceipt",
        "ToolSpec",
        "ToolroomError",
        "Verb",
        "__version__",
        "default_mode",
        "decode_envelope",
        "decode_keys_payload",
        "decode_pointer_payload",
        "decode_public_key",
        "decode_sk_public_key",
        "ed25519_public_key",
        "ed25519_sign",
        "ed25519_verify",
        "encode_envelope",
        "encode_pointer_payload",
        "encode_public_key",
        "encode_sk_public_key",
        "export_schema",
        "extract_sshsig_blob",
        "generate_keypair",
        "key_id",
        "parse_openssh_public_key",
        "parse_root_keys",
        "sign_document",
        "sign_keys_document",
        "validate_public_key",
        "verify_keys_document",
        "verify_pointer",
        "verify_sk_sshsig",
        "verify_ssh_sshsig",
        "BUILD_FILE",
        "CACHE_DIRS",
        "build_current",
        "check_stubs",
        "check_target_stubs",
        "host_key",
        "observations",
        "origin_matches",
        "read_pointer",
        "index_label",
        "index_source",
        "is_records",
        "is_script_target",
        "mode_of",
        "normalize_option_type",
        "normalize_stub_relpath",
        "parse_exclude_newer",
        "parse_hosts",
        "parse_stub_targets",
        "patch_stub_targets_toml",
        "platforms_phrase",
        "python_class_name",
        "read_trampoline",
        "write_trampoline",
        "receipt_gap",
        "records_in",
        "records_source",
        "remove_target_stubs",
        "render_python_handles",
        "render_python_observation",
        "render_python_stub",
        "resolve",
        "resolve_graph",
        "resolve_lock",
        "resolve_npm_graph",
        "resolve_pypi_graph",
        "runtime_of",
        "schema",
        "bun_global_project",
        "npm_cli",
        "silent",
        "source_mark",
        "sources_from_table",
        "spec_from",
        "stubs_current",
        "surface_at",
        "target_stubs_current",
        "tree_fingerprint",
        "validate",
        "validate_table",
        "version_key",
        "with_graphs",
        "write_stubs",
        "write_target_stubs",
    }
    assert isinstance(package.LAYOUT_VERSION, int)
    assert package.LAYOUT_VERSION >= 2


def test_runtime_dependencies_exclude_tools_footman_and_workshop() -> None:
    import tomllib
    from pathlib import Path

    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = [d.lower() for d in data["project"]["dependencies"]]
    assert any(d.startswith("livery-strongroom") for d in deps), deps
    assert any(d.startswith("pynacl") for d in deps), deps
    for forbidden in ("livery-tools", "livery-footman", "livery-workshop"):
        assert not any(d.startswith(forbidden) for d in deps), deps


def test_toolroom_error_validates_closed_codes() -> None:
    import pytest

    class _SampleError(package.ToolroomError, ValueError):
        CODES = ("alpha", "beta")

    err = _SampleError("detail", code="alpha")
    assert err.code == "alpha"
    assert isinstance(err, package.ToolroomError)
    assert isinstance(err, ValueError)
    with pytest.raises(ValueError, match="unknown error code"):
        _SampleError("detail", code="gamma")

    class _DerivedSampleError(_SampleError):
        pass

    assert _DerivedSampleError("detail", code="beta").code == "beta"
