#!/usr/bin/env python3
"""Does a Bash command (stdin) itself boot a simulator with `simctl boot`? Prints `boot` or `none`.

Quoted text, comments and heredoc bodies are data. A boot inside a script the command runs, or
inside `bash -c '…'`, is not seen: those choose their own simulator setup.
"""
import re
import sys

HEREDOC_RE = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_]\w*)\2([^\n]*)\n.*?^(?(1)\t*)\3[ \t]*$", re.S | re.M)
BOOT_RE = re.compile(
    r"(?:^|[;&|(){}`\n])\s*"
    r"(?:(?:if|elif|while|until|do|then|else|!|time|nohup|env|exec|timeout\s+\S+|[A-Za-z_]\w*=\S*)\s+)*"
    r"(?:(?:/usr/bin/)?xcrun\s+)?simctl\s+(?:--set\s+\S+\s+)?boot(?=\s|$)")
STOCK_RE = re.compile(r"(?:^|[\s;&|(])SIM_STOCK=1\b")


def code_only(command):
    """The command with each quoted span turned into Q and comments removed."""
    text = HEREDOC_RE.sub(r"\4", command.replace("\\\n", " "))
    out, i = [], 0
    while i < len(text):
        char = text[i]
        if char == "\\":
            out.append(text[i:i + 2])
            i += 2
        elif char == "'":
            end = text.find("'", i + 1)
            out.append("Q")
            i = len(text) if end < 0 else end + 1
        elif char == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            out.append("Q")
            i += 1
        elif char == "#" and (i == 0 or text[i - 1].isspace()):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        else:
            out.append(char)
            i += 1
    return "".join(out)


def main():
    code = code_only(sys.stdin.read())
    print("boot" if BOOT_RE.search(code) and not STOCK_RE.search(code) else "none")


if __name__ == "__main__":
    main()
