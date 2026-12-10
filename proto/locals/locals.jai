// Locals: one in one procedure, every one of a name, only those of one type, named `for` iterators.
#import "Basic";
#import "Hash_Table";
ui_t :: struct { n: int; }
total := 0;                           // a local renamed to `total` would hide it
count_up :: (u: *ui_t, step: int) -> int {
    count := u.n;
    for i: 0..step-1  count += i;
    return count + total;
}
show :: (u: *ui_t) {
    count := 2;
    twin := u;
    print("% % %\n", u.n, count, twin.n);
}
other :: (u: int) -> int {            // a `u` of another type
    { u := "inner"; print("% %\n", u, total); }
    return u + total;
}
main :: () {
    u := New(ui_t);
    u.n = 3;
    names: Table(string, int);
    table_set(*names, "a", 1);
    for value, key: names  print("% %\n", key, value);
    for item: int.[1, 2]  print("%\n", item);
    print("% %\n", count_up(u, step = 2), other(1));
    show(u);
    print("%\n", total);
    late := 2;
    print("%\n", late);
}
