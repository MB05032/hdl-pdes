/* Ibex boots at 0x8000 + 0x80. At reset only the first 2 KiB of ROM are executable
   (ibex_pmp_reset.svh) and MMWP denies anything without a PMP entry, so open the rest
   of ROM and main SRAM first. SRAM words are written before they are read (ECC). */
  .section .vectors, "ax"
  .option norvc
  .global _vectors
_vectors:
  .rept 32
  j _trap
  .endr
  j _start                       /* 0x80: reset */
  .section .text.start, "ax"
_trap:
  li t0, 0x40000000              /* print '!' then spin */
  li t1, '!'
  sw t1, 0x1c(t0)
1: j 1b
_start:
  li t0, 0x04003fff              /* SRAM 0x1000_0000, 128 KiB, NAPOT */
  csrw pmpaddr3, t0
  li t0, 0x00002fff              /* ROM 0x8000, 32 KiB, NAPOT */
  csrw pmpaddr4, t0
  li t0, 0x1f000000              /* entry 3: NAPOT RWX */
  csrs pmpcfg0, t0
  li t0, 0x1d                    /* entry 4: NAPOT RX */
  csrs pmpcfg1, t0
  la t0, _bss_start
  la t1, _bss_end
1: bgeu t0, t1, 2f
  sw zero, 0(t0)
  addi t0, t0, 4
  j 1b
2: la t0, _stack_bot
  la t1, _stack_top
3: bgeu t0, t1, 4f
  sw zero, 0(t0)
  addi t0, t0, 4
  j 3b
4: la sp, _stack_top
  call main
5: j 5b
