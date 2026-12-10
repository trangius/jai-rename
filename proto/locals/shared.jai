// A macro's backticked name is looked up in each caller: here it is a *ui_t in one and a *other_t in the other.
#import "Basic";
ui_t :: struct { n: int; }
other_t :: struct { n: int; }
bump :: () #expand { `u.n += 1; }
run :: () -> int {
    u := New(ui_t);
    bump();
    return u.n;
}
run_other :: () -> int {
    u := New(other_t);
    bump();
    return u.n;
}
main :: () {
    print("% %\n", run(), run_other());
}
