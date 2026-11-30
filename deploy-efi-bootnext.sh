#!/bin/bash
# Installs the root-owned BootNext helper and its NOPASSWD sudoers rule used by the
# power menu's "Windows" action. Re-run after changing either file.
set -euo pipefail

src="$(dirname "$(readlink -f "$0")")/efi-bootnext"
rule="$src/etc/sudoers.d/efi-bootnext-windows"

visudo -cf "$rule"
sudo install -o root -g root -m 0755 "$src/usr/local/bin/efi-bootnext-windows" /usr/local/bin/efi-bootnext-windows
sudo install -o root -g root -m 0440 "$rule" /etc/sudoers.d/efi-bootnext-windows
sudo visudo -c
echo "✓ efi-bootnext-windows deployed"
