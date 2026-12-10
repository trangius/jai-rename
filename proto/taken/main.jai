// The name `gfx` is taken in many ways where Lib/gfx would be imported by it (test.py, the taken cases).
#import "Basic";
#import "Other";
lib :: #import "Lib";

main :: () {
    context_of_lib: lib.ctx_t;
    pen: lib.gfx_pen_t;
    print("% % % % %\n", lib.lib_with_using(*context_of_lib), lib.lib_param(1), lib.lib_local(), lib.lib_pen(*pen), lib.lib_later());
    print("% %\n", gfx(1), lib.lib_marked());
}
