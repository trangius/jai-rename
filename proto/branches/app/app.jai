// Kit's imports stand under #ifs of every shape. Kit/pen is made a module: each import its files need is
// copied with its condition (test.py, the branches case).
#import "Basic";
Kit :: #import "Kit";

main :: () {
    print("% %\n", Kit.pen_width(), Kit.kit_id());
}
