#!/usr/bin/env python3
"""One Lever status item for what the harness is waiting on, across every session on this machine.

  lever-status.py push    set the item (`leverctl status-item set harness …`), or clear it when quiet
  lever-status.py show    print the same thing

  ⟳ codex reviews running · ↩ sessions whose newest review in
  a checkout says REVISE · ✗ checkouts
  whose newest verify.py run failed. The tooltip names them. Only the last WINDOW_HOURS count.

Callers run it in the background; it does nothing without leverctl or with
~/.claude/state/lever-status-disabled. Linux and macOS, Python 3.9+, no dependencies.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

WINDOW_HOURS = 6
ITEM_ID = "harness"
TOOLTIP_CHARS = 200
LEVERCTL_TIMEOUT = 10
HOME = Path(os.environ.get("HOME", str(Path.home())))
STATE = HOME / ".claude/state"


def recent_json(pattern):
    cutoff = time.time() - WINDOW_HOURS * 3600
    for path in STATE.glob(pattern):
        try:
            if path.stat().st_mtime >= cutoff:
                record = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(record, dict):
                    yield record
        except (OSError, ValueError):
            continue


def alive(pid):
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False
    return True


def reviews():
    """(folders with a review running, folders whose newest review says REVISE), one per session and
    checkout: a session that reviews its next unit has committed or dropped the one before."""
    newest = {}
    for run in recent_json("codex-live/*.status.json"):
        key = run.get("thread_key") or ""
        if key.startswith("review-") and run.get("started_at", "") >= newest.get(key, {}).get("started_at", ""):
            newest[key] = run
    running, revise = [], []
    for run in newest.values():
        folder = Path(run.get("cwd") or "?")
        if run.get("state") == "running":
            if alive(run.get("pid")):
                running.append(folder.name)
        elif run.get("verdict") == "REVISE" and folder.is_dir():
            revise.append(folder.name)
    return running, revise


def failing_checks():
    """Checkouts whose newest run failed: a command that was since given up must not count for hours."""
    newest = {}
    for receipt in recent_json("verify/*/*.json"):
        key = receipt.get("repo")
        if receipt.get("ended", 0) >= newest.get(key, {}).get("ended", 0):
            newest[key] = receipt
    return [Path(r["repo"]).name for r in newest.values() if r.get("exit") and Path(r.get("repo") or "/nonexistent").is_dir()]


def summary():
    """(text, tooltip), both empty when nothing waits."""
    running, revise = reviews()
    groups = (("⟳", "reviewing", running), ("↩", "to revise", revise), ("✗", "checks failing", failing_checks()))
    text = " ".join(f"{mark}{len(names)}" for mark, _, names in groups if names)
    tooltip = " · ".join(f"{label}: {', '.join(sorted(set(names)))}" for _, label, names in groups if names)
    return text, tooltip if len(tooltip) <= TOOLTIP_CHARS else tooltip[: TOOLTIP_CHARS - 1] + "…"


def push():
    leverctl = shutil.which("leverctl") or shutil.which(str(HOME / ".local/bin/leverctl"))
    if not leverctl or (STATE / "lever-status-disabled").exists():
        return 0
    text, tooltip = summary()
    command = ([leverctl, "status-item", "set", ITEM_ID, text, "--tooltip", tooltip, "--ttl", f"{WINDOW_HOURS}h"]
               if text else [leverctl, "status-item", "clear", ITEM_ID])
    try:
        return subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=LEVERCTL_TIMEOUT).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 1


def main(argv):
    if argv[1:] == ["push"]:
        return push()
    if argv[1:] == ["show"]:
        text, tooltip = summary()
        print(f"{text}\n{tooltip}" if text else "quiet")
        return 0
    print("usage: lever-status.py push|show", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
