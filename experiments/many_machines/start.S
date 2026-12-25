  .section .text.start, "ax"
  .globl _start
_start:
  li t0, 0x6000
  csrs mstatus, t0
  la t0, trap
  csrw mtvec, t0
  csrr a0, mhartid
  li sp, 0x80100000
  slli t1, a0, 14
  sub sp, sp, t1
  j prog
  .align 2
trap:
  j trap
