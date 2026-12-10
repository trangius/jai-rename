holder_t :: struct { gfx: int; ten := GFX_TEN; }                // a field
ctx_t :: struct { gfx: int = 5; }
lib_with_using :: (using c: *ctx_t) -> int { return gfx + gfx_make(); }     // a field that a `using` parameter brings in
lib_param :: (gfx: int) -> int { return gfx + gfx_make(); }     // a parameter
lib_pen :: (gfx: *gfx_pen_t) -> int { return gfx.width; }       // a parameter whose own type is the module's
lib_local :: () -> int { gfx := 2; return gfx * gfx_make(); }   // a local
lib_later :: () -> int {
    made := gfx_make();     // above a local that the same block declares later
    gfx := 3;
    return made + gfx;
}
lib_mark :: () #expand { `gfx_total += 1; }     // looked up where the macro is called
lib_marked :: () -> int {
    lib_mark();
    return gfx_total;
}
