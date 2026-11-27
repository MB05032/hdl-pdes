// Shared helpers for the Earl Grey benchmark workloads (designs/ot/sw/wl/*.c).
// Register offsets: OpenTitan Earlgrey-PROD-M6 hjson (auto interrupt/alert registers first).
#pragma once
#include <stdint.h>
#define R32(a) (*(volatile uint32_t *)(a))
#define UART 0x40000000u
#define GPIO 0x40040000u
#define TIMER 0x40100000u
#define PINMUX 0x40460000u
#define AES 0x41100000u
#define HMAC 0x41110000u
#define KMAC 0x41120000u
#define OTBN 0x41130000u
#define CSRNG 0x41150000u
#define ENTROPY 0x41160000u
#define EDN0 0x41170000u
#define EDN1 0x41180000u
#define MB4_T 6u
#define MB4_F 9u

static inline void putc_(int c) {
  while (R32(UART + 0x14) & 1) {}   // STATUS.txfull
  R32(UART + 0x1c) = c;
}
static inline void puts_(const char *s) { while (*s) putc_(*s++); }
static inline void puthex(uint32_t v, int n) {
  for (int i = n - 1; i >= 0; i--) putc_("0123456789abcdef"[(v >> (4 * i)) & 15]);
}
// Poll until (reg & mask) == want; on timeout print "T<id>" and return 0.
static inline int waitfor(uint32_t a, uint32_t mask, uint32_t want, int id) {
  for (uint32_t n = 0; n < 3000; n++)
    if ((R32(a) & mask) == want) return 1;
  putc_('T'); puthex(id, 2); putc_('\n');
  return 0;
}
static inline void io_init(uint32_t nco) {
  R32(PINMUX + 0x288 + 4 * 26) = 45;                              // IOC4 <- uart0 tx
  for (int i = 0; i < 7; i++) R32(PINMUX + 0x288 + 4 * (15 + i)) = 3 + i;  // IOB6.. <- gpio0..
  R32(UART + 0x10) = (nco << 16) | 1;                             // CTRL: nco, tx
  R32(GPIO + 0x20) = 0x7f;                                        // DIRECT_OE
  R32(TIMER + 0x10c) = (1u << 16);                                // CFG0: step 1
  R32(TIMER + 0x4) = 1;                                           // CTRL: active
}
static inline uint32_t sha256_hmac(const uint32_t *p, int n) {
  R32(HMAC + 0x10) = (1u << 1) | (1u << 5);   // CFG: sha_en, SHA2_256
  R32(HMAC + 0x14) = 1;                       // CMD: hash_start
  for (int i = 0; i < n; i++) {
    while (R32(HMAC + 0x18) & 4) {}           // STATUS.fifo_full
    R32(HMAC + 0x1000) = p[i];
  }
  R32(HMAC + 0x14) = 2;                       // CMD: hash_process
  waitfor(HMAC + 0x0, 1, 1, 0x10);            // INTR_STATE.hmac_done
  R32(HMAC + 0x0) = 1;
  uint32_t d = R32(HMAC + 0xa4);
  R32(HMAC + 0x10) = 0;
  return d;
}
static inline uint32_t xorshift(uint32_t x) { x ^= x << 13; x ^= x >> 17; x ^= x << 5; return x; }
