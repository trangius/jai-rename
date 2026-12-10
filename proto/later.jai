// A clash only the compiler sees: `first` renamed to `second` is then used above a local `second`.
#import "Basic";
first :: () -> int { return 1; }
main :: () {
    a := first();
    second :: () -> int { return 2; }
    print("% %\n", a, second());
}
