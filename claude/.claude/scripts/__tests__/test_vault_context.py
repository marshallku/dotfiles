"""vault-context.sh lists the notes about the session's repository where Lever does not, and stays silent when it
cannot; share-transcripts.sh says in one line when nothing was copied."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


CLAUDE = Path(__file__).resolve().parents[2]
ANSWER = {"repo": "app", "notes": [
    {"path": "topics/repos/app", "title": "app", "summary": "What app is\nand why", "why": "named"},
    {"path": "daily/2026-12-30", "title": "2026-12-30", "summary": "", "why": "search"}]}
TOO_OLD = 'echo "leverctl: unknown command \\"$1\\"" >&2; echo "usage: leverctl [--vault DIR]" >&2; exit 2\n'


class Case(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name))
        self.home = self.root / "home"
        (self.home / ".claude/state").mkdir(parents=True)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "CLAUDE_CODE_ENTRYPOINT": "cli"}
        for name in ("AIDE_AGENT_CONTEXT", "LEVER_AGENT_CONTEXT"):
            self.env.pop(name, None)

    def script(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return path


class VaultContextTests(Case):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "app"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.root / "answer.json").write_text(json.dumps(ANSWER))
        self.script("leverctl", f'[ "$*" = "repo-notes --at-start --json --dir {self.repo}" ] || exit 1\n'
                                f'cat "{self.root}/answer.json"\n')

    def run_hook(self, source="startup", **env):
        result = subprocess.run(["bash", str(CLAUDE / "hooks/vault-context.sh")], text=True, capture_output=True,
                                input=json.dumps({"source": source, "cwd": str(self.repo)}), env={**self.env, **env})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return json.loads(result.stdout)

    def test_a_session_lever_tells_nothing_gets_the_notes_in_order(self):
        for env in ({}, {"AIDE_AGENT_CONTEXT": "off: the setting is off"}):
            context = self.run_hook(**env)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("## Notes about app ", context)
            self.assertEqual([line for line in context.split("\n") if line.startswith("- ")],
                             ["- `topics/repos/app`: What app is and why", "- `daily/2026-12-30`"])

    def test_nothing_is_added_when_there_is_no_use_or_no_answer(self):
        self.assertEqual(self.run_hook(source="resume"), {})
        self.assertEqual(self.run_hook(CLAUDE_CODE_ENTRYPOINT="sdk-cli"), {})
        self.assertEqual(self.run_hook(AIDE_AGENT_CONTEXT="on"), {}, "Lever lists them itself")
        for answer in (TOO_OLD, "exit 0\n", "echo not json\n"):
            self.script("leverctl", answer)
            self.assertEqual(self.run_hook(), {}, answer)


class ShareTranscriptsTests(Case):
    def test_a_copy_that_did_not_happen_fails_with_one_line(self):
        cases = (
            ('[ "$*" = "transcript share elsewhere" ] && echo "3 sessions are on elsewhere"\n', 0,
             "3 sessions are on elsewhere"),
            (TOO_OLD, 1, "update Lever"),
            ("echo 'ssh: no route' >&2; exit 1\n", 1, "ssh: no route"),
        )
        for answer, status, said in cases:
            with self.subTest(said):
                self.script("leverctl", answer)
                result = subprocess.run(["bash", str(CLAUDE / "scripts/share-transcripts.sh"), "elsewhere"], text=True,
                                        capture_output=True, env=self.env)
                self.assertEqual(result.returncode, status)
                output = (result.stderr if status else result.stdout).strip()
                self.assertIn(said, output)
                self.assertEqual(len(output.splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
