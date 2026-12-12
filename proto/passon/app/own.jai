#import "Basic";
#import "Kit";

widgets :: 3;   // Kit's module.jai exports its imports with a name: the name of a module it passes on comes too

main :: () {
    print("% %\n", widgets, report("own"));
}
