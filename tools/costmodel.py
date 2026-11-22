#!/usr/bin/env python3
"""Partition cost models, fitted to and judged against measurements from tools/costdata.py.

PROVISIONAL: these models are fitted to single-clock designs (Rocket). They are not to
be settled until validated on a design partitioned at clock-domain boundaries.

A model predicts, per partition p of a candidate partition, its eval time per simulated
cycle (busy_p, TSC cycles) and its runtime overhead (ovh_p: publishing and applying
messages, stepping). The run's time per cycle is then about max_p (busy_p + ovh_p). The
models differ in what makes busy_p non-additive:

  vprof        a * V_p       V_p: sum of Verilator gprof cost of p's instances (additive)
  +evals       V_p * (a + b * (E_p - 2))     E_p: evals per cycle (here: measured; a full
                                              model predicts it from boundary activity)
  +code        a * V_p + b * max(0, code_p - L2)   compiled code beyond the private L2
  +evals+code  both
  types        per-module-type costs learned from the measurements (least squares,
               non-negative), unseen types priced by vprof

Judged by leave-one-run-out cross validation: per-partition error of busy_p, and the
rank correlation between predicted and measured time per cycle across runs (what a
partitioner needs to tell a better partition from a worse one). With --test, models
fitted on one design predict another (e.g. 4 tiles -> 8 tiles).

usage: tools/costmodel.py results/cost/rocket_s4.jsonl [--test results/cost/rocket_s8.jsonl]
"""
import argparse
import collections
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import costs  # noqa: E402

L2 = 256 * 1024
_vp = {}


def vprof_tot(design):
    if design not in _vp:
        tree = costs.Tree(design)
        _vp[design] = (tree, costs.subtree(tree, costs.vprof_costs(tree)))
    return _vp[design]


def load(path):
    recs = [json.loads(ln) for ln in open(path)]
    out = []
    for r in recs:
        if r["k"] < 2:
            continue          # one partition: not a partitioned run (its cost is the monolith's)
        tree, tot = vprof_tot(r["design"])
        V = collections.Counter()
        types = collections.defaultdict(collections.Counter)
        for P, p in r["units"].items():
            V[p] += tot.get(P, 0.0)
            types[p][tree.source_module(r["unit_module"][P])] += 1
        r["V"] = [V[p] for p in range(r["k"])]
        r["types"] = [types[p] for p in range(r["k"])]
        out.append(r)
    return out


def feats(r, p, model):
    q = r["parts"][p]
    V = r["V"][p]
    E = q["evals_per_cycle"] - 2.0
    code = max(0.0, (q["code_bytes"] or 0) - L2) / 1024.0
    return {"vprof": [V], "+evals": [V, V * E], "+code": [V, code], "+evals+code": [V, V * E, code]}[model]


def nnls(A, y, iters=3000):
    """Non-negative least squares by projected gradient (small problems)."""
    A, y = np.asarray(A, float), np.asarray(y, float)
    s = np.linalg.norm(A, axis=0)
    s[s == 0] = 1
    An = A / s
    x = np.clip(np.linalg.lstsq(An, y, rcond=None)[0], 0, None)
    L = np.linalg.norm(An, 2) ** 2 or 1
    for _ in range(iters):
        x = np.clip(x - An.T @ (An @ x - y) / L, 0, None)
    return x / s


class Linear:
    def __init__(self, model):
        self.model = model

    def fit(self, recs):
        A, y = [], []
        for r in recs:
            for p in range(r["k"]):
                A.append(feats(r, p, self.model))
                y.append(r["parts"][p]["tsc_per_cycle"])
        self.w = nnls(A, y)
        return self

    def busy(self, r, p):
        return float(np.dot(self.w, feats(r, p, self.model)))


class Types:
    """busy_p = sum over p's instances of a learned cost per module type; a type seen in
    too few runs is priced as a * vprof (a fitted on the rest)."""
    def fit(self, recs):
        cnt = collections.Counter(t for r in recs for p in range(r["k"]) for t in r["types"][p])
        self.T = sorted(t for t, c in cnt.items() if c >= 3)
        ix = {t: i for i, t in enumerate(self.T)}
        self.ix = ix
        A, y = [], []
        for r in recs:
            for p in range(r["k"]):
                row = [0.0] * (len(self.T) + 1)
                for t, c in r["types"][p].items():
                    if t in ix:
                        row[ix[t]] += c
                row[-1] = self._rest_v(r, p)
                A.append(row)
                y.append(r["parts"][p]["tsc_per_cycle"])
        self.w = nnls(A, y)
        return self

    def _rest_v(self, r, p):
        tree, tot = vprof_tot(r["design"])
        return sum(tot.get(P, 0.0) for P, q in r["units"].items()
                   if q == p and tree.source_module(r["unit_module"][P]) not in self.ix)

    def busy(self, r, p):
        b = self.w[-1] * self._rest_v(r, p)
        for t, c in r["types"][p].items():
            if t in self.ix:
                b += self.w[self.ix[t]] * c
        return b


def overhead_fit(recs):
    A, y = [], []
    for r in recs:
        for p, q in enumerate(r["parts"]):
            if q["idle"] is None:
                continue
            A.append([1.0, q["bits_in"] / 1000, q["bits_out"] / 1000])
            y.append(r["wall_tsc"] - q["tsc_per_cycle"] - q["idle"])
    return nnls(A, y)


def overhead(w, q):
    return float(np.dot(w, [1.0, q["bits_in"] / 1000, q["bits_out"] / 1000]))


def spearman(a, b):
    ra = np.argsort(np.argsort(a))
    rb = np.argsort(np.argsort(b))
    return float(np.corrcoef(ra, rb)[0, 1]) if len(a) > 2 else float("nan")


MODELS = {"vprof": lambda: Linear("vprof"), "+evals": lambda: Linear("+evals"),
          "+code": lambda: Linear("+code"), "+evals+code": lambda: Linear("+evals+code"), "types": Types}


def judge(name, train, test, cv):
    errs, pw, mw, slack = [], [], [], []
    for i, r in enumerate(test):
        tr = [x for j, x in enumerate(train) if not (cv and j == i)]
        m = MODELS[name]().fit(tr)
        ow = overhead_fit(tr)
        pred = []
        for p, q in enumerate(r["parts"]):
            b = m.busy(r, p)
            errs.append(abs(b - q["tsc_per_cycle"]) / q["tsc_per_cycle"])
            pred.append(b + overhead(ow, q))
        pw.append(max(pred))
        mw.append(r["wall_tsc"])
    pw, mw = np.array(pw), np.array(mw)
    ratio = mw / pw
    return {"model": name, "busy_mape": 100 * float(np.mean(errs)), "busy_p90": 100 * float(np.percentile(errs, 90)),
            "wall_mape": 100 * float(np.mean(np.abs(pw - mw) / mw)), "wall_rank": spearman(pw, mw),
            "wall_ratio": float(np.mean(ratio))}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("train")
    ap.add_argument("--test")
    a = ap.parse_args()
    train = load(a.train)
    test = load(a.test) if a.test else train
    print(f"{len(train)} training runs ({sum(r['k'] for r in train)} partitions)"
          + (f", {len(test)} test runs from {a.test}" if a.test else ", leave-one-run-out"))
    w = overhead_fit(train)
    print(f"runtime overhead per partition ~ {w[0]:,.0f} + {w[1]:,.0f}/kbit in + {w[2]:,.0f}/kbit out TSC per cycle")
    print(f"{'model':14s} {'busy err':>9s} {'p90':>6s} {'wall err':>9s} {'rank rho':>9s}")
    for name in MODELS:
        j = judge(name, train, test, cv=not a.test)
        print(f"{name:14s} {j['busy_mape']:8.1f}% {j['busy_p90']:5.0f}% {j['wall_mape']:8.1f}% {j['wall_rank']:9.2f}")


if __name__ == "__main__":
    main()
