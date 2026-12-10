# jai-rename

Renames Jai declarations and exactly their uses, like F2 in an editor. It asks the Jai compiler what each
name means instead of searching text, so renaming the field `rect_t.w` leaves every other `w` alone.

Needs Python 3.10 or later and `jai` on the PATH (beta 0.3.002; 0.2.030 works too).

## Quick start

1. Write a table of renames, one per line, old and new name separated by a tab:

       label	text_label
       rect_t.w	rect_t.width

2. Dry run. Nothing is changed; you get a report and a diff:

       jai-rename.py --table renames.tsv --build "src/main.jai -import_dir modules"

3. When the report looks right, run it again with `--write`.

Before writing, the tool compiles the renamed program in a temporary copy and checks that every name still
means what it meant. If that check fails, nothing is written.

## The table

Tab separated: `old  new  [kind]`. A first line `old  new` is taken as a header.

| row | renames |
|---|---|
| `label  text_label` | every global `label` (all overloads); never locals or parameters |
| `rect_t.w  rect_t.width` | the field `w` of `rect_t` |
| `text_wrap_t.NONE  text_wrap_t.NO_WRAP` | one enum member |
| `link(name)  link(test_name)` | the parameter `name` of `link`, also `name =` in calls |

- The new name may leave out the owner: `rect_t.w  width`. It can't name another owner.
- `kind` narrows a row to one kind of declaration: `proc`, `macro`, `struct`, `enum`, `type`, `const`,
  `global`, `field`, `enum_member`, `param`.
- Rows the tool can't use are skipped and listed in the report, each with the reason.

## Options

| option | meaning |
|---|---|
| `--table` | the file of renames |
| `--build` | one compilation (see below); repeat it for each configuration |
| `--root` | only files under this folder are edited (default: the folder of each main file) |
| `--decls-in` | only declarations under this folder are renamed (default: the roots) |
| `--skip` | a folder to leave alone, even inside a root |
| `--write` | edit the files, if verify passes |
| `--force` | write even if verify fails |
| `--no-verify` | skip verify; a clash then stops `--write` |
| `--allow-fail` | carry on when a build doesn't compile |
| `--report` | a file for the full report; only its headings are printed |
| `--diff` | a file for the diff, instead of printing it |
| `-j` | builds compiled at once (default: all cores) |

`--root`, `--decls-in`, `--skip` and `--build` can be given several times.

Exit status: 0 done, 2 a build doesn't compile, 3 `--write` refused because verify failed, 1 `--write`
refused because of clashes (only when verify didn't run), 64 a mistake in the command line.

### A build

    --build "MAIN [-import_dir DIR].. [-os OS] [-param MODULE.NAME=VALUE].."

- `MAIN` is the main file. A glob such as `tests/*.jai` gives one build per file that declares `main`.
- `-os LINUX|WINDOWS|MACOS` picks the target (default: this machine). Nothing is linked, so Linux and
  Windows code can be checked on a Mac.
- `-param jaiui.BACKEND=backend_kind_t.GL` sets a module parameter without editing any file.

Only code that some build compiles is renamed. Give a build for every configuration you care about: each
OS, each `#if` branch.

## Verify

Every run, dry or not, compiles the renamed program and checks that each identifier still refers to the
same declaration as before. This happens in a temporary copy, so your files are untouched until it passes.
In the copy, uses outside `--root` are renamed too, so the whole rename is checked even when the run edits
only part of it. Verify doubles the run time.

If verify fails, `--write` writes nothing. `--force` writes anyway.

## The report

Only sections with something in them are printed.

| section | meaning |
|---|---|
| Verify failed | the compiler's error, or the names that would change meaning; fix the table or the code |
| Clashes | the likely reason, in plain words: the new name is already taken, or a local would hide it |
| Problems | places that should have been edited and weren't |
| Rows no build saw | misspelt, outside `--decls-in`, or in code no build compiles |
| Rows naming several declarations | overloads or `#if` variants; all of them are renamed |
| Warnings | for example a `#foreign` procedure, which keeps its C name |
| Uses inside `#insert`-generated code | the tool can't edit these (see Limits) |
| Old names never bound | the old name stands in code no build compiled; check by hand |
| Old names in comments and strings | listed, never edited |
| Table rows skipped | each with the reason |
| Uses outside `--root` | counted per file and left alone |

## Limits

- Text is never edited: comments, strings, `#string`, `.theme` files, scripts. The report lists where the
  old names stand.
- A name inside an `#insert` string can't be renamed, and verify fails because of it. Write with `--force`,
  then fix the string by hand.
- Locals and `for` iterators can't be renamed.
- One overload can't be picked out of a set, except by narrowing `--decls-in`.
- Verify can fail wrongly when a `#load` uses `..` to leave a symlinked folder.

## Moving an app to a new jaiui

The table's old names must still exist when the tool runs, so keep the **old** jaiui in `modules/jaiui`
until the rename is written.

1. Dry run. Edit only the app, rename only jaiui's declarations:

       jai-rename.py --table jaiui-rename.tsv \
         --build "app/main.jai -import_dir modules -import_dir ." \
         --build "app/main.jai -import_dir modules -import_dir . -os LINUX" \
         --build "tests/*_test.jai -import_dir modules -import_dir ." \
         --root app --root tests --decls-in modules/jaiui --report report.txt --diff rename.diff

2. Fix what the report says, then run it again with `--write`.
3. Swap in the new jaiui, build and run the tests.
4. Fix by hand what a table can't say: reordered or removed arguments, ints that became enums (an int
   literal still compiles), and `.theme` names.

## Results

jaiui with `examples/jaiui-tricky.tsv` (22 hard rows, 102 builds): 2513 spans in 168 files, all 332253
bindings unchanged, in about 70 s on a 12-core Mac. A `sed` rename of the same names breaks the build.
Glint with `examples/glint-tricky.tsv` (20 builds): 2498 spans in 117 files, all 120500 bindings unchanged.

## How it works

`collect.jai` is a metaprogram that runs once per build. It typechecks the program without producing
output and records every declaration and every use of the table's names, as the compiler resolved them.
`jai-rename.py` runs the builds in parallel, merges what they found, makes the edits, and runs the builds
once more on the renamed copy. The top of `collect.jai` describes the records it hands over.

## Files

- `jai-rename.py`: the tool. `collect.jai`: the metaprogram it runs.
- `examples/`: sample tables. `proto/`: small test programs and tables.
- `test.py`: runs the tool on `proto/` and compares the output with `proto/expected/`. After a change that
  is meant to alter the output, run `test.py --update` and read the `git diff`.
