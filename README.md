# jai-rename

Rename Jai declarations and exactly their uses, like an editor's F2. It uses the Jai compiler's own name
resolution, not text search: renaming the field `rect_t.w` leaves every other struct's `w` alone, and a local
`label` is not jaiui's `label`.

Needs Python 3.10 or later and `jai` on the PATH (beta 0.3.002; 0.2.030 works too).

## Usage

    jai-rename.py --table T.tsv --build "MAIN [-import_dir D].. [-os OS] [-param MOD.NAME=VALUE]" ..
                  [--root DIR].. [--decls-in DIR].. [--skip DIR].. [--allow-fail] [-j N]
                  [--report FILE] [--diff FILE] [--write [--force] [--no-verify]]

Dry run by default: prints a summary, the report and a diff. `--write` edits the files, recompiles every build
and checks that every identifier still binds to the same declaration as before.

| option | meaning |
|---|---|
| `--table` | the rename table (below) |
| `--build` | one compilation; repeat it for each configuration whose `#if` branches matter |
| `--root` | where files may be edited (default: each MAIN's folder) |
| `--decls-in` | where renamed declarations must live (default: the roots) |
| `--skip` | subtree to leave alone, even inside a root |
| `--allow-fail` | go on if a build doesn't compile |
| `--report` | file for the full report; only its headings are printed |
| `--diff` | file for the diff, instead of printing it |
| `--write` | edit the files, then verify |
| `--force` | write despite clashes |
| `--no-verify` | skip the recompile check after `--write` |
| `-j` | builds compiled at once (default: CPU count) |

Exit status: 0 done, 1 clashes kept `--write` from writing, 2 a build doesn't compile, 3 the check after
`--write` failed, 64 a mistake in the command line.

In a `--build`:

- `MAIN` is the main file. A glob (`tests/*.jai`) makes one build per file that declares `main ::`.
- `-os LINUX|WINDOWS|MACOS` sets the target (default: this machine). Nothing is linked, so Linux and Windows
  code typechecks on a Mac.
- `-param jaiui.BACKEND=backend_kind_t.GL` overrides a module parameter's default without editing your files.

## The table

Tab separated: `old  new  [kind]`. A first line `old  new ...` is a header and is skipped.

| row | renames |
|---|---|
| `label  text_label` | global declarations named `label` (all overloads), never locals or parameters |
| `rect_t.w  rect_t.width` | the field `w` of `rect_t` |
| `text_wrap_t.NONE  text_wrap_t.NO_WRAP` | one enum member |
| `link(name)  link(test_name)` | the parameter `name` of `link`, including `name =` at call sites |

`kind` is an optional filter: `proc`, `macro`, `struct`, `enum`, `type`, `const`, `global`, `field`,
`enum_member`, `param`. The new name may leave the owner out (`rect_t.w  width`), but can't name another
one: a rename doesn't move a declaration.

Rows that can't be used are skipped and listed in the report: old == new, an unknown kind, another owner
in the new name, something that isn't a name, or kind `theme_color` / `theme_style`.

## The report

- **Clashes** (block `--write`): the new name already exists in that scope, or a use would bind to a
  different declaration after the rename. Clashes in files outside `--root` are listed but don't block.
- **Rows no build saw**: misspelt, outside `--decls-in`, or only in an `#if` branch no build compiles.
- **Never-bound old names**: tokens no build resolved (untaken `#if` branches, uncalled polymorphs, unloaded
  files). Check these by hand.
- **Uses in `#insert`-generated code**: fix the generator by hand.
- **Old names in comments and strings**: listed, never edited.
- **Warnings**, e.g. a renamed `#foreign` procedure (its C name is kept).
- **Table rows skipped**, each with the reason.

## Limits

- Only code some build typechecks is renamed. Add a build for every configuration you ship.
- Text is never edited: comments, strings, `#string`, `.theme` files, scripts.
- Locals and `for` iterators can't be renamed. One overload can't be picked out of a set (narrow `--decls-in`).
- Not every clash is caught up front (`using` parameters, two modules exporting the new name); the verify step
  after `--write` catches what changes.

## Moving an app to a new jaiui

The app must compile against the **old** jaiui, since the table's old names are what the compiler resolves.

1. Keep the old jaiui in `modules/jaiui`.
2. Dry run, editing only the app and renaming only jaiui's declarations:

       jai-rename.py --table jaiui-rename.tsv \
         --build "app/main.jai -import_dir modules -import_dir ." \
         --build "app/main.jai -import_dir modules -import_dir . -os LINUX" \
         --build "tests/*_test.jai -import_dir modules -import_dir ." \
         --root app --root tests --decls-in modules/jaiui --report report.txt --diff rename.diff

3. Fix clashes, then `--write --no-verify` (verify would compile against the old jaiui). Swap in the new
   jaiui, build and run the tests.
4. Fix by hand what a table can't express: reordered or removed arguments, ints that became enums (an int
   literal still compiles), and `.theme` names.

## Results

On jaiui with `examples/jaiui-tricky.tsv` (22 hard rows, 102 builds): 1734 spans in 106 files, all 194947
bindings unchanged after `--write`, all tests still pass. A `sed` rename of the same names breaks the build.
Takes 35-45 s on a 10-core Mac (50-100 s with `--write`). Glint with `examples/glint-tricky.tsv` also builds
and passes its tests.

## How it works

`collect.jai` is a metaprogram run once per build. It compiles with no output and no dead code elimination,
then walks the typechecked code and records every declaration and every use of the table's names, using
the compiler's resolved declarations (including picked overloads, named arguments, struct literal fields
and `using`-promoted fields). `jai-rename.py` runs the builds in parallel, merges the results, checks for
clashes, and makes the diff. The top of `collect.jai` describes the records it hands over.

## Files

- `jai-rename.py`: the driver. `collect.jai`: the per-build metaprogram.
- `examples/`: sample tables. `proto/`: small test programs and tables.
- `test.py`: runs the tool on `proto/` and compares what it prints with `proto/expected/`. After a change
  that is meant to alter the output, `test.py --update` and read the `git diff`.
