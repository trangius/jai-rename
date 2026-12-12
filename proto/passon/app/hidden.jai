#import "Basic";
kit :: #import "Kit";

// secret is #scope_module in Kit: a named import reaches it, a `using` does not pass it on.
main :: () {
    print("%\n", kit.secret());
}
