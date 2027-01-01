"""verify.py receipts against real Git repositories, and the hook that keeps a piped test run's status."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CLAUDE = Path(__file__).resolve().parents[2]
VERIFY = CLAUDE / "scripts/verify.py"
PASS, FAIL = [sys.executable, "-c", "pass"], [sys.executable, "-c", "raise SystemExit(3)"]


class Isolated(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name))
        (self.root / "home/.claude/state").mkdir(parents=True)
        self.env = {**os.environ, "HOME": str(self.root / "home"), "GIT_CONFIG_GLOBAL": os.devnull}
        self.env.pop("AIDE_TERMINAL_SOCKET", None)  # else a run in a Lever pane writes on its real card


class ReceiptTests(Isolated):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "code.py").write_text("x = 1\n")
        (self.repo / "other.py").write_text("y = 1\n")
        self.git("add", ".")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        (self.repo / "code.py").write_text("x = 2\n")
        self.git("add", "code.py")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def verify(self, *args, cwd=None):
        return subprocess.run([sys.executable, "-I", str(VERIFY), *args], cwd=cwd or self.repo, env=self.env,
                              text=True, capture_output=True)

    def status(self):
        return self.verify("status").returncode

    def test_exit_status_and_failure_lines_survive_the_summary(self):
        noisy = "print('FAILED early_test'); [print('noise', i) for i in range(200)]; raise SystemExit(7)"
        result = self.verify("run", "--tail", "2", "--", sys.executable, "-c", noisy)
        self.assertEqual(result.returncode, 7)
        self.assertIn("FAILED early_test", result.stdout)
        self.assertNotIn("noise 150", result.stdout)
        self.assertEqual(self.verify("run", "--sh", "exit 4 | cat").returncode, 4)
        self.assertEqual(self.verify("run", "--", "no-such-program-here").returncode, 127)

    def test_receipt_covers_only_the_content_it_ran_on(self):
        self.assertEqual(self.status(), 2)
        self.verify("run", "--", *PASS)
        self.assertEqual(self.status(), 0)
        (self.repo / "other.py").write_text("y = 2\n")
        self.assertEqual(self.status(), 0, "an unstaged file is not part of the commit")
        (self.repo / "code.py").write_text("x = 3\n")
        self.git("add", "code.py")
        self.assertEqual(self.status(), 2)

    def test_unstaged_edit_to_a_staged_file_is_not_the_staged_content(self):
        (self.repo / "code.py").write_text("x = 3\n")
        self.verify("run", "--", *PASS)
        self.assertEqual(self.status(), 2)

    def test_newest_run_of_each_check_decides(self):
        flag = self.root / "flag"
        check = [sys.executable, "-c", f"import os; raise SystemExit(0 if os.path.exists({str(flag)!r}) else 1)"]
        self.verify("run", "--", *PASS)
        self.verify("run", "--", *check)
        self.assertEqual(self.status(), 1, "another check's pass must not hide this failure")
        flag.touch()
        self.verify("run", "--", *check)
        self.assertEqual(self.status(), 0)

    def test_content_that_changes_during_the_run_earns_nothing(self):
        result = self.verify("run", "--", sys.executable, "-c", "open('other.py', 'w').write('y = 9')")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.status(), 2)

    def test_a_run_in_another_worktree_covers_the_same_content(self):
        linked = self.root / "linked"
        self.git("worktree", "add", "-q", str(linked))
        linked.joinpath("code.py").write_text("x = 2\n")
        self.verify("run", "--", *FAIL, cwd=linked)
        self.assertEqual(self.status(), 1)


    def evidence(self):
        """What verify.py recorded on the pane's card so far, as `name result`, and the last call's words."""
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []
        return [f"{c[3]} {c[5]}" for c in calls], calls[-1] if calls else None

    def in_pane(self, shown):
        """A leverctl that shows `shown` as the pane's card and keeps the evidence it is given in it."""
        self.calls, card = self.root / "evidence", self.root / "card.json"
        card.write_text(json.dumps(shown))
        leverctl = self.root / "leverctl"
        leverctl.write_text(f"""#!{sys.executable}
import json, sys
args, card = sys.argv[1:], json.load(open({str(card)!r}))
if args[:2] == ["board", "show"]:
    print(json.dumps(card))
elif args[:2] == ["board", "evidence"]:
    open({str(self.calls)!r}, "a").write(json.dumps(args) + "\\n")
    check = {{"name": args[3], "result": args[5], "at": args[7], "time": "2026-12-01T00:00Z"}}
    card["evidence"] = [have for have in card["evidence"] if have["name"] != args[3]] + [check]
    json.dump(card, open({str(card)!r}, "w"))
""")
        leverctl.chmod(0o755)
        self.env.update(PATH=f"{self.root}:{os.environ['PATH']}", AIDE_TERMINAL_SOCKET=str(self.root / "sock"))

    def test_card_keeps_one_result_per_check_name_and_no_argument(self):
        self.in_pane({"card": "k7f2q", "evidence": []})
        (self.repo / "sub").mkdir()
        check = self.repo / "sub/check.sh"
        check.write_text('exit "$1"\n')
        (self.repo / "sub/other.sh").write_text("true\n")
        runs = (
            (["--", "bash", "sub/check.sh", "0"], "check.sh … pass"),
            (["--", "bash", "sub/check.sh", "0"], None),  # nothing new to write
            (["--sh", "cd sub && TOKEN=hunter2 bash check.sh 3"], "check.sh … fail"),
            (["--", "bash", "sub/check.sh", "0"], None),  # the other command of that name still fails
            (["--", "no-such-program-here"], None),
            (["--", "bash", "-c", "echo 1 >> sub/new"], None),  # the content changed under it
            (["--", "bash", "sub/check.sh", "0"], "check.sh … pass"),
            (["--sh", "KEYS=(hunter2); true"], "check … pass"),
            (["--sh", "cd sub >/dev/null && env -u HOME bash other.sh"], "other.sh pass"),
        )
        expected = []
        for args, recorded in runs:
            with self.subTest(args):
                self.verify("run", *args)
                expected += [recorded] if recorded else []
                self.assertEqual(self.evidence()[0], expected)
        last = self.evidence()[1]
        self.assertEqual(last[:3] + last[4:5] + last[6:7], ["board", "evidence", "--name", "--result", "--at"])
        self.assertRegex(last[7], "^[0-9a-f]{40}$")
        self.assertNotIn("hunter2", self.calls.read_text())

    def test_a_leverctl_that_cannot_record_leaves_the_check_as_it_was(self):
        self.in_pane({"card": "k7f2q"})
        self.assertEqual(self.verify("run", "--", *FAIL).returncode, 3)
        self.assertEqual(self.evidence()[0], [])


class LeverStatusTests(Isolated):
    def setUp(self):
        super().setUp()
        self.calls = self.root / "calls"
        leverctl = self.root / "leverctl"
        leverctl.write_text(f'#!/bin/sh\nprintf "%s|" "$@" > "{self.calls}"\n')
        leverctl.chmod(0o755)
        self.env["PATH"] = f"{self.root}:{self.env['PATH']}"

    def record(self, name, **fields):
        path = self.root / "home/.claude/state" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(fields))

    def review(self, name, started, **fields):
        self.record(f"codex-live/{name}-{started}.status.json", thread_key=f"review-{name}", started_at=started,
                    cwd=str(self.root / name), **fields)

    def push(self):
        subprocess.run([sys.executable, "-I", str(CLAUDE / "scripts/lever-status.py"), "push"], env=self.env, check=True)
        return self.calls.read_text().split("|")

    def test_item_sums_what_waits_and_clears_when_nothing_does(self):
        for name in ("app", "web", "gone-quiet"):
            (self.root / name).mkdir()
        self.review("app", "2026-12-01T00:00:00Z", state="done", verdict="REVISE")
        self.review("app", "2026-12-01T01:00:00Z", state="running", pid=os.getpid())
        self.review("web", "2026-12-01T00:00:00Z", state="done", verdict="REVISE")
        self.review("gone-quiet", "2026-12-01T00:00:00Z", state="running", pid=2 ** 22 + 1)
        self.review("removed-worktree", "2026-12-01T00:00:00Z", state="done", verdict="REVISE")
        for ended, status in ((1, 1), (2, 0)):
            self.record(f"verify/k/{ended}.json", repo=str(self.root / "app"), cwd=".", command="fixed", ended=ended, exit=status)
        self.record("verify/k/3.json", repo=str(self.root / "web"), cwd=".", command="broken", ended=3, exit=1)
        call = self.push()
        self.assertEqual(call[:4], ["status-item", "set", "harness", "⟳1 ↩1 ✗1"])
        self.assertEqual(call[5], "reviewing: app · to revise: web · checks failing: web")

        self.review("app", "2026-12-01T02:00:00Z", state="done", verdict="APPROVED")
        self.review("web", "2026-12-01T02:00:00Z", state="done", verdict="APPROVED")
        self.record("verify/k/4.json", repo=str(self.root / "web"), cwd=".", command="broken", ended=4, exit=0)
        self.assertEqual(self.push()[:3], ["status-item", "clear", "harness"])


class PipefailHookTests(Isolated):
    def hook(self, command):
        result = subprocess.run(["bash", str(CLAUDE / "hooks/test-pipefail.sh")], text=True, capture_output=True,
                                input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command, "timeout": 5}}),
                                env=self.env, cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout).get("hookSpecificOutput", {})

    def test_piped_failure_is_no_longer_a_success(self):
        script = self.root / "test.sh"
        script.write_text("echo 'it broke'; exit 5\n")
        command = f"bash {script} 2>&1 | tail -1"
        self.assertEqual(subprocess.run(["bash", "-c", command], capture_output=True).returncode, 0)
        updated = self.hook(command)["updatedInput"]
        self.assertEqual(updated["timeout"], 5, "the rest of the call is kept")
        self.assertEqual(subprocess.run(["bash", "-c", updated["command"]], capture_output=True).returncode, 5)

    def test_which_commands_are_rewritten(self):
        rewritten = ("cargo test -p x 2>&1 | tail -5", "cargo test \\\n | tail -3", "pnpm run test:unit | cat",
                     "cd a && RUST_LOG=x timeout 60 cargo test | grep -E '^test'", "x=$(go test ./... | tail -1)",
                     "python3 -m unittest discover | tail", "bash ios/scripts/e2e.sh build | tail -3; echo $?")
        early = ("cargo test | head -5", "cargo test | grep -m1 FAILED", "cargo test | tail; git log | head -1")
        untouched = ("grep -n test foo.sh | tail", "cat e2e.sh | sort", "echo 'cargo test | tail'", "cargo test; ls | tail",
                     "ssh h 'cargo test | tail'", "set -o pipefail; cargo test | tail", "cargo test || true",
                     "cat > f <<'E'\ncargo test | tail\nE", "echo \"unbalanced | cargo test | tail")
        for command in rewritten:
            with self.subTest(command):
                self.assertIn("updatedInput", self.hook(command))
        for command in early:
            with self.subTest(command):
                out = self.hook(command)
                self.assertNotIn("updatedInput", out)
                self.assertIn("verify.py", out["additionalContext"])
        for command in untouched:
            with self.subTest(command):
                self.assertEqual(self.hook(command), {})


if __name__ == "__main__":
    unittest.main()
