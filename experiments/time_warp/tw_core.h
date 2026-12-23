// Time Warp core for partitioned RTL: runs ahead on predicted boundary messages, keeps undo
// logs, sends outputs speculatively and revises them after a rollback, commits by GVT.
#pragma once
#include "tw_hooks.h"
#include <vector>
#include <immintrin.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <errno.h>
thread_local TwLog* twl = nullptr;
void tw_grow(TwLog* L) { L->mcap = L->mcap ? 2 * L->mcap : 4096; L->m = (uint8_t*)realloc(L->m, L->mcap); }

static uint64_t NF = 1024, NQ = 2048, NA = 16384, NS = 4096;   // fifo entries, messages kept per channel, action records, checkpoints (powers of 2)
constexpr uint64_t SAME = 1ull << 63, REV = 1ull << 62;
struct Fifo {                                   // one per channel: {message number | SAME, send time (TSC), value words}
  alignas(64) std::atomic<uint64_t> prod{0};
  alignas(64) std::atomic<uint64_t> cons{0};
  alignas(64) int nw = 1; uint64_t stride = 8; uint64_t* buf = nullptr;
  uint64_t* slot(uint64_t i) { return buf + (i & (NF - 1)) * stride; }
  void init(int n) { nw = n; stride = (n + 2 + 7) & ~7ull; buf = (uint64_t*)aligned_alloc(64, NF * stride * 8); memset(buf, 0, NF * stride * 8); }
};
struct alignas(128) Pub { std::atomic<int64_t> lb{-1}; std::atomic<uint64_t> low{0}; };
static Pub pub[64];
static int KP = 0;                              // partitions
// knobs (environment)
static int64_t twCki = 0;                       // least distance of checkpoints (half cycles)
static int64_t twPoll = 2;                      // half cycles between GVT polls
static int64_t twW = 0;                         // window past GVT, in half cycles of the primary clock (0: conservative)
static uint64_t twLat = 0, twGLat = 0;          // link latency and GVT latency (TSC)
static double twWire = 0;                       // emulated link: TSC per byte of payload on the wire of a direction (0: no limit)
static std::atomic<uint64_t> wire_[64];         // busy until, per sending machine
static int64_t twFrom = 0;                      // latency applies, and speed is measured, from this time on (half cycles)
static int twMach[64];                          // machine of each partition: links between machines have the latency
static int twConf = 0;                          // predict at once if the context was right this often in a row
static uint64_t twPat = 0;                      // otherwise wait up to this long (TSC) for the message first
static int twChk = 0, twRb = 0, twStat = 0;
static double twGHz = 3.1;
static uint64_t twCap = 300000;                 // longer than this (TSC): interrupted
static double twDil = 1;                        // model size: every eval, checkpoint and rollback takes this many times as long (from twFrom on)

// ---- network transport (TW_NET=1): partitions on different machines share nothing but a TCP
// connection per pair. A frame carries the sender's state for GVT (lb, number of times it was
// lowered, and the lowerings of others it has seen acknowledged), acknowledgements, and messages.
static int twJf = 0;                            // 1: count redone cycles that start and end in the state they had before
// 1: after revising (or surprising a partner with) a message, do not trust the messages it computed
// from the old one: predict instead, until it acknowledges and its re-execution has passed them
static int twTrust = 0;                         // 2: where the doubtful message and the prediction differ, use the kind that has been right more often on this channel
// 1: inputs from partitions on the same machine are waited for (as the conservative runtime does); only inputs
// from other machines are predicted. A late local input is polled without touching the sockets (twLw: TSC after
// which a waiting partition sends its pending frames all the same).
static int twLocal = 0; static uint64_t twLw = 0;
static int twSurp = 0;                          // the sender runs the same predictor: a message the receiver cannot have predicted is sent at once
static int twNet = 0, twLazy = 0;               // twLazy: conservative, send only when out of input
static int64_t twFlush = 0;                     // half cycles between frames while running ahead
static uint64_t twGap = 0;                      // least TSC between frames to one peer (optimistic)
static uint64_t twRx = 0, twInfo = 0;           // TSC between socket polls while busy; least TSC between frames without messages
struct Sn { int64_t lb = -1; uint64_t low = 0; uint64_t seen[8] = {}; };
struct alignas(128) SnS { std::atomic<uint32_t> seq{0}; Sn s;
  void put(const Sn& x) { seq.fetch_add(1, std::memory_order_acq_rel); s = x; std::atomic_thread_fence(std::memory_order_release); seq.fetch_add(1, std::memory_order_release); }
  Sn get() { for (;;) { const uint32_t a = seq.load(std::memory_order_acquire); Sn x = s; std::atomic_thread_fence(std::memory_order_acquire); if (!(a & 1) && seq.load(std::memory_order_relaxed) == a) return x; _mm_pause(); } } };
static SnS sns[16];
static int netfd[16][16];
static bool connectPair(int p, int q) {
  int ls = socket(AF_INET, SOCK_STREAM, 0); sockaddr_in a{}; a.sin_family = AF_INET; a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  if (bind(ls, (sockaddr*)&a, sizeof a) || listen(ls, 1)) { perror("listen"); return false; }
  socklen_t al = sizeof a; getsockname(ls, (sockaddr*)&a, &al);
  int c = socket(AF_INET, SOCK_STREAM, 0); if (connect(c, (sockaddr*)&a, sizeof a)) { perror("connect"); return false; }
  int v = accept(ls, nullptr, nullptr); close(ls);
  for (int f : {c, v}) { int one = 1, sz = 4 << 20; setsockopt(f, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one); setsockopt(f, SOL_SOCKET, SO_SNDBUF, &sz, sizeof sz); setsockopt(f, SOL_SOCKET, SO_RCVBUF, &sz, sizeof sz); }
  netfd[p][q] = c; netfd[q][p] = v; return true; }

// TW_STATS=3: time spent in the runtime itself
struct Tm { uint64_t& x; uint64_t a; Tm(uint64_t& x_) : x(x_), a(twStat > 2 ? __rdtsc() : 0) {} ~Tm() { if (twStat > 2) x += __rdtsc() - a; } };

static inline uint64_t hmix(uint64_t h, uint64_t x) { h ^= x; h *= 0x9fb21c651e98df25ull; return h ^ (h >> 32); }

// Run-length history predictor of one channel. A run is a value and the number of messages it
// held. Context: the current value and up to 5 runs before it; the table gives the length of the
// current run and the value after it, so it is looked up only when a value changes.
struct alignas(64) Ps { uint32_t cur = 0, n = 0, plen = 0, pnext = 0, conf = 0, ent = 0; uint32_t rv[5] = {}, rl[5] = {}; };   // state after a message (kept per message)
struct Pt {
  static constexpr uint32_t VC = 1u << 14, TC = 1u << 14;
  struct E { uint64_t key; uint32_t len, next, conf, pad; };
  int nw = 1; uint64_t* vals = nullptr; E* e = nullptr;
  void init(int n) { nw = n; vals = (uint64_t*)calloc(VC, 8 * n); e = (E*)calloc(TC, sizeof(E)); }
  static uint32_t vid(uint64_t h) { return (h >> 40) & (VC - 1); }
  template <class F> static inline void keys(const Ps& s, F f) {     // longest context first
    uint64_t k[5]; uint64_t h = hmix(0x1234567, s.cur); k[4] = h;
    h = hmix(hmix(h, s.rv[0]), s.rl[0]); k[3] = h; h = hmix(hmix(h, s.rv[1]), s.rl[1]); k[2] = h; h = hmix(hmix(h, s.rv[2]), s.rl[2]); k[1] = h;
    h = hmix(hmix(h, s.rv[3]), s.rl[3]); h = hmix(hmix(h, s.rv[4]), s.rl[4]); k[0] = h;
    for (int i = 0; i < 5; i++) if (f((k[i] << 3 | i) | 1ull << 63)) return; }
  // the run ended: message value v (received, or predicted)
  void change(Ps& s, const uint64_t* v, bool received) {
    uint64_t h = 0x9e3779b97f4a7c15ull; for (int i = 0; i < nw; i++) h = hmix(h, v[i]);
    const uint32_t id = vid(h), h32 = (uint32_t)(h >> 32) | 1;
    if (received) {
      memcpy(vals + (size_t)id * nw, v, 8 * nw);
      if (s.plen == s.n && s.pnext == id && s.ent) { E& x = e[s.ent - 1]; if (x.len == s.n && x.next == id && x.conf < 15) x.conf++; }
      else keys(s, [&](uint64_t k) { E& x = e[(k >> 20) & (TC - 1)];
          if (x.key == k && x.len == s.n && x.next == id) x.conf += x.conf < 15; else x = {k, s.n, id, 0, 0}; return false; }); }
    for (int i = 4; i > 0; i--) { s.rv[i] = s.rv[i - 1]; s.rl[i] = s.rl[i - 1]; }
    s.rv[0] = s.cur; s.rl[0] = s.n; s.cur = h32; s.n = 1; s.plen = s.pnext = s.conf = 0; s.ent = 0;
    keys(s, [&](uint64_t k) { const uint32_t j = (k >> 20) & (TC - 1); const E& x = e[j]; if (x.key != k) return false; s.plen = x.len; s.pnext = x.next; s.conf = x.conf; s.ent = j + 1; return true; }); }
};

template <class Root, int NI_, int NO_, int AW_>
struct Tw : Stepper {
  static constexpr int NI = NI_, NO = NO_, I1 = NI_ ? NI_ : 1, O1 = NO_ ? NO_ : 1, A1 = AW_ ? AW_ : 1;
  struct alignas(32) Z {
    int64_t t = 0, rect = -1; int64_t ph = 0, rstv = -1, pend = 0; uint64_t npo = 0;
    uint64_t cur[I1] = {}; int64_t lh[I1]; uint64_t pr[O1] = {}; uint64_t aw[A1] = {};
  };
  alignas(64) Z z; alignas(64) Z zi;
  int me = 0; TwLog lg; Root* root = nullptr;
  // channels
  int inCh[I1], inNw[I1], inSelf[I1], awo[I1], outCh[O1], outNw[O1], outSelf[O1]; Fifo* inF[I1]; Fifo* outF[O1]; uint64_t inLat[I1];
  uint64_t rp[I1] = {}, known[I1] = {}; uint64_t* q[I1]; int64_t* qc[I1]; uint64_t* ua[I1]; Ps* pq[I1]; uint64_t* fp[I1]; uint64_t nfalse = 0, ntrue = 0;
  uint64_t* sv[O1]; uint64_t sent[O1] = {};
  struct Rv { uint64_t x; int64_t c; }; std::vector<Rv> outst[O1];      // revisions the receiver has not yet processed
  // actions and checkpoints
  struct Rec { int64_t t, ph; uint64_t ck; int kind;   // kind: 0 only settles combinational logic, 1 changes state, 2 has a checkpoint
    uint64_t cur[I1]; int64_t lh[I1]; uint64_t pr[O1]; };
  Rec* rec = nullptr; uint64_t an = 0; bool inAct = false;
  struct D { uint64_t off; uint64_t pad[3]; __m256i v; };
  struct Seg { uint64_t H = 0; int64_t t = 0; D* d = nullptr; uint32_t dn = 0, dcap = 0; uint8_t* m = nullptr; uint32_t mn = 0, mcap = 0;
    void push(uint64_t off, __m256i v) { if (__builtin_expect(dn == dcap, 0)) { dcap = dcap ? 2 * dcap : 256; D* n = (D*)aligned_alloc(64, dcap * sizeof(D)); if (dn) memcpy((void*)n, d, dn * sizeof(D)); free(d); d = n; }
      d[dn].off = off; d[dn].v = v; dn++; } };
  Seg** segs = nullptr; uint64_t head = 0, nck = 0; std::vector<Seg*> pool; Seg scratch;
  char* img = nullptr; std::vector<std::pair<uint32_t, uint32_t>> rg; uint32_t a0 = 0, a1 = 0, ab = 0; bool bm = false; std::vector<uint64_t> chg;
  int64_t gvt = -1; struct Gq { uint64_t ts; int64_t v; }; Gq gq[256]; uint32_t gh = 0, gt = 0; uint64_t glast = 0;
  // network
  struct Peer { int q = 0, fd = -1; std::vector<int> ic, oc; std::vector<uint64_t> out; size_t ob = 0, oe = 0; std::vector<char> obuf, in; size_t il = 0; Sn last; std::vector<uint64_t> acked; uint64_t tl = 0; struct Ot { int j; uint64_t x; uint64_t cur[I1]; }; std::vector<Ot> ot; std::vector<uint64_t> lpr; };
  std::vector<Peer> peers; Sn mine, tab[16]; int outDst[O1] = {}, inSrc[I1] = {}; uint64_t txp[O1] = {}, rxk[I1] = {}; std::vector<uint64_t> txl[O1], rxl[I1]; int64_t nfl = 0; uint64_t trx = 0; bool urgent = false;
  uint64_t nfr = 0, nby = 0, nsys = 0;
  uint64_t rk[I1] = {}, prp[I1] = {}, lim[I1] = {}; uint64_t* rv[I1] = {}; bool fresh = false; uint64_t nund = 0;
  uint8_t* dk[I1] = {}; uint64_t* dh[I1] = {}; int tc[I1] = {}; uint64_t ndp = 0, nds = 0, nrp = 0, nrs = 0;   // doubtful messages used: kind (1 prediction, 2 message), hash of the other, score
  // prediction (pt: of inputs; spt, sps: the receiver's view of the outputs)
  Pt pt[I1]; uint64_t wait0[I1] = {}; Pt spt[O1]; Ps sps[O1]; uint64_t nsurp = 0;
  // statistics
  uint64_t nact = 0, nroll = 0, nrest = 0, nredo = 0, npred[I1] = {}, nmiss[I1] = {}, nmsg[I1] = {}, nwait[I1] = {}, nrevin[I1] = {}, nrevhit = 0, nrevout = 0, nck_ = 0, nblk = 0, nwin = 0;
  uint64_t tck = 0, trb = 0, tdr = 0, tco = 0, tpu = 0, tbe = 0, tst = 0;

  void setup(Root* r, uint32_t areaBase, uint32_t areaIn, uint32_t areaEnd, std::vector<std::pair<uint32_t, uint32_t>> big, bool gated) {
    root = r; lg.root = (char*)r; twl = &lg;
    const uint32_t N = (sizeof(Root) + 31) & ~31u; img = (char*)aligned_alloc(64, N + 64); memcpy(img, (void*)r, sizeof(Root));
    bm = gated; a0 = areaIn; a1 = areaEnd; ab = areaBase;
    chg.assign((a1 - ab) / 32 / 64 + 2, 0);
    std::vector<std::pair<uint32_t, uint32_t>> cut = big; if (a1 > a0) cut.push_back({a0, a1}); std::sort(cut.begin(), cut.end());
    uint32_t p = 0; auto add = [&](uint32_t a, uint32_t b) { a &= ~31u; b = (b + 31) & ~31u; if (a >= b) return; if (!rg.empty() && a <= rg.back().second) rg.back().second = std::max(rg.back().second, b); else rg.push_back({a, b}); };
    for (auto& c : cut) { if (c.first > p) add(p, c.first); p = std::max(p, c.second); } if (p < sizeof(Root)) add(p, sizeof(Root) & ~31u);
    if (!bm && a1 > a0) { rg.push_back({a0 & ~31u, (a1 + 31) & ~31u}); }
    lg.chg = chg.data() ; rec = (Rec*)calloc(NA, sizeof(Rec)); segs = (Seg**)calloc(NS, sizeof(Seg*));
    zi = z; lg.on = twW > 0;
  }
  void chan(int i, int ci, int nw, bool self, int src) { inCh[i] = ci; inNw[i] = nw; inSelf[i] = self; inSrc[i] = self ? -1 : src; rxl[i].assign(nw, 0); inF[i] = &fifo_(ci); inLat[i] = !twNet && twMach[src] != twMach[me] ? twLat : 0;
    if (twW && !self) { pt[i].init(nw); pq[i] = (Ps*)aligned_alloc(64, NQ * sizeof(Ps)); memset((void*)pq[i], 0, NQ * sizeof(Ps)); } q[i] = (uint64_t*)calloc(NQ, 8 * nw); qc[i] = (int64_t*)calloc(NQ, 8); ua[i] = (uint64_t*)calloc(NQ, 8); fp[i] = (uint64_t*)calloc(NQ, 8); }
  void ochan(int j, int ci, int nw, int self, int dst) { outCh[j] = ci; outNw[j] = nw; outSelf[j] = self; outDst[j] = dst; outF[j] = &fifo_(ci); sv[j] = (uint64_t*)calloc(NQ, 8 * nw); txl[j].assign(nw, 0); if (twSurp && self < 0 && remote(dst)) spt[j].init(nw); }
  static Fifo& fifo_(int ci); static Fifo& rxfifo_(int ci);
  bool remote(int p) const { return twNet && twMach[p] != twMach[me]; }
  bool far(int p) const { return twMach[p] != twMach[me]; }      // on another machine, also if the link is emulated in shared memory
  uint64_t dlast = 0, dint = 0;
  inline void dil(uint64_t a) { if (twDil > 1 && z.t >= twFrom) { const uint64_t e = __rdtsc(); uint64_t d = e - a; if (d > twCap) { d = dlast; dint++; } else dlast = d;
    const uint64_t u = e + (uint64_t)(double(d) * (twDil - 1)); while (__rdtsc() < u) _mm_pause(); } }
  void netSetup() {                               // after the channels are known
    for (int q = 0; q < KP; q++) if (remote(q)) { Peer P; P.q = q; P.fd = netfd[me][q];
      for (int i = 0; i < NI; i++) if (inSrc[i] == q) { P.ic.push_back(i); inF[i] = &rxfifo_(inCh[i]); }
      for (int j = 0; j < NO; j++) if (outSelf[j] < 0 && outDst[j] == q) P.oc.push_back(j);
      P.acked.assign(P.ic.size(), 0); P.lpr.assign(P.oc.size(), 0); peers.push_back(std::move(P)); }
    if (twTrust) for (auto& P : peers) for (int i : P.ic) { rv[i] = (uint64_t*)calloc(NQ, 8 * inNw[i]); dk[i] = (uint8_t*)calloc(NQ, 1); dh[i] = (uint64_t*)calloc(NQ, 8); tc[i] = 4; } }
  void limits(Peer& P) {                          // how many messages of each input from P to trust
    size_t n = 0; for (auto& o : P.ot) if (outF[o.j]->cons.load(std::memory_order_relaxed) <= o.x) P.ot[n++] = o; P.ot.resize(n);
    for (int i : P.ic) { uint64_t l = prp[i]; for (auto& o : P.ot) l = std::min(l, o.cur[i]); lim[i] = l; if (known[i] > l) { const uint64_t k = std::max(std::min(known[i], z.cur[i]), l); nund += known[i] - k; known[i] = k; } } }
  void distrust(int j, uint64_t x) { for (auto& P : peers) if (P.q == outDst[j]) { typename Peer::Ot o; o.j = j; o.x = x; for (int i = 0; i < NI; i++) o.cur[i] = z.cur[i];
      // (a later one at the same or a later position adds nothing until the earlier one is acknowledged, but outlives it)
      P.ot.push_back(o); limits(P); } }

  // ---- state saving
  static inline bool ne(const __m256i a, const __m256i b) { const __m256i x = _mm256_castps_si256(_mm256_xor_ps(_mm256_castsi256_ps(a), _mm256_castsi256_ps(b))); return !_mm256_testz_si256(x, x); }
  static inline __m256i ld(const void* p) { return _mm256_loadu_si256((const __m256i*)p); }
  static inline void st(void* p, __m256i v) { _mm256_storeu_si256((__m256i*)p, v); }
  static constexpr uint64_t ZT = 1ull << 40;
  uint32_t hm = 0;                                // memory log hashed up to here (a reopened segment)
  uint64_t H = 0; std::vector<uint64_t> oH; uint64_t nredoc = 0, nsame = 0, nconv = 0, conv = 0; int64_t rbck = -1;
  static inline uint64_t bh(uint64_t o, __m256i v) { alignas(32) uint64_t w[4]; _mm256_store_si256((__m256i*)w, v); uint64_t h = o * 0x9e3779b97f4a7c15ull + 1; for (int i = 0; i < 4; i++) { h ^= w[i]; h *= 0x9fb21c651e98df25ull; h ^= h >> 29; } return h; }
  void hashMem() {                                // memory words written since the last checkpoint: old value (first log entry of an address) against the present one
    static thread_local std::vector<std::pair<uint32_t, uint32_t>> e; e.clear(); uint32_t n = lg.mn; while (n > hm) { uint32_t h[2]; memcpy(h, lg.m + n - 8, 8); const uint32_t pad = (h[1] + 7) & ~7u; n -= pad + 8; e.push_back({h[0], n}); }
    std::sort(e.begin(), e.end()); for (size_t i = 0; i < e.size(); i++) if (!i || e[i].first != e[i - 1].first) { uint32_t h[2]; const uint32_t m = e[i].second; uint32_t sz; { uint32_t q = m; (void)q; }
      // (size: the header follows the padded old value)
      for (sz = 1; ; sz++) { const uint32_t pad = (sz + 7) & ~7u; if (m + pad + 8 > lg.mn) { sz = 0; break; } memcpy(h, lg.m + m + pad, 8); if (h[0] == e[i].first && h[1] == sz) break; }
      if (!sz) continue; uint64_t a = e[i].first * 0x9e3779b97f4a7c15ull + 7, b = a; const uint8_t* o = lg.m + m; const uint8_t* l = (const uint8_t*)root + e[i].first; for (uint32_t x = 0; x < sz; x++) { a = (a ^ o[x]) * 0x100000001b3ull; b = (b ^ l[x]) * 0x100000001b3ull; } H ^= (a ^ a >> 31) ^ (b ^ b >> 31); } }
  template <bool LOG> void collect(Seg* S) {       // changes since the last checkpoint: old values to S, image := live
    char* const L = (char*)root;
    for (auto& r : rg) for (uint32_t o = r.first; o < r.second; o += 32) { const __m256i x = ld(L + o), y = ld(img + o); if (__builtin_expect(ne(x, y), 0)) { if (LOG) S->push(o, y); if (twJf) H ^= bh(o, x) ^ bh(o, y); st(img + o, x); } }
    if (bm) for (size_t w = 0; w < chg.size(); w++) { uint64_t m = chg[w]; chg[w] = 0; while (m) { const uint32_t o = ab + 32 * (64 * w + __builtin_ctzll(m)); m &= m - 1;
      const __m256i x = ld(L + o), y = ld(img + o); if (ne(x, y)) { if (LOG) S->push(o, y); if (twJf) H ^= bh(o, x) ^ bh(o, y); st(img + o, x); } } }
    for (uint32_t o = 0; o < sizeof(Z); o += 32) { const __m256i x = ld((char*)&z + o), y = ld((char*)&zi + o); if (ne(x, y)) { if (LOG) S->push(ZT | o, y); if (twJf) H ^= bh(ZT | o, x) ^ bh(ZT | o, y); st((char*)&zi + o, x); } }
    if (twChk) for (uint32_t o = a0 & ~31u; o < a1; o += 32) if (ne(ld(L + o), ld(img + o))) { fprintf(stderr, "p%d: unlogged change at %u (area %u-%u)\n", me, o, a0, a1); abort(); }
  }
  void checkpoint() {
    const uint64_t a_ = twStat || twDil > 1 ? __rdtsc() : 0;
    if (nck > head) { Seg* S = segs[(nck - 1) & (NS - 1)]; const uint32_t d0 = S->dn; collect<true>(S); if (twJf && lg.mn) { hashMem(); } S->m = lg.m; S->mn = lg.mn; S->mcap = lg.mcap; lg.mn = 0; hm = 0; nblk += S->dn - d0; }
    else { collect<false>(nullptr); scratch.m = lg.m; scratch.mcap = lg.mcap; }
    Seg* N; if (pool.empty()) N = new Seg; else { N = pool.back(); pool.pop_back(); }
    if (twChk > 1) { if (full.size() < NS) full.resize(NS); auto& f = full[nck & (NS - 1)]; f.resize(sizeof(Root) + sizeof(Z)); memcpy(f.data(), (void*)root, sizeof(Root)); memcpy(f.data() + sizeof(Root), &z, sizeof(Z)); }
    if (twJf) { if (lg.mn) hashMem(); N->H = H; if (oH.empty()) oH.assign(NS, 0); uint64_t& o = oH[nck & (NS - 1)];
      if (o) { nredoc++; if (o == H) { nsame++; if (rbck >= 0) { nconv++; conv += nck - rbck; rbck = -1; } } o = 0; } }
    N->t = z.t; N->dn = 0; lg.m = N->m; lg.mcap = N->mcap; lg.mn = 0; hm = 0; segs[nck & (NS - 1)] = N; nck++; nck_++;
    dil(a_); if (twStat) tck += __rdtsc() - a_;
  }
  std::vector<std::vector<char>> full;
  void sync() { memcpy(img, (void*)root, sizeof(Root)); zi = z; std::fill(chg.begin(), chg.end(), 0); lg.mn = 0; }   // the current state is final
  void undoMem(uint8_t* m, uint32_t n) { char* const L = (char*)root; while (n) { uint32_t h[2]; memcpy(h, m + n - 8, 8); const uint32_t pad = (h[1] + 7) & ~7u; n -= pad + 8; memcpy(L + h[0], m + n, h[1]); } }
  void restore(uint64_t c) {                      // to the start of checkpoint c (head <= c < nck)
    if (twJf) { if (oH.empty()) oH.assign(NS, 0); for (uint64_t s = c + 1; s < nck; s++) oH[s & (NS - 1)] = segs[s & (NS - 1)]->H; H = segs[c & (NS - 1)]->H; rbck = c; }
    char* const L = (char*)root;
    undoMem(lg.m, lg.mn); { Seg* S = segs[(nck - 1) & (NS - 1)]; S->m = lg.m; S->mcap = lg.mcap; S->mn = 0; }
    for (uint64_t s = nck - 1; s-- > c;) { Seg* S = segs[s & (NS - 1)]; undoMem(S->m, S->mn); }
    for (auto& r : rg) for (uint32_t o = r.first; o < r.second; o += 32) { const __m256i y = ld(img + o); if (ne(ld(L + o), y)) st(L + o, y); }
    if (bm) for (size_t w = 0; w < chg.size(); w++) { uint64_t m = chg[w]; chg[w] = 0; while (m) { const uint32_t o = ab + 32 * (64 * w + __builtin_ctzll(m)); m &= m - 1; st(L + o, ld(img + o)); } }
    z = zi;
    for (uint64_t s = nck; s-- > c;) { Seg* S = segs[s & (NS - 1)];      // (a segment reopened by an earlier restore has records too)
      for (uint32_t i = S->dn; i-- > 0;) { const D& d = S->d[i]; if (d.off & ZT) { const uint32_t o = d.off & ~ZT; st((char*)&z + o, d.v); st((char*)&zi + o, d.v); } else { st(L + d.off, d.v); st(img + d.off, d.v); } } }
    while (nck > c) { Seg* S = segs[--nck & (NS - 1)]; S->dn = 0; S->mn = 0; pool.push_back(S); }
    if (nck > head) { Seg* S = segs[(nck - 1) & (NS - 1)]; lg.m = S->m; lg.mn = S->mn; lg.mcap = S->mcap; } else { lg.m = scratch.m; lg.mcap = scratch.mcap; lg.mn = 0; }
    nrest++; nextCk = -1; hm = lg.mn;
    if (twChk > 1) { const auto& f = full[c & (NS - 1)]; int n = 0;
      for (size_t o = 0; o < sizeof(Root) && n < 8; o++) if (f[o] != L[o]) { fprintf(stderr, "p%d: restore of checkpoint %llu (t %lld) wrong at root byte %zu (area %u-%u): %02x, was %02x\n", me, (unsigned long long)c, (long long)z.t, o, ab, a1, (uint8_t)L[o], (uint8_t)f[o]); n++; }
      for (size_t o = 0; o < sizeof(Z) && n < 8; o++) if (f[sizeof(Root) + o] != ((char*)&z)[o]) { fprintf(stderr, "p%d: restore of checkpoint %llu wrong in stepper byte %zu\n", me, (unsigned long long)c, o); n++; }
      if (n) abort(); }
  }
  // Redo from action a. A combinational action can be redone on the state before the next clocked
  // action (its logic settles again); a clocked one needs the last checkpoint at or before it.
  void rollback(uint64_t a) {
    const uint64_t a_ = twStat || twDil > 1 ? __rdtsc() : 0; const int64_t t_ = z.t;
    const uint64_t hi = an + inAct;                 // one past the last action begun
    uint64_t x = a; const auto R = [&](uint64_t i) -> Rec& { return rec[i & (NA - 1)]; };
    if (R(a).kind == 0) { while (x < hi && R(x).kind == 0) x++; }
    if (x < hi) {
      if (R(x).kind == 2) restore(R(x).ck);
      else { while (R(a).kind != 2) a--; restore(R(a).ck); }
    }
    const Rec& r_ = R(a);
    z.t = r_.t; z.ph = r_.ph; memcpy(z.cur, r_.cur, sizeof z.cur); memcpy(z.lh, r_.lh, sizeof z.lh); memcpy(z.pr, r_.pr, sizeof z.pr);
    npoll = std::min(npoll, z.t); if (twTrust) nfl = std::min(nfl, z.t + twFlush); po.resize(z.npo); nredo += an - a; an = a; inAct = false; nroll++;
    if (t_ >= twFrom) dil(a_); if (twStat) trb += __rdtsc() - a_;
  }
  int64_t nextCk = -1;
  void begin(int kind) {                            // kind 2: a rising edge, the place for checkpoints
    Tm tm_(tbe);
    if (twW) {
      if (kind == 2 && z.t < nextCk && nck > head) kind = 1;
      if (kind == 1 && nck == head) kind = 2;       // (there is always one to go back to)
      Rec& R = rec[an & (NA - 1)]; R.t = z.t; R.ph = z.ph; R.ck = nck; R.kind = kind; memcpy(R.cur, z.cur, sizeof z.cur); memcpy(R.lh, z.lh, sizeof z.lh); memcpy(R.pr, z.pr, sizeof z.pr);
      if (kind == 2) { checkpoint(); nextCk = z.t + twCki; } }
    inAct = true; }
  void end() { an++; nact++; inAct = false; if (twNet && (twW ? urgent || z.t >= nfl : !twLazy)) netFlush(); }

  // ---- GVT
  int64_t lbNow() {
    int64_t b = std::min(z.t, T);
    for (int i = 0; i < NI; i++) if (!inSelf[i] && known[i] < z.cur[i]) b = std::min(b, qc[i][known[i] & (NQ - 1)]);
    for (int j = 0; j < NO; j++) if (!outst[j].empty()) { const uint64_t c = outF[j]->cons.load(std::memory_order_acquire); if (twNet && !remote(outDst[j])) mine.seen[outDst[j]] = std::max(mine.seen[outDst[j]], pub[outDst[j]].low.load(std::memory_order_acquire)); size_t k = 0; auto& v = outst[j];
      for (auto& r : v) if (r.x >= c) { v[k++] = r; b = std::min(b, r.c); } v.resize(k); }
    return b; }
  void publishLb() { const int64_t b = lbNow(); if (twNet) { mine.lb = b; sns[me].put(mine); return; } if (pub[me].lb.load(std::memory_order_relaxed) != b) pub[me].lb.store(b, std::memory_order_release); }
  void commit() { while (head + 1 < nck && segs[(head + 1) & (NS - 1)]->t < gvt) { Seg* S = segs[head++ & (NS - 1)]; S->dn = 0; S->mn = 0; pool.push_back(S); } }
  // The least lb of a set of states is a GVT if no state has seen an acknowledgement that another
  // state in the set precedes: a revision is then covered by its sender or by its receiver.
  void pollGvtNet() {
    Sn s[16]; for (int p = 0; p < KP; p++) s[p] = p == me ? mine : remote(p) ? tab[p] : sns[p].get();
    int64_t m = T; for (int p = 0; p < KP; p++) { m = std::min(m, s[p].lb); for (int q = 0; q < KP; q++) if (s[q].low < s[p].seen[q]) return; }
    if (m > gvt) gvt = m; commit(); }
  // frame (64-bit words): size, send time, lb, low, seen[KP], acks, then per channel {words, records}
  // record: 0 << 62 | n: n messages equal to the one before; 1 << 62 | mask: next message, changed words follow; 2 << 62 | k: message k again, all words follow
  bool netSend(Peer& P, bool force) {             // false: held back
    if (P.ob < P.oe) { flushOut(P); if (P.ob < P.oe) return false; }
    const uint64_t now = __rdtsc(); if (twW && !force && now - P.tl < twGap) return false; bool rec_ = false; for (int j : P.oc) if (txp[j] < outF[j]->prod.load(std::memory_order_relaxed)) rec_ = true;
    if (!rec_ && !force) { bool n = false; if (twW) { n = memcmp(&P.last, &mine, sizeof mine) != 0; for (size_t x = 0; x < P.ic.size(); x++) n |= P.acked[x] != rp[P.ic[x]]; if (twTrust) for (size_t x = 0; x < P.oc.size(); x++) n |= P.lpr[x] != z.pr[P.oc[x]]; }
      else for (size_t x = 0; x < P.ic.size(); x++) n |= rp[P.ic[x]] - P.acked[x] > NF / 4;
      if (!n || now - P.tl < twInfo) return true; }
    auto& b = P.out; b.clear(); b.push_back(0); b.push_back(now); b.push_back((uint64_t)mine.lb); b.push_back(mine.low); for (int q = 0; q < KP; q++) b.push_back(mine.seen[q]);
    for (size_t x = 0; x < P.ic.size(); x++) { P.acked[x] = rp[P.ic[x]]; b.push_back(P.acked[x]); }
    for (size_t x = 0; x < P.oc.size(); x++) { P.lpr[x] = z.pr[P.oc[x]]; b.push_back(P.lpr[x]); }
    for (int j : P.oc) { Fifo& F = *outF[j]; const uint64_t pp = F.prod.load(std::memory_order_relaxed); const size_t h = b.size(); b.push_back(0); bool run = false; const int nw = outNw[j]; uint64_t* l = txl[j].data();
      for (uint64_t x = txp[j]; x < pp; x++) { const uint64_t* e = F.slot(x);
        if (e[0] & REV) { b.push_back(2ull << 62 | (e[0] & ~(REV | SAME))); b.insert(b.end(), e + 2, e + 2 + nw); run = false; continue; }
        if (e[0] & SAME) { if (run) b.back()++; else { b.push_back(1); run = true; } continue; }
        run = false; const size_t r = b.size(); b.push_back(0); uint64_t m = 0;
        if (nw <= 60) { for (int w = 0; w < nw; w++) if (e[2 + w] != l[w]) { m |= 1ull << w; b.push_back(e[2 + w]); } } else { m = 1ull << 61; b.insert(b.end(), e + 2, e + 2 + nw); }
        b[r] = 1ull << 62 | m; memcpy(l, e + 2, 8 * nw); }
      txp[j] = pp; b[h] = b.size() - h - 1; }
    b[0] = b.size(); P.last = mine; P.tl = now; nfr++; nby += 8 * b.size();
    P.obuf.assign((char*)b.data(), (char*)(b.data() + b.size())); P.ob = 0; P.oe = P.obuf.size(); flushOut(P); return true; }
  void flushOut(Peer& P) { while (P.ob < P.oe) { nsys++; const ssize_t g = ::send(P.fd, P.obuf.data() + P.ob, P.oe - P.ob, MSG_DONTWAIT | MSG_NOSIGNAL); if (g > 0) P.ob += g; else if (errno == EAGAIN || errno == EWOULDBLOCK) return; else { perror("send"); _exit(3); } } }
  void netFlush(bool force = false) { if (twW) publishLb(); else mine.lb = z.t; bool all = true; for (auto& P : peers) all &= netSend(P, force); if (all) { nfl = z.t + twFlush; urgent = false; } }
  void netRecv() {                                // (TW_LAT_US: a frame is held until its send time + latency)
    needRx = false;
    for (auto& P : peers) for (;;) {
      if (P.in.size() < P.il + 65536) P.in.resize(P.in.size() * 2 + 262144);
      nsys++; const ssize_t g = ::recv(P.fd, P.in.data() + P.il, P.in.size() - P.il, MSG_DONTWAIT);
      if (g > 0) P.il += g; size_t o = 0; const bool more = P.il == P.in.size(); trx = __rdtsc();
      while (P.il - o >= 16) { const uint64_t* b = (const uint64_t*)(P.in.data() + o); if (P.il - o < 8 * b[0] || trx - b[1] < (z.t >= twFrom ? twLat : 0)) break; frame(P, b); o += 8 * b[0]; }
      if (o) { memmove(P.in.data(), P.in.data() + o, P.il - o); P.il -= o; }
      if (!more) break; } }
  bool needRx = true;                             // conservative: read the sockets only when out of input
  void frame(Peer& P, const uint64_t* b) {
    const uint64_t ts = b[1]; Sn& s = tab[P.q]; s.lb = (int64_t)b[2]; s.low = b[3]; b += 4; for (int q = 0; q < KP; q++) s.seen[q] = *b++;
    for (int j : P.oc) { const uint64_t a = *b++; if (a > outF[j]->cons.load(std::memory_order_relaxed)) outF[j]->cons.store(a, std::memory_order_release); }
    mine.seen[P.q] = std::max(mine.seen[P.q], s.low);
    for (int i : P.ic) prp[i] = *b++;
    fresh = true;
    for (int i : P.ic) { uint64_t n = *b++; const uint64_t* e = b + n; Fifo& F = *inF[i]; uint64_t p = F.prod.load(std::memory_order_relaxed); const int nw = inNw[i]; uint64_t* l = rxl[i].data();
      while (b < e) { const uint64_t w = *b++; const int k = w >> 62;
        if (k == 0) for (uint64_t r = w; r--; p++) { uint64_t* d = F.slot(p); d[0] = rxk[i]++ | SAME; d[1] = ts; }
        else if (k == 1) { if (w & (1ull << 61)) { memcpy(l, b, 8 * nw); b += nw; } else for (uint64_t m = w & ((1ull << 61) - 1); m; m &= m - 1) l[__builtin_ctzll(m)] = *b++;
          uint64_t* d = F.slot(p++); d[0] = rxk[i]++; d[1] = ts; memcpy(d + 2, l, 8 * nw); }
        else { uint64_t* d = F.slot(p++); d[0] = w & ((1ull << 61) - 1); d[1] = ts; memcpy(d + 2, b, 8 * nw); b += nw; } }
      F.prod.store(p, std::memory_order_release); } }
  void pollGvt() {
    if (twNet) return pollGvtNet();
    uint64_t a = 0, b = 0; int64_t m = T;
    for (int p = 0; p < KP; p++) a += pub[p].low.load(std::memory_order_acquire);
    for (int p = 0; p < KP; p++) m = std::min(m, pub[p].lb.load(std::memory_order_acquire));
    for (int p = 0; p < KP; p++) b += pub[p].low.load(std::memory_order_acquire);
    if (twGLat && z.t >= twFrom) { const uint64_t now = __rdtsc();
      if (a == b && m > (gt > gh ? gq[(gt - 1) & 255].v : gvt) && gt - gh < 256 && now - glast > twGLat / 32) { gq[gt++ & 255] = {now, m}; glast = now; }
      while (gh < gt && now - gq[gh & 255].ts >= twGLat) gvt = std::max(gvt, gq[gh++ & 255].v);
    } else if (a == b && m > gvt) gvt = m;
    commit();
  }
  int64_t npoll = 0; uint64_t cc[O1] = {}, tfrom = 0;
  bool blocked() {                                  // window and buffer space, checked before an action starts
    if (__builtin_expect(!tfrom && z.t >= twFrom, 0)) { if (me == 0) if (const char* c = getenv("TW_NETEM")) if (system(c)) { fprintf(stderr, "TW_NETEM failed\n"); _exit(3); } tfrom = __rdtsc(); }
    if (twW) {
      if (z.t >= gvt + twW || z.t >= npoll || nck - head >= NS - 2) { publishLb(); pollGvt(); npoll = z.t + twPoll; }
      if (z.t >= gvt + twW || nck - head >= NS - 2) { nwin++; return true; } }
    for (int j = 0; j < NO; j++) if (outSelf[j] < 0) { const uint64_t p = outF[j]->prod.load(std::memory_order_relaxed);
      if (p - cc[j] >= NF - 2 && p - (cc[j] = outF[j]->cons.load(std::memory_order_acquire)) >= NF - 2) return true; }
    return false; }

  // ---- messages
  void send(int j, int64_t c, const uint64_t* w) {
    const int nw = outNw[j]; const uint64_t k = z.pr[j]++; uint64_t* s = sv[j] + (k & (NQ - 1)) * nw;
    if (outSelf[j] >= 0) { const int i = outSelf[j]; memcpy(q[i] + (k & (NQ - 1)) * nw, w, 8 * nw); if (known[i] < k + 1) known[i] = k + 1; return; }
    Fifo& F = *outF[j]; const uint64_t x = F.prod.load(std::memory_order_relaxed); uint64_t* e = F.slot(x);
    if (k < sent[j]) {
      if (!memcmp(s, w, 8 * nw)) return;
      memcpy(s, w, 8 * nw); e[0] = k | REV; memcpy(e + 2, w, 8 * nw); outst[j].push_back({x, c}); nrevout++; urgent = true; if (twTrust && remote(outDst[j])) distrust(j, x);
    } else {
      const bool same = k && !memcmp(sv[j] + ((k - 1) & (NQ - 1)) * nw, w, 8 * nw);
      memcpy(s, w, 8 * nw); sent[j] = k + 1; e[0] = k | (same ? SAME : 0); if (!same) memcpy(e + 2, w, 8 * nw);
      if (twSurp && spt[j].e) { Ps& u = sps[j]; const bool ch = u.plen && u.n == u.plen;
        if (same ? ch : !ch || memcmp(spt[j].vals + (size_t)u.pnext * nw, w, 8 * nw)) { urgent = true; nsurp++; if (twTrust) distrust(j, x); }
        if (same) u.n++; else spt[j].change(u, w, true); }
    }
    if (twLat) { uint64_t n = __rdtsc();
      if (twWire > 0 && !(e[0] & SAME) && c >= twFrom && twMach[outDst[j]] != twMach[me]) { const uint64_t d = (uint64_t)(8 * nw * twWire); auto& B = wire_[twMach[me]];
        uint64_t b = B.load(std::memory_order_relaxed), v; do v = std::max(b, n) + d; while (!B.compare_exchange_weak(b, v)); n = v; }
      e[1] = n; }                                 // the last byte leaves the sender
    F.prod.store(x + 1, std::memory_order_release); }
  static uint64_t whash(const uint64_t* v, int nw) { uint64_t h = 1; for (int w = 0; w < nw; w++) h = hmix(h, v[w]); return h | 1; }
  bool drain() {
    Tm tm_(tdr);
    if (twNet && (needRx || (twW && __rdtsc() - trx >= twRx))) netRecv();
    uint64_t tgt = ~0ull; bool lower = false; uint64_t nc = 0; const bool lat = twLat && z.t >= twFrom; const uint64_t now = lat ? __rdtsc() : 0;
    for (int i = 0; i < NI; i++) {
      if (inSelf[i]) continue;
      Fifo& F = *inF[i]; const uint64_t pp = F.prod.load(std::memory_order_acquire); uint64_t x = rp[i]; if (x == pp) continue;
      const int nw = inNw[i];
      if (rv[i]) {                                // received, and delivered below as far as trusted
        for (; x < pp; x++) { const uint64_t* e = F.slot(x); const uint64_t k = e[0] & ~(SAME | REV); if (k >= z.cur[i] + NQ / 2) break; uint64_t* r_ = rv[i] + (k & (NQ - 1)) * nw;
          if (k == rk[i]) { memcpy(r_, e[0] & SAME ? rv[i] + ((k - 1) & (NQ - 1)) * nw : e + 2, 8 * nw); rk[i]++; nmsg[i]++; }
          else if (memcmp(r_, e + 2, 8 * nw)) { memcpy(r_, e + 2, 8 * nw); nrevin[i]++;
            if (k < known[i]) { memcpy(q[i] + (k & (NQ - 1)) * nw, r_, 8 * nw); if (k < z.cur[i]) { tgt = std::min(tgt, ua[i][k & (NQ - 1)]); lower = true; nrevhit++; } } } }
        if (x != rp[i]) { rp[i] = x; nc |= 1ull << i; } continue; }
      for (; x < pp; x++) {
        const uint64_t* e = F.slot(x);
        if (lat && inLat[i] && (int64_t)(now - e[1]) < (int64_t)inLat[i]) break;
        const uint64_t k = e[0] & ~(SAME | REV); if (k >= z.cur[i] + NQ / 2) break;
        const uint64_t* src = e + 2; uint64_t* d = q[i] + (k & (NQ - 1)) * nw;
        if (k == known[i]) {
          const bool same = e[0] & SAME; if (same) src = q[i] + ((k - 1) & (NQ - 1)) * nw;
          nmsg[i]++;
          fp[i][k & (NQ - 1)] = 0;
          if (k < z.cur[i]) { if (memcmp(d, src, 8 * nw)) { if (twStat) fp[i][k & (NQ - 1)] = whash(d, nw); tgt = std::min(tgt, ua[i][k & (NQ - 1)]); memcpy(d, src, 8 * nw); nmiss[i]++; ntrue++; } }
          else memcpy(d, src, 8 * nw);
          known[i] = k + 1;
        } else if (memcmp(d, src, 8 * nw)) {
          memcpy(d, src, 8 * nw); nrevin[i]++; if (twStat && fp[i][k & (NQ - 1)] && fp[i][k & (NQ - 1)] == whash(d, nw)) { nfalse++; fp[i][k & (NQ - 1)] = 0; }
          if (k < z.cur[i]) { tgt = std::min(tgt, ua[i][k & (NQ - 1)]); lower = true; nrevhit++; }
        }
      }
      if (x != rp[i]) { rp[i] = x; nc |= 1ull << i; }
    }
    bool dl = false;
    if (twTrust && fresh) { fresh = false; for (auto& P : peers) { limits(P); for (int i : P.ic) { const int nw = inNw[i]; const uint64_t e = std::min(rk[i], lim[i]);
      for (; known[i] < e; known[i]++) { const uint64_t k = known[i]; const uint64_t* v = rv[i] + (k & (NQ - 1)) * nw; uint64_t* d = q[i] + (k & (NQ - 1)) * nw; dl = true;
        if (uint8_t& kd = dk[i][k & (NQ - 1)]) { if (k < z.cur[i]) { const bool ok = !memcmp(d, v, 8 * nw), alt = !ok && whash(v, nw) == dh[i][k & (NQ - 1)];
            if (kd == 1 ? ok : alt) { tc[i] += tc[i] < 8; nrp++; } else if (kd == 1 ? alt : ok) { tc[i] -= tc[i] > -8; nrs++; } } kd = 0; }
        if (memcmp(d, v, 8 * nw)) { if (k < z.cur[i]) { tgt = std::min(tgt, ua[i][k & (NQ - 1)]); nmiss[i]++; ntrue++; } memcpy(d, v, 8 * nw); } } } } }
    if (!nc && !dl) return false;
    if (tgt != ~0ull) rollback(tgt);
    if (lower) { if (twNet) { mine.low++; mine.lb = lbNow(); pub[me].low.store(mine.low, std::memory_order_release); sns[me].put(mine); } else { pub[me].lb.store(lbNow(), std::memory_order_release); pub[me].low.fetch_add(1); } }
    while (nc) { const int i = __builtin_ctzll(nc); nc &= nc - 1; inF[i]->cons.store(rp[i], std::memory_order_release); }
    return true; }
  // message k of input i has not arrived: write a prediction to q, or return false to wait for it
  bool spec(int i, uint64_t k) {
    if (!twW || !k) return false;
    if (twLocal && (inSelf[i] || !far(inSrc[i]))) { lwait = true; return false; }
    const int nw = inNw[i]; const Ps& s = pq[i][(k - 1) & (NQ - 1)]; const bool chg_ = s.plen && s.n == s.plen;
    // confident: a context seen before to end like this, or a value that has held for long
    if (!(s.n <= s.plen ? s.conf >= (uint32_t)twConf : s.n >= 16u * twConf)) {
      nwait[i]++; const uint64_t now = __rdtsc(); if (!wait0[i]) wait0[i] = now; if (now - wait0[i] < twPat) return false; }
    const uint64_t* v = chg_ ? pt[i].vals + (size_t)s.pnext * nw : q[i] + ((k - 1) & (NQ - 1)) * nw;
    if (rv[i]) { uint8_t& kd = dk[i][k & (NQ - 1)]; kd = 0;
      if (twTrust > 1 && k < rk[i]) { const uint64_t* m = rv[i] + (k & (NQ - 1)) * nw; if (memcmp(v, m, 8 * nw)) { kd = tc[i] < 0 ? 2 : 1; dh[i][k & (NQ - 1)] = whash(kd == 2 ? v : m, nw); if (kd == 2) { v = m; nds++; } else ndp++; } } }
    memcpy(q[i] + (k & (NQ - 1)) * nw, v, 8 * nw);
    npred[i]++; return true; }
  template <class N, class A> inline bool consume(int i, int64_t bound, N nxt, A apply) {
    Tm tm_(tco);
    while (z.lh[i] < bound) { const uint64_t k = z.cur[i];
      if (k >= known[i] && !spec(i, k)) return false;
      if (twW && !inSelf[i] && !(twLocal && !far(inSrc[i]))) { const int nw = inNw[i]; const uint64_t* v = q[i] + (k & (NQ - 1)) * nw; wait0[i] = 0;
        Ps& s = pq[i][k & (NQ - 1)]; if (k) s = pq[i][(k - 1) & (NQ - 1)];
        if (k && !memcmp(v, q[i] + ((k - 1) & (NQ - 1)) * nw, 8 * nw)) s.n++; else pt[i].change(s, v, k < known[i]); }
      ua[i][k & (NQ - 1)] = an; qc[i][k & (NQ - 1)] = z.lh[i]; z.cur[i] = k + 1; z.lh[i] = nxt(z.lh[i]); }
    if (!z.cur[i]) return true;
    const int nw = inNw[i]; const uint64_t* v = q[i] + ((z.cur[i] - 1) & (NQ - 1)) * nw; uint64_t* a = z.aw + awo[i];
    if (memcmp(a, v, 8 * nw)) { if (apply(v)) z.pend = 1; memcpy(a, v, 8 * nw); }
    return true; }
  bool lwait = false; uint64_t lw0 = 0, nlw = 0;
  bool waitL(bool prog) {                         // a local input is late
    lwait = false; const uint64_t now = __rdtsc();
    if (prog || !lw0) { lw0 = now; nlw++; if (twNet && (urgent || z.t >= nfl)) netFlush(); else publishLb(); }
    else if (now - lw0 > twLw) { lw0 = now; if (twNet) netFlush(); else publishLb(); }
    return prog; }
  bool finish() {                                   // at the end of the run: done once everything is final
    if (!twW) { if (twNet) { netFlush(true); if (!sentAll()) return false; } return done = true; }
    if (twNet) { netRecv(); netFlush(); } else publishLb();
    pollGvt(); if (gvt >= T) { if (twNet) { netFlush(true); if (!sentAll()) return false; } return done = true; }
    return false; }
  bool sentAll() { for (auto& P : peers) if (P.ob < P.oe) return false; return true; }
  void where(FILE* f) {
    fprintf(f, "p%d: t %lld ph %lld an %llu inAct %d gvt %lld lb %lld nck %llu head %llu done %d\n", me, (long long)z.t, (long long)z.ph, (unsigned long long)an, inAct, (long long)gvt, (long long)pub[me].lb.load(), (unsigned long long)nck, (unsigned long long)head, done);
    for (int i = 0; i < NI; i++) fprintf(f, "   in ch%d self %d: cur %llu known %llu lh %lld rp %llu prod %llu\n", inCh[i], inSelf[i], (unsigned long long)z.cur[i], (unsigned long long)known[i], (long long)z.lh[i], (unsigned long long)rp[i], (unsigned long long)inF[i]->prod.load());
    for (int j = 0; j < NO; j++) fprintf(f, "   out ch%d: pr %llu sent %llu outst %zu prod %llu cons %llu\n", outCh[j], (unsigned long long)z.pr[j], (unsigned long long)sent[j], outst[j].size(), (unsigned long long)outF[j]->prod.load(), (unsigned long long)outF[j]->cons.load()); }
  void stats(FILE* f) {
    fprintf(f, "p%d: actions %.2f/cycle, rollbacks %.4f/cycle (%.4f restore state), redone actions %.4f/cycle, revisions sent %.4f/cycle, hit %.4f/cycle; checkpoints %.2f/cycle, %.1f blocks each",
      me, double(nact) / cycles, double(nroll) / cycles, double(nrest) / cycles, double(nredo) / cycles, double(nrevout) / cycles, double(nrevhit) / cycles, double(nck_) / cycles, double(nblk) / std::max<uint64_t>(1, nck_));
    if (twStat) fprintf(f, "; TSC/cycle: eval %.0f, checkpoint %.0f, rollback %.0f, idle %.0f", double(evc[0] + evc[1] + evc[2] + evc[3]) / cycles, double(tck) / cycles, double(trb) / cycles, double(idle) / cycles);
    if (twDil > 1) fprintf(f, "; %llu interrupted calls", (unsigned long long)dint);
    if (twLocal) fprintf(f, "; local waits %.3f/cycle", double(nlw) / cycles);
    if (twNet) fprintf(f, "; %.2f frames, %.3f surprises, %.0f bytes, %.1f socket calls per cycle", double(nfr) / cycles, double(nsurp) / cycles, double(nby) / cycles, double(nsys) / cycles);
    if (twStat > 2) fprintf(f, "; drain %.0f, consume %.0f, publish %.0f, begin (with checkpoint) %.0f, whole step %.0f", double(tdr) / cycles, double(tco) / cycles, double(tpu) / cycles, double(tbe) / cycles, double(tst) / cycles);
    fprintf(f, "; first messages against a prediction %.4f/cycle, of them later revised back to it %.4f/cycle; distrusted %.3f/cycle, differing from the prediction %.4f (prediction used %.4f); prediction right %.4f, message right %.4f", double(ntrue) / cycles, double(nfalse) / cycles, double(nund) / cycles, double(ndp + nds) / cycles, double(ndp) / cycles, double(nrp) / cycles, double(nrs) / cycles);
    if (twJf) fprintf(f, "; checkpoints repeated %.4f/cycle, in the state they replace %.4f/cycle; after %.4f of %.4f rollbacks/cycle, %.1f checkpoints later", double(nredoc) / cycles, double(nsame) / cycles, double(nconv) / cycles, double(nrest) / cycles, double(conv) / std::max<uint64_t>(1, nconv));
    fprintf(f, "\n");
    if (twStat > 1) for (int i = 0; i < NI; i++) if (!inSelf[i]) fprintf(f, "    ch%d: predicted %.3f, missed %.4f, revised %.4f, waits %.2f per cycle\n", inCh[i], double(npred[i]) / cycles, double(nmiss[i]) / cycles, double(nrevin[i]) / cycles, double(nwait[i]) / cycles); }
};
