#!/usr/bin/env python3
"""One line on the newest codex review and the checks of the agent a status line belongs to.

  harness-line.py line [--session ID] [--dir DIR] [--color]
        codex r2 · REVISE · 4m   ✓ 3 checks · 2m ago      (nothing when there is nothing to say)
  harness-line.py open review|checks [--session ID] [--dir DIR]
        the review's text, or the failing (else newest) check's log, in this computer's text app
  harness-line.py card [--session ID] [--dir DIR]
        the same two states on the Lever board card this pane works on (`leverctl board status`), or
        taken off it when there is nothing to say; does nothing without leverctl or a linked card
        with --evidence NAME --result pass|fail --at TREE, also records that check on the card for
        good (`leverctl board evidence`), over the last result of the same name

ID defaults to $CLAUDE_CODE_SESSION_ID and DIR to the current folder. The line holds only a verdict,
a round, counts and ages: a pane's screen can be on a phone. ~/.claude/state is only read; answers
of `verify.py status` are kept in ~/.cache/harness-line. Linux and macOS, Python 3.9+, no dependencies.
"""
import argparse
import calendar
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

WINDOW_SECONDS = 6 * 3600
VERIFY_TIMEOUT = 5
GIT_TIMEOUT = 2
OPENER_TIMEOUT = 10
LEVERCTL_TIMEOUT = 10
CARD_TIMEOUT = 3
EVIDENCE_TIMEOUT = 3
# codex-exec.sh starts a moment before it writes started_at.
PID_SLACK_SECONDS = 60
CACHE_DAYS = 7
REVIEW_CHARS = 200_000
EVENT_BYTES = 4_000_000
VERDICTS = ("APPROVED", "REVISE")

HOME = Path(os.environ.get("HOME") or Path.home())
STATE = HOME / ".claude/state"
VERIFY = HOME / ".claude/scripts/verify.py"
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache") / "harness-line"

RUN_NAME = re.compile(r"^(?P<key>.+)-(?P<start>\d{8}T\d{6}Z)-\d+\.status\.json$")
SESSION_KEY = re.compile(r"^review-[0-9a-f]+-([0-9a-f]{32})(?:-|$)")
CARD_NAME = re.compile(r"^[a-z0-9]{1,32}$")
CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
CARD_TONES = {"good": "ok", "bad": "bad", "busy": "busy"}
COLORS = {"good": "\033[32m", "bad": "\033[31m", "busy": "\033[33m", "plain": "\033[2m"}
RESET = "\033[0m"


def md5(text):
    return hashlib.md5(text.encode()).hexdigest()


def epoch(text, layout="%Y-%m-%dT%H:%M:%SZ"):
    try:
        return calendar.timegm(time.strptime(text, layout))
    except (TypeError, ValueError):
        return None


def age(seconds):
    minutes = max(0, int(seconds)) // 60
    if minutes < 1:
        return "now"
    return f"{minutes}m" if minutes < 60 else f"{minutes // 60}h"


def ago(seconds):
    text = age(seconds)
    return text if text == "now" else f"{text} ago"


def process_age(pid):
    """Seconds since the process started; None when it is gone."""
    result = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True)
    match = re.fullmatch(r"(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)", result.stdout.strip())
    if not match:
        return None
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def is_running(run, now):
    pid = run.get("pid")
    if run.get("state") != "running" or not isinstance(pid, int) or pid <= 0:
        return False
    lived = process_age(pid)
    return lived is not None and lived >= now - run["started"] - PID_SLACK_SECONDS


def belongs(run, named, session):
    """A run that names no session, in itself or its key, belongs to none."""
    return run["session"] == session if run.get("session") else named


def reviews(session, now):
    """The session's newest run per thread, newest first."""
    mine = md5(session) if session else None
    newest = {}
    try:
        names = os.listdir(STATE / "codex-live")
    except OSError:
        return []
    for name in names:
        match = RUN_NAME.match(name)
        if not match:
            continue
        key, started = match["key"], epoch(match["start"], "%Y%m%dT%H%M%SZ")
        owner = SESSION_KEY.match(key)
        named = bool(owner) and owner.group(1) == mine
        if key == "adhoc" or key.startswith("plan-") or started is None or started < now - WINDOW_SECONDS:
            continue
        if owner and not named and owner.group(1) != md5("manual"):
            continue
        if key in newest and newest[key]["started"] >= started:
            continue
        try:
            run = json.loads((STATE / "codex-live" / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(run, dict) and run.get("sandbox") == "read-only" and belongs(run, named, session):
            newest[key] = {**run, "started": started}
    return sorted(newest.values(), key=lambda run: run["started"], reverse=True)


def review_state(session, now):
    """(what the newest review says, when, how many others run, tone), or None."""
    runs = reviews(session, now)
    if not runs:
        return None
    newest = runs[0]
    number = newest.get("round")
    name = f"codex r{number}" if isinstance(number, int) else "codex"
    since = newest["started"]
    if is_running(newest, now):
        said, tone = "running", "busy"
    else:
        since = epoch(newest.get("ended_at")) or since
        verdict = newest.get("verdict")
        if verdict in VERDICTS:
            said, tone = verdict, "good" if verdict == "APPROVED" else "bad"
        else:
            said, tone = "failed" if newest.get("exit") else "ended", "plain"
    others = sum(is_running(run, now) for run in runs[1:])
    return f"{name} · {said}", since, others, tone


def review_part(session, now):
    """(text, tone) of the newest review, or None."""
    state = review_state(session, now)
    if not state:
        return None
    said, since, others, tone = state
    more = f" (+{others} running)" if others else ""
    return f"{said} · {age(now - since)}{more}", tone


def receipts_dir(repo):
    """verify.py's own answer, so that its key is not worked out twice."""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("verify", VERIFY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.receipts_dir(repo)


def checkout(directory):
    """(root, what the checks' answer depends on), or None where no check can have run."""
    if not VERIFY.is_file():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-path",
             "index", "HEAD"], capture_output=True, text=True, timeout=GIT_TIMEOUT)
        # Before the first commit git fails on HEAD, but has printed all three.
        root, index, head = result.stdout.splitlines()
        staged = os.stat(index)
        receipts = os.stat(receipts_dir(root))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return root, [head, staged.st_mtime_ns, staged.st_size, receipts.st_mtime_ns]


def cache_file(root):
    return CACHE / f"{md5(root)}.json"


def kept_checks(root, stamp):
    """The receipts kept for exactly this state of the checkout, or None."""
    try:
        kept = json.loads(cache_file(root).read_text(encoding="utf-8"))
        return kept["receipts"] if kept["stamp"] == stamp else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def ask_verify(root):
    """verify.py's receipts for the staged content, or None when it gave no answer in time."""
    process = subprocess.Popen([sys.executable, "-I", "-B", str(VERIFY), "status", "--repo", root, "--json"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               text=True, start_new_session=True)
    try:
        output, _ = process.communicate(timeout=VERIFY_TIMEOUT)
        return [{"exit": r["exit"], "ended": r["ended"], "log": r["log"]} for r in json.loads(output)]
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
    except (ValueError, KeyError, TypeError):
        pass
    return None


def refresh(directory):
    """Asks verify.py once for the checkout's present state; one at a time per checkout."""
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    found = checkout(directory)
    if not found:
        return
    root, stamp = found
    target = cache_file(root)
    with target.with_suffix(".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if kept_checks(root, stamp) is not None:
            return
        receipts = ask_verify(root)
        if receipts is None:
            return
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps({"stamp": stamp, "receipts": receipts}), encoding="utf-8")
        temporary.replace(target)
    for path in CACHE.iterdir():
        if path.stat().st_mtime < time.time() - CACHE_DAYS * 86400:
            path.unlink(missing_ok=True)


def counted_checks(receipts):
    failed = sum(r["exit"] != 0 for r in receipts)
    noun = "check" if len(receipts) == 1 else "checks"
    return (f"✗ {failed} of {len(receipts)} {noun}", "bad") if failed else (f"✓ {len(receipts)} {noun}", "good")


def checks_part(directory, now):
    """(text, tone) of the checks that cover the staged content, or None (also while they are asked)."""
    found = checkout(directory)
    if not found:
        return None
    root, stamp = found
    receipts = kept_checks(root, stamp)
    if receipts is None:
        subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "refresh", "--dir", root],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return None
    if not receipts:
        return None
    counted, tone = counted_checks(receipts)
    return f"{counted} · {ago(now - max(r['ended'] for r in receipts))}", tone


def line(session, directory, color):
    now = time.time()
    parts = [part for part in (review_part(session, now), checks_part(directory, now)) if part]
    return "   ".join(f"{COLORS[tone]}{text}{RESET}" if color else text for text, tone in parts)


def find_leverctl():
    return shutil.which("leverctl") or shutil.which(str(HOME / ".local/bin/leverctl"))


def linked_card(leverctl):
    """The card this pane works on, as leverctl shows it, or None. Lever answers only a process that
    runs in the pane."""
    if not os.environ.get("AIDE_TERMINAL_SOCKET") or (STATE / "lever-card-disabled").exists():
        return None
    try:
        shown = subprocess.run([leverctl, "board", "show", "--json"], stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, timeout=CARD_TIMEOUT)
        shown = json.loads(shown.stdout)
        name = shown["card"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None
    return shown if isinstance(name, str) and CARD_NAME.match(name) else None


def record(leverctl, known, check):
    """Writes the check on the card. Runs before this process leaves the pane, since leverctl finds
    the notes through it, and names no card, so that Lever refuses one that is finished."""
    # A card shown without the list comes from a leverctl that cannot record.
    if not isinstance(known, list) or any(
            isinstance(have, dict) and all(have.get(key) == value for key, value in check.items()) for have in known):
        return
    command = [leverctl, "board", "evidence", *(part for key, value in check.items() for part in (f"--{key}", value))]
    try:
        subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=EVIDENCE_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return


def card(session, directory, check):
    """Finds the pane's card and records the check, then leaves the rest to a process of its own."""
    leverctl = find_leverctl()
    shown = linked_card(leverctl) if leverctl else None
    if shown:
        name = shown["card"]
        if check:
            record(leverctl, shown.get("evidence"), check)
        subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "card", "--on", name, "--session", session,
                          "--dir", directory], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    return 0


def put_on_card(name, session, directory):
    """Sets or clears both states. One at a time per card, each reading the states once it is its
    turn, so the last to write has the newest."""
    leverctl = find_leverctl()
    if not leverctl:
        return 0
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (CACHE / f"card-{name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        send_states(leverctl, name, session, directory)
    return 0


def send_states(leverctl, name, session, directory):
    """Lever shows how old each state is, so no age is sent."""
    review = review_state(session, time.time())
    found = checkout(directory)
    receipts = ask_verify(found[0]) if found else []
    states = {"review": (review[0], review[3]) if review else None}
    # None is no answer from verify.py, so what the card says of the checks still stands.
    if receipts is not None:
        states["checks"] = counted_checks(receipts) if receipts else None
    for key, state in states.items():
        command = [leverctl, "board", "status", name, "--key", key]
        if state:
            text, tone = state
            command += ["--text", text, "--ttl", f"{WINDOW_SECONDS}s"]
            command += ["--tone", CARD_TONES[tone]] if tone in CARD_TONES else []
        else:
            command.append("--clear")
        try:
            subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=LEVERCTL_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            return


def inside_state(path):
    """The file with its links resolved, or None unless it is a file under ~/.claude/state."""
    try:
        real = Path(path).resolve(strict=True)
        real.relative_to(STATE.resolve())
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
    return real if real.is_file() else None


def review_text(events):
    """The run's last message as plain text, cut to REVIEW_CHARS."""
    text = ""
    with events.open("rb") as stream:
        for raw in stream:
            if b'"agent_message"' not in raw or len(raw) > EVENT_BYTES:
                continue
            try:
                item = json.loads(raw)["item"]
                if item["type"] == "agent_message":
                    text = str(item["text"])
            except (ValueError, KeyError, TypeError):
                continue
    return CONTROLS.sub("", text)[:REVIEW_CHARS]


def review_file(session):
    runs = reviews(session, time.time())
    events = inside_state(runs[0].get("events")) if runs else None
    text = review_text(events) if events else ""
    if not text:
        return None
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = CACHE / f"review-{md5(str(events))}.txt"
    target.unlink(missing_ok=True)
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
        stream.write(text)
    return target


def checks_file(directory):
    found = checkout(directory)
    receipts = ask_verify(found[0]) if found else None
    if not receipts:
        return None
    return inside_state(max(receipts, key=lambda r: (r["exit"] != 0, r["ended"]))["log"])


def show(path):
    command = ["open", "-t", str(path)] if sys.platform == "darwin" else ["xdg-open", str(path)]
    try:
        return subprocess.run(command, stdin=subprocess.DEVNULL, timeout=OPENER_TIMEOUT).returncode
    except subprocess.TimeoutExpired:
        return 0
    except OSError as error:
        print(f"[harness-line] {error}", file=sys.stderr)
        return 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness-line", description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=("line", "open", "card", "refresh"))
    parser.add_argument("what", nargs="?", choices=("review", "checks"))
    parser.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
    parser.add_argument("--dir", default=".")
    parser.add_argument("--on", metavar="CARD", help=argparse.SUPPRESS)
    parser.add_argument("--evidence", metavar="NAME")
    parser.add_argument("--result", choices=("pass", "fail"))
    parser.add_argument("--at", metavar="TREE")
    parser.add_argument("--color", action="store_true")
    args = parser.parse_args(argv)
    if (args.action == "open") != bool(args.what):
        parser.error("open takes review or checks; the others take neither")
    check = {"name": args.evidence, "result": args.result, "at": args.at} if args.evidence else None
    if check and not (args.result and args.at):
        parser.error("--evidence needs --result and --at")
    if args.action == "refresh":
        refresh(args.dir)
        return 0
    if args.action == "card":
        return put_on_card(args.on, args.session, args.dir) if args.on else card(args.session, args.dir, check)
    if args.action == "line":
        text = line(args.session, args.dir, args.color)
        if text:
            print(text)
        return 0
    path = review_file(args.session) if args.what == "review" else checks_file(args.dir)
    if not path:
        print(f"[harness-line] no {args.what} to open here", file=sys.stderr)
        return 1
    return show(path)


if __name__ == "__main__":
    sys.exit(main())
