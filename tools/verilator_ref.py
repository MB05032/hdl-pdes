#!/usr/bin/env python3
"""Verilator reference for the RTL benchmarks: correctness cross-check and speed baseline.

Builds a Verilator model of a design's Verilog with a C++ testbench that applies the
exact hdlpdes stimulus (same per-bit hash, clock phases and reset), then either dumps
primary outputs before every rising edge (for comparison with `hdlpdes --po-dump`) or
times a long run. Verilator's own multithreading (--threads N) gives a parallel RTL
reference point.

usage:
  tools/verilator_ref.py xcheck <design> [cycles] [seed]
  tools/verilator_ref.py bench  <design> [--threads 1,4] [--target-sec S] [--reps N] [--out FILE]
<design> is a benchmark name with designs/netlists/<design>_rtl.net present.
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "build", "hdlpdes")
NL = os.path.join(ROOT, "designs", "netlists")
PICO = os.path.join(ROOT, "designs", "third_party", "picorv32", "picorv32.v")
RTL = os.path.join(ROOT, "designs", "rtl")
SOURCES = {
    "picorv32_rand": [f"{RTL}/picorv32_rand.v", PICO],
    "picorv32_mc4": [f"{RTL}/picorv32_mc4.v", f"{RTL}/picorv32_rand.v", PICO],
    "systolic8": [f"{RTL}/systolic8.v", f"{RTL}/systolic_array.v"],
    "systolic16": [f"{RTL}/systolic16.v", f"{RTL}/systolic_array.v"],
}
BUILD = os.path.join(ROOT, "build", "verilator")


def ports(design):
    """(inputs, outputs, clock, reset) from the word-level netlist; ports in order."""
    path = os.path.join(NL, design + "_rtl.net")
    widths, ins, outs, names = {}, [], [], {}
    clock = reset = None
    for line in open(path):
        t = line.split()
        if not t:
            continue
        if t[0] == "width":
            widths[int(t[1])] = int(t[2])
        elif t[0] == "input":
            n, nm = int(t[1]), t[2].split("[")[0]
            names[n] = nm
            if ins and ins[-1][0] == nm:
                ins[-1][1] += widths.get(n, 1)
            else:
                ins.append([nm, widths.get(n, 1)])
        elif t[0] == "output":
            w = 0
            for c in t[3:]:
                p = c.split(":")
                w += int(p[2]) if len(p) == 3 else widths.get(int(p[0]), 1)
            outs.append([t[1], w])
        elif t[0] == "clock":
            clock = names[int(t[1])]
        elif t[0] == "reset":
            reset = (names[int(t[1])], int(t[2]))
    return ins, outs, clock, reset


def testbench(design):
    ins, outs, clock, reset = ports(design)
    L = ['#include <chrono>', '#include <cstdio>', '#include <cstdlib>', '#include <cstdint>',
         f'#include "V{design}.h"', '#include "verilated.h"',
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
         'int main(int argc, char** argv) {',
         '  uint64_t cycles = strtoull(argv[1], 0, 10); seed = strtoull(argv[2], 0, 10);',
         '  FILE* po = argc > 3 ? fopen(argv[3], "w") : nullptr;',
         '  VerilatedContext ctx;',
         f'  V{design} top{{&ctx}};',
         '  auto t0 = std::chrono::steady_clock::now();',
         '  for (uint64_t c = 0; c < cycles; c++) {']
    base = 0
    for nm, w in ins:
        if nm == clock:
            L.append(f'    top.{nm} = 0;')
        elif reset and nm == reset[0]:
            L.append(f'    top.{nm} = c < 4 ? {reset[1]} : {1 - reset[1]};')
        elif w <= 64:
            L.append(f'    top.{nm} = bits({base}, {w}, c);')
        else:
            for k in range(0, w, 32):
                L.append(f'    top.{nm}[{k // 32}] = (uint32_t)bits({base + k}, {min(32, w - k)}, c);')
        base += w
    L.append('    top.eval();')
    L.append('    if (po) {')
    L.append('      fprintf(po, "%llu ", (unsigned long long)c);')
    for nm, w in outs:
        if w <= 64:
            L.append(f'      for (int b = 0; b < {w}; b++) fputc(\'0\' + (int)(((uint64_t)top.{nm} >> b) & 1), po);')
        else:
            L.append(f'      for (int b = 0; b < {w}; b++) fputc(\'0\' + (int)((top.{nm}[b / 32] >> (b % 32)) & 1), po);')
    L.append('      fputc(\'\\n\', po);')
    L.append('    }')
    L.append(f'    top.{clock} = 1; top.eval();')
    L += ['  }',
          '  double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();',
          '  printf("{\\"cycles\\": %llu, \\"wall_sec\\": %.6f}\\n", (unsigned long long)cycles, s);',
          '  if (po) fclose(po);',
          '  top.final(); return 0; }']
    return "\n".join(L) + "\n"


def build(design, threads):
    d = os.path.join(BUILD, f"{design}_t{threads}")
    exe = os.path.join(d, f"V{design}")
    srcs = SOURCES.get(design, [f"{RTL}/{design}.v"])
    if os.path.exists(exe) and all(os.path.getmtime(exe) > os.path.getmtime(s) for s in srcs):
        return exe
    os.makedirs(d, exist_ok=True)
    tb = os.path.join(d, "tb.cpp")
    open(tb, "w").write(testbench(design))
    cmd = ["verilator", "--cc", "--exe", "--build", "-j", "4", "-O3", "--x-assign", "fast",
           "--x-initial", "fast", "--noassert", "-Wno-fatal", "-Wno-lint", "-Wno-style",
           "--top-module", design, "--Mdir", d, "-CFLAGS", "-O2 -march=native"]
    if threads > 1:
        cmd += ["--threads", str(threads)]
    subprocess.run(cmd + srcs + [tb], check=True, capture_output=True)
    return exe


def run(exe, cycles, seed=1, po=None):
    args = [exe, str(cycles), str(seed)] + ([po] if po else [])
    out = subprocess.run(args, check=True, capture_output=True, text=True).stdout
    return json.loads(out.strip().splitlines()[-1])


def xcheck(design, cycles, seed):
    exe = build(design, 1)
    with tempfile.TemporaryDirectory() as td:
        pv, ph = os.path.join(td, "v.po"), os.path.join(td, "h.po")
        run(exe, cycles, seed, pv)
        subprocess.run([BIN, "sim", os.path.join(NL, design + "_rtl.net"), "--cycles", str(cycles),
                        "--seed", str(seed), "--po-dump", ph], check=True, capture_output=True)
        a, b = open(pv).read().splitlines(), open(ph).read().splitlines()
    bad = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
    ok = not bad and len(a) == len(b)
    print(f"{design}: verilator vs hdlpdes RTL, {min(len(a), len(b))} cycles: "
          f"{'MATCH' if ok else f'{len(bad)} mismatching cycles, first {bad[:3]}'}")
    return ok


def bench(design, threads, target, reps):
    res = []
    probe = run(build(design, 1), 2000)
    cycles = max(2000, int(target * 2000 / max(probe["wall_sec"], 1e-6)))
    for t in threads:
        exe = build(design, t)
        walls = [run(exe, cycles)["wall_sec"] for _ in range(reps)]
        res.append({"design": design, "threads": t, "cycles": cycles, "wall": statistics.median(walls),
                    "walls": walls, "cycles_per_sec": cycles / statistics.median(walls)})
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["xcheck", "bench"])
    ap.add_argument("design")
    ap.add_argument("cycles", nargs="?", type=int, default=2000)
    ap.add_argument("seed", nargs="?", type=int, default=1)
    ap.add_argument("--threads", default="1,4")
    ap.add_argument("--target-sec", type=float, default=0.5)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--out")
    a = ap.parse_args()
    if a.mode == "xcheck":
        sys.exit(0 if xcheck(a.design, a.cycles, a.seed) else 1)
    rows = bench(a.design, [int(x) for x in a.threads.split(",")], a.target_sec, a.reps)
    for r in rows:
        print(f"{r['design']}: verilator --threads {r['threads']}: {r['cycles_per_sec']:,.0f} cycles/s")
        if a.out:
            with open(a.out, "a") as f:
                f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
