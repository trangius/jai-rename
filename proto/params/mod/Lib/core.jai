lib_state: struct { width: int; };
lib_set_width :: (w: int) { lib_state.width = w; }
lib_kind :: () -> string { #if FANCY return "fancy"; else return "plain"; }
