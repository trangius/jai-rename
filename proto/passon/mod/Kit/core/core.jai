LIMIT :: 10;

base_t :: struct { id: int; name: string; }

counter := 0;

report :: (text: string) -> int {
    counter += 1;
    return counter + clock.now() + secret() + text.count;
}

largest :: (a: $T, b: T) -> T { return ifx a > b then a else b; }

twice :: (code: Code) #expand { #insert code; #insert code; }

// `counter is looked up where bump is called.
bump :: () #expand { `counter += kit_version(); }

default_width :: () -> int { return BUTTON_WIDTH; }

#scope_module
secret :: () -> int { return 3; }
