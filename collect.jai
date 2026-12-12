// The collector: a metaprogram that compiles one build (no output, no dead code elimination) and writes,
// for every declaration whose name is in a names file, where it is declared and every place the
// typechecker bound an identifier to it. jai-rename.py runs it once per build and does the rest.
//
// Records (tab separated, one per line). Only the record_* procedures below write them and only
// read_result in jai-rename.py reads them:
//     D  id  name  kind  owner  scope  imported  foreign  type    a declaration (id = file:line:col of its name)
//     U  id  file  line  col0  col1  how  inferred          an identifier bound to declaration id
//     M  name  owner  file  line  col0  col1                an identifier that is member `name` of type `owner`,
//                                                           whose declaration the collector didn't find
//     I  name  scope  line  col0  id                        a `using` at line:col0 of block `scope` brings in
//                                                           `name` (declared at id); a `using` parameter does so
//                                                           from the block's start
//     F  file  module  entry                                a file the build loaded: the module it is part of (MAIN
//                                                           for the program, ? if unknown) and that module's first file
//     P  file  line  col0  module  name                     an `#import "module"` the build compiled
//     C  id  file  line                                     near this line the compiler put the value of constant
//                                                           id where its name is written (see `literals`)
//     X  file  module                                       a plain name in `file` is bound to a global of `module`,
//                                                           which is not the module `file` is part of
//     OK | FAIL                                             last line: did the build typecheck
// With module=DIR (a folder that is to become a module of its own), names are not all that is asked about: every
// global of a module that has a file under DIR gets a D record, every identifier bound to a global declared
// under DIR gets a U record, and so does every identifier in a file under DIR that is bound to a global of any
// module. X is written only then.
// kind:     a kind_t, in lower case.
// owner:    the struct or enum of a member; the procedure of a parameter, a return value or a local.
// scope:    M:module, B:span of a block, P:span of a procedure header that has no body, R:span of a procedure
//           header (its named return values), S:span of a struct or enum, or ? (span = file:l0:c0:l1:c1).
// imported: `imported` for the copy of a declaration that a `using` puts in another scope, else empty.
// foreign:  file:line:col just after `#foreign lib`, if the procedure links the C symbol of its own name.
// type:     the type of a local or a parameter, as type_to_string writes it.
// name:     the name of `name :: #import`, else empty.
// how:      bare (a plain name a local could hide), dot (after a dot, or naming an argument or a field) or
//           import (after the name of an import and a dot).
// inferred: `inferred` for an identifier in a literal nested in a literal: the typechecker checks those but
//           keeps no resolved_declaration on them, so the collector resolves them itself (see resolve_nested).
#import "Basic";
#import "Compiler";
#import "String";
#import "File";
#import "File_Utilities";
#import "Hash_Table";

USAGE :: "jai collect.jai - out=FILE names=FILE main=FILE [os=MACOS|WINDOWS|LINUX] [import=DIR]... [tmp=DIR] [module=DIR]... [mirror=DIR]";

kind_t :: enum {
    UNKNOWN; PROC; MACRO; STRUCT; ENUM; IMPORT; TYPE; CONST; GLOBAL; LOCAL;
    FIELD; STRUCT_PARAM; ENUM_MEMBER; PARAM; RETURN;
}

// Where a declaration lives: the node whose span names the scope, and what that node is. Globals need
// none: their scope is their module. scope_text gives the record's form.
scope_t :: struct {
    kind: enum { UNKNOWN; BLOCK; HEADER; RETURNS; TYPE; };
    node: *Code_Node;
}

decl_info_t :: struct { kind: kind_t; owner: string; scope: scope_t; }

// What the identifiers of a nested literal can see: the blocks and the parameters of the procedure it is in.
context_t :: struct { blocks: [] *Code_Block; header: *Code_Procedure_Header; }

// One typechecked expression being visited. Its context_t is made when a nested literal first needs it.
item_t :: struct { subexpressions: [] *Code_Node; header: *Code_Procedure_Header; ctx: *context_t; }

pending_t :: struct { node: *Code_Node; expected: *Type_Info; ctx: *context_t; }

// The list of a `using,only(a, b) x` or a `using,except(a) x`, and the type of x.
name_list_t :: struct { list: *Code_Node; type: *Type_Info; }

names:          Table(string, bool);                     // the names asked about
infos:          Table(*Code_Declaration, decl_info_t);   // every declaration of those names seen: one D record each
out:            String_Builder;
lines:          Table(string, bool);                     // dedupes U/M/I lines (polymorph instances and macro copies repeat them)
dotted:         Table(*Code_Node, bool);                 // identifiers after a dot, or naming a field or an argument
after_import:   Table(*Code_Node, bool);                 // those of them that follow the name of an import
chosen:         Table(*Code_Node, *Code_Declaration);    // the callee identifier of an overloaded call -> the overload picked
walked:         Table(*Code_Node, bool);
struct_members: [..] *Code_Declaration;
globals:        Table(string, [..] *Code_Declaration);
struct_nodes:   Table(*Type_Info_Struct, *Code_Struct);
enum_nodes:     Table(*Type_Info_Enum, *Code_Enum);
pending:        [..] pending_t;                          // nested literals, resolved once the whole program is in
name_lists:     [..] name_list_t;                        // of every `using,only(...)` and `using,except(...)`
iterator_names: Table(*Code_Declaration, *Code_Ident);   // the iterator of `for name: list` -> where `name` is written
expanded_fors:  [..] *Code_For;                          // in the expression being visited: the named loops a for_expansion runs

new_module_dirs:      [..] string;                             // module=DIR: real paths, each ending in a slash
mirror_dir:     string;                                  // mirror=DIR: DIR/path stands for /path
in_new_module_dir:    Table(*Message_File, bool);              // a file -> is it under one of new_module_dirs
imports_seen:   [..] *Code_Directive_Import;
named_imports:  Table(*Code_Node, string);               // the #import of each `name :: #import` -> the name
// Where a constant that is a number meets a number of another type (`0.5 * SIZE`), the compiler puts the
// constant's own literal, converted, in place of the name: no identifier is left to tell of the use.
literal_t :: struct { value: *Code_Node; near: *Code_Node; }
literals:       [..] literal_t;                          // each literal used, and a node that stands beside it
value_of:       Table(string, *Code_Declaration);        // where a constant's literal stands -> the constant
plain_modules:  Table(*Message_File, [..] *Message_Import);   // a file -> the other modules whose globals it names plainly
file_lines:     Table(*Message_File, [] string);         // the text of each file a name's line was read in
passed_on:      Table(string, [..] string);              // a module -> the modules it brings in with `using name;` at file level
// The module's name before a dot that the typechecker left in no node (see qualifier_in_text), and the module meant.
lost_qualifier_t :: struct { name: *Code_Ident; module: *Message_Import; }
lost_qualifiers: [..] lost_qualifier_t;

// ---------------------------------------------------------------- places and scopes

file_of :: (n: *Code_Node) -> string {
    if !n.enclosing_load  return "?";
    return n.enclosing_load.fully_pathed_filename;
}
place_of :: (n: *Code_Node) -> string { return sprint("%:%:%", file_of(n), n.l0, n.c0); }
// A named iterator's declaration has the place of the list it runs over; the name is written before that.
id_of   :: (d: *Code_Declaration) -> string {
    found, name := table_find(*iterator_names, d);
    if found  return tprint("%:%:%", file_of(name), name.l0, name.c0);
    return tprint("%:%:%", file_of(d), d.l0, d.c0);
}
span_of :: (n: *Code_Node) -> string { return tprint("%:%:%:%:%", file_of(n), n.l0, n.c0, n.l1, n.c1); }

import_of :: (n: *Code_Node) -> *Message_Import {
    if !n.enclosing_load  return null;
    return n.enclosing_load.enclosing_import;
}

// The module a node is in, one name for each loaded module.
module_of :: (n: *Code_Node) -> string {
    imp := import_of(n);
    if !imp  return "?";
    if imp.module_type == .MAIN_PROGRAM  return "MAIN";
    if imp.module_type == .FILE  return tprint("FILE:%", imp.fully_pathed_filename);
    return imp.module_name;
}

// The file a path leads to. A path under mirror_dir leads to a file of its own only if the driver wrote one
// there; then it stands for the real file of the same path.
real_path :: (path: string) -> string {
    resolve :: (path: string) -> string {
        if file_exists(path) {
            real, ok := get_absolute_path(path);
            if ok  return real;
        }
        folder := path_strip_filename(path);   // a file that isn't there yet: the folder it would be in
        if folder.count > 1 && file_exists(folder) {
            real, ok := get_absolute_path(folder);
            if ok  return tprint("%/%", real, path_filename(path));
        }
        return path;
    }
    real := resolve(path);
    if mirror_dir && begins_with(real, mirror_dir)  real = resolve(slice(real, mirror_dir.count, real.count - mirror_dir.count));
    return real;
}

// Is the node in a file under one of new_module_dirs?
in_new_module :: (n: *Code_Node) -> bool {
    load := n.enclosing_load;
    if !load || !new_module_dirs.count  return false;
    found, known := table_find(*in_new_module_dir, load);
    if found  return known;
    path := real_path(load.fully_pathed_filename);
    inside := false;
    for new_module_dirs  if begins_with(path, it) { inside = true; break; }
    table_set(*in_new_module_dir, load, inside);
    return inside;
}

// The name `#import "name"` gives (a module's import is a .FILE one, so module_of can't say it).
module_name_of :: (n: *Code_Node) -> string {
    imp := import_of(n);
    if !imp  return "?";
    return imp.module_name;
}

// `using name;` at file level, where `name` is an import: whoever imports this module reaches that one's
// names through it.
note_passed_on :: (u: *Code_Using) {
    if !u.expression || u.expression.kind != .IDENT  return;
    d := (cast(*Code_Ident) u.expression).resolved_declaration;
    if !d || !d.expression || d.expression.kind != .DIRECTIVE_IMPORT  return;
    list := find_or_add(*passed_on, module_name_of(u));
    array_add_if_unique(list, (cast(*Code_Directive_Import) d.expression).name);
}

// Does `#import "name"` reach the globals of `module`: it is that module, or passes it on?
gives :: (name: string, module: string, depth := 0) -> bool {
    if name == module  return true;
    list := table_find_pointer(*passed_on, name);
    if list && depth < 8  for list.*  if gives(it, module, depth + 1)  return true;   // two modules may pass each other on
    return false;
}

scope_text :: (scope: scope_t, d: *Code_Declaration) -> string {
    if #complete scope.kind == {
      case .BLOCK;    return tprint("B:%", span_of(scope.node));
      case .HEADER;   return tprint("P:%", span_of(scope.node));   // a procedure header that has no body
      case .RETURNS;  return tprint("R:%", span_of(scope.node));   // a procedure header: its named return values
      case .TYPE;                                                  // a struct or an enum: its body, if it has one
        body: *Code_Node;
        if scope.node.kind == .STRUCT  body = (cast(*Code_Struct) scope.node).block;
        if scope.node.kind == .ENUM    body = (cast(*Code_Enum) scope.node).block;
        return tprint("S:%", span_of(ifx body then body else scope.node));
      case .UNKNOWN;
        if d.flags & .IS_GLOBAL  return tprint("M:%", module_of(d));
        return "?";
    }
}


// ---------------------------------------------------------------- records

wanted :: (name: string) -> bool { return name && table_contains(*names, name); }

// Is the declaration asked about: by its name, or as a global of a new module?
wanted :: (d: *Code_Declaration) -> bool {
    return wanted(d.name) || ((d.flags & .IS_GLOBAL) && in_new_module(d));
}

// Is the identifier `n`, bound to `d`, asked about: `d` is, or `n` is in a new module's file and names a global
// of the program or of a module (the compiler's own modules, Preload and Runtime_Support, are left out).
wanted_use :: (d: *Code_Declaration, n: *Code_Node) -> bool {
    if wanted(d)  return true;
    if !(d.flags & .IS_GLOBAL) || !in_new_module(n)  return false;
    imp := import_of(d);
    return imp && (imp.module_type == .FILE || imp.module_type == .MAIN_PROGRAM);
}

// A declaration asked about (or `asked` by the caller), with what the caller knows of it. Each one noted gets
// a D record. `weak` information doesn't replace what is already known.
note :: (d: *Code_Declaration, kind := kind_t.UNKNOWN, owner := "", scope := scope_t.{}, weak := false, asked := false) {
    if !d || !(asked || wanted(d))  return;
    info := find_or_add(*infos, d);
    if kind != .UNKNOWN       && !(weak && info.kind != .UNKNOWN)        info.kind  = kind;
    if owner                  && !(weak && info.owner)                   info.owner = owner;
    if scope.kind != .UNKNOWN && !(weak && info.scope.kind != .UNKNOWN)  info.scope = scope;
}

// Parameters are in scope in the body's block. A header alone (a #foreign procedure, a procedure type, or
// a header typechecked before its body) has only itself.
note_parameters :: (h: *Code_Procedure_Header) {
    if !h.arguments  return;
    scope := scope_t.{.HEADER, h};
    if h.body_or_null && h.body_or_null.block  scope = .{.BLOCK, h.body_or_null.block};
    for h.arguments  note(it, .PARAM, h.name, scope);
}

record :: (line: string) {
    if table_contains(*lines, line)  return;
    table_set(*lines, copy_string(line), true);
    append(*out, line);
}

record_use :: (d: *Code_Declaration, n: *Code_Node, dot: bool, inferred := false) {
    if !d || !wanted_use(d, n)  return;
    note(d, asked = true);
    how := ifx dot then "dot" else "bare";
    if table_contains(*after_import, n)  how = "import";
    record(tprint("U\t%\t%\t%\t%\t%\t%\t%\n", id_of(d), file_of(n), n.l0, n.c0, n.c1, how, ifx inferred then "inferred" else ""));
}

record_member :: (name: string, owner: string, n: *Code_Node) {
    if !wanted(name)  return;
    record(tprint("M\t%\t%\t%\t%\t%\t%\n", name, owner, file_of(n), n.l0, n.c0, n.c1));
}

record_using :: (m: *Code_Declaration, scope: scope_t, statement: *Code_Node) {
    if !wanted(m.name)  return;
    record(tprint("I\t%\t%\t%\t%\t%\n", m.name, scope_text(scope, m), statement.l0, statement.c0, id_of(m)));
}

record_file :: (file: *Message_File) {
    imp := file.enclosing_import;
    module, entry := "?", "";
    if imp {
        module = ifx imp.module_type == .MAIN_PROGRAM then "MAIN" else imp.module_name;
        entry  = imp.fully_pathed_filename;
    }
    record(tprint("F\t%\t%\t%\n", file.fully_pathed_filename, module, entry));
}

record_imports :: () {
    for imports_seen {
        named, name := table_find(*named_imports, it);
        record(tprint("P\t%\t%\t%\t%\t%\n", file_of(it), it.l0, it.c0, it.name, ifx named then name else ""));
    }
    if new_module_dirs.count  for modules, file: plain_modules {
        for modules  record(tprint("X\t%\t%\n", file.fully_pathed_filename, it.module_name));
    }
}

// Every literal but a constant's own, with the first node after it that was written where it stands.
note_literals :: (root: *Code_Node, subexpressions: [] *Code_Node) {
    for subexpressions {
        if it.kind != .LITERAL  continue;
        near := root;
        for i: it_index + 1..subexpressions.count - 1  if subexpressions[i].kind != .LITERAL { near = subexpressions[i]; break; }
        if near.kind == .DECLARATION && (cast(*Code_Declaration) near).expression == it  continue;
        array_add(*literals, .{it, near});
    }
}

// A literal that stands where a constant's own does is that constant's, put there for its name.
record_replaced :: () {
    for literals {
        found, d := table_find(*value_of, place_of(it.value));
        if !found || !wanted_use(d, it.near)  continue;
        note(d, asked = true);
        record(tprint("C\t%\t%\t%\n", id_of(d), file_of(it.near), it.near.l0));
    }
}

// The globals of each module that has a file in a new module: the driver looks names up among them where the
// compiler binds none, in an #if at file level.
note_globals_beside_new_modules :: () {
    beside: Table(*Message_Import, bool);
    for inside, file: in_new_module_dir  if inside && file.enclosing_import  table_set(*beside, file.enclosing_import, true);
    for list: globals  for list  if table_contains(*beside, import_of(it))  note(it, asked = true);
}

record_declarations :: () {
    for info, d: infos {
        kind := ifx info.kind != .UNKNOWN then info.kind else kind_of(d);
        // `name :: (...) #foreign lib;` links the symbol `name`: the driver keeps it with `#foreign lib "name"`.
        foreign := "";
        if d.expression && d.expression.kind == .PROCEDURE_HEADER {
            h := cast(*Code_Procedure_Header) d.expression;
            lib := h.library_identifier;
            if lib && (!h.foreign_function_name || h.foreign_function_name == d.name)
                foreign = tprint("%:%:%", file_of(lib), lib.l0, lib.c1);
        }
        type := "";
        if d.type && (kind == .LOCAL || kind == .PARAM) {
            type = type_to_string(d.type);
            replace_chars(type, "\t\n", #char " ");
        }
        print_to_builder(*out, "D\t%\t%\t%\t%\t%\t%\t%\t%\n", id_of(d), d.name, to_lower_copy(tprint("%", kind),, temp),
                         info.owner, scope_text(info.scope, d), ifx d.flags & .IS_IMPORTED then "imported" else "", foreign, type);
    }
}

kind_of :: (d: *Code_Declaration) -> kind_t {
    e := d.expression;
    if e {
        if e.kind == .PROCEDURE_HEADER {
            h := cast(*Code_Procedure_Header) e;
            if h.procedure_flags & .MACRO  return .MACRO;
            return .PROC;
        }
        if e.kind == .STRUCT            return .STRUCT;
        if e.kind == .ENUM              return .ENUM;
        if e.kind == .DIRECTIVE_IMPORT  return .IMPORT;
    }
    if d.flags & .IS_CONSTANT {
        if d.type && d.type.type == .TYPE  return .TYPE;
        return .CONST;
    }
    if d.flags & .IS_GLOBAL  return .GLOBAL;
    return .LOCAL;
}

// ---------------------------------------------------------------- what the typechecker reports

// `name = value` as an argument of a struct literal: its two sides. Otherwise null and the argument.
split_named :: (argument: *Code_Node) -> name: *Code_Node, value: *Code_Node {
    if argument.kind == .BINARY_OPERATOR {
        bin := cast(*Code_Binary_Operator) argument;
        if bin.operator_type == #char "="  return bin.left, bin.right;
    }
    return null, argument;
}

// Before a node's children are visited: the identifiers under it that no local can hide (the typechecker
// flags few of them), and the overload a call picked.
mark :: (n: *Code_Node) {
    dot :: (n: *Code_Node) {
        if n && n.kind == .IDENT && (new_module_dirs.count || wanted((cast(*Code_Ident) n).name))  table_set(*dotted, n, true);
    }
    // `for name: list`: is `name` written out? An iterator nobody named has an identifier too, at the `for`.
    written :: (name: *Code_Ident, d: *Code_Declaration) -> bool {
        return name && d && name.name == d.name && name.l0 == name.l1 && name.c1 - name.c0 == name.name.count;
    }
    if n.kind == {
      case .FOR;
        f := cast(*Code_For) n;
        if written(f.ident_it, f.ident_decl)        table_set(*iterator_names, f.ident_decl, f.ident_it);
        if written(f.ident_it_index, f.index_decl)  table_set(*iterator_names, f.index_decl, f.ident_it_index);
        if f.macro_expansion_procedure_call && f.block  array_add(*expanded_fors, f);
      case .BINARY_OPERATOR;   // `a.name`
        b := cast(*Code_Binary_Operator) n;
        if b.operator_type == #char "." {
            dot(b.right);
            module := b.left;
            if module && module.kind == .BINARY_OPERATOR  module = (cast(*Code_Binary_Operator) module).right;   // `a.module.name`
            if module && module.kind == .IDENT && b.right {
                d := (cast(*Code_Ident) module).resolved_declaration;
                if d && d.expression && d.expression.kind == .DIRECTIVE_IMPORT  table_set(*after_import, b.right, true);
            }
        }
      case .UNARY_OPERATOR;    // `.NAME`
        u := cast(*Code_Unary_Operator) n;
        if u.operator_type == #char "."  dot(u.subexpression);
      case .LITERAL;           // `.{name = value}`
        lit := cast(*Code_Literal) n;
        if lit.value_type == .STRUCT && lit.struct_literal_info {
            for lit.struct_literal_info.arguments { name := split_named(it); dot(name); }
        }
      case .PROCEDURE_CALL;    // `f(name = value)`
        call := cast(*Code_Procedure_Call) n;
        for call.arguments_unsorted  dot(it.name);
        // An overloaded call: the identifier resolves to the set's first declaration; overloads[0] is the
        // one the call picked.
        if call.overloads && call.overloads.count {
            callee := call.procedure_expression;
            if callee && callee.kind == .BINARY_OPERATOR  callee = (cast(*Code_Binary_Operator) callee).right;
            if callee && callee.kind == .IDENT  table_set(*chosen, callee, call.overloads.*[0]);
        }
    }
}

is_dotted :: (id: *Code_Ident) -> bool {
    if id.flags & (.IS_RHS_OF_DOT_DEREFERENCE | .DO_NOT_RESOLVE_DUE_TO_PARSER)  return true;
    return table_contains(*dotted, id);
}

// The line a node starts on, as its file has it; empty if the file can't be read.
line_of :: (n: *Code_Node) -> string {
    file := n.enclosing_load;
    if !file || n.l0 < 1  return "";
    found, text_lines := table_find(*file_lines, file);
    if !found {
        text, ok := read_entire_file(file.fully_pathed_filename, log_errors = false);
        if ok  text_lines = split(text, "\n");
        table_set(*file_lines, file, text_lines);
    }
    if n.l0 > text_lines.count  return "";
    return text_lines[n.l0 - 1];
}

// Where the typechecker wraps `module.name` in a cast of its own (`!module.pointer`, `wide: s64 = module.small`,
// `if module.pointer`), it leaves the name alone in the tree: no node has the dot or the module's name. The
// text has. Does `id` follow a dot there, and what name stands before the dot (as an identifier of its own)?
qualifier_in_text :: (id: *Code_Ident) -> follows_dot: bool, qualifier: *Code_Ident {
    text := line_of(id);
    start := id.c0 - 1;
    if start < 0 || start + id.name.count > text.count || slice(text, start, id.name.count) != id.name  return false, null;
    at := start - 1;
    while at >= 0 && is_space(text[at])  at -= 1;
    if at < 0 || text[at] != #char "."  return false, null;
    at -= 1;
    while at >= 0 && is_space(text[at])  at -= 1;
    end := at + 1;
    while at >= 0 && is_alnum(text[at])  at -= 1;
    if end == at + 1  return true, null;
    qualifier := New(Code_Ident);
    qualifier.name = slice(text, at + 1, end - at - 1);
    qualifier.enclosing_load = id.enclosing_load;
    qualifier.l0, qualifier.l1 = id.l0, id.l0;
    qualifier.c0, qualifier.c1 = cast(s32) (at + 2), cast(s32) (end + 1);
    return true, qualifier;
}

// Each module name found by qualifier_in_text is a use of the import of that name: the one that imports the
// module meant, in the same file if there is one, else in the same module, else any.
record_lost_qualifiers :: () {
    for lost_qualifiers {
        list := table_find_pointer(*globals, it.name.name);
        if !list  continue;
        best: *Code_Declaration;
        best_rank := 0;
        for d: list.* {
            if !d.expression || d.expression.kind != .DIRECTIVE_IMPORT  continue;
            if it.module && !gives((cast(*Code_Directive_Import) d.expression).name, it.module.module_name)  continue;
            rank := 1;
            if import_of(d) == import_of(it.name)  rank = 2;
            if d.enclosing_load == it.name.enclosing_load  rank = 3;
            if rank > best_rank { best = d; best_rank = rank; }
        }
        if !best  continue;
        if qualifier_in_text(it.name) { table_set(*dotted, it.name, true); table_set(*after_import, it.name, true); }   // `a.module.name`
        record_use(best, it.name, is_dotted(it.name));
    }
}

visit :: (n: *Code_Node, item: *item_t) {
    if n.kind == {
      case .IDENT;
        id := cast(*Code_Ident) n;
        d := id.resolved_declaration;
        overloaded, pick := table_find(*chosen, n);
        if overloaded && pick  d = pick;
        if d && id.name == d.name {
            if (d.flags & .IS_GLOBAL) && !is_dotted(id) && (new_module_dirs.count || wanted_use(d, n)) {
                follows_dot, qualifier := qualifier_in_text(id);
                if follows_dot {
                    table_set(*dotted, n, true);
                    table_set(*after_import, n, true);
                    if qualifier  array_add(*lost_qualifiers, .{qualifier, import_of(d)});
                }
            }
            record_use(d, n, is_dotted(id));
            if new_module_dirs.count && (d.flags & .IS_GLOBAL) && !is_dotted(id) {
                theirs, ours := import_of(d), import_of(n);
                if theirs && ours && theirs != ours && theirs.module_type == .FILE {
                    modules := find_or_add(*plain_modules, n.enclosing_load);
                    array_add_if_unique(modules, theirs);
                }
            }
        } else if d {
            // In the body of a loop a for_expansion runs, the iterator's name is bound to the expansion's
            // own `it`. The innermost such loop that gives the name is the one meant.
            loop: *Code_For;
            for expanded_fors  if contains(it.block, n) && (!loop || before(loop.block, it.block)) {
                if (it.ident_it && it.ident_it.name == id.name) || (it.ident_it_index && it.ident_it_index.name == id.name)  loop = it;
            }
            if loop {
                named := ifx loop.ident_it && loop.ident_it.name == id.name then loop.ident_decl else loop.index_decl;
                record_use(named, n, dot = false);
            }
        }
      case .DIRECTIVE_IMPORT;
        array_add_if_unique(*imports_seen, cast(*Code_Directive_Import) n);
      case .DIRECTIVE_EXISTS;
        // `#exists(module.name)`: the typechecker leaves `name` unbound, as it does in a nested literal.
        array_add(*pending, .{(cast(*Code_Directive_Exists) n).query_expression, null, context_of(item)});
      case .DECLARATION;
        d := cast(*Code_Declaration) n;
        note(d);
        if d.expression && d.expression.kind == .DIRECTIVE_IMPORT  table_set(*named_imports, d.expression, d.name);
        if (d.flags & .IS_CONSTANT) && d.expression && d.expression.kind == .LITERAL  table_set(*value_of, place_of(d.expression), d);
        if d.flags & .IS_GLOBAL && d.name {
            list := table_find_pointer(*globals, d.name);
            if !list { empty: [..] *Code_Declaration; list = table_set(*globals, d.name, empty); }
            array_add_if_unique(list, d);
        }
      case .LITERAL;
        lit := cast(*Code_Literal) n;
        // A literal inside this one keeps unbound identifiers; resolve it once the whole program is in.
        if is_aggregate(lit.type)  for nested_literals(lit)  array_add(*pending, .{it.node, it.type, context_of(item)});
      case .BLOCK;
        // The block a declaration is in is its scope, unless a case below knows better: whichever of the
        // two is visited last, the other's scope stands.
        b := cast(*Code_Block) n;
        scope := scope_t.{.BLOCK, b};
        owner := ifx item.header then item.header.name else "";
        if b.belongs_to_struct { scope = .{.TYPE, b.belongs_to_struct}; owner = ""; }
        // `using p;` or `using Macro();` (a Scope): the names it brings in hide others from there on. With no
        // such statement they come from a `using` parameter, and hide others in the whole block.
        first_using: *Code_Node = b;
        for b.statements  if it.kind == .USING { first_using = it; break; }
        for b.members  if it.kind == .DECLARATION {
            m := cast(*Code_Declaration) it;
            // A `using` copies members in; they keep their own scope.
            if !(m.flags & .IS_IMPORTED)  note(m, owner = owner, scope = scope, weak = true);
            else if !b.belongs_to_struct  record_using(m, scope, first_using);
        }
      case .STRUCT;
        s := cast(*Code_Struct) n;
        if s.defined_type  table_set(*struct_nodes, s.defined_type, s);
        owner := ifx s.defined_type then s.defined_type.name else "";
        scope := scope_t.{.TYPE, s};
        if s.block  for s.block.members  if it.kind == .DECLARATION {
            m := cast(*Code_Declaration) it;
            array_add(*struct_members, m);   // their types and defaults aren't in subexpressions: walked at the end
            note(m, ifx m.flags & .IS_CONSTANT then kind_of(m) else .FIELD, owner, scope);
        }
        if s.arguments_block  for s.arguments_block.members  if it.kind == .DECLARATION {
            note(cast(*Code_Declaration) it, .STRUCT_PARAM, owner, scope);
        }
      case .ENUM;
        e := cast(*Code_Enum) n;
        if e.external_type  table_set(*enum_nodes, e.external_type, e);
        owner := ifx e.external_type then e.external_type.name else "";
        scope := scope_t.{.TYPE, e};
        if e.block  for e.block.members  if it.kind == .DECLARATION {
            note(cast(*Code_Declaration) it, .ENUM_MEMBER, owner, scope);
        }
      case .USING;
        u := cast(*Code_Using) n;
        if u.filter_expression && u.expression  array_add(*name_lists, .{u.filter_expression, u.expression.type});
      case .PROCEDURE_HEADER;
        h := cast(*Code_Procedure_Header) n;
        note_parameters(h);
        // A `using` parameter's own node has no type: the parameter of its name has.
        for h.parameter_usings  if it.filter_expression && it.expression && it.expression.kind == .IDENT {
            name := (cast(*Code_Ident) it.expression).name;
            for parameter: h.arguments  if parameter.name == name  array_add(*name_lists, .{it.filter_expression, parameter.type});
        }
        for h.returns  note(it, .RETURN, h.name, .{.RETURNS, h});   // named return values aren't names in the body
      case .PROCEDURE_BODY;
        // The header may have been visited before it had this body.
        body := cast(*Code_Procedure_Body) n;
        if body.header  note_parameters(body.header);
      case .FOR;
        f := cast(*Code_For) n;
        if f.block {
            scope := scope_t.{.BLOCK, f.block};
            owner := ifx item.header then item.header.name else "";
            note(f.ident_decl, .LOCAL, owner, scope);
            note(f.index_decl, .LOCAL, owner, scope);
            // `for name: list`: the name the user wrote is the iterator's declaration.
            named :: (ident: *Code_Ident, d: *Code_Declaration) { if ident && d && ident.name == d.name  record_use(d, ident, dot = false); }
            named(f.ident_it, f.ident_decl);
            named(f.ident_it_index, f.index_decl);
        }
    }
}

// Struct members' types and defaults: the typechecker resolves them but leaves them out of subexpressions.
walk :: (n: *Code_Node, item: *item_t) {
    if !n || table_contains(*walked, n)  return;
    table_set(*walked, n, true);
    mark(n);
    if n.kind == {
      case .IDENT;  visit(n, item);
      case .TYPE_INSTANTIATION;
        t := cast(*Code_Type_Instantiation) n;
        walk(t.type_valued_expression, item); walk(t.pointer_to, item); walk(t.array_element_type, item);
        walk(t.array_dimension, item); walk(t.type_directive_target, item); walk(t.must_implement, item);
      case .BINARY_OPERATOR;
        b := cast(*Code_Binary_Operator) n;  walk(b.left, item); walk(b.right, item);
      case .UNARY_OPERATOR;
        u := cast(*Code_Unary_Operator) n;  walk(u.subexpression, item);
      case .CAST;
        c := cast(*Code_Cast) n;  walk(c.target_type, item); walk(c.expression, item);
      case .PROCEDURE_CALL;
        c := cast(*Code_Procedure_Call) n;
        walk(c.procedure_expression, item);
        for c.arguments_unsorted  walk(it.expression, item);
      case .LITERAL;
        visit(n, item);
        l := cast(*Code_Literal) n;
        if l.value_type == .STRUCT && l.struct_literal_info {
            walk(l.struct_literal_info.type_expression, item);
            for l.struct_literal_info.arguments  walk(it, item);
        } else if l.value_type == .ARRAY && l.array_literal_info {
            walk(l.array_literal_info.element_type, item);
            for l.array_literal_info.array_members  walk(it, item);
        }
      case .PROCEDURE_HEADER;
        h := cast(*Code_Procedure_Header) n;
        for h.arguments { walk(it.type_inst, item); walk(it.expression, item); }
        for h.returns   { walk(it.type_inst, item); walk(it.expression, item); }
      case .DECLARATION;
        d := cast(*Code_Declaration) n;  walk(d.type_inst, item); walk(d.expression, item);
    }
}

// ---------------------------------------------------------------- literals nested in literals
// `.{box = .{a.x, a.w}}` or `.[.{n = 2}]`: the inner literal is typechecked, but its identifiers keep no
// resolved_declaration and its nodes no real types. Resolve them here: a local or parameter by scope (the
// procedure's blocks), a global by name, a member from the type on its left, a named field from the type the
// literal must have, which the outer literal gives.

context_of :: (item: *item_t) -> *context_t {
    if !item.ctx {
        blocks: [..] *Code_Block;
        for item.subexpressions  if it.kind == .BLOCK  array_add(*blocks, cast(*Code_Block) it);
        item.ctx = New(context_t);
        item.ctx.blocks = blocks;
        item.ctx.header = item.header;
    }
    return item.ctx;
}

// A struct or an array type: what a literal has once the typechecker has given it its type.
is_aggregate :: (t: *Type_Info) -> bool {
    return t && (t.type == .STRUCT || t.type == .ARRAY);
}

typed_node_t :: struct { node: *Code_Node; type: *Type_Info; }

// The literals directly inside `lit`, with the type each must have.
nested_literals :: (lit: *Code_Literal) -> [] typed_node_t {
    result: [..] typed_node_t;
    result.allocator = temp;
    t := lit.type;
    if lit.value_type == .STRUCT && lit.struct_literal_info && t && t.type == .STRUCT {
        st := cast(*Type_Info_Struct) t;
        position := 0;
        for lit.struct_literal_info.arguments {
            name, value := split_named(it);
            type := argument_type(st, name, *position);
            if value && value.kind == .LITERAL && !is_aggregate(value.type)  array_add(*result, .{value, type});
        }
    } else if lit.value_type == .ARRAY && lit.array_literal_info && t && t.type == .ARRAY {
        element := (cast(*Type_Info_Array) t).element_type;
        for lit.array_literal_info.array_members
            if it.kind == .LITERAL && !is_aggregate(it.type)  array_add(*result, .{it, element});
    }
    return result;
}

// The type the value of a struct literal's argument must have: that of the member `name` names, or of the
// member at `position`, which then moves on. Null if it can't be told.
argument_type :: (st: *Type_Info_Struct, name: *Code_Node, position: *int) -> *Type_Info {
    if !st  return null;
    if name {
        if name.kind != .IDENT  return null;
        m := find_member(st, (cast(*Code_Ident) name).name);   // looks through `using` members, as the compiler does
        return ifx m then m.type else null;
    }
    index := position.*;
    position.* += 1;
    for st.members {
        if it.flags & (.CONSTANT | .IMPORTED)  continue;
        if index == 0  return it.type;
        index -= 1;
    }
    return null;
}

deref :: (t: *Type_Info) -> *Type_Info {
    while t && t.type == .POINTER  t = (cast(*Type_Info_Pointer) t).pointer_to;
    return t;
}

find_member :: (st: *Type_Info_Struct, name: string) -> *Type_Info_Struct_Member, owner: *Type_Info_Struct {
    for * st.members  if it.name == name && !(it.flags & .IMPORTED)  return it, st;
    for * st.members  if it.flags & .USING {
        inner := deref(it.type);
        if inner && inner.type == .STRUCT {
            m, owner := find_member(cast(*Type_Info_Struct) inner, name);
            if m  return m, owner;
        }
    }
    return null, null;
}

member_decl :: (owner: *Type_Info_Struct, name: string) -> *Code_Declaration {
    found, s := table_find(*struct_nodes, owner);
    if !found || !s.block  return null;
    for s.block.members  if it.kind == .DECLARATION && it.name == name && !((cast(*Code_Declaration) it).flags & .IS_IMPORTED)
        return cast(*Code_Declaration) it;
    return null;
}

enum_member_decl :: (e: *Type_Info_Enum, name: string) -> *Code_Declaration {
    found, node := table_find(*enum_nodes, e);
    if !found || !node.block  return null;
    for node.block.members  if it.kind == .DECLARATION && it.name == name  return cast(*Code_Declaration) it;
    return null;
}

// The member `ident` of a value of type `t` (or of the type `t` itself, for enums): records the use and
// returns the member's type.
use_member :: (ident: *Code_Node, t: *Type_Info) -> *Type_Info {
    if !ident || ident.kind != .IDENT  return null;
    name := (cast(*Code_Ident) ident).name;
    t = deref(t);
    if !t  return null;
    d: *Code_Declaration;
    owner: string;
    type: *Type_Info;
    if t.type == {
      case .STRUCT;
        m, st := find_member(cast(*Type_Info_Struct) t, name);
        if !m  return null;
        d, owner, type = member_decl(st, name), st.name, m.type;
      case .ENUM;
        e := cast(*Type_Info_Enum) t;
        d, owner, type = enum_member_decl(e, name), e.name, t;
      case;
        return null;
    }
    if d  record_use(d, ident, dot = true, inferred = true);
    else  record_member(name, owner, ident);
    return type;
}

// The names in the list of a `using,only(a, b)` are members of what is used. The compiler keeps each as a
// string at the place of its name. A list written as strings, or kept in a constant, is not code: there the
// place holds the quotes too.
record_listed_names :: (list: *Code_Node, type: *Type_Info) {
    if list.kind == .CAST  list = (cast(*Code_Cast) list).expression;
    type = deref(type);
    if !list || list.kind != .LITERAL || !type || type.type != .STRUCT  return;
    names := cast(*Code_Literal) list;
    if names.value_type != .ARRAY || !names.array_literal_info  return;
    for names.array_literal_info.array_members {
        if it.kind != .LITERAL  continue;
        text := cast(*Code_Literal) it;
        if text.value_type != .STRING || it.l0 != it.l1 || it.c1 - it.c0 != text._string.count  continue;
        m, st := find_member(cast(*Type_Info_Struct) type, text._string);
        if !m  continue;
        d := member_decl(st, text._string);
        if d  record_use(d, it, dot = true);
        else  record_member(text._string, st.name, it);
    }
}

before :: (a: *Code_Node, b: *Code_Node) -> bool { return a.l0 < b.l0 || (a.l0 == b.l0 && a.c0 < b.c0); }

// Does n start inside block?
contains :: (block: *Code_Node, n: *Code_Node) -> bool {
    if block.enclosing_load != n.enclosing_load || before(n, block)  return false;
    return n.l0 < block.l1 || (n.l0 == block.l1 && n.c0 <= block.c1);
}

// A name by scope: the innermost block of the procedure that declares it before here, its parameters,
// then the globals (the same module's first).
lookup :: (id: *Code_Ident, ctx: *context_t) -> *Code_Declaration {
    best: *Code_Declaration;
    best_block: *Code_Block;
    for b: ctx.blocks  if contains(b, id) {
        for b.members  if it.kind == .DECLARATION && it.name == id.name {
            d := cast(*Code_Declaration) it;
            if !before(d, id) && !(d.flags & .IS_CONSTANT)  continue;
            if !best_block || before(best_block, b) || (b == best_block && before(best, d)) { best = d; best_block = b; }
        }
    }
    if best  return best;
    if ctx.header  for ctx.header.arguments  if it.name == id.name  return it;
    list := table_find_pointer(*globals, id.name);
    if !list || !list.count  return null;
    here := module_of(id);
    for list.*  if module_of(it) == here  return it;
    if list.count == 1  return list.*[0];
    return null;
}

result_t :: struct { type: *Type_Info; module: string; is_type: bool; }

// Resolves the identifiers in `n`, which must have type `expected` (if known); returns n's type.
resolve_nested :: (n: *Code_Node, expected: *Type_Info, ctx: *context_t) -> result_t {
    if !n  return .{};
    if n.kind == {
      case .IDENT;
        id := cast(*Code_Ident) n;
        d := id.resolved_declaration;
        if !d  d = lookup(id, ctx);
        if !d  return .{};
        record_use(d, n, dot = false, inferred = true);
        r: result_t;
        r.type = d.type;
        if d.expression && d.expression.kind == .DIRECTIVE_IMPORT {
            r.module = (cast(*Code_Directive_Import) d.expression).name;
        } else if d.flags & .IS_CONSTANT && d.expression {
            if d.expression.kind == .STRUCT { r.type = (cast(*Code_Struct) d.expression).defined_type; r.is_type = true; }
            if d.expression.kind == .ENUM   { r.type = (cast(*Code_Enum) d.expression).external_type;  r.is_type = true; }
        }
        return r;
      case .BINARY_OPERATOR;
        b := cast(*Code_Binary_Operator) n;
        if b.operator_type == #char "." && b.right && b.right.kind == .IDENT {
            left := resolve_nested(b.left, null, ctx);
            id := cast(*Code_Ident) b.right;
            if left.module {
                list := table_find_pointer(*globals, id.name);
                if list  for list.*  if gives(left.module, module_name_of(it)) {
                    table_set(*after_import, b.right, true);
                    record_use(it, b.right, dot = true, inferred = true);
                    return .{type = it.type};
                }
                return .{};
            }
            return .{type = use_member(b.right, left.type)};
        }
        left := resolve_nested(b.left, expected, ctx);
        resolve_nested(b.right, expected, ctx);
        return left;
      case .UNARY_OPERATOR;
        u := cast(*Code_Unary_Operator) n;
        if u.operator_type == #char "." {   // `.NAME`: a member of the type this must have
            use_member(u.subexpression, expected);
            return .{type = expected};
        }
        resolve_nested(u.subexpression, null, ctx);
        return .{};
      case .CAST;
        c := cast(*Code_Cast) n;
        if c.target_type  resolve_nested(c.target_type.type_valued_expression, null, ctx);
        resolve_nested(c.expression, null, ctx);
        return .{};
      case .PROCEDURE_CALL;
        c := cast(*Code_Procedure_Call) n;
        resolve_nested(c.procedure_expression, null, ctx);
        for c.arguments_unsorted  resolve_nested(it.expression, null, ctx);
        return .{};
      case .LITERAL;
        l := cast(*Code_Literal) n;
        t := ifx is_aggregate(l.type) then l.type else expected;
        if l.value_type == .STRUCT && l.struct_literal_info {
            info := l.struct_literal_info;
            if info.type_expression && info.type_expression.type_valued_expression {
                r := resolve_nested(info.type_expression.type_valued_expression, null, ctx);
                if r.is_type && r.type  t = r.type;
            }
            st := cast(*Type_Info_Struct) ifx t && t.type == .STRUCT then t else null;
            position := 0;
            for info.arguments {
                name, value := split_named(it);
                if name  use_member(name, st);
                resolve_nested(value, argument_type(st, name, *position), ctx);
            }
        } else if l.value_type == .ARRAY && l.array_literal_info {
            element: *Type_Info;
            if t && t.type == .ARRAY  element = (cast(*Type_Info_Array) t).element_type;
            for l.array_literal_info.array_members  resolve_nested(it, element, ctx);
        }
        return .{type = t};
    }
    return .{};
}

// ---------------------------------------------------------------- main

usage_error :: (message: string) {
    compiler_report(tprint("collect.jai: %\nUsage: %", message, USAGE));
}

#run {
    set_build_options_dc(.{do_output=false});
    out_path, names_path, main_file, os_name, tmp_path: string;
    imports: [..] string;
    for get_build_options().compile_time_command_line {
        _, k, v := split_from_left(it, #char "=");
        if k == {
            case "out";    out_path   = v;
            case "names";  names_path = v;
            case "main";   main_file  = v;
            case "os";     os_name    = v;
            case "import"; array_add(*imports, v);
            case "tmp";    tmp_path   = v;
            case "module";   array_add(*new_module_dirs, tprint("%/", v));
            case "mirror"; mirror_dir = v;
            case; usage_error(tprint("unknown argument %", it)); return;
        }
    }
    if !out_path || !names_path || !main_file { usage_error("out, names and main are needed"); return; }
    text, ok := read_entire_file(names_path);
    if !ok { usage_error(tprint("can't read %", names_path)); return; }
    for split(text, "\n")  if it  table_set(*names, it, true);

    w := compiler_create_workspace("jai-rename collect");
    options := get_build_options(w);
    if os_name == {
        case "";          // the machine this runs on
        case "MACOS";     options.os_target = .MACOS;
        case "WINDOWS";   options.os_target = .WINDOWS; options.cpu_target = .X64;
        case "LINUX";     options.os_target = .LINUX;   options.cpu_target = .X64;
        case; usage_error(tprint("unknown os %", os_name)); return;
    }
    options.output_type = .NO_OUTPUT;
    if tmp_path  options.intermediate_path = tmp_path;   // generated #insert text lands here, not beside collect.jai
    options.dead_code_elimination = .NONE;   // typecheck every procedure, not only those main reaches
    paths: [..] string;
    for imports  array_add(*paths, it);
    for get_build_options().import_path  array_add(*paths, it);
    options.import_path = paths;
    set_build_options(options, w);

    compiler_begin_intercept(w);
    add_build_file(main_file, w);
    failed := false;
    while true {
        message := compiler_wait_for_message();
        if message.kind == .COMPLETE {
            failed = (cast(*Message_Complete) message).error_code != .NONE;
            break;
        }
        if message.kind == .FILE  record_file(cast(*Message_File) message);
        if message.kind != .TYPECHECKED  continue;
        tc := cast(*Message_Typechecked) message;
        for tc.all {
            item: item_t;
            item.subexpressions = it.subexpressions;
            expanded_fors.count = 0;
            if it.expression.kind == .PROCEDURE_BODY  item.header = (cast(*Code_Procedure_Body) it.expression).header;
            if it.expression.kind == .USING  note_passed_on(cast(*Code_Using) it.expression);
            mark(it.expression);
            for sub: it.subexpressions  mark(sub);
            visit(it.expression, *item);
            for sub: it.subexpressions  visit(sub, *item);
            note_literals(it.expression, it.subexpressions);
        }
    }
    outside_procedures: item_t;   // struct members see no procedure's blocks or parameters
    for struct_members { walk(it.type_inst, *outside_procedures); walk(it.expression, *outside_procedures); }
    for pending  resolve_nested(it.node, it.expected, it.ctx);
    for name_lists  record_listed_names(it.list, it.type);
    record_lost_qualifiers();
    compiler_end_intercept(w);

    record_replaced();
    if new_module_dirs.count  note_globals_beside_new_modules();
    record_declarations();
    record_imports();
    append(*out, ifx failed then "FAIL\n" else "OK\n");
    write_entire_file(out_path, *out);
}
