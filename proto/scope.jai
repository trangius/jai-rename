// Jai 0.3: first-class Scope, #scope_bind, new-style for_expansion, `using Macro()`, defer,scope, dot-less literals.
#import "Basic";

counter := 3;                         // global; Beta reads it through a Scope
total   :: 10;                        // global; a macro's `using` brings in a local of this name
R :: struct { x, w: float; }
H :: struct { box: R; n: int; }
bag_t :: struct { items: [4] int; }

for_expansion :: (b: *bag_t, body: Code, flags: For_Flags, iterators: Scope, body_scope: Scope) #expand {
    for i: 0..b.items.count-1 {
        it := b.items[i];
        it_index := i;
        #scope_bind(iterators)(it, it_index);
        #insert,scope(body_scope) body;
    }
}

Alpha :: (c1 := #scope_caller) #expand {
    counter := 19;                    // a local that hides the global for Beta's c2
    Beta(c1);
}
Beta :: (c1: Scope, c2 := #scope_caller) #expand {
    print("% %\n", c1.counter, c2.counter);
}

Totals :: () -> Scope #expand {
    total := 7;
    s :: #scope_make(#scope_parent());
    #scope_bind(s)(total);
    return,macro_constant s;
}

Later :: (cs := #scope_caller) #expand {
    defer,scope(cs) print("done %\n", counter);
}

Bail :: () #expand { if counter > 100  return,invoker; }

nested :: (lb: R) -> H {
    h: H = {box = {lb.x + lb.w, 2}, n = 1};
    hs: [] H = [{box = {lb.w, lb.x}, n = 2}];
    return {box = {lb.x, lb.w}, n = hs.count};
}

main :: () {
    Alpha();
    Later();
    Bail();
    where :: #scope_ident(counter);
    print("%\n", where.counter + total);
    {
        using Totals();
        print("%\n", total);          // the macro's local, not the global
    }
    bag: bag_t;
    for entry: bag  print("% %\n", entry, counter);
    print("%\n", nested({1, 2}));
}
