"""worktrees.py: idle worktrees go, and nothing git can hold goes with them.

Real git repositories in a temp directory; ages are set through mtimes and reflog dates.
"""
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "worktrees.py"
DAY = 86400


def age(path, days):
    stamp = time.time() - days * DAY
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(root, name), (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp))


class WorktreesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.repo = self.root / "dev/app"
        config = self.root / "config"
        config.mkdir()
        (config / "worktree-roots").write_text(f"{self.root / 'dev'}\n")
        self.env = {**os.environ, "HOME": str(self.root), "REAP_DISK_CONFIG": str(config),
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    **{f"GIT_{who}_{key}": "t@t" for who in ("AUTHOR", "COMMITTER") for key in ("NAME", "EMAIL")}}
        remote = self.root / "remote.git"
        self.git(self.root, "init", "-q", "--bare", "-b", "main", str(remote))
        self.git(self.root, "clone", "-q", str(remote), str(self.repo))
        (self.repo / "file.txt").write_text("base\n")
        (self.repo / ".gitignore").write_text("target/\n.env\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-q", "-m", "base")
        self.git(self.repo, "push", "-q", "origin", "HEAD:main")
        self.git(self.repo, "remote", "set-head", "origin", "main")

    def git(self, cwd, *args, **env):
        return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                              env={**self.env, **env}).stdout

    def worktree(self, name, days=0):
        path = self.root / "dev" / name
        self.git(self.repo, "worktree", "add", "-q", "-b", name, str(path),
                 GIT_COMMITTER_DATE=f"@{int(time.time() - days * DAY)} +0000")
        age(path, days)
        return path

    def run_tool(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True,
                              env=self.env, timeout=60)

    def gc(self, *args):
        result = self.run_tool("gc", "--tsv", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [line.split("\t") for line in result.stdout.splitlines()]
        return {Path(path).name: action for target, path, _, action in rows if target == "worktree"}

    def test_done_keeps_staged_unstaged_and_untracked_content_in_the_attic(self):
        tree = self.worktree("unit")
        (tree / "file.txt").write_text("staged\n")
        self.git(tree, "add", "file.txt")
        (tree / "file.txt").write_text("edited after staging\n")
        (tree / "new.txt").write_text("untracked\n")
        result = self.run_tool("done", tree)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(tree.exists())
        ref = self.run_tool("attic", "--repo", self.repo).stdout.split()[0]
        self.assertEqual(self.git(self.repo, "show", f"{ref}:file.txt"), "edited after staging\n")
        self.assertEqual(self.git(self.repo, "show", f"{ref}:new.txt"), "untracked\n")
        self.assertEqual(self.git(self.repo, "show", f"{ref}^2:file.txt"), "staged\n")

    def test_done_keeps_a_commit_only_the_worktrees_head_log_names(self):
        tree = self.worktree("unit")
        self.git(tree, "checkout", "-q", "--detach")
        self.git(tree, "commit", "-q", "--allow-empty", "-m", "only here")
        self.git(tree, "checkout", "-q", "unit")
        self.assertEqual(self.run_tool("done", tree).returncode, 0)
        ref = self.run_tool("attic", "--repo", self.repo).stdout.split()[0]
        self.assertEqual(self.git(self.repo, "log", "-1", "--format=%s", ref).strip(), "only here")

    def test_what_a_snapshot_would_miss_or_someone_uses_is_kept(self):
        def ignored(tree):
            (tree / ".env").write_text("SECRET=1")

        def ignored_link(tree):
            (tree / ".env").mkdir()
            (tree / ".env/link").symlink_to(self.root, target_is_directory=True)

        def skip_worktree(tree):
            self.git(tree, "update-index", "--skip-worktree", "file.txt")
            (tree / "file.txt").write_text("hidden from git status\n")

        def nested(tree):
            self.git(self.root, "init", "-q", str(tree / "inner"))

        def locked(tree):
            self.git(self.repo, "worktree", "lock", str(tree))

        def merging(tree):
            head = self.git(tree, "rev-parse", "HEAD")
            (Path(self.git(tree, "rev-parse", "--absolute-git-dir").strip()) / "MERGE_HEAD").write_text(head)

        def opened(tree):
            holder = subprocess.Popen(["sleep", "60"], cwd=tree)
            self.addCleanup(holder.wait)
            self.addCleanup(holder.kill)

        cases = ((ignored, ".env"), (ignored_link, ".env"), (skip_worktree, "file.txt"),
                 (nested, "nested repository"), (locked, "locked"),
                 (merging, "in progress"), (opened, "open in a process"))
        for prepare, reason in cases:
            with self.subTest(prepare.__name__):
                tree = self.worktree(prepare.__name__)
                prepare(tree)
                result = self.run_tool("done", tree)
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason, result.stderr)
                self.assertTrue((tree / "file.txt").exists())

    def test_an_ignored_copy_of_the_main_checkouts_file_does_not_keep_it(self):
        tree = self.worktree("unit")
        for checkout in (self.repo, tree):
            (checkout / ".env").write_text("SECRET=1")
        (tree / "target").mkdir()
        (tree / "target/out").write_text("x")
        self.assertEqual(self.run_tool("done", tree).returncode, 0)

    def test_the_main_checkout_is_refused(self):
        self.assertEqual(self.run_tool("done", self.repo).returncode, 1)
        self.assertTrue((self.repo / "file.txt").exists())

    def test_gc_removes_by_idle_time_and_a_dry_run_removes_nothing(self):
        for name, days in (("clean-6", 6), ("clean-8", 8), ("dirty-6", 6), ("dirty-8", 8), ("built-8", 8)):
            tree = self.worktree(name, days)
            if name.startswith("dirty"):
                (tree / "file.txt").write_text("changed\n")
                age(tree, days)
            if name.startswith("built"):
                (tree / "target/debug/deps").mkdir(parents=True)
                for path in (tree / "target/debug", tree / "target", tree):
                    os.utime(path, (time.time() - days * DAY,) * 2)
        # git gc rewrites every worktree's HEAD log, which must not make an idle one look used.
        for log in self.repo.glob(".git/worktrees/*/logs/HEAD"):
            log.touch()
        expected = {"clean-6": "keep", "clean-8": "remove", "dirty-6": "keep", "dirty-8": "remove", "built-8": "keep"}
        self.assertEqual(self.gc(), expected)
        self.assertTrue(all((self.root / "dev" / name).exists() for name in expected))
        self.gc("--apply")
        left = {name for name in expected if (self.root / "dev" / name).exists()}
        self.assertEqual(left, {"clean-6", "dirty-6", "built-8"})
        self.assertIn("dirty-8", self.run_tool("attic", "--repo", self.repo).stdout)

    def test_save_names_landed_worktrees_once_and_removes_none(self):
        (self.root / ".claude").mkdir()
        (self.root / ".claude/scripts").symlink_to(SCRIPT.parent)
        trees = {name: self.worktree(name) for name in ("untouched", "committed", "patched", "unfinished", "locked")}
        for name in ("committed", "locked"):
            self.git(trees[name], "commit", "-q", "--allow-empty", "-m", name)
            self.git(self.repo, "merge", "-q", "--no-edit", name)
        self.git(self.repo, "worktree", "lock", str(trees["locked"]))
        for checkout in (self.repo, trees["patched"]):
            (checkout / "file.txt").write_text("the patch\n")
            (checkout / "added.txt").write_text("the patch\n")
        (trees["unfinished"] / "file.txt").write_text("not on main\n")

        def named_by_save(message):
            self.git(self.repo, "add", ".")
            result = subprocess.run(["bash", str(SCRIPT.parents[2] / "save.sh"), message], cwd=self.repo,
                                    env=self.env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return {name for name, path in trees.items() if f"    {path}\n" in result.stderr}

        self.assertEqual(named_by_save("Add the patch"), {"committed", "patched"})
        (self.repo / "later.txt").write_text("x")
        self.assertEqual(named_by_save("Add more"), set())
        self.assertTrue(all(path.exists() for path in trees.values()))

    def test_gc_drops_stale_incremental_caches_unless_a_build_runs(self):
        profile = self.repo / "target/debug"
        for name, days in (("app-old", 3), ("app-new", 0)):
            (profile / "incremental" / name).mkdir(parents=True)
            (profile / "incremental" / name / "dep-graph.bin").write_text("x" * 8192)
            age(profile / "incremental" / name, days)
        (self.repo / "target/.rustc_info.json").write_text("{}")
        (profile / ".cargo-lock").touch()
        elsewhere = self.root / "elsewhere/keep"
        elsewhere.mkdir(parents=True)
        age(elsewhere, 9)
        (self.repo / "target/release").mkdir()
        (self.repo / "target/release/.cargo-lock").touch()
        (self.repo / "target/release/incremental").symlink_to(elsewhere.parent)
        with open(profile / ".cargo-lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.gc("--apply")
            self.assertTrue((profile / "incremental/app-old").exists())
        self.gc("--apply")
        self.assertEqual([path.name for path in (profile / "incremental").iterdir()], ["app-new"])
        self.assertTrue(elsewhere.exists(), "a symlinked cache is somebody else's directory")

    def test_gc_drops_superseded_builds_of_own_crates_only(self):
        (self.repo / "Cargo.toml").write_text('[package]\nversion = "1.0.0"\nname = "my-app"\n[dependencies]\nserde = "1"\n')
        self.git(self.repo, "add", "Cargo.toml")
        profile = self.repo / "target/debug"
        units = {("my-app", "a" * 16): 9, ("my-app", "b" * 16): 5, ("my-app", "c" * 16): 4, ("serde", "d" * 16): 90,
                 ("serde", "e" * 16): 0}
        for (crate, unit), days in units.items():
            (profile / ".fingerprint" / f"{crate}-{unit}").mkdir(parents=True)
            (profile / "deps").mkdir(exist_ok=True)
            for name in (f"lib{crate.replace('-', '_')}-{unit}.rlib", f"{crate.replace('-', '_')}-{unit}"):
                (profile / "deps" / name).write_text("x" * 8192)
                age(profile / "deps" / name, days)
        (self.repo / "target/.rustc_info.json").write_text("{}")
        (profile / ".cargo-lock").touch()

        def left():
            fingerprints = {path.name[-1] for path in (profile / ".fingerprint").iterdir()}
            files = [path.name.partition(".")[0][-1] for path in (profile / "deps").iterdir()]
            self.assertEqual(sorted(files), sorted(2 * list(fingerprints)), "a unit goes whole or stays whole")
            return "".join(sorted(fingerprints))

        self.gc()
        self.assertEqual(left(), "abcde", "a dry run removes nothing")
        with open(profile / ".cargo-lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.gc("--apply")
        self.assertEqual(left(), "abcde", "a build is running")
        program = profile / "deps" / f"my_app-{'a' * 16}"
        if sys.platform == "darwin":
            # macOS kills a copy of a system program.
            subprocess.run(["/usr/bin/cc", "-x", "c", "-", "-o", str(program)], check=True, text=True,
                           input="#include <unistd.h>\nint main(void) { return sleep(60); }\n")
        else:
            shutil.copy(shutil.which("sleep"), program)
        age(program, 9)
        running = subprocess.Popen([program, "60"], cwd=self.root)
        try:
            self.gc("--apply")
            self.assertIsNone(running.poll(), "the program must outlive the check")
        finally:
            running.kill()
            running.wait()
        self.assertEqual(left(), "abcde", "a test program is running")
        macros = profile / "deps/libmacros.dylib"
        macros.touch()
        with open(macros):
            self.gc("--apply")
        macros.unlink()
        self.assertEqual(left(), "bcde", "an idle checkout keeps its newest builds, and dependencies stay")

    def test_gc_cleans_a_clone_nobody_built_in_without_making_it_look_used(self):
        tree = self.worktree("seeded", days=5)
        profile = tree / "target/debug"
        (tree / "Cargo.toml").write_text('[package]\nname = "app"\n')
        self.git(tree, "add", "Cargo.toml")
        for unit in ("a" * 16, "b" * 16):
            (profile / ".fingerprint" / f"app-{unit}").mkdir(parents=True)
            (profile / "deps").mkdir(exist_ok=True)
            (profile / "deps" / f"libapp-{unit}.rlib").write_text("x" * 8192)
        age(tree, 5)
        age(profile / "deps" / f"libapp-{'a' * 16}.rlib", 9)
        held = profile / ".cargo-artifact-lock"
        held.touch()
        age(profile, 5)
        with open(held) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.gc("--apply")
        self.assertIn("changed 5.0 days ago", self.run_tool("gc").stdout, "a skipped profile is left untouched")
        held.unlink()
        age(profile, 5)
        age(profile / "deps" / f"libapp-{'a' * 16}.rlib", 9)
        self.assertEqual(self.gc("--apply")["seeded"], "keep")
        self.assertEqual([path.name for path in (profile / "deps").iterdir()], [f"libapp-{'b' * 16}.rlib"])
        self.assertIn("changed 5.0 days ago", self.run_tool("gc").stdout)

    def test_new_does_not_clone_packages_linked_to_the_main_checkout(self):
        for name, link in (("plain", "../lib"), ("linked", str(self.repo / "lib"))):
            package = self.repo / name
            (package / "node_modules").mkdir(parents=True)
            (package / "node_modules/lib").symlink_to(link)
            (package / "package-lock.json").write_text("{}")
        (self.repo / ".gitignore").write_text("node_modules/\n")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-q", "-m", "packages")
        result = self.run_tool("new", "unit", "--repo", self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        tree = Path(result.stdout.strip())
        self.assertFalse((tree / "linked/node_modules").exists())
        if sys.platform == "darwin":
            self.assertTrue((tree / "plain/node_modules/lib").is_symlink())


if __name__ == "__main__":
    unittest.main()
