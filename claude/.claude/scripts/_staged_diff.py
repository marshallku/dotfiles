"""Line-level reading of `git diff -U0` output, shared by the staged-diff tools.

Run git with DIFF_ARGS (and `-c core.quotePath=false`) and hand the text to parse_diff. Paths are
relative to the repository root; a path git still C-quotes (tab, quote, backslash, control bytes)
is unquoted, so no file silently drops out of the result.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

GIT_CONFIG = ("-c", "core.quotePath=false")
DIFF_ARGS = (
    "diff", "-U0", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/", "--inter-hunk-context=0",
)
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


@dataclass
class DiffLines:
    added: dict[str, list[int]] = field(default_factory=dict)
    deleted: list[tuple[str, int, str]] = field(default_factory=list)


def unquote_path(raw: str) -> str:
    """Undo git's C-style quoting (`"b/tab\\ty.rs"`); an unquoted path is returned as is."""
    raw = raw.rstrip("\t")
    if not (len(raw) >= 2 and raw.startswith('"') and raw.endswith('"')):
        return raw
    body, out, i = raw[1:-1], bytearray(), 0
    while i < len(body):
        char = body[i]
        if char != "\\" or i + 1 >= len(body):
            out += char.encode("utf-8", "surrogateescape")
            i += 1
            continue
        nxt = body[i + 1]
        if nxt in "0123" and re.fullmatch(r"[0-7]{3}", body[i + 1:i + 4]):
            out.append(int(body[i + 1:i + 4], 8))
            i += 4
        else:
            out.append(ESCAPES.get(nxt, ord(nxt)))
            i += 2
    return out.decode("utf-8", "surrogateescape")


def side_path(header: str, prefix: str) -> str | None:
    """Path from a `--- a/x` or `+++ b/x` header, None for /dev/null."""
    path = unquote_path(header[4:])
    return path[len(prefix):] if path.startswith(prefix) else None


def parse_diff(text: str) -> DiffLines:
    """Added line numbers (new side) per path and (path, old line number, text) of every deleted line."""
    result = DiffLines()
    old_path = new_path = None
    new_lineno = old_lineno = old_left = new_left = 0
    for raw in text.splitlines():
        if old_left or new_left:
            if raw.startswith("+"):
                if new_path is not None:
                    result.added.setdefault(new_path, []).append(new_lineno)
                new_lineno += 1
                new_left -= 1
            elif raw.startswith("-"):
                if old_path is not None:
                    result.deleted.append((old_path, old_lineno, raw[1:]))
                old_lineno += 1
                old_left -= 1
            continue
        if raw.startswith("--- "):
            old_path = side_path(raw, "a/")
        elif raw.startswith("+++ "):
            new_path = side_path(raw, "b/")
        elif hunk := HUNK.match(raw):
            old_lineno, old_left = int(hunk.group(1)), int(hunk.group(2) or "1")
            new_lineno, new_left = int(hunk.group(3)), int(hunk.group(4) or "1")
    return result
