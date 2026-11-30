"""notify-attention.sh: inside an AIDE terminal pane AIDE notifies, so the script does nothing.

Runs with a temp HOME and XDG_CACHE_HOME, so the real attention queue is never touched, and
only on the path that exits before any OS notification is posted.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "notify-attention.sh"


class NotifyAttentionInAidePaneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name))
        (self.root / "home/.claude/state").mkdir(parents=True)
        self.cache = self.root / "cache"

    def run_script(self, extra_env):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root / "home"),
            "XDG_CACHE_HOME": str(self.cache),
            **extra_env,
        }
        return subprocess.run(
            ["bash", str(SCRIPT), "--kind", "stop", "--source", "claude", "--title", "Claude", "--body", "done"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_an_aide_pane_posts_nothing_and_queues_nothing(self):
        result = self.run_script({"AIDE_MUX_PANE": "p1", "AIDE_TERMINAL_SOCKET": str(self.root / "aide.sock")})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.cache / "claude-attention/queue.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
