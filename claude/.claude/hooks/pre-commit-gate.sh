#!/usr/bin/env bash
# @hook-event: PreToolUse
# PreToolUse Bash hook — blocks commit commands until the staged diff that save.sh will commit
# (HEAD -> index) has a cross-review approval. Unstaged edits — this session's or anyone
# else's — never count.
#
# Triggers on Bash commands that run save.sh or git commit (see _commit_targets.py; a
# mere mention, like `grep … save.sh`, does not count). A raw push only
# publishes commits that already passed this gate via save.sh, so it is not gated.
# Allows when:
#   - ~/.claude/state/auto-review-disabled exists (global opt-out)
#   - nothing staged needs review (documentation only, or nothing staged)
#   - reviewed-<repo-hash>-<index-tree> approves this HEAD/index pair

set -euo pipefail

. "$(dirname "$0")/_lib.sh"

INPUT=$(cat)
CMD=$(echo "$INPUT" | jq -r '.tool_input.command // empty')
SESSION=$(echo "$INPUT" | jq -r '.session_id // "default"')
CWD=$(echo "$INPUT" | jq -r '.cwd // empty')

[ -z "$CMD" ] && { echo '{}'; exit 0; }

STATE_DIR="$HOME/.claude/state"
DISABLED="$STATE_DIR/auto-review-disabled"
LOG_FILE="$HOME/.claude/hooks-debug.log"

log() {
    hook_log pre-commit-gate "$@"
}

[ -f "$DISABLED" ] && { echo '{}'; exit 0; }

# _commit_targets.py resolves which repositories the command commits in (`grep … ~/save.sh`:
# none; `cd ~/docs && ~/save.sh …`: ~/docs, not the session cwd). If it cannot run, a plain
# substring match decides.
if [ -n "${PRE_COMMIT_GATE_DIR:-}" ]; then
    CWD="$PRE_COMMIT_GATE_DIR"
else
    # Most Bash calls mention neither; skip starting python for them (~25 ms each). This is a
    # superset of the helper's own early `none` (save.sh, or git … commit), so no answer changes.
    case "$CMD" in
        *save.sh*|*git*commit*)
            TARGETS=$(printf '%s' "$CMD" | python3 "$(dirname "$0")/_commit_targets.py" "${CWD:-$PWD}" 2>/dev/null) \
                || TARGETS="" ;;
        *) TARGETS="none" ;;
    esac
    if [ -z "$TARGETS" ]; then
        case "$CMD" in
            *save.sh*|*"git commit"*) TARGETS="dir $CWD" ;;
            *) TARGETS="none" ;;
        esac
    fi
    if [ "$TARGETS" = "none" ]; then
        echo '{}'
        exit 0
    fi
    # The gate judges the index as it is now, before this command runs, so a commit
    # must not share a command with anything that rewrites the index or HEAD
    # (`git add x && ~/save.sh …` would commit an index the gate never saw).
    git_opts='([[:space:]]+-[^[:space:]]+([[:space:]]+("[^"]*"|'\''[^'\'']*'\''|[^-[:space:]][^[:space:]]*))?)*'
    index_re="\\bgit\\b${git_opts}[[:space:]]+(add|rm|mv|stage|reset|restore|checkout|switch|apply|update-index|read-tree|stash|merge|pull|rebase|cherry-pick|revert|am)([[:space:]]|[;&|\"']|\$)"
    # save.sh's quoted message is data, wherever save.sh sits (`cd x && ~/save.sh "Fix git add"`).
    # Only those arguments are dropped, so `bash -c "git add x" && ~/save.sh …` is still seen.
    SCAN=$(printf '%s' "$CMD" | sed -E 's/(save\.sh)([[:space:]]+("[^"]*"|'\''[^'\'']*'\''))+/\1/g')
    if printf '%s' "$SCAN" | grep -qE "$index_re"; then
        log "BLOCK: commit combined with an index/HEAD change -> $CMD"
        REASON="[pre-commit-gate] Run staging and the commit as separate Bash calls.
The gate checks the staged diff before this command runs, so it cannot judge an index that a
git add/rm/restore/reset/checkout/... earlier in the same command would produce.
  1) git add <paths>          (its own call)
  2) /cross-review if needed   (reviews exactly that index)
  3) ~/save.sh \"<message>\"     (its own call)"
        jq -n --arg msg "$REASON" '{hookSpecificOutput:{hookEventName:"PreToolUse", permissionDecision:"deny", permissionDecisionReason:$msg}}'
        exit 0
    fi
    DIRS=()
    while IFS= read -r line; do
        [ -n "${line#dir }" ] && DIRS+=("${line#dir }")
    done <<< "$TARGETS"
    hook_event pre-commit-gate classify dirs="${#DIRS[@]}"
    if [ "${#DIRS[@]}" -eq 1 ]; then
        CWD="${DIRS[0]}"
    else
        # Several candidate repositories: every one must pass on its own.
        for dir in "${DIRS[@]}"; do
            OUT=$(printf '%s' "$INPUT" | PRE_COMMIT_GATE_DIR="$dir" bash "$0")
            if printf '%s' "$OUT" | grep -q '"permissionDecision"'; then
                printf '%s\n' "$OUT"
                exit 0
            fi
        done
        echo '{}'
        exit 0
    fi
fi

if [ -z "$CWD" ]; then
    log "allow: no cwd provided"
    echo '{}'
    exit 0
fi

if ! REPO_ROOT=$(git -C "$CWD" rev-parse --show-toplevel 2>/dev/null); then
    log "allow: cwd is not a git repo ($CWD)"
    echo '{}'
    exit 0
fi

REPO_HASH=$(repo_hash "$REPO_ROOT")
DELEGATE_PENDING="$STATE_DIR/codex-delegate-pending-$REPO_HASH"

# A staged .rs change needs `rust_lints.py check --cached` to have passed (0) or reported only what
# this host cannot verify (2) on this exact HEAD/index pair. Any failure to read that state denies.
rust_lints_satisfied() {
    local repo="$1" status=0 tree base marker
    git -C "$repo" diff --cached --quiet -- '*.rs' 2>/dev/null || status=$?
    [ "$status" -eq 0 ] && return 0
    [ "$status" -eq 1 ] || return 1
    tree=$(review_index_tree "$repo") || return 1
    base=$(review_head_tree "$repo") || return 1
    marker="$STATE_DIR/rust-lints-$REPO_HASH-$tree.json"
    [ -s "$marker" ] || return 1
    jq -e --arg repo "$repo" --arg tree "$tree" --arg base "$base" \
        '.version == 1 and .repo == $repo and .tree == $tree and .base == $base and (.result == 0 or .result == 2)' \
        "$marker" >/dev/null 2>&1
}

if ! rust_lints_satisfied "$REPO_ROOT"; then
    log "BLOCK: $CMD — staged Rust change in $REPO_ROOT has no passing rust_lints check"
    RUST_MSG="[pre-commit-gate] The staged diff in $REPO_ROOT changes Rust code, and this exact HEAD/index pair has no passing personal-lint check.
Run: (cd $REPO_ROOT && python3 ~/.claude/scripts/rust_lints.py check --cached)
Fix each compile error and each lint hit on a staged line (or mark a deliberate one with #[expect(clippy::<lint>, reason = \"..\")]), re-stage, and rerun until it exits 0 or 2. Rules: ~/.claude/profile/110-rust-patterns.md"
    hook_event pre-commit-gate deny reason=rust_lints repo="$REPO_ROOT"
    jq -n --arg msg "$RUST_MSG" '{hookSpecificOutput:{hookEventName:"PreToolUse", permissionDecision:"deny", permissionDecisionReason:$msg}}'
    exit 0
fi

# Approval is bound to the HEAD/index pair, so a review from any session counts.
if review_approval_valid "$REPO_ROOT"; then
    log "allow: reviewed marker present"
    echo '{}'
    exit 0
fi

if ! review_required "$REPO_ROOT" &&[ ! -f "$DELEGATE_PENDING" ]; then
    log "allow: nothing staged needs review"
    echo '{}'
    exit 0
fi

log "BLOCK: $CMD — staged diff in $REPO_ROOT is unreviewed"

# shellcheck disable=SC2016
REASON="[pre-commit-gate] The staged diff in $REPO_ROOT (HEAD -> index, exactly what save.sh commits) has no review approval.
Stage only this work unit (git add <paths>; unstage others with git restore --staged <paths>), then run /cross-review for session $SESSION.
It reviews the staged diff only; unstaged edits from any session are ignored. Use its evidence-first triage; keep re-reviewing while findings stay valid and stop on a repeated or out-of-scope finding.
After fixes, re-stage, run relevant tests and re-review with --resume --response-file <finding dispositions and test results>.
On error or unresolved disagreement, report the evidence. Never fabricate an approval marker."

# COPAD_HOOK_PUBLISH: claude.commit_blocked $(jq -n --arg c "$CMD" '{reason:"missing-review",command:$c}')
command -v coctl >/dev/null && coctl event publish claude.commit_blocked --quiet "$(jq -n --arg c "$CMD" '{reason:"missing-review",command:$c}')" >/dev/null 2>&1 &
# COPAD_HOOK_PUBLISH_END
jq -n --arg msg "$REASON" '{hookSpecificOutput:{hookEventName:"PreToolUse", permissionDecision:"deny", permissionDecisionReason:$msg}}'
