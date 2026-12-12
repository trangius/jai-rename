kit_version :: () -> int { return 2; }

total :: () -> int {
    bag: bag_t;
    bag.items = .[1, 2, 3];
    sum := 0;
    for bag  sum += it;
    size := vec_t.{1, 1} + vec_t.{2, 2};
    bump();
    return sum + report("total") + button("ok").id + LIMIT + default_width() + cast(int) size.x;
}

// `counter is looked up where rest_bump is called: in a program that imports Kit without a name.
rest_bump :: () #expand { `counter += 1; }
