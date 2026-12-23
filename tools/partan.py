#!/usr/bin/env python3
"""Partition analysis (roadmap phase 1): compare partitioners on a design graph.

Reads the JSON written by `hdlpdes graph` (cells, nets, clock domains, hierarchy paths,
activity profile), runs partitioners, and scores each partition on the properties
that decide parallel performance:

  balance      compiled cost per partition (static cost x clock-domain rate)
  cut          cut nets, split by driver (register / logic) and by receiver slack
               (all receivers are flop data pins: the value is needed only at the
               next clock edge; otherwise it is needed in the same cycle)
  traffic      messages per primary clock cycle crossing the cut (profiled toggles)
  loops        the quotient graph of partitions: is it acyclic, and what is the
               minimum register latency around any feedback loop between partitions
               (the lookahead available to conservative synchronization)
  comb paths   partitions with a purely combinational path from a cut input to a cut
               output (forces evaluation to iterate within a cycle)

and a simple, uncalibrated cost model (see --help).

usage:
  hdlpdes graph designs/netlists/mdsoc_2x2_rtl.net --out g.json [--clock-ratio ...]
  tools/partan.py g.json --k 4 [--algos hier,domain,metis,hdl:multilevel] [--out DIR]
                  [--simulate NET] [--json FILE]
"""
import argparse
import collections
import heapq
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "build", "hdlpdes")

# Static (compiled) cost of evaluating a cell once, roughly in machine operations.
TYPE_COST = {"MUL": 4, "DIV": 24, "MOD": 24, "PMUX": 2, "BMUX": 2, "MEMRD": 2, "MEMWR": 3,
             "SHL": 2, "SHR": 2, "SSHR": 2, "SHIFT": 2, "SHIFTX": 2, "DFF": 1, "DFFN": 1}
DEFAULT_ALGOS = "hier,domain,domain+hier,metis,hdl:multilevel,hdl:cone,hdl:multilevel+activity"


class Design:
    def __init__(self, path):
        g = json.load(open(path))
        self.g = g
        self.name = g["design"]
        self.cycles = max(1, g["profile_cycles"])
        self.cells = g["cells"]          # [type, out, clock, evals, [ins], path]
        self.nets = g["nets"]            # [width, driver, transitions, name]
        self.ratio = [c["ratio"] for c in g["clocks"]] or [1]
        self.clock_net = {c["net"]: i for i, c in enumerate(g["clocks"])}
        N, C = len(self.nets), len(self.cells)
        self.is_input = [False] * N
        for n, _ in g["inputs"]:
            self.is_input[n] = True
        self.readers = [[] for _ in range(N)]
        for ci, c in enumerate(self.cells):
            for n in c[4]:
                self.readers[n].append(ci)
        self.driven = collections.defaultdict(list)  # cell -> nets it drives
        for n, (_, d, _, _) in enumerate(self.nets):
            if d >= 0:
                self.driven[d].append(n)
        self.flop = [c[2] >= 0 for c in self.cells]
        odd = [c for c in self.cells if c[2] < 0 and c[0] in ("DFF", "DFFN", "MEMWR")]
        if odd:         # (the graph gives them clock -1, which means combinational here)
            sys.exit(f"{self.name}: {len(odd)} registers on clocks that are not design inputs (e.g. {odd[0][0]} in "
                     f"{odd[0][5] or 'the top level'}): partan would treat them as logic. Partition designs with "
                     "derived clocks at instances (tools/ipart.py, inst: specs)")
        self.domain = self._domains()
        # cost per primary cycle: a cell in domain c runs ratio[0] / ratio[c] times per cycle
        self.static = [self._cell_cost(ci) * self.ratio[0] / self.ratio[self.domain[ci]]
                       for ci in range(C)]
        self.activity = [c[3] / self.cycles * self._cell_cost(ci) / max(1, self._width(ci) // 16 + 1)
                         for ci, c in enumerate(self.cells)]

    def _width(self, ci):
        return self.nets[self.cells[ci][1]][0]

    def _cell_cost(self, ci):
        t = self.cells[ci][0]
        base = TYPE_COST.get(t, 1)
        if t == "PMUX":
            base = 1 + len(self.cells[ci][4]) // 2
        return base * (1 + self._width(ci) // 64)

    def _domains(self):
        """Clock domain per cell: a flop's clock; a combinational cell takes the most
        common domain among the flops its output reaches (forward), else among the
        flops feeding it (backward), else the primary clock."""
        C = len(self.cells)
        dom = [c[2] if c[2] >= 0 else -1 for c in self.cells]
        order = self._comb_topo()
        votes = [collections.Counter() for _ in range(C)]
        for ci in reversed(order):  # forward reach: from readers back to drivers
            for n in self.driven[ci]:
                for r in self.readers[n]:
                    if self.flop[r] and self.cells[r][4][0] != n:
                        votes[ci][dom[r]] += 1
                    elif not self.flop[r]:
                        votes[ci].update(votes[r] if votes[r] else {})
            if votes[ci]:
                # keep counts bounded
                top = votes[ci].most_common(2)
                votes[ci] = collections.Counter(dict(top))
        for ci in order:
            if votes[ci]:
                dom[ci] = votes[ci].most_common(1)[0][0]
        for ci in order:  # backward fallback
            if dom[ci] < 0:
                v = collections.Counter(dom[self.nets[n][1]] for n in self.cells[ci][4]
                                        if self.nets[n][1] >= 0 and dom[self.nets[n][1]] >= 0)
                dom[ci] = v.most_common(1)[0][0] if v else 0
        return dom

    def _comb_topo(self):
        C = len(self.cells)
        indeg = [0] * C
        for ci, c in enumerate(self.cells):
            if self.flop[ci]:
                continue
            for n in set(c[4]):
                d = self.nets[n][1]
                if d >= 0 and not self.flop[d]:
                    indeg[ci] += 1
        q = [ci for ci in range(C) if not self.flop[ci] and indeg[ci] == 0]
        out = []
        while q:
            ci = q.pop()
            out.append(ci)
            for n in self.driven[ci]:
                for r in set(self.readers[n]):
                    if not self.flop[r]:
                        indeg[r] -= 1
                        if indeg[r] == 0:
                            q.append(r)
        return out


# ---------------------------------------------------------------- partitioners

def pack(groups, weights, k):
    """Longest-processing-time packing of weighted groups into k bins."""
    bins = [0.0] * k
    assign = {}
    for g in sorted(groups, key=lambda g: -weights[g]):
        b = min(range(k), key=lambda i: bins[i])
        assign[g] = b
        bins[b] += weights[g]
    return assign


def by_groups(D, key, k, cost):
    """Partition by a cell -> group key, packing groups into k bins. Groups heavier
    than a bin are split by hierarchy one level deeper (recursively)."""
    total = sum(cost)
    keys = [key(ci) for ci in range(len(D.cells))]
    for _ in range(8):  # refine oversized groups
        w = collections.Counter()
        for ci, g in enumerate(keys):
            w[g] += cost[ci]
        big = {g for g in w if w[g] > 1.15 * total / k}
        if not big:
            break
        changed = False
        for ci, g in enumerate(keys):
            if g in big:
                p = D.cells[ci][5].split(".")
                depth = len(g[1].split(".")) if g[1] else 0
                if depth < len(p):
                    keys[ci] = (g[0], ".".join(p[:depth + 1]))
                    changed = True
        if not changed:
            break
    w = collections.Counter()
    for ci, g in enumerate(keys):
        w[g] += cost[ci]
    assign = pack(list(w), w, k)
    return [assign[g] for g in keys]


def hier_prefix(D, depth):
    def key(ci):
        p = D.cells[ci][5]
        return (0, ".".join(p.split(".")[:depth]) if p else "")
    return key


def part_hier(D, k, cost, depth=None):
    if depth is not None:
        return by_groups(D, hier_prefix(D, depth), k, cost)
    best = None
    for d in range(1, 6):  # shallowest depth that balances
        part = by_groups(D, hier_prefix(D, d), k, cost)
        imb = imbalance(part, cost, k)
        if best is None or imb < best[0] - 0.02:
            best = (imb, part)
        if imb < 1.1:
            break
    return best[1]


def part_domain(D, k, cost):
    return by_groups(D, lambda ci: (D.domain[ci], ""), k, cost)


def part_domain_hier(D, k, cost):
    def key(ci):
        p = D.cells[ci][5]
        return (D.domain[ci], p.split(".")[0] if p else "")
    return by_groups(D, key, k, cost)


def part_band(D, k, cost, regex):
    """Contiguous bands: each cell's index is the first number captured by `regex` in
    the name of a net it drives (e.g. row\\[(\\d+)\\] for a systolic array); cells
    without one take the most common index among their neighbours. Indices are cut
    into k bands of balanced cost, so a band only talks to its neighbours."""
    rx = re.compile(regex)
    C = len(D.cells)
    idx = [None] * C
    for ci in range(C):
        for n in D.driven[ci]:
            m = rx.search(D.nets[n][3] or "")
            if m:
                idx[ci] = int(m.group(1))
                break
    for _ in range(20):
        changed = False
        for ci in range(C):
            if idx[ci] is not None:
                continue
            votes = collections.Counter()
            for n in D.cells[ci][4]:
                d = D.nets[n][1]
                if d >= 0 and idx[d] is not None:
                    votes[idx[d]] += 1
            for n in D.driven[ci]:
                for r in D.readers[n]:
                    if idx[r] is not None:
                        votes[idx[r]] += 1
            if votes:
                idx[ci] = votes.most_common(1)[0][0]
                changed = True
        if not changed:
            break
    idx = [0 if i is None else i for i in idx]
    w = collections.Counter()
    for ci in range(C):
        w[idx[ci]] += cost[ci]
    total, acc, band, part_of = sum(w.values()), 0.0, 0, {}
    for i in sorted(w):
        if acc >= total * (band + 1) / k and band < k - 1:
            band += 1
        part_of[i] = band
        acc += w[i]
    return [part_of[idx[ci]] for ci in range(C)]


def part_metis(D, k, cost):
    """gpmetis on the undirected cell graph: vertex weight = cost, edge weight =
    1 + profiled toggles per 100 cycles of the connecting nets."""
    C = len(D.cells)
    adj = [collections.Counter() for _ in range(C)]
    for n, (_, d, tr, _) in enumerate(D.nets):
        if d < 0:
            continue
        w = 1 + int(100 * tr / D.cycles)
        for r in set(D.readers[n]):
            if r != d:
                adj[d][r] += w
                adj[r][d] += w
    with tempfile.TemporaryDirectory() as td:
        f = os.path.join(td, "g.metis")
        m = sum(len(a) for a in adj) // 2
        with open(f, "w") as o:
            o.write(f"{C} {m} 011\n")
            for ci in range(C):
                o.write(f"{max(1, int(round(cost[ci] * 10)))} " +
                        " ".join(f"{r + 1} {w}" for r, w in adj[ci].items()) + "\n")
        subprocess.run(["gpmetis", "-ufactor=50", f, str(k)], check=True, capture_output=True)
        return [int(x) for x in open(f"{f}.part.{k}").read().split()]


def part_hdl(D, k, algo, net):
    if net is None:
        raise SystemExit("hdl:* partitioners need --netlist (the design's .net file)")
    weights = "structural"
    if algo.endswith("+activity"):
        algo, weights = algo[:-9], "activity"
    with tempfile.TemporaryDirectory() as td:
        f = os.path.join(td, "p.txt")
        subprocess.run([BIN, "partition", net, "--lps", str(k), "--partition", algo, "--weights", weights,
                        "--dump-partition", f] + D.extra, check=True, capture_output=True)
        return [int(x) for x in open(f).read().split()]


# ---------------------------------------------------------------- metrics

def imbalance(part, cost, k):
    load = [0.0] * k
    for ci, p in enumerate(part):
        load[p] += cost[ci]
    mean = sum(load) / k
    return max(load) / mean if mean else 1.0


def analyze(D, part, k, cost):
    C = len(D.cells)
    load = [0.0] * k
    for ci, p in enumerate(part):
        load[p] += cost[ci]
    cut = 0
    cut_reg = 0            # cut nets driven by a register
    msgs = 0.0             # messages per primary cycle
    msgs_slack = 0.0       # ... whose receivers are all flop data pins
    inbound = [0.0] * k
    qedges = collections.defaultdict(float)  # (src, dst) -> msgs/cycle
    in_nets = [set() for _ in range(k)]
    out_nets = [set() for _ in range(k)]
    for n, (_, d, tr, _) in enumerate(D.nets):
        if d < 0:
            continue
        src = part[d]
        dst = collections.defaultdict(list)
        for r in D.readers[n]:
            if part[r] != src:
                dst[part[r]].append(r)
        if not dst:
            continue
        cut += 1
        cut_reg += D.flop[d]
        out_nets[src].add(n)
        rate = tr / D.cycles
        for q, rs in dst.items():
            in_nets[q].add(n)
            slack = all(D.flop[r] and D.cells[r][4][0] != n for r in rs)
            msgs += rate
            msgs_slack += rate if slack else 0
            inbound[q] += rate
            qedges[(src, q)] += rate
    # Internal latency of each partition: min register delay (in primary cycles) from
    # any cut input to any cut output, through the partition's own cells.
    lat = [float("inf")] * k
    comb_through = 0
    for p in range(k):
        if not in_nets[p] or not out_nets[p]:
            continue
        dist = {n: 0.0 for n in in_nets[p]}
        h = [(0.0, n) for n in in_nets[p]]
        best = float("inf")
        while h:
            dd, n = heapq.heappop(h)
            if dd > dist.get(n, float("inf")) or dd >= best:
                continue
            if n in out_nets[p] and n not in in_nets[p]:
                best = min(best, dd)
                continue
            for r in D.readers[n]:
                if part[r] != p:
                    continue
                c = D.cells[r]
                if D.flop[r] and c[4][0] == n:
                    continue  # through the clock pin: not a data path
                step = D.ratio[c[2]] / D.ratio[0] if D.flop[r] else 0.0
                for o in D.driven[r]:
                    nd = dd + step
                    if nd < dist.get(o, float("inf")):
                        dist[o] = nd
                        heapq.heappush(h, (nd, o))
        lat[p] = best
        comb_through += best == 0
    # Quotient graph: acyclic? minimum loop latency (node-weighted Floyd-Warshall).
    INF = float("inf")
    dmat = [[INF] * k for _ in range(k)]
    for (a, b) in qedges:
        dmat[a][b] = min(dmat[a][b], lat[b])
    for m in range(k):
        for i in range(k):
            if dmat[i][m] == INF:
                continue
            for j in range(k):
                v = dmat[i][m] + dmat[m][j]
                if v < dmat[i][j]:
                    dmat[i][j] = v
    loop = min(dmat[i][i] for i in range(k))
    return {"k": k, "load": load, "imbalance": max(load) / (sum(load) / k), "cut_nets": cut,
            "cut_reg_driven": cut_reg, "msgs_per_cycle": msgs, "msgs_flop_only": msgs_slack,
            "inbound": inbound, "acyclic": loop == INF, "min_loop_cycles": loop,
            "partition_latency": lat, "comb_through": comb_through,
            "quotient": {f"{a}->{b}": round(v, 4) for (a, b), v in sorted(qedges.items())}}


def model(m, total, msg_cost, sync_cost):
    """Uncalibrated time-per-cycle model for compiled partitions under conservative
    synchronization: the slowest partition's compute + receive cost, plus one
    synchronization per lookahead window (the minimum loop latency; free if acyclic)."""
    per = [l + msg_cost * i for l, i in zip(m["load"], m["inbound"])]
    L = m["min_loop_cycles"]
    sync = 0.0 if L == float("inf") else sync_cost / max(L, 0.5)
    t = max(per) + sync
    return {"time_per_cycle": t, "speedup": total / t}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("graph")
    ap.add_argument("--k", type=int, default=4)
    ap.add_argument("--algos", default=DEFAULT_ALGOS)
    ap.add_argument("--cost", choices=["static", "activity"], default="static",
                    help="static: compiled code evaluates every cell each edge (default); "
                         "activity: event-driven, cost follows profiled evaluations")
    ap.add_argument("--netlist", help="design .net (for hdl:* partitioners and --simulate)")
    ap.add_argument("--clock-ratio", default="")
    ap.add_argument("--msg-cost", type=float, default=20.0, help="model: cost units per message")
    ap.add_argument("--sync-cost", type=float, default=2000.0, help="model: cost units per synchronization")
    ap.add_argument("--out", help="directory for partition files (one LP per cell per line)")
    ap.add_argument("--simulate", type=int, default=0, metavar="CYCLES",
                    help="also run hdlpdes Time Warp on each partition and report measured speedup")
    ap.add_argument("--json")
    a = ap.parse_args()
    D = Design(a.graph)
    D.extra = ["--clock-ratio", a.clock_ratio] if a.clock_ratio else []
    cost = D.static if a.cost == "static" else D.activity
    total = sum(cost)
    k = a.k
    print(f"{D.name}: {len(D.cells)} cells, {len(D.nets)} nets, {len(D.ratio)} clock domain(s), "
          f"{a.cost} cost {total:.0f} units/cycle, k = {k}")
    doms = collections.Counter()
    for ci in range(len(D.cells)):
        doms[D.domain[ci]] += cost[ci]
    print("cost by clock domain: " + ", ".join(f"{D.g['clocks'][d]['name'] if D.g['clocks'] else d}"
                                               f" {100 * v / total:.0f}%" for d, v in sorted(doms.items())))
    results = []
    seq_wall = None
    for algo in a.algos.split(","):
        if algo == "hier":
            part = part_hier(D, k, cost)
        elif algo.startswith("hier:"):
            part = part_hier(D, k, cost, int(algo[5:]))
        elif algo == "domain":
            part = part_domain(D, k, cost)
        elif algo == "domain+hier":
            part = part_domain_hier(D, k, cost)
        elif algo == "metis":
            part = part_metis(D, k, cost)
        elif algo.startswith("band:"):
            part = part_band(D, k, cost, algo[5:])
        elif algo.startswith("hdl:"):
            part = part_hdl(D, k, algo[4:], a.netlist)
        elif algo.startswith("file:"):
            part = [int(x) for x in open(algo[5:]).read().split()]
        else:
            raise SystemExit(f"unknown partitioner {algo}")
        kk = max(part) + 1
        m = analyze(D, part, kk, cost)
        m["algo"] = algo
        m["model"] = model(m, total, a.msg_cost, a.sync_cost)
        if a.out:
            os.makedirs(a.out, exist_ok=True)
            fn = os.path.join(a.out, re.sub(r"[^A-Za-z0-9_.+-]", "_", algo) + ".part")
            open(fn, "w").write("\n".join(map(str, part)) + "\n")
            m["file"] = fn
        if a.simulate:
            if not a.netlist:
                raise SystemExit("--simulate needs --netlist")
            with tempfile.NamedTemporaryFile("w", suffix=".part", delete=False) as f:
                f.write("\n".join(map(str, part)) + "\n")
            cmd = [BIN, "sim", a.netlist, "--cycles", str(a.simulate), "--kernel", "tw", "--threads",
                   str(min(kk, os.cpu_count())), "--partition", "file:" + f.name, "--cancel", "lazy",
                   "--window-cycles", "16", "--json", "-"] + D.extra + (["--verify"] if seq_wall is None else [])
            js = json.loads(subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.splitlines()[-1])
            os.unlink(f.name)
            if seq_wall is None:
                seq_wall = js["seq"]["wall_sec"]
            m["measured"] = {"speedup": seq_wall / js["tw"]["wall_sec"], "efficiency": js["tw"]["efficiency"],
                             "verified": js.get("verified", True)}
        results.append(m)
    hdr = (f"{'partitioner':26s} {'imbal':>6s} {'cut':>5s} {'reg%':>5s} {'msg/cyc':>8s} {'flop-only%':>10s} "
           f"{'loops':>9s} {'comb-thru':>9s} {'model':>6s}" + (f" {'measured':>9s} {'eff':>5s}" if a.simulate else ""))
    print(hdr)
    print("-" * len(hdr))
    for m in results:
        loops = "acyclic" if m["acyclic"] else f"{m['min_loop_cycles']:.1f} cyc"
        line = (f"{m['algo']:26s} {m['imbalance']:6.2f} {m['cut_nets']:5d} "
                f"{100 * m['cut_reg_driven'] / max(1, m['cut_nets']):4.0f}% {m['msgs_per_cycle']:8.2f} "
                f"{100 * m['msgs_flop_only'] / max(1e-9, m['msgs_per_cycle']):9.0f}% {loops:>9s} "
                f"{m['comb_through']:9d} {m['model']['speedup']:5.2f}x")
        if a.simulate:
            ms = m["measured"]
            line += f" {ms['speedup']:8.2f}x {100 * ms['efficiency']:4.0f}%"
        print(line)
    print("model: uncalibrated, conservative sync over compiled partitions "
          f"(msg cost {a.msg_cost:g}, sync cost {a.sync_cost:g} units); "
          + ("measured: interpreted hdlpdes Time Warp, lazy cancellation" if a.simulate else ""))
    if a.json:
        json.dump({"design": D.name, "k": k, "cost_mode": a.cost, "total_cost": total,
                   "results": results}, open(a.json, "w"), indent=1, default=str)


if __name__ == "__main__":
    main()
