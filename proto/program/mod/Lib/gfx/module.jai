#module_parameters ()(GPU := DEFAULT_GPU) {
    gpu_t :: enum { SOFT; GL; }
    DEFAULT_GPU :: gpu_t.SOFT;
}

#if GPU == .GL    #load "gl.jai";
#if GPU == .SOFT  #load "soft.jai";
#load "text/text.jai";
