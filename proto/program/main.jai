// Lib/gfx has a program parameter, GPU: the program gives it once, `gfx :: #import "Lib/gfx"()(GPU = .GL);`.
// This program does not, so a build gives it: -param Lib/gfx.GPU=.GL (test.py, the program cases).
#import "Basic";
Lib :: #import "Lib";
gfx :: #import "Lib/gfx";

main :: () {
    print("% % %\n", gfx.backend_name(), gfx.text_width("abc"), Lib.lib_name());
}
