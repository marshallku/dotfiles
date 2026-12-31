"""Read a Bash tool command the way the shell does, for hooks that judge its words.

`parse(text)` returns events in order: Command, Op (`&&`, `||`, `;`, `|`, `&`) and Group ("(" / ")").
The commands inside `$(…)`, backticks and `<(…)` come before the command that uses them, as a
Group. Quotes, comments, redirections, heredocs, `case` patterns and `{a,b}` are resolved.
Never raises on malformed input: an unclosed quote or group runs to the end of the text.
"""
from dataclasses import dataclass, field
import re

BLANK = " \t"
MAX_BRACE_WORDS = 64
REDIRECT = re.compile(r"(?:\d+|&)?(?:<<<|<<-?|<>|>>|>\||>&|<&|&>>|&>|[<>])")
# Reserved words that can stand before a command of the same line.
LEADING = {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "time", "coproc"}
OPENERS = {"if", "while", "until", "for", "select", "case", "{"}
CLOSERS = {"fi", "done", "esac", "}"}


@dataclass
class Word:
    text: str
    glob: bool = False  # has a `*`, `?` or `[` the shell itself expands
    quoted: bool = False


@dataclass
class Heredoc:
    text: str
    literal: bool  # quoted delimiter: the shell expands nothing in it


@dataclass
class Command:
    """`redirects` holds (operator, Word) pairs."""
    words: list = field(default_factory=list)
    redirects: list = field(default_factory=list)
    heredocs: list = field(default_factory=list)
    compound: int = 0  # how many if/for/while/case/{ enclose it


@dataclass
class Op:
    kind: str


@dataclass
class Group:
    kind: str


class _Parser:
    def __init__(self, text):
        self.text, self.i = text, 0
        self.pending = []  # heredocs whose bodies start after the next newline

    def peek(self, token):
        return self.text.startswith(token, self.i)

    def list(self, until=None):
        """Events up to the closing `until` (")" or "`"), which is consumed."""
        events, command, compound, cases = [], Command(), 0, 0

        def flush():
            nonlocal command
            if command.words or command.redirects or command.heredocs:
                events.append(command)
            command = Command(compound=compound)

        def op(kind):
            flush()
            if events and not isinstance(events[-1], Op):
                events.append(Op(kind))

        while self.i < len(self.text):
            c = self.text[self.i]
            if self.peek("\\\n"):
                self.i += 2
            elif c in BLANK or c == "\r":
                self.i += 1
            elif c == "\n":
                self.i += 1
                flush()
                self.read_heredocs()
                # A newline after `|`, `&&` or `||` continues the list.
                if events and not isinstance(events[-1], Op):
                    events.append(Op(";"))
            elif c == "#":
                end = self.text.find("\n", self.i)
                self.i = len(self.text) if end < 0 else end
            elif until and c == until and not (c == ")" and cases):
                self.i += 1
                flush()
                return events
            elif not command.words and self.peek("(("):
                self.skip_arithmetic()
            elif c == "(":
                self.i += 1
                if self.peek(")"):  # `name()`: a function definition
                    self.i += 1
                    flush()
                    continue
                flush()
                events += [Group("("), *self.list(")"), Group(")")]
            elif c == ")":
                self.i += 1
                op(";")
            elif self.peek("&>") or (REDIRECT.match(self.text, self.i) and not self.is_process_substitution()):
                self.redirect(command, events)
            elif c in ";&|":
                kind = next(k for k in (";;&", ";;", ";&", "&&", "||", "|&", ";", "&", "|") if self.peek(k))
                self.i += len(kind)
                op({"|&": "|", ";;": ";", ";;&": ";", ";&": ";"}.get(kind, kind))
            else:
                word = self.word(events)
                if not command.words and not word.quoted:
                    if word.text in CLOSERS:
                        cases -= word.text == "esac" and cases > 0
                        compound = max(0, compound - 1)
                        command.compound = compound
                    if word.text in OPENERS:
                        cases += word.text == "case"
                        compound += 1
                        command.compound = compound
                    if word.text in LEADING or word.text in CLOSERS:
                        continue
                command.words += expand_braces(word)
        flush()
        self.read_heredocs()
        return events

    def is_process_substitution(self):
        return self.peek("<(") or self.peek(">(")

    def skip_arithmetic(self):
        end = self.text.find("))", self.i)
        self.i = len(self.text) if end < 0 else end + 2

    def redirect(self, command, events):
        op = REDIRECT.match(self.text, self.i).group()
        self.i += len(op)
        kind = op.lstrip("0123456789")
        while self.i < len(self.text) and self.text[self.i] in BLANK:
            self.i += 1
        if kind in ("<<", "<<-"):
            delimiter = self.word([])
            body = Heredoc("", delimiter.quoted)
            command.heredocs.append(body)
            self.pending.append((body, delimiter.text, kind == "<<-"))
        elif self.i < len(self.text) and self.text[self.i] not in "\n;&|":
            command.redirects.append((kind, self.word(events)))

    def read_heredocs(self):
        for body, delimiter, strip in self.pending:
            lines = []
            while self.i < len(self.text):
                line = self.line(joined=not body.literal)
                if (line.lstrip("\t") if strip else line) == delimiter:
                    break
                lines.append(line)
            body.text = "\n".join(lines)
        self.pending = []

    def line(self, joined):
        out = ""
        while True:
            end = self.text.find("\n", self.i)
            end = len(self.text) if end < 0 else end
            out += self.text[self.i:end]
            self.i = end + 1
            # The shell drops `\` + newline in an unquoted body before it looks for the delimiter.
            if not joined or self.i > len(self.text) or not re.search(r"(?<!\\)(?:\\\\)*\\$", out):
                return out
            out = out[:-1]

    def word(self, events):
        text, glob, quoted = "", False, False
        while self.i < len(self.text):
            c = self.text[self.i]
            if c == "\\":
                following = self.text[self.i + 1:self.i + 2]
                text += "" if following == "\n" else following
                self.i += 2
            elif c == "'" or self.peek("$'"):
                self.i += 1 if c == "'" else 2
                text += self.single(ansi=c != "'")
                quoted = True
            elif c == '"':
                self.i += 1
                text += self.double(events)
                quoted = True
            elif self.peek("${"):
                text += self.parameter()
            elif self.peek("$(") or c == "`" or (self.is_process_substitution()):
                text += self.substitution(events)
            elif c in BLANK or c in "\r\n;&|()<>":
                if c == "(" and text and not quoted and re.search(r"[*?@+!=]$", text):
                    text += self.parenthesized()  # extended glob `*(…)`, array `a=(…)`
                    continue
                break
            else:
                glob = glob or c in "*?["
                text += c
                self.i += 1
        return Word(text, glob, quoted)

    def parenthesized(self):
        start, depth = self.i, 0
        while self.i < len(self.text):
            depth += {"(": 1, ")": -1}.get(self.text[self.i], 0)
            self.i += 1
            if not depth:
                break
        return self.text[start:self.i]

    def single(self, ansi):
        out = ""
        while self.i < len(self.text) and self.text[self.i] != "'":
            if ansi and self.text[self.i] == "\\":
                out += self.text[self.i]
                self.i += 1
            out += self.text[self.i:self.i + 1]
            self.i += 1
        self.i += 1
        return out

    def double(self, events):
        out = ""
        while self.i < len(self.text) and self.text[self.i] != '"':
            c = self.text[self.i]
            if c == "\\":
                following = self.text[self.i + 1:self.i + 2]
                out += "" if following == "\n" else following if following in '"\\$`' else c + following
                self.i += 2
            elif self.peek("$(") or c == "`":
                out += self.substitution(events)
            else:
                out += c
                self.i += 1
        self.i += 1
        return out

    def parameter(self):
        end = self.text.find("}", self.i)
        end = len(self.text) if end < 0 else end + 1
        out, self.i = self.text[self.i:end], end
        return out

    def substitution(self, events):
        if self.peek("$(("):
            self.skip_arithmetic()
            return "0"
        backtick = self.text[self.i] == "`"
        self.i += 1 if backtick else 2
        outer, self.pending = self.pending, []
        events += [Group("("), *self.list("`" if backtick else ")"), Group(")")]
        self.pending = outer
        return "$()"


def expand_braces(word):
    if word.quoted or "{" not in word.text:
        return [word]
    done, todo = [], [word.text]
    while todo and len(done) + len(todo) < MAX_BRACE_WORDS:
        text = todo.pop(0)
        m = re.search(r"(?<!\$)\{([^{}]*,[^{}]*)\}", text)
        if not m:
            done.append(text)
            continue
        todo = [text[:m.start()] + part + text[m.end():] for part in m.group(1).split(",")] + todo
    return [Word(text, word.glob, False) for text in done + todo]


def parse(text):
    return _Parser(text).list()


def substitutions(text):
    """Events of the `$(…)` and backtick commands in the body of an unquoted heredoc."""
    # In a body `"` is an ordinary character; it must not end the scan.
    parser, events = _Parser(text.replace('"', " ") + '"'), []
    parser.double(events)
    return events
