BUTTON_WIDTH :: 80;

widget_t :: struct { using base: base_t; size: vec_t; }

button :: (name: string) -> widget_t {
    w: widget_t;
    w.id = report(name);
    w.name = name;
    w.size = vec_t.{1, 2} + vec_t.{xx BUTTON_WIDTH, xx LIMIT};
    return w;
}
