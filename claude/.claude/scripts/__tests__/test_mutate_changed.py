"""mutate_changed.py against throwaway git repos with a temp HOME, so no real file or backup is touched."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "mutate_changed.py"

ADULT_SOURCE = "def is_adult(age):\n    return age >= 18\n"
ADULT_CHECK = (
    "import sys\n"
    "sys.path.insert(0, 'src')\n"
    "from adult import is_adult\n"
    "assert is_adult(30) and not is_adult(5)\n"
)


class MutateChangedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.repo = self.root / "repo"
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.write("README", "x\n")
        self.git("add", "README")
        self.git("commit", "-qm", "init")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True)

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def stage(self, files):
        for path, text in files.items():
            self.write(path, text)
            self.git("add", path)

    def run_script(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=self.repo,
            env={"PATH": os.environ["PATH"], "HOME": str(self.home)},
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_an_untested_boundary_survives_and_the_file_and_index_are_left_as_staged(self):
        self.stage({"src/adult.py": ADULT_SOURCE, "tests/check.py": ADULT_CHECK})
        index_before = self.git("write-tree").stdout

        result = self.run_script("--cmd", "python3 tests/check.py")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("src/adult.py:2 `>= → >`", result.stdout)
        self.assertEqual((self.repo / "src/adult.py").read_text(), ADULT_SOURCE)
        self.assertEqual(self.git("write-tree").stdout, index_before)

    def test_a_boundary_the_tests_pin_is_reported_as_caught_not_surviving(self):
        check = ADULT_CHECK + "assert is_adult(18)\n"
        self.stage({"src/adult.py": ADULT_SOURCE, "tests/check.py": check})

        result = self.run_script("--cmd", "python3 tests/check.py")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Surviving", result.stdout)
        self.assertIn("1 killed", result.stdout)

    def test_a_same_length_mutant_is_not_masked_by_the_baselines_bytecode(self):
        source = "def is_exact(age):\n    return age == 18\n"
        check = "import sys\nsys.path.insert(0, 'src')\nfrom exact import is_exact\nassert is_exact(18)\n"
        self.stage({"src/exact.py": source, "tests/check.py": check})

        result = self.run_script("--cmd", "python3 tests/check.py")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("1 killed", result.stdout)

    def test_an_unchanged_line_between_two_edits_is_not_mutated(self):
        self.stage({"src/rules.py": "a = 1\nkeep = x == y\nc = 1\n"})
        self.git("commit", "-qm", "base")
        self.git("config", "diff.interHunkContext", "1")
        self.stage({"src/rules.py": "a = p == q\nkeep = x == y\nc = r == s\n"})

        result = self.run_script("--dry-run")

        self.assertNotIn("rules.py:2", result.stdout)
        self.assertIn("rules.py:1", result.stdout)
        self.assertIn("rules.py:3", result.stdout)

    def test_a_failing_baseline_measures_nothing(self):
        self.stage({"src/adult.py": ADULT_SOURCE})

        result = self.run_script("--cmd", "exit 3")

        self.assertEqual(result.returncode, 2)
        self.assertIn("did not pass", result.stdout)

    def test_edits_or_staging_during_the_baseline_stop_the_run_without_clobbering(self):
        once = (
            "import pathlib, subprocess, sys\n"
            "flag = pathlib.Path('.ran')\n"
            "if not flag.exists():\n"
            "    flag.touch()\n"
            "    {action}\n"
        )
        cases = {
            "was edited during the run": "pathlib.Path('src/adult.py').write_text(pathlib.Path('src/adult.py')"
                                         ".read_text() + '# saved\\n')",
            "index changed during the run": "pathlib.Path('extra.txt').write_text('x'); "
                                            "subprocess.run(['git', 'add', 'extra.txt'], check=True)",
        }
        for message, action in cases.items():
            with self.subTest(message=message):
                (self.repo / ".ran").unlink(missing_ok=True)
                self.stage({"src/adult.py": ADULT_SOURCE, "tests/once.py": once.format(action=action)})

                result = self.run_script("--cmd", "python3 tests/once.py")

                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(message, result.stderr)
                expected = ADULT_SOURCE + ("# saved\n" if "edited" in message else "")
                self.assertEqual((self.repo / "src/adult.py").read_text(), expected)
                self.git("reset", "-q", "--", "extra.txt")

    def test_a_second_run_in_the_same_repo_is_refused_while_one_is_active(self):
        flag = self.root / "mutant-running"
        hold = (
            "import pathlib, time\n"
            f"if '>= 18' not in pathlib.Path('src/adult.py').read_text():\n"
            f"    pathlib.Path({str(flag)!r}).touch()\n"
            "    time.sleep(60)\n"
        )
        self.stage({"src/adult.py": ADULT_SOURCE, "tests/hold.py": hold})
        first = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--cmd", "python3 tests/hold.py"],
            cwd=self.repo,
            env={"PATH": os.environ["PATH"], "HOME": str(self.home)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(first.kill)
        deadline = time.monotonic() + 30
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.05)

        second = self.run_script("--cmd", "true")
        first.send_signal(signal.SIGTERM)
        first.wait(timeout=30)

        self.assertEqual(second.returncode, 2)
        self.assertIn("another mutate_changed run is active", second.stderr)
        self.assertEqual((self.repo / "src/adult.py").read_text(), ADULT_SOURCE)

    def test_diff_prefix_config_does_not_hide_the_staged_lines(self):
        self.stage({"src/adult.py": ADULT_SOURCE})
        for key, value in (("diff.mnemonicPrefix", "true"), ("diff.noprefix", "true")):
            with self.subTest(key=key):
                self.git("config", key, value)

                result = self.run_script("--dry-run")

                self.assertIn("src/adult.py:2 `>= → >`", result.stdout)
                self.git("config", "--unset", key)

    def test_operators_inside_strings_comments_and_test_files_are_not_mutated(self):
        self.stage({
            "src/rules.py": '"""Doc: a == b\nand c != d."""\nlabel = "say \\"a == b\\""  # c != d\nok = "a" == x\n',
            "src/lib.rs": "/*\n * a == b\n */\nfn f(x: u8) -> bool { x != 1 }\n",
            "tests/test_rules.py": "assert 1 == 1\n",
        })

        result = self.run_script("--dry-run")

        listed = sorted(line for line in result.stdout.splitlines() if line.startswith("- "))
        self.assertEqual(listed, [
            "- src/lib.rs:4 `!= → ==` — `fn f(x: u8) -> bool { x != 1 }`",
            "- src/rules.py:4 `== → !=` — `ok = \"a\" == x`",
        ])

    def test_a_staged_symlink_is_not_mutated_through(self):
        self.write("lib/adult.py", "ok = x == y\n")
        (self.repo / "src").mkdir()
        (self.repo / "src/adult.py").symlink_to("../lib/adult.py")
        self.git("add", "src/adult.py")

        result = self.run_script("--dry-run")

        self.assertIn("Nothing to mutate", result.stdout)

    def test_shell_redirections_are_not_turned_into_comparisons(self):
        self.stage({"src/run.sh": 'echo "$x" > out.txt\n'})

        result = self.run_script("--dry-run")

        self.assertIn("Nothing to mutate", result.stdout)

    def test_a_file_with_unstaged_edits_is_skipped(self):
        self.stage({"src/adult.py": ADULT_SOURCE})
        self.write("src/adult.py", ADULT_SOURCE + "# wip\n")

        result = self.run_script("--cmd", "true")

        self.assertEqual(result.returncode, 0)
        self.assertIn("Skipped src/adult.py", result.stdout)
        self.assertEqual((self.repo / "src/adult.py").read_text(), ADULT_SOURCE + "# wip\n")

    def test_sigterm_mid_mutant_restores_the_original(self):
        flag = self.root / "mutant-running"
        hold = (
            "import pathlib, time\n"
            f"if '>= 18' not in pathlib.Path('src/adult.py').read_text():\n"
            f"    pathlib.Path({str(flag)!r}).touch()\n"
            "    time.sleep(60)\n"
        )
        self.stage({"src/adult.py": ADULT_SOURCE, "tests/hold.py": hold})
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--cmd", "python3 tests/hold.py"],
            cwd=self.repo,
            env={"PATH": os.environ["PATH"], "HOME": str(self.home)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 30
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(flag.exists(), "mutant never started")

        process.send_signal(signal.SIGTERM)
        process.wait(timeout=30)

        self.assertEqual((self.repo / "src/adult.py").read_text(), ADULT_SOURCE)
        self.assertEqual(self.run_script("--restore").stdout.strip(), "No leftover mutation to restore.")

    def test_a_killed_run_is_recovered_by_restore_and_blocks_new_runs_until_then(self):
        flag = self.root / "mutant-running"
        hold = (
            "import pathlib, time\n"
            f"if '>= 18' not in pathlib.Path('src/adult.py').read_text():\n"
            f"    pathlib.Path({str(flag)!r}).touch()\n"
            "    time.sleep(60)\n"
        )
        self.stage({"src/adult.py": ADULT_SOURCE, "tests/hold.py": hold})
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--cmd", "python3 tests/hold.py"],
            cwd=self.repo,
            env={"PATH": os.environ["PATH"], "HOME": str(self.home)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.monotonic() + 30
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=30)
        self.assertNotEqual((self.repo / "src/adult.py").read_text(), ADULT_SOURCE)

        blocked = self.run_script("--cmd", "true")
        restored = self.run_script("--restore")

        self.assertEqual(blocked.returncode, 2)
        self.assertIn("--restore", blocked.stderr)
        self.assertEqual(restored.returncode, 0, restored.stdout)
        self.assertEqual((self.repo / "src/adult.py").read_text(), ADULT_SOURCE)


if __name__ == "__main__":
    unittest.main()
