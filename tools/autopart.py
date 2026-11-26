#!/usr/bin/env python3
"""Partitioning from structure: rule-based unit groups, a schedule-aware cost model,
and Verilator threads per partition. PROVISIONAL: calibrated on OpenTitan Earl Grey.

Inputs, computed once per design (cached under build/gsplit/<design>/):
  work      monolithic Verilator profile per unit (tools/costs.py vprof), additive
  samplers  units whose flops on a derived clock sample other units' flops updated
            earlier in the same time step, and each unit's clock levels (tools/cdcmap.py)
  links     combinational unit-to-unit paths (an output with fan-in from inputs)
  activity  per unit port, the fraction of cycles it changes (tools/activity.py)

Rules (--rules): a sampler joins its sources (cheapest merge first) unless the group
would exceed --cap of the work, else it is a receiver; links active in more than --act
of the cycles join under the same cap; the groups, with the receivers as one more,
are packed by local search on the model for every thread configuration.

Model, per partition p with t_p Verilator threads:
  edge_p  = A1 * main-clock work / s(t_p)          (edge evals cost 0.8-1.05 x the
                                                    profile share at 1 thread, s(2)~1.6)
  dev_p   = O(t_p) + A1 * derived-clock work / s(t_p), about once per cycle, when p has
            derived-clock logic or samplers of other partitions (loopbacks kept)
  busy_p  = edge_p + dev_p + O(t_p) * (P(a crossing active link changes) + 1 fall)
  wall    = max(load of each runtime thread (p on p % R),
                max_p (slowest edge eval p's derived eval waits for + dev_p + fall)) + sync
With need sets (tools/gsplit.py), a derived eval waits only for the partitions whose
flops its logic samples, so only real same-step dependencies form chains.

Validation: ranks the measured need-set splits correctly (cry3c ahead of cry4r); older
fits underestimated wall time by 9-20% with max busy alone. Use it to generate and rank
a shortlist, then build and measure.

usage: tools/autopart.py <design> --units SPEC --rules [--cap 0.52] [--act 0.02] [--out FILE]
       tools/autopart.py <design> --units SPEC --predict SPEC:VT[/R] ...   (e.g. cry4r.json:1,1,2,1/3)
       tools/autopart.py <design> --units SPEC --cores 4 [--seed-spec FILE ...]   (unit-level search)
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
        cj = json.load(open(cache)) if os.path.exists(cache) else {}
        if cj.get("units") == sorted(units) and "levels" in cj and "clksrc" in cj:
            rec, levels, clksrc = cj["rec"], cj["levels"], cj["clksrc"]
        else:
            g = cdcmap.UnitGraph(design, sorted(units))
            rec = [[it, q, L, src] for it, q, L, src in g.receivers()]
            levels = g.clock_levels()
            clksrc = sorted(g.clock_sources())
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            open(cache, "w").write(json.dumps({"units": sorted(units), "rec": rec, "levels": levels,
                                               "clksrc": clksrc}))
        self.rec = rec
        self.clksrc = set(clksrc)
        # share of a unit's work on derived clocks (evaluated after the edge eval)
        self.der = {}
        for u in units:
            lv = list(levels.get(u, {}).values())
            self.der[u] = (sum(1 for L in lv if L >= 0) / len(lv)) if lv else 0.0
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
            a = self.act.get(u, {}).get(pn, 0.0) if self.act else ACT0
            quiet[pv] *= 1.0 - min(1.0, a)
        cx = [1.0 - q for q in quiet]
        return W, lv, Wr, cx

    def parts(self, assign, vt):
        """Per partition: edge eval (its main-clock work), derived eval (its work on
        derived clocks plus a fixed cost, about once per cycle; with loopbacks kept and
        need sets it waits only for the partitions whose flops its derived-clock logic
        samples), combinational-link evals (activity), and the falling-edge eval."""
        k = len(vt)
        W, lv, Wr, cx = self.evals(assign, k)
        self.last_cx, self.last_lv = cx, lv
        Wm, Wd = [0.0] * k, [0.0] * k
        for u, p in assign.items():
            Wm[p] += (1 - self.der[u]) * self.W[u]
            Wd[p] += self.der[u] * self.W[u]
        src = [set() for _ in range(k)]
        for it, q, L, ss in self.rec:
            p = assign.get(it)
            if p is not None:
                src[p] |= {assign[s] for s in ss if assign.get(s) is not None and assign[s] != p}
        out = []
        for p in range(k):
            t = vt[p]
            s2 = S2[t]
            edge = A1 * Wm[p] * self.M / s2
            dev = (O[t] + A1 * Wd[p] * self.M / s2) if (Wd[p] > 0 or src[p]) else 0.0
            comb = ALPHA * cx[p] * O[t]
            out.append({"edge": edge, "dev": dev, "src": src[p], "O": O[t],
                        "busy": edge + dev + comb + O[t]})
        return out

    def busy(self, assign, vt):
        return [q["busy"] for q in self.parts(assign, vt)]

    def wall(self, assign, vt, R=None):
        """max of (a) each runtime thread's load (partition p on thread p % R) and (b)
        each derived eval's chain: the slowest edge eval it waits for, then itself, then
        the falling-edge eval."""
        q = self.parts(assign, vt)
        k = len(vt)
        R = R or k
        load = [0.0] * R
        for p in range(k):
            load[p % R] += q[p]["busy"]
        chain = max([max([q[s]["edge"] for s in x["src"]] + [x["edge"]]) + x["dev"] + x["O"]
                     for x in q] + [0.0])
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


def rule_groups(m, cap=0.52, act_thr=0.02):
    """Atomic unit groups from the structural rules, and the receivers.

    1. A same-step sampler joins its sources (cheapest merges first), unless that would
       make a group heavier than cap (fraction of all work): then it is a receiver,
       placed in a small partition of its own that re-evaluates after the others'
       edge evals (alert_handler, which samples every IP's alert sender).
    2. Units joined by a combinational link that changes in more than act_thr of the
       cycles (port activity) join too, under the same cap; idle links may cross.
    Returns (groups: list of unit lists, receivers: unit list)."""
    units = sorted(m.units)
    parent = {u: u for u in units}
    wt = {u: m.W[u] for u in units}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(xs):
        r = find(xs[0])
        for x in xs[1:]:
            y = find(x)
            if y != r:
                parent[y] = r
                wt[r] += wt[y]
    receivers = set()
    pending = [(it, [s for s in src if s in parent]) for it, q, L, src in m.rec if it in parent]
    while pending:
        def cost(e):
            return sum(wt[r] for r in {find(e[0])} | {find(s) for s in e[1]})
        pending.sort(key=cost)
        it, src = pending.pop(0)
        if it in receivers:
            continue
        if cost((it, src)) > cap and it not in m.clksrc:
            receivers.add(it)
        else:
            # (a clock source joins its sources whatever the size: as a receiver its
            # clocks would sit behind a re-eval)
            union([it] + src)
    links = sorted(((m.act.get(u, {}).get(pn, 0.0 if m.act else ACT0), u, v) for u, v, pn in m.links
                    if u not in receivers and v not in receivers), reverse=True)
    for a, u, v in links:
        if a < act_thr:
            break
        if find(u) != find(v) and wt[find(u)] + wt[find(v)] <= cap:
            union([u, v])
    groups = {}
    for u in units:
        if u not in receivers:
            groups.setdefault(find(u), []).append(u)
    return sorted(groups.values(), key=lambda g: -sum(m.W[u] for u in g)), sorted(receivers)


def rule_candidates(m, cores, cap=0.52, act_thr=0.02, starts=40, seed=1):
    """Pack the rule groups (the receivers as one more group) into partitions for each
    thread configuration: local search moving whole groups, from random starts, on the
    model's wall time. Partitions left empty are dropped."""
    groups, rcv = rule_groups(m, cap, act_thr)
    G = groups + ([rcv] if rcv else [])
    rng = random.Random(seed)
    out = []
    for vt, R in configs(cores, 5):
        k = len(vt)
        if k > len(G):
            continue
        best = None
        for _ in range(starts):
            gp = [rng.randrange(k) for _ in G]

            def asg_of(gp):
                return {u: gp[i] for i, g in enumerate(G) for u in g}

            def score(gp):
                if len(set(gp)) < k:
                    return float("inf")          # an empty partition wastes its thread
                return m.wall(asg_of(gp), vt, R)
            cur = score(gp)
            improved = True
            while improved:
                improved = False
                for i in range(len(G)):
                    for q in range(k):
                        if q == gp[i]:
                            continue
                        old = gp[i]
                        gp[i] = q
                        w = score(gp)
                        if w < cur - 1:
                            cur, improved = w, True
                        else:
                            gp[i] = old
            if best is None or cur < best[0]:
                best = (cur, list(gp))
        if best and best[0] < float("inf"):
            out.append((best[0], (vt, R), {u: best[1][i] for i, g in enumerate(G) for u in g}))
    out.sort(key=lambda r: r[0])
    return groups, rcv, out


def parse_profile(path):
    """Per partition from a tools/gsplit.py profile log: busy TSC per cycle, evals."""
    import re
    out = {}
    for ln in open(path):
        mm = re.match(r"\s+p(\d+):\s+([\d,]+) TSC/cycle .*?([\d.]+) evals/cycle", ln)
        if mm:
            out[int(mm[1])] = (float(mm[2].replace(",", "")), float(mm[3]))
    return out


def refit(m, runs, ridge=0.3):
    """Per-unit cost factors from measured partitions: busy_p = sum_u c_u W_u M / s(t_p)
    + o_t (evals_p - 1), c_u pulled towards A1 (ridge, relative to each unit's share).
    runs: [(units {path: partition}, vthreads, {p: (busy, evals)})]. Returns {unit: c_u},
    {threads: o_t}."""
    import numpy as np
    units = sorted(m.units)
    ix = {u: i for i, u in enumerate(units)}
    ts = sorted({t for _, vt, _ in runs for t in vt})
    rows, y = [], []
    for asg, vt, meas in runs:
        for p, (busy, ev) in meas.items():
            r = [0.0] * (len(units) + len(ts))
            for u, q in asg.items():
                if q == p and u in ix:
                    r[ix[u]] = m.W[u] * m.M / S2[vt[p]]
            r[len(units) + ts.index(vt[p])] = ev - 1.0
            rows.append(r)
            y.append(busy)
    A, y = np.array(rows), np.array(y)
    # ridge towards c_u = A1, o_t = O[t]: augment with weighted prior rows
    prior_rows, prior_y = [], []
    for i, u in enumerate(units):
        w = ridge * max(m.W[u] * m.M, 1e3)
        r = [0.0] * A.shape[1]
        r[i] = w
        prior_rows.append(r)
        prior_y.append(w * A1)
    for j, t in enumerate(ts):
        w = ridge * 1.0
        r = [0.0] * A.shape[1]
        r[len(units) + j] = w
        prior_rows.append(r)
        prior_y.append(w * O[t])
    A2 = np.vstack([A, np.array(prior_rows)])
    y2 = np.concatenate([y, np.array(prior_y)])
    x = np.clip(np.linalg.lstsq(A2, y2, rcond=None)[0], 0, None)
    c = {u: float(x[ix[u]]) for u in units}
    o = {t: float(x[len(units) + j]) for j, t in enumerate(ts)}
    pred = A @ x
    err = np.abs(pred - y) / y
    return c, o, float(np.mean(err)), float(np.mean(np.abs(A @ np.array([A1] * len(units) + [O[t] for t in ts]) - y) / y))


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
    ap.add_argument("--rules", action="store_true", help="candidates from the structural rules (rule_groups)")
    ap.add_argument("--cap", type=float, default=0.52)
    ap.add_argument("--act", type=float, default=0.02)
    ap.add_argument("--refit", nargs="*", default=[], help="SPEC:VT:PROFILE_LOG ...: fit per-unit cost factors")
    ap.add_argument("--fb", action="store_true", help="use the refit factors")
    ap.add_argument("--out")
    a = ap.parse_args()
    units = sorted(json.load(open(a.units))["units"])
    m = Model(a.design, units, a.mono)
    if a.fb:
        fb = json.load(open(os.path.join("build", "gsplit", a.design, "unitwork_fb.json")))
        for u in m.W:
            m.W[u] *= fb["factor"].get(u, 1.0)
        for t, v in fb["O"].items():
            O[int(t)] = v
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
    if a.refit:
        runs = []
        for r in a.refit:
            f, vt, log = r.split(":")
            asg = {u: int(p) for u, p in json.load(open(f))["units"].items() if u in m.W}
            runs.append((asg, tuple(int(x) for x in vt.split(",")), parse_profile(log)))
        c, o, e1, e0 = refit(m, runs)
        print(f"refit on {len(runs)} runs: busy error {100 * e0:.1f}% -> {100 * e1:.1f}%; per-eval cost "
              + ", ".join(f"{t}T {v / 1e3:,.0f}k" for t, v in sorted(o.items())))
        for u in sorted(c, key=lambda u: -abs(c[u] - A1) * m.W[u])[:10]:
            print(f"  {u.split('.')[-1]:22s} profile share {100 * m.W[u]:5.2f}%  factor {c[u] / A1:5.2f}")
        fb = os.path.join("build", "gsplit", a.design, "unitwork_fb.json")
        open(fb, "w").write(json.dumps({"factor": {u: c[u] / A1 for u in c}, "O": o}))
        print(f"-> {fb} (used with --fb)")
        return
    if a.rules:
        groups, rcv, cands = rule_candidates(m, a.cores, a.cap, a.act)
        short = lambda P: P.split(".")[-1]  # noqa: E731
        print(f"{len(groups)} atomic groups (cap {a.cap:.0%} of the work); receivers: {', '.join(map(short, rcv)) or '-'}")
        for g in groups[:8]:
            print(f"  {100 * sum(m.W[u] for u in g):5.1f}%  " + ", ".join(map(short, sorted(g, key=lambda u: -m.W[u])[:12]))
                  + (" ..." if len(g) > 12 else ""))
        for w, (vt, R), asg in cands[:5]:
            print(f"VT {','.join(map(str, vt))} on {R} runtime threads: predicted {w / 1e3:,.0f}k TSC/cycle")
            for p in range(len(vt)):
                print(f"    p{p} [{vt[p]}T]: " + ", ".join(short(u) for u in sorted(asg, key=lambda u: -m.W[u]) if asg[u] == p))
        if a.out:
            w, (vt, R), asg = cands[0]
            open(a.out, "w").write(json.dumps({"units": asg, "vthreads": list(vt), "threads": R,
                                               "predicted_wall_tsc": w}, indent=1))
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
