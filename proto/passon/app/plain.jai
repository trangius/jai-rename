#import "Basic";
#import "Kit";

main :: () {
    size := vec_t.{1, 2} + vec_t.{3, 4};
    bag: bag_t;
    bag.items = .[1, 2, 3];
    sum := 0;
    for bag  sum += it;
    bump();
    rest_bump();
    w := button("plain");
    print("% % % % %\n", size, sum, counter, w.id, report("done") + LIMIT);
}
