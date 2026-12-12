// Box keeps to itself what it imports by name: a program imports it without a name.
#import "Basic";

#load "inner/inner.jai";

box_size :: () -> int { return inner_size() + 1; }
