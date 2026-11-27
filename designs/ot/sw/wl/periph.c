// Workload "periph": bus- and peripheral-heavy. UART at a fast baud rate with RX on (the
// testbench drives random bits on uart_rx), GPIO toggled every iteration, rv_timer read,
// and a sweep of register reads across the peripheral crossbar.
#include "ot.h"
int main(void) {
  io_init(0xffff);                                  // fastest NCO
  R32(UART + 0x10) |= 2;                            // RX on
  uint32_t acc = 0;
  static const uint32_t rd[] = {UART + 0x14, UART + 0x24, GPIO + 0x10, TIMER + 0x110,
                                0x40010000u + 0x14, 0x40080000u + 0x10, 0x40300000u + 0x14,
                                0x40400000u + 0x10, 0x40410000u + 0x10, 0x40420000u + 0x10,
                                0x40460000u + 0x10, 0x40470000u + 0x10};
  for (uint32_t it = 0;; it++) {
    for (int k = 0; k < 16; k++) {
      R32(GPIO + 0x14) = it * 16 + k;
      for (unsigned i = 0; i < sizeof rd / sizeof rd[0]; i++) acc = acc * 33 + R32(rd[i]);
      while (!(R32(UART + 0x14) & 0x20)) acc ^= R32(UART + 0x18);   // drain RX
    }
    puthex(it, 4); putc_(' '); puthex(acc, 8); putc_('\n');
  }
}
