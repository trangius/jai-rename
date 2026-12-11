theme_age   :: () -> int { return clock.now() * 2; }    // clock is Kit's name for Kit/clock
theme_scale :: () -> int { return kit_scale(); }        // a name of Kit: the new module must import Kit
