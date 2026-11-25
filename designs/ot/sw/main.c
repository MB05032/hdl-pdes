// Earl Grey benchmark workload: a CPU kernel in main SRAM, SHA-256 on the HMAC block,
// progress on UART0, a counter on GPIO and the rv_timer running. Runs forever.
#include <stdint.h>
#define R32(a) (*(volatile uint32_t *)(a))
#define UART 0x40000000u
#define GPIO 0x40040000u
#define TIMER 0x40100000u
#define PINMUX 0x40460000u
#define HMAC 0x41110000u

static uint32_t buf[256];

static void putc_(int c) {
  while (R32(UART + 0x14) & 1) {}   // STATUS.txfull
  R32(UART + 0x1c) = c;
}
static void puthex(uint32_t v, int n) {
  for (int i = n - 1; i >= 0; i--) putc_("0123456789abcdef"[(v >> (4 * i)) & 15]);
}

static uint32_t sha256(const uint32_t *p, int n) {
  R32(HMAC + 0x10) = (1u << 1) | (1u << 5);   // CFG: sha_en, SHA2_256
  R32(HMAC + 0x14) = 1;                       // CMD: hash_start
  for (int i = 0; i < n; i++) {
    while (R32(HMAC + 0x18) & 4) {}           // STATUS.fifo_full
    R32(HMAC + 0x1000) = p[i];
  }
  R32(HMAC + 0x14) = 2;                       // CMD: hash_process
  while (!(R32(HMAC + 0x0) & 1)) {}           // INTR_STATE.hmac_done
  R32(HMAC + 0x0) = 1;
  uint32_t d = R32(HMAC + 0xa4);
  R32(HMAC + 0x10) = 0;
  return d;
}

int main(void) {
  R32(PINMUX + 0x288 + 4 * 26) = 45;                              // IOC4 <- uart0 tx
  for (int i = 0; i < 7; i++) R32(PINMUX + 0x288 + 4 * (15 + i)) = 3 + i;  // IOB6.. <- gpio0..
  R32(UART + 0x10) = (0x4000u << 16) | 1;                         // CTRL: nco, tx
  R32(GPIO + 0x20) = 0x7f;                                        // DIRECT_OE
  R32(TIMER + 0x10c) = (1u << 16);                                // CFG0: step 1
  R32(TIMER + 0x4) = 1;                                           // CTRL: active
  uint32_t x = 0x12345678;
  for (int i = 0; i < 256; i++) { x ^= x << 13; x ^= x >> 17; x ^= x << 5; buf[i] = x; }
  for (uint32_t it = 0;; it++) {
    for (int i = 1; i < 64; i++) {               // insertion sort of a window
      uint32_t v = buf[i], j = i;
      while (j > 0 && buf[j - 1] > v) { buf[j] = buf[j - 1]; j--; }
      buf[j] = v;
    }
    uint32_t d = sha256(buf, 64);
    for (int i = 0; i < 256; i++) buf[i] = (buf[i] * 2654435761u) ^ d ^ (buf[(i + 1) & 255] >> 3);
    R32(GPIO + 0x14) = it;
    puthex(it, 4); putc_(' '); puthex(d, 8); putc_(' '); puthex(R32(TIMER + 0x110), 8); putc_('\n');
  }
}
