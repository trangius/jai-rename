#!/usr/bin/env python3
"""jai-rename: rename Jai declarations and exactly their uses, as the compiler resolves them.

README.md says how to use it and --help lists the options. Dry run by default: prints a report and a
unified diff; --write rewrites the files.
"""
import argparse
import collections
import concurrent.futures
import difflib
import functools
import glob
import itertools
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple, Optional

HERE = os.path.dirname(os.path.realpath(__file__))
COLLECT = os.path.join(HERE, "collect.jai")

IDENT_RE = r"[A-Za-z_][A-Za-z0-9_]*"
IDENT = re.compile(IDENT_RE.encode())
IDENT_CHAR = re.compile(rb"[A-Za-z0-9_]")
HERE_STRING = re.compile(rb"#string(?:,\w+)*[ \t]+(\w+)")
NUMBER = re.compile(rb"[0-9][0-9A-Za-z_.]*")

# Declaration kinds: collect.jai's kind_t, in lower case. A row of one kind also names the others of its group.
CALLABLE_KINDS = {"proc", "macro"}
TYPE_KINDS = {"type", "struct", "enum", "const"}
KIND_GROUPS = (CALLABLE_KINDS, TYPE_KINDS)
KINDS = CALLABLE_KINDS | TYPE_KINDS | {"import", "global", "local", "field", "struct_param", "enum_member", "param", "return"}
MEMBER_KINDS = {"field", "enum_member", "const", "type", "proc"}    # what an M record's member can be
NOT_CODE_KINDS = {"theme_color", "theme_style"}                     # table rows that don't name code

BUILD_OPTIONS = ("-import_dir", "-os", "-param")                    # in a --build; each takes one value

EXIT_CLASHES, EXIT_BUILD_FAILED, EXIT_VERIFY_FAILED, EXIT_USAGE = 1, 2, 3, 64


def warn(message):
    print(message, file=sys.stderr)


def die(message):
    """A mistake in the command line or the table."""
    warn(f"jai-rename: {message}")
    sys.exit(EXIT_USAGE)


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def write_text(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


@functools.lru_cache(maxsize=None)
def real(path):
    return os.path.realpath(path)


@functools.lru_cache(maxsize=None)
def word_pattern(name):
    return re.compile(rb"\b" + re.escape(name.encode()) + rb"\b")


def is_under(path, dirs):
    return any(path == d or path.startswith(d + os.sep) for d in dirs)


class Area(NamedTuple):
    """The files the run may touch: --root, --decls-in and --skip, as real paths."""
    roots: list
    decl_roots: list
    skip: list

    def may_edit(self, path):
        """May this file be edited? (Such files are also the ones scanned for leftovers.)"""
        return is_under(path, self.roots) and not is_under(path, self.skip)

    def may_rename_in(self, path):
        """May a declaration in this file be renamed?"""
        return is_under(path, self.decl_roots) and not is_under(path, self.skip)


# ---------------------------------------------------------------- table

def split_name(text):
    """`owner(name)` -> (owner, name, True), `owner.name` -> (owner, name, False), `name` -> ("", name, False)."""
    parameter = re.fullmatch(r"(\w+)\((\w+)\)", text)
    if parameter:
        return parameter.group(1), parameter.group(2), True
    owner, _, name = text.rpartition(".")
    return owner, name, False


class Row:
    """One line of the table: rename `name` (of `owner`, if it has one) to `new_name`."""

    def __init__(self, line_no, old, new, kind):
        """Raises ValueError, saying why, for a line that can't be a rename."""
        self.line_no, self.old, self.new = line_no, old, new
        self.owner, self.name, is_parameter = split_name(old)
        new_owner, self.new_name, new_is_parameter = split_name(new)
        self.kind = kind or ("param" if is_parameter else "")
        if kind in NOT_CODE_KINDS:
            raise ValueError(f"kind {kind} is not a code name")
        if not re.fullmatch(IDENT_RE, self.name) or not re.fullmatch(IDENT_RE, self.new_name):
            raise ValueError("not a name")
        if new_owner and (new_owner, new_is_parameter) != (self.owner, is_parameter):
            raise ValueError(f"the new name is not in {self.owner or 'the same scope'}: a rename can't move a declaration")
        if self.name == self.new_name:
            raise ValueError("same name")
        if self.kind not in KINDS | {""}:
            raise ValueError(f"unknown kind {kind}")

    def __str__(self):
        return f"{self.old} -> {self.new}" + (f" ({self.kind})" if self.kind else "")


def read_table(path):
    """The table's rows, and the lines left out as (line number, line, why)."""
    rows, skipped = [], []
    for n, line in enumerate(read_text(path).split("\n"), 1):
        if not line.strip() or line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) < 2:
            cols = line.split()
        if len(cols) < 2:
            skipped.append((n, line, "needs old<TAB>new"))
            continue
        old, new = cols[0].strip(), cols[1].strip()
        if n == 1 and (old, new) == ("old", "new"):
            continue
        try:
            rows.append(Row(n, old, new, cols[2].strip() if len(cols) > 2 else ""))
        except ValueError as why:
            skipped.append((n, line, str(why)))
    return rows, skipped


# ---------------------------------------------------------------- builds

class Build:
    """One compilation."""

    def __init__(self, label, main, imports, os_name, params, mirror=""):
        self.label = label          # the --build text, with the file a glob matched as its main
        self.main = main
        self.imports = imports
        self.os = os_name
        self.params = params        # module -> [(parameter, value)]
        self.mirror = mirror        # the mirror of the file tree this build is of, if any (see make_mirror)
        self.shim_dir = ""          # goes first in the import path, if there are shims
        self.shims = {}             # shim file -> the module file it stands in for
        self.shim_lines = {}        # module file -> the lines its shim changed

    def in_mirror(self, mirror):
        """The same build, of the file tree at `mirror`."""
        return Build(self.label, mirror + self.main, [mirror + d for d in self.imports], self.os, self.params, mirror)

    def real_path(self, path):
        """A path the compiler names -> the real file it stands for."""
        if path == "?":
            return path
        path = real(path)                   # in a mirror, a link leads to the real file
        path = self.shims.get(path, path)
        if self.mirror and path.startswith(self.mirror + os.sep):
            path = real(path[len(self.mirror):])
        return path

    def find_module(self, module):
        for d in self.imports + [os.path.join(os.path.dirname(self.main), "modules")]:
            path = os.path.join(d, module, "module.jai")
            if os.path.exists(path):
                return path
        die(f"build '{self.label}': -param: no {module}/module.jai in the import dirs")

    def make_shims(self, tmp):
        """-param MOD.NAME=VALUE: a copy of MOD's module.jai, first in the import path, whose
        #module_parameters default for NAME is VALUE and whose #loads point back at the module's files."""
        if not self.params:
            return
        shim_dir = tempfile.mkdtemp(prefix="shim", dir=tmp)
        for module, settings in self.params.items():
            source = self.find_module(module)
            lines = read_text(source).split("\n")
            changed = set()
            for name, value in settings:
                default = re.compile(r"(\b" + name + r"\s*(?::[^=,)]*)?:?=\s*)([^,)]+)")
                for i, line in enumerate(lines):
                    if "#module_parameters" in line and default.search(line):
                        lines[i] = default.sub(lambda found: found.group(1) + value, line, count=1)
                        changed.add(i + 1)
                        break
                else:
                    die(f"-param {module}.{name}: no such parameter in {source}")
            for i, line in enumerate(lines):
                load = re.match(r'(\s*#load\s+")([^"]+)(".*)', line)
                if load and not os.path.isabs(load.group(2)):
                    lines[i] = load.group(1) + os.path.join(os.path.dirname(source), load.group(2)) + load.group(3)
                    changed.add(i + 1)
            shim = os.path.join(shim_dir, module, "module.jai")
            os.makedirs(os.path.dirname(shim))
            write_text(shim, "\n".join(lines))
            self.shims[real(shim)] = self.real_path(source)
            self.shim_lines[self.real_path(source)] = changed
        self.shim_dir = real(shim_dir)


def declares_main(path):
    with open(path, "rb") as f:
        return re.search(rb"^main\s*::", f.read(), re.M) is not None


def parse_builds(spec):
    """One --build text -> its builds: one, or when MAIN is a glob, one for each match that declares main."""
    args = shlex.split(spec)
    values = {option: [] for option in BUILD_OPTIONS}
    mains = []          # indexes into args
    rest = iter(enumerate(args))
    for i, arg in rest:
        if arg in values:
            _, value = next(rest, (None, None))
            if value is None:
                die(f"build '{spec}': {arg} needs a value")
            values[arg].append(value)
        elif arg.startswith("-"):
            die(f"build '{spec}': unknown option {arg}")
        else:
            mains.append(i)
    if not mains:
        die(f"build '{spec}': no main file")
    if len(mains) > 1:
        die(f"build '{spec}': two main files ({args[mains[1]]}); give each its own --build")
    params = collections.defaultdict(list)
    for param in values["-param"]:
        found = re.fullmatch(r"(\w+)\.(\w+)=(.+)", param)
        if not found:
            die(f"-param {param}: want MODULE.NAME=VALUE")
        params[found.group(1)].append((found.group(2), found.group(3)))
    at = mains[0]
    files = [args[at]]
    if any(ch in args[at] for ch in "*?["):
        files = [f for f in sorted(glob.glob(args[at])) if declares_main(f)]
        if not files:
            die(f"build '{spec}': no file matches")
    return [Build(shlex.join(args[:at] + [f] + args[at + 1:]), real(f), [real(d) for d in values["-import_dir"]],
                  values["-os"][-1] if values["-os"] else "", dict(params))
            for f in files]


# ---------------------------------------------------------------- source

class Tokens(NamedTuple):
    idents: list        # (line, col, name): identifiers outside comments and strings
    texts: list         # (line, "comment" or "string", bytes): comment and string text, line by line


class Source:
    """A file's bytes and lines, and its tokens when asked for."""

    def __init__(self, data):
        self.data = data
        self.lines = self.data.split(b"\n")
        self.starts = [0]       # the offset each line starts at
        for line in self.lines[:-1]:
            self.starts.append(self.starts[-1] + len(line) + 1)

    def line_text(self, line):
        return self.lines[line - 1].decode("utf-8", "replace") if 0 < line <= len(self.lines) else ""

    def offset(self, line, col):
        return self.starts[line - 1] + col - 1

    def position(self, offset):
        """offset -> (line, col), both from 1."""
        lo, hi = 0, len(self.starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1, offset - self.starts[lo] + 1

    def has_name(self, line, col, name):
        """Is `name`, and not a longer name, written at line:col?"""
        if not 0 < line <= len(self.lines):
            return False
        text, word, start = self.lines[line - 1], name.encode(), col - 1
        end = start + len(word)
        return start >= 0 and text[start:end] == word and not IDENT_CHAR.match(text, end) \
            and not (start and IDENT_CHAR.match(text, start - 1))

    def find_name(self, line, col, end, name):
        """The column of `name` in a span the compiler gave: at `col`, or a little after it when the span
        starts with something else (a backtick, `$`, `(`, or a declaration's span starting early). Looks as far
        as `end`, or the rest of the line if the span ends on a later one. None if it isn't there."""
        if self.has_name(line, col, name):
            return col
        if not 0 < line <= len(self.lines):
            return None
        text, start = self.lines[line - 1], col - 1
        stop = max(end - 1, start + len(name) + 2) if end > col else len(text)
        found = word_pattern(name).search(text, max(0, start), stop)
        return found.start() + 1 if found else None

    @functools.cached_property
    def tokens(self):
        d, n = self.data, len(self.data)
        idents, texts = [], []

        def text(kind, start, end):
            line, _ = self.position(start)
            for i, part in enumerate(d[start:end].split(b"\n")):
                texts.append((line + i, kind, part))

        i = 0
        while i < n:
            c = d[i:i + 1]
            if d.startswith(b"//", i):
                end = d.find(b"\n", i)
                end = n if end < 0 else end
                text("comment", i, end)
                i = end
            elif d.startswith(b"/*", i):
                depth, end = 1, i + 2
                while end < n and depth:
                    if d.startswith(b"/*", end):
                        depth += 1
                        end += 2
                    elif d.startswith(b"*/", end):
                        depth -= 1
                        end += 2
                    else:
                        end += 1
                text("comment", i, end)
                i = end
            elif c == b'"':
                end = i + 1
                while end < n and d[end:end + 1] != b'"':
                    end += 2 if d[end:end + 1] == b"\\" else 1
                text("string", i, end + 1)
                i = end + 1
            elif c == b"#":
                here_string = HERE_STRING.match(d, i)
                if here_string:
                    eol = d.find(b"\n", here_string.end())
                    eol = n if eol < 0 else eol
                    closing = re.compile(rb"^[ \t]*" + re.escape(here_string.group(1)) + rb"\b", re.M).search(d, eol)
                    end = closing.end() if closing else n
                    text("string", eol, end)
                    i = end
                else:           # a directive
                    name = IDENT.match(d, i + 1)
                    i = name.end() if name else i + 1
            elif c == b"@":     # a note
                name = IDENT.match(d, i + 1)
                i = name.end() if name else i + 1
            elif c.isalpha() or c == b"_":
                name = IDENT.match(d, i)
                line, col = self.position(i)
                idents.append((line, col, name.group().decode()))
                i = name.end()
            elif c.isdigit():
                i = NUMBER.match(d, i).end()
            else:
                i += 1
        return Tokens(idents, texts)


class Sources:
    """The files' text, each read once. `changed` (file -> bytes) stands in for the files it names: what
    they hold after the rename."""

    def __init__(self, changed=None):
        self.changed = changed or {}
        self.cache = {}

    def get(self, path):
        """The file at path, or None if there is none."""
        if path not in self.cache:
            if path in self.changed:
                self.cache[path] = Source(self.changed[path])
            elif os.path.isfile(path):
                with open(path, "rb") as f:
                    self.cache[path] = Source(f.read())
            else:
                self.cache[path] = None
        return self.cache[path]


class Session(NamedTuple):
    """What every compilation of a run shares."""
    tmp: str            # a folder of its own, removed at the end
    names_file: str     # the names asked about, one a line
    jobs: int           # builds compiled at once


# ---------------------------------------------------------------- what the collector says

class Loc(NamedTuple):
    """Where a name is written; line and col count from 1. A declaration's Loc is its id."""
    file: str
    line: int
    col: int

    def __str__(self):
        return f"{self.file}:{self.line}:{self.col}"

    def before(self, other):
        return (self.line, self.col) < (other.line, other.col)


class Scope(NamedTuple):
    """Where a declaration lives, as collect.jai names it."""
    kind: str       # M a module's globals, B a block, P a procedure header that has no body,
                    # R a procedure's named return values, S a struct or enum, ? unknown
    where: str      # the module for M, else the file
    span: tuple     # (line0, col0, line1, col1), except for M and ?

    @property
    def is_global(self):
        return self.kind == "M"

    @property
    def is_block(self):
        """A scope whose locals and parameters hide other declarations' names inside it."""
        return self.kind in ("B", "P")

    def same(self, other):
        return self.kind != "?" and self == other

    def holds(self, at):
        line0, col0, line1, col1 = self.span
        return self.where == at.file and (line0, col0) <= (at.line, at.col) <= (line1, col1)


class DeclRecord(NamedTuple):
    id: Loc
    name: str
    kind: str
    owner: str                  # the struct or enum of a member, the procedure of a parameter
    scope: Scope
    imported: bool              # the copy a `using` put in another scope
    foreign: Optional[Loc]      # just after `#foreign lib`, if the procedure links the C symbol of its own name


class Use(NamedTuple):
    decl: Loc
    at: Loc
    dot: bool                   # after a dot, or naming a field or an argument: no local can hide it
    inferred: bool              # resolved by the collector, not the typechecker


class Member(NamedTuple):
    """A use of member `name` of type `owner`, whose declaration the collector didn't find."""
    name: str
    owner: str
    at: Loc


class Using(NamedTuple):
    """A `using` at line:col of block `scope` brings in `name`, declared at decl."""
    name: str
    scope: Scope
    line: int
    col: int
    decl: Loc


class Result(NamedTuple):
    """One build, compiled."""
    build: Build
    ok: bool                    # it typechecked
    log: str                    # what the compiler printed
    generated: str              # the folder the compiler wrote this build's #insert-generated code in
    files: list                 # the files it loaded, by the paths the compiler names them
    decls: list
    uses: list
    members: list
    usings: list


def on_name(sources, at, name, end=0):
    """`at`, with its column on the name itself (see Source.find_name). `end` is where the compiler's span
    ends, if it is longer than the name."""
    source = sources.get(at.file)
    col = source.find_name(at.line, at.col, end or at.col + len(name), name) if source else None
    return at._replace(col=col) if col else at


def read_result(build, sources, generated, exit_status, log, lines):
    """The collector's records, which the top of collect.jai describes, as tuples: every path that of the
    real file, and every column on the name it is about."""
    path = build.real_path

    def on(at, name, end=0):
        return on_name(sources, at, name, end)

    def loc(text):
        file, line, col = text.rsplit(":", 2)
        return Loc(path(file), int(line), int(col))

    def scope(text):
        kind, _, rest = text.partition(":")
        if kind == "?":
            return Scope(kind, "", ())
        if kind == "M":
            is_file = rest.startswith("FILE:")
            return Scope(kind, "FILE:" + path(rest.removeprefix("FILE:")) if is_file else rest, ())
        if kind not in ("B", "P", "R", "S"):
            raise RuntimeError(f"collect.jai wrote a scope jai-rename.py doesn't know: {text}")
        file, *span = rest.rsplit(":", 4)
        return Scope(kind, path(file), tuple(int(n) for n in span))

    fields = [line.split("\t") for line in lines if line]
    ids = {f[1]: (on(loc(f[1]), f[2]), f[2]) for f in fields if f[0] == "D"}     # the collector's id -> (id, name)
    files, decls, uses, members, usings = [], [], [], [], []
    for tag, *f in fields:
        if tag == "D":
            raw_id, name, kind, owner, where, imported, foreign = f
            if kind not in KINDS:
                raise RuntimeError(f"collect.jai wrote a kind jai-rename.py doesn't know: {kind}")
            decls.append(DeclRecord(ids[raw_id][0], name, kind, owner, scope(where), imported == "imported",
                                    loc(foreign) if foreign else None))
        elif tag == "U":
            raw_id, file, line, col, end, how, inferred = f
            decl, name = ids[raw_id]
            at = on(Loc(path(file), int(line), int(col)), name, int(end))
            uses.append(Use(decl, at, how == "dot", inferred == "inferred"))
        elif tag == "M":
            name, owner, file, line, col, end = f
            members.append(Member(name, owner, on(Loc(path(file), int(line), int(col)), name, int(end))))
        elif tag == "I":
            name, where, line, col, raw_id = f
            usings.append(Using(name, scope(where), int(line), int(col), on(loc(raw_id), name)))
        elif tag == "F":
            files.append(os.path.normpath(f[0]))
        elif tag not in ("OK", "FAIL"):
            raise RuntimeError(f"collect.jai wrote a record jai-rename.py doesn't know: {tag}")
    ok = exit_status == 0 and bool(fields) and fields[-1] == ["OK"]
    return Result(build, ok, log, generated, files, decls, uses, members, usings)


def run_collector(build, session):
    """Compiles one build with collect.jai: the folder its generated code is in, the compiler's exit status,
    what it printed, and the lines the collector wrote (none if it never got to the end)."""
    work = tempfile.mkdtemp(prefix="build", dir=session.tmp)
    out, generated = os.path.join(work, "out.tsv"), os.path.join(work, "gen")
    os.makedirs(generated)
    command = ["jai", COLLECT, "-quiet", "-", f"out={out}", f"names={session.names_file}", f"main={build.main}",
               f"tmp={generated}"]
    if build.os:
        command.append(f"os={build.os}")
    command += [f"import={d}" for d in [build.shim_dir] + build.imports if d]
    done = subprocess.run(command, capture_output=True, text=True, cwd=os.path.dirname(build.main))
    lines = read_text(out).split("\n") if os.path.exists(out) else []
    return generated, done.returncode, done.stdout + done.stderr, lines


def compile_all(builds, sources, session):
    """Compiles the builds, several at once. `sources` is the text they are compiled from."""
    with concurrent.futures.ThreadPoolExecutor(session.jobs) as pool:
        outputs = list(pool.map(lambda build: run_collector(build, session), builds))
    return [read_result(build, sources, *output) for build, output in zip(builds, outputs)]


def first_error(log):
    """The compiler's first error, or failing that the start of what it printed, cut to a readable length."""
    return next((line for line in log.split("\n") if "Error" in line), log).strip()[:300]


class Decl(NamedTuple):
    """A declaration, as all the builds together know it."""
    id: Loc
    name: str
    kind: str
    owner: str
    scope: Scope
    foreign: Optional[Loc]


class Program(NamedTuple):
    """What all the builds together say about the table's names."""
    decls: dict         # id -> Decl
    by_name: dict       # name -> [id], in order
    uses: dict          # id -> {(Loc, dot)}
    inferred: set       # the Locs of uses the collector resolved itself
    usings: set         # of Using


def merge(results):
    records = collections.defaultdict(list)
    uses = collections.defaultdict(set)
    inferred, usings, members = set(), set(), set()
    for result in results:
        for record in result.decls:
            records[record.id].append(record)
        for use in result.uses:
            uses[use.decl].add((use.at, use.dot))
            if use.inferred:
                inferred.add(use.at)
        usings.update(result.usings)
        members.update(result.members)

    # One declaration, many records (builds, `using` copies): the declaration's own record wins.
    def own_first(r):
        return r.imported, r.kind == "local", r.scope.kind == "?", r.kind, r.owner, r.scope, r.foreign or ()
    decls, by_name = {}, collections.defaultdict(list)
    for id in sorted(records):
        best, *others = sorted(records[id], key=own_first)
        owner = best.owner or next((r.owner for r in others if r.owner), "")
        decls[id] = Decl(id, best.name, best.kind, owner, best.scope, best.foreign)
        by_name[best.name].append(id)

    for member in members:
        for id in by_name.get(member.name, ()):
            if decls[id].owner == member.owner and decls[id].kind in MEMBER_KINDS:
                uses[id].add((member.at, True))
                inferred.add(member.at)
    return Program(decls, dict(by_name), dict(uses), inferred, usings)


# ---------------------------------------------------------------- the plan

class Edit(NamedTuple):
    old: str            # what is written at the edit's Loc; "" for an insertion
    new: str
    row: Row


class Plan(NamedTuple):
    program: Program
    rename: dict            # declaration id -> the row that renames it
    edits: dict             # Loc -> Edit
    elsewhere: dict         # Loc -> Edit, in the files outside --root: what the rename would change there
    new_text: dict          # file -> its bytes after the edits
    problems: list          # spans that should be edited and aren't
    generated: list         # uses in #insert-generated code
    outside: dict           # file outside --root -> uses left alone in it
    clashes: list
    clashes_outside: list
    warnings: list
    unseen: list            # old names no build bound
    texts: list             # old names in comments and strings


def kind_matches(wanted, kind):
    if not wanted or wanted == kind:
        return True
    return any(wanted in group and kind in group for group in KIND_GROUPS)


def match_rows(rows, program, area):
    """The declarations each row renames: id -> row."""
    rename = {}
    for row in rows:
        for id in program.by_name.get(row.name, ()):
            decl = program.decls[id]
            if not area.may_rename_in(id.file) or not kind_matches(row.kind, decl.kind):
                continue
            if row.owner:
                if decl.owner != row.owner:
                    continue
            elif not decl.scope.is_global:
                continue        # an unqualified row names global declarations only, never a local or nested one
            rename.setdefault(id, row)
    return rename


def generated_from(source, at):
    """Where the #insert that made the code at `at` is: the compiler heads each one's text with
    "Generated from FILE:LINE."."""
    for line in reversed(source.lines[:at.line] if source else []):
        found = re.search(rb"Generated from (.*:\d+)\.", line)
        if found:
            return found.group(1).decode("utf-8", "replace")
    return "generated code"


def make_edits(rename, program, area, builds, sources, tmp):
    """One edit for each renamed declaration's name and for each identifier bound to it. Those in files the
    run may not edit are kept apart (elsewhere): verify makes them too, in its own copy of the files."""
    edits, elsewhere, problems, generated, outside, kept_symbols = {}, {}, [], set(), collections.Counter(), []

    def rename_at(at, row, what):
        source = sources.get(at.file)
        mine = area.may_edit(at.file)
        into = edits if mine else elsewhere
        problem = ""
        if not source or os.path.basename(at.file).startswith(".added_strings") or at.file.startswith(tmp):
            generated.add(f"{generated_from(source, at)}: #insert-generated code uses {row.name}")
            return
        if any(at.line in build.shim_lines.get(at.file, ()) for build in builds):
            problem = f"{row}: {at.file}:{at.line}: on a line a -param shim changed; not edited"
        elif not source.has_name(at.line, at.col, row.name):
            problem = f"{row}: {at}: {what} span doesn't hold '{row.name}': {source.line_text(at.line).strip()}"
        elif at in into and into[at].new != row.new_name:
            problem = f"{row}: {at}: renamed to both {into[at].new} and {row.new_name}"
        if not mine:
            outside[at.file] += 1       # counted and left alone, so a problem there is not one of this run
        if not problem:
            into[at] = Edit(row.name, row.new_name, row)
        elif mine:
            problems.append(problem)

    for id, row in rename.items():
        decl = program.decls[id]
        rename_at(id, row, "declaration")
        # `name :: (...) #foreign lib;` links the C symbol `name`: keep it as `#foreign lib "name"`.
        source = sources.get(decl.foreign.file) if decl.foreign else None
        if source and not source.lines[decl.foreign.line - 1][decl.foreign.col - 1:].lstrip().startswith(b'"'):
            keep = Edit("", f' "{row.name}"', row)
            if area.may_edit(id.file):
                edits[decl.foreign] = keep
                kept_symbols.append(f"{row}: #foreign at {decl.foreign.file}:{decl.foreign.line} keeps its C symbol: "
                                    f"#foreign ... \"{row.name}\"")
            else:
                elsewhere[decl.foreign] = keep
        for at in sorted({at for at, _ in program.uses.get(id, ())}):
            rename_at(at, row, "use")
    return edits, elsewhere, problems, sorted(generated), dict(outside), kept_symbols


class Hider(NamedTuple):
    """What makes a bare name mean one declaration inside a block: the declaration being a local or a
    parameter of the block, or a `using` in the block bringing it in."""
    decl: Loc
    what: str           # for messages: the declaration's kind, or "using of"
    at: Loc             # the declaration, or the `using`
    scope: Scope        # the block
    whole: bool         # a parameter hides in the whole block; a local or a `using` only after itself

    def hides(self, use):
        return self.scope.holds(use) and (self.whole or self.at.before(use))


def find_clashes(rename, program, area):
    """What the rename would break: (clashes, clashes in files outside --root, warnings)."""
    decls, by_name, uses = program.decls, program.by_name, program.uses
    clashes, outside, warnings = set(), set(), set()

    def clash(message, file):       # a file outside --root isn't edited, so a clash there can't break anything
        (clashes if area.may_edit(file) else outside).add(message)

    def keeping(name):
        """The declarations that have this name and keep it."""
        return [decls[id] for id in by_name.get(name, ()) if id not in rename]

    def both_callable(a, b):
        return a.kind in CALLABLE_KINDS and b.kind in CALLABLE_KINDS

    # The new name already declared in the same scope, by a declaration that stays or by another row.
    for id, row in rename.items():
        decl = decls[id]
        for other in keeping(row.new_name):
            where = f"{other.id.file}:{other.id.line} ({other.kind})"
            if decl.scope.same(other.scope):
                message = f"{row}: {row.new_name} already declared in the same scope at {where}"
                if both_callable(decl, other):
                    warnings.add(message + " - becomes an overload")
                else:
                    clash(message, id.file)
            elif decl.scope.is_global and other.scope.is_global \
                    and (area.may_edit(other.id.file) or area.may_rename_in(other.id.file)):
                warnings.add(f"{row}: {row.new_name} is also a global of another module or the program at {where}")
    for (id, row), (id2, row2) in itertools.combinations(rename.items(), 2):
        if row2 is not row and row2.new_name == row.new_name and decls[id].scope.same(decls[id2].scope) \
                and not both_callable(decls[id], decls[id2]):
            clash(f"{row} and {row2}: both become {row.new_name} in one scope", id.file)

    # A bare use that would mean another declaration: one of the renamed declaration's uses, inside a
    # block where the new name is a local, a parameter or brought in by a `using`; or a use of the new
    # name, inside the block where the renamed declaration is one of those.
    hiders_of, hiders_named = collections.defaultdict(list), collections.defaultdict(list)
    for decl in decls.values():
        if decl.scope.is_block:
            hider = Hider(decl.id, decl.kind, decl.id, decl.scope, decl.kind == "param")
            hiders_of[decl.id].append(hider)
            hiders_named[decl.name].append(hider)
    for using in program.usings:
        if using.scope.is_block:
            hider = Hider(using.decl, "using of", Loc(using.scope.where, using.line, using.col), using.scope, False)
            hiders_of[using.decl].append(hider)
            hiders_named[using.name].append(hider)

    def bare_uses(id):
        return [at for at, dot in uses.get(id, ()) if not dot]

    for id, row in rename.items():
        for use in bare_uses(id):
            for hider in hiders_named.get(row.new_name, ()):
                if hider.decl not in rename and hider.hides(use):
                    clash(f"{row}: the use at {use} would bind to the {hider.what} {row.new_name} at "
                          f"{hider.at.file}:{hider.at.line}", use.file)
        for hider in hiders_of.get(id, ()):
            for other in keeping(row.new_name):
                for use in bare_uses(other.id):
                    if hider.hides(use):
                        clash(f"{row}: would capture the use at {use} of {row.new_name} declared at "
                              f"{other.id.file}:{other.id.line}", hider.at.file)
    return sorted(clashes), sorted(outside), sorted(warnings)


def apply_edits(edits, sources):
    """file -> its bytes with the edits made."""
    by_file = collections.defaultdict(list)
    for at, edit in edits.items():
        by_file[at.file].append((at.line, at.col, edit.old, edit.new))
    new_text = {}
    for file, spans in by_file.items():
        source = sources.get(file)
        data = bytearray(source.data)
        for line, col, old, new in sorted(spans, reverse=True):
            start = source.offset(line, col)
            data[start:start + len(old.encode())] = new.encode()
        new_text[file] = bytes(data)
    return new_text


def find_leftovers(rows, program, area, sources):
    """What a human must look at in the files under --root: old names no build bound (unseen), and old
    names in comments and strings (texts)."""
    known = set(program.decls)      # every identifier some build declared or bound, for any of the table's names
    for bound in program.uses.values():
        known.update(at for at, _ in bound)
    rows_named = collections.defaultdict(list)
    for row in rows:
        rows_named[row.name].append(row)
    # A global name anywhere in a comment or string; a member or parameter name (often an everyday word) in a
    # comment only as `.name` or `name` in backticks, in a string anywhere.
    patterns = {}
    for name, named in rows_named.items():
        escaped = re.escape(name.encode())
        as_member = re.compile(rb"(\.|`)" + escaped + rb"\b|\b" + escaped + rb"`")
        in_comment = as_member if all(row.owner for row in named) else word_pattern(name)
        patterns[name.encode()] = {"string": word_pattern(name), "comment": in_comment}

    files = set()
    for root in area.roots:
        files.update(real(p) for p in glob.glob(os.path.join(root, "**", "*.jai"), recursive=True))
    unseen, texts = [], set()
    for file in sorted(f for f in files if area.may_edit(f)):
        source = sources.get(file)
        for line, col, name in source.tokens.idents:
            if name in rows_named and Loc(file, line, col) not in known:
                unseen.append(f"{file}:{line}:{col}: {name}: {source.line_text(line).strip()}")
        for line, kind, chunk in source.tokens.texts:
            for word in set(IDENT.findall(chunk)) & patterns.keys():
                if patterns[word][kind].search(chunk):
                    whole_line = source.line_text(line)
                    in_what = "assert" if kind == "string" and re.search(r"\bassert\b", whole_line) else kind
                    texts.add(f"{file}:{line}: {word.decode()} in a {in_what}: {whole_line.strip()}")
    return unseen, sorted(texts)


def make_plan(rows, results, area, sources, tmp):
    builds = [result.build for result in results]
    program = merge(results)
    rename = match_rows(rows, program, area)
    edits, elsewhere, problems, generated, outside, kept_symbols = make_edits(rename, program, area, builds, sources, tmp)
    clashes, clashes_outside, warnings = find_clashes(rename, program, area)
    unseen, texts = find_leftovers(rows, program, area, sources)
    return Plan(program, rename, edits, elsewhere, apply_edits(edits, sources), problems, generated, outside,
                clashes, clashes_outside, warnings + kept_symbols, unseen, texts)


# ---------------------------------------------------------------- verify

class Check(NamedTuple):
    """Whether the renamed program still compiles and means the same."""
    ran: bool
    verdict: str        # one line for the report
    failures: list      # if it ran: what is wrong; none if nothing is


def make_mirror(mirror, files, new_text):
    """Makes, at `mirror`, a file tree that looks like the real one with the rename made: a path P is there
    as mirror + P. `files` are the files the builds load. Each folder one of them is in is a folder of the
    mirror itself, and so are the folders above it, so that a `..` in a #load stays inside the mirror. In
    those folders the files of new_text (real path -> bytes) are written out new, and everything else is a
    link to the real thing."""
    own = set()
    for file in files:
        folder = os.path.dirname(file)
        while folder not in own:
            own.add(folder)
            folder = os.path.dirname(folder)
    for folder in sorted(own):      # a folder before those in it
        os.makedirs(mirror + folder, exist_ok=True)
        try:
            names = os.listdir(folder)
        except OSError:             # can't be read: the mirror has only the way down from it
            continue
        for path in (os.path.join(folder, name) for name in names):
            if path in own:
                continue
            new = new_text.get(real(path)) if path.endswith(".jai") else None
            if new is None:
                os.symlink(path, mirror + path)
            else:
                with open(mirror + path, "wb") as f:
                    f.write(new)


def verify(results, plan, sources, session):
    """Compiles the renamed program and checks that each identifier binds to the same declaration as
    before, with columns moved by the edits on its line and with the declaration's new name. It compiles
    a mirror of the file tree, so no real file changes, and there the rename is whole: the uses outside
    --root, which the run leaves alone, are renamed too."""
    compiled = [result for result in results if result.ok]
    if not compiled:
        return Check(False, "verify: not done: no build compiles", [])
    if not plan.edits:
        return Check(False, "verify: not done: nothing to rename", [])
    edits = {**plan.edits, **plan.elsewhere}
    new_text = apply_edits(edits, sources)
    loaded = {file for result in compiled for file in result.files + list(result.build.shims.values())}
    mirror = os.path.join(session.tmp, "mirror")
    make_mirror(mirror, [file for file in loaded if not is_under(file, [session.tmp])], new_text)
    builds = [result.build.in_mirror(mirror) for result in compiled]
    for build in builds:
        build.make_shims(session.tmp)
    after = compile_all(builds, Sources(new_text), session)

    shifts = collections.defaultdict(list)      # (file, line) -> [(col, how much longer the text there got)]
    for at, edit in edits.items():
        shifts[(at.file, at.line)].append((at.col, len(edit.new) - len(edit.old)))

    def moved(at):
        return at._replace(col=at.col + sum(longer for col, longer in shifts.get((at.file, at.line), ()) if col < at.col))

    def bindings(result):
        """(where, the declaration, its name) for each bound identifier. Every compilation writes its
        #insert-generated code in a folder of its own, so a place in that code is named from the folder."""
        def place(at):
            inside = is_under(at.file, [result.generated])
            return at._replace(file=os.path.relpath(at.file, result.generated)) if inside else at

        name = {decl.id: decl.name for decl in result.decls}
        return {(place(use.at), place(use.decl), name[use.decl]) for use in result.uses}

    new_name = {id: row.new_name for id, row in plan.rename.items()}
    broken, changed, checked = [], set(), 0
    for was, now in zip(compiled, after):
        want = {(moved(at), moved(decl), new_name.get(decl, name)) for at, decl, name in bindings(was)}
        checked += len(want)
        if not now.ok:
            broken.append(f"{was.build.label}: {first_error(now.log.replace(mirror, ''))}")
            continue
        for at, decl, name in want ^ bindings(now):
            changed.add(f"{'no longer' if (at, decl, name) in want else 'now'} {at}: {name} declared at {decl}")
    made = "the rename, made outside --root too for this check," if plan.elsewhere else "the rename"
    if not broken and not changed:
        return Check(True, f"verify: all {len(compiled)} builds compile with {made} and every identifier binds as "
                           f"before ({checked} bindings checked)", [])
    shown = sorted(changed)[:40]
    more = [f"... and {len(changed) - len(shown)} more"] if len(changed) > len(shown) else []
    return Check(True, f"verify: FAILED: with {made} {len(broken)} builds don't compile and {len(changed)} bindings change",
                 broken + shown + more)


# ---------------------------------------------------------------- report and write

def report(args, rows, skipped, results, plan, check, sources, compile_seconds, total_seconds):
    decls_of = collections.defaultdict(list)
    for id, row in plan.rename.items():
        decls_of[row].append(id)
    n_inferred = sum(1 for at in plan.edits if at in plan.program.inferred)
    summary = (f"jai-rename: {len(results)} builds compiled in {compile_seconds:.1f}s (total {total_seconds:.1f}s); "
               f"{len(rows)} rows, {len(plan.rename)} declarations, {len(plan.edits)} spans in {len(plan.new_text)} files"
               f" ({n_inferred} of them in literals nested in literals, resolved by the collector)")
    sections = [
        ("VERIFY FAILED (blocks --write)", check.failures),
        ("clashes found without compiling (verify decides)" if check.ran else "CLASHES (block --write)", plan.clashes),
        ("clashes outside --root (not edited, not blocking)", plan.clashes_outside),
        ("problems (spans not edited)", plan.problems),
        ("rows no build saw a declaration for (check by hand: #if-ed out, misspelt, or not in --decls-in)",
         [f"line {row.line_no}: {row}" for row in rows if not decls_of[row]]),
        ("rows naming several declarations (overloads, or one per #if branch), all renamed",
         [f"{row}: " + ", ".join(f"{os.path.basename(id.file)}:{id.line}" for id in sorted(decls_of[row]))
          for row in rows if len(decls_of[row]) > 1]),
        ("warnings", plan.warnings),
        ("uses inside #insert-generated code (fix the generator by hand)", plan.generated),
        ("old names the compiler never bound in any build (#if-ed out, uncalled polymorph, or another name): check by hand",
         plan.unseen),
        ("old names in comments and strings (never edited)", plan.texts),
        ("table rows skipped", [f"line {n}: {line} ({why})" for n, line, why in skipped]),
        ("uses outside --root, left alone", [f"{file}: {n}" for file, n in sorted(plan.outside.items())]),
    ]
    sections = [(f"\n== {title}: {len(items)}", items) for title, items in sections if items]
    lines = [summary, check.verdict]
    for title, items in sections:
        lines.append(title)
        lines.extend("  " + item for item in items)
    full = "\n".join(lines) + "\n"
    if args.report:
        write_text(args.report, full)
        print("\n".join([summary, check.verdict] + [title for title, _ in sections]) + f"\n(full report: {args.report})")
    else:
        print(full)

    diff = []
    for file in sorted(plan.new_text):
        old = sources.get(file).data.decode("utf-8", "replace").splitlines(keepends=True)
        new = plan.new_text[file].decode("utf-8", "replace").splitlines(keepends=True)
        diff.extend(difflib.unified_diff(old, new, file, file))
    if args.diff:
        write_text(args.diff, "".join(diff))
        print(f"diff: {args.diff}")
    elif not args.write:
        sys.stdout.write("".join(diff))


def write_files(new_text):
    """Replaces each file with its new bytes. Every new file is written out beside its old one first,
    so a write that fails (a full disk, a read-only file) leaves all the old ones as they were."""
    staged = [(file + ".jai-rename-new", file) for file in new_text]
    try:
        for new, file in staged:
            with open(new, "wb") as f:
                f.write(new_text[file])
            shutil.copymode(file, new)
        for new, file in staged:
            os.replace(new, file)
    finally:
        for new, _ in staged:
            if os.path.exists(new):
                os.remove(new)


class Parser(argparse.ArgumentParser):
    def error(self, message):       # argparse would exit with 2, which is EXIT_BUILD_FAILED
        self.print_usage(sys.stderr)
        die(message)


def make_parser():
    parser = Parser(description="Compiler-driven rename of Jai declarations and their uses. See README.md.")
    add = parser.add_argument
    add("--table", required=True, help="old<TAB>new[<TAB>kind[<TAB>...]] per line")
    add("--build", action="append", default=[], help='"MAIN [-import_dir D].. [-os OS] [-param MOD.NAME=VALUE].."; MAIN may be a glob')
    add("--root", action="append", default=[], help="only files under these dirs are edited (default: each MAIN's dir)")
    add("--skip", action="append", default=[], help="never edit or scan files under these dirs, even inside a --root")
    add("--decls-in", action="append", default=[], help="only declarations in files under these dirs are renamed (default: the roots)")
    add("--write", action="store_true", help="rewrite the files (default: dry run)")
    add("--force", action="store_true", help="write even when verify fails or there are clashes")
    add("--no-verify", action="store_true", help="don't compile the renamed program to check it")
    add("--allow-fail", action="store_true", help="go on when a build fails to compile (its bindings so far still count)")
    add("--report", default="", help="write the full report here (default: printed)")
    add("--diff", default="", help="write the diff here instead of printing it")
    add("-j", type=int, default=os.cpu_count() or 4, help="builds compiled at once")
    return parser


def main():
    args = make_parser().parse_args()
    started = time.time()
    rows, skipped = read_table(args.table)
    builds = [build for spec in args.build for build in parse_builds(spec)]
    if not builds:
        die("give at least one --build")
    roots = [real(d) for d in args.root] or sorted({os.path.dirname(build.main) for build in builds})
    area = Area(roots, [real(d) for d in args.decls_in] or roots, [real(d) for d in args.skip])

    with tempfile.TemporaryDirectory(prefix="jai-rename-", ignore_cleanup_errors=True) as tmp:
        session = Session(real(tmp), os.path.join(real(tmp), "names.txt"), args.j)
        write_text(session.names_file, "\n".join(sorted({row.name for row in rows} | {row.new_name for row in rows})) + "\n")
        for build in builds:
            build.make_shims(session.tmp)
        sources = Sources()
        compile_started = time.time()
        results = compile_all(builds, sources, session)
        compile_seconds = time.time() - compile_started
        failed = [result for result in results if not result.ok]
        for result in failed:
            warn(f"BUILD FAILED: {result.build.label}\n  {first_error(result.log)}")
        if failed and not args.allow_fail:
            warn("(fix the builds, drop them, or pass --allow-fail)")
            sys.exit(EXIT_BUILD_FAILED)

        plan = make_plan(rows, results, area, sources, session.tmp)
        if args.no_verify:
            check = Check(False, "verify: not done (--no-verify)", [])
        else:
            check = verify(results, plan, sources, session)
        report(args, rows, skipped, results, plan, check, sources, compile_seconds, time.time() - started)
        if not args.write:
            return
        if check.failures and not args.force:
            warn("NOT WRITTEN: the renamed program fails verify, above (fix what it says, or --force).")
            sys.exit(EXIT_VERIFY_FAILED)
        if plan.clashes and not check.ran and not args.force:
            warn("NOT WRITTEN: clashes above (fix the table, or --force).")
            sys.exit(EXIT_CLASHES)
        write_files(plan.new_text)
        print(f"\nwrote {len(plan.new_text)} files" + (", though verify failed (--force)" if check.failures else ""))


if __name__ == "__main__":
    main()
