frame_t :: struct { rects: [..] rect_t; owner: *ui_t; }

draw_frame_begin :: (frame: *frame_t) {
    array_reset(*frame.rects);
    if frame.owner  kit_note(join("frame of ", frame.owner.label));
}

for_expansion :: (frame: *frame_t, body: Code, flags: For_Flags) #expand {
    for i: 0..frame.rects.count-1 {
        `it := frame.rects[i];
        `it_index := i;
        #insert body;
    }
}

#load "area.jai";
