"""Workspace-relative POSIX VFS path normalization and boundary checks."""

from __future__ import annotations

from livery.workshop_sdk._errors import SdkError


def normalize_relpath(relpath: str) -> str:
    """Normalize and validate a workspace-relative VFS path.

    Args:
        relpath: Relative path using ``/`` separators, or ``"."`` for the
            workspace root.

    Returns:
        Canonical workspace-relative path (``"."`` for the workspace root,
        otherwise ``/``-joined segments without leading or trailing slashes).

    Raises:
        SdkError: With ``code="invalid_path"`` when *relpath* is empty, not a
            ``str``, contains NUL bytes or backslashes, starts with ``/`` or a
            Windows drive prefix, or traverses above the workspace root.
    """
    if not isinstance(relpath, str) or not relpath:
        raise SdkError(
            f"workspace path must be a non-empty string: {relpath!r}",
            code="invalid_path",
        )
    if "\x00" in relpath:
        raise SdkError(
            f"workspace path contains NUL byte: {relpath!r}",
            code="invalid_path",
        )
    if "\\" in relpath:
        raise SdkError(
            f"workspace path must use '/' separators: {relpath!r}",
            code="invalid_path",
        )
    if relpath.startswith("/"):
        raise SdkError(
            f"workspace path must be relative, got {relpath!r}",
            code="invalid_path",
        )
    first = relpath.split("/", maxsplit=1)[0]
    if (
        len(first) >= 2
        and first[1] == ":"
        and first[0].isascii()
        and first[0].isalpha()
    ):
        raise SdkError(
            f"workspace path must not carry a Windows drive prefix: {relpath!r}",
            code="invalid_path",
        )
    parts: list[str] = []
    for segment in relpath.split("/"):
        if not segment or segment == ".":
            continue
        if segment == "..":
            if not parts:
                raise SdkError(
                    f"workspace path escapes root: {relpath!r}",
                    code="invalid_path",
                )
            parts.pop()
        else:
            parts.append(segment)
    return "/".join(parts) if parts else "."


def validate_series_name(series: str) -> str:
    """Validate a slash-delimited telemetry/state *series* identifier.

    Args:
        series: Non-empty logical series name such as ``"metrics"`` or
            ``"observatory/index"``.

    Returns:
        The validated *series* string.

    Raises:
        SdkError: With ``code="invalid_payload"`` when *series* is empty,
            contains backslashes or NUL bytes, has leading/trailing/empty
            slash segments, or contains ``"."`` or ``".."`` segments.
    """
    if not isinstance(series, str) or not series:
        raise SdkError(
            f"series name must be a non-empty string: {series!r}",
            code="invalid_payload",
        )
    if "\x00" in series or "\\" in series:
        raise SdkError(
            f"series name contains invalid character: {series!r}",
            code="invalid_payload",
        )
    segments = series.split("/")
    if any(not seg or seg in {".", ".."} for seg in segments):
        raise SdkError(
            f"series name must use clean '/' segments: {series!r}",
            code="invalid_payload",
        )
    return series
