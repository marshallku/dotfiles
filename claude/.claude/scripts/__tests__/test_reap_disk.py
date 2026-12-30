"""reap-disk.sh: idle scratch and worktrees are removed, what may hold work goes to the trash.

Runs against a temp HOME with every root overridden and the trash redirected
(REAP_DISK_TRASH_DIR), so the real trash and real Chrome clones are never touched.
"""
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import time
import unittest


SCRIPTS = Path(__file__).resolve().parents[1]
DAY = 86400


def age(path, days):
    stamp = time.time() - days * DAY
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(root, name), (stamp, stamp))
    os.utime(path, (stamp, stamp))


class ReapDiskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name))
        self.home = self.root / "home"
        (self.home / ".claude/state").mkdir(parents=True)
        self.scratch = self.root / "scratch"
        self.trash = self.root / "trash"
        self.chrome = self.root / "chrome"
        self.config = self.root / "config"
        self.config.mkdir()
        (self.config / "worktree-roots").write_text(f"{self.root / 'dev'}\n")
        self.env = {**os.environ, "HOME": str(self.home), "REAP_DISK_SCRATCH_ROOT": str(self.scratch),
                    "REAP_DISK_TRASH_DIR": str(self.trash), "REAP_DISK_CHROME_ROOT": str(self.chrome),
                    "REAP_DISK_CONFIG": str(self.config)}

    def reap(self, *args):
        result = subprocess.run(["bash", str(SCRIPTS / "reap-disk.sh"), "--quiet", *args],
                                text=True, capture_output=True, env=self.env, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads((self.home / ".claude/state/reap-disk.json").read_text())

    def session(self, name, days):
        path = self.scratch / "-proj" / name
        (path / "scratchpad").mkdir(parents=True)
        (path / "scratchpad/notes.md").write_text("x" * 4096)
        age(path, days)
        return path

    def test_dry_run_changes_nothing_and_apply_deletes_only_idle_scratch(self):
        old, fresh = self.session("old", 5), self.session("fresh", 0)
        state = self.reap()
        self.assertEqual(state["mode"], "dry-run")
        self.assertEqual([i["path"] for i in state["items"]], [str(old)])
        self.assertTrue(old.exists())
        state = self.reap("--apply")
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertEqual(state["items"][0]["result"], "removed")
        self.assertGreater(state["reclaimed_kb"], 0)
        self.assertFalse(self.trash.exists(), "the trash would keep the space")

    def test_scratch_behind_a_symlink_is_left_alone(self):
        outside = self.root / "outside/project"
        outside.mkdir(parents=True)
        (outside / "notes.md").write_text("x")
        age(self.root / "outside", 5)
        self.scratch.mkdir()
        (self.scratch / "linked-project").symlink_to(self.root / "outside")
        self.session("real", 0)
        (self.scratch / "-proj/linked-session").symlink_to(outside)
        self.assertEqual(self.reap("--apply")["items"], [])
        self.assertTrue((outside / "notes.md").exists())

    def test_scratch_with_a_git_checkout_goes_to_the_trash_and_is_not_counted_as_reclaimed(self):
        old = self.session("clone", 5)
        (old / "scratchpad/repo").mkdir()
        (old / "scratchpad/repo/.git").write_text("gitdir: elsewhere\n")
        age(old, 5)
        state = self.reap("--apply")
        self.assertEqual([i["result"] for i in state["items"]], ["trashed"])
        self.assertEqual(state["reclaimed_kb"], 0)
        self.assertGreater(state["trashed_kb"], 0)
        self.assertEqual(len(list(self.trash.iterdir())), 1)

    def test_a_config_target_is_deleted_only_when_it_says_remove(self):
        cache = self.root / "cache"
        for name in ("gone", "kept", "typo"):
            (cache / name / "read-only").mkdir(parents=True)
            (cache / name / "read-only/file").write_text("x")
            age(cache / name, 5)
        (cache / "gone/read-only").chmod(0o555)
        (self.config / "targets").write_text(f"{cache}/gone 3 remove\n{cache}/kept 3 # note\n{cache}/typo 3 delete\n")
        state = self.reap("--apply")
        self.assertEqual({Path(i["path"]).name: i["result"] for i in state["items"]}, {"gone": "removed", "kept": "trashed"})
        self.assertEqual([path.name for path in cache.iterdir()], ["typo"])

    def test_a_recent_file_keeps_an_old_session(self):
        old = self.session("busy", 5)
        (old / "scratchpad/notes.md").touch()
        self.assertEqual(self.reap()["items"], [])

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_an_unreadable_subdirectory_counts_as_busy(self):
        old = self.session("locked", 5)
        hidden = old / "scratchpad/hidden"
        hidden.mkdir()
        (hidden / "recent.txt").write_text("x")
        age(old, 5)
        hidden.chmod(0)
        self.addCleanup(hidden.chmod, 0o755)
        self.assertEqual(self.reap("--apply")["items"], [])
        self.assertTrue(old.exists())

    def test_same_basenames_never_overwrite_in_the_trash(self):
        agent = self.root / "agents"
        for parent in ("a", "b"):
            (agent / parent / "out").mkdir(parents=True)
            (agent / parent / "out/marker").write_text(parent)
            age(agent / parent, 5)
        (self.config / "targets").write_text(f"{agent}/*/out 3\n")
        state = self.reap("--apply")
        self.assertEqual([i["result"] for i in state["items"]], ["trashed", "trashed"])
        markers = sorted((p / "marker").read_text() for p in self.trash.iterdir())
        self.assertEqual(markers, ["a", "b"])

    def test_private_config_targets(self):
        agent = self.root / "agent-tmp"
        for name, days in (("herald-1", 5), ("herald-2", 1)):
            (agent / name).mkdir(parents=True)
            age(agent / name, days)
        (self.config / "targets").write_text(f"# company agents\nbad-line x\n{agent}/herald-* 3")  # no final newline
        paths = [i["path"] for i in self.reap()["items"]]
        self.assertEqual(paths, [str(agent / "herald-1")])

    def test_worktrees_are_removed_only_by_apply_and_counted(self):
        repo, wt = self.root / "dev/app", self.root / "wt-feature"
        old = {**self.env, "GIT_COMMITTER_DATE": f"@{int(time.time() - 9 * DAY)} +0000"}
        run = lambda *a: subprocess.run(("git", "-c", "user.name=t", "-c", "user.email=t@t", *a), check=True,
                                        capture_output=True, env=old)
        run("init", "-q", str(repo))
        run("-C", str(repo), "commit", "-q", "--allow-empty", "-m", "base")
        run("-C", str(repo), "worktree", "add", "-q", "-b", "feature", str(wt))
        (wt / "work.bin").write_bytes(os.urandom(65536))
        age(wt, 9)
        state = self.reap()
        self.assertEqual([(i["path"], i["result"]) for i in state["items"]], [(str(wt), "remove")])
        self.assertTrue(wt.exists())
        state = self.reap("--apply")
        self.assertEqual([i["result"] for i in state["items"]], ["removed"])
        self.assertGreaterEqual(state["reclaimed_kb"], 64)
        self.assertFalse(wt.exists())

    @unittest.skipUnless(platform.system() == "Darwin", "Chrome code_sign_clone is macOS only")
    def test_chrome_clone_with_an_open_file_is_kept(self):
        idle, busy = self.chrome / "code_sign_clone.idle1", self.chrome / "code_sign_clone.busy1"
        for clone in (idle, busy):
            (clone / "Contents").mkdir(parents=True)
            (clone / "Contents/bin").write_text("x")
            age(clone, 1)
        holder = subprocess.Popen(["tail", "-f", str(busy / "Contents/bin")])
        self.addCleanup(holder.kill)
        time.sleep(0.5)
        paths = [i["path"] for i in self.reap()["items"] if i["target"] == "chrome-clone"]
        self.assertEqual(paths, [str(idle)])

    @unittest.skipUnless(platform.system() == "Darwin", "Chrome code_sign_clone is macOS only")
    def test_a_failing_lsof_skips_chrome_clones(self):
        clone = self.chrome / "code_sign_clone.any1"
        (clone / "Contents").mkdir(parents=True)
        age(clone, 1)
        fake = self.root / "bin"
        fake.mkdir()
        (fake / "lsof").write_text("#!/bin/sh\necho n/partial\nexit 1\n")
        (fake / "lsof").chmod(0o755)
        self.env["PATH"] = f"{fake}:{self.env['PATH']}"
        self.assertEqual([i for i in self.reap()["items"] if i["target"] == "chrome-clone"], [])


class InstallerTests(unittest.TestCase):
    def test_print_names_the_script_and_a_bash4(self):
        result = subprocess.run(["bash", str(SCRIPTS / "reap-disk-install.sh"), "--print"],
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(".claude/scripts/reap-disk.sh", result.stdout)
        self.assertIn("--apply", result.stdout)
        marker = "<string>" if platform.system() == "Darwin" else "ExecStart="
        self.assertIn(marker, result.stdout)


if __name__ == "__main__":
    unittest.main()
