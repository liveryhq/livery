"""The package skeleton holds together."""

from __future__ import annotations

import livery.extensions.ssh as package


def test_imports_and_carries_a_version() -> None:
    from importlib.metadata import version

    assert package.__version__ == version("livery-extensions-ssh")


def test_the_public_surface_is_pinned() -> None:
    assert set(package.__all__) == {
        "CI_ENV_VARS",
        "DEFAULT_ENVIRONMENT",
        "DEFAULT_HOST_KEY_CHECKING",
        "DEFAULT_KEY_ENV",
        "DEFAULT_PORT",
        "HOST_KEY_CHECKING_MODES",
        "SshConfig",
        "SshDeployResult",
        "SshError",
        "SshSiteTarget",
        "__version__",
        "build_metadata_payload",
        "build_site_tar",
        "decode_private_key",
        "deploy_ssh_site",
        "is_ci",
        "parse_ssh_config",
        "read_ssh_config",
        "redact_secrets",
        "ssh_enabled",
    }
