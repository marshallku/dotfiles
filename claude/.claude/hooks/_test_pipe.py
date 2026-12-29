#!/usr/bin/env python3
"""Decide whether a Bash command pipes a test run into something that hides its exit status.

stdin: the command. stdout, one word:
  rewrite   a test run is piped and every later stage reads all of its input: pipefail is safe
  early     a test run is piped, but some stage of the command may stop reading (head, grep -q):
            under pipefail the writer's SIGPIPE would look like a failure
  set       the command already handles pipe status itself
  none      no piped test run
"""
import re
import shlex
import sys

RUNNERS = {"pytest", "vitest", "jest", "mocha", "cypress", "playwright", "ava", "tox", "nextest", "bats"}
WRAPPERS = {"sudo", "env", "time", "nice", "stdbuf", "xvfb-run", "command", "nohup", "setsid", "caffeinate"}
PACKAGE_MANAGERS = {"npm", "pnpm", "yarn", "bun", "npx", "bunx"}
SUBCOMMAND_RUNNERS = {"cargo": {"test", "nextest"}, "go": {"test"}, "flutter": {"test", "drive"}, "swift": {"test"},
                      "deno": {"test"}, "dotnet": {"test"}, "mvn": {"test"}, "gradle": {"test"}, "gradlew": {"test"}}
SCRIPT_RE = re.compile(r"(^|[-_.])(e2e|tests?)([-_.].*)?\.(sh|py)$")
OPERATORS = {";", "&", "&&", "||", "(", ")", "\n", ";;"}
PIPES = {"|", "|&"}
ASSIGNMENT_RE = re.compile(r"^[A-Za-z_]\w*=")
REDIRECT_AMPERSAND_RE = re.compile(r"\d*>&\d*-?|&>>?")
HEREDOC_RE = re.compile(r"<<-?\s*(['\"\\]?)([A-Za-z_]\w*)['\"]?")


def without_heredocs(command):
    kept, ends = [], []
    for line in command.split("\n"):
        if ends:
            if line.strip() == ends[0]:
                ends.pop(0)
            continue
        ends = [m.group(2) for m in HEREDOC_RE.finditer(line)]
        kept.append(line)
    return "\n".join(kept)


def stages(command):
    """[[words of one stage, …] for each pipeline]; raises ValueError on unbalanced quotes."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";|&()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    pipelines, stage = [[[]]], None
    for token in lexer:
        stage = pipelines[-1][-1]
        if token in PIPES:
            pipelines[-1].append([])
        elif token in OPERATORS or set(token) <= set(";|&()\n"):
            pipelines.append([[]])
        else:
            stage.append(token)
    return pipelines


def program(words):
    """The words from the program actually run: past assignments, wrappers and `timeout 60`."""
    words = list(words)
    while words:
        name = words[0].rsplit("/", 1)[-1]
        if ASSIGNMENT_RE.match(words[0]) or name in WRAPPERS or words[0].startswith("-"):
            words.pop(0)
        elif name in ("timeout", "gtimeout"):
            words.pop(0)
            while words and (words[0].startswith("-") or re.fullmatch(r"[\d.]+[smhd]?", words[0])):
                words.pop(0)
        else:
            break
    return words


def is_test_run(words):
    words = program(words)
    if not words:
        return False
    name, rest = words[0].rsplit("/", 1)[-1], words[1:]
    if name in RUNNERS:
        return True
    if name in SUBCOMMAND_RUNNERS:
        first = next((w for w in rest if not w.startswith(("-", "+"))), "")
        return first in SUBCOMMAND_RUNNERS[name]
    if name in PACKAGE_MANAGERS:
        return any(w in RUNNERS or re.fullmatch(r"(test|e2e)(:.+)?", w) for w in rest[:3])
    if name == "make":
        return any(re.fullmatch(r"(test|e2e)([:_-].*)?", w) for w in rest)
    if name == "xcodebuild":
        return any(w in ("test", "test-without-building") for w in rest)
    if re.fullmatch(r"python[\d.]*", name) and "-m" in rest:
        module = rest[rest.index("-m") + 1:][:1]
        return module in (["pytest"], ["unittest"])
    if name in ("bash", "sh", "zsh") or re.fullmatch(r"python[\d.]*", name):
        name = next((w for w in rest if not w.startswith("-")), "").rsplit("/", 1)[-1]
    return bool(SCRIPT_RE.search(name))


def stops_early(words):
    words = program(words)
    if not words:
        return False
    name, rest = words[0].rsplit("/", 1)[-1], words[1:]
    if name in ("grep", "egrep", "fgrep", "rg"):
        return any(re.fullmatch(r"-[A-Za-z]*[qmlL].*|--(quiet|silent|max-count.*|files-with.*)", w) for w in rest)
    if name == "sed":
        return any(re.search(r"\d*q\b", w) for w in rest)
    if name == "awk":
        return any("exit" in w for w in rest)
    return name in ("head", "less", "more", "fzf")


def verdict(command):
    if re.search(r"pipefail|PIPESTATUS|pipestatus", command):
        return "set"
    try:
        text = without_heredocs(command).replace("\\\n", " ")
        pipelines = stages(REDIRECT_AMPERSAND_RE.sub(" ", text))
    except ValueError:
        return "none"
    if not any(is_test_run(stage) for line in pipelines for stage in line[:-1]):
        return "none"
    if any(stops_early(stage) for line in pipelines for stage in line[1:]):
        return "early"
    return "rewrite"


if __name__ == "__main__":
    print(verdict(sys.stdin.read()))
