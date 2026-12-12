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
| `link{count}  link{total}` | the local `count` of `link` |
| `app.jai:main{fonts}  typefaces` | the local `fonts` of the `main` in `app.jai` |
| `{u: *ui_t}  {ui}` | every local `u` of type `*ui_t` |
| `(u: *ui_t)  (ui)` | every parameter `u` of type `*ui_t` |
| `{i}  {index}` | every local `i`, whatever its type |

- The new name may leave out the owner: `rect_t.w  width`. It can't name another owner.
- A local is anything declared inside a procedure, a named `for` iterator too (`for item: list`).
- Write a type without the module's name: `*ui_t`, not `*jaiui.ui_t`.
- `kind` narrows a row to one kind of declaration: `proc`, `macro`, `struct`, `enum`, `type`, `const`,
  `global`, `local`, `field`, `enum_member`, `param`.
- A row renames the declarations under `--decls-in`. A row for every local or parameter of a name
  (`{u: *ui_t}`, `(u: *ui_t)`, `{i}`) also renames them in every file the run edits, so an app can take
  a library's table as it is.
- A file before the name, `app.jai:` or `tests/app.jai:`, picks the declaration in that file. Any row
  can have one.
- A row for a local or a parameter of a procedure (`main{fonts}`, `link(name)`) means one procedure.
  Two programs that share no file each have a `main`: such a row is left out as ambiguous, and the
  report says so. Give the file.
- A field named in the list of a `using,only(...)` or a `using,except(...)` is renamed there too.
- A row that renames nothing is listed in the report with the reason.
- Rows the tool can't use are skipped and listed in the report, each with the reason.

## Making a folder a module of its own

`--module` turns a folder of a module into a module with a name. No file moves.

    jai-rename.py --module draw=jaiui/draw --build "sample/main.jai -import_dir .." --root .

Here jaiui's folder `draw/` becomes the module `jaiui/draw`, imported as `draw`:

- `draw/module.jai` is written. It holds the `#load` lines jaiui had for the folder and the imports the
  folder's files need. Those `#load` lines leave jaiui.
- Every use from outside the folder gets the name: `draw_rect(..)` and `jaiui.draw_rect(..)` both become
  `draw.draw_rect(..)`. Uses inside the folder stay as they are.
- `draw :: #import "jaiui/draw";` is added once to each program or module that needs it, in its main file
  or `module.jai`: one line, beside the imports that are there. A program that imports jaiui without a
  name keeps its names bare and gets `#import "jaiui/draw";`.
- A module that jaiui imports by name (`clock :: #import "jaiui/clock";`) is imported the same way in
  `draw/module.jai`, if the folder's files use it. `clock.now()` stays as it is.

The form is `--module [NAME=]IMPORT[:FOLDER]`. `NAME` defaults to the last part of `IMPORT`. Leave out
`FOLDER` when a build's import dirs lead to it. Repeat `--module` for more folders.

A table can go in the same run: with the row `draw_rect  rect` the uses become `draw.rect(..)`.

### Passing a module on

With `--pass-on NAME` the module that held the folder hands the new module's names on, so code outside
it does not change:

    jai-rename.py --module core=jaiui/core --pass-on core --build "sample/main.jai -import_dir .." --root .

- jaiui's `module.jai` gets `core :: #import "jaiui/core";  using core;`.
- jaiui's own files, and its other new modules, write `core.report(..)`.
- `core/module.jai` ends with one `#scope_module` line and under it the imports it has by name
  (`layout :: #import "jaiui/layout";`). A `using` would hand those names on too, and jaiui has its own.
- Every file outside jaiui stays as it is. `jaiui.report(..)` still works, and so does a bare
  `report(..)` under `#import "jaiui";`. No import is added there, and an app needs no run for it.

Operators, `for_expansion`s, macros, polymorphic procedures and structs come through the `using` as they
came from jaiui before. Two things do not:

- A name under `#scope_module` in the folder. Today `jaiui.name` reaches it; afterwards it does not. The
  report lists each one that is used outside jaiui.
- Two names that are the same in two passed-on modules, or in one and in jaiui, unless both are
  procedures that take different arguments. Only a table row can make that happen. The report lists it.

### Apps and other libraries

Everything that uses the module needs a run of its own, with the **same** `--module` list and the **same**
table as the module's own run:

- An app: see "Moving an app to a new jaiui". Only the app is edited.
- Another library that uses the module (a `modules/jaidoc` that calls jaiui): run it in its own repo
  before the apps that use it.

### What stops a run

The tool refuses, and writes nothing, when the new module can't be made:

- The folder uses names of the module it leaves, and a program imports that module with parameters
  (`#import "jaiui"(GPU=.GL)`) or a build gives it one with `-param`. The new module would import jaiui
  without parameters, and the program would get two jaiuis. The report lists the names: move them, or
  the code that uses them, first. A program parameter (`#import "jaiui"()(GPU=.GL)`) stops nothing: the
  whole program has it.
- The folder is under `--skip`, or outside `--root`, while the module it leaves is not.
- `--pass-on` names a folder that only programs load: a program has nobody to pass it on to.
- A `#load` of the folder's file does not stand alone on its line, or is under more than one `#if`.
  One `#if`, on the same line or the line above, moves with it. A load in an `else` branch moves as
  `#if !(..)`.

### What needs your eye

- **Names a new module uses from the module it leaves.** The tool writes them as `jaiui.name` and lets
  the new module import jaiui. It compiles, but the two now import each other: move those names, or
  that code, when you can. A new module that uses another new module is fine. When two use each
  other, the report lists the names of the one that uses fewer.
- **Clashes.** A name means something else where it is written:
  - the module's name is already a local, a parameter, a field or a global there (a field `draw`), or a
    global of a module imported without a name (POSIX declares `clock`);
  - two rows give the same new name, or a row gives the name of another global, and a program has both
    without a module's name;
  - a macro names a global of the new module with a backtick. The name is looked up where the macro is
    called, and not every caller has the module's name.

  Rename what is in the way with a table row, pick another `NAME`, or drop the row.

## Options

| option | meaning |
|---|---|
| `--table` | the file of renames |
| `--module` | a folder to make a module of its own (see above); give `--table`, `--module` or both |
| `--pass-on` | the name of a `--module` that the module it leaves hands on with `using` (see above) |
| `--build` | one compilation (see below); repeat it for each configuration |
| `--root` | only files under this folder are edited (default: the folder of each main file) |
| `--decls-in` | declarations under this folder are renamed (default: the roots) |
| `--skip` | a folder to leave alone, even inside a root; a `--decls-in` inside it still counts |
| `--write` | edit the files, if verify passes |
| `--force` | write even if verify fails |
| `--no-verify` | skip verify; a clash then stops `--write` |
| `--allow-fail` | carry on when a build doesn't compile |
| `--report` | a file for the full report; only its headings are printed |
| `--diff` | a file for the diff, instead of printing it |
| `-j` | builds compiled at once (default: all cores) |

`--root`, `--decls-in`, `--skip`, `--module`, `--pass-on` and `--build` can be given several times.

Exit status: 0 done, 2 a build doesn't compile, 3 `--write` refused because verify failed, 1 `--write`
refused because of clashes (only when verify didn't run), 4 the run is refused (see "What stops a run"),
64 a mistake in the command line.

### A build

    --build "MAIN [-import_dir DIR].. [-os OS] [-param MODULE.NAME=VALUE].."

- `MAIN` is the main file. A glob such as `tests/*.jai` gives one build per file that declares `main`,
  inside an `#if` too.
- `-os LINUX|WINDOWS|MACOS` picks the target (default: this machine). Nothing is linked, so Linux and
  Windows code can be checked on a Mac. On an ARM Mac those builds run the x64 compiler
  (`arch -x86_64 jai`), which needs Rosetta.
- `-param jaiui.GPU=.GL` sets a module parameter without editing any file. Write the value as in an
  import: `#import "jaiui"(GPU = .GL)` is `-param jaiui.GPU=.GL`.
- A program parameter is set the same way: `#import "jaiui/draw"()(GPU = .GL)` is
  `-param jaiui/draw.GPU=.GL`.

Only code that some build compiles is renamed. Give a build for every configuration you care about: each
OS, each `#if` branch.

## Verify

Every run, dry or not, compiles the changed program and checks that each name still means the same
declaration as before. This happens in a temporary copy, so your files are untouched until it passes.
In the copy, uses outside `--root` are changed too, so the whole change is checked even when the run edits
only part of it. Verify doubles the run time.

If verify fails, `--write` writes nothing. `--force` writes anyway.

## The report

Only sections with something in them are printed. A run that writes names every line as it is after
the write.

| section | meaning |
|---|---|
| Refused | why the run can't do what it was asked; nothing is written |
| Verify failed | the compiler's error, or the names that would change meaning; fix the table or the code |
| Clashes | what would go wrong, found without compiling: the new name is already taken, a local would hide it, and so on. When verify passes they don't block |
| Problems | places that should have been edited and weren't |
| New modules | each `--module`: its files, how many uses got its name, how many programs import it |
| Names a new module uses from the module it leaves | see "What needs your eye" |
| New modules that import each other | the names of the one that uses fewer of the other |
| Rows that rename nothing | each with the reason: misspelt, outside `--decls-in`, under `--skip`, no declaration of that kind or type, or ambiguous |
| Rows naming several declarations | overloads or `#if` variants; all of them are renamed |
| Warnings | for example a `#foreign` procedure, which keeps its C name |
| Names the compiler tells nothing of | found by their text: in an `#if` at file level, or a constant in a sum the compiler worked out. Read them |
| Uses inside `#insert`-generated code | the tool can't edit these (see Limits) |
| Old names in code no build compiled | left as they are; check by hand. A row for every local of a name gets one line with a count |
| Names of a new module in code no build compiled | the same, for names that need the module's name |
| Old names in comments and strings | listed, never edited |
| Table rows skipped | each with the reason |
| Uses outside `--root` | counted per file and left alone |

## Limits

- Text is never edited: comments, strings, `#string`, `.theme` files, scripts. The report lists where the
  old names stand.
- A name inside an `#insert` string can't be renamed, and verify fails because of it. Write with `--force`,
  then fix the string by hand.
- The unnamed `it` and `it_index` of a `for` can't be renamed.
- One overload can't be picked out of a set, except by its file (`ints.jai:show`) or by narrowing
  `--decls-in`.
- Verify can fail wrongly when a `#load` uses `..` to leave a symlinked folder.

With `--module`:

- An operator overload or a `for_expansion` is found only through an import without a name. Where one
  is used across the folder's edge, the tool adds that import beside the named one and warns.
- A new module that uses names of the module it leaves imports that module without parameters. The run
  is refused when a build gives that module parameters. When no build does, the tool only warns: a
  program outside the run that gives them would get two of that module.
- A file of the folder that is also imported as a module of its own (`#import "jaiui/images/svg"`) stays
  one; code that reaches it that way is left alone.
- A macro that names a global with a backtick looks it up where it is called. The tool can't see the
  callers: it lists the name as a clash or warns, and verify decides.
- A file of the folder that no build loads is unknown to the tool. It warns.
- An import the tool adds to a `module.jai` stands under `#scope_module` only where it must: in a module
  that something imports without a name or that is passed on, so that the new name is not handed on. In
  a `module.jai` the tool writes, those imports come last, under the file's one `#scope_module` line.
- `--pass-on` hands on the new module's own name too (`core`), where jaiui's imports with a name are
  exported already. A program that imports jaiui without a name and has a global `core` then clashes.
  The report says so.
- `--pass-on` does nothing for a program that loads the folder's files itself: it gets the name.

## Moving an app to a new jaiui

The table's old names must still exist when the tool runs, so keep the **old** jaiui in `modules/jaiui`
until the rename is written.

1. Dry run. Edit only the app, rename only jaiui's declarations:

       jai-rename.py --table jaiui-rename.tsv \
         --build "app/main.jai -import_dir modules -import_dir ." \
         --build "app/main.jai -import_dir modules -import_dir . -os LINUX" \
         --build "tests/*_test.jai -import_dir modules -import_dir ." \
         --root app --root tests --decls-in modules/jaiui --report report.txt --diff rename.diff

   If the new jaiui has folders made into modules, add the same `--module draw=jaiui/draw` here.
   If the app's files lie beside `modules/`, not in a folder of their own, give
   `--root . --skip modules --decls-in modules/jaiui`.
   A row such as `{u: *ui_t}  {ui}` renames the app's own locals too. To rename a global or a field of
   the app's own in the same run (one that clashes with a module's name), add `--decls-in .`.

2. Fix what the report says, then run it again with `--write`.
3. Swap in the new jaiui, build and run the tests.
4. Fix by hand what a table can't say: reordered or removed arguments, ints that became enums (an int
   literal still compiles), and `.theme` names.

## Results

jaiui with `examples/jaiui-tricky.tsv` (22 hard rows, 102 builds): 2513 names in 168 files, every use
checked (332253), in about 70 s on a 12-core Mac. A `sed` rename of the same names breaks the build.
Glint with `examples/glint-tricky.tsv` (20 builds): 2498 names in 117 files, 120500 uses checked.
jaiui with nine folders made modules by `--module` (96 builds): 19664 names in 190 files, 1713643 uses
checked, in about 330 s.
Glint's jaiui with three folders made modules (clay, theme, edit) and a table of 191 rows: 86 builds of the
library and 19 of the app pass verify, and all 105 programs build afterwards.
jaiui with `core` and `widgets` made modules that jaiui passes on (113 builds): 1797 names in 88 files of
jaiui itself, none in the sample, the tests or the benchmarks, 1468728 uses checked, in about 290 s.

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
