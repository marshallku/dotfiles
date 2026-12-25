"""env-guard.sh relays `sv hook` and fails closed around it.

What counts as printing a secret is tested in the sv repository; here `sv` is a stub, because
the contract is what the hook does when sv answers, breaks or is missing.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


HOOKS = Path(__file__).resolve().parents[2] / "hooks"
INSTALL = "curl -LsSf https://github.com/marshallku/sv/releases/latest/download/sv-installer.sh | sh"
TOOLS = ("bash", "cat", "date", "dirname", "grep", "jq", "mkdir")
DENIAL = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                 "permissionDecisionReason": "from sv"}}


class EnvGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        (self.home / ".claude/state").mkdir(parents=True)
        # Only the tools the hook needs, so an sv installed on this machine is not found.
        self.bin = self.home / "bin"
        self.bin.mkdir()
        for tool in TOOLS:
            (self.bin / tool).symlink_to(shutil.which(tool))

    def install_sv(self, body):
        sv = self.home / ".cargo/bin/sv"
        sv.parent.mkdir(parents=True, exist_ok=True)
        sv.write_text(f"#!/bin/sh\n{body}\n")
        sv.chmod(0o755)

    def run_hook(self, command):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}}
        result = subprocess.run([str(self.bin / "bash"), str(HOOKS / "env-guard.sh")], input=json.dumps(payload),
                                text=True, capture_output=True, env={"HOME": str(self.home), "PATH": str(self.bin)})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return json.loads(result.stdout)

    def test_relays_the_answer(self):
        # The stub answers from its input, so this also fails when the payload is not passed on.
        self.install_sv(f"if grep -q marker; then echo '{json.dumps(DENIAL)}'; else echo '{{}}'; fi")
        self.assertEqual(self.run_hook("marker"), DENIAL)
        self.assertEqual(self.run_hook("ls"), {})

    def test_a_broken_sv_denies(self):
        partial = json.dumps({"hookSpecificOutput": {"permissionDecision": "deny"}})
        for body in ("exit 2", "echo '{}'; exit 1", "echo nonsense", "true", "echo '{\"other\": 1}'",
                     f"echo '{partial}'"):
            self.install_sv(body)
            output = self.run_hook("ls")["hookSpecificOutput"]
            self.assertEqual((output["hookEventName"], output["permissionDecision"]), ("PreToolUse", "deny"), body)
            self.assertIn("could not be judged", output["permissionDecisionReason"], body)

    def test_a_missing_sv_denies_only_what_looks_like_a_dump(self):
        for command in ("env", "env | sort", "cd x && printenv", "cat .env", "cat ~/.secrets", "export -p"):
            output = self.run_hook(command)
            self.assertIn("sv-installer.sh", output["hookSpecificOutput"]["permissionDecisionReason"], command)
        for command in (INSTALL, "ls", "env A=1 make"):
            self.assertEqual(self.run_hook(command), {}, command)


if __name__ == "__main__":
    unittest.main()
