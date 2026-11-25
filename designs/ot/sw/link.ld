/* ROM program for the Earl Grey benchmark: code and constants in ROM, data and stack in main SRAM. */
OUTPUT_ARCH(riscv)
ENTRY(_vectors)
MEMORY {
  rom  (rx)  : ORIGIN = 0x00008000, LENGTH = 0x7fe0   /* last 8 words: rom_ctrl digest */
  sram (rwx) : ORIGIN = 0x10000000, LENGTH = 0x20000
}
SECTIONS {
  .vectors : { KEEP(*(.vectors)) } > rom
  .text : { *(.text.start) *(.text*) *(.rodata*) *(.srodata*) } > rom
  .bss (NOLOAD) : { _bss_start = .; *(.sbss*) *(.bss*) *(COMMON) . = ALIGN(4); _bss_end = .; } > sram
  _stack_top = ORIGIN(sram) + LENGTH(sram);
  _stack_bot = _stack_top - 0x1000;
  /DISCARD/ : { *(.data*) *(.sdata*) *(.comment) *(.riscv.attributes) }
}
