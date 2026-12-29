#!/usr/bin/env bash
# @hook-event: PreToolUse
# @on-failure: open
# PreToolUse Bash hook: `cargo test | tail -5` returns tail's status, so a failed run reads as a
# success. When a test run is piped into stages that read all of their input, prefix the command
# with `set -o pipefail` (updatedInput). It never decides: a deny from another hook still wins.
#
# Opt-out: touch ~/.claude/state/test-pipefail-disabled

set -uo pipefail

. "$(dirname "$0")/_lib.sh" 2>/dev/null || { echo '{}'; exit 0; }

pass() { echo '{}'; exit 0; }

[ -f "$HOME/.claude/state/test-pipefail-disabled" ] && pass

INPUT=$(cat)
CMD=$(printf '%s' "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null) || pass

# Superset of what the parser can match, so most calls never start python.
case "$CMD" in *'|'*) ;; *) pass ;; esac
case "$CMD" in *test*|*e2e*|*jest*|*mocha*|*cypress*|*playwright*|*ava*|*tox*|*bats*) ;; *) pass ;; esac

VERDICT=$(printf '%s' "$CMD" | python3 -I "$(dirname "$0")/_test_pipe.py" 2>/dev/null) || VERDICT="error"
case "$VERDICT" in
    rewrite)
        hook_event test-pipefail rewrite
        printf '%s' "$INPUT" | jq -c '{hookSpecificOutput:{hookEventName:"PreToolUse",
            updatedInput:(.tool_input + {command:("set -o pipefail; " + .tool_input.command)})}}'
        ;;
    early)
        hook_event test-pipefail skip reason=stage_stops_early
        jq -nc '{hookSpecificOutput:{hookEventName:"PreToolUse", additionalContext:
            "[test-pipefail] This pipes a test run into a command that can stop reading early, so the exit status shown is not the test run'"'"'s. `python3 ~/.claude/scripts/verify.py run -- <test command>` prints a short summary and keeps the real status and the full log."}}'
        ;;
    error) hook_event test-pipefail skip reason=parser_failed; pass ;;
    *) pass ;;
esac
