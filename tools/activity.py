#!/usr/bin/env python3
"""Port activity of a design's unit instances, from one monolithic Verilator run.

The partitioning cost model (tools/autopart.py) needs to know which combinational paths
between units actually change: a crossbar <-> device ready path that toggles every few
cycles costs an extra eval of whole partitions each time, an idle one costs nothing.
This builds the monolithic model with VCD tracing down to the unit instances (their
ports and own signals, not their children), streams the trace through a FIFO into this
script during a few windows of the benchmark run, and records per unit port the fraction
of primary-clock cycles in which its value changes.

Result: build/gsplit/<design>/activity.json  {instance path: {port: fraction}}

usage: tools/activity.py <design> --units SPEC [--windows 20000,50000,80000] [--len 3000]
"""
import argparse
import collections
import json
import os
import re
import subprocess
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import verilator_ref as vr  # noqa: E402


def build(design, depth):
    d = os.path.join(vr.BUILD, f"{design}_trace{depth}{vr.vtag()}")
    exe = os.path.join(d, f"V{design}")
    srcs = vr.sources(design)
    if os.path.exists(exe) and all(os.path.getmtime(exe) > os.path.getmtime(s) for s in srcs):
        return exe
    os.makedirs(d, exist_ok=True)
    tb = vr.testbench(design)

    def patch(tb, old, new):
        if tb.count(old) != 1:        # (a silent miss would trace nothing: every port idle)
            sys.exit(f"tools/activity.py: {old.strip()!r} occurs {tb.count(old)} times in the testbench of "
                     "tools/verilator_ref.py, expected once; adapt the patches to it")
        return tb.replace(old, new)
    # trace into the file named by $HDLPDES_VCD during cycle windows from $HDLPDES_WIN
    # ("start:len,start:len"): dump after every eval at time t
    tb = patch(tb, '#include "verilated.h"',
               '#include "verilated.h"\n#include "verilated_vcd_c.h"\n#include <vector>\n#include <utility>')
    tb = patch(tb, f'  V{design} top{{&ctx}};',
               f'  ctx.traceEverOn(true);\n  V{design} top{{&ctx}};\n'
               '  VerilatedVcdC* tfp = new VerilatedVcdC; top.trace(tfp, 99); tfp->open(getenv("HDLPDES_VCD"));\n'
               '  std::vector<std::pair<uint64_t, uint64_t>> win;\n'
               '  { const char* w = getenv("HDLPDES_WIN"); while (w && *w) { char* e; uint64_t a = strtoull(w, &e, 10);'
               ' uint64_t n = strtoull(e + 1, &e, 10); win.push_back({a, a + n}); w = *e ? e + 1 : e; } }\n'
               '  auto inwin = [&](uint64_t c) { for (auto& p : win) if (c >= p.first && c < p.second) return true; return false; };')
    # dump after the final eval of each time step
    tb = patch(tb, '    top.eval();\n  }\n',
               '    top.eval();\n    if (inwin((t / r[0]) >> 1)) tfp->dump(t);\n  }\n  tfp->close();\n')
    tbf = os.path.join(d, "tb.cpp")
    open(tbf, "w").write(tb)
    cmd = [vr.VERILATOR, "--cc", "--exe", "--build", "-j", "4", "-O3", "--x-assign", "fast",
           "--x-initial", "fast", "--noassert", "-Wno-fatal", "-Wno-lint", "-Wno-style",
           "--trace", "--trace-depth", str(depth), "--trace-max-width", "65536", "--trace-max-array", "65536",
           "--top-module", design, "--Mdir", d, "-CFLAGS", "-O2 -march=native"]
    cmd += [f"+define+{x}" for x in vr.defines(design)]
    r = subprocess.run(cmd + srcs + [tbf], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"traced verilator build failed:\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}")
    return exe


def count(fifo, units, half):
    """Parse the VCD: per (unit, signal), the number of distinct cycles with a change
    (time / half: one primary cycle spans 2 * r0 time units)."""
    scopes, ids = [], collections.defaultdict(list)     # id -> [(unit, name)]
    last = {}
    cyc = collections.Counter()
    seen = {}
    t = 0
    ncyc = set()
    with open(fifo) as f:
        for ln in f:
            ln = ln.strip()
            if ln.startswith("$scope"):
                scopes.append(ln.split()[2])
            elif ln.startswith("$upscope"):
                scopes.pop()
            elif ln.startswith("$var"):
                p = ln.split()
                path = ".".join(scopes[1:])        # drop TOP
                # unit instance paths are relative to the design top (TOP.<design>.)
                rel = path.split(".", 1)[1] if "." in path else ""
                if rel in units:
                    ids[p[3]].append((rel, p[4]))
            elif ln.startswith("#"):
                t = int(ln[1:])
                ncyc.add(t // half)
            elif ids:
                ln = ln.rstrip()
                if not ln or ln[0] == "$":
                    continue
                if ln[0] in "bBrR":
                    v, i = ln[1:].split()
                else:
                    v, i = ln[0], ln[1:]
                if i not in ids:
                    continue
                c = t // half
                old = last.get(i)
                last[i] = v
                if old is None or old == v or seen.get(i) == c:
                    continue           # initial value, no change, or already counted
                seen[i] = c
                for key in ids[i]:
                    cyc[key] += 1
    return cyc, len(ncyc), {k for v in ids.values() for k in v}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("design")
    ap.add_argument("--units", required=True)
    ap.add_argument("--windows", default="20000,50000,80000")
    ap.add_argument("--len", type=int, default=3000)
    ap.add_argument("--ratios", default="")
    a = ap.parse_args()
    units = set(json.load(open(a.units))["units"])
    depth = max(P.count(".") for P in units) + 3      # TOP, design, path components
    exe = build(a.design, depth)
    win = ",".join(f"{w}:{a.len}" for w in a.windows.split(","))
    total = max(int(w) for w in a.windows.split(",")) + a.len + 10
    ratios = vr.ratio_args(a.design, a.ratios)
    half = 2 * int(ratios[0]) if ratios else 2
    with tempfile.TemporaryDirectory() as td:
        fifo = os.path.join(td, "vcd")
        os.mkfifo(fifo)
        res = {}
        th = threading.Thread(target=lambda: res.update(r=count(fifo, units, half)))
        th.start()
        env = dict(os.environ, HDLPDES_VCD=fifo, HDLPDES_WIN=win)
        subprocess.run([exe, str(total), "1", "-"] + ratios, env=env, check=True, capture_output=True)
        th.join()
    cyc, n, sigs = res["r"]
    out = collections.defaultdict(dict)
    for (u, nm) in sigs:
        pn = re.sub(r"\[.*$", "", nm)
        out[u][pn] = max(out[u].get(pn, 0.0), cyc[(u, nm)] / max(1, n))
    # keep ports only
    tree_ports = None
    try:
        import costs
        tree = costs.Tree(a.design)
        tree_ports = {u: set(tree.H[tree.mod[u]]["ports"]) for u in units if u in tree.mod}
    except Exception:
        pass
    if tree_ports:
        out = {u: {p: v for p, v in d.items() if p in tree_ports.get(u, ())} for u, d in out.items()}
    dst = os.path.join("build", "gsplit", a.design, "activity.json")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    open(dst, "w").write(json.dumps({"cycles": n, "windows": win, "ports": out}, indent=0))
    print(f"{a.design}: {n} traced cycles, {sum(len(v) for v in out.values())} unit ports -> {dst}")
    top = sorted(((v, u, p) for u, d in out.items() for p, v in d.items()), reverse=True)[:25]
    for v, u, p in top:
        print(f"  {v:6.3f}  {u.split('.')[-1]}.{p}")


if __name__ == "__main__":
    main()
