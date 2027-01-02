// Replay and search engine of tools/autosplit.py.
//
// Input: a trace of the unit-level split (every unit a partition of its own): the unit graph
// (boundary ports, their phases and combinational dependencies) and, per sampled cycle, every eval
// of every unit with its cost and the input ports that changed. For any assignment of units to
// partitions the engine replays the conservative runtime of tools/gsplit.py:
//
//   - A boundary port that stays inside its partition needs no message and no extra eval: what its
//     reader did in a later eval is added to the eval that computed the value.
//   - A port that crosses gets the phase gsplit would give it (level, combinational hops through
//     other partitions), and its reader applies it at the first eval that needs it.
//   - Each partition does its evals of a cycle in phase order. An eval starts when the previous one
//     is done and the messages of its need set have arrived.
//
// The objective is the mean time per cycle over the sampled windows. All costs are measured (TSC
// cycles); the machine constants (message latency, message cost) come from the caller.
//
// If the trace is one of a single die, the other dies are played from a recording (tools/boundary.py). Each of them
// is a partition behind those of the die: it costs nothing, and what it sends is there at once.
#include <algorithm>
#include <array>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <chrono>
#include <cstring>
#include <unistd.h>
#include <map>
#include <numeric>
#include <random>
#include <set>
#include <string>
#include <thread>
#include <unordered_set>
#include <vector>
#include <x86intrin.h>

using std::vector;
typedef uint8_t u8;
typedef uint64_t events;                         // clock edges: bit 2c clock c rises, 2c + 1 it falls

static const int Z = 64;                         // phase (0, 0); phase (l, d) = 64 * (l + 1) + d

struct Trace {
  int nU, nP, nR, S, nW, nCk;
  vector<int> piO, piI;                          // per unit: the primary inputs it reads
  vector<events> vis, mask, ckMask, ev;          // events at which a unit is visited, a port is published, a clock of another partition
                                                 // (see below) has edges; events of each time step
  vector<int> nofall, lazy;                      // per unit: evaluates at every falling edge; logic behind ports and registers runs once,
                                                 // when it is needed (see Model.lazy in tools/nbagate.py)
  vector<int> src, base, words;                  // per port: unit, register phase or -1, 64-bit words
  vector<int> rdO, rd, depO, dep, order;         // per port: reader units, combinational dependencies (ports); topological order
  vector<int> ckU, ckPh, ckO, ckNeed;            // evals clocked by another partition (or a loopback): unit, phase, ports needed
  vector<int> ckCO, ckC;                         // ... and the ports that clock them
  vector<int> rU, rK, rPh;                       // per record: unit, kind (0 start of a step, 1 comb phase, 2 clocked phase, 3 falling edge), unit-level phase
  vector<float> rC, rCp, rCc, rCi;               // work; what of it the unit's previous / all earlier evals of the step already did;
                                                 // what of it settled the changed inputs before the clock edge
  vector<int> rO, rP, rD;                        // per record: changed ports, and the record that computed each value (-1: before the window)
  vector<float> rX;                              // per record: how much longer the work takes with cold caches (0: not at all)
  vector<float> rW, rS;                          // per changed port: its share of the logic behind the inputs that changed; the part of
                                                 // that logic that follows only inputs
  vector<int> step;                              // record range per time step
  vector<int> win, wcyc;                         // step range per window; clock cycles per window
  vector<int> fix;                               // per unit: its partition if that is fixed, -1 if not, -2 - m if it belongs on machine m,
                                                 // in the file also PLAYED - d: it is the d-th one that is played
  vector<int> rdC;                               // per (port, reader): the port clocks something there
  vector<int> lcP, lcU;                          // (port, reader unit) pairs where the port reaches a latch of the unit
  vector<int> ltU, ltX, ltE;                     // latches: unit, data port (or enable), and an enable that changes at the same level
  vector<int> pi;                                // per primary input: 64-bit words
  vector<double> far;                            // [unit * nW + window]: per cycle, what its work takes longer with cold caches
  int nO = 0;                                    // units that are not played: the first ones
};
static const int PLAYED = -1000;

template <class V> static bool rdv(FILE* f, V& v) {
  int64_t n; if (fread(&n, 8, 1, f) != 1) return false;
  v.resize(n); return !n || fread(v.data(), sizeof v[0], n, f) == (size_t)n; }

static bool load(const char* path, Trace& T) {
  FILE* f = fopen(path, "rb");
  if (!f) return false;
  bool ok = true;
  for (auto* v : {&T.vis, &T.mask, &T.ckMask, &T.ev}) ok = ok && rdv(f, *v);
  for (auto* v : {&T.piO, &T.piI, &T.nofall, &T.src, &T.base, &T.words, &T.rdO, &T.rd, &T.depO, &T.dep, &T.order, &T.ckU, &T.ckPh, &T.ckO, &T.ckNeed,
                  &T.rU, &T.rK, &T.rPh}) ok = ok && rdv(f, *v);
  for (auto* v : {&T.rC, &T.rCp, &T.rCc, &T.rCi, &T.rX, &T.rW, &T.rS}) ok = ok && rdv(f, *v);
  for (auto* v : {&T.rO, &T.rP, &T.rD, &T.step, &T.win, &T.wcyc, &T.fix, &T.lcP, &T.lcU, &T.rdC}) ok = ok && rdv(f, *v);
  ok = ok && rdv(f, T.pi) && rdv(f, T.lazy);
  if (!rdv(f, T.ckCO) || !rdv(f, T.ckC)) { T.ckCO.assign(T.ckU.size() + 1, 0); T.ckC.clear(); }     // (a file of an older version)
  if (!rdv(f, T.ltU) || !rdv(f, T.ltX) || !rdv(f, T.ltE)) T.ltU.clear();
  fclose(f);
  T.nU = T.nofall.size(); while (T.nO < std::min<int>(T.nU, T.fix.size()) && T.fix[T.nO] > PLAYED) T.nO++; T.nP = T.src.size(); T.nR = T.rU.size(); T.S = (int)T.step.size() - 1; T.nW = (int)T.win.size() - 1; T.nCk = T.ckU.size();
  T.far.assign((size_t)T.nU * T.nW, 0.0);
  for (int w = 0; ok && w < T.nW; w++) for (int r = T.step[T.win[w]]; r < T.step[T.win[w + 1]]; r++) T.far[(size_t)T.rU[r] * T.nW + w] += T.rC[r] * T.rX[r] / T.wcyc[w];
  return ok;
}

// Machine constants (TSC cycles), measured once per machine: tools/autosplit.py calibrate
struct Param {
  double lat = 150;                              // published on one core -> seen on another
  double msg = 60, word = 4;                     // per message, and per 64-bit word of it (packing, comparing), at the sender
  double app = 120, appw = 12;                   // per message at the receiver (its cache misses); per word that changed
  double step = 60;                              // per time step: finding out what is due
  double fix = 500, cin = 9.5;                   // an eval that does nothing; per input of the partition (looking for changes)
  double pi = 25;                                // per word of a primary input: making its values (at the falling edge)
  // Work takes longer the less of it is still in the core's caches: from `cold` of the way between warm and cold caches (in a
  // small partition) to `cold1` (in a large one), half way where the cold caches would cost `big` per clock cycle.
  double cold = 0.2, cold1 = 0.6, big = 3e4;
  int K = 4;                                     // partitions, and how many of them are played: the last ones
  int D = 0;
  // Several machines: the partitions are dealt out in blocks of K / M. Between two of them a message takes lat2, and costs each end `post`
  int M = 1; double lat2 = 0, post = 0;
  double size = 1;                               // as if all logic took this many times as long
  double rest = 0;                               // as if this share of the logic of a rising edge ran after its messages are sent
  int own() const { return K - D; }
  int mach(int P) const { return P < own() ? P * M / own() : M + P - own(); }
};

static double ticks() {                          // TSC cycles per microsecond
  static const double r = [] {
    const auto t = std::chrono::steady_clock::now(); const uint64_t c = __rdtsc(); double us;
    while ((us = std::chrono::duration<double, std::micro>(std::chrono::steady_clock::now() - t).count()) < 20000) {}
    return (__rdtsc() - c) / us; }();
  return r; }

struct Result {
  double wall = 0, bal = 0;                      // time per cycle; mean busy time per partition
  vector<double> busy, idle, evals_t, nev, unit; // evals_t: the busy time spent in evals; nev: their number; unit: the work of each unit
  int msgs = 0, evals = 0, clash = 0;            // clash: evals that the runtime cannot order, see Engine::between
  vector<vector<double>> per;                    // per partition: cost of each of its evals (mean per cycle)
  vector<vector<int>> phs;
};

struct Engine {
  const Trace& T; Param A;
  struct Wait { int q, k, f; };                  // eval k of partition q; f: this value also changes at falling edges
  struct Ev { int ph, P, k; events mask; };
  vector<int> ph, cross, seen, ridx, rstep, lastR, firstI, nofall, nin;
  vector<events> vis;
  vector<uint64_t> piP; vector<double> pi;       // per primary input: the partitions that read it; per partition: the cost of its own
  vector<vector<int>> phases, applyIdx;          // per partition: extra phases, sorted; per port: eval that applies it (0: the next step's first)
  vector<vector<vector<Wait>>> wait;             // [P][k]: what eval k waits for
  vector<vector<std::array<double, 2>>> pub, rcv;     // [P][k][falling edge]: cost of publishing, of receiving
  vector<Ev> evs;
  int stamp = 0, nmsg = 0, maxn = 0, clash = 0;
  vector<int> eck, est; int estamp = 0;          // per port: the eval that runs what it clocks in the partition looked at (if est is the stamp)
  vector<float> Cw, Cx; vector<u8> has, rclk;     // rclk: the record's work follows a clock edge in the fused partition
  Engine(const Trace& t, const Param& a) : T(t), A(a), ph(t.nP), cross(t.nP), seen(t.nP, 0), ridx(t.nR), rstep(t.nR), lastR(t.nU, -1), firstI(t.nU), eck(t.nP), est(t.nP, 0), rclk(t.nR) {}

  static constexpr events FALL = 0xaaaaaaaaaaaaaaaaull;
  static int kOf(const vector<int>& v, int p) { return 1 + int(std::lower_bound(v.begin(), v.end(), p) - v.begin()); }

  void structure(const vector<int>& part) {
    const int K = A.K;
    phases.assign(K, {}); vis.assign(K, 0); nofall.assign(K, 0); nin.assign(K, 0); pi.assign(K, 0.0); piP.assign(T.pi.size(), 0);
    for (int u = 0; u < T.nU; u++) { const int P = part[u]; vis[P] |= T.vis[u]; nofall[P] |= T.nofall[u];
      for (int i = T.piO[u]; i < T.piO[u + 1]; i++) { const int x = T.piI[i];
        if (!(piP[x] >> P & 1)) { piP[x] |= 1ull << P; nin[P]++; pi[P] += A.pi * T.pi[x]; } } }
    for (int x : T.order) {
      int p = T.base[x];
      const int P = part[T.src[x]];
      for (int i = T.depO[x]; i < T.depO[x + 1]; i++) {
        const int y = T.dep[i];
        p = std::max(p, ph[y] + (part[T.src[y]] != P ? 1 : 0));
      }
      ph[x] = p < 0 ? Z : p;
      cross[x] = 0;
      for (int i = T.rdO[x]; i < T.rdO[x + 1]; i++) if (part[T.rd[i]] != P) { cross[x] = 1; break; }
      if (cross[x] && ph[x] > Z) phases[P].push_back(ph[x]);
    }
    for (int i = 0; i < T.nCk; i++) if (T.ckPh[i] > Z) phases[part[T.ckU[i]]].push_back(T.ckPh[i]);
    // a value from another partition that reaches a latch: one more eval to settle it
    for (size_t i = 0; i < T.lcP.size(); i++) { const int x = T.lcP[i], P = part[T.lcU[i]];
      if (part[T.src[x]] != P && ph[x] + 1 > Z) phases[P].push_back(std::max(ph[x], Z) + 1); }
    applyIdx.resize(K); wait.resize(K); pub.resize(K); rcv.resize(K);
    vector<vector<events>> act(K);
    maxn = 1;
    for (int P = 0; P < K; P++) {
      auto& v = phases[P];
      std::sort(v.begin(), v.end()); v.erase(std::unique(v.begin(), v.end()), v.end());
      const int n = v.size() + 1;                      // the step's first eval, extra phases
      maxn = std::max(maxn, n);
      applyIdx[P].assign(T.nP, 0);
      wait[P].assign(n, {}); pub[P].assign(n, {}); rcv[P].assign(n, {}); act[P].assign(n, 0);
    }
    // need sets: backwards from what each eval publishes or clocks, through ports inside the partition
    vector<vector<vector<int>>> roots(K);
    for (int P = 0; P < K; P++) roots[P].resize(phases[P].size() + 1);
    for (int x = 0; x < T.nP; x++) if (cross[x] && ph[x] > Z) {
      const int P = part[T.src[x]], k = kOf(phases[P], ph[x]);
      act[P][k] |= T.mask[x];
      for (int i = T.depO[x]; i < T.depO[x + 1]; i++) roots[P][k].push_back(T.dep[i]);
    }
    for (int i = 0; i < T.nCk; i++) if (T.ckPh[i] > Z) {
      const int P = part[T.ckU[i]], k = kOf(phases[P], T.ckPh[i]);
      act[P][k] |= T.ckMask[i];
      for (int j = T.ckO[i]; j < T.ckO[i + 1]; j++) roots[P][k].push_back(T.ckNeed[j]);
    }
    for (size_t i = 0; i < T.lcP.size(); i++) { const int x = T.lcP[i], P = part[T.lcU[i]];
      if (part[T.src[x]] == P || ph[x] + 1 <= Z) continue;
      const int k = kOf(phases[P], std::max(ph[x], Z) + 1);
      act[P][k] |= T.mask[x]; roots[P][k].push_back(x); }
    vector<int> stk, early;
    clash = 0;
    // a latch's data and its enable change in the same moment, one in the partition and one elsewhere (Split._latch_inputs in tools/gsplit.py)
    for (size_t i = 0; i < T.ltU.size(); i++) { const int P = part[T.ltU[i]], lv = ph[T.ltE[i]] >> 6;
      if (P < A.own() && part[T.src[T.ltX[i]]] == P && follows(part, P, T.ltE[i], lv, false) && follows(part, P, T.ltX[i], lv, true)) clash++; }
    for (int P = 0; P < K; P++) {
      // what the clocks from other partitions clock here, also through gates of this partition, and at which phase
      estamp++;
      for (int i = 0; i < T.nCk; i++) if (T.ckPh[i] > Z && part[T.ckU[i]] == P) {
        stamp++; stk.assign(T.ckC.begin() + T.ckCO[i], T.ckC.begin() + T.ckCO[i + 1]);
        while (!stk.empty()) {
          const int x = stk.back(); stk.pop_back();
          if (seen[x] == stamp) continue;
          seen[x] = stamp;
          if (part[T.src[x]] == P) { for (int j = T.depO[x]; j < T.depO[x + 1]; j++) stk.push_back(T.dep[j]); continue; }
          if (est[x] != estamp || eck[x] > T.ckPh[i]) { est[x] = estamp; eck[x] = T.ckPh[i]; }
        }
      }
     for (size_t k = 1; k < roots[P].size(); k++) {
      stamp++; stk = roots[P][k]; early.clear();
      const int at = phases[P][k - 1];
      while (!stk.empty()) {
        const int x = stk.back(); stk.pop_back();
        if (seen[x] == stamp) continue;
        seen[x] = stamp;
        const int Q = part[T.src[x]];
        if (Q != P) {
          if (ph[x] >= at) continue;                   // (changes later in the step: sampled at the next one)
          if (est[x] == estamp && eck[x] > at) early.push_back(x);
          if (!applyIdx[P][x]) applyIdx[P][x] = k;
          wait[P][k].push_back({Q, ph[x] <= Z ? 0 : kOf(phases[Q], ph[x]), (T.mask[x] & FALL) != 0});
        } else for (int i = T.depO[x]; i < T.depO[x + 1]; i++) stk.push_back(T.dep[i]);
      }
      if (early.size() && P < A.own() && between(part, P, at)) clash++;
     }
    }
    // the first eval of a step: every message of earlier steps; publish costs per (sender eval, receiver)
    vector<std::map<std::array<int, 3>, std::array<int, 2>>> ch(K);     // (phase, receiver, clocks something): one channel each (words, changes at falling edges)
    for (int x = 0; x < T.nP; x++) if (cross[x]) {
      const int P = part[T.src[x]];
      uint64_t done = 0, clk = 0;
      for (int i = T.rdO[x]; i < T.rdO[x + 1]; i++) if (T.rdC[i]) clk |= 1ull << part[T.rd[i]];
      for (int i = T.rdO[x]; i < T.rdO[x + 1]; i++) {
        const int Q = part[T.rd[i]];
        if (Q == P || (done >> Q & 1) || (P >= A.own() && Q >= A.own())) continue;
        done |= 1ull << Q; nin[Q]++;
        auto& c = ch[P][{ph[x], Q, int(clk >> Q & 1)}]; c[0] += T.words[x]; c[1] |= (T.mask[x] & FALL) != 0;
      }
    }
    nmsg = 0;
    for (int P = 0; P < K; P++) for (auto& [key, c] : ch[P]) {
      const int k = key[0] <= Z ? 0 : kOf(phases[P], key[0]), f = c[1];
      wait[key[1]][0].push_back({P, k, f}); nmsg++;
      for (int e = 0; e <= f; e++) pub[P][k][e] += A.msg + A.word * c[0] + (A.mach(P) != A.mach(key[1]) ? A.post : 0.0);
    }
    for (int P = 0; P < K; P++) for (auto& w : wait[P]) {
      std::sort(w.begin(), w.end(), [](const Wait& a, const Wait& b) { return a.q != b.q ? a.q < b.q : a.k != b.k ? a.k < b.k : a.f > b.f; });
      w.erase(std::unique(w.begin(), w.end(), [](const Wait& a, const Wait& b) { return a.q == b.q && a.k == b.k; }), w.end());
    }
    // each message is received once, by the first eval that waits for it
    for (int P = 0; P < K; P++) { std::set<std::pair<int, int>> got;
      for (size_t i = 1; i <= wait[P].size(); i++) { const size_t k = i % wait[P].size();
        for (auto& w : wait[P][k]) if (got.insert({w.q, w.k}).second) for (int e = 0; e <= w.f; e++) rcv[P][k][e] += A.app + (A.mach(P) != A.mach(w.q) ? A.post : 0.0); } }
    evs.clear();
    for (int P = 0; P < A.own(); P++) for (size_t k = 0; k < phases[P].size(); k++) evs.push_back({phases[P][k], P, (int)k + 1, act[P][k + 1]});
    std::sort(evs.begin(), evs.end(), [](const Ev& a, const Ev& b) { return a.ph != b.ph ? a.ph < b.ph : a.P < b.P; });
  }

  // Does port x follow registers of partition P that change at this level (in: false: a value from another partition that does)?
  bool follows(const vector<int>& part, int P, int x, int level, bool in) {
    vector<int> stk{x};
    for (stamp++; !stk.empty();) {
      const int y = stk.back(); stk.pop_back();
      if (seen[y] == stamp) continue;
      seen[y] = stamp;
      if (part[T.src[y]] != P) { if (!in && ph[y] >> 6 == level) return true; continue; }
      if (in && T.base[y] >= 0 && T.base[y] >> 6 == level) return true;
      stk.insert(stk.end(), T.dep.begin() + T.depO[y], T.dep.begin() + T.depO[y + 1]);
    }
    return false;
  }

  // An output at phase `at` of partition P follows a clock from another partition whose flops here run later in the step. To
  // compute it, the clock has to be applied now, which runs them too early. That is right only if nothing else arrives in
  // between (as Split._schedule in tools/gsplit.py, which refuses the split otherwise).
  bool between(const vector<int>& part, int P, int at) const {
    for (int i = 0; i < T.nCk; i++) if (T.ckPh[i] == at && part[T.ckU[i]] == P) return false;    // (clocked logic runs at that phase anyway)
    int late = 0;
    for (int x = 0; x < T.nP; x++) if (est[x] == estamp && seen[x] == stamp && ph[x] < at) late = std::max(late, eck[x]);
    for (int x = 0; x < T.nP; x++) {
      if (!cross[x] || part[T.src[x]] == P || ph[x] < at || ph[x] >= late || (est[x] == estamp && eck[x] >= late)) continue;
      for (int i = T.rdO[x]; i < T.rdO[x + 1]; i++) if (part[T.rd[i]] == P) return true;
    }
    return false;
  }

  // replays every stride-th window, from window `off` on
  Result run(const vector<int>& part, int stride = 1, bool detail = false, int off = 0) {
    const int K = A.K, N = A.own();
    structure(part);
    Result R; R.busy.assign(K, 0); R.unit.assign(T.nU, 0); R.idle.assign(K, 0); R.evals_t.assign(K, 0); R.nev.assign(K, 0);
    vector<double> fx(K);                                // an eval of the partition that does nothing
    for (int P = 0; P < K; P++) fx[P] = A.fix + A.cin * nin[P];
    size_t ns = 0; double nc = 0;
    for (int w = off; w < T.nW; w += stride) { ns += T.win[w + 1] - T.win[w]; nc += T.wcyc[w]; }
    const size_t row = (size_t)K * maxn;
    Cw.assign(ns * row, 0.f); Cx.assign(ns * row, 0.f); has.assign(ns * row, 0);
    size_t si = 0;
    vector<double> cf(K);
    for (int w = off; w < T.nW; w += stride) for (int s = T.win[w]; s < T.win[w + 1]; s++, si++) {
      if (s == T.win[w]) {
        std::fill(cf.begin(), cf.end(), 0.0);
        for (int u = 0; u < T.nU; u++) cf[part[u]] += T.far[(size_t)u * T.nW + w];
        for (double& x : cf) x = A.cold + (A.cold1 - A.cold) * x * x / (x * x + A.big * A.big);
      }
      for (int r = T.step[s]; r < T.step[s + 1]; r++) {
        const int u = T.rU[r], P = part[u], kind = T.rK[r];
        // home: the eval (row * steps + partition * maxn + index) that does this work in the fused partition
        int hs = (int)si, idx = 0;
        if (kind == 0 || (kind == 3 && T.nofall[u])) has[si * row + P * maxn] = 1;
        if (kind == 2) idx = T.rPh[r] > Z ? kOf(phases[P], T.rPh[r]) : 0;
        if (kind != 0 && T.rO[r] < T.rO[r + 1]) {
          if (kind == 3) hs = -1;
          if (kind == 1) idx = 0;
          for (int i = T.rO[r]; i < T.rO[r + 1]; i++) {
            const int x = T.rP[i], d = T.rD[i];
            int as = (int)si, a = 0;
            if (part[T.src[x]] == P) { if (d >= 0 && lastR[T.src[x]] >= 0) { as = rstep[d]; a = ridx[d]; } else as = kind == 3 ? (int)si - 1 : (int)si; }
            else { a = kind == 3 ? 0 : applyIdx[P][x];
              if (kind == 3 && applyIdx[P][x] && si) { as = (int)si - 1; a = applyIdx[P][x]; }   // applied in the previous step here
              Cx[(size_t)std::max(as, 0) * row + P * maxn + a] += A.appw * T.words[x]; }
            if (as > hs || (as == hs && a > idx)) { hs = as; idx = a; }
          }
          if (hs < 0) { hs = (int)si; idx = 0; }
        }
        const int l = lastR[u];
        if (kind != 0 && T.lazy[u] && l >= T.step[s] && (rstep[l] > hs || (rstep[l] == hs && ridx[l] > idx))) {
          hs = rstep[l]; idx = ridx[l]; }                  // (it was put off until the registers had their new values)
        double g = T.rC[r];
        // Verilator settles the logic behind changed inputs before the clock edge, and evaluates what of it follows
        // registers too again after the edge. If the input's driver is in the same partition and follows the clock edge
        // itself, only the latter remains (and the logic that follows nothing but inputs, which moves there).
        double sh = 0; bool ck = kind == 0 || kind == 2;
        for (int i = T.rO[r]; i < T.rO[r + 1]; i++) { const int x = T.rP[i], d = T.rD[i];
          if (part[T.src[x]] == P && (d < 0 || (ridx[d] == 0 && rclk[d]))) { ck = true; sh += T.rW[i] * (1 - T.rS[i]); } }
        rclk[r] = ck; g -= sh * T.rCi[r];
        if (l >= T.step[s] && rstep[l] == hs && ridx[l] == idx) {
          g = std::max(g - (firstI[u] == idx ? T.rCc[r] : T.rCp[r]), 0.0);
        }
        g *= A.size * (1 + cf[P] * T.rX[r]);
        if (l < T.step[s]) firstI[u] = idx;
        ridx[r] = idx; rstep[r] = hs; lastR[u] = r;
        const size_t at = (size_t)hs * row + P * maxn + idx;
        Cw[at] += g; has[at] = 1; R.unit[u] += g;
      }
      if (s + 1 == T.win[w + 1]) std::fill(lastR.begin(), lastR.end(), -1);
    }
    if (detail) { R.per.assign(K, vector<double>(maxn + 1, 0)); R.phs = phases; }
    vector<double> tp(K), t0(K); vector<std::array<double, 2>> done(row);     // when what an eval published last at a rising, at a falling edge was there
    double total = 0;
    auto cost = [&](size_t at, int P, int k, bool rising) {
      double c = Cx[at] + pub[P][k][!rising] + rcv[P][k][!rising] + (k == 0 ? A.step + (rising ? 0.0 : pi[P]) : 0.0);
      if (has[at]) { const double e = fx[P] + Cw[at]; c += e; R.evals_t[P] += e; R.nev[P]++; }
      return c; };
    auto there = [&](const Wait& w, int P) { const auto& d = done[w.q * maxn + w.k];
      return w.q >= N ? 0.0 : (w.f ? std::max(d[0], d[1]) : d[0]) + (A.mach(w.q) == A.mach(P) ? A.lat : A.lat2); };
    si = 0;
    for (int w = off; w < T.nW; w += stride) {
      std::fill(tp.begin(), tp.end(), 0.0); std::fill(done.begin(), done.end(), std::array<double, 2>{});
      for (int s = T.win[w]; s < T.win[w + 1]; s++, si++) {
        const events ev = T.ev[s]; const size_t b = si * row;
        const bool rising = ev & ~FALL;
        for (int P = 0; P < N; P++) {
          double t = tp[P];
          if (vis[P] & ev) for (const Wait& q : wait[P][0]) t = std::max(t, there(q, P));
          t0[P] = t;
        }
        for (int P = 0; P < N; P++) {
          R.idle[P] += t0[P] - tp[P];
          const double c = cost(b + P * maxn, P, 0, rising);
          R.busy[P] += c; if (detail) R.per[P][rising ? 0 : maxn] += c;
          tp[P] = t0[P] + c;
          done[P * maxn][!rising] = tp[P] - (rising && has[b + P * maxn] ? A.rest * Cw[b + P * maxn] : 0.0);
        }
        for (const Ev& e : evs) {
          if (!(e.mask & ev)) continue;
          double t = tp[e.P];
          for (const Wait& q : wait[e.P][e.k]) t = std::max(t, there(q, e.P));
          R.idle[e.P] += t - tp[e.P];
          const double c = cost(b + e.P * maxn + e.k, e.P, e.k, true);
          R.busy[e.P] += c; if (detail) R.per[e.P][e.k] += c;
          tp[e.P] = done[e.P * maxn + e.k][!rising] = t + c;
        }
      }
      total += *std::max_element(tp.begin(), tp.end());
    }
    R.wall = total / nc;
    double sum = 0; for (int P = 0; P < K; P++) { R.busy[P] /= nc; R.idle[P] /= nc; R.evals_t[P] /= nc; R.nev[P] /= nc; sum += R.busy[P]; if (detail) for (auto& v : R.per[P]) v /= nc; }
    R.bal = sum / N; R.msgs = nmsg; R.clash = clash; for (double& x : R.unit) x /= nc;
    for (int P = 0; P < N; P++) R.evals += phases[P].size() + 1;
    return R;
  }
};

// Where unit u may go: anywhere, or on its machine
static bool may(const Trace& T, const Param& A, int u, int b) { const int f = T.fix[u]; return f == -1 ? b < A.own() : f >= 0 ? f == b : A.mach(b) == -2 - f; }
static int some(const Trace& T, const Param& A, int u, std::mt19937_64& g) {
  const int f = T.fix[u], C = A.own() / A.M; return f >= 0 ? f : f == -1 ? int(g() % A.own()) : (-2 - f) * C + int(g() % C); }

// A first assignment without replays: annealing on the largest load plus a price for every word that crosses, for every pair of
// partitions that talk, and for every value that crosses within a time step (which takes a phase of its own). Between machines
// the last two cost `far` more.
struct Quick {
  const Trace& T; const vector<double>& w; const Param& A; const int K; const double word, pair, comb, far;
  vector<vector<int>> out, in; vector<int> p, cnt, prs; vector<double> load; double S = 0;
  Quick(const Trace& t, const vector<double>& work, const Param& pm, double a, double b, double c, double f)
      : T(t), w(work), A(pm), K(pm.K), word(a), pair(b), comb(c), far(f), out(t.nU), in(t.nU), p(t.nU, 0), cnt((size_t)t.nP * K, 0), prs(K * K, 0), load(K, 0.0) {
    for (int x = 0; x < T.nP; x++) { bool ext = false;
      for (int i = T.rdO[x]; i < T.rdO[x + 1]; i++) if (T.rd[i] != T.src[x]) { in[T.rd[i]].push_back(x); cnt[(size_t)x * K]++; ext = true; }
      if (ext) out[T.src[x]].push_back(x); }
    for (double x : w) load[0] += x;
  }
  void cross(int x, int s, int k, int d) {       // port x, driven in partition s, begins (d = 1) or ceases (-1) to be read in k
    const double more = A.mach(s) == A.mach(k) ? 0.0 : far;
    S += d * (word * T.words[x] + (T.depO[x + 1] > T.depO[x] ? comb + more : 0.0));
    int& n = prs[s * K + k]; if (d > 0 ? n++ == 0 : --n == 0) S += d * (pair + more);
  }
  void move(int u, int b) {
    const int a = p[u]; if (a == b) return;
    for (int x : out[u]) for (int k = 0; k < K; k++) if (cnt[(size_t)x * K + k]) { if (k != a) cross(x, a, k, -1); if (k != b) cross(x, b, k, 1); }
    for (int x : in[u]) { const int s = p[T.src[x]]; int* c = &cnt[(size_t)x * K];
      if (--c[a] == 0 && a != s) cross(x, s, a, -1);
      if (c[b]++ == 0 && b != s) cross(x, s, b, 1); }
    load[a] -= w[u]; load[b] += w[u]; p[u] = b;
  }
  double J() const { return *std::max_element(load.begin(), load.end()) + S; }
  void anneal(std::mt19937_64& g, int n) {
    auto U = [&](double a) { return std::uniform_real_distribution<double>(0, a)(g); };
    const double mean = std::accumulate(w.begin(), w.end(), 0.0) / A.own() + 1;
    vector<int> fr; for (int u = 0; u < T.nU; u++) { if (T.fix[u] >= 0) move(u, T.fix[u]); else { fr.push_back(u); move(u, some(T, A, u, g)); } }
    if (fr.empty()) return;
    double cur = J(), bj = cur; vector<int> bp = p;
    for (int i = 0; i < n; i++) {
      const double temp = mean * 0.1 * pow(0.003, double(i) / n);
      const int u = fr[g() % fr.size()], a = p[u]; int v = -1, b = g() % A.own();
      if (U(1) < 0.3) { v = fr[g() % fr.size()]; b = p[v]; }
      if (a == b || !may(T, A, u, b) || (v >= 0 && !may(T, A, v, a))) continue;
      move(u, b); if (v >= 0) move(v, a);
      const double j = J();
      if (j <= cur || U(1) < exp((cur - j) / temp)) { cur = j; if (j < bj) { bj = j; bp = p; } }
      else { if (v >= 0) move(v, b); move(u, a); }
    }
    p = bp;
  }
};

static double objective(const Result& r) { return (r.wall + 0.05 * r.bal) * (1 + r.clash); }

static void canon(vector<int>& p, const vector<int>& fix, const Param& A) {     // numbers in the order in which they come, machine by machine
  for (int f : fix) if (f != -1 && f < A.own()) return;
  vector<int> m(A.K, -1), at(A.M, -1); int n = 0;
  for (int& x : p) if (x < A.own()) { int& a = at[A.mach(x)]; if (a < 0) a = n++ * (A.own() / A.M); if (m[x] < 0) m[x] = a++; x = m[x]; }
}

int main(int argc, char** argv) {
  if (argc < 3) { fprintf(stderr, "usage: autosplit TRACE.bin eval|search [name=value ...]  (assignments for eval on stdin, one per line)\n"); return 2; }
  Trace T;
  if (!load(argv[1], T)) { fprintf(stderr, "cannot read %s\n", argv[1]); return 1; }
  Param A; int threads = 1, stride = 1, keep = 12, starts = 8, rough = 4, firsts = 8; double secs = 20, effort = 40; uint64_t seed = 1;
  auto set = [&](const std::string& a) {
    const size_t e = a.find('='); if (e == std::string::npos) return;
    const std::string k = a.substr(0, e); const double v = atof(a.c_str() + e + 1);
    if (k == "lat") A.lat = v; else if (k == "msg") A.msg = v; else if (k == "word") A.word = v; else if (k == "app") A.app = v;
    else if (k == "appw") A.appw = v; else if (k == "step") A.step = v; else if (k == "fix") A.fix = v; else if (k == "cin") A.cin = v; else if (k == "pi") A.pi = v;
    else if (k == "cold") A.cold = v; else if (k == "cold1") A.cold1 = v; else if (k == "big") A.big = v;
    else if (k == "M") A.M = v; else if (k == "link") A.lat2 = v * ticks(); else if (k == "post") A.post = v * ticks(); else if (k == "size") A.size = v; else if (k == "rest") A.rest = v;
    else if (k == "K") A.K = v + A.D; else if (k == "threads") threads = v; else if (k == "stride") stride = v;
    else if (k == "secs") secs = v; else if (k == "seed") seed = v; else if (k == "keep") keep = v; else if (k == "starts") starts = v; else if (k == "rough") rough = v; else if (k == "firsts") firsts = v; else if (k == "effort") effort = v;
    else { fprintf(stderr, "unknown parameter %s\n", k.c_str()); exit(2); }
  };
  // (the partitions that are played come on top of K. An assignment does not name their units)
  for (int f : T.fix) if (f <= PLAYED) A.D = std::max(A.D, PLAYED - f + 1);
  A.K += A.D;
  for (int i = 3; i < argc; i++) set(argv[i]);
  const int N = A.own(), nO = T.nO;
  if (A.K > 64 || N % A.M) { fprintf(stderr, "K has to be a multiple of M, and at most 64 with the partitions that are played\n"); return 2; }
  const vector<int> fix = T.fix; auto place = [&](vector<int>& p) { for (int u = nO; u < T.nU; u++) p[u] = A.own() + PLAYED - fix[u]; };
  place(T.fix);
  auto show = [&](const vector<int>& p, const Result& r) {
    printf("{\"wall\": %.1f, \"bal\": %.1f, \"msgs\": %d, \"evals\": %d, \"clash\": %d, \"busy\": [", r.wall, r.bal, r.msgs, r.evals, r.clash);
    for (int P = 0; P < A.own(); P++) printf("%s%.1f", P ? ", " : "", r.busy[P]);
    printf("], \"evt\": ["); for (int P = 0; P < A.own(); P++) printf("%s%.1f", P ? ", " : "", r.evals_t[P]);
    printf("], \"nev\": ["); for (int P = 0; P < A.own(); P++) printf("%s%.2f", P ? ", " : "", r.nev[P]);
    printf("], \"idle\": ["); for (int P = 0; P < A.own(); P++) printf("%s%.1f", P ? ", " : "", r.idle[P]);
    printf("], \"unit\": ["); for (int u = 0; u < nO; u++) printf("%s%.1f", u ? ", " : "", r.unit[u]);
    if (!r.per.empty()) {
      printf("], \"evs\": [");
      for (int P = 0; P < A.own(); P++) {
        printf("%s[[0, 0, %.1f]", P ? ", " : "", r.per[P][0]);
        for (size_t k = 0; k < r.phs[P].size(); k++) printf(", [%d, %d, %.1f]", r.phs[P][k] / 64 - 1, r.phs[P][k] % 64, r.per[P][k + 1]);
        printf(", [-9, 0, %.1f]]", r.per[P].back());
      }
    }
    printf("], \"part\": ["); for (int i = 0; i < nO; i++) printf("%s%d", i ? ", " : "", p[i]);
    printf("]}\n");
  };
  if (!strcmp(argv[2], "eval")) {
    // stdin: assignments (a partition per unit); name=value sets a parameter for those that follow
    Engine E(T, A); vector<int> p(T.nU); int c = 0; char w[64];
    puts("ready"); fflush(stdout);                     // (the trace file may go away)
    while (scanf("%63s", w) == 1) {
      if (strchr(w, '=')) { set(w); E.A = A; continue; }
      p[c++] = atoi(w);
      if (c < nO) continue;
      c = 0; place(p); show(p, E.run(p, stride, true)); fflush(stdout);
    }
    return 0;
  }
  // search: simulated annealing on replays, one chain per start (a given assignment, or a quick first one). A chain ends after
  // `effort` replays per unit, or when its share of `secs` is over (if not, the result does not depend on the machine)
  vector<double> work(T.nU, 0);
  double ft = 0; for (double x : T.far) ft += x / T.nW / N;       // (as if in equal partitions)
  const double cf = A.cold + (A.cold1 - A.cold) * ft * ft / (ft * ft + A.big * A.big);
  for (int r = 0; r < T.nR; r++) work[T.rU[r]] += A.size * T.rC[r] * (1 + cf * T.rX[r]);
  double cycs = 0; for (int w : T.wcyc) cycs += w;
  for (int u = 0; u < T.nU; u++) work[u] = work[u] / cycs + 1;
  vector<vector<int>> nb(T.nU);                        // connected units
  for (int x = 0; x < T.nP; x++) for (int i = T.rdO[x]; i < T.rdO[x + 1]; i++) if (T.rd[i] != T.src[x]) { nb[T.src[x]].push_back(T.rd[i]); nb[T.rd[i]].push_back(T.src[x]); }
  vector<int> freeU; for (int u = 0; u < T.nU; u++) if (T.fix[u] < 0) freeU.push_back(u);
  vector<double> cum; for (int u : freeU) cum.push_back((cum.empty() ? 0.0 : cum.back()) + work[u]);
  vector<vector<int>> seeds; { vector<int> p(T.nU); int c = 0; bool ok = !isatty(0); while (ok) { ok = scanf("%d", &p[c]) == 1; if (ok && ++c == nO) { place(p); seeds.push_back(p); c = 0; } } }
  struct Best { double j; vector<int> p; };
  vector<vector<Best>> tops(starts);
  std::atomic<int> next{0}; std::atomic<uint64_t> nev{0};
  const double tsec = secs * threads / starts;
  auto chain = [&](int s) {
    std::mt19937_64 g(seed * 1000003 + s);
    auto U = [&](double a) { return std::uniform_real_distribution<double>(0, a)(g); };
    Engine E(T, A);
    vector<int> p(T.nU);
    const auto t0 = std::chrono::steady_clock::now();
    auto el = [&] { return std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count(); };
    // the first part of the time on fewer windows, other ones in every chain: a rough answer is enough there, and it is faster
    int skip = std::max(1, std::min(rough, T.nW / stride / 4)) * stride, off = s % skip;
    double done = 0; const double todo = effort * freeU.size();
    auto eval = [&](const vector<int>& q) { nev++; done += double(stride) / skip; return objective(E.run(q, skip, false, off)); };
    auto progress = [&] { return std::max(done / todo, el() / tsec); };
    double cur = 1e300;
    if (s < (int)seeds.size()) {
      p = seeds[s];
      for (int u = 0; u < T.nU; u++) if (!may(T, A, u, p[u])) p[u] = T.fix[u] >= 0 ? T.fix[u] : T.fix[u] == -1 ? p[u] % N : (-2 - T.fix[u]) * (N / A.M) + p[u] % (N / A.M);
      cur = eval(p);
    } else for (int i = 0; i < firsts && (!i || el() < 0.15 * tsec); i++) {      // the best of a few quick first ones, for different prices
      auto L = [&](double a, double b) { return a * pow(b / a, U(1)); };
      Quick q(T, work, A, L(A.word, 10 * A.word), L(A.msg + A.app, 4 * (A.msg + A.app)), L(0.05 * A.fix, 2 * A.fix), A.M > 1 ? L(0.01, 1) * A.lat2 + 2 * A.post : 0.0);
      q.anneal(g, 200000);
      const double j = eval(q.p); if (j < cur) { cur = j; p = q.p; }
    }
    vector<int> bp = p; double bj = cur;
    std::map<vector<int>, double> top;
    auto note = [&](const vector<int>& q, double j) {
      vector<int> c = q; canon(c, T.fix, A); top.emplace(c, j);
      if ((int)top.size() > 4 * keep) { vector<std::pair<double, vector<int>>> v; for (auto& t : top) v.push_back({t.second, t.first}); std::sort(v.begin(), v.end()); top.clear(); for (int i = 0; i < 2 * keep; i++) top.emplace(v[i].second, v[i].first); } };
    note(p, cur);
    const double T0 = s < (int)seeds.size() ? 0.01 : 0.03, T1 = 0.0008;
    double e = 0;
    while (freeU.size() && (e = progress()) < 1) {
      if (skip > stride && e > 0.6) {                      // from here on as precise as it is meant to be
        skip = stride; off = 0; top.clear(); p = bp; cur = bj = eval(p); note(p, cur);
      }
      const double temp = T0 * pow(T1 / T0, e) * bj;
      vector<int> q = p;
      const double m = U(1);
      // (half of the time a unit with work to do: moving idle ones rarely matters)
      auto pick = [&] { return freeU[U(1) < 0.5 ? g() % freeU.size() : std::min<size_t>(std::upper_bound(cum.begin(), cum.end(), U(cum.back())) - cum.begin(), freeU.size() - 1)]; };
      const int u = pick();
      if (A.M > 1 && U(1) < 0.1) {                     // swap two partitions
        const int b = g() % N; for (int v = 0; v < T.nU; v++) if (T.fix[v] < 0) q[v] = p[v] == p[u] ? b : p[v] == b ? p[u] : p[v];
      } else if (m < 0.45) {                                  // one unit, to a neighbour's partition or any
        int to = nb[u].size() && U(1) < 0.7 ? p[nb[u][g() % nb[u].size()]] : int(g() % N);
        if (to == q[u] || !may(T, A, u, to)) to = some(T, A, u, g);
        q[u] = to;
      } else if (m < 0.75) {                           // swap two units
        const int v = pick();
        std::swap(q[u], q[v]);
      } else {                                         // a unit with some of its neighbours
        const int to = some(T, A, u, g); q[u] = to; int n = 1 + g() % 4;
        for (size_t i = 0; i < nb[u].size() && n; i++) { const int v = nb[u][g() % nb[u].size()]; if (T.fix[v] < 0 && p[v] == p[u]) { q[v] = to; n--; } }
      }
      bool ok = q != p; for (int v = 0; ok && v < T.nU; v++) ok = q[v] == p[v] || may(T, A, v, q[v]);
      if (!ok) continue;
      const double j = eval(q);
      if (j < cur || U(1) < exp((cur - j) / temp)) { p = q; cur = j; note(p, j); if (j < bj) { bj = j; bp = p; } }
      else if (e > 0.6 && cur > 1.02 * bj) { p = bp; cur = bj; }
    }
    vector<Best> v; for (auto& t : top) v.push_back({t.second, t.first});
    std::sort(v.begin(), v.end(), [](const Best& a, const Best& b) { return a.j < b.j; });
    if ((int)v.size() > keep) v.resize(keep);
    tops[s] = v;
  };
  vector<std::thread> th;
  for (int i = 0; i < threads; i++) th.emplace_back([&] { for (int s; (s = next++) < starts;) chain(s); });
  for (auto& t : th) t.join();
  // the best of every chain, evaluated on all windows
  std::map<vector<int>, double> all; for (auto& v : tops) for (auto& b : v) all.emplace(b.p, 0.0);
  vector<std::pair<const vector<int>*, Result>> v; for (auto& a : all) v.push_back({&a.first, {}});
  std::atomic<size_t> at{0}; th.clear();
  for (int i = 0; i < threads; i++) th.emplace_back([&] { Engine E(T, A); for (size_t j; (j = at++) < v.size();) v[j].second = E.run(*v[j].first, 1, true); });
  for (auto& t : th) t.join();
  std::sort(v.begin(), v.end(), [](const auto& a, const auto& b) { return objective(a.second) < objective(b.second); });
  for (auto& a : v) show(*a.first, a.second);
  fprintf(stderr, "%llu evaluations\n", (unsigned long long)nev.load());
  return 0;
}
