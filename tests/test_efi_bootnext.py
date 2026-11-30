import os
from pathlib import Path
import subprocess
import tempfile
import unittest


REPO = Path(__file__).parents[1]
HELPER = REPO / "efi-bootnext/usr/local/bin/efi-bootnext-windows"
REBOOT = REPO / "hyprland/.config/hypr/scripts/reboot-to-windows.sh"
FIXED_PATH = "PATH=/usr/bin:/usr/sbin:/bin\n"

ENTRIES = (
    "BootCurrent: 0001\n"
    "Timeout: 1 seconds\n"
    "BootOrder: 0001,0003\n"
    "Boot0001* UEFI OS\tHD(1,GPT,85bd)/\\EFI\\BOOT\\BOOTX64.EFI\n"
    "Boot0002* Windows Boot Manager Recovery\tHD(2,GPT,aaaa)\n"
    "Boot0003* Windows Boot Manager\tHD(1,GPT,7967)/\\EFI\\MICROSOFT\\BOOT\\BOOTMGFW.EFI\n"
)

FAKE_EFIBOOTMGR = """#!/bin/bash
if [[ "${1:-}" == "--delete-bootnext" ]]; then
    rm -f "$TEST_STATE"
    exit 0
fi
if [[ "${1:-}" == "--bootnext" ]]; then
    [[ "$TEST_IGNORE_BOOTNEXT" == "1" ]] || printf '%s' "$2" > "$TEST_STATE"
    exit 0
fi
[[ -s "$TEST_STATE" ]] && printf 'BootNext: %s\\n' "$(cat "$TEST_STATE")"
cat "$TEST_ENTRIES"
"""


def executable(path, text):
    path.write_text(text)
    path.chmod(0o755)


class EfiBootnextHelperTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        executable(fake_bin / "efibootmgr", FAKE_EFIBOOTMGR)
        self.log = self.root / "calls"
        executable(fake_bin / "systemctl", '#!/bin/bash\necho "systemctl $*" >> "$TEST_LOG"\n[[ "$TEST_REBOOT_FAIL" != "1" ]]\n')
        source = HELPER.read_text()
        self.assertIn(FIXED_PATH, source)
        self.helper = self.root / "efi-bootnext-windows"
        executable(self.helper, source.replace(FIXED_PATH, f"PATH={fake_bin}:/usr/bin:/bin\n"))
        self.entries = self.root / "entries"
        self.entries.write_text(ENTRIES)
        self.state = self.root / "bootnext"
        self.env = dict(os.environ, TEST_ENTRIES=str(self.entries), TEST_STATE=str(self.state),
                        TEST_IGNORE_BOOTNEXT="0", TEST_LOG=str(self.log), TEST_REBOOT_FAIL="0")

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def run_helper(self, *args):
        return subprocess.run([str(self.helper), *args], env=self.env, capture_output=True, text=True)

    def test_print_finds_exact_label_only(self):
        result = self.run_helper("--print")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "0003\n")
        self.assertFalse(self.state.exists())

    def test_sets_bootnext_to_windows_entry_then_reboots(self):
        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state.read_text(), "0003")
        self.assertEqual(self.calls(), ["systemctl reboot"])

    def test_failed_reboot_deletes_bootnext(self):
        self.env["TEST_REBOOT_FAIL"] = "1"
        self.assertEqual(self.run_helper().returncode, 3)
        self.assertFalse(self.state.exists())

    def test_print_does_not_reboot(self):
        self.run_helper("--print")
        self.assertEqual(self.calls(), [])

    def test_missing_entry_exits_1_without_touching_bootnext(self):
        self.entries.write_text("BootCurrent: 0001\nBoot0001* UEFI OS\tHD(1)\n")
        for args in ((), ("--print",)):
            self.assertEqual(self.run_helper(*args).returncode, 1)
        self.assertFalse(self.state.exists())

    def test_ignored_bootnext_exits_2(self):
        self.env["TEST_IGNORE_BOOTNEXT"] = "1"
        self.assertEqual(self.run_helper().returncode, 2)
        self.assertEqual(self.calls(), [])

    def test_caller_path_cannot_shadow_efibootmgr(self):
        evil = self.root / "evil"
        evil.mkdir()
        marker = self.root / "pwned"
        executable(evil / "efibootmgr", f"#!/bin/bash\ntouch {marker}\n")
        self.env["PATH"] = f"{evil}:{os.environ['PATH']}"
        self.assertEqual(self.run_helper("--print").stdout, "0003\n")
        self.assertFalse(marker.exists())


class RebootToWindowsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        fake_bin = root / "bin"
        fake_bin.mkdir()
        self.log = root / "calls"
        recorder = '#!/bin/bash\nprintf "%s %s\\n" "$(basename "$0")" "$*" >> "$TEST_LOG"\n'
        executable(fake_bin / "sudo", recorder + 'echo "sudo: a password is required" >&2\n[[ "$TEST_SUDO_FAIL" != "1" ]]\n')
        executable(fake_bin / "notify-send", recorder)
        self.env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}", TEST_LOG=str(self.log),
                        TEST_SUDO_FAIL="0")

    def run_script(self):
        result = subprocess.run([str(REBOOT)], env=self.env, capture_output=True, text=True)
        return result.returncode, self.log.read_text().splitlines()

    def test_runs_helper_without_password(self):
        code, calls = self.run_script()
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["sudo -n /usr/local/bin/efi-bootnext-windows"])

    def test_helper_failure_notifies_and_does_not_reboot(self):
        self.env["TEST_SUDO_FAIL"] = "1"
        code, calls = self.run_script()
        self.assertEqual(code, 1)
        self.assertTrue(calls[-1].startswith("notify-send -u critical Reboot to Windows failed sudo: a password"))


if __name__ == "__main__":
    unittest.main()
