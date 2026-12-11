// Kit names its module Kit/plat as `plat`. Where the compiler casts `plat.name` by itself, it hands over the
// name alone, without the dot: the name must still read as one after a module's name (test.py, the casts case).
#import "Basic";
Kit :: #import "Kit";

main :: () {
    print("% %\n", Kit.pen_width(), Kit.kit_ok());
}
