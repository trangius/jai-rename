draw_area :: (r: rect_t) -> int { return r.w * r.h; }
draw_area_twice :: (r: rect_t) -> int { #insert "return draw_area(r) * 2;"; }
