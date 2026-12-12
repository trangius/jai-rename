#import "Basic";
done :: #import "Done";

main :: () {
    // In a literal inside a literal the tool looks `done.limit_of` up itself: through Done's `using`.
    pairs: [] done.pair_t = .[.{1, done.limit_of(1)}, .{2, done.limit_of(2)}];
    print("% %\n", pairs, done.limit_of(3));
}
