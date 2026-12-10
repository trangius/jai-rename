#import "Basic";
R :: struct { x, w: float; }
H :: struct { box: R; pos: [2] float; n: int; }
main :: () {
    lb: R;
    h := H.{box=.{lb.x+lb.w, 2}, n=1};
    a := H.[.{n=2, pos=.[lb.w, 1]}];
    for w: int.[1,2] print("%\n", w);
    print("% %\n", h, a);
}
K :: enum { NONE; ONE; }
S2 :: struct { k: K; r: R; }
f2 :: (lb: R) -> S2 { return .{k=.NONE, r=.{lb.w, lb.x}}; }
