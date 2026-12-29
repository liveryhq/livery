"""Bulk conversion from mise and aqua registries into download-only tool records.

Reads mise's ``registry/*.toml`` definitions and aqua-registry's
``pkgs/**/registry.yaml`` definitions for download-only backends
(`aqua`, `github`, `gitlab`, `http`, `packslip`), producing pure-data
download-only `Record` files (`surface=None`, no `--help` extraction).

Non-download backends — plugins (`asdf`, `vfox`), scripts, and language
package installers (`cargo`, `pipx`, `npm`, `go`, `gem`, `ubi`, `dotnet`,
and similar) — are refused with `UnsupportedBackendError` naming the
backend. Every converted record preserves upstream attribution,
`allowed_origins`, and verification rules, marking tools lacking vendor
verification explicitly as `pin-on-first-sight`.
"""

from __future__ import annotations

import hashlib
import io
import re
import tarfile
import tomllib
import urllib.parse
import zipfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from livery.toolroom import (
    HOSTS,
    LAYOUT_KEYS,
    VERSION_VAR,
    Artifact,
    Layout,
    Record,
    RecordDelta,
    Store,
    artifact_format,
    fetch_bytes,
    fetch_json,
)
from livery.toolroom_registry import _provision, _verify

ALLOWED_BACKENDS: tuple[str, ...] = (
    "aqua",
    "github",
    "gitlab",
    "http",
    "packslip",
)
"""Mise backend schemes accepted by the converter (download-only)."""

ALLOWED_AQUA_TYPES: tuple[str, ...] = ("github_release", "http")
"""Aqua package types accepted by the converter (download-only)."""

_PLUGIN_BACKENDS = frozenset({"asdf", "vfox"})
_SCRIPT_BACKENDS = frozenset({"script", "sh", "bash", "shell"})
_INSTALLER_BACKENDS = frozenset(
    {
        "brew",
        "cargo",
        "composer",
        "conda",
        "core",
        "cpan",
        "dotnet",
        "gem",
        "go",
        "go_install",
        "hex",
        "luarocks",
        "mix",
        "npm",
        "nuget",
        "opam",
        "pip",
        "pipx",
        "pub",
        "pypi",
        "spm",
        "swift",
        "ubi",
    }
)

MISE_GITHUB_RAW = "https://raw.githubusercontent.com/jdx/mise/main/registry"
"""Default raw URL root for fetching a single mise registry TOML."""

AQUA_GITHUB_RAW = "https://raw.githubusercontent.com/aquaproj/aqua-registry/main/pkgs"
"""Default raw URL root for fetching a single aqua registry YAML."""

_HOST_TO_AQUA: dict[str, tuple[str, str]] = {
    "macos-arm64": ("darwin", "arm64"),
    "macos-x64": ("darwin", "amd64"),
    "linux-x64": ("linux", "amd64"),
    "linux-arm64": ("linux", "arm64"),
    "windows-x64": ("windows", "amd64"),
    "windows-arm64": ("windows", "arm64"),
}

_BUILTIN_LAYOUT: dict[str, Any] = {
    "root": "",
    "file": "",
    "format": "",
    "entry_points": (),
    "executables": (),
    "paths": (),
    "env": {},
    "shims": {},
    "rename": {},
    "exclude": (),
}

AssetsFetcher = Callable[[str, str, str], list[tuple[str, str]]]
"""Lists ``(asset_name, download_url)`` for ``(forge, repo, tag)``."""

LatestReleaseFetcher = Callable[[str, str], tuple[str, str, str]]
"""Returns ``(version, tag, date)`` for the latest release of ``(forge, repo)``."""


class ConversionError(ValueError):
    """A registry entry could not be converted into a download-only record."""


class UnsupportedBackendError(ConversionError):
    """A tool uses a plugin, script, or language-installer backend."""


@dataclass(frozen=True)
class BackendSpec:
    """One parsed mise backend declaration, e.g. ``aqua:astral-sh/ruff``."""

    scheme: str
    target: str
    raw: str
    options: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class MiseEntry:
    """One parsed ``registry/<tool>.toml`` entry from mise."""

    name: str
    description: str
    backends: tuple[str, ...]
    selected: BackendSpec


@dataclass(frozen=True)
class ConvertedTool:
    """Outcome of converting a single tool into a download-only `Record`."""

    name: str
    source: str
    upstream: str
    version: str
    verify_method: str
    hosts: tuple[str, ...]
    record: Record


@dataclass(frozen=True)
class BatchReport:
    """Summary of a bulk or single-tool conversion run."""

    converted: tuple[ConvertedTool, ...] = ()
    refused: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)


# --- Minimal pure-stdlib YAML subset parser (for aqua registry.yaml) ----------


def _strip_yaml_comment(line: str) -> str:
    """Remove trailing ``# comment`` outside single or double quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#" and (idx == 0 or line[idx - 1].isspace()):
                return line[:idx].rstrip()
    return line.rstrip()


def _split_flow(text: str) -> list[str]:
    """Split a YAML flow sequence/mapping body on top-level commas."""
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_double:
            buf.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
        elif ch == "'":
            in_single = True
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            item = "".join(buf).strip()
            if item:
                items.append(item)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _find_mapping_colon(text: str) -> int:
    """Return index of the first ``:`` separating a YAML key and value, or -1."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == ":" and (idx + 1 == len(text) or text[idx + 1].isspace()):
                return idx
    return -1


def _parse_yaml_scalar(raw: str) -> Any:
    """Parse one YAML scalar or inline flow collection."""
    text = raw.strip()
    if not text or text in ("null", "Null", "NULL", "~"):
        return None
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        inner = text[1:-1]
        return (
            inner.replace('\\"', '"')
            .replace("\\n", "\n")
            .replace("\\t", "\t")
            .replace("\\\\", "\\")
        )
    if text.startswith("'") and text.endswith("'") and len(text) >= 2:
        return text[1:-1].replace("''", "'")
    if text.startswith("[") and text.endswith("]"):
        body = text[1:-1].strip()
        return [_parse_yaml_scalar(item) for item in _split_flow(body)] if body else []
    if text.startswith("{") and text.endswith("}"):
        body = text[1:-1].strip()
        if not body:
            return {}
        out: dict[str, Any] = {}
        for part in _split_flow(body):
            colon = _find_mapping_colon(part)
            if colon == -1:
                raise ConversionError(f"malformed YAML flow mapping entry: {part!r}")
            key = str(_parse_yaml_scalar(part[:colon]))
            out[key] = _parse_yaml_scalar(part[colon + 1 :])
        return out
    if re.fullmatch(r"-?[0-9]+", text):
        return int(text)
    return text


def parse_yaml(text: str) -> Any:
    """Parse aqua's YAML subset into plain Python dicts, lists, and scalars."""
    raw_lines: list[tuple[int, str, str]] = []
    for line in text.splitlines():
        expanded = line.replace("\t", "  ")
        stripped = expanded.lstrip(" ")
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            continue
        indent = len(expanded) - len(stripped)
        cleaned = _strip_yaml_comment(stripped)
        if not cleaned:
            continue
        raw_lines.append((indent, cleaned, expanded))

    if not raw_lines:
        return {}

    def parse_block_scalar(idx: int, parent_indent: int, style: str) -> tuple[str, int]:
        collected: list[str] = []
        base_indent: int | None = None
        while idx < len(raw_lines):
            ind, _cleaned, full = raw_lines[idx]
            if ind <= parent_indent:
                break
            if base_indent is None:
                base_indent = ind
            collected.append(full[base_indent:])
            idx += 1
        joined = (
            " ".join(line.strip() for line in collected)
            if style.startswith(">")
            else "\n".join(collected)
        )
        return joined, idx

    def parse_node(idx: int, min_indent: int) -> tuple[Any, int]:
        if idx >= len(raw_lines):
            return None, idx
        indent, content, _ = raw_lines[idx]
        if indent < min_indent:
            return None, idx
        if content == "-" or content.startswith("- "):
            return parse_seq(idx, indent)
        if _find_mapping_colon(content) != -1:
            return parse_map(idx, indent)
        return _parse_yaml_scalar(content), idx + 1

    def parse_seq(idx: int, seq_indent: int) -> tuple[list[Any], int]:
        items: list[Any] = []
        while idx < len(raw_lines):
            indent, content, _ = raw_lines[idx]
            if indent < seq_indent:
                break
            if indent > seq_indent or not (content == "-" or content.startswith("- ")):
                break
            rest = content[2:].lstrip(" ") if content.startswith("- ") else ""
            item_indent = indent + 2
            idx += 1
            if not rest:
                val, idx = parse_node(idx, seq_indent + 1)
                items.append(val)
                continue
            colon = _find_mapping_colon(rest)
            if colon != -1 and not rest.startswith(("{", "[")):
                key = str(_parse_yaml_scalar(rest[:colon]))
                val_str = rest[colon + 1 :].strip()
                entry: dict[str, Any] = {}
                if val_str in ("|", "|-", ">", ">-"):
                    entry[key], idx = parse_block_scalar(idx, indent, val_str)
                elif val_str:
                    entry[key] = _parse_yaml_scalar(val_str)
                else:
                    entry[key], idx = parse_node(idx, item_indent + 1)
                if idx < len(raw_lines) and raw_lines[idx][0] >= item_indent:
                    extra, idx = parse_map(idx, raw_lines[idx][0])
                    entry.update(extra)
                items.append(entry)
            else:
                items.append(_parse_yaml_scalar(rest))
        return items, idx

    def parse_map(idx: int, map_indent: int) -> tuple[dict[str, Any], int]:
        mapping: dict[str, Any] = {}
        while idx < len(raw_lines):
            indent, content, _ = raw_lines[idx]
            if indent < map_indent:
                break
            if indent > map_indent:
                break
            if content == "-" or content.startswith("- "):
                break
            colon = _find_mapping_colon(content)
            if colon == -1:
                break
            key = str(_parse_yaml_scalar(content[:colon]))
            val_str = content[colon + 1 :].strip()
            idx += 1
            if val_str in ("|", "|-", ">", ">-"):
                mapping[key], idx = parse_block_scalar(idx, indent, val_str)
            elif val_str:
                mapping[key] = _parse_yaml_scalar(val_str)
            else:
                if idx < len(raw_lines) and (
                    raw_lines[idx][0] > indent
                    or (
                        raw_lines[idx][0] == indent
                        and (
                            raw_lines[idx][1] == "-"
                            or raw_lines[idx][1].startswith("- ")
                        )
                    )
                ):
                    mapping[key], idx = parse_node(idx, indent)
                else:
                    mapping[key] = None
        return mapping, idx

    result, _ = parse_node(0, 0)
    return result


# --- Backend classification and mise registry parsing -------------------------


def _backend_category(scheme: str) -> str:
    low = scheme.lower()
    if low in _PLUGIN_BACKENDS:
        return "plugin"
    if low in _SCRIPT_BACKENDS:
        return "script"
    if low in _INSTALLER_BACKENDS:
        return "language-installer"
    return "unsupported"


def _parse_backend_options(raw_opts: str) -> dict[str, str]:
    options: dict[str, str] = {}
    for part in raw_opts.split(","):
        piece = part.strip()
        if not piece or "=" not in piece:
            continue
        k, v = piece.split("=", 1)
        options[k.strip()] = v.strip().strip('"').strip("'")
    return options


def parse_backend(spec: str, *, tool: str = "") -> BackendSpec:
    """Parse one mise backend string, refusing non-download backends.

    Raises:
        UnsupportedBackendError: when *spec*'s backend scheme is a
            plugin (`asdf`, `vfox`), script, language package installer,
            or any backend outside `ALLOWED_BACKENDS`, naming the
            backend.
    """
    text = spec.strip()
    prefix = f"{tool}: " if tool else ""
    if ":" not in text:
        raise UnsupportedBackendError(
            f"{prefix}refused backend {text!r}: missing download backend scheme"
            f" (allowed: {', '.join(ALLOWED_BACKENDS)})"
        )
    scheme, rest = text.split(":", 1)
    scheme = scheme.strip().lower()
    if scheme not in ALLOWED_BACKENDS:
        category = _backend_category(scheme)
        raise UnsupportedBackendError(
            f"{prefix}refused {category} backend {scheme!r} ({text!r});"
            f" only download backends ({', '.join(ALLOWED_BACKENDS)}) are supported"
        )
    options: dict[str, str] = {}
    target = rest.strip()
    if target.endswith("]") and "[" in target:
        base, _, opt_text = target[:-1].partition("[")
        target = base.strip()
        options = _parse_backend_options(opt_text)
    if not target:
        raise ConversionError(f"{prefix}backend {text!r} names no target")
    return BackendSpec(scheme=scheme, target=target, raw=text, options=options)


def _extract_backend_strings(raw_backends: Any) -> list[str]:
    if not isinstance(raw_backends, list):
        return []
    out: list[str] = []
    for item in raw_backends:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict) and isinstance(item.get("full"), str):
            out.append(item["full"].strip())
    return out


def parse_mise_entry(name: str, toml_text: str) -> MiseEntry:
    """Parse a mise ``registry/<name>.toml`` file and pick its download backend.

    If the tool lists multiple backends, the first allowed download
    backend wins. If every listed backend is a plugin, script, or
    language package installer, raises `UnsupportedBackendError` naming
    the refused backend(s).
    """
    try:
        data = tomllib.loads(toml_text)
    except tomllib.TOMLDecodeError as error:
        raise ConversionError(f"{name}: invalid mise TOML: {error}") from None
    backends = _extract_backend_strings(data.get("backends"))
    if not backends:
        raise UnsupportedBackendError(f"{name}: mise entry declares no backends")
    refused_errors: list[UnsupportedBackendError] = []
    for candidate in backends:
        try:
            selected = parse_backend(candidate, tool=name)
        except UnsupportedBackendError as error:
            refused_errors.append(error)
            continue
        description = str(data.get("description") or "").strip()
        return MiseEntry(
            name=name,
            description=description,
            backends=tuple(backends),
            selected=selected,
        )
    schemes = ", ".join(b.split(":", 1)[0] for b in backends)
    categories = sorted(
        {_backend_category(b.split(":", 1)[0]) for b in backends if ":" in b}
    )
    kind_label = "/".join(categories) or "unsupported"
    raise UnsupportedBackendError(
        f"{name}: refused {kind_label} backend(s) [{schemes}];"
        f" only download backends ({', '.join(ALLOWED_BACKENDS)}) are supported"
    ) from (refused_errors[0] if refused_errors else None)


# --- Aqua registry resolution -------------------------------------------------


def _render_aqua_template(template: str, variables: Mapping[str, str]) -> str:
    """Render aqua Go-template placeholders (``{{.OS}}``, ``{{trimV .Version}}``)."""

    def replace_expr(match: re.Match[str]) -> str:
        expr = match.group(1).strip()
        if expr.startswith("trimV "):
            key = expr.split(None, 1)[1].lstrip(".")
            return variables.get(key, "").lstrip("v")
        if expr.startswith("trimPrefix "):
            parts = expr.split()
            if len(parts) >= 3:
                prefix = parts[1].strip('"').strip("'")
                key = parts[2].lstrip(".")
                val = variables.get(key, "")
                return val.removeprefix(prefix)
        key = expr.lstrip(".")
        return variables.get(key, match.group(0))

    return re.sub(r"\{\{\s*([^}]+?)\s*\}\}", replace_expr, template)


def _strip_archive_ext(name: str, fmt: str) -> str:
    for suffix in (
        f".{fmt}" if fmt else "",
        ".tar.gz",
        ".tar.xz",
        ".tar.bz2",
        ".tgz",
        ".zip",
    ):
        if suffix and name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _normalize_version(raw: str, version_prefix: str = "") -> str:
    """Strip an aqua ``version_prefix`` and leading ``v`` before a digit."""
    ver = raw.strip()
    if version_prefix and ver.startswith(version_prefix):
        ver = ver[len(version_prefix) :]
    if ver.startswith("v") and len(ver) > 1 and ver[1].isdigit():
        ver = ver[1:]
    return ver


def _merge_aqua_package(pkg: Mapping[str, Any]) -> dict[str, Any]:
    """Fold the catch-all ``version_overrides`` entry when top-level delegates to it."""
    merged = dict(pkg)
    top_constraint = str(merged.get("version_constraint", "")).strip().lower()
    if (merged.get("asset") or merged.get("url")) and top_constraint != "false":
        return merged
    overrides = merged.get("version_overrides")
    if isinstance(overrides, list):
        chosen: Mapping[str, Any] | None = None
        for entry in overrides:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("version_constraint", "")).strip().lower() == "true":
                chosen = entry
                break
            if chosen is None and (entry.get("asset") or entry.get("url")):
                chosen = entry
        if chosen is not None:
            for key, value in chosen.items():
                if key != "version_constraint":
                    merged[key] = value
    return merged


def _aqua_host_supported(pkg: Mapping[str, Any], host: str) -> bool:
    goos_goarch = _HOST_TO_AQUA.get(host)
    if goos_goarch is None:
        return False
    supported = pkg.get("supported_envs")
    if not isinstance(supported, list) or not supported:
        return True
    goos, goarch = goos_goarch
    tokens = {str(item).strip().lower() for item in supported}
    if "all" in tokens:
        return True
    if f"{goos}/{goarch}" in tokens:
        return True
    return goos in tokens or goarch in tokens


def _aqua_host_config(pkg: Mapping[str, Any], host: str) -> dict[str, Any]:
    """Apply matching aqua ``overrides`` for *host* onto *pkg*."""
    goos, goarch = _HOST_TO_AQUA[host]
    cfg = dict(pkg)
    replacements = dict(cfg.get("replacements") or {})
    overrides = cfg.get("overrides")
    if isinstance(overrides, list):
        for ov in overrides:
            if not isinstance(ov, Mapping):
                continue
            ov_os = ov.get("goos")
            ov_arch = ov.get("goarch")
            if ov_os is not None and str(ov_os) != goos:
                continue
            if ov_arch is not None and str(ov_arch) != goarch:
                continue
            for key, value in ov.items():
                if key in ("goos", "goarch"):
                    continue
                if key == "replacements" and isinstance(value, Mapping):
                    replacements.update({str(k): str(v) for k, v in value.items()})
                else:
                    cfg[key] = value
    cfg["replacements"] = replacements
    return cfg


def _aqua_verify_rule(pkg: Mapping[str, Any]) -> dict[str, Any]:
    """Translate aqua verification metadata into a `Record.verify` trust anchor."""
    owner = str(pkg.get("repo_owner") or "")
    repo = str(pkg.get("repo_name") or "")
    slug = f"{owner}/{repo}" if owner and repo else ""

    attest = pkg.get("github_artifact_attestations")
    if (
        isinstance(attest, Mapping)
        and attest.get("enabled", True) is not False
        and slug
    ):
        rule: dict[str, Any] = {"method": "attestation", "repo": slug}
        workflow = attest.get("signer-workflow") or attest.get("signer_workflow")
        if isinstance(workflow, str) and workflow:
            rule["signer_workflow"] = workflow
        return rule

    slsa = pkg.get("slsa_provenance")
    if isinstance(slsa, Mapping) and slsa.get("enabled", True) is not False and slug:
        rule = {"method": "attestation", "repo": slug}
        if isinstance(slsa.get("asset"), str) and slsa["asset"]:
            rule["file"] = slsa["asset"].replace("{{.Asset}}", "{asset}")
        return rule

    cosign = pkg.get("cosign")
    if isinstance(cosign, Mapping) and cosign.get("enabled", True) is not False:
        rule = {"method": "cosign"}
        opts = cosign.get("opts")
        if isinstance(opts, list):
            for opt in opts:
                text = str(opt)
                if text.startswith("--certificate-identity="):
                    rule["identity"] = text.split("=", 1)[1]
                elif text.startswith("--certificate-identity-regexp="):
                    rule["identity_regexp"] = text.split("=", 1)[1]
                elif text.startswith("--certificate-oidc-issuer="):
                    rule["oidc_issuer"] = text.split("=", 1)[1]
        for k in ("identity", "identity_regexp", "oidc_issuer"):
            if isinstance(cosign.get(k), str) and cosign[k]:
                rule[k] = cosign[k]
        if "identity" in rule or "identity_regexp" in rule:
            return rule

    minisign = pkg.get("minisign")
    if isinstance(minisign, Mapping) and minisign.get("enabled", True) is not False:
        pub = minisign.get("public_key")
        if isinstance(pub, str) and pub:
            rule = {"method": "minisign", "public_key": pub}
            if isinstance(minisign.get("asset"), str) and minisign["asset"]:
                rule["file"] = minisign["asset"].replace("{{.Asset}}", "{asset}")
            return rule

    checksum = pkg.get("checksum")
    if isinstance(checksum, Mapping) and checksum.get("enabled", True) is not False:
        alg = str(checksum.get("algorithm") or "sha256").strip().lower()
        if alg in ("", "sha256", "sha384", "sha512"):
            rule = {"method": "checksum"}
            if alg not in ("", "sha256"):
                rule["algorithm"] = alg
            if isinstance(checksum.get("asset"), str) and checksum["asset"]:
                rule["file"] = (
                    checksum["asset"]
                    .replace("{{.Asset}}", "{asset}")
                    .replace("{{trimV .Version}}", "{version}")
                    .replace("{{.SemVer}}", "{version}")
                )
            elif isinstance(checksum.get("url"), str) and checksum["url"]:
                raw_csum_url = checksum["url"]
                pkg_url = str(pkg.get("url") or "")
                if pkg_url and raw_csum_url.startswith(pkg_url):
                    rule["url"] = "{url}" + raw_csum_url[len(pkg_url) :]
                else:
                    rule["url"] = (
                        raw_csum_url.replace("{{.Asset}}", "{asset}")
                        .replace("{{trimV .Version}}", "{version}")
                        .replace("{{.SemVer}}", "{version}")
                    )
            return rule

    return {"method": "pin-on-first-sight"}


def _url_origin_prefix(url: str) -> str:
    """Derive an ``allowed_origins`` prefix from a concrete or template URL."""
    cut = url.split("{{", 1)[0].split("{", 1)[0]
    parsed = urllib.parse.urlparse(cut)
    if not parsed.scheme or not parsed.netloc:
        return cut
    path = parsed.path
    path = path.rsplit("/", 1)[0] + "/" if "/" in path else "/"
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def load_aqua_package(
    target: str,
    *,
    aqua_dir: Path | None = None,
    fetch: _verify.Fetcher | None = None,
) -> dict[str, Any]:
    """Load and validate one aqua ``registry.yaml`` package definition."""
    if aqua_dir is not None:
        yaml_path = aqua_dir / target / "registry.yaml"
        if not yaml_path.is_file():
            yaml_path = aqua_dir / "pkgs" / target / "registry.yaml"
        if not yaml_path.is_file():
            raise ConversionError(f"aqua package {target!r} not found under {aqua_dir}")
        text = yaml_path.read_text(encoding="utf-8")
    else:
        do_fetch = fetch or (
            lambda u: fetch_bytes(u, connect_timeout=10.0, transfer_timeout=60.0)
        )
        url = f"{AQUA_GITHUB_RAW}/{target}/registry.yaml"
        text = do_fetch(url).decode("utf-8")

    parsed = parse_yaml(text)
    packages = parsed.get("packages") if isinstance(parsed, Mapping) else None
    if (
        not isinstance(packages, list)
        or not packages
        or not isinstance(packages[0], Mapping)
    ):
        raise ConversionError(f"aqua {target!r}: registry.yaml defines no packages")
    pkg = _merge_aqua_package(packages[0])
    pkg_type = str(pkg.get("type") or "").strip()
    if pkg_type not in ALLOWED_AQUA_TYPES:
        category = _backend_category(pkg_type)
        raise UnsupportedBackendError(
            f"{target}: refused aqua {category} backend type {pkg_type!r};"
            f" only download types ({', '.join(ALLOWED_AQUA_TYPES)}) are supported"
        )
    return pkg


# --- Archive inspection and layout factoring ----------------------------------


_WINDOWS_EXE_SUFFIXES = (".exe", ".cmd", ".bat", ".com")


def _normalize_relpath(raw: str) -> str:
    """Normalise a relative path without stripping leading dots from dotfiles."""
    norm = raw.replace("\\", "/")
    while norm.startswith(("./", "/")):
        norm = norm[2:] if norm.startswith("./") else norm[1:]
    return "" if norm == "." else norm


def _archive_members(
    data: bytes, url: str, fmt: str, *, windows: bool = False
) -> tuple[list[str], set[str]] | None:
    """List archive file paths and executable paths, or `None` for a bare file."""
    effective = fmt or artifact_format(url)
    if effective == "file":
        return None
    if effective == "zip":
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            members: list[str] = []
            execs: set[str] = set()
            for info in zf.infolist():
                if info.is_dir():
                    continue
                path = _normalize_relpath(info.filename)
                members.append(path)
                is_exec = (
                    path.lower().endswith(_WINDOWS_EXE_SUFFIXES)
                    if windows
                    else bool((info.external_attr >> 16) & 0o111)
                )
                if is_exec:
                    execs.add(path)
            return members, execs
    if effective == "tar":
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
            members = []
            execs = set()
            for member in tf.getmembers():
                if not (member.isfile() or member.issym() or member.islnk()):
                    continue
                path = _normalize_relpath(member.name)
                members.append(path)
                is_exec = (
                    path.lower().endswith(_WINDOWS_EXE_SUFFIXES)
                    if windows
                    else (member.isfile() and bool(member.mode & 0o111))
                )
                if is_exec:
                    execs.add(path)
            return members, execs
    return None


def _common_top_dir(members: Sequence[str]) -> str:
    """Return the single top-level directory shared by every member, else empty."""
    tops: set[str] = set()
    for path in members:
        parts = [p for p in path.split("/") if p]
        if len(parts) < 2:
            return ""
        tops.add(parts[0])
        if len(tops) > 1:
            return ""
    return next(iter(tops), "")


def _parameterise_root(root: str, version: str) -> str:
    if not root or not version:
        return root
    if version in root:
        return root.replace(version, VERSION_VAR)
    return root


def _host_layout_from_artifact(
    *,
    tool_name: str,
    version: str,
    host: str,
    url: str,
    data: bytes,
    aqua_format: str = "",
    aqua_files: Sequence[Mapping[str, Any]] = (),
    template_vars: Mapping[str, str] = {},
    exe_override: str = "",
) -> dict[str, Any]:
    """Derive one host's concrete layout dict from downloaded bytes and metadata."""
    windows = host.startswith("windows")
    exe_name = exe_override or tool_name
    fmt = ""
    if aqua_format == "raw":
        fmt = "file"
    elif aqua_format in ("zip",):
        fmt = "" if artifact_format(url) == "zip" else "zip"
    elif aqua_format in ("tar.gz", "tgz", "tar.xz", "tar.bz2", "tar"):
        fmt = "" if artifact_format(url) == "tar" else "tar"

    inspected = _archive_members(data, url, fmt, windows=windows)
    if inspected is None:
        target_name = (
            f"{exe_name}.exe" if windows and not exe_name.endswith(".exe") else exe_name
        )
        layout: dict[str, Any] = {
            "file": target_name,
            "entry_points": (target_name,),
            "paths": (".",),
        }
        if artifact_format(url) != "file":
            layout["format"] = "file"
        return layout

    members, raw_execs = inspected
    member_set = set(members)
    raw_root = _common_top_dir(members)
    stripped_members = (
        [m[len(raw_root) + 1 :] for m in members if m.startswith(raw_root + "/")]
        if raw_root
        else list(members)
    )
    stripped_set = set(stripped_members)

    entry_points: list[str] = []
    rename: dict[str, str] = {}
    shims: dict[str, str] = {}
    claimed_sources: set[str] = set()
    if aqua_files:
        for file_spec in aqua_files:
            if not isinstance(file_spec, Mapping):
                continue
            fname = str(file_spec.get("name") or exe_name)
            raw_src = str(file_spec.get("src") or fname)
            link_spec = str(file_spec.get("link") or "").strip()
            rendered_src = _normalize_relpath(
                _render_aqua_template(raw_src, template_vars)
            )
            dst_base = (
                f"{fname}.exe" if windows and not fname.endswith(".exe") else fname
            )
            # Match rendered_src either directly in archive or after hoisting raw_root.
            rel_src = rendered_src
            if raw_root and rel_src.startswith(raw_root + "/"):
                rel_src = rel_src[len(raw_root) + 1 :]
            if (
                windows
                and rel_src not in stripped_set
                and f"{rel_src}.exe" in stripped_set
            ):
                rel_src = f"{rel_src}.exe"
            if rel_src not in stripped_set and rendered_src in member_set:
                raw_root = ""
                stripped_set = member_set
                rel_src = rendered_src
            parent = rel_src.rsplit("/", 1)[0] if "/" in rel_src else ""
            dst_rel = f"{parent}/{dst_base}" if parent else dst_base
            if (link_spec or rel_src in claimed_sources) and rel_src != dst_rel:
                link_key = dst_rel.removesuffix(".exe") if windows else dst_rel
                target_key = rel_src.removesuffix(".exe") if windows else rel_src
                shims[link_key] = target_key
                continue
            if rel_src != dst_rel:
                rename[rel_src] = dst_rel
            claimed_sources.add(rel_src)
            if dst_rel not in entry_points:
                entry_points.append(dst_rel)
    else:
        wanted = (
            f"{exe_name}.exe" if windows and not exe_name.endswith(".exe") else exe_name
        )
        exact = [m for m in sorted(stripped_set) if m.rsplit("/", 1)[-1] == wanted]
        if exact:
            entry_points.append(exact[0])
        else:
            # Look for a platform-suffixed binary inside the archive.
            prefixed = [
                m
                for m in sorted(stripped_set)
                if m.rsplit("/", 1)[-1].lower().startswith(exe_name.lower())
                and not m.lower().endswith((".md", ".txt", ".1", ".json", ".toml"))
            ]
            if prefixed:
                src_rel = prefixed[0]
                parent = src_rel.rsplit("/", 1)[0] if "/" in src_rel else ""
                dst_rel = f"{parent}/{wanted}" if parent else wanted
                if src_rel != dst_rel:
                    rename[src_rel] = dst_rel
                entry_points.append(dst_rel)
            else:
                entry_points.append(wanted)

    path_dirs: list[str] = []
    for ep in entry_points:
        parent = ep.rsplit("/", 1)[0] if "/" in ep else "."
        if parent not in path_dirs:
            path_dirs.append(parent)

    stripped_execs = (
        {m[len(raw_root) + 1 :] for m in raw_execs if m.startswith(raw_root + "/")}
        if raw_root
        else set(raw_execs)
    )
    for exe_path in sorted(stripped_execs):
        effective = rename.get(exe_path, exe_path)
        parent = effective.rsplit("/", 1)[0] if "/" in effective else "."
        shim_key = effective.removesuffix(".exe") if windows else effective
        if (
            parent in path_dirs
            and effective not in entry_points
            and shim_key not in shims
        ):
            entry_points.append(effective)

    out: dict[str, Any] = {
        "entry_points": tuple(entry_points),
        "paths": tuple(path_dirs or ["."]),
    }
    if raw_root:
        out["root"] = _parameterise_root(raw_root, version)
    if fmt:
        out["format"] = fmt
    if rename:
        out["rename"] = rename
    if shims:
        out["shims"] = shims
    return out


def _freeze_val(value: Any) -> Any:
    if isinstance(value, Mapping):
        return tuple(sorted(value.items()))
    return value


def _factor_layouts(
    per_host: Mapping[str, Mapping[str, Any]],
) -> tuple[Layout, dict[str, Layout]]:
    """Factor per-host layouts into non-redundant base `Layout` and `host_layouts`."""
    hosts = [h for h in HOSTS if h in per_host]
    base_kwargs: dict[str, Any] = {}
    host_kwargs: dict[str, dict[str, Any]] = {h: {} for h in hosts}

    for key in LAYOUT_KEYS:
        default_val = _BUILTIN_LAYOUT[key]
        values = {h: per_host[h].get(key, default_val) for h in hosts}
        counts = Counter(_freeze_val(v) for v in values.values())
        # Prefer the most common value; break ties towards a POSIX host.
        best_frozen, _ = max(
            counts.items(),
            key=lambda item: (
                item[1],
                any(
                    not h.startswith("windows") and _freeze_val(values[h]) == item[0]
                    for h in hosts
                ),
            ),
        )
        base_val = next(v for v in values.values() if _freeze_val(v) == best_frozen)
        if base_val != default_val:
            base_kwargs[key] = base_val
        for h in hosts:
            if values[h] != base_val:
                host_kwargs[h][key] = values[h]

    base_layout = Layout(**base_kwargs)
    host_layouts = {h: Layout(**kwargs) for h, kwargs in host_kwargs.items() if kwargs}
    return base_layout, host_layouts


# --- Release discovery and conversion core ------------------------------------


def _default_latest_release(forge: str, repo: str) -> tuple[str, str, str]:
    """Fetch ``(version, tag, date)`` for the latest release of *repo* on *forge*."""
    if forge == "github":
        data = fetch_json(f"https://api.github.com/repos/{repo}/releases/latest")
        tag = str(data.get("tag_name") or "")
        version = tag.lstrip("v")
        published = str(data.get("published_at") or "")[:10]
        if not version:
            raise ConversionError(f"github {repo}: latest release has no tag_name")
        return version, tag, published
    if forge == "gitlab":
        encoded = urllib.parse.quote(repo, safe="")
        data = fetch_json(f"https://gitlab.com/api/v4/projects/{encoded}/releases")
        if not isinstance(data, list) or not data:
            raise ConversionError(f"gitlab {repo}: no releases found")
        tag = str(data[0].get("tag_name") or "")
        version = tag.lstrip("v")
        published = str(data[0].get("released_at") or "")[:10]
        return version, tag, published
    raise ConversionError(f"cannot discover latest release on forge {forge!r}")


def _default_assets_for(forge: str, repo: str, tag: str) -> list[tuple[str, str]]:
    return _provision.assets_for(forge, repo, tag)


def _auto_detect_verify_rule(
    release_assets: Sequence[tuple[str, str]],
) -> dict[str, Any]:
    """Detect a checksum manifest from *release_assets*, else `pin-on-first-sight`."""
    for name, _url in release_assets:
        low = name.lower()
        if low in ("sha256sums", "sha256sums.txt", "checksums.txt"):
            return {"method": "checksum", "file": name}
    if any(name.lower().endswith(".sha256") for name, _ in release_assets):
        return {"method": "checksum"}
    return {"method": "pin-on-first-sight"}


def convert_tool(
    name: str,
    backend: BackendSpec,
    *,
    description: str = "",
    version: str = "",
    tag: str = "",
    release_date: str = "",
    aqua_dir: Path | None = None,
    store: Store | None = None,
    fetch: _verify.Fetcher | None = None,
    assets_for: AssetsFetcher | None = None,
    latest_release: LatestReleaseFetcher | None = None,
    runner: _verify.VerifierRunner | None = None,
    now: datetime | None = None,
) -> ConvertedTool:
    """Convert one download-only *backend* into a verified `Record`.

    Raises:
        UnsupportedBackendError: if *backend* (or its aqua package type)
            is not a download backend.
        ConversionError: if release discovery, artifact verification, or
            record construction fails.
    """
    if backend.scheme not in ALLOWED_BACKENDS:
        raise UnsupportedBackendError(
            f"{name}: refused {_backend_category(backend.scheme)} backend"
            f" {backend.scheme!r}"
        )
    do_fetch = fetch or (
        lambda u: fetch_bytes(u, connect_timeout=10.0, transfer_timeout=600.0)
    )
    do_assets = assets_for or _default_assets_for
    do_latest = latest_release or _default_latest_release
    stamp = (now or datetime.now(tz=UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    if backend.scheme == "aqua":
        return _convert_aqua(
            name=name,
            backend=backend,
            description=description,
            version=version,
            tag=tag,
            release_date=release_date,
            aqua_dir=aqua_dir,
            store=store,
            do_fetch=do_fetch,
            do_assets=do_assets,
            do_latest=do_latest,
            runner=runner,
            now=now,
            stamp=stamp,
        )
    if backend.scheme in ("github", "gitlab"):
        return _convert_forge(
            name=name,
            backend=backend,
            description=description,
            version=version,
            tag=tag,
            release_date=release_date,
            store=store,
            do_fetch=do_fetch,
            do_assets=do_assets,
            do_latest=do_latest,
            runner=runner,
            now=now,
            stamp=stamp,
        )
    if backend.scheme == "http":
        return _convert_http(
            name=name,
            backend=backend,
            description=description,
            version=version,
            release_date=release_date,
            store=store,
            do_fetch=do_fetch,
            runner=runner,
            now=now,
            stamp=stamp,
        )
    return _convert_packslip(
        name=name,
        backend=backend,
        description=description,
        version=version,
        tag=tag,
        release_date=release_date,
        store=store,
        do_fetch=do_fetch,
        do_assets=do_assets,
        do_latest=do_latest,
        runner=runner,
        now=now,
        stamp=stamp,
    )


def _admit_hosts(
    *,
    name: str,
    description: str,
    source: str,
    upstream: str,
    version: str,
    release_date: str,
    verify_rule: dict[str, Any],
    allowed_origins: tuple[str, ...],
    host_candidates: Mapping[str, tuple[str, str, dict[str, Any]]],
    release_assets: Sequence[tuple[str, str]],
    store: Store | None,
    do_fetch: _verify.Fetcher,
    runner: _verify.VerifierRunner | None,
    now: datetime | None,
    stamp: str,
) -> ConvertedTool:
    """Download, verify, inspect layout, and assemble a download-only `Record`."""
    if not host_candidates:
        raise ConversionError(f"{name} {version}: no matching host assets found")
    artifacts: dict[str, Artifact] = {}
    per_host_layout: dict[str, dict[str, Any]] = {}
    per_host_prov: dict[str, dict[str, Any]] = {}
    method = str(verify_rule.get("method") or "pin-on-first-sight")

    for host in HOSTS:
        if host not in host_candidates:
            continue
        asset_name, url, meta = host_candidates[host]
        from livery.toolroom import origin_matches

        if allowed_origins and not any(origin_matches(url, o) for o in allowed_origins):
            raise ConversionError(
                f"{name} {version} ({host}): url {url!r} outside allowed_origins"
            )
        data = do_fetch(url)
        verdict = _verify.verify_artifact(
            data,
            url=url,
            asset_name=asset_name,
            rule=verify_rule,
            release_assets=release_assets,
            fetch=do_fetch,
            runner=runner,
            now=now,
            version=version,
        )
        if not verdict.passed:
            raise ConversionError(
                f"{name} {version} ({host}): verification ({verdict.method}) failed:"
                f" {verdict.detail}"
            )
        sha = hashlib.sha256(data).hexdigest()
        if store is not None:
            store.objects.put(data)
        artifacts[host] = Artifact(url, sha)
        per_host_prov[host] = verdict.provenance
        per_host_layout[host] = _host_layout_from_artifact(
            tool_name=name,
            version=version,
            host=host,
            url=url,
            data=data,
            aqua_format=str(meta.get("format") or ""),
            aqua_files=meta.get("files") or (),
            template_vars=meta.get("template_vars") or {},
            exe_override=str(meta.get("exe") or ""),
        )

    base_layout, host_layouts = _factor_layouts(per_host_layout)
    hosts = tuple(h for h in HOSTS if h in artifacts)
    provenance: dict[str, Any] = {
        "method": method,
        "verified-at": stamp,
        "source": source,
        "upstream": upstream,
        "hosts": per_host_prov,
    }
    delta = RecordDelta(
        sequence=1,
        version=version,
        date=release_date or stamp[:10],
        artifacts=artifacts,
        surface=None,
        published_at=stamp,
        provenance=provenance,
    )
    record = Record(
        name=name,
        description=description,
        kind="download",
        hosts=hosts,
        verify=verify_rule,
        allowed_origins=allowed_origins,
        layout=base_layout,
        host_layouts=host_layouts,
        deltas=(delta,),
    )
    return ConvertedTool(
        name=name,
        source=source,
        upstream=upstream,
        version=version,
        verify_method=method,
        hosts=hosts,
        record=record,
    )


def _convert_aqua(
    *,
    name: str,
    backend: BackendSpec,
    description: str,
    version: str,
    tag: str,
    release_date: str,
    aqua_dir: Path | None,
    store: Store | None,
    do_fetch: _verify.Fetcher,
    do_assets: AssetsFetcher,
    do_latest: LatestReleaseFetcher,
    runner: _verify.VerifierRunner | None,
    now: datetime | None,
    stamp: str,
) -> ConvertedTool:
    pkg = load_aqua_package(backend.target, aqua_dir=aqua_dir, fetch=do_fetch)
    desc = description or str(pkg.get("description") or "").strip()
    pkg_type = str(pkg["type"])
    verify_rule = _aqua_verify_rule(pkg)
    version_prefix = str(pkg.get("version_prefix") or "")

    owner = str(pkg.get("repo_owner") or "")
    repo_name = str(pkg.get("repo_name") or "")
    if pkg_type == "github_release":
        if not owner or not repo_name:
            raise ConversionError(
                f"{name}: aqua github_release package lacks repo_owner/repo_name"
            )
        slug = f"{owner}/{repo_name}"
        if not version:
            discovered_ver, discovered_tag, discovered_date = do_latest("github", slug)
            version = _normalize_version(discovered_ver, version_prefix)
            tag = tag or discovered_tag
            release_date = release_date or discovered_date
        else:
            tag = tag or (f"{version_prefix}{version}" if version_prefix else version)
        release_assets = do_assets("github", slug, tag)
        by_name = dict(release_assets)
        allowed_origins = (f"https://github.com/{slug}/releases/",)
    else:
        if not version:
            if owner and repo_name:
                discovered_ver, discovered_tag, discovered_date = do_latest(
                    "github", f"{owner}/{repo_name}"
                )
                version = _normalize_version(discovered_ver, version_prefix)
                tag = tag or discovered_tag
                release_date = release_date or discovered_date
            else:
                raise ConversionError(f"{name}: aqua http package requires --version")
        else:
            tag = tag or f"{version_prefix}{version}"
        release_assets = []
        by_name = {}
        raw_url = str(pkg.get("url") or "")
        if not raw_url:
            raise ConversionError(f"{name}: aqua http package declares no url")
        allowed_origins = (_url_origin_prefix(raw_url),)

    host_candidates: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for host in HOSTS:
        if not _aqua_host_supported(pkg, host):
            continue
        cfg = _aqua_host_config(pkg, host)
        goos, goarch = _HOST_TO_AQUA[host]
        replacements = cfg.get("replacements") or {}
        os_tok = str(replacements.get(goos, goos))
        arch_tok = str(replacements.get(goarch, goarch))
        fmt = str(cfg.get("format") or "")
        vars_map: dict[str, str] = {
            "Version": tag,
            "SemVer": version,
            "OS": os_tok,
            "Arch": arch_tok,
            "Format": fmt,
            "RepoOwner": str(cfg.get("repo_owner") or ""),
            "RepoName": str(cfg.get("repo_name") or ""),
        }
        if pkg_type == "github_release":
            asset_tmpl = str(cfg.get("asset") or "")
            asset_name = (
                _render_aqua_template(asset_tmpl, vars_map) if asset_tmpl else ""
            )
            if asset_name and asset_name in by_name:
                url = by_name[asset_name]
            else:
                try:
                    asset_name, url = _provision._pick_asset(
                        list(release_assets), host=host
                    )
                except _provision.ProvisionError:
                    continue
        else:
            url_tmpl = str(cfg.get("url") or "")
            url = _render_aqua_template(url_tmpl, vars_map)
            asset_name = url.rsplit("/", 1)[-1]
        vars_map["Asset"] = asset_name
        vars_map["AssetWithoutExt"] = _strip_archive_ext(asset_name, fmt)
        files = cfg.get("files") if isinstance(cfg.get("files"), list) else []
        host_candidates[host] = (
            asset_name,
            url,
            {
                "format": fmt,
                "files": files,
                "template_vars": vars_map,
                "exe": backend.options.get("exe", ""),
            },
        )

    return _admit_hosts(
        name=name,
        description=desc,
        source="mise/aqua",
        upstream=backend.raw,
        version=version,
        release_date=release_date,
        verify_rule=verify_rule,
        allowed_origins=allowed_origins,
        host_candidates=host_candidates,
        release_assets=release_assets,
        store=store,
        do_fetch=do_fetch,
        runner=runner,
        now=now,
        stamp=stamp,
    )


def _convert_forge(
    *,
    name: str,
    backend: BackendSpec,
    description: str,
    version: str,
    tag: str,
    release_date: str,
    store: Store | None,
    do_fetch: _verify.Fetcher,
    do_assets: AssetsFetcher,
    do_latest: LatestReleaseFetcher,
    runner: _verify.VerifierRunner | None,
    now: datetime | None,
    stamp: str,
) -> ConvertedTool:
    forge = backend.scheme
    repo = backend.target
    if not version:
        version, discovered_tag, discovered_date = do_latest(forge, repo)
        tag = tag or discovered_tag
        release_date = release_date or discovered_date
    else:
        tag = tag or f"{backend.options.get('version_prefix', 'v')}{version}"
    release_assets = do_assets(forge, repo, tag)
    verify_rule = _auto_detect_verify_rule(release_assets)
    allowed_origins = (
        (f"https://github.com/{repo}/releases/",)
        if forge == "github"
        else (f"https://gitlab.com/{repo}/",)
    )
    exe = backend.options.get("exe", "")
    host_candidates: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for host in HOSTS:
        try:
            asset_name, url = _provision._pick_asset(list(release_assets), host=host)
        except _provision.ProvisionError:
            continue
        host_candidates[host] = (asset_name, url, {"exe": exe})
    return _admit_hosts(
        name=name,
        description=description,
        source=f"mise/{forge}",
        upstream=backend.raw,
        version=version,
        release_date=release_date,
        verify_rule=verify_rule,
        allowed_origins=allowed_origins,
        host_candidates=host_candidates,
        release_assets=release_assets,
        store=store,
        do_fetch=do_fetch,
        runner=runner,
        now=now,
        stamp=stamp,
    )


def _convert_http(
    *,
    name: str,
    backend: BackendSpec,
    description: str,
    version: str,
    release_date: str,
    store: Store | None,
    do_fetch: _verify.Fetcher,
    runner: _verify.VerifierRunner | None,
    now: datetime | None,
    stamp: str,
) -> ConvertedTool:
    url_tmpl = backend.options.get("url") or backend.target
    if not url_tmpl.startswith(("https://", "http://")):
        raise ConversionError(
            f"{name}: http backend must provide an https:// or http:// URL"
        )
    resolved_version = version or backend.options.get("version") or "0.0.0"
    allowed_origins = (_url_origin_prefix(url_tmpl),)
    verify_rule: dict[str, Any] = {"method": "pin-on-first-sight"}
    if "checksum_url" in backend.options:
        verify_rule = {
            "method": "checksum",
            "url": backend.options["checksum_url"].replace(
                "{version}", resolved_version
            ),
        }
    exe = backend.options.get("exe", "")
    host_candidates: dict[str, tuple[str, str, dict[str, Any]]] = {}
    has_host_vars = "{os}" in url_tmpl or "{arch}" in url_tmpl or "{host}" in url_tmpl
    target_hosts = HOSTS if has_host_vars else ("linux-x64",)
    for host in target_hosts:
        goos, goarch = _HOST_TO_AQUA[host]
        url = (
            url_tmpl.replace("{version}", resolved_version)
            .replace("{os}", goos)
            .replace("{arch}", goarch)
            .replace("{host}", host)
        )
        host_candidates[host] = (url.rsplit("/", 1)[-1], url, {"exe": exe})
    return _admit_hosts(
        name=name,
        description=description,
        source="mise/http",
        upstream=backend.raw,
        version=resolved_version,
        release_date=release_date,
        verify_rule=verify_rule,
        allowed_origins=allowed_origins,
        host_candidates=host_candidates,
        release_assets=(),
        store=store,
        do_fetch=do_fetch,
        runner=runner,
        now=now,
        stamp=stamp,
    )


def _convert_packslip(
    *,
    name: str,
    backend: BackendSpec,
    description: str,
    version: str,
    tag: str,
    release_date: str,
    store: Store | None,
    do_fetch: _verify.Fetcher,
    do_assets: AssetsFetcher,
    do_latest: LatestReleaseFetcher,
    runner: _verify.VerifierRunner | None,
    now: datetime | None,
    stamp: str,
) -> ConvertedTool:
    if backend.target.startswith(("https://", "http://")):
        return _convert_http(
            name=name,
            backend=BackendSpec(
                scheme="http",
                target=backend.target,
                raw=backend.raw,
                options=backend.options,
            ),
            description=description,
            version=version,
            release_date=release_date,
            store=store,
            do_fetch=do_fetch,
            runner=runner,
            now=now,
            stamp=stamp,
        )
    repo = backend.target
    if not version:
        version, discovered_tag, discovered_date = do_latest("github", repo)
        tag = tag or discovered_tag
        release_date = release_date or discovered_date
    else:
        tag = tag or f"v{version}"
    release_assets = do_assets("github", repo, tag)
    verify_rule = _auto_detect_verify_rule(release_assets)
    allowed_origins = (f"https://github.com/{repo}/releases/",)
    exe = backend.options.get("exe", "")
    host_candidates: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for host in HOSTS:
        try:
            asset_name, url = _provision._pick_asset(list(release_assets), host=host)
        except _provision.ProvisionError:
            continue
        host_candidates[host] = (asset_name, url, {"exe": exe})
    return _admit_hosts(
        name=name,
        description=description,
        source="mise/packslip",
        upstream=backend.raw,
        version=version,
        release_date=release_date,
        verify_rule=verify_rule,
        allowed_origins=allowed_origins,
        host_candidates=host_candidates,
        release_assets=release_assets,
        store=store,
        do_fetch=do_fetch,
        runner=runner,
        now=now,
        stamp=stamp,
    )


def _existing_record(out_dir: Path, name: str) -> Path | None:
    """Return an existing curated record for *name* (exact or underscore form)."""
    candidates = [name]
    normalized = name.replace("-", "_")
    if normalized != name:
        candidates.append(normalized)
    for stem in candidates:
        path = out_dir / f"{stem}.jsonl"
        if path.is_file():
            return path
    return None


def convert_mise_directory(
    mise_dir: Path | None,
    *,
    aqua_dir: Path | None = None,
    only: Sequence[str] = (),
    version: str = "",
    out_dir: Path | None = None,
    dry_run: bool = False,
    overwrite: bool = False,
    store: Store | None = None,
    fetch: _verify.Fetcher | None = None,
    assets_for: AssetsFetcher | None = None,
    latest_release: LatestReleaseFetcher | None = None,
    runner: _verify.VerifierRunner | None = None,
    now: datetime | None = None,
) -> BatchReport:
    """Convert tools from a mise registry (local directory or raw GitHub) to records.

    When *only* is non-empty and *mise_dir* is `None`, fetches each named
    tool's ``<tool>.toml`` from `MISE_GITHUB_RAW`. Existing records under
    *out_dir* (matching either the exact tool name or its underscore
    spelling) are skipped unless *overwrite* is `True`, preventing bulk
    runs from clobbering curated records. Non-download backends are
    recorded in ``BatchReport.refused`` (naming the backend), and
    conversion errors in ``BatchReport.failed``.
    """
    do_fetch = fetch or (
        lambda u: fetch_bytes(u, connect_timeout=10.0, transfer_timeout=60.0)
    )
    wanted = [item.strip() for item in only if item.strip()]
    sources: list[tuple[str, str]] = []
    if mise_dir is not None:
        root = mise_dir / "registry" if (mise_dir / "registry").is_dir() else mise_dir
        if wanted:
            for name in wanted:
                path = root / f"{name}.toml"
                if not path.is_file():
                    raise ConversionError(f"{name}: no mise registry entry at {path}")
                sources.append((name, path.read_text(encoding="utf-8")))
        else:
            for path in sorted(root.glob("*.toml")):
                sources.append((path.stem, path.read_text(encoding="utf-8")))
    elif wanted:
        for name in wanted:
            raw = do_fetch(f"{MISE_GITHUB_RAW}/{name}.toml").decode("utf-8")
            sources.append((name, raw))
    else:
        raise ConversionError("provide --mise=<dir> or --only=<tool>")

    converted: list[ConvertedTool] = []
    refused: dict[str, str] = {}
    failed: dict[str, str] = {}
    skipped: dict[str, str] = {}
    for name, toml_text in sources:
        if out_dir is not None and not overwrite:
            existing = _existing_record(out_dir, name)
            if existing is not None:
                skipped[name] = (
                    f"{existing.name} already exists (pass --overwrite to replace)"
                )
                continue
        try:
            entry = parse_mise_entry(name, toml_text)
        except UnsupportedBackendError as error:
            refused[name] = str(error)
            continue
        except ConversionError as error:
            failed[name] = str(error)
            continue
        try:
            result = convert_tool(
                entry.name,
                entry.selected,
                description=entry.description,
                version=version,
                aqua_dir=aqua_dir,
                store=store,
                fetch=do_fetch,
                assets_for=assets_for,
                latest_release=latest_release,
                runner=runner,
                now=now,
            )
        except UnsupportedBackendError as error:
            refused[name] = str(error)
            continue
        except (ConversionError, OSError, ValueError) as error:
            failed[name] = str(error)
            continue
        if out_dir is not None and not dry_run:
            result.record.save(out_dir)
        converted.append(result)

    return BatchReport(tuple(converted), refused, failed, skipped)
