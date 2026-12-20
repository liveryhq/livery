"""Isolated Tier 1 entry point for the ``govern`` job.

Invoked as ``python3 -I -m livery.workshop._govern_entry [--if-changed]``
inside an isolated environment holding pinned ``livery-workshop`` alone.
Never imports ``tasks.py``, never runs ``apply_cascade`` (never folds
``.repo.env``), and never installs non-privileged workspace members.
Reads ``workshop.toml``, ``packages/*/workshop.toml``, and ``CODEOWNERS``
strictly as data and asserts repository settings through ``livery.forge``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from livery.footman import Failed, fail
from livery.workshop._contract import load_contract, unjudged
from livery.workshop._governance import assert_configuration, contract_changed
from livery.workshop._tokens import (
    admin_token,
    host_qualifier,
    identity_config,
)
from livery.workshop._tokens import (
    in_ci as _tokens_in_ci,
)

_ZERO_SHA = "0" * 40

#: GitLab CI pipeline sources corresponding to an explicit manual trigger.
_MANUAL_PIPELINE_SOURCES: frozenset[str] = frozenset({"web", "api", "trigger"})


def _is_manual_dispatch() -> bool:
    """Whether the active CI event is an explicit manual dispatch."""
    if os.environ.get("GITHUB_EVENT_NAME", "").strip() == "workflow_dispatch":
        return True
    return os.environ.get("CI_PIPELINE_SOURCE", "").strip() in _MANUAL_PIPELINE_SOURCES


def _is_initial_branch_push() -> bool:
    """Whether the active CI push event created the branch (before SHA is all zeros)."""
    if os.environ.get("CI_COMMIT_BEFORE_SHA", "").strip() == _ZERO_SHA:
        return True
    event_path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if not event_path:
        return False
    try:
        payload = json.loads(Path(event_path).read_text("utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("created") is True:
        return True
    return str(payload.get("before") or "").strip() == _ZERO_SHA


def run_govern(
    root: Path,
    *,
    if_changed: bool = False,
    in_ci: bool | None = None,
) -> None:
    """Reconcile repository settings from *root*'s contracts in isolation.

    In CI, refuses to fall back to ``FORGE_TOKEN``: ``FORGE_ADMIN_TOKEN``
    (or its host-qualified form) must be present in the ``govern``
    environment. Outside CI, falls back to the normal admin ladder.
    """
    if if_changed:
        if _is_manual_dispatch():
            print("  manual dispatch; reconciling full governance")
        elif _is_initial_branch_push():
            print("  initial branch push; reconciling full governance")
        else:
            changed = contract_changed(root)
            if not changed:
                print(
                    "  no contract or owners path changed in HEAD; nothing to reconcile"
                )
                return
            print(f"  governed paths changed: {', '.join(changed)}")

    running_in_ci = _tokens_in_ci() if in_ci is None else in_ci
    # Isolated govern installs livery-workshop alone without extension
    # packages beside admin credentials, so extension-owned tables in
    # workshop.toml (already validated on the PR) cannot be judged here.
    with unjudged(live=True):
        if running_in_ci:
            contract = load_contract(root / "workshop.toml", live=True)
            forge_table = contract.get("forge") or {}
            kind = str(forge_table.get("kind", ""))
            url = str(forge_table.get("url", ""))
            cfg = identity_config(contract, "admin")
            if cfg.source == "app":
                qualifier = host_qualifier(kind, url)
                candidates = tuple(
                    dict.fromkeys(
                        candidate
                        for base in (cfg.effective_secret, cfg.env_var)
                        if base
                        for candidate in (
                            (f"{base}__{qualifier}", base) if qualifier else (base,)
                        )
                    )
                )
                if not any(os.environ.get(name, "").strip() for name in candidates):
                    fail(
                        "isolated govern refuses to fall back to FORGE_TOKEN in CI:"
                        f" set {cfg.effective_secret} in the govern environment"
                    )
            else:
                secret_name = cfg.effective_secret or "FORGE_ADMIN_TOKEN"
                token, var = admin_token(kind, url, ci=True, secret=secret_name)
                allowed_prefixes = tuple(
                    dict.fromkeys((secret_name, "FORGE_ADMIN_TOKEN"))
                )
                if not token or not var.startswith(allowed_prefixes):
                    fail(
                        "isolated govern refuses to fall back to FORGE_TOKEN in CI:"
                        f" set {secret_name} in the govern environment"
                    )
        assert_configuration(root)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python3 -I -m livery.workshop._govern_entry``."""
    parser = argparse.ArgumentParser(
        prog="livery.workshop._govern_entry",
        description=(
            "Reconcile forge repository settings without entering the workspace."
        ),
    )
    parser.add_argument(
        "--root",
        default=".",
        help="workspace root directory (default: current directory)",
    )
    parser.add_argument(
        "--if-changed",
        action="store_true",
        help="reconcile only when HEAD changed a governed contract or owners file",
    )
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    try:
        run_govern(Path(parsed.root).resolve(), if_changed=parsed.if_changed)
    except Failed as error:
        print(f"govern: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
