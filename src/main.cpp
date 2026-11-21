// hdlpdes: partitioned, optimistic (Time Warp) parallel HDL simulator (gate level and RTL).
#include <cstdio>
#include <cstring>
#include <map>
#include <numeric>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>

#include "partition.h"
#include "seqsim.h"
#include "timewarp.h"

using namespace hp;

namespace {

const char* kUsage = R"(usage:
  hdlpdes info      <design.net> [common options]     (gate-level v1 or RTL v2 netlist)
  hdlpdes partition <design.net> --lps K [--partition ALGO] [partition options]
  hdlpdes sim       <design.net> [--kernel seq|tw] [options]

common options:
  --cycles N           clock cycles to simulate (default 1000)
  --delay MODEL        unit | typed | random (default: typed for gate level; unit for RTL,
                       i.e. one delta cycle per cell)
  --half-period H      half clock period in time units (default: critical path + 2)
  --seed S             stimulus / partitioner seed (default 1)
  --reset-cycles N     cycles reset is asserted (default 4)
  --xinit              start all nets at X instead of 0
  --sched S            event | levelized (default: event for gate level, levelized for RTL).
                       event: every cell has a transport delay (unit delay = delta cycles).
                       levelized: zero-delay cells evaluated in level order inside each LP;
                       flops and LP-boundary crossings take one delta. The commit signature
                       then covers register transitions only.
  --json FILE          write machine-readable results ('-' for stdout)

partition options:
  --lps K              number of logical processes (default = --threads)
  --partition ALGO     roundrobin | random | dfs | cone | multilevel (default multilevel)
  --weights W          structural | activity (activity = profile with a short seq run)
  --profile-cycles N   cycles for the activity profile (default 50)
  --flop-edge F        weight multiplier for driver->flop-data edges (default 1; < 1 prefers cuts
                       at register inputs, where Time Warp can absorb stragglers)

time warp options (--kernel tw):
  --threads T          worker threads (default 1)
  --cancel MODE        aggressive | lazy (default aggressive)
  --window-cycles W    optimism window beyond GVT, in clock cycles (0 = unbounded, default 4)
  --adapt on|off       adapt the window to the observed rollback ratio (default on; W = maximum)
  --gvt-us U           GVT period in microseconds (default 500)
  --gvt-mode M         async | sync (default async; sync = stop-the-world barrier)
  --flow-limit N       pause optimism while another LP has > N pending messages (default 20000, 0 = off)
  --lp-window C        local optimism: an LP may run at most C clock cycles ahead of the LPs that
                       feed it (0 = off, default; auto = just under one cycle, so flop-boundary
                       stragglers can be absorbed)
  --absorb on|off      absorb stragglers on nets whose only readers in the LP are flop data pins,
                       when the next sampling clock edge is still ahead (default on)
  --pin                pin worker threads to cores
  --verify             also run the sequential kernel and compare commit signatures

sequential options (--kernel seq):
  --vcd FILE           dump primary outputs as VCD
  --po-dump FILE       dump PO values sampled before every rising clock edge
)";

struct Args {
  std::string cmd, design;
  std::map<std::string, std::string> kv;
  bool has(const std::string& k) const { return kv.count(k) > 0; }
  std::string str(const std::string& k, const std::string& d) const {
    auto it = kv.find(k);
    return it == kv.end() ? d : it->second;
  }
  long long num(const std::string& k, long long d) const {
    auto it = kv.find(k);
    return it == kv.end() ? d : std::stoll(it->second);
  }
};

Args parse(int argc, char** argv) {
  static const char* flags[] = {"--xinit", "--pin", "--verify"};
  Args a;
  if (argc < 3) throw std::runtime_error(kUsage);
  a.cmd = argv[1];
  a.design = argv[2];
  for (int i = 3; i < argc; i++) {
    std::string k = argv[i];
    if (k.rfind("--", 0) != 0) throw std::runtime_error("unexpected argument " + k);
    bool flag = false;
    for (auto f : flags) flag |= k == f;
    if (flag) { a.kv[k.substr(2)] = "1"; continue; }
    if (i + 1 >= argc) throw std::runtime_error("missing value for " + k);
    a.kv[k.substr(2)] = argv[++i];
  }
  return a;
}

// Minimal JSON emitter.
class Json {
 public:
  Json& obj() { sep(); s_ << '{'; first_ = true; return *this; }
  Json& end() { s_ << '}'; first_ = false; return *this; }
  Json& arr() { sep(); s_ << '['; first_ = true; return *this; }
  Json& endArr() { s_ << ']'; first_ = false; return *this; }
  Json& key(const std::string& k) { sep(); s_ << '"' << k << "\":"; first_ = true; return *this; }
  template <class T> Json& kv(const std::string& k, T v) { key(k); return val(v); }
  Json& val(const std::string& v) { sep(); s_ << '"' << v << '"'; return *this; }
  Json& val(const char* v) { return val(std::string(v)); }
  Json& val(bool v) { sep(); s_ << (v ? "true" : "false"); return *this; }
  Json& val(double v) { sep(); char b[64]; snprintf(b, sizeof b, "%.9g", v); s_ << b; return *this; }
  template <class T> Json& val(T v) { sep(); s_ << v; return *this; }
  std::string str() const { return s_.str(); }

 private:
  void sep() { if (!first_) s_ << ','; first_ = false; }
  std::ostringstream s_;
  bool first_ = true;
};

struct Setup {
  Netlist nl;
  SimConfig cfg;
  int64_t critPath = 0;
  uint64_t cycles = 0;
  std::string delayModel;
};

Setup setup(const Args& a) {
  Setup s;
  s.nl.load(a.design);
  s.delayModel = a.str("delay", s.nl.word ? "unit" : "typed");
  s.nl.assignDelays(parseDelayModel(s.delayModel), (uint64_t)a.num("seed", 1));
  s.critPath = s.nl.criticalPath();
  if (s.critPath < 0) throw std::runtime_error("combinational loop detected");
  s.cfg.stim.halfPeriod = a.num("half-period", s.critPath + 2);
  s.cfg.stim.seed = (uint64_t)a.num("seed", 1);
  s.cfg.stim.resetCycles = (uint32_t)a.num("reset-cycles", 4);
  s.cfg.xinit = a.has("xinit");
  {
    std::string sched = a.str("sched", s.nl.word ? "levelized" : "event");
    if (sched != "event" && sched != "levelized") throw std::runtime_error("--sched must be event or levelized");
    s.cfg.levelized = sched == "levelized";
  }
  s.cycles = (uint64_t)a.num("cycles", 1000);
  s.cfg.endTime = (Time)s.cycles * 2 * s.cfg.stim.halfPeriod;
  if (s.nl.clockNet < 0) fprintf(stderr, "warning: design has no clock input\n");
  return s;
}

void designJson(Json& j, const Setup& s) {
  j.key("design").obj()
      .kv("name", s.nl.design)
      .kv("level", s.nl.word ? "rtl" : "gate")
      .kv("gates", (uint64_t)s.nl.gates.size())
      .kv("flops", (uint64_t)s.nl.numFlops())
      .kv("nets", (uint64_t)s.nl.numNets)
      .kv("inputs", (uint64_t)s.nl.inputs.size())
      .kv("outputs", (uint64_t)s.nl.outputs.size())
      .kv("critical_path", s.critPath)
      .kv("half_period", s.cfg.stim.halfPeriod)
      .kv("delay_model", s.delayModel)
      .kv("sched", s.cfg.levelized ? "levelized" : "event")
      .end();
}

void partJson(Json& j, const std::string& algo, const std::string& weights,
              const PartitionStats& ps, double sec) {
  j.key("partition").obj().kv("algorithm", algo).kv("weights", weights)
      .kv("lps", ps.numLPs).kv("seconds", sec).kv("imbalance", ps.imbalance)
      .kv("cut_nets", ps.cutNets).kv("remote_fanout", ps.remoteFanout)
      .kv("weighted_remote_fanout", ps.weightedRemoteFanout)
      .kv("weighted_total_fanout", ps.weightedTotalFanout);
  j.key("gates_per_lp").arr();
  for (auto g : ps.gates) j.val(g);
  j.endArr().end();
}

void emit(const Args& a, const Json& j) {
  std::string out = a.str("json", "");
  if (out.empty()) return;
  if (out == "-") { printf("%s\n", j.str().c_str()); return; }
  FILE* f = fopen(out.c_str(), "w");
  if (!f) throw std::runtime_error("cannot write " + out);
  fprintf(f, "%s\n", j.str().c_str());
  fclose(f);
}

struct BuiltPartition {
  Partition part;
  PartitionStats stats;
  double sec = 0;
  std::string algo, weights;
};

BuiltPartition buildPartition(const Args& a, Setup& s, uint32_t lps) {
  BuiltPartition b;
  b.algo = a.str("partition", "multilevel");
  b.weights = a.str("weights", "structural");
  std::vector<uint64_t> ga, na;
  PartitionWeights w;
  double t0 = nowSec();
  if (b.weights == "activity") {
    ga.assign(s.nl.gates.size(), 0);
    na.assign(s.nl.numNets, 0);
    SimConfig pc = s.cfg;
    pc.endTime = (Time)a.num("profile-cycles", 50) * 2 * s.cfg.stim.halfPeriod;
    pc.stim.seed = s.cfg.stim.seed ^ 0xabcdef;  // profile with different vectors
    SeqOptions o;
    o.gateActivity = &ga;
    o.netActivity = &na;
    runSequential(s.nl, pc, o);
    w.gateActivity = &ga;
    w.netActivity = &na;
  } else if (b.weights != "structural") {
    throw std::runtime_error("unknown weights " + b.weights);
  }
  w.flopEdgeFactor = std::stod(a.str("flop-edge", "1"));
  b.part = partitionNetlist(s.nl, lps, b.algo, w, (uint64_t)a.num("seed", 1));
  b.sec = nowSec() - t0;
  b.stats = partitionStats(s.nl, b.part, w);
  return b;
}

int cmdInfo(const Args& a) {
  Setup s = setup(a);
  std::vector<uint64_t> byType(W_NUM_TYPES, 0);
  for (auto& g : s.nl.gates) byType[g.type]++;
  printf("design %s: %zu gates (%zu flops), %u nets, %zu inputs, %zu outputs\n",
         s.nl.design.c_str(), s.nl.gates.size(), s.nl.numFlops(), s.nl.numNets,
         s.nl.inputs.size(), s.nl.outputs.size());
  if (s.nl.word) {
    uint64_t bits = 0;
    for (uint32_t gi = 0; gi < s.nl.gates.size(); gi++)
      if (isFlop(s.nl.gates[gi].type) && s.nl.gates[gi].type != W_MEMWR) bits += s.nl.width[s.nl.gates[gi].out];
    printf("RTL netlist: %llu register bits, %zu memories\n", (unsigned long long)bits, s.nl.mems.size());
  }
  for (int t = 0; t < W_NUM_TYPES; t++)
    if (byType[t]) printf("  %-7s %llu\n", gateTypeName((GateType)t), (unsigned long long)byType[t]);
  printf("critical path %lld (delay model %s), half period %lld\n", (long long)s.critPath,
         s.delayModel.c_str(), (long long)s.cfg.stim.halfPeriod);
  Json j;
  j.obj();
  designJson(j, s);
  j.end();
  emit(a, j);
  return 0;
}

int cmdPartition(const Args& a) {
  Setup s = setup(a);
  uint32_t lps = (uint32_t)a.num("lps", a.num("threads", 2));
  auto b = buildPartition(a, s, lps);
  printf("%s on %s: %u LPs, imbalance %.3f, cut nets %llu, remote fanout %llu, "
         "activity-weighted remote fanout %.0f (%.1f%% of total), %.3fs\n",
         b.algo.c_str(), s.nl.design.c_str(), lps, b.stats.imbalance,
         (unsigned long long)b.stats.cutNets, (unsigned long long)b.stats.remoteFanout,
         b.stats.weightedRemoteFanout,
         100.0 * b.stats.weightedRemoteFanout / std::max(1.0, b.stats.weightedTotalFanout), b.sec);
  Json j;
  j.obj();
  designJson(j, s);
  partJson(j, b.algo, b.weights, b.stats, b.sec);
  j.end();
  emit(a, j);
  return 0;
}

void seqJson(Json& j, const SeqResult& r) {
  j.obj().kv("wall_sec", r.wallSec).kv("events", r.events).kv("transitions", r.transitions)
      .kv("evals", r.evals).kv("timesteps", r.timesteps)
      .kv("signature", std::to_string(r.signature))
      .kv("reg_signature", std::to_string(r.regSignature))
      .kv("reg_transitions", r.regTransitions)
      .kv("events_per_sec", r.events / std::max(1e-9, r.wallSec)).end();
}

int cmdSim(const Args& a) {
  Setup s = setup(a);
  std::string kernel = a.str("kernel", "seq");
  Json j;
  j.obj();
  designJson(j, s);
  j.kv("cycles", s.cycles).kv("end_time", s.cfg.endTime).kv("seed", s.cfg.stim.seed)
      .kv("kernel", kernel);

  if (kernel == "seq") {
    SeqOptions o;
    FILE* vcd = nullptr;
    FILE* po = nullptr;
    if (a.has("vcd")) o.vcd = vcd = fopen(a.str("vcd", "").c_str(), "w");
    if (a.has("po-dump")) o.poDump = po = fopen(a.str("po-dump", "").c_str(), "w");
    SeqResult r = runSequential(s.nl, s.cfg, o);
    if (vcd) fclose(vcd);
    if (po) fclose(po);
    printf("seq %s: %llu cycles, %.3fs, %llu events (%.2f M/s), %llu transitions, sig %016llx\n",
           s.nl.design.c_str(), (unsigned long long)s.cycles, r.wallSec,
           (unsigned long long)r.events, r.events / r.wallSec / 1e6,
           (unsigned long long)r.transitions, (unsigned long long)r.signature);
    j.key("seq");
    seqJson(j, r);
  } else if (kernel == "tw") {
    TWConfig tw;
    tw.numThreads = (uint32_t)a.num("threads", 1);
    uint32_t lps = (uint32_t)a.num("lps", tw.numThreads);
    std::string cancel = a.str("cancel", "aggressive");
    if (cancel == "lazy") tw.cancel = Cancellation::Lazy;
    else if (cancel != "aggressive") throw std::runtime_error("unknown cancellation " + cancel);
    tw.window = (Time)a.num("window-cycles", 4) * 2 * s.cfg.stim.halfPeriod;
    tw.gvtPeriodSec = a.num("gvt-us", 500) * 1e-6;
    tw.pinThreads = a.has("pin");
    tw.flowLimit = (uint64_t)a.num("flow-limit", 20000);
    tw.absorb = a.str("absorb", "on") == "on";
    {
      // --lp-window C: clock cycles (fractional ok); "auto" = just under one cycle
      std::string lw = a.str("lp-window", "0");
      const Time H2 = 2 * s.cfg.stim.halfPeriod;
      tw.lpLookahead = lw == "auto" ? H2 - 2 : (Time)(std::stod(lw) * H2);
    }
    tw.adaptiveWindow = a.str("adapt", "on") == "on";
    std::string gm = a.str("gvt-mode", "async");
    if (gm == "sync") tw.gvtMode = GvtMode::Sync;
    else if (gm != "async") throw std::runtime_error("unknown gvt mode " + gm);
    auto b = buildPartition(a, s, lps);
    partJson(j, b.algo, b.weights, b.stats, b.sec);
    j.key("tw_config").obj().kv("threads", tw.numThreads).kv("lps", lps).kv("cancel", cancel)
        .kv("window", tw.window).kv("window_cycles", a.num("window-cycles", 4))
        .kv("gvt_us", a.num("gvt-us", 500)).kv("gvt_mode", gm)
        .kv("adapt", tw.adaptiveWindow).kv("flow_limit", tw.flowLimit).kv("absorb", tw.absorb).kv("lp_lookahead", tw.lpLookahead).kv("pin", tw.pinThreads).end();

    TWResult r = runTimeWarp(s.nl, b.part, s.cfg, tw);
    LPStats tot;
    for (auto& l : r.lps) {
      tot.processed += l.processed; tot.rolledBack += l.rolledBack; tot.committed += l.committed;
      tot.rollbacks += l.rollbacks; tot.primaryRollbacks += l.primaryRollbacks;
      tot.secondaryRollbacks += l.secondaryRollbacks; tot.msgsSent += l.msgsSent; tot.absorbed += l.absorbed;
      tot.antiSent += l.antiSent; tot.lazyHits += l.lazyHits; tot.evals += l.evals;
      tot.timesteps += l.timesteps; tot.rollbackDistance += l.rollbackDistance;
    }
    double eff = tot.processed ? (double)tot.committed / tot.processed : 1.0;
    printf("tw %s: %u threads, %u LPs (%s), %.3fs, committed %llu / processed %llu events "
           "(efficiency %.1f%%), %llu rollbacks, %llu msgs, %llu anti, %llu absorbed, %llu GVT rounds, sig %016llx\n",
           s.nl.design.c_str(), tw.numThreads, lps, b.algo.c_str(), r.wallSec,
           (unsigned long long)tot.committed, (unsigned long long)tot.processed, 100 * eff,
           (unsigned long long)tot.rollbacks, (unsigned long long)tot.msgsSent,
           (unsigned long long)tot.antiSent, (unsigned long long)tot.absorbed, (unsigned long long)r.gvtRounds,
           (unsigned long long)r.signature);
    if (tot.processed - tot.rolledBack != tot.committed)
      fprintf(stderr, "internal error: processed - rolledBack != committed\n");

    j.key("tw").obj().kv("wall_sec", r.wallSec).kv("signature", std::to_string(r.signature))
        .kv("transitions", r.transitions).kv("gvt_rounds", r.gvtRounds)
        .kv("processed", tot.processed).kv("rolled_back", tot.rolledBack)
        .kv("committed", tot.committed).kv("efficiency", eff).kv("rollbacks", tot.rollbacks)
        .kv("primary_rollbacks", tot.primaryRollbacks)
        .kv("secondary_rollbacks", tot.secondaryRollbacks).kv("msgs_sent", tot.msgsSent)
        .kv("anti_sent", tot.antiSent).kv("lazy_hits", tot.lazyHits).kv("absorbed", tot.absorbed).kv("evals", tot.evals)
        .kv("timesteps", tot.timesteps)
        .kv("committed_per_sec", tot.committed / std::max(1e-9, r.wallSec))
        .kv("mean_window", r.windowSamples ? r.windowSum / r.windowSamples : (double)tw.window);
    j.key("lps").arr();
    for (auto& l : r.lps)
      j.obj().kv("gates", l.gates).kv("processed", l.processed).kv("rolled_back", l.rolledBack)
          .kv("committed", l.committed).kv("timesteps", l.timesteps).kv("rollbacks", l.rollbacks)
          .kv("primary_rollbacks", l.primaryRollbacks)
          .kv("secondary_rollbacks", l.secondaryRollbacks)
          .kv("rollback_distance", l.rollbackDistance).kv("msgs_sent", l.msgsSent)
          .kv("msgs_recv", l.msgsRecv).kv("anti_sent", l.antiSent).kv("anti_recv", l.antiRecv)
          .kv("lazy_hits", l.lazyHits).kv("annihilated_in_batch", l.annihilatedInBatch).kv("absorbed", l.absorbed).kv("evals", l.evals).kv("transitions", l.transitions)
          .kv("peak_undo", l.peakUndo).kv("peak_processed", l.peakProcessed)
          .kv("peak_sent", l.peakSent).kv("rollback_sec", l.rollbackSec).end();
    j.endArr();
    j.key("threads").arr();
    for (auto& t : r.threads)
      j.obj().kv("busy_sec", t.busySec).kv("rollback_sec", t.rollbackSec)
          .kv("comm_sec", t.commSec).kv("gvt_sec", t.gvtSec).kv("idle_sec", t.idleSec)
          .kv("timesteps", t.timesteps).kv("throttled", t.throttled).end();
    j.endArr();
    j.key("gvt_samples").arr();
    // Thin the time series to at most ~400 points.
    size_t stride = std::max<size_t>(1, r.samples.size() / 400);
    for (size_t i = 0; i < r.samples.size(); i += stride) {
      auto& sm = r.samples[i];
      j.arr().val(sm.wall).val(sm.gvt).val(sm.processed).val(sm.rolledBack).val(sm.committed)
          .endArr();
    }
    j.endArr().end();

    if (a.has("verify")) {
      SeqResult sr = runSequential(s.nl, s.cfg);
      bool ok = sr.signature == r.signature && sr.transitions == r.transitions;
      printf("verify: seq %.3fs sig %016llx transitions %llu -> %s (speedup %.2fx)\n", sr.wallSec,
             (unsigned long long)sr.signature, (unsigned long long)sr.transitions,
             ok ? "MATCH" : "MISMATCH", sr.wallSec / r.wallSec);
      j.key("seq");
      seqJson(j, sr);
      j.kv("verified", ok);
      if (!ok) {
        j.end();
        emit(a, j);
        return 2;
      }
    }
  } else {
    throw std::runtime_error("unknown kernel " + kernel);
  }
  j.end();
  emit(a, j);
  return 0;
}

}  // namespace

int main(int argc, char** argv) {
  try {
    if (argc >= 2 && (!strcmp(argv[1], "-h") || !strcmp(argv[1], "--help"))) {
      printf("%s", kUsage);
      return 0;
    }
    Args a = parse(argc, argv);
    if (a.cmd == "info") return cmdInfo(a);
    if (a.cmd == "partition") return cmdPartition(a);
    if (a.cmd == "sim") return cmdSim(a);
    throw std::runtime_error(kUsage);
  } catch (std::exception& e) {
    fprintf(stderr, "%s\n", e.what());
    return 1;
  }
}
