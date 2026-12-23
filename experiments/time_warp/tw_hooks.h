// Undo-log hooks called from the (gated) Verilator models
#pragma once
#include <cstdint>
#include <cstdlib>
#include <cstring>
struct TwLog {
  uint64_t* chg = nullptr;                    // changed 32-byte blocks of the tracked area
  uint8_t* m = nullptr; uint32_t mn = 0, mcap = 0;   // old values of memory elements, each followed by {offset, size}
  char* root = nullptr; bool on = false;
};
extern thread_local TwLog* twl;
static inline void tw_chg(uint32_t blk) { twl->chg[blk >> 6] |= 1ULL << (blk & 63); }
__attribute__((noinline)) void tw_grow(TwLog* L);
static inline void tw_mem(const void* p, uint32_t n) {
  TwLog* const L = twl;
  if (!L->on) return;
  const uint32_t pad = (n + 7) & ~7u;
  if (__builtin_expect(L->mn + pad + 8 > L->mcap, 0)) tw_grow(L);
  memcpy(L->m + L->mn, p, n);
  uint32_t h[2] = {(uint32_t)((const char*)p - L->root), n};
  memcpy(L->m + L->mn + pad, h, 8);
  L->mn += pad + 8;
}
