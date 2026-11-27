// Workload "idle": the CPU sleeps in WFI and wakes on the rv_timer interrupt every
// PERIOD timer ticks (mie.MTIE set, mstatus.MIE clear: wake without a trap), prints a
// short line, and sleeps again. Most cycles nothing but clocks and timers run.
#include "ot.h"
#define PERIOD 10000u
int main(void) {
  io_init(0xffff);
  puts_("S\n");
  asm volatile("csrs mie, %0" ::"r"(1u << 7));
  uint32_t next = R32(TIMER + 0x110) + PERIOD;
  R32(TIMER + 0x11c) = 0;
  R32(TIMER + 0x118) = next;
  R32(TIMER + 0x100) = 1;                           // INTR_ENABLE0
  for (uint32_t it = 0;; it++) {
    while (!(R32(TIMER + 0x104) & 1)) asm volatile("wfi");
    next += PERIOD;
    R32(TIMER + 0x118) = next;
    R32(TIMER + 0x104) = 1;                         // clear
    R32(GPIO + 0x14) = it;
    puthex(it, 4); putc_('\n');
  }
}
