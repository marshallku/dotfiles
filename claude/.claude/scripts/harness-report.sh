#!/usr/bin/env bash
# Harness health scorecard + trip wires.
#
# Reads the two ledgers:
#   ~/.claude/state/hook-events.jsonl  — structured hook events (hook_event)
#   ~/.claude/state/codex-usage.jsonl  — codex token spend per run (codex-exec)
#
# Two modes:
#   (default)    full scorecard on stdout — run it by hand
#   --tripwire   silent unless something tripped; called from SessionStart
#
# Opt-out: touch ~/.claude/state/tripwire-disabled

set -uo pipefail

. "$(dirname "$0")/../hooks/_lib.sh" 2>/dev/null || true

STATE="$HOME/.claude/state"
EVENTS="${HOOK_EVENT_LOG:-$STATE/hook-events.jsonl}"
USAGE="${CODEX_USAGE_LEDGER:-$STATE/codex-usage.jsonl}"

MODE="report"
[ "${1:-}" = "--tripwire" ] && MODE="tripwire"

command -v jq >/dev/null 2>&1 || exit 0
[ -f "$STATE/tripwire-disabled" ] && [ "$MODE" = "tripwire" ] && exit 0

TODAY=$(date '+%Y-%m-%d')
BASE_DAYS="${TRIPWIRE_BASELINE_DAYS:-6}"
SINCE=$(date -d "-${BASE_DAYS} days" '+%Y-%m-%d' 2>/dev/null \
     || date -v-"${BASE_DAYS}"d '+%Y-%m-%d' 2>/dev/null || echo "$TODAY")
WEEK_AGO=$(date -u -d '-7 days' '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null \
        || date -u -v-7d '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "1970-01-01T00:00:00Z")
DAY_AGO=$(date -u -d '-1 day' '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null \
       || date -u -v-1d '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "1970-01-01T00:00:00Z")

TRIPS=()

# Codex spend vs the trailing daily mean, with an absolute floor so a quiet baseline
# (a 2k-token day) cannot make an ordinary day look like a runaway.
FLOOR="${TRIPWIRE_TOKEN_FLOOR:-150000}"
MULT="${TRIPWIRE_TOKEN_MULTIPLIER:-2}"
LEVER_FAILED_RUNS=3
LEVER_TIMEOUT=3
SPEND_LINE=""
if [ -f "$USAGE" ]; then
    SPEND_LINE=$(jq -s -r --arg today "$TODAY" --arg since "$SINCE" \
        --argjson floor "$FLOOR" --argjson mult "$MULT" '
        ([.[] | select(.day == $today) | .total_tokens // 0] | add // 0) as $t
        | ([.[] | select(.day < $today and .day >= $since)]) as $base
        | (($base | map(.day) | unique | length)) as $days
        | (($base | map(.total_tokens // 0) | add // 0)) as $basetot
        | (if $days > 0 then ($basetot / $days) else 0 end) as $avg
        | [$t, ($avg | floor), (if ($avg > 0 and $t > $floor and $t > ($avg * $mult)) then "TRIP" else "ok" end)]
        | @tsv' "$USAGE" 2>/dev/null || true)
fi
if [ -n "$SPEND_LINE" ]; then
    IFS=$'\t' read -r SPEND_TODAY SPEND_AVG SPEND_FLAG <<< "$SPEND_LINE"
    [ "${SPEND_FLAG:-ok}" = "TRIP" ] && TRIPS+=("codex spend today ${SPEND_TODAY} tokens vs ${BASE_DAYS}-day avg ${SPEND_AVG} (>${MULT}x) — check for a runaway loop")
fi

# jq on a missing file prints a result and still exits non-zero, so `|| echo 0` would yield
# "0\n0" and break `[ -gt ]`: gate on the file, then keep digits only.
# A big build misses the 25s budget now and then; the sensor is broken when that is the usual result.
SENSOR_LINE=""
if [ -f "$EVENTS" ]; then
    SENSOR_LINE=$(jq -s -r --arg since "$DAY_AGO" --argjson percent "${TRIPWIRE_SENSOR_PERCENT:-25}" '
        [.[] | select(.ts >= $since and .component == "post-typecheck") | .event] as $e
        | ([$e[] | select(. == "checker_error" or . == "timeout")] | length) as $broken
        | ([$e[] | select(. == "pass" or . == "fail" or . == "lint")] | length) as $ran
        | if $broken > 0 and ($broken * 100) >= (($broken + $ran) * $percent)
          then "post-typecheck: \($broken) of \($broken + $ran) checks in 24h ended in checker_error/timeout — the sensor is failing, not passing"
          else empty end
    ' "$EVENTS" 2>/dev/null | head -n1)
fi
[ -n "$SENSOR_LINE" ] && TRIPS+=("$SENSOR_LINE")

# A sensor whose tool is not installed records only skips, which the silence check reads as alive.
MISSING_TOOL=""
if [ -f "$EVENTS" ]; then
    MISSING_TOOL=$(jq -s -r --arg since "$DAY_AGO" '
        [.[] | select(.ts >= $since and .event == "skip"
                      and ((.reason // "") | test("^(no_uv|no_go|no_cargo|missing_script|sv_missing|parser_failed)$")))]
        | group_by(.component + " " + .reason)
        | map("\(.[0].component) (\(.[0].reason) ×\(length))") | join(", ")
    ' "$EVENTS" 2>/dev/null | head -n1 | tr -d '\n')
fi
[ -n "$MISSING_TOOL" ] && TRIPS+=("skipped in 24h for a missing tool: ${MISSING_TOOL} — install it or disable the sensor")

# A component with events before the last 7 days but none since has stopped running.
SILENT=""
if [ -f "$EVENTS" ]; then
    SILENT=$(jq -s -r --arg since "$WEEK_AGO" '
        group_by(.component)
        | map({c: .[0].component,
               recent: ([.[] | select(.ts >= $since)] | length),
               older:  ([.[] | select(.ts <  $since)] | length)})
        | [.[] | select(.recent == 0 and .older > 0) | .c] | join(", ")
    ' "$EVENTS" 2>/dev/null | head -n1 | tr -d '\n')
fi
# A component counts only while its hook or script still exists (a removed hook's old events
# stay in the ledger), and its human log proves it alive: hooks such as session-size and
# skill-route record an event only when they act and log every skip to hooks-debug.log.
if [ -n "$SILENT" ]; then
    WEEK_AGO_LOCAL=$(date -d '-7 days' '+%Y-%m-%d %H:%M:%S' 2>/dev/null \
                  || date -v-7d '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo "1970-01-01 00:00:00")
    LOGGED=$(awk -v since="[$WEEK_AGO_LOCAL]" 'substr($0, 1, 21) >= since { sub(/:$/, "", $3); print $3 }' \
        "${HOOK_LOG_FILE:-$HOME/.claude/hooks-debug.log}" 2>/dev/null | sort -u)
    KEPT=()
    while IFS= read -r c; do
        c="${c# }"
        [ -n "$c" ] || continue
        [ -e "$HOME/.claude/hooks/$c.sh" ] || [ -e "$HOME/.claude/scripts/$c.sh" ] \
            || [ -e "$HOME/.claude/scripts/$c.py" ] || continue
        grep -qxF -- "$c" <<< "$LOGGED" && continue
        KEPT+=("$c")
    done <<< "$(printf '%s' "$SILENT" | tr ',' '\n')"
    SILENT=$(IFS=,; printf '%s' "${KEPT[*]:-}" | sed 's/,/, /g')
fi
# post-typecheck runs only on Edit/Write, so its silence means "dead" only if this machine
# edited anything this week.
if [ -n "$SILENT" ] && ! find "$STATE" -maxdepth 1 -name 'dirty-*.log' -mtime -7 2>/dev/null | grep -q .; then
    SILENT=$(printf '%s' "$SILENT" | tr ',' '\n' | sed 's/^ *//' | grep -vx 'post-typecheck' | paste -sd, - | sed 's/,/, /g')
fi
[ -n "$SILENT" ] && [ "$SILENT" != "null" ] && TRIPS+=("no events in 7 days from: ${SILENT} — component may be dead (see post-typecheck, dead 2026-04→08)")

# Install drift: a gate runs only if its files are where settings.json points, and a broken
# install (missing hook helpers, a launchd job on deleted files) emits no ledger event.
INSTALL=()
HOOKS="$HOME/.claude/hooks"
SRC_HOOKS=$(python3 -c 'import os,sys; print(os.path.dirname(os.path.realpath(sys.argv[1])))' "$HOOKS/_lib.sh" 2>/dev/null)
if [ -n "$SRC_HOOKS" ] && [ -d "$SRC_HOOKS" ]; then
    for f in "$SRC_HOOKS"/*.sh "$SRC_HOOKS"/*.py; do
        [ -e "$f" ] || continue
        [ -e "$HOOKS/$(basename "$f")" ] || INSTALL+=("hooks/$(basename "$f") missing (link the whole hooks directory)")
    done
    SRC_SETTINGS="$(dirname "$SRC_HOOKS")/settings.json"
    if [ -f "$SRC_SETTINGS" ] && [ ! -L "$HOME/.claude/settings.json" ] \
        && ! cmp -s "$SRC_SETTINGS" "$HOME/.claude/settings.json"; then
        INSTALL+=("settings.json is a copy that differs from dotfiles")
    fi
fi
if [ -f "$HOME/.claude/settings.json" ]; then
    while IFS= read -r hook; do
        [ -e "$HOOKS/$hook" ] || INSTALL+=("settings.json runs hooks/$hook, which does not exist")
    done < <(jq -r '.. | .command? // empty' "$HOME/.claude/settings.json" 2>/dev/null \
        | grep -oE '\.claude/hooks/[A-Za-z0-9_.-]+' | sed 's|.*/||' | sort -u)
fi
# A hook registered under the wrong event runs at the wrong time or never; each script
# declares its event.
if [ -f "$HOME/.claude/settings.json" ] && [ -d "$HOOKS" ]; then
    while IFS= read -r problem; do
        [ -n "$problem" ] && INSTALL+=("hook event: $problem")
    done < <(python3 -I "$(dirname "$0")/hook-contract.py" "$HOME/.claude/settings.json" "$HOOKS" 2>&1)
fi
# Settings edited in the dotfiles working tree but never committed exist on this machine only.
# Compared as JSON (jq -S), because Claude Code itself rewrites the file and reorders keys.
if [ -n "${SRC_SETTINGS:-}" ] && [ -f "$SRC_SETTINGS" ]; then
    SRC_DIR=$(dirname "$SRC_SETTINGS")
    if HEAD_SETTINGS=$(git -C "$SRC_DIR" show "HEAD:./settings.json" 2>/dev/null) \
        && ! cmp -s <(printf '%s' "$HEAD_SETTINGS" | jq -S . 2>/dev/null) <(jq -S . "$SRC_SETTINGS" 2>/dev/null); then
        INSTALL+=("settings.json has uncommitted changes in $SRC_DIR (commit or revert them)")
    fi
fi
if [ "$(uname -s)" = Darwin ]; then
    for plist in "$HOME"/Library/LaunchAgents/*.plist; do
        [ -f "$plist" ] || continue
        while IFS= read -r ref; do
            [ -e "$ref" ] || INSTALL+=("launchd $(basename "$plist" .plist) runs missing $ref")
        done < <(grep -oE "$HOME/\.claude/[^<\"' ]+" "$plist" 2>/dev/null | sort -u)
    done
fi
# Lever's server plugins run unattended and report their runs only on its Automations screen.
LEVERCTL=$(command -v leverctl || { [ -x "$HOME/.local/bin/leverctl" ] && printf '%s' "$HOME/.local/bin/leverctl"; } || true)
if [ -n "$LEVERCTL" ]; then
    STUCK_JOBS=$(PORTABLE_TIMEOUT_KILL_AFTER=1 portable_timeout "$LEVER_TIMEOUT" "$LEVERCTL" automations list --json </dev/null 2>/dev/null \
        | jq -r --argjson runs "$LEVER_FAILED_RUNS" '
            [.[] | select(.enabled) | (.runs // [])[:$runs] as $r
             | select(($r | length) == $runs and all($r[]; .status == "failed" or .status == "missed"))
             | "\(.plugin)/\(.id)"] | join(", ")' 2>/dev/null || true)
    [ -n "$STUCK_JOBS" ] && TRIPS+=("Lever automations whose last ${LEVER_FAILED_RUNS} runs all failed: ${STUCK_JOBS} — see the message with: leverctl automations list --json")
fi
[ ${#INSTALL[@]} -gt 0 ] && TRIPS+=("install drift: $(printf '%s; ' "${INSTALL[@]:0:4}")")

if [ "$MODE" = "tripwire" ]; then
    [ ${#TRIPS[@]} -eq 0 ] && exit 0
    # The same conditions once a day, not in every session: numbers move, so they are not compared.
    SEEN="$STATE/tripwire-seen"
    NEW=0
    [ "$(head -n1 "$SEEN" 2>/dev/null)" = "$TODAY" ] || { printf '%s\n' "$TODAY" > "$SEEN" 2>/dev/null || true; }
    while IFS= read -r condition; do
        grep -qxF -- "$condition" "$SEEN" 2>/dev/null && continue
        NEW=1
        printf '%s\n' "$condition" >> "$SEEN" 2>/dev/null || true
    done < <(printf '%s\n' "${TRIPS[@]}" | sed 's/[0-9][0-9]*/N/g')
    [ "$NEW" -eq 1 ] || exit 0
    OUT="⚠️  Harness trip wire"
    for t in "${TRIPS[@]}"; do OUT="$OUT"$'\n'"  • $t"; done
    OUT="$OUT"$'\n'"  (detail: bash ~/.claude/scripts/harness-report.sh · mute: touch ~/.claude/state/tripwire-disabled)"
    jq -n --arg ctx "$OUT" '{hookSpecificOutput:{hookEventName:"SessionStart", additionalContext:$ctx}}' 2>/dev/null || true
    hook_log harness-tripwire "TRIPPED: ${#TRIPS[@]} condition(s): $(printf '%s | ' "${TRIPS[@]}" | cut -c1-600)"
    exit 0
fi

echo "=== Harness health — $TODAY ==="
echo
echo "-- Trip wires --"
if [ ${#TRIPS[@]} -eq 0 ]; then echo "  none"; else for t in "${TRIPS[@]}"; do echo "  ⚠️  $t"; done; fi
echo
echo "-- Sensor (post-typecheck), last 7d --"
if [ -f "$EVENTS" ]; then
    jq -s -r --arg since "$WEEK_AGO" '
        [.[] | select(.ts >= $since and .component == "post-typecheck")]
        | group_by(.event) | map("  \(.[0].event): \(length)") | .[]
    ' "$EVENTS" 2>/dev/null | sort || true
    n=$(jq -s -r --arg s "$WEEK_AGO" '[.[]|select(.ts>=$s and .component=="post-typecheck")]|length' "$EVENTS" 2>/dev/null | head -n1 | tr -dc '0-9')
    [ "${n:-0}" = "0" ] && echo "  (no events — sensor silent)"
else
    echo "  (no event ledger yet)"
fi
echo
echo "-- Codex spend --"
if [ -f "$USAGE" ]; then
    echo "  today: ${SPEND_TODAY:-0} tokens   ${BASE_DAYS}-day avg: ${SPEND_AVG:-0}"
    jq -s -r --arg since "$SINCE" '
        [.[] | select(.day >= $since)] | group_by(.day)
        | map("  \(.[0].day)  \([.[].total_tokens // 0] | add) tok  (\(length) run(s))") | .[]
    ' "$USAGE" 2>/dev/null || true
else
    echo "  (no usage ledger yet — run a codex command)"
fi
echo
echo "-- Gate activity, last 7d (blocks) --"
if [ -f "$HOME/.claude/hooks-debug.log" ]; then
    # String compare on the "[YYYY-MM-DD" prefix.
    WEEK_DAY="${WEEK_AGO%%T*}"
    grep -hoE '^\[[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:]+\] [a-z-]+: (BLOCK|INJECT|TRIPPED)' \
        "$HOME/.claude/hooks-debug.log" 2>/dev/null \
        | awk -v since="[$WEEK_DAY" '$1 >= since {print "  " $3 " " $4}' | sort | uniq -c | sort -rn | head -10
fi
echo
echo "-- Flagged (allowed, recorded for review), last 24h --"
# careful-with-judge never asks: a prompt would stall an autonomous loop. Risky-but-recoverable
# commands run and land here instead, so a morning read shows what happened overnight.
if [ -f "$EVENTS" ]; then
    FLAGGED=$(jq -r --arg since "$DAY_AGO" '
        select(.ts >= $since and .component == "careful-with-judge" and .decision == "flagged")
        | "  \(.ts[0:16])  \(.rule)\(if (.detail // "") != "" then " (\(.detail))" else "" end): \(.cmd // "" | gsub("\\s+"; " ") | .[0:110])"
    ' "$EVENTS" 2>/dev/null | tail -n 30)
    if [ -n "$FLAGGED" ]; then printf '%s\n' "$FLAGGED"; else echo "  none"; fi
fi
