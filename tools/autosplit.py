#!/usr/bin/env python3
"""Automatic partitioning: from a design and a workload to a split, without design knowledge.

  1. units    The instance tree is cut into units: from the top down, an instance above --limit of the
              design's cost is opened as long as its own logic is a small part of it. Logic that has no
              instances to open, and hundreds of tiny instances, are cut as a graph of what holds state.
  2. trace    Every unit becomes a partition of its own (one compile, tools/gsplit.py), and the workload runs
              once. Sampled windows record every eval of every unit: its cost, the functions it ran and the
              boundary values that changed. Others count how often every signal changes: with that, the logic of
              the units (of a second trace) and of all splits is cut into functions by activity (tools/regroup.py),
              so that a gated model pays for idle logic hardly anything, wherever it is placed.
  3. search   For any assignment of units to partitions, tools/autosplit.cpp replays the conservative runtime
              on that trace: which boundary ports still cross, the phases they get, what each partition
              evaluates when, what it waits for. Simulated annealing over such replays finds the assignment
              with the least time per cycle. Nothing is compiled for it.
  4. check    The best candidates are compiled as real splits, compared with monolithic Verilator and measured.
              The time that each partition spent in evals corrects the costs of the units in it, and the search
              runs again. In the end the best split is also tried with whole instances where the search put all of
              their units together, and without the change gate where that hardly helps.

Designs of many dies are cut die by die (--dies A,B,...), so that no analysis, no build and no run is larger than one die:

  dies        Every die is one partition, and a run records what the dies send each other (tools/boundary.py). --apart: this is done by one
              program for each die, which run connected; otherwise by one program, compared with monolithic Verilator.
  1. to 4.    Each kind of die is cut by itself while the others are played from that recording. Dies with the same model are cut once.
  connect     All dies at once, each in the program that was built for it alone, connected by shared memory, and by TCP between computers
              (--hosts). Or join: all partitions of all dies in one program, compared with monolithic Verilator.

usage (how it works, what it was measured on and where it ends: docs/PARTITIONING.md):
  tools/autosplit.py units|build DESIGN ...            (compute-heavy)
  tools/autosplit.py trace DESIGN --window 150000:400000   (needs a quiet machine)
  tools/autosplit.py search DESIGN --parts 4 ...       (compute-heavy)
  tools/autosplit.py compile DESIGN ...                (compute-heavy)
  tools/autosplit.py measure DESIGN ...                (needs a quiet machine)
  tools/autosplit.py polish DESIGN ...                 variants of the best split (compiles, then needs a quiet machine)
  tools/autosplit.py scale DESIGN --shapes 1x8,2x4 --link 10 ...   what other computers would bring, by the replay
                                                       (--dies A,B,...: each of these instances on a machine of its own)
  tools/autosplit.py check DESIGN ...                  the best split against monolithic Verilator
  tools/autosplit.py run DESIGN --window A:B           all of it, with several rounds of search, compile and measure
  tools/autosplit.py run DESIGN --dies A,B+C,... [--apart] [--hosts H1,H2,...]   the same die by die, then connect. --parts is for one die
  tools/autosplit.py dies|connect|join DESIGN --dies A,B+C,...   its steps (and any step above for one of the dies: --die NAME)
  tools/autosplit.py calibrate                         fits the machine constants to all splits measured so far
"""
import argparse
import bisect
import collections
import contextlib
import functools
import glob
import gzip
import hashlib
import heapq
import itertools
import json
import math
import os
import pickle
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["HDLPDES_NBAGATE"] = "1"              # all builds are change-gated (gsplit reads this when it is loaded)
import connect  # noqa: E402
import costs  # noqa: E402
import gsplit  # noqa: E402
from gsplit import write_if_changed  # noqa: E402
import verilator_ref as vr  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "build", "auto")
CLOCK = 25                                       # TSC cycles: reading the clock around a timed function
Z = 64                                           # phase (0, 0); phase (l, d) = 64 * (l + 1) + d (autosplit.cpp)
MACHINE = os.path.join(OUT, "machine.json")      # machine constants of the replay (calibrate)
FITTED = ("lat", "msg", "word", "app", "appw", "step", "pi")


PLAYED = -1000                                   # (autosplit.cpp has the same)
DIE = None                                       # the die that is cut now, if it is done die by die (see cmd_dies)


def enc(ph):
    return 64 * (ph[0] + 1) + min(ph[1], 63)


def live(sp):
    """Number of partitions of a split that are simulated: the first ones. Those behind them are other dies, played from a recording."""
    return sp.k - len(sp.played)


def ran(cmd, **kw):
    """Runs a command to its end; one that fails (a runtime that stands still, say) ends this program with what it said."""
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode:
        sys.exit(f"{cmd[0]} failed ({r.returncode}):\n{r.stdout[-1000:]}{r.stderr[-4000:]}")
    return r


def out_dir(design):
    d = os.path.join(OUT, design + vr.vtag())   # (each Verilator version: its own costs, its own splits)
    os.makedirs(d, exist_ok=True)
    return d


def title(a):
    return f"{a.design} {DIE['name']}" if DIE else a.design


def named(f):
    "The name of a file of this run: of what belongs to one die, its name comes first."
    return DIE["name"] + "_" + f if DIE else f


# ------------------------------------------------------------------------------ units
def agglomerate(on, w, cap):
    """Nodes of weight w in groups of at most `cap`: those that share most signals (on: signal -> nodes) for their size come
    together first. Returns the group of every node."""
    w = list(w)
    adj = [collections.Counter() for _ in w]
    for ns in on.values():
        if 1 < len(ns) <= 8:                     # (not clocks, resets and the like)
            for a in ns:
                for b in ns:
                    if a != b:
                        adj[a][b] += 1.0 / (len(ns) - 1)
    up = list(range(len(w)))

    def find(a):
        while up[a] != a:
            up[a] = a = up[up[a]]
        return a
    eps = cap / 1000

    def score(a, b):
        return adj[a][b] / (max(w[a], w[b]) + eps)
    heap = [(-score(a, b), a, b) for a in range(len(w)) for b in adj[a] if a < b]
    heapq.heapify(heap)
    while heap:
        s, a, b = heapq.heappop(heap)
        if up[a] != a or up[b] != b or w[a] + w[b] > cap or -score(a, b) != s:
            continue                             # (merged since, or no longer this close)
        if len(adj[a]) < len(adj[b]):
            a, b = b, a
        up[b] = a
        w[a] += w[b]
        for c, x in adj[b].items():
            del adj[c][b]
            if c != a:
                adj[a][c] += x
                adj[c][a] += x
        adj[b].clear()
        for c in adj[a]:
            if w[a] + w[c] <= cap:
                heapq.heappush(heap, (-score(a, c), a, c))
    return [find(i) for i in range(len(w))]


def state_graph(tree, P):
    """P's own logic as a graph of what holds state: (cells, costs, nets, logic). A node is a flip-flop, a memory (with the cost of
    the combinational logic that it samples; logic that several of them sample counts in equal parts) or a child instance (cost
    0). Nodes without a cell are P's input ports and the logic behind its output ports: they keep together what they
    connect. A net (driver, readers as a bit mask, bits): bits of a node that these nodes read, through combinational logic.
    logic {nodes as a bit mask: cost of the combinational logic that feeds just these}."""
    H, M = tree.H, tree.H[tree.mod[P]]
    names, cost, node, comb = [], [], {}, []
    for cn, c in sorted(M["cells"].items()):
        if c["type"] in H or c["type"] in gsplit.SEQ_TYPES:
            node[cn] = len(names)
            names.append(cn)
            cost.append(0.0 if c["type"] in H else float(costs.cell_cost(c)))
        else:
            comb.append(cn)
    drives, readers = collections.defaultdict(list), collections.defaultdict(set)
    for cn, c in M["cells"].items():
        d = {pn: q["direction"] for pn, q in H[c["type"]]["ports"].items()} if c["type"] in H else c["port_directions"]
        for pn, v in c["connections"].items():
            for x in v:
                if isinstance(x, int):
                    if d[pn] == "output":
                        drives[cn].append(x)
                    else:
                        readers[x].add(cn)
    ports = collections.defaultdict(list)        # driver without a cell: an input port (the design's own inputs are free)
    pos = set()
    for pn, q in sorted(M["ports"].items()):
        bs = [x for x in q["bits"] if isinstance(x, int)]
        if q["direction"] == "output":
            pos.update(bs)
        elif P:
            ports[pn] = bs
    reach = {}                                   # combinational cell -> the nodes that follow it
    for root in comb:
        todo = [root]
        while todo:
            cn = todo[-1]
            if cn not in reach:
                reach[cn] = 0                    # (a loop of cells: cut here)
                todo += [r for x in drives[cn] for r in readers[x] if r not in node and r not in reach]
                continue
            todo.pop()
            if reach[cn]:
                continue
            m = 0
            for x in drives[cn]:
                for r in readers[x]:
                    m |= 1 << node[r] if r in node else reach[r]
            if not pos.isdisjoint(drives[cn]):   # an output is made here
                m |= 1 << len(names)
                names.append(None)
                cost.append(0.0)
            reach[cn] = m
    logic = collections.Counter()
    for cn in comb:
        logic[reach[cn]] += costs.cell_cost(M["cells"][cn])
        to = bits(reach[cn])
        for i in to:
            cost[i] += costs.cell_cost(M["cells"][cn]) / len(to)
    nets = collections.Counter()
    for cn, xs in list(ports.items()) + [(cn, drives[cn]) for cn in node]:
        if cn in ports:
            i = len(names)
            names.append(None)
            cost.append(0.0)
        else:
            i = node[cn]
        for x in xs:
            m = 0
            for r in readers[x]:
                m |= 1 << node[r] if r in node else reach[r]
            if m & ~(1 << i):
                nets[(i, m & ~(1 << i))] += 1
    return names, cost, [(i, m, n) for (i, m), n in nets.items()], logic


def copied(logic, unit):
    """Cost of the copies of combinational logic if the nodes that it feeds are in these units: every unit computes itself what it
    reads of it (gsplit.replicate)."""
    return sum(c * (len({unit[i] for i in bits(m)}) - 1) for m, c in logic.items() if m)


def spread(tree, P, static):
    """What opening P costs: the copies of its own logic (see above) if every child is a unit of its own, relative to P (static
    costs of the instances with all below them)."""
    cells, _, _, logic = state_graph(tree, P)
    M = tree.H[tree.mod[P]]["cells"]
    return copied(logic, [cn if cn and M[cn]["type"] in tree.H else bool(cn) for cn in cells]) / max(1.0, static[P])


def nested_parts(cost, nets, n, most=200):
    """Nodes in n parts of about the same cost, few bits between them: recursive bisection (METIS), so that the parts nest and
    neighbouring parts add up to larger ones that are as good. Returns the part of every node."""
    adj, heavy = [collections.Counter() for _ in cost], [None] * len(cost)
    for i, m, w in nets:
        to = bits(m)
        j = max(to, key=lambda j: cost[j])
        if heavy[i] is None or cost[j] > cost[heavy[i]]:
            heavy[i] = j
        if len(to) <= most:                      # (resets, enables and the like are cut anyway)
            for j in to:                         # a net with many readers is cut once, not once per reader
                adj[i][j] += w * min(1.0, 2.0 / len(to))
                adj[j][i] += w * min(1.0, 2.0 / len(to))
    # a pipeline register can be cut before or after with the same bits: always after it is less messages than now and then.
    # So a node that costs little next to the heaviest one that reads it goes with that one, if nothing else ties it more
    up, w = list(range(len(cost))), list(cost)

    def find(i):
        while up[i] != i:
            up[i] = i = up[up[i]]
        return i
    for i in sorted(range(len(cost)), key=lambda i: cost[i]):
        j = heavy[i]
        if j is not None and cost[i] <= 0.25 * cost[j] and adj[i][j] >= 0.99 * max(adj[i].values(), default=0.0):
            a, b = find(i), find(j)
            if a != b and w[a] + w[b] <= 0.25 * sum(cost) / n:
                up[a] = b
                w[b] += w[a]
    no = {r: k for k, r in enumerate(sorted({find(i) for i in up}))}
    if len(no) <= n:
        return [no[find(i)] for i in up]
    G, W = [collections.Counter() for _ in no], [0.0] * len(no)
    for i, a in enumerate(adj):
        k = no[find(i)]
        W[k] += cost[i]
        for j, x in a.items():
            if no[find(j)] != k:
                G[k][no[find(j)]] += x
    with tempfile.TemporaryDirectory() as td:
        f, u = os.path.join(td, "g"), 1e6 / (sum(cost) or 1.0)
        with open(f, "w") as o:
            o.write(f"{len(W)} {sum(map(len, G)) // 2} 011\n")
            for c, a in zip(W, G):
                o.write(f"{round(c * u)} " + " ".join(f"{j + 1} {max(1, round(100 * x))}" for j, x in sorted(a.items())) + "\n")
        gsplit.sh(["gpmetis", "-ptype=rb", "-ufactor=60", "-ncuts=20", "-niter=20", "-seed=1", f, str(n)])
        part = [int(x) for x in open(f"{f}.part.{n}").read().split()]
    return [part[no[find(i)]] for i in range(len(cost))]


def cut(cost, nets, n):
    """Nodes in about n parts with few bits between them."""
    if shutil.which("gpmetis"):
        return nested_parts(cost, nets, n)
    cap = 1.2 * sum(cost) / n                    # without METIS: greedily; groups that nothing connects are filled up in order
    group, size = agglomerate({k: {i, *bits(m)} for k, (i, m, _) in enumerate(nets)}, cost, cap), collections.Counter()
    for i, g in enumerate(group):
        size[g] += cost[i]
    part, k, x = {}, -1, math.inf
    for g in group:
        if g not in part:
            if x + size[g] > cap:
                k, x = k + 1, 0.0
            part[g] = k
            x += size[g]
    return [part[g] for g in group]


def pieces(cost, cap, parts):
    """How many units of about `cap`: beyond one per partition a multiple of that, since regular logic falls into regular
    pieces then, the same number for every partition."""
    n = math.ceil(cost / cap)
    return parts * round(n / parts) if n > parts else n


def flat_units(tree, P, cost, cap, parts):
    """P's own logic (`cost` in total) in units of about `cap`: the flip-flops of each, as names of cells in the flattened
    design. The combinational logic goes with the flip-flops it feeds, a memory with the logic that reads it. No units if
    the copies of logic that several of them need would cost more than all of it."""
    cells, w, nets, logic = state_graph(tree, P)
    M = tree.H[tree.mod[P]]["cells"]
    seq = [i for i, cn in enumerate(cells) if cn is not None and M[cn]["type"] not in tree.H and M[cn]["type"] != "$mem_v2"]
    n = min(pieces(cost, cap, parts), len(seq))
    if n < 2:
        return []
    part, out = cut(w, nets, n), collections.defaultdict(list)
    if copied(logic, part) > sum(w):
        return []
    for i in seq:
        out[part[i]].append((P + "." if P else "") + cells[i])
    return sorted(out.values())


def clusters(tree, P, qs, tot, cap, parts):
    """The instances qs, children of P, in groups that cost about `cap` each: those that exchange most, directly or through P's
    own logic, are together."""
    cells, _, nets, _ = state_graph(tree, P)
    pre, want = P + "." if P else "", set(qs)
    w = [tot[pre + cn] if cn is not None and pre + cn in want else 0.0 for cn in cells]
    n = min(pieces(sum(w), cap, parts), len(qs))
    if n < 2:
        return [qs]
    out = collections.defaultdict(list)
    for cn, p in zip(cells, cut(w, nets, n)):
        if cn is not None and pre + cn in want:
            out[p].append(pre + cn)
    return list(out.values())


def inside(P, roots):
    return any(f"{P}.".startswith(f"{r}.") for r in roots)


def frontier(tree, own, limit, parts, thin=0.15, most=100, opened=(), roots=None, closed=(), no=()):
    """The units: {instance: number of its unit}. Starting from the top, an instance that costs more than `limit` of the
    design (or is one of `opened`) is opened if its own logic is a small part of it (logic of an opened instance is
    compiled as flattened glue, which is slower than the source) and so are the copies of that logic that its children need
    (see `spread`). If it is clearly more than one of `parts` equal partitions, it is opened unless the copies cost more
    than itself. Opening can leave hundreds of tiny instances. If there are more than `most` units, the tiny ones of one
    parent form units of about half the limit, or join its largest one if they are tiny together. roots: only these instances
    (one die), which are the design then. Of them, those in `closed` are not opened, and those in `no` are left out."""
    tot = costs.subtree(tree, own)
    if roots is not None:
        tot[""] = sum(tot[P] for P in roots)
    T = tot[""] or 1.0
    static = costs.subtree(tree, costs.static_costs(tree))
    items, stack, more = [], list(tree.kids.get("", []) if roots is None else roots), {}

    def opens(P):
        if P in closed:
            return False
        if P in opened or tot[P] <= limit * T:
            return P in opened
        large, m = tot[P] > 1.3 / parts * T, tree.mod[P]
        if not large and own.get(P, 0.0) > thin * tot[P]:
            return False
        if m not in more:
            more[m] = spread(tree, P, static)
        return more[m] <= (1.0 if large else thin)
    while stack:
        P = stack.pop()
        kids = [Q for Q in tree.kids.get(P, []) if Q not in no]
        if kids and opens(P):
            stack += kids
        else:
            items.append(P)
    items.sort()
    up = {q: (ancestors(tree, q) or [""])[-1] for q in items}
    for floor in (0, 1e-4, 2e-4, 5e-4, 1e-3, 2e-3, 3e-3, 5e-3, 1e-2):
        unit, tiny, top = {}, collections.defaultdict(list), {}
        for q in items:
            if tot[q] < floor * T:
                tiny[up[q]].append(q)
            else:
                unit[q] = q
                if tot[q] > tot.get(top.get(up[q]), -1.0):
                    top[up[q]] = q
        for P, qs in tiny.items():
            for g in clusters(tree, P, qs, tot, 0.5 * limit * T, parts):
                to = top[P] if P in top and sum(tot[q] for q in g) < floor * T else g[0]
                unit.update((q, to) for q in g)
        if len(set(unit.values())) <= most:
            break
    no = {u: i for i, u in enumerate(sorted(set(unit.values())))}
    return {q: no[unit[q]] for q in items}, tot


def flat_parts(tree, own, tot, items, limit, parts, roots=None):
    """Logic without instances to divide: that of an opened instance, if it is more than `limit` of the design, and that of
    an instance that costs clearly more than one of `parts` equal partitions but has no children to open. Returns
    ({flip-flop: number of its unit}, the instances of the second kind)."""
    T, glue, leaves = tot[""] or 1.0, {}, []
    n = max(items.values(), default=-1) + 1
    size = collections.Counter(items.values())
    for P in sorted({""} | {Q for q in items for Q in ancestors(tree, q)} | set(items)):
        if roots is not None and not inside(P, roots):
            continue
        if P in items:
            if tree.kids.get(P) or size[items[P]] > 1 or tot[P] <= 1.3 / parts * T:
                continue
        elif own.get(P, 0.0) <= limit * T:
            continue
        g = flat_units(tree, P, own[P], limit * T, parts)
        if len(g) > 1:
            glue.update((cn, n + i) for i, cns in enumerate(g) for cn in cns)
            n += len(g)
            if P in items:
                leaves.append(P)
    return glue, leaves


def lad(X, y, w=None, floor=20.0):
    """Least absolute deviations: the coefficients c with the smallest sum of w * |y - X c|."""
    w = np.ones(len(y)) if w is None else np.asarray(w, float)
    v = w
    for _ in range(40):
        M = X * v[:, None]
        c = np.linalg.solve(M.T @ X + 1e-9 * np.eye(X.shape[1]), M.T @ y)
        v = w / np.maximum(np.abs(y - X @ c), floor)
    return c


def coldness(far, par):
    """How far the work of a partition is on the way from warm to cold caches, if cold ones would cost it `far` per cycle on top
    (autosplit.cpp has the same)."""
    return par["cold"] + (par["cold1"] - par["cold"]) * far ** 2 / (far ** 2 + par["big"] ** 2)


def in_split(z, par, parts=4):
    """Work of the units, in TSC cycles per clock cycle, if `parts` equal partitions share it. z: with warm caches (real part)
    and with cold ones (imaginary part)."""
    far = np.imag(z) - np.real(z)
    return np.real(z) + coldness(far.sum() / parts, par) * far


def static_load(tree, own, sp):
    """Static cost of every unit: its instances, and its share of the flattened logic (by the number of flip-flops)."""
    tot, st = costs.subtree(tree, own), np.zeros(sp.k)
    for P, u in sp.unit_part.items():
        st[u] += tot.get(P, 0.0) if u < live(sp) else 0.0
    path = {cn: (ancestors(tree, gsplit.cell_path(cn) + ".") or [""])[-1] for cn in sp.glue_seq}
    n = collections.Counter(path.values())
    for cn, u in sp.glue_seq.items():
        st[u] += own.get(path[cn], 0.0) / n[path[cn]] if u < live(sp) else 0.0
    return st


def measured_costs(tree, own, sp, A, parts):
    """The static costs of all instances, scaled so that every unit of a traced split has the cost it had in the run. (Not if most
    of that can be copies of the logic of an opened instance: such units count with the mean factor of the others.)"""
    cost = in_split(A["cost"], machine(), parts)
    st = static_load(tree, own, sp)
    static = costs.subtree(tree, own)
    below = collections.defaultdict(set)         # units with a part of this instance
    for P, u in sp.unit_part.items():
        for Q in ancestors(tree, P):
            below[Q].add(u)
    bad = set().union(*(us for Q, us in below.items() if len(us) > 1 and spread(tree, Q, static) > 1.0))
    good = [u for u in range(live(sp)) if u not in bad] or list(range(live(sp)))
    mean = float(cost[good].sum()) / max(1e-9, st[good].sum())
    f = {P: mean if u in bad else cost[u] / st[u] if st[u] else 0.0 for P, u in sp.unit_part.items()}
    new, stack = {}, [("", mean)]                # (logic of opened instances: the mean factor)
    while stack:
        P, x = stack.pop()
        x = f.get(P, x)
        new[P] = own[P] * x
        stack += [(q, x) for q in tree.kids.get(P, [])]
    return new


def ancestors(tree, P):
    """Instances above P, outermost first (a path may also contain generate-block names, which are no instances)."""
    parts = P.split(".")
    return [Q for Q in (".".join(parts[:i]) for i in range(1, len(parts))) if Q in tree.mod]


# ------------------------------------------------------------------------------ analysed splits
KEEP = ("design", "mode", "trace", "k", "cls", "mods", "chans", "pin", "clocks", "dom", "reset", "width", "unit_part", "unit_of",
        "glue_seq", "glue_name", "expand_all", "duplicated", "dir", "skipfall", "gated", "comb_through", "notes", "nclasses", "exe", "G",
        "cells", "nets", "pname", "early", "exact_resets", "laxreset", "built_in", "played", "play")


class Light:
    """What the later steps need of an analysed and built gsplit.Split (the netlist is left out)."""

    def __init__(self, sp):
        for a in KEEP:
            if hasattr(sp, a):
                setattr(self, a, getattr(sp, a))
        self.gate = {}                           # what tools/nbagate.py says about its functions
        for mn in set(sp.cls.values()):
            f = os.path.join(sp.dir, f"obj_{mn}", f"V{mn}__gate.json")
            if os.path.exists(f):
                self.gate[mn] = json.load(open(f))


class Together(Exception):
    """Partitions of a spec that cannot be simulated apart. groups: [[partition]]."""

    def __init__(self, text, groups):
        super().__init__(text)
        self.groups = groups


class LateReset(SystemExit):
    """A split is not exact, and does not follow the resets from other partitions as other signals (see gsplit.py, 6.)."""
    CODE = 3                                     # (exit code of the program)


def analyse(design, spec, trace):
    # (what an earlier analysis has found out: that of the units, and for those of a die, that of all dies)
    units = os.path.join(gsplit.BUILD, design, f"{named('units')}_inst{vr.vtag()}_gated_trace") if not trace else DIE and DIE["dir"]
    try:
        sp = gsplit.Split(design, "inst:" + spec, trace=trace, seed=units)
        if sp.comb_through:
            back = {p: q for q, p in sp.unit_of.items()}
            raise Together(f"combinational cycle between partitions {sp.comb_through[0][2][1]}", [[back[p] for p in c] for c in sp.comb_cycles])
        bad = sp.conflicts()
    except gsplit.Unsupported as e:
        bad = [e]
    if bad:
        raise Together(f"{bad[0]}", [g for e in bad for g in e.groups])
    return sp


def together(spec, groups):
    """A spec in which the partitions of each group are one: (spec, function: partition -> the one it is in now)."""
    to = {}

    def find(q):
        while to.get(q, q) != q:
            q = to[q]
        return q
    for g in groups:
        qs = sorted({find(q) for q in g})
        for q in qs:
            to[q] = qs[0]
    return dict(spec, **{k: {u: find(q) for u, q in spec[k].items()} for k in ("units", "glue", "expand") if k in spec}), find


def analysed(design, spec, trace=False, program=True):
    """The built split of a spec file, from its cache if nothing it depends on has changed. If the runtime cannot run it:
    None, but Together is raised if it is the unit-level split. program=False: it is only analysed (.exe can be None)."""
    name = os.path.basename(spec).replace(".json", "")
    pk = os.path.join(os.path.dirname(spec), f"{name}{'_trace' if trace else ''}{vr.vtag()}.pkl")
    deps = [spec, gsplit.__file__, gsplit.rtlil.__file__, gsplit.cut.__file__, gsplit.boundary.__file__, costs.__file__] + gsplit.GATESRC + vr.inputs(design) + \
        ([os.path.join(DIE["dir"], "crossing.json")] if DIE else [])
    if gsplit.fresh(pk, deps):
        try:
            sp = pickle.load(open(pk, "rb"))
            if sp is None or (not program or sp.exe and os.path.exists(sp.exe)) and gsplit.fresh(pk, sp.built_in) and (not trace or vars(sp.G).get("version") == Graph.version):
                return sp
        except (AttributeError, pickle.UnpicklingError, EOFError):
            pass                                 # written by another version of this file
    try:
        sp = analyse(design, spec, trace)
    except Together as e:
        if trace:
            raise
        print(f"{design} {name}: cannot run, {e}", flush=True)
        pickle.dump(None, open(pk, "wb"))
        return None
    sp.exe = sp.build(program)
    if trace:
        sp.G = Graph(sp)
    li = Light(sp)
    pickle.dump(li, open(pk, "wb"), protocol=5)
    return li


BITWISE = {"$and", "$or", "$xor", "$xnor", "$not", "$pos", "$mux", "$pmux", "$bwmux", "$tribuf", "$_NOT_", "$_AND_", "$_OR_", "$_XOR_", "$_MUX_"}


def cones(mods, name, memo, most=300):
    """What the combinational logic of a module follows: ({output port: [mask per bit]}, {mask: weight of the cells}). Masks: bit 0
    the module's own state, bit i + 1 its i-th input port."""
    if name in memo:
        return memo[name]
    m = mods[name]
    inp = [pn for pn, q in m["ports"].items() if q["direction"] != "output"]
    val = collections.defaultdict(int)           # net bit -> mask
    for i, pn in enumerate(inp):
        for x in m["ports"][pn]["bits"]:
            val[x] |= 2 << i
    for x in ("0", "1", "x", "z"):
        val[x] = 0
    comb = []                                    # (kind, inputs, outputs, weight or the submodule's cones)
    for c in m["cells"].values():
        t, con, d = c["type"], c["connections"], c.get("port_directions", {})
        if t in mods:
            sub_in = [pn for pn, q in mods[t]["ports"].items() if q["direction"] != "output"]
            sout, sw = cones(mods, t, memo, most)
            comb.append(("sub", [con.get(pn, []) for pn in sub_in], [(x, k) for pn, ks in sout.items() for x, k in zip(con.get(pn, []), ks)], sw))
            continue
        w = max([len(v) for v in con.values()] + [1])
        w = costs.TYPE_COST.get(t, 1) * (1 + w // 32)
        if t in gsplit.SEQ_TYPES and not t.startswith("$dlatch"):
            for pn, v in con.items():
                if d.get(pn) == "output":
                    for x in v:
                        val[x] |= 1
            if t == "$mem_v2" and "1" not in c["parameters"].get("RD_CLK_ENABLE", ""):   # asynchronous reads
                comb.append(("word", [con["RD_ADDR"]], con["RD_DATA"], w))
            continue
        ins = [v for pn, v in con.items() if d.get(pn) == "input"]
        outs = [x for pn, v in con.items() if d.get(pn) == "output" for x in v]
        if t in BITWISE:
            n = len(outs)
            comb.append(("bit", [v for v in ins if len(v) == n and n > 1], outs, w, [x for v in ins if len(v) != n or n == 1 for x in v]))
        else:
            comb.append(("word", ins, outs, w))
    for _ in range(40):                          # masks only grow: until nothing changes (cells are in no particular order)
        ch = False
        for c in comb:
            if c[0] == "bit":
                a = 0
                for x in c[4]:
                    a |= val[x]
                for i, y in enumerate(c[2]):
                    b = a
                    for v in c[1]:
                        b |= val[v[i]]
                    if b & ~val[y]:
                        val[y] |= b
                        ch = True
            elif c[0] == "word":
                a = 0
                for v in c[1]:
                    for x in v:
                        a |= val[x]
                for y in c[2]:
                    if a & ~val[y]:
                        val[y] |= a
                        ch = True
            else:
                pm = [0] * len(c[1])
                for i, v in enumerate(c[1]):
                    for x in v:
                        pm[i] |= val[x]
                tr = {}
                for y, k in c[2]:
                    if k not in tr:
                        a, q = k & 1, k >> 1
                        for i in bits(q):
                            a |= pm[i]
                        tr[k] = a
                    if tr[k] & ~val[y]:
                        val[y] |= tr[k]
                        ch = True
        if not ch:
            break
    W = collections.Counter()
    for c in comb:
        if c[0] == "sub":
            pm = [0] * len(c[1])
            for i, v in enumerate(c[1]):
                for x in v:
                    pm[i] |= val[x]
            for k, w in c[3].items():
                a = k & 1
                for i in bits(k >> 1):
                    a |= pm[i]
                W[a] += w
        else:
            a = 0
            for v in c[1]:
                for x in v:
                    a |= val[x]
            for x in (c[4] if c[0] == "bit" else ()):
                a |= val[x]
            W[a] += c[3]
    if len(W) > most:                            # the lightest ones: added to the heaviest that follows as much of the same
        v = W.most_common()
        W = collections.Counter(dict(v[:most]))
        top = v[:64]
        for k, w in v[most:]:
            W[max(top, key=lambda q: (bin(q[0] & k).count("1") - bin(q[0] ^ k).count("1"), q[1]))[0]] += w
    memo[name] = {pn: [val[x] for x in q["bits"]] for pn, q in m["ports"].items() if q["direction"] == "output"}, dict(W)
    return memo[name]


class Graph:
    """The boundary ports of a unit-level split: phases, dependencies, readers (from tools/gsplit.py's analysis)."""
    version = 2

    def __init__(self, sp):
        self.version = Graph.version
        self.nodes = sorted(sp.port_deps)
        self.ix = {n: i for i, n in enumerate(self.nodes)}
        at = {n: sum(1 << (2 * c + (0 if e else 1)) for c, e in ev if c >= 0) for n, ev in sp.port_events.items()}
        self.src, self.base, self.words, self.mask, self.uph = [], [], [], [], []
        self.deps, self.readers = [], []
        for a, pn in self.nodes:
            comb, ck = sp.port_deps[(a, pn)]
            b = sp.port_base[(a, pn)]
            lv = [b[0][0]] if b else []
            lv += [sp.port_phase[d][0] + dl for d, dl in ck.items()]
            self.src.append(a)
            self.base.append(enc((max(lv), 0)) if lv else -1)
            self.words.append((sp.width[(a, pn)] + 63) // 64)
            self.mask.append(at[(a, pn)])
            self.uph.append(enc(sp.port_phase[(a, pn)]))
            self.deps.append(sorted(self.ix[d] for d in comb if d in self.ix))
            self.readers.append([])
        for (a, b2), ports in sorted(sp.reads.items()):
            for pn in ports:
                self.readers[self.ix[(a, pn)]].append(b2)
        # ... and whether the port clocks something in that reader (such ports have channels of their own)
        ck = {(self.ix[tuple(r[4])], p) for p in range(sp.k) for r in sp.pin[p] if r[0] == "bnd" and r[1] in sp._ckports(sp.mods[p])}
        self.rdck = [[int((x, u) in ck) for u in us] for x, us in enumerate(self.readers)]
        self.order = sorted(range(len(self.nodes)), key=lambda i: (self.uph[i], i))
        # evals clocked by a boundary clock: per unit and phase, the clock ports and what the clocked logic samples
        self.ck, self.levels, self.latch, self.latchpairs = [], {}, [], []
        self.vis, self.nofall = [], []
        for p in range(sp.k):
            if p in sp.played:
                self.levels[p] = []
                self.vis.append(0)
                self.nofall.append(0)
                continue
            sched = sp._schedule(p)
            self.levels[p] = [P for P, _, _ in sched]
            eck = {ci: (sp.chans[ci]["phase"][0] + lo, 0) for ci, (lo, hi) in sp.ckin[p].items()}
            for P in sorted({q for q in eck.values() if q > (0, 0)}):
                cks = [ci for ci, q in eck.items() if q == P]
                need = {ci for ci in sp._ck_need(p, cks) if sp.chans[ci]["phase"] < P}
                m = 0
                for ci in cks:
                    for pn in sp.chans[ci]["ports"]:
                        m |= self.mask[self.ix[(sp.chans[ci]["src"], pn)]]
                self.ck.append((p, enc(P), m, sorted({self.ix[(sp.chans[ci]["src"], pn)] for ci in need
                                                      for pn in sp.chans[ci]["ports"]}),
                                {self.ix[(sp.chans[ci]["src"], pn)] for ci in cks for pn in sp.chans[ci]["ports"]}))
            ckp = {(sp.chans[ci]["src"], pn) for ci in eck for pn in sp.chans[ci]["ports"]}
            self.latch += sorted((self.ix[n], p) for n in sp.latchpin[p] if n not in ckp and (p, n) not in sp.latchlate and self.mask[self.ix[n]])
            self.latchpairs += sorted((p, self.ix[a], self.ix[b]) for a, b in sp.latchpairs[p] if b[0] != p)
            v = 0
            for r in sp.pin[p]:
                if r[0] == "clock":
                    v |= 3 << (2 * sp.clocks.index(r[4]))
                elif r[0] == "pi":
                    v |= 3 << (2 * sp.dom[r[4]])
                elif r[0] == "reset":
                    v |= 3
            for ci, ch in enumerate(sp.chans):
                if ch["src"] == p:
                    v |= sp._evmask([ci])[0]
            self.vis.append(v)
            self.nofall.append(int(sp.skipfall.get(p) is None))
        # per unit and boundary input: the weight of the combinational logic that follows it, and the share of that which does
        # not follow the unit's own state too (logic that follows both is evaluated after the clock edge in any case)
        self.cone, memo = {}, {}
        mods = sp.post["modules"]
        for p in range(sp.k):
            inp = [pn for pn, q in mods[sp.mods[p]]["ports"].items() if q["direction"] != "output"]
            W = cones(mods, sp.mods[p], memo)[1]
            tot, only = [0.0] * len(inp), [0.0] * len(inp)
            for k, w in W.items():
                for i in bits(k >> 1):
                    tot[i] += w
                    if not k & 1:
                        only[i] += w
            of = dict(zip(inp, zip(tot, only)))
            for r in sp.pin[p]:
                if r[0] in ("bnd", "early"):
                    a, b = self.cone.get((self.ix[tuple(r[4])], p), (0.0, 0.0))
                    w, o = of[r[1]]
                    self.cone[(self.ix[tuple(r[4])], p)] = (a + w, b + o)
        # per unit: channels in and out, words out (for the calibration of the runtime's own cost)
        self.nin = [sum(ch["dst"] == p for ch in sp.chans) for p in range(sp.k)]
        self.nout = [sum(ch["src"] == p for ch in sp.chans) for p in range(sp.k)]
        self.wout = [sum((ch["bits"] + 63) // 64 for ch in sp.chans if ch["src"] == p) for p in range(sp.k)]


# ------------------------------------------------------------------------------ trace
def record(sp, out, windows, ratios, threads, load=None):
    """Run the unit-level split; every unit writes OUT.<unit>. load: cost per unit, to spread them over the threads."""
    start, ln, period, count = windows
    env = dict(os.environ, HDLPDES_TRACE=f"{out}:{start}:{ln}:{period}:{count}", HDLPDES_NBAGATE="1")
    if load is not None:
        ld, tmap = [0.0] * threads, [0] * sp.k
        for u in sorted(range(sp.k), key=lambda u: -load[u]):
            tmap[u] = q = ld.index(min(ld))
            ld[q] += load[u]
        env["HDLPDES_MAP"] = ",".join(map(str, tmap))
    r = ran([sp.exe, str(start + period * (count - 1) + ln + 4), "1", "-", str(threads)] + list(vr.ratio_args(sp.design, ratios)), env=env)
    if r.stderr:
        print(r.stderr.strip()[:1000], file=sys.stderr)
    return json.loads(r.stdout.strip().splitlines()[-1])


def read_trace(sp, G, p, path):
    """What unit p wrote: its evals [(t, kind, phase code, tsc, changed ports, functions run (a bitmap))], two times
    [(mean time, number of runs) of each function] (with warm caches, in the run of all units), the changes of each signal,
    and the cycles in which it changed (number of cycles, bits)."""
    raw = open(path, "rb").read()
    ns, nr = (int(x) for x in np.frombuffer(raw, "<u4", 2))
    off, fns = 8, []
    for _ in range(2):
        ft, fn = np.frombuffer(raw, "<u8", ns, off).astype(float), np.frombuffer(raw, "<u4", ns, off + 8 * ns).astype(float)
        fns.append((np.maximum(ft / np.maximum(fn, 1) - CLOCK, 1.0), fn))
        off += 12 * ns
    ch = np.frombuffer(raw, "<u4", nr, off)
    off += 4 * nr
    nb = int(np.frombuffer(raw, "<u4", 1, off)[0])
    nw = (nb + 63) // 64
    cb = np.frombuffer(raw, "<u8", nr * nw, off + 4).reshape(nr, nw)
    off += 4 + 8 * nr * nw
    off += 32                                    # (time and number of steps)
    a = np.frombuffer(raw[off:], "<u4")
    port = {ri: G.ix[(r[4][0], r[4][1])] for ri, r in enumerate(sp.pin[p]) if r[0] in ("bnd", "early")}
    recs, i, lv = [], 0, G.levels[p]
    aa = a.tolist()
    n = len(aa)
    while i < n:
        t, k, d, _, nc, nw = aa[i:i + 6]
        i += 6
        chg = sorted({port[x] for x in aa[i:i + nc]})
        i += nc
        bm = int.from_bytes(a[i:i + nw].tobytes(), "little") if nw else 0
        i += nw
        ph = k >> 8 & 255
        recs.append((t, k & 255, enc(lv[ph - 1]) if ph else Z, d, chg, bm))
    return recs, fns[1], fns[0], ch, (nb, cb)


def bits(x):
    out = []
    while x:
        b = x & -x
        out.append(b.bit_length() - 1)
        x ^= b
    return out


def assemble(sp, tg, windows, ratios):
    """The replay engine's input from a trace of the unit-level split."""
    G = sp.G
    start, ln, period, count = windows
    r0 = [int(x) for x in vr.ratio_args(sp.design, ratios)] or [1]
    recs, N = {p: read_trace(sp, G, p, f"{tg}.{p}") for p in range(live(sp))}, live(sp)
    ck_of = collections.defaultdict(dict)
    for p, P, m, need, cks in G.ck:
        ck_of[p][P] = cks
    # the time steps of the replayed windows (every fourth; functions were timed, changes counted in the others) and their
    # clock edges
    steps, ev, win, wcyc = [], [], [0], []
    for w in range(0, count, 4):
        t0 = 2 * r0[0] * (start + w * period)
        for t in range(t0, t0 + 2 * r0[0] * ln):
            e = 0
            for c, r in enumerate(r0):
                if t % r == 0:
                    e |= 1 << (2 * c + (0 if (t // r) & 1 else 1))
            if e:
                steps.append(t)
                ev.append(e)
        win.append(len(steps))
        wcyc.append(ln)
    sidx = {t: i for i, t in enumerate(steps)}
    # The work of an eval is that of the functions that ran in it. How long one takes depends on what else runs on the core:
    # it was timed with warm caches (its unit alone, the evals of a window back to back) and in the run of all units, where
    # nearly every eval starts with cold ones. A function that hardly ever ran in those windows: from its static estimate.
    def fit(k):
        X = [(e, m, n) for p in range(N) for e, m, n in zip(sp.gate.get(sp.cls[p], {}).get("len", ()), *recs[p][k]) if e and n >= 8]
        X = np.array(X).reshape(-1, 3)
        M = np.stack([X[:, 0], np.ones(len(X))], 1)
        return lad(M / (X[:, :1] + 100), X[:, 1] / (X[:, 0] + 100), X[:, 2], 0.02) if len(X) > 2 else np.array([0.5, 20.0]) * k
    est_ = {k: fit(k) for k in (1, 2)}
    par = machine()
    rows, keys, cost = [], {p: [] for p in sp.played}, np.zeros(sp.k, complex)
    for p in range(N):
        gate = sp.gate.get(sp.cls[p])
        est = np.array(gate["len"] if gate else [0.0] * len(recs[p][1][0]), float)
        warm, cold = (np.where(recs[p][k][1] >= 8, recs[p][k][0], np.maximum(est_[k][0] * est + est_[k][1], 5)) for k in (1, 2))
        work = warm + 1j * cold
        ico = (1 << 64 * gate["ico"][1]) - 1 if gate else 0       # the functions that settle changed inputs before the clock edge
        memo = {}

        def tm(bm):
            if bm not in memo:
                memo[bm] = complex(sum(work[b] for b in bits(bm)))
            return memo[bm]
        a = recs[p][0]
        keys[p] = [(x[0], x[2]) for x in a]
        # (a unit without gate, because tools/nbagate.py cannot handle its code: all that is known is the time of its evals)
        own = par["fix"] + par["cin"] * sum(r[0] in ("bnd", "pi") for r in sp.pin[p])
        most = 0 if gate or not a else 8 * statistics.median(x[3] for x in a)
        prev = None
        for t, k, ph, tsc, chg, bm in a:
            clocked = k == 0 or (k == 1 and ph in ck_of[p] and any(c in ck_of[p][ph] for c in chg))
            w = tm(bm) if gate else max(min(tsc, most) - own, 0.0) * (1 + 1j)
            if prev and prev[0] == t:
                gp, gc = tm(bm & prev[1]), tm(bm & prev[2])
                prev = (t, bm, prev[2] | bm)
            else:
                gp = gc = 0.0
                prev = (t, bm, bm)
            kind = 0 if k == 0 else 3 if k in (2, 3) else 2 if clocked else 1
            rows.append((sidx[t], ph if k == 1 else 0, p, kind, chg, (w, gp, gc, tm(bm & ico))))
            cost[p] += w
    order = sorted(range(len(rows)), key=lambda i: rows[i][:3])
    byunit = collections.defaultdict(list)
    for g, i in enumerate(order):
        byunit[rows[i][2]].append(g)
    # who computed a changed value: the driver's last record up to the port's phase in the step it was published
    A = {k: [] for k in ("rU", "rK", "rPh", "rP", "rD", "rW", "rS")}
    work, rO = [], [0]
    wstart = [steps[win[i]] for i in range(len(win) - 1)]
    once = [bool(sp.gate.get(sp.cls[p], {}).get("lazy")) for p in range(sp.k)]
    for i in order:
        s, ph, p, kind, chg, w4 = rows[i]
        t = steps[s]
        A["rU"].append(p)
        A["rK"].append(kind)
        A["rPh"].append(ph if ph else Z)
        work.append(w4)
        w0 = wstart[bisect.bisect_right(win, s) - 1]
        cone = [G.cone.get((x, p), (0.0, 0.0)) for x in chg]
        wsum = sum(w for w, _ in cone)
        # each changed input's share of the logic behind them, and the part of it that does not follow the unit's state (or
        # does, but is evaluated only once: see Model.lazy in tools/nbagate.py)
        A["rW"] += [w / wsum if wsum else 1.0 / len(chg) for w, _ in cone]
        A["rS"] += [1.0 if once[p] else o / w if w else 0.0 for w, o in cone]
        for x in chg:
            a = G.src[x]
            tp = t if ph and G.uph[x] < ph and G.mask[x] & ev[s] else t - 1
            if tp != t:
                while tp > t - 64 and tp in sidx and not (G.mask[x] & ev[sidx[tp]]):
                    tp -= 1
            j = bisect.bisect_right(keys[a], (tp, max(G.uph[x], Z))) - 1
            A["rP"].append(x)
            A["rD"].append(byunit[a][j] if j >= 0 and keys[a][j][0] >= w0 else -1)
        rO.append(len(A["rP"]))
    st = np.zeros(len(steps) + 1, int)
    for r in rows:
        st[r[0] + 1] += 1
    cyc = sum(wcyc)
    # changes per cycle of every signal, by names that hold in any split, and in which cycles it changed
    rates, changed, n = {}, {}, ln * len(range(2, count, 4))
    for p in range(N):
        name, bits_ = gsplit.Split.signal_names(sp, p), recs[p][4][1]
        for i, (x, c) in enumerate(zip(sp.gate.get(sp.cls[p], {}).get("rates", ()), recs[p][3].tolist())):
            y = name(x)
            for z in {y, gsplit.whole_name(y)} if y else ():     # (another split may cut a bus into other parts)
                rates[z] = max(rates.get(z, 0.0), round(c / n, 5))
                if c:
                    changed[z] = changed.get(z, 0) | int.from_bytes(bits_[i].tobytes(), "little")
    A = {k: np.array(v, np.float32 if k in ("rW", "rS") else np.int32) for k, v in A.items()}
    A.update(work=np.array(work, complex).reshape(-1, 4), cost=cost / cyc, rO=np.array(rO), step=np.cumsum(st), ev=np.array(ev, np.uint64),
             win=np.array(win), wcyc=np.array(wcyc), rates=rates, changed=(n, changed), est=est_)
    return A


def write_engine(sp, A, path, corr=None, fix=None):
    """The engine's binary input. corr: factor of each unit's work (from the splits measured so far)."""
    G, N = sp.G, live(sp)

    def csr(v):
        return np.cumsum([0] + [len(x) for x in v]), [y for x in v for y in x]
    rdO, rd = csr(G.readers)
    rdC = [c for v in G.rdck for c in v]
    depO, dep = csr(G.deps)
    ckO, ckN = csr([c[3] for c in G.ck])
    ckCO, ckC = csr([sorted(c[4]) for c in G.ck])
    scale = np.ones(len(A["rU"])) if corr is None else corr[A["rU"]]
    work = np.real(A["work"]) * scale[:, None]   # with warm caches; far: how much more with cold ones
    far = (np.imag(A["work"][:, 0]) - np.real(A["work"][:, 0])) * scale
    pis = {r[4]: (r[3] + 63) // 64 for p in range(N) for r in sp.pin[p] if r[0] == "pi"}   # primary inputs: words
    ix = {pn: i for i, pn in enumerate(sorted(pis))}
    piO, piI = csr([sorted({ix[r[4]] for r in sp.pin[p] if r[0] == "pi" and p < N}) for p in range(sp.k)])
    with open(path, "wb") as f:
        def wr(v, ty="<i4"):
            v = np.asarray(v, dtype=ty)
            f.write(np.int64(len(v)).tobytes())
            f.write(v.tobytes())
        for v in (G.vis, G.mask, [c[2] for c in G.ck], A["ev"]):      # (events: two bits for each clock)
            wr(v, "<u8")
        for v in (piO, piI, G.nofall, G.src, G.base, G.words, rdO, rd, depO, dep, G.order,
                  [c[0] for c in G.ck], [c[1] for c in G.ck], ckO, ckN, A["rU"], A["rK"], A["rPh"]):
            wr(v)
        for v in (work[:, 0], work[:, 1], work[:, 2], work[:, 3], far / np.maximum(work[:, 0], 1e-3), A["rW"], A["rS"]):
            wr(v, "<f4")
        for v in (A["rO"], A["rP"], A["rD"], A["step"], A["win"], A["wcyc"], [*(fix or [-1] * N), *(PLAYED - j for j in range(sp.k - N))],
                  [x for x, _ in G.latch], [u for _, u in G.latch], rdC):
            wr(v)
        wr([pis[pn] for pn in sorted(pis)])
        wr([int(bool(sp.gate.get(sp.cls[p], {}).get("lazy"))) for p in range(sp.k)])
        wr(ckCO)
        wr(ckC)
        pairs = getattr(G, "latchpairs", [])
        for i in range(3):
            wr([x[i] for x in pairs])


# ------------------------------------------------------------------------------ replay, search
def engine():
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "autosplit.cpp")
    exe = os.path.join(OUT, "autosplit")
    os.makedirs(OUT, exist_ok=True)
    if not gsplit.fresh(exe, [src]):
        gsplit.sh(["g++", "-std=c++20", "-O2", "-march=native", "-pthread", src, "-o", exe])
    return exe


def machine(fitted=True):
    """Machine constants of the replay (TSC cycles): those that `calibrate` fitted on this machine, or else those of a Core i5-3450."""
    p = {"lat": 189.74, "msg": 96.0, "word": 8.1, "app": 52.72, "appw": 2.93, "step": 23.44, "fix": 148.79, "cin": 2.28, "pi": 25,
         "cold": 0.21, "cold1": 0.51, "big": 1024.0}
    if fitted and os.path.exists(MACHINE):
        p.update(json.load(open(MACHINE)))
    return p


def pargs(params):
    return [f"{k}={v}" for k, v in params.items()]


class Replay:
    """The replay engine on one trace: called with an assignment (partition per unit) and the machine constants."""

    def __init__(self, trace):
        self.p = subprocess.Popen([engine(), trace, "eval"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.p.stdout.readline()                 # the trace is loaded

    def __call__(self, part, params, K):
        self.p.stdin.write(" ".join([f"K={K}"] + pargs(params) + [str(x) for x in part]) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def close(self):
        self.p.stdin.close()
        self.p.wait()


def search(trace, params, K, effort, secs, threads, seeds=(), starts=16, keep=12, stride=1, seed=1):
    out = ran([engine(), trace, "search", f"K={K}", f"effort={effort}", f"secs={secs}", f"threads={threads}", f"keep={keep}",
               f"stride={stride}", f"seed={seed}", f"starts={starts}"] + pargs(params), input="\n".join(" ".join(map(str, p)) for p in seeds) + "\n")
    return [json.loads(x) for x in out.stdout.splitlines()], out.stderr.strip()


def moved(a, b, work, K):
    """How much of the work lies in another partition in assignment b than in a, however the partitions are numbered."""
    o = np.zeros((K, K))
    np.add.at(o, (np.array(a), np.array(b)), np.array(work) + 1e-3)
    left = o.sum()
    tot = left
    for _ in range(K):                           # (matched greedily, largest overlap first)
        i, j = np.unravel_index(np.argmax(o), o.shape)
        left -= o[i, j]
        o[i, :] = o[:, j] = -1
    return left / tot


# ------------------------------------------------------------------------------ fused splits
KEPT = 1024                      # recorded cycles that the table of the change rates keeps


def rates_table(names, Ts):
    """How often the signals change, as counted in traces (one value per workload), and in which cycles."""
    out = {"workloads": names, "rates": {x: [T["rates"].get(x, 0.0) for T in Ts] for x in sorted(set().union(*(T["rates"] for T in Ts)))}}
    if not all(T.get("changed", (0,))[0] >= 64 for T in Ts):
        return out
    # some of the recorded cycles are enough: blocks of 64 of them, spread over the run, as many from every workload
    each, cuts, sets, of = max(256, KEPT // len(names)) // 64, [], {}, {}
    for T in Ts:
        nb = T["changed"][0] // 64
        cuts.append([k * nb // min(each, nb) for k in range(min(each, nb))])
    for x in sorted(set().union(*(T["changed"][1] for T in Ts))):
        s = k = 0
        for T, cut in zip(Ts, cuts):
            bits_ = T["changed"][1].get(x, 0)
            for j in cut:
                s |= (bits_ >> 64 * j & (1 << 64) - 1) << 64 * k
                k += 1
        if s:
            of[x] = sets.setdefault(s, len(sets))
    out.update(cycles=64 * sum(map(len, cuts)), sets=[f"{s:x}" for s in sets], changed=of)
    return out


def write_rates(design, names):
    """The table of the traces `names` in a file for the change gate (gsplit.Split._rates). Returns its name."""
    return keep_rates(design, rates_table(names, [pickle.load(open(trace_file(design, n), "rb")) for n in names]))


def keep_rates(design, tab):
    text = json.dumps(tab, separators=(",", ":")).encode()
    f = f"rates_{hashlib.sha1(text).hexdigest()[:10]}.json.gz"
    path = os.path.join(out_dir(design), f)
    if not os.path.exists(path):
        open(f"{path}.{gsplit.ME}", "wb").write(gzip.compress(text, mtime=0))
        os.replace(f"{path}.{gsplit.ME}", path)
    return f


def flops(glue, names):
    """The entries of a spec for flip-flops of flattened logic {cell: partition}: one per instance ("@path") and its exceptions. names:
    what the source calls them (gsplit.net_names)."""
    by, net = collections.defaultdict(collections.Counter), collections.defaultdict(set)
    for cn, q in glue.items():
        by[gsplit.cell_path(cn)][q] += 1
        net[names.get(cn, (cn,))[0]].add(q)      # (by the names of their nets, with the bit if a net is divided)
    g = {"@" + P: c.most_common(1)[0][0] for P, c in by.items()}
    for cn, q in glue.items():
        if q != g["@" + gsplit.cell_path(cn)]:
            n, i = names.get(cn, (cn, 0))
            g[n if len(net[n]) == 1 else f"{n}[{i}]"] = q
    return g


def spec_of(sp, tree, part, note="", whole=False, rates=None):
    """The partition spec of an assignment of units (sp: the unit-level split). By default the units stay as they were
    replayed: the same instances flattened, the same flip-flops of flattened logic in each partition. whole: a subtree
    that lies in one partition is one unit."""
    K = max(part) + 1                            # (the dies that are played come after these partitions, as they are)
    part = [*part, *range(K, K + sp.k - live(sp))]
    units = {P: part[q] for P, q in sp.unit_part.items()}
    expand = {P: part[sp.unit_of[q]] for P, q in sp.expand_all.items() if q in sp.unit_of}
    glue = {cn: part[q] for cn, q in sp.glue_seq.items()}
    dup = sorted(sp.duplicated)
    if whole:
        under = collections.defaultdict(set)
        for P, q in list(units.items()) + [(P + ".", q) for P, q in expand.items()]:
            for Q in ancestors(tree, P):
                under[Q].add(q)
        for cn, q in glue.items():
            for Q in ancestors(tree, gsplit.cell_path(cn) + "."):
                under[Q].add(q)
        units = {next((Q for Q in ancestors(tree, P) if len(under[Q]) == 1 and q < K), P): q for P, q in units.items()}

        def within(P):
            return any(Q in units for Q in ancestors(tree, P + "."))
        expand = {P: q for P, q in expand.items() if not within(P)}
        glue = {cn: q for cn, q in glue.items() if not within(gsplit.cell_path(cn))}
        dup = [P for P in dup if not within(P)]
    g = flops(glue, getattr(sp, "glue_name", {}))
    spec = {"units": dict(sorted(units.items())), "from": note}
    if rates:
        spec["rates"] = rates
    if sp.exact_resets:
        spec["exact_resets"] = True
    if sp.played:
        spec["play"] = {"from": os.path.relpath(sp.play["from"], out_dir(sp.design)),
                        "parts": {str(part[sp.unit_of[int(q)]]): x for q, x in sp.play["parts"].items() if int(q) in sp.unit_of}}
    for k, v in (("glue", dict(sorted(g.items()))), ("expand", dict(sorted(expand.items()))), ("dup", dup)):
        if v:
            spec[k] = v
    return spec


def part_map(sp, part, fused):
    """Partition of a built fused split -> partition of the assignment it was made from."""
    part = [*part, *range(max(part) + 1, max(part) + 1 + sp.k - live(sp))]
    inst = {P: part[u] for P, u in sp.unit_part.items()}
    m = collections.defaultdict(collections.Counter)
    for P, x in fused.unit_part.items():
        if P in inst:
            m[x][inst[P]] += 1
        else:
            for Q, y in inst.items():
                if Q.startswith(P + ".") or P.startswith(Q + "."):
                    m[x][y] += 1
    for cn, x in fused.glue_seq.items():         # (partitions of flattened logic only)
        if cn in sp.glue_seq:
            m[x][part[sp.glue_seq[cn]]] += 1e-6
    return [m[x].most_common(1)[0][0] if m[x] else x for x in range(live(fused))]


def run_split(design, exe, k, window, ratios, threads=None, prof=False, stat=None, gate="1"):
    """One run: TSC cycles per simulated cycle after the warm-up. prof: also the time of each partition's evals.
    stat=FILE: FILE.<p> gets the times of the functions of partition p. k: the partitions that are simulated. What is played
    has a thread of its own if there is a CPU for it, as the other dies have computers of their own."""
    lo, hi = window
    env = dict(os.environ, HDLPDES_WARM=str(lo), HDLPDES_NBAGATE=gate)
    if DIE and not threads and k < len(os.sched_getaffinity(0)):
        threads, env["HDLPDES_MAP"] = k + 1, ",".join(map(str, [*range(k), *[k] * len(DIE["others"])]))
    for x, v in (("HDLPDES_PROF", "1" if prof else None), ("HDLPDES_FNSTAT", stat)):
        env.pop(x, None)
        if v:
            env[x] = v
    out = ran([exe, str(hi), "1", "-", str(threads or k)] + list(vr.ratio_args(design, ratios)), env=env).stdout.strip().splitlines()
    res = gsplit.timed(json.loads(out[-1]), threads or k)
    r = {"wall": res["tsc"] / res["cycles"], "hz": res["tsc"] / res["wall_sec"], "msgs": res["messages"] / res["cycles"]}
    if prof:
        n, pr, p2 = res["cycles"], *profile(out, k)
        r["busy"] = busy_(pr, n)
        r["edge"], r["comb"], r["inp"], r["fall"] = ([x[i] / n for x in pr] for i in (0, 2, 4, 6))
        r["nev"] = [(x[1] + x[3] + x[5] + x[7]) / n for x in pr]
        r["idle"] = [x["idle"] / n for x in p2]
    return r


def profile(out, k):
    "What a run with HDLPDES_PROF=1 printed about its first k partitions."
    return [next(json.loads(x)[y] for x in out if x.startswith(f'{{"{y}"'))[:k] for y in ("prof", "prof2")]


def busy_(pr, n):
    "TSC cycles in the evals of each partition, per cycle of n."
    return [(x[0] + x[2] + x[4] + x[6]) / n for x in pr]


def digest(path, every=1000):
    """The primary outputs that a run wrote: number of cycles, and a hash of every 1000 cycles."""
    out, n = [], 0
    with open(path, "rb") as f:
        while x := b"".join(itertools.islice(f, every)):
            n += x.count(b"\n")
            out.append(hashlib.sha1(x).hexdigest()[:16])
    return [n, out]


def reference(design, name, cycles, ratios):
    """Digest of the primary outputs of monolithic Verilator in a workload (run once and kept)."""
    exe = vr.build(design, 1)
    f = os.path.join(out_dir(design), f"ref_{name}_{cycles}{'_' + re.sub(r'[^0-9]+', '_', ratios) if ratios else ''}{vr.vtag()}.json")
    # (of a workload with this program: files that the design names may have other contents by now)
    h = hashlib.sha1(b"".join(hashlib.sha1(open(x, "rb").read()).digest() for x in vr.reads(design)[1])).hexdigest()
    if not gsplit.fresh(f, [exe]) or json.load(open(f))[2:] != [h]:
        vr.run(exe, cycles, 1, f + ".po", vr.ratio_args(design, ratios))
        json.dump([*digest(f + ".po"), h], open(f, "w"))
        os.remove(f + ".po")
    return json.load(open(f))[:2]


def exact(design, b, name, cycles, ratios):
    """Stops everything if a built split does not have the primary outputs of monolithic Verilator in every cycle: such a
    split is a bug of these tools, and its speed means nothing (cores that go astray do less work). The split of a die has to do
    what the die did in the recording."""
    if DIE:
        sums = []
        for po in "+-":
            r = subprocess.run([b["exe"], str(cycles), "1", po, str(b["k"])] + list(vr.ratio_args(design, ratios)), capture_output=True, text=True,
                               env=dict(os.environ, HDLPDES_NBAGATE="1", HDLPDES_SUM="1"))
            if r.returncode:
                late = "another partition asserted a reset" in r.stderr
                raise (LateReset if late or b.get("laxreset") else SystemExit)(f"{design} {os.path.basename(b['spec'])}: NOT EXACT in workload {name}: {r.stderr[-2000:]}")
            sums.append(json.loads(r.stdout.strip().splitlines()[-1])["sums"])
        if sums[0] != sums[1]:
            raise SystemExit(f"{design} {os.path.basename(b['spec'])}: NOT EXACT in workload {name}: partitions publish other values when the outputs are not recorded")
        return
    ref = reference(design, name, cycles, ratios)
    po = b["spec"][:-5] + ".po"
    # (a run that records the outputs settles all logic before every rising edge: one that does not, as those that are timed, has
    # to publish the same values)
    r, q = (ran([b["exe"], str(cycles), "1", f, str(b["k"])] + list(vr.ratio_args(design, ratios)),
                env=dict(os.environ, HDLPDES_NBAGATE="1", HDLPDES_SUM="1", **more)) for f, more in ((po, b.get("env", {})), ("-", {})))
    s1, s2 = (json.loads(x.stdout.strip().splitlines()[-1]).get("sums", []) for x in (r, q))
    got = digest(po)
    if got != ref or s1 != s2:
        bad = next((i for i, (x, y) in enumerate(zip(ref[1], got[1])) if x != y), None)
        late = "another partition asserted a reset" in r.stderr
        old = [x for x in b.get("built_in", ()) if not gsplit.fresh(b["exe"], [x])]
        raise (LateReset if late or b.get("laxreset") else SystemExit)(
            f"{design} {os.path.basename(b['spec'])}: NOT EXACT in workload {name}: "
            + (f"outputs differ within cycles {1000 * bad} to {1000 * (bad + 1)}" if bad is not None else
               f"{got[0]} cycles instead of {ref[0]}" if got != ref else "partition(s) "
               f"{', '.join(str(p) for p, (x, y) in enumerate(zip(s1, s2)) if x != y)} publish other values when the outputs are not recorded")
            + (", after resets in mid-run (exact_resets, see tools/gsplit.py)" if late else "")
            + (", after the reset at time 0 changed values for latches in other partitions" if "the reset at time 0" in r.stderr else "")
            + f": what {', '.join(old)} held before is built into it" * bool(old) + f" (outputs kept in {po})")
    os.remove(po)


# ------------------------------------------------------------------------------ files of a run
def paths(design, tag=""):
    d = out_dir(design)
    return {"dir": d, **{x: os.path.join(d, named(f)) for x, f in (
        ("units", "units.json"), ("bin", f"replay{tag}.bin"), ("cand", f"cand{tag}.json"), ("built", f"built{tag}.json"),
        ("meas", f"measured{tag}.jsonl"), ("bad", f"bad{tag}.json"))}}


def trace_file(design, name):
    return os.path.join(out_dir(design), named(f"trace_{name}.pkl"))


def merge_traces(As):
    """Windows of several workloads, one after the other."""
    if len(As) == 1:
        return As[0]
    out = {}
    nr = np.cumsum([0] + [len(A["rU"]) for A in As])
    for k in ("rU", "rK", "rPh", "rP", "rW", "rS", "ev", "wcyc", "work"):
        out[k] = np.concatenate([A[k] for A in As])
    out["rD"] = np.concatenate([np.where(A["rD"] >= 0, A["rD"] + nr[i], -1) for i, A in enumerate(As)])
    for k in ("rO", "step", "win"):
        parts, off = [np.array([0])], 0
        for A in As:
            parts.append(A[k][1:] + off)
            off += A[k][-1]
        out[k] = np.concatenate(parts)
    # (the steps of a trace index its records, the windows its steps: both offsets follow from the parts' last values)
    out["cost"] = np.mean([A["cost"] for A in As], axis=0)           # (rates: see write_rates)
    return out


def load_traces(design, names):
    return merge_traces([pickle.load(open(trace_file(design, n), "rb")) for n in names])


def fn_times(q, files):
    """Per partition of a built split q: the time its functions take in an eval, as sampled by the gate (files: HDLPDES_FNSTAT;
    None in a partition without gate), and the number of its inputs."""
    out = []
    for p in range(live(q)):
        t, lines = None, open(files[p]).read().splitlines()
        if lines:
            t = 0.0
            _, evals, plain, timed = lines[0].split()
            for ln in lines[1:]:
                _, runs, trig, tsc, _, _, nt, tt, _, _ = ln.split()
                if plain == "0" and int(timed):  # its time in the evals in which all functions were timed, with the gate's work
                    t += max(int(tt) - CLOCK * int(nt), 0) / int(timed)
                elif float(runs):                # Verilator's own code runs: everything that is triggered
                    t += float(trig) / max(1.0, float(evals)) * max(float(tsc) / float(runs) - CLOCK, 5)
        out.append([t, sum(r[0] in ("bnd", "pi") for r in q.pin[p])])
    return out


def in_place(r, params, names=None):
    """Work per cycle of every partition of a measured split: its time in evals, less what an eval costs by itself (the mean
    over the workloads, or over some of them)."""
    out, names = np.zeros(r["K"]), names or list(r["by"])
    for m in (r["by"][n] for n in names):
        for p, c in enumerate(r["map"]):
            out[c] += max(0.05 * m["busy"][p], m["busy"][p] - m["nev"][p] * (params["fix"] + params["cin"] * m["fn"][p][1])) / len(names)
    return out


def factors(sp, A, rows, params, P):
    """For every measured split and unit: what the work of the partition the unit was in came to, over what was replayed.
    Only the partitions as wholes count. The gate also samples how long each function runs, but what single units seem to
    cost by that depends on what runs beside them, and it predicted the next splits worse than no correction at all."""
    f = P["bin"] + ".raw"
    write_engine(sp, A, f)
    R, out = Replay(f), []
    for r in rows:
        c = np.bincount(r["part"], R(r["part"], params, r["K"])["unit"], r["K"])
        out.append(((in_place(r, params) + 5) / (c + 5))[np.array(r["part"])])
    R.close()
    os.remove(f)
    return np.array(out)


# ------------------------------------------------------------------------------ commands
def cmd_units(a):
    P = paths(a.design)
    tree = costs.Tree(a.design)
    own = costs.static_costs(tree)
    kind = "static"
    if a.refine:                                 # units of the next trace, from the costs measured in this one
        sp = analysed(a.design, P["units"], True)
        own, kind = measured_costs(tree, own, sp, load_traces(a.design, a.names.split(",")), a.parts), "measured"
    roots, which, opened, flat = None, {}, set(a.open.split(",")), {}
    if DIE:                                      # the instances of this die, without those of others inside of them
        base = DIE["spec"]
        flat, of = base.get("expand", {}), {**base["units"], **base.get("expand", {})}

        def whose(Ps):
            return next((of[Q] for Q in reversed(Ps) if Q in of), None)
        own = {P: c if whose([*ancestors(tree, P), P]) == DIE["no"] else 0.0 for P, c in own.items()}
        roots = [P for P, q in of.items() if q == DIE["no"] and whose(ancestors(tree, P)) != q]
        # (a clock gate or divider that several dies have copies of stays one: the recording has what the copies get)
        which = {"closed": set(base.get("dup", ())), "no": {P for P, q in of.items() if q != DIE["no"]}}
        opened |= set(flat)
    items, tot = frontier(tree, own, a.limit, a.parts, most=a.units, opened=opened, roots=roots, **which)
    T = tot[""] or 1.0
    glue, leaves = flat_parts(tree, own, tot, items, a.limit, a.parts, roots)
    for q in leaves:                             # (no instance any more, but logic to divide)
        del items[q]
    no = {u: i for i, u in enumerate(sorted(set(items.values()) | set(glue.values())))}
    items, glue = {q: no[u] for q, u in items.items()}, {cn: no[u] for cn, u in glue.items()}
    spec = {"units": items}
    if glue:
        spec["glue"] = glue
    if leaves:
        spec["expand"] = {q: min(u for cn, u in glue.items() if cn.startswith(q + ".")) for q in leaves}
    for q in [q for q in items if q in flat]:    # (the recorded die had it flattened already, and there is nothing in it to open)
        spec.setdefault("expand", {})[q] = items.pop(q)
    if a.refine:
        spec["rates"] = write_rates(a.design, a.names.split(","))
    if a.exact_resets or DIE and DIE["spec"].get("exact_resets") or os.path.exists(P["units"]) and json.load(open(P["units"])).get("exact_resets"):
        spec["exact_resets"] = True
    if DIE:
        others(a.design, spec, len(no))
    write_if_changed(P["units"], json.dumps(spec, indent=1))
    big = sorted(items, key=lambda q: -tot[q])
    print(f"{title(a)}: {len(set(items.values()))} units of {len(items)} instances, {100 * (1 - sum(tot[q] for q in items) / T):.1f}% of the {kind} "
          "cost in the logic between them" + (f", {len(set(glue.values()))} units of {len(glue)} flip-flops of it" if glue else "")
          + ("; largest: " + ", ".join(f"{q} {100 * tot[q] / T:.1f}%" for q in big[:8]) if big else ""))


def others(design, spec, n, rest=True):
    """Adds to a spec with the units of one die, which are n, all other dies as they were when they were recorded, each a partition.
    rest: and what else the die has as one more unit (its flip-flops between the instances)."""
    base, mine, has = DIE["spec"], DIE["no"], {x: set(spec.get(x, ())) for x in ("glue", "expand")}
    left = {x: [P for P, q in base.get(x, {}).items() if rest and q == mine and P not in has[x]
                and not (x == "glue" and inside(P[1:] if P[0] == "@" else gsplit.cell_path(P), has["expand"]))] for x in has}
    k = n + bool(left["glue"])
    to = {q: k + i for i, q in enumerate(DIE["others"])}
    for x in ("units", "glue", "expand"):
        more = {**dict.fromkeys(left.get(x, ()), n if k > n else 0), **{P: to[q] for P, q in base.get(x, {}).items() if q in to}}
        if more:
            spec[x] = {**spec.get(x, {}), **more}
    if "dup" in base:
        spec["dup"] = base["dup"]
    spec["play"] = {"from": os.path.relpath(DIE["dir"], out_dir(design)), "parts": {str(to[q]): q for q in DIE["others"]}}


def cmd_build(a):
    t0 = time.time()
    P = paths(a.design)
    # Units that had to be merged stay so only for the version of gsplit.py that asked for it: a later one starts from the units
    # that cmd_units had chosen (units0.json)
    first, rules = os.path.join(P["dir"], named("units0.json")), hashlib.sha1(open(gsplit.__file__, "rb").read()).hexdigest()[:12]
    count = lambda x: len(set(x["units"].values()) | set(x.get("glue", {}).values()))  # noqa: E731
    spec = json.load(open(P["units"]))
    if spec.get("merged", rules) != rules and os.path.exists(first):
        write_if_changed(P["units"], json.dumps(dict(json.load(open(first)), **{k: spec[k] for k in ("exact_resets",) if k in spec}), indent=1))
    while True:
        try:
            sp = analysed(a.design, P["units"], True)
            break
        except Together as e:                    # units that cannot be simulated apart are one unit from here on
            why, groups = e, e.groups
        spec = json.load(open(P["units"]))
        if DIE:                                  # (the other dies stay as they are)
            groups = [x for x in ([q for q in g if str(q) not in spec["play"]["parts"]] for g in groups) if len(x) > 1]
        if "merged" not in spec:
            write_if_changed(first, json.dumps(spec, indent=1))
        new, find = together(dict(spec, merged=rules), groups)
        n = [count(v) for v in (spec, new)]
        if n[0] == n[1]:
            sys.exit(f"{a.design}: {why} (inside one unit{', or between it and another die' if DIE else ''})")
        of = collections.defaultdict(list)
        for u, q in [*spec["units"].items(), *spec.get("glue", {}).items()]:
            of[q].append(u)
        both = {find(q) for g in groups for q in g}
        print(f"{title(a)}: {n[0] - n[1]} unit(s) merged into others, {why}; now one: "
              + "; ".join(" + ".join(of[q][0] for q in sorted(of) if find(q) == r) for r in sorted(both))[:1000], flush=True)
        write_if_changed(P["units"], json.dumps(new, indent=1))
    gsplit.Elaborated.last = None                # (the simulators need the memory)
    was = count(json.load(open(first))) if "merged" in json.load(open(P["units"])) else sp.k
    if sp.k < min(was, 4 * a.parts):
        print(f"{title(a)}: only {sp.k} of {was} units are left to choose from, because the others cannot be simulated apart (see above). Good splits are unlikely")
    print(f"{title(a)}: unit-level split of {sp.k} partitions ({sp.nclasses} distinct), {len(sp.chans)} channels, {time.time() - t0:.0f} s")


def prepare(a, name):
    """Before the runs of a workload: the command --prepare, with {} for its name. And what the other dies did in it."""
    if DIE:
        os.environ["HDLPDES_PLAY"] = os.path.join(DIE["dir"], f"rec_{name}")
    if a.prepare:
        subprocess.run(a.prepare.replace("{}", name), shell=True, check=True, stdout=subprocess.DEVNULL)


def cmd_trace(a):
    P = paths(a.design)
    sp = analysed(a.design, P["units"], True)
    lo, hi = map(int, a.window.split(":"))
    n = 4 * max(4, min(a.windows, (hi - lo) // 256))     # (at most half of a short run, in windows of 32 cycles or more)
    ln = min(a.len, max(8, (hi - lo) // (2 * n)))
    win = (lo, ln, max(ln, (hi - lo - ln) // max(1, n - 1)), n)
    tree = costs.Tree(a.design)
    load = static_load(tree, costs.static_costs(tree), sp)
    total = np.zeros(sp.k)
    for name in a.names.split(","):
        t0 = time.time()
        prepare(a, name)
        tg = os.path.join(P["dir"], named(f"tr_{name}"))
        # (as many threads as partitions at most: each has the state of as much logic in its caches then as a partition will have)
        r = record(sp, tg, win, a.clock_ratio, min(a.threads, a.parts), load)
        A = assemble(sp, tg, win, a.clock_ratio)
        pickle.dump(A, open(trace_file(a.design, name), "wb"), protocol=5)
        try:
            exact(a.design, {"spec": P["units"], "exe": sp.exe, "k": a.threads, "laxreset": sp.laxreset, "built_in": sp.built_in}, name, hi, a.clock_ratio)   # (every unit a partition: the hardest case)
        except LateReset as e:
            if sp.exact_resets:
                raise
            if DIE and DIE["lax"]:               # (and so did what the other dies did)
                raise LateReset(f"{e}\n{title(a)}: the resets of other dies matter here, and the recording was made by a split that does not follow "
                                "them (dies --exact-resets does)")
            print(f"{e}\n{a.design}: resets are signals like any other from here on", flush=True)
            write_if_changed(P["units"], json.dumps(dict(json.load(open(P["units"])), exact_resets=True), indent=1))
            cmd_build(a)
            return cmd_trace(a)
        for p in range(live(sp) if not a.raw else 0):
            os.remove(f"{tg}.{p}")
        c = in_split(A["cost"], machine(), a.parts)
        total += c / len(a.names.split(","))
        print(f"{title(a)} {name}: {n // 4} windows of {ln} cycles from {win[0]} to {hi}, {len(A['rU'])} evals; work of all units "
              f"{c.sum():,.0f} TSC per cycle; {r['cycles'] / r['wall_sec']:,.0f} cycles/s, {time.time() - t0:.0f} s", flush=True)
    if a.verbose:
        inv = collections.defaultdict(list)
        for q, p in sp.unit_part.items():
            inv[p].append(q)
        for p in sorted(range(live(sp)), key=lambda p: -total[p]):
            print(f"  u{p:<3} {total[p]:8,.0f}  {', '.join(sorted(inv[p], key=len)[:3])}")


def alike(r, q):
    "Do two splits put nearly the same work together, and send as many messages in as many evals?"
    return r["K"] == q["K"] and r["msgs"] == q["msgs"] and r["evals"] == q.get("evals", r["evals"]) and moved(r["part"], q["part"], r["unit"], r["K"]) < 0.04


def cmd_search(a):
    P = paths(a.design, a.tag)
    sp = analysed(a.design, P["units"], True)
    A = load_traces(a.design, a.names.split(","))
    params = machine()
    rows = [json.loads(x) for x in open(P["meas"])] if os.path.exists(P["meas"]) and not a.fresh else []
    rows = [r for r in rows if len(r["part"]) == live(sp) and not r.get("variant")]
    corr = factors(sp, A, rows, params, P) if rows else None
    if a.verbose and rows:
        print("  work of the partitions, measured over replayed: " + "; ".join(os.path.basename(r["spec"])[:-5] + "".join(
            f" {f[r['part'].index(p)]:.2f}" for p in sorted(set(r["part"]))) for r, f in zip(rows, corr)))
    write_engine(sp, A, P["bin"], np.exp(np.log(corr).mean(axis=0)) if rows else None)
    bias = 1.0
    if rows:                                     # measured over replayed time, of the splits measured so far
        R = Replay(P["bin"])
        bias = math.exp(statistics.mean(math.log(r["wall"] / R(r["part"], params, r["K"])["wall"]) for r in rows))
        R.close()
    # (annealing on a part of the windows, at least four of each workload; the best candidates are replayed on all)
    stride = a.stride or max(1, min(len(A["rU"]) // 40000, len(A["wcyc"]) // len(a.names.split(",")) // 4))
    out = []
    for K in (range(2, a.parts + 1) if a.fewer else [a.parts]):
        seeds = [r["part"] for r in sorted(rows, key=lambda r: r["wall"]) if max(r["part"]) < K][:4]
        res, msg = search(P["bin"], params, K, a.effort, a.secs, a.threads, seeds, keep=a.keep, stride=stride, seed=a.seed)
        print(f"{title(a)} K={K}: {msg}; best replayed {res[0]['wall']:,.0f} TSC/cycle (work per partition {res[0]['bal']:,.0f}"
              + (f"; measured splits took {bias:.2f} of their replayed time" if rows else "") + "), "
              f"{res[0]['msgs']} messages, {res[0]['evals']} evals per cycle", flush=True)
        out += [dict(r, K=K) for r in res if not r["clash"]]     # (the others cannot run, see Engine::between)
    out.sort(key=lambda r: r["wall"])
    # candidates to build: the best one, then ones that differ from those taken in where the work lies or in the way the
    # partitions depend on each other; none that is expected to be clearly slower than what was measured
    best = min([r["wall"] for r in rows], default=math.inf)
    pick, most = [], (1 + a.slack) * best / bias
    done = [dict(r["pred"], part=r["part"], K=r["K"]) for r in rows]
    bad = [q for q in (json.load(open(P["bad"])) if os.path.exists(P["bad"]) else []) if len(q["part"]) == live(sp)]
    for r in out:
        if r["wall"] <= most and not any(alike(r, q) for q in done + bad + pick):
            pick.append(r)
            if len(pick) == a.top:
                break
    json.dump({"names": a.names, "all": out[:50], "pick": pick, "most": most}, open(P["cand"], "w"))
    if not pick:
        print(f"  nothing better expected: the fastest split measured takes {best:,.0f} TSC/cycle" if rows else "  no split found that can run")
    for r in pick:
        print(f"  {bias * r['wall']:9,.0f} TSC/cycle expected  busy {[round(x) for x in r['busy']]}  part {' '.join(map(str, r['part']))}")
    return len(pick)


def cmd_compile(a):
    P = paths(a.design, a.tag)
    sp = analysed(a.design, P["units"], True)
    tree = costs.Tree(a.design)
    built = json.load(open(P["built"])) if os.path.exists(P["built"]) else []
    have = {tuple(b["part"]) for b in built}
    rates = write_rates(a.design, a.names.split(","))
    cand = json.load(open(P["cand"]))
    todo, seen = list(cand["pick"]), cand["pick"] + [dict(b["pred"], part=b["part"], K=b["K"]) for b in built]
    while todo:
        r = todo.pop(0)
        if tuple(r["part"]) in have:
            continue
        f = os.path.join(P["dir"], named(f"a{a.tag}{len(built)}.json"))
        write_if_changed(f, json.dumps(spec_of(sp, tree, r["part"], f"tools/autosplit.py, workload {a.names}", rates=rates), indent=1))
        t0 = time.time()
        q = analysed(a.design, f)
        if q is None:
            bad = (json.load(open(P["bad"])) if os.path.exists(P["bad"]) else []) + [{k: r[k] for k in ("part", "K", "msgs", "evals")}]
            json.dump(bad, open(P["bad"], "w"))
            # (the best one of the others takes its place)
            todo += [x for x in cand["all"] if x["wall"] <= cand["most"] and not any(alike(x, y) for y in seen + bad)][:1]
            seen += todo[-1:]
            continue
        built.append({"spec": f, "exe": q.exe, "k": live(q), "part": r["part"], "map": part_map(sp, r["part"], q), "K": r["K"], "built_in": q.built_in,
                      "pred": {k: r[k] for k in ("wall", "busy", "evt", "msgs", "evals", "unit")}})
        json.dump(built, open(P["built"], "w"))
        print(f"{os.path.basename(f)}: {time.time() - t0:.0f} s", flush=True)
    gsplit.Elaborated.last = None


def cmd_measure(a):
    P = paths(a.design, a.tag)
    lo, hi = map(int, a.window.split(":"))
    names = a.names.split(",")
    rows = [json.loads(x) for x in open(P["meas"])] if os.path.exists(P["meas"]) and not a.again else []
    done = {r["spec"] for r in rows}
    todo = [b for b in json.load(open(P["built"])) if b["spec"] not in done] if os.path.exists(P["built"]) else []
    by = collections.defaultdict(dict)
    for name in names if todo else ():
        prepare(a, name)
        for b in todo:
            exact(a.design, b, name, hi, a.clock_ratio)
        walls = collections.defaultdict(list)
        for i in range(a.reps):
            for b in todo[i % len(todo):] + todo[:i % len(todo)]:
                walls[b["spec"]].append(run_split(a.design, b["exe"], b["k"], (lo, hi), a.clock_ratio)["wall"])
        for b in todo:
            # partitions wait for each other, so whatever else runs on one of the cores slows all of them down, up to 30% in a
            # run of a second. Again until the two fastest runs agree; the second one counts
            v, rs = walls[b["spec"]], []
            while len(v) < 2 or len(v) < 3 * a.reps and sorted(v)[1] > 1.03 * min(v):
                v.append(run_split(a.design, b["exe"], b["k"], (lo, hi), a.clock_ratio)["wall"])
            wall = sorted(v)[1]
            if wall > 1.03 * min(v):
                print(f"{os.path.basename(b['spec'])}: the two fastest of {len(v)} runs differ by {100 * (wall / min(v) - 1):.0f}%: this machine is not quiet, "
                      "and the search learns from these times", flush=True)
            while len(rs) < 2 or len(rs) < 5 and rs[1]["wall"] > 1.03 * rs[0]["wall"]:
                rs.append(run_split(a.design, b["exe"], b["k"], (lo, hi), a.clock_ratio, prof=True))
                rs.sort(key=lambda r: r["wall"])
            r = rs[0]
            r["pwall"] = r.pop("wall")
            f = os.path.join(P["dir"], named(f"fn{a.tag}"))
            run_split(a.design, b["exe"], b["k"], (lo, hi), a.clock_ratio, stat=f)
            q = analysed(a.design, b["spec"])
            r["fn"] = fn_times(q, [f"{f}.{p}" for p in range(q.k)])
            for p in range(q.k):
                os.remove(f"{f}.{p}")
            by[b["spec"]][name] = dict(r, wall=wall, walls=walls[b["spec"]])
    for b in todo:
        m = by[b["spec"]]
        mean = {k: np.mean([x[k] for x in m.values()], axis=0).tolist() for k in ("wall", "pwall", "busy", "idle", "hz", "msgs")}
        rows.append(dict(b, by=m, **mean))
    with open(P["meas"], "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    for r in sorted(rows, key=lambda r: r["wall"]):
        mb = [r["busy"][r["map"].index(q)] if q in r["map"] else 0.0 for q in range(r["K"])]
        hz = [f"{m['hz'] / m['wall']:,.0f}" for m in r["by"].values()]
        print(f"{os.path.basename(r['spec']):12} measured {r['wall']:9,.0f} TSC/cycle ({', '.join(hz)} cycles/s), replayed "
              f"{r['pred']['wall']:9,.0f} ({100 * (r['pred']['wall'] / r['wall'] - 1):+.0f}%); evals {[round(x) for x in mb]} "
              f"replayed {[round(x) for x in r['pred']['evt']]}; messages {r['msgs']:.0f} / {r['pred']['msgs']}")


def whole(a, sp, r):
    """The spec of a measured split with instances as units again that had been opened and lie in one partition: their logic is
    compiled from the source, which is a little faster than from the netlist. None if that is less than 1% of the design."""
    spec, tree = json.load(open(r["spec"])), costs.Tree(a.design)
    new = spec_of(sp, tree, r["part"], spec["from"], True, spec.get("rates"))
    own, inside = costs.static_costs(tree), lambda P, units: any(Q in units for Q in ancestors(tree, P + "."))
    gain = sum(c for P, c in own.items() if inside(P, new["units"]) and not inside(P, spec["units"])) / sum(own.values())
    print(f"{os.path.basename(r['spec'])}: {100 * gain:.1f}% of the design is logic of opened instances that lie in one partition", flush=True)
    return new if gain > 0.01 else None


def ungated(a, sp, r):
    """The spec of a measured split without the change gate in the partitions that hardly gain from it. Where all logic is always
    busy, the gate costs a few percent even if it leaves everything to Verilator's code. To find these partitions, the split runs
    with Verilator's code in all of them. From Verilator 5.050 on, that code is slower in a gated build than in one without a gate
    (the gate needs functions that these versions would inline), so that more partitions are worth a try."""
    lo, hi = map(int, a.window.split(":"))
    busy, q = [], analysed(a.design, r["spec"])
    for name in r["by"]:
        prepare(a, name)
        busy.append(min((run_split(a.design, r["exe"], r["k"], (lo, hi), a.clock_ratio, prof=True, gate="0") for _ in range(2)),
                        key=lambda x: x["wall"])["busy"])
    busy, of = np.mean(busy, axis=0), collections.defaultdict(list)
    for p in range(r["k"]):                      # (partitions with the same model stay alike)
        of[q.cls[p]].append(p)
    near = 1.3 if vr.vversion() >= (5, 50) else 1.1
    no = {p for ps in of.values() if all(busy[p] < near * r["busy"][p] for p in ps) for p in ps}
    print(f"{os.path.basename(r['spec'])}: evals {[round(x) for x in r['busy']]}, without gating {[round(x) for x in busy]}", flush=True)
    return dict(json.load(open(r["spec"])), ungated=sorted(u for u, p in q.unit_of.items() if p in no)) if no else None


def cmd_polish(a):
    """Two variants of the fastest split, which the replay cannot tell apart: whole instances, then fewer gates. Those that may pay
    are built, and timed by turns with the split that they come from. The faster one stays."""
    P = paths(a.design, a.tag)
    sp = analysed(a.design, P["units"], True)
    rows = [json.loads(x) for x in open(P["meas"])]
    best = min(rows, key=lambda r: r["wall"])
    if any("variant" in r and r["part"] == best["part"] for r in rows):
        return                                   # (done before)
    for mark, change in (("w", whole), ("u", ungated)):
        rows = [json.loads(x) for x in open(P["meas"])]
        r = min(rows, key=lambda r: r["wall"])
        spec = change(a, sp, r)
        if spec is None:
            continue
        f = r["spec"][:-5] + mark + ".json"
        write_if_changed(f, json.dumps(spec, indent=1))
        q = analysed(a.design, f)
        if q is None:
            continue
        built = [b for b in json.load(open(P["built"])) if b["spec"] != f]
        old = next(b for b in built if b["spec"] == r["spec"])
        built.append(dict(old, spec=f, exe=q.exe, k=live(q), built_in=q.built_in, map=part_map(sp, r["part"], q), variant=old.get("variant", "") + mark))
        json.dump(built, open(P["built"], "w"))
        with open(P["meas"], "w") as out:        # (both are measured now)
            out.writelines(json.dumps(x) + "\n" for x in rows if x is not r)
        gsplit.Elaborated.last = q = None
        cmd_measure(a)


def cmd_check(a):
    """The fastest measured split against monolithic Verilator: the outputs cycle by cycle, all registers at the end; copied to
    best.json."""
    P = paths(a.design, a.tag)
    r = min((json.loads(x) for x in open(P["meas"])), key=lambda r: r["wall"])
    f = os.path.join(P["dir"], named(f"best{a.tag}.json"))
    write_if_changed(f, open(r["spec"]).read())
    agrees(a, r["spec"])
    print(f"{f} ({os.path.basename(r['spec'])}): " + ", ".join(f"{m['hz'] / m['wall']:,.0f} cycles/s" + f" ({n_})" * (len(r["by"]) > 1)
                                                               for n_, m in r["by"].items()))


def agrees(a, spec):
    """Stops everything if a built split is not the same as monolithic Verilator in all workloads: its outputs, and its registers at the end."""
    n = a.cycles or int(a.window.split(":")[1])
    cmd = [sys.executable, gsplit.__file__, "xcheck", a.design, "inst:" + spec, str(n), "--threads", str(a.threads)] + ["--state"] * (not a.apart)
    for name in a.names.split(","):
        prepare(a, name)
        q = subprocess.run(cmd + (["--clock-ratio", a.clock_ratio] if a.clock_ratio else []), capture_output=True, text=True,
                           env=dict(os.environ, HDLPDES_NBAGATE="1"))
        out = [x for x in q.stdout.splitlines() if "monolithic" in x or "vs the recording" in x]
        regs = [x for x in q.stdout.splitlines() if "registers and memories compared" in x]
        print("\n".join(out + regs if out and (regs or a.apart) else [q.stdout[-500:] + q.stderr[-500:]]))
        if not regs and not a.apart or not out or not all("MATCH" in x and "MISMATCH" not in x for x in out) or any("DIFFER" in x for x in regs):
            sys.exit(f"the split does not match ({name})")
        if q.returncode:                         # (a register that no clock and no reset ever reaches keeps the value it began with)
            print("some registers differ: is one of them more than an uninitialized one?")


def cmd_dies(a, again=False):
    """The design with one partition for each die, and a recording of what the dies send each other in every workload. --dies: a die is an
    instance, or several (A+B). What belongs to none goes where it leaves the fewest bits to send. With --apart there is no program that has all
    dies: each has one of its own, and they run connected. With --recut these are the programs of an earlier cut. again: this is another split into
    dies than before, as resets are signals in it, and programs of an earlier cut do not fit."""
    if DIE:                                      # (only the program of one die: see there)
        undivided(a, json.load(open(os.path.join(out_dir(a.design), "kinds.json"))), DIE["no"])
        return
    dies, tree = [x.split("+") for x in a.dies.split(",") if x], costs.Tree(a.design)
    if len(dies) < 2:
        sys.exit("--dies A,B,...: which are the dies?")
    if a.hosts and len(a.hosts) != len(dies):
        sys.exit(f"--hosts: {len(a.hosts)} computers for {len(dies)} dies")
    lost = [x for xs in dies for x in xs if x not in tree.mod]
    if lost:
        sys.exit(f"{a.design}: no instance {', '.join(lost)}")
    f, (lo, hi) = os.path.join(out_dir(a.design), "dies.json"), map(int, a.window.split(":"))

    def followed(why):
        assert "exact_resets" not in spec, why
        print(f"{why}\n{a.design}: resets are signals like any other from here on", flush=True)
        write_if_changed(f, json.dumps(dict(spec, exact_resets=True), indent=1))
        return cmd_dies(a, True)
    spec = {"units": {x: i for i, xs in enumerate(dies) for x in xs}, "record": True}
    if a.exact_resets or os.path.exists(f) and json.load(open(f)).get("exact_resets"):
        spec["exact_resets"] = True
    write_if_changed(f, json.dumps(spec, indent=1))
    t0 = time.time()
    sp = analysed(a.design, f, program=not a.apart)
    if sp is None:
        sys.exit(f"{a.design}: these dies cannot be simulated apart")
    gsplit.Elaborated.last = None                # (the simulators need the memory)
    if a.apart and not a.recut and sp.laxreset:  # (see gsplit.py, 6.)
        return followed(f"{a.design}: a die has asynchronous resets from another one, and nobody will compare these programs with monolithic Verilator")
    back = {p: q for q, p in sp.unit_of.items()}
    if len(back) < len(dies):
        sys.exit(f"{a.design}: nobody reads what {' and '.join('+'.join(x) for q, x in enumerate(dies) if q not in sp.unit_of)} put(s) out")
    bits_ = {(back[ch["src"]], back[ch["dst"]]): 0 for ch in sp.chans}
    for ch in sp.chans:
        bits_[back[ch["src"]], back[ch["dst"]]] += ch["bits"]
    print(f"{a.design}: {sp.k} dies ({sp.nclasses} distinct), {time.time() - t0:.0f} s; bits between them: " + ", ".join(f"{x}->{y} {n}" for (x, y), n in sorted(bits_.items()) if x != y), flush=True)
    who = {}
    for q, xs in enumerate(dies):                # (names of files)
        x = re.sub(r"[^A-Za-z0-9]+", "_", xs[0]).strip("_") + ("_" + hashlib.sha1("+".join(xs).encode()).hexdigest()[:4] if len(xs) > 1 else "")
        who[q] = x if x not in who.values() else f"{x}_{q}"
    each = every_die(a)[2] if a.recut and not again else []
    x = {"names": [who[q] for q in range(len(dies))], "spec": spec_of(sp, tree, [back[p] for p in range(sp.k)], "tools/autosplit.py dies"), "dir": sp.dir, "lax": sp.laxreset,
         "kinds": [], "busy": {}}
    kinds = os.path.join(out_dir(a.design), "kinds.json")
    json.dump(x, open(kinds, "w"), indent=1)
    names, busy = a.names.split(","), np.zeros(sp.k)
    if a.apart and not each:
        t0 = time.time()
        if a.hosts:
            first = {sp.cls[sp.unit_of[q]]: q for q in reversed(range(len(dies)))}
            there(a, "dies", [(a.hosts[q], who[q]) for q in sorted(first.values())])
        each = [undivided(a, x, q) for q in range(len(dies))]
        linked(a, x, each)
        print(f"{a.design}: {len(each)} programs, one for each die, {time.time() - t0:.0f} s", flush=True)
    for name in names:
        prepare(a, name)
        t0, d = time.time(), os.path.join(sp.dir, f"rec_{name}")
        ratios = list(vr.ratio_args(a.design, a.clock_ratio))
        have = open(f"{d}/run").read().split() if os.path.exists(f"{d}/run") and gsplit.fresh(f"{d}/run", [b.exe for b in each or [sp]]) else [0, 0]
        if int(have[1]) < hi or ratios and have[3:] != ratios:
            try:
                if a.apart:
                    recorded_apart(a, x, each, name, d)
                else:
                    exact(a.design, {"spec": f, "exe": sp.exe, "k": min(sp.k, a.threads), "laxreset": sp.laxreset, "built_in": sp.built_in,
                                     "env": {"HDLPDES_RECORD": d}}, name, hi, a.clock_ratio)
            except LateReset as e:
                shutil.rmtree(d, ignore_errors=True)
                if sp.exact_resets:
                    raise
                return followed(e)
        if a.apart:
            out = together_(a, each, hi, {"HDLPDES_PROF": "1", "HDLPDES_WARM": str(lo)}, "-")
            now = [sum(busy_(profile(y, live(b))[0], json.loads(y[-1])["cycles"])) for b, (y, _) in zip(each, out)]
        else:
            now = run_split(a.design, sp.exe, sp.k, (lo, hi), a.clock_ratio, min(sp.k, a.threads), prof=True)["busy"]
            now = [now[sp.unit_of[q]] for q in range(len(dies))]
        busy += np.array(now) / len(names)
        print(f"{a.design} {name}: {hi} cycles recorded, {f'by {len(each)} programs and not compared with monolithic Verilator' if a.apart else 'equal to monolithic Verilator'}; "
              f"{sum(os.path.getsize(os.path.join(d, y)) for y in os.listdir(d)) / 1e6:,.1f} MB, {time.time() - t0:.0f} s", flush=True)
    # dies with the same model are cut alike: as the busiest one of them
    alike_ = collections.defaultdict(list)
    for q in sorted(range(len(dies)), key=lambda q: -busy[q]):
        alike_[sp.cls[sp.unit_of[q]]].append(q)
    json.dump(dict(x, kinds=[*alike_.values()], busy=dict(enumerate(busy))), open(kinds, "w"), indent=1)
    for qs in alike_.values():
        print(f"  {who[qs[0]]}: {busy[qs[0]]:,.0f} TSC per cycle" + (f"; the same model: {', '.join(who[q] + f' {busy[q]:,.0f}' for q in qs[1:])}" if qs[1:] else ""))


def undivided(a, x, q):
    "The program of die q in which it is one partition, as in the split into dies."
    use_die(a, x["names"][q])
    spec = {k: {P: 0 for P, p in x["spec"].get(k, {}).items() if p == q} for k in ("units", "glue", "expand")}
    others(a.design, spec, 1, False)
    if x["spec"].get("exact_resets"):
        spec["exact_resets"] = True
    f = os.path.join(out_dir(a.design), named("whole.json"))
    write_if_changed(f, json.dumps({k: v for k, v in spec.items() if v}, indent=1))
    sp = analysed(a.design, f)
    gsplit.Elaborated.last = None
    if sp is None:
        sys.exit(f"{title(a)}: cannot be simulated in a program of its own")
    use_die(a, None)
    return sp


def recorded_apart(a, x, built, name, d):
    """The recording d of a workload, made by programs of the single dies that run connected."""
    hi = int(a.window.split(":")[1])
    shutil.rmtree(d, ignore_errors=True)
    out = [together_(a, built, hi, {"HDLPDES_RECORD": d, "HDLPDES_SUM": "1"}, "-")]
    notes = [f"{n}: {y}" for n, (_, e) in zip(x["names"], out[0]) for y in e.splitlines() if y.startswith("note:")]
    if any("another partition asserted a reset" in y for y in notes):
        raise LateReset("\n".join(notes))
    print("\n".join(notes), end="\n" * bool(notes))
    parts = sorted(glob.glob(f"{d}/run.*"))
    runs = {open(y).read() for y in parts}
    if len(parts) != len(built) or len(runs) != 1:
        sys.exit(f"{d}: not the recordings of {len(built)} dies that ran together")
    # (the checksums of the outputs: each program has those of its die, and zeros)
    functools.reduce(np.bitwise_or, (np.fromfile(y.replace("run.", "po."), np.uint64) for y in parts)).tofile(f"{d}/po")
    open(f"{d}/run", "w").write(runs.pop())
    for y in parts:
        os.remove(y)
        os.remove(y.replace("run.", "po."))
    out.append(together_(a, built, hi, {"HDLPDES_SUM": "1", "HDLPDES_PLAY": d}, "-"))
    if len({json.dumps([json.loads(y[-1])["sums"] for y, _ in r]) for r in out}) > 1:
        sys.exit(f"{a.design}: NOT EXACT in workload {name}: dies publish other values when nothing is recorded")


def there(a, command, todo):
    """A step of this program for single dies on other computers, with the options of this run: todo is [(host, name of the die)]. The hosts work at
    the same time (one after the other if --prepare selects one of several workloads, as they have the same files)."""
    i, one, bad, late = a.argv.index(a.command), threading.Lock(), [], []

    def work(h):
        for name in [n for x, n in todo if x == h]:
            with one if a.prepare and "," in a.names else contextlib.nullcontext():
                code = connect.command(h, ["python3", os.path.abspath(__file__), *a.argv[:i], command, *a.argv[i + 1:], "--die", name, "--hosts", ""],
                                       lambda x: print(f"{name}@{h}: {x}", end="", flush=True))
                if code:
                    (late if code == LateReset.CODE else bad).append(f"{name} on {h}")
    ts = [threading.Thread(target=work, args=(h,)) for h in dict.fromkeys(h for h, _ in todo)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    if bad or late:
        raise (SystemExit if bad else LateReset)(f"{a.design}: {command} failed for {', '.join(bad + late)}")


def use_die(a, name):
    """From here on everything is about this die (None: the design), and the others are played."""
    global DIE
    DIE = None
    os.environ.pop("HDLPDES_PLAY", None)
    if name:
        f = os.path.join(out_dir(a.design), "kinds.json")
        if not os.path.exists(f):
            sys.exit(f"{a.design}: first the command dies")
        x = json.load(open(f))
        if name not in x["names"]:
            sys.exit(f"{a.design}: which die? {', '.join(x['names'])}")
        no = x["names"].index(name)
        DIE = {"name": name, "no": no, "others": [q for q in range(len(x["names"])) if q != no], "spec": x["spec"], "dir": x["dir"], "lax": x["lax"]}


def renamed(sp, p, r):
    """What is called x in partition p of the split into dies: a function that says how the same is called in partition r, which has the same
    model (None: it does not know)."""
    rep = re.compile(r"\$rep\d+$")
    at = {rep.sub("", x): rep.sub("", sp.cells[r][i]) for i, x in sp.cells[p].items()}
    net = {x: sp.nets[r][i] for i, x in sp.nets[p].items()}
    net.update((x, next(y for (q, y), c in sp.pname.items() if q == r and c == b)) for (q, x), b in sp.pname.items() if q == p and p != r)

    def name(x):
        if p == r:
            return x
        u = next((".".join(w[:i]) for w in [x.split(".")] for i in range(len(w), 0, -1) if ".".join(w[:i]) in at), None)
        return at[u] + x[len(u):] if u else net.get(x)
    return name


def joined_rates(design, tabs):
    """One table of change rates from several: [(file, function that renames its signals)]. Returns its name."""
    out, sets, of, cycles = {"rates": {}}, {}, {}, set()
    for f, name in tabs:
        tab = json.loads(gzip.open(os.path.join(out_dir(design), f)).read())
        out["workloads"] = tab["workloads"]
        cycles.add(tab.get("cycles"))
        for x, v in tab["rates"].items():
            y = name(x)
            if y:
                out["rates"][y] = [*map(max, v, out["rates"].get(y, v))]
                if x in tab.get("changed", ()):
                    of.setdefault(y, sets.setdefault(tab["sets"][tab["changed"][x]], len(sets)))
    if len(cycles) == 1 and None not in cycles:
        out.update(cycles=cycles.pop(), sets=list(sets), changed=of)
    return keep_rates(design, out)


def flop_keys(sp, cn):
    "The names under which a spec can have a flip-flop of flattened logic (gsplit.Split._place), the closest one first."
    nm, i = sp.glue_name.get(cn, (cn, 0))
    return f"{nm}[{i}]", nm, cn, cn.replace("$flatten", "").replace("\\", ""), "@" + gsplit.cell_path(cn)


def part_of(spec):
    "The entries of a spec for the die that it takes apart, with the numbers of its partitions from 0 on: {units, glue, expand, ungated}, how many these are."
    other = {int(q) for q in spec["play"]["parts"]}
    no = {q: i for i, q in enumerate(sorted({q for k in ("units", "glue", "expand") for q in spec.get(k, {}).values()} - other))}
    out = {k: {x: no[q] for x, q in spec.get(k, {}).items() if q in no} for k in ("units", "glue", "expand")}
    return dict(out, ungated=[no[q] for q in spec.get("ungated", ()) if q in no]), len(no)


def same_cut(a, x, sp, r, q):
    """Die q is cut as die r, which has the same model: writes its spec. What is called x in die r has another name in die q; for the flip-flops
    between the instances that make up the dies, this goes by their nets. sp: the split into dies."""
    d = out_dir(a.design)
    b = json.load(open(os.path.join(d, f"{x['names'][r]}_best{a.tag}.json")))
    pr, p = sp.unit_of[r], sp.unit_of[q]
    name, mine = renamed(sp, pr, p), {P for P, v in sp.unit_part.items() if v == pr}
    own, n = part_of(b)
    within = lambda P: any(f"{P}.".startswith(f"{Q}.") for Q in mine)  # noqa: E731
    spec = {"units": {name(P): v for P, v in own["units"].items()}, "from": f"{b['from']}, as {x['names'][r]}", "glue": {}, "expand": {}}
    for y, v in own["glue"].items():
        y, at = y.replace("$flatten", "").replace("\\", ""), "@" * y.startswith("@")
        if within(gsplit.cell_path(y) if "$" in y else y[len(at):]):
            spec["glue"][at + name(y[len(at):])] = v
    cell = {sp.glue_name.get(cn, (cn, 0)): cn for cn, v in sp.glue_seq.items() if v == pr}
    back, flat = {name(nm): nm for nm, _ in cell}, {}
    for cn in (cn for cn, v in sp.glue_seq.items() if v == p):
        nm, i = sp.glue_name.get(cn, (cn, 0))
        c = cell.get((back.get(nm), i))
        k = c and next((k for k in flop_keys(sp, c) if k in own["glue"]), None)
        if k:
            flat[cn] = own["glue"][k]
    spec["glue"].update(flops(flat, sp.glue_name))
    first = min([*own["units"].values(), 0])
    for P, v in own["expand"].items():
        if within(P):
            spec["expand"][name(P)] = v
    spec["expand"].update((P, first) for P, v in x["spec"].get("expand", {}).items() if v == q)
    spec = {k: v for k, v in spec.items() if v}
    use_die(a, x["names"][q])
    others(a.design, spec, n, False)
    spec["dup"] = sorted({*spec.get("dup", ()), *(name(P) or P for P in b.get("dup", ()))})
    for k, v in (("exact_resets", b.get("exact_resets")), ("ungated", own["ungated"]), ("rates", b.get("rates") and joined_rates(a.design, [(b["rates"], name)]))):
        if v:
            spec[k] = v
    f = os.path.join(d, named(f"best{a.tag}.json"))
    write_if_changed(f, json.dumps({k: v for k, v in spec.items() if v}, indent=1))
    return f


def every_die(a):
    """The splits of all dies: that of the busiest one of each kind for the others of its kind too. Returns (kinds.json, [spec], [built split]), by
    the numbers of the dies."""
    d = out_dir(a.design)
    if not os.path.exists(f"{d}/kinds.json"):
        sys.exit(f"{a.design}: first the command dies")
    x = json.load(open(f"{d}/kinds.json"))
    use_die(a, None)
    sp, f, built = analysed(a.design, f"{d}/dies.json", program=False), {}, {}
    for kind in x["kinds"]:
        for q in kind:
            use_die(a, x["names"][q])
            if q == kind[0]:
                f[q] = os.path.join(d, named(f"best{a.tag}.json"))
                if not os.path.exists(f[q]):
                    sys.exit(f"{title(a)}: not cut yet (run --die {DIE['name']})")
            else:
                f[q] = same_cut(a, x, sp, kind[0], q)
            built[q] = analysed(a.design, f[q])
            gsplit.Elaborated.last = None
            if built[q] is None:
                sys.exit(f"{title(a)}: cannot be cut as {x['names'][kind[0]]}")
    use_die(a, None)
    n = range(len(f))
    return x, [f[q] for q in n], [built[q] for q in n]


def alone(a, x):
    "What was measured of the dies that were cut, each alone: {number of the die: row of measured.jsonl}."
    f = lambda q: os.path.join(out_dir(a.design), f"{x['names'][q]}_measured{a.tag}.jsonl")  # noqa: E731
    out = {kind[0]: min((json.loads(y) for y in open(f(kind[0]))), key=lambda r: r["wall"]) for kind in x["kinds"]}
    for kind in x["kinds"]:
        m = out[kind[0]]
        print(f"  {' '.join(x['names'][i] for i in kind)}: {m['hz'] / m['wall']:,.0f} cycles/s with the other dies played ({m['wall']:,.0f} TSC/cycle)")
    return out


def cmd_join(a):
    """The design put together from the splits of its dies, in one program: all partitions of all dies, one die after the other. It is compared with
    monolithic Verilator, and timed if there is a CPU for every partition."""
    d, t0 = out_dir(a.design), time.time()
    x, files, _ = every_die(a)
    sp, spec = analysed(a.design, f"{d}/dies.json", program=False), {"units": {}, "from": "tools/autosplit.py join, workload " + a.names, "whole": True, "glue": {}, "expand": {}}
    glue, dup, ungated, machines, tabs, n, lost = {}, set(), [], [], [], 0, []
    for q, f in enumerate(files):
        b = json.load(open(f))
        own, k = part_of(b)
        for P, v in own["units"].items():
            spec["units"][P] = n + v
        for P, v in own["expand"].items():
            spec["expand"].setdefault(P, n + v)
        # (flip-flops between the instances that make up the dies: one by one, since several dies have some of an instance)
        mine = [cn for cn, v in sp.glue_seq.items() if v == sp.unit_of[q]]
        above = {"@" + gsplit.cell_path(cn) for cn in mine} | {k_ for cn in mine for k_ in flop_keys(sp, cn)}
        spec["glue"].update((y, n + v) for y, v in own["glue"].items() if y not in above)
        for cn in mine:
            y = next((y for y in flop_keys(sp, cn) if y in own["glue"]), None)
            if y:
                glue[cn] = n + own["glue"][y]
            else:
                lost.append(cn)
        dup |= set(b.get("dup", ()))
        ungated += [n + v for v in own["ungated"]]
        if b.get("exact_resets"):
            spec["exact_resets"] = True
        if b.get("rates"):
            tabs.append((b["rates"], lambda y: y))
        n += k
        machines += [q] * k
    spec["glue"].update(flops(glue, sp.glue_name))
    spec.update(dup=sorted(dup), ungated=ungated, machines=machines, **({"rates": joined_rates(a.design, tabs)} if tabs else {}))
    f = f"{d}/joined{a.tag}.json"
    write_if_changed(f, json.dumps({k: v for k, v in spec.items() if v}, indent=1))
    if lost:
        print(f"{a.design}: {len(lost)} flip-flop(s) between the dies go where they have the most connections ({', '.join(lost[:3])})")
    q = analysed(a.design, f)
    if q is None:
        sys.exit(f"{a.design}: the splits of the dies cannot run in one program")
    gsplit.Elaborated.last = None
    print(f"{a.design}: {len(files)} dies in {q.k} partitions ({q.nclasses} distinct), {time.time() - t0:.0f} s", flush=True)
    for note in q.notes:
        if "fit no flip-flop" in note:
            print(f"  {note}")
    lo, hi = map(int, a.window.split(":"))
    b = {"spec": f, "exe": q.exe, "k": min(q.k, a.threads), "laxreset": q.laxreset, "built_in": q.built_in}
    for name in a.names.split(","):
        prepare(a, name)
        exact(a.design, b, name, hi, a.clock_ratio)
    agrees(a, f)
    m = max(alone(a, x).values(), key=lambda m: m["wall"])
    if q.k > a.threads:
        print(f"{f}: {q.k} partitions, and {a.threads} CPUs here: not timed")
        return
    runs = []
    for name in a.names.split(","):
        prepare(a, name)
        runs.append(sorted(run_split(a.design, q.exe, q.k, (lo, hi), a.clock_ratio)["wall"] for _ in range(max(3, a.reps)))[1])
    w = float(np.mean(runs))
    print(f"{f}: {m['hz'] / w:,.0f} cycles/s with all dies in one program ({w:,.0f} TSC/cycle), {100 * (w / m['wall'] - 1):+.0f}% time compared with the slowest die alone")


def together_(a, built, cycles, env, po):
    """One run of the programs of all dies, connected (here, or on --hosts): [(the lines that it printed, stderr)]. env: more of the environment, for every one of them."""
    if a.hosts and len(a.hosts) != len(built):
        sys.exit(f"--hosts: {len(a.hosts)} computers for {len(built)} dies")
    dies = [{"cmd": [b.exe, str(cycles), "1", po, str(live(b)), *vr.ratio_args(a.design, a.clock_ratio)], "threads": live(b),
             **{k: list(v) for k, v in json.load(open(os.path.join(b.dir, "links.json"))).items() if k in ("gives", "needs")}} for b in built]
    try:
        return [(x.strip().splitlines(), e) for x, e in connect.run(dies, {"HDLPDES_NBAGATE": "1", **env}, a.hosts)]
    except connect.Failed as e:
        sys.exit(f"{a.design}: {os.path.basename(built[e.die].dir) if e.die is not None else 'a connection'} failed ({e.code}) in a run of all dies:\n{str(e)[-3000:]}")


def linked(a, x, built):
    "Stops if the program of a die needs something from another die that the program of that one does not have."
    io = [json.load(open(os.path.join(b.dir, "links.json"))) for b in built]
    of = {v["die"]: x["names"][q] for q, v in enumerate(io)}
    if miss := set(range(io[0]["pos"])) - {i for v in io for n, k in v["po"] for i in range(n, n + k)}:
        sys.exit(f"{a.design}: no program puts out {len(miss)} bit(s) of the primary outputs (the first one is no. {min(miss)})")
    for v in io:
        for ci, names in v["lost"].items():
            if ci not in v["gives"]:             # (see boundary.link)
                sys.exit(f"{a.design}: {of[v['die']]} exchanges {len(names)} bit(s) with dies that it had nothing to do with in the recording ({', '.join(names[:5])})")
        for ci, runs in v["needs"].items():
            got = {i for w in io for off, n in w["gives"].get(ci, ()) for i in range(off, off + n)}
            miss = [i for off, n in runs for i in range(off, off + n) if i not in got]
            if miss:
                sys.exit(f"{a.design}: {of[v['die']]} needs {len(miss)} bit(s) of channel {ci} that the program of the other die does not have"
                         + f" ({', '.join([y for w in io for y in w['lost'].get(ci, ())][:5])})")


def cmd_connect(a):
    """All dies at once, each in the program that was built for it alone, connected by rings in shared memory, and by TCP between --hosts. All that the
    dies send each other and the primary outputs are compared with the recording. Timed if there is a CPU for every partition."""
    x, _, built = every_die(a)
    lo, hi = map(int, a.window.split(":"))
    linked(a, x, built)
    k, at = sum(map(live, built)), a.hosts or [""] * len(built)
    last = lambda out: [json.loads(y[-1]) for y, _ in out]  # noqa: E731
    for name in a.names.split(","):
        prepare(a, name)
        for po in "+-":
            r = last(together_(a, built, hi, {"HDLPDES_PLAY": os.path.join(x["dir"], f"rec_{name}"), "HDLPDES_SUM": "1"}, po))
        print(f"{a.design} {name}: {len(built)} programs, one for each die, {k} partitions{f' on {len(set(at))} computers' if a.hosts else ''}, {r[0]['cycles']} cycles: "
              "the same as in the recording", flush=True)
    m = max(alone(a, x).values(), key=lambda m: m["wall"] / m["hz"])
    if max(sum(live(b) for b, h in zip(built, at) if h == g) for g in at) > a.threads:
        print(f"{a.design}: {k} partitions, and {a.threads} CPUs here: not timed")
        return
    runs = []                                    # (seconds per cycle: clocks can differ)
    for name in a.names.split(","):
        prepare(a, name)
        runs.append(sorted(max(r["wall_sec"] / r["cycles"] for r in last(together_(a, built, hi, {"HDLPDES_WARM": str(lo)}, "-"))) for _ in range(max(3, a.reps)))[1])
    w = float(np.mean(runs))
    print(f"{a.design}: {1 / w:,.0f} cycles/s with all dies, each in a program of its own ({w * m['hz']:,.0f} TSC/cycle), "
          f"{100 * (w * m['hz'] / m['wall'] - 1):+.0f}% time compared with the slowest die alone")


def cmd_run(a):
    """Everything; with --dies for one die after the other, and then the whole design put together from them. With --hosts, each kind of die is cut on the
    computer of its busiest die, all at the same time."""
    if not a.dies or DIE:
        return run(a)
    for again in (False, True):
        cmd_dies(a, again)
        x = json.load(open(os.path.join(out_dir(a.design), "kinds.json")))
        first = [kind[0] for kind in x["kinds"]]
        try:
            if a.hosts:
                there(a, "run", [(a.hosts[q], x["names"][q]) for q in first])
            for q in first if not a.hosts else ():
                use_die(a, x["names"][q])
                a.refine = False
                run(a)
            break
        except LateReset as e:
            use_die(a, None)
            if not x["lax"] or again:
                raise
            print(f"{e}\n{a.design}: once more, with resets as signals like any other", flush=True)
            a.exact_resets = True
    cmd_connect(a)


def run(a):
    """The units are chosen twice: by static costs for a first trace, then by the costs measured in it."""
    f, meas = paths(a.design)["units"], paths(a.design, a.tag)["meas"]
    if a.recut and os.path.exists(meas):         # (times in another recording)
        os.replace(meas, meas + ".old")
    cmd_units(a)
    cmd_build(a)
    cmd_trace(a)
    old, a.refine = open(f).read(), True
    cmd_units(a)
    if open(f).read() != old:
        cmd_build(a)
        cmd_trace(a)
    if a.rounds < 1:                             # (all that `scale` needs, with units for as many cores as --parts says)
        return

    def fastest():
        f = paths(a.design, a.tag)["meas"]       # (of the units of today)
        return min((json.loads(x)["wall"] for x in open(f)), default=math.inf) if os.path.exists(f) else math.inf
    best = math.inf
    for i in range(a.rounds):                    # (every round corrects the replay; after the third one only as long as that pays)
        if not cmd_search(a):
            break
        cmd_compile(a)
        cmd_measure(a)
        now = fastest()
        if i > 1 and now > 0.99 * best:
            break
        best = now
    if fastest() == math.inf:                    # (what an earlier run has measured counts as well)
        sys.exit(f"{a.design}: none of the splits that the search has found can run")
    cmd_polish(a)
    cmd_check(a)


def cmd_scale(a):
    """What other computers would bring, by the replay alone: a search for each shape, MACHINESxCORES, on the trace and with the
    corrections of the splits measured here. Nothing is built. The specs are kept as DESIGN/scale_SHAPE.json, for HDLPDES_PROCS."""
    P = paths(a.design, a.tag)
    sp = analysed(a.design, P["units"], True)
    names = a.names.split(",")
    A, params, tree, rates = load_traces(a.design, names), machine(), costs.Tree(a.design), write_rates(a.design, names)
    rows = [json.loads(x) for x in open(P["meas"])] if os.path.exists(P["meas"]) else []
    rows = [r for r in rows if len(r["part"]) == live(sp) and not r.get("variant")]
    f, dies, fix = P["bin"] + ".scale" + "d" * bool(a.dies), [x.split("+") for x in a.dies.split(",") if x], None
    if dies:                                     # (a unit with parts of several dies goes where most of its instances are)
        on = collections.defaultdict(collections.Counter)
        for x, q in [*sp.unit_part.items(), *((gsplit.cell_path(cn), q) for cn, q in sp.glue_seq.items())]:
            for i, die in enumerate(dies):
                on[q][i] += inside(x, die)
        fix = [-2 - on[q].most_common(1)[0][0] if any(on[q].values()) else -1 for q in range(sp.k)]
    write_engine(sp, A, f, np.exp(np.log(factors(sp, A, rows, params, P)).mean(axis=0)) if rows else None, fix)
    R, stride = Replay(f), max(1, min(len(A["rU"]) // 40000, len(A["wcyc"]) // len(names) // 4))
    for size in map(float, a.sizes.split(",")):
        one = R([0] * live(sp), dict(params, size=size), 1)["wall"]
        print(f"{a.design}" + f", {size:g} times the work" * (size != 1) + f": one core {one:,.0f} TSC/cycle, the largest unit {100 * max(R([0] * live(sp), params, 1)['unit']) / sum(R([0] * live(sp), params, 1)['unit']):.1f}% of the work")
        for shape in a.shapes.split(","):
            M, C = map(int, shape.split("x"))
            if dies and M != len(dies):
                sys.exit(f"--dies names {len(dies)} instances for {M} machines")
            for link in map(float, a.link.split(",") if M > 1 else ["0"]):
                par = dict(params, M=M, link=link, post=a.post, size=size, rest=a.rest)
                seeds = [r["part"] for r in sorted(rows, key=lambda r: r["wall"]) if max(r["part"]) < M * C][:4]
                res, msg = search(f, par, M * C, a.effort, a.secs, a.threads, seeds, keep=2, stride=stride, seed=a.seed)
                r = next(r for r in res if not r["clash"])
                spec = spec_of(sp, tree, r["part"], f"tools/autosplit.py scale {shape}, workload {a.names}", rates=rates)
                if M > 1:
                    spec["machines"] = [p // C for p in range(M * C)]
                if not a.rest:                   # (the runtime cannot do that)
                    write_if_changed(os.path.join(P["dir"], named(f"scale_{shape}") + f"_{link:g}us" * (M > 1) + f"_{size:g}times" * (size != 1) + "_dies" * bool(dies) + ".json"), json.dumps(spec, indent=1))
                print(f"  {shape}" + f", {link:g} µs apart" * (M > 1) + f": {r['wall']:,.0f} TSC/cycle, {one / r['wall']:.2f} times one core; busy {100 * r['bal'] / r['wall']:.0f}%, "
                      f"{r['msgs']} messages, {r['evals']} evals", flush=True)
    R.close()
    os.remove(f)


def cmd_calibrate(a):
    """Machine constants from every split measured on this machine with this Verilator, of any design
    (build/auto/*/measured*.jsonl): the cost of an eval that does nothing from the time in evals that is not in functions,
    then the costs of the messages from the times the partitions were busy and the time per cycle."""
    par = machine(False)
    D = []
    for d in sorted(os.listdir(OUT)):
        m = re.fullmatch(r"(.*?)((?:_v\d+)?)", d)
        if m.group(2) != vr.vtag() or not os.path.isdir(os.path.join(OUT, d)):
            continue
        d = m.group(1)
        for f in sorted(x for x in os.listdir(out_dir(d)) if re.fullmatch(r"measured.*\.jsonl", x)):
            rows = [json.loads(x) for x in open(os.path.join(out_dir(d), f))]
            rows = [r for r in rows if "by" in r and not r.get("variant")]
            if rows:
                D.append((d, f[8:-6], rows))
    if not D:
        sys.exit("nothing measured yet")
    X = [(m["busy"][p] / m["nev"][p] - fn, nin) for _, _, rows in D for r in rows for m in r["by"].values() for p, (fn, nin) in enumerate(m["fn"])
         if m["nev"][p] > 0 and fn is not None]
    y, n = np.array([x[0] for x in X]), np.array([x[1] for x in X], float)
    c = lad(np.stack([np.ones(len(X)), n], 1), y)
    par["fix"], par["cin"] = float(max(30, c[0])), float(max(0, c[1]))
    print(f"an eval that does nothing: {c[0]:.0f} TSC + {c[1]:.1f} per input ({len(X)} partitions, median error {np.median(np.abs(y - c[0] - c[1] * n)):.0f})")
    # the work of the partitions: how far is it from that with warm caches, towards that with cold ones? The further, the more
    # there is to fetch in a cycle
    W, got = [], []
    for d, tag, rows in D:
        P = paths(d, tag)
        sp = analysed(d, P["units"], True)
        names, f = json.load(open(P["cand"]))["names"].split(","), P["bin"] + ".cal"
        got.append((d, P, rows, sp, load_traces(d, names)))
        for n in names:
            write_engine(sp, load_traces(d, [n]), f)
            R = Replay(f)
            for r in rows:
                w, c = (np.bincount(r["part"], R(r["part"], dict(par, cold=x, cold1=x), r["K"])["unit"], r["K"]) for x in (0.0, 1.0))
                W.append(np.stack([c - w, in_place(r, par, [n]) - w, np.full(r["K"], 1 / r["by"][n]["wall"])], 1))
            R.close()
    W = np.concatenate(W)

    def off(big):
        s = W[:, 0] ** 2 / (W[:, 0] ** 2 + big ** 2)
        X = np.stack([W[:, 0] * (1 - s), W[:, 0] * s], 1) * W[:, 2:]
        c = np.clip(lad(X, W[:, 1] * W[:, 2], floor=1e-3), 0, 1.5)
        return float(np.abs(W[:, 1] * W[:, 2] - X @ c).mean()), c
    par["big"] = float(min(2.0 ** np.arange(10, 18, 0.25), key=lambda b: off(b)[0]))
    par["cold"], par["cold1"] = (float(x) for x in off(par["big"])[1])
    print(f"work of a partition: that with warm caches + {par['cold']:.2f} to {par['cold1']:.2f} (cold - warm), half way at {par['big']:,.0f} TSC per cycle "
          f"({len(W)} partitions, mean error {100 * off(par['big'])[0]:.1f}% of the time per cycle)")
    S = []
    for d, P, rows, sp, A in got:                # with the work as it was measured, what is left are the messages
        f = P["bin"] + ".cal"
        for r, x in zip(rows, factors(sp, A, rows, par, P)):
            write_engine(sp, A, f, x)
            S.append((d, Replay(f), r))
        os.remove(f)                             # (the engines have read it)

    prior = dict(par)

    def loss(q, show=False):                     # (what the measurements hardly determine stays near its first value)
        tot = 0.0
        for d, R, r in S:
            e = R(r["part"], q, r["K"])
            x = math.log(e["wall"] / r["wall"])
            b = [(e["busy"][c] - (r["pwall"] - r["idle"][p])) / r["pwall"] for p, c in enumerate(r["map"])]
            tot += x * x + 0.5 * sum(v * v for v in b) / len(b)
            if show:
                print(f"  {d:14} {os.path.basename(r['spec']):10} measured {r['wall']:9,.0f} replayed {e['wall']:9,.0f} ({100 * (e['wall'] / r['wall'] - 1):+.0f}%)  "
                      f"busy {[round(r['pwall'] - x) for x in r['idle']]} / {[round(e['busy'][c]) for c in r['map']]}")
        return tot / len(S) + 0.0004 * sum(math.log(q[k] / prior[k]) ** 2 for k in FITTED)
    best = loss(par)
    print(f"message costs: error {best:.4f} with {({k: round(v, 1) for k, v in par.items()})}")
    step = 1.6
    while step > 1.05:
        better = False
        for k in FITTED:
            for z in (step, 1 / step):
                q = dict(par, **{k: par[k] * z})
                v = loss(q)
                if v < best * 0.999:
                    best, par, better = v, q, True
                    break
        if not better:
            step = math.sqrt(step)
    print(f"message costs: error {best:.4f} with {({k: round(v, 1) for k, v in par.items()})}")
    loss(par, True)
    for _, R, _ in S:
        R.close()
    json.dump({k: round(v, 2) for k, v in par.items()}, open(MACHINE, "w"))


def options(args=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["units", "build", "trace", "search", "compile", "measure", "polish", "check", "run", "scale", "calibrate", "dies", "join", "connect"])
    ap.add_argument("design", nargs="?")
    ncpu = len(os.sched_getaffinity(0))
    ap.add_argument("--limit", type=float, default=0, help="open instances above this share of the design's cost (default: 0.24 / --parts, at most 0.06)")
    ap.add_argument("--units", type=int, default=0, help="at most about this many units: tiny instances share one (default: 25 for each of --parts, at least 100)")
    ap.add_argument("--refine", action="store_true", help="units: choose them again, by the costs measured in the traces --names")
    ap.add_argument("--open", default="", help="further instances to open (comma-separated)")
    ap.add_argument("--exact-resets", action="store_true", help="units: follow asynchronous resets between partitions like any other signal "
                    "(slower; trace turns it on by itself if a design asserts resets in mid-run and its outputs change)")
    ap.add_argument("--window", default="2000:42000", help="cycles A:B the workload is sampled and measured in")
    ap.add_argument("--windows", type=int, default=64, help="sampled windows (as many again for each other measurement)")
    ap.add_argument("--len", type=int, default=64, help="cycles per window")
    ap.add_argument("--names", default="w", help="the workloads, comma-separated: each has its trace and measurements; what counts is the mean")
    ap.add_argument("--prepare", default="", help="command that selects a workload, {} for its name (what the memories read at the start of a run: "
                    "in the top module, and in others that a split takes apart, their contents are built in)")
    ap.add_argument("--clock-ratio", default="")
    ap.add_argument("--threads", type=int, default=ncpu)
    ap.add_argument("--parts", type=int, default=4, help="partitions (cores)")
    ap.add_argument("--fewer", action="store_true", help="search: also fewer partitions than --parts")
    ap.add_argument("--effort", type=float, default=40, help="search: replays per unit in each of 16 chains (the result depends on this and --seed only)")
    ap.add_argument("--secs", type=float, default=600, help="search: stop after this time in any case")
    ap.add_argument("--stride", type=int, default=0, help="search on every n-th window (default: as many as it takes for a fast replay)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--keep", type=int, default=6, help="search: candidates per chain")
    ap.add_argument("--top", type=int, default=2, help="candidates to build per round")
    ap.add_argument("--slack", type=float, default=0.07, help="search: build candidates replayed up to this much slower than the best measured split")
    ap.add_argument("--fresh", action="store_true", help="search: ignore earlier measurements")
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--again", action="store_true", help="measure: also what was measured before")
    ap.add_argument("--rounds", type=int, default=6, help="run: rounds of search, build and measurement at most (three, and more while each is worth 1%%); 0: stop after the trace, for scale")
    ap.add_argument("--cycles", type=int, default=0, help="check: cycles to compare (default: to the end of the window)")
    ap.add_argument("--shapes", default="1x8,2x4", help="scale: computers to try, machines x cores of each")
    ap.add_argument("--link", default="10", help="scale: one-way delays between two machines, in microseconds")
    ap.add_argument("--post", type=float, default=1, help="scale: what a message to another machine costs each end, in microseconds")
    ap.add_argument("--sizes", default="1", help="scale: as if all logic took this many times as long (to judge larger designs)")
    ap.add_argument("--dies", default="", help="instances that each belong on a machine of their own, in the order of the machines (A,B,...; several for one: A+B). "
                    "run, dies: cut one after the other, --parts for each. scale: all at once")
    ap.add_argument("--apart", action="store_true", help="run, dies: for designs that no computer can hold as a whole. The dies are recorded by programs of their own, "
                    "which run connected, and nothing is compared with monolithic Verilator")
    ap.add_argument("--recut", action="store_true", help="run, dies: cut the dies again, for another window or other workloads. The programs of the cut that is there make "
                    "the recording (--apart), as fast as they run, while the first one takes a core for each die")
    ap.add_argument("--die", default="", help="units to check, scale: of this die only, by its name in the output of the command dies")
    ap.add_argument("--hosts", default="", help="run, dies, connect: the computers of the dies, one for each, in the order of --dies. Each kind of die is cut on "
                    "its computer, and the programs run there, with TCP between them. See tools/connect.py for what the computers need")
    ap.add_argument("--rest", type=float, default=0, help="scale: as if this share of the logic of a rising edge ran after the messages that it sends")
    ap.add_argument("--tag", default="", help="suffix of the candidate files (independent searches)")
    ap.add_argument("--raw", action="store_true", help="trace: keep the raw records")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args(args)
    a.argv, a.hosts, a.apart = sys.argv[1:] if args is None else args, [x for x in a.hosts.split(",") if x], a.apart or a.recut
    a.limit, a.units = a.limit or min(0.06, 0.24 / a.parts), a.units or max(100, 25 * a.parts)
    if not a.design and a.command != "calibrate":
        ap.error("which design?")
    return a


def main():
    a, ncpu = options(), len(os.sched_getaffinity(0))
    if a.parts > ncpu and (a.command in ("measure", "polish") or a.command == "run" and a.rounds > 0):
        print(f"warning: {a.parts} partitions have to share {ncpu} CPUs here, so their times say nothing about {a.parts} cores, and the search learns from "
              "them. What more cores would bring: run --rounds 0, then scale", file=sys.stderr)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))                      # (so that programs of dies and their rings go as well, see connect.py)
    use_die(a, a.die)
    try:
        globals()["cmd_" + a.command](a)
    except LateReset as e:
        print(e, file=sys.stderr)
        sys.exit(LateReset.CODE)


if __name__ == "__main__":
    import autosplit                             # (so that pickled classes are found under one name)
    autosplit.main()
