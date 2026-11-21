// Shared definitions: logic values, gate evaluation, stimulus, signatures.
#pragma once
#include <chrono>
#include <cstdint>
#include <limits>

#include "netlist.h"

namespace hp {

using Time = int64_t;
constexpr Time kTimeInf = std::numeric_limits<Time>::max() / 4;

// Three-valued logic: 0, 1, X.
constexpr uint8_t L0 = 0, L1 = 1, LX = 2;

inline uint64_t mix64(uint64_t x) {  // splitmix64 finalizer
  x += 0x9e3779b97f4a7c15ull;
  x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ull;
  x = (x ^ (x >> 27)) * 0x94d049bb133111ebull;
  return x ^ (x >> 31);
}

// Order-independent signature of a committed gate-output transition. Summing these
// over a run yields a value independent of processing order, so the sequential
// kernel and any partitioned/optimistic run must agree exactly.
inline uint64_t transitionHash(Time t, uint32_t net, uint64_t v) {
  return mix64((uint64_t)t * 0x100000001b3ull ^ ((uint64_t)net << 2) ^ v ^ (v >> 32) * 0x9e3779b97f4a7c15ull);
}

inline uint8_t lnot(uint8_t a) { return a == LX ? LX : (uint8_t)(a ^ 1); }

// Evaluate a combinational gate. `V` maps a net id to its current value.
template <class V>
inline uint8_t evalComb(const Gate& g, const uint32_t* in, V&& val) {
  switch (g.type) {
    case G_BUF: return val(in[0]);
    case G_NOT: return lnot(val(in[0]));
    case G_AND:
    case G_NAND: {
      uint8_t r = L1;
      for (uint16_t k = 0; k < g.nin; k++) {
        uint8_t v = val(in[k]);
        if (v == L0) { r = L0; break; }
        if (v == LX) r = LX;
      }
      return g.type == G_AND ? r : lnot(r);
    }
    case G_OR:
    case G_NOR: {
      uint8_t r = L0;
      for (uint16_t k = 0; k < g.nin; k++) {
        uint8_t v = val(in[k]);
        if (v == L1) { r = L1; break; }
        if (v == LX) r = LX;
      }
      return g.type == G_OR ? r : lnot(r);
    }
    case G_XOR:
    case G_XNOR: {
      uint8_t r = L0;
      for (uint16_t k = 0; k < g.nin; k++) {
        uint8_t v = val(in[k]);
        if (v == LX) { r = LX; break; }
        r ^= v;
      }
      return g.type == G_XOR ? r : lnot(r);
    }
    case G_ANDNOT: {
      uint8_t a = val(in[0]), b = lnot(val(in[1]));
      if (a == L0 || b == L0) return L0;
      return (a == LX || b == LX) ? LX : L1;
    }
    case G_ORNOT: {
      uint8_t a = val(in[0]), b = lnot(val(in[1]));
      if (a == L1 || b == L1) return L1;
      return (a == LX || b == LX) ? LX : L0;
    }
    case G_MUX: {
      uint8_t s = val(in[2]), a = val(in[0]), b = val(in[1]);
      if (s == L0) return a;
      if (s == L1) return b;
      return a == b ? a : LX;
    }
    default: return LX;
  }
}

// Deterministic primary-input stimulus. Time advances in phases of length H (half a
// clock period). At even phases the clock falls and data inputs take new random
// values for cycle k/2; at odd phases the clock rises. Reset is asserted for the
// first `resetCycles` cycles.
struct Stimulus {
  Time halfPeriod = 10;
  uint64_t seed = 1;
  uint32_t resetCycles = 4;

  // Value of input `idx` (index into Netlist::inputs) during phase `k`.
  uint8_t value(const Netlist& nl, uint32_t idx, int64_t k) const {
    uint32_t net = nl.inputs[idx];
    if ((int64_t)net == nl.clockNet) return (uint8_t)(k & 1);
    int64_t cycle = k >> 1;
    if ((int64_t)net == nl.resetNet)
      return (uint8_t)(cycle < (int64_t)resetCycles ? nl.resetActive : !nl.resetActive);
    return (uint8_t)((group(idx >> 6, cycle) >> (idx & 63)) & 1);
  }
  // Random data bits for global input bits [64g, 64g + 64) during `cycle`. Bit i of the
  // stimulus is bit (i % 64) of group(i / 64), so gate-level netlists (one input per
  // bit) and word-level netlists (multi-bit inputs) see identical values.
  uint64_t group(uint64_t g, int64_t cycle) const {
    return mix64(seed * 0xff51afd7ed558ccdull ^ (g << 32) ^ (uint64_t)cycle);
  }
  // Does input `idx` possibly change at phase k?
  bool changesAt(const Netlist& nl, uint32_t idx, int64_t k) const {
    if ((int64_t)nl.inputs[idx] == nl.clockNet) return true;
    return (k & 1) == 0;
  }
};

inline double nowSec() {
  using namespace std::chrono;
  return duration<double>(steady_clock::now().time_since_epoch()).count();
}

}  // namespace hp
