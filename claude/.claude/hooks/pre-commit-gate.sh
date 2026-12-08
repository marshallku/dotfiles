#!/usr/bin/env bash
# @hook-event: PreToolUse
# PreToolUse Bash hook — blocks commit commands until (a) the staged diff that
# save.sh will commit (HEAD -> index) has a cross-review approval, and (b) this
# session captured a valid intent file in ~/docs/sources/sessions/ (hard-gate
# mode only). Unstaged edits — this session's or anyone else's — never count.
#
# Triggers on Bash commands that run save.sh or git commit (see _commit_targets.py; a
# mere mention, like `grep … save.sh`, does not count). A raw push only
# publishes commits that already passed this gate via save.sh, so it is not gated.
# Allows when:
#   - ~/.claude/state/auto-review-disabled exists (global opt-out)
#   - nothing staged needs review (documentation only, or nothing staged)
#   - reviewed-<repo-hash>-<index-tree> approves this HEAD/index pair AND the
#     intent gate passes
#
# Intent gate (hard-gate mode only, AUTO_INTENT_SOFT_GATE=0):
#   - intent-active-<session>-<repo>.path marker exists
#   - intent file referenced by the marker exists on disk
#   - intent-acks/<basename>.ack marker exists and is newer than the intent file
#   - verification.e2e field is one of required|not_applicable|deferred (schema
#     enforced by intent-finalize.sh — this is a sanity recheck)
#
# On block, injects instructions for Claude to write an intent brief or
# finalize the intent file before re-running the blocked command.

set -euo pipefail

. "$(dirname "$0")/_lib.sh"

INPUT=$(cat)
CMD=$(echo "$INPUT" | jq -r '.tool_input.command // empty')
SESSION=$(echo "$INPUT" | jq -r '.session_id // "default"')
CWD=$(echo "$INPUT" | jq -r '.cwd // empty')
TRANSCRIPT=$(echo "$INPUT" | jq -r '.transcript_path // empty')

[ -z "$CMD" ] && { echo '{}'; exit 0; }

STATE_DIR="$HOME/.claude/state"
DISABLED="$STATE_DIR/auto-review-disabled"
LOG_FILE="$HOME/.claude/hooks-debug.log"

INTENT_DISABLED="$STATE_DIR/intent-capture-disabled"
INTENT_SOFT_GATE="${AUTO_INTENT_SOFT_GATE:-1}"

log() {
    hook_log pre-commit-gate "$@"
}

# Verify the active intent file for this session+repo is in a shippable state.
# Echoes one of: ok | missing | stale_ack | bad_e2e | parse_fail
# Followed by an optional second token containing the intent file path or
# offending field. Pure read; never modifies state.
check_intent_state() {
    local session="$1" repo_hash="$2"
    local active="$STATE_DIR/intent-active-${session}-${repo_hash}.path"
    if [ ! -f "$active" ]; then
        echo "missing"
        return 0
    fi
    local intent
    intent=$(cat "$active" 2>/dev/null || echo "")
    if [ -z "$intent" ] || [ ! -f "$intent" ]; then
        echo "missing $intent"
        return 0
    fi
    local basename
    basename=$(basename "$intent" .md)
    local ack="$STATE_DIR/intent-acks/${basename}.ack"
    if [ ! -f "$ack" ]; then
        echo "missing $intent"
        return 0
    fi
    local ack_mt intent_mt
    ack_mt=$(portable_mtime "$ack")
    intent_mt=$(portable_mtime "$intent")
    if [ "$intent_mt" -gt "$ack_mt" ]; then
        echo "stale_ack $intent"
        return 0
    fi
    # Sanity check the verification.e2e field. The intent-finalize.sh validator
    # already enforced this, but the file is mutable below ## Notes so make sure
    # nothing pathological slipped in via subsequent edits to the frontmatter.
    local e2e
    e2e=$(awk '
        /^---$/ { c++; if(c==2) exit; next }
        c==1 && /^verification:$/ { flag=1; next }
        c==1 && flag && /^[a-z_]+:/ && !/^  / { flag=0 }
        c==1 && flag && /^  e2e: / { sub(/^  e2e: /, ""); print; exit }
    ' "$intent" 2>/dev/null || true)
    case "$e2e" in
        required|not_applicable|deferred)
            echo "ok $intent"
            ;;
        *)
            echo "bad_e2e $intent"
            ;;
    esac
}

# Heuristic: scan the recent transcript for evidence that an e2e/test run
# actually happened this session. Returns 0 if found, 1 otherwise.
e2e_evidence_in_transcript() {
    local transcript="$1"
    [ -z "$transcript" ] || [ ! -f "$transcript" ] && return 1
    # Soft signal only; the intent schema already enforces the declaration.
    tail -c 65536 "$transcript" 2>/dev/null | grep -qiE \
        '(playwright|cypress|@playwright|test:e2e|npm run e2e|pnpm e2e|bun test|jest|vitest|cargo test|go test|pytest|rspec)' \
        && return 0
    return 1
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
    if [ "$INTENT_SOFT_GATE" = "1" ] || [ -f "$INTENT_DISABLED" ]; then
        log "allow: reviewed marker present (intent gate soft/disabled)"
        echo '{}'
        exit 0
    fi

    INTENT_STATE=$(check_intent_state "$SESSION" "$REPO_HASH")
    INTENT_KIND=$(echo "$INTENT_STATE" | awk '{print $1}')
    INTENT_PATH=$(echo "$INTENT_STATE" | awk '{print $2}')

    case "$INTENT_KIND" in
        ok)
            E2E_DECL=$(awk '
                /^---$/ { c++; if(c==2) exit; next }
                c==1 && /^verification:$/ { flag=1; next }
                c==1 && flag && /^[a-z_]+:/ && !/^  / { flag=0 }
                c==1 && flag && /^  e2e: / { sub(/^  e2e: /, ""); print; exit }
            ' "$INTENT_PATH" 2>/dev/null || true)
            if [ "$E2E_DECL" = "required" ] && ! e2e_evidence_in_transcript "$TRANSCRIPT"; then
                log "BLOCK: e2e=required but no test/e2e evidence in transcript"
                # shellcheck disable=SC2016
                E2E_MSG='[pre-commit-gate] Blocking '"$CMD"'

Intent file declares `verification.e2e: required` but no test/e2e run is
visible in the recent transcript. Either:

1. Run the relevant test/e2e suite now and surface the result, OR
2. If e2e is no longer required, edit the intent file to set
   `verification.e2e: deferred` with a `reason`, then re-ack:
       bash ~/.claude/scripts/intent-finalize.sh '"$INTENT_PATH"'

Intent file: '"$INTENT_PATH"'

Bypass: touch ~/.claude/state/intent-capture-disabled  (session-wide)'
                jq -n --arg msg "$E2E_MSG" '{hookSpecificOutput:{hookEventName:"PreToolUse", permissionDecision:"deny", permissionDecisionReason:$msg}}'
                exit 0
            fi
            log "allow: reviewed marker + intent gate passed ($INTENT_PATH)"
            echo '{}'
            exit 0
            ;;
        missing)
            log "BLOCK: reviewed but no intent file for session"
            # shellcheck disable=SC2016
            INTENT_MSG='[pre-commit-gate] Blocking '"$CMD"'

The cross-review passed, but this session has no captured intent file —
the long-term comparison artifact is missing. Capture intent before
committing so future maintainers can read *why* this change was made
without needing the original prompt.

Make an Edit/Write call in '"$REPO_ROOT"' and intent-capture.sh will
instruct you. Or to bypass for this commit:
  touch ~/.claude/state/intent-capture-disabled

Bypass markers (use sparingly):
  touch ~/.claude/state/intent-capture-disabled   (intent only)
  touch ~/.claude/state/auto-review-disabled      (review + intent)'
            jq -n --arg msg "$INTENT_MSG" '{hookSpecificOutput:{hookEventName:"PreToolUse", permissionDecision:"deny", permissionDecisionReason:$msg}}'
            exit 0
            ;;
        stale_ack)
            log "BLOCK: intent file edited after ack ($INTENT_PATH)"
            # shellcheck disable=SC2016
            STALE_MSG='[pre-commit-gate] Blocking '"$CMD"'

The intent file was modified after the user'\''s ack — the ack is now
stale. Re-confirm with the user, then run:
  bash ~/.claude/scripts/intent-finalize.sh '"$INTENT_PATH"'

Intent file: '"$INTENT_PATH"''
            jq -n --arg msg "$STALE_MSG" '{hookSpecificOutput:{hookEventName:"PreToolUse", permissionDecision:"deny", permissionDecisionReason:$msg}}'
            exit 0
            ;;
        bad_e2e)
            log "BLOCK: verification.e2e invalid in $INTENT_PATH"
            # shellcheck disable=SC2016
            BADE2E_MSG='[pre-commit-gate] Blocking '"$CMD"'

The intent file at '"$INTENT_PATH"' has an invalid `verification.e2e`
value. Must be one of: required, not_applicable, deferred.
Edit the file and re-run intent-finalize.sh.'
            jq -n --arg msg "$BADE2E_MSG" '{hookSpecificOutput:{hookEventName:"PreToolUse", permissionDecision:"deny", permissionDecisionReason:$msg}}'
            exit 0
            ;;
        *)
            log "WARN: unexpected intent check state '$INTENT_KIND', falling through to allow"
            echo '{}'
            exit 0
            ;;
    esac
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
