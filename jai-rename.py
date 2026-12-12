#!/usr/bin/env python3
"""jai-rename: rename Jai declarations and exactly their uses, as the compiler resolves them, and make a
folder of a module a module of its own (--module).

README.md says how to use it and --help lists the options. Dry run by default: prints a report and a
unified diff; --write rewrites the files.
"""
import argparse
import bisect
import collections
import concurrent.futures
import difflib
import functools
import glob
import itertools
import os
import platform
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
REPLACED_WITHIN = 3     # lines: how far from the line the collector gives a constant's replaced name is looked for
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
PARAM_FORM = ('-param MODULE.NAME=VALUE, the value written as in an import: `#import "Lib"(MODE = .FAST)` is '
              '`-param Lib.MODE=.FAST`, and `#import "Lib/gfx"()(GPU = .GL)` is `-param Lib/gfx.GPU=.GL`')
LOAD_PATH = re.compile(r'#load\s+"([^"]+)"')

# The compiler runs a program's #run code on the CPU it runs on itself. A build for Windows or Linux is for
# x64, so its #run code can hold x64 #asm (Basic's print does), which the ARM compiler refuses to run. On an
# ARM Mac the x64 compiler compiles those builds.
X64_TARGETS = ("WINDOWS", "LINUX")
X64_COMPILER = ["arch", "-x86_64"] if sys.platform == "darwin" and platform.machine() == "arm64" else []

EXIT_CLASHES, EXIT_BUILD_FAILED, EXIT_VERIFY_FAILED, EXIT_REFUSED, EXIT_USAGE = 1, 2, 3, 4, 64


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
        """May a declaration in this file be renamed? A --decls-in given inside a --skip stands: its
        declarations are renamed and its files left alone."""
        return any(is_under(path, [d]) and (is_under(d, self.skip) or not is_under(path, self.skip))
                   for d in self.decl_roots)


# ---------------------------------------------------------------- table

ROW_FILE = re.compile(r"([^\s:(){}]+\.jai):(.+)")       # `file.jai:name`


def split_name(text):
    """A name of the table -> (file, owner, name, place, type). `owner(name)` is a parameter and `owner{name}` a
    local of a procedure; either may leave the owner out and may give a type, `{name: type}`. `owner.name` is a
    member and `name` a global: their place is "". `file.jai:` before any of them says which file declares it."""
    in_file = ROW_FILE.fullmatch(text)
    file, text = in_file.groups() if in_file else ("", text)
    inside = re.fullmatch(r"(\w*)([({])\s*(\w+)\s*(?::\s*(.+?))?\s*([)}])", text)
    if inside and inside.group(2) + inside.group(5) in ("()", "{}"):
        place = "param" if inside.group(2) == "(" else "local"
        return file, inside.group(1), inside.group(3), place, "".join((inside.group(4) or "").split())
    owner, _, name = text.rpartition(".")
    return file, owner, name, "", ""


def is_file_named(path, named):
    """Is `path` the file a row names? The row gives the end of its path: `app.jai`, `tests/app.jai`."""
    return path.endswith(os.sep + os.path.normpath(named)) or path == real(named)


class Row:
    """One line of the table: rename `name` (of `owner`, if it has one) to `new_name`."""

    def __init__(self, line_no, old, new, kind):
        """Raises ValueError, saying why, for a line that can't be a rename."""
        self.line_no, self.old, self.new = line_no, old, new
        self.file, self.owner, self.name, self.place, self.type = split_name(old)
        new_file, new_owner, self.new_name, new_place, new_type = split_name(new)
        self.kind = kind or ("param" if self.place == "param" else "")
        if kind in NOT_CODE_KINDS:
            raise ValueError(f"kind {kind} is not a code name")
        if not re.fullmatch(IDENT_RE, self.name) or not re.fullmatch(IDENT_RE, self.new_name):
            raise ValueError("not a name")
        if new_type:
            raise ValueError("the new name can't give a type: a rename doesn't change one")
        if (new_owner or new_place) and (new_owner, new_place) != (self.owner, self.place) or new_file not in ("", self.file):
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
        self.shim_lines = {}        # module file -> {a line its shim changed: the first column that differs}
        self.with_module_parameters = set()     # the modules a -param gives a module parameter, not a program's:
                                                # an import of one without parameters is another module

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

    def import_dirs(self):
        """Where the compiler looks for this build's modules, before its own."""
        return self.imports + [os.path.join(os.path.dirname(self.main), "modules")]

    def find_module(self, module):
        """The module.jai of a module, or "" if the import dirs hold none."""
        return next((path for path in (os.path.join(d, module, "module.jai") for d in self.import_dirs())
                     if os.path.exists(path)), "")

    def make_shims(self, tmp, new_modules):
        """-param MOD.NAME=VALUE: a copy of MOD's module.jai, first in the import path, whose
        #module_parameters default for NAME is VALUE and whose #loads point back at the module's files. If a
        file the module loads declares the parameter, that file gets a copy too, and so does each file on the
        way to it. If a folder of MOD is a module by now (`new_modules`, in a mirror) and has the parameter,
        the copy is of that module."""
        if not self.params:
            return
        shim_dir = tempfile.mkdtemp(prefix="shim", dir=tmp)
        beside = tempfile.mkdtemp(prefix="shimfiles", dir=tmp)      # the copies that are no module's first file
        values = collections.defaultdict(dict)      # a file -> the parameters it declares that get a value
        copy_of = {}                                # a file -> its copy

        def copy_module(module, first):
            # The copy of "Lib/gfx" stands in a folder Lib, where the compiler then looks for Lib itself: Lib
            # gets a copy too, with nothing changed.
            parts = module.split("/")
            for above in ("/".join(parts[:n]) for n in range(1, len(parts))):
                if self.find_module(above):
                    copy_of.setdefault(os.path.normpath(self.find_module(above)), os.path.join(shim_dir, above, "module.jai"))
            copy_of[first] = os.path.join(shim_dir, module, "module.jai")

        for module, given in self.params.items():
            entry = self.find_module(module)
            if not entry:
                die(f"build '{self.label}': -param: no {module}/module.jai in the import dirs")
            inside = {module: entry}
            inside.update((new_module.import_string, self.find_module(new_module.import_string)) for new_module in new_modules
                          if is_under(real(self.mirror + new_module.folder), [real(os.path.dirname(entry))]))
            for name, value in given:
                ways = ((holder, way_to_parameter(first, name)) for holder, first in inside.items() if first)
                holder, way = next((found for found in ways if found[1]), ("", None))
                if not way:
                    die(f"-param {module}.{name}: no such parameter in {entry} or a file it loads")
                files, parameter = way
                values[files[-1]][name] = value
                copy_module(holder, files[0])
                for file in files[1:]:
                    copy_of.setdefault(file, os.path.join(beside, f"{len(copy_of)}_{os.path.basename(file)}"))
                if not parameter.of_program:
                    self.with_module_parameters.add(holder)
        for file, copy in copy_of.items():
            text = read_text(file)
            # The parameter keeps its type, as it does when an import gives the value: `.FAST` needs it.
            edits = [(parameter.start, parameter.end, f"{parameter.name} : {parameter.type or f'type_of({parameter.default})'} = "
                      f"{values[file][parameter.name]}" + "\n" * text.count("\n", parameter.start, parameter.end), True)
                     for parameter in module_parameters(text) if parameter.name in values.get(file, ())]
            edits += [(at, end, copy_of.get(os.path.normpath(loaded), loaded), False) for at, end, loaded in loads_in(text, file)
                      if not os.path.isabs(text[at:end])]
            changed = {}        # a line -> the first column that differs
            for at, end, new, whole_line in sorted(edits, reverse=True):
                line, col = text.count("\n", 0, at) + 1, at - text.rfind("\n", 0, at)
                changed[line] = 1 if whole_line else min(changed.get(line, col), col)
                text = text[:at] + new + text[end:]
            os.makedirs(os.path.dirname(copy), exist_ok=True)
            write_text(copy, text)
            self.shims[real(copy)] = self.real_path(file)
            self.shim_lines[self.real_path(file)] = changed
        self.shim_dir = real(shim_dir)


def loads_in(text, file):
    """The #loads in the text of `file`, comments left out: (where the path starts, where it ends, the file it
    names)."""
    found, at = [], 0
    for line in text.split("\n"):
        for load in LOAD_PATH.finditer(line.partition("//")[0]):
            found.append((at + load.start(1), at + load.end(1), os.path.join(os.path.dirname(file), load.group(1))))
        at += len(line) + 1
    return found


def way_to_parameter(first, name):
    """Where a module declares the parameter `name`: (the files from its first file down to the one that does,
    each loading the next; the Parameter). None if no file it loads has it."""
    ways, seen = [[os.path.normpath(first)]], set()
    while ways:
        way = ways.pop(0)
        if way[-1] in seen or not os.path.isfile(way[-1]):
            continue
        seen.add(way[-1])
        text = read_text(way[-1])
        parameter = next((parameter for parameter in module_parameters(text) if parameter.name == name), None)
        if parameter:
            return way, parameter
        ways.extend(way + [os.path.normpath(loaded)] for _, _, loaded in loads_in(text, way[-1]))
    return None


class Parameter(NamedTuple):
    """One parameter of a module, as its `#module_parameters (..)(..)` declares it."""
    name: str
    of_program: bool    # in the second list: the program gives it once, and every import of the module has it
    start: int          # where it stands in the file's text
    end: int
    type: str           # "" for `NAME := default`
    default: str        # "" if it has none


def module_parameters(text):
    """The parameters that the text of a module's file declares."""
    parameters = []
    for directive in re.finditer(r"^[^\n/]*#module_parameters\b\s*", text, re.M):
        at = directive.end()
        for of_program in (False, True):
            if text[at:at + 1] != "(":
                break
            depth, start = 0, at + 1
            for found in re.finditer(r'"(?:\\.|[^"\\])*"|//[^\n]*|[(){}\[\],]', text[at:]):
                here, mark = at + found.start(), found.group()
                depth += 1 if mark in "([{" else -1 if mark in ")]}" else 0
                if mark == "," and depth == 1 or not depth:     # one parameter ends here
                    piece = re.fullmatch(r"(\s*)(\w+)\s*:\s*([^=]*?)\s*(?:=\s*(.*?))?\s*", text[start:here], re.S)
                    if piece:
                        first = start + len(piece.group(1))
                        parameters.append(Parameter(piece.group(2), of_program, first, first + len(piece.group().strip()),
                                                    piece.group(3), piece.group(4) or ""))
                    start = here + 1
                if not depth:
                    break
            at = start + len(re.match(r"[ \t]*", text[start:]).group())
    return parameters


def declares_main(path):
    """Does the file declare `main`? Inside an #if too: one main for each system is a program still."""
    with open(path, "rb") as f:
        source = Source(f.read())
    return any(name == "main" and re.match(rb"\s*::", source.lines[line - 1][col + 3:])
               for line, col, name in source.tokens.idents)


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
        found = re.fullmatch(r"(\w+(?:/\w+)*)\.(\w+)=(.+)", param)
        if not found:
            die(f"-param {param}: want {PARAM_FORM}")
        params[found.group(1)].append((found.group(2), found.group(3)))
    at = mains[0]
    files = [args[at]]
    if any(ch in args[at] for ch in "*?["):
        files = [f for f in sorted(glob.glob(args[at])) if declares_main(f)]
        if not files:
            die(f"build '{spec}': no file matches")
    elif not os.path.isfile(args[at]):
        die(f"build '{spec}': no file {args[at]}")
    return [Build(shlex.join(args[:at] + [f] + args[at + 1:]), real(f), [real(d) for d in values["-import_dir"]],
                  values["-os"][-1] if values["-os"] else "", dict(params))
            for f in files]


class NewModule:
    """A folder of a module that is to become a module of its own (--module)."""

    def __init__(self, name, import_string, folder):
        self.name = name                    # what an importer calls it
        self.import_string = import_string  # what an importer imports
        self.folder = folder
        self.entry = os.path.join(folder, "module.jai")     # the file the run makes
        self.files = []                     # the files in the folder that the builds load
        self.parents = set()                  # the first files of the programs and modules those are part of today
        self.passed_on = False              # --pass-on: a module among the parents brings it in with `using`
        self.imports = {}                   # what its own files then need to import: text -> why

    def __str__(self):
        return f"module {self.name}"


def names_declared_in(folder):
    """The names the files of a folder declare with `::`, or unindented: its globals, and some more."""
    names = set()
    for path in glob.glob(os.path.join(folder, "**", "*.jai"), recursive=True):
        with open(path, "rb") as f:
            names.update(name.decode() for name in re.findall(rb"^(?:\s*(\w+)\s*::|(\w+)\s*:)", f.read(), re.M)
                         for name in name if name)
    return names


def parse_new_module(spec, builds):
    """One --module text, `[NAME=]IMPORT[:FOLDER]`. Without FOLDER, it is the folder IMPORT names in the builds'
    import dirs."""
    found = re.fullmatch(r"(?:(\w+)=)?([\w./-]+?)(?::(.+))?", spec)
    if not found:
        die(f"--module {spec}: want [NAME=]IMPORT[:FOLDER]")
    import_string = found.group(2).strip("/")
    name = found.group(1) or os.path.basename(import_string)
    if not re.fullmatch(IDENT_RE, name):
        die(f"--module {spec}: {name} is not a name; give one with NAME=")
    named = (os.path.join(d, import_string) for build in builds for d in build.import_dirs())
    folders = {real(folder) for folder in named if os.path.isdir(folder)}
    if found.group(3):
        folder = real(found.group(3))
        if not os.path.isdir(folder):
            die(f"--module {spec}: no folder {folder}")
        if folder not in folders:
            die(f'--module {spec}: #import "{import_string}" would not find {folder}: no build\'s import dirs hold '
                f"it under that name")
    else:
        if not folders:
            die(f"--module {spec}: no build's import dirs hold a folder {import_string}; say which with :FOLDER")
        if len(folders) > 1:
            die(f"--module {spec}: the builds' import dirs hold several folders {import_string}; say which with :FOLDER")
        folder = folders.pop()
    if os.path.exists(os.path.join(folder, "module.jai")):
        die(f"--module {spec}: {folder} has a module.jai: it is a module already")
    return NewModule(name, import_string, folder)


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
    def places_named(self):
        """name -> [(line, col)]: where it stands as an identifier."""
        found = collections.defaultdict(list)
        for line, col, name in self.tokens.idents:
            found[name].append((line, col))
        return found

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
    new_modules: list         # the folders that are to become modules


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

    def inside(self, other):
        """Is this block one of those in the block `other`?"""
        return self.is_block and other.is_block and self != other and self.where == other.where \
            and other.span[:2] <= self.span[:2] and self.span[2:] <= other.span[2:]


class DeclRecord(NamedTuple):
    id: Loc
    name: str
    kind: str
    owner: str                  # the struct or enum of a member, the procedure of a parameter or a local
    scope: Scope
    imported: bool              # the copy a `using` put in another scope
    foreign: Optional[Loc]      # just after `#foreign lib`, if the procedure links the C symbol of its own name
    type: str                   # of a local or a parameter, without spaces


class Use(NamedTuple):
    decl: Loc
    at: Loc
    dot: bool                   # after a dot, or naming a field or an argument: no local can hide it
    inferred: bool              # resolved by the collector, not the typechecker
    qualified: bool             # after the name of an import and a dot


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


class ImportLine(NamedTuple):
    """An `#import "module"` some build compiled."""
    at: Loc
    module: str
    named: str                  # the name of `name :: #import`, else ""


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
    modules: dict               # file -> (the module it is part of, as its importers name it; that module's first file)
    imports: list               # of ImportLine
    plain: list                 # (file, module): the file names a global of that other module without a qualifier


NAMES_AN_IMPORT = re.compile(rb"(" + IDENT_RE.encode() + rb")\s*::\s*$")      # what stands before the #import of `name :: #import`


def on_name(sources, at, name, end=0):
    """`at`, with its column on the name itself (see Source.find_name). `end` is where the compiler's span
    ends, if it is longer than the name."""
    source = sources.get(at.file)
    col = source.find_name(at.line, at.col, end or at.col + len(name), name) if source else None
    return at._replace(col=col) if col else at


def read_result(build, sources, seen, generated, exit_status, log, lines):
    """The collector's records, which the top of collect.jai describes, as tuples: every path that of the
    real file, and every column on the name it is about. `seen` holds the lines already read in this round
    of compiling: most of a build's lines are another build's too."""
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

    lines = [line for line in lines if line]
    ids = {}            # the collector's id -> the declaration's record
    decls, uses, members, usings, files, modules, imports, plain, replaced = [], [], [], [], [], {}, [], [], []
    for line in lines:
        if line[:2] != "D\t":
            continue
        known = seen.get(line)
        if not known:
            _, raw_id, name, kind, owner, where, imported, foreign, type = line.split("\t")
            if kind not in KINDS:
                raise RuntimeError(f"collect.jai wrote a kind jai-rename.py doesn't know: {kind}")
            known = seen[line] = raw_id, DeclRecord(on(loc(raw_id), name), name, kind, owner, scope(where),
                                                    imported == "imported", loc(foreign) if foreign else None,
                                                    "".join(type.split()))
        ids[known[0]] = known[1]
        decls.append(known[1])
    for line in lines:
        tag = line[:2]
        if tag == "D\t":
            continue
        known = seen.get(line)
        if tag == "U\t":
            if not known:
                _, raw_id, file, line_no, col, end, how, inferred = line.split("\t")
                decl = ids[raw_id]
                at = on(Loc(path(file), int(line_no), int(col)), decl.name, int(end))
                known = seen[line] = Use(decl.id, at, how != "bare", inferred == "inferred", how == "import")
            uses.append(known)
        elif tag == "M\t":
            _, name, owner, file, line_no, col, end = line.split("\t")
            members.append(Member(name, owner, on(Loc(path(file), int(line_no), int(col)), name, int(end))))
        elif tag == "I\t":
            _, name, where, line_no, col, raw_id = line.split("\t")
            usings.append(Using(name, scope(where), int(line_no), int(col), on(loc(raw_id), name)))
        elif tag == "F\t":
            _, file, module, entry = line.split("\t")
            files.append(os.path.normpath(file))
            main = path(build.main) if module == "MAIN" else ""
            modules[path(file)] = module, path(entry) if entry else main
        elif tag == "P\t":
            _, file, line_no, col, module, named = line.split("\t")
            at = Loc(path(file), int(line_no), int(col))
            if not named:       # a build that fails may stop before the declaration that names the import
                source = sources.get(at.file)
                before = NAMES_AN_IMPORT.search(source.lines[at.line - 1][:at.col - 1]) if source and at.line <= len(source.lines) else None
                named = before.group(1).decode() if before else ""
            imports.append(ImportLine(at, module, named))
        elif tag == "C\t":
            replaced.append(line)
        elif tag == "X\t":
            _, file, module = line.split("\t")
            plain.append((path(file), module))
        elif line not in ("OK", "FAIL"):
            raise RuntimeError(f"collect.jai wrote a record jai-rename.py doesn't know: {line}")
    # Where the compiler put a constant's value for its name, the name is found by its text: every one
    # near the line that nothing is bound to, plain or after the name of an import.
    bound = {use.at for use in uses} if replaced else ()
    import_names = {line.named for line in imports}
    for line in replaced:
        known = seen.get(line)
        if known is None:
            _, raw_id, file, line_no = line.split("\t")
            decl, file, source = ids[raw_id], path(file), sources.get(path(file))
            known = seen[line] = []
            for at_line, col in source.places_named.get(decl.name, ()) if source else ():
                at = Loc(file, at_line, col)
                before = AFTER_A_NAME.search(source.lines[at_line - 1][:col - 1])
                after_import = bool(before.group(2)) and (before.group(1) or b"").decode() in import_names
                if abs(at_line - int(line_no)) <= REPLACED_WITHIN and at not in bound and at != decl.id \
                        and (after_import or not before.group(2)):
                    known.append(Use(decl.id, at, after_import, False, after_import))
        uses.extend(known)
    ok = exit_status == 0 and bool(lines) and lines[-1] == "OK"
    return Result(build, ok, log, generated, files, decls, uses, members, usings, modules, imports, plain)


def run_collector(build, session):
    """Compiles one build with collect.jai: the folder its generated code is in, the compiler's exit status,
    what it printed, and the lines the collector wrote (none if it never got to the end)."""
    work = tempfile.mkdtemp(prefix="build", dir=session.tmp)
    out, generated = os.path.join(work, "out.tsv"), os.path.join(work, "gen")
    os.makedirs(generated)
    compiler = (X64_COMPILER if build.os in X64_TARGETS else []) + ["jai"]
    command = compiler + [COLLECT, "-quiet", "-", f"out={out}", f"names={session.names_file}", f"main={build.main}",
                          f"tmp={generated}"]
    if build.os:
        command.append(f"os={build.os}")
    command += [f"import={d}" for d in [build.shim_dir] + build.imports if d]
    command += [f"module={new_module.folder}" for new_module in session.new_modules]
    if build.mirror and session.new_modules:
        command.append(f"mirror={build.mirror}")
    done = subprocess.run(command, capture_output=True, text=True, cwd=os.path.dirname(build.main))
    lines = read_text(out).split("\n") if os.path.exists(out) else []
    log = done.stdout + done.stderr
    if len(compiler) > 1 and not lines and log.startswith(compiler[0] + ":"):
        log = (f"Error: a build for {build.os} needs the x64 compiler on this machine, and `{' '.join(compiler)}` "
               f"did not run: install Rosetta (softwareupdate --install-rosetta), or leave the build out. "
               + log.strip())
    return generated, done.returncode, log, lines


def compile_all(builds, sources, session):
    """Compiles the builds, several at once. `sources` is the text they are compiled from."""
    with concurrent.futures.ThreadPoolExecutor(session.jobs) as pool:
        outputs = list(pool.map(lambda build: run_collector(build, session), builds))
    seen = {}
    return [read_result(build, sources, seen, *output) for build, output in zip(builds, outputs)]


def first_error(result):
    """The compiler's first error in a build, or failing that the start of what it printed, cut to a readable
    length. The copy of a module.jai that holds a -param value reads as the module's own file."""
    log = result.log
    for shim, module_file in result.build.shims.items():
        log = log.replace(shim, module_file)
    return next((line for line in log.split("\n") if "Error" in line), log).replace(result.build.mirror, "").strip()[:300]


class Decl(NamedTuple):
    """A declaration, as all the builds together know it."""
    id: Loc
    name: str
    kind: str
    owner: str
    scope: Scope
    foreign: Optional[Loc]
    types: frozenset    # of a local or a parameter: its type, or one for each way a polymorph was compiled

    @property
    def is_local(self):
        """Declared in a procedure's body."""
        return self.scope.kind == "B" and self.kind != "param"


class Program(NamedTuple):
    """What all the builds together say about the names asked about."""
    decls: dict         # id -> Decl
    by_name: dict       # name -> [id], in order
    uses: dict          # id -> {(Loc, dot)}
    inferred: set       # the Locs of uses the collector resolved itself
    qualified: set      # the Locs of uses that follow the name of an import and a dot
    untold: set         # the Locs of uses found by their text (add_untold_uses)
    usings: set         # of Using
    entries: dict       # file -> the first files of the programs and modules it is part of
    module_names: dict  # a module's first file -> what its importers import; MAIN for a program
    imports: set        # of ImportLine
    plain: dict         # file -> the other modules whose globals it names without a qualifier


def merge(results):
    records = collections.defaultdict(set)
    uses = collections.defaultdict(set)
    inferred, qualified, usings, members, imports = set(), set(), set(), set(), set()
    entries, plain, module_names = collections.defaultdict(set), collections.defaultdict(set), {}
    different = {}      # the builds share most of their records: each is looked at once
    for result in results:
        for record in result.decls:
            different[id(record)] = record
        for use in result.uses:
            different[id(use)] = use
        usings.update(result.usings)
        members.update(result.members)
        imports.update(result.imports)
        for file, (module, entry) in result.modules.items():
            if entry:
                entries[file].add(entry)
                module_names[entry] = module
        for file, module in result.plain:
            plain[file].add(module)
    for record in different.values():
        if isinstance(record, DeclRecord):
            records[record.id].add(record)
        else:
            uses[record.decl].add((record.at, record.dot))
            if record.inferred:
                inferred.add(record.at)
            if record.qualified:
                qualified.add(record.at)

    # One declaration, many records (builds, `using` copies): the declaration's own record wins.
    def own_first(r):
        return r.imported, r.kind == "local", r.scope.kind == "?", r.kind, r.owner, r.scope, r.foreign or ()
    decls, by_name = {}, collections.defaultdict(list)
    for decl in sorted(records):
        best, *others = sorted(records[decl], key=own_first)
        owner = best.owner or next((r.owner for r in others if r.owner), "")
        decls[decl] = Decl(decl, best.name, best.kind, owner, best.scope, best.foreign,
                           frozenset(r.type for r in records[decl] if r.type))
        by_name[best.name].append(decl)

    for member in members:
        for decl in by_name.get(member.name, ()):
            if decls[decl].owner == member.owner and decls[decl].kind in MEMBER_KINDS:
                uses[decl].add((member.at, True))
                inferred.add(member.at)
    return Program(decls, dict(by_name), dict(uses), inferred, qualified, set(), usings, dict(entries), module_names,
                   imports, dict(plain))


# ---------------------------------------------------------------- the plan

class Edit(NamedTuple):
    old: str            # what is written at the edit's Loc; "" for an insertion
    new: str
    row: object         # the Row or the NewModule it is made for
    prefix: str = ""    # goes in before `new`: a module's name and a dot


class Changes:
    """What is to change in the files' text."""

    def __init__(self):
        self.spans = {}                                 # Loc -> Edit
        self.added = collections.defaultdict(list)      # (file, line) -> lines to put in after that line; line 0 is the top
        self.removed = set()                            # (file, line)
        self.created = {}                               # a new file -> its text
        self.carried = {}                               # (file, line) of a removed line -> (the new file, the line there) that says the same

    def __bool__(self):
        return bool(self.spans or self.added or self.removed or self.created)

    def with_those_of(self, other):
        """Both together. The two never change the same file."""
        both = Changes()
        both.spans = {**self.spans, **other.spans}
        both.added.update(self.added)
        both.added.update(other.added)
        both.removed = self.removed | other.removed
        both.created = {**self.created, **other.created}
        both.carried = {**self.carried, **other.carried}
        return both

    def files(self):
        return {at.file for at in self.spans} | {file for file, _ in self.added} | {file for file, _ in self.removed} \
            | self.created.keys()


class Moved:
    """Where the changes put what stands in the files today."""

    def __init__(self, changes):
        self.columns = collections.defaultdict(list)    # (file, line) -> [(col, what goes in before it, how much longer the name there gets)]
        self.lines = collections.defaultdict(list)      # file -> [(line, how many more lines follow it)]
        self.places = {}
        self.carried = changes.carried
        self.pattern = None                             # finds the places in a text (in_text)
        for at, edit in changes.spans.items():
            self.columns[(at.file, at.line)].append((at.col, len(edit.prefix), len(edit.new) - len(edit.old)))
        for (file, line), texts in changes.added.items():
            self.lines[file].append((line, len(texts)))
        for file, line in changes.removed:
            self.lines[file].append((line, -1))

    def line(self, file, line):
        return line + sum(more for after_line, more in self.lines.get(file, ()) if after_line < line)

    def place(self, at):
        """Where the name at `at` stands, after what goes in before it."""
        found = self.places.get(at)
        if not found:
            col = at.col + sum(before + (longer if col < at.col else 0)
                               for col, before, longer in self.columns.get((at.file, at.line), ()) if col <= at.col)
            found = self.places[at] = Loc(at.file, self.line(at.file, at.line), col)
        return found

    def in_text(self, text):
        """`text` with every `file:line` and `file:line:col` of a changed file named as it is after the changes."""
        files = {file for file, _ in self.columns} | self.lines.keys()
        if not files:
            return text
        if not self.pattern:
            self.pattern = re.compile(r"(?<![\w/.-])(" + "|".join(re.escape(file) for file in sorted(files, key=len, reverse=True))
                                      + r"):(\d+)(?::(\d+))?(?![\d,])")

        def moved(found):
            file, line, col = found.group(1), int(found.group(2)), found.group(3)
            if (file, line) in self.carried:
                return "%s:%d" % self.carried[(file, line)]
            if col is None:
                return f"{file}:{self.line(file, line)}"
            # A reader looks for what is written there: a module's name that goes in before the name is part of it.
            at = self.place(Loc(file, line, int(col)))
            own = sum(before for edit_col, before, _ in self.columns.get((file, line), ()) if edit_col == int(col))
            return str(at._replace(col=at.col - own))
        return self.pattern.sub(moved, text)


class Draft:
    """The changes as they are planned, and what stands in their way."""

    def __init__(self, area, builds, sources, tmp):
        self.area, self.builds, self.sources, self.tmp = area, builds, sources, tmp
        self.mine = Changes()                   # in the files the run may edit
        self.elsewhere = Changes()              # in the others: verify makes them too, in its own copy of the files
        self.problems = []                      # places that should be edited and can't be
        self.refused = []                       # why the run can't do what it is asked: nothing is written then
        self.untold = {}                        # a place found by its text alone -> what is written there
        self.generated = set()                  # uses in #insert-generated code
        self.outside = collections.Counter()    # file outside --root -> uses left alone in it

    def changes(self, file):
        return self.mine if self.area.may_edit(file) else self.elsewhere

    def is_generated(self, file):
        return os.path.basename(file).startswith(".added_strings") or file.startswith(self.tmp)

    def file_written_in(self, at):
        """The file `at` is in; for a place in #insert-generated code, the file its #insert stands in."""
        for _ in range(8):      # an #insert's text may hold an #insert
            if not self.is_generated(at.file):
                break
            file, _, line = generated_from(self.sources.get(at.file), at).rpartition(":")
            if not file:
                break
            at = Loc(real(file), int(line), 1)
        return at.file

    def spot(self, at, name, what, row):
        """The changes that an edit of `name` at `at` goes in. None, with the reason noted, if it can't be made."""
        source = self.sources.get(at.file)
        if not source or self.is_generated(at.file):
            self.generated.add(f"{generated_from(source, at)}: #insert-generated code uses {name}")
            return None
        mine = self.area.may_edit(at.file)
        if not mine:
            self.outside[at.file] += 1      # counted and left alone, so a problem there is not one of this run
        problem = ""
        if any(at.col >= build.shim_lines.get(at.file, {}).get(at.line, at.col + 1) for build in self.builds):
            problem = f"{row}: {at.file}:{at.line}: on a line a -param shim changed; not edited"
        elif not source.has_name(at.line, at.col, name):
            problem = f"{row}: {at}: the {what} is not written '{name}' here: {source.line_text(at.line).strip()}"
        if not problem:
            return self.mine if mine else self.elsewhere
        if mine:
            self.problems.append(problem)
        return None


class Move(NamedTuple):
    """What --module does, beside the changes themselves."""
    summary: list           # a line for each new module
    outside: list           # the names a new module's files use of the modules it leaves
    each_other: list        # the names that make two new modules import each other
    replaced: set           # where a name is another import's from now on: a qualifier that gives way to a new
                            # module's name, and in a new module the name of an import the module it leaves has
    named: set              # where a module's name goes in before a name: no local can hide it there
    plain_in: dict          # a program's or module's first file -> the new modules it then imports without a name
    plain_in_new: dict      # a new module's first file -> the modules it imports without a name, as import strings
    passed_on: dict         # a module's first file -> the new modules it passes on with `using`, as import strings
    clashes: list
    clashes_outside: list   # those in files the run leaves alone
    warnings: list


class Plan(NamedTuple):
    program: Program
    rename: dict            # declaration id -> the row that renames it
    mine: Changes           # in the files the run may edit
    elsewhere: Changes      # in the files outside --root: what the run would change there
    new_text: dict          # file -> its bytes after the changes
    problems: list          # places that should be edited and aren't
    refused: list           # why the run can't do what it is asked
    untold: list            # places found by their text alone, and what is written there
    generated: list         # uses in #insert-generated code
    outside: dict           # file outside --root -> uses left alone in it
    clashes: list
    clashes_outside: list
    warnings: list
    why_none: dict          # a row that renames nothing -> why
    unseen: list            # old names no build bound
    unseen_of_modules: list     # names of a new module's globals that no build bound, outside it
    texts: list             # old names in comments and strings
    move: Move


def kind_matches(wanted, kind):
    if not wanted or wanted == kind:
        return True
    return any(wanted in group and kind in group for group in KIND_GROUPS)


def apart(ids, entries):
    """The declarations sorted into groups that no program or module ties together: two are in one group when
    some program or module has both their files, or a chain of such leads from one to the other."""
    groups = []         # (the programs and modules, the declarations)
    for id in sorted(ids):
        of, together = set(entries.get(id.file, ())), [id]
        if not of:
            continue    # in text some code wrote: no program's own
        for group in [group for group in groups if group[0] & of]:
            groups.remove(group)
            of |= group[0]
            together = group[1] + together
        groups.append((of, together))
    return [together for _, together in groups]


def match_rows(rows, program, area):
    """The declarations each row renames (id -> row), and why a row renames none (row -> the reason).
    --decls-in says whose declarations are renamed. A row for every local or parameter of a name
    (`{u: *ui_t}`) also renames those in the files the run may edit: an app's own, when the app is given a
    library's table. A row for a local or a parameter of a procedure means one procedure: it renames nothing
    when unrelated programs each have a procedure of that name (every program has a `main`), unless it says
    which file's."""
    rename, why_none = {}, {}
    for row in rows:
        found, outside, unfit, other_files = [], [], [], []
        for id in program.by_name.get(row.name, ()):
            decl = program.decls[id]
            everywhere = bool(row.place) and not row.owner
            fits = kind_matches(row.kind, decl.kind) and (not row.owner or decl.owner == row.owner) \
                and (not row.type or row.type in decl.types)
            if row.place == "local":
                fits = fits and decl.is_local
            elif row.place == "" and not row.owner:
                fits = fits and decl.scope.is_global    # an unqualified row names globals only, never a local or nested one
            else:
                fits = fits and not decl.is_local
            if not fits:
                unfit.append(decl)
            elif row.file and not is_file_named(id.file, row.file):
                other_files.append(id)
            elif area.may_rename_in(id.file) or (everywhere and area.may_edit(id.file)):
                found.append(id)
            else:
                outside.append(id)
        groups = apart(found, program.entries) if row.owner and row.place and not row.file else []
        if len(groups) > 1:
            firsts = [group[0] for group in groups]
            why_none[row] = (f"ambiguous: it fits in {len(groups)} programs or modules that have no file in common, at "
                             + ", ".join(f"{id.file}:{id.line}" for id in firsts[:3]) + (" ..." if len(firsts) > 3 else "")
                             + f". Say which, with its file before the name: {os.path.relpath(firsts[0].file)}:{row.old}")
        elif found:
            for id in found:
                rename.setdefault(id, row)
        elif outside:
            first = min(outside)
            where = "under --skip" if is_under(first.file, area.skip) else "outside --decls-in"
            why_none[row] = (f"declared {where}, at {first.file}:{first.line}"
                             + (f" and in {some(len(outside) - 1, 'more place')}" if len(outside) > 1 else ""))
        elif other_files:
            first = min(other_files)
            why_none[row] = (f"no file {row.file} declares it; it is declared at {first.file}:{first.line}"
                             + (f" and in {some(len(other_files) - 1, 'more place')}" if len(other_files) > 1 else ""))
        elif unfit:
            seen = sorted({f"a {decl.kind} {decl.name}" + (f" of {decl.owner}" if decl.owner else "")
                           + (f", type {'/'.join(sorted(decl.types))}" if row.type and decl.types else "") for decl in unfit})
            why_none[row] = "no declaration fits the row; the builds have " + "; ".join(seen[:3]) \
                + (f" and {len(seen) - 3} more" if len(seen) > 3 else "")
        else:
            why_none[row] = "no build compiled a declaration of that name: misspelt, or in code no build compiles"
    return rename, why_none


def generated_from(source, at):
    """Where the #insert that made the code at `at` is: the compiler heads each one's text with
    "Generated from FILE:LINE."."""
    for line in reversed(source.lines[:at.line] if source else []):
        found = re.search(rb"Generated from (.*:\d+)\.", line)
        if found:
            return found.group(1).decode("utf-8", "replace")
    return "generated code"


def make_edits(rename, program, draft):
    """One edit for each renamed declaration's name and for each identifier bound to it. Returns what to
    say of the #foreign procedures among them."""
    kept_symbols = []

    def rename_at(at, row, what):
        into = draft.spot(at, row.name, what, row)
        if into is None:
            return
        if at in into.spans and into.spans[at].new != row.new_name:
            if into is draft.mine:
                draft.problems.append(f"{row}: {at}: renamed to both {into.spans[at].new} and {row.new_name}")
        else:
            into.spans[at] = Edit(row.name, row.new_name, row)

    for id, row in rename.items():
        decl = program.decls[id]
        rename_at(id, row, "declaration")
        # `name :: (...) #foreign lib;` links the C symbol `name`: keep it as `#foreign lib "name"`.
        source = draft.sources.get(decl.foreign.file) if decl.foreign else None
        if source and not source.lines[decl.foreign.line - 1][decl.foreign.col - 1:].lstrip().startswith(b'"'):
            draft.changes(id.file).spans[decl.foreign] = Edit("", f' "{row.name}"', row)
            if draft.area.may_edit(id.file):
                kept_symbols.append(f"{row}: #foreign at {decl.foreign.file}:{decl.foreign.line} keeps its C symbol: "
                                    f"#foreign ... \"{row.name}\"")
        for at in sorted({at for at, _ in program.uses.get(id, ())}):
            rename_at(at, row, "use")
    return kept_symbols


class Hider(NamedTuple):
    """What makes a bare name mean one declaration inside a block or a struct: the declaration being a local
    or a parameter of the block or a member of the struct, or a `using` in the block bringing it in."""
    decl: Loc
    what: str           # for messages: the declaration's kind, or "using of"
    at: Loc             # the declaration, or the `using`
    scope: Scope        # the block or the struct
    whole: bool         # a parameter or a member hides in the whole of it; a local or a `using` only after itself
    header: tuple       # of a parameter: (line, col) of its procedure's first parameter; it hides from there on

    def hides(self, use):
        if self.scope.holds(use):
            return self.whole or self.at.before(use)
        return bool(self.header) and self.scope.where == use.file \
            and self.header <= (use.line, use.col) < self.scope.span[:2]

    def is_declared_below(self, use):
        """Is this a local that its own block declares after `use`? Jai refuses a name used so."""
        return self.what == "local" and self.scope.holds(use) and not self.at.before(use) and self.at != use


def find_hiders(program):
    """The hiders of each declaration and of each name: (declaration id -> [Hider], name -> [Hider])."""
    hiders_of, hiders_named = collections.defaultdict(list), collections.defaultdict(list)
    first_parameter = {}        # a procedure's block -> where its first parameter is
    for decl in program.decls.values():
        if decl.kind == "param" and decl.scope.kind == "B" and decl.id.file == decl.scope.where:
            at = (decl.id.line, decl.id.col)
            first_parameter[decl.scope] = min(at, first_parameter.get(decl.scope, at))
    for decl in program.decls.values():
        if decl.scope.is_block or decl.scope.kind == "S":
            hider = Hider(decl.id, decl.kind, decl.id, decl.scope, decl.kind == "param" or decl.scope.kind == "S",
                          first_parameter.get(decl.scope) if decl.kind == "param" else None)
            hiders_of[decl.id].append(hider)
            hiders_named[decl.name].append(hider)
    for using in program.usings:
        if using.scope.is_block:
            hider = Hider(using.decl, "using of", Loc(using.scope.where, using.line, using.col), using.scope, False, None)
            hiders_of[using.decl].append(hider)
            hiders_named[using.name].append(hider)
    return hiders_of, hiders_named


def find_clashes(rename, program, area, layout, move):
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
    for (id, row), (id2, row2) in itertools.combinations(rename.items(), 2):
        if row2 is not row and row2.new_name == row.new_name and decls[id].scope.same(decls[id2].scope) \
                and not both_callable(decls[id], decls[id2]):
            clash(f"{row} and {row2}: both become {row.new_name} in one scope", id.file)

    # A bare use that would mean another declaration: one of the renamed declaration's uses, inside a
    # block where the new name is a local, a parameter or brought in by a `using`; or a use of the new
    # name, inside the block where the renamed declaration is one of those.
    hiders_of, hiders_named = find_hiders(program)

    def bare_uses(id):      # not the declaration's own name: nothing is looked up there
        return [at for at, dot in uses.get(id, ()) if not dot and at != id and at not in move.named]

    # A name means the declaration of the innermost block, so one in a block inside the hider's is not hidden.
    for id, row in rename.items():
        for use in bare_uses(id):
            for hider in hiders_named.get(row.new_name, ()):
                if hider.decl in rename or decls[id].scope.inside(hider.scope):
                    continue
                if hider.hides(use):
                    clash(f"{row}: the use at {use} would bind to the {hider.what} {row.new_name} at "
                          f"{hider.at.file}:{hider.at.line}", use.file)
                elif hider.is_declared_below(use):
                    clash(f"{row}: the use at {use} would stand above the local {row.new_name} that its block "
                          f"declares at {hider.at.file}:{hider.at.line}", use.file)
        for hider in hiders_of.get(id, ()):
            for other in keeping(row.new_name):
                if other.scope.inside(hider.scope):
                    continue
                for use in bare_uses(other.id):
                    if hider.hides(use):
                        clash(f"{row}: would capture the use at {use} of {row.new_name} declared at "
                              f"{other.id.file}:{other.id.line}", hider.at.file)
                    elif hider.scope.holds(use) and decls[id].is_local:
                        # Jai refuses a name that a block uses and then declares.
                        clash(f"{row}: the use at {use} of {row.new_name} declared at {other.id.file}:{other.id.line} "
                              f"would stand above a {row.new_name} of its own block", hider.at.file)

    # Two globals of one name must not be in scope together, unless both are procedures: Jai calls it a
    # redeclaration even where nothing uses the name. A program or a module has in scope its own globals and
    # those of every module it imports without a name. A module's own global beside one of a module it imports
    # is no redeclaration (a program's is): the module's own is then what the name means in its files.
    module_at, entries = layout.module_at, program.entries

    def modules_of(file):
        """The modules a file is in once the run is done, as the import strings that name them."""
        new_module = module_at.get(file)
        return {new_module.import_string} if new_module else {program.module_names[entry] for entry in entries.get(file, ())}

    scopes = [(entry, files - module_at.keys(), move.plain_in.get(entry, set())) for entry, files in layout.files_of.items()]
    scopes += [(new_module.entry, set(new_module.files), move.plain_in_new.get(new_module.entry, set()))
               for new_module in set(module_at.values())]
    scopes = sorted((entry, files, plain | {line.module for line in program.imports if not line.named and line.at.file in files})
                    for entry, files, plain in scopes)
    # A `using` puts a new module's globals in the scope of the module that passes it on, beside that module's
    # own, and whoever imports that module without a name gets them with the rest.
    passed_by = {program.module_names[entry]: passed for entry, passed in move.passed_on.items()}
    scopes = [(entry, files, plain.union(*(passed_by.get(module, ()) for module in plain)), move.passed_on.get(entry, set()))
              for entry, files, plain in scopes]

    def at(id):
        return f"the {decls[id].kind} at {id.file}:{id.line}"

    overloads = collections.defaultdict(list)       # row -> the other procedures its new name would stand beside
    for name in sorted({row.new_name for id, row in rename.items() if decls[id].scope.is_global}):
        same_name = [id for id in by_name.get(name, ()) if id not in rename and decls[id].scope.is_global] \
            + [id for id, row in rename.items() if row.new_name == name and decls[id].scope.is_global]
        for id, other in itertools.combinations(sorted(same_name), 2):
            if (id not in rename and other not in rename) or decls[id].scope.same(decls[other].scope):
                continue
            both, captured = [], []
            for entry, files, plain, using in scopes:
                own = [one for one in (id, other) if one.file in files or modules_of(one.file) & using]
                if not all(one in own or modules_of(one.file) & plain for one in (id, other)):
                    continue
                is_module = program.module_names.get(entry, "") != "MAIN"
                if len(own) == 1 and is_module and not both_callable(decls[id], decls[other]):
                    theirs = other if own[0] == id else id
                    captured += [(use, own[0], theirs) for use, dot in uses.get(theirs, ())
                                 if not dot and use.file in files and use not in move.named]
                else:
                    both.append(entry)
            row = rename.get(id) or rename[other]
            if captured:
                first, own, theirs = min(captured)
                clash(f"{row}: {name} at {first} means {at(theirs)}, and would mean {at(own)}, its module's own"
                      + (f" (and in {some(len(captured) - 1, 'more place')})" if len(captured) > 1 else ""), first.file)
            if not both:
                continue
            if both_callable(decls[id], decls[other]):
                if any(area.may_edit(entry) for entry in both):
                    overloads[row].append(other if id in rename else id)
                continue
            more = f" and {len(both) - 1} more" if len(both) > 1 else ""
            clash(f"{row}: {name} would be declared twice in {both[0]}{more}: {at(id)} and {at(other)} are both "
                  f"in scope there without a module's name", next((entry for entry in both if area.may_edit(entry)), both[0]))
    for row, others in overloads.items():
        warnings.add(f"{row}: {row.new_name} would be an overload beside {some(len(others), 'other procedure')} of that "
                     f"name, first {at(min(others))}: fine, unless both take the same arguments")

    # One name in the text that stands for several declarations: a macro's backticked name, which each
    # caller gives its own meaning. Renamed for one of them, it is lost to the others.
    renamed_at = {use: id for id in rename for use, _ in uses.get(id, ())}
    for other, bound in uses.items():
        if rename.get(other) and all(rename[other].new_name == rename[renamed_at[use]].new_name
                                     for use, _ in bound if use in renamed_at):
            continue
        for use in sorted(use for use, _ in bound if use in renamed_at):
            row = rename[renamed_at[use]]
            clash(f"{row}: the name at {use} is one text for several declarations (a macro's backticked name is "
                  f"looked up in each caller): it would become {row.new_name}, and it is also the {decls[other].kind} "
                  f"{decls[other].name} at {other.file}:{other.line}, which keeps its name", use.file)
    return sorted(clashes), sorted(outside), sorted(warnings)


def apply_changes(changes, sources):
    """file -> its bytes with the changes made."""
    spans, line_numbers = collections.defaultdict(list), collections.defaultdict(set)
    for at, edit in changes.spans.items():
        spans[at.file].append((at.line, at.col, edit))
    for file, line in list(changes.added) + list(changes.removed):
        line_numbers[file].add(line)
    new_text = {file: text.encode() for file, text in changes.created.items()}
    for file in spans.keys() | line_numbers.keys():
        source = sources.get(file)
        data = bytearray(source.data)
        for line, col, edit in sorted(spans[file], key=lambda span: span[:2], reverse=True):
            start = source.offset(line, col)
            data[start:start + len(edit.old.encode())] = (edit.prefix + edit.new).encode()
        if file in line_numbers:
            lines = bytes(data).split(b"\n")
            for line in sorted(line_numbers[file], reverse=True):
                lines[line:line] = [text.encode() for text in changes.added.get((file, line), ())]
                if (file, line) in changes.removed:
                    del lines[line - 1]
            data = b"\n".join(lines)
        new_text[file] = bytes(data)
    return new_text


def find_leftovers(rows, program, area, sources, layout):
    """What a human must look at in the files under --root: old names no build bound (unseen), the names
    of a new module's globals that no build bound outside it (unseen_of_modules), and old names in comments
    and strings (texts)."""
    known = set(program.decls)      # every identifier some build declared or bound, for any of the table's names
    for bound in program.uses.values():
        known.update(at for at, _ in bound)
    rows_named = collections.defaultdict(list)
    for row in rows:
        rows_named[row.name].append(row)
    # A global name anywhere in a comment or string; a member, parameter or local name (often an everyday
    # word) in a comment only as `.name` or `name` in backticks, in a string anywhere.
    patterns = {}
    for name, named in rows_named.items():
        escaped = re.escape(name.encode())
        as_member = re.compile(rb"(\.|`)" + escaped + rb"\b|\b" + escaped + rb"`")
        in_comment = as_member if all(row.owner or row.place for row in named) else word_pattern(name)
        patterns[name.encode()] = {"string": word_pattern(name), "comment": in_comment}

    files = set()
    for root in area.roots:
        files.update(real(p) for p in glob.glob(os.path.join(root, "**", "*.jai"), recursive=True))
    # A row for every local of a name can't tell which of the unbound ones it would have meant: they are counted.
    every = {name for name, named in rows_named.items() if all(row.place and not row.owner for row in named)}
    counted = collections.defaultdict(list)
    holders = collections.defaultdict(set)      # the name of a new module's global -> the new modules that have one
    for id, decl in program.decls.items():
        if decl.scope.is_global and id.file in layout.module_at:
            holders[decl.name].add(layout.module_at[id.file])
    import_names = {line.named.encode() for line in program.imports if line.named}

    folders_beside = {}     # a new module that is passed on -> the folders of the files it shares a module with today

    def needs_name(holder, file, after_import):
        """Would a global of the new module `holder` need the module's name in `file`? Not in the module itself, and
        not outside the module that passes it on. A file no build loads is taken to be outside that one if it
        names an import there, or shares its folder with none of that module's files."""
        if holder is layout.module_at.get(file) or not holder.passed_on:
            return holder is not layout.module_at.get(file)
        of = program.entries.get(file, set())
        if of:
            return bool(of & holder.parents)
        if holder not in folders_beside:
            folders_beside[holder] = {os.path.dirname(beside) for parent in holder.parents
                                      for beside in layout.files_of.get(parent, ())}
        return not after_import and os.path.dirname(file) in folders_beside[holder]

    unseen, unseen_of_modules, texts = [], [], set()
    for file in sorted(f for f in files if area.may_edit(f)):
        source = sources.get(file)
        for line, col, name in source.tokens.idents:
            if (name not in rows_named and name not in holders) or Loc(file, line, col) in known:
                continue
            before = AFTER_A_NAME.search(source.lines[line - 1][:col - 1])
            if name in every:
                counted[name].append(file)
            elif name in rows_named:        # a place is listed once: under its row, if it has one
                unseen.append(f"{file}:{line}:{col}: {name}: {source.line_text(line).strip()}")
            elif (not before.group(2) or before.group(1) in import_names) \
                    and any(needs_name(holder, file, bool(before.group(2))) for holder in holders[name]):
                unseen_of_modules.append(f"{file}:{line}:{col}: {name}: {source.line_text(line).strip()}")
        for line, kind, chunk in source.tokens.texts:
            for word in set(IDENT.findall(chunk)) & patterns.keys():
                if patterns[word][kind].search(chunk):
                    whole_line = source.line_text(line)
                    in_what = "assert" if kind == "string" and re.search(r"\bassert\b", whole_line) else kind
                    texts.add(f"{file}:{line}: {word.decode()} in a {in_what}: {whole_line.strip()}")
    unseen += [f"{name}: {some(len(found), 'place')} in {some(len(set(found)), 'file')}" for name, found in sorted(counted.items())]
    return unseen, unseen_of_modules, sorted(texts)


IMPORT_STATEMENT = re.compile(rb"#import\b[^;]*;")
IMPORT_WITH_PARAMETERS = re.compile(rb'#import\b[^";]*"[^"]*"\s*\(\s*[^)\s]')    # module parameters: the first list
LOAD_STATEMENT = re.compile(rb'#load\s+"([^"]+)"\s*;')
ALONE_ON_LINE = re.compile(rb'\s*(?:(?:else\s+)?#if\b.*?\s|else\s+)?(?:\w+\s*::\s*)?#(?:load|import)\b[^;]*;\s*(?://.*)?')
SCOPE_DIRECTIVE = re.compile(rb"#scope_(file|module|export)\b")
IF_ALONE_ON_LINE = re.compile(rb"\s*#if\s+([^;{}]+?)\s*(?://.*)?")     # its body is the next statement
AFTER_A_NAME = re.compile(rb"(" + IDENT_RE.encode() + rb")?\s*(\.)?\s*$")     # what a name follows: (a name, a dot)
FILE_LEVEL_IF = re.compile(rb"(?:(?:\}\s*)?else\s+)?#if\b")   # at the start of a line: no procedure's body is unindented
BLOCK_IF = re.compile(rb"(\}\s*else\s+)?#if\s+(.+?)\s*\{\s*(?://.*)?")      # a whole line: the #if of a block
BLOCK_ELSE = re.compile(rb"\}\s*else\s*\{\s*(?://.*)?")
CONDITION_OPERAND = re.compile(rb"\s*[!(]*[\w.]+\)*")
CONDITION_OPERATOR = re.compile(rb"\s*(?:==|!=|&&|\|\||<=|>=|<|>)")


def file_level_condition(text):
    """The columns (first, one past the last) of the condition of an #if that starts the line, or (0, 0).
    The condition is names and values with an operator between each two; what follows it is the #if's body."""
    found = FILE_LEVEL_IF.match(text)
    if not found:
        return 0, 0
    end = at = found.end()
    while True:
        operand = CONDITION_OPERAND.match(text, at)
        if not operand:
            break
        end = operand.end()
        operator = CONDITION_OPERATOR.match(text, end)
        if not operator:
            break
        at = operator.end()
    return found.end() + 1, end + 1


class Test(NamedTuple):
    """One #if that a #load or an #import stands under."""
    text: str       # its condition
    line: int       # where that is written
    col: int
    holds: bool     # False for an #if whose `else` branch the directive is in


class Condition(NamedTuple):
    """The #ifs that a #load or an #import stands under: it is compiled when every one comes out as it says."""
    tests: tuple = ()       # none under no #if
    why_not: str = ""       # why the tool can't copy the directive with its condition; "" if it can
    if_line: int = 0        # the line of an #if written above the directive without braces: it goes when the
                            # directive goes. Else 0


def is_code(text):
    return bool(text.strip()) and not text.lstrip().startswith(b"//")


def code_line_above(lines, number, unindented=False):
    """The number of the nearest line above that holds code (and starts at the margin), or 0."""
    return next((n for n in range(number - 1, 0, -1)
                 if is_code(lines[n - 1]) and not (unindented and lines[n - 1][:1].isspace())), 0)


def code_below(lines, number):
    """The text of the nearest line below that holds code, or nothing."""
    return next((text for text in lines[number:] if is_code(text)), b"")


def condition_of(source, line, col):
    """The #ifs that the #load or the #import at line:col stands under."""
    lines = source.lines
    text = lines[line - 1]
    before = NAMES_AN_IMPORT.sub(b"", text[:col - 1])      # `name ::` is the import's, not the condition's
    head = re.fullmatch(rb"\s*(else\b)?\s*(?:#if\s+(.+?)\s*\{?)?\s*", before)
    if not head:
        return Condition(why_not="it stands in an `else` branch" if b"else" in IDENT.findall(before)
                         else "it shares its line with other code")
    tests = [Test(head.group(2).decode(), line, head.start(2) + 1, True)] if head.group(2) else []

    def indent_of(text):
        return len(text) - len(text.lstrip())

    indent = indent_of(text)
    above = code_line_above(lines, line)
    first = line        # of the statement: the directive's line, or that of the #if above it
    if head.group(1):
        # `else` on the directive's own line: above stands `#if A  statement`, or more `else #if`s down from one.
        number, of_else = line, True
        while of_else:
            number = code_line_above(lines, number)
            start, end = file_level_condition(lines[number - 1]) if number else (0, 0)
            if not start or indent or lines[number - 1].startswith(b"}"):
                return Condition(why_not="it stands in an `else` branch whose #if the tool can't read")
            written = lines[number - 1][start - 1:end - 1]
            tests.append(Test(written.strip().decode(), number, start + len(written) - len(written.lstrip()), False))
            of_else = lines[number - 1].startswith(b"else")
    elif above and IF_ALONE_ON_LINE.fullmatch(lines[above - 1]):
        alone = IF_ALONE_ON_LINE.fullmatch(lines[above - 1])
        if tests:
            return Condition(why_not="it stands under more than one #if")
        if re.match(rb"\s*else\b", code_below(lines, line)):
            return Condition(why_not="its #if has an `else` branch")
        tests, first, indent = [Test(alone.group(1).decode(), above, alone.start(1) + 1, True)], above, indent_of(lines[above - 1])
    elif above and re.fullmatch(rb"\s*else\s*(?://.*)?", lines[above - 1]):
        return Condition(why_not="it stands in an `else` branch")
    if not indent:
        return Condition(tuple(tests), "", first if first != line else 0)
    header = next((number for number in range(first - 1, 0, -1)
                   if lines[number - 1].strip() and indent_of(lines[number - 1]) < indent), 0)
    header_text = lines[header - 1] if header else b""
    block, of_else = BLOCK_IF.fullmatch(header_text), bool(BLOCK_ELSE.fullmatch(header_text))
    if (block or of_else) and tests:
        return Condition(why_not="it stands under more than one #if")
    if not block and not of_else:
        return Condition(why_not="it stands under more than one #if" if header_text.lstrip().startswith(b"#if")
                         else "it stands in an `else` branch" if b"else" in IDENT.findall(header_text)
                         else "it stands inside a block that is not an #if")
    # The block's own #if, or the #ifs up to the one its `else` belongs to.
    number = header
    while True:
        if block:
            tests.append(Test(block.group(2).decode(), number, block.start(2) + 1, number == header))
            if not block.group(1):
                return Condition(tuple(tests), "", first if first != line else 0)
        number = code_line_above(lines, number, unindented=True)
        block = BLOCK_IF.fullmatch(lines[number - 1]) if number else None
        if not block:
            return Condition(why_not="it stands in an `else` branch whose #if the tool can't read")


def under_condition(condition, statement):
    return f"#if {condition}  {statement}" if condition else statement


def import_anchor(source, imports, preferred):
    """The line of a file to put a new import after, and the scope there ("export" or "module"): the import
    of one of the `preferred` modules, else the last import, among those alone on an unindented line outside
    #scope_file; with none, the comment at the top. `imports` is line -> the module imported there."""
    scope, alone, scope_at = "export", {}, {}
    for number, text in enumerate(source.lines, 1):
        directive = SCOPE_DIRECTIVE.match(text)
        if directive:
            scope = directive.group(1).decode()
        elif number in imports and scope != "file" and not text[:1].isspace() and ALONE_ON_LINE.fullmatch(text) \
                and not re.match(rb"else\b", code_below(source.lines, number)):
            alone[number], scope_at[number] = imports[number], scope
    for number in sorted(alone):
        if alone[number] in preferred:
            return number, scope_at[number]
    if alone:
        return max(alone), scope_at[max(alone)]
    top = 0
    while top < len(source.lines) and source.lines[top].startswith(b"//"):
        top += 1
    return top, "export"


def scope_above(source, line):
    """The scope a global declared at `line` stands in: "export", "module" or "file"."""
    for text in reversed(source.lines[:line] if source else []):
        directive = SCOPE_DIRECTIVE.match(text)
        if directive:
            return directive.group(1).decode()
    return "export"


def kept_inside(named_imports):
    """Imports with a name, as lines for the first file of a module that something imports without a name: such
    a module hands on the names it declares for export, and two modules' names for a third would then clash."""
    return ["#scope_module"] + named_imports + ["#scope_export"] if named_imports else []


class Layout(NamedTuple):
    """Where --module puts the files the builds load."""
    module_at: dict     # file -> the new module it is in
    files_of: dict      # a program's or module's first file -> its files
    alone: dict         # a new module's file that some build has as a module of its own -> the files of those builds
    both: dict          # ... -> those of them that another build has beside it in the new module's parent


def place_new_modules(new_modules, program, results, draft):
    """Finds each new module's files and the modules they are part of today (its parents), and refuses what
    can't be made."""
    entries, area = program.entries, draft.area
    module_at, files_of = {}, collections.defaultdict(set)
    for file, of in entries.items():
        for entry in of:
            files_of[entry].add(file)
    for new_module in new_modules:
        for file, of in entries.items():
            # A file of the folder may also be a module or a program of its own, where another build starts from it.
            parents = {entry for entry in of if not is_under(entry, [new_module.folder])}
            if parents and is_under(file, [new_module.folder]):
                module_at[file] = new_module
                new_module.parents |= parents
        new_module.files = sorted(file for file, at in module_at.items() if at is new_module)
        if not new_module.files:
            draft.refused.append(f"{new_module}: no build loads a file of {new_module.folder}")
        elif new_module.passed_on and all(program.module_names[parent] == "MAIN" for parent in new_module.parents):
            draft.refused.append(f"{new_module}: --pass-on: only programs load {new_module.folder} today, and a "
                                 f"program has nobody to pass a module on to")
        for parent in sorted(new_module.parents):
            if program.module_names[parent] != "MAIN" and area.may_edit(parent) != area.may_edit(new_module.entry):
                draft.refused.append(f"{new_module}: {new_module.folder} and {parent}, which loads it today, must both "
                                     f"be the run's to edit, or neither: look at --root and --skip")
        for result in results:
            if result.ok and any(file in result.modules for file in new_module.files):
                dirs = (os.path.join(d, new_module.import_string) for d in result.build.import_dirs())
                first = next((d for d in dirs if os.path.isdir(d)), None)
                if not first or real(first) != new_module.folder:
                    draft.refused.append(f'{new_module}: in the build "{result.build.label}", #import '
                                         f'"{new_module.import_string}" would not find {new_module.folder}')

    # A file of a new module that some build has as a module of its own stays one: who reaches it so is left alone.
    alone, both = collections.defaultdict(set), collections.defaultdict(set)
    for result in results:
        for file, new_module in module_at.items():
            entry = result.modules.get(file, ("", ""))[1]
            if entry and is_under(entry, [new_module.folder]):
                alone[file].update(result.modules)
    for result in results:
        for file in alone:
            entry = result.modules.get(file, ("", ""))[1]
            if entry and not is_under(entry, [module_at[file].folder]):
                both[file].update(alone[file] & result.modules.keys())
    return Layout(module_at, dict(files_of), alone, both)


def add_untold_uses(program, layout, sources):
    """Two kinds of name leave no trace in what the compiler hands over. They are found by their text and
    added to the program's uses: a name in the condition of an #if at file level, where no local is in scope,
    so it is a global; and, beside a new module, a constant in arithmetic the compiler worked out
    (`10 + STEP`), plain or after the name of an import."""
    entries, decls, module_at = program.entries, program.decls, layout.module_at
    bound = {at for uses in program.uses.values() for at, _ in uses}
    parents = {parent for new_module in set(module_at.values()) for parent in new_module.parents}
    beside = set(module_at) | {file for parent in parents for file in layout.files_of.get(parent, ())}
    parent_names = {program.module_names[parent] for parent in parents}
    parent_imports = {line for line in program.imports if line.named and line.module in parent_names}
    import_names = {line.named.encode() for line in parent_imports}
    importers = {file for line in parent_imports for entry in entries.get(line.at.file, ())
                 for file in layout.files_of.get(entry, ())}
    wanted = {name.encode() for name, ids in program.by_name.items() if any(decls[id].scope.is_global for id in ids)}
    for file in sorted(entries):
        source = sources.get(file)
        if not source:
            continue
        everywhere = file in beside or file in importers
        if not everywhere and not any(FILE_LEVEL_IF.match(text) and wanted & set(IDENT.findall(text))
                                      for text in source.lines):
            continue
        for line, col, name in source.tokens.idents:
            at, text = Loc(file, line, col), source.lines[line - 1]
            first, end = file_level_condition(text)
            in_condition = first <= col < end
            named = [id for id in program.by_name.get(name, ()) if decls[id].scope.is_global]
            if not named or at in bound or at in decls or not (everywhere or in_condition):
                continue
            before = AFTER_A_NAME.search(text[:col - 1])
            if before.group(2):
                constants = [id for id in named if id.file in module_at and decls[id].kind == "const"]
                if constants and before.group(1) in import_names:
                    program.qualified.add(at)
                    program.uses.setdefault(constants[0], set()).add((at, True))
                    program.untold.add(at)
                continue
            near = [id for id in named if entries.get(id.file, set()) & entries[file]
                    and (in_condition or (decls[id].kind == "const" and file in beside))]
            own = [id for id in near if module_at.get(id.file) is module_at.get(file)]
            found = own or near or (named if in_condition and len(named) == 1 else [])
            if found:
                program.uses.setdefault(found[0], set()).add((at, False))
                program.untold.add(at)


def make_modules(new_modules, layout, program, rename, draft):
    """Plans --module: each new module's own module.jai, the #load lines that leave the modules its files are part
    of today, the new module's name before every use of its globals outside it, and the imports all of that takes.
    Adds the changes to `draft` and gives each new module's globals the new module as their scope."""
    sources, entries = draft.sources, program.entries
    new_module_at, files_of, alone, both = layout
    warnings, clashes, clashes_outside, replaced, named_uses = [], [], [], set(), []

    def clash(message, file):       # as in find_clashes: one in a file the run leaves alone can't break anything
        (clashes if draft.area.may_edit(file) else clashes_outside).append(message)

    named_in = collections.defaultdict(set)     # a program's first file -> the new modules it is to import by name
    plain_in = collections.defaultdict(set)     # ... and the new modules it is to import without one
    needs = collections.defaultdict(dict)       # new module -> what its files name of other modules: name -> import string
    plain_new_modules = collections.defaultdict(set)    # new module -> the new modules it needs without a name
    plain_parents = collections.defaultdict(set)        # ... and the import strings of its parents that it needs so
    same_imports = collections.defaultdict(set)         # ... and the imports with a name, of the modules it leaves, that
                                                        # its files name: the declaration ids
    outside = collections.defaultdict(list)     # (new module, declaration id, its parent's name) -> where it uses it
    between = collections.defaultdict(lambda: collections.defaultdict(list))    # (new module, another it names) ->
                                                                                # declaration id -> where it uses it
    through_using = collections.defaultdict(list)   # (new module, declaration id) -> where it is used outside the
                                                    # module that passes the new module on: left as it is
    rewritten = collections.Counter()           # new module -> its uses outside it that get its name
    with_operators = set()                      # the new modules that declare an operator
    parent_names = {program.module_names[parent] for new_module in new_modules for parent in new_module.parents}
    untold_use = {at: id for id, uses in program.uses.items() for at, _ in uses if at in program.untold}
    unloaded = {real(p) for new_module in new_modules
                for p in glob.glob(os.path.join(new_module.folder, "**", "*.jai"), recursive=True)} - entries.keys()
    warnings.extend(f"no build loads {file}: the tool knows nothing of it"
                    for file in sorted(unloaded) if draft.area.may_edit(file))

    def passes_on(entry, new_module):
        """Does the module that starts at `entry` pass `new_module` on (--pass-on)? Its `using` then brings the new
        module's exported names, operators and for_expansions into its own files and on to whoever imports it."""
        return bool(new_module) and new_module.passed_on and entry in new_module.parents \
            and program.module_names[entry] != "MAIN"

    def passers(new_module):
        """The modules that pass `new_module` on, by name, for a message."""
        return " and ".join(sorted(program.module_names[parent] for parent in new_module.parents if passes_on(parent, new_module)))

    def beside(new_module):
        return [other for other in new_modules if other is not new_module and other.parents & new_module.parents]

    def module_named(user, id, at):
        """The module that a file of `user` (a new module; None: a file that stays where it is) names before the
        global `id`, used at `at`, once the move is made: (the module's name there, what imports it, the first file
        of the module `user` leaves if it is that one, else ""). None if the global's name stands alone there."""
        decl, holder = program.decls[id], new_module_at.get(id.file)
        if holder is user:
            return None
        if holder:
            return holder.name, holder.import_string, ""
        shared = entries.get(id.file, set()) & user.parents
        if not shared:
            return None         # a global of some other module: an import brings it in, as before
        if decl.kind == "import":
            # `clock.now()`, where the module it leaves has `clock :: #import`: the new module imports the same
            # by the same name, and the use stands as it is.
            same_imports[user].add(id)
            replaced.add(at)
            return None
        parent = min(shared)
        import_string = program.module_names[parent]
        if import_string == "MAIN":
            outside[(user, id, parent)].append(at)
            return None
        return os.path.basename(import_string), import_string, parent

    def note_named(user, users, id, at, module):
        """A module's name goes before the global `id` at `at`, in a file of `user` or of the programs and modules
        `users`: what that asks of the imports."""
        qualifier, import_string, parent = module
        holder = new_module_at.get(id.file)
        if user:
            needs[user][qualifier] = import_string
            if parent:
                outside[(user, id, parent)].append(at)
            elif holder:
                between[(user, holder)][id].append(at)
        else:
            for entry in users:
                named_in[entry].add(holder)
        if holder:
            rewritten[holder] += 1

    def condition_as_written(condition, file, into):
        """The text of the condition a directive stands under in `file`, for the first file of `into` (a new module,
        or the first file of a module that stays): each global in it named as it is reached from there, and an
        #if whose `else` branch the directive is in turned round."""
        user, users = (into, set()) if isinstance(into, NewModule) else (None, {into})
        written = []
        for test in sorted(condition.tests, key=lambda test: (test.line, test.col)):
            text, at_end = "", 0
            for found in re.finditer(IDENT_RE, test.text):
                at = Loc(file, test.line, test.col + found.start())
                id = untold_use.get(at)
                if id is None:
                    continue
                module = module_named(user, id, at)
                text += test.text[at_end:found.start()] + (module[0] + "." if module else "") \
                    + (rename[id].new_name if id in rename else found.group())
                at_end = found.end()
                if module:
                    note_named(user, users, id, at, module)
            text += test.text[at_end:]
            written.append(f"!({text})" if not test.holds else f"({text})" if len(condition.tests) > 1 else text)
        return " && ".join(written)

    def name_use(at, dot, id):
        """Makes the use at `at` of the global `id` right for after the move: it gets the name of the module the
        global is then in, if that is not the module `at` is in."""
        written_in = draft.file_written_in(at)      # the #insert's file, for a use in generated code
        decl, holder, user = program.decls[id], new_module_at.get(id.file), new_module_at.get(written_in)
        source = sources.get(at.file)
        backticked = bool(source) and source.lines[at.line - 1][at.col - 2:at.col - 1] == b"`"
        if user is holder:
            # The module that passes a new module on, and whoever imports that one without a name, keep the name.
            lost_in = beside(holder) if holder and holder.passed_on else [holder]
            if holder and lost_in and backticked and draft.area.may_edit(at.file):
                where = "in " + " and ".join(map(str, lost_in)) if holder.passed_on else f"outside {holder}"
                warnings.append(f"{at}: `{decl.name} stands in a macro and is looked up where the macro is called; "
                                f"{where} that name is no longer in scope")
            return
        if at.file in alone.get(id.file, ()):
            if at.file in both[id.file]:
                draft.problems.append(f"{holder}: {at}: {decl.name} is reached here both in {id.file} as a module of "
                                      f"its own and as part of the new module; not edited")
            return
        users = entries.get(written_in, set())
        if holder and holder.passed_on and not (user.parents if user else users) & holder.parents:
            through_using[(holder, id)].append(at)
            return
        module = module_named(user, id, at)
        if not module:
            return
        qualifier, import_string, _ = module
        row = holder or user
        if written_in != at.file:
            draft.spot(at, decl.name, "use", row)       # noted: the code that writes the text must give the name
            return
        if source and decl.name == "for_expansion" and not source.has_name(at.line, at.col, decl.name):
            if user and holder:
                plain_new_modules[user].add(holder)
            elif user:
                plain_parents[user].add(import_string)
            plain_users = [] if user else [entry for entry in users if not passes_on(entry, holder)]
            for entry in plain_users:
                plain_in[entry].add(holder)
            if (user or plain_users) and draft.changes(at.file) is draft.mine:
                warnings.append(f'{at}: this `for` runs the for_expansion of {holder or import_string}, which must be in '
                                f'scope without a name: "{import_string}" is imported that way too, where this file '
                                f"is compiled")
            return
        if backticked and not user and users and all(passes_on(entry, holder) for entry in users):
            return      # looked up where the macro is called: there the `using` has the bare name in scope, as before
        if holder and not user and not dot and not users & holder.parents:
            for entry in users:     # reached through an import without a name: the new module's is one more
                plain_in[entry].add(holder)
            return
        into = draft.spot(at, decl.name, "use", row)
        if into is None:
            return
        if dot:
            before = re.search(rb"(" + IDENT_RE.encode() + rb")\s*\.\s*$", source.lines[at.line - 1][:at.col - 1])
            if not before or at not in program.qualified:
                if into is draft.mine:
                    draft.problems.append(f"{row}: {at}: {decl.name} is reached through a dot, but not after the name of "
                                          f"an import on its line; not edited: {source.line_text(at.line).strip()}")
                return
            if before.group(1).decode() != qualifier:
                where = Loc(at.file, at.line, before.start(1) + 1)
                into.spans[where] = Edit(before.group(1).decode(), qualifier, row)
                replaced.add(where)
        else:
            edit = into.spans.get(at, Edit(decl.name, decl.name, row))
            into.spans[at] = edit._replace(prefix=qualifier + ".")
        named_uses.append((at, qualifier, row))
        note_named(user, users, id, at, module)
        if backticked:
            clash(f"{row}: `{decl.name} at {at} stands in a macro and is looked up where the macro is called: as "
                  f"`{qualifier}.{decl.name} it works only in a caller that has the name {qualifier}", at.file)
        if at in program.untold and into is draft.mine:
            draft.untold[at] = f"{qualifier}.{rename[id].new_name if id in rename else decl.name}"

    for id, decl in list(program.decls.items()):
        if not decl.scope.is_global:
            continue
        holder = new_module_at.get(id.file)
        if holder:
            program.decls[id] = decl._replace(scope=Scope("M", "FILE:" + holder.entry, ()))
            if not re.fullmatch(IDENT_RE, decl.name):
                with_operators.add(holder)
                who = "the new modules beside it import" if holder.passed_on \
                    else "whatever imports the module it leaves that way imports"
                if draft.area.may_edit(id.file) and (beside(holder) or not holder.passed_on):
                    warnings.append(f"{holder}: operator {decl.name} at {id.file}:{id.line} is found only through an import "
                                    f"without a name, and the tool can't see where it is used: {who} "
                                    f'"{holder.import_string}" so too')
        elif not re.fullmatch(IDENT_RE, decl.name):
            for new_module in new_modules:      # an operator the new module leaves behind: its files may use it
                for shared in entries.get(id.file, set()) & new_module.parents:
                    if program.module_names[shared] != "MAIN":
                        plain_parents[new_module].add(program.module_names[shared])
        for at, dot in sorted(program.uses.get(id, ())):
            name_use(at, dot, id)
    for new_module in new_modules:
        for parent in new_module.parents:
            if passes_on(parent, new_module):
                named_in[parent].add(new_module)

    # A `using` passes on what a module declares for export. An import with a name reaches #scope_module names too.
    for (new_module, id), places in through_using.items():
        scope = scope_above(sources.get(id.file), id.line)
        if scope != "export":
            decl, first = program.decls[id], min(places)
            clash(f"{new_module}: {decl.name} ({decl.kind}, {id.file}:{id.line}) stands under #scope_{scope}, which "
                  f"{passers(new_module)} would not pass on: it is used outside {passers(new_module)} in "
                  f"{some(len(places), 'place')}, first {first}", first.file)

    def has_plain_import(module):
        return any(not line.named and line.module == module for line in program.imports)

    def has_import(entry, new_module, named):
        return any(line.at.file == entry and line.module == new_module.import_string and bool(line.named) == named
                   for line in program.imports)

    # A new module's name must mean the new module wherever it is written.
    _, hiders_named = find_hiders(program)
    hidden = collections.defaultdict(list)
    for at, qualifier, row in named_uses:
        for hider in hiders_named.get(qualifier, ()):
            if hider.decl not in rename and (hider.hides(at) or hider.is_declared_below(at)):
                hidden[(row, qualifier, hider)].append(at)
    for (row, qualifier, hider), places in hidden.items():
        clash(f"{row}: the {hider.what} {program.decls[hider.decl].name} at {hider.at.file}:{hider.at.line} "
              f"would hide the module name {qualifier} in {some(len(places), 'place')}, first {min(places)}", hider.at.file)
    for entry, named in named_in.items():
        for new_module in named:
            for id in () if has_import(entry, new_module, True) else program.by_name.get(new_module.name, ()):
                decl = program.decls[id]
                if not decl.scope.is_global:
                    continue
                if entry in entries.get(id.file, ()):
                    clash(f"{new_module}: {new_module.name} is already declared at {id.file}:{id.line} "
                          f"({decl.kind}), where {entry} would import the new module by that name", entry)
                    continue
                # A global of another module. A program can't have a name of its own beside it, if it imports that
                # module without a name. A module can, and the name then means the module's own.
                plain = {line.module for line in program.imports if not line.named and line.at.file in files_of[entry]}
                declared_in = sorted({program.module_names[other] for other in entries.get(id.file, ())} & plain)
                taken = sorted(at for at, dot in program.uses.get(id, ()) if not dot and at.file in files_of[entry])
                if declared_in and program.module_names.get(entry) == "MAIN":
                    clash(f"{new_module}: {declared_in[0]} declares {new_module.name} ({decl.kind}, {id.file}:{id.line}), and "
                          f"{entry} imports {declared_in[0]} without a name: it can't import the new module by that name too",
                          entry)
                elif taken:
                    clash(f"{new_module}: {new_module.name} is the {decl.kind} declared at {id.file}:{id.line} in "
                          f"{some(len(taken), 'place')}, first {taken[0]}; there it would mean the new module, which "
                          f"{entry} would import by that name", entry)

    def statement(line, into, name=""):
        """An import the builds compiled, as text for the first file of `into` (see condition_as_written), and a
        warning if it may be wrong there. `name`: what an import with a name is called there."""
        source = sources.get(line.at.file)
        found = IMPORT_STATEMENT.match(source.lines[line.at.line - 1], line.at.col - 1)
        text = found.group().decode() if found else f'#import "{line.module}";'
        if name:
            text = f"{name} :: {text}"
        condition = condition_of(source, line.at.line, line.at.col)
        if condition.why_not:
            return text, f"the #import at {line.at.file}:{line.at.line} is copied without a condition: {condition.why_not}"
        return under_condition(condition_as_written(condition, line.at.file, into), text), ""

    def missing_imports(files, donors, who):
        """The imports without a name that `files` use and none of them has: the text of each, copied from `donors`."""
        used = set().union(*(program.plain.get(file, ()) for file in files))
        own = {line.module for line in program.imports if not line.named and line.at.file in files}
        given = sorted((line for line in program.imports if not line.named and line.at.file in donors),
                       key=lambda line: (line.at.file not in entries.get(line.at.file, ()), line.at))
        wanted = used - own - {new_module.import_string for new_module in new_modules}
        in_their_order = [line.module for line in given if line.module in wanted]
        texts = []
        for module in list(dict.fromkeys(in_their_order)) + sorted(wanted - set(in_their_order)):
            line = next((line for line in given if line.module == module), None)
            text, warning = statement(line, who) if line else (f'#import "{module}";', f"no file beside them imports {module} without a name")
            if warning:
                warnings.append(f"{who}: {warning}")
            if text not in texts:
                texts.append(text)
        return texts

    all_new_module_files = set(new_module_at)
    added = collections.defaultdict(list)       # a program's first file -> the import lines it gets
    for new_module in new_modules:
        beside = set().union(*(files_of[parent] for parent in new_module.parents)) - set(new_module.files)
        loads, loads_in, lines_of = [], collections.defaultdict(set), collections.defaultdict(set)
        for file in sorted(beside, key=lambda file: (file not in new_module.parents, file)):
            source = sources.get(file)
            for number, text in enumerate(source.lines if source else (), 1):
                for found in LOAD_STATEMENT.finditer(text):
                    target = real(os.path.join(os.path.dirname(file), found.group(1).decode()))
                    if b"//" in text[:found.start()] or not is_under(target, [new_module.folder]):
                        continue
                    condition = condition_of(source, number, found.start() + 1)
                    why_not = condition.why_not
                    if not why_not and not ALONE_ON_LINE.fullmatch(text):
                        why_not = "it shares its line with other code"
                    if not why_not and b"#if" in text[:found.start()] and re.match(rb"\s*else\b", code_below(source.lines, number)):
                        why_not = "its #if has an `else` branch"
                    if why_not:
                        draft.refused.append(f"{new_module}: the tool can't move the #load at {file}:{number}: {why_not}. "
                                             f"Give it a line of its own, under one #if at most")
                        continue
                    leaving = {(file, number)} | ({(file, condition.if_line)} if condition.if_line else set())
                    draft.changes(file).removed.update(leaving)
                    load = under_condition(condition_as_written(condition, file, new_module),
                                           f'#load "{os.path.relpath(target, new_module.folder)}";')
                    loads += [load] * (load not in loads)
                    lines_of[load] |= leaving
                    for parent in entries[file] & new_module.parents:
                        loads_in[parent].add(load)
        for parent in sorted(new_module.parents):
            if loads_in[parent] != set(loads):
                warnings.append(f"{new_module}: {parent} loads only part of what the new module's module.jai loads: "
                                + (", ".join(sorted(loads_in[parent])) or "nothing with a #load of its own"))
        imports = missing_imports(set(new_module.files), beside, new_module)
        plain_new_modules[new_module] |= {other for other in with_operators if other is not new_module and other.parents & new_module.parents}
        imports += [f'#import "{other.import_string}";' for other in new_modules if other in plain_new_modules[new_module]]
        imports += [f'#import "{string}";' for string in sorted(plain_parents[new_module])]
        with_names = []
        for id in sorted(same_imports[new_module]):
            line = next((line for line in program.imports if line.named and (line.at.file, line.at.line) == (id.file, id.line)), None)
            if not line:
                draft.problems.append(f"{new_module}: the tool can't copy the import {program.decls[id].name} at "
                                      f"{id.file}:{id.line}, which the new module's files name")
                continue
            text, warning = statement(line, new_module, rename[id].new_name if id in rename else program.decls[id].name)
            if warning:
                warnings.append(f"{new_module}: {warning}")
            with_names += [text] * (text not in with_names)
        with_names += [f'{name} :: #import "{string}";' for name, string in sorted(needs[new_module].items(), key=lambda need: need[1])]
        # A `using` hands on what the new module declares for export, as an import without a name does. Imports with
        # a name that must not be handed on come last, so that the file needs one scope line and no more.
        to_be_plain = new_module in with_operators or new_module.passed_on \
            or any(new_module in plain for plain in itertools.chain(plain_in.values(), plain_new_modules.values()))
        last = ["#scope_module"] + with_names if with_names and (to_be_plain or has_plain_import(new_module.import_string)) else []
        parts = [part for part in (imports + ([] if last else with_names), loads, last) if part]
        lines = [line for part in parts for line in [""] + part][1:]
        draft.changes(new_module.entry).created[new_module.entry] = "\n".join(lines) + "\n"
        for number, text in enumerate(lines, 1):
            for file, line in lines_of.get(text, ()):
                draft.changes(file).carried[(file, line)] = (new_module.entry, number)
    for parent in sorted({parent for new_module in new_modules for parent in new_module.parents}):
        rest = files_of[parent] - all_new_module_files
        leaving = {file for file in files_of[parent] & all_new_module_files}
        added[parent] += missing_imports(rest, leaving, parent)
    for new_module in with_operators:
        was_in = {program.module_names[parent] for parent in new_module.parents}
        for entry in new_module.parents | {entry for line in program.imports if not line.named and line.module in was_in
                                   for entry in entries.get(line.at.file, ())}:
            # A module that is passed on is in scope without a name wherever the module it leaves was, but for a
            # program that loads its files itself.
            loads_it = entry in new_module.parents and program.module_names[entry] == "MAIN"
            if entry not in new_module_at and (loads_it or not new_module.passed_on):
                plain_in[entry].add(new_module)
    named, passed = collections.defaultdict(list), collections.defaultdict(list)
    for new_module in new_modules:
        for entry in sorted(named_in.keys() | plain_in.keys()):
            if passes_on(entry, new_module):
                passed[entry].append(new_module)
            elif new_module in named_in[entry] and not has_import(entry, new_module, True):
                named[entry].append(f'{new_module.name} :: #import "{new_module.import_string}";')
            if new_module in plain_in[entry] and not has_import(entry, new_module, False):
                added[entry].append(f'#import "{new_module.import_string}";')
    for entry in sorted(added.keys() | named.keys() | passed.keys()):
        source = sources.get(entry)
        if source and (added[entry] or named[entry] or passed[entry]):
            imports = {line.at.line: line.module for line in program.imports if line.at.file == entry}
            line, scope = import_anchor(source, imports, parent_names)
            module = program.module_names.get(entry, "MAIN")
            # A module hands on what it declares for export to whoever imports it without a name. A file whose own
            # imports with a name stand so already gets one more of them; another keeps the new name to itself.
            after_named = any(other.named and other.at.file == entry and other.at.line == line for other in program.imports)
            handed_on = module != "MAIN" and scope == "export" and has_plain_import(module) and not after_named
            # The `using` that passes a new module on must stand in the export scope; its import need not.
            imported = [f'{new_module.name} :: #import "{new_module.import_string}";' for new_module in passed[entry]]
            usings = [f"using {new_module.name};" for new_module in passed[entry]]
            if handed_on:
                lines = kept_inside(named[entry] + imported) + usings
            elif scope == "module" and usings:
                lines = named[entry] + imported + ["#scope_export"] + usings + ["#scope_module"]
            else:
                lines = named[entry] + [f"{text}  {using}" for text, using in zip(imported, usings)]
                plain_importers = {importer for other in program.imports if not other.named and other.module == module
                                   for importer in entries.get(other.at.file, ()) if program.module_names[importer] == "MAIN"}
                for new_module in passed[entry]:
                    for id in program.by_name.get(new_module.name, ()):
                        for importer in sorted(plain_importers & entries.get(id.file, set())):
                            if program.decls[id].scope.is_global:
                                clash(f"{new_module}: {importer} imports {module} without a name, so it gets the name "
                                      f"{new_module.name} from it, and it declares {new_module.name} itself at "
                                      f"{id.file}:{id.line}", importer)
            draft.changes(entry).added[(entry, line)] += added[entry] + lines

    # A new module that names something of the module it leaves must import that module, and can't give it
    # module parameters. A program that does give them would then run on two of that module, each with its own
    # globals. A program parameter is the whole program's: every import of the module has it.
    def gives_parameters(line):
        source = sources.get(line.at.file)
        return bool(source) and line.at.line <= len(source.lines) \
            and bool(IMPORT_WITH_PARAMETERS.match(source.lines[line.at.line - 1], line.at.col - 1))

    def parameters_of(file):
        """The parameters a module.jai declares, each with its line."""
        source = sources.get(file)
        text = source.data.decode("utf-8", "replace") if source else ""
        return [(parameter, text.count("\n", 0, parameter.start) + 1) for parameter in module_parameters(text)]

    names_outside = []
    for new_module in new_modules:
        mine = sorted((item for item in outside.items() if item[0][0] is new_module), key=lambda item: item[0][1:][::-1])
        used = {parent for (_, _, parent), _ in mine} | {parent for parent in new_module.parents
                                                         if program.module_names[parent] in plain_parents[new_module]}
        refusals = len(draft.refused)
        for parent in sorted(used):
            name = program.module_names[parent]
            if name == "MAIN":
                draft.refused.append(f"{new_module} can't be made: its files use names of the program {parent}, and a "
                                     f"module can't import a program. The names are listed below")
            elif any(not parameter.of_program for parameter, _ in parameters_of(parent)):
                given = [f"{at.file}:{at.line} imports {name} with parameters"
                         for at in sorted(line.at for line in program.imports if line.module == name and gives_parameters(line))]
                given += [f'the build "{build.label}" gives {name} a parameter' for build in draft.builds
                          if name in build.with_module_parameters]
                if given:
                    draft.refused.append(
                        f"{new_module} can't be made: its files use names of {name}, so it would import {name} without "
                        f"parameters, and {given[0]}: that program would get two {name}s, each with its own globals. "
                        f"The names are listed below; move them first")
                elif draft.changes(new_module.entry) is draft.mine:
                    warnings.append(f"{new_module} imports {name} without parameters, and {name} has module parameters: "
                                    f"a program that gives {name} parameters would get two {name}s")
        if len(draft.refused) == refusals and draft.changes(new_module.entry) is not draft.mine:
            continue        # the new module is not this run's to change: its own run lists them
        for (_, id, parent), places in mine:
            decl, first = program.decls[id], min(places)
            kind = next((("program" if parameter.of_program else "module") + " parameter"
                         for parameter, line in parameters_of(id.file) if (parameter.name, line) == (decl.name, id.line)), decl.kind)
            names_outside.append(f"{new_module.name} uses {decl.name} ({kind}, "
                                 f"{id.file}:{id.line}) in {some(len(places), 'place')}, first {first.file}:{first.line}")
    # Two new modules that name each other import each other. The one that names fewer of the other's is listed.
    each_other = []
    for (user, holder), ids in sorted(between.items(), key=lambda item: (item[0][0].name, item[0][1].name)):
        back = between.get((holder, user), ())
        if not back or (len(ids), user.name) > (len(back), holder.name) or draft.changes(user.entry) is not draft.mine:
            continue
        for id, places in sorted(ids.items(), key=lambda item: item[0][::-1]):
            decl, first = program.decls[id], min(places)
            each_other.append(f"{user.name} uses {decl.name} of {holder.name} ({decl.kind}, {id.file}:{id.line}) in "
                              f"{some(len(places), 'place')}, first {first.file}:{first.line}")
    summary = []
    for new_module in new_modules:
        declared = sum(1 for id, decl in program.decls.items() if decl.scope.is_global and new_module_at.get(id.file) is new_module)
        importers = sum(1 for entry in named_in.keys() | plain_in.keys() if new_module in named_in[entry] | plain_in[entry])
        left = sum(len(places) for (holder, _), places in through_using.items() if holder is new_module)
        summary.append(f'{new_module.name} = "{new_module.import_string}" ({new_module.folder}): '
                       f"{some(len(new_module.files), 'file')}, {some(declared, 'global')}; `{new_module.name}.` goes before "
                       f"{some(rewritten[new_module], 'use')} outside it; imported from "
                       + ("1 program or module" if importers == 1 else f"{importers} programs and modules")
                       + (f"; {passers(new_module)} passes it on, and {some(left, 'use')} outside {passers(new_module)} "
                          f"{'stays as it is' if left == 1 else 'stay as they are'}" if passers(new_module) else ""))
    plain_in_new = {new_module.entry: {module for file in new_module.files for module in program.plain.get(file, ())}
                    | {other.import_string for other in plain_new_modules[new_module]} | plain_parents[new_module]
                    for new_module in new_modules}
    return Move(summary, names_outside, each_other, replaced, {at for at, _, _ in named_uses},
                {entry: {new_module.import_string for new_module in plain} for entry, plain in plain_in.items()},
                plain_in_new, {entry: {new_module.import_string for new_module in new} for entry, new in passed.items() if new},
                sorted(set(clashes)), sorted(set(clashes_outside)), warnings)


def make_plan(rows, new_modules, results, area, sources, tmp):
    builds = [result.build for result in results]
    program = merge(results)
    rename, why_none = match_rows(rows, program, area)
    draft = Draft(area, builds, sources, tmp)
    layout = place_new_modules(new_modules, program, results, draft)
    add_untold_uses(program, layout, sources)
    kept_symbols = make_edits(rename, program, draft)
    move = Move([], [], [], set(), set(), {}, {}, {}, [], [], [])
    if new_modules and not draft.refused:
        move = make_modules(new_modules, layout, program, rename, draft)
    clashes, clashes_outside, warnings = find_clashes(rename, program, area, layout, move)
    unseen, unseen_of_modules, texts = find_leftovers(rows, program, area, sources, layout)
    for at in program.untold:
        if at in draft.mine.spans:
            draft.untold.setdefault(at, draft.mine.spans[at].new)
    untold = [f"{at}: {text}" for at, text in sorted(draft.untold.items())]
    return Plan(program, rename, draft.mine, draft.elsewhere, apply_changes(draft.mine, sources), draft.problems,
                list(dict.fromkeys(draft.refused)), untold, sorted(draft.generated), dict(draft.outside), clashes + move.clashes,
                clashes_outside + move.clashes_outside, warnings + kept_symbols + move.warnings, why_none, unseen,
                unseen_of_modules, texts, move)


# ---------------------------------------------------------------- verify

class Check(NamedTuple):
    """Whether the changed program still compiles and means the same."""
    ran: bool
    verdict: str        # one line for the report
    failures: list      # if it ran: what is wrong; none if nothing is


def make_mirror(mirror, files, new_text):
    """Makes, at `mirror`, a file tree that looks like the real one with the changes made: a path P is there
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
    created = collections.defaultdict(list)     # folder -> the files of new_text that aren't there yet
    for file in new_text:
        if not os.path.exists(file):
            created[os.path.dirname(file)].append(file)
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
        for file in created.get(real(folder), ()):
            with open(os.path.join(mirror + folder, os.path.basename(file)), "wb") as f:
                f.write(new_text[file])


INSERTED_FROM = re.compile(rb"// #insert text\. Generated from (.*):(\d+)\.\s*")


@functools.lru_cache(maxsize=None)
def inserted_texts(path):
    """Of a file the compiler wrote a build's #insert-generated code in: the line each inserted text starts
    at, and the file and line its #insert stands at. The compiler heads each text with three comment lines,
    the middle one naming the #insert."""
    starts, inserts = [], []
    try:
        with open(path, "rb") as f:
            lines = f.read().split(b"\n")
    except OSError:
        return starts, inserts
    for number, line in enumerate(lines, 1):
        found = INSERTED_FROM.fullmatch(line)
        if found:
            starts.append(number + 2)
            inserts.append((found.group(1).decode("utf-8", "replace"), int(found.group(2))))
    return starts, inserts


def verify(results, plan, sources, session):
    """Compiles the changed program and checks that each identifier binds to the same declaration as
    before, at the place the changes move it to and with the declaration's new name. It compiles a mirror
    of the file tree, so no real file changes, and there the change is whole: what the run leaves alone
    outside --root is changed too."""
    compiled = [result for result in results if result.ok]
    if not compiled:
        return Check(False, "verify: not done: no build compiles", [])
    if not plan.mine:
        return Check(False, "verify: not done: nothing to rename", [])
    changes = plan.mine.with_those_of(plan.elsewhere)
    new_text = apply_changes(changes, sources)
    loaded = {file for result in compiled for file in result.files + list(result.build.shims.values())}
    mirror = os.path.join(session.tmp, "mirror")
    make_mirror(mirror, [file for file in loaded if not is_under(file, [session.tmp])], new_text)
    builds = [result.build.in_mirror(mirror) for result in compiled]
    for build in builds:
        build.make_shims(session.tmp, session.new_modules)
    after = compile_all(builds, Sources(new_text), session)

    moved = Moved(changes)

    # What the changes write themselves is new: nothing there was bound before.
    new_lines = set()
    for (file, line), texts in changes.added.items():
        first = moved.line(file, line) + ((file, line) not in changes.removed)
        new_lines.update((file, first + i) for i in range(len(texts)))

    def is_new(at):
        return at.file in changes.created or (at.file, at.line) in new_lines

    def place(result, at, before):
        """Where `at` is once the changes are made; `before`: it is a place of the program as it is now.
        A place in #insert-generated code is named by its #insert and the line in that insert's text: the
        compiler writes the texts out in an order that differs from one compilation to the next, and
        several texts of one #insert (a polymorph's) count as one."""
        if not is_under(at.file, [result.generated]):
            return moved.place(at) if before else at
        starts, inserts = inserted_texts(at.file)
        index = bisect.bisect_right(starts, at.line) - 1
        if index < 0:
            return at._replace(file=os.path.relpath(at.file, result.generated))
        file, line = inserts[index]
        insert = place(result, Loc(result.build.real_path(file), line, 0), before)
        return Loc(f"{insert.file}:{insert.line}: the code inserted here", at.line - starts[index] + 1, at.col)

    numbers = {}        # a binding (where, the declaration, its name) -> its number; sets of numbers compare fast
    new_name = {id: row.new_name for id, row in plan.rename.items()}

    def bindings(result, known, binding_of):
        """The numbers of the build's bindings. `known` holds those of the records the builds share."""
        name = {decl.id: decl.name for decl in result.decls}
        found = set()
        for use in result.uses:
            number = known.get(id(use), -1)
            if number == -1:
                binding = binding_of(result, use, name[use.decl])
                number = known[id(use)] = numbers.setdefault(binding, len(numbers)) if binding else None
            if number is not None:
                found.add(number)
        return found

    def binding_before(result, use, name):
        if use.at in plan.move.replaced:
            return None
        return place(result, use.at, True), place(result, use.decl, True), new_name.get(use.decl, name)

    def binding_after(result, use, name):
        if is_new(use.at) or is_new(use.decl):
            return None
        return place(result, use.at, False), place(result, use.decl, False), name

    stopped, changed, checked = collections.defaultdict(list), set(), 0     # stopped: an error -> the builds it stopped
    known_before, known_after = {}, {}
    for was, now in zip(compiled, after):
        want = bindings(was, known_before, binding_before)
        checked += len(want)
        if not now.ok:
            stopped[first_error(now)].append(was.build.label)
            continue
        changed.update((number in want, number) for number in want ^ bindings(now, known_after, binding_after))
    made = "the changes" if session.new_modules else "the rename"
    if plan.elsewhere:
        made += " (made outside --root too, for this check)"
    if not stopped and not changed:
        return Check(True, f"verify: {some(len(compiled), 'build')} compiled with {made}; every name still means what "
                           f"it meant ({some(checked, 'use')} checked)", [])
    broken = [f"{labels[0]}: {error}" + (f" (the same in {some(len(labels) - 1, 'more build')})" if len(labels) > 1 else "")
              for error, labels in stopped.items()]
    all_bindings = list(numbers)
    described = sorted(f"{'no longer' if wanted else 'now'} {at}: {name} declared at {decl}"
                       for wanted, (at, decl, name) in ((wanted, all_bindings[number]) for wanted, number in changed))
    shown = described[:40]
    more = [f"... and {len(described) - len(shown)} more"] if len(described) > len(shown) else []
    return Check(True, f"verify: FAILED: with {made}, {some(sum(map(len, stopped.values())), 'build')} did not compile "
                       f"and {some(len(described), 'name')} changed meaning", broken + shown + more)


# ---------------------------------------------------------------- report and write

def some(count, what):
    return f"{count} {what}" + "s" * (count != 1)


def report(args, rows, skipped, results, plan, check, sources, compile_seconds, total_seconds, writes):
    """Prints the report and the diff, or writes them to their files. `writes`: the run goes on to write the
    files, so the report names every place as it is after that."""
    moved = Moved(plan.mine if writes else Changes())
    decls_of = collections.defaultdict(list)
    for id, row in plan.rename.items():
        decls_of[row].append(id)
    n_inferred = sum(1 for at in plan.mine.spans if at in plan.program.inferred)
    asked = ([f"{some(len(rows), 'row')} for {some(len(plan.rename), 'declaration')}"] if rows else []) \
        + ([some(len(plan.move.summary), "new module")] if plan.move.summary else [])
    summary = f"jai-rename: {some(len(results), 'build')} compiled in {compile_seconds:.1f}s ({total_seconds:.1f}s in all). "
    if plan.refused:
        summary += "Refused: nothing changes."
    else:
        summary += (f"{', '.join(asked) or 'Nothing to do'}: {some(len(plan.new_text), 'file')} would change "
                    f"({some(len(plan.mine.spans), 'name')}).")
    if n_inferred and not plan.refused:
        summary += f" {some(n_inferred, 'name')} in a literal inside a literal, which the tool worked out itself."
    sections = [
        ("REFUSED: the run can't do this, and writes nothing", plan.refused),
        ("VERIFY FAILED (blocks --write)", check.failures),
        ("CLASHES (block --write)" if not check.ran else "clashes: the likely cause of the failed verify"
         if check.failures else "clashes found without compiling (verify passed, so they don't block)", plan.clashes),
        ("clashes outside --root (not edited, not blocking)", plan.clashes_outside),
        ("problems (places not edited)", plan.problems),
        ("new modules", plan.move.summary),
        ("names a new module uses from the module it leaves (it must import that module: move the names, or the "
         "code that uses them, when you can)", plan.move.outside),
        ("new modules that import each other (the names of the one that uses fewer)", plan.move.each_other),
        ("rows that rename nothing", [f"line {row.line_no}: {row}: {why}" for row, why in plan.why_none.items()]),
        ("rows naming several declarations (overloads, or one per #if branch), all renamed",
         [f"{row}: " + ", ".join(f"{os.path.basename(id.file)}:{moved.line(id.file, id.line)}" for id in sorted(decls_of[row]))
          for row in rows if len(decls_of[row]) > 1 and (row.owner or not row.place)]),    # `{name}` asks for every one
        ("warnings", plan.warnings),
        ("names the compiler tells nothing of (in an #if at file level, or a constant in a sum it worked out): "
         "found by their text, not checked by verify", plan.untold),
        ("uses inside #insert-generated code (fix the generator by hand)", plan.generated),
        ("old names in code no build compiled (#if-ed out, an uncalled polymorph), or another thing of that name: "
         "check by hand", plan.unseen),
        ("names of a new module in code no build compiled (left as they are: check by hand)", plan.unseen_of_modules),
        ("old names in comments and strings (never edited)", plan.texts),
        ("table rows skipped", [f"line {n}: {line} ({why})" for n, line, why in skipped]),
        ("uses outside --root, left alone", [f"{file}: {n}" for file, n in sorted(plan.outside.items())]),
    ]
    if plan.refused:    # what the run would have done is not news
        sections = [sections[0]] + [section for section in sections if section[1] is plan.move.outside]
    # What verify found is of the changed program already.
    sections = [(f"\n== {title}: {len(items)}", items if items is check.failures else [moved.in_text(item) for item in items])
                for title, items in sections if items]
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
    if plan.refused:
        return

    diff = []
    for file in sorted(plan.new_text):
        source = sources.get(file)
        old = source.data.decode("utf-8", "replace").splitlines(keepends=True) if source else []
        new = plan.new_text[file].decode("utf-8", "replace").splitlines(keepends=True)
        diff.extend(difflib.unified_diff(old, new, file if source else "/dev/null", file))
    if args.diff:
        write_text(args.diff, "".join(diff))
        print(f"diff: {args.diff}")
    elif not args.write:
        sys.stdout.write("".join(diff))


def write_files(new_text):
    """Replaces each file with its new bytes, or makes it. Every new file is written out beside its old
    one first, so a write that fails (a full disk, a read-only file) leaves all the old ones as they were."""
    staged = [(file + ".jai-rename-new", file) for file in new_text]
    try:
        for new, file in staged:
            with open(new, "wb") as f:
                f.write(new_text[file])
            if os.path.exists(file):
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
    add("--table", default="", help="old<TAB>new[<TAB>kind[<TAB>...]] per line")
    add("--build", action="append", default=[], help='"MAIN [-import_dir D].. [-os OS] [-param MOD.NAME=VALUE].."; MAIN may be a glob')
    add("--module", action="append", default=[], help='"[NAME=]IMPORT[:FOLDER]": make the folder a module of its own, imported as NAME :: #import "IMPORT"')
    add("--pass-on", action="append", default=[], help="the NAME of a --module: the module it leaves passes it on with `using NAME;`, and files outside that module stay as they are")
    add("--root", action="append", default=[], help="only files under these dirs are edited (default: each MAIN's dir)")
    add("--skip", action="append", default=[], help="never edit or scan files under these dirs, even inside a --root")
    add("--decls-in", action="append", default=[], help="only declarations in files under these dirs are renamed (default: the roots)")
    add("--write", action="store_true", help="rewrite the files (default: dry run)")
    add("--force", action="store_true", help="write even when verify fails or there are clashes")
    add("--no-verify", action="store_true", help="don't compile the changed program to check it")
    add("--allow-fail", action="store_true", help="go on when a build fails to compile (what it told before the error still counts)")
    add("--report", default="", help="write the full report here (default: printed)")
    add("--diff", default="", help="write the diff here instead of printing it")
    add("-j", type=int, default=os.cpu_count() or 4, help="builds compiled at once")
    return parser


def main():
    args = make_parser().parse_args()
    started = time.time()
    if not args.table and not args.module:
        die("give --table, --module or both")
    rows, skipped = read_table(args.table) if args.table else ([], [])
    builds = [build for spec in args.build for build in parse_builds(spec)]
    if not builds:
        die("give at least one --build")
    new_modules = [parse_new_module(spec, builds) for spec in args.module]
    for new_module, other in itertools.permutations(new_modules, 2):
        if new_module.name == other.name or is_under(new_module.folder, [other.folder]):
            die(f"--module: {new_module.name} ({new_module.folder}) and {other.name} ({other.folder}) share a name or a folder")
    for name in args.pass_on:
        named = [new_module for new_module in new_modules if new_module.name == name]
        if not named:
            die(f"--pass-on {name}: no --module has that name")
        named[0].passed_on = True
    roots = [real(d) for d in args.root] or sorted({os.path.dirname(build.main) for build in builds})
    area = Area(roots, [real(d) for d in args.decls_in] or roots, [real(d) for d in args.skip])

    with tempfile.TemporaryDirectory(prefix="jai-rename-", ignore_cleanup_errors=True) as tmp:
        session = Session(real(tmp), os.path.join(real(tmp), "names.txt"), args.j, new_modules)
        names = {row.name for row in rows} | {row.new_name for row in rows} | {new_module.name for new_module in new_modules}
        # Every identifier named as a new module's global is asked about: one no build binds is in code no build compiled.
        names.update(name for new_module in new_modules for name in names_declared_in(new_module.folder))
        write_text(session.names_file, "\n".join(sorted(names)) + "\n")
        for build in builds:
            build.make_shims(session.tmp, session.new_modules)
        sources = Sources()
        compile_started = time.time()
        results = compile_all(builds, sources, session)
        compile_seconds = time.time() - compile_started
        failed = [result for result in results if not result.ok]
        for result in failed:
            error = first_error(result)
            place = re.match(r"(.+?):(\d+),\d+: ", error)
            if place and result.build.shim_lines.get(place.group(1), {}).get(int(place.group(2))) == 1:
                error += f"\n  (this line holds a -param value: {PARAM_FORM})"
            warn(f"BUILD FAILED: {result.build.label}\n  {error}")
        if failed and not args.allow_fail:
            warn("(fix the builds, drop them, or pass --allow-fail)")
            sys.exit(EXIT_BUILD_FAILED)

        plan = make_plan(rows, new_modules, results, area, sources, session.tmp)
        if plan.refused:
            check = Check(False, "verify: not done: the run is refused", [])
        elif args.no_verify:
            check = Check(False, "verify: not done (--no-verify)", [])
        else:
            check = verify(results, plan, sources, session)
        verify_stops = bool(check.failures) and not args.force
        clashes_stop = bool(plan.clashes) and not check.ran and not args.force
        writes = args.write and not plan.refused and not verify_stops and not clashes_stop
        report(args, rows, skipped, results, plan, check, sources, compile_seconds, time.time() - started, writes)
        if plan.refused:
            sys.exit(EXIT_REFUSED)
        if not args.write:
            return
        if verify_stops:
            warn("NOT WRITTEN: verify failed, above (fix what it says, or --force).")
            sys.exit(EXIT_VERIFY_FAILED)
        if clashes_stop:
            warn("NOT WRITTEN: clashes above (fix the table, or --force).")
            sys.exit(EXIT_CLASHES)
        write_files(plan.new_text)
        print(f"\nwrote {some(len(plan.new_text), 'file')}" + (", though verify failed (--force)" if check.failures else ""))


if __name__ == "__main__":
    main()
