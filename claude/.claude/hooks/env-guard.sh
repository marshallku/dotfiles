#!/usr/bin/env bash
# @hook-event: PreToolUse
# PreToolUse hook: deny tool calls that would print environment secrets (`env`, `cat .env`,
# `echo $TOKEN`). `sv hook` (github.com/marshallku/sv) judges and names the command to use instead.
#
# Without sv, only calls that look like a dump are denied: denying all of them would also block
# the install that repairs it. An sv that fails or answers nonsense denies.

set -euo pipefail

. "$(dirname "$0")/_lib.sh"

INPUT=$(cat)
TOOL=$(printf '%s' "$INPUT" | jq -r '.tool_name // empty' 2>/dev/null) || TOOL=""

INSTALL="Install it (no Rust needed): curl -LsSf https://github.com/marshallku/sv/releases/latest/download/sv-installer.sh | sh"

# runit also ships an `sv`, so the places the installer and cargo use go before PATH.
SV="$HOME/.local/bin/sv"
[ -x "$SV" ] || SV="$HOME/.cargo/bin/sv"
[ -x "$SV" ] || SV=$(command -v sv || true)

if [ -z "$SV" ]; then
    TEXT=$(printf '%s' "$INPUT" | jq -r '.tool_input | .command // .file_path // .path // empty' 2>/dev/null) || TEXT=".env"
    DUMP='(^|[^[:alnum:]_./-])(env|printenv|export -p)[[:space:]]*($|[|;&)])|\.env([^[:alnum:]_]|$)|\.secrets|/environ|env:'
    if printf '%s\n' "$TEXT" | grep -qE "$DUMP"; then
        hook_log env-guard "deny tool=$TOOL sv missing"
        hook_event env-guard decision decision=deny tool="$TOOL" reason=sv_missing
        hook_permission deny "[env-guard] Blocked: this may print environment secrets and sv, which judges it, is not installed. $INSTALL"
        exit 0
    fi
    hook_event env-guard skip reason=sv_missing tool="$TOOL"
    echo '{}'
    exit 0
fi

ANSWER=$(printf '%s' "$INPUT" | "$SV" hook 2>/dev/null) || ANSWER=""
VERDICT=$(printf '%s' "$ANSWER" | jq -er 'if . == {} then "allow"
    else .hookSpecificOutput | select(.permissionDecision == "deny") | "deny " + (.permissionDecisionReason | strings) end' \
    2>/dev/null) || VERDICT=""

case "$VERDICT" in
    allow)
        hook_event env-guard decision decision=allow tool="$TOOL"
        echo '{}'
        ;;
    "deny "*)
        hook_log env-guard "deny tool=$TOOL"
        hook_event env-guard decision decision=deny tool="$TOOL" reason=prints_secrets
        hook_permission deny "${VERDICT#deny }"
        ;;
    *)
        hook_log env-guard "deny tool=$TOOL sv failed"
        hook_event env-guard decision decision=deny tool="$TOOL" reason=sv_failed
        hook_permission deny "[env-guard] Blocked: $SV hook failed, so this call could not be judged. $INSTALL"
        ;;
esac
