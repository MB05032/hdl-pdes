// Simulation models: what a net value is and how a cell is evaluated. The sequential
// and Time Warp kernels are templates over a model, so the same PDES machinery runs
// gate-level netlists (GateModel: 1-bit, 3-valued) and word-level RTL netlists
// (WordModel: up to 64-bit words, 2-state, yosys coarse-grain cells and memories).
#pragma once
#include <bit>
#include <cstdio>

#include "common.h"

namespace hp {

// Per-net kernel state. For the gate model this packs into 8 bytes.
template <class V>
struct NetStateT {
  V val, oldv, proj;  // current value, value before this timestep, last scheduled value
  uint8_t info;       // bits 0-6: driver delay, bit 7: read by a cell in this LP (TW)
  uint32_t stamp;     // timestep in which val last changed
  uint8_t delay() const { return info & 0x7f; }
  bool localReader() const { return info & 0x80; }
};

// Value a net had at the start of the current timestep (what a flop samples).
template <class NS>
inline auto preVal(const NS& s, uint32_t step) { return s.stamp == step ? s.oldv : s.val; }

template <class NS>
inline bool clockEdge(const NS& c, uint32_t step, bool negedge) {
  uint8_t from = negedge ? 1 : 0;
  return c.stamp == step && c.oldv == from && c.val == (from ^ 1);
}

struct GateModel {
  using V = uint8_t;
  static V init(const Netlist& nl, uint32_t n, bool xinit) {
    return nl.constVal[n] >= 0 ? (V)nl.constVal[n] : (xinit ? LX : L0);
  }
  static V stim(const Netlist& nl, const Stimulus& s, uint32_t i, Time t) {
    return s.value(nl, i, t);
  }
  // Evaluate cell gi. Returns false if it produces no new output; otherwise sets the
  // driven net and its new value.
  template <class NS>
  static bool eval(const Netlist& nl, uint32_t gi, const NS* ns, uint32_t step, uint32_t& out,
                   V& nv) {
    const Gate& g = nl.gates[gi];
    const uint32_t* in = nl.in(g);
    out = g.out;
    if (isFlop(g.type)) {
      if (!clockEdge(ns[in[1]], step, g.type == G_DFFN)) return false;
      nv = preVal(ns[in[0]], step);
      return true;
    }
    nv = evalComb(g, in, [ns](uint32_t x) { return ns[x].val; });
    return true;
  }
  template <class NS>
  static void dumpPO(const Netlist& nl, const NS* ns, FILE* f) {
    for (auto o : nl.outputs) fputc("01x"[ns[o].val], f);
  }
};

inline uint64_t wmask(unsigned w) { return w >= 64 ? ~0ull : ((1ull << w) - 1); }
inline uint64_t sext(uint64_t v, unsigned w, bool s) {
  if (s && w > 0 && w < 64 && ((v >> (w - 1)) & 1)) v |= ~wmask(w);
  return v;
}

struct WordModel {
  using V = uint64_t;
  static V init(const Netlist& nl, uint32_t n, bool) { return nl.wInit[n]; }
  static V stim(const Netlist& nl, const Stimulus& s, uint32_t i, Time t) {
    uint32_t net = nl.inputs[i];
    if (nl.clockIndex[net] >= 0 || (int64_t)net == nl.resetNet) return s.value(nl, i, t);
    // Same per-bit values as the gate-level netlist of the same design.
    const int64_t cycle = s.cycleOf(nl, i, t);
    const unsigned w = nl.width[net];
    uint64_t v = 0;
    for (unsigned b = 0; b < w;) {
      const uint64_t bit = nl.inputBitBase[i] + b;
      const unsigned off = bit & 63, take = std::min(64 - off, w - b);
      v |= ((s.group(bit >> 6, cycle) >> off) & wmask(take)) << b;
      b += take;
    }
    return v;
  }

  // Operand value (width <= 64). `get` maps a net to the value to use.
  template <class G>
  static uint64_t opv(const Netlist& nl, const WOperand& o, G&& get) {
    if (o.full != UINT32_MAX) return get(o.full);
    uint64_t v = 0;
    const WChunk* c = &nl.wchunks[o.c0];
    for (uint32_t j = 0; j < o.nc; j++)
      v |= ((get(c[j].net) >> c[j].lo) & wmask(c[j].w)) << c[j].dst;
    return v;
  }
  // Bits [lo, lo+w) of the operand extended to infinite width: bits below 0 are 0,
  // bits in [width, extTo) copy the sign bit if `sgn`, all other bits are 0.
  template <class G>
  static uint64_t field(const Netlist& nl, const WOperand& o, int64_t lo, unsigned w, bool sgn,
                        int64_t extTo, G&& get) {
    const int64_t hi = lo + w, aw = o.width;
    uint64_t r = 0;
    const int64_t a0 = std::max<int64_t>(lo, 0), a1 = std::min<int64_t>(hi, aw);
    if (a0 < a1) {
      const WChunk* c = &nl.wchunks[o.c0];
      for (uint32_t j = 0; j < o.nc; j++) {
        int64_t s = std::max<int64_t>(a0, c[j].dst), e = std::min<int64_t>(a1, c[j].dst + c[j].w);
        if (s >= e) continue;
        uint64_t bits = (get(c[j].net) >> (c[j].lo + (s - c[j].dst))) & wmask((unsigned)(e - s));
        r |= bits << (s - lo);
      }
    }
    if (sgn && aw > 0) {
      const int64_t s0 = std::max(lo, aw), s1 = std::min(hi, extTo);
      if (s0 < s1 && field(nl, o, aw - 1, 1, false, 0, get))
        r |= wmask((unsigned)(s1 - s0)) << (s0 - lo);
    }
    return r;
  }

  template <class NS>
  static bool eval(const Netlist& nl, uint32_t gi, const NS* ns, uint32_t step, uint32_t& out,
                   V& nv) {
    const Gate& g = nl.gates[gi];
    const WCell& c = nl.wcells[gi];
    const WOperand* op = &nl.wops[c.op0];
    auto cur = [ns](uint32_t n) { return ns[n].val; };
    out = g.out;
    switch (g.type) {
      case W_DFF:
      case W_DFFN:
        if (!clockEdge(ns[nl.gateIn[g.in0]], step, g.type == W_DFFN)) return false;
        nv = opv(nl, op[0], [ns, step](uint32_t n) { return preVal(ns[n], step); });
        return true;
      case W_MEMWR: {
        if (!clockEdge(ns[nl.gateIn[g.in0]], step, false)) return false;
        auto pre = [ns, step](uint32_t n) { return preVal(ns[n], step); };
        const WMem& m = nl.mems[c.mem];
        uint64_t en = opv(nl, op[2], pre);
        if (!en) return false;
        uint64_t idx = opv(nl, op[0], pre) - (uint64_t)m.offset;
        if (idx >= m.size) return false;
        out = m.base + (uint32_t)idx;
        nv = (ns[out].proj & ~en) | (opv(nl, op[1], pre) & en);
        return true;
      }
      case W_MEMRD: {
        const WMem& m = nl.mems[c.mem];
        uint64_t idx = opv(nl, op[0], cur) - (uint64_t)m.offset;
        nv = idx < m.size ? ns[m.base + idx].val : 0;
        return true;
      }
      default:
        nv = comb(nl, g.type, c, op, cur) & wmask(c.yw);
        return true;
    }
  }

  template <class G>
  static uint64_t comb(const Netlist& nl, uint8_t type, const WCell& c, const WOperand* op,
                       G&& get) {
    const unsigned yw = c.yw;
    const unsigned aw = op[0].width;
    auto A = [&]() { return opv(nl, op[0], get); };
    auto B = [&]() { return opv(nl, op[1], get); };
    auto eA = [&]() { return sext(A(), aw, c.sa); };
    auto eB = [&]() { return sext(B(), op[1].width, c.sb); };
    const bool ss = c.sa && c.sb;
    // Shift amount, clamped so that "shift everything out" stays representable.
    auto amount = [&](bool sgn) -> int64_t {
      uint64_t b = B();
      int64_t v = sgn ? (int64_t)sext(b, op[1].width, true) : (int64_t)std::min<uint64_t>(b, 1u << 30);
      return std::clamp<int64_t>(v, -(1 << 30), 1 << 30);
    };
    switch (type) {
      case W_BUF: return A();
      case W_POS: return eA();
      case W_NOT: return ~eA();
      case W_NEG: return 0 - eA();
      case W_LNOT: return A() == 0;
      case W_RAND: return A() == wmask(aw);
      case W_ROR: return A() != 0;
      case W_RXOR: return std::popcount(A()) & 1;
      case W_RXNOR: return !(std::popcount(A()) & 1);
      case W_AND: return eA() & eB();
      case W_OR: return eA() | eB();
      case W_XOR: return eA() ^ eB();
      case W_XNOR: return ~(eA() ^ eB());
      case W_ADD: return eA() + eB();
      case W_SUB: return eA() - eB();
      case W_MUL: return eA() * eB();
      case W_DIV:
      case W_MOD: {
        // Division by zero is X in Verilog; this 2-state model returns all ones / A.
        uint64_t a = eA(), b = eB();
        if (b == 0) return type == W_DIV ? ~0ull : a;
        if (ss) {
          int64_t sa = (int64_t)a, sb = (int64_t)b;
          if (sb == -1) return type == W_DIV ? 0 - a : 0;
          return (uint64_t)(type == W_DIV ? sa / sb : sa % sb);
        }
        a = A(); b = B();
        return type == W_DIV ? a / b : a % b;
      }
      case W_SHL: {
        int64_t s = amount(false);
        return s >= yw ? 0 : field(nl, op[0], -s, yw, c.sa, INT64_MAX, get);
      }
      case W_SHR:
      case W_SSHR: {
        // A is extended to max(A, Y) width (sign-extended if signed), then shifted;
        // $sshr of a signed operand shifts in copies of the sign bit.
        int64_t s = amount(false);
        int64_t w = std::max<int64_t>(aw, yw);
        int64_t extTo = (type == W_SSHR && c.sa) ? INT64_MAX : w;
        return field(nl, op[0], s, yw, c.sa, extTo, get);
      }
      case W_SHIFT: {
        int64_t s = amount(c.sb);
        int64_t w = std::max<int64_t>(aw, yw);
        return field(nl, op[0], s, yw, c.sa, s < 0 ? INT64_MAX : w, get);
      }
      case W_SHIFTX: return field(nl, op[0], amount(c.sb), yw, false, aw, get);
      case W_EQ: return ss ? eA() == eB() : A() == B();
      case W_NE: return ss ? eA() != eB() : A() != B();
      case W_LT: return ss ? (int64_t)eA() < (int64_t)eB() : A() < B();
      case W_LE: return ss ? (int64_t)eA() <= (int64_t)eB() : A() <= B();
      case W_GT: return ss ? (int64_t)eA() > (int64_t)eB() : A() > B();
      case W_GE: return ss ? (int64_t)eA() >= (int64_t)eB() : A() >= B();
      case W_LAND: return A() != 0 && B() != 0;
      case W_LOR: return A() != 0 || B() != 0;
      case W_MUX: return (opv(nl, op[2], get) & 1) ? B() : A();
      case W_PMUX: {
        // one-hot select; with several bits set the lowest wins (X in yosys)
        uint64_t s = opv(nl, op[2], get);
        if (!s) return A();
        return field(nl, op[1], (int64_t)std::countr_zero(s) * yw, yw, false, 0, get);
      }
      case W_BMUX: {
        uint64_t s = opv(nl, op[1], get);
        return field(nl, op[0], (int64_t)std::min<uint64_t>(s, 1u << 24) * yw, yw, false, 0, get);
      }
      default: return 0;
    }
  }

  template <class NS>
  static void dumpPO(const Netlist& nl, const NS* ns, FILE* f) {
    auto cur = [ns](uint32_t n) { return ns[n].val; };
    for (size_t i = 0; i < nl.outputOps.size(); i++) {
      const WOperand& o = nl.wops[nl.outputOps[i]];
      for (unsigned b = 0; b < o.width; b++)
        fputc('0' + (int)field(nl, o, b, 1, false, 0, cur), f);
    }
  }
};

}  // namespace hp
