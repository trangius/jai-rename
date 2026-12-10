#module_parameters(FANCY := false);
#import "Basic";
text :: (s: string, size := 12) -> int { return s.count + size; }
text :: (n: int) -> int { return n; }
point_t :: struct { x, y: int; label: string; }
kind_t :: enum { RED; GREEN; }
twice :: (v: $T) -> T { return v + v; }
with_twice :: (body: Code) #expand { #insert body; #insert body; }
add_point :: (p: point_t, q: point_t) -> point_t { r: point_t; r.x = p.x + q.x; return r; }
#if FANCY { fancy :: () -> int { return text("fancy"); } }
else      { plain :: () -> int { return text("plain"); } }
