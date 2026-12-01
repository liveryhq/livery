#!/usr/bin/env bash
# Shipped as livery.extensions.agents extension content, delivered to the workspace
# by the sync verb. Edit this copy in the extension and release it;
# an edited delivered copy is a local override, kept and named.
# The one shim between agent hooks (Claude Code and Antigravity) and their fm tasks.
#
# Two rules:
#
# 1. Prefer `fm` on PATH over `uv run fm`. `uv run` parses
#    pyproject.toml before launching anything, so a conflict marker
#    there makes uv itself exit 2 - which Claude Code reads as a
#    block - and every Bash command dies, including the ones that
#    would resolve the conflict. The PATH binary also skips ~300ms
#    of resolver on a hook that runs before every shell call.
# 2. A guard that cannot run must not deny. Under Claude Code only
#    exit 2 is the hook's own policy refusal and is propagated; every
#    other failure (uv missing, TOML broken, interpreter gone) becomes
#    0. Under Antigravity (`--antigravity`) any failure prints a
#    fail-open JSON response and exits 0.
if [ "${1:-}" = "--antigravity" ]; then
  shift
  hook="$1"
  if [ "$hook" = "pre-bash" ]; then
    fallback='{"decision":"allow"}'
  else
    fallback='{}'
  fi
  if command -v fm >/dev/null 2>&1; then
    out="$(fm --quiet "hooks.${hook}" --harness=antigravity 2>/dev/null)"
  else
    out="$(uv run --no-sync fm --quiet "hooks.${hook}" --harness=antigravity 2>/dev/null)"
  fi
  code=$?
  if [ "$code" -eq 0 ] && [ -n "$out" ]; then
    printf '%s\n' "$out"
  else
    printf '%s\n' "$fallback"
  fi
  exit 0
fi

hook="$1"
if command -v fm >/dev/null 2>&1; then
  fm "hooks.${hook}" 1>&2
else
  uv run --no-sync fm "hooks.${hook}" 1>&2
fi
code=$?
if [ "$code" -eq 2 ]; then
  exit 2
fi
exit 0
