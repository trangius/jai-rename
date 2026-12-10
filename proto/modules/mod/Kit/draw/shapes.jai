#import "Math";

rect_t :: struct { w, h: int; kind: draw_kind_t; }
draw_kind_t :: enum { FILL; LINE; }
DRAW_LIMIT :: 8;
DRAW_ROUNDED :: false;

draw_rect :: (frame: *frame_t, r: rect_t) {
    array_add(*frame.rects, .{clamp_side(r.w), clamp_side(r.h), r.kind});
}

draw_sorted :: (frame: *frame_t) -> [] rect_t {
    return quick_sort(frame.rects, (a, b) => a.w - b.w);
}

operator + :: (a: rect_t, b: rect_t) -> rect_t { return .{a.w + b.w, a.h + b.h, a.kind}; }

#scope_module
draw_count := 0;

#scope_file
clamp_side :: (side: int) -> int { return min(side, DRAW_LIMIT) * SCALE; }
