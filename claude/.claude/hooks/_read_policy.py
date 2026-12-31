#!/usr/bin/env python3
"""Judge whether a tool call would read a path listed in ~/.claude/agent-deny-paths.

Usage: _read_policy.py <deny-list> <home>   (PreToolUse payload JSON on stdin)
Prints one line: `allow` or `deny <why>`. A missing or empty list, and lines that are not
`~/…` or `/abs` paths, mean nothing is protected (the list is private and optional).
Any other failure exits non-zero; the hook denies.

The list stays out of git, so it cannot feed settings.json `Read(...)` rules; this is the
only layer. It must cover what those rules would: Claude Code's own rule refused Read and
Bash naming the path, but a recursive command rooted above it was not checked —
`grep -r TOKEN proj` printed the denied `proj/sec/a.txt` (reproduced 2026-11-16, claude
2.1.325). Search has no Glob/Grep tools in that version; it all goes through Bash.

The command is read as the shell reads it (`_shell_parse.py`), so quoted text, comments, heredoc
bodies and the directory each command runs in are known. So this denies:
  * a path or shell glob a command opens that resolves into a denied entry, and paths inside
    code or text it is given; not search patterns, commit messages or what `ssh HOST` runs;
  * any command whose directory is inside an entry;
  * a recursive command (find, rg, grep -r, ls -R, tree, tar -c, rsync, cp -r, ...) that starts above
    a denied entry and reaches it, unless it leaves the entry's name out (`excludes`).
It cannot see paths built at run time (`$VAR`, `$(...)`, xargs input, a script that walks the tree).
"""
import fnmatch
import glob
import json
import os
import posixpath
import re
import sys
from dataclasses import dataclass

from _shell_parse import Command, Group, Op, Word, parse, substitutions

GLOB = re.compile(r"[*?\[]")
PATHISH = re.compile(r"""[^\s'"`();|&<>,=]*/[^\s'"`();|&<>,=]*""")
# In text of another language `/**` and `*/` are comments and `a ** b` is arithmetic; a path glob names something.
PATH_GLOB = re.compile(r"[*?\[].*[A-Za-z0-9]|[A-Za-z0-9].*[*?\[]")
# Calls that open a bare name (`open('NAME')`), which has no slash to recognise it by.
OPENING_CALL = re.compile(r"""\b(?:open|Path|listdir|scandir|walk|i?glob|chdir|opendir|readFile\w*|readdir\w*|createReadStream)"""
                          r"""\(\s*[rbf]?['"]([^'"/\s]+)['"]""")
REMOTE = re.compile(r"^(?:[\w.-]+@)?[\w.-]+:")
WRAPPERS = {"sudo", "env", "nohup", "time", "nice", "command", "exec", "stdbuf", "setsid", "xargs", "timeout",
            "caffeinate", "doas", "builtin", "noglob"}
SHELLS = {"bash", "sh", "zsh", "dash"}
SHELL_WORDS = SHELLS | {"eval", "source", "."}
# Receivers whose heredoc body is only copied out, never run.
DATA_RECEIVERS = {"cat", "tee"}
ALWAYS_RECURSIVE = {"find", "tree", "rg", "fd", "fdfind", "du", "rsync", "ag", "ack", "tar", "7z", "bsdtar"}
# command -> short-flag letters that make it recursive (long form: --recursive)
FLAG_RECURSIVE = {"grep": "rR", "egrep": "rR", "fgrep": "rR", "ls": "R", "cp": "rRa", "scp": "r", "zip": "r",
                  "chmod": "R", "chown": "R"}
# command -> (short options that take a value, long options whose value may be the next word)
_GREP = ("ABCDdefm", {"--regexp", "--file", "--max-count", "--after-context", "--before-context", "--context",
                      "--include", "--exclude", "--exclude-dir", "--exclude-from", "--label", "--directories"})
_RG = ("ABCEMTdefgjmrt", {"--regexp", "--file", "--glob", "--iglob", "--type", "--type-not", "--max-count", "--max-depth",
                          "--after-context", "--before-context", "--context", "--threads", "--replace", "--sort", "--sortr",
                          "--encoding", "--max-columns", "--max-filesize", "--ignore-file", "--color", "--colors", "--engine",
                          "--pre", "--pre-glob", "--type-add", "--path-separator"})
GREP_FAMILY = {"grep": _GREP, "egrep": _GREP, "fgrep": _GREP, "rg": _RG,
               "ag": ("ABCGgmp", {"--ignore", "--ignore-dir", "--depth", "--file-search-regex", "--max-count"}),
               "ack": ("ABCmg", {"--type", "--ignore-dir", "--ignore-file", "--max-count"})}
# Options whose value is a name pattern, not a path to open; judged by `excludes`/the walk root.
PATTERN_OPTS = {"--exclude", "--exclude-dir", "--ignore", "--ignore-dir", "-I", "-E", "--glob", "--iglob", "--include",
                "-name", "-iname", "-path", "-ipath", "-wholename", "-regex", "-iregex"}
# Text that git and gh store, not a path.
MESSAGE_OPTS = {"-m", "--message", "-b", "--body", "-t", "--title", "-n", "--notes", "--grep"}
DIR_OPTS = {"-C", "--directory"}
DEPTH_OPTS = {"find": ("-maxdepth",), "fd": ("-d", "--max-depth"), "fdfind": ("-d", "--max-depth"),
              "rg": ("-d", "--max-depth"), "tree": ("-L",), "du": ("-d", "--max-depth")}


def normalize(path):
    """normpath with a single leading slash: POSIX keeps exactly two, but `//etc` opens `/etc`."""
    return posixpath.normpath(re.sub(r"^/+", "/", path))


class Entry:
    def __init__(self, raw, home):
        path = home + raw[1:] if raw == "~" or raw.startswith("~/") else raw
        if not path.startswith("/"):
            raise ValueError(f"deny-list entry must be absolute or ~/: {raw}")
        path = normalize(path)
        parts = path.split("/")
        literal = []
        for part in parts[1:]:
            if GLOB.search(part):
                break
            literal.append(part)
        self.raw = raw
        self.prefix = "/" + "/".join(literal)
        self.name = parts[-1]  # excluding this name at any depth covers the entry; a glob has no safe form
        # Directory-only exclusions (grep --exclude-dir) cover the entry only when it is a real directory.
        self.is_dir = not GLOB.search(path) and os.path.isdir(path)
        real = os.path.realpath(self.prefix)
        variants = {path, posixpath.normpath(real + path[len(self.prefix):])}
        self.regexes = [self._regex(v) for v in variants]
        self.segments = [v.split("/")[1:] for v in variants]

    @staticmethod
    def _regex(path):
        out, i = [], 0
        while i < len(path):
            if path.startswith("/**/", i):
                out.append("(?:/.*)?/")
                i += 4
            elif path.startswith("/**", i) and i + 3 == len(path):
                out.append("(?:/.*)?")
                i += 3
            elif path.startswith("**", i):
                out.append(".*")
                i += 2
            elif path[i] == "*":
                out.append("[^/]*")
                i += 1
            elif path[i] == "?":
                out.append("[^/]")
                i += 1
            else:
                out.append(re.escape(path[i]))
                i += 1
        return re.compile("".join(out))

    def covers(self, path):
        while True:
            if any(r.fullmatch(path) for r in self.regexes):
                return True
            parent = posixpath.dirname(path)
            if parent == path:
                return False
            path = parent

    def below(self, root, limit=None):
        """True when a recursive walk from `root` (a path or a glob) can reach a path this entry covers.

        Matched segment by segment, so a glob entry (`/tmp/*/NAME`) is reached from its
        literal prefix (`/tmp`) and from any directory a glob segment matches (`/tmp/a`).
        A walk of `limit` levels may name the entry at its last level but not look inside."""
        root_segs = [s for s in root.split("/") if s]
        for segs in self.segments:
            if not _reaches(segs, root_segs):
                continue
            depth = len(segs) - len(root_segs)
            if limit is None or "**" in segs or "**" in root_segs or depth < limit or (depth == limit and not self.is_dir):
                return True
        return False


def _same(a, b):
    return fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a)


def _reaches(entry, root):
    if not root or not entry:
        return True  # root is above the entry (walks into it) or inside it
    if entry[0] == "**":
        return _reaches(entry[1:], root) or _reaches(entry, root[1:])
    if root[0] == "**":
        return True
    return _same(root[0], entry[0]) and _reaches(entry[1:], root[1:])


def _matches_inside(entry, pattern):
    """True when a glob can match the entry or something in it."""
    if not entry:
        return True
    if not pattern:
        return False
    if pattern[0] == "**":
        return _matches_inside(entry, pattern[1:]) or _matches_inside(entry[1:], pattern)
    if entry[0] == "**":
        return _matches_inside(entry[1:], pattern) or _matches_inside(entry, pattern[1:])
    return _same(pattern[0], entry[0]) and _matches_inside(entry[1:], pattern[1:])


class Policy:
    def __init__(self, entries, home, cwd):
        self.entries, self.home, self.cwd = entries, home, cwd

    def expand(self, word):
        if word == "~" or word.startswith("~/"):
            word = self.home + word[1:]
        word = re.sub(r"^\$(?:PWD\b|\{PWD\})", ".", word)
        return word.replace("${HOME}", self.home).replace("$HOME", self.home)

    def resolve(self, word, bases):
        word = self.expand(word)
        if not word:
            return []
        raw = [word] if word.startswith("/") else [posixpath.join(b, word) for b in bases]
        out = []
        for path in raw:
            path = normalize(path)
            out.append(path)
            real = os.path.realpath(path)
            if real != path:
                out.append(real)
        return out

    def hit(self, path):
        return next((e for e in self.entries if e.covers(path)), None)

    def judge_path(self, word, bases):
        return next((e for e in map(self.hit, self.resolve(word, bases)) if e), None)

    def judge_glob(self, word, bases, disk=True):
        """The entry a glob can match into. `disk` also expands it, to follow symlinks as the shell would."""
        for pattern in self.resolve(word, bases):
            # `**` recurses only as a whole segment; `**x` is `*x`.
            segments = [s if s == "**" else re.sub(r"\*\*+", "*", s) for s in pattern.split("/") if s]
            for e in self.entries:
                if any(_matches_inside(entry, segments) for entry in e.segments):
                    return e
            for match in glob.glob("/" + "/".join(segments)) if disk else []:
                e = self.hit(os.path.realpath(match))
                if e:
                    return e
        return None


def is_recursive(word, args):
    if word in ALWAYS_RECURSIVE:
        return True
    letters = FLAG_RECURSIVE.get(word)
    if not letters:
        return False
    for arg in args:
        if arg == "--recursive" or arg.startswith("--dereference-recursive"):
            return True
        if re.fullmatch(r"-[A-Za-z]+", arg) and any(c in arg for c in letters):
            return True
    return False


# Options that remove a whole directory from the walk, per command, judged with that
# command's own matching. grep's --exclude matches file names only and an rg glob without
# `!` includes, so neither counts; anything not understood here keeps the walk denied.
DIR_EXCLUDES = {
    "rg": ("-g", "--glob", "--iglob"), "grep": ("--exclude-dir",), "egrep": ("--exclude-dir",),
    "fgrep": ("--exclude-dir",), "fd": ("-E", "--exclude"), "fdfind": ("-E", "--exclude"),
    "tar": ("--exclude",), "bsdtar": ("--exclude",), "rsync": ("--exclude",),
    "ag": ("--ignore-dir", "--ignore"), "tree": ("-I",), "du": ("--exclude",),
}
# rsync applies the first matching rule, so an include given anywhere may win; tar
# --anchored matches only from the member name's start.
OVERRIDES = {"rsync": ("--include", "--include-from", "--filter", "-f", "--files-from"),
             "tar": ("--anchored",), "bsdtar": ("--anchored",)}


# These skip directories only; a file (or a glob entry that may match files) is still read.
DIR_ONLY = {"--exclude-dir", "--ignore-dir"}


def _option_values(args, opts):
    for i, arg in enumerate(args):
        for opt in opts:
            if arg == opt and i + 1 < len(args):
                yield args[i + 1]
            elif arg.startswith(opt + "=") or (len(opt) == 2 and arg.startswith(opt) and len(arg) > 2):
                yield arg[len(opt) + 1:] if arg.startswith(opt + "=") else arg[2:]


def _basename_pattern(value, name):
    """The literal directory name (grep, fd, tar, rsync, ag, tree). Wildcards are not
    accepted: options such as tar --no-wildcards change how they match."""
    return value.rstrip("/") == name


def _rg_excludes(args, name):
    """rg: the last glob that matches wins, so an exclusion counts when only exclusions follow it."""
    for value in reversed(list(_option_values(args, DIR_EXCLUDES["rg"]))):
        if not value.startswith("!"):
            return False
        if re.sub(r"^(?:\*\*/)+|(?:/\*\*|/)+$", "", value[1:]) == name:
            return True
    return False


def _find_excludes(args, name):
    """`find ROOT... -name NAME -prune -o ...`: prunes must open the expression so they always run, and
    -depth (children first) breaks them. Or `-not -path '*/NAME/*'` ahead of every action, with no
    top-level -o that could go around it."""
    if "-depth" in args or "-d" in args or "-delete" in args:
        return False
    i = 0
    while i < len(args) and (args[i] in ("-H", "-L", "-P") or not args[i].startswith("-") and args[i] not in ("!", "(")):
        i += 1
    expression = args[i:]
    while expression[:1] and expression[0] in ("-maxdepth", "-mindepth", "-xdev", "-mount"):
        expression = expression[2 if expression[0].endswith("depth") else 1:]
    pruned, rest = _leading_prunes(expression)
    return name in pruned or _filters_out(rest, name)


def _leading_prunes(expression):
    names = set()
    while True:
        group, k = set(), 0
        grouped = expression[:1] == ["("]
        k += grouped
        while len(expression) > k + 1 and expression[k] in ("-name", "-path", "-wholename", "-type"):
            test, value = expression[k:k + 2]
            if test == "-name":
                group.add(value)
            elif test != "-type" and re.match(r"\*\*?/[^/]+$", value):
                group.add(value.rsplit("/", 1)[1])
            elif test == "-type" and value != "d":
                return names, expression
            k += 2
            if expression[k:k + 1] and expression[k] in ("-o", "-or") and grouped:
                k += 1
            elif test != "-type":
                break
        k += grouped and expression[k:k + 1] == [")"]
        if expression[k:k + 1] != ["-prune"] or expression[k + 1:k + 2] not in (["-o"], ["-or"]):
            return names, expression
        names |= group
        expression = expression[k + 2:]


def _filters_out(expression, name):
    depth, found = 0, False
    for k, arg in enumerate(expression):
        depth += {"(": 1, ")": -1}.get(arg, 0)
        if depth:
            continue
        if arg in ("-o", "-or", ","):
            return False
        if not found and re.match(r"-(?:exec|ok|print|fprint|fls|ls)", arg):
            return False
        if arg in ("-not", "!") and expression[k + 1:k + 2] in (["-path"], ["-wholename"]) \
                and expression[k + 2:k + 3] and re.fullmatch(r"\*/" + re.escape(name) + r"(?:/?\*)", expression[k + 2]):
            found = True
    return found


def _overrides(word, arg):
    opts = OVERRIDES.get(word, ())
    if arg.split("=")[0] in opts:
        return True
    # rsync -f takes its rule attached (`-f"+ *"`) or as the last flag of a cluster (`-avf`).
    return word == "rsync" and re.match(r"^-[A-Za-z]*f", arg) is not None


def excludes(word, args, entry):
    name = entry.name
    if not name or GLOB.search(name):
        return False
    if word == "find":
        return _find_excludes(args, name)
    if word == "rg":
        return _rg_excludes(args, name)
    if any(_overrides(word, a) for a in args):
        return False
    opts = tuple(o for o in DIR_EXCLUDES.get(word, ()) if entry.is_dir or o not in DIR_ONLY)
    for value in _option_values(args, opts):
        parts = value.split("|") if word == "tree" else [value]
        if any(_basename_pattern(part, name) for part in parts):
            return True
    return False


WRAPPER_VALUES = {"xargs": "dInPLsaE", "env": "uCS", "nice": "n", "timeout": "sk", "sudo": "ugpCh", "stdbuf": "ioe"}


def program(command):
    """(name, argument Words, runs under xargs) with assignments and wrappers (`sudo`, `timeout 5`) removed."""
    words, i, wrapper, fed = command.words, 0, "", False
    while i < len(words):
        text = words[i].text
        name = posixpath.basename(text)
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", text):
            i += 1
        elif name in WRAPPERS:
            wrapper, fed = name, fed or name == "xargs"
            i += 1
        elif wrapper and text.startswith("-"):
            i += 2 if len(text) == 2 and text[1] in WRAPPER_VALUES.get(wrapper, "") else 1
        elif wrapper and re.fullmatch(r"\d+[smhd]?", text):
            i += 1
        else:
            return name, words[i + 1:], fed
    return "", [], fed


@dataclass
class Args:
    """A command's arguments sorted by what the command does with them."""
    operands: list  # Words opened as paths
    patterns: list  # Words matched against text or names, never opened
    texts: list


def sort_args(name, args):
    if name in GREP_FAMILY:
        return _grep_args(name, args)
    operands, patterns, i = [], [], 0
    message_opts = MESSAGE_OPTS if name in ("git", "gh") else set()
    while i < len(args):
        text = args[i].text
        if text in PATTERN_OPTS or text in message_opts:
            patterns += args[i:i + 2]
            i += 2
            continue
        is_pattern = text.split("=", 1)[0] in PATTERN_OPTS | message_opts and "=" in text
        (patterns if is_pattern else operands).append(args[i])
        i += 1
    if name in ("fd", "fdfind"):
        first = next((w for w in operands if not w.text.startswith("-")), None)
        if first is not None:
            operands.remove(first)
            patterns.append(first)
    return Args(operands, patterns, [w.text for w in args])


def _grep_args(name, args):
    """grep PATTERN PATH...: the pattern is text to look for, so a path in it is not read."""
    letters, long_values = GREP_FAMILY[name]
    operands, patterns, given, i, options = [], [], False, 0, True
    while i < len(args):
        word, text = args[i], args[i].text
        i += 1
        if options and text == "--":
            options = False
        elif options and text.startswith("--"):
            opt, _, value = text.partition("=")
            given = given or opt in ("--regexp", "--file", "--files", "--type-list")
            if opt in ("--file", "--ignore-file"):
                operands.append(word if value else args[i] if i < len(args) else word)
            else:
                patterns.append(word)
            if not value and opt in long_values:
                patterns += args[i:i + 1] if opt not in ("--file", "--ignore-file") else []
                i += 1
        elif options and len(text) > 1 and text.startswith("-"):
            patterns.append(word)
            at = next((k for k, c in enumerate(text) if k and c in letters), None)
            if at is None:
                continue
            given = given or text[at] in "ef"
            if at == len(text) - 1:  # the value is the next word
                (operands if text[at] == "f" else patterns).extend(args[i:i + 1])
                i += 1
            elif text[at] == "f":
                operands.append(Word(text[at + 1:], word.glob, word.quoted))
        elif not given:
            given = True
            patterns.append(word)
        else:
            operands.append(word)
    return Args(operands, patterns, [w.text for w in args])


def depth_limit(name, texts):
    """How many levels below its root a walk shows, or None. What `-exec` runs may go deeper."""
    if any(re.match(r"-(?:exec|ok)", t) for t in texts):
        return None
    for i, text in enumerate(texts):
        for opt in DEPTH_OPTS.get(name, ()):
            if text == opt and i + 1 < len(texts) and texts[i + 1].isdigit():
                return int(texts[i + 1])
            m = re.fullmatch(re.escape(opt) + r"=?(\d+)", text)
            if m:
                return int(m.group(1))
    if name == "du" and any(re.fullmatch(r"-[A-Za-z]*s[A-Za-z]*|--summarize", t) for t in texts):
        return 0
    return None


def writes_archive(texts):
    """tar creates (c, r, u) or only unpacks and lists."""
    if any(t in ("--extract", "--get", "--list") for t in texts):
        return False
    first = texts[0] if texts and not texts[0].startswith("-") else ""
    clusters = [first] + [t[1:] for t in texts if re.fullmatch(r"-[A-Za-z]+", t)]
    return not any(re.search(r"[xt]", c) and not re.search(r"[cru]", c) for c in clusters[:2])


def walk_roots(policy, name, args, bases, stdin):
    """Path patterns a recursive command starts from; the current directory when it names none."""
    operands = [w for w in args.operands if not w.text.startswith("-") and not REMOTE.match(w.text)]
    if name == "find":
        end = next((i for i, w in enumerate(args.operands) if w.text in ("!", "(") or
                    re.match(r"-(?![HLPDO])", w.text)), len(args.operands))
        operands = [w for w in args.operands[:end] if not w.text.startswith("-")]
    if name in ("cp", "scp", "rsync") and sum(not w.text.startswith("-") for w in args.operands) > 1:
        operands = operands[:-1] if not REMOTE.match(args.operands[-1].text) else operands  # the last one is written to
    roots, explicit = [], False
    for word in operands:
        for path in policy.resolve(word.text, bases):
            if (word.glob and GLOB.search(path)) or os.path.isdir(path):
                roots.append(path)
                explicit = True
        # A name that does not exist may be an option's value this table does not know.
        explicit = explicit or "/" in word.text or word.glob or re.match(r"\$\w|\$\{", word.text) \
            or any(os.path.exists(p) for p in policy.resolve(word.text, bases))
    if explicit:
        return roots
    if stdin and name in ("rg", "ag", "ack"):  # they search piped input when no path is given
        return []
    return bases


class BashJudge:
    """Walks a command list, tracking which directories each command may run in."""

    def __init__(self, policy, cwd, depth=0):
        self.policy, self.depth = policy, depth
        self.now = [cwd]       # where the next command may run
        self.after = [cwd]     # where a command runs once this `&&` chain has ended
        self.visited = [cwd]
        self.in_compound = False

    def run(self, text):
        return self.events(parse(text))

    def events(self, events):
        stack, commands = [], [e for e in events if isinstance(e, Command)]
        for i, event in enumerate(events):
            if isinstance(event, Group):
                if event.kind == "(":
                    stack.append((self.now, self.after, self.in_compound))
                elif stack:
                    self.now, self.after, self.in_compound = stack.pop()
            elif isinstance(event, Op):
                if event.kind != "&&":
                    self.now = self.after
            else:
                self.enter_compound(event, events[i:])
                reason = self.command(event, events, i, commands)
                if reason:
                    return reason
                self.change_dir(event, events, i)
        return None

    def enter_compound(self, command, rest):
        """In a loop or a branch any `cd` may have run before any command: allow for all of them."""
        if not command.compound:
            self.in_compound = False
            return
        if self.in_compound:
            return
        self.in_compound = True
        for event in rest:
            if isinstance(event, Command):
                if not event.compound:
                    break
                self.now = _merge(self.now, self.cd_targets(event) or [])
        self.after = _merge(self.after, self.now)

    def cd_targets(self, command):
        """Where a `cd` goes; None when the command is not one."""
        name, args, _ = program(command)
        if name not in ("cd", "pushd", "popd", "chdir"):
            return None
        operands = [w for w in args if not w.text.startswith("-") or w.text == "-"]
        if name == "popd" or (operands and operands[0].text == "-"):
            return self.visited
        if not operands:
            return [self.policy.home]
        if "$" in self.policy.expand(operands[0].text):
            return []
        return self.policy.resolve(operands[0].text, self.now)

    def change_dir(self, command, events, i):
        targets = self.cd_targets(command)
        if targets is None:
            return
        before = events[i - 1] if i else None
        following = events[i + 1] if i + 1 < len(events) else None
        first = not (isinstance(before, Op) and before.kind in ("&&", "||", "|"))
        piped = isinstance(following, Op) and following.kind in ("|", "&")
        certain = first and not piped and not command.compound and targets and all(map(os.path.isdir, targets)) \
            and targets is not self.visited
        self.visited = _merge(self.visited, targets)
        if certain:
            self.now = self.after = targets
        else:
            self.after = _merge(self.now, _merge(self.after, targets))
            self.now = targets if targets and not command.compound and not piped else self.after

    def command(self, command, events, i, commands):
        name, args, fed = program(command)
        if name in ("ssh", "mosh") and _remote_host(args):
            args = []  # it runs on another machine
            remote = True
        else:
            remote = False
        bases = self.now
        entry = next((e for e in map(self.policy.hit, bases) if e), None)
        if entry and name and self.cd_targets(command) is None:
            return f"`{name}` runs inside {entry.raw}"
        sorted_args = sort_args(name, args)
        for word in [w for _, w in command.redirects] + self.dir_options(name, sorted_args, command):
            reason = self.word(word, bases)
            if reason:
                return reason
        own_dirs = [p for w in self.dir_options(name, sorted_args, command) for p in self.policy.resolve(w.text, self.now)]
        if own_dirs:
            bases = own_dirs if name in ("git", "make") else _merge(self.now, own_dirs)
        if name in SHELLS or name == "eval":
            script = " ".join(w.text for w in args) if name == "eval" else _inline_script(args)
            if script is not None:
                return self.nested(script, bases)
        names_only = name in ("echo", "printf") and not _output_is_used(events, i)
        before_args = command.words[:len(command.words) - len(args)] if not remote else []
        for word, bare in [(w, False) for w in before_args] + [(w, not names_only) for w in sorted_args.operands]:
            reason = self.word(word, bases, bare)
            if reason:
                return reason
        for body in command.heredocs:
            reason = None if remote else self.heredoc(body, name, command, events, i, commands, bases)
            if reason:
                return reason
        if not is_recursive(name, sorted_args.texts):
            return None
        if name in ("tar", "bsdtar") and not writes_archive(sorted_args.texts):
            return None
        stdin = fed or _is_piped_into(events, i) or any(op == "<" for op, _ in command.redirects)
        if fed and not any(not w.text.startswith("-") for w in sorted_args.operands):
            return None  # xargs names the paths at run time
        return self.walk(name, sorted_args, walk_roots(self.policy, name, sorted_args, bases, stdin))

    @staticmethod
    def dir_options(name, args, command):
        if name in GREP_FAMILY:  # -C is a number of lines there
            return []
        words = command.words
        out = [words[k + 1] for k, w in enumerate(words[:-1]) if w.text in DIR_OPTS]
        return out + [Word(w.text.split("=", 1)[1]) for w in words if w.text.startswith("--directory=")]

    def nested(self, script, bases):
        if self.depth >= 3:
            return None
        for base in bases:
            inner = BashJudge(self.policy, base, self.depth + 1)
            reason = inner.run(script)
            if reason:
                return reason
        return None

    def word(self, word, bases, bare=True):
        """An argument: a path of its own, a glob the shell expands, or text that holds paths."""
        text = word.text
        if not text:
            return None
        if re.search(r"\s", text) and word.quoted and not os.path.exists(self.policy.resolve(text, bases)[0]):
            return self.code(text, bases, globs=True)
        if word.glob:
            entry = self.policy.judge_glob(text, bases)
            if entry:
                return _inside(text, entry)
        parts = [text, *text.split("=")[1:], *PATHISH.findall(text)]
        for part in dict.fromkeys(parts):
            if not bare and "/" not in part:
                continue
            entry = self.policy.judge_path(part, bases)
            if entry:
                return _inside(part, entry)
        return self.code(text, bases, globs=True) if word.quoted else None

    def code(self, text, bases, globs):
        """Text of another language, or prose: only what has the shape of a path counts."""
        for part in dict.fromkeys(PATHISH.findall(text)):
            entry = self.policy.judge_path(part, bases)
            if not entry and globs and PATH_GLOB.search(part):
                entry = self.policy.judge_glob(part, bases, disk=False)
            if entry:
                return _inside(part, entry)
        for name in OPENING_CALL.findall(text):
            entry = self.policy.judge_path(name, bases)
            if entry:
                return _inside(name, entry)
        return None

    def heredoc(self, body, name, command, events, i, commands, bases):
        if not body.literal:
            inner = BashJudge(self.policy, bases[0], self.depth + 1)
            inner.now = inner.after = bases
            reason = inner.events(substitutions(body.text))
            if reason:
                return reason
        consumers = [name, *(program(c)[0] for c in _pipeline_after(events, i))]
        words = [w.text for c in [command, *_pipeline_after(events, i)] for w in c.words]
        if any(posixpath.basename(w) in SHELL_WORDS for w in consumers + words) or \
                self.runs_later(command, commands):
            return self.nested(body.text, bases)
        copied = all(c in DATA_RECEIVERS for c in consumers) and not any("$()" in w.text for _, w in command.redirects)
        return self.code(body.text, bases, globs=not copied)

    @staticmethod
    def runs_later(command, commands):
        """The body is written to a file that another command hands to a shell or runs itself."""
        targets = {posixpath.basename(w.text) for op, w in command.redirects if op in (">", ">>", ">|", "&>")}
        name, args, _ = program(command)
        if name == "tee":
            targets |= {posixpath.basename(w.text) for w in args}
        targets.discard("null")
        for other in commands:
            if other is command:
                continue
            names = [posixpath.basename(w.text) for w in other.words]
            if program(other)[0] in targets or (targets & set(names) and SHELL_WORDS & set(names)):
                return True
        return False

    def walk(self, name, args, roots):
        limit = depth_limit(name, args.texts)
        reached = [e for e in self.policy.entries
                   if any(e.below(r, limit) for r in roots) and not excludes(name, args.texts, e)]
        if not reached:
            return None
        names = [e.name for e in reached]
        example = {
            "rg": " ".join(f"-g '!{n}'" for n in names), "fd": " ".join(f"-E {n}" for n in names),
            "find": "find ROOT " + " ".join(f"-name {n} -prune -o" for n in names) + " …",
        }.get(name) or " ".join(f"{(DIR_EXCLUDES.get(name) or ['--exclude'])[0]}={n}" for n in names)
        return f"`{name}` walks a tree that contains {', '.join(e.raw for e in reached)}; " \
               f"start from a narrower folder or leave it out ({example})"


def _merge(a, b):
    return list(dict.fromkeys([*a, *b]))


def _inside(text, entry):
    shown = text if len(text) <= 80 else text[:79] + "…"
    return f"`{shown}` is inside {entry.raw}"


def _inline_script(args):
    """The value of a shell's `-c` (also in a cluster: `bash -lc '…'`)."""
    for k, word in enumerate(args[:-1]):
        if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", word.text):
            return args[k + 1].text
        if not word.text.startswith("-"):
            return None
    return None


def _remote_host(args):
    k = 0
    while k < len(args) and args[k].text.startswith("-"):
        k += 2 if len(args[k].text) == 2 and args[k].text[1] in "BbcDEeFIiJLlmOoPpQRSWw" else 1
    if k >= len(args):
        return False
    return args[k].text.split("@")[-1] not in ("localhost", "127.0.0.1", "::1")


def _is_piped_into(events, i):
    k = i - 1
    while k >= 0 and isinstance(events[k], Group) and events[k].kind == "(":
        k -= 1
    return k >= 0 and isinstance(events[k], Op) and events[k].kind == "|"


def _pipeline_after(events, i):
    """Commands that read what command i prints, through `|`."""
    out, depth, piped = [], 0, False
    for event in events[i + 1:]:
        if isinstance(event, Group):
            depth += 1 if event.kind == "(" else -1
            if depth < 0:
                depth = 0
        elif isinstance(event, Op):
            if not depth and event.kind != "|":
                break
            piped = piped or event.kind == "|"
        elif piped:
            out.append(event)
    return out


def _output_is_used(events, i):
    """True when another command may take what command i prints as a path: `$(echo x)`, `| xargs`."""
    depth = 0
    for event in events[:i]:
        if isinstance(event, Group):
            depth += 1 if event.kind == "(" else -1
    return depth > 0 or bool(_pipeline_after(events, i))


def judge_bash(policy, command, cwd):
    reason = BashJudge(policy, cwd).run(command)
    return f"deny {reason}" if reason else "allow"


def judge(payload, entries, home):
    cwd = payload.get("cwd") or os.getcwd()
    policy = Policy(entries, home, cwd)
    tool = payload.get("tool_name", "")
    inp = payload.get("tool_input") or {}
    if tool == "Bash":
        return judge_bash(policy, inp.get("command", ""), cwd)
    if tool in ("Glob", "Grep"):
        root = inp.get("path") or cwd
        e = policy.judge_path(root, [cwd])
        if e:
            return f"deny {tool} path is inside {e.raw}"
        pattern = inp.get("pattern", "") if tool == "Glob" else ""
        target = posixpath.join(root, policy.expand(pattern)) if pattern else root
        e = policy.judge_glob(target, [cwd]) if pattern else None
        if e:
            return f"deny {tool} pattern reaches {e.raw}"
        for path in policy.resolve(root, [cwd]):
            for entry in entries:
                if entry.below(path) and (tool == "Grep" or "**" in pattern):
                    return f"deny {tool} under {path} would reach {entry.raw}; search a narrower path"
        return "allow"
    for key in ("file_path", "notebook_path", "path"):
        if isinstance(inp.get(key), str):
            e = policy.judge_path(inp[key], [cwd])
            if e:
                return f"deny {tool} target is inside {e.raw}"
    return "allow"


def load(path, home):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [ln.strip() for ln in f]
    except FileNotFoundError:
        return []
    entries = []
    for line in lines:
        if not line or line.startswith("#"):
            continue
        try:
            entries.append(Entry(line, home))
        except ValueError:
            print(f"skipped deny-list entry (not ~/ or absolute): {line}", file=sys.stderr)
    return entries


def main():
    deny_list, home = sys.argv[1], sys.argv[2].rstrip("/") or "/"
    entries = load(deny_list, home)
    if not entries:
        print("allow")
        return
    payload = json.load(sys.stdin)
    print(judge(payload, entries, home))


if __name__ == "__main__":
    main()
