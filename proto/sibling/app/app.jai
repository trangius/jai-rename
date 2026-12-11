// Kit/clock is a module already, and Kit imports it by name. Kit/theme is made a module now: it reaches the
// clock by an import of its own, not through Kit (test.py, the sibling cases).
#import "Basic";
Kit :: #import "Kit";
clock :: #import "Kit/clock";

main :: () {
    // theme_age is the theme's. The run puts an import above: its report names this line as it is afterwards.
    print("% % %\n", Kit.theme_age(), Kit.kit_age(), clock.now());
}
