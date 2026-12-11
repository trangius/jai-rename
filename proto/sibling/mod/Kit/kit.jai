kit_scale :: () -> int { return ifx SPEED == .FAST then 2 else 1; }
kit_age :: () -> int {
    age := 1;       // no clash with theme_age, which is written theme.age here
    return clock.now() + theme_age() + age;
}
