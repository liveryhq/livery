"""The hook verbs, ``fm hooks.*``: the guards an agent session's tooling runs.

The extension's plugin, mounted while a workspace lists the extension.
Wired from ``.claude/settings.json`` (Claude Code) and
``.agents/hooks.json`` (Antigravity) through one shim (``fm-hook.sh``).
Under Claude Code each event arrives on stdin and the verdict is the
exit code: 0 is quiet, 2 blocks the gated action with stderr as
feedback. Under Antigravity each event arrives on stdin as camelCase
JSON and the verdict is JSON on stdout. The shim turns infrastructure
failures into a pass, because a guard that cannot run must not deny.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import livery.footman as footman
from livery.footman import RunFailed, Stdout, doc, fail, group, run, stdin

hooks = group("hooks", hidden=True, help="Agent lifecycle hooks (stdin-driven)")

#: The hook protocols ``fm hooks.*`` answers in.
Harness = Literal["claude", "antigravity"]


@dataclass
class ToolInput:
    """What Claude Code handed the tool, as the hook event carries it."""

    file_path: str = ""
    command: str = ""  # Bash only: what the agent is about to run


@dataclass
class ToolCall:
    """What Antigravity handed the tool, as the hook event carries it."""

    name: str = ""
    args: dict[str, object] = dataclasses.field(default_factory=dict)


@dataclass
class HookEvent:
    """One agent hook event, parsed from stdin.

    Accepts both Claude Code's snake_case payload (``tool_input``,
    ``stop_hook_active``, ``transcript_path``) and Antigravity's
    camelCase payload (``toolCall``, ``cwd``).
    """

    tool_input: ToolInput = dataclasses.field(default_factory=ToolInput)
    toolCall: ToolCall = dataclasses.field(default_factory=ToolCall)
    stop_hook_active: bool = False
    session_id: str = ""
    transcript_path: str = ""
    cwd: str = ""

    def command(self) -> str:
        """The shell command the tool call is about to run, or empty."""
        if self.tool_input.command:
            return self.tool_input.command
        raw = self.toolCall.args.get("CommandLine", "")
        return raw if isinstance(raw, str) else ""

    def file_path(self) -> str:
        """The path the edit or write tool call targets, or empty."""
        if self.tool_input.file_path:
            return self.tool_input.file_path
        raw = self.toolCall.args.get("Path", "")
        return raw if isinstance(raw, str) else ""


_QUOTED = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
_ENV_ASSIGN = re.compile(r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*")
_CD = re.compile(r"^cd\s+(?:--\s+)?(\S+)$")

# Flags of `uv run` that consume the following token as their value
# when written without `=`.
_UV_VALUE_FLAGS = frozenset(
    {
        "-C",
        "-f",
        "-p",
        "--cache-dir",
        "--config-file",
        "--default-index",
        "--directory",
        "--env-file",
        "--extra",
        "--extra-index-url",
        "--find-links",
        "--group",
        "--index",
        "--index-url",
        "--only-group",
        "--package",
        "--project",
        "--python",
        "--with",
        "--with-editable",
        "--with-requirements",
    }
)


def _runner_names() -> tuple[str, ...]:
    """The active brand and the stock runner spellings, deduplicated."""
    return tuple(dict.fromkeys((footman.prog(), "fm", "footman")))


def _runs_runner() -> re.Pattern[str]:
    """The pattern matching an invocation of the running CLI.

    Built per call, not at import: the brand installs before tasks
    run but tests repoint it, and ``fm``/``footman`` always match so
    the stock spellings stay guarded under any brand.
    """
    names = "|".join(re.escape(name) for name in _runner_names())
    return re.compile(rf"^\s*(?:uv run(?: --\S+)* )?(?:{names})\b")


def _require_global_fm(event: HookEvent) -> bool:
    """Whether *event*'s workspace enforces global runner invocation.

    Walks up from *event*'s working directory (or the runner's cwd when
    absent) to the workspace root. Defaults to ``True`` when no workspace
    contract is found.
    """
    from livery.extensions.agents._agent import require_global_fm
    from livery.workshop_sdk import find_workspace_root

    found = find_workspace_root(event.cwd if event.cwd else ".")
    if found is None:
        return True
    return require_global_fm(Path(found))


def _is_path_runner(token: str, names: tuple[str, ...]) -> bool:
    """Whether *token* invokes the runner via a path or virtual environment."""
    if "=" in token or ("/" not in token and "\\" not in token):
        return False
    leaf = re.split(r"[/\\]", token)[-1]
    return leaf.removesuffix(".exe") in names


def _uv_run_command(tokens: list[str]) -> str | None:
    """The command word executed by ``uv run ...``, or None."""
    if len(tokens) < 3 or tokens[0] != "uv" or tokens[1] != "run":
        return None
    i = 2
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok in _UV_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok
    return tokens[i] if i < len(tokens) else None


def _non_global_fm_refusal(prog: str, *, target: str | None = None) -> str:
    """The refusal message for a non-global runner invocation."""
    if target is not None:
        return (
            f"do not cd before invoking {prog}: run `{prog} -C={target} ...` "
            f"with global `{prog}` instead so footman's uv handoff enters the "
            "target environment automatically. Set "
            "`[agents] require-global-fm = false` in workshop.toml to opt out."
        )
    return (
        f"invoke global `{prog}` directly (or `{prog} -C=<dir>` for another "
        f"worktree or directory) instead of a path-qualified venv binary or "
        f"`uv run {prog}`, so footman's uv handoff enters the target "
        "environment automatically. Set `[agents] require-global-fm = false` "
        "in workshop.toml to opt out."
    )


def _non_global_runner_refusal(blind: list[str]) -> str | None:
    """Refusal for a non-global runner invocation across *blind* segments."""
    prog = footman.prog()
    names = _runner_names()
    cd_target: str | None = None
    for segment in blind:
        cmd = _ENV_ASSIGN.sub("", segment.lstrip(" \t(")).strip()
        if not cmd:
            continue
        tokens = cmd.split()
        first = tokens[0]
        if _is_path_runner(first, names):
            return _non_global_fm_refusal(prog)
        uv_target = _uv_run_command(tokens)
        if uv_target is not None and (
            uv_target.removesuffix(".exe") in names or _is_path_runner(uv_target, names)
        ):
            return _non_global_fm_refusal(prog)
        cd_match = _CD.match(cmd)
        if cd_match is not None:
            cd_target = cd_match.group(1)
            continue
        if cd_target is not None and first.removesuffix(".exe") in names:
            target = "<dir>" if cd_target == '""' else cd_target
            return _non_global_fm_refusal(prog, target=target)
    return None


# `|&` is bash's pipe-with-stderr; it hides the exit code exactly
# like a bare pipe, so both forms count.
_TRUNCATES = re.compile(r"\|&?\s*(?:tail|head)\b")
_PUSHES = re.compile(r"^\s*git\s+(?:-C\s+(\S+)\s+)?push\b(.*)$")
_PUSH_EXEMPT = re.compile(
    r"\s(?:--delete|-d|--tags)\b|\bpush\s+(?:\S+\s+)?main(?=\s|$)"
)


def _pushed_refs(rest: str) -> list[str]:
    """The local refs a push sends: each refspec's source, or HEAD.

    *rest* is the command after ``push``. Options are skipped, the
    first word is the remote, and every word after it is a refspec
    whose source the guard tests. A deletion, an empty source, sends
    nothing and is left out; a push naming no refspec sends HEAD.
    """
    words = [word for word in rest.split() if not word.startswith("-")]
    sources = [word.split(":", 1)[0].lstrip("+") for word in words[1:]]
    refs = [source for source in sources if source]
    return refs if words[1:] else ["HEAD"]


def _push_conflicts(repo: str | None, ref: str = "HEAD") -> bool:
    """Whether *ref*, the branch the push sends, conflicts with origin/main.

    GitHub's test-merge, run locally in milliseconds, before the push
    can create the silent state.

    Fails open on every uncertainty: an offline fetch probes whatever
    origin/main the clone last saw, and a repo with no such ref is not
    this guard's business. Only a conflict, merge-tree exit 1,
    distinct from its other failures, speaks.
    """
    import contextlib

    git = ["git", *(("-C", repo) if repo else ())]
    with contextlib.suppress(RunFailed):
        # Offline / no remote: the last-seen origin/main still answers.
        run([*git, "fetch", "--quiet", "origin", "main"], capture=True)
    try:
        # `~0` peels to the commit; a caret would not reach a git that
        # Windows runs through a `.cmd` launcher, which takes `^` as its
        # escape character.
        run([*git, "rev-parse", "--verify", "-q", "origin/main~0"], capture=True)
        run([*git, "rev-parse", "--verify", "-q", f"{ref}~0"], capture=True)
    except RunFailed:
        # No origin/main at all, or a ref git cannot see: git refuses
        # the push itself, and neither is this guard's business.
        return False
    try:
        run([*git, "merge-tree", "--write-tree", "origin/main", ref], capture=True)
    except RunFailed as exc:
        # With the ref verified, exit 1 is merge-tree's one honest meaning:
        # "merged, with conflicts". (Unverified, 1 also means "no such ref".)
        return exc.result == 1
    return False


def _pre_bash_refusal(event: HookEvent) -> str | None:
    """The refusal message for *event*'s command, or None when allowed."""
    segments = re.split(r";|&&|\|\|", event.command())
    blind = [_QUOTED.sub('""', segment) for segment in segments]
    if any(
        _TRUNCATES.search(segment[match.end() :])
        for segment in blind
        if (match := _runs_runner().search(segment)) is not None
    ):
        return (
            "piping a footman command into tail/head replaces its exit code "
            "with the filter's and hides the failing step - a red gate has "
            "been reported green here that way. Run it unpiped and read the "
            "exit code; to keep the output short, redirect to a file and "
            "slice the file."
        )
    refusal = _non_global_runner_refusal(blind)
    if refusal is not None and _require_global_fm(event):
        return refusal
    for segment in blind:
        push = _PUSHES.search(segment)
        if push is None or _PUSH_EXEMPT.search(segment):
            continue
        repo = push.group(1)  # a quoted -C path was blinded; probe the cwd then
        where = (event.cwd or None) if repo in (None, '""') else repo
        if any(_push_conflicts(where, ref) for ref in _pushed_refs(push.group(2))):
            return (
                "git push refused: this branch conflicts with origin/main. A "
                "conflicting PR spawns no CI at all - GitHub cannot build its "
                "test-merge, so there is no red X, no checks, just silence. "
                f"Align the branch with `{footman.prog()} sync`, re-run the gate,"
                " then push."
            )
    return None


@hooks.task(name="pre-bash")
def pre_bash(
    event: Annotated[HookEvent, stdin],
    harness: Annotated[
        Harness,
        doc("the hook protocol to answer in: claude or antigravity"),
    ] = "claude",
) -> Stdout[str]:
    """Refuse shell commands that succeed while silently breaking state.

    Guards three patterns: a footman command piped into ``tail`` or
    ``head``, a non-global runner invocation when
    ``[agents] require-global-fm`` is on (default ``true``), and a
    ``git push`` of a branch that conflicts with ``origin/main``.

    **The pipe guard.** A gate's exit code is its verdict, and a pipe
    replaces it with the filter's, so ``fm check | tail -4`` reports 0
    whatever happened and prints the step summary while the failing step
    scrolls past above.

    **The global-runner guard.** Invoking ``.venv/bin/fm``,
    ``uv run fm``, or ``cd <dir> && fm`` bypasses footman's global
    ``-C=<dir>`` handoff. When ``[agents] require-global-fm`` is on
    (default ``true``), the guard refuses those forms and directs the
    caller to global ``fm`` or ``fm -C=<dir>``.

    **The push guard.** Agent sessions share this repository, so main moves
    while a branch is being built, and a branch pushed from a stale base
    opens a conflicting pull request for which GitHub cannot build its
    test-merge and therefore spawns no CI at all. The guard runs
    ``git merge-tree --write-tree`` locally before letting the push
    through. Tag pushes, deletions, and pushes of main itself pass
    untouched.

    All three are deliberately narrow. Command separators split first, so
    ``fm check && echo done | tail`` stays legal; quoted spans are data,
    so ``rg "fm check" | head`` and ``rg ".venv/bin/fm"`` pass.
    """
    reason = _pre_bash_refusal(event)
    if harness == "antigravity":
        if reason is not None:
            return json.dumps({"decision": "deny", "reason": reason})
        return json.dumps({"decision": "allow"})
    if reason is not None:
        fail(reason, code=2)
    return ""


def _fix_edited_file(path: str) -> None:
    """Invoke safe workspace fixers on *path* via the bound SDK host."""
    from livery.workshop_sdk import answer, is_host_bound

    if not is_host_bound():
        return
    ws_dir = Path(str(answer("workshop.workspace-dir"))).resolve()
    rel = Path(path).resolve().relative_to(ws_dir).as_posix()
    answer("workshop.fix-files", rel)


@hooks.task(name="post-edit")
def post_edit(
    event: Annotated[HookEvent, stdin],
    harness: Annotated[
        Harness,
        doc("the hook protocol to answer in: claude or antigravity"),
    ] = "claude",
) -> Stdout[str]:
    """Run the fixers over the edited file; never block an edit.

    Best-effort by design: every outcome exits 0 and says nothing under
    Claude Code (or answers ``{}`` under Antigravity), because a
    formatter problem must never block an edit. The gate, not the hook,
    is the arbiter; this only saves round trips.

    Imports are never removed here: an edit in flight legitimately
    adds an import before the code that uses it, and a hook firing
    between the two edits would delete it. The full clean, unused
    imports included, belongs to the stop hook and the gate.
    """
    import contextlib
    import io

    path = event.file_path()
    if path and Path(path).is_file():
        with (
            contextlib.suppress(Exception, SystemExit),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            _fix_edited_file(path)
    return "{}" if harness == "antigravity" else ""


_FAIL = re.compile(
    r"fm: [\w.-]+: (?:RunFailed|exited with code \d+)"
    # footman pads the verdict word, so FAIL is followed by one
    # space or more, never a fixed two.
    r"|^FAIL +[\w.-]+"
    r"|fm: [\w.-]+: .*SystemExit",
    re.MULTILINE,
)


def _last_bash_result(transcript: Path) -> str:
    """The transcript's last Bash tool_result text; "" when none.

    Any read or parse problem degrades to "" and the hook passes: the
    guard exists to catch an unreported red verdict, not to make the
    transcript's format a way to trap a session.
    """
    last_bash_ids: set[str] = set()
    last_result = ""
    try:
        lines = transcript.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        content = ((entry.get("message") or {}).get("content")) or []
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                last_bash_ids.add(str(block.get("id")))
            elif (
                block.get("type") == "tool_result"
                and str(block.get("tool_use_id")) in last_bash_ids
            ):
                inner = block.get("content")
                if isinstance(inner, str):
                    last_result = inner
                elif isinstance(inner, list):
                    last_result = " ".join(
                        str(part.get("text", ""))
                        for part in inner
                        if isinstance(part, dict)
                    )
    return last_result


@hooks.task(name="stop")
def stop(event: Annotated[HookEvent, stdin]) -> int:
    """Block ending a turn whose last Bash result is a red fm verdict.

    ``stop_hook_active`` (the harness's retry marker) always passes,
    so a deliberate stop with a reported failure costs one nudge and
    never loops.
    """
    if event.stop_hook_active:
        return 0
    transcript = Path(event.transcript_path)
    if not transcript.is_file():
        return 0
    if not _FAIL.search(_last_bash_result(transcript)):
        return 0
    sys.stderr.write(
        "The last Bash result in this turn is a FAILED fm command."
        " Fix it now, or - if the failure is deliberate and already"
        " reported to the user in your final message - stop again to"
        " proceed.\n"
    )
    return 2
