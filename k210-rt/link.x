/* K210, image loaded into SRAM by the boot ROM ISP (or boot2) and entered at its first byte.
   The binary crate provides memory.x: REGION_ALIAS("RAM", ...) plus optional _stack_size. */
INCLUDE memory.x
ENTRY(_start)
PROVIDE(_stack_size = 64K);
PROVIDE(_stack1_size = 64K);

SECTIONS
{
    .text : {
        KEEP(*(.text.start))
        *(.text.trap)
        *(.text .text.*)
    } > RAM
    .rodata : ALIGN(8) { *(.srodata .srodata.*) *(.rodata .rodata.*) } > RAM
    .data : ALIGN(8) {
        PROVIDE(__global_pointer$ = . + 0x800);
        *(.sdata .sdata.*) *(.data .data.*)
    } > RAM
    .bss (NOLOAD) : ALIGN(8) {
        _sbss = .;
        *(.sbss .sbss.*) *(.bss .bss.*) *(COMMON)
        . = ALIGN(8);
        _ebss = .;
    } > RAM
    .stack (NOLOAD) : ALIGN(16) {
        . += _stack_size;
        _stack_top = .;
    } > RAM
    .stack1 (NOLOAD) : ALIGN(16) {
        . += _stack1_size;
        _stack1_top = .;
    } > RAM
    _heap_start = .;
    /DISCARD/ : { *(.eh_frame .eh_frame_hdr) }
}
