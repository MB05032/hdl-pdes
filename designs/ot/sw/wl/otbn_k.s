/* OTBN kernel: 64 rounds of 256-bit add/xor/multiply-accumulate on WDRs. */
.section .text.start
.globl main
main:
  bn.xor  w31, w31, w31
  bn.addi w1, w31, 123
  bn.addi w2, w31, 456
  loopi 64, 4
    bn.add  w1, w1, w2
    bn.xor  w2, w2, w1
    bn.mulqacc.wo.z w3, w1.0, w2.1, 0
    bn.add  w2, w2, w3
  ecall
