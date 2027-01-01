"""The agents extension: what coding agents read, and the hooks they run."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest

import livery.footman as footman
import livery.workshop
from livery.extensions.agents import _agent, _tasks
from livery.extensions.agents._tasks import (
    HookEvent,
    ToolCall,
    ToolInput,
    post_edit,
    pre_bash,
    stop,
)
from livery.footman import Failed
from livery.workshop import _prose
from livery.workshop._prose import Prose, repository_fragments
from livery.workshop._sync import sync_workspace

_FAILURES = (SystemExit, Failed)

#: What the extension ships: its skills, its hook shim, settings.json and hooks.json.
CONTENT = Path(_tasks.__file__).parent / "content"

#: What the workshop ships: the guidance fragments the agents read.
WORKSHOP_CONTENT = Path(livery.workshop.__file__).parent / "content"

_SHIPPED_SETTINGS = CONTENT / "settings.json"
_SHIPPED_HOOKS = CONTENT / "hooks.json"

#: The hook shim as the extension ships it: the `.claude/hooks/` and
#: `.agents/hooks/` copies are what a sync delivers, so a checkout that
#: never synced has none.
_SHIM = CONTENT / "hooks" / "fm-hook.sh"


#: How a sync lists a workspace's verbs: it starts the runner there.
_LIST_VERBS = _prose.composed_tree


@pytest.fixture(autouse=True)
def _verbs_unlisted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sync here starts no runner: the verbs' rule carries the extensions alone.

    `test_a_sync_lists_the_verbs_the_runner_answers_there` starts one.
    """
    monkeypatch.setattr(_prose, "composed_tree", lambda root: None)


def _workspace(
    tmp_path: Path,
    extensions: str = '["agents"]',
    extra: str = "",
) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    body = f"[workspace]\nextensions = {extensions}\n"
    if extra:
        body += f"\n{extra}"
    (tmp_path / "workshop.toml").write_text(body)
    return tmp_path


# The refusals and fallbacks first.


def test_a_project_without_agents_writes_no_agent_file(tmp_path: Path) -> None:
    from livery.workshop._scaffolding import plan

    bare = _workspace(tmp_path / "bare", "[]")
    sync_workspace(bare)
    assert not (bare / ".claude").exists()
    assert not (bare / ".agents").exists()
    assert not (bare / "CLAUDE.md").exists()
    assert "AGENTS.md" not in plan(bare, "project", {})
    # Listed, the sync writes both enabled agents' local directories, no
    # CLAUDE.md, and a birth seeds AGENTS.md for the repository's facts.
    root = _workspace(tmp_path / "ws")
    sync_workspace(root)
    assert not (root / "CLAUDE.md").exists()
    assert (root / ".claude" / "settings.json").is_file()
    assert (root / ".claude" / "rules" / "02-voice.interaction.md").is_file()
    assert (root / ".agents" / "hooks.json").is_file()
    assert (root / ".agents" / "rules" / "02-voice.interaction.md").is_file()
    assert "AGENTS.md" in plan(root, "project", {})


def test_enabled_agents_refuses_bad_config_and_handles_defaults(
    tmp_path: Path,
) -> None:
    # Absent [agents] or absent enabled defaults to every supported agent.
    default_ws = _workspace(tmp_path / "default")
    assert _agent.enabled_agents(default_ws) == ("claude", "antigravity")
    empty_table = _workspace(tmp_path / "empty-table", extra="[agents]\n")
    assert _agent.enabled_agents(empty_table) == ("claude", "antigravity")
    # Explicit subset preserves order.
    ordered = _workspace(
        tmp_path / "ordered",
        extra='[agents]\nenabled = ["antigravity", "claude"]\n',
    )
    assert _agent.enabled_agents(ordered) == ("antigravity", "claude")
    # Duplicates, unknown names, and wrong types refuse at contract read.
    dup = _workspace(
        tmp_path / "dup",
        extra='[agents]\nenabled = ["antigravity", "antigravity"]\n',
    )
    with pytest.raises(_FAILURES, match="lists 'antigravity' twice"):
        _agent.enabled_agents(dup)
    unknown = _workspace(
        tmp_path / "unknown",
        extra='[agents]\nenabled = ["claude", "codex"]\n',
    )
    with pytest.raises(_FAILURES, match="codex"):
        _agent.enabled_agents(unknown)
    bad_type = _workspace(
        tmp_path / "bad-type",
        extra='[agents]\nenabled = "claude"\n',
    )
    with pytest.raises(_FAILURES, match=r"agents\.enabled"):
        _agent.enabled_agents(bad_type)


def test_require_global_fm_defaults_and_refuses_bad_type(tmp_path: Path) -> None:
    # Absent [agents] or absent require-global-fm defaults to True.
    assert _agent.require_global_fm(_workspace(tmp_path / "default")) is True
    empty_table = _workspace(tmp_path / "empty-table", extra="[agents]\n")
    assert _agent.require_global_fm(empty_table) is True
    explicit_on = _workspace(
        tmp_path / "explicit-on", extra="[agents]\nrequire-global-fm = true\n"
    )
    assert _agent.require_global_fm(explicit_on) is True
    explicit_off = _workspace(
        tmp_path / "explicit-off", extra="[agents]\nrequire-global-fm = false\n"
    )
    assert _agent.require_global_fm(explicit_off) is False
    bad = _workspace(
        tmp_path / "bad-type",
        extra='[agents]\nrequire-global-fm = "no"\n',
    )
    with pytest.raises(_FAILURES, match=r"agents\.require-global-fm"):
        _agent.require_global_fm(bad)


def test_enabled_agents_selects_and_withdraws_directories(tmp_path: Path) -> None:
    # Empty list writes nothing.
    none_ws = _workspace(tmp_path / "none", extra="[agents]\nenabled = []\n")
    sync_workspace(none_ws)
    assert not (none_ws / ".claude").exists()
    assert not (none_ws / ".agents").exists()

    # Claude alone.
    claude_only = _workspace(
        tmp_path / "claude-only", extra='[agents]\nenabled = ["claude"]\n'
    )
    sync_workspace(claude_only)
    assert (claude_only / ".claude" / "settings.json").is_file()
    assert not (claude_only / ".agents").exists()

    # Antigravity alone.
    agy_only = _workspace(
        tmp_path / "agy-only", extra='[agents]\nenabled = ["antigravity"]\n'
    )
    sync_workspace(agy_only)
    assert (agy_only / ".agents" / "hooks.json").is_file()
    assert not (agy_only / ".claude").exists()

    # Turning an agent off withdraws its unedited files on the next sync.
    both = _workspace(tmp_path / "both")
    sync_workspace(both)
    assert (both / ".claude" / "settings.json").is_file()
    assert (both / ".agents" / "hooks.json").is_file()
    (both / "workshop.toml").write_text(
        '[workspace]\nextensions = ["agents"]\n\n[agents]\nenabled = ["antigravity"]\n'
    )
    lines = sync_workspace(both)
    assert not (both / ".claude" / "settings.json").exists()
    assert not (both / ".claude" / "rules" / "02-voice.interaction.md").exists()
    assert (both / ".agents" / "hooks.json").is_file()
    assert any("removed .claude/settings.json" in line for line in lines)


@pytest.mark.parametrize(
    ("render", "config_file", "target_dir"),
    [
        (_agent.claude_files, "settings.json", ".claude"),
        (_agent.antigravity_files, "hooks.json", ".agents"),
    ],
)
def test_two_extensions_shipping_config_refuse_naming_both(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    render: object,
    config_file: str,
    target_dir: str,
) -> None:
    root = _workspace(tmp_path / "ws")
    first = tmp_path / "one"
    second = tmp_path / "two"
    for content in (first, second):
        content.mkdir()
        (content / config_file).write_text("{}\n")
    monkeypatch.setattr(
        _agent,
        "shipped_content",
        lambda where: (("acme.one", first), ("acme.two", second)),
    )
    monkeypatch.setattr(_agent, "_rule_files", lambda where: {})
    assert callable(render)
    with pytest.raises(
        _FAILURES,
        match=rf"{target_dir}/{config_file}.*acme\.one and acme\.two both ship it",
    ):
        render(root)


def test_agent_directory_links_each_entry_but_hidden_ones_and_a_later_one_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path / "ws")
    first = tmp_path / "one"
    second = tmp_path / "two"
    for content in (first, second):
        (content / "skills" / "plan").mkdir(parents=True)
    (first / "skills" / ".hidden").mkdir()
    (first / "skills" / "__pycache__").mkdir()
    (second / "hooks").mkdir()
    (second / "hooks" / "shim.sh").write_text("#!/bin/sh\n")
    monkeypatch.setattr(
        _agent,
        "shipped_content",
        lambda where: (("acme.one", first), ("acme.two", second)),
    )
    monkeypatch.setattr(_agent, "_rule_files", lambda where: {})
    assert _agent.claude_files(root) == {
        "skills/plan": second / "skills" / "plan",
        "hooks/shim.sh": second / "hooks" / "shim.sh",
    }
    assert _agent.antigravity_files(root) == {
        "skills/plan": second / "skills" / "plan",
        "hooks/shim.sh": second / "hooks" / "shim.sh",
    }


# Guidance rules delivery.


def test_rules_land_in_section_order_with_own_fragments_linked_last(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path)
    own = root / "fragments"
    own.mkdir()
    (own / "identity.acme.md").write_text("# Acme\n")
    sync_workspace(root)
    expected = [
        "02-voice.interaction.md",
        "03-standards.documentation.md",
        "04-rules.workshop.md",
        "06-gate.checks.md",
        "07-verbs.extensions.md",
        "90-identity.acme.md",
    ]
    for directory in (".claude", ".agents"):
        rules = sorted(
            p.name
            for p in (root / directory / "rules").iterdir()
            if p.name != ".gitignore"
        )
        assert rules == expected
        linked = root / directory / "rules" / "90-identity.acme.md"
        assert linked.read_text() == "# Acme\n"
    assert [p.name for p in repository_fragments(root)] == ["identity.acme.md"]


def test_own_fragment_without_source_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        _agent,
        "guidance",
        lambda root, audience: [Prose("identity", "ghost", extension="", source=None)],
    )
    assert _agent._rule_files(tmp_path) == {}


def test_a_shipped_fragment_lands_byte_for_byte_and_an_edit_is_kept_and_named(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path, extra='[agents]\nenabled = ["claude"]\n')
    sync_workspace(root)
    delivered = root / ".claude" / "rules" / "02-voice.interaction.md"
    source = WORKSHOP_CONTENT / "fragments" / "voice.interaction.md"
    assert delivered.read_bytes() == source.read_bytes()
    assert sync_workspace(root) == []
    delivered.write_text("# My voice\n")
    lines = sync_workspace(root)
    assert any(
        "kept .claude/rules/02-voice.interaction.md: edited here" in line
        for line in lines
    )
    assert delivered.read_text() == "# My voice\n"
    # Deleting the override takes the shipped copy again.
    delivered.unlink()
    lines = sync_workspace(root)
    assert "  wrote .claude/rules/02-voice.interaction.md" in lines
    assert delivered.read_bytes() == source.read_bytes()


def test_a_rendered_fragment_lands_under_its_header_and_leaves_with_its_record(
    tmp_path: Path,
) -> None:
    from livery.workshop._fragment_engine import local_receipts

    # The base renders the compositions fragment while a package is
    # present, and renders nothing for it without one.
    root = _workspace(tmp_path, extra='[agents]\nenabled = ["antigravity"]\n')
    member = root / "packages" / "acme"
    member.mkdir(parents=True)
    (member / "workshop.toml").write_text('name = "acme"\n')
    sync_workspace(root)
    delivered = root / ".agents" / "rules" / "08-compositions.present.md"
    text = delivered.read_text()
    assert text.startswith(
        "<!-- Rendered by `fm sync` from the registries livery.workshop fills;"
    )
    assert "- none (packages/acme): holds none; gate phases none\n" in text
    # An empty render is left out, not delivered empty: no lock, no tools.
    assert not (root / ".agents" / "rules" / "09-tools.locked.md").exists()
    assert sync_workspace(root) == []
    shutil.rmtree(member)
    lines = sync_workspace(root)
    assert (
        "  removed .agents/rules/08-compositions.present.md: no listed"
        " extension ships it" in lines
    )
    assert not delivered.exists()
    assert ".agents/rules/08-compositions.present.md" not in local_receipts(root)


def test_a_sync_lists_the_verbs_the_runner_answers_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, extra='[agents]\nenabled = ["claude"]\n')
    delivered = root / ".claude" / "rules" / "07-verbs.extensions.md"
    # Without a listing first: the extensions' blocks stand alone.
    sync_workspace(root)
    assert "## agents\n" in delivered.read_text()
    assert "- footman.doctor: doctor\n" not in delivered.read_text()
    # No project here mounts the workshop, so the runner answers its own.
    monkeypatch.setattr(_prose, "composed_tree", _LIST_VERBS)
    sync_workspace(root)
    assert "## agents\n" in delivered.read_text()
    assert "- footman.doctor: doctor\n" in delivered.read_text()


def test_a_newly_listed_extension_s_block_arrives_at_the_next_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._extensions import installed_declaration

    monkeypatch.setattr(footman, "prog", lambda: "fm")
    root = _workspace(tmp_path, extra='[agents]\nenabled = ["claude"]\n')
    sync_workspace(root)
    delivered = root / ".claude" / "rules" / "07-verbs.extensions.md"
    assert "## agents\n" in delivered.read_text()
    assert "## python\n" not in delivered.read_text()
    # Listing it is the whole step: the next sync delivers its block.
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["agents", "python"]\n\n'
        '[agents]\nenabled = ["claude"]\n'
    )
    lines = sync_workspace(root)
    assert "  updated .claude/rules/07-verbs.extensions.md" in lines
    found = installed_declaration("python")
    assert found is not None and found.description
    assert f"## python\n\n{found.description}\n" in delivered.read_text()


def test_a_withdrawn_rule_is_removed_and_a_stray_file_stays(tmp_path: Path) -> None:
    from livery.workshop._fragment_engine import LOCAL_RECEIPT

    root = _workspace(tmp_path, extra='[agents]\nenabled = ["antigravity"]\n')
    sync_workspace(root)
    withdrawn = root / ".agents" / "rules" / "04-old-guidance.md"
    withdrawn.write_bytes(b"shipped once\n")
    receipt = root / LOCAL_RECEIPT
    receipts = json.loads(receipt.read_text())
    receipts[".agents/rules/04-old-guidance.md"] = hashlib.sha256(
        b"shipped once\n"
    ).hexdigest()
    receipt.write_text(json.dumps(receipts))
    lines = sync_workspace(root)
    assert not withdrawn.exists()
    assert (
        "  removed .agents/rules/04-old-guidance.md: no listed extension ships it"
        in lines
    )
    # A file the engine never delivered there is someone's own, and stays.
    stray = root / ".agents" / "rules" / "mine.md"
    stray.write_text("my note\n")
    sync_workspace(root)
    assert stray.exists()


# Skills, hooks, settings.json and hooks.json.


def test_skills_and_hooks_are_materialised_for_both_agents(tmp_path: Path) -> None:
    root = _workspace(tmp_path)
    sync_workspace(root)
    for directory in (".claude", ".agents"):
        assert (root / directory / "skills" / "create-plan" / "SKILL.md").is_file()
        assert (root / directory / "hooks" / "fm-hook.sh").is_file()
        ignore = (root / directory / "skills" / ".gitignore").read_text()
        assert "/create-plan\n" in ignore


def test_a_local_override_is_kept_and_named(tmp_path: Path) -> None:
    root = _workspace(tmp_path, extra='[agents]\nenabled = ["claude"]\n')
    sync_workspace(root)
    override = root / ".claude" / "skills" / "create-plan"
    os.unlink(override)  # replace the link with a differing real dir
    override.mkdir()
    (override / "SKILL.md").write_text("my own version\n")
    lines = sync_workspace(root)
    assert any("kept" in line and "edited here" in line for line in lines)
    assert (override / "SKILL.md").read_text() == "my own version\n"
    ignore = (root / ".claude" / "skills" / ".gitignore").read_text()
    assert "/create-plan\n" not in ignore  # the override commits normally


@pytest.mark.parametrize("shipped", [_SHIPPED_SETTINGS, _SHIPPED_HOOKS])
def test_the_shipped_configs_are_json_a_strict_reader_accepts(shipped: Path) -> None:
    """Both `.claude/settings.json` and `.agents/hooks.json` are strict JSON."""
    text = shipped.read_text(encoding="utf-8")
    json.loads(text)
    assert not text.startswith("//")


@pytest.mark.parametrize(
    ("agent", "directory", "filename", "shipped"),
    [
        ("claude", ".claude", "settings.json", _SHIPPED_SETTINGS),
        ("antigravity", ".agents", "hooks.json", _SHIPPED_HOOKS),
    ],
)
def test_config_json_is_a_copy_even_where_links_work(
    tmp_path: Path,
    agent: str,
    directory: str,
    filename: str,
    shipped: Path,
) -> None:
    from livery.workshop._fragment_engine import local_receipts

    root = _workspace(tmp_path, extra=f'[agents]\nenabled = ["{agent}"]\n')
    sync_workspace(root)
    target = root / directory / filename
    assert target.is_file() and not target.is_symlink()
    assert target.read_bytes() == shipped.read_bytes()
    assert f"{directory}/{filename}" in local_receipts(root)
    ignore = (root / directory / ".gitignore").read_text()
    assert f"/{filename}\n" in ignore
    assert sync_workspace(root) == []  # idempotent and quiet


def test_an_edited_settings_json_is_kept_and_named(tmp_path: Path) -> None:
    root = _workspace(tmp_path, extra='[agents]\nenabled = ["claude"]\n')
    sync_workspace(root)
    target = root / ".claude" / "settings.json"
    target.write_text('{"hooks": {}}\n')
    lines = sync_workspace(root)
    assert any("kept" in line and "edited here" in line for line in lines)
    assert target.read_text() == '{"hooks": {}}\n'
    ignore = root / ".claude" / ".gitignore"
    assert not ignore.exists() or "/settings.json\n" not in ignore.read_text()


def test_a_stale_settings_copy_refreshes(tmp_path: Path) -> None:
    from livery.workshop._fragment_engine import LOCAL_RECEIPT

    root = _workspace(tmp_path, extra='[agents]\nenabled = ["claude"]\n')
    sync_workspace(root)
    target = root / ".claude" / "settings.json"
    stale = b'{"hooks": {"old": true}}\n'
    target.write_bytes(stale)
    digest = hashlib.sha256(stale).hexdigest()
    receipt = root / LOCAL_RECEIPT
    receipts = json.loads(receipt.read_text())
    receipts[".claude/settings.json"] = digest
    receipt.write_text(json.dumps(receipts))
    lines = sync_workspace(root)
    assert "  updated .claude/settings.json" in lines
    assert target.read_bytes() == _SHIPPED_SETTINGS.read_bytes()


def test_a_committed_identical_settings_copy_is_adopted(tmp_path: Path) -> None:
    from livery.workshop._fragment_engine import local_receipts

    root = _workspace(tmp_path, extra='[agents]\nenabled = ["claude"]\n')
    claude = root / ".claude"
    claude.mkdir()
    (claude / "settings.json").write_bytes(_SHIPPED_SETTINGS.read_bytes())
    lines = sync_workspace(root)
    assert not any(".claude/settings.json" in line for line in lines)
    assert ".claude/settings.json" in local_receipts(root)
    assert sync_workspace(root) == []


def test_a_settings_link_is_replaced_by_a_copy(tmp_path: Path) -> None:
    root = _workspace(tmp_path, extra='[agents]\nenabled = ["claude"]\n')
    claude = root / ".claude"
    claude.mkdir()
    os.symlink(_SHIPPED_SETTINGS, claude / "settings.json")
    lines = sync_workspace(root)
    assert any("in place of a link" in line for line in lines)
    target = claude / "settings.json"
    assert target.is_file() and not target.is_symlink()


# The hooks.


def _event(**kwargs: object) -> HookEvent:
    return HookEvent(**kwargs)  # type: ignore[arg-type]


def test_post_edit_is_best_effort_and_fixes_only_a_file_that_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[tuple[str, ...], bool]] = []

    def fixing(path: str) -> None:
        calls.append(((path,), True))

    monkeypatch.setattr(_tasks, "_fix_edited_file", fixing)
    # A missing file is a silent no-op.
    assert (
        post_edit(_event(tool_input=ToolInput(file_path=str(tmp_path / "gone.py"))))
        == ""
    )
    assert calls == []
    # Claude Code payload.
    victim = tmp_path / "messy.py"
    victim.write_text("x=1\n")
    assert post_edit(_event(tool_input=ToolInput(file_path=str(victim)))) == ""
    assert calls == [((str(victim),), True)]
    # Antigravity payload answers `{}` and reads ToolCall.args["Path"].
    calls.clear()
    assert (
        post_edit(
            _event(toolCall=ToolCall(name="edit_file", args={"Path": str(victim)})),
            harness="antigravity",
        )
        == "{}"
    )
    assert calls == [((str(victim),), True)]
    # Non-string Path degrades to empty without crashing.
    calls.clear()
    assert (
        post_edit(
            _event(toolCall=ToolCall(name="edit_file", args={"Path": 123})),
            harness="antigravity",
        )
        == "{}"
    )
    assert calls == []

    # A fixer that fails never blocks the edit, and says nothing.
    def broken(path: str) -> None:
        raise RuntimeError(path)

    monkeypatch.setattr(_tasks, "_fix_edited_file", broken)
    post_edit(_event(tool_input=ToolInput(file_path=str(victim))))
    assert capsys.readouterr().out == ""


def _transcript(tmp_path: Path, result_text: str) -> Path:
    transcript = tmp_path / "t.jsonl"
    lines = [
        {"message": {"content": [{"type": "tool_use", "name": "Bash", "id": "b1"}]}},
        {
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "b1",
                        "content": result_text,
                    }
                ]
            }
        },
    ]
    transcript.write_text("\n".join(json.dumps(line) for line in lines))
    return transcript


def test_stop_blocks_a_red_verdict_and_passes_everything_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    red = _transcript(tmp_path, "FAIL check   (0.1s)\ngate exit: 1")
    assert stop(_event(transcript_path=str(red))) == 2
    assert "stop again to proceed" in capsys.readouterr().err
    assert stop(_event(transcript_path=str(red), stop_hook_active=True)) == 0
    green = _transcript(tmp_path, "ok   check  (0.1s)\nall green")
    assert stop(_event(transcript_path=str(green))) == 0
    assert stop(_event(transcript_path=str(tmp_path / "absent.jsonl"))) == 0
    mangled = tmp_path / "m.jsonl"
    mangled.write_text("not json at all\n")
    assert stop(_event(transcript_path=str(mangled))) == 0


@pytest.mark.skipif(
    sys.platform == "win32", reason="the hook shim is a POSIX shell script"
)
def test_the_shim_turns_infrastructure_failure_into_a_pass(
    tmp_path: Path,
) -> None:
    result = subprocess.run(
        ["/bin/bash", str(_SHIM), "pre-bash"],
        env={"PATH": str(tmp_path)},
        input="",
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    # Antigravity mode fails open with valid JSON for both events.
    agy_pre = subprocess.run(
        ["/bin/bash", str(_SHIM), "--antigravity", "pre-bash"],
        env={"PATH": str(tmp_path)},
        input="",
        capture_output=True,
        text=True,
        check=False,
    )
    assert agy_pre.returncode == 0
    assert json.loads(agy_pre.stdout) == {"decision": "allow"}
    agy_post = subprocess.run(
        ["/bin/bash", str(_SHIM), "--antigravity", "post-edit"],
        env={"PATH": str(tmp_path)},
        input="",
        capture_output=True,
        text=True,
        check=False,
    )
    assert agy_post.returncode == 0
    assert json.loads(agy_post.stdout) == {}


@pytest.mark.skipif(
    sys.platform == "win32", reason="the hook shim is a POSIX shell script"
)
def test_the_shim_propagates_only_the_hooks_own_refusal(tmp_path: Path) -> None:
    for code, expected in ((2, 2), (1, 0), (3, 0)):
        fake = tmp_path / "fm"
        fake.write_text(f"#!/bin/sh\nexit {code}\n")
        fake.chmod(0o755)
        result = subprocess.run(
            ["/bin/bash", str(_SHIM), "stop"],
            env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
            input="",
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == expected, (code, result.returncode)
    # Antigravity mode passes through fm's JSON stdout on exit 0.
    fake = tmp_path / "fm"
    fake.write_text('#!/bin/sh\nprintf \'{"decision":"deny","reason":"blocked"}\\n\'\n')
    fake.chmod(0o755)
    agy = subprocess.run(
        ["/bin/bash", str(_SHIM), "--antigravity", "pre-bash"],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        input="",
        capture_output=True,
        text=True,
        check=False,
    )
    assert agy.returncode == 0
    assert json.loads(agy.stdout) == {"decision": "deny", "reason": "blocked"}


def test_pre_bash_blocks_pipes_and_only_pipes() -> None:
    def _blocked(command: str) -> bool:
        try:
            assert pre_bash(_event(tool_input=ToolInput(command=command))) == ""
        except _FAILURES as caught:
            assert "piping" in str(caught)
            return True
        return False

    assert _blocked("uv run fm check | tail -4")
    assert _blocked("fm check |& head")
    assert not _blocked("fm check && echo done | tail")
    assert not _blocked('rg "fm check" | head')
    assert not _blocked("ls | head")

    # Antigravity mode reads ToolCall.args["CommandLine"] and answers in JSON.
    denied = json.loads(
        pre_bash(
            _event(
                toolCall=ToolCall(
                    name="run_command", args={"CommandLine": "fm check | tail -4"}
                )
            ),
            harness="antigravity",
        )
    )
    assert denied["decision"] == "deny" and "piping" in denied["reason"]
    allowed = json.loads(
        pre_bash(
            _event(toolCall=ToolCall(name="run_command", args={"CommandLine": "ls"})),
            harness="antigravity",
        )
    )
    assert allowed == {"decision": "allow"}
    # Non-string CommandLine degrades to empty and allows.
    non_str = json.loads(
        pre_bash(
            _event(toolCall=ToolCall(name="run_command", args={"CommandLine": 42})),
            harness="antigravity",
        )
    )
    assert non_str == {"decision": "allow"}


def test_pre_bash_push_guard_blocks_conflicts_and_exempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probes: list[tuple[object, str]] = []

    def _conflicts(repo: object, ref: str = "HEAD") -> bool:
        probes.append((repo, ref))
        return True

    monkeypatch.setattr(_tasks, "_push_conflicts", _conflicts)
    with pytest.raises(_FAILURES) as caught:
        pre_bash(_event(tool_input=ToolInput(command="git push origin feat/x")))
    assert "conflicts with origin/main" in str(caught.value)
    # Antigravity forwards event.cwd when no -C repo was given.
    probes.clear()
    verdict = json.loads(
        pre_bash(
            _event(
                toolCall=ToolCall(
                    name="run_command", args={"CommandLine": "git push origin feat/x"}
                ),
                cwd="/repo/root",
            ),
            harness="antigravity",
        )
    )
    assert verdict["decision"] == "deny"
    assert "conflicts with origin/main" in verdict["reason"]
    assert probes == [("/repo/root", "feat/x")]
    # Deletions, tags, and main itself pass without probing.
    probes.clear()
    for exempt in (
        "git push origin --delete feat/x",
        "git push --tags",
        "git push origin main",
    ):
        pre_bash(_event(tool_input=ToolInput(command=exempt)))
    assert probes == []


def test_the_pipe_guard_recognises_the_brand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.extensions.agents._tasks import _runs_runner

    monkeypatch.setattr(footman, "prog", lambda: "hse")
    pattern = _runs_runner()
    assert pattern.search("hse check") is not None
    assert pattern.search("uv run hse check") is not None
    assert pattern.search("fm check") is not None
    assert pattern.search("footman check") is not None
    assert pattern.search("shse check") is None


def test_pre_bash_global_fm_guard_blocks_and_allows_both_harnesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(footman, "prog", lambda: "fm")
    # A directory outside any workspace defaults to enforcing global fm.
    outside = tmp_path / "outside"
    outside.mkdir()
    default_ws = _workspace(tmp_path / "ws-default")
    nested = default_ws / "sub" / "dir"
    nested.mkdir(parents=True)
    opt_out_ws = _workspace(
        tmp_path / "ws-off",
        extra="[agents]\nrequire-global-fm = false\n",
    )
    opt_out_nested = opt_out_ws / "pkg"
    opt_out_nested.mkdir()

    def _claude_reason(command: str, cwd: Path | None) -> str | None:
        try:
            assert (
                pre_bash(
                    _event(
                        tool_input=ToolInput(command=command),
                        cwd=str(cwd) if cwd is not None else "",
                    )
                )
                == ""
            )
        except _FAILURES as caught:
            return str(caught)
        return None

    def _agy_verdict(command: str, cwd: Path | None) -> dict[str, str]:
        return cast(
            dict[str, str],
            json.loads(
                pre_bash(
                    _event(
                        toolCall=ToolCall(
                            name="run_command", args={"CommandLine": command}
                        ),
                        cwd=str(cwd) if cwd is not None else "",
                    ),
                    harness="antigravity",
                )
            ),
        )

    blocked_direct = (
        ".venv/bin/fm check",
        "./.venv/bin/fm sync --offline",
        ".claude/worktrees/x/.venv/bin/fm check",
        "/path/to/.venv/Scripts/fm.exe check",
        r"C:\repo\.venv\Scripts\fm.exe check",
        "path/to/fm check",
        "/usr/local/bin/footman --list",
        "FOO=1 .venv/bin/fm check",
        "uv run fm check",
        "uv run --no-sync fm check",
        "uv run --project .claude/worktrees/x fm check",
        "uv run --project=x fm check",
        "uv run -- fm check",
        "uv run footman --list",
        "uv run .venv/bin/fm check",
        "FOO=1 uv run --no-sync fm check",
    )
    for command in blocked_direct:
        reason = _claude_reason(command, nested)
        assert reason is not None, command
        assert "handoff" in reason and "require-global-fm = false" in reason
        verdict = _agy_verdict(command, nested)
        assert verdict["decision"] == "deny", command
        assert "handoff" in verdict["reason"]

    blocked_cd = (
        ("cd .claude/worktrees/x && fm check", "fm -C=.claude/worktrees/x"),
        ("cd .claude/worktrees/x; fm sync --offline", "fm -C=.claude/worktrees/x"),
        ('cd "my worktree" && fm check', "fm -C=<dir>"),
        ("cd wt && FOO=1 fm check", "fm -C=wt"),
        ("(cd wt && fm check)", "fm -C=wt"),
    )
    for command, suggestion in blocked_cd:
        reason = _claude_reason(command, nested)
        assert reason is not None and suggestion in reason, (command, reason)
        assert "require-global-fm = false" in reason
        verdict = _agy_verdict(command, nested)
        assert verdict["decision"] == "deny" and suggestion in verdict["reason"]

    # Outside any workspace (both explicit cwd and fallback to process cwd) defaults on.
    assert _claude_reason(".venv/bin/fm check", outside) is not None
    monkeypatch.chdir(outside)
    assert _claude_reason("uv run fm check", None) is not None

    # Allowed forms must pass under both harnesses.
    allowed = (
        "fm check",
        "fm -C=.claude/worktrees/x check",
        "FOO=1 fm -C=.claude/worktrees/x check",
        "cd .claude/worktrees/x && pytest",
        "bash .claude/hooks/fm-hook.sh pre-bash",
        ".claude/hooks/fm-hook.sh pre-bash",
        "path/to/my-fm check",
        "FM_DIR=a/b/fm",
        'rg ".venv/bin/fm"',
        'rg "uv run fm"',
        "uv run pytest",
        "uv run --no-sync",
        "uv run --no-sync pytest fm",
        "uv sync --offline",
        "fm check && cd wt && ls",
    )
    for command in allowed:
        assert _claude_reason(command, nested) is None, command
        assert _agy_verdict(command, nested) == {"decision": "allow"}, command

    # Opting out in workshop.toml allows every non-global form for both harnesses.
    for command in (".venv/bin/fm check", "uv run fm check", "cd wt && fm check"):
        assert _claude_reason(command, opt_out_nested) is None, command
        assert _agy_verdict(command, opt_out_nested) == {"decision": "allow"}, command
    monkeypatch.chdir(opt_out_nested)
    assert _claude_reason("uv run fm check", None) is None


def test_global_fm_guard_recognises_custom_brand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path / "branded")
    monkeypatch.setattr(footman, "prog", lambda: "hse")
    for command in (".venv/bin/hse check", "uv run hse check", ".venv/bin/fm check"):
        with pytest.raises(_FAILURES, match="global `hse`"):
            pre_bash(_event(tool_input=ToolInput(command=command), cwd=str(root)))
    with pytest.raises(_FAILURES, match="hse -C=wt"):
        pre_bash(
            _event(tool_input=ToolInput(command="cd wt && hse check"), cwd=str(root))
        )
    assert (
        pre_bash(_event(tool_input=ToolInput(command="hse -C=wt check"), cwd=str(root)))
        == ""
    )
    assert (
        pre_bash(
            _event(tool_input=ToolInput(command="path/to/shse check"), cwd=str(root))
        )
        == ""
    )


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _commit(clone: Path, name: str, text: str) -> None:
    (clone / name).write_text(text)
    _git(clone, "add", "-A")
    _git(clone, "commit", "-qm", f"{name}: {text.strip()}")


def test_the_push_guard_asks_git_itself(tmp_path: Path) -> None:
    from livery.extensions.agents._tasks import _push_conflicts

    lonely = tmp_path / "lonely"
    lonely.mkdir()
    _git(lonely, "init", "-q", "-b", "main")
    _git(lonely, "config", "user.email", "dev@acme.test")
    _git(lonely, "config", "user.name", "Acme")
    _commit(lonely, "f", "x\n")
    assert _push_conflicts(str(lonely)) is False
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "--bare", "-q", "-b", "main")
    _git(tmp_path, "clone", "-q", str(origin), "clone")
    clone = tmp_path / "clone"
    _git(clone, "config", "user.email", "dev@acme.test")
    _git(clone, "config", "user.name", "Acme")
    _commit(clone, "f", "base\n")
    _git(clone, "push", "-q", "origin", "main")
    _git(clone, "checkout", "-q", "-b", "clean")
    _commit(clone, "g", "new\n")
    assert _push_conflicts(str(clone), "clean") is False
    _git(clone, "checkout", "-q", "main")
    _commit(clone, "f", "main's\n")
    _git(clone, "push", "-q", "origin", "main")
    _git(clone, "checkout", "-q", "-b", "feature", "HEAD~1")
    _commit(clone, "f", "feature's\n")
    assert _push_conflicts(str(clone), "feature") is True


def test_a_push_the_guard_finds_no_conflict_in_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_tasks, "_push_conflicts", lambda repo, ref="HEAD": False)
    assert (
        pre_bash(_event(tool_input=ToolInput(command="git push origin feat/x"))) == ""
    )


def test_the_transcript_reader_takes_each_shape_the_harness_writes(
    tmp_path: Path,
) -> None:
    from livery.extensions.agents._tasks import _last_bash_result

    assert _last_bash_result(tmp_path) == ""
    lines = [
        {"message": {"content": "a plain string"}},
        {"message": {"content": ["not a block", {"type": "text", "text": "prose"}]}},
        {"message": {"content": [{"type": "tool_use", "name": "Bash", "id": "b1"}]}},
        {
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "b1", "content": 7}]
            }
        },
        {
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "b1",
                        "content": [
                            {"type": "text", "text": "FAIL check"},
                            "skipped",
                            {"text": "(0.1s)"},
                        ],
                    }
                ]
            }
        },
    ]
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("\n".join(json.dumps(line) for line in lines))
    assert _last_bash_result(transcript) == "FAIL check (0.1s)"


def test_agents_table_refusals_and_fix_edited_file_host_binding(
    tmp_path: Path,
) -> None:
    from livery.workshop_sdk import bind_host
    from livery.workshop_sdk.testing import MemoryHost

    bad_toml = tmp_path / "bad_toml"
    bad_toml.mkdir()
    (bad_toml / "workshop.toml").write_text("agents = [\n", encoding="utf-8")
    with pytest.raises(_FAILURES):
        _agent.enabled_agents(bad_toml)

    non_tbl = tmp_path / "non_tbl"
    non_tbl.mkdir()
    (non_tbl / "workshop.toml").write_text(
        'agents = "nope"\n[workspace]\nextensions = ["agents"]\n', encoding="utf-8"
    )
    with pytest.raises(_FAILURES, match="agents: expected a table"):
        _agent.enabled_agents(non_tbl)

    bad_key = _workspace(tmp_path / "bad_key", extra="[agents]\nunknown = 1\n")
    with pytest.raises(_FAILURES, match="has no key 'unknown'"):
        _agent.enabled_agents(bad_key)

    target_file = tmp_path / "ws_fix" / "pkg" / "mod.py"
    target_file.parent.mkdir(parents=True)
    target_file.write_text("x = 1\n", encoding="utf-8")
    # Unbound is a no-op; bound dispatches workshop.fix-files with relative path.
    _tasks._fix_edited_file(str(target_file))
    mem = MemoryHost(
        answers={
            ("workshop.workspace-dir", "."): str(tmp_path / "ws_fix"),
            ("workshop.fix-files", "pkg/mod.py"): True,
        }
    )
    with bind_host(mem):
        _tasks._fix_edited_file(str(target_file))
