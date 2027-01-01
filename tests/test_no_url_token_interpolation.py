"""Static AST guard banning ad-hoc HTTP(S) token-in-URL interpolation in ``packages/``.

Git transport authentication must go through ``livery.git.auth_env(...)``
(origin-scoped ``GIT_CONFIG_*`` ``http.<origin>.extraHeader``), never by
interpolating credentials into HTTP(S) URLs passed on git argv or stored in
``.git/config``.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Banned legacy helper names deleted during git-auth centralisation.
_BANNED_HELPER_NAMES: frozenset[str] = frozenset(
    {
        "_auth_clone_url",
        "_push_target",
        "auth_http_url",
    }
)

#: Directories skipped while discovering package source files.
_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        "node_modules",
        ".astro",
        "dist",
        "build",
    }
)

#: Matches HTTP(S) URL fragments embedding ``user:secret@`` credentials, or
#: ``urlunsplit`` netloc fragments like ``oauth2:<tok>@<netloc>`` /
#: ``<user>:<secret>@<netloc>``.
_HTTP_CREDS_RE = re.compile(
    r"(?:https?://|\$\{[A-Za-z0-9_]+\}://|://)"
    r"(?:[^/\s\"'()@]+:[^/\s\"'()@]+@)",
    re.IGNORECASE,
)
_NETLOC_CREDS_RE = re.compile(
    r"^(?:oauth2|gitlab-ci-token|x-access-token|\{[^}]+\}):\{[^}]+\}@\{[^}]*netloc[^}]*\}",
    re.IGNORECASE,
)

#: Explicit minimal allowlist of ``(repo_relative_posix_path, enclosing_name)``
#: entries that are not git-client URL builders (REST import API body or
#: ephemeral scratch/CI container remotes).
ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "packages/forge/src/livery/forge/_gitlab.py",
        "_inject_oauth_token",
    ): "GitLab REST API POST /projects import_url JSON field requires credentials",
    (
        "packages/workshop-e2e/src/livery/workshop_e2e/_e2e.py",
        "_authenticate_remote",
    ): "ephemeral scratch e2e harness remote wrapped in footman.Secret",
}


@dataclass(frozen=True)
class UrlTokenHit:
    """One banned helper definition or HTTP(S) URL credential interpolation."""

    rel_path: str
    func_name: str
    lineno: int
    reason: str
    source: str


def _render_string_template(node: ast.AST) -> str | None:
    """Render a string constant or f-string into a matchable template string."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                parts.append("{" + ast.unparse(value.value) + "}")
        return "".join(parts)
    return None


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _string_has_url_creds(text: str) -> str | None:
    """Return a concise reason if *text* interpolates credentials into a URL."""
    if _HTTP_CREDS_RE.search(text):
        # Allow regexes that parse/strip existing userinfo rather than building URLs.
        if "(?:" in text or "(?P<" in text or "[^/@]" in text:
            return None
        return "HTTP(S) URL embeds user:secret@ credentials"
    if _NETLOC_CREDS_RE.search(text):
        return "netloc string embeds user:secret@ credentials"
    return None


def _scan_expr(
    node: ast.AST,
    *,
    rel_path: str,
    func_name: str,
    findings: list[UrlTokenHit],
) -> None:
    """Recursively inspect expressions without descending into JoinedStr pieces."""
    rendered = _render_string_template(node)
    if rendered is not None:
        reason = _string_has_url_creds(rendered)
        if reason is not None:
            findings.append(
                UrlTokenHit(
                    rel_path=rel_path,
                    func_name=func_name,
                    lineno=getattr(node, "lineno", 1),
                    reason=reason,
                    source=ast.unparse(node),
                )
            )
        return
    for child in ast.iter_child_nodes(node):
        _scan_expr(child, rel_path=rel_path, func_name=func_name, findings=findings)


def _scan_body(
    stmts: list[ast.stmt],
    *,
    rel_path: str,
    func_name: str,
    findings: list[UrlTokenHit],
) -> None:
    for idx, stmt in enumerate(stmts):
        if idx == 0 and _is_docstring_stmt(stmt):
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            nested = (
                stmt.name if func_name == "<module>" else f"{func_name}.{stmt.name}"
            )
            if stmt.name in _BANNED_HELPER_NAMES:
                findings.append(
                    UrlTokenHit(
                        rel_path=rel_path,
                        func_name=nested,
                        lineno=stmt.lineno,
                        reason=f"banned URL-credential helper {stmt.name!r}",
                        source=f"def {stmt.name}(...)",
                    )
                )
            _scan_body(
                stmt.body, rel_path=rel_path, func_name=nested, findings=findings
            )
        elif isinstance(stmt, ast.ClassDef):
            nested = (
                stmt.name if func_name == "<module>" else f"{func_name}.{stmt.name}"
            )
            _scan_body(
                stmt.body, rel_path=rel_path, func_name=nested, findings=findings
            )
        else:
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, ast.stmt):
                    _scan_body(
                        [child],
                        rel_path=rel_path,
                        func_name=func_name,
                        findings=findings,
                    )
                elif isinstance(child, ast.ExceptHandler):
                    _scan_body(
                        child.body,
                        rel_path=rel_path,
                        func_name=func_name,
                        findings=findings,
                    )
                else:
                    _scan_expr(
                        child,
                        rel_path=rel_path,
                        func_name=func_name,
                        findings=findings,
                    )


def _may_hold_a_hit(source: str) -> bool:
    """Whether *source* spells what every finding holds, so most files need no parse.

    A finding is a banned helper's name, or credentials that end in
    ``@`` beside the ``://`` of a URL or the name of a ``netloc``.
    Something always precedes that ``@`` in the source: a brace, a
    quote or the secret. A decorator's follows a space or a line break.
    """
    return any(name in source for name in _BANNED_HELPER_NAMES) or (
        ("://" in source or "netloc" in source.lower())
        and re.search(r"\S@", source) is not None
    )


def scan_source(source: str, *, rel_path: str = "<memory>") -> list[UrlTokenHit]:
    """Scan Python *source* for banned URL-credential helpers or interpolations."""
    if not _may_hold_a_hit(source):
        return []
    tree = ast.parse(source, filename=rel_path)
    findings: list[UrlTokenHit] = []
    _scan_body(tree.body, rel_path=rel_path, func_name="<module>", findings=findings)
    return findings


def _discover_package_sources(root: Path) -> list[Path]:
    """Return every ``packages/**/src/**/*.py`` file in deterministic POSIX order."""
    packages = root / "packages"
    if not packages.is_dir():
        return []
    found: list[Path] = []
    stack = [packages]
    while stack:
        current = stack.pop()
        for entry in sorted(current.iterdir(), key=lambda p: p.as_posix()):
            if entry.is_dir():
                if entry.name in _SKIP_DIRS:
                    continue
                stack.append(entry)
            elif (
                entry.is_file()
                and entry.suffix == ".py"
                and "src" in entry.relative_to(packages).parts[:-1]
            ):
                found.append(entry)
    return sorted(found, key=lambda p: p.as_posix())


def test_detector_flags_url_token_interpolation_and_allows_safe_forms() -> None:
    """AST detector flags URL token helpers/f-strings and allows git.auth_env."""
    bad_helper = "def auth_http_url(url, token):\n    return url\n"
    assert len(scan_source(bad_helper)) == 1

    bad_fstring = (
        'def push(tok, host):\n    return f"https://oauth2:{tok}@{host}/org/repo.git"\n'
    )
    hits = scan_source(bad_fstring)
    assert len(hits) == 1
    assert hits[0].func_name == "push"

    bad_netloc = (
        "from urllib.parse import urlunsplit\n"
        "def attach(parts, user, secret):\n"
        '    netloc = f"{user}:{secret}@{parts.netloc}"\n'
        '    return urlunsplit((parts.scheme, netloc, "", "", ""))\n'
    )
    assert len(scan_source(bad_netloc)) == 1

    bad_shell = (
        "def step():\n"
        '    return "git clone https://x-access-token:$TOKEN@github.com/o/r.git"\n'
    )
    assert len(scan_source(bad_shell)) == 1

    safe_source = (
        '"""Example doc mentioning http://oauth2:tok@host/repo.git."""\n'
        "import re\n"
        'STRIP = re.compile(r"^(?P<scheme>https?)://(?:[^/@]*@)?(?P<netloc>[^/]+)")\n'
        "def clean(user, host, tok):\n"
        '    ssh = f"ssh://{user}@{host}:22/path"\n'
        "    hdr = \"printf 'oauth2:%s' '$TOK' | base64\"\n"
        "    return ssh, hdr\n"
    )
    assert scan_source(safe_source) == []


def test_no_unallowlisted_url_token_interpolation_in_packages() -> None:
    """Every package source file must use git.auth_env instead of URL credentials."""
    sources = _discover_package_sources(ROOT)
    assert sources, "expected Python source files under packages/**/src/"

    unallowlisted: list[UrlTokenHit] = []
    seen_allowlisted: set[tuple[str, str]] = set()
    for path in sources:
        rel_path = path.relative_to(ROOT).as_posix()
        findings = scan_source(path.read_text(encoding="utf-8"), rel_path=rel_path)
        for finding in findings:
            key = (finding.rel_path, finding.func_name)
            if key in ALLOWLIST:
                seen_allowlisted.add(key)
            else:
                unallowlisted.append(finding)

    assert unallowlisted == [], (
        "Found HTTP(S) URL credential interpolation or banned helper in packages/.\n"
        "Use livery.git.auth_env(...) for origin-scoped GIT_CONFIG_* HTTP auth:\n"
        + "\n".join(
            f"  - {item.rel_path}:{item.lineno} ({item.func_name}):"
            f" {item.reason}: {item.source}"
            for item in unallowlisted
        )
    )

    stale = sorted(set(ALLOWLIST) - seen_allowlisted)
    assert stale == [], (
        "Stale ALLOWLIST entries no longer contain URL credential interpolation;"
        f" remove them: {stale}"
    )
