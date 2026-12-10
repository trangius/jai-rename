// Gives Lib a parameter. A module made of Lib/gfx would import Lib without one (test.py, the params cases).
#import "Basic";
lib :: #import "Lib"(FANCY = true);

main :: () {
    lib.lib_set_width(42);
    print("% % %\n", lib.lib_kind(), lib.gfx_width(), lib.pen_width());
}
