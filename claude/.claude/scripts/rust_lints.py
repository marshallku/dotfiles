#!/usr/bin/env python3
"""Run the personal clippy lint set and report hits only on the lines a change adds.

    rust_lints.py check --worktree FILE [--timeout S]   lines of FILE changed since HEAD (edit-time sensor)
    rust_lints.py check --cached [--timeout S]          lines added by HEAD -> index (review gate)
    rust_lints.py template                              [workspace.lints] + profile + clippy.toml for a repo

Lints come from rust-lints/lints.toml beside this script and run as `-W clippy::<name>`, so a
repository's Cargo [lints] cannot lower them; a source `#[allow]`/`#[expect(.., reason = ..)]` can.
Compile errors are reported wherever they are, since a crate that does not compile yields no lints.

--cached checks a copy of the index (git checkout-index into a fixed per-repo path), one
`cargo clippy --all-targets` per package that has a staged .rs change, with the package's real target
dir, and records the result for pre-commit-gate in ~/.claude/state/rust-lints-<repo hash>-<index tree>.json.
Exit 0 clean · 1 findings, or a check that failed (timeout, cargo error, no clippy) · 2 only what this
host cannot verify (a file no target compiles here, a -sys crate without system libraries).

--worktree prints findings as `path:line:col: level[code]: message` and, on exit 2-4, a stderr line
`rust_lints: <reason>: ..`. Exit 0 clean · 1 findings · 2 could not verify (not compiled, cargo failed
without diagnostics, unreadable output) · 3 host lacks system libraries for a -sys crate · 4 clippy
unavailable · 124 timeout.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _staged_diff import DIFF_ARGS, GIT_CONFIG, parse_diff  # noqa: E402

CONFIG_DIR = Path(__file__).resolve().parent / "rust-lints"
STATE_DIR = Path.home() / ".claude" / "state"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "rust-lints"
CLIPPY_TOML_NAMES = ("clippy.toml", ".clippy.toml")
EXIT_CLEAN, EXIT_FINDINGS, EXIT_UNVERIFIED, EXIT_UNBUILDABLE, EXIT_NO_CLIPPY, EXIT_TIMEOUT = 0, 1, 2, 3, 4, 124
SYS_BUILD_FAILURE = re.compile(r"failed to run custom build command for `[^`]+-sys ")
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class Unverified(Exception):
    def __init__(self, code: int, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}")
        self.code, self.reason, self.detail = code, reason, detail


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    col: int
    level: str
    code: str
    message: str

    def render(self) -> str:
        return f"{self.path}:{self.line}:{self.col}: {self.level}[{self.code}]: {self.message}"


@dataclass
class ClippyRun:
    workspace_root: Path
    messages: list[dict] = field(default_factory=list)
    compiled: set[Path] = field(default_factory=set)
    stderr: str = ""
    returncode: int = 0


def load_lints() -> list[str]:
    lints, in_table = [], False
    for line in (CONFIG_DIR / "lints.toml").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line.startswith("["):
            in_table = line == "[lints.clippy]"
        elif in_table and (match := re.fullmatch(r'([a-z_]+)\s*=\s*"warn"', line)):
            lints.append(match.group(1))
    if not lints:
        raise Unverified(EXIT_UNVERIFIED, "no_lints", f"nothing under [lints.clippy] in {CONFIG_DIR / 'lints.toml'}")
    return lints


def git(cwd: Path, *args: str, env: dict | None = None) -> str:
    out = subprocess.run(["git", *GIT_CONFIG, *args], cwd=cwd, capture_output=True, text=True, env=env,
                         errors="surrogateescape")
    if out.returncode != 0:
        raise Unverified(EXIT_UNVERIFIED, "git_failed", f"git {' '.join(args[:2])}: {out.stderr.strip()[:300]}")
    return out.stdout


def nearest_manifest_dir(start: Path, stop: Path) -> Path | None:
    for directory in (start, *start.parents):
        if (directory / "Cargo.toml").is_file():
            return directory
        if directory == stop:
            return None
    return None


def clippy_conf_dir(package_dir: Path) -> Path:
    """Our clippy.toml, or the repository's own with our missing keys appended (clippy reads only one file)."""
    ours = (CONFIG_DIR / "clippy.toml").read_text()
    for directory in (package_dir, *package_dir.parents):
        found = next((directory / name for name in CLIPPY_TOML_NAMES if (directory / name).is_file()), None)
        if found is None:
            continue
        theirs = found.read_text()
        keys = set(re.findall(r"(?m)^\s*([A-Za-z0-9_-]+)\s*=", theirs))
        extra = [line for line in ours.splitlines() if line.split("=", 1)[0].strip() not in keys]
        merged = theirs.rstrip("\n") + "\n" + "\n".join(extra) + "\n"
        target = CACHE_DIR / hashlib.sha1(merged.encode()).hexdigest()[:16]
        target.mkdir(parents=True, exist_ok=True)
        (target / "clippy.toml").write_text(merged)
        return target
    return CONFIG_DIR


def run(cmd: list[str], cwd: Path, env: dict, timeout: float) -> subprocess.CompletedProcess[str]:
    """subprocess.run that kills the whole process group on timeout, so no rustc outlives us."""
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            errors="replace", start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise Unverified(EXIT_TIMEOUT, "timeout", f"{' '.join(cmd[:3])} exceeded {timeout:.0f}s in {cwd}")
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def workspace_root(package_dir: Path, env: dict, timeout: float) -> Path:
    out = run(["cargo", "locate-project", "--workspace", "--message-format", "plain"], package_dir, env, timeout)
    if out.returncode != 0:
        raise Unverified(EXIT_UNVERIFIED, "no_workspace", out.stderr.strip()[-300:])
    return Path(out.stdout.strip()).parent


def target_directory(package_dir: Path, timeout: float) -> Path:
    out = run(["cargo", "metadata", "--no-deps", "--format-version", "1"], package_dir, dict(os.environ), timeout)
    if out.returncode != 0:
        raise Unverified(EXIT_UNVERIFIED, "no_metadata", out.stderr.strip()[-300:])
    return Path(json.loads(out.stdout)["target_directory"])


def dep_info_sources(artifact: Path, root: Path) -> set[Path]:
    """Source files rustc read for one artifact, from the `.d` file cargo writes beside it."""
    dep_file = artifact.with_name(artifact.name.split(".", 1)[0].removeprefix("lib") + ".d")
    if not dep_file.is_file():
        return set()
    sources = set()
    for line in dep_file.read_text(errors="replace").splitlines():
        _, sep, deps = line.partition(": ")
        if not sep:
            continue
        for dep in re.split(r"(?<!\\) ", deps.strip()):
            if dep.endswith(".rs"):
                sources.add((root / dep.replace("\\ ", " ")).resolve())
    return sources


def run_clippy(package_dir: Path, lints: list[str], *, all_targets: bool, target_dir: Path | None,
               timeout: float) -> ClippyRun:
    env = {**os.environ, "CLIPPY_CONF_DIR": str(clippy_conf_dir(package_dir))}
    if target_dir is not None:
        env["CARGO_TARGET_DIR"] = str(target_dir)
    version = run(["cargo", "clippy", "--version"], package_dir, env, timeout)
    if version.returncode != 0:
        raise Unverified(EXIT_NO_CLIPPY, "clippy_unavailable", version.stderr.strip()[-300:])
    result = ClippyRun(workspace_root=workspace_root(package_dir, env, timeout))
    cmd = ["cargo", "clippy", "--message-format=json", *(["--all-targets"] if all_targets else []), "--"]
    cmd += [arg for lint in lints for arg in ("-W", f"clippy::{lint}")]
    # `-D warnings` (RUSTFLAGS, config, #![deny]) would turn every existing hit into an error in every file.
    cmd += ["--cap-lints", "warn"]
    out = run(cmd, package_dir, env, timeout)
    result.stderr, result.returncode = out.stderr, out.returncode
    for line in out.stdout.splitlines():
        if not line.startswith("{"):
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            raise Unverified(EXIT_UNVERIFIED, "bad_json", str(exc)) from exc
        if message.get("reason") == "compiler-message":
            result.messages.append(message["message"])
        elif message.get("reason") == "compiler-artifact":
            for filename in message.get("filenames", []):
                result.compiled |= dep_info_sources(Path(filename), result.workspace_root)
    return result


def classify(run_: ClippyRun, lints: set[str], to_repo_path) -> tuple[list[Finding], list[Finding], list[str]]:
    """(compile errors anywhere, our lint hits with a span, unknown lint names)."""
    errors, hits, unknown = [], [], []
    for message in run_.messages:
        code = (message.get("code") or {}).get("code") or ""
        primary = next((span for span in message.get("spans", []) if span.get("is_primary")), None)
        if code == "unknown_lints":
            unknown.append(message.get("message", ""))
            continue
        if primary is None:
            continue
        path = to_repo_path(run_.workspace_root / primary["file_name"])
        if path is None:
            continue
        finding = Finding(path, primary["line_start"], primary["column_start"], message["level"],
                          code or "E", message.get("message", "").splitlines()[0])
        if message["level"] == "error":
            errors.append(finding)
        elif code.removeprefix("clippy::") in lints and code.startswith("clippy::"):
            hits.append(finding)
    return dedupe(errors), dedupe(hits), sorted(set(unknown))


def dedupe(findings: list[Finding]) -> list[Finding]:
    return sorted(set(findings), key=lambda f: (f.path, f.line, f.col, f.code))


def on_changed_lines(hits: list[Finding], changed: dict[str, set[int]]) -> list[Finding]:
    return [hit for hit in hits if hit.line in changed.get(hit.path, set())]


def failure_without_diagnostics(run_: ClippyRun, errors: list[Finding]) -> None:
    if run_.returncode == 0 or errors:
        return
    if SYS_BUILD_FAILURE.search(run_.stderr) and "pkg-config" in run_.stderr:
        raise Unverified(EXIT_UNBUILDABLE, "host_unbuildable", SYS_BUILD_FAILURE.search(run_.stderr).group(0))
    raise Unverified(EXIT_UNVERIFIED, "cargo_failed", run_.stderr.strip()[-400:])


def worktree_changed_lines(file: Path) -> tuple[Path, dict[str, set[int]]]:
    """(repository root, {repo-relative path: changed line numbers}) for one edited file."""
    probe = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=file.parent, capture_output=True, text=True)
    lines_in_file = set(range(1, len(file.read_text(errors="replace").splitlines()) + 1))
    if probe.returncode != 0:
        anchor = Path(file.anchor)
        return anchor, {file.relative_to(anchor).as_posix(): lines_in_file}
    root = Path(probe.stdout.strip()).resolve()
    rel = file.resolve().relative_to(root).as_posix()
    tracked = subprocess.run(["git", "cat-file", "-e", f"HEAD:{rel}"], cwd=root, capture_output=True).returncode == 0
    if not tracked:
        return root, {rel: lines_in_file}
    added = parse_diff(git(root, *DIFF_ARGS, "HEAD", "--", rel)).added
    return root, {rel: set(added.get(rel, []))}


def repo_path_mapper(base: Path, prefix: Path):
    """Map an absolute path under `prefix` (repo or snapshot) to a repo-relative path; None outside it."""
    prefix = prefix.resolve()

    def to_repo_path(path: Path) -> str | None:
        try:
            return path.resolve().relative_to(prefix).as_posix()
        except ValueError:
            return None
    return to_repo_path


def check_worktree(file: Path, timeout: float) -> int:
    lints = load_lints()
    file = file.resolve()
    root, changed = worktree_changed_lines(file)
    package_dir = nearest_manifest_dir(file.parent, root)
    if package_dir is None:
        raise Unverified(EXIT_UNVERIFIED, "no_manifest", str(file))
    run_ = run_clippy(package_dir, lints, all_targets=False, target_dir=None, timeout=timeout)
    errors, hits, unknown = classify(run_, set(lints), repo_path_mapper(root, root))
    failure_without_diagnostics(run_, errors)
    for name in unknown:
        print(f"rust_lints: {name}", file=sys.stderr)
    findings = errors + on_changed_lines(hits, changed)
    if findings:
        print("\n".join(f.render() for f in findings))
        return EXIT_FINDINGS
    if file not in run_.compiled:
        raise Unverified(EXIT_UNVERIFIED, "not_compiled", f"{file} is not part of the default build of {package_dir}")
    return EXIT_CLEAN


def frozen_index_env(root: Path, scratch: Path) -> dict:
    """Env pointing git at a private copy of the index, so diff, checkout and tree agree on one state."""
    index = Path(git(root, "rev-parse", "--git-path", "index").strip())
    index = index if index.is_absolute() else root / index
    copy = scratch / "index"
    if index.is_file():
        shutil.copyfile(index, copy)
    return {**os.environ, "GIT_INDEX_FILE": str(copy)}


def staged_rust_paths(root: Path, env: dict) -> set[str]:
    """Every .rs path a staged change touches, old and new side, renames and mode changes included."""
    tokens = git(root, "diff", "--cached", "--name-status", "-z", "-M", env=env).split("\0")
    paths, i = set(), 0
    while i < len(tokens) and tokens[i]:
        count = 2 if tokens[i][0] in "RC" else 1
        paths.update(tokens[i + 1:i + 1 + count])
        i += 1 + count
    return {path for path in paths if path.endswith(".rs")}


def snapshot_dir(root: Path) -> Path:
    """A fixed checkout path per repository, so cargo reuses one set of artifacts instead of adding one per run."""
    return CACHE_DIR / "snapshots" / hashlib.md5(str(root).encode()).hexdigest()[:12]


def head_tree(root: Path) -> str:
    out = subprocess.run(["git", "rev-parse", "--verify", "HEAD^{tree}"], cwd=root, capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else EMPTY_TREE


def marker_path(root: Path, tree: str) -> Path:
    repo_hash = hashlib.md5(str(root).encode()).hexdigest()[:12]
    return STATE_DIR / f"rust-lints-{repo_hash}-{tree}.json"


def added_allow_lines(root: Path, added: dict[str, list[int]], lints: list[str]) -> list[str]:
    pattern = re.compile(r"#!?\[\s*allow\s*\([^)]*\bclippy::(" + "|".join(lints) + r")\b")
    found = []
    for path, linenos in added.items():
        if not path.endswith(".rs"):
            continue
        lines = git(root, "show", f":{path}").splitlines()
        found += [f"{path}:{n}: {lines[n - 1].strip()}" for n in linenos if n <= len(lines) and pattern.search(lines[n - 1])]
    return found


def check_cached(timeout: float) -> int:
    """0 clean · 1 findings or a check that failed (gate blocks) · 2 only host limits (gate accepts)."""
    lints = load_lints()
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    base = head_tree(root)
    errors: list[Finding] = []
    hits: list[Finding] = []
    failed: list[str] = []
    unverified: list[str] = []
    with tempfile.TemporaryDirectory(prefix="rust-lints-") as scratch:
        index_env = frozen_index_env(root, Path(scratch))
        tree = git(root, "write-tree", env=index_env).strip()
        diff = parse_diff(git(root, *DIFF_ARGS, "--cached", "-M", env=index_env))
        added = {path: set(lines) for path, lines in diff.added.items() if path.endswith(".rs")}
        touched = staged_rust_paths(root, index_env)
        snapshot = snapshot_dir(root)
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        with open(snapshot.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if touched:
                shutil.rmtree(snapshot, ignore_errors=True)
                git(root, "checkout-index", "-a", "-f", f"--prefix={snapshot}/", env=index_env)
            packages: dict[Path, set[str]] = {}
            for path in sorted(touched):
                package = nearest_manifest_dir((snapshot / path).parent, snapshot)
                if package is None:
                    unverified.append(f"{path}: no Cargo.toml above it")
                    continue
                packages.setdefault(package, set()).add(path)
            to_repo_path = repo_path_mapper(root, snapshot)
            for package, paths in sorted(packages.items()):
                real_package = root / package.relative_to(snapshot)
                label = real_package.relative_to(root).as_posix() or "."
                try:
                    target = target_directory(real_package, timeout) if real_package.is_dir() else None
                    run_ = run_clippy(package, lints, all_targets=True, target_dir=target, timeout=timeout)
                    package_errors, package_hits, unknown = classify(run_, set(lints), to_repo_path)
                    failure_without_diagnostics(run_, package_errors)
                except Unverified as exc:
                    bucket = unverified if exc.code == EXIT_UNBUILDABLE else failed
                    bucket.append(f"{label}: {exc.reason}: {exc.detail}")
                    continue
                errors += package_errors
                hits += on_changed_lines(package_hits, added)
                unverified += [f"unknown lint ({name})" for name in unknown]
                if package_errors:
                    continue
                compiled = {to_repo_path(path) for path in run_.compiled}
                unverified += [f"{path}: not compiled by any target of this package on this host"
                               for path in sorted(paths & set(added)) if path not in compiled]

    errors, hits = dedupe(errors), dedupe(hits)
    result = EXIT_FINDINGS if errors or hits or failed else EXIT_UNVERIFIED if unverified else EXIT_CLEAN
    if not touched:
        print("Nothing to check: no staged .rs change.")
    if errors:
        print("Compile errors (any file; a crate that does not compile yields no lints):")
        print("\n".join(f"  {f.render()}" for f in errors))
    if hits:
        print("Lint findings on staged lines (fix, or `#[expect(clippy::<lint>, reason = \"..\")]`):")
        print("\n".join(f"  {f.render()}" for f in hits))
    if failed:
        print("Could not check (blocks the commit; fix the cause and rerun):")
        print("\n".join(f"  {line}" for line in failed))
    if unverified:
        print("Not verified on this host (accepted):")
        print("\n".join(f"  {line}" for line in unverified))
    allows = added_allow_lines(root, diff.added, lints)
    if allows:
        print("Added allow() for a personal lint (advisory; prefer #[expect(.., reason = ..)]):")
        print("\n".join(f"  {line}" for line in allows))
    if result == EXIT_CLEAN:
        print("Clean: no compile errors and no personal-lint hits on staged lines.")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    marker_path(root, tree).write_text(json.dumps({
        "version": 1, "repo": str(root), "tree": tree, "base": base, "result": result, "unverified": unverified,
    }))
    return result


def template() -> int:
    lints = load_lints()
    print("# Cargo.toml (workspace root); each member adds `[lints] workspace = true`")
    print("[workspace.lints.clippy]")
    print("\n".join(f'{lint} = "warn"' for lint in lints))
    print("\n[profile.release]\noverflow-checks = true\n")
    print("# clippy.toml (workspace root)")
    print((CONFIG_DIR / "clippy.toml").read_text().rstrip("\n"))
    return EXIT_CLEAN


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check")
    mode = check.add_mutually_exclusive_group(required=True)
    mode.add_argument("--worktree", type=Path, metavar="FILE")
    mode.add_argument("--cached", action="store_true")
    check.add_argument("--timeout", type=float, default=600)
    sub.add_parser("template")
    args = parser.parse_args()
    if shutil.which("cargo") is None and args.command == "check":
        print("rust_lints: no_cargo: cargo is not on PATH", file=sys.stderr)
        return EXIT_UNVERIFIED
    try:
        if args.command == "template":
            return template()
        return check_cached(args.timeout) if args.cached else check_worktree(args.worktree, args.timeout)
    except Unverified as exc:
        print(f"rust_lints: {exc.reason}: {exc.detail}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
