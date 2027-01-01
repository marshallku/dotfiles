#!/usr/bin/env bash
# @hook-event: SessionStart
# SessionStart hook: lists the owner's Lever notes about this repository (`leverctl repo-notes`) in
# a session Lever does not tell itself: one outside its terminal panes, or whose pane gets no
# context from it. Paths and one line each; the agent opens what the task needs (CLAUDE.md
# "Knowledge vault"). Without leverctl, or when the vault does not answer, it adds nothing.
#
# Opt-out: touch ~/.claude/state/vault-context-disabled

set -uo pipefail

. "$(dirname "$0")/_lib.sh"

skip() {
    hook_event vault-context skip reason="$1"
    echo '{}'
    exit 0
}

[ -f "$HOME/.claude/state/vault-context-disabled" ] && { echo '{}'; exit 0; }

INPUT=$(cat 2>/dev/null || echo '{}')
SOURCE=$(printf '%s' "$INPUT" | jq -r '.source // empty' 2>/dev/null)
CWD=$(printf '%s' "$INPUT" | jq -r '.cwd // empty' 2>/dev/null)

# A resumed or compacted session already has its context; `claude -p` jobs bring their own.
case "$SOURCE" in startup|clear) ;; *) echo '{}'; exit 0 ;; esac
case "${CLAUDE_CODE_ENTRYPOINT:-cli}" in sdk*) echo '{}'; exit 0 ;; esac
git -C "${CWD:-.}" rev-parse --git-dir >/dev/null 2>&1 || { echo '{}'; exit 0; }
[ "${LEVER_AGENT_CONTEXT:-${AIDE_AGENT_CONTEXT:-}}" = on ] && skip lever_pane
LEVERCTL=$(find_leverctl) || skip no_leverctl

# --at-start exits 0 whenever the command exists, also with no list to give.
ANSWER=$(PORTABLE_TIMEOUT_KILL_AFTER=1 portable_timeout 4 "$LEVERCTL" repo-notes --at-start --json --dir "${CWD:-.}" </dev/null 2>/dev/null)
case $? in
    0) ;;
    2) skip leverctl_too_old ;;
    *) skip vault_unreachable ;;
esac
[ -n "$ANSWER" ] || skip no_notes

NOTES=$(printf '%s' "$ANSWER" | jq -r '.notes[]
    | ((.summary // "") | gsub("\\s+"; " ") | .[0:140]) as $s
    | "- `\(.path)`" + (if $s == "" then "" else ": " + $s end)' 2>/dev/null) || skip bad_answer
[ -n "$NOTES" ] || skip no_notes
REPO=$(printf '%s' "$ANSWER" | jq -r '.repo')

hook_event vault-context inject notes="$(printf '%s\n' "$NOTES" | wc -l | tr -d ' ')"
CONTEXT="## Notes about $REPO in the owner's vault

$NOTES

Before non-trivial work here, open the ones that bear on the task (\`leverctl get <path>\`) for its current state, past decisions and known traps. Search again (\`leverctl search \"<words>\"\`) whenever a message leans on context this session does not have. A note says what was true when it was written: check it against the code. Saving and correcting notes: CLAUDE.md, \"Knowledge vault\"."
jq -n --arg ctx "$CONTEXT" '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $ctx}}'
