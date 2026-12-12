vec_t :: struct { x, y: float; }

operator + :: (a: vec_t, b: vec_t) -> vec_t { return .{a.x + b.x, a.y + b.y}; }

bag_t :: struct { items: [3] int; }

for_expansion :: (bag: *bag_t, body: Code, flags: For_Flags) #expand {
    for item, index: bag.items {
        `it := item;
        `it_index := index;
        #insert body;
    }
}
