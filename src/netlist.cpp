#include "netlist.h"

#include <cstdio>
#include <fstream>
#include <sstream>
#include <stdexcept>
#include <unordered_map>

#include "common.h"

namespace hp {

static const char* kNames[W_NUM_TYPES] = {
    "BUF", "NOT", "AND", "NAND", "OR", "NOR", "XOR", "XNOR", "ANDNOT", "ORNOT", "MUX", "DFF", "DFFN",
    "BUF", "POS", "NOT", "NEG", "LNOT", "RAND", "ROR", "RXOR", "RXNOR",
    "AND", "OR", "XOR", "XNOR", "ADD", "SUB", "MUL", "DIV", "MOD",
    "SHL", "SHR", "SSHR", "SHIFT", "SHIFTX",
    "EQ", "NE", "LT", "LE", "GT", "GE", "LAND", "LOR",
    "MUX", "PMUX", "BMUX", "DFF", "DFFN", "MEMWR", "MEMRD"};

const char* gateTypeName(GateType t) { return kNames[t]; }

size_t Netlist::numFlops() const {
  size_t n = 0;
  for (auto& g : gates) n += isFlop(g.type);
  return n;
}

void Netlist::load(const std::string& path) {
  std::ifstream f(path);
  if (!f) throw std::runtime_error("cannot open " + path);
  std::unordered_map<std::string, uint8_t> types;
  for (int i = 0; i < G_NUM_TYPES; i++) types[kNames[i]] = (uint8_t)i;
  std::string line, kw;
  int lineno = 0;
  {
    std::streampos p0 = f.tellg();
    std::string first;
    while (std::getline(f, first) && (first.empty() || first[0] == '#')) {}
    if (first.rfind("hdlpdes-netlist 2", 0) == 0) {
      loadWord(f, path);
      return;
    }
    f.clear();
    f.seekg(p0);
  }
  auto fail = [&](const std::string& m) {
    throw std::runtime_error(path + ":" + std::to_string(lineno) + ": " + m);
  };
  auto checkNet = [&](uint64_t n) {
    if (n >= numNets) fail("net id out of range");
    return (uint32_t)n;
  };
  while (std::getline(f, line)) {
    lineno++;
    if (line.empty() || line[0] == '#') continue;
    std::istringstream ss(line);
    ss >> kw;
    if (kw == "hdlpdes-netlist") {
      int v; ss >> v;
      if (v != 1) fail("unsupported version");
    } else if (kw == "design") {
      ss >> design;
    } else if (kw == "nets") {
      ss >> numNets;
      constVal.assign(numNets, -1);
    } else if (kw == "const") {
      uint64_t n; int v; ss >> n >> v;
      constVal[checkNet(n)] = (int8_t)v;
    } else if (kw == "input") {
      uint64_t n; std::string nm; ss >> n >> nm;
      inputs.push_back(checkNet(n));
      inputNames.push_back(nm);
    } else if (kw == "output") {
      uint64_t n; std::string nm; ss >> n >> nm;
      outputs.push_back(checkNet(n));
      outputNames.push_back(nm);
    } else if (kw == "clock") {
      uint64_t n; ss >> n; clockNet = checkNet(n);
    } else if (kw == "reset") {
      uint64_t n; ss >> n >> resetActive; resetNet = checkNet(n);
    } else if (kw == "g") {
      std::string t; uint64_t o, x;
      ss >> t >> o;
      auto it = types.find(t);
      if (it == types.end()) fail("unknown gate type " + t);
      Gate g{};
      g.type = it->second;
      g.delay = 1;
      g.out = checkNet(o);
      g.in0 = (uint32_t)gateIn.size();
      while (ss >> x) gateIn.push_back(checkNet(x));
      g.nin = (uint16_t)(gateIn.size() - g.in0);
      if (g.nin == 0) fail("gate with no inputs");
      if (g.type == G_MUX && g.nin != 3) fail("MUX needs 3 inputs");
      if (isFlop(g.type) && g.nin != 2) fail("DFF needs 2 inputs (D C)");
      if ((g.type == G_BUF || g.type == G_NOT) && g.nin != 1) fail("BUF/NOT need 1 input");
      if ((g.type == G_ANDNOT || g.type == G_ORNOT) && g.nin != 2) fail("ANDNOT/ORNOT need 2");
      gates.push_back(g);
    } else {
      fail("unknown keyword " + kw);
    }
  }
  if (numNets == 0) throw std::runtime_error(path + ": empty netlist");
  buildFanout();
}

// Word-level (v2) netlist; the header line has already been consumed.
void Netlist::loadWord(std::istream& f, const std::string& path) {
  word = true;
  std::unordered_map<std::string, uint8_t> types;
  for (int i = W_BUF; i < W_NUM_TYPES; i++) types[kNames[i]] = (uint8_t)i;
  std::string line, kw;
  int lineno = 1;
  auto fail = [&](const std::string& m) {
    throw std::runtime_error(path + ":" + std::to_string(lineno) + ": " + m);
  };
  auto checkNet = [&](uint64_t n) {
    if (n >= numNets) fail("net id out of range");
    return (uint32_t)n;
  };
  // operand := chunk* where chunk := net | net:lo:w   (LSB first), terminated by ';' or EOL
  auto parseOp = [&](std::istringstream& ss) {
    WOperand o{(uint32_t)wchunks.size(), 0, 0, UINT32_MAX};
    std::string tok;
    while (ss >> tok && tok != ";") {
      WChunk c{};
      unsigned long long n = 0, lo = 0, w = 0;
      if (sscanf(tok.c_str(), "%llu:%llu:%llu", &n, &lo, &w) == 3) {
        c.net = checkNet(n);
      } else {
        c.net = checkNet(std::stoull(tok));
        w = width[c.net];
      }
      if (w == 0 || lo + w > width[c.net]) fail("bad slice " + tok);
      c.lo = (uint8_t)lo;
      c.w = (uint8_t)w;
      c.dst = o.width;
      o.width += (uint32_t)w;
      wchunks.push_back(c);
      o.nc++;
    }
    if (o.nc == 0) fail("empty operand");
    const WChunk& c0 = wchunks[o.c0];
    if (o.nc == 1 && c0.lo == 0 && c0.w == width[c0.net]) o.full = c0.net;
    wops.push_back(o);
    return (uint32_t)(wops.size() - 1);
  };
  uint32_t bitBase = 0;
  while (std::getline(f, line)) {
    lineno++;
    if (line.empty() || line[0] == '#') continue;
    std::istringstream ss(line);
    ss >> kw;
    if (kw == "design") {
      ss >> design;
    } else if (kw == "nets") {
      ss >> numNets;
      width.assign(numNets, 1);
      wInit.assign(numNets, 0);
      constVal.assign(numNets, -1);
    } else if (kw == "width") {
      uint64_t n; unsigned w; ss >> n >> w;
      if (w < 1 || w > 64) fail("width must be 1..64");
      width[checkNet(n)] = (uint8_t)w;
    } else if (kw == "const" || kw == "init") {
      uint64_t n; std::string hex; ss >> n >> hex;
      uint32_t net = checkNet(n);
      wInit[net] = std::stoull(hex, nullptr, 16);
      if (kw == "const") constVal[net] = 1;
    } else if (kw == "input") {
      uint64_t n; std::string nm; ss >> n >> nm;
      inputs.push_back(checkNet(n));
      inputNames.push_back(nm);
      inputBitBase.push_back(bitBase);
      bitBase += width[n];
    } else if (kw == "output") {
      std::string nm, colon; ss >> nm >> colon;
      uint32_t o = parseOp(ss);
      outputOps.push_back(o);
      outputNames.push_back(nm);
      outputWidth.push_back(wops[o].width);
      for (uint32_t c = wops[o].c0; c < wops[o].c0 + wops[o].nc; c++)
        outputs.push_back(wchunks[c].net);
    } else if (kw == "clock") {
      uint64_t n; ss >> n; clockNet = checkNet(n);
    } else if (kw == "reset") {
      uint64_t n; ss >> n >> resetActive; resetNet = checkNet(n);
    } else if (kw == "path" || kw == "name") {
      uint64_t i; std::string nm; ss >> i >> nm;
      auto& v = kw == "path" ? cellPath : netName;
      size_t n = kw == "path" ? gates.size() : numNets;
      if (i >= n) fail(kw + " index out of range");
      if (v.empty()) v.assign(n, "");
      v[i] = nm;
    } else if (kw == "mem") {
      WMem m{}; ss >> m.base >> m.size >> m.width >> m.offset;
      if (m.size == 0 || m.base + m.size > numNets) fail("memory out of range");
      mems.push_back(m);
    } else if (kw == "c") {
      std::string t, flags, colon; uint64_t o; int64_t mem;
      ss >> t >> o >> flags >> mem >> colon;
      auto it = types.find(t);
      if (it == types.end()) fail("unknown cell type " + t);
      Gate g{};
      g.type = it->second;
      g.delay = 1;
      g.out = checkNet(o);
      WCell c{};
      c.op0 = (uint32_t)wops.size();
      c.sa = flags.find('s') != std::string::npos;
      c.sb = flags.find('t') != std::string::npos;
      c.mem = (int32_t)mem;
      if (flags.find('n') != std::string::npos) fail("negative-edge memory write ports are not supported");
      while (ss.good()) {
        ss >> std::ws;
        if (ss.eof()) break;
        parseOp(ss);
        c.nops++;
      }
      c.yw = width[g.out];
      static const int kOps[] = {1, 1, 1, 1, 1, 1, 1, 1, 1,  2, 2, 2, 2, 2, 2, 2, 2, 2,
                                 2, 2, 2, 2, 2,  2, 2, 2, 2, 2, 2, 2, 2,  3, 3, 2,  2, 2, 4, 1};
      if (c.nops != kOps[g.type - W_BUF]) fail(t + ": wrong number of operands");
      bool memCell = g.type == W_MEMWR || g.type == W_MEMRD;
      if (memCell != (c.mem >= 0) || c.mem >= (int32_t)mems.size()) fail("bad memory index");
      if (g.type == W_MEMWR && g.out != mems[c.mem].base) fail("MEMWR must drive its memory base");
      // Wide (> 64 bit) operands are allowed only where the evaluator slices them.
      bool slicedA = g.type == W_BMUX || (g.type >= W_SHL && g.type <= W_SHIFTX);
      for (uint32_t k = 0; k < c.nops; k++) {
        bool sliced = (k == 0 && slicedA) || (k == 1 && g.type == W_PMUX);
        if (wops[c.op0 + k].width > 64 && !sliced) fail(t + ": operand wider than 64 bits");
      }
      // gateIn: the set of nets read (clock first for sequential cells).
      g.in0 = (uint32_t)gateIn.size();
      uint32_t first = 0;
      if (isFlop(g.type)) {
        const WOperand& ck = wops[c.op0 + c.nops - 1];
        if (ck.full == UINT32_MAX || width[ck.full] != 1) fail("clock must be a 1-bit net");
        gateIn.push_back(ck.full);
        first = 1;
      }
      auto addNet = [&](uint32_t n) {
        for (uint32_t j = g.in0 + first; j < gateIn.size(); j++)
          if (gateIn[j] == n) return;
        gateIn.push_back(n);
      };
      uint32_t nData = isFlop(g.type) ? c.nops - 1 : c.nops;
      for (uint32_t k = 0; k < nData; k++) {
        const WOperand& op = wops[c.op0 + k];
        for (uint32_t j = op.c0; j < op.c0 + op.nc; j++) addNet(wchunks[j].net);
      }
      if (g.type == W_MEMRD)
        for (uint32_t n = 0; n < mems[c.mem].size; n++) gateIn.push_back(mems[c.mem].base + n);
      if (gateIn.size() - g.in0 > 65535) fail("cell reads too many nets");
      g.nin = (uint16_t)(gateIn.size() - g.in0);
      gates.push_back(g);
      wcells.push_back(c);
    } else {
      fail("unknown keyword " + kw);
    }
  }
  if (numNets == 0) throw std::runtime_error(path + ": empty netlist");
  buildFanout();
}

void Netlist::buildFanout() {
  driver.assign(numNets, -1);
  for (uint32_t i = 0; i < gates.size(); i++) {
    uint32_t lo = gates[i].out, hi = lo + 1;
    if (gates[i].type == W_MEMWR) {  // drives every word of its memory
      const WMem& m = mems[wcells[i].mem];
      lo = m.base;
      hi = m.base + m.size;
    }
    for (uint32_t n = lo; n < hi; n++) {
      if (driver[n] != -1)
        throw std::runtime_error("net " + std::to_string(n) + " multiply driven");
      driver[n] = (int32_t)i;
    }
  }
  inputIndex.assign(numNets, -1);
  for (uint32_t i = 0; i < inputs.size(); i++) inputIndex[inputs[i]] = (int32_t)i;
  isOutput.assign(numNets, 0);
  for (auto o : outputs) isOutput[o] = 1;

  auto build = [&](bool trigOnly, std::vector<uint32_t>& start, std::vector<uint32_t>& list) {
    std::vector<uint32_t> cnt(numNets + 1, 0);
    auto visit = [&](auto&& fn) {
      for (uint32_t gi = 0; gi < gates.size(); gi++) {
        const Gate& g = gates[gi];
        const uint32_t* ins = in(g);
        if (trigOnly && isFlop(g.type)) {
          fn(clockOf(g), gi);
        } else {
          // de-duplicate repeated input nets on the same gate
          for (uint16_t k = 0; k < g.nin; k++) {
            bool dup = false;
            for (uint16_t j = 0; j < k; j++) dup |= ins[j] == ins[k];
            if (!dup) fn(ins[k], gi);
          }
        }
      }
    };
    visit([&](uint32_t n, uint32_t) { cnt[n + 1]++; });
    for (uint32_t n = 0; n < numNets; n++) cnt[n + 1] += cnt[n];
    start = cnt;
    list.assign(cnt[numNets], 0);
    std::vector<uint32_t> pos(cnt.begin(), cnt.end() - 1);
    visit([&](uint32_t n, uint32_t gi) { list[pos[n]++] = gi; });
  };
  build(true, trigStart, trigList);
  build(false, readStart, readList);
  deriveClocks();
}

void Netlist::deriveClocks() {
  clocks.clear();
  clockIndex.assign(numNets, -1);
  auto addClock = [&](uint32_t n) {
    if (clockIndex[n] >= 0) return;
    clockIndex[n] = (int32_t)clocks.size();
    clocks.push_back(n);
  };
  if (clockNet >= 0) addClock((uint32_t)clockNet);
  for (uint32_t n : inputs) {
    bool isClk = false;
    for (uint32_t j = readStart[n]; j < readStart[n + 1] && !isClk; j++) {
      const Gate& g = gates[readList[j]];
      isClk = isFlop(g.type) && clockOf(g) == n;
    }
    if (isClk) addClock(n);
  }
  if (clockNet < 0 && !clocks.empty()) clockNet = clocks[0];
  // Domain of each data input: the clock of the first flops reached through
  // combinational logic (breadth first); primary clock if none.
  inputDomain.assign(inputs.size(), 0);
  std::vector<uint32_t> seen(gates.size(), UINT32_MAX), q;
  for (uint32_t i = 0; i < inputs.size(); i++) {
    uint32_t n0 = inputs[i];
    if (clockIndex[n0] >= 0 || clocks.size() < 2) continue;
    q.clear();
    int dom = -1;
    auto visitNet = [&](uint32_t n) {
      for (uint32_t j = readStart[n]; j < readStart[n + 1]; j++) {
        uint32_t g = readList[j];
        if (seen[g] == i) continue;
        seen[g] = i;
        if (isFlop(gates[g].type)) {
          if (dom < 0 && clockOf(gates[g]) != n) dom = clockIndex[clockOf(gates[g])];
        } else {
          q.push_back(g);
        }
      }
    };
    visitNet(n0);
    for (size_t h = 0; h < q.size() && dom < 0; h++) {
      const Gate& g = gates[q[h]];
      if (g.type == W_MEMWR) continue;
      visitNet(g.out);
    }
    inputDomain[i] = dom >= 0 ? dom : 0;
  }
}

int Netlist::clockByName(const std::string& name) const {
  for (size_t c = 0; c < clocks.size(); c++) {
    int idx = inputIndex[clocks[c]];
    if (idx >= 0 && inputNames[idx] == name) return (int)c;
  }
  return -1;
}

void Netlist::assignDelays(DelayModel m, uint64_t seed) {
  maxDelay = 1;
  for (uint32_t i = 0; i < gates.size(); i++) {
    Gate& g = gates[i];
    uint8_t d = 1;
    if (word) {
      // Unit delay = one delta cycle per cell. Typed: a crude cost model.
      if (m == DelayModel::Typed) {
        switch (g.type) {
          case W_MUL: case W_DIV: case W_MOD: d = 4; break;
          case W_ADD: case W_SUB: case W_NEG: case W_LT: case W_LE: case W_GT: case W_GE:
          case W_SHL: case W_SHR: case W_SSHR: case W_SHIFT: case W_SHIFTX: case W_PMUX:
          case W_BMUX: d = 2; break;
          default: d = 1;
        }
      } else if (m == DelayModel::Random) {
        d = (uint8_t)(1 + mix64(seed ^ (0x9e37ull * (i + 1))) % 4);
      }
    } else if (m == DelayModel::Typed) {
      switch (g.type) {
        case G_BUF: case G_NOT: d = 1; break;
        case G_NAND: case G_NOR: d = 2; break;
        case G_AND: case G_OR: case G_ANDNOT: case G_ORNOT: d = 2; break;
        case G_XOR: case G_XNOR: case G_MUX: d = 3; break;
        case G_DFF: case G_DFFN: d = 2; break;
        default: d = 1;
      }
      if (g.nin > 2 && !isFlop(g.type)) d += 1;  // wide gates are slower
    } else if (m == DelayModel::Random) {
      d = (uint8_t)(1 + mix64(seed ^ (0x9e37ull * (i + 1))) % 4);
    }
    g.delay = d;
    if (d > maxDelay) maxDelay = d;
  }
}

int64_t Netlist::criticalPath() const {
  // Kahn topological order over combinational gates; flop outputs and PIs are sources.
  std::vector<uint32_t> indeg(gates.size(), 0);
  for (uint32_t gi = 0; gi < gates.size(); gi++) {
    const Gate& g = gates[gi];
    if (isFlop(g.type)) continue;
    const uint32_t* ins = in(g);
    for (uint16_t k = 0; k < g.nin; k++) {
      int32_t d = driver[ins[k]];
      if (d >= 0 && !isFlop(gates[d].type)) indeg[gi]++;
    }
  }
  std::vector<int64_t> arrive(numNets, 0);
  std::vector<uint32_t> stack;
  for (uint32_t gi = 0; gi < gates.size(); gi++)
    if (!isFlop(gates[gi].type) && indeg[gi] == 0) stack.push_back(gi);
  for (uint32_t n = 0; n < numNets; n++)
    if (driver[n] >= 0 && isFlop(gates[driver[n]].type)) arrive[n] = gates[driver[n]].delay;
  size_t seen = 0;
  int64_t worst = 0;
  while (!stack.empty()) {
    uint32_t gi = stack.back();
    stack.pop_back();
    seen++;
    const Gate& g = gates[gi];
    const uint32_t* ins = in(g);
    int64_t a = 0;
    for (uint16_t k = 0; k < g.nin; k++) a = std::max(a, arrive[ins[k]]);
    arrive[g.out] = a + g.delay;
    worst = std::max(worst, arrive[g.out]);
    for (uint32_t r = readStart[g.out]; r < readStart[g.out + 1]; r++) {
      uint32_t rg = readList[r];
      if (isFlop(gates[rg].type)) continue;
      // count each (driver,reader) pin occurrence once per distinct net, matching indeg
      const Gate& R = gates[rg];
      const uint32_t* rins = in(R);
      for (uint16_t k = 0; k < R.nin; k++)
        if (rins[k] == g.out && --indeg[rg] == 0) stack.push_back(rg);
    }
  }
  size_t comb = 0;
  for (auto& g : gates) comb += !isFlop(g.type);
  if (seen != comb) return -1;
  return worst;
}

uint32_t Netlist::combLevels(const std::vector<uint8_t>& keep, std::vector<uint16_t>& level) const {
  const uint32_t G = (uint32_t)gates.size();
  level.assign(G, 0);
  std::vector<uint32_t> indeg(G, 0), stack;
  auto local = [&](uint32_t gi) { return keep[gi] && !isFlop(gates[gi].type); };
  for (uint32_t gi = 0; gi < G; gi++) {
    if (!local(gi)) continue;
    const uint32_t* ins = in(gates[gi]);
    for (uint16_t k = 0; k < gates[gi].nin; k++) {
      int32_t d = driver[ins[k]];
      if (d >= 0 && local((uint32_t)d)) indeg[gi]++;
    }
    if (indeg[gi] == 0) stack.push_back(gi);
  }
  uint32_t maxLevel = 0;
  while (!stack.empty()) {
    uint32_t gi = stack.back();
    stack.pop_back();
    const uint32_t o = gates[gi].out;
    for (uint32_t r = readStart[o]; r < readStart[o + 1]; r++) {
      uint32_t rg = readList[r];
      if (!local(rg)) continue;
      const Gate& R = gates[rg];
      const uint32_t* rins = in(R);
      for (uint16_t k = 0; k < R.nin; k++)
        if (rins[k] == o) {
          level[rg] = std::max<uint16_t>(level[rg], (uint16_t)(level[gi] + 1));
          if (--indeg[rg] == 0) stack.push_back(rg);
        }
    }
    maxLevel = std::max<uint32_t>(maxLevel, level[gi]);
  }
  return maxLevel;
}

DelayModel parseDelayModel(const std::string& s) {
  if (s == "unit") return DelayModel::Unit;
  if (s == "typed") return DelayModel::Typed;
  if (s == "random") return DelayModel::Random;
  throw std::runtime_error("unknown delay model " + s);
}

}  // namespace hp
