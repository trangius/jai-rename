#import "Basic";
#if OS != .PS5  Text :: #import "String";     // a name and an #if on one line
#if OS == .PS5 {
    Files :: #import "File";
} else #if OS == .NN_SWITCH {
    Files :: #import "File";
} else {
    Files :: #import "File_Utilities";        // in the last branch of three
    #import "Math";
}
#if OS == .PS5  #import "Random";
else            #import "Sort";               // in an `else` without braces
#load "kit.jai";
#load "pen/pen.jai";
#if OS == .PS5 {
    #load "pen/console.jai";
} else {
    #load "pen/desk.jai";
}
