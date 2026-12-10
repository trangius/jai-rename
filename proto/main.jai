#import "Basic";
lib :: #import "Lib";
#import "Lib";
helper :: (text: int) -> int { return text + 1; }   // param text hides lib.text
main :: () {
    a := lib.text("hi", size = 3);
    b := text(4);
    p := lib.point_t.{x = 1, y = 2};
    q: point_t;
    q.x = 5; q.label = "x";
    k := lib.kind_t.RED;
    k2: kind_t = .GREEN;
    if k2 == .RED print("red\n");
    t := twice(3) + lib.twice(2.0);
    n := 0;
    with_twice(#code { n += text(1); });
    f := cast(point_t) p;
    using p;
    x += 1;
    r := add_point(p, q);
    print("% % % % % % %\n", a, b, p, q, k, t, n, f.x, helper(1), r);
}
gen :: () -> int {
    #insert "g := text(9);";
    #insert -> string { return "h := text(8);"; };
    return g + h;
}
tick :: () #expand { `ticked := text(2); }
use_tick :: () -> int { tick(); return ticked; }
