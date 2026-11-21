// Netlist representation shared by all kernels: either a gate-level netlist (format
// v1: single-bit nets, 3-valued logic) or a word-level RTL netlist (format v2: nets up
// to 64 bits wide, 2-state, yosys coarse-grain cells).
#pragma once
#include <cstdint>
#include <string>
#include <vector>

namespace hp {

enum GateType : uint8_t {
  G_BUF, G_NOT, G_AND, G_NAND, G_OR, G_NOR, G_XOR, G_XNOR,
  G_ANDNOT,  // A & ~B
  G_ORNOT,   // A | ~B
  G_MUX,     // inputs A B S : S ? B : A
  G_DFF,     // inputs D C : posedge
  G_DFFN,    // inputs D C : negedge
  G_NUM_TYPES,
  // word-level (RTL) cells; see WCell
  W_BUF = G_NUM_TYPES, W_POS, W_NOT, W_NEG, W_LNOT, W_RAND, W_ROR, W_RXOR, W_RXNOR,
  W_AND, W_OR, W_XOR, W_XNOR, W_ADD, W_SUB, W_MUL, W_DIV, W_MOD,
  W_SHL, W_SHR, W_SSHR, W_SHIFT, W_SHIFTX,
  W_EQ, W_NE, W_LT, W_LE, W_GT, W_GE, W_LAND, W_LOR,
  W_MUX, W_PMUX, W_BMUX,
  W_DFF, W_DFFN,  // operands D, CLK
  W_MEMWR,        // operands ADDR, DATA, EN (bit mask), CLK; drives the memory's word nets
  W_MEMRD,        // operand ADDR; reads the memory's word nets (asynchronous read)
  W_NUM_TYPES
};

const char* gateTypeName(GateType t);
// Sequential cells: evaluated only on their clock edge, sampling pre-edge values.
inline bool isFlop(uint8_t t) {
  return t == G_DFF || t == G_DFFN || t == W_DFF || t == W_DFFN || t == W_MEMWR;
}

struct Gate {
  uint8_t type;
  uint8_t delay;   // propagation delay in time units (>= 1)
  uint16_t nin;
  uint32_t out;
  uint32_t in0;    // index into Netlist::gateIn
};

enum class DelayModel { Unit, Typed, Random };

// Word-level operand: a concatenation (LSB first) of net slices.
struct WChunk {
  uint32_t net;
  uint32_t dst;    // bit position in the operand
  uint8_t lo, w;   // slice [lo, lo + w) of the net
};
struct WOperand {
  uint32_t c0;            // first chunk in Netlist::wchunks
  uint32_t nc;            // number of chunks
  uint32_t width;         // total width (may exceed 64 for PMUX/BMUX/shift data inputs)
  uint32_t full;          // net id if the operand is exactly one whole net, else UINT32_MAX
};
struct WCell {
  uint32_t op0;           // first operand in Netlist::wops
  uint8_t nops;
  uint8_t sa, sb;         // A / B signed
  uint8_t yw;             // output width
  int32_t mem;            // memory index (MEMWR / MEMRD), else -1
};
struct WMem {
  uint32_t base, size, width;
  int64_t offset;
};

struct Netlist {
  std::string design;
  bool word = false;                     // word-level (v2) netlist
  uint32_t numNets = 0;
  std::vector<Gate> gates;
  std::vector<uint32_t> gateIn;          // flattened gate inputs
  std::vector<int8_t> constVal;          // per net: -1 = not constant
  std::vector<uint32_t> inputs;          // primary inputs (incl. clock/reset)
  std::vector<std::string> inputNames;
  std::vector<uint32_t> outputs;
  std::vector<std::string> outputNames;
  int64_t clockNet = -1;                 // primary clock (= clocks[0])
  std::vector<uint32_t> clocks;          // clock inputs: nets used as flop clock pins
  std::vector<int32_t> clockIndex;       // per net: index in clocks or -1
  std::vector<int32_t> inputDomain;      // per input: clock index of the flops it feeds
  int64_t resetNet = -1;
  int resetActive = 1;

  // word-level only
  std::vector<uint8_t> width;            // per net (1..64)
  std::vector<uint64_t> wInit;           // per net: constant / memory-init value
  std::vector<uint32_t> inputBitBase;    // per input: index of its bit 0 in the bit-level stimulus
  std::vector<WCell> wcells;             // parallel to gates
  std::vector<WOperand> wops;
  std::vector<WChunk> wchunks;
  std::vector<WMem> mems;
  std::vector<uint32_t> outputOps;       // per output port: operand
  std::vector<uint32_t> outputWidth;
  std::vector<std::string> cellPath;     // optional: hierarchical instance path per cell
  std::vector<std::string> netName;      // optional: public name per net

  // derived
  std::vector<int32_t> driver;           // per net: driving gate or -1
  std::vector<int32_t> inputIndex;       // per net: index in inputs[] or -1
  // "trigger" fanout: gates that must be re-evaluated when the net changes.
  // Combinational gates are triggered by every input; flops only by the clock.
  std::vector<uint32_t> trigStart, trigList;
  // "reader" fanout: every gate that reads the net (any pin).
  std::vector<uint32_t> readStart, readList;
  std::vector<uint8_t> isOutput;

  uint32_t maxDelay = 1;

  const uint32_t* in(const Gate& g) const { return &gateIn[g.in0]; }
  // Clock net of a sequential cell.
  uint32_t clockOf(const Gate& g) const { return word ? gateIn[g.in0] : gateIn[g.in0 + 1]; }
  const WOperand* ops(uint32_t gi) const { return &wops[wcells[gi].op0]; }
  size_t numFlops() const;

  void load(const std::string& path);
  void loadWord(std::istream& f, const std::string& path);
  void assignDelays(DelayModel m, uint64_t seed);
  // Longest combinational path delay from any PI/flop output (or -1 on a loop).
  int64_t criticalPath() const;
  void buildFanout();
  void deriveClocks();                   // clocks, clockIndex, inputDomain (end of buildFanout)
  int clockByName(const std::string& name) const;
  // Topological level of every combinational cell among the cells with keep[gi] != 0,
  // counting only edges between kept cells (flops and other cells are sources).
  // Returns the maximum level; levels of flops / dropped cells are 0.
  uint32_t combLevels(const std::vector<uint8_t>& keep, std::vector<uint16_t>& level) const;
};

DelayModel parseDelayModel(const std::string& s);

}  // namespace hp
