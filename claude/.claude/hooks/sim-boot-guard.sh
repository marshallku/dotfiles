#!/usr/bin/env bash
# @hook-event: PreToolUse
# PreToolUse Bash hook — deny a direct `simctl boot` and name sim-slim, which boots the simulator with
# the daemons our apps don't use switched off. Boots inside scripts are not seen.
# Opt-out: SIM_STOCK=1 in the command, or touch ~/.claude/state/sim-boot-guard-disabled

set -euo pipefail

INPUT=$(cat)
case "$INPUT" in
    *simctl*boot*) ;;
    *) echo '{}'; exit 0 ;;
esac

. "$(dirname "$0")/_lib.sh"

if [ -f "$HOME/.claude/state/sim-boot-guard-disabled" ]; then
    hook_log sim-boot-guard "allow: disabled by marker"
    echo '{}'
    exit 0
fi

SIM_SLIM="$HOME/.local/bin/sim-slim"
if [ ! -x "$SIM_SLIM" ]; then
    hook_log sim-boot-guard "allow: $SIM_SLIM is not installed"
    echo '{}'
    exit 0
fi

CMD=$(printf '%s' "$INPUT" | jq -r '.tool_input.command // empty')
if ! VERDICT=$(printf '%s' "$CMD" | python3 "$(dirname "$0")/_sim_boot.py" 2>/dev/null); then
    hook_event sim-boot-guard decision decision=deny rule=classifier-failed
    hook_permission deny "[sim-boot-guard] hooks/_sim_boot.py is missing or failed, so this command cannot be checked. Repair the hooks install (~/.claude/hooks must link the whole dotfiles hooks directory)."
    exit 0
fi
if [ "$VERDICT" != "boot" ]; then
    hook_log sim-boot-guard "allow: no direct boot, or SIM_STOCK=1"
    echo '{}'
    exit 0
fi

hook_event sim-boot-guard decision decision=deny rule=direct-boot
hook_permission deny "[sim-boot-guard] Boot iOS simulators with \`$SIM_SLIM <udid>\` instead of \`simctl boot\`: it boots headless, waits until ready, and uses about a third of the memory.
Off by default: widgets, Live Activities, Lock Screen posters, Siri and speech, iCloud, Spotlight, watch pairing. Keep what the task needs: \`--with widgets,icloud,search,watch\`.
A stock iOS simulator (a feature missing under sim-slim, one the user looks at): \`$SIM_SLIM <udid> --stock\`; the switched-off daemons stay off across boots until then.
watchOS, tvOS and visionOS: \`SIM_STOCK=1 xcrun simctl boot <udid>\`, which only passes this check."
