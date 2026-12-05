#!/usr/bin/env python3
"""List code the staged change leaves without a production caller.

    unused_changed.py [--timeout SECONDS]

Three checks over the staged index, using git and nothing else, so they work the same in any
language toolchain, a single repository or a monorepo, on Linux and macOS:

- added: a definition on a staged production line whose name no other tracked code line
  mentions, or only test code mentions (a seam only the test calls);
- orphaned: an existing definition whose last production mention this change deleted;
- suppressed: a staged line that silences an unused-code warning.

Matching is by name. A same-named symbol elsewhere hides a finding; it never invents one.
Reflection, framework entry points and a library's public API show up as unreferenced and are
for the reader to judge. Definitions carrying an annotation other than a known plain one
(`@GetMapping`, `#[test]`, `@app.route`) and overrides are skipped as framework entry points.

stdout: a markdown list. Exit 0 nothing found, 1 findings, 2 could not check.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mutate_changed import (  # noqa: E402
    HASH_COMMENT_EXTENSIONS,
    TEST_PATH,
    mask_line,
    multiline_string_lines,
)

MODIFIERS = (
    r"(?:(?:public|private|protected|internal|fileprivate|open|static|final|abstract|sealed|data|enum|"
    r"annotation|value|inner|inline|suspend|operator|infix|tailrec|external|const|lateinit|actual|expect|"
    r"override|mutating|nonisolated|async|unsafe|extern|default|export|declare|readonly|synchronized|"
    r"pub(?:\([^)]*\))?)\s+)*"
)
JAVA_MODIFIER = "public|private|protected|static|final|abstract|synchronized|default"
DEFINITIONS = {
    ".go": [
        re.compile(r"^func\s+(?:\([^)]*\)\s*)?(?P<name>[A-Za-z_]\w*)\s*[\[(]"),
        re.compile(r"^(?:type|var|const)\s+(?P<name>[A-Za-z_]\w*)\b"),
    ],
    ".rs": [
        re.compile(r"^\s*(?P<mods>" + MODIFIERS + r")(?:fn|struct|enum|trait|type|const|static|mod|union)\s+"
                   r"(?P<name>[A-Za-z_]\w*)"),
    ],
    ".kt": [
        re.compile(r"^\s*(?P<mods>" + MODIFIERS + r")(?:fun|class|interface|object|typealias)\s+"
                   r"(?:<[^>]*>\s*)?(?:[\w.<>?, ]+\.)?(?P<name>[A-Za-z_]\w*)"),
        re.compile(r"^(?P<mods>" + MODIFIERS + r")(?:val|var)\s+(?:[\w.<>?]+\.)?(?P<name>[A-Za-z_]\w*)"),
    ],
    ".java": [
        re.compile(r"^\s*(?P<mods>" + MODIFIERS + r")(?:class|interface|enum|record|@interface)\s+(?P<name>[A-Za-z_]\w*)"),
        re.compile(r"^\s*(?P<mods>(?:(?:" + JAVA_MODIFIER + r")\s+)+)"
                   r"(?:<[^>]*>\s*)?[\w.<>\[\]?, ]+\s+(?P<name>[A-Za-z_]\w*)\s*\("),
    ],
    # Top level only: members often satisfy an SDK protocol (UIKit delegates) without `override`.
    ".swift": [
        re.compile(r"^(?P<mods>" + MODIFIERS + r"(?:class\s+)?)(?:func|class|struct|enum|protocol|actor|typealias)\s+"
                   r"(?P<name>[A-Za-z_]\w*)"),
    ],
    ".py": [
        re.compile(r"^\s*(?P<mods>(?:async\s+)?)def\s+(?P<name>[A-Za-z_]\w*)"),
        re.compile(r"^class\s+(?P<name>[A-Za-z_]\w*)"),
    ],
    ".sh": [
        re.compile(r"^(?:function\s+)?(?P<name>[A-Za-z_][\w-]*)\s*\(\)\s*\{?"),
    ],
}
TS_DEFINITIONS = [
    re.compile(r"^\s*export\s+(?:default\s+)?(?:declare\s+)?(?:async\s+)?(?:abstract\s+)?"
               r"(?:function\*?|class|const|let|var|interface|type|enum|namespace)\s+(?P<name>[A-Za-z_$][\w$]*)"),
    re.compile(r"^(?:declare\s+)?(?:async\s+)?(?:abstract\s+)?(?:function\*?|class|const|let|interface|type|enum)\s+"
               r"(?P<name>[A-Za-z_$][\w$]*)"),
]
for _suffix in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
    DEFINITIONS[_suffix] = TS_DEFINITIONS
DEFINITIONS[".kts"] = DEFINITIONS[".kt"]
DEFINITIONS[".bash"] = DEFINITIONS[".sh"]
CODE_PATHSPECS = [f"*{suffix}" for suffix in DEFINITIONS]

# Annotations that do not register the definition with a framework; anything else (routes, DI,
# tests, previews, exported symbols) means a caller exists outside the source text.
PLAIN_ANNOTATIONS = {
    "Composable", "Deprecated", "Suppress", "SuppressWarnings", "JvmStatic", "JvmOverloads", "OptIn", "Throws",
    "Transactional", "Synchronized", "VisibleForTesting", "Nullable", "NonNull", "NotNull", "Volatile",
    "staticmethod", "classmethod", "property", "cached_property", "cache", "lru_cache", "functools.cache",
    "functools.lru_cache", "wraps", "abstractmethod", "derive", "inline", "must_use", "allow", "expect", "doc",
    "track_caller", "cold", "MainActor", "discardableResult", "available", "inlinable", "usableFromInline",
    "frozen", "dataclass", "Serializable", "Immutable", "Stable",
}
ANNOTATION = re.compile(r"^\s*(?:@(?:file:)?|#\[)\s*([A-Za-z_][\w.]*)")
INLINE_ANNOTATION = re.compile(r"@([A-Za-z_][\w.]*)(?:\([^)]*\))?\s+(?=\S)")
OVERRIDE = re.compile(r"\boverride\b")

# Names that implement a library interface or are called by a runtime, not by repository code.
ENTRY_NAMES = {
    "main", "init", "setUp", "tearDown", "default", "String", "Error", "ServeHTTP", "MarshalJSON",
    "UnmarshalJSON", "MarshalText", "UnmarshalText", "MarshalYAML", "UnmarshalYAML", "Scan", "Value", "Len",
    "Less", "Swap", "Read", "Write", "Close", "Unwrap", "Is", "As", "Format", "GoString", "Reset", "ProtoMessage",
    "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "generateMetadata", "generateStaticParams",
    "generateViewport", "metadata", "viewport", "loader", "action", "middleware", "config", "revalidate",
    "dynamic", "runtime", "getServerSideProps", "getStaticProps", "getStaticPaths", "fmt", "drop", "from",
    "deref", "deref_mut", "into", "try_from", "next", "clone", "eq", "hash", "serialize", "deserialize",
}
SKIP_NAME = re.compile(r"^(?:Test|Benchmark|Fuzz|Example)[A-Z_]|^__\w+__$|^_+$")

SUPPRESSIONS = [
    ("Rust allow(dead_code/unused)", re.compile(r"#!?\[\s*(?:allow|expect)\s*\([^)]*\b(?:dead_code|unused\w*)\b")),
    ("Kotlin/Java @Suppress unused", re.compile(r"@(?:file:)?Suppress(?:Warnings)?\s*\([^)]*\"(?:unused|UNUSED_\w+)\"")),
    ("Go nolint unused", re.compile(r"//\s*nolint:[\w,-]*\b(?:unused|deadcode|varcheck|structcheck)\b")),
    ("Go blank assignment", re.compile(r"^\s*var\s+_\s*=\s*[A-Za-z_][\w.]*\s*$")),
    ("eslint no-unused-vars disabled", re.compile(r"eslint-disable[\w-]*\s[^\n]*no-unused-vars")),
    ("Python noqa unused", re.compile(r"#\s*noqa:\s*[\w,\s]*\b(?:F401|F811|F841)\b")),
]

IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")
SHELL_IDENTIFIER = re.compile(r"[A-Za-z_][\w-]*")
KEYWORDS = {
    "if", "else", "for", "while", "return", "func", "fn", "fun", "function", "def", "class", "struct", "enum",
    "type", "const", "let", "var", "val", "static", "pub", "self", "this", "super", "nil", "null", "None", "true",
    "false", "True", "False", "import", "from", "package", "use", "mod", "new", "await", "async", "try", "catch",
    "throw", "match", "when", "case", "switch", "break", "continue", "defer", "go", "range", "make", "len",
    "append", "print", "println", "Println", "Printf", "Sprintf", "Errorf", "string", "int", "bool", "error",
    "interface", "object", "impl", "trait", "where", "export", "default", "void", "undefined", "typeof",
    "instanceof", "Some", "Ok", "Err", "Self", "String", "Vec", "Option", "Result", "unwrap", "expect", "clone",
    "into", "map", "filter", "push", "get", "set", "has", "delete", "keys", "values", "length", "size",
    "toString", "console", "log", "err", "ctx", "echo", "local", "then", "done", "esac", "elif", "fi",
}
MAX_ORPHAN_CANDIDATES = 3000
DEFINITION_KEYWORD = (
    r"func|fn|fun|function\*?|def|class|struct|enum|trait|interface|object|record|type|typealias|protocol|"
    r"actor|const|let|var|val|static|mod|union"
)
# Beyond mutate_changed's TEST_PATH: Gradle source sets (androidTest, testFixtures, integrationTest),
# JVM test class names, mocks, e2e suites and Storybook stories.
MORE_TEST_PATH = re.compile(
    r"(^|/)src/\w*[Tt]est\w*/|(^|/)(e2e|__mocks__|mocks?)/|(Test|Tests|Spec)\.(kt|kts|java)$|\.stories\.[jt]sx?$"
)
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class CheckError(Exception):
    pass


@dataclass(frozen=True)
class Definition:
    path: str
    lineno: int
    name: str


def git(root: Path, *args: str, timeout: float = 120) -> str:
    try:
        out = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=root, capture_output=True, text=True, timeout=timeout,
                             errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"git {args[0]} timed out after {timeout:.0f}s") from exc
    if out.returncode not in (0, 1) or (out.returncode == 1 and out.stderr.strip()):
        raise CheckError(f"git {' '.join(args[:3])} failed: {out.stderr.strip()[:300]}")
    return out.stdout


def repo_root() -> Path:
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if out.returncode != 0:
        raise CheckError("not inside a git repository")
    return Path(out.stdout.strip())


def is_test_path(path: str) -> bool:
    return bool(TEST_PATH.search(path) or MORE_TEST_PATH.search(path))



def code_part(line: str, suffix: str) -> str:
    """`line` without its trailing comment; string literals stay, since names in them are references."""
    stripped = line.lstrip()
    if stripped.startswith(("//", "/*", "* ", "*/")) or stripped == "*" or (
        stripped.startswith("#") and suffix in HASH_COMMENT_EXTENSIONS | {".bash"}
    ):
        return ""
    masked = mask_line(line, suffix)
    end = len(masked.rstrip("\0"))
    if end < len(line) and line[end:].lstrip().startswith(("//", "#")):
        return line[:end]
    return line


def definition_name(line: str, suffix: str) -> str | None:
    for pattern in DEFINITIONS.get(suffix, ()):
        match = pattern.match(line)
        if not match:
            continue
        mods = match.groupdict().get("mods") or ""
        if OVERRIDE.search(mods):
            return None
        return match.group("name")
    return None


def has_entry_annotation(lines: list[str], index: int) -> bool:
    """True when the definition at `lines[index]` (0-based) carries a framework annotation."""
    names = [m.group(1) for m in INLINE_ANNOTATION.finditer(lines[index].split("(")[0])]
    cursor = index - 1
    while cursor >= 0:
        match = ANNOTATION.match(lines[cursor])
        if not match:
            break
        names.append(match.group(1))
        cursor -= 1
    return any(name.split(".")[-1] not in PLAIN_ANNOTATIONS and name not in PLAIN_ANNOTATIONS for name in names)


def rust_trait_impl_lines(lines: list[str]) -> set[int]:
    """0-based indexes of lines inside a top-level `impl Trait for Type` block."""
    inside: set[int] = set()
    in_impl = False
    for index, line in enumerate(lines):
        if line.startswith("impl") and re.search(r"\bfor\b", line):
            in_impl = True
        elif line.startswith("}"):
            in_impl = False
        elif in_impl:
            inside.add(index)
    return inside


def staged_diff(root: Path) -> tuple[dict[str, list[int]], list[tuple[str, int, str]]]:
    """Added line numbers per path, and (path, HEAD line number, text) of every deleted line."""
    diff = git(root, "diff", "--cached", "-U0", "--no-color", "--no-ext-diff", "--src-prefix=a/",
               "--dst-prefix=b/", "--inter-hunk-context=0")
    added: dict[str, list[int]] = {}
    deleted: list[tuple[str, int, str]] = []
    old_path = new_path = None
    lineno = old_lineno = old_left = new_left = 0
    for raw in diff.splitlines():
        if old_left or new_left:
            if raw.startswith("+"):
                if new_path:
                    added.setdefault(new_path, []).append(lineno)
                lineno += 1
                new_left -= 1
            elif raw.startswith("-"):
                if old_path:
                    deleted.append((old_path, old_lineno, raw[1:]))
                old_lineno += 1
                old_left -= 1
            continue
        if raw.startswith("--- "):
            old_path = raw[6:].rstrip("\t") if raw.startswith("--- a/") else None
        elif raw.startswith("+++ "):
            new_path = raw[6:].rstrip("\t") if raw.startswith("+++ b/") else None
        elif hunk := HUNK.match(raw):
            old_lineno, old_left = int(hunk.group(1)), int(hunk.group(2) or "1")
            lineno, new_left = int(hunk.group(3)), int(hunk.group(4) or "1")
    return added, deleted


def index_lines(root: Path, path: str) -> list[str]:
    return git(root, "show", f":{path}").splitlines()


def blobs(root: Path, specs: list[str], timeout: float) -> dict[str, list[str]]:
    """Lines of each `<rev>:<path>` in one `git cat-file --batch` call; missing objects are left out."""
    if not specs:
        return {}
    try:
        out = subprocess.run(["git", "cat-file", "--batch"], cwd=root, input="\n".join(specs).encode() + b"\n",
                             capture_output=True, timeout=timeout).stdout
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"git cat-file timed out after {timeout:.0f}s") from exc
    result: dict[str, list[str]] = {}
    offset = 0
    for spec in specs:
        end = out.index(b"\n", offset)
        header = out[offset:end].split()
        offset = end + 1
        if len(header) != 3 or header[1] != b"blob":
            continue
        size = int(header[2])
        result[spec] = out[offset:offset + size].decode("utf-8", "replace").splitlines()
        offset += size + 1
    return result


def rust_test_lines(lines: list[str]) -> set[int]:
    """1-based lines of items under `#[cfg(test)]` (a module or a single item), or every line under
    a file-level `#![cfg(test)]`."""
    if any(line.strip() == "#![cfg(test)]" for line in lines):
        return set(range(1, len(lines) + 1))
    inside: set[int] = set()
    index = 0
    while index < len(lines):
        if lines[index].strip() != "#[cfg(test)]":
            index += 1
            continue
        end = index + 1
        depth, opened = 0, False
        while end < len(lines):
            code = mask_line(lines[end], ".rs")
            depth += code.count("{") - code.count("}")
            opened = opened or "{" in code
            if (opened and depth <= 0) or (not opened and code.rstrip("\0 \t").endswith(";")):
                break
            end += 1
        inside.update(range(index + 1, end + 2))
        index = end + 1
    return inside


def checked_lines(path: str, lines: list[str]) -> list[int]:
    """0-based indexes eligible for definitions: not in strings, Rust `cfg(test)` items or trait impls."""
    suffix = Path(path).suffix
    skip = {n - 1 for n in multiline_string_lines(lines, suffix)}
    if suffix == ".rs":
        skip |= {n - 1 for n in rust_test_lines(lines)} | rust_trait_impl_lines(lines)
    return [i for i in range(len(lines)) if i not in skip]


def added_definitions(root: Path, added: dict[str, list[int]]) -> tuple[list[Definition], list[str]]:
    definitions: list[Definition] = []
    suppressions: list[str] = []
    for path, numbers in sorted(added.items()):
        suffix = Path(path).suffix
        if suffix not in DEFINITIONS or is_test_path(path):
            continue
        lines = index_lines(root, path)
        wanted = set(numbers)
        for lineno in sorted(wanted):
            if 0 < lineno <= len(lines):
                for label, pattern in SUPPRESSIONS:
                    if pattern.search(lines[lineno - 1]):
                        suppressions.append(f"- `{path}:{lineno}` {label}: `{lines[lineno - 1].strip()[:120]}`")
        for index in checked_lines(path, lines):
            if index + 1 not in wanted:
                continue
            name = definition_name(lines[index], suffix)
            if not name or name in ENTRY_NAMES or SKIP_NAME.search(name) or has_entry_annotation(lines, index):
                continue
            definitions.append(Definition(path, index + 1, name))
    return definitions, suppressions


@dataclass
class Mentions:
    definitions: list[tuple[str, int]]
    production: int = 0
    tests: int = 0


def grep_index(root: Path, pcre: str, ere: str, timeout: float) -> str:
    """`git grep` over tracked code in the index: PCRE, or ERE when git was built without it.

    Name lists go in as one alternation, not `-w -F -f`: git checks fixed-string lists pattern by
    pattern, which took 50 s for 116 names on a 9k-file repository against 0.8 s for PCRE and 5 s
    for ERE.
    """
    last_error = ""
    for flag, pattern in (("-P", pcre), ("-E", ere)):
        try:
            out = subprocess.run(
                ["git", "-c", "core.quotePath=false", "grep", "--cached", "-n", "-I", "--no-color", flag,
                 "-e", pattern, "--", *CODE_PATHSPECS],
                cwd=root, capture_output=True, text=True, timeout=timeout, errors="replace",
            )
        except subprocess.TimeoutExpired as exc:
            raise CheckError(f"git grep timed out after {timeout:.0f}s; raise --timeout") from exc
        if out.returncode in (0, 1):
            return out.stdout
        last_error = out.stderr.strip()[:300]
    raise CheckError(f"git grep failed: {last_error}")


def alternation(names: set[str]) -> str:
    return "|".join(sorted(name.replace("$", "\\$") for name in names))


def grep_names(root: Path, names: set[str], timeout: float) -> str:
    """Index lines of tracked code mentioning any of `names` as a whole word."""
    alt = alternation(names)
    return grep_index(root, f"(?<![\\w$])(?:{alt})(?![\\w$])",
                      f"(^|[^A-Za-z0-9_$])({alt})($|[^A-Za-z0-9_$])", timeout)


def defined_names(root: Path, names: set[str], timeout: float) -> set[str]:
    """The subset of `names` some tracked code line defines (see DEFINITIONS)."""
    if not names:
        return set()
    alt = alternation(names)
    out = grep_index(
        root,
        rf"(?:^|[^\w$])(?:{DEFINITION_KEYWORD})\s+(?:\([^)]*\)\s*)?(?:<[^>]*>\s*)?(?:[\w.<>?]+\.)?(?:{alt})(?![\w$])"
        rf"|^\s*(?:function\s+)?(?:{alt})\s*\(\)"
        rf"|^\s*(?:(?:{JAVA_MODIFIER})\s+)+[\w.<>\[\]?, ]+\s+(?:{alt})\s*\(",
        rf"(^|[^A-Za-z0-9_$])({DEFINITION_KEYWORD})[[:space:]]+(\([^)]*\)[[:space:]]*)?(<[^>]*>[[:space:]]*)?"
        rf"([A-Za-z0-9_.<>?]+\.)?({alt})($|[^A-Za-z0-9_$])"
        rf"|^[[:space:]]*(function[[:space:]]+)?({alt})[[:space:]]*\(\)"
        rf"|^[[:space:]]*(({JAVA_MODIFIER})[[:space:]]+)+[][A-Za-z0-9_.<>?, ]+[[:space:]]+({alt})[[:space:]]*\(",
        timeout,
    )
    found: set[str] = set()
    for raw in out.splitlines():
        path, _, rest = raw.partition(":")
        name = definition_name(rest.partition(":")[2], Path(path).suffix)
        if name in names:
            found.add(name)
    return found


def rust_test_line_sets(root: Path, rev: str, paths: set[str], timeout: float) -> dict[str, set[int]]:
    """`rust_test_lines` for each Rust path at `rev` (":" for the index) that has a `cfg(test)`."""
    wanted = sorted(path for path in paths if path.endswith(".rs"))
    if not wanted:
        return {}
    pattern = r"^[[:space:]]*#!?\[cfg\(test\)\]"
    target = ["--cached"] if rev == ":" else [rev.rstrip(":")]
    out = git(root, "grep", "-l", "--no-color", "-E", "-e", pattern, *target, "--", *wanted, timeout=timeout)
    has_tests = {line.split(":", 1)[1] if rev != ":" else line for line in out.splitlines()}
    contents = blobs(root, [f"{rev}{path}" for path in sorted(has_tests)], timeout)
    return {spec[len(rev):]: rust_test_lines(lines) for spec, lines in contents.items()}


def mentions(root: Path, names: set[str], timeout: float) -> dict[str, Mentions]:
    """Every tracked code line in the index that mentions one of `names`, split by kind."""
    result = {name: Mentions([]) for name in names}
    if not names:
        return result
    out = grep_names(root, names, timeout)
    hit_paths = {raw.partition(":")[0] for raw in out.splitlines()}
    rust_tests = rust_test_line_sets(root, ":", hit_paths, timeout)
    for raw in out.splitlines():
        path, _, rest = raw.partition(":")
        number, _, text = rest.partition(":")
        if not number.isdigit():
            continue
        suffix = Path(path).suffix
        code = code_part(text, suffix)
        present = set(identifier_pattern(suffix).findall(code)) & names
        if not present:
            continue
        defined = definition_name(text, suffix)
        in_test = is_test_path(path)
        if suffix == ".rs" and not in_test:
            in_test = int(number) in rust_tests.get(path, ())
        for name in present:
            if name == defined:
                result[name].definitions.append((path, int(number)))
            elif in_test:
                result[name].tests += 1
            else:
                result[name].production += 1
    return result


def identifier_pattern(suffix: str) -> re.Pattern[str]:
    """Shell function names may contain `-`; elsewhere `-` ends a name."""
    return SHELL_IDENTIFIER if suffix in {".sh", ".bash"} else IDENTIFIER


def orphan_candidates(root: Path, deleted: list[tuple[str, int, str]], added_names: set[str],
                      timeout: float) -> set[str]:
    names: set[str] = set()
    head_tests = rust_test_line_sets(root, "HEAD:", {path for path, _, _ in deleted}, timeout)
    for path, old_lineno, text in deleted:
        suffix = Path(path).suffix
        if suffix not in DEFINITIONS or is_test_path(path) or old_lineno in head_tests.get(path, ()):
            continue
        defined = definition_name(text, suffix)
        code = code_part(text, suffix)
        for match in identifier_pattern(suffix).finditer(code):
            name = match.group()
            if name != defined and len(name) >= 3 and name not in KEYWORDS and name not in ENTRY_NAMES and not SKIP_NAME.search(name):
                names.add(name)
    return names - added_names


def check(root: Path, timeout: float) -> list[str]:
    added, deleted = staged_diff(root)
    definitions, suppressions = added_definitions(root, added)
    added_names = {d.name for d in definitions}
    candidates = sorted(orphan_candidates(root, deleted, added_names, timeout))
    notes = []
    if len(candidates) > MAX_ORPHAN_CANDIDATES:
        notes.append(f"- orphan check limited to {MAX_ORPHAN_CANDIDATES} of {len(candidates)} names the change deleted")
        candidates = candidates[:MAX_ORPHAN_CANDIDATES]
    # Most names on deleted lines are locals and fields; only those with a definition get the
    # mention search, which is the expensive one.
    candidates = sorted(defined_names(root, set(candidates), timeout))
    found = mentions(root, added_names | set(candidates), timeout)

    unreferenced, test_only, orphaned = [], [], []
    for d in definitions:
        m = found[d.name]
        if m.production or len(m.definitions) > 1:
            continue
        (test_only if m.tests else unreferenced).append(f"- `{d.path}:{d.lineno}` `{d.name}`")
    for name in candidates:
        m = found[name]
        if m.production or len(m.definitions) != 1:
            continue
        path, lineno = m.definitions[0]
        if is_test_path(path):
            continue
        lines = index_lines(root, path)
        if lineno - 1 not in checked_lines(path, lines) or has_entry_annotation(lines, lineno - 1):
            continue
        orphaned.append(f"- `{path}:{lineno}` `{name}`" + (" (tests still call it)" if m.tests else ""))

    sections = [
        ("Added, mentioned by no other code", unreferenced),
        ("Added, called only from tests (a seam only the test calls)", test_only),
        ("Orphaned: this change deleted its last production mention", orphaned),
        ("Added unused-code suppressions", suppressions),
    ]
    report = []
    for title, items in sections:
        if items:
            report.append(f"### {title}\n" + "\n".join(items))
    if report and notes:
        report.append("\n".join(notes))
    return report


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--timeout", type=float, default=120, help="seconds per git grep (default 120)")
    args = parser.parse_args(argv)
    try:
        root = repo_root()
        report = check(root, args.timeout)
    except CheckError as exc:
        print(f"unused_changed: {exc}", file=sys.stderr)
        return 2
    if not report:
        print("unused_changed: nothing found in the staged change")
        return 0
    print("\n\n".join(report))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
