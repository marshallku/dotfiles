#!/usr/bin/env python3
"""Git worktrees that cost little to make and go away when their work is over. Linux and macOS.

  worktrees.py new <branch> [--repo DIR] [--from REF] [--path DIR]
        a worktree beside the repo, its target/ and npm node_modules/ copy-on-write clones of the
        main checkout's (skipped where the filesystem cannot clone); prints the path
  worktrees.py done <path>...
        remove a worktree whose work is over; exit 1 when one was kept
  worktrees.py gc [--apply] [--tsv]
        every linked worktree under the roots: remove the idle ones; then drop stale Rust
        incremental caches. A dry run without --apply.
  worktrees.py landed [--repo DIR]
        worktrees of the repo whose work looks landed, each named once per HEAD; removes nothing,
        because only whoever works there knows whether more is coming (~/save.sh runs it)
  worktrees.py attic [--repo DIR]
        snapshots of removed worktrees; `git worktree add <dir> <ref>` brings one back

Removal loses nothing git can hold: uncommitted and untracked files, and commits no branch has, go
to refs/worktree-attic/<name>-<time> first. A worktree is kept when it is locked, in the middle of a
merge or rebase, open in a process, or holds something a snapshot would miss (an ignored file that is
neither regenerable nor the same as the main checkout's, a nested repository, a submodule).

Idle means no file changed for IDLE_DAYS. `git worktree lock` keeps one for good.

Roots: ~/.config/reap-disk/worktree-roots, one directory per line (default ~/dev ~/workspace).
"""
import argparse
import contextlib
import fcntl
import filecmp
import fnmatch
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

IDLE_DAYS = 7
INCREMENTAL_IDLE_DAYS = 2
DAY = 86400
ATTIC = "refs/worktree-attic"
NOTICE = "landed-notice"
CARGO_LOCKS = (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock")
IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply")
REGENERABLE = (
    "target", "node_modules", "build", "dist", "DerivedData", "coverage", "test-results", "__pycache__",
    ".astro", ".next", ".turbo", ".build", ".gradle", ".venv", ".pytest_cache", ".ruff_cache", ".mypy_cache",
    ".DS_Store", "*.xcodeproj", "*.tsbuildinfo", "*.pyc", "next-env.d.ts",
)
SKIPPED_IN_SEARCH = {"node_modules", ".git", "target", "build", "DerivedData"}


class Kept(Exception):
    """Why a worktree must stay."""


def git(cwd, *args, env=None, check=True):
    # --no-optional-locks: a scan must not take the index lock an agent's own git may want.
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), *args], capture_output=True,
                            text=True, errors="surrogateescape", env={**os.environ, **(env or {})})
    if check and result.returncode != 0:
        raise Kept(f"git {args[0]} failed: {result.stderr.strip()[:200]}")
    return result.stdout if result.returncode == 0 else ""


def nul_list(text):
    return [item for item in text.split("\0") if item]


def linked_worktrees(repo):
    """(path, attributes) of every linked worktree of repo whose directory exists."""
    found = []
    for block in git(repo, "worktree", "list", "--porcelain", check=False).split("\n\n")[1:]:
        fields = dict(line.partition(" ")[::2] for line in block.splitlines() if line)
        if "worktree" in fields and os.path.isdir(fields["worktree"]):
            found.append((Path(fields["worktree"]), fields))
    return found


def main_checkout(worktree):
    return Path(git(worktree, "worktree", "list", "--porcelain").splitlines()[0].partition(" ")[2])


def open_paths():
    """Resolved paths this user's processes have open or work in; None when that cannot be told."""
    if sys.platform.startswith("linux"):
        paths = set()
        for link in list(Path("/proc").glob("[0-9]*/cwd")) + list(Path("/proc").glob("[0-9]*/fd/*")):
            with contextlib.suppress(OSError):
                paths.add(os.readlink(link))
        return paths
    if not shutil.which("lsof"):
        return None
    result = subprocess.run(["lsof", "-nP", "-w", "-u", str(os.getuid()), "-Fn"], capture_output=True,
                            text=True, errors="surrogateescape")
    if result.returncode != 0:
        return None
    return {line[1:] for line in result.stdout.splitlines() if line.startswith("n/")}


def check_not_open(worktree):
    opened = open_paths()
    if opened is None:
        raise Kept("open files cannot be listed")
    real = os.path.realpath(worktree)
    if any(path == real or path.startswith(real + "/") for path in opened):
        raise Kept("open in a process (a shell's working directory counts)")


def looks_landed(worktree):
    """Its own commits, or at least half of its uncommitted files, are on origin's default branch.

    Half: whoever applies a worktree's patch elsewhere often adjusts a few files on the way.
    """
    base = git(worktree, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", check=False).strip()
    if not base:
        return False
    changed = nul_list(git(worktree, "diff", "--name-only", "--no-renames", "-z", "HEAD"))
    changed += nul_list(git(worktree, "ls-files", "-z", "--others", "--exclude-standard"))
    if changed:
        return 2 * sum(same_as(worktree, name, base) for name in changed) >= len(changed)
    committed_here = any(subject.startswith("commit") for subject in
                         git(worktree, "log", "-g", "--format=%gs", check=False).splitlines())
    return committed_here and not git(worktree, "rev-list", "-1", "HEAD", "--not", base).strip()


def same_as(worktree, name, base):
    theirs = git(worktree, "rev-parse", "-q", "--verify", f"{base}:{name}", check=False).strip()
    ours = git(worktree, "hash-object", "--", name, check=False).strip()
    return ours == theirs


def last_change(worktree):
    """Newest change to the worktree's own files, its build directories or its HEAD."""
    names = nul_list(git(worktree, "ls-files", "-z", "--cached", "--others", "--exclude-standard"))
    ignored = nul_list(git(worktree, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"))
    paths = [worktree / name for name in names + ignored]
    for name in ignored:
        if name.endswith("/"):
            with contextlib.suppress(OSError):
                paths.extend(path for depth in ("*", "*/*") for path in (worktree / name).glob(depth))
    # The entry's own time: git gc rewrites every worktree's HEAD log, so the file's mtime says nothing.
    moved = git(worktree, "log", "-g", "-1", "--date=unix", "--format=%gd", check=False).strip()
    newest = max(worktree.stat().st_mtime, int(moved[6:-1]) if moved.startswith("HEAD@{") else 0)
    for path in paths:
        with contextlib.suppress(OSError):
            newest = max(newest, path.lstat().st_mtime)
    return newest


def check_nothing_unsaved(worktree, main):
    """Raise Kept when removing the worktree would lose something a snapshot cannot hold."""
    git_dir = Path(git(worktree, "rev-parse", "--absolute-git-dir").strip())
    if any((git_dir / name).exists() for name in IN_PROGRESS):
        raise Kept("a merge or rebase is in progress")
    if (git_dir / "modules").exists():
        raise Kept("has a checked-out submodule")
    for entry in nul_list(git(worktree, "ls-files", "-z", "-v")):
        flag, name = entry[0], entry[2:]
        if flag.islower() or (flag == "S" and os.path.lexists(worktree / name)):
            raise Kept(f"git is told to ignore changes to {name}")
    for name in nul_list(git(worktree, "ls-files", "-z", "--others", "--exclude-standard")):
        if name.endswith("/"):
            raise Kept(f"nested repository: {name}")
    ignored = git(worktree, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")
    for name in nul_list(ignored):
        if any(fnmatch.fnmatch(part, pattern) for part in Path(name).parts for pattern in REGENERABLE):
            continue
        here, there = worktree / name, main / name
        if here.is_file() and there.is_file() and filecmp.cmp(here, there, shallow=False):
            continue
        if here.is_dir() and not here.is_symlink() and holds_only_directories(here):
            continue
        raise Kept(f"ignored file only here: {name}")


def holds_only_directories(path):
    return not any(files or any(os.path.islink(os.path.join(base, name)) for name in dirs)
                   for base, dirs, files in os.walk(path))


def content_trees(worktree):
    """Tree ids of the index and of the files as they are."""
    with tempfile.TemporaryDirectory() as temp:
        env = {"GIT_INDEX_FILE": os.path.join(temp, "index")}
        shutil.copyfile(git(worktree, "rev-parse", "--path-format=absolute", "--git-path", "index").strip(),
                        env["GIT_INDEX_FILE"])
        index_tree = git(worktree, "write-tree", env=env).strip()
        git(worktree, "add", "--all", env=env)
        tree = git(worktree, "write-tree", env=env).strip()
    return index_tree, tree


def snapshot(worktree, index_tree, tree):
    """Keep what no branch or tag has under ATTIC; returns the refs made.

    Uncommitted work is laid out like a stash: the files on top of HEAD, with the index as a second
    parent when it holds something else.
    """
    head = git(worktree, "rev-parse", "HEAD").strip()
    head_tree = git(worktree, "rev-parse", "HEAD^{tree}").strip()
    commit = head
    if (index_tree, tree) != (head_tree, head_tree):
        parents = ["-p", head]
        if index_tree not in (head_tree, tree):
            parents += ["-p", commit_tree(worktree, index_tree, ["-p", head], f"index of {worktree}")]
        commit = commit_tree(worktree, tree, parents, f"worktree {worktree}")
    # The HEAD log goes with the worktree, and may be all that still names a commit made detached.
    logged = git(worktree, "log", "-g", "--format=%H", check=False).split()
    stranded = git(worktree, "rev-list", "--ignore-missing", *dict.fromkeys([commit, *logged]),
                   "--not", "--branches", "--remotes", "--tags").split()
    tips = git(worktree, "merge-base", "--independent", *stranded).split() if stranded else []
    refs = []
    for tip in tips:
        refs.append(f"{ATTIC}/{worktree.name}-{time.strftime('%Y%m%d%H%M%S')}-{tip[:7]}")
        git(worktree, "update-ref", refs[-1], tip)
    return refs


def commit_tree(worktree, tree, parents, message):
    identity = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
                for what, value in (("NAME", "worktrees.py"), ("EMAIL", "worktrees@localhost"))}
    return git(worktree, "commit-tree", tree, *parents, "-m", message, env=identity).strip()


def remove(worktree, main):
    check_nothing_unsaved(worktree, main)
    trees = content_trees(worktree)
    refs = snapshot(worktree, *trees)
    check_nothing_unsaved(worktree, main)
    if content_trees(worktree) != trees:
        raise Kept("changed while it was being removed")
    check_not_open(worktree)
    # --force: git refuses ignored and uncommitted files, both dealt with above.
    git(main, "worktree", "remove", "--force", str(worktree))
    return " ".join(refs)


def size_kb(path):
    out = subprocess.run(["du", "-sk", str(path)], capture_output=True, text=True).stdout.split()
    return int(out[0]) if out else 0


def gc_worktree(worktree, fields, main, apply):
    """(action, detail) for one worktree; action is keep, remove or removed."""
    try:
        if "locked" in fields:
            raise Kept("locked")
        check_not_open(worktree)
        idle = (time.time() - last_change(worktree)) / DAY
        if idle < IDLE_DAYS:
            raise Kept(f"changed {idle:.1f} days ago")
        check_nothing_unsaved(worktree, main)
        if not apply:
            return "remove", f"idle {idle:.0f} days"
        return "removed", remove(worktree, main)
    except Kept as reason:
        return "keep", str(reason)


def roots():
    config = Path(os.environ.get("REAP_DISK_CONFIG") or Path.home() / ".config/reap-disk") / "worktree-roots"
    if not config.is_file():
        return [Path.home() / "dev", Path.home() / "workspace"]
    lines = (line.strip() for line in config.read_text().splitlines())
    return [Path(line).expanduser() for line in lines if line and not line.startswith("#")]


def cargo_profiles(repo):
    """Every <target>/<profile> of the checkout with incremental caches, none reached through a symlink."""
    for base, dirs, _ in os.walk(repo):
        if "target" in dirs:
            target = Path(base) / "target"
            if (target / ".rustc_info.json").is_file():
                yield from (path.parent for depth in ("*", "*/*") for path in target.glob(f"{depth}/incremental")
                            if os.path.realpath(path) == os.path.join(os.path.realpath(base), path.relative_to(base)))
        dirs[:] = [name for name in dirs if name not in SKIPPED_IN_SEARCH]


@contextlib.contextmanager
def cargo_locked(profile):
    """Hold cargo's own locks on a profile directory; yields False when a build has them."""
    handles = []
    try:
        for name in CARGO_LOCKS:
            if (profile / name).exists():
                handles.append(open(profile / name))
                fcntl.flock(handles[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield bool(handles)
    except BlockingIOError:
        yield False
    finally:
        for handle in handles:
            handle.close()


def gc_incremental(profile, apply):
    """Kilobytes of incremental caches unused for INCREMENTAL_IDLE_DAYS (deleted with apply).

    A crate's version is part of its cache's name, so every release leaves a whole set behind that
    no build reads again and cargo never collects.
    """
    freed = 0
    with cargo_locked(profile) as free:
        if not free:
            return 0
        for cache in (profile / "incremental").iterdir():
            if not cache.is_dir() or cache.is_symlink():
                continue
            # rustc makes a new session directory in the cache each time it uses it.
            if time.time() - cache.stat().st_mtime < INCREMENTAL_IDLE_DAYS * DAY:
                continue
            kb = size_kb(cache)
            if apply:
                shutil.rmtree(cache, ignore_errors=True)
                kb -= size_kb(cache)
            freed += kb
    return freed


def command_gc(args):
    rows = []
    repos = [repo for root in roots() if root.is_dir() for repo in sorted(root.iterdir())
             if (repo / ".git").is_dir()]
    for repo in repos:
        for worktree, fields in linked_worktrees(repo):
            kb = size_kb(worktree)
            rows.append(("worktree", worktree, kb, *gc_worktree(worktree, fields, repo, args.apply)))
    checkouts = repos + [path for repo in repos for path, _ in linked_worktrees(repo)]
    for profile in {profile for checkout in checkouts for profile in cargo_profiles(checkout)}:
        kb = gc_incremental(profile, args.apply)
        if kb:
            rows.append(("rust-incremental", profile / "incremental", kb, "removed" if args.apply else "remove", ""))
    for target, path, kb, action, detail in rows:
        if args.tsv:
            print(target, path, kb, action, sep="\t")
        else:
            print(f"{target:<17}{kb // 1024:>7} MB  {action:<8} {path}  {detail}")
    return 0


def command_done(args):
    kept = 0
    for name in args.paths:
        worktree = Path(os.path.realpath(name))
        try:
            main = main_checkout(worktree)
            fields = next((f for path, f in linked_worktrees(main) if os.path.realpath(path) == str(worktree)), None)
            if fields is None:
                raise Kept("not a linked worktree's top directory")
            if "locked" in fields:
                raise Kept("locked")
            check_not_open(worktree)
            refs = remove(worktree, main)
            print(f"removed {worktree}" + (f" (kept as {refs})" if refs else ""))
        except Kept as reason:
            kept = 1
            print(f"kept {worktree}: {reason}", file=sys.stderr)
    return kept


def clone_tree(source, destination):
    """Copy-on-write copy of a directory; False, leaving nothing, where that is impossible."""
    flags = ["-cR"] if sys.platform == "darwin" else ["-R", "--reflink=always"]
    copy = "/bin/cp" if sys.platform == "darwin" else "cp"
    destination.parent.mkdir(parents=True, exist_ok=True)
    if subprocess.run([copy, *flags, str(source), str(destination)], capture_output=True).returncode == 0:
        return True
    shutil.rmtree(destination, ignore_errors=True)
    return False


def npm_linked(packages):
    """A package is linked by absolute path, which a clone would still resolve to the original."""
    entries = [*packages.glob("*"), *packages.glob("@*/*")]
    return any(path.is_symlink() and os.path.isabs(os.readlink(path)) for path in entries)


def seed(main, worktree):
    """Clone the main checkout's compiled dependencies and npm packages into a new worktree."""
    for profile in list(cargo_profiles(main)):
        relative = profile.relative_to(main)
        target = relative.parent
        if target.name != "target" or not (worktree / target.parent).is_dir():
            continue
        with cargo_locked(profile) as free:
            if not free:
                print(f"not seeded, a build is running: {relative}", file=sys.stderr)
                continue
            parts = [part for part in ("deps", "build", ".fingerprint") if (profile / part).is_dir()]
            if not all(clone_tree(profile / part, worktree / relative / part) for part in parts):
                shutil.rmtree(worktree / relative, ignore_errors=True)
    for lock in nul_list(git(main, "ls-files", "-z", "package-lock.json", "*/package-lock.json")):
        packages = (main / lock).parent / "node_modules"
        if packages.is_dir() and (worktree / lock).is_file() and not npm_linked(packages):
            clone_tree(packages, (worktree / lock).parent / "node_modules")
    # Cargo trusts mtimes: a source older than the cloned artefacts would count as already built,
    # and the main checkout's code would run here.
    for name in nul_list(git(worktree, "ls-files", "-z")):
        with contextlib.suppress(OSError):
            os.utime(worktree / name, follow_symlinks=False)


def command_new(args):
    main = main_checkout(Path(args.repo).resolve())
    path = Path(args.path).resolve() if args.path else main.parent / f"{main.name}-wt-{args.branch.replace('/', '-')}"
    git(main, "worktree", "add", "-b", args.branch, str(path), args.start)
    seed(main, path)
    print(path)
    return 0


def command_landed(args):
    for worktree, fields in linked_worktrees(main_checkout(Path(args.repo).resolve())):
        with contextlib.suppress(Kept, FileExistsError):
            head = git(worktree, "rev-parse", "HEAD").strip()
            notice = Path(git(worktree, "rev-parse", "--absolute-git-dir").strip()) / f"{NOTICE}-{head}"
            if "locked" in fields or notice.exists() or not looks_landed(worktree):
                continue
            # Exclusive creation: of two sessions saving at once, only one names it.
            notice.open("x").close()
            print(worktree)
    return 0


def command_attic(args):
    print(git(args.repo, "for-each-ref", "--sort=-creatordate",
              "--format=%(refname)  %(creatordate:short)  %(subject)", ATTIC), end="")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("new")
    new.add_argument("branch")
    new.add_argument("--repo", default=".")
    new.add_argument("--from", dest="start", default="HEAD")
    new.add_argument("--path")
    new.set_defaults(run=command_new)
    done = commands.add_parser("done")
    done.add_argument("paths", nargs="+")
    done.set_defaults(run=command_done)
    gc = commands.add_parser("gc")
    gc.add_argument("--apply", action="store_true")
    gc.add_argument("--tsv", action="store_true")
    gc.set_defaults(run=command_gc)
    landed = commands.add_parser("landed")
    landed.add_argument("--repo", default=".")
    landed.set_defaults(run=command_landed)
    attic = commands.add_parser("attic")
    attic.add_argument("--repo", default=".")
    attic.set_defaults(run=command_attic)
    args = parser.parse_args()
    try:
        return args.run(args)
    except Kept as error:
        print(f"[worktrees] {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
