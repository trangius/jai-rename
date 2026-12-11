// A program whose main stands inside an #if: `--build "*.jai"` must build it too.
#import "Basic";
#load "shared.jai";

#if OS != .PS5 {
    main :: () {
        fonts := "two";
        sizes := shared_count();
        print("% %\n", fonts, sizes);
    }
} else {
    main :: () {}
}
