kit_ok :: () -> bool {
    assert(!plat.ready || pen_width() > 0);     // a pointer read as a bool
    if plat.ready  return false;
    wide: s64 = plat.small;                     // a number made wider
    sum := plat.small + wide;
    any: Any = plat.count;
    back := -plat.small;                        // an operator or a cast that is written out
    bits := ~plat.small;
    where := *plat.count;
    byte: u8 = xx plat.count;
    half := cast(float) plat.count / 2;
    return back < 0 && bits != 0 && where != null && byte == 3 && half > 1 && sum > 0 && any.type != null;
}
