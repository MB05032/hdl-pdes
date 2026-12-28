// What a rollback costs a compiled model: how much of its state changes per cycle, and what saving and restoring that takes when the model is
// far larger than the caches. Included by the file that gen_probe.py writes for a design.
//   probe check CYCLES                               does it evaluate like Verilator?
//   probe save CYCLE FILE                            the state after so many cycles
//   probe share FILE CYCLES                          what changes per cycle, and which pages are used
//   probe time FILE THREADS COPIES[,...] CODE REPS   many copies of the design per thread, each at another moment of the run. CODE 1: every
//                                                    copy has machine code of its own, as in a large flat design
//   probe vary FILE CYCLES REPS                      how much the time per cycle varies (every cycle: the fastest of REPS runs)
//   probe bw THREADS                                 memory bandwidth
// environment: FILE_FROM, FILE_TO (reads another memory image), IMAGE (piton4: a program image, written into the memory), NO_IMAGE=1 (time:
// without the scheme that needs a second copy of the state), GATE=4 (a model with the project's change gate: always gated, even where that is slower)
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <thread>
#include <vector>
#include <dlfcn.h>
#include <immintrin.h>
#include <link.h>
#include <pthread.h>
#include <sys/mman.h>
#include <unistd.h>
#include "verilated.h"

void FN(eval_sample)(Root*); bool FN(eval_ico)(Root*, CData); bool FN(eval_act)(Root*); bool FN(eval_inact)(Root*); bool FN(eval_nba)(Root*);
bool FN(eval_obs)(Root*); bool FN(eval_react)(Root*); void FN(eval_postponed)(Root*);
#if GATED
bool FN(ng_enter)(Root*); void FN(ng_leave)(Root*);
#endif

extern "C" FILE* fopen(const char* p, const char* m) {        // (the models have the path of their memory image built in)
  static auto real = (FILE * (*)(const char*, const char*)) dlsym(RTLD_NEXT, "fopen");
  const char *a = getenv("FILE_FROM"), *b = getenv("FILE_TO");
  return real(a && b && strstr(p, a) ? b : p, m); }

static inline uint64_t mix64(uint64_t x) {
  x += 0x9e3779b97f4a7c15ull; x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ull; x = (x ^ (x >> 27)) * 0x94d049bb133111ebull; return x ^ (x >> 31); }
unsigned long bits(unsigned long base, unsigned w, unsigned long c) {      // random inputs as in the project's test benches, seed 1
  uint64_t v = 0;
  for (unsigned b = 0; b < w;) {
    uint64_t bit = base + b; unsigned off = bit & 63, take = 64 - off < w - b ? 64 - off : w - b;
    uint64_t g = mix64(1 * 0xff51afd7ed558ccdull ^ ((bit >> 6) << 32) ^ c);
    v |= ((g >> off) & (take >= 64 ? ~0ull : ((1ull << take) - 1))) << b; b += take; }
  return v; }
static double now() { return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count(); }

// ---- one evaluation, with the functions of a copy of the machine code (d: how far it is from the original)
static inline void eval(Root* r, ptrdiff_t d) {
  const auto at = [&](auto* f) { return (decltype(f))((char*)f + d); };
#if GATED
  if (at(&FN(ng_enter))(r)) return;
#endif
  at(&FN(eval_sample))(r);
  for (bool first = true; at(&FN(eval_ico))(r, first); first = false) {}
  do { do { do { do { while (at(&FN(eval_act))(r)) {} } while (at(&FN(eval_inact))(r)); } while (at(&FN(eval_nba))(r)); } while (at(&FN(eval_obs))(r)); } while (at(&FN(eval_react))(r));
  at(&FN(eval_postponed))(r);
#if GATED
  at(&FN(ng_leave))(r);
#endif
}

struct Clk { uint64_t h[NC], n[NC]; Clk() { for (int c = 0; c < NC; c++) { h[c] = ~0ull; n[c] = 0; } } };
static uint64_t rst0;
template <class E> static inline void cycle(Root* r, Clk& k, E ev) {        // up to and including the next rising edge of the first clock
  for (;;) {
    uint64_t t = k.n[0]; for (int c = 1; c < NC; c++) t = std::min(t, k.n[c]);
    bool e[NC]; for (int c = 0; c < NC; c++) if ((e[c] = t == k.n[c])) { k.h[c]++; k.n[c] += HALF[c]; }
    const bool up = e[0] && (k.h[0] & 1), down = e[0] && !(k.h[0] & 1);
    for (int c = 0; c < NC; c++) if (e[c]) setclk(r, c, k.h[c] & 1);
    const uint64_t cyc = k.h[0] >> 1; const int rst = cyc < rst0 ? ACTIVE : !ACTIVE;
    if (t == 0 || (down && (TWO || getrst(r) != rst))) ev(r);
    if (down) { setrst(r, rst); inputs(r, cyc); }
    ev(r);
    if (up) return; } }

struct Ref {                                                  // the design itself, from reset on
  VerilatedContext ctx; Top top{&ctx}; Root* r = top.rootp; Clk k; uint64_t done = 0;
  Ref() { uint64_t m = 1; for (int c = 0; c < NC; c++) m = std::max<uint64_t>(m, HALF[c]); rst0 = 4 * ((m + HALF[0] - 1) / HALF[0]); }
  void run(uint64_t n, bool plain = false) {
    for (; done < n; done++) {
      if (done == 0 || plain) cycle(r, k, [&](Root*) { top.eval(); image(); });
      else cycle(r, k, [](Root* q) { eval(q, 0); }); } }
  void image() {
#ifdef HAS_IMAGE
    static bool did = false; if (did || !getenv("IMAGE")) return;
    did = true; load(r, getenv("IMAGE"));
#endif
  }
  void put(const char* path) const {
    FILE* f = fopen(path, "wb"); if (!f || fwrite(&done, 8, 1, f) != 1 || fwrite(&k, sizeof k, 1, f) != 1 || fwrite((void*)r, sizeof(Root), 1, f) != 1) { perror(path); exit(1); } fclose(f); }
  void get(const char* path) {
    run(1);                                                   // (makes the simulator's own objects, two pointers lead to them)
    char p[16]; memcpy(p, (char*)r + offsetof(Root, vlSymsp), 16);
    FILE* f = fopen(path, "rb"); if (!f || fread(&done, 8, 1, f) != 1 || fread(&k, sizeof k, 1, f) != 1 || fread((void*)r, sizeof(Root), 1, f) != 1) { perror(path); exit(1); } fclose(f);
    memcpy((char*)r + offsetof(Root, vlSymsp), p, 16);
#if GATED                                                     // the gate measures itself now and then: keep the choice that it made last
    const uint64_t from = done;
    if (getenv("GATE")) { r->__VgOn = atoi(getenv("GATE")); r->__VgTt[0] = r->__VgTt[1] = 0; r->__VgPhase = 0; r->__VgWin = 1; }      // (4: always on)
    while (r->__VgPhase != 5 /* NG_STEADY */) { if (done > from + 100000) { fprintf(stderr, "the gate does not settle\n"); exit(1); } run(done + 1); }
    r->__VgWin = ~0u;
    fprintf(stderr, "gate %s, cycle %lu\n", r->__VgGo ? "on" : "off", done);
#endif
  } };

constexpr uint32_t B = 32, NB = sizeof(Root) / B;             // state is saved in blocks of 32 bytes
static_assert(sizeof(Root) % B == 0);
static inline __m256i ld(const void* p) { return _mm256_loadu_si256((const __m256i*)p); }
static inline void st(void* p, __m256i v) { _mm256_storeu_si256((__m256i*)p, v); }
static inline bool ne(__m256i a, __m256i b) { const __m256i x = _mm256_castps_si256(_mm256_xor_ps(_mm256_castsi256_ps(a), _mm256_castsi256_ps(b))); return !_mm256_testz_si256(x, x); }
static char* region(size_t n, bool huge, int prot = PROT_READ | PROT_WRITE) {
  const size_t H = 2ul << 20; char* p = (char*)mmap(nullptr, n + H, prot, MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE, -1, 0); if (p == MAP_FAILED) { perror("mmap"); exit(1); }
  p = (char*)(((uintptr_t)p + H - 1) & ~(H - 1)); madvise(p, n, huge ? MADV_HUGEPAGE : MADV_NOHUGEPAGE); return p; }

// ---- the machine code once more: the whole program image at another address. Relative calls and constants go with it, and so do the pointers in
// its tables, after relocation
struct Code { ptrdiff_t d = 0; uintptr_t lo = 0, hi = 0; };   // lo, hi: the machine code of the copy
static Code cloneCode() {
  Code c;
  dl_iterate_phdr([](dl_phdr_info* i, size_t, void* q) {
    Code& c = *(Code*)q; const uintptr_t A = i->dlpi_addr; uintptr_t lo = ~0ul, hi = 0; const ElfW(Phdr)* const h = i->dlpi_phdr;
    for (int k = 0; k < i->dlpi_phnum; k++) if (h[k].p_type == PT_LOAD) { lo = std::min<uintptr_t>(lo, h[k].p_vaddr & ~4095ul); hi = std::max<uintptr_t>(hi, h[k].p_vaddr + h[k].p_memsz); }
    char* const p = region(hi - lo, false, PROT_READ | PROT_WRITE | PROT_EXEC); c.d = p - ((char*)A + lo);
    const ElfW(Rela)* a = nullptr; size_t n = 0;
    for (int k = 0; k < i->dlpi_phnum; k++) {
      if (h[k].p_type == PT_LOAD) memcpy(p + h[k].p_vaddr - lo, (char*)A + h[k].p_vaddr, h[k].p_filesz);
      if (h[k].p_type == PT_LOAD && (h[k].p_flags & PF_X)) { c.lo = (uintptr_t)p + h[k].p_vaddr - lo; c.hi = c.lo + h[k].p_memsz; }
      if (h[k].p_type == PT_DYNAMIC) for (const ElfW(Dyn)* y = (const ElfW(Dyn)*)(A + h[k].p_vaddr); y->d_tag != DT_NULL; y++) {
        if (y->d_tag == DT_RELA) a = (const ElfW(Rela)*)(y->d_un.d_ptr < A ? y->d_un.d_ptr + A : y->d_un.d_ptr);
        if (y->d_tag == DT_RELASZ) n = y->d_un.d_val / sizeof(ElfW(Rela));
        if (y->d_tag == DT_RELR) { fprintf(stderr, "relocations of another kind\n"); exit(1); } } }
    for (size_t k = 0; k < n; k++) if (ELF64_R_TYPE(a[k].r_info) == R_X86_64_RELATIVE) *(uintptr_t*)(A + a[k].r_offset + c.d) = A + a[k].r_addend + c.d;
    return 1; }, &c);
  return c; }

// ---- share: what changes, and what is used
static size_t used(uintptr_t lo, uintptr_t hi) {              // bytes of the pages in [lo, hi) that were used since the last clearUsed()
  FILE* f = fopen("/proc/self/smaps", "r"); char l[512]; bool in = false; size_t kb = 0;
  while (fgets(l, sizeof l, f)) { unsigned long a, b; char c; size_t v;
    if (sscanf(l, "%lx-%lx %c", &a, &b, &c) == 3) in = a < hi && b > lo;
    else if (in && sscanf(l, "Referenced: %zu", &v) == 1) kb += v; }
  fclose(f); return kb * 1024; }
static void clearUsed() {
  static char* const p = region(64ul << 20, false);
  FILE* f = fopen("/proc/self/clear_refs", "w"); fputs("1", f); fclose(f);
  for (size_t i = 0; i < 64ul << 20; i += 4096) ((volatile char*)p)[i]++; }  // the processor marks a page when it loads the translation: drop those it holds

static int share(const char* file, uint64_t cycles) {
  static Ref m; m.get(file); const uint64_t from = m.done; const Code code = cloneCode(); const auto ev = [&](Root* x) { eval(x, code.d); };
  std::vector<uint8_t> big(NB, 0); size_t bigBytes = 0;       // memories: arrays of 1 KB and more
  for (const Arr& a : ARR) if (a.size >= 1024) { bigBytes += a.size; for (uint32_t b = a.off / B; b <= (a.off + a.size - 1) / B; b++) big[b] = 1; }
  char* const q = region(sizeof(Root), false); memcpy(q, (void*)m.r, sizeof(Root)); Root* const r = (Root*)q; Clk k = m.k;
  size_t one[2] = {0, 0}, many[2];                            // pages used: in one cycle (mean of 20), in 1000 cycles
  for (int i = 0; i < 20; i++) { clearUsed(); cycle(r, k, ev); one[0] += used(code.lo, code.hi) / 20; one[1] += used((uintptr_t)q, (uintptr_t)q + sizeof(Root)) / 20; }
  clearUsed(); for (int i = 0; i < 1000; i++) cycle(r, k, ev);
  many[0] = used(code.lo, code.hi); many[1] = used((uintptr_t)q, (uintptr_t)q + sizeof(Root));
  char* const old = region(sizeof(Root), true); memcpy(old, q, sizeof(Root));
  uint64_t by[2] = {}, wd[2] = {}, bl[2] = {}, li[2] = {}, pg[2] = {}; double sec = 0; std::vector<uint64_t> per;
  constexpr int NW = 4; const uint64_t win[NW] = {4, 16, 64, 1024}; std::vector<uint8_t> seen[NW]; uint64_t un[NW] = {}; for (auto& s : seen) s.assign(NB, 0);
  for (uint64_t c = 0; c < cycles; c++) {
    const double a = now(); cycle(r, k, ev); sec += now() - a;
    uint32_t ll[2] = {~0u, ~0u}, lp[2] = {~0u, ~0u}; uint64_t n = 0;
    for (uint32_t b = 0; b < NB; b++) {
      const __m256i x = ld(q + b * B), y = ld(old + b * B); if (__builtin_expect(!ne(x, y), 1)) continue;
      const int g = big[b]; bl[g]++; n++;
      for (uint32_t w = 0; w < B; w += 8) { uint64_t u, v; memcpy(&u, q + b * B + w, 8); memcpy(&v, old + b * B + w, 8); if (u != v) { wd[g]++; for (uint64_t z = u ^ v; z; z >>= 8) by[g] += (z & 255) != 0; } }
      if (b / 2 != ll[g]) { ll[g] = b / 2; li[g]++; }
      if (b / 128 != lp[g]) { lp[g] = b / 128; pg[g]++; }
      for (int w = 0; w < NW; w++) if (!seen[w][b]) { seen[w][b] = 1; un[w]++; }
      st(old + b * B, x); }
    per.push_back(n);
    for (int w = 0; w < NW; w++) if ((c + 1) % win[w] == 0) std::fill(seen[w].begin(), seen[w].end(), 0); }
  std::sort(per.begin(), per.end()); const double N = cycles;
  printf("{\"design\": \"%s\", \"from\": %lu, \"cycles\": %lu, \"state\": %zu, \"memories\": %zu, \"code\": %zu, \"code_1\": %zu, \"code_1000\": %zu, \"data_1\": %zu, \"data_1000\": %zu, \"us_per_cycle\": %.1f",
         NAME, from, cycles, sizeof(Root), bigBytes, code.hi - code.lo, one[0], many[0], one[1], many[1], sec / N * 1e6);
  const char* what[2] = {"logic", "mem"};
  for (int g = 0; g < 2; g++) printf(", \"%s\": {\"bytes\": %.0f, \"words\": %.1f, \"blocks\": %.1f, \"lines\": %.1f, \"pages\": %.1f}", what[g], by[g] / N, wd[g] / N, bl[g] / N, li[g] / N, pg[g] / N);
  printf(", \"blocks_p50\": %lu, \"blocks_p99\": %lu", per[per.size() / 2], per[per.size() * 99 / 100]);
  for (int w = 0; w < NW; w++) printf(", \"blocks_per_cycle_in_%lu\": %.1f", win[w], un[w] / N);
  printf("}\n"); return 0; }

// ---- time: many copies, in lock step on every thread
constexpr int M = 8;                                          // cycles per repetition, then everything goes back
constexpr size_t JUNK = 16ul << 20;                           // (reading this much empties the caches)
struct Old { uint32_t n = 0; uint32_t* off = nullptr; __m256i* v = nullptr; };       // undo records of a cycle: which blocks changed, what they held
struct Copy { Root* r; Clk k0, k; ptrdiff_t code = 0; Old gold[M], log[M]; uint64_t hash; };
static uint64_t hashOf(const Root* r) { uint64_t h = 1; const char* p = (const char*)r; for (size_t i = 0; i + 8 <= sizeof(Root); i += 8) { uint64_t x; memcpy(&x, p + i, 8); h = (h ^ x) * 0x9fb21c651e98df25ull; h ^= h >> 32; } return h; }

enum Mode { COLD, FWD, UNDO0, EARLY, UNDO1, STREAM, UNDO2, SECOND, UNDO3, SCAN, NMODE };
static int sweep(std::vector<Copy>& C, const std::vector<char*>& img, const std::vector<uint64_t>& blocks, int T, int Kmax, int K, size_t code, int reps) {
  std::vector<std::vector<double>> all(NMODE); pthread_barrier_t bar; pthread_barrier_init(&bar, nullptr, T); std::vector<double> dt(T); std::atomic<uint64_t> bad{0}, sink{0};
  cpu_set_t have; sched_getaffinity(0, sizeof have, &have);
  auto work = [&](int t) {
    cpu_set_t s; CPU_ZERO(&s); for (int c = 0, n = 0; c < CPU_SETSIZE; c++) if (CPU_ISSET(c, &have) && n++ == t) CPU_SET(c, &s);
    if (CPU_COUNT(&s)) sched_setaffinity(0, sizeof s, &s);
    Copy* const c = &C[t * Kmax]; const ptrdiff_t di = img[0] ? img[t] - (char*)c->r : 0;
    const auto fwd = [&](Copy& x) { const ptrdiff_t d = x.code; cycle(x.r, x.k, [d](Root* r) { eval(r, d); }); };
    const auto undo = [&](const Old& g, char* L) { for (uint32_t i = 0; i < g.n; i++) st(L + g.off[i], g.v[i]); };
    char* const junk = region(JUNK, true); memset(junk, 1, JUNK);
    for (int rep = -1; rep < reps; rep++) for (int mode = 0; mode < NMODE; mode++) {
      if (mode >= SECOND && !img[0]) continue;
      const bool cold = mode == COLD || mode == UNDO1 || mode == UNDO3;                // (from memory, as after computing a cycle of a large model)
      double sum = 0; pthread_barrier_wait(&bar);
      for (int s = 0; s < M; s++) {
        if (cold) { uint64_t z = 0; for (size_t i = 0; i < JUNK; i += 64) z += junk[i]; sink += z; pthread_barrier_wait(&bar); }
        const double a = now();
        for (int i = 0; i < K; i++) switch (mode) {
          case COLD: {                                        // only saving, with the state in memory
            const Old& g = c[i].gold[s]; Old& l = c[i].log[s]; const char* const L = (char*)c[i].r; for (uint32_t j = 0; j < g.n; j++) { l.off[j] = g.off[j]; l.v[j] = ld(L + g.off[j]); } break; }
          case FWD: fwd(c[i]); break;
          case EARLY: case STREAM: {                          // old values straight from the state, just before the evaluation (it needs most of these lines anyway)
            Copy& x = c[i]; const Old& g = x.gold[s]; Old& l = x.log[s]; const char* const L = (char*)x.r;
            if (mode == EARLY) for (uint32_t j = 0; j < g.n; j++) { l.off[j] = g.off[j]; l.v[j] = ld(L + g.off[j]); }
            else { for (uint32_t j = 0; j < g.n; j++) { _mm_stream_si32((int*)&l.off[j], g.off[j]); _mm256_stream_si256(&l.v[j], ld(L + g.off[j])); } _mm_sfence(); }    // (past the caches)
            fwd(x); break; }
          case SECOND: {                                      // the prototype's way: a second copy of the state holds the old values
            Copy& x = c[i]; fwd(x); const Old& g = x.gold[s]; Old& l = x.log[s]; char* const L = (char*)x.r;
            for (uint32_t j = 0; j < g.n; j++) { const uint32_t o = g.off[j]; const __m256i n = ld(L + o); l.off[j] = o; l.v[j] = ld(L + di + o); st(L + di + o, n); }
            break; }
          case UNDO0: undo(c[i].gold[M - 1 - s], (char*)c[i].r); break;
          case UNDO1: case UNDO2: undo(c[i].log[M - 1 - s], (char*)c[i].r); break;
          case UNDO3: undo(c[i].log[M - 1 - s], (char*)c[i].r); undo(c[i].log[M - 1 - s], (char*)c[i].r + di); break;
          case SCAN: if (s == 0) { uint64_t f = 0; const char* L = (const char*)c[i].r; for (uint32_t b = 0; b < NB; b++) f += ne(ld(L + b * B), ld(L + di + b * B)); bad += f; } break; }     // compare everything
        sum += now() - a; }
      dt[t] = sum; pthread_barrier_wait(&bar);
      if (t == 0 && rep >= 0) all[mode].push_back(*std::max_element(dt.begin(), dt.end()));
      pthread_barrier_wait(&bar);
      if (mode == UNDO0 || mode == UNDO1 || mode == UNDO2 || mode == UNDO3) for (int i = 0; i < K; i++) c[i].k = c[i].k0; }
    munmap(junk, JUNK); for (int i = 0; i < K; i++) if (hashOf(c[i].r) != c[i].hash) bad++; };
  std::vector<std::thread> th; for (int t = 0; t < T; t++) th.emplace_back(work, t); for (auto& x : th) x.join();
  double per = 0; for (int i = 0; i < K; i++) per += blocks[i] / double(T * K) / M;        // changed blocks per copy and cycle
  const auto us = [&](int m) { auto x = all[m]; if (x.empty()) return 0.; std::sort(x.begin(), x.end()); return x[x.size() / 2] / (m == SCAN ? 1 : M) / K * 1e6; };      // per copy and cycle on its thread (median)
  const auto& f = all[FWD];
  printf("{\"design\": \"%s\", \"threads\": %d, \"copies\": %d, \"own_code\": %d, \"state\": %zu, \"code\": %zu, \"GB\": %.3f, \"blocks\": %.1f, \"wrong\": %lu, \"fwd\": %.2f, \"early\": %.2f, \"stream\": %.2f, \"second\": %.2f, \"cold\": %.3f, \"undo\": %.3f, \"undo_second\": %.3f, \"scan\": %.2f, \"fwd_min\": %.2f, \"fwd_max\": %.2f}\n",
         NAME, T, K, code != 0, sizeof(Root), code, T * K * (sizeof(Root) + code) / 1e9, per, bad.load(), us(FWD), us(EARLY), us(STREAM), us(SECOND), us(COLD), us(UNDO1), us(UNDO3), us(SCAN),
         *std::min_element(f.begin(), f.end()) / M / K * 1e6, *std::max_element(f.begin(), f.end()) / M / K * 1e6);
  fflush(stdout); return bad.load() != 0; }

static int timeIt(const char* file, int T, std::vector<int> Ks, bool own, int reps) {
  static Ref m; m.get(file); std::sort(Ks.begin(), Ks.end());
  const int K = Ks.back(), N = T * K; const size_t Z = sizeof(Root) + 5 * 64;            // (an odd distance, so that copies do not fight for the same cache sets)
  std::vector<Copy> C(N); std::vector<char*> img(T, nullptr); std::vector<uint64_t> blocks(K, 0); size_t code = 0;
  for (int t = 0; t < T; t++) { char* const p = region(K * Z, true); for (int i = 0; i < K; i++) C[t * K + i].r = (Root*)(p + i * Z); }
  // the design runs on, every copy starts at another moment. What its first cycles change is known from here
  char* const old = region(sizeof(Root), true); const char* const L = (const char*)m.r; std::vector<uint32_t> o; std::vector<__m256i> v;
  for (int i = 0; i < N; i++) { Copy& c = C[(i % T) * K + i / T];
    memcpy((void*)c.r, (void*)m.r, sizeof(Root)); c.k0 = c.k = m.k; c.hash = hashOf(m.r); memcpy(old, L, sizeof(Root));
    for (int s = 0; s < M; s++) {
      m.run(m.done + 1); o.clear(); v.clear();
      for (uint32_t b = 0; b < NB; b++) { const __m256i x = ld(L + b * B), y = ld(old + b * B); if (ne(x, y)) { o.push_back(b * B); v.push_back(y); st(old + b * B, x); } }
      for (Old* g : {&c.gold[s], &c.log[s]}) { g->n = o.size(); g->off = (uint32_t*)aligned_alloc(64, (4 * o.size() + 127) & ~63ul); g->v = (__m256i*)aligned_alloc(64, (32 * o.size() + 127) & ~63ul); memcpy(g->off, o.data(), 4 * o.size()); memcpy((void*)g->v, v.data(), 32 * o.size()); }
      blocks[i / T] += o.size(); }
    m.run(m.done + 13); }
  if (own) for (Copy& c : C) { const Code x = cloneCode(); c.code = x.d; code = x.hi - x.lo; }
  if (!getenv("NO_IMAGE")) for (int t = 0; t < T; t++) { img[t] = region(K * Z, true); memcpy(img[t], C[t * K].r, K * Z); }
  int rc = 0; for (const int n : Ks) rc |= sweep(C, img, blocks, T, K, n, code, reps);
  return rc; }

static int vary(const char* file, uint64_t cycles, int reps) {
  static Ref m; m.get(file); char* const q = region(sizeof(Root), true); std::vector<double> t(cycles, 1e9);
  for (int rep = 0; rep < reps; rep++) { memcpy(q, (void*)m.r, sizeof(Root)); Clk k = m.k;
    for (uint64_t c = 0; c < cycles; c++) { const double a = now(); cycle((Root*)q, k, [](Root* r) { eval(r, 0); }); t[c] = std::min(t[c], now() - a); } }
  double mean = 0; for (double x : t) mean += x / cycles;
  printf("{\"design\": \"%s\", \"cycles\": %lu, \"us_per_cycle\": %.2f", NAME, cycles, mean * 1e6);
  for (const uint64_t w : {1, 10, 50, 200, 1000}) { double v = 0, top = 0; const uint64_t n = cycles / w;       // spread and maximum of the means over w cycles
    for (uint64_t b = 0; b < n; b++) { double x = 0; for (uint64_t c = 0; c < w; c++) x += t[b * w + c] / w; v += (x / mean - 1) * (x / mean - 1) / n; top = std::max(top, x / mean); }
    printf(", \"sd_%lu\": %.4f, \"max_%lu\": %.3f", w, sqrt(v), w, top); }
  printf("}\n"); return 0; }

static int check(uint64_t cycles) {                           // the way this program evaluates against Verilator's own
  static Ref a; a.run(cycles, true); static Ref b; b.run(cycles); uint32_t bad = 0; const char *x = (const char*)a.r, *y = (const char*)b.r;
  size_t from = 0, to = 0;
#if GATED
  from = offsetof(Root, __VgPad), to = offsetof(Root, __VgAe) + 4;           // (the gate's own data differ: it measures time)
#endif
  for (size_t i = 0; i < sizeof(Root); i++) if (x[i] != y[i] && !(i >= offsetof(Root, vlSymsp) && i < offsetof(Root, vlSymsp) + 16) && !(i >= from && i < to)) bad++;
  printf("%s: %u of %zu bytes differ after %lu cycles\n", NAME, bad, sizeof(Root) - (to - from), cycles); return bad != 0; }

static int bandwidth(int T) {
  const size_t n = 512ul << 20; std::vector<std::thread> th; pthread_barrier_t bar; pthread_barrier_init(&bar, nullptr, T); std::vector<double> dt(T); double best[2] = {1e9, 1e9}; std::atomic<uint64_t> sink{0};
  for (int t = 0; t < T; t++) th.emplace_back([&, t] {
    char *const a = region(n, true), *const b = region(n, true); memset(a, 1, n); memset(b, 2, n);
    for (int rep = 0; rep < 8; rep++) for (int what = 0; what < 2; what++) {
      pthread_barrier_wait(&bar); const double s = now(); __m256d x = _mm256_setzero_pd();
      if (what == 0) for (size_t i = 0; i < n; i += 64) x = _mm256_or_pd(x, _mm256_or_pd(_mm256_load_pd((double*)(a + i)), _mm256_load_pd((double*)(a + i + 32))));
      else { for (size_t i = 0; i < n; i += 32) _mm256_stream_si256((__m256i*)(b + i), _mm256_load_si256((__m256i*)(a + i))); _mm_sfence(); }
      dt[t] = now() - s; sink += _mm256_movemask_pd(x); pthread_barrier_wait(&bar);
      if (t == 0) best[what] = std::min(best[what], *std::max_element(dt.begin(), dt.end()));
      pthread_barrier_wait(&bar); } });
  for (auto& x : th) x.join();
  printf("{\"threads\": %d, \"read_GBps\": %.1f, \"copied_GBps\": %.1f}\n", T, T * n / best[0] / 1e9, T * n / best[1] / 1e9); return 0; }

int main(int argc, char** argv) {
  const std::string what = argc > 1 ? argv[1] : ""; const auto n = [&](int i) { return strtoull(argv[i], 0, 10); };
  if (what == "check" && argc == 3) return check(n(2));
  if (what == "save" && argc == 4) { static Ref m; m.run(n(2)); m.put(argv[3]); return 0; }
  if (what == "share" && argc == 4) return share(argv[2], n(3));
  if (what == "time" && argc == 7) { std::vector<int> K; for (const char* s = argv[4]; *s;) { char* e; K.push_back(strtol(s, &e, 10)); s = *e ? e + 1 : e; } return timeIt(argv[2], n(3), K, n(5), n(6)); }
  if (what == "vary" && argc == 5) return vary(argv[2], n(3), n(4));
  if (what == "bw" && argc == 3) return bandwidth(n(2));
  fprintf(stderr, "see probe.h\n"); return 2; }
