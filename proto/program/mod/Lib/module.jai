#import "Basic";
gfx :: #import "Lib/gfx";

lib_name :: () -> string { return gfx.backend_name(); }
