// Has Lib without a name, so the new modules come in that way too (test.py, the shared case).
#import "Basic";
#import "Lib";

main :: () {
    a: gfx_size_t;
    b: geo_size_t;
    f: gfx_font_t;
    g: font_t;
    print("% % % % % %\n", a.w, b.x, f.px, g.name, gfx_make(), make());
}
