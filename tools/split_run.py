#!/usr/bin/env python3
"""Partitioned compiled simulation of the multi-die SoC: one Verilator model per die,
run in parallel under a conservative runtime (roadmap phase 2/3, first cut).

Each partition is a `die_half` (designs/rtl/mdsoc_lib.v): a die, the TX half of its
outgoing die-to-die link (TX FIFO, serializer, LAT-stage link pipeline) and the RX half
of its incoming link. The only signals crossing partitions are the link lanes
(valid, last, LANE data bits per link cycle). Because the TX side owns the pipeline,
after link edge m it already knows the lane values the receiver samples at link edges
m+1 .. m+LAT (pipe_state). So the runtime advances in windows of W = LAT link cycles:
after window k every partition publishes its pipe_state as frame k+1, and window k+1
of its successor needs only that frame. This is exact (no approximation) and needs no
rollback; the lookahead is the modelled link latency.

The stimulus, clock phases and reset are identical to tools/verilator_ref.py and
hdlpdes, so primary outputs can be compared cycle by cycle with monolithic Verilator.

usage:
  tools/split_run.py xcheck <design> [cycles] [seed] [--clock-ratio R]
  tools/split_run.py bench  <design> [--threads 1,2] [--target-sec S] [--reps N]
                            [--clock-ratio R] [--out FILE]
<design> is an mdsoc_* benchmark (designs/rtl/<design>.v, designs/netlists/<design>_rtl.net).
--threads 0 runs all partitions in one thread (the cost of splitting, without parallelism).
"""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import verilator_ref as vr  # noqa: E402

ROOT = vr.ROOT
BUILD = os.path.join(ROOT, "build", "split")


def params(design):
    """Die count, cores, mailbox bits, lane width, link latency, per-die clock names."""
    src = open(os.path.join(vr.RTL, design + ".v")).read()
    dies = re.findall(r"die #\(\.C\((\d+)\), \.MB\((\d+)\)\) die(\d+) \(\.clk\((\w+)\)", src)
    ch = re.search(r"d2d_channel #\(\.LANE\((\d+)\), \.LAT\((\d+)\)\)", src)
    if not dies or not ch:
        sys.exit(f"{design}: not an mdsoc design")
    C, MB = int(dies[0][0]), int(dies[0][1])
    return {"D": len(dies), "C": C, "MB": MB, "LANE": int(ch.group(1)), "LAT": int(ch.group(2)),
            "dclk": [d[3] for d in sorted(dies, key=lambda d: int(d[2]))]}


def runtime(design):
    p = params(design)
    ins, outs, clocks, reset = vr.ports(design)
    D, LANE, LAT = p["D"], p["LANE"], p["LAT"]
    K = len(clocks)
    PW = LAT * (LANE + 2)          # pipe_state width
    NW = (PW + 63) // 64
    cidx = {c: i for i, c in enumerate(clocks)}
    cl = cidx["clk_link"]
    # per-partition stimulus: (half port, width, global bit base); domain = die clock
    stim = [[] for _ in range(D)]
    base = 0
    for q in ins:
        m = re.fullmatch(r"(rnd|cls|load|ready)(\d+)", q["name"])
        if m:
            d = int(m.group(2))
            if clocks[q["domain"]] != p["dclk"][d]:
                sys.exit(f"{q['name']}: expected in the {p['dclk'][d]} domain")
            stim[d].append((m.group(1), q["width"], base))
        base += q["width"]
    po = []   # monolithic output order -> (partition, half port, width)
    for nm, w in outs:
        m = re.fullmatch(r"(sig|valid|trap)(\d+)", nm)
        po.append((int(m.group(2)), m.group(1), w))
    L = ['#include <atomic>', '#include <chrono>', '#include <cstdio>', '#include <cstdlib>',
         '#include <cstdint>', '#include <cstring>', '#include <string>', '#include <thread>',
         '#include <vector>', '#include <immintrin.h>', '#include "Vdie_half.h"', '#include "verilated.h"',
         'static inline uint64_t mix64(uint64_t x) {',
         '  x += 0x9e3779b97f4a7c15ull; x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ull;',
         '  x = (x ^ (x >> 27)) * 0x94d049bb133111ebull; return x ^ (x >> 31); }',
         'static uint64_t seed;',
         'static inline uint64_t bits(uint64_t base, unsigned w, uint64_t c) {',
         '  uint64_t v = 0;',
         '  for (unsigned b = 0; b < w;) {',
         '    uint64_t bit = base + b; unsigned off = bit & 63, take = 64 - off < w - b ? 64 - off : w - b;',
         '    uint64_t g = mix64(seed * 0xff51afd7ed558ccdull ^ ((bit >> 6) << 32) ^ c);',
         '    v |= ((g >> off) & (take >= 64 ? ~0ull : ((1ull << take) - 1))) << b; b += take; }',
         '  return v; }',
         f'constexpr int D = {D}, K = {K}, LAT = {LAT}, LANE = {LANE}, NW = {NW}, NR = 4;',
         'struct Frame { uint64_t w[NW]; };',
         'struct alignas(64) Chan {',
         '  alignas(64) std::atomic<uint64_t> prod{1};  // frames [0, prod) published',
         '  alignas(64) std::atomic<uint64_t> cons{0};  // frames [0, cons) consumed',
         '  Frame buf[NR];',
         '};',
         'static Chan chan[D];   // chan[p]: frames from partition p to partition (p+1) % D',
         'static uint64_t r[K], rst0, T, cycles;',
         f'static const int dclk[D] = {{{", ".join(str(cidx[c]) for c in p["dclk"])}}};',
         '// (with fewer CPUs than threads, a waiting thread gives its CPU away instead of spinning: see gsplit.py)',
         'static bool crowded = false;',
         'static inline void spin() { if (crowded) sched_yield(); else _mm_pause(); }',
         'struct Part {',
         '  VerilatedContext ctx;',
         '  Vdie_half top{&ctx};',
         '  int p = 0; uint64_t t = 0; int rstv = -1;',
         '  std::string po;',
         '  bool dump = false;',
         '  // window k: times [Tk, Tk+1), link rising edges kW .. kW+W-1 (W = LAT)',
         f'  static uint64_t Tw(uint64_t k) {{ return k == 0 ? 0 : r[{cl}] * (2 * k * LAT + 1); }}',
         '  void window(uint64_t k) {',
         '    Chan& in = chan[(p + D - 1) % D];',
         '    while (in.prod.load(std::memory_order_acquire) <= k) spin();',
         '    const Frame f = in.buf[k % NR];',
         '    in.cons.store(k + 1, std::memory_order_release);',
         '    const uint64_t te = Tw(k + 1) < T ? Tw(k + 1) : T;',
         '    const int cd = dclk[p];',
         '    for (; t < te; t++) {',
         f'      const bool eD = t % r[cd] == 0, eL = t % r[{cl}] == 0, e0 = t % r[0] == 0;',
         '      if (!(eD || eL || e0)) continue;',
         '      if (dump && e0 && ((t / r[0]) & 1)) record((t / r[0]) >> 1);',
         f'      if (eL && ((t / r[{cl}]) & 1)) {{',
         f'        const unsigned s = LAT - 1 - (unsigned)((t / r[{cl}]) >> 1) % LAT;  // pipeline stage',
         '        top.lane_v = (f.w[s / 64] >> (s % 64)) & 1;',
         '        top.lane_l = (f.w[(LAT + s) / 64] >> ((LAT + s) % 64)) & 1;',
         '        const unsigned b = 2 * LAT + s * LANE;',
         '        uint64_t v = f.w[b / 64] >> (b % 64);',
         '        if (b % 64 + LANE > 64) v |= f.w[b / 64 + 1] << (64 - b % 64);',
         '        top.lane_d = v & ((1ull << LANE) - 1);',
         '      }',
         '      bool ev = false;',
         '      if (eD) { top.clk = (t / r[cd]) & 1; ev = true; }',
         f'      if (eL) {{ top.clk_link = (t / r[{cl}]) & 1; ev = true; }}',
         '      if (ev) top.eval();',
         '      bool ch = false;']
    if reset:
        L += ['      if (e0 && !((t / r[0]) & 1)) {',
              f'        const int rv = ((t / r[0]) >> 1) < rst0 ? {reset[1]} : {1 - reset[1]};',
              f'        if (rv != rstv) {{ top.{reset[0]} = rstv = rv; ch = true; }}',
              '      }']
    L += ['      if (eD && !((t / r[cd]) & 1)) {',
          '        const uint64_t cyc = (t / r[cd]) >> 1;',
          '        switch (p) {']
    for d in range(D):
        L.append(f'        case {d}:')
        for nm, w, b in stim[d]:
            if w <= 64:
                L.append(f'          top.{nm} = bits({b}, {w}, cyc);')
            else:
                for k in range(0, w, 32):
                    L.append(f'          top.{nm}[{k // 32}] = (uint32_t)bits({b + k}, {min(32, w - k)}, cyc);')
        L.append('          break;')
    L += ['        }', '        ch = true;', '      }', '      if (ch) top.eval();', '    }',
          '    // publish frame k+1: the pipeline state after link edge (k+1)W - 1',
          '    Chan& out = chan[p];',
          '    while (out.cons.load(std::memory_order_acquire) + NR < k + 2) spin();',
          '    Frame& g = out.buf[(k + 1) % NR];']
    for i in range(NW):
        lo, n = 64 * i, min(64, PW - 64 * i)
        if PW <= 64:
            L.append(f'    g.w[{i}] = (uint64_t)top.pipe_state;')
        else:
            parts = [f'((uint64_t)top.pipe_state[{lo // 32 + j}] << {32 * j})' for j in range((n + 31) // 32)]
            L.append(f'    g.w[{i}] = {" | ".join(parts)};')
    L += ['    out.prod.store(k + 2, std::memory_order_release);', '  }',
          '  void record(uint64_t cyc) {',
          '    (void)cyc;']
    for d in range(D):
        L.append(f'    if (p == {d}) {{')
        for (pp, nm, w) in po:
            if pp != d:
                continue
            L.append(f'      for (int b = 0; b < {w}; b++) po += (char)(\'0\' + (int)(((uint64_t)top.{nm} >> b) & 1));')
        L.append('    }')
    L += ['  }', '};',
          'int main(int argc, char** argv) {',
          '  cycles = strtoull(argv[1], 0, 10); seed = strtoull(argv[2], 0, 10);',
          '  const char* pof = strcmp(argv[3], "-") ? argv[3] : nullptr;',
          '  const int nthr = atoi(argv[4]); cpu_set_t cs; const char* nc = getenv("HDLPDES_CPUS");',
          '  crowded = nc && nthr > atoi(nc) || !sched_getaffinity(0, sizeof cs, &cs) && nthr > CPU_COUNT(&cs);',
          '  for (int c = 0; c < K; c++) r[c] = argc > 5 + c ? strtoull(argv[5 + c], 0, 10) : 1;',
          '  uint64_t rmax = 1; for (int c = 0; c < K; c++) if (r[c] > rmax) rmax = r[c];',
          '  rst0 = 4 * ((rmax + r[0] - 1) / r[0]);',
          '  T = cycles * 2 * r[0];',
          f'  const uint64_t nwin = T <= 1 ? 1 : ((T - 1) / r[{cl}] + 1) / (2 * LAT) + 2;',
          '  for (int p = 0; p < D; p++) memset(chan[p].buf, 0, sizeof chan[p].buf);',
          '  std::vector<Part*> parts(D);',
          '  auto mk = [&](int p) { parts[p] = new Part; parts[p]->p = p; parts[p]->dump = pof != nullptr; };',
          '  auto t0 = std::chrono::steady_clock::now();',
          '  if (nthr <= 0) {',
          '    for (int p = 0; p < D; p++) mk(p);',
          '    t0 = std::chrono::steady_clock::now();',
          '    for (uint64_t k = 0; k < nwin; k++)',
          '      for (int p = 0; p < D; p++) parts[p]->window(k);',
          '  } else {',
          '    std::atomic<int> ready{0};',
          '    std::vector<std::thread> th;',
          '    for (int i = 0; i < nthr; i++)',
          '      th.emplace_back([&, i] {',
          '        for (int p = i; p < D; p += nthr) mk(p);',
          '        ready.fetch_add(1); while (ready.load() < nthr) spin();',
          '        for (uint64_t k = 0; k < nwin; k++)',
          '          for (int p = i; p < D; p += nthr) parts[p]->window(k);',
          '      });',
          '    while (ready.load() < nthr) spin();',
          '    t0 = std::chrono::steady_clock::now();',
          '    for (auto& x : th) x.join();',
          '  }',
          '  double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();',
          '  if (pof) {',
          '    FILE* f = fopen(pof, "w");',
          '    std::vector<size_t> off(D, 0), w(D, 0);',
          '    for (int p = 0; p < D; p++) w[p] = cycles ? parts[p]->po.size() / cycles : 0;',
          '    for (uint64_t c = 0; c < cycles; c++) {',
          '      fprintf(f, "%llu ", (unsigned long long)c);',
          '      for (int p = 0; p < D; p++) fwrite(parts[p]->po.data() + c * w[p], 1, w[p], f);',
          '      fputc(\'\\n\', f);',
          '    }',
          '    fclose(f);',
          '  }',
          '  printf("{\\"cycles\\": %llu, \\"wall_sec\\": %.6f, \\"windows\\": %llu}\\n",',
          '         (unsigned long long)cycles, s, (unsigned long long)nwin);',
          '  for (auto* x : parts) { x->top.final(); delete x; }',
          '  return 0; }']
    # the merged PO line must follow monolithic output order: partition-major
    if [pp for pp, _, _ in po] != sorted(pp for pp, _, _ in po):
        sys.exit("outputs are not partition-major; PO merge would be wrong")
    return "\n".join(L) + "\n"


def build(design):
    p = params(design)
    d = os.path.join(BUILD, design + vr.vtag())       # (the same Verilator as the monolithic reference)
    exe = os.path.join(d, "Vdie_half")
    srcs = [os.path.join(vr.RTL, "mdsoc_lib.v"), os.path.join(vr.RTL, "picorv32_rand.v"), vr.PICO]
    deps = srcs + [os.path.abspath(__file__), vr.netlist(design), os.path.join(vr.RTL, design + ".v")]
    if os.path.exists(exe) and all(os.path.getmtime(exe) > os.path.getmtime(s) for s in deps):
        return exe
    os.makedirs(d, exist_ok=True)
    tb = os.path.join(d, "runtime.cpp")
    open(tb, "w").write(runtime(design))
    cmd = [vr.VERILATOR, "--cc", "--exe", "--build", "-j", "4", "-O3", "--x-assign", "fast",
           "--x-initial", "fast", "--noassert", "-Wno-fatal", "-Wno-lint", "-Wno-style",
           "--top-module", "die_half", "--Mdir", d, "-CFLAGS", "-O2 -march=native -pthread",
           "-LDFLAGS", "-pthread"]
    cmd += [f"-G{k}={p[k]}" for k in ("C", "MB", "LANE", "LAT")]
    subprocess.run(cmd + srcs + [tb], check=True, capture_output=True)
    return exe


def run(exe, cycles, seed=1, po=None, threads=0, ratios=()):
    args = [exe, str(cycles), str(seed), po or "-", str(threads)] + list(ratios)
    out = subprocess.run(args, check=True, capture_output=True, text=True).stdout
    return json.loads(out.strip().splitlines()[-1])


def xcheck(design, cycles, seed, ratios="", threads=(0, 2)):
    exe, ref = build(design), vr.build(design, 1)
    ra = vr.ratio_args(design, ratios)
    ok = True
    with tempfile.TemporaryDirectory() as td:
        pv = os.path.join(td, "v.po")
        vr.run(ref, cycles, seed, pv, ra)
        a = open(pv).read().splitlines()
        for th in threads:
            ps = os.path.join(td, f"s{th}.po")
            run(exe, cycles, seed, ps, th, ra)
            b = open(ps).read().splitlines()
            bad = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
            good = not bad and len(a) == len(b)
            ok &= good
            print(f"{design}{' [' + ratios + ']' if ratios else ''}: split ({th or 'one'} thread"
                  f"{'s' if th > 1 else ''}) vs monolithic verilator, {min(len(a), len(b))} cycles: "
                  f"{'MATCH' if good else f'{len(bad)} mismatching cycles, first {bad[:3]}'}")
    return ok


def bench(design, threads, target, reps, ratios=""):
    """Rows for monolithic Verilator (1 and N threads) and the split runtime."""
    p = params(design)
    ra = vr.ratio_args(design, ratios)
    exe, mono = build(design), vr.build(design, 1)
    probe = vr.run(mono, 2000, ratios=ra)
    cycles = max(2000, int(target * 2000 / max(probe["wall_sec"], 1e-6)))
    rows = []

    def row(kind, th, walls):
        w = statistics.median(walls)
        rows.append({"design": design, "kind": kind, "threads": th, "cycles": cycles, "wall": w,
                     "walls": walls, "cycles_per_sec": cycles / w, "lat": p["LAT"],
                     "ratios": ratios})
    row("verilator", 1, [vr.run(mono, cycles, ratios=ra)["wall_sec"] for _ in range(reps)])
    ni = vr.build(design, 1, noinline=True)
    row("verilator-noinline", 1, [vr.run(ni, cycles, ratios=ra)["wall_sec"] for _ in range(reps)])
    for th in threads:
        if th > 1:
            m = vr.build(design, th)
            row("verilator", th, [vr.run(m, cycles, ratios=ra)["wall_sec"] for _ in range(reps)])
    for th in threads:
        row("split", th, [run(exe, cycles, threads=th, ratios=ra)["wall_sec"] for _ in range(reps)])
    base = rows[0]["cycles_per_sec"]
    for r in rows:
        r["speedup_vs_verilator1"] = r["cycles_per_sec"] / base
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["xcheck", "bench"])
    ap.add_argument("design")
    ap.add_argument("cycles", nargs="?", type=int, default=3000)
    ap.add_argument("seed", nargs="?", type=int, default=1)
    ap.add_argument("--threads", default=None)
    ap.add_argument("--target-sec", type=float, default=1.0)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--clock-ratio", default="")
    ap.add_argument("--out")
    a = ap.parse_args()
    D = params(a.design)["D"]
    if a.mode == "xcheck":
        th = [int(x) for x in a.threads.split(",")] if a.threads else [0, D]
        sys.exit(0 if xcheck(a.design, a.cycles, a.seed, a.clock_ratio, th) else 1)
    th = [int(x) for x in a.threads.split(",")] if a.threads else [0, D]
    for r in bench(a.design, th, a.target_sec, a.reps, a.clock_ratio):
        print(f"{r['design']} LAT={r['lat']} [{r['ratios'] or 'all 1'}] {r['kind']:18s} threads={r['threads']}: "
              f"{r['cycles_per_sec']:>12,.0f} cycles/s  ({r['speedup_vs_verilator1']:.2f}x)")
        if a.out:
            with open(a.out, "a") as f:
                f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
