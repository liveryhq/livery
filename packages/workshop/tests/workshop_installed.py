"""Skip a test while an extension it mounts is not installed, naming its distribution.

The workshop's suite mounts extensions that ship as distributions of
their own: the tool extensions, and the extensions that left the
workshop's wheel. A run of the workshop's wheel alone, as a
release leg makes, installs none of them, so a test that mounts one
calls `skip_unless_installed` before it does. In this repository's
gate every member is installed, and the test runs.
"""

from __future__ import annotations

import pytest


def skip_unless_installed(*extensions: str) -> None:
    """Skip the running test while an extension of *extensions* is not installed.

    The reason names each missing extension and the distribution that
    ships it, so a run that skips says what to install.
    """
    from livery.workshop import _extensions

    is_present = (
        _extensions.ships_declaration
        if _extensions.installed_declaration is _extensions._INSTALLED_DECLARATION  # pyright: ignore[reportPrivateUsage]
        else lambda name: _extensions.installed_declaration(name) is not None
    )
    missing = [name for name in dict.fromkeys(extensions) if not is_present(name)]
    if missing:
        named = ", ".join(
            f"{name} ({_extensions.distribution_of(name)})" for name in missing
        )
        pytest.skip(f"not installed here: {named}")


def ensure_example_registries(*kinds: str) -> None:
    """Register example registry kinds when their owning extensions are not installed.

    Used by base workshop tests exercising the generic ``[[registries.<kind>]]``
    engine against non-python example kinds (``conan``, ``container``) in an
    isolated ``livery-workshop`` wheel where those extensions are absent.
    """
    from livery.workshop._registries import (
        RegistryKindSpec,
        all_registry_specs,
        register_registry_kind,
    )

    examples: dict[str, RegistryKindSpec] = {
        "conan": RegistryKindSpec(
            kind="conan",
            protocol="conan",
            doc=(
                "ordered conan remote destinations ([[registries.conan]]);"
                " the forge's conan registry, else its releases, when absent"
            ),
            env_vars=("CONAN_REMOTE_URL",),
            releases_fallback=True,
        ),
        "container": RegistryKindSpec(
            kind="container",
            protocol="oci",
            doc=(
                "ordered container registry destinations"
                " ([[registries.container]]); ghcr.io/<owner> on GitHub and"
                " the forge's own on Gitea when absent"
            ),
            env_vars=("CONTAINER_REGISTRY",),
        ),
    }
    owners = {"conan": "conan", "container": "docs"}
    within = frozenset(owners[kind] for kind in kinds if kind in owners)
    present = all_registry_specs(within=within if within else None)
    for kind in kinds:
        if kind not in present and kind in examples:
            register_registry_kind(examples[kind])
