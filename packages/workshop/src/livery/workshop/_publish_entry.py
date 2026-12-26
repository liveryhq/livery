"""Isolated Tier 1 entry point for the release ``publish`` and ``receipts`` jobs.

Invoked as ``python -I -m livery.workshop._publish_entry [--receipts-only]``
inside a hash-pinned isolated environment holding ``livery-workshop`` alone.
Never runs ``setup.sh``, never imports ``tasks.py``, never folds
``.repo.env``, and never installs non-privileged workspace members.

In default mode (``publish`` job), verifies SHA-256 digests of the
prebuilt distributions collected from ``build`` / ``wheels``, uploads
them with ``uv publish``, waits for the index to serve each version, and
cuts receipt tags with the default job token. When GitHub rejects a tag
push over a workflow-file diff, records deferred receipts and writes
``pending_receipts=true`` to ``GITHUB_OUTPUT`` so the conditional
``receipts`` fallback job runs in ``automation``.

In ``--receipts-only`` mode (``receipts`` job), never uploads to package
indexes: independently verifies each version is served on the index and
pushes any missing receipt tags (plus ``store = "releases"`` assets from
the collected ``dists*`` artifact when present).
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from livery.footman import Failed
from livery.workshop._publish import isolated_publish_wave


def _write_github_output(key: str, value: str) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not out_path:
        return
    with Path(out_path).open("a", encoding="utf-8") as handle:
        handle.write(f"{key}={value}\n")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -I -m livery.workshop._publish_entry``."""
    parser = argparse.ArgumentParser(
        prog="livery.workshop._publish_entry",
        description="Verify prebuilt release distributions and publish in isolation.",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="workspace root directory (default: current directory)",
    )
    parser.add_argument(
        "--ref",
        default="",
        help="release squash commit to publish (default: HEAD)",
    )
    parser.add_argument(
        "--receipts-only",
        action="store_true",
        help="verify index state and push deferred receipt tags without index uploads",
    )
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    github_output = bool(os.environ.get("GITHUB_OUTPUT", "").strip())
    defer = github_output and not parsed.receipts_only
    root_path = Path(parsed.root).resolve()
    try:
        outcome = isolated_publish_wave(
            root_path,
            ref=parsed.ref
            or os.environ.get("WORKSHOP_INPUT_REF", "")
            or os.environ.get("TARGET_REF", "")
            or os.environ.get("ref", ""),  # noqa: SIM112
            token=""
            if parsed.receipts_only
            else os.environ.get("UV_PUBLISH_TOKEN", ""),
            defer_workflow_tag_refusal=defer,
            receipts_only=parsed.receipts_only,
        )
    except Failed as error:
        print(f"publish: {error}", file=sys.stderr)
        return 1
    if not parsed.receipts_only:
        _write_github_output(
            "pending_receipts",
            "true" if outcome.deferred_receipts else "false",
        )
        _flush_release_traces_and_about(root_path)
    if parsed.receipts_only:
        print(f"  receipts: {len(outcome.receipts)} member(s) verified and tagged")
    elif outcome.deferred_receipts:
        print(
            f"  wave: {len(outcome.receipts)} member(s) published"
            f" ({len(outcome.deferred_receipts)} receipt tag(s) deferred)"
        )
    else:
        print(f"  wave: {len(outcome.receipts)} member(s) published")
    return 0


def _flush_release_traces_and_about(root: Path) -> None:
    """Best-effort push of spooled ``release`` ``build`` traces and ``ABOUT``."""
    try:
        from livery.workshop._contract import load_contract_unjudged
        from livery.workshop._traces import about, push_spooled, release_spool_dir

        contract = load_contract_unjudged(root / "workshop.toml")
        ci_tbl = contract.get("ci") or {}
        if bool(ci_tbl.get("profile", False)) and release_spool_dir(root).is_dir():
            line = push_spooled(root)
            if line:
                print(f"  {line}")
        about_line = about(root)
        if about_line:
            print(f"  {about_line}")
    except Exception as error:
        print(f"  profile: release trace/about flush skipped ({error})")


if __name__ == "__main__":
    raise SystemExit(main())
