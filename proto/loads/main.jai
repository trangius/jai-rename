// Lib loads the files of gfx/ in ways the tool can't carry over (test.py, the loads case).
#import "Basic";
lib :: #import "Lib";

main :: () {
    print("%\n", lib.gfx_a() + lib.gfx_b() + lib.gfx_c() + lib.gfx_d());
}
