"""sim-boot-guard: which commands are sent to sim-slim, and which must run untouched."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


HOOKS = Path(__file__).resolve().parents[2] / "hooks"


class SimBootGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        (self.home / ".claude/state").mkdir(parents=True)
        self.sim_slim = self.home / ".local/bin/sim-slim"
        self.sim_slim.parent.mkdir(parents=True)
        self.sim_slim.write_text("#!/bin/sh\n")
        self.sim_slim.chmod(0o755)

    def decision(self, command, hooks=HOOKS):
        result = subprocess.run(["bash", str(hooks / "sim-boot-guard.sh")], text=True, capture_output=True,
                                input=json.dumps({"tool_input": {"command": command}}),
                                env={**os.environ, "HOME": str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout).get("hookSpecificOutput", {}).get("permissionDecision", "allow")

    def test_direct_boots_are_denied(self):
        for command in (
            "xcrun simctl boot ABC", 'cd /x && xcrun simctl boot "$SIM" 2>/dev/null || true', "simctl boot ABC",
            "for d in a b; do xcrun simctl boot $d; done", "xcrun simctl --set testing boot ABC",
            'SIM="$(xcrun simctl create "a b" "iPhone 17")"\nxcrun simctl boot "$SIM"',
            "# don't wait\nxcrun simctl boot ABC", "xcrun simctl \\\n  boot ABC",
            "cat > x <<'EOF'\ntext\nEOF\nxcrun simctl boot ABC", "timeout 60 xcrun simctl boot ABC",
            "until xcrun simctl boot ABC; do sleep 1; done", "if ! xcrun simctl boot ABC; then exit 1; fi",
            "echo 'starting' && xcrun simctl boot ABC",
        ):
            self.assertEqual(self.decision(command), "deny", command)

    def test_everything_else_runs(self):
        for command in (
            "SIM_STOCK=1 xcrun simctl boot ABC", "export SIM_STOCK=1; xcrun simctl boot ABC",
            "xcrun simctl bootstatus ABC", "xcrun simctl list devices booted", "xcrun simctl io booted screenshot x.png",
            "grep -rn 'xcrun simctl boot' scripts", 'rg "simctl boot" .', "bash ios/scripts/e2e.sh # simctl boot",
            "cat > run.sh <<'EOF'\nxcrun simctl boot ABC\nEOF", "~/.local/bin/sim-slim ABC",
            "echo use env xcrun simctl boot ABC", "ssh mac 'cd /x; xcrun simctl boot ABC'",
            '~/save.sh "Add a hook\n\nxcrun simctl boot is denied"',
        ):
            self.assertEqual(self.decision(command), "allow", command)

    def test_without_sim_slim_there_is_no_alternative_to_name(self):
        self.sim_slim.unlink()
        self.assertEqual(self.decision("xcrun simctl boot ABC"), "allow")

    def test_a_missing_classifier_denies(self):
        hooks = self.home / "hooks"
        shutil.copytree(HOOKS, hooks, ignore=shutil.ignore_patterns("_sim_boot.py", "__pycache__"))
        self.assertEqual(self.decision("xcrun simctl boot ABC", hooks=hooks), "deny")


if __name__ == "__main__":
    unittest.main()
