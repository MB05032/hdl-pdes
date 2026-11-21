#include "partition.h"

#include <algorithm>
#include <numeric>
#include <stdexcept>

#include "common.h"

namespace hp {

namespace {

struct Graph {
  uint32_t n = 0;
  std::vector<double> vw;              // vertex weights
  std::vector<uint32_t> start, adj;    // CSR
  std::vector<double> ew;
};

double vertexWeight(const PartitionWeights& w, uint32_t g) {
  return w.gateActivity ? 1.0 + (double)(*w.gateActivity)[g] : 1.0;
}
double netWeight(const PartitionWeights& w, uint32_t n) {
  return w.netActivity ? 1.0 + (double)(*w.netActivity)[n] : 1.0;
}

// Build CSR from an unordered edge list, merging parallel edges.
Graph buildGraph(uint32_t n, std::vector<double> vw,
                 std::vector<std::tuple<uint32_t, uint32_t, double>>& edges) {
  Graph G;
  G.n = n;
  G.vw = std::move(vw);
  std::vector<std::vector<std::pair<uint32_t, double>>> lists(n);
  for (auto& [a, b, w] : edges) {
    if (a == b) continue;
    lists[a].push_back({b, w});
    lists[b].push_back({a, w});
  }
  G.start.assign(n + 1, 0);
  for (uint32_t v = 0; v < n; v++) {
    auto& L = lists[v];
    std::sort(L.begin(), L.end());
    size_t o = 0;
    for (size_t i = 0; i < L.size(); i++) {
      if (o > 0 && L[o - 1].first == L[i].first) L[o - 1].second += L[i].second;
      else L[o++] = L[i];
    }
    L.resize(o);
    G.start[v + 1] = G.start[v] + (uint32_t)o;
  }
  G.adj.resize(G.start[n]);
  G.ew.resize(G.start[n]);
  for (uint32_t v = 0; v < n; v++) {
    uint32_t p = G.start[v];
    for (auto& [u, w] : lists[v]) { G.adj[p] = u; G.ew[p] = w; p++; }
  }
  return G;
}

// Gate graph: driver -- reader edges for every internally driven net. Primary inputs
// and constants are excluded: every LP computes them locally, so they cost nothing.
Graph gateGraph(const Netlist& nl, const PartitionWeights& w) {
  std::vector<std::tuple<uint32_t, uint32_t, double>> edges;
  for (uint32_t net = 0; net < nl.numNets; net++) {
    int32_t d = nl.driver[net];
    if (d < 0) continue;
    double ew = netWeight(w, net);
    for (uint32_t j = nl.readStart[net]; j < nl.readStart[net + 1]; j++) {
      uint32_t r = nl.readList[j];
      bool flopData = isFlop(nl.gates[r].type) && nl.clockOf(nl.gates[r]) != net;
      edges.emplace_back((uint32_t)d, r, flopData ? ew * w.flopEdgeFactor : ew);
    }
  }
  std::vector<double> vw(nl.gates.size());
  for (uint32_t g = 0; g < nl.gates.size(); g++) vw[g] = vertexWeight(w, g);
  return buildGraph((uint32_t)nl.gates.size(), std::move(vw), edges);
}

// Split an ordering into k contiguous chunks of near-equal weight.
std::vector<uint32_t> chunkOrder(const std::vector<uint32_t>& order, const std::vector<double>& vw,
                                 uint32_t k) {
  double total = 0;
  for (auto v : order) total += vw[v];
  std::vector<uint32_t> part(vw.size(), 0);
  double acc = 0;
  for (auto v : order) {
    uint32_t p = (uint32_t)std::min<double>(k - 1, (acc + vw[v] * 0.5) / total * k);
    part[v] = p;
    acc += vw[v];
  }
  return part;
}

// Depth-first post-order over fanin, starting from sinks (flops and PO drivers).
std::vector<uint32_t> dfsOrder(const Netlist& nl) {
  std::vector<uint8_t> seen(nl.gates.size(), 0);
  std::vector<uint32_t> order;
  order.reserve(nl.gates.size());
  std::vector<std::pair<uint32_t, uint16_t>> st;
  auto visit = [&](uint32_t root) {
    if (seen[root]) return;
    seen[root] = 1;
    st.push_back({root, 0});
    while (!st.empty()) {
      auto& [g, k] = st.back();
      const Gate& G = nl.gates[g];
      if (k < G.nin) {
        uint32_t in = nl.in(G)[k++];
        int32_t d = nl.driver[in];
        if (d >= 0 && !seen[d] && !isFlop(nl.gates[d].type)) {
          seen[d] = 1;
          st.push_back({(uint32_t)d, 0});
        }
      } else {
        order.push_back(g);
        st.pop_back();
      }
    }
  };
  for (auto o : nl.outputs)
    if (nl.driver[o] >= 0) visit((uint32_t)nl.driver[o]);
  for (uint32_t g = 0; g < nl.gates.size(); g++)
    if (isFlop(nl.gates[g].type)) visit(g);
  for (uint32_t g = 0; g < nl.gates.size(); g++) visit(g);
  return order;
}

std::vector<uint32_t> coneAssign(const Netlist& nl, uint32_t k, const PartitionWeights& w) {
  const uint32_t G = (uint32_t)nl.gates.size();
  std::vector<int32_t> part(G, -1);
  std::vector<double> load(k, 0);
  double total = 0;
  for (uint32_t g = 0; g < G; g++) total += vertexWeight(w, g);
  const double cap = total / k * 1.03;
  std::vector<uint32_t> cone, st;
  std::vector<double> affinity(k);
  std::vector<uint32_t> stamp(G, 0);
  uint32_t epoch = 0;
  // Sinks in DFS order keep related cones adjacent.
  std::vector<uint32_t> order = dfsOrder(nl), sinks;
  for (auto g : order)
    if (isFlop(nl.gates[g].type) || nl.isOutput[nl.gates[g].out]) sinks.push_back(g);
  for (auto s : sinks) {
    if (part[s] >= 0) continue;
    epoch++;
    cone.clear();
    std::fill(affinity.begin(), affinity.end(), 0.0);
    st.assign(1, s);
    stamp[s] = epoch;
    double cw = 0;
    while (!st.empty()) {
      uint32_t g = st.back();
      st.pop_back();
      cone.push_back(g);
      cw += vertexWeight(w, g);
      const Gate& gg = nl.gates[g];
      for (uint16_t i = 0; i < gg.nin; i++) {
        int32_t d = nl.driver[nl.in(gg)[i]];
        if (d < 0 || stamp[d] == epoch) continue;
        stamp[d] = epoch;
        if (part[d] >= 0) affinity[part[d]] += 1;
        else if (!isFlop(nl.gates[d].type)) st.push_back((uint32_t)d);
        else affinity[0] += 0;  // flops are their own sinks
      }
    }
    int best = -1;
    for (uint32_t p = 0; p < k; p++)
      if (load[p] + cw <= cap && (best < 0 || affinity[p] > affinity[best] ||
                                  (affinity[p] == affinity[best] && load[p] < load[best])))
        best = (int)p;
    if (best < 0) best = (int)(std::min_element(load.begin(), load.end()) - load.begin());
    for (auto g : cone) part[g] = best;
    load[best] += cw;
  }
  std::vector<uint32_t> out(G);
  for (uint32_t g = 0; g < G; g++) out[g] = part[g] < 0 ? 0 : (uint32_t)part[g];
  return out;
}

// ---------------------------------------------------------------- multilevel k-way
double cutOf(const Graph& g, const std::vector<uint32_t>& part) {
  double c = 0;
  for (uint32_t v = 0; v < g.n; v++)
    for (uint32_t j = g.start[v]; j < g.start[v + 1]; j++)
      if (part[g.adj[j]] != part[v]) c += g.ew[j];
  return c / 2;
}

void refine(const Graph& g, std::vector<uint32_t>& part, uint32_t k, double maxLoad, uint64_t seed,
            int passes) {
  std::vector<double> load(k, 0), conn(k, 0);
  for (uint32_t v = 0; v < g.n; v++) load[part[v]] += g.vw[v];
  std::vector<uint32_t> order(g.n), touched;
  std::iota(order.begin(), order.end(), 0);
  for (int pass = 0; pass < passes; pass++) {
    for (uint32_t i = g.n; i > 1; i--)
      std::swap(order[i - 1], order[mix64(seed + pass * 7919 + i) % i]);
    uint32_t moved = 0;
    for (uint32_t v : order) {
      uint32_t own = part[v];
      touched.clear();
      for (uint32_t j = g.start[v]; j < g.start[v + 1]; j++) {
        uint32_t p = part[g.adj[j]];
        if (conn[p] == 0) touched.push_back(p);
        conn[p] += g.ew[j];
      }
      bool over = load[own] > maxLoad;
      int best = -1;
      double bestGain = 0;
      for (uint32_t p : touched) {
        if (p == own || load[p] + g.vw[v] > maxLoad) continue;
        double gain = conn[p] - conn[own];
        bool better = gain > bestGain ||
                      (gain == bestGain && best >= 0 && load[p] < load[best]) ||
                      (gain == bestGain && best < 0 && gain == 0 &&
                       load[own] - load[p] > g.vw[v]);
        if (better && (gain > 0 || over || load[own] - load[p] > g.vw[v])) {
          best = (int)p;
          bestGain = gain;
        }
      }
      if (best < 0 && over) {  // forced balance move to the lightest part
        uint32_t light = (uint32_t)(std::min_element(load.begin(), load.end()) - load.begin());
        if (light != own) best = (int)light;
      }
      for (uint32_t p : touched) conn[p] = 0;
      if (best >= 0) {
        load[own] -= g.vw[v];
        load[best] += g.vw[v];
        part[v] = (uint32_t)best;
        moved++;
      }
    }
    if (moved == 0) break;
  }
}

std::vector<uint32_t> multilevel(const Graph& g0, uint32_t k, uint64_t seed) {
  std::vector<Graph> levels;
  std::vector<std::vector<uint32_t>> maps;  // fine vertex -> coarse vertex
  levels.push_back(g0);
  double total = std::accumulate(g0.vw.begin(), g0.vw.end(), 0.0);
  const double maxVW = std::max(1.0, total / (k * 12.0));
  const uint32_t target = std::max<uint32_t>(40 * k, 200);
  while (levels.back().n > target) {
    const Graph& g = levels.back();
    std::vector<int32_t> match(g.n, -1);
    std::vector<uint32_t> order(g.n);
    std::iota(order.begin(), order.end(), 0);
    for (uint32_t i = g.n; i > 1; i--)
      std::swap(order[i - 1], order[mix64(seed * 31 + levels.size() * 1000003 + i) % i]);
    std::vector<uint32_t> cmap(g.n);
    uint32_t nc = 0;
    for (uint32_t v : order) {
      if (match[v] >= 0) continue;
      int32_t best = -1;
      double bw = -1;
      for (uint32_t j = g.start[v]; j < g.start[v + 1]; j++) {
        uint32_t u = g.adj[j];
        if (match[u] >= 0 || u == v || g.vw[u] + g.vw[v] > maxVW) continue;
        // heavy edge first, prefer light partners
        double score = g.ew[j] / (g.vw[u] + g.vw[v]);
        if (score > bw) { bw = score; best = (int32_t)u; }
      }
      match[v] = best >= 0 ? best : (int32_t)v;
      if (best >= 0) match[best] = (int32_t)v;
      cmap[v] = nc;
      if (best >= 0) cmap[best] = nc;
      nc++;
    }
    if (nc > g.n * 0.95) break;
    std::vector<double> vw(nc, 0);
    for (uint32_t v = 0; v < g.n; v++) vw[cmap[v]] += g.vw[v];
    std::vector<std::tuple<uint32_t, uint32_t, double>> edges;
    edges.reserve(g.adj.size() / 2);
    for (uint32_t v = 0; v < g.n; v++)
      for (uint32_t j = g.start[v]; j < g.start[v + 1]; j++)
        if (v < g.adj[j]) edges.emplace_back(cmap[v], cmap[g.adj[j]], g.ew[j]);
    Graph c = buildGraph(nc, std::move(vw), edges);
    maps.push_back(std::move(cmap));
    levels.push_back(std::move(c));
  }

  // Initial partition: several BFS-growth orderings on the coarsest graph.
  const Graph& gc = levels.back();
  auto maxLoadFor = [&](const Graph& g) {
    double mv = *std::max_element(g.vw.begin(), g.vw.end());
    return std::max(total / k * 1.03, total / k + mv);
  };
  std::vector<uint32_t> best;
  double bestCut = 1e300;
  for (int trial = 0; trial < 8; trial++) {
    std::vector<uint32_t> order;
    std::vector<uint8_t> seen(gc.n, 0);
    uint32_t startV = (uint32_t)(mix64(seed + trial * 104729) % gc.n);
    for (uint32_t s0 = 0; s0 < gc.n; s0++) {
      uint32_t s = (startV + s0) % gc.n;
      if (seen[s]) continue;
      seen[s] = 1;
      size_t head = order.size();
      order.push_back(s);
      while (head < order.size()) {
        uint32_t v = order[head++];
        for (uint32_t j = gc.start[v]; j < gc.start[v + 1]; j++)
          if (!seen[gc.adj[j]]) { seen[gc.adj[j]] = 1; order.push_back(gc.adj[j]); }
      }
    }
    auto part = chunkOrder(order, gc.vw, k);
    refine(gc, part, k, maxLoadFor(gc), seed + trial, 20);
    double c = cutOf(gc, part);
    if (c < bestCut) { bestCut = c; best = part; }
  }
  // Uncoarsen with refinement at every level.
  for (int lvl = (int)maps.size() - 1; lvl >= 0; lvl--) {
    const Graph& fine = levels[lvl];
    std::vector<uint32_t> p(fine.n);
    for (uint32_t v = 0; v < fine.n; v++) p[v] = best[maps[lvl][v]];
    refine(fine, p, k, maxLoadFor(fine), seed + lvl, 10);
    best = std::move(p);
  }
  if (maps.empty()) refine(g0, best, k, maxLoadFor(g0), seed, 10);
  return best;
}

}  // namespace

std::vector<std::string> partitionAlgorithms() {
  return {"roundrobin", "random", "dfs", "cone", "multilevel"};
}

Partition partitionNetlist(const Netlist& nl, uint32_t k, const std::string& algo,
                           const PartitionWeights& w, uint64_t seed) {
  Partition p;
  p.numLPs = k;
  const uint32_t G = (uint32_t)nl.gates.size();
  if (k <= 1) {
    p.gateLP.assign(G, 0);
    return p;
  }
  std::vector<double> vw(G);
  for (uint32_t g = 0; g < G; g++) vw[g] = vertexWeight(w, g);
  if (algo == "roundrobin") {
    p.gateLP.resize(G);
    for (uint32_t g = 0; g < G; g++) p.gateLP[g] = g % k;
  } else if (algo == "random") {
    p.gateLP.resize(G);
    for (uint32_t g = 0; g < G; g++) p.gateLP[g] = (uint32_t)(mix64(seed ^ (g * 0x9e37ull)) % k);
  } else if (algo == "dfs") {
    p.gateLP = chunkOrder(dfsOrder(nl), vw, k);
  } else if (algo == "cone") {
    p.gateLP = coneAssign(nl, k, w);
  } else if (algo == "multilevel") {
    p.gateLP = multilevel(gateGraph(nl, w), k, seed);
  } else {
    throw std::runtime_error("unknown partitioner " + algo);
  }
  return p;
}

PartitionStats partitionStats(const Netlist& nl, const Partition& p, const PartitionWeights& w) {
  PartitionStats s;
  s.numLPs = p.numLPs;
  s.gates.assign(p.numLPs, 0);
  s.load.assign(p.numLPs, 0);
  for (uint32_t g = 0; g < nl.gates.size(); g++) {
    s.gates[p.gateLP[g]]++;
    s.load[p.gateLP[g]] += vertexWeight(w, g);
  }
  double mean = std::accumulate(s.load.begin(), s.load.end(), 0.0) / p.numLPs;
  s.imbalance = *std::max_element(s.load.begin(), s.load.end()) / mean;
  std::vector<uint32_t> seen(p.numLPs, UINT32_MAX);
  for (uint32_t net = 0; net < nl.numNets; net++) {
    int32_t d = nl.driver[net];
    if (d < 0) continue;
    uint32_t own = p.gateLP[d];
    uint32_t remote = 0, readers = 0;
    for (uint32_t j = nl.readStart[net]; j < nl.readStart[net + 1]; j++) {
      uint32_t lp = p.gateLP[nl.readList[j]];
      if (seen[lp] == net) continue;
      seen[lp] = net;
      readers++;
      if (lp != own) remote++;
    }
    double nw = netWeight(w, net);
    s.cutNets += remote > 0;
    s.remoteFanout += remote;
    s.weightedRemoteFanout += remote * nw;
    s.weightedTotalFanout += readers * nw;
  }
  return s;
}

}  // namespace hp
