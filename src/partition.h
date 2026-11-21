// Netlist partitioning: maps every gate to a logical process (LP).
#pragma once
#include <string>
#include <vector>

#include "netlist.h"

namespace hp {

struct Partition {
  uint32_t numLPs = 1;
  std::vector<uint32_t> gateLP;  // per gate
};

struct PartitionWeights {
  // Optional activity profile (from a short sequential pre-run). Empty = structural.
  const std::vector<uint64_t>* gateActivity = nullptr;
  const std::vector<uint64_t>* netActivity = nullptr;
  // Weight multiplier for edges into a flop's data pin. Below 1, the partitioner prefers
  // cutting at register inputs, where Time Warp can absorb stragglers (--absorb).
  double flopEdgeFactor = 1.0;
};

struct PartitionStats {
  uint32_t numLPs = 0;
  std::vector<uint64_t> gates;         // gates per LP
  std::vector<double> load;            // weighted load per LP
  double imbalance = 0;                // max load / mean load
  uint64_t cutNets = 0;                // nets read by an LP other than the driver's
  uint64_t remoteFanout = 0;           // sum over nets of #remote reader LPs
  double weightedRemoteFanout = 0;     // remoteFanout weighted by net activity
  double weightedTotalFanout = 0;      // all (net, reader LP) pairs weighted by activity
};

// Algorithms: roundrobin, random, dfs, cone, multilevel
Partition partitionNetlist(const Netlist& nl, uint32_t numLPs, const std::string& algo,
                           const PartitionWeights& w, uint64_t seed);
PartitionStats partitionStats(const Netlist& nl, const Partition& p, const PartitionWeights& w);
std::vector<std::string> partitionAlgorithms();

}  // namespace hp
