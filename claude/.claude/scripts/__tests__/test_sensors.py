"""Sensors reach every edit path and the trip wires tell silence from death.

Runs the real hooks from an isolated HOME with fake type checkers on PATH.
"""
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


CLAUDE = Path(__file__).resolve().parents[2]
UV_CACHE = (subprocess.run(["uv", "cache", "dir"], capture_output=True, text=True).stdout.strip()
            if shutil.which("uv") else "")
TS_ERROR = "src/a.ts(1,7): error TS2322: Type 'string' is not assignable to type 'number'."


class SensorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name))
        self.home = self.root / "home"
        (self.home / ".claude/state").mkdir(parents=True)
        (self.home / ".claude/hooks").symlink_to(CLAUDE / "hooks")
        (self.home / ".claude/settings.json").symlink_to(CLAUDE / "settings.json")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "XDG_CACHE_HOME": str(self.root / "cache"), "UV_CACHE_DIR": UV_CACHE}
        self.repo = self.root / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "tsconfig.json").write_text("{}")
        (self.repo / "src/a.ts").write_text("const a: number = 1;\n")
        (self.repo / ".gitignore").write_text("node_modules/\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.email=t@e.invalid", "-c", "user.name=T", "-c", "core.hooksPath=/dev/null",
                 "commit", "-qm", "init")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, env=self.env)

    def script(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    def hook(self, name, payload, *args):
        result = subprocess.run(["bash", str(self.home / ".claude/hooks" / name), *args],
                                input=json.dumps({"session_id": "s", "cwd": str(self.repo), **payload}),
                                text=True, capture_output=True, env=self.env, cwd=self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout or "{}")

    def events(self, component):
        ledger = self.home / ".claude/state/hook-events.jsonl"
        lines = ledger.read_text().splitlines() if ledger.exists() else []
        return [e for e in map(json.loads, lines) if e["component"] == component]

    def bash_edit(self, command, write, **extra):
        payload = {"tool_input": {"command": command}, **extra}
        self.hook("track-bash-edit.sh", payload, "pre")
        write()
        return self.hook("track-bash-edit.sh", payload, "post")

    def test_bash_edit_reaches_dirty_log_and_typecheck(self):
        self.script(self.repo / "node_modules/.bin/tsc", f'echo "{TS_ERROR}"; exit 2\n')
        out = self.bash_edit("python3 - <<'PY'\n...\nPY",
                             lambda: (self.repo / "src/a.ts").write_text("const a: number = 'x';\n"))
        self.assertIn("error TS2322", out["hookSpecificOutput"]["additionalContext"])
        dirty = (self.home / ".claude/state/dirty-s.log").read_text()
        self.assertIn(str(self.repo / "src/a.ts"), dirty)
        self.assertNotIn("node_modules", dirty)  # ignored files are not candidates

    def test_non_ascii_paths_are_tracked(self):
        target = self.repo / "src/한글 file.ts"
        self.bash_edit("cat > x", lambda: target.write_text("x\n"))
        self.assertIn(str(target), (self.home / ".claude/state/dirty-s.log").read_text())

    def test_files_untouched_by_the_command_are_not_tracked(self):
        (self.repo / "src/a.ts").write_text("// edited before\n")
        old = time.time() - 120
        os.utime(self.repo / "src/a.ts", (old, old))
        self.assertEqual(self.bash_edit("ls", lambda: None), {})
        self.assertFalse((self.home / ".claude/state/dirty-s.log").exists())

    def test_git_moves_and_subagents_are_not_session_edits(self):
        touch = lambda: (self.repo / "src/b.ts").write_text("x\n")
        self.bash_edit("git pull --rebase 2>&1 | tail -3", touch)
        self.bash_edit("sed -i s/a/b/ src/a.ts", touch, agent_id="agent-1")
        self.assertFalse((self.home / ".claude/state/dirty-s.log").exists())

    def test_yarn_pnp_project_is_checked_not_skipped(self):
        (self.repo / ".pnp.cjs").write_text("")
        args = self.root / "yarn-args"
        self.script(self.bin / "yarn", f'''echo "$@" >> "{args}"
[ "$1" = bin ] && exit 0
echo "{TS_ERROR}"; exit 2
''')
        out = self.hook("post-typecheck.sh", {"tool_input": {"file_path": str(self.repo / "src/a.ts")}})
        self.assertIn("error TS2322", out["hookSpecificOutput"]["additionalContext"])
        call = args.read_text().splitlines()[-1]
        self.assertIn("--incremental", call)
        self.assertNotIn(str(self.repo), call.split("--tsBuildInfoFile", 1)[1])  # build info stays out

    def test_pnp_without_typescript_still_skips(self):
        (self.repo / ".pnp.cjs").write_text("")
        self.script(self.bin / "yarn", "exit 1\n")  # `yarn bin tsc` fails: no typescript dependency
        self.assertEqual(self.hook("post-typecheck.sh", {"tool_input": {"file_path": str(self.repo / "src/a.ts")}}), {})
        self.assertEqual(self.events("post-typecheck")[-1]["reason"], "no_local_tsc")

    def test_rust_edit_outcome_per_cargo_behaviour(self):
        crate = self.repo / "rs"
        (crate / "src").mkdir(parents=True)
        (crate / "Cargo.toml").write_text('[package]\nname = "rs"\nversion = "0.1.0"\n')
        lint = json.dumps({"reason": "compiler-message", "message": {
            "level": "warning", "code": {"code": "clippy::unwrap_used"}, "message": "used `unwrap()`",
            "spans": [{"is_primary": True, "file_name": "src/lib.rs", "line_start": 1, "column_start": 5}]}})
        locate = f'[ "$1" = locate-project ] && {{ echo "{crate}/Cargo.toml"; exit 0; }}\n'
        cases = [
            ("lint hit on a changed line", locate + f"echo '{lint}'\n",
             "lint", "clippy::unwrap_used", False),
            ("clippy unavailable falls back to cargo check",
             '[ "$1 $2" = "clippy --version" ] && exit 101\n'
             '[ "$1" = check ] && { echo "src/lib.rs:1:5: error[E0308]: mismatched types"; exit 101; }\n',
             "fail", "error[E0308]", False),
            ("missing system library", locate + '[ "$1 $2" = "clippy --version" ] && exit 0\n'
             'echo "error: failed to run custom build command for \\`glib-sys v0.20.0\\`" >&2\n'
             'echo "The system library glib-2.0 required by crate glib-sys was not found (pkg-config)" >&2\n'
             "exit 101\n",
             "skip", None, True),
        ]
        for name, cargo, event, context, unbuildable in cases:
            with self.subTest(name):
                (crate / "src/lib.rs").write_text("fn f() { None::<u8>.unwrap(); }\n")
                self.script(self.bin / "cargo", cargo)
                out = self.hook("post-typecheck.sh", {"tool_input": {"file_path": str(crate / "src/lib.rs")}})
                self.assertEqual(self.events("post-typecheck")[-1]["event"], event)
                if context:
                    self.assertIn(context, out["hookSpecificOutput"]["additionalContext"])
                else:
                    self.assertEqual(out, {})
                marks = self.home / ".claude/state/post-typecheck-unbuildable"
                self.assertEqual(marks.is_dir() and any(marks.iterdir()), unbuildable)

    def test_unchecked_edits_leave_one_heartbeat_a_day(self):
        for _ in range(3):
            self.hook("post-typecheck.sh", {"tool_input": {"file_path": str(self.repo / "README.md")}})
        self.assertEqual([e["event"] for e in self.events("post-typecheck")], ["heartbeat"])

    def test_perl_timeout_fallback_kills_the_whole_group(self):
        only = self.root / "only-perl"
        only.mkdir()
        for name in ("perl", "sh", "sleep"):
            (only / name).symlink_to(subprocess.run(["sh", "-c", f"command -v {name}"], text=True,
                                                    capture_output=True).stdout.strip())
        script = f'''. "{CLAUDE / "hooks/_lib.sh"}"; PATH="{only}"
PORTABLE_TIMEOUT_KILL_AFTER=1 portable_timeout 1 sh -c 'sh -c "trap \\"\\" TERM; sleep 4; echo LEAKED" & wait'
echo "rc=$?"'''
        start = time.time()
        result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, env=self.env)
        self.assertIn("rc=124", result.stdout)
        self.assertNotIn("LEAKED", result.stdout)
        self.assertLess(time.time() - start, 3.5)

    def tripwire(self):
        result = subprocess.run(["bash", str(CLAUDE / "scripts/harness-report.sh"), "--tripwire"],
                                text=True, capture_output=True, env=self.env)
        return result.stdout

    def test_silent_typecheck_without_edits_is_not_a_trip(self):
        ledger = self.home / ".claude/state/hook-events.jsonl"
        ledger.write_text(json.dumps({"ts": "2026-01-01T00:00:00Z", "component": "post-typecheck",
                                      "event": "pass"}) + "\n")
        self.assertNotIn("post-typecheck", self.tripwire())
        (self.home / ".claude/state/dirty-s.log").write_text("x\n")  # this machine edited files
        self.assertIn("post-typecheck", self.tripwire())

    def test_removed_hooks_and_hooks_alive_in_the_log_are_not_silent(self):
        ledger = self.home / ".claude/state/hook-events.jsonl"
        old = {"ts": "2026-01-01T00:00:00Z", "event": "x"}
        ledger.write_text("".join(json.dumps({**old, "component": c}) + "\n"
                                  for c in ("retired-hook", "skill-route", "session-size")))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        (self.home / ".claude/hooks-debug.log").write_text(f"[{stamp}] skill-route: skip: no routes file\n"
                                                           "[2020-01-01 00:00:00] session-size: skip\n")
        out = self.tripwire()
        self.assertNotIn("retired-hook", out)  # its file is gone
        self.assertNotIn("skill-route", out)   # skips are logged, not recorded as events
        self.assertIn("no events in 7 days from: session-size", out)

    def test_skips_for_a_missing_tool_trip_and_other_skips_do_not(self):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        ledger = self.home / ".claude/state/hook-events.jsonl"
        ledger.write_text("".join(json.dumps({"ts": now, "event": "skip", **e}) + "\n" for e in (
            {"component": "post-typecheck", "reason": "no_tsconfig"},
            {"component": "comment-guard", "reason": "disabled_marker"},
        )))
        self.assertNotIn("missing tool", self.tripwire())
        with ledger.open("a") as handle:
            for _ in range(2):
                handle.write(json.dumps({"ts": now, "event": "skip", "component": "comment-guard",
                                         "reason": "no_uv"}) + "\n")
        self.assertIn("missing tool: comment-guard (no_uv ×2)", self.tripwire())

    def test_sensor_trips_when_failing_is_the_usual_result_and_once_a_day(self):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        ledger = self.home / ".claude/state/hook-events.jsonl"

        def record(**counts):
            ledger.write_text("".join(json.dumps({"ts": now, "component": "post-typecheck", "event": event}) + "\n"
                                      for event, count in counts.items() for _ in range(count)))

        record(timeout=2, **{"pass": 20, "fail": 5})
        self.assertNotIn("post-typecheck", self.tripwire())
        record(timeout=20, **{"pass": 5})
        self.assertIn("20 of 25 checks", self.tripwire())
        record(timeout=21, **{"pass": 5})
        self.assertEqual(self.tripwire(), "", "the same condition with new numbers was already shown today")

    def test_lever_automation_that_keeps_failing_trips(self):
        def job(name, statuses, enabled=True):
            return {"plugin": name, "id": "sync", "enabled": enabled, "runs": [{"status": s} for s in statuses]}

        jobs = [job("stuck", ["failed", "missed", "failed", "ok"]), job("recovered", ["ok", "failed", "failed", "failed"]),
                job("new", ["failed"]), job("off", ["failed"] * 3, enabled=False), {"plugin": "event", "id": "x", "enabled": True}]
        (self.root / "jobs.json").write_text(json.dumps(jobs))
        self.script(self.bin / "leverctl", f'cat "{self.root}/jobs.json"')
        self.assertIn("runs all failed: stuck/sync —", self.tripwire())

    def test_install_drift_trips(self):
        hooks = self.root / "perfile-hooks"
        hooks.mkdir()
        for f in (CLAUDE / "hooks").iterdir():
            if f.name != "_gh_merge_policy.py":
                (hooks / f.name).symlink_to(f)
        (self.home / ".claude/hooks").unlink()
        (self.home / ".claude/hooks").symlink_to(hooks)
        self.assertIn("hooks/_gh_merge_policy.py missing", self.tripwire())


if __name__ == "__main__":
    unittest.main()
