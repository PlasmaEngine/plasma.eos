#!/usr/bin/env python3
"""Validates a Plasma package repository without an engine or SDK.

Checks Package.plPackage and some repository hygiene, prints every problem found and exits with 1
if there was one. Python standard library only, and nothing in here is specific to one package:
every package repository carries an identical copy.

Usage: python validate_package.py [package directory, default: current directory]
"""

import os
import re
import subprocess
import sys
from pathlib import Path

MANIFEST = "Package.plPackage"
REQUIRED_FIELDS = ("Version", "MinEngineVersion", "MaxEngineVersion", "AbiTag")

# Tags gained their -abi<N> part before this engine version. Older packages may still omit it.
ABI_NUMBER_REQUIRED_FROM = "0.13.0"

NUM = r"(?:0|[1-9][0-9]*)"
PRERELEASE = rf"(?:{NUM}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
SEMVER = re.compile(
    rf"({NUM})\.({NUM})\.({NUM})"
    rf"(?:-({PRERELEASE}(?:\.{PRERELEASE})*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
# <platform>-<compiler><major>-<engine version>[-abi<N>]-<configuration>
ABI_TAG = re.compile(
    r"(?P<platform>(?:win|linux|macos|android|ios)[a-z0-9_]*(?:-[a-z0-9_]+)?)"
    r"-(?P<compiler>msvc|clang|gcc)[0-9]+"
    rf"-(?P<version>{NUM}\.{NUM}\.{NUM})"
    rf"(?:-abi(?P<abi>{NUM}))?"
    r"-(?P<config>dev|debug|rel)"
)
PACKAGE_ID = re.compile(r"[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)+")
# One or more comparators: "^1.0", "~1.2.3", "1.4.0", ">=1.0 <2.0". "*" is handled separately.
COMPARATOR = rf"(?:\^|~|>=|<=|>|<|=)?\s*{NUM}(?:\.{NUM}(?:\.{NUM}(?:-{PRERELEASE}(?:\.{PRERELEASE})*)?)?)?"
RANGE = re.compile(rf"{COMPARATOR}(?:(?:\s*,\s*|\s+){COMPARATOR})*")

PRIMITIVES = {
    "bool", "string", "ref", "type", "float", "double", "half", "float16", "float32", "float64",
    "int8", "int16", "int32", "int64", "uint8", "uint16", "uint32", "uint64",
    "unsigned_int8", "unsigned_int16", "unsigned_int32", "unsigned_int64",
}


# ---- manifest parsing (OpenDDL) ---------------------------------------------

class ParseError(Exception):
    def __init__(self, line, message):
        super().__init__(message)
        self.line = line


class Node:
    """A structure. `values` is set for primitive data, `children` for everything else."""

    def __init__(self, kind, name, line):
        self.kind, self.name, self.line = kind, name, line
        self.values, self.children = [], []


TOKEN = re.compile(
    r"""(?P<space>\s+|//[^\n]*|/\*.*?\*/)
      | "(?P<string>(?:[^"\\]|\\.)*)"
      | (?P<punct>[{},])
      | (?P<word>[^\s{},"/]+)""",
    re.VERBOSE | re.DOTALL,
)
ESCAPES = {"n": "\n", "r": "\r", "t": "\t"}


def tokenize(text):
    tokens, pos, line = [], 0, 1
    while pos < len(text):
        match = TOKEN.match(text, pos)
        if not match:
            what = {'"': "unterminated string", "/": "unterminated comment or stray '/'"}
            raise ParseError(line, what.get(text[pos], f"unexpected character {text[pos]!r}"))
        if match.lastgroup != "space":
            value = match.group(match.lastgroup)
            if match.lastgroup == "string":
                value = re.sub(r"\\(.)", lambda m: ESCAPES.get(m[1], m[1]), value, flags=re.DOTALL)
            tokens.append((match.lastgroup, value, line))
        line += match.group().count("\n")
        pos = match.end()
    tokens.append(("end", "end of file", line))
    return tokens


class Parser:
    def __init__(self, text):
        self.tokens, self.pos = tokenize(text), 0

    def next(self):
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def at(self, kind, value=None):
        token = self.tokens[self.pos]
        return token[0] == kind and (value is None or token[1] == value)

    def parse(self):
        nodes = []
        while not self.at("end"):
            nodes.append(self.structure())
        return nodes

    def structure(self):
        kind, value, line = self.next()
        if kind != "word" or not re.fullmatch(r"[A-Za-z_]\w*", value):
            raise ParseError(line, f"expected a type name, found {value!r}")
        node = Node(value, None, line)
        if self.at("word"):
            _, name, line = self.next()
            if not re.fullmatch(r"[%$][A-Za-z_]\w*", name):
                raise ParseError(line, f"expected a %Name or '{{' after '{value}', found {name!r}")
            node.name = name[1:]
        kind, value, line = self.next()
        if (kind, value) != ("punct", "{"):
            raise ParseError(line, f"expected '{{' after '{node.name or node.kind}', found {value!r}")

        if node.kind in PRIMITIVES:
            self.data(node)
            return node
        while not self.at("punct", "}"):
            if self.at("end"):
                raise ParseError(node.line, f"'{node.name or node.kind}' is missing its closing '}}'")
            node.children.append(self.structure())
        self.next()
        return node

    def data(self, node):
        label = node.name or node.kind
        if self.at("punct", "}"):
            self.next()
            return
        while True:
            kind, value, line = self.next()
            if kind != ("string" if node.kind == "string" else "word"):
                raise ParseError(line, f"'{label}' expects {node.kind} values, found {value!r}")
            node.values.append(value)
            kind, value, line = self.next()
            if (kind, value) == ("punct", "}"):
                return
            if (kind, value) != ("punct", ","):
                raise ParseError(line, f"expected ',' or '}}' in '{label}', found {value!r}")


# ---- checks -----------------------------------------------------------------

class Report:
    def __init__(self):
        self.errors = self.warnings = 0

    def add(self, level, message, path, line):
        where = f"{path}:{line}" if line else path
        print(f"{level}: {where}: {message}")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            def escape(text, extra=""):
                for char in "%\r\n" + extra:
                    text = text.replace(char, f"%{ord(char):02X}")
                return text
            position = f",line={line}" if line else ""
            print(f"::{level} file={escape(path, ':,')}{position}::{escape(message)}")

    def error(self, message, path=MANIFEST, line=None):
        self.errors += 1
        self.add("error", message, path, line)

    def warning(self, message, path=MANIFEST, line=None):
        self.warnings += 1
        self.add("warning", message, path, line)


def version_key(text):
    """Sort key with semver precedence, or None if `text` is not a semantic version."""
    match = SEMVER.fullmatch(text)
    if not match:
        return None
    pre = match[4]
    parts = [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".")] if pre else []
    return (int(match[1]), int(match[2]), int(match[3])), not pre, parts


def string_field(block, name, report, required=True):
    """The single string in %name as (value, line), or None after reporting what is wrong."""
    found = [child for child in block.children if child.name == name]
    if not found:
        if required:
            report.error(f"{block.kind} has no %{name}", line=block.line)
        return None
    if len(found) > 1:
        report.error(f"{block.kind} declares %{name} more than once", line=found[1].line)
        return None
    node = found[0]
    if node.kind != "string" or len(node.values) != 1:
        report.error(f'%{name} must be exactly one string, like string %{name}{{"..."}}', line=node.line)
        return None
    return node.values[0], node.line


def check_abi_tag(field, low, high, report):
    tag, line = field
    match = ABI_TAG.fullmatch(tag)
    if not match:
        report.error(f"%AbiTag \"{tag}\" is malformed, expected <platform>-<compiler><major>-"
                     "<engine version>-abi<N>-<dev|debug|rel>, like win64-msvc19-0.14.6-abi22-dev", line=line)
        return
    version = version_key(match["version"])
    if match["abi"] is None:
        if version >= version_key(ABI_NUMBER_REQUIRED_FROM):
            report.error(f"%AbiTag \"{tag}\" has no -abi<N> part, which engine "
                         f"{ABI_NUMBER_REQUIRED_FROM} and later need", line=line)
        else:
            report.warning(f"%AbiTag \"{tag}\" uses the legacy form without -abi<N>", line=line)
    if low and version < low[0]:
        report.error(f"%AbiTag \"{tag}\" is for an engine older than %MinEngineVersion \"{low[1]}\"", line=line)
    if high and version > high[0]:
        report.error(f"%AbiTag \"{tag}\" is for an engine newer than %MaxEngineVersion \"{high[1]}\"", line=line)


def check_requires(info, own_id, report):
    """No Requires block at all means no dependencies. One that is there has to be complete."""
    seen = set()
    for node in info.children:
        if "requires" not in (node.kind.lower(), (node.name or "").lower()):
            continue
        if node.kind != "Requires" or node.name:
            report.error('a dependency must be written as Requires { string %Id{"..."} string %Range{"..."} }',
                         line=node.line)
            continue
        package = string_field(node, "Id", report)
        version_range = string_field(node, "Range", report)
        if package:
            name, line = package
            if not PACKAGE_ID.fullmatch(name):
                report.error(f"Requires %Id \"{name}\" is not a package id like plasma.cameras", line=line)
            elif name == own_id:
                report.error(f"the package requires itself (\"{name}\")", line=line)
            elif name in seen:
                report.error(f"\"{name}\" is required more than once", line=line)
            seen.add(name)
        if version_range:
            text, line = version_range
            if text != "*" and not RANGE.fullmatch(text):
                report.error(f"Requires %Range \"{text}\" is not a version range like ^1.0", line=line)


def check_manifest(root, report):
    try:
        text = (root / MANIFEST).read_bytes().decode("utf-8-sig")
        nodes = Parser(text).parse()
    except FileNotFoundError:
        return report.error("the file is missing")
    except UnicodeDecodeError as error:
        return report.error(f"the file is not valid UTF-8: {error}")
    except ParseError as error:
        return report.error(str(error), line=error.line)

    for node in nodes:
        if node.kind != "PackageInfo":
            report.error(f"unexpected top-level '{node.kind}', everything belongs inside PackageInfo", line=node.line)
    infos = [node for node in nodes if node.kind == "PackageInfo"]
    if len(infos) != 1:
        return report.error(f"expected exactly one top-level PackageInfo block, found {len(infos)}")
    info = infos[0]

    fields = {name: string_field(info, name, report) for name in REQUIRED_FIELDS}
    versions = {}
    for name in ("Version", "MinEngineVersion", "MaxEngineVersion"):
        if not fields[name]:
            continue
        value, line = fields[name]
        if name == "MaxEngineVersion" and value == "":
            continue  # unbounded
        key = version_key(value)
        if key is None:
            report.error(f"%{name} \"{value}\" is not a semantic version like 1.2.3", line=line)
        else:
            versions[name] = key, value

    low, high = versions.get("MinEngineVersion"), versions.get("MaxEngineVersion")
    if low and high and low[0] > high[0]:
        report.error(f"%MinEngineVersion \"{low[1]}\" is newer than %MaxEngineVersion \"{high[1]}\"",
                     line=fields["MinEngineVersion"][1])

    if fields["AbiTag"]:
        check_abi_tag(fields["AbiTag"], low, high, report)
    for component in info.children:
        if component.kind == "Component":
            override = string_field(component, "AbiTag", report, required=False)
            if override:
                check_abi_tag(override, low, high, report)

    own_id = string_field(info, "Id", report, required=False)
    check_requires(info, own_id and own_id[0], report)


def git(root, *arguments, data=None):
    return subprocess.run(["git", "-C", str(root), *arguments], input=data, check=True,
                          stdout=subprocess.PIPE).stdout


LFS_HEADER = b"version https://git-lfs.github.com/spec/"
LFS_POINTER = re.compile(rb"version https://git-lfs\.github\.com/spec/v1\n(?:ext-[^\n]+\n)*"
                         rb"oid sha256:[0-9a-f]{64}\nsize [0-9]+\n?")
LFS_POINTER_MAX_SIZE = 1024


def check_lfs(root, report):
    """Compares .gitattributes with the committed blobs, so no LFS content has to be downloaded."""
    blobs = {}
    for entry in git(root, "ls-files", "-s", "-z").split(b"\0"):
        if entry:
            meta, path = entry.split(b"\t", 1)
            mode, sha, _ = meta.split()
            if mode in (b"100644", b"100755"):
                blobs[path] = sha
    if not blobs:
        return

    attributes = git(root, "check-attr", "-z", "--stdin", "filter", data=b"\0".join(blobs) + b"\0").split(b"\0")
    tracked = {path for path, value in zip(attributes[0::3], attributes[2::3]) if value == b"lfs"}

    shas = sorted(set(blobs.values()))
    sizes = {}
    for line in git(root, "cat-file", "--batch-check", data=b"\n".join(shas) + b"\n").splitlines():
        sha, _, size = line.split()
        sizes[sha] = int(size)

    small = [sha for sha in shas if sizes[sha] <= LFS_POINTER_MAX_SIZE]
    output = git(root, "cat-file", "--batch", data=b"".join(sha + b"\n" for sha in small))
    contents, pos = {}, 0
    for sha in small:
        start = output.index(b"\n", pos) + 1
        pos = start + sizes[sha] + 1
        contents[sha] = output[start:pos - 1]

    for path, sha in blobs.items():
        content = contents.get(sha, b"")
        name = path.decode("utf-8", "replace")
        if content.startswith(LFS_HEADER):
            if path not in tracked:
                report.error("is a Git LFS pointer, but .gitattributes does not track it with LFS", name)
            elif not LFS_POINTER.fullmatch(content):
                report.error("is a damaged Git LFS pointer", name)
        elif path in tracked and sizes[sha] > 0:
            report.error("is tracked by Git LFS, but was committed as a regular file", name)


def check_repository(root, report):
    if not any(path.is_file() for path in root.glob("*.workspace.cs")):
        report.error("the package has no *.workspace.cs in its root", "*.workspace.cs")
    if (root / ".git").exists():
        check_lfs(root, report)
    else:
        print("note: not the root of a git checkout, skipping the Git LFS check")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    report = Report()
    check_manifest(root, report)
    check_repository(root, report)
    print(f"{root.name}: {report.errors} error(s), {report.warnings} warning(s)")
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
