// Workload "cpu": CPU and main SRAM only. Insertion sort and mixing over a 1 KiB buffer,
// one short UART line per iteration; every other IP stays idle after boot.
#include "ot.h"
static uint32_t buf[256];
int main(void) {
  io_init(0xffff);
  uint32_t x = 0x12345678;
  for (int i = 0; i < 256; i++) buf[i] = x = xorshift(x);
  for (uint32_t it = 0;; it++) {
    for (int i = 1; i < 128; i++) {
      uint32_t v = buf[i], j = i;
      while (j > 0 && buf[j - 1] > v) { buf[j] = buf[j - 1]; j--; }
      buf[j] = v;
    }
    uint32_t s = 0;
    for (int i = 0; i < 256; i++) { buf[i] = (buf[i] * 2654435761u) ^ (buf[(i + 7) & 255] >> 3); s += buf[i]; }
    puthex(it, 4); putc_(' '); puthex(s, 8); putc_('\n');
  }
}
