#!/usr/bin/env python3
"""Mutate the production lines the staged diff adds and report the mutants the tests let live.

    mutate_changed.py --cmd "<test command>" [--max N] [--budget SECONDS] [--timeout SECONDS]
    mutate_changed.py --dry-run
    mutate_changed.py --restore

Each mutant flips one operator on one staged line (== / !=, < / <=, && / ||, true / false, a
dropped negation, +1 / -1), is written in place, and `--cmd` runs from the repo root. A file is
mutated only when its working copy equals the index, so the result describes what will be
committed. The original is backed up under ~/.claude/state/mutate-backup/ before every write and
restored afterwards, also on SIGINT/SIGTERM; `--restore` recovers from a killed run.

stdout: surviving mutants and a one-line tally, never a score.
Exit 0 none survived or nothing to mutate, 1 survivors, 2 could not measure (baseline fails,
leftover backup, file or index changed during the run).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

CODE_EXTENSIONS = {
    ".rs", ".go", ".swift", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".sh", ".kt", ".java",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".cs",
}
TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|spec|testdata|fixtures?|Tests)/"
    r"|_test\.go$|\.(test|spec)\.[cm]?[jt]sx?$|Tests?\.swift$|(^|/)test_[^/]*\.py$|_test\.py$"
)
HASH_COMMENT_EXTENSIONS = {".py", ".sh"}
TRIPLE_QUOTE_EXTENSIONS = {".py", ".swift"}
SINGLE_QUOTE_STRING_EXTENSIONS = {".py", ".sh", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
BACKTICK_STRING_EXTENSIONS = {".go", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}

OPERATORS: list[tuple[str, re.Pattern[str], str]] = [
    ("=== → !==", re.compile(r"(?<![=!<>])===(?!=)"), "!=="),
    ("!== → ===", re.compile(r"!==(?!=)"), "==="),
    ("== → !=", re.compile(r"(?<![=!<>])==(?!=)"), "!="),
    ("!= → ==", re.compile(r"!=(?!=)"), "=="),
    ("<= → <", re.compile(r"(?<![<>=!-])<=(?![=>])"), "<"),
    (">= → >", re.compile(r"(?<![<>=!-])>=(?!=)"), ">"),
    ("< → <=", re.compile(r"(?<= )<(?= )"), "<="),
    ("> → >=", re.compile(r"(?<= )>(?= )"), ">="),
    ("&& → ||", re.compile(r"&&"), "||"),
    ("|| → &&", re.compile(r"\|\|"), "&&"),
    ("true → false", re.compile(r"\btrue\b"), "false"),
    ("false → true", re.compile(r"\bfalse\b"), "true"),
    ("True → False", re.compile(r"\bTrue\b"), "False"),
    ("False → True", re.compile(r"\bFalse\b"), "True"),
    ("drop !", re.compile(r"(?<![\w)\]!=])!(?=[\w(])"), ""),
    ("drop not", re.compile(r"\bnot\s+"), ""),
    ("+ 1 → - 1", re.compile(r"(?<= )\+ 1\b"), "- 1"),
    ("- 1 → + 1", re.compile(r"(?<= )- 1\b"), "+ 1"),
]

# In shell, ` > ` and ` < ` are redirections; `>=` would write a file named `=`.
SHELL_REDIRECT_OPERATORS = {"< → <=", "> → >="}

UNVIABLE = re.compile(
    r"error\[E\d{4}\]|could not compile|\[build failed\]|\[setup failed\]|error TS\d+"
    r"|SyntaxError|IndentationError|compile command failed|emit-module command failed|syntax error"
)
ENV_ERROR = re.compile(
    r"address already in use|can't assign requested address|too many open files"
    r"|resource temporarily unavailable",
    re.IGNORECASE,
)
ENV_RETRIES = 2
OUTPUT_TAIL_CHARS = 4000


@dataclass(frozen=True)
class Mutant:
    path: str
    line: int
    operator: str
    original: str
    mutated: str


class MeasureError(Exception):
    pass


def git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=check)


def repo_root() -> Path:
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if out.returncode != 0:
        raise MeasureError("not inside a git repository")
    return Path(out.stdout.strip())


def backup_dir(root: Path) -> Path:
    digest = hashlib.sha1(str(root).encode()).hexdigest()[:12]
    return Path.home() / ".claude" / "state" / "mutate-backup" / digest


def staged_added_lines(root: Path) -> dict[str, list[int]]:
    diff = git(
        root, "diff", "--cached", "-U0", "--no-color", "--no-ext-diff", "--diff-filter=AM",
        "--src-prefix=a/", "--dst-prefix=b/", "--inter-hunk-context=0",
    ).stdout
    added: dict[str, list[int]] = {}
    path = None
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else None
            continue
        hunk = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", raw)
        if hunk and path:
            start, count = int(hunk.group(1)), int(hunk.group(2) or "1")
            added.setdefault(path, []).extend(range(start, start + count))
    return added


def is_production_code(path: str) -> bool:
    return Path(path).suffix in CODE_EXTENSIONS and not TEST_PATH.search(path)


def has_unstaged_edits(root: Path, path: str) -> bool:
    return git(root, "diff", "--quiet", "--", path, check=False).returncode != 0


def mask_line(line: str, suffix: str) -> str:
    """Return `line` with string literal contents and trailing comments replaced by NULs."""
    quotes = {'"'}
    if suffix in SINGLE_QUOTE_STRING_EXTENSIONS:
        quotes.add("'")
    if suffix in BACKTICK_STRING_EXTENSIONS:
        quotes.add("`")
    out = []
    quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\" and i + 1 < len(line):
                out.append("\0\0")
                i += 2
                continue
            out.append(ch if ch == quote else "\0")
            quote = None if ch == quote else quote
        elif ch in quotes:
            quote = ch
            out.append(ch)
        elif line.startswith("//", i) or (ch == "#" and suffix in HASH_COMMENT_EXTENSIONS):
            out.append("\0" * (len(line) - i))
            break
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def is_comment(stripped: str, suffix: str) -> bool:
    if stripped.startswith(("//", "/*", "*")):
        return True
    return stripped.startswith("#") and (suffix in HASH_COMMENT_EXTENSIONS or stripped.startswith("#["))


def mutants_for_line(path: str, lineno: int, line: str) -> list[Mutant]:
    suffix = Path(path).suffix
    if not line.strip() or is_comment(line.strip(), suffix):
        return []
    masked = mask_line(line, suffix)
    found = []
    taken: set[int] = set()
    for name, pattern, replacement in OPERATORS:
        if suffix == ".sh" and name in SHELL_REDIRECT_OPERATORS:
            continue
        for match in pattern.finditer(masked):
            span = set(range(match.start(), match.end()))
            if span & taken:
                continue
            taken |= span
            mutated = line[: match.start()] + replacement + line[match.end() :]
            found.append(Mutant(path, lineno, name, line.strip(), mutated))
    return found


def multiline_string_lines(lines: list[str], suffix: str) -> set[int]:
    """Line numbers inside or opening/closing a triple-quoted string (Python docstrings, Swift)."""
    if suffix not in TRIPLE_QUOTE_EXTENSIONS:
        return set()
    inside: set[int] = set()
    delimiter = None
    for lineno, line in enumerate(lines, start=1):
        if delimiter:
            inside.add(lineno)
            if delimiter in line:
                delimiter = None
            continue
        for candidate in ('"""', "'''"):
            if line.count(candidate) % 2 == 1:
                delimiter = candidate
            if candidate in line:
                inside.add(lineno)
    return inside


def rust_test_module_start(lines: list[str]) -> int:
    for index, line in enumerate(lines, start=1):
        if line.strip() == "#[cfg(test)]":
            return index
    return len(lines) + 1


def collect_mutants(root: Path) -> tuple[list[Mutant], list[str]]:
    mutants: dict[str, list[Mutant]] = {}
    skipped_files = []
    for path, linenos in staged_added_lines(root).items():
        if not is_production_code(path):
            continue
        if has_unstaged_edits(root, path):
            skipped_files.append(path)
            continue
        if (root / path).is_symlink():
            continue
        lines = (root / path).read_text(encoding="utf-8", errors="surrogateescape").splitlines()
        test_start = rust_test_module_start(lines) if path.endswith(".rs") else len(lines) + 1
        string_lines = multiline_string_lines(lines, Path(path).suffix)
        for lineno in linenos:
            if lineno < test_start and lineno <= len(lines) and lineno not in string_lines:
                mutants.setdefault(path, []).extend(mutants_for_line(path, lineno, lines[lineno - 1]))
    return interleave(list(mutants.values())), skipped_files


def interleave(groups: list[list[Mutant]]) -> list[Mutant]:
    """Round-robin across files so a cap samples every changed file."""
    ordered = []
    for index in range(max((len(g) for g in groups), default=0)):
        ordered.extend(group[index] for group in groups if index < len(group))
    return ordered


class InPlaceMutation:
    """Writes one mutant, keeping a backup that `--restore` can apply if this process dies."""

    def __init__(self, root: Path, mutant: Mutant):
        self.root = root
        self.mutant = mutant
        self.target = root / mutant.path
        self.backups = backup_dir(root)
        self.original = b""
        self.mutated = b""

    def apply(self) -> None:
        self.original = self.target.read_bytes()
        lines = self.original.decode("utf-8", errors="surrogateescape").splitlines(keepends=True)
        old = lines[self.mutant.line - 1]
        ending = old[len(old.rstrip("\r\n")) :]
        lines[self.mutant.line - 1] = self.mutant.mutated + ending
        mutated = "".join(lines).encode("utf-8", errors="surrogateescape")
        self.backups.mkdir(parents=True, exist_ok=True)
        atomic_write(self.backups / "original", self.original)
        atomic_write(self.backups / "meta.json", json.dumps({
            "path": str(self.target),
            "mutated_sha1": hashlib.sha1(mutated).hexdigest(),
        }).encode())
        self.mutated = mutated
        try:
            atomic_write(self.target, mutated, expect=self.original)
        except MeasureError:
            self.mutated = b""
            clear_backup(self.backups)
            raise

    def restore(self) -> None:
        if not self.mutated:
            return
        current = self.target.read_bytes()
        if current == self.original:
            clear_backup(self.backups)
            self.mutated = b""
            return
        edited = MeasureError(
            f"{self.mutant.path} changed during the run; original kept in {self.backups}, run --restore"
        )
        if current != self.mutated:
            raise edited
        try:
            atomic_write(self.target, self.original, expect=self.mutated)
        except MeasureError:
            raise edited from None
        clear_backup(self.backups)
        self.mutated = b""


def atomic_write(path: Path, data: bytes, expect: bytes | None = None) -> None:
    """Replace `path` whole, so a signal or kill never leaves it half-written.

    With `expect`, raise MeasureError instead of replacing when `path` no longer holds those bytes
    once the replacement is staged.
    """
    descriptor, staging = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".mutate-tmp")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        if path.exists():
            os.chmod(staging, path.stat().st_mode)
        if expect is not None and path.read_bytes() != expect:
            raise MeasureError(f"{path.name} was edited during the run; results would not describe the staged change")
        os.replace(staging, path)
    except BaseException:
        Path(staging).unlink(missing_ok=True)
        raise


def lock_backups(root: Path):
    """Hold an exclusive lock on this repo's backup slot for the life of the returned file."""
    directory = backup_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    handle = open(directory / "lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise MeasureError("another mutate_changed run is active in this repository") from None
    return handle


def clear_backup(directory: Path) -> None:
    for name in ("original", "meta.json"):
        (directory / name).unlink(missing_ok=True)


def restore_leftover(root: Path) -> int:
    directory = backup_dir(root)
    meta_file = directory / "meta.json"
    if not meta_file.exists():
        print("No leftover mutation to restore.")
        return 0
    meta = json.loads(meta_file.read_text())
    target = Path(meta["path"])
    current = target.read_bytes() if target.exists() else b""
    if current == (directory / "original").read_bytes():
        clear_backup(directory)
        print(f"{target} already holds the original; cleared the backup.")
        return 0
    if hashlib.sha1(current).hexdigest() != meta["mutated_sha1"]:
        print(f"{target} no longer holds the mutant; original left in {directory}/original for manual review.")
        return 2
    atomic_write(target, (directory / "original").read_bytes(), expect=current)
    clear_backup(directory)
    print(f"Restored {target}.")
    return 0


def run_command(root: Path, cmd: str, timeout: float) -> tuple[str, str]:
    """Return (outcome, output tail); outcome is passed, failed or timeout."""
    # A same-length mutant written within the baseline's mtime second would reuse its .pyc.
    pycache = tempfile.TemporaryDirectory(prefix="mutate-pycache-")
    process = subprocess.Popen(
        cmd, shell=True, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        errors="replace", start_new_session=True, env={**os.environ, "PYTHONPYCACHEPREFIX": pycache.name},
    )
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        return "timeout", output[-OUTPUT_TAIL_CHARS:]
    except BaseException:
        os.killpg(process.pid, signal.SIGKILL)
        raise
    finally:
        pycache.cleanup()
    return ("passed" if process.returncode == 0 else "failed"), output[-OUTPUT_TAIL_CHARS:]


def classify(root: Path, cmd: str, timeout: float) -> str:
    for _ in range(ENV_RETRIES + 1):
        outcome, output = run_command(root, cmd, timeout)
        if outcome == "passed":
            return "lived"
        if outcome == "timeout":
            return "timeout"
        if UNVIABLE.search(output):
            return "unviable"
        if not ENV_ERROR.search(output):
            return "killed"
    return "env_error"


def index_tree(root: Path) -> str:
    return git(root, "write-tree").stdout.strip()


def assert_snapshot(root: Path, tree: str, path: str) -> None:
    if index_tree(root) != tree:
        raise MeasureError("the index changed during the run; results would not describe the staged change")
    if has_unstaged_edits(root, path):
        raise MeasureError(f"{path} was edited during the run; results would not describe the staged change")


def measure(root: Path, args: argparse.Namespace) -> int:
    if (backup_dir(root) / "meta.json").exists():
        raise MeasureError(f"a previous run left a mutated file; run `{Path(__file__).name} --restore` first")
    tree = index_tree(root)
    mutants, skipped_files = collect_mutants(root)
    for path in skipped_files:
        print(f"Skipped {path}: unstaged edits, so the working copy is not what gets committed.")
    if not mutants:
        print("Nothing to mutate in the staged production code.")
        return 0
    if args.dry_run:
        for mutant in mutants:
            print(f"- {mutant.path}:{mutant.line} `{mutant.operator}` — `{mutant.original}`")
        return 0

    started = time.monotonic()
    outcome, output = run_command(root, args.cmd, args.baseline_timeout)
    baseline_seconds = time.monotonic() - started
    if outcome != "passed":
        print(f"Baseline `{args.cmd}` did not pass ({outcome}); nothing measured.\n\n{output}")
        return 2
    timeout = args.timeout or max(60.0, baseline_seconds * 3)

    selected = mutants[: args.max]
    tally = {"killed": 0, "timeout": 0, "unviable": 0, "env_error": 0}
    survivors: list[Mutant] = []
    not_run = 0
    deadline = started + args.budget
    current: InPlaceMutation | None = None

    def interrupted(signum, _frame):
        if current:
            current.restore()
        sys.exit(128 + signum)

    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    for mutant in selected:
        if time.monotonic() > deadline:
            not_run += 1
            continue
        assert_snapshot(root, tree, mutant.path)
        current = InPlaceMutation(root, mutant)
        try:
            current.apply()
            result = classify(root, args.cmd, timeout)
        finally:
            current.restore()
        current = None
        if result == "lived":
            survivors.append(mutant)
        else:
            tally[result] += 1

    if index_tree(root) != tree:
        print("The index changed during the run; re-check that no mutant was staged (git diff --cached).")
        return 2
    report(survivors, tally, len(mutants) - len(selected), not_run, args)
    return 1 if survivors else 0


def report(survivors: list[Mutant], tally: dict[str, int], over_cap: int, not_run: int,
           args: argparse.Namespace) -> None:
    if survivors:
        print(f"## Surviving mutants ({len(survivors)})\n")
        for mutant in survivors:
            print(f"- {mutant.path}:{mutant.line} `{mutant.operator}` — `{mutant.original}`")
        print()
    parts = [f"{count} {name.replace('_', ' ')}" for name, count in tally.items() if count]
    print(f"Tests: `{args.cmd}`. Caught: {', '.join(parts) or 'none'}.", end="")
    if over_cap:
        print(f" {over_cap} not run (over --max {args.max}).", end="")
    if not_run:
        print(f" {not_run} not run (over --budget {args.budget}s).", end="")
    print()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cmd", help="test command that should catch a regression in the staged change")
    parser.add_argument("--max", type=int, default=15, help="mutants to run at most (default 15)")
    parser.add_argument("--budget", type=float, default=600, help="seconds after which no new mutant starts")
    parser.add_argument("--timeout", type=float, default=0, help="seconds per mutant (default 3x baseline, min 60)")
    parser.add_argument("--baseline-timeout", type=float, default=600, help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="list the mutants without running anything")
    parser.add_argument("--restore", action="store_true", help="put back a file a killed run left mutated")
    args = parser.parse_args(argv)
    if not (args.cmd or args.dry_run or args.restore):
        parser.error("--cmd is required unless --dry-run or --restore")
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    try:
        root = repo_root()
        with lock_backups(root):
            return restore_leftover(root) if args.restore else measure(root, args)
    except MeasureError as error:
        print(f"mutate_changed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
