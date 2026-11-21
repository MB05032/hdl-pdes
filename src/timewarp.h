// Optimistic (Time Warp) parallel gate-level simulation kernel.
//
// Each partition of the netlist is a logical process (LP). LPs are distributed over
// worker threads (shared-memory / SMT execution, in the style of WARPED2). An LP
// executes events optimistically; a straggler message (timestamp <= the LP's local
// virtual time) triggers a rollback using incremental state saving, and messages the
// rolled-back computation sent are cancelled with anti-messages (aggressive) or only
// if re-execution does not regenerate them (lazy). GVT is computed periodically and
// used for fossil collection and committing results.
#pragma once
#include <string>
#include <vector>

#include "partition.h"
#include "seqsim.h"

namespace hp {

enum class Cancellation { Aggressive, Lazy };
enum class GvtMode { Async, Sync };  // Fujimoto-Hybinette style vs. stop-the-world barrier

struct TWConfig {
  uint32_t numThreads = 1;
  Cancellation cancel = Cancellation::Aggressive;
  Time window = 0;               // optimism window beyond GVT in time units (0 = unbounded)
  double gvtPeriodSec = 0.0005;  // max wall time between GVT rounds
  bool pinThreads = false;
  GvtMode gvtMode = GvtMode::Async;
  bool adaptiveWindow = true;    // shrink/grow the window from the observed rollback ratio
  uint64_t flowLimit = 20000;    // pause optimism while another LP's backlog exceeds this (0 = off)
  bool absorb = true;            // absorb stragglers on nets read only by flop data pins
  Time lpLookahead = 0;          // an LP may run at most this far ahead of its source LPs (0 = off)
};

struct LPStats {
  uint64_t gates = 0;
  uint64_t processed = 0;        // events executed (including later rolled back)
  uint64_t rolledBack = 0;       // events undone by rollbacks
  uint64_t committed = 0;        // events fossil-collected (= processed - rolledBack)
  uint64_t timesteps = 0;        // timesteps executed
  uint64_t rollbacks = 0;
  uint64_t primaryRollbacks = 0;    // caused by straggler positive messages
  uint64_t secondaryRollbacks = 0;  // caused by anti-messages
  uint64_t rollbackDistance = 0;    // sum of (LVT - rollback time)
  uint64_t msgsSent = 0;
  uint64_t msgsRecv = 0;
  uint64_t antiSent = 0;
  uint64_t antiRecv = 0;
  uint64_t lazyHits = 0;         // messages reused under lazy cancellation
  uint64_t annihilatedInBatch = 0;  // positive/anti pairs cancelled on arrival
  uint64_t absorbed = 0;         // stragglers re-timed instead of rolled back (flop-only readers)
  uint64_t evals = 0;
  uint64_t transitions = 0;      // committed gate-output transitions
  uint64_t signature = 0;
  uint64_t peakUndo = 0, peakProcessed = 0, peakSent = 0;
  double rollbackSec = 0;
};

struct ThreadStats {
  double busySec = 0, rollbackSec = 0, gvtSec = 0, idleSec = 0, commSec = 0;
  uint64_t timesteps = 0;
  uint64_t throttled = 0;  // loop iterations held back by flow control
};

struct GvtSample {
  double wall;
  Time gvt;
  uint64_t processed, rolledBack, committed;
};

struct TWResult {
  std::vector<LPStats> lps;
  std::vector<ThreadStats> threads;
  std::vector<GvtSample> samples;
  uint64_t gvtRounds = 0;
  double windowSum = 0;          // for the mean adaptive window
  uint64_t windowSamples = 0;
  uint64_t signature = 0;
  uint64_t transitions = 0;
  double wallSec = 0;
};

TWResult runTimeWarp(const Netlist& nl, const Partition& part, const SimConfig& cfg,
                     const TWConfig& tw);

}  // namespace hp
