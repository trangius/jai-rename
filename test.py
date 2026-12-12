#!/usr/bin/env python3
"""Runs jai-rename.py on the programs in proto/ and compares what it prints with proto/expected/.

    test.py [CASE]..      run the cases (default: all); exit 1 if one differs
    test.py --update      rewrite proto/expected/ from this run; read `git diff` before keeping it

Each case runs in a fresh copy of proto/, so --write cases change nothing here. Needs `jai` on the PATH.
A case named after a folder of proto/ (locals, modules, ...) runs in a copy of that folder alone.
"""
import difflib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
TOOL = os.path.join(HERE, "jai-rename.py")
PROTO = os.path.join(HERE, "proto")
EXPECTED = os.path.join(PROTO, "expected")

MAIN = "main.jai -import_dir mod"
LOCALS = ["--build", "locals.jai"]
KIT_APP = ["--build", "app/app.jai -import_dir mod", "--root", "."]
KIT = ["--table", "rows.tsv", "--module", "Kit/draw", "--build", "app/*.jai -import_dir mod"]
LIB = ["--build", MAIN, "--root", "."]
SIBLING = ["--module", "Kit/theme", "--build", "app/app.jai -import_dir mod", "--root", "."]
GFX = ["--build", MAIN, "--build", MAIN + " -param Lib/gfx.GPU=.GL", "--root", "."]      # the second build is for OpenGL
PASSED = ["--module", "core=Kit/core", "--module", "widgets=Kit/widgets", "--pass-on", "core", "--pass-on", "widgets"]
KIT_APPS = ["--build", "app/app.jai -import_dir mod", "--build", "app/plain.jai -import_dir mod", "--root", "."]
OWN_FOLDERS = ("locals", "modules", "params", "loads", "shared", "taken", "sibling", "cross", "mains", "branches",
               "casts", "program", "passon")
CASES = {   # name -> the arguments, run inside the copy of proto/
    "main":            ["--table", "t.tsv", "--build", MAIN],
    "clashes":         ["--table", "t2.tsv", "--build", MAIN, "--build", MAIN + " -param Lib.FANCY=true"],
    "nested":          ["--table", "t3.tsv", "--build", "nest.jai", "--build", "scope.jai"],
    "overloads":       ["--table", "t4.tsv", "--build", "ov.jai"],
    "glob":            ["--table", "t.tsv", "--build", "*.jai -import_dir mod"],
    "root":            ["--table", "t.tsv", "--build", MAIN, "--root", "mod"],
    "skip":            ["--table", "t.tsv", "--build", MAIN, "--root", ".", "--skip", "mod"],
    "report_file":     ["--table", "t4.tsv", "--build", "ov.jai", "--report", "report.txt", "--diff", "rename.diff"],
    "bad_rows":        ["--table", "bad.tsv", "--build", MAIN],
    "bad_os":          ["--table", "t.tsv", "--build", MAIN + " -os linux"],
    "bad_build":       ["--table", "t.tsv", "--build", MAIN + " -import"],
    "bad_main":        ["--table", "t.tsv", "--build", "sub/nosuch.jai"],
    "write":           ["--table", "t3.tsv", "--build", "nest.jai", "--build", "scope.jai", "--write"],
    "write_clashes":   ["--table", "t2.tsv", "--build", MAIN, "--write"],
    "write_generated": ["--table", "t.tsv", "--build", MAIN, "--write"],   # verify fails: #insert text isn't renamed
    "write_later":     ["--table", "t5.tsv", "--build", "later.jai", "--write"],    # verify fails; no clash is seen
    "write_forced":    ["--table", "t5.tsv", "--build", "later.jai", "--write", "--force"],
    "write_unchecked": ["--table", "t2.tsv", "--build", MAIN, "--write", "--no-verify"],    # the clashes block it
    "write_root":      ["--table", "t6.tsv", "--build", MAIN, "--root", "mod", "--write"],  # main.jai is left alone
    "locals":          ["--table", "rows.tsv"] + LOCALS,
    "locals_clashes":  ["--table", "clashes.tsv"] + LOCALS,
    "locals_write":    ["--table", "rows.tsv"] + LOCALS + ["--write"],
    "locals_shared":   ["--table", "shared.tsv", "--build", "shared.jai"],  # a macro's `u is two callers' locals
    "locals_listed":   ["--table", "listed.tsv", "--build", "listed.jai"],  # the names in a `using,only(...)` list
    "cross":           ["--table", "rows.tsv", "--build", "prints.jai", "--build", "prints.jai -os WINDOWS",
                        "--build", "prints.jai -os LINUX"],                 # a #run that prints, built for other systems
    "modules":           KIT + ["--root", "."],
    "modules_write":     KIT + ["--root", ".", "--write"],
    "modules_app":       KIT + ["--decls-in", "mod", "--write"],      # the module is left alone; the app's own u is renamed
    "modules_skipped":   KIT + ["--root", ".", "--skip", "mod/Kit/draw"],       # refused: Kit would lose a folder nobody makes a module
    "modules_slash":     ["--module", "Kit/draw/"] + KIT_APP,           # as modules_alone
    "modules_elsewhere": ["--module", "draw=Other/draw:mod/Kit/draw"] + KIT_APP,    # refused: no such import
    "modules_alone":     ["--module", "Kit/draw:mod/Kit/draw"] + KIT_APP,       # no table
    "modules_hidden":    ["--module", "u=Kit/draw"] + KIT_APP,          # app.jai has a local u
    "modules_declared":  ["--module", "kit=Kit/draw"] + KIT_APP,        # app.jai imports Kit as kit
    "modules_twice":     ["--module", "u=Kit/draw", "--module", "kit=Kit/draw"] + KIT_APP,
    "modules_taken":     ["--module", "kit=Kit"] + KIT_APP,             # the folder is a module already
    "params":            ["--module", "gfx=Lib/gfx"] + LIB,             # refused: gfx would import Lib, which main.jai gives a parameter
    "params_unused":     ["--module", "pen=Lib/pen"] + LIB + ["--write"],   # uses nothing of Lib: goes through
    "loads":             ["--module", "gfx=Lib/gfx"] + LIB,             # refused: #load lines the tool can't move
    "shared":            ["--table", "rows.tsv", "--module", "gfx=Lib/gfx", "--module", "geo=Lib/geo"] + LIB + ["--no-verify"],
    "taken":             ["--module", "gfx=Lib/gfx"] + LIB + ["--no-verify"],   # the name gfx means something else already
    # Kit/clock is a module already: the new module imports it itself. The report names lines as they are once written.
    "sibling":           ["--table", "rows.tsv"] + SIBLING + ["--write"],
    # refused: a build gives Kit a parameter. That build has a #load after an #if on one line, and a short enum value.
    "sibling_param":     SIBLING + ["--build", "app/app.jai -import_dir mod -param Kit.SPEED=.FAST"],
    # Two programs, each with a main; one main is inside an #if. A row for a local of main is left out unless it
    # says which file's.
    "mains":             ["--table", "rows.tsv", "--build", "*.jai"],
    # Imports and loads under #ifs: a name and an #if on one line, an `else`, the last branch of three.
    "branches":          ["--module", "Kit/pen"] + KIT_APP + ["--write"],
    # `!plat.ready`: the compiler hands over `ready` without its dot. No import without a name may come of it.
    "casts":             ["--table", "rows.tsv", "--module", "Kit/pen"] + KIT_APP + ["--write"],
    # -param gives a program parameter, the second list of #module_parameters.
    "program":           ["--table", "rows.tsv"] + GFX,
    "program_module":    ["--module", "Lib/gfx/text"] + GFX + ["--write"],     # not refused: every import has the program's GPU
    # Kit passes its new modules on with `using`: the programs, one with Kit's name and one without, stay as they are.
    "passon":            PASSED + KIT_APPS + ["--write"],
    "passon_one":        PASSED[:-2] + KIT_APPS,                    # widgets is not passed on: the programs get its name
    # hidden.jai reaches a #scope_module name of core through Kit's name, which a `using` does not pass on.
    "passon_hidden":     PASSED + ["--build", "app/hidden.jai -import_dir mod"] + KIT_APPS + ["--diff", "rename.diff"],
    # A row gives a constant of core the name of one of widgets: Kit would have both.
    "passon_same":       ["--table", "same.tsv"] + PASSED + KIT_APPS + ["--diff", "rename.diff"],
    # Box is imported without a name: it keeps the new module's name to itself, and its `using` stands for export.
    "passon_kept":       ["--module", "inner=Box/inner", "--pass-on", "inner", "--build", "app/box.jai -import_dir mod",
                          "--root", ".", "--write"],
    # own.jai imports Kit without a name and has a global `widgets`: the new module's name reaches it too.
    "passon_own":        PASSED + ["--build", "app/own.jai -import_dir mod", "--root", ".", "--diff", "rename.diff"],
    # A rename through a `using` that is there already, with uses in a literal inside a literal.
    "passon_done":       ["--table", "done.tsv", "--build", "app/done.jai -import_dir mod", "--root", ".", "--write"],
    "passon_program":    ["--module", "inner=Box/inner", "--pass-on", "inner", "--build", "app/loads.jai -import_dir mod", "--root", "."],
    "passon_unknown":    ["--module", "core=Kit/core", "--pass-on", "widgets"] + KIT_APPS,     # no --module of that name
}


def jai_files(root):
    found = {}
    for folder, _, names in os.walk(root):
        for name in names:
            if name.endswith(".jai"):
                path = os.path.join(folder, name)
                with open(path, encoding="utf-8") as f:
                    found[os.path.relpath(path, root)] = f.read().splitlines(keepends=True)
    return found


def run(name):
    """What the case prints, its exit status and the files it changed, with paths and times made the same
    on every run."""
    folder = name.split("_")[0]
    proto = os.path.join("proto", folder) if folder in OWN_FOLDERS else "proto"
    with tempfile.TemporaryDirectory(prefix="jai-rename-test-") as tmp:
        work = os.path.join(os.path.realpath(tmp), proto)
        shutil.copytree(os.path.join(HERE, proto), work,
                        ignore=shutil.ignore_patterns("expected", ".build", "*.dSYM", *OWN_FOLDERS))
        before = jai_files(work)
        done = subprocess.run([sys.executable, TOOL] + CASES[name], cwd=work, capture_output=True, text=True)
        text = f"$ jai-rename.py {' '.join(CASES[name])}\n{done.stdout}"
        if done.stderr:
            text += f"-- stderr\n{done.stderr}"
        text += f"-- exit {done.returncode}\n"
        after = jai_files(work)
        for file in sorted(after):
            if before.get(file) != after[file]:
                text += "-- written\n" + "".join(difflib.unified_diff(before.get(file, []), after[file], file, file))
    text = text.replace(work, proto).replace(HERE, ".")
    text = re.sub(r"compiled in [0-9.]+s \([0-9.]+s in all\)", "compiled in Ns (Ns in all)", text)
    text = re.sub(r"\S*/jai-rename-\w+/build\w+/gen/", "GENERATED/", text)
    text = re.sub(r"(collect\.jai):\d+,\d+", r"\1:LINE", text)
    return text


def check_readme():
    """Every option of the tool must be in README.md."""
    sys.dont_write_bytecode = True      # no __pycache__ beside the tool
    spec = importlib.util.spec_from_file_location("jai_rename", TOOL)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    with open(os.path.join(HERE, "README.md"), encoding="utf-8") as f:
        readme = f.read()
    options = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]*|-j)\b", tool.make_parser().format_help())) - {"--help"}
    return sorted(option for option in options if f"`{option}`" not in readme)


def main():
    update = "--update" in sys.argv[1:]
    names = [arg for arg in sys.argv[1:] if arg != "--update"] or list(CASES)
    unknown = [name for name in names if name not in CASES]
    if unknown:
        sys.exit(f"no such case: {' '.join(unknown)} (there are: {' '.join(CASES)})")
    failed = []
    for name in names:
        path = os.path.join(EXPECTED, name + ".txt")
        got = run(name)
        if update:
            os.makedirs(EXPECTED, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(got)
            print(f"wrote {name}")
            continue
        want = ""
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                want = f.read()
        if got == want:
            print(f"ok    {name}")
        else:
            failed.append(name)
            print(f"FAIL  {name}")
            sys.stdout.writelines(difflib.unified_diff(want.splitlines(keepends=True), got.splitlines(keepends=True),
                                                       "expected", "got"))
    undocumented = check_readme()
    if undocumented:
        failed.append("readme")
        print(f"FAIL  README.md doesn't mention: {' '.join(undocumented)}")
    else:
        print("ok    README.md mentions every option")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
