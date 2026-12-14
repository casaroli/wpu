/* Ibex simple_system (Verilator): 1 MiB of RAM at 0x100000, one-cycle access.
   Code, data, the heap (newlib's malloc and the runtimes' pools) and a 64 KiB stack
   at the top. Used by tools/riscv/compare.py. */
OUTPUT_ARCH(riscv)
ENTRY(_reset)

MEMORY
{
    ram : ORIGIN = 0x00100000, LENGTH = 0x100000
}

_stack_size = 0x10000;

SECTIONS
{
    .vectors : { KEEP(*(.vectors)) } > ram
    .text : { *(.text.reset) *(.text .text.*) } > ram
    .rodata : ALIGN(8) { *(.srodata .srodata.*) *(.rodata .rodata.*) } > ram
    .data : ALIGN(8) {
        *(.data .data.*)
        __global_pointer$ = . + 0x800;
        *(.sdata .sdata.*)
    } > ram
    .bss (NOLOAD) : ALIGN(8) {
        _bss_start = .;
        *(.sbss .sbss.*) *(.bss .bss.*) *(COMMON)
        . = ALIGN(8);
        _bss_end = .;
    } > ram
    _heap_start = .;
    _stack_bottom = ORIGIN(ram) + LENGTH(ram) - _stack_size;
    _heap_end = _stack_bottom;
    _stack_top = ORIGIN(ram) + LENGTH(ram);
    ASSERT(_heap_start < _heap_end, "no room for the heap")
}
