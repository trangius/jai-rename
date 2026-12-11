#import "Basic";
#load "gfx/a.jai"; #load "gfx/b.jai";
#if OS == .MACOS {
    #if CPU == .ARM64 {
        #load "gfx/c.jai";
    }
}
#if OS == .WINDOWS {
    #load "core.jai";
} else {
    #load "gfx/d.jai";
}
#if OS == .PS5  #load "gfx/e.jai";
else            #import "String";
