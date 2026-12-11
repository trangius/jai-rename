#module_parameters (SPEED := DEFAULT_SPEED)() {
    speed_t :: enum { SLOW; FAST; }
    DEFAULT_SPEED :: speed_t.SLOW;
}
#import "Basic";
clock :: #import "Kit/clock";
#load "kit.jai";
#if SPEED == .FAST  #load "fast.jai";       // a #load that does not start its line
#load "theme/theme.jai";
#if SPEED == .SLOW
    #load "theme/slow.jai";                 // under an #if that is written on the line above
