OUTPUT_ARCH(riscv)
ENTRY(_start)
MEMORY { SRAM (rwx) : ORIGIN = DEFINED(bridge_address) ? bridge_address : 0x20000, LENGTH = 32K }
PHDRS { code PT_LOAD FLAGS(5); data PT_LOAD FLAGS(6); }
SECTIONS {
    .text : { KEEP(*(.text.entry)) *(.text .text.*) } > SRAM :code
    .rodata : { *(.rodata .rodata.*) *(.srodata .srodata.*) } > SRAM :code
    .data : { *(.data .data.*) *(.sdata .sdata.*) } > SRAM :data
    __global_pointer$ = ADDR(.data) + 0x800;
    .bss (NOLOAD) : {
        . = ALIGN(8); __bss_start = .;
        *(.bss .bss.*) *(.sbss .sbss.*) *(COMMON)
        . = ALIGN(8); __bss_end = .;
    } > SRAM :data
    __stack_top = ORIGIN(SRAM) + LENGTH(SRAM);
    ASSERT(__bss_end <= __stack_top - 4096, "SRAM overflow: need 4 KiB stack")
    /DISCARD/ : { *(.eh_frame*) *(.comment) }
}
