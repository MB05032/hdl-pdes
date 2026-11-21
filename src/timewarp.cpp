#include "timewarp.h"

#include <pthread.h>

#include <algorithm>
#include <atomic>
#include <barrier>
#include <deque>
#include <mutex>
#include <thread>
#include <cstdio>
#include <cstdlib>
#include <unordered_set>

#include "model.h"
#include "ring.h"
#include "wheel.h"

namespace hp {

namespace {

enum : uint8_t { K_SIG = 0, K_STIM = 1, K_ANTI = 2 };
enum : uint8_t { U_VAL = 0, U_PROJ = 1 };

// LP-local event. Its send time is implicit: ts - driver delay (signals) or
// ts - H (stimulus), so the timing wheel stores only 8 bytes per event.
template <class V>
struct LocalEv {
  uint32_t net;
  uint8_t kind;
  V val;
};

// Message between LPs (positive or anti).
template <class V>
struct Msg {
  Time ts;
  uint64_t id;  // (srcLP+1)<<40 | seq
  uint32_t net;
  uint8_t kind;
  uint16_t shift;  // > 0: absorbed straggler re-timed by this much (true time = ts - shift)
  V val;
};

struct HeapCmp {  // min-heap on (ts, id)
  template <class E>
  bool operator()(const E& a, const E& b) const {
    return a.ts != b.ts ? a.ts > b.ts : a.id > b.id;
  }
};

template <class V>
struct Undo {
  Time ts;
  uint32_t idx;
  uint8_t kind, delay;  // delay: driver delay (projection records only)
  V oldv, newv;
};

template <class V>
struct Sent {
  uint32_t dst;
  Time sendTs;
  Msg<V> ev;
};

struct StepRec {
  Time ts;
  uint64_t events;
};

template <class V>
struct alignas(64) Inbox {
  std::mutex mu;
  std::vector<Msg<V>> q;
  Time minTs = kTimeInf;           // min timestamp in q (guarded by mu)
  std::atomic<uint32_t> n{0};
  std::atomic<uint64_t> backlog{0};  // owner's pending messages (heap), for flow control
};

// Asynchronous shared-memory GVT (after Fujimoto & Hybinette, 1997). A round is
// opened by any thread; each thread reports, at its next convenient point and without
// stopping, min(its pending events incl. inbox, timestamps of messages it sent since
// the round opened). Senders check the round flag *after* inserting into the
// receiver's inbox, so every message is accounted either by the receiver's inbox or by
// the sender's sendMin. The last reporter publishes the new GVT.
struct alignas(64) ThreadGvt {
  uint64_t reportedRound = 0;  // last round this thread reported in
  Time sendMin = kTimeInf;     // min ts sent since the current round opened
  uint64_t seenGvtSeq = 0;
  // counters published at report time (read by the last reporter for samples)
  uint64_t processed = 0, rolledBack = 0, committed = 0;
};

struct GvtCtl {
  std::atomic<bool> active{false};
  std::atomic<uint64_t> round{0};
  std::atomic<uint32_t> remaining{0};
  std::atomic<Time> roundMin{kTimeInf};
  std::atomic<Time> gvt{0};
  std::atomic<uint64_t> gvtSeq{0};
  std::mutex startMu;

  void noteSend(ThreadGvt& tg, Time ts) {
    if (!active.load(std::memory_order_seq_cst)) return;
    uint64_t r = round.load(std::memory_order_seq_cst);
    if (tg.reportedRound != r && ts < tg.sendMin) tg.sendMin = ts;
  }
};

template <class M>
class LP {
  using V = typename M::V;
  using NetState = NetStateT<V>;
  using Msg = hp::Msg<V>;
  using LocalEv = hp::LocalEv<V>;
  using Undo = hp::Undo<V>;
  using Sent = hp::Sent<V>;
  using Inbox = hp::Inbox<V>;

 public:
  LP(uint32_t id, const Netlist& nl, const Partition& part, const SimConfig& cfg,
     const TWConfig& tw, std::vector<Inbox>& inboxes)
      : id_(id), nl_(nl), cfg_(cfg), lazy_(tw.cancel == Cancellation::Lazy), inboxes_(inboxes) {
    absorbEnabled_ = tw.absorb;
    const uint32_t N = nl.numNets;
    ns_.assign(N, NetState{});
    for (uint32_t n = 0; n < N; n++) {
      ns_[n].val = ns_[n].proj = M::init(nl, n, cfg.xinit);
      ns_[n].info = nl.driver[n] >= 0 ? nl.gates[nl.driver[n]].delay : 1;
    }
    gstamp_.assign(nl.gates.size(), 0);
    maxDelay_ = nl.maxDelay;

    for (uint32_t g = 0; g < nl.gates.size(); g++)
      if (part.gateLP[g] == id) owned_.push_back(g);
    stats.gates = owned_.size();
    if (cfg.levelized) {
      std::vector<uint8_t> keep(nl.gates.size(), 0);
      for (auto g : owned_) keep[g] = 1;
      lq_.resize(nl.combLevels(keep, level_) + 1);
    }

    // Local trigger lists and remote destinations, both as CSR over nets.
    ltStart_.assign(N + 1, 0);
    rdStart_.assign(N + 1, 0);
    std::vector<uint8_t> readsInput(nl.inputs.size(), 0);
    std::vector<uint32_t> seen(part.numLPs, UINT32_MAX);
    std::vector<uint8_t> srcSeen(part.numLPs, 0);
    for (uint32_t n = 0; n < N; n++) {
      for (uint32_t j = nl.trigStart[n]; j < nl.trigStart[n + 1]; j++)
        if (part.gateLP[nl.trigList[j]] == id) ltList_.push_back(nl.trigList[j]);
      ltStart_[n + 1] = (uint32_t)ltList_.size();
      int32_t d = nl.driver[n];
      bool readHere = false;
      for (uint32_t j = nl.readStart[n]; j < nl.readStart[n + 1]; j++) {
        uint32_t lp = part.gateLP[nl.readList[j]];
        readHere |= lp == id;
        if (d >= 0 && part.gateLP[d] == id && lp != id && seen[lp] != n) {
          seen[lp] = n;
          rdList_.push_back(lp);
        }
      }
      rdStart_[n + 1] = (uint32_t)rdList_.size();
      if (readHere && d >= 0 && part.gateLP[d] != id) srcSeen[part.gateLP[d]] = 1;
      if (readHere) ns_[n].info |= 0x80;
      // A remote net whose every local reader is a flop data pin clocked by the global
      // clock is only observed at clock edges: stragglers on it can be absorbed.
      if (readHere && (d < 0 || part.gateLP[d] != id) && nl.inputIndex[n] < 0 && !nl.clocks.empty()) {
        int key = -1;  // 2 * clock + polarity shared by every local reader, or -2
        for (uint32_t j = nl.readStart[n]; j < nl.readStart[n + 1] && key != -2; j++) {
          uint32_t g = nl.readList[j];
          if (part.gateLP[g] != id) continue;
          const Gate& G = nl.gates[g];
          uint32_t ck = isFlop(G.type) ? nl.clockOf(G) : n;
          int c = ck != n ? nl.clockIndex[ck] : -1;
          int k = c < 0 ? -2 : 2 * c + ((G.type == G_DFFN || G.type == W_DFFN) ? 1 : 0);
          key = k == -2 || (key >= 0 && key != k) ? -2 : k;
        }
        if (key >= 0 && key < 65535) {
          if (absorb_.empty()) {
            absorb_.assign(N, 0);
            lastAbsorbTs_.assign(N, -1);
          }
          absorb_[n] = (uint16_t)(1 + key);
        }
      }
      if (readHere && nl.inputIndex[n] >= 0) readsInput[nl.inputIndex[n]] = 1;
    }
    for (uint32_t i = 0; i < nl.inputs.size(); i++)
      if (readsInput[i]) {
        myInputs_.push_back(i);
        int c = cfg.stim.inputClock(nl, i);
        if (std::find(myClocks_.begin(), myClocks_.end(), c) == myClocks_.end()) myClocks_.push_back(c);
      }
    for (uint32_t l = 0; l < part.numLPs; l++)
      if (srcSeen[l]) sources.push_back(l);

    horizon_ = std::max<Time>(nl.maxDelay, cfg.stim.maxH(nl));
    wheel_.init(horizon_);
    outbox_.resize(part.numLPs);
    // Every LP processes timestep 0 (initial evaluation of all its gates).
    wheel_.push(0, LocalEv{0, K_STIM, 0});
  }

  LPStats stats;
  std::vector<uint32_t> sources;  // LPs that drive nets read here

  void attach(GvtCtl* ctl, ThreadGvt* tg) {
    ctl_ = ctl;
    tg_ = tg;
  }

  // Earliest unprocessed event time (kTimeInf if none).
  Time nextTime() {
    while (!heap_.empty() && !cancelled_.empty()) {
      auto it = cancelled_.find(heap_.front().id);
      if (it == cancelled_.end()) break;
      cancelled_.erase(it);
      std::pop_heap(heap_.begin(), heap_.end(), HeapCmp());
      heap_.pop_back();
    }
    Time tl = wheel_.next(wheelFloor_);
    Time tr = heap_.empty() ? kTimeInf : heap_.front().ts;
    return std::min(tl, tr);
  }

  // Lower bound on any timestamp this LP may still process or cause (for GVT).
  Time gvtBound() {
    Time m = nextTime();
    for (auto& s : lazyQ_) m = std::min(m, s.ev.ts);
    Inbox& ib = inboxes_[id_];
    std::lock_guard<std::mutex> g(ib.mu);
    return std::min(m, ib.minTs);
  }

  uint32_t id() const { return id_; }
  uint64_t backlog() const { return inboxes_[id_].backlog.load(std::memory_order_relaxed); }
  bool inboxEmpty() const { return inboxes_[id_].n.load(std::memory_order_relaxed) == 0; }

  // Receive pending messages; may roll back. Returns true if any arrived.
  bool drainInbox() {
    Inbox& ib = inboxes_[id_];
    if (ib.n.load(std::memory_order_acquire) == 0) return false;
    {
      std::lock_guard<std::mutex> g(ib.mu);
      rx_.swap(ib.q);
      ib.minTs = kTimeInf;
      ib.n.store(0, std::memory_order_release);
    }
    // In-batch annihilation: a positive and its anti-message that arrive in the same
    // batch cancel each other before touching the pending set (or causing a rollback).
    batchAnti_.clear();
    for (auto& e : rx_)
      if (e.kind == K_ANTI) batchAnti_.insert(e.id);
    if (!batchAnti_.empty()) {
      size_t o = 0;
      for (auto& e : rx_) {
        if (e.kind != K_ANTI && batchAnti_.count(e.id)) {
          batchAnti_.erase(e.id);
          batchKilled_.insert(e.id);
          stats.msgsRecv++;
          stats.antiRecv++;
          stats.annihilatedInBatch++;
          continue;
        }
        rx_[o++] = e;
      }
      rx_.resize(o);
    }
    for (auto& e : rx_) {
      if (e.kind == K_ANTI && !batchKilled_.empty() && batchKilled_.erase(e.id)) continue;
      if (e.kind == K_ANTI) {
        stats.antiRecv++;
        if (e.ts <= lvt_) {
          stats.secondaryRollbacks++;
          rollback(e.ts);
        }
        cancelled_.insert(e.id);
      } else {
        stats.msgsRecv++;
        if (e.ts <= lvt_ && absorbable(e)) {
          // Re-time the straggler to just after LVT: its only readers are flops whose
          // next sampling edge is still ahead, so the outcome is identical.
          e.shift = (uint16_t)(lvt_ + 1 - e.ts);
          e.ts = lvt_ + 1;
          lastAbsorbTs_[e.net] = std::max(lastAbsorbTs_[e.net], e.ts);
          stats.absorbed++;
        } else if (e.ts <= lvt_) {
          stats.primaryRollbacks++;
          rollback(e.ts);
        }
        heap_.push_back(e);
        std::push_heap(heap_.begin(), heap_.end(), HeapCmp());
        if (!lastAbsorbTs_.empty() && lastAbsorbTs_[e.net] > e.ts) keepNetOrder(e);
      }
    }
    rx_.clear();
    batchKilled_.clear();
    ib.backlog.store(heap_.size(), std::memory_order_relaxed);
    flushOutbox();
    return true;
  }

  // Execute every event at the earliest pending timestamp.
  void processTimestep() {
    const Time t = nextTime();
    if (lazy_) flushLazy(t);
    step_++;
    changed_.clear();
    dirty_.clear();
    uint64_t n = 0;

    auto& b = wheel_.bucket(t);
    for (size_t i = 0; i < b.size(); i++) {  // index loop: stim pushes to another bucket
      const LocalEv e = b[i];
      if (e.kind == K_STIM) applyStim(t);
      else apply(t, e.net, e.val);
    }
    n += b.size();
    wheel_.consumed(b.size());
    b.clear();
    while (!heap_.empty() && heap_.front().ts == t) {
      Msg e = heap_.front();
      std::pop_heap(heap_.begin(), heap_.end(), HeapCmp());
      heap_.pop_back();
      if (!cancelled_.empty()) {
        auto it = cancelled_.find(e.id);
        if (it != cancelled_.end()) { cancelled_.erase(it); continue; }
      }
      processedMsgs_.push_back(e);
      n++;
      apply(t, e.net, e.val);
    }

    if (t == 0) {
      dirty_ = owned_;
    } else {
      for (auto net : changed_)
        for (uint32_t j = ltStart_[net]; j < ltStart_[net + 1]; j++) {
          uint32_t gi = ltList_[j];
          if (gstamp_[gi] != step_) { gstamp_[gi] = step_; dirty_.push_back(gi); }
        }
    }
    NetState* ns = ns_.data();
    // Scheduled (delayed) evaluation: every cell in unit/typed mode, flops when levelized.
    auto evalScheduled = [&](uint32_t gi) {
      uint32_t out;
      V nv;
      stats.evals++;
      if (!M::eval(nl_, gi, ns, step_, out, nv)) return;
      NetState& o = ns[out];
      if (nv == o.proj) return;
      const uint8_t delay = nl_.gates[gi].delay;
      undo_.push_back(Undo{t, out, U_PROJ, delay, o.proj, nv});
      o.proj = nv;
      Time te = t + delay;
      if (o.localReader()) wheel_.push(te, LocalEv{out, K_SIG, nv});
      for (uint32_t j = rdStart_[out]; j < rdStart_[out + 1]; j++) send(rdList_[j], te, t, out, nv);
    };
    if (lq_.empty()) {
      for (auto gi : dirty_) evalScheduled(gi);
    } else {
      // Levelized zero-delay evaluation within the LP. A combinational output that
      // crosses to another LP is sent one delta later (t + 1).
      for (auto gi : dirty_) {
        if (isFlop(nl_.gates[gi].type)) evalScheduled(gi);
        else lq_[level_[gi]].push_back(gi);
      }
      lateFlops_.clear();
      for (auto& bucket : lq_) {
        for (size_t i = 0; i < bucket.size(); i++) {
          uint32_t gi = bucket[i], out;
          V nv;
          stats.evals++;
          if (!M::eval(nl_, gi, ns, step_, out, nv) || nv == ns[out].val) continue;
          n++;
          apply(t, out, nv);
          for (uint32_t j = ltStart_[out]; j < ltStart_[out + 1]; j++) {
            uint32_t rg = ltList_[j];
            if (gstamp_[rg] == step_) continue;
            gstamp_[rg] = step_;
            if (isFlop(nl_.gates[rg].type)) lateFlops_.push_back(rg);  // derived clock
            else lq_[level_[rg]].push_back(rg);
          }
          for (uint32_t j = rdStart_[out]; j < rdStart_[out + 1]; j++) send(rdList_[j], t + 1, t, out, nv);
        }
        bucket.clear();
      }
      for (auto gi : lateFlops_) evalScheduled(gi);
    }
    lvt_ = t;
    wheelFloor_ = t + 1;
    steps_.push_back(StepRec{t, n});
    stats.processed += n;
    stats.timesteps++;
    if (lazy_) flushLazy(t + 1);
    flushOutbox();
    if (undo_.size() > stats.peakUndo) stats.peakUndo = undo_.size();
    if (processedMsgs_.size() > stats.peakProcessed) stats.peakProcessed = processedMsgs_.size();
    if (sent_.size() > stats.peakSent) stats.peakSent = sent_.size();
  }

  // Under lazy cancellation, cancel outstanding messages whose send time this LP has
  // already passed without regenerating them (called when the LP is not executing).
  void maintainLazy() {
    if (!lazy_ || lazyQ_.empty()) return;
    flushLazy(nextTime());
    flushOutbox();
  }

  void fossilCollect(Time gvt) {
    while (!steps_.empty() && steps_.front().ts < gvt) {
      stats.committed += steps_.front().events;
      steps_.pop_front();
    }
    while (!processedMsgs_.empty() && processedMsgs_.front().ts < gvt) processedMsgs_.pop_front();
    // Projection entries newer than GVT - maxDelay are kept: rollback rebuilds
    // already-consumed local events from them.
    const Time keep = gvt >= kTimeInf ? kTimeInf : gvt - maxDelay_;
    while (!undo_.empty() && undo_.front().ts < keep) {
      const Undo& u = undo_.front();
      if (u.kind == U_PROJ) {
        stats.signature += transitionHash(u.ts + u.delay, u.idx, u.newv);
        stats.transitions++;
      }
      undo_.pop_front();
    }
    while (!sent_.empty() && sent_.front().sendTs < gvt) sent_.pop_front();
  }

 private:
  void apply(Time t, uint32_t net, V v) {
    NetState& s = ns_[net];
    if (s.val == v) return;
    undo_.push_back(Undo{t, net, U_VAL, 0, s.val, v});
    if (s.stamp != step_) {
      s.stamp = step_;
      s.oldv = s.val;
      changed_.push_back(net);
    }
    s.val = v;
  }

  void applyStim(Time t) {
    for (auto i : myInputs_)
      if (cfg_.stim.changesAt(nl_, i, t)) apply(t, nl_.inputs[i], M::stim(nl_, cfg_.stim, i, t));
    if (myInputs_.empty()) return;
    Time tn = cfg_.stim.next(t, myClocks_);
    if (tn < cfg_.endTime) wheel_.push(tn, LocalEv{0, K_STIM, 0});
  }

  // An absorbed message m (true time m.ts - m.shift) must still take effect before
  // any later message e on the same net with true time inside (m.ts - m.shift, m.ts):
  // move m forward to e.ts (still no sampling edge in between; ids, i.e. the sender's
  // FIFO order, put m first). Runs after any rollback, so m is in the heap.
  void keepNetOrder(const Msg& e) {
    bool moved = false;
    for (Msg& m : heap_) {
      if (m.net != e.net || !m.shift || m.id == e.id || m.ts <= e.ts) continue;
      if (m.ts - m.shift >= e.ts) continue;
      m.shift = (uint16_t)(m.shift - (m.ts - e.ts));
      m.ts = e.ts;
      moved = true;
    }
    if (moved) std::make_heap(heap_.begin(), heap_.end(), HeapCmp());
  }

  bool absorbable(const Msg& e) const {
    if (!absorbEnabled_ || absorb_.empty() || !absorb_[e.net]) return false;
    const int key = absorb_[e.net] - 1;  // first sampling edge of the readers' clock after e
    if (lvt_ + 1 >= cfg_.stim.nextEdge(e.ts, key >> 1, key & 1)) return false;
    if (lvt_ + 1 - e.ts > 65535) return false;
    // Keep per-net order exact. Re-timing must not move e past another message on the
    // same net: neither a pending one, nor one already executed after e's timestamp
    // (with lazy cancellation a sender can legitimately send a later-sent message with
    // an earlier timestamp before cancelling the earlier one).
    if (heap_.size() > 256) return false;
    for (const Msg& m : heap_)
      if (m.net == e.net) return false;
    for (size_t i = processedMsgs_.size(), k = 0; i-- > 0 && processedMsgs_[i].ts > e.ts; k++) {
      if (k > 512 || processedMsgs_[i].net == e.net) return false;
    }
    return true;
  }

  Time localSendTs(Time ts, const LocalEv& e) const {
    return e.kind == K_STIM ? cfg_.stim.prev(ts, myClocks_) : ts - ns_[e.net].delay();
  }

  void send(uint32_t dst, Time ts, Time sendTs, uint32_t net, V v) {
    if (lazy_ && !lazyQ_.empty()) {
      // Lazy cancellation: if re-execution regenerates an identical message that is
      // still outstanding, keep the original instead of re-sending it.
      for (auto it = lazyQ_.begin(); it != lazyQ_.end() && it->sendTs == sendTs; ++it) {
        if (it->dst == dst && it->ev.ts == ts && it->ev.net == net && it->ev.val == v) {
          sent_.push_back(*it);
          lazyQ_.erase(it);
          stats.lazyHits++;
          return;
        }
      }
    }
    Msg e{ts, ((uint64_t)(id_ + 1) << 40) | seq_++, net, K_SIG, 0, v};
    sent_.push_back(Sent{dst, sendTs, e});
    outbox_[dst].push_back(e);
    stats.msgsSent++;
  }

  void sendAnti(const Sent& s) {
    Msg a = s.ev;
    a.kind = K_ANTI;
    outbox_[s.dst].push_back(a);
    stats.antiSent++;
  }

  // Lazy cancellation: messages from rolled-back computation that were not
  // regenerated by the time execution passes their send time are cancelled.
  void flushLazy(Time limit) {
    while (!lazyQ_.empty() && lazyQ_.front().sendTs < limit) {
      sendAnti(lazyQ_.front());
      lazyQ_.pop_front();
    }
  }

  void flushOutbox() {
    for (uint32_t d = 0; d < outbox_.size(); d++) {
      auto& ob = outbox_[d];
      if (ob.empty()) continue;
      Inbox& ib = inboxes_[d];
      Time mn = kTimeInf;
      for (auto& m : ob) mn = std::min(mn, m.ts);
      {
        std::lock_guard<std::mutex> g(ib.mu);
        ib.q.insert(ib.q.end(), ob.begin(), ob.end());
        if (mn < ib.minTs) ib.minTs = mn;
        ib.n.store((uint32_t)ib.q.size(), std::memory_order_seq_cst);
      }
      if (ctl_) ctl_->noteSend(*tg_, mn);  // after insertion: see GvtCtl
      ob.clear();
    }
  }

  // Restore the state to just before timestep t was executed.
  void rollback(Time t) {
    double t0 = nowSec();
    stats.rollbacks++;
    const Time oldLvt = lvt_;
    stats.rollbackDistance += (uint64_t)(oldLvt - t);
    while (!undo_.empty() && undo_.back().ts >= t) {
      const Undo& u = undo_.back();
      NetState& s = ns_[u.idx];
      (u.kind == U_VAL ? s.val : s.proj) = u.oldv;
      undo_.pop_back();
    }
    // 1. Unconsumed local events generated by rolled-back timesteps are discarded.
    //    Live wheel events lie in [wheelFloor_, wheelFloor_ + horizon].
    for (Time ts = std::max(t, wheelFloor_); ts <= wheelFloor_ + horizon_; ts++) {
      auto& b = wheel_.bucket(ts);
      size_t o = 0;
      for (size_t i = 0; i < b.size(); i++)
        if (localSendTs(ts, b[i]) < t) b[o++] = b[i];
      wheel_.consumed(b.size() - o);
      b.resize(o);
    }
    // 2. Consumed local events generated before t but executed at >= t are rebuilt
    //    from the projection records that survive in the undo log.
    for (size_t i = undo_.size(); i-- > 0;) {
      const Undo& u = undo_[i];
      if (u.ts + maxDelay_ < t) break;
      if (u.kind != U_PROJ || !ns_[u.idx].localReader()) continue;
      Time te = u.ts + u.delay;
      if (te >= t && te <= oldLvt) wheel_.push(te, LocalEv{u.idx, K_SIG, u.newv});
    }
    {
      Time ks = t <= 0 ? 0 : cfg_.stim.next(t - 1, myClocks_);  // first stimulus time >= t
      if (ks <= oldLvt && !myInputs_.empty()) wheel_.push(ks, LocalEv{0, K_STIM, 0});
    }
    // 3. Messages executed at >= t return to the pending set.
    while (!processedMsgs_.empty() && processedMsgs_.back().ts >= t) {
      heap_.push_back(processedMsgs_.back());
      std::push_heap(heap_.begin(), heap_.end(), HeapCmp());
      processedMsgs_.pop_back();
    }
    while (!steps_.empty() && steps_.back().ts >= t) {
      stats.rolledBack += steps_.back().events;
      steps_.pop_back();
    }
    // 4. Cancel output messages sent by rolled-back timesteps.
    if (lazy_) {
      std::deque<Sent> undone;
      while (!sent_.empty() && sent_.back().sendTs >= t) {
        undone.push_front(sent_.back());
        sent_.pop_back();
      }
      std::deque<Sent> merged;
      std::merge(lazyQ_.begin(), lazyQ_.end(), undone.begin(), undone.end(),
                 std::back_inserter(merged),
                 [](const Sent& a, const Sent& b) { return a.sendTs < b.sendTs; });
      lazyQ_.swap(merged);
    } else {
      while (!sent_.empty() && sent_.back().sendTs >= t) {
        sendAnti(sent_.back());
        sent_.pop_back();
      }
    }
    lvt_ = steps_.empty() ? std::min(lvt_, t - 1) : steps_.back().ts;
    wheelFloor_ = t;
    stats.rollbackSec += nowSec() - t0;
  }

  const uint32_t id_;
  const Netlist& nl_;
  const SimConfig& cfg_;
  const bool lazy_;
  std::vector<Inbox>& inboxes_;

  std::vector<NetState> ns_;
  std::vector<uint32_t> gstamp_;
  uint32_t step_ = 0;
  Time maxDelay_ = 1;
  std::vector<uint32_t> owned_, myInputs_;
  std::vector<int> myClocks_;  // clocks whose edges schedule this LP's stimulus
  std::vector<uint32_t> ltStart_, ltList_, rdStart_, rdList_;
  std::vector<uint32_t> changed_, dirty_;
  std::vector<uint16_t> absorb_;  // per net: 0 no, else 1 + 2*clock + falling (flop-only readers)
  std::vector<Time> lastAbsorbTs_;            // per net: latest re-timed timestamp
  bool absorbEnabled_ = true;
  std::vector<uint16_t> level_;               // levelized mode: comb level within this LP
  std::vector<std::vector<uint32_t>> lq_;     // levelized mode: dirty cells per level
  std::vector<uint32_t> lateFlops_;

  Time horizon_ = 1;
  TimingWheel<LocalEv> wheel_;  // LP-local events (bounded lookahead)
  Time wheelFloor_ = 0;         // no local event is earlier than this
  std::vector<Msg> heap_;       // messages from other LPs
  std::unordered_set<uint64_t> cancelled_, batchAnti_, batchKilled_;
  Ring<Msg> processedMsgs_;
  Ring<StepRec> steps_;
  Ring<Undo> undo_;
  Ring<Sent> sent_;
  std::deque<Sent> lazyQ_;
  std::vector<std::vector<Msg>> outbox_;
  std::vector<Msg> rx_;
  Time lvt_ = -1;
  uint64_t seq_ = 0;
  GvtCtl* ctl_ = nullptr;
  ThreadGvt* tg_ = nullptr;
};

template <class M>
TWResult runTW(const Netlist& nl, const Partition& part, const SimConfig& cfg, const TWConfig& tw) {
  using LP = hp::LP<M>;
  constexpr uint32_t kBatch = 64;  // max timesteps per scheduling decision
  const uint32_t P = part.numLPs;
  const uint32_t T = std::max<uint32_t>(1, std::min(tw.numThreads, P));
  std::vector<Inbox<typename M::V>> inboxes(P);
  struct alignas(64) PubTime { std::atomic<Time> t{0}; };
  std::vector<PubTime> pub(P);  // each LP's next event time (for the lookahead throttle)
  const Time lpLook = tw.lpLookahead;
  std::vector<std::unique_ptr<LP>> lps;
  for (uint32_t i = 0; i < P; i++)
    lps.emplace_back(std::make_unique<LP>(i, nl, part, cfg, tw, inboxes));

  TWResult res;
  res.threads.resize(T);
  const bool async = tw.gvtMode == GvtMode::Async;
  GvtCtl ctl;
  std::vector<ThreadGvt> tgs(T);
  std::atomic<bool> gvtFlag{false};  // synchronous mode request flag
  std::atomic<double> lastGvtWall{nowSec()};
  std::barrier sync((ptrdiff_t)T);
  std::vector<Time> mins(T, kTimeInf);
  std::mutex sampleMu;
  const double start = nowSec();
  for (uint32_t i = 0; i < P; i++) lps[i]->attach(async ? &ctl : nullptr, &tgs[i % T]);

  // Adaptive optimism control: after every GVT round, shrink the window when the
  // interval's rollback ratio is high and grow it back while execution is clean.
  const Time minWindow = std::max<Time>(1, nl.maxDelay);
  std::atomic<Time> window{tw.window};
  uint64_t lastProc = 0, lastRb = 0;
  auto adaptWindow = [&](uint64_t proc, uint64_t rb) {
    if (!tw.adaptiveWindow || tw.window <= 0) return;
    uint64_t dp = proc - lastProc, dr = rb - lastRb;
    if (dp < 1000) return;  // too little evidence; keep accumulating
    lastProc = proc;
    lastRb = rb;
    double ratio = (double)dr / (double)dp;
    Time w = window.load(std::memory_order_relaxed);
    if (ratio > 0.5) w = std::max(minWindow, w / 2);
    else if (ratio < 0.3) w = std::min(tw.window, w + std::max<Time>(1, w / 4));
    window.store(w, std::memory_order_relaxed);
    res.windowSum += (double)w;
    res.windowSamples++;
  };
  static const bool debugGvt = getenv("HDLPDES_DEBUG_GVT") != nullptr;
  auto recordSample = [&](Time g, double wall) {
    if (debugGvt) fprintf(stderr, "gvt round %llu: t=%.4fs gvt=%lld window=%lld\n",
                          (unsigned long long)res.gvtRounds, wall - start, (long long)g,
                          (long long)window.load());
    GvtSample smp{wall - start, g, 0, 0, 0};
    for (auto& t : tgs) {
      smp.processed += t.processed;
      smp.rolledBack += t.rolledBack;
      smp.committed += t.committed;
    }
    std::lock_guard<std::mutex> lk(sampleMu);
    res.samples.push_back(smp);
    res.gvtRounds++;
    adaptWindow(smp.processed, smp.rolledBack);
  };

  auto requestGvt = [&]() {
    if (!async) {
      gvtFlag.store(true, std::memory_order_release);
      return;
    }
    if (ctl.active.load(std::memory_order_relaxed)) return;
    std::lock_guard<std::mutex> lk(ctl.startMu);
    if (ctl.active.load(std::memory_order_relaxed)) return;
    ctl.remaining.store(T, std::memory_order_seq_cst);
    ctl.roundMin.store(kTimeInf, std::memory_order_seq_cst);
    ctl.round.fetch_add(1, std::memory_order_seq_cst);
    ctl.active.store(true, std::memory_order_seq_cst);
  };

  auto worker = [&](uint32_t tid) {
    if (tw.pinThreads) {
      cpu_set_t set;
      CPU_ZERO(&set);
      CPU_SET(tid % std::thread::hardware_concurrency(), &set);
      pthread_setaffinity_np(pthread_self(), sizeof(set), &set);
    }
    std::vector<LP*> mine;
    for (uint32_t i = tid; i < P; i += T) mine.push_back(lps[i].get());
    ThreadStats& ts = res.threads[tid];
    ThreadGvt& tg = tgs[tid];
    Time gvt = 0;
    const double idleGvtGap = tw.gvtPeriodSec / 20;
    auto publishCounters = [&]() {
      tg.processed = tg.rolledBack = tg.committed = 0;
      for (auto* lp : mine) {
        tg.processed += lp->stats.processed;
        tg.rolledBack += lp->stats.rolledBack;
        tg.committed += lp->stats.committed;
      }
    };
    for (;;) {
      if (async) {
        // Report into an open round we have not reported in yet.
        if (ctl.active.load(std::memory_order_seq_cst)) {
          uint64_t r = ctl.round.load(std::memory_order_seq_cst);
          if (tg.reportedRound != r) {
            double g0 = nowSec();
            Time m = tg.sendMin;
            for (auto* lp : mine) m = std::min(m, lp->gvtBound());
            tg.sendMin = kTimeInf;
            tg.reportedRound = r;
            publishCounters();
            Time cur = ctl.roundMin.load(std::memory_order_seq_cst);
            while (m < cur && !ctl.roundMin.compare_exchange_weak(cur, m)) {}
            if (ctl.remaining.fetch_sub(1, std::memory_order_seq_cst) == 1) {
              Time g = ctl.roundMin.load(std::memory_order_seq_cst);
              ctl.gvt.store(g, std::memory_order_seq_cst);
              ctl.gvtSeq.fetch_add(1, std::memory_order_seq_cst);
              double w = nowSec();
              recordSample(g, w);
              lastGvtWall.store(w, std::memory_order_relaxed);
              ctl.active.store(false, std::memory_order_seq_cst);
            }
            ts.gvtSec += nowSec() - g0;
          }
        }
        // Adopt a newly published GVT: fossil collect, maybe terminate.
        uint64_t seqNow = ctl.gvtSeq.load(std::memory_order_acquire);
        if (seqNow != tg.seenGvtSeq) {
          double g0 = nowSec();
          tg.seenGvtSeq = seqNow;
          gvt = ctl.gvt.load(std::memory_order_acquire);
          for (auto* lp : mine) lp->fossilCollect(gvt);
          ts.gvtSec += nowSec() - g0;
          if (gvt >= cfg.endTime) break;
        }
      } else if (gvtFlag.load(std::memory_order_acquire)) {
        double g0 = nowSec();
        publishCounters();
        sync.arrive_and_wait();  // everyone stopped: inboxes hold all in-flight messages
        Time m = kTimeInf;
        for (auto* lp : mine) m = std::min(m, lp->gvtBound());
        mins[tid] = m;
        if (tid == 0) gvtFlag.store(false, std::memory_order_release);
        sync.arrive_and_wait();
        gvt = *std::min_element(mins.begin(), mins.end());
        if (tid == 0) {
          double w = nowSec();
          recordSample(gvt, w);
          lastGvtWall.store(w, std::memory_order_relaxed);
        }
        for (auto* lp : mine) lp->fossilCollect(gvt);
        ts.gvtSec += nowSec() - g0;
        if (gvt >= cfg.endTime) break;
        continue;
      }

      double c0 = nowSec();
      double rb0 = 0;
      for (auto* lp : mine) rb0 += lp->stats.rollbackSec;
      bool got = false;
      for (auto* lp : mine) got |= lp->drainInbox();
      for (auto* lp : mine) lp->maintainLazy();
      double c1 = nowSec();
      if (got) {
        double rb1 = 0;
        for (auto* lp : mine) rb1 += lp->stats.rollbackSec;
        ts.rollbackSec += rb1 - rb0;
        ts.commSec += (c1 - c0) - (rb1 - rb0);
      }

      const Time w = window.load(std::memory_order_relaxed);
      Time limit = w > 0 ? std::min(cfg.endTime, gvt + w) : cfg.endTime;
      // Flow control: while another thread's LP is congested, do not run ahead
      // optimistically (its backlog would only grow). Its own thread keeps going.
      if (tw.flowLimit > 0) {
        bool congestedElsewhere = false, mineCongested = false;
        for (uint32_t i = 0; i < P; i++) {
          if (lps[i]->backlog() <= tw.flowLimit) continue;
          if (i % T == tid) mineCongested = true;
          else congestedElsewhere = true;
        }
        if (congestedElsewhere && !mineCongested) {
          limit = std::min(limit, gvt + 1);
          ts.throttled++;
        }
      }
      LP* best = nullptr;
      Time bt = kTimeInf, second = kTimeInf, bestLimit = limit;
      for (auto* lp : mine) {
        Time t = lp->nextTime();
        if (lpLook > 0) pub[lp->id()].t.store(t, std::memory_order_relaxed);
        Time lim = limit;
        if (lpLook > 0)  // stay within lpLook of the slowest LP feeding this one
          for (uint32_t s : lp->sources) lim = std::min(lim, pub[s].t.load(std::memory_order_relaxed) + lpLook);
        if (t >= lim) continue;
        if (t < bt) { second = bt; bt = t; best = lp; bestLimit = lim; }
        else if (t < second) second = t;
      }
      limit = bestLimit;
      if (best && bt < limit) {
        // Run a batch of timesteps on this LP while nothing arrives and it stays the
        // earliest LP of this thread: RTL timesteps hold only a few events, so the
        // per-iteration costs (clock reads, inbox and flow-control scans) are amortized.
        const Time stop = std::min(limit, second + 1);
        uint32_t n = 0;
        do {
          best->processTimestep();
          n++;
        } while (n < kBatch && best->inboxEmpty() && best->nextTime() < stop);
        if (lpLook > 0) pub[best->id()].t.store(best->nextTime(), std::memory_order_relaxed);
        double c2 = nowSec();
        ts.busySec += c2 - c1;
        ts.timesteps += n;
        if (c2 - lastGvtWall.load(std::memory_order_relaxed) > tw.gvtPeriodSec) requestGvt();
      } else {
        double c2 = nowSec();
        ts.idleSec += c2 - c1;
        if (c2 - lastGvtWall.load(std::memory_order_relaxed) > idleGvtGap) requestGvt();
        else std::this_thread::yield();
      }
    }
  };

  std::vector<std::thread> threads;
  for (uint32_t t = 1; t < T; t++) threads.emplace_back(worker, t);
  worker(0);
  for (auto& th : threads) th.join();
  res.wallSec = nowSec() - start;

  for (auto& lp : lps) {
    lp->fossilCollect(kTimeInf);
    res.lps.push_back(lp->stats);
    res.signature += lp->stats.signature;
    res.transitions += lp->stats.transitions;
  }
  return res;
}

}  // namespace

TWResult runTimeWarp(const Netlist& nl, const Partition& part, const SimConfig& cfg,
                     const TWConfig& tw) {
  return nl.word ? runTW<WordModel>(nl, part, cfg, tw) : runTW<GateModel>(nl, part, cfg, tw);
}

}  // namespace hp
