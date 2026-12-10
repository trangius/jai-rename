ui_t :: struct { frame: frame_t; label: string; }

kit_begin :: (u: *ui_t, label: string) {
    u.label = label;
    draw_frame_begin(*u.frame);
    draw_count += 1;
}

kit_box :: (u: *ui_t, w: int, h: int, kind := draw_kind_t.FILL) -> rect_t {
    r := rect_t.{w, h, kind};
    if w > DRAW_LIMIT  r.w = xx floor(DRAW_LIMIT * 1.0);
    draw_rect(*u.frame, r);
    return r;
}

kit_total :: (u: *ui_t) -> int {
    total := 0;
    for r: u.frame  total += r.w * r.h;
    return total;
}

kit_note :: (text: string) { print("note %\n", text); }

#if DRAW_ROUNDED {      // at file level the compiler tells nothing of the name
    kit_corner :: () -> int { return 2; }
} else {
    kit_corner :: () -> int { return 0; }
}

kit_twice :: (count: int) -> int { #insert "return count * 2;"; }
