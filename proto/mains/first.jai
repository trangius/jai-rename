// Three files, two programs: every program has a `main` (test.py, the mains case).
#import "Basic";
#load "shared.jai";

main :: () {
    fonts := 2;
    sizes := shared_count();
    print("% %\n", fonts, sizes);
}
