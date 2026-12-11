// The names in the list of a `using,only(...)` or a `using,except(...)` are uses of the fields
// (test.py, the locals_listed case).
#import "Basic";

build_t :: struct { layout: int; texts: int; spare: int; }
SKIPPED :: string.["spare"];        // a list kept as strings is not code: it is reported, not edited

ui_t :: struct {
    using,only(layout, texts) build: build_t;
}
rest_t :: struct {
    using,except(spare) build: build_t;
}
kept_t :: struct {
    using,except SKIPPED build: build_t;
}

total :: (using,only(texts) b: *build_t) -> int { return texts; }

main :: () {
    ui: ui_t;
    ui.layout = 3;
    rest: rest_t;
    kept: kept_t;
    b: build_t;
    {
        using,only(layout) b;
        layout = 4;
    }
    print("% % % % %\n", ui.layout, rest.texts, kept.layout, b.layout, total(*b));
}
