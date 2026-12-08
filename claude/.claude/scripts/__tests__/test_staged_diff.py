"""_staged_diff.parse_diff against real `git diff --cached` output: which lines each path gained and lost."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _staged_diff import DIFF_ARGS, GIT_CONFIG, parse_diff  # noqa: E402

QUOTED = 'tab\tand "quote".rs'
CONTROL = "ctl\x01.rs"


class ParseDiffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(os.path.realpath(temp.name))
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.write({
            "kept.rs": "a\nb\nc\nd\n",
            "gone.rs": "x\ny\n",
            "old_name.rs": "".join(f"{n}\n" for n in range(1, 11)),
            "no_eol.rs": "p\nq",
        })
        self.git("add", "-A")
        self.git("commit", "-qm", "init")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout

    def write(self, files):
        for path, text in files.items():
            (self.repo / path).write_text(text)

    def test_added_and_deleted_lines_per_path(self):
        self.write({
            "kept.rs": "a\nB\nc\nd\ne\n",
            QUOTED: "one\ntwo\n",
            "한글.rs": "k\n",
            CONTROL: "z\n",
            "no_eol.rs": "p\nQ",
        })
        (self.repo / "gone.rs").unlink()
        self.git("mv", "old_name.rs", "new_name.rs")
        (self.repo / "new_name.rs").write_text("".join(f"{n}\n" for n in range(1, 10)) + "ten\n")
        self.git("add", "-A")

        diff = parse_diff(self.git(*GIT_CONFIG, *DIFF_ARGS, "--cached", "-M"))

        self.assertEqual(diff.added, {
            "kept.rs": [2, 5],
            QUOTED: [1, 2],
            "한글.rs": [1],
            CONTROL: [1],
            "no_eol.rs": [2],
            "new_name.rs": [10],
        })
        self.assertEqual(sorted(diff.deleted), [
            ("gone.rs", 1, "x"),
            ("gone.rs", 2, "y"),
            ("kept.rs", 2, "b"),
            ("no_eol.rs", 2, "q"),
            ("old_name.rs", 10, "10"),
        ])


if __name__ == "__main__":
    unittest.main()
