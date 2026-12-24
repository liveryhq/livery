"""SSH static-site destination extension for the livery workshop.

[livery.extensions.ssh.read_ssh_config][] reads ``[ssh]`` defaults and
``[[destinations.site]]`` entries (``provider = "ssh"``) from ``workshop.toml``
into an [livery.extensions.ssh.SshConfig][];
[livery.extensions.ssh.deploy_ssh_site][] streams the built site archive over
``ssh`` stdin with optional atomic staging swap, in-memory ``metadata.json``
injection, post-deploy commands, and full private-key redaction.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.ssh._contract import (
        DEFAULT_ENVIRONMENT as DEFAULT_ENVIRONMENT,
    )
    from livery.extensions.ssh._contract import (
        DEFAULT_HOST_KEY_CHECKING as DEFAULT_HOST_KEY_CHECKING,
    )
    from livery.extensions.ssh._contract import DEFAULT_KEY_ENV as DEFAULT_KEY_ENV
    from livery.extensions.ssh._contract import DEFAULT_PORT as DEFAULT_PORT
    from livery.extensions.ssh._contract import (
        HOST_KEY_CHECKING_MODES as HOST_KEY_CHECKING_MODES,
    )
    from livery.extensions.ssh._contract import SshConfig as SshConfig
    from livery.extensions.ssh._contract import SshDeployResult as SshDeployResult
    from livery.extensions.ssh._contract import SshError as SshError
    from livery.extensions.ssh._contract import SshSiteTarget as SshSiteTarget
    from livery.extensions.ssh._contract import parse_ssh_config as parse_ssh_config
    from livery.extensions.ssh._contract import read_ssh_config as read_ssh_config
    from livery.extensions.ssh._contract import ssh_enabled as ssh_enabled
    from livery.extensions.ssh._transport import CI_ENV_VARS as CI_ENV_VARS
    from livery.extensions.ssh._transport import (
        build_metadata_payload as build_metadata_payload,
    )
    from livery.extensions.ssh._transport import build_site_tar as build_site_tar
    from livery.extensions.ssh._transport import (
        decode_private_key as decode_private_key,
    )
    from livery.extensions.ssh._transport import deploy_ssh_site as deploy_ssh_site
    from livery.extensions.ssh._transport import is_ci as is_ci
    from livery.extensions.ssh._transport import redact_secrets as redact_secrets

__version__: str = _distribution_version("livery-extensions-ssh")

__all__ = [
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
]

_EXPORTS: dict[str, str] = {
    "CI_ENV_VARS": "livery.extensions.ssh._transport",
    "DEFAULT_ENVIRONMENT": "livery.extensions.ssh._contract",
    "DEFAULT_HOST_KEY_CHECKING": "livery.extensions.ssh._contract",
    "DEFAULT_KEY_ENV": "livery.extensions.ssh._contract",
    "DEFAULT_PORT": "livery.extensions.ssh._contract",
    "HOST_KEY_CHECKING_MODES": "livery.extensions.ssh._contract",
    "SshConfig": "livery.extensions.ssh._contract",
    "SshDeployResult": "livery.extensions.ssh._contract",
    "SshError": "livery.extensions.ssh._contract",
    "SshSiteTarget": "livery.extensions.ssh._contract",
    "build_metadata_payload": "livery.extensions.ssh._transport",
    "build_site_tar": "livery.extensions.ssh._transport",
    "decode_private_key": "livery.extensions.ssh._transport",
    "deploy_ssh_site": "livery.extensions.ssh._transport",
    "is_ci": "livery.extensions.ssh._transport",
    "parse_ssh_config": "livery.extensions.ssh._contract",
    "read_ssh_config": "livery.extensions.ssh._contract",
    "redact_secrets": "livery.extensions.ssh._transport",
    "ssh_enabled": "livery.extensions.ssh._contract",
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module on each read."""
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.ssh' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
