#!/usr/bin/env bash
# Reboots into Windows for one boot only (UEFI BootNext); the boot after that is the default again.
# Needs deploy-efi-bootnext.sh to have installed the helper and its sudoers rule.
set -uo pipefail

readonly HELPER=/usr/local/bin/efi-bootnext-windows

if ! err="$(sudo -n "$HELPER" 2>&1)"; then
    notify-send -u critical "Reboot to Windows failed" "${err:-sudo -n $HELPER failed}"
    exit 1
fi
