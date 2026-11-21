#include "seqsim.h"

#include <stdexcept>

#include "model.h"
#include "wheel.h"

namespace hp {

namespace {

std::string vcdId(size_t i) {
  std::string s;
  do { s += (char)(33 + i % 94); i /= 94; } while (i);
  return s;
}

template <class M>
SeqResult runSeq(const Netlist& nl, const SimConfig& cfg, const SeqOptions& opt) {
  using V = typename M::V;
  using NS = NetStateT<V>;
  struct SeqEv {
    uint32_t net;
    V val;
  };
  SeqResult r;
  const uint32_t N = nl.numNets;
  const Time H0 = cfg.stim.H(0);
  std::vector<int> allClocks;
  for (size_t c = 0; c < std::max<size_t>(1, nl.clocks.size()); c++) allClocks.push_back((int)c);
  std::vector<NS> ns(N, NS{});
  for (uint32_t n = 0; n < N; n++) ns[n].val = ns[n].proj = M::init(nl, n, cfg.xinit);
  std::vector<uint32_t> gstamp(nl.gates.size(), 0);
  std::vector<uint32_t> changed, dirty;
  TimingWheel<SeqEv> wheel;
  wheel.init(nl.maxDelay);
  uint32_t step = 0;
  const bool lev = cfg.levelized;
  std::vector<uint16_t> level;
  std::vector<std::vector<uint32_t>> lq;  // levelized: dirty comb cells per level
  std::vector<uint32_t> lateFlops;
  if (lev) lq.resize(nl.combLevels(std::vector<uint8_t>(nl.gates.size(), 1), level) + 1);
  std::vector<uint8_t> regNet(N, 0);
  for (uint32_t n = 0; n < N; n++) regNet[n] = nl.driver[n] >= 0 && isFlop(nl.gates[nl.driver[n]].type);

  if (opt.vcd && nl.word) throw std::runtime_error("--vcd is only supported for gate-level netlists");
  if (opt.vcd) {
    fprintf(opt.vcd, "$timescale 1ns $end\n$scope module %s $end\n", nl.design.c_str());
    for (size_t i = 0; i < nl.outputs.size(); i++)
      fprintf(opt.vcd, "$var wire 1 %s %s $end\n", vcdId(i).c_str(), nl.outputNames[i].c_str());
    fprintf(opt.vcd, "$upscope $end\n$enddefinitions $end\n");
  }
  std::vector<int32_t> poIndex(N, -1);
  if (!nl.word)
    for (size_t i = 0; i < nl.outputs.size(); i++) poIndex[nl.outputs[i]] = (int32_t)i;
  Time lastVcdT = -1;

  auto apply = [&](uint32_t net, V v) {
    NS& s = ns[net];
    if (s.val == v) return;
    if (s.stamp != step) {
      s.stamp = step;
      s.oldv = s.val;
      changed.push_back(net);
    }
    s.val = v;
  };

  double t0 = nowSec();
  Time tStim = 0;  // next stimulus time
  Time t = 0;
  for (;;) {
    Time tw = wheel.next(t);
    t = std::min(tStim, tw);
    if (t >= cfg.endTime) break;
    step++;
    r.timesteps++;
    changed.clear();
    dirty.clear();

    if (t == tStim) {
      if (opt.poDump && t % H0 == 0 && ((t / H0) & 1)) {  // primary rising edge: sample first
        fprintf(opt.poDump, "%lld ", (long long)((t / H0) >> 1));
        M::dumpPO(nl, ns.data(), opt.poDump);
        fputc('\n', opt.poDump);
      }
      for (uint32_t i = 0; i < nl.inputs.size(); i++)
        if (cfg.stim.changesAt(nl, i, t)) apply(nl.inputs[i], M::stim(nl, cfg.stim, i, t));
      tStim = cfg.stim.next(t, allClocks);
    }
    auto& b = wheel.bucket(t);
    r.events += b.size();
    for (auto& e : b) apply(e.net, e.val);
    wheel.consumed(b.size());
    b.clear();

    if (opt.vcd) {
      bool any = false;
      for (auto n : changed)
        if (poIndex[n] >= 0) {
          if (!any && t != lastVcdT) { fprintf(opt.vcd, "#%lld\n", (long long)t); lastVcdT = t; }
          any = true;
          fprintf(opt.vcd, "%c%s\n", "01x"[ns[n].val], vcdId(poIndex[n]).c_str());
        }
    }

    if (t == 0) {
      for (uint32_t gi = 0; gi < nl.gates.size(); gi++) dirty.push_back(gi);
    } else {
      for (auto n : changed)
        for (uint32_t j = nl.trigStart[n]; j < nl.trigStart[n + 1]; j++) {
          uint32_t gi = nl.trigList[j];
          if (gstamp[gi] != step) { gstamp[gi] = step; dirty.push_back(gi); }
        }
    }
    const NS* nsp = ns.data();
    // Scheduled (delayed) evaluation: every cell in unit/typed mode, flops when levelized.
    auto evalScheduled = [&](uint32_t gi) {
      uint32_t out;
      V nv;
      r.evals++;
      if (opt.gateActivity) (*opt.gateActivity)[gi]++;
      if (!M::eval(nl, gi, nsp, step, out, nv)) return;
      NS& o = ns[out];
      if (nv == o.proj) return;
      o.proj = nv;
      Time te = t + nl.gates[gi].delay;
      uint64_t h = transitionHash(te, out, nv);
      if (regNet[out]) { r.regSignature += h; r.regTransitions++; }
      r.signature += h;
      r.transitions++;
      if (opt.netActivity) (*opt.netActivity)[out]++;
      wheel.push(te, SeqEv{out, nv});
    };
    if (!lev) {
      for (auto gi : dirty) evalScheduled(gi);
      continue;
    }
    // Levelized zero-delay evaluation: flops sample pre-step values and schedule
    // their outputs one delta later; combinational cells settle in level order.
    for (auto gi : dirty) {
      if (isFlop(nl.gates[gi].type)) evalScheduled(gi);
      else lq[level[gi]].push_back(gi);
    }
    lateFlops.clear();
    for (auto& bucket : lq) {
      for (size_t i = 0; i < bucket.size(); i++) {
        uint32_t gi = bucket[i], out;
        V nv;
        r.evals++;
        if (opt.gateActivity) (*opt.gateActivity)[gi]++;
        if (!M::eval(nl, gi, nsp, step, out, nv) || nv == ns[out].val) continue;
        r.events++;
        apply(out, nv);
        ns[out].proj = nv;
        if (opt.netActivity) (*opt.netActivity)[out]++;
        for (uint32_t j = nl.trigStart[out]; j < nl.trigStart[out + 1]; j++) {
          uint32_t rg = nl.trigList[j];
          if (gstamp[rg] == step) continue;
          gstamp[rg] = step;
          if (isFlop(nl.gates[rg].type)) lateFlops.push_back(rg);  // derived clock
          else lq[level[rg]].push_back(rg);
        }
      }
      bucket.clear();
    }
    for (auto gi : lateFlops) evalScheduled(gi);
  }
  if (lev) {  // only register transitions are partition-independent
    r.signature = r.regSignature;
    r.transitions = r.regTransitions;
  }
  r.wallSec = nowSec() - t0;
  return r;
}

}  // namespace

SeqResult runSequential(const Netlist& nl, const SimConfig& cfg, const SeqOptions& opt) {
  return nl.word ? runSeq<WordModel>(nl, cfg, opt) : runSeq<GateModel>(nl, cfg, opt);
}

}  // namespace hp
