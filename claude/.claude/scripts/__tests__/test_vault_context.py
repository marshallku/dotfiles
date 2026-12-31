"""vault-context.sh lists the notes about the session's repository and stays silent when it cannot;
share-transcripts.sh copies typed sessions only."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


CLAUDE = Path(__file__).resolve().parents[2]
HITS = [
    {"path": "conflicts/topics/repos/app-b9c6", "summary": "stale copy"},
    {"path": "daily/2026-12-01"}, {"path": "daily/2026-12-30"}, {"path": "logs/2026-12-29"}, {"path": "daily/2026-12-28"},
    {"path": "sources/sessions/app/x"},
    {"path": "topics/pitfalls/ci", "summary": "mentions app"},
    {"path": "topics/repos/app", "summary": "What app is\nand why"},
]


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

    def script(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return path


class VaultContextTests(Case):
    def setUp(self):
        super().setUp()
        repo = self.root / "app"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "--no-verify", "-m", "init"], check=True)
        self.worktree = self.root / "app-wt-feature"
        subprocess.run([*git, "worktree", "add", "-q", str(self.worktree)], check=True, capture_output=True)
        (self.root / "hits.json").write_text(json.dumps(HITS))
        self.script("leverctl", f'[ "$1 $2" = "search app" ] || exit 1\ncat "{self.root}/hits.json"\n')

    def run_hook(self, source="startup", **env):
        result = subprocess.run(["bash", str(CLAUDE / "hooks/vault-context.sh")], text=True, capture_output=True,
                                input=json.dumps({"source": source, "cwd": str(self.worktree)}), env={**self.env, **env})
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_a_worktree_session_gets_its_repositorys_notes_then_the_newest_days(self):
        context = self.run_hook()["hookSpecificOutput"]["additionalContext"]
        listed = [line for line in context.split("\n") if line.startswith("- ")]
        self.assertEqual(listed, ["- `topics/repos/app`: What app is and why", "- `topics/pitfalls/ci`: mentions app",
                                  "- `daily/2026-12-30`", "- `logs/2026-12-29`", "- `daily/2026-12-28`"])

    def test_nothing_is_added_when_there_is_no_use_or_no_answer(self):
        self.assertEqual(self.run_hook(source="resume"), {})
        self.assertEqual(self.run_hook(CLAUDE_CODE_ENTRYPOINT="sdk-cli"), {})
        for answer in ("echo 'cannot reach Lever' >&2; exit 1\n", "echo '[]'\n", "echo not json\n"):
            self.script("leverctl", answer)
            self.assertEqual(self.run_hook(), {}, answer)


@unittest.skipUnless(shutil.which("rsync"), "rsync is required")
class ShareTranscriptsTests(Case):
    def session(self, name, entrypoint):
        path = self.home / ".claude/projects/-w-app" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "user", "cwd": "/w/app", "entrypoint": entrypoint,
                                    "message": {"role": "user", "content": "fix the login"}}) + "\n")
        return path

    def test_only_typed_sessions_arrive_private_and_the_remote_folder_keeps_its_mode(self):
        typed = self.session("typed", "cli")
        typed.chmod(0o644)
        self.session("automated", "sdk-cli")
        remote = self.root / "remote"
        (remote / ".claude").mkdir(parents=True)
        (remote / ".claude").chmod(0o700)
        ssh = self.script("fake-ssh", f'shift\ncd "{remote}" && exec sh -c "$*"\n')
        result = subprocess.run(["bash", str(CLAUDE / "scripts/share-transcripts.sh"), "elsewhere"], text=True,
                                capture_output=True, env={**self.env, "SHARE_TRANSCRIPTS_SSH": str(ssh)})
        self.assertEqual(result.returncode, 0, result.stderr)
        arrived = [p.relative_to(remote) for p in remote.rglob("*.jsonl")]
        self.assertEqual(arrived, [typed.relative_to(self.home)])
        self.assertEqual((remote / arrived[0]).read_text(), typed.read_text())
        self.assertEqual((remote / arrived[0]).stat().st_mode & 0o777, 0o600)
        self.assertEqual((remote / ".claude").stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
