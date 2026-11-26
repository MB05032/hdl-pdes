#!/usr/bin/env python3
"""Same-step samplers: which units sample, on a derived clock, values that other units'
flops produce earlier in the same time step.

Verilator runs a time step as levels: primary clocks change (level -1), flops on them
update (level 0), flops on clocks derived from those (dividers) update one iteration
later (level 1), and so on. A flop on a clock of level L samples the *new* values of
flops of levels <= L. If such a source is in another partition, the receiver's
partition cannot update that flop in its edge eval(): it evaluates again after the
source's messages for the step arrive (a loopback or clock-input phase, tools/gsplit.py
_channels). Every derived clock of the receiving partition that interacts with it then
moves to that later eval too. So each (receiver, source) pair below is a placement
constraint: co-locate them, or make the receiver's partition pay one more eval() per
edge of the receiver's clock (its whole input and trigger logic, not just the flop).

Classic case: clock-domain-crossing synchronizers (alert receivers, life-cycle
handshakes) on a divided clock reading main-clock flops of another IP.

The analysis needs no partition: unit-level summaries (gsplit's per-bit support and
per-clock sampled ports, _ckdata) over the elaborated hierarchy, once per design.

usage: tools/cdcmap.py <design> [--spec FILE]   (spec: report crossings of that split)
"""
import argparse
import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import costs  # noqa: E402
import gsplit  # noqa: E402
import ipart  # noqa: E402


class Ana(gsplit.Split):
    """gsplit's module-level support analyses over the elaborated hierarchy."""

    def __init__(self, H):     # noqa: no Split setup: only the per-module analyses
        self.post = {"modules": H}
        self._memo, self._minfo, self._amemo, self._nmemo = {}, {}, {}, {}
        self._ckmemo, self._lmemo, self._cdmemo = {}, {}, {}


class UnitGraph:
    def __init__(self, design, items):
        self.tree = costs.Tree(design)
        self.H = self.tree.H
        self.items = items
        self.ports, self.glue = ipart.graph(self.tree, items)
        self.ana = Ana(self.H)
        self.drv = {}                       # net -> ("u", item, port, i) / ("g", idx, port)
        for it, con in self.ports.items():
            dirs = self.H[self.tree.mod[it]]["ports"]
            for pn, v in con.items():
                if dirs.get(pn, {}).get("direction") == "output":
                    for i, n in enumerate(v):
                        if n is not None:
                            self.drv[n] = ("u", it, pn, i)
        for gi, (Q, c, con) in enumerate(self.glue):
            for pn, d in c.get("port_directions", {}).items():
                if d == "output":
                    for i, n in enumerate(con.get(pn, [])):
                        if n is not None:
                            self.drv[n] = ("g", gi, pn)
        self._lv, self._src = {}, {}

    def _uitems(self, it, pn, i, ck):
        t = self.tree.mod[it]
        b = self.H[t]["ports"][pn]["bits"]
        if i >= len(b) or not isinstance(b[i], int):
            return set()
        return self.ana._netsup(t, b[i], ck)

    def _inets(self, it, name):
        pn, _, k = name.partition("#")
        v = self.ports[it].get(pn, [])
        return [v[int(k)]] if k and int(k) < len(v) else (v if not k else [])

    def level(self, n, _depth=0):
        """Level at which net n changes in a time step: -1 for a primary clock (and its
        gated copies), L + dl for something dl iterations after a clock of level L."""
        if n is None:
            return None
        if n in self._lv:
            return self._lv[n]
        self._lv[n] = None                  # (loops: none expected on clock paths)
        d = self.drv.get(n)
        lv = None
        if d is None:
            lv = -1                         # a design input: primary clock / data
        elif d[0] == "u":
            _, it, pn, i = d
            for x in self._uitems(it, pn, i, 2):
                if x[0] == "in":
                    for m in self._inets(it, x[1]):
                        q = self.level(m, _depth + 1)
                        lv = q if lv is None or (q is not None and q > lv) else lv
                elif x[0] == "clk":
                    for m in self._inets(it, x[1])[:1]:
                        q = self.level(m, _depth + 1)
                        if q is not None:
                            lv = max(lv, q + x[3]) if lv is not None else q + x[3]
        else:
            Q, c, con = self.glue[d[1]]
            t = c["type"]
            if t in Ana.EDGE or t in Ana.ASYNC:
                q = self.level((con.get("CLK") or [None])[0], _depth + 1)
                lv = None if q is None else q + 1
            elif t not in gsplit.SEQ_TYPES:
                for pn, dd in c.get("port_directions", {}).items():
                    if dd == "input":
                        for m in con.get(pn, []):
                            q = self.level(m, _depth + 1)
                            lv = q if lv is None or (q is not None and q > lv) else lv
        self._lv[n] = lv
        return lv

    def sources(self, n):
        """{(source item or glue cell, level)}: flops whose outputs reach net n through
        combinational logic (glue and units' combinational paths)."""
        if n is None:
            return frozenset()
        if n in self._src:
            return self._src[n]
        self._src[n] = frozenset()
        d = self.drv.get(n)
        out = set()
        if d is not None and d[0] == "u":
            _, it, pn, i = d
            for x in self._uitems(it, pn, i, 1):
                if x[0] == "in":
                    for m in self._inets(it, x[1]):
                        out |= self.sources(m)
                elif x[0] == "clk":
                    for m in self._inets(it, x[1])[:1]:
                        q = self.level(m)
                        if q is not None:
                            out.add((it, q + x[3]))     # updates dl iterations after its clock
        elif d is not None:
            Q, c, con = self.glue[d[1]]
            t = c["type"]
            if t in Ana.EDGE or t in Ana.ASYNC:
                q = self.level((con.get("CLK") or [None])[0])
                if q is not None:
                    out.add((Q, q + 1))
            elif t not in gsplit.SEQ_TYPES:
                for pn, dd in c.get("port_directions", {}).items():
                    if dd == "input":
                        for m in con.get(pn, []):
                            out |= self.sources(m)
        self._src[n] = frozenset(out)
        return self._src[n]

    def clock_levels(self):
        """{unit: {clock port: level}}: the level of each clock port's net (-1: a
        primary clock or a gated copy; >= 0: derived from flops)."""
        out = {}
        for it in self.items:
            if it not in self.ports:
                continue
            t = self.tree.mod[it]
            lv = {}
            for q in self.ana._ckports(t):
                n = self.ports[it].get(q, [])
                if n and n[0] is not None:
                    L = self.level(n[0])
                    if L is not None:
                        lv[q] = L
            out[it] = lv
        return out

    def clock_sources(self):
        """Units whose outputs drive other units' clock ports (through glue and buffers):
        the clock generators (a clock manager, an AST). A partitioner keeps them with
        their consumers: making one a receiver would put its clocks behind a re-eval."""
        out = set()
        for it in self.items:
            if it not in self.ports:
                continue
            for q in self.ana._ckports(self.tree.mod[it]):
                stk, seen = [n for n in self.ports[it].get(q, []) if n is not None], set()
                while stk:
                    n = stk.pop()
                    if n in seen:
                        continue
                    seen.add(n)
                    d = self.drv.get(n)
                    if d is None:
                        continue
                    if d[0] == "u":
                        if d[1] != it:
                            out.add(d[1])
                    else:
                        Q, c, con = self.glue[d[1]]
                        if c["type"] not in gsplit.SEQ_TYPES:
                            stk += [m for pn, dd in c.get("port_directions", {}).items() if dd == "input"
                                    for m in con.get(pn, []) if m is not None]
        return out

    def receivers(self):
        """[(receiver item, clock port, clock level, {source item: level})]: flops of the
        receiver on a derived clock (level >= 0) that sample new values of other units'
        flops (level <= the clock's level)."""
        res = []
        for it in self.items:
            if it not in self.ports:
                continue
            t = self.tree.mod[it]
            cd = self.ana._ckdata(t)
            for q, data in cd.items():
                cn = self._inets(it, q)
                L = self.level(cn[0]) if cn else None
                if L is None or L < 0:
                    continue
                src = {}
                for dp in data:
                    for n in self.ports[it].get(dp, []):
                        for s, lv in self.sources(n):
                            if s != it and lv <= L:
                                src[s] = min(src.get(s, lv), lv)
                if src:
                    res.append((it, q, L, src))
        return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("design")
    ap.add_argument("--spec", help="JSON {units: {path: partition}}: units and the split to check")
    ap.add_argument("--json", help="write the receivers as JSON")
    a = ap.parse_args()
    spec = json.load(open(a.spec))["units"] if a.spec else None
    tree = costs.Tree(a.design)
    if spec:
        items = sorted(spec)
    else:
        own = costs.PROVIDERS["static"](tree)
        items = ipart.frontier(tree, costs.subtree(tree, own), own, 4, 4.0)
    g = UnitGraph(a.design, items)
    rec = g.receivers()
    short = lambda P: P.split(".")[-1]  # noqa: E731
    print(f"{a.design}: {len(items)} units, {len(rec)} same-step samplers on derived clocks")
    for it, q, L, src in sorted(rec, key=lambda r: (r[0], r[1])):
        line = f"  {short(it)}.{q} (clock level {L}) samples new values of " + \
            ", ".join(f"{short(s)}@{lv}" for s, lv in sorted(src.items()))
        if spec:
            p = spec.get(it)
            x = sorted({short(s) for s in src if s in spec and spec[s] != p})
            line += f"  [p{p}" + (f": crosses from {', '.join(x)}]" if x else ": local]")
        print(line)
    if spec:
        need = collections.defaultdict(set)
        for it, q, L, src in rec:
            if any(s in spec and spec[s] != spec.get(it) for s in src):
                need[spec.get(it)].add(L)
        for p in sorted(need):
            print(f"  p{p}: re-evaluates after other partitions' level {sorted(need[p])} updates "
                  f"(one extra eval per edge of those clocks)")
    if a.json:
        open(a.json, "w").write(json.dumps([[it, q, L, src] for it, q, L, src in rec]))


if __name__ == "__main__":
    main()
