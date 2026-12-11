pen_width :: () -> int {
    widths := int.[3, 1, 2];
    quick_sort(widths, (a, b) => a - b);
    parts := Text.split("a b", " ");
    return widths[0] + parts.count + cast(int) Files.file_exists("pen") + cast(int) floor(2.5);
}
