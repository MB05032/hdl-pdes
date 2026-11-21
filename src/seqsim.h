// Sequential event-driven reference simulator (the speedup baseline).
#pragma once
#include <cstdio>
#include <string>
#include <vector>

#include "common.h"

namespace hp {

struct SimConfig {
  Time endTime = 0;
  Stimulus stim;
  bool xinit = false;  // start nets at X instead of 0
  // Levelized zero-delay scheduling: combinational cells take no time and are
  // evaluated in topological order within a timestep; only flops (clock-to-Q) and,
  // in Time Warp, LP-boundary crossings advance time by one delta. The commit
  // signature then covers register/memory transitions only, since the delta at which
  // a combinational net settles depends on the partition.
  bool levelized = false;
};

struct SeqResult {
  uint64_t events = 0;        // net-update events consumed
  uint64_t transitions = 0;   // committed gate-output transitions
  uint64_t evals = 0;         // gate evaluations
  uint64_t timesteps = 0;
  uint64_t signature = 0;
  uint64_t regSignature = 0;  // register/memory transitions only (comparable across modes)
  uint64_t regTransitions = 0;
  double wallSec = 0;
};

struct SeqOptions {
  std::vector<uint64_t>* gateActivity = nullptr;  // per-gate evaluation counts
  std::vector<uint64_t>* netActivity = nullptr;   // per-net transition counts
  FILE* poDump = nullptr;  // PO values sampled just before every rising clock edge
  FILE* vcd = nullptr;     // VCD of primary outputs
};

SeqResult runSequential(const Netlist& nl, const SimConfig& cfg, const SeqOptions& opt = {});

}  // namespace hp
