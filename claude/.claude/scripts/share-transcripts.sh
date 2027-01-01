#!/usr/bin/env bash
# share-transcripts.sh — copy this machine's recent Claude Code and Codex sessions to the machine
# that runs the nightly note catch-up, which reads only its own disk.
#
#   share-transcripts.sh HOST             copy once (ssh, no password prompt)
#   share-transcripts.sh --install HOST   systemd user timer at 23:50 and 01:50
#   share-transcripts.sh --remove         remove the timer
#
# The copy is `leverctl transcript share` (Lever newer than 1.0.75): only sessions a person typed in,
# from the last 2 days, to the same paths under the remote home.

set -euo pipefail

. "$(dirname "$0")/../hooks/_lib.sh"

UNIT=share-transcripts
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

usage() { echo "usage: $0 HOST | --install HOST | --remove" >&2; exit 2; }

copy() {
    local host="$1" leverctl said status=0 reason
    if leverctl=$(find_leverctl); then
        said=$("$leverctl" transcript share "$host" 2>&1) || status=$?
    else
        status=127
    fi
    case "$status" in
        0)
            hook_event "$UNIT" copied sessions="$(printf '%s\n' "$said" | sed -n 's/^\([0-9][0-9]*\) sessions are on .*/\1/p')"
            printf '%s\n' "$said"
            return 0 ;;
        127) reason=no_leverctl said="leverctl not found: install Lever" ;;
        *)
            reason=share
            # An older leverctl answers with its whole usage.
            if [[ "$said" == *'unknown command "transcript"'* ]]; then
                reason=leverctl_too_old said="$leverctl has no transcript command: update Lever (newer than 1.0.75)"
            fi ;;
    esac
    hook_event "$UNIT" error reason="$reason"
    printf '[%s] nothing was copied to %s: %s\n' "$UNIT" "$host" "$said" >&2
    return 1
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
