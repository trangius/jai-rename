#import "Basic";
label :: (a: int, dim: bool) -> int { return a; }
label :: (a: string) -> int { return 1; }
main :: () {
    label :: (a: int, b: float) -> int { return 2; }
    x := label(1, true) + label(2, 1.0) + label("s");
    print("%\n", x);
}
