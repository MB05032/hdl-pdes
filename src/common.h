// Shared definitions: logic values, gate evaluation, stimulus, signatures.
#pragma once
#include <chrono>
#include <cstdint>
#include <algorithm>
#include <limits>
#include <vector>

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

// Deterministic primary-input stimulus over one or more clocks.
//
// Clock c (index into Netlist::clocks; 0 = primary) has half period H(c) =
// halfPeriod * ratio[c]. Its phase k = t / H(c): the clock is k & 1, so it rises at odd
// phases and falls at even ones. Each data input belongs to a clock domain
// (Netlist::inputDomain) and takes new random values at that clock's falling edges
// (even phases), for that domain's cycle k / 2. Reset follows the primary clock and is
// asserted long enough to cover `resetCycles` cycles of the slowest clock. A single
// clock with ratio 1 gives the original single-clock schedule.
struct Stimulus {
  Time halfPeriod = 10;          // base half period (a clock with ratio 1)
  uint64_t seed = 1;
  uint32_t resetCycles = 4;
  std::vector<uint32_t> ratio;   // per clock; empty = all 1

  Time H(int c) const {
    return halfPeriod * (Time)(c >= 0 && c < (int)ratio.size() ? ratio[c] : 1);
  }
  Time maxH(const Netlist& nl) const {
    Time m = H(0);
    for (size_t c = 0; c < nl.clocks.size(); c++) m = std::max(m, H((int)c));
    return m;
  }
  // Reset is released after this many primary-clock cycles.
  int64_t resetCycles0(const Netlist& nl) const {
    Time h0 = H(0), hm = maxH(nl);
    return (int64_t)resetCycles * ((hm + h0 - 1) / h0);
  }
  // Clock whose edges drive input idx: the clock itself, the primary clock for
  // reset, else the input's domain.
  int inputClock(const Netlist& nl, uint32_t idx) const {
    uint32_t net = nl.inputs[idx];
    if (nl.clockIndex[net] >= 0) return nl.clockIndex[net];
    if ((int64_t)net == nl.resetNet) return 0;
    return nl.inputDomain[idx];
  }
  // Does input idx change at time t?
  bool changesAt(const Netlist& nl, uint32_t idx, Time t) const {
    uint32_t net = nl.inputs[idx];
    int c = inputClock(nl, idx);
    Time h = H(c);
    if (t % h) return false;
    return nl.clockIndex[net] >= 0 || ((t / h) & 1) == 0;
  }
  // Data cycle of input idx at a time where it changes.
  int64_t cycleOf(const Netlist& nl, uint32_t idx, Time t) const {
    return (t / H(inputClock(nl, idx))) >> 1;
  }
  // Value of 1-bit input idx at a time t where it changes (gate level; clock; reset).
  uint8_t value(const Netlist& nl, uint32_t idx, Time t) const {
    uint32_t net = nl.inputs[idx];
    int c = nl.clockIndex[net];
    if (c >= 0) return (uint8_t)((t / H(c)) & 1);
    int64_t cycle = cycleOf(nl, idx, t);
    if ((int64_t)net == nl.resetNet)
      return (uint8_t)(cycle < resetCycles0(nl) ? nl.resetActive : !nl.resetActive);
    uint64_t bit = nl.inputBitBase.empty() ? idx : nl.inputBitBase[idx];
    return (uint8_t)((group(bit >> 6, cycle) >> (bit & 63)) & 1);
  }
  // Random data bits for global input bits [64g, 64g + 64) during `cycle`. Bit i of the
  // stimulus is bit (i % 64) of group(i / 64), so gate-level netlists (one input per
  // bit) and word-level netlists (multi-bit inputs) see identical values.
  uint64_t group(uint64_t g, int64_t cycle) const {
    return mix64(seed * 0xff51afd7ed558ccdull ^ (g << 32) ^ (uint64_t)cycle);
  }
  // First stimulus time strictly after t among the given clocks.
  template <class C>
  Time next(Time t, const C& clocks) const {
    Time best = kTimeInf;
    for (int c : clocks) {
      Time h = H(c);
      best = std::min(best, (t / h + 1) * h);
    }
    return best;
  }
  // Last stimulus time strictly before t among the given clocks (0 if none).
  template <class C>
  Time prev(Time t, const C& clocks) const {
    Time best = 0;
    for (int c : clocks) {
      Time h = H(c);
      if (t > 0) best = std::max(best, ((t - 1) / h) * h);
    }
    return best;
  }
  // First edge of clock c with the given polarity strictly after t.
  Time nextEdge(Time t, int c, bool falling) const {
    Time h = H(c);
    int64_t k = t / h + 1;
    if ((k & 1) == (falling ? 1 : 0)) k++;
    return k * h;
  }
};

inline double nowSec() {
  using namespace std::chrono;
  return duration<double>(steady_clock::now().time_since_epoch()).count();
}

}  // namespace hp
