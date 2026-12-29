"""rust_lints.py check --cached against throwaway cargo crates: what blocks, and what never reads as clean."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "rust_lints.py"
MAIN = 'mod sub;\n#[cfg(target_os = "none")]\nmod gated;\nfn main() {\n    let n: u8 = sub::g(Some(1));\n    println!("{n}");\n}\n'
SUB = "pub fn g(x: Option<u8>) -> u8 {\n    x.unwrap()\n}\n"


@unittest.skipUnless(shutil.which("cargo"), "cargo is not installed")
class CachedCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.repo = self.root / "repo"
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "XDG_CACHE_HOME": str(self.root / "cache"),
                    "CARGO_TARGET_DIR": str(self.root / "target")}
        # rustup finds its toolchains under HOME.
        self.env.setdefault("RUSTUP_HOME", str(Path.home() / ".rustup"))
        self.write({
            "Cargo.toml": '[package]\nname = "c"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/main.rs": MAIN,
            "src/sub.rs": SUB,
            "src/gated.rs": "pub fn h() {}\n",
            ".gitignore": "target/\n",
        })
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.email=t@e.invalid", "-c", "user.name=t", "commit", "-qm", "init")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout

    def write(self, files):
        for path, text in files.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text)

    def check(self):
        return subprocess.run(["python3", str(SCRIPT), "check", "--cached"], cwd=self.repo, env=self.env,
                              capture_output=True, text=True, timeout=600)

    def test_only_staged_lines_of_the_index_block(self):
        self.write({"src/sub.rs": SUB + (
            "pub fn first(s: &str) -> &str {\n    &s[..1]\n}\n"
            "pub fn notify(tx: &std::sync::mpsc::Sender<u8>) {\n"
            '    #[expect(clippy::let_underscore_must_use, reason = "receiver may have hung up")]\n'
            "    let _ = tx.send(1);\n}\n")})
        self.git("add", "src/sub.rs")
        self.write({"src/sub.rs": SUB})

        out = self.check()

        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        reported = [line.split(": ", 1)[0].strip() for line in out.stdout.splitlines() if "warning[" in line]
        self.assertEqual(reported, ["src/sub.rs:5:6"])
        self.assertIn("clippy::string_slice", out.stdout)
        tree = self.git("write-tree").strip()
        marker = next((self.home / ".claude/state").glob(f"rust-lints-*-{tree}.json"))
        self.assertEqual(json.loads(marker.read_text())["result"], 1)

    def test_our_clippy_knobs_survive_a_repository_clippy_toml(self):
        self.write({"clippy.toml": "too-many-arguments-threshold = 9\n"})
        self.git("add", "clippy.toml")
        self.git("-c", "user.email=t@e.invalid", "-c", "user.name=t", "commit", "-qm", "clippy")
        self.write({"src/sub.rs": SUB + "pub fn read(m: &std::sync::Mutex<u8>) -> u8 {\n    *m.lock().unwrap()\n}\n"})
        self.git("add", "src/sub.rs")

        out = self.check()

        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_edit_time_check_tells_clean_from_uncompiled(self):
        cases = [
            ("compiled file, clean change", "src/sub.rs", SUB + "pub fn two() -> u8 {\n    2\n}\n", 0, ""),
            ("file no target compiles on this host", "src/gated.rs", "pub fn h() {}\npub fn i() {}\n", 2,
             "rust_lints: not_compiled"),
        ]
        for name, path, text, code, stderr in cases:
            with self.subTest(name):
                self.write({path: text})
                out = subprocess.run(["python3", str(SCRIPT), "check", "--worktree", str(self.repo / path)],
                                     cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=600)
                self.assertEqual(out.returncode, code, out.stdout + out.stderr)
                self.assertTrue(out.stderr.startswith(stderr), out.stderr)
                self.git("checkout", "-q", "--", path)

    def test_result_per_kind_of_staged_change(self):
        """0 and 2 let the commit through, 1 blocks it; every staged .rs change leaves a record for the gate."""
        edit = lambda files: lambda: self.write(files)
        cases = [
            ("file no target compiles on this host", edit({"src/gated.rs": "pub fn h() { None::<u8>.unwrap(); }\n"}),
             2, "src/gated.rs: not compiled"),
            ("compile error in an unchanged file", edit({"src/sub.rs": "pub fn g(x: Option<u8>) -> u16 {\n    1\n}\n"}),
             1, "src/main.rs:"),
            ("manifest cargo cannot read", edit({"Cargo.toml": "[package\n", "src/sub.rs": SUB + "pub fn k() {}\n"}),
             1, "Could not check"),
            ("pure rename", lambda: self.git("mv", "src/sub.rs", "src/sub2.rs"), 1, "src/main.rs:"),
            ("pure rename that still builds", lambda: self.git("mv", "src/gated.rs", "src/gated2.rs"), 0, "Clean"),
            ("deny(warnings) crate, existing unwrap untouched", edit({"src/main.rs": "#![deny(warnings)]\n" + MAIN}),
             0, "Clean"),
        ]
        for name, change, code, expected in cases:
            with self.subTest(name):
                change()
                self.git("add", "-A")
                out = self.check()
                self.assertEqual(out.returncode, code, out.stdout + out.stderr)
                self.assertIn(expected, out.stdout)
                tree = self.git("write-tree").strip()
                self.assertEqual(len(list((self.home / ".claude/state").glob(f"rust-lints-*-{tree}.json"))), 1)
                self.git("reset", "-q", "--hard")


if __name__ == "__main__":
    unittest.main()
