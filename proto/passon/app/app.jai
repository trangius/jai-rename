#import "Basic";
kit :: #import "Kit";

main :: () {
    w := kit.button("ok");
    w.id += kit.LIMIT;
    b: kit.base_t;
    n := 0;
    kit.twice(#code n += 1);
    print("% % % % % %\n", w.id, w.name, b.id, n, kit.largest(3, 9), kit.report("done"));
    print("% %\n", kit.total(), kit.BUTTON_WIDTH);
    // In a literal inside a literal the tool looks the names up itself.
    bases: [] kit.base_t = .[.{kit.default_width(), "wide"}, .{kit.LIMIT, "limit"}];
    print("%\n", bases);
}
