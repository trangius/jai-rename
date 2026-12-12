#import "Basic";
#load "../mod/Box/inner/inner.jai";     // no module holds the folder here: nothing can pass it on

main :: () {
    print("%\n", inner_size());
}
