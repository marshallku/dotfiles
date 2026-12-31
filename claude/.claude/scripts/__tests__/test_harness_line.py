#!/usr/bin/env python3
"""harness-line.py as a status line runs it: a process with a made-up ~/.claude/state in a temp home."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
ADDON = SCRIPTS / "harness-line.py"
MINE, OTHER = "session-one", "session-two"


def stamp(seconds_ago, layout="%Y-%m-%dT%H:%M:%SZ"):
    return time.strftime(layout, time.gmtime(time.time() - seconds_ago))


def key_of(session, repo="aaaaaaaaaaaa"):
    return f"review-{repo}-{hashlib.md5(session.encode()).hexdigest()}"


class HarnessLine(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="harness-line-")).resolve()
        self.addCleanup(shutil.rmtree, self.temp)
        self.home, self.repo = self.temp / "home", self.temp / "repo"
        self.live = self.home / ".claude/state/codex-live"
        self.live.mkdir(parents=True)
        self.repo.mkdir()
        self.bin = self.temp / "bin"
        self.bin.mkdir()
        self.opened = self.temp / "opened"
        for name in ("open", "xdg-open"):
            opener = self.bin / name
            opener.write_text(f'#!/bin/sh\nfor last; do :; done\nprintf %s "$last" > "{self.opened}"\n')
            opener.chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}", "LANG": "C.UTF-8",
                    "PYTHONUTF8": "1", "GIT_CONFIG_NOSYSTEM": "1"}

    def install_verify(self):
        hooks = SCRIPTS.parent / "hooks"
        for source in (SCRIPTS / "verify.py", hooks / "_lib.sh", hooks / "_review-state.sh"):
            target = self.home / ".claude" / source.relative_to(SCRIPTS.parent)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, target)

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       check=True, capture_output=True, env=self.env)

    def run_file(self, key, started=300, pid=1, **fields):
        base = f"{key}-{stamp(started, '%Y%m%dT%H%M%SZ')}-{pid}"
        run = {"state": "done", "thread_key": key, "round": 1, "pid": pid, "started_at": stamp(started),
               "ended_at": stamp(max(0, started - 60)), "cwd": str(self.repo), "session": None,
               "sandbox": "read-only", "events": str(self.live / f"{base}.jsonl"), "exit": 0, "verdict": "REVISE"}
        (self.live / f"{base}.status.json").write_text(json.dumps({**run, **fields}))
        return self.live / f"{base}.jsonl"

    def call(self, *args, session=MINE):
        return subprocess.run([sys.executable, "-I", str(ADDON), *args, "--session", session, "--dir", str(self.repo)],
                              capture_output=True, text=True, env=self.env, timeout=30)

    def line(self, session=MINE):
        result = self.call("line", session=session)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return result.stdout.strip()

    def checks_line(self):
        deadline = time.time() + 15
        while not (text := self.line()) and time.time() < deadline:
            time.sleep(0.2)
        return text

    def test_no_files_no_line(self):
        self.assertEqual(self.line(), "")
        shutil.rmtree(self.home)
        self.assertEqual(self.line(), "")

    def test_what_a_run_says(self):
        cases = (
            ({"round": 2}, "codex r2 · REVISE · 4m"),
            ({"verdict": "APPROVED"}, "codex r1 · APPROVED · 4m"),
            ({"verdict": None, "exit": 2}, "codex r1 · failed · 4m"),
            ({"verdict": "\x1b[31mrm"}, "codex r1 · ended · 4m"),
            ({"round": None}, "codex · REVISE · 4m"),
        )
        for fields, expected in cases:
            with self.subTest(expected):
                self.run_file(key_of(MINE), **fields)
                self.assertEqual(self.line(), expected)

    def test_a_broken_file_leaves_the_others(self):
        self.run_file(key_of(MINE), started=400, verdict="APPROVED")
        for number, content in enumerate(("{", "[]", "")):
            (self.live / f"{key_of(MINE)}-{stamp(60, '%Y%m%dT%H%M%SZ')}-{number + 2}.status.json").write_text(content)
        self.run_file("named-by-hand", started=60, cwd=42)
        self.assertEqual(self.line(), "codex r1 · APPROVED · 5m")

    def test_only_the_agents_own_reviews(self):
        self.run_file(key_of(OTHER), session=OTHER)
        self.run_file(key_of(OTHER, "bbbbbbbbbbbb"))
        self.run_file("plan-topic", session=OTHER)
        self.assertEqual(self.line(), "")
        self.assertEqual(self.line(session=""), "")
        self.run_file(key_of("manual"))
        self.run_file("named-by-hand")
        self.assertEqual(self.line(), "", "same folder, but no session named")
        self.run_file(key_of("manual"), session=MINE, verdict="APPROVED")
        self.assertEqual(self.line(), "codex r1 · APPROVED · 4m")
        self.run_file(key_of(MINE), started=200, round=3, cwd=str(self.temp))
        self.run_file("plan-topic", started=60, session=MINE, verdict="APPROVED")
        self.assertEqual(self.line(), "codex r3 · REVISE · 2m", "a newer plan does not hide the review")

    def test_the_newest_run_of_a_thread_wins(self):
        self.run_file(key_of(MINE), started=900, round=1)
        self.run_file(key_of(MINE), started=300, round=2, verdict="APPROVED")
        self.run_file(key_of(MINE), started=7 * 3600, round=9)
        self.assertEqual(self.line(), "codex r2 · APPROVED · 4m")

    def test_running_needs_the_run_s_own_process(self):
        running = {"state": "running", "ended_at": None, "exit": None, "verdict": None}
        ended = subprocess.Popen(["true"])
        ended.wait()
        self.run_file(key_of(MINE), started=300, pid=ended.pid, **running)
        self.assertEqual(self.line(), "codex r1 · ended · 5m")
        young = subprocess.Popen(["sleep", "60"])
        self.addCleanup(young.wait)
        self.addCleanup(young.kill)
        self.run_file(key_of(MINE), started=240, pid=young.pid, **running)
        self.assertEqual(self.line(), "codex r1 · ended · 4m", "a pid taken over by a later process")
        self.run_file(key_of(MINE), started=1, pid=young.pid, **running)
        self.assertEqual(self.line(), "codex r1 · running · now")

    def test_checks_follow_the_staged_content(self):
        self.install_verify()
        self.git("init", "-q")
        (self.repo / "a.txt").write_text("one\n")
        self.git("add", "a.txt")
        self.git("commit", "-qm", "one")
        (self.repo / "a.txt").write_text("two\n")
        self.git("add", "a.txt")
        verify = [sys.executable, "-I", "-B", str(self.home / ".claude/scripts/verify.py"), "run", "--"]
        subprocess.run([*verify, "true"], cwd=self.repo, env=self.env, capture_output=True, check=True)
        self.assertEqual(self.checks_line(), "✓ 1 check · now")
        failed = subprocess.run([*verify, "sh", "-c", "echo broken; exit 3"], cwd=self.repo, env=self.env,
                                capture_output=True)
        self.assertEqual(failed.returncode, 3)
        self.assertEqual(self.checks_line(), "✗ 1 of 2 checks · now")
        self.assertEqual(self.call("open", "checks").returncode, 0)
        self.assertEqual(Path(self.opened.read_text()).read_text(), "broken\n")
        (self.repo / "a.txt").write_text("three\n")
        self.git("add", "a.txt")
        time.sleep(1.5)
        self.assertEqual(self.line(), "", "an answer about other content")
        time.sleep(1.5)
        self.assertEqual(self.line(), "", "nothing covers the new content")

    def test_checks_before_the_first_commit(self):
        self.install_verify()
        self.git("init", "-q")
        (self.repo / "a.txt").write_text("one\n")
        self.git("add", "a.txt")
        subprocess.run([sys.executable, "-I", "-B", str(self.home / ".claude/scripts/verify.py"), "run", "--", "true"],
                       cwd=self.repo, env=self.env, capture_output=True, check=True)
        self.assertEqual(self.checks_line(), "✓ 1 check · now")

    def test_card_carries_the_review_and_the_checks(self):
        """Lever answers which card it is only inside the pane, and takes at most 40 characters a state."""
        self.install_verify()
        self.git("init", "-q")
        (self.repo / "a").write_text("1")
        self.git("add", "a")
        calls = self.temp / "calls"
        leverctl = self.bin / "leverctl"
        leverctl.write_text(f"""#!/bin/sh
case "$2" in
show) echo '{{"card": "k7f2q"}}' ;;
*) (IFS='|'; echo "$*") >> "{calls}" ;;
esac
""")
        leverctl.chmod(0o755)
        self.env["AIDE_TERMINAL_SOCKET"] = str(self.temp / "terminal.sock")

        def sent():
            calls.unlink(missing_ok=True)
            self.assertEqual(self.call("card").returncode, 0)
            deadline = time.time() + 15
            while time.time() < deadline and (not calls.exists() or calls.read_text().count("\n") < 2):
                time.sleep(0.1)
            return calls.read_text().splitlines()

        self.assertEqual(sent(), ["board|status|k7f2q|--key|review|--clear", "board|status|k7f2q|--key|checks|--clear"])
        self.run_file(key_of(MINE), round=2)
        verify = [sys.executable, "-I", str(self.home / ".claude/scripts/verify.py"), "run", "--", "true"]
        subprocess.run(verify, cwd=self.repo, env=self.env, check=True, capture_output=True)
        self.assertEqual(sent(), [
            "board|status|k7f2q|--key|review|--text|codex r2 · REVISE|--ttl|21600s|--tone|bad",
            "board|status|k7f2q|--key|checks|--text|✓ 1 check|--ttl|21600s|--tone|ok"])

    def test_open_review_gives_the_last_message_as_plain_text(self):
        events = self.run_file(key_of(MINE))
        said = [{"type": "item.completed", "item": {"type": "agent_message", "text": text}}
                for text in ("looking", "Finding\x1b]52;c;eA==\x07 one\nVERDICT: REVISE")]
        events.write_text("".join(json.dumps(event) + "\n" for event in said) + "cut off {\n")
        self.assertEqual(self.call("open", "review").returncode, 0)
        shown = Path(self.opened.read_text())
        self.assertEqual(shown.read_text(), "Finding]52;c;eA== one\nVERDICT: REVISE")
        self.assertEqual(shown.stat().st_mode & 0o777, 0o600)

    def test_open_refuses_a_file_outside_the_state_folder(self):
        secret = self.temp / "outside.jsonl"
        secret.write_text(json.dumps({"item": {"type": "agent_message", "text": "secret"}}) + "\n")
        link = self.live / "link.jsonl"
        link.symlink_to(secret)
        for path in (secret, link, self.live / "../../../../outside.jsonl"):
            with self.subTest(path.name):
                self.run_file(key_of(MINE), events=str(path))
                self.assertEqual(self.call("open", "review").returncode, 1)
                self.assertFalse(self.opened.exists())


if __name__ == "__main__":
    unittest.main()
