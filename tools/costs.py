#!/usr/bin/env python3
"""Cost providers for instance-level partitioning (tools/ipart.py).

A provider estimates the simulation cost of every module instance's own logic (its
child instances excluded), per simulated primary clock cycle, in arbitrary units.
Providers are deliberately interchangeable: none is assumed to be right, and each is
judged by how well it predicts measured partition costs (tools/gsplit.py profile).

  static  structure only: yosys word-level cells weighted by type and width
  vprof   monolithic Verilator built with --prof-cfuncs, gprof samples per Verilog
          source line, mapped to the enclosing module; an instance gets its module's
          time divided by the module's instance count (Verilator inlines, so per-
          instance activity is not visible)
  fb      profile-guided: vprof (fb-static: static) rescaled per instance by measured
          partition costs from `tools/gsplit.py profile` runs (see feedback_costs)
  (new providers: add a function to PROVIDERS)

usage: tools/costs.py <design> [--cost static|vprof] [--top N]
"""
import argparse
import bisect
import collections
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gsplit  # noqa: E402
import verilator_ref as vr  # noqa: E402

TYPE_COST = {"$mul": 4, "$div": 24, "$mod": 24, "$divfloor": 24, "$modfloor": 24, "$pmux": 2, "$bmux": 2,
             "$shl": 2, "$shr": 2, "$sshl": 2, "$sshr": 2, "$shift": 2, "$shiftx": 2, "$mem_v2": 3}


class Tree:
    """The design's instance tree (from tools/gsplit.py elaborate)."""

    def __init__(self, design):
        self.design = design
        self.hj, self.H = gsplit.elaborate(design)
        self.mod = {"": design}          # path -> module
        self.kids = collections.defaultdict(list)
        stack = [("", design)]
        while stack:
            P, m = stack.pop()
            for cn, c in self.H[m]["cells"].items():
                if c["type"] in self.H:
                    Q = f"{P}.{cn}" if P else cn
                    self.mod[Q] = c["type"]
                    self.kids[P].append(Q)
                    stack.append((Q, c["type"]))

    def source_module(self, m):
        """Verilog module name of a (possibly derived) yosys module."""
        a = self.H[m].get("attributes", {})
        return (a.get("hdlname") or m).split(" ")[-1].lstrip("\\")


def cell_cost(c):
    return TYPE_COST.get(c["type"], 1) * (1 + max([len(v) for v in c["connections"].values()] + [1]) // 32)


def static_costs(tree):
    memo = {}

    def local(m):
        if m not in memo:
            memo[m] = float(sum(cell_cost(c) for c in tree.H[m]["cells"].values() if c["type"] not in tree.H))
        return memo[m]
    return {P: local(m) for P, m in tree.mod.items()}


def vprof_costs(tree, cycles=200000):
    """Seconds per million cycles of each instance's own logic, from gprof."""
    design = tree.design
    d = os.path.join(vr.BUILD, f"{design}_prof{vr.vtag()}")
    exe = os.path.join(d, f"V{design}")
    out = os.path.join(d, f"profcfunc_{cycles}.txt")
    srcs = vr.sources(design)
    if not gsplit.fresh(out, srcs):
        os.makedirs(d, exist_ok=True)
        tb = os.path.join(d, "tb.cpp")
        open(tb, "w").write(vr.testbench(design))
        gsplit.sh([vr.VERILATOR, "--cc", "--exe", "--build", "-j", "4", "-O3", "--x-assign", "fast",
                   "--x-initial", "fast", "--noassert", "-Wno-fatal", "-Wno-lint", "-Wno-style",
                   "--top-module", design, "--Mdir", d, "-CFLAGS", "-O2 -march=native -pg", "-LDFLAGS", "-pg",
                   "--prof-cfuncs"] + [f"+define+{x}" for x in vr.defines(design)] + srcs + [tb])
        gmon = os.path.join(d, "gmon.out")
        if os.path.exists(gmon):
            os.remove(gmon)
        subprocess.run([exe, str(cycles), "1", "-"] + vr.ratio_args(design, ""), cwd=d, check=True,
                       capture_output=True)
        g = subprocess.run(["gprof", exe, gmon], capture_output=True, text=True, check=True).stdout
        gp = os.path.join(d, "gprof.txt")
        open(gp, "w").write(g)
        prof = os.path.join(os.path.dirname(shutil.which(vr.VERILATOR) or ""), "verilator_profcfunc")
        r = subprocess.run([prof, gp], capture_output=True, text=True, check=True).stdout
        open(out, "w").write(r)
    # source line -> module
    starts = {}
    for f in srcs:
        base = os.path.splitext(os.path.basename(f))[0]
        lines, names = [], []
        for i, ln in enumerate(open(f, errors="replace"), 1):
            m = re.match(r"\s*module\s+([A-Za-z_][A-Za-z0-9_$]*)", ln)
            if m:
                lines.append(i)
                names.append(m.group(1))
        starts[base] = (lines, names)
    per_mod, common, total = collections.Counter(), 0.0, 0.0
    for ln in open(out):
        t = ln.split()
        if len(t) < 7 or not re.match(r"^\d+\.\d+$", t[0]):
            continue
        try:
            selfs = float(t[2])
        except ValueError:
            continue
        kind = t[-2]
        if kind == "VBlock":
            f, _, line = t[-1].rpartition(":")
            if f in starts and line.isdigit():
                lines, names = starts[f]
                i = bisect.bisect_right(lines, int(line)) - 1
                if i >= 0:
                    per_mod[names[i]] += selfs
                    total += selfs
        elif kind == "VCommon":
            common += selfs
    # time common to the model (eval loops) is spread in proportion
    scale = (total + common) / total if total else 1.0
    count = collections.Counter(tree.source_module(m) for m in tree.mod.values())
    norm = 1e6 / cycles
    return {P: per_mod.get(tree.source_module(m), 0.0) * scale / count[tree.source_module(m)] * norm
            for P, m in tree.mod.items()}


def feedback_costs(tree, base="vprof"):
    """Profile-guided: a base provider's costs, rescaled by measured partition costs.
    Every `tools/gsplit.py profile` run of an instance partition records, per partition,
    its units and its measured eval cost (TSC cycles per simulated cycle). For each
    record and partition, the instances under its units get the factor measured /
    predicted (the base cost of the units); an instance seen in several records gets
    the geometric mean. Costs are then in TSC cycles per simulated cycle. This captures
    what the base cannot see: Verilator's actual code for the instance, and the extra
    evaluations a partition's boundary causes (combinational phases, input changes)."""
    import math
    own = PROVIDERS[base](tree)
    tot = subtree(tree, own)
    f = os.path.join(gsplit.BUILD, tree.design, "feedback.jsonl")
    logf = collections.defaultdict(list)
    recs = [json.loads(ln) for ln in open(f)] if os.path.exists(f) else []
    for r in recs:
        if r.get("threads", 1) < 2:
            continue      # one thread: models evict each other's cache lines; not representative
        pred = collections.Counter()
        for P, p in r["units"].items():
            pred[p] += tot.get(P, 0.0)
        for P, p in r["units"].items():
            if P in tree.mod and pred[p] > 0:
                logf[P].append(math.log(r["tsc"][p] / pred[p]))
    if not logf:
        sys.exit(f"no multi-thread profile records in {f}: run tools/gsplit.py profile ... --threads 4")
    gm = math.exp(sum(sum(v) / len(v) for v in logf.values()) / len(logf))
    # factor per instance: from its nearest recorded ancestor (or itself), else the mean
    fac = {}
    for P in tree.mod:
        q, x = P, None
        while True:
            if q in logf:
                x = math.exp(sum(logf[q]) / len(logf[q]))
                break
            if not q:
                break
            q = q.rpartition(".")[0]
        if x is None:
            # descendants recorded (a coarser instance now): cost-weighted mean of theirs
            ds = [(tot[d], math.exp(sum(v) / len(v))) for d, v in logf.items() if d.startswith(P + ".")]
            x = sum(w * y for w, y in ds) / sum(w for w, _ in ds) if ds and sum(w for w, _ in ds) else gm
        fac[P] = x
    return {P: own[P] * fac[P] for P in tree.mod}


PROVIDERS = {"static": static_costs, "vprof": vprof_costs, "fb": feedback_costs,
             "fb-static": lambda tree: feedback_costs(tree, "static")}


def instance_costs(design, provider, tree=None):
    tree = tree or Tree(design)
    return tree, PROVIDERS[provider](tree)


def subtree(tree, own):
    tot = {}
    for P in sorted(tree.mod, key=lambda x: -x.count(".") if x else 1):
        tot[P] = own.get(P, 0.0) + sum(tot[q] for q in tree.kids[P])
    return tot


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("design")
    ap.add_argument("--cost", default="static", choices=sorted(PROVIDERS))
    ap.add_argument("--top", type=int, default=30)
    a = ap.parse_args()
    tree, own = instance_costs(a.design, a.cost)
    tot = subtree(tree, own)
    T = tot[""] or 1
    print(f"{a.design}: {a.cost} cost, total {T:,.2f}")
    for P in sorted(tot, key=lambda x: -tot[x])[:a.top]:
        print(f"  {100 * tot[P] / T:5.1f}% (own {100 * own[P] / T:4.1f}%)  {P or '(top)'} [{tree.mod[P]}]")


if __name__ == "__main__":
    main()
