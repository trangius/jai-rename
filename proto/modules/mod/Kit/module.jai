// A module whose folder draw/ is to become a module of its own (test.py, the modules cases).
#module_parameters (SCALE := 2);
#import "Basic";
#import "String";
#if OS != .PS5 {
    #import "Sort";
}

#load "kit.jai";
#load "draw/shapes.jai";
#load "draw/frame.jai";
