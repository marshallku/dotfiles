#!/usr/bin/env bash
# share-transcripts.sh — copy this machine's recent Claude Code and Codex sessions to the machine
# that runs the nightly note catch-up, which reads only its own disk.
#
#   share-transcripts.sh HOST             copy once (ssh, no password prompt)
#   share-transcripts.sh --install HOST   systemd user timer at 23:50 and 01:50
#   share-transcripts.sh --remove         remove the timer
#
# Only sessions a person typed in (cctx.py's test) from the last 2 days, to the same paths under the
# remote home. Folder names carry this machine's home path, so they never meet the remote's own.

set -euo pipefail

. "$(dirname "$0")/../hooks/_lib.sh"

UNIT=share-transcripts
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
CCTX="$(cd "$(dirname "$0")" && pwd)/cctx.py"

usage() { echo "usage: $0 HOST | --install HOST | --remove" >&2; exit 2; }

copy() {
    local host="$1" list count
    list=$(python3 -I "$CCTX" sessions --since 2 --limit 1000 --json | jq -r --arg home "$HOME/" '.[].path | ltrimstr($home)')
    [ -n "$list" ] || { echo "no typed sessions in the last 2 days"; return 0; }
    count=$(printf '%s\n' "$list" | wc -l | tr -d ' ')
    # --no-implied-dirs: the remote's own ~/.claude keeps its mode and times.
    # Fgo-rwx: Apple's rsync rejects F600 and ignores go=.
    if ! printf '%s\n' "$list" | rsync -tz --chmod=Fgo-rwx --no-implied-dirs --files-from=- \
        -e "${SHARE_TRANSCRIPTS_SSH:-ssh -o BatchMode=yes -o ConnectTimeout=20}" "$HOME/" "$host:"; then
        hook_event "$UNIT" error reason=rsync
        echo "[$UNIT] copy to $host failed" >&2
        return 1
    fi
    hook_event "$UNIT" copied sessions="$count"
    echo "copied $count sessions to $host"
}

install_timer() {
    local host="$1"
    [[ "$host" =~ ^[A-Za-z0-9_.@-]+$ ]] || usage
    command -v systemctl >/dev/null 2>&1 || { echo "[$UNIT] systemctl not found" >&2; exit 1; }
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT_DIR/$UNIT.service" <<EOF
[Unit]
Description=Copy recent agent sessions to the note catch-up machine (dotfiles share-transcripts.sh)

[Service]
Type=oneshot
ExecStart=$(command -v bash) $HOME/.claude/scripts/share-transcripts.sh $host
Nice=10
EOF
    cat > "$UNIT_DIR/$UNIT.timer" <<EOF
[Unit]
Description=Before each nightly note catch-up

[Timer]
OnCalendar=*-*-* 23:50:00
OnCalendar=*-*-* 01:50:00
Persistent=true

[Install]
WantedBy=timers.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now "$UNIT.timer"
}

case "${1:-}" in
    --install) [ $# -eq 2 ] || usage; install_timer "$2" ;;
    --remove)
        systemctl --user disable --now "$UNIT.timer" 2>/dev/null || true
        rm -f "${UNIT_DIR:?}/share-transcripts.service" "${UNIT_DIR:?}/share-transcripts.timer"
        systemctl --user daemon-reload ;;
    ""|-*) usage ;;
    *) copy "$1" ;;
esac
