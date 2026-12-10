// Reaches Kit without a name.
#import "Basic";
#import "Kit";

label_of :: (u: *ui_t) -> string { return u.label; }      // the app's own parameter of a type of Kit's

main :: () {
    u: ui_t;
    kit_begin(*u, "plain");
    draw_rect(*u.frame, rect_t.{1, 2, .FILL} + rect_t.{1, 1, .FILL});
    print("% % %\n", kit_total(*u), draw_sorted(*u.frame).count, label_of(*u));
}
