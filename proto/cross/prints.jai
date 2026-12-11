// Prints while it compiles. A build of it for Windows runs x64 code in the compiler, which the compiler for
// ARM can't do (test.py, the cross case).
#import "Basic";

SIZE :: #run measure();

measure :: () -> int {
    print("measured while compiling\n");
    return 3;
}

main :: () {
    print("%\n", SIZE);
}
