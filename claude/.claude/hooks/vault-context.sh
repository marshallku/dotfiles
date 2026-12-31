#!/usr/bin/env bash
# @hook-event: SessionStart
# SessionStart hook: names the owner's Lever notes about this repository (topics, project board,
# latest daily entries), so the session starts from past decisions instead of asking for them.
# Paths and one line each; the agent opens what the task needs (CLAUDE.md "Knowledge vault").
# Without leverctl, or when the vault does not answer, it adds nothing.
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
command -v leverctl >/dev/null 2>&1 || skip no_leverctl

# The common dir, because a linked worktree's own folder name is not the repository's.
COMMON_DIR=$(git -C "${CWD:-.}" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || { echo '{}'; exit 0; }
REPO=$(basename "$(dirname "$COMMON_DIR")")

HITS=$(portable_timeout 4 leverctl search "$REPO" --limit 50 --json 2>/dev/null) || skip vault_unreachable

NOTES=$(printf '%s' "$HITS" | jq -r --arg repo "$REPO" '
    def line: ((.summary // "") | gsub("\\s+"; " ") | .[0:140]) as $s
        | "- `\(.path)`" + (if $s == "" then "" else ": " + $s end);
    def named: (.path | split("/") | last | ascii_downcase) == ($repo | ascii_downcase);
    [.[] | select(.path | test("^(topics|projects|board)/")) | select(.path != "topics/index")] as $lasting
    | [.[] | select(.path | test("^(daily|logs)/[0-9]{4}-[0-9]{2}-[0-9]{2}$"))] as $dated
    | (($lasting | map(select(named))) + ($lasting | map(select(named | not))))[0:4]
      + ($dated | sort_by(.path | split("/") | last) | reverse | .[0:3])
    | .[] | line' 2>/dev/null) || skip bad_answer
[ -n "$NOTES" ] || skip no_notes

hook_event vault-context inject notes="$(printf '%s\n' "$NOTES" | wc -l | tr -d ' ')"
CONTEXT="## Notes about $REPO in the owner's vault

$NOTES

Before non-trivial work here, open the ones that bear on the task (\`leverctl get <path>\`) for its current state, past decisions and known traps. Search again (\`leverctl search \"<words>\"\`) whenever a message leans on context this session does not have. A note says what was true when it was written: check it against the code. Saving and correcting notes: CLAUDE.md, \"Knowledge vault\"."
jq -n --arg ctx "$CONTEXT" '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $ctx}}'
