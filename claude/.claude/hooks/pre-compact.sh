#!/usr/bin/env bash
# @hook-event: PreCompact
# PreCompact hook: snapshot the owner's own messages, the git state and a standing-gate reminder to
# a session-scoped file
# that session-start.sh re-injects on SessionStart(source=compact), because contract-inject.sh
# injects the loop contract only on the starting prompt.
#
# Non-blocking: always emits {} and exits 0; every git call is guarded.

set -euo pipefail

. "$(dirname "$0")/_lib.sh"

INPUT=$(cat 2>/dev/null || echo '{}')
SESSION=$(echo "$INPUT" | jq -r '.session_id // "unknown"' 2>/dev/null || echo "unknown")
CWD=$(echo "$INPUT" | jq -r '.cwd // empty' 2>/dev/null || echo "")

STATE_DIR="$HOME/.claude/state"
mkdir -p "$STATE_DIR" 2>/dev/null || true

TS=$(date +"%Y-%m-%d %H:%M")

GIT_BLOCK="(no git repo detected in cwd)"
if [ -n "$CWD" ] && git -C "$CWD" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    BRANCH=$(git -C "$CWD" branch --show-current 2>/dev/null || echo "detached")
    DIFF_STAT=$(git -C "$CWD" diff --stat 2>/dev/null || true)
    STAGED_STAT=$(git -C "$CWD" diff --cached --stat 2>/dev/null || true)
    RECENT_LOG=$(git -C "$CWD" log --oneline -5 2>/dev/null || true)
    REPO_NAME=$(basename "$(git -C "$CWD" rev-parse --show-toplevel 2>/dev/null || echo repo)")
    GIT_BLOCK="- **Repo:** $REPO_NAME
- **Branch:** $BRANCH
- **Directory:** $CWD

### Recent Commits
\`\`\`
$RECENT_LOG
\`\`\`

### Unstaged Changes
\`\`\`
${DIFF_STAT:-No unstaged changes}
\`\`\`

### Staged Changes
\`\`\`
${STAGED_STAT:-No staged changes}
\`\`\`"
fi

# Claude Code hands the model only a 2,000-character preview of a hook context over 10,000
# characters, so both variable parts are capped.
GIT_CONTEXT=$(printf '%s' "$GIT_BLOCK" | awk 'cut { next } { n += length($0) + 1 } n > 2500 { print "(cut)"; cut = 1; next } { print }')
if [[ "$GIT_CONTEXT" == *"(cut)" ]] && [ $(( $(printf '%s' "$GIT_CONTEXT" | grep -c '^```') % 2 )) -eq 1 ]; then
    GIT_CONTEXT="$GIT_CONTEXT"$'\n```'
fi
OWNER_MESSAGES=""
OWNER_BLOCK=""
TRANSCRIPT_STATUS=127
if LEVERCTL=$(find_leverctl); then
    TRANSCRIPT_STATUS=0
    OWNER_MESSAGES=$(PORTABLE_TIMEOUT_KILL_AFTER=1 portable_timeout 10 "$LEVERCTL" transcript prompts "$SESSION" --digest 6000 \
        </dev/null 2>/dev/null) || TRANSCRIPT_STATUS=$?
fi
# 5: nothing was typed in the session. Any other failure is told, or it would read as that.
if [ "$TRANSCRIPT_STATUS" -ne 0 ] && [ "$TRANSCRIPT_STATUS" -ne 5 ]; then
    case "$TRANSCRIPT_STATUS" in
        127) REASON=no_leverctl ;;
        2) REASON=leverctl_too_old ;;
        *) REASON="leverctl_exit_$TRANSCRIPT_STATUS" ;;
    esac
    hook_event pre-compact skip reason="$REASON"
    OWNER_BLOCK="(What the owner typed in this session could not be listed here ($REASON): \`leverctl transcript\` comes with a Lever newer than 1.0.75.)
"
elif [ -n "$OWNER_MESSAGES" ]; then
    hook_event pre-compact owner_messages chars="${#OWNER_MESSAGES}"
    OWNER_BLOCK="### What the owner typed in this session, word for word
The summary above may paraphrase these. A cut or left-out message says so. Later messages override earlier ones, and some are already done.
$OWNER_MESSAGES
"
else
    hook_event pre-compact skip reason=no_owner_messages
fi

# Atomic write of the re-inject snapshot (mktemp in the same dir + mv). Kept until
# GC'd by session-start.sh — deliberately not consumed-and-deleted so a crash
# between compaction and the next SessionStart still leaves the recovery artifact.
TMP=$(mktemp "$STATE_DIR/.compact-reinject-${SESSION}.XXXXXX" 2>/dev/null) || { echo '{}'; exit 0; }
# Promote the temp to the real snapshot ONLY on a fully successful write. A
# partial/failed heredoc (e.g. disk full) must not clobber an existing good
# snapshot, so mv runs only in the `then` branch; otherwise drop the temp.
if cat > "$TMP" << EOF
## Context Compacted ($TS)

The conversation was just compacted; earlier turns may be gone. If you were
mid-task, resume from the git state below — do not restart work already
reflected here.

$OWNER_BLOCK
$GIT_CONTEXT

### Standing work-unit gate
If you were driving an autonomous loop or a non-trivial change, the gate still
applies per work-unit — you do not need the user to restate it:
plan (if non-trivial) -> codex review of plan -> implement -> unit test ->
e2e (if applicable) -> codex cross-review -> ~/save.sh (never raw git).
EOF
then
    mv -f "$TMP" "$STATE_DIR/compact-reinject-${SESSION}.md" 2>/dev/null || true
else
    rm -f "$TMP" 2>/dev/null || true
fi

echo '{}'
