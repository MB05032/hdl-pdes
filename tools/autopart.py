#!/usr/bin/env python3
"""Model-driven instance partitioning with Verilator threads per partition.

The model (fitted on OpenTitan Earl Grey, tools/gsplit.py profile; PROVISIONAL):

  busy_p = W_p / s(t_p)  +  E_p * O(t_p)          time per simulated cycle of partition p
  wall   = max(load of each runtime thread, chain) + sync
  chain  = slowest edge eval + the receivers' eval that waits for it + a falling-edge
           eval: a partition with same-step samplers of other partitions' flops
           evaluates them after those partitions' edge evals, every derived-clock edge
           (Earl Grey: this chain, not the busiest partition, sets the cycle)

Validation on seven measured Earl Grey splits: max busy alone underestimates the wall
time by 9-20%; the chain term fixes the gross cases, but candidates within ~10% of each
other are not reliably ordered. Use it to reject structurally bad splits and rank a
shortlist to build and measure. Missing input: per-port activity (which combinational
crossbar<->device paths actually toggle); without it the unconstrained search still
proposes splits like ot_eg_bal4b that measure badly.

  W_p   work: the monolithic Verilator profile (tools/costs.py vprof) of p's units, as a
        fraction of a monolithic 1-thread cycle (M TSC). Additive: Earl Grey edge evals
        cost 0.8-1.05 x W at 1 thread, 0.57-0.61 x W at 2 (s(2) ~ 1.6).
  E_p   evals per cycle beyond the edge eval: the falling edge (1, always: local gated
        clocks) plus one per edge of a derived clock whose same-step samplers in p read
        another partition's flops (tools/cdcmap.py). Such a partition re-evaluates after
        the other partitions' edge messages; Verilator then reruns its whole input and
        trigger logic, and every derived clock of p that interacts with that logic
        moves to the later eval as well.
  O(t)  cost of one extra eval: its fixed part (input-combinational and trigger logic,
        thread dispatch) is the cost the edge-work model does not see. Fitted: ~50k TSC
        at 1 thread, ~85k at 2 threads; a partition holding the clock and reset managers
        and most derived-clock logic re-evaluating every cycle costs far more (bal4b
        peripherals: ~170k per eval).

Combinational paths between partitions (a TL-UL device's a_ready to its crossbar) cost
evals only when their values change; idle devices are free (Earl Grey crypto TL ports
stay at 0% change). They are not modelled here beyond forbidding combinational cycles,
which tools/gsplit.py rejects anyway.

Search: units are the top-level instances (or a spec's). For each split of the cores
into partitions' thread counts, a local search moves single units between partitions
to lower the predicted wall time (several random starts plus a start from each given
spec). The result is a gsplit inst: spec plus the HDLPDES_VTHREADS setting.

usage: tools/autopart.py <design> --units SPEC --cores 4 [--seed-spec FILE ...] [--out FILE]
       tools/autopart.py <design> --units SPEC --predict SPEC:VT[/R] ...   (e.g. cry4r.json:1,1,2,1/3)
"""
import argparse
import itertools
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cdcmap  # noqa: E402
import costs  # noqa: E402

S2 = {1: 1.0, 2: 1.6, 3: 2.0, 4: 2.3}      # Verilator thread speedup on its edge work
A1 = 0.95                                 # edge work at 1 thread, x W
O = {1: 50e3, 2: 85e3, 3: 100e3, 4: 110e3}  # TSC per extra eval
RATE = {0: 1.0, 1: 0.5}                   # extra evals per cycle per receiving clock level
SYNC = 60e3                               # runtime overhead per cycle (publish, wait)
ALPHA = 1.0                               # extra evals per change of a crossing combinational link
ACT0 = 0.05                               # activity of a port with no measurement


class Model:
    def __init__(self, design, units, M):
        self.M = M
        self.units = units
        wc = os.path.join("build", "gsplit", design, "unitwork.json")
        Wall = json.load(open(wc)) if os.path.exists(wc) else {}
        if not all(u in Wall for u in units):
            tree, own = costs.instance_costs(design, "vprof")
            tot = costs.subtree(tree, own)
            T = tot[""] or 1.0
            Wall = {P: v / T for P, v in tot.items() if P}
            os.makedirs(os.path.dirname(wc), exist_ok=True)
            open(wc, "w").write(json.dumps(Wall))
        self.W = {u: Wall.get(u, 0.0) for u in units}
        cache = os.path.join("build", "gsplit", design, "cdcmap.json")
        if os.path.exists(cache) and json.load(open(cache)).get("units") == sorted(units):
            rec = json.load(open(cache))["rec"]
        else:
            g = cdcmap.UnitGraph(design, sorted(units))
            rec = [[it, q, L, src] for it, q, L, src in g.receivers()]
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            open(cache, "w").write(json.dumps({"units": sorted(units), "rec": rec}))
        self.rec = rec
        cl = os.path.join("build", "gsplit", design, "comblinks.json")
        cj = json.load(open(cl)) if os.path.exists(cl) else {}
        if cj.get("units") == sorted(units) and cj.get("v") == 2:
            self.links = [tuple(x) for x in cj["links"]]
        else:
            self.links = comb_links(design, sorted(units))
            open(cl, "w").write(json.dumps({"v": 2, "units": sorted(units), "links": self.links}))
        # port activity (tools/activity.py): fraction of cycles a port's value changes
        aj = os.path.join("build", "gsplit", design, "activity.json")
        self.act = json.load(open(aj))["ports"] if os.path.exists(aj) else {}

    def evals(self, assign, k):
        """Per partition: work share, receiving clock levels, crossing comb links, and
        the work share of its units that sample other partitions' same-step values."""
        W = [0.0] * k
        for u, p in assign.items():
            W[p] += self.W[u]
        lv = [set() for _ in range(k)]
        Wr = [0.0] * k
        for it, q, L, src in self.rec:
            p = assign.get(it)
            if p is not None and any(assign.get(s, p) != p for s in src):
                lv[p].add(L)
        rcv = {it for it, q, L, src in self.rec
               if assign.get(it) is not None and any(assign.get(s, assign[it]) != assign[it] for s in src)}
        for it in rcv:
            Wr[assign[it]] += self.W[it]
        cx = [0] * k
        # a crossing link makes the reader's partition evaluate again whenever the
        # driver port changes; several links: probability that any changes
        quiet = [1.0] * k
        seen = set()
        for u, v, pn in self.links:
            pu, pv = assign.get(u), assign.get(v)
            if pu is None or pv is None or pu == pv or (u, pn, pv) in seen:
                continue
            seen.add((u, pn, pv))
            a = self.act.get(u, {}).get(pn, ACT0) if self.act else ACT0
            quiet[pv] *= 1.0 - min(1.0, a)
        cx = [1.0 - q for q in quiet]
        return W, lv, Wr, cx

    def parts(self, assign, vt):
        """Per partition (edge eval, one extra eval's fixed cost, extra evals per cycle,
        busy): the edge eval runs the partition's work (minus its receivers' share, which
        runs in the receiving eval); every eval also pays a fixed cost."""
        k = len(vt)
        W, lv, Wr, cx = self.evals(assign, k)
        self.last_cx, self.last_lv = cx, lv
        out = []
        for p in range(k):
            t = vt[p]
            E = sum(RATE.get(L, 0.25) for L in lv[p]) + ALPHA * cx[p]
            edge = A1 * (W[p] - Wr[p]) * self.M / S2[t]
            rcv = A1 * Wr[p] * self.M / S2[t] + (O[t] if lv[p] else 0.0)
            out.append({"edge": edge, "O": O[t], "rcv": rcv, "E": E,
                        "busy": edge + O[t] + E * O[t] + A1 * Wr[p] * self.M / S2[t]})
        return out

    def busy(self, assign, vt):
        return [q["busy"] for q in self.parts(assign, vt)]

    def wall(self, assign, vt, R=None):
        """max of (a) each runtime thread's load (partition p on thread p % R) and (b) the
        cycle's dependency chain: the slowest edge eval, then the receivers' eval that
        waits for it, then the falling-edge evals."""
        q = self.parts(assign, vt)
        k = len(vt)
        R = R or k
        load = [0.0] * R
        for p in range(k):
            load[p % R] += q[p]["busy"]
        chain = max(x["edge"] for x in q) + max([x["rcv"] for x in q] + [0.0]) + max(x["O"] for x in q)
        self.last_chain, self.last_load = chain, load
        return max(max(load), chain) + SYNC


def comb_links(design, units):
    """[(driver unit, reader unit, driver port)]: a driver output port with combinational fan-in from
    the driver's inputs reaches the reader through glue (a TL-UL device's response, whose
    a_ready follows its request). Per port: an upper bound on what tools/gsplit.py finds
    per bit."""
    import ipart
    tree = costs.Tree(design)
    ports, glue = ipart.graph(tree, units)
    ci = ipart.CombInfo(tree.H)
    rd = {}
    for it in units:
        dirs = tree.H[tree.mod[it]]["ports"]
        for pn, v in ports.get(it, {}).items():
            if dirs.get(pn, {}).get("direction") != "output":
                for n in v:
                    if n is not None:
                        rd.setdefault(n, set()).add(it)
    gin = {}
    for Q, c, con in glue:
        if c["type"] in ipart.EDGE or c["type"] in gsplit_seq():
            continue
        ins = [n for pn, d in c.get("port_directions", {}).items() if d == "input" for n in con.get(pn, []) if n]
        outs = [n for pn, d in c.get("port_directions", {}).items() if d == "output" for n in con.get(pn, []) if n]
        for n in ins:
            gin.setdefault(n, []).extend(outs)
    links = set()
    for it in units:
        m = tree.mod[it]
        for pn, q in tree.H[m]["ports"].items():
            if q["direction"] != "output" or not ci.sup(m, pn):
                continue
            seen, stk = set(), [n for n in ports.get(it, {}).get(pn, []) if n]
            while stk:
                n = stk.pop()
                if n in seen:
                    continue
                seen.add(n)
                for v in rd.get(n, ()):
                    if v != it:
                        links.add((it, v, pn))
                stk += gin.get(n, [])
    return sorted(links)


def gsplit_seq():
    import gsplit
    return gsplit.SEQ_TYPES


def search(model, cfg, starts, rng=None):
    """Local search: move single units between partitions while the predicted wall time
    drops; best over the starts. cfg = (Verilator threads per partition, runtime threads)."""
    vt, R = cfg
    rng = rng or random.Random(1)
    units = sorted(model.units)
    k = len(vt)
    best = None
    for st in starts:
        a = dict(st)
        cur = model.wall(a, vt, R)
        improved = True
        while improved:
            improved = False
            order = units[:]
            rng.shuffle(order)
            for u in order:
                p0 = a[u]
                for q in range(k):
                    if q == p0:
                        continue
                    a[u] = q
                    w = model.wall(a, vt, R)
                    if w < cur - 1:
                        cur, p0, improved = w, q, True
                    else:
                        a[u] = p0
                a[u] = p0
        if best is None or cur < best[0]:
            best = (cur, dict(a))
    return best


def configs(cores, kmax=5):
    """(Verilator threads per partition, runtime threads): partition p runs on runtime
    thread p % R; cores used = R + extra Verilator threads."""
    out = set()
    for k in range(2, kmax + 1):
        for R in range(2, min(k, cores) + 1):
            for vt in itertools.product((1, 2, 3), repeat=k):
                if R + sum(t - 1 for t in vt) <= cores:
                    out.add((tuple(sorted(vt, reverse=True)), R))
    return sorted(out)


def parse_cfg(text):
    """"1,1,2" or "1,1,2,1/3" (runtime threads after the slash, default: one per partition)."""
    vt, _, R = text.partition("/")
    vt = tuple(int(x) for x in vt.split(","))
    return vt, int(R) if R else len(vt)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("design")
    ap.add_argument("--units", required=True, help="spec whose unit list is the candidate set")
    ap.add_argument("--cores", type=int, default=4)
    ap.add_argument("--mono", type=float, default=1.36e6, help="monolithic 1-thread TSC per cycle")
    ap.add_argument("--predict", nargs="*", default=[], help="SPEC:VT[/R], e.g. cry4r.json:1,1,2,1/3")
    ap.add_argument("--seed-spec", nargs="*", default=[])
    ap.add_argument("--starts", type=int, default=12)
    ap.add_argument("--kmax", type=int, default=5)
    ap.add_argument("--out")
    a = ap.parse_args()
    units = sorted(json.load(open(a.units))["units"])
    m = Model(a.design, units, a.mono)
    for pr in a.predict:
        f, _, c = pr.rpartition(":")
        vt, R = parse_cfg(c)
        asg = {u: int(p) for u, p in json.load(open(f))["units"].items() if u in m.W}
        w = m.wall(asg, vt, R)
        q = m.parts(asg, vt)
        print(f"{os.path.basename(f)} {c}: wall {w / 1e3:,.0f}k TSC/cycle (chain {m.last_chain / 1e3:,.0f}k, "
              f"thread loads {', '.join(f'{x / 1e3:,.0f}k' for x in m.last_load)}); per partition "
              + ", ".join(f"p{p} edge {x['edge'] / 1e3:,.0f}k busy {x['busy'] / 1e3:,.0f}k" for p, x in enumerate(q)))
    if a.predict:
        return
    rng = random.Random(1)
    seeds = [{u: int(p) for u, p in json.load(open(f))["units"].items() if u in m.W} for f in a.seed_spec]
    res = []
    for cfg in configs(a.cores, a.kmax):
        k = len(cfg[0])
        starts = [s for s in seeds if max(s.values()) < k]
        starts = [{u: perm[p] for u, p in s.items()} for s in starts
                  for perm in itertools.permutations(range(k))][:24]
        starts += [{u: rng.randrange(k) for u in units} for _ in range(a.starts)]
        w, asg = search(m, cfg, starts, rng=rng)
        res.append((w, cfg, asg))
    res.sort(key=lambda r: r[0])
    for w, cfg, asg in res[:8]:
        print(f"VT {','.join(map(str, cfg[0]))} on {cfg[1]} runtime threads: predicted wall {w / 1e3:,.0f}k TSC/cycle")
    w, (vt, R), asg = res[0]
    short = lambda P: P.split(".")[-1]  # noqa: E731
    print(f"best: HDLPDES_VTHREADS={','.join(map(str, vt))}, --threads {R}: predicted {w / 1e3:,.0f}k TSC/cycle")
    for p in range(len(vt)):
        print(f"  p{p} [{vt[p]}T]: " + ", ".join(short(u) for u in sorted(asg, key=lambda u: -m.W[u]) if asg[u] == p))
    if a.out:
        open(a.out, "w").write(json.dumps({"units": asg, "vthreads": list(vt), "threads": R,
                                           "predicted_wall_tsc": w}, indent=1))


if __name__ == "__main__":
    main()
