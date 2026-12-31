#!/usr/bin/env python3
"""Run a check so that its result cannot be misread, and leave a receipt tied to the code it ran on.

  verify.py run [--tail N] -- <command> [args...]
  verify.py run [--tail N] --sh '<shell line>'      (runs under bash with pipefail)
        prints a short summary, keeps the full output in a file, exits with the command's own status
  verify.py status [--repo DIR] [--json]
        the receipts that cover the staged content of the repository
        exit 0 every check passed · 1 a check's newest run failed · 2 no receipt covers it

A receipt covers the staged content when every staged path had the same content in the tree the
check ran on, whichever worktree of the repository that was. Code that changed while the check ran
gives a receipt that covers nothing. Receipts and logs live in ~/.claude/state/verify for 7 days.
Linux and macOS, Python 3.9+, no dependencies.
"""
import argparse
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

KEEP_DAYS = 7
DAY = 86400
TAIL_LINES = 15
FAILURE_LINES = 25
LINE_WIDTH = 400
FAILURE_RE = re.compile(
    r"^(?:FAIL|FAILED|ERROR|--- FAIL|error(?:\[\w+\])?:)|test result: FAILED|panicked at|\.\.\. FAILED$"
    r"|AssertionError|\b[1-9]\d* (?:failed|failing)\b|^\s*(?:✕|✗|×) ")
LIB = Path(__file__).resolve().parents[1] / "hooks/_lib.sh"


def git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="surrogateescape",
                          env=env)


def repo_root(directory):
    result = git(directory, "rev-parse", "--show-toplevel")
    return Path(result.stdout.strip()) if result.returncode == 0 else None


def receipts_dir(repo):
    """Shared by every worktree of a repository: a check run in one covers the same content in another."""
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    key = hashlib.md5(os.path.realpath(common).encode()).hexdigest()[:12]
    return Path(os.environ.get("HOME", str(Path.home()))) / ".claude/state/verify" / key


def tree(repo, function):
    result = subprocess.run(["bash", "-c", '. "$1" && "$2" "$3"', "verify", str(LIB), function, str(repo)],
                            capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def prune(directory):
    cutoff = time.time() - KEEP_DAYS * DAY
    for path in directory.glob("*"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            continue


def clip(line):
    return line if len(line) <= LINE_WIDTH else line[: LINE_WIDTH - 1] + "…"


def summarize(log, failed, tail):
    last, hits, matched = deque(), [], 0
    with log.open(encoding="utf-8", errors="replace") as stream:
        for number, line in enumerate(stream, 1):
            last.append((number, line.rstrip("\r\n")))
            if len(last) <= tail:
                continue
            number, line = last.popleft()
            if failed and FAILURE_RE.search(line):
                matched += 1
                if matched <= FAILURE_LINES:
                    hits.append(f"{number}: {clip(line)}")
    for hit in hits:
        print(hit)
    if matched > FAILURE_LINES:
        print(f"… {matched - FAILURE_LINES} more matching lines in the log")
    if hits:
        print("--")
    for _, line in last:
        print(clip(line))


def notify_lever():
    scripts = Path(__file__).resolve().parent
    quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    try:
        subprocess.Popen([sys.executable, "-I", str(scripts / "lever-status.py"), "push"],
                         start_new_session=True, **quiet)
        subprocess.run([sys.executable, "-I", str(scripts / "harness-line.py"), "card"], check=False, **quiet)
    except OSError as error:
        print(f"[verify] Lever not updated: {error}", file=sys.stderr)


def cmd_run(args):
    if bool(args.sh) == bool(args.command):
        print("[verify] give either --sh '<line>' or -- <command>", file=sys.stderr)
        return 2
    command = ["bash", "-o", "pipefail", "-c", args.sh] if args.sh else args.command
    shown = args.sh or shlex.join(args.command)
    repo = repo_root(Path.cwd())
    directory = receipts_dir(repo) if repo else Path(os.environ.get("HOME", str(Path.home()))) / ".claude/state/verify/none"
    directory.mkdir(parents=True, exist_ok=True)
    prune(directory)
    before = tree(repo, "review_snapshot") if repo else ""
    name = f"{int(time.time() * 1000)}-{os.getpid()}"
    log = directory / f"{name}.log"
    started = time.time()
    with log.open("wb") as stream:
        try:
            status = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
        except OSError as error:
            stream.write(f"{error}\n".encode())
            status = 127
    status = 128 - status if status < 0 else status
    elapsed = time.time() - started
    after = tree(repo, "review_snapshot") if repo else ""
    stable = bool(before) and before == after
    if repo:
        receipt = {
            "version": 1, "repo": str(repo), "command": shown,
            "cwd": os.path.relpath(os.path.realpath(Path.cwd()), os.path.realpath(repo)),
            "exit": status, "tree": before if stable else "", "stable": stable, "host": os.uname().nodename,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
            "ended": time.time(), "seconds": round(elapsed, 1),
            "session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""), "log": str(log)}
        temporary = directory / f".{name}.tmp"
        temporary.write_text(json.dumps(receipt, ensure_ascii=False) + "\n", encoding="utf-8")
        temporary.replace(directory / f"{name}.json")
        notify_lever()
    summarize(log, status != 0, args.tail)
    note = "" if stable or not repo else " · code changed while it ran, so this covers nothing: run it again"
    print(f"[verify] {'PASS' if status == 0 else 'FAIL'} exit={status} {elapsed:.1f}s · {clip(shown)}{note}\n"
          f"[verify] full output: {log}")
    return status


def load_receipts(directory):
    receipts = []
    for path in directory.glob("*.json"):
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
            if receipt["version"] == 1 and receipt["tree"]:
                receipts.append(receipt)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(receipts, key=lambda r: r["ended"])


def covering(repo):
    """Newest receipt per (command, folder) whose tree holds the staged content of every staged path."""
    head, index = tree(repo, "review_head_tree"), tree(repo, "review_index_tree")
    if not head or not index:
        return []
    staged = [p for p in git(repo, "diff", "--name-only", "--no-renames", "-z", head, index).stdout.split("\0") if p]
    if not staged:
        return []
    env = {**os.environ, "GIT_LITERAL_PATHSPECS": "1"}
    covers = {}
    newest = {}
    for receipt in load_receipts(receipts_dir(repo)):
        tested = receipt["tree"]
        if tested not in covers:
            covers[tested] = git(repo, "diff", "--quiet", tested, index, "--", *staged, env=env).returncode == 0
        if covers[tested]:
            newest[(receipt["command"], receipt["cwd"])] = receipt
    return sorted(newest.values(), key=lambda r: r["ended"])


def cmd_status(args):
    repo = repo_root(args.repo)
    if repo is None:
        print(f"[verify] {args.repo} is not in a git repository", file=sys.stderr)
        return 2
    receipts = covering(repo)
    if args.json:
        print(json.dumps(receipts, ensure_ascii=False))
    for r in receipts if not args.json else ():
        where = "" if r["cwd"] == "." else f" (in {r['cwd']})"
        print(f"{'PASS' if r['exit'] == 0 else 'FAIL'} exit={r['exit']} {r['started_at']} on {r['host']}: {clip(r['command'])}{where}")
    if not receipts:
        if not args.json:
            print("no receipt covers the staged content")
        return 2
    return 1 if any(r["exit"] != 0 for r in receipts) else 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="verify", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run")
    run.add_argument("--tail", type=int, default=TAIL_LINES)
    run.add_argument("--sh", default="")
    run.add_argument("command", nargs=argparse.REMAINDER)
    status = sub.add_parser("status")
    status.add_argument("--repo", default=".")
    status.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "status":
        return cmd_status(args)
    if args.command[:1] == ["--"]:
        args.command = args.command[1:]
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
