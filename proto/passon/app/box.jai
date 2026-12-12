#import "Basic";
#import "Box";

inner :: 5;     // Box must not hand the name of its new module on

main :: () {
    print("% % %\n", box_size(), inner_size(), inner);
}
