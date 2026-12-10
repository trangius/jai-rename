// Reaches Kit by a name.
#import "Basic";
kit :: #import "Kit";

main :: () {
    u: kit.ui_t;
    kit.kit_begin(*u, "app");
    r := kit.kit_box(*u, 3, 4);
    line := kit.rect_t.{2, 2, kit.draw_kind_t.LINE};
    kit.draw_rect(*u.frame, line);
    boxes := kit.rect_t.[.{1, 1, .FILL}, line];
    half := 0.5 * kit.DRAW_LIMIT;       // the compiler puts 8 here: no identifier tells of the use
    print("% % % % %\n", kit.kit_total(*u), kit.draw_area(r), kit.DRAW_LIMIT, boxes.count, half);
    print("% % %\n", kit.kit_corner(), kit.kit_twice(2), kit.draw_area_twice(r));
    #if OS == .WINDOWS  print("% %\n", kit.draw_area(r), u.label);      // no build compiles this
}
