# binfmt_misc as a module for the board's kernel (PYNQ 3.0, 5.15.19-xilinx-v2022.1,
# which leaves CONFIG_BINFMT_MISC unset). binfmt_misc.c is Linux v5.15.19's
# fs/binfmt_misc.c, unchanged (GPL-2.0). D-069: ./prog.wasm runs on the WPU.
# Build on the board:  make -C /lib/modules/$(uname -r)/build M=$PWD modules
obj-m := binfmt_misc.o
