#!/usr/bin/env python3
"""Instance-level partitioner: partitions are sets of module instances, so every
partition is compiled from the original RTL (tools/gsplit.py inst: specs).

 1. Frontier: starting from the top, expand (flatten into glue) any instance whose cost
    exceeds total / (G * k), as long as its own logic is a small part of it (a thin
    wrapper); the rest stay whole. Cost comes from a tools/costs.py provider.
 2. Graph at the frontier: nets between instance ports (through the wires and glue of
    expanded modules), and each instance's combinational port-to-port paths (outputs
    whose fan-in reaches inputs without a register).
 3. Clusters: instances on a combinational cycle through ports must share a partition
    (a cut there would need zero-delay iteration between partitions).
 4. Cut weights: a bit costs 1, or --penalty when its driver port has combinational
    fan-in or a reader port combinational fan-out: such a cut puts a combinational
    path through a partition, which costs extra evaluations of whole partitions per
    cycle (tools/gsplit.py runs one phase per combinational depth).
 5. Preclusters: items joined by expensive nets merge (heaviest first) up to --cap of
    an ideal partition; then largest first to the least loaded partition (ties: most
    connected), then moves that lower the weighted cut without worsening balance.

usage: tools/ipart.py <design> --k K [--algo COST[+G]] [--out FILE] [--json-only]
  COST: a tools/costs.py provider (static, vprof); G: granularity (default 4)
"""
import argparse
import collections
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import costs  # noqa: E402

EDGE = {"$dff", "$dffe", "$sdff", "$sdffe", "$sdffce", "$adff", "$adffe", "$aldff", "$aldffe",
        "$dffsr", "$dffsre"}
ASYNC = {"$adff": ["ARST"], "$adffe": ["ARST"], "$aldff": ["AD", "ALOAD"], "$aldffe": ["AD", "ALOAD"],
         "$dffsr": ["SET", "CLR"], "$dffsre": ["SET", "CLR"]}


class CombInfo:
    """Combinational support of module outputs over module inputs (as tools/gsplit.py)."""

    def __init__(self, H):
        self.H, self.memo, self.info = H, {}, {}

    def _minfo(self, m):
        if m not in self.info:
            M = self.H[m]
            drv, inbit = {}, {}
            for cn, c in M["cells"].items():
                t = c["type"]
                dirs = ({pn: q["direction"] for pn, q in self.H[t]["ports"].items()} if t in self.H
                        else c.get("port_directions", {}))
                for pn, d in dirs.items():
                    if d == "output":
                        for x in c["connections"].get(pn, []):
                            if isinstance(x, int):
                                drv[x] = (cn, pn)
            for pn, q in M["ports"].items():
                if q["direction"] == "input":
                    for x in q["bits"]:
                        if isinstance(x, int):
                            inbit[x] = pn
            self.info[m] = (M, drv, inbit)
        return self.info[m]

    def sup(self, m, port):
        key = (m, port)
        if key in self.memo:
            return self.memo[key]
        self.memo[key] = set()
        M, drv, inbit = self._minfo(m)
        out, seen = set(), set()
        stack = [x for x in M["ports"][port]["bits"] if isinstance(x, int)]
        while stack:
            x = stack.pop()
            if x in seen:
                continue
            seen.add(x)
            if x in inbit:
                out.add(inbit[x])
                continue
            if x not in drv:
                continue
            cn, opn = drv[x]
            c = M["cells"][cn]
            t, con = c["type"], c["connections"]
            if t in self.H:
                for ip in self.sup(t, opn):
                    stack += [y for y in con.get(ip, []) if isinstance(y, int)]
            elif t in EDGE:
                for a in ASYNC.get(t, []):
                    stack += [y for y in con[a] if isinstance(y, int)]
            elif t == "$mem_v2":
                par = c["parameters"]
                abits = int(par["ABITS"], 2)
                for r in range(int(par["RD_PORTS"], 2)):
                    if not (int(par["RD_CLK_ENABLE"], 2) >> r) & 1:
                        stack += [y for y in con["RD_ADDR"][r * abits:(r + 1) * abits] if isinstance(y, int)]
            else:
                for pn, d in c.get("port_directions", {}).items():
                    if d == "input":
                        stack += [y for y in con[pn] if isinstance(y, int)]
        self.memo[key] = out
        return out


def frontier(tree, tot, own, k, G):
    """Instances to keep whole: expand heavy thin wrappers top-down."""
    T = tot[""] or 1.0
    limit = T / (G * k)
    items, stack = [], list(tree.kids[""])
    while stack:
        P = stack.pop()
        thin = own.get(P, 0.0) <= 0.1 * tot[P]
        if tot[P] > limit and tree.kids[P] and thin:
            stack += tree.kids[P]
        else:
            items.append(P)
    return sorted(items)


def graph(tree, items):
    """Nets between frontier items (global net ids), each item's port bits, and glue cells."""
    H, itemset = tree.H, set(items)
    nid = [0]
    ports = {}                     # item -> {port: [net]}
    glue = []                      # (path, cell) of expanded modules' own cells, global nets

    def fresh():
        nid[0] += 1
        return nid[0]

    def walk(P, m, pmap):
        loc = dict(pmap)

        def g(x):
            if not isinstance(x, int):
                return None
            if x not in loc:
                loc[x] = fresh()
            return loc[x]
        for cn, c in H[m]["cells"].items():
            Q = f"{P}.{cn}" if P else cn
            con = {pn: [g(x) for x in v] for pn, v in c["connections"].items()}
            if c["type"] in H:
                if Q in itemset:
                    ports[Q] = con
                else:
                    sub = {}
                    for pn, q in H[c["type"]]["ports"].items():
                        for x, n in zip(q["bits"], con.get(pn, [])):
                            if isinstance(x, int) and n is not None:
                                sub[x] = n
                    walk(Q, c["type"], sub)
            else:
                glue.append((Q, c, con))
    top = H[tree.design]
    pmap = {}
    for pn, q in top["ports"].items():
        for x in q["bits"]:
            if isinstance(x, int):
                pmap[x] = nid[0] = nid[0] + 1
    walk("", tree.design, pmap)
    return ports, glue


def comb_clusters(tree, items, ports, glue):
    """Union of items that lie on a combinational cycle through their ports."""
    H, ci = tree.H, CombInfo(tree.H)
    # node ids: ("o", item, port) / ("i", item, port) / ("g", idx)
    drivers = collections.defaultdict(list)
    readers = collections.defaultdict(list)
    adj = collections.defaultdict(set)
    for it in items:
        m = tree.mod[it]
        for pn, nets in ports[it].items():
            d = H[m]["ports"].get(pn, {}).get("direction")
            for n in nets:
                if n is None:
                    continue
                (drivers if d == "output" else readers)[n].append(("o" if d == "output" else "i", it, pn))
        for pn, q in H[m]["ports"].items():
            if q["direction"] == "output":
                for ip in ci.sup(m, pn):
                    adj[("i", it, ip)].add(("o", it, pn))
    for gi, (Q, c, con) in enumerate(glue):
        t = c["type"]
        node = ("g", gi)
        seq = t in EDGE
        for pn, d in c.get("port_directions", {}).items():
            for n in con.get(pn, []):
                if n is None:
                    continue
                if d == "output":
                    drivers[n].append(node)
                elif not seq:
                    readers[n].append(node)
    for n, ds in drivers.items():
        for dnode in ds:
            for r in readers.get(n, []):
                adj[dnode].add(r)
    # Tarjan (iterative) SCC
    index, low, onst, st, comp = {}, {}, set(), [], {}
    counter = [0]
    nodes = list(set(adj) | {v for vs in adj.values() for v in vs})
    for s in nodes:
        if s in index:
            continue
        work = [(s, iter(adj.get(s, ())))]
        index[s] = low[s] = counter[0]
        counter[0] += 1
        st.append(s)
        onst.add(s)
        while work:
            v, itr = work[-1]
            nxt = next(itr, None)
            if nxt is not None:
                if nxt not in index:
                    index[nxt] = low[nxt] = counter[0]
                    counter[0] += 1
                    st.append(nxt)
                    onst.add(nxt)
                    work.append((nxt, iter(adj.get(nxt, ()))))
                elif nxt in onst:
                    low[v] = min(low[v], index[nxt])
            else:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[v])
                if low[v] == index[v]:
                    while True:
                        w = st.pop()
                        onst.discard(w)
                        comp[w] = v
                        if w == v:
                            break
    parent = {it: it for it in items}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    first = {}
    for node, root in comp.items():
        if node[0] == "g":
            continue
        it = node[1]
        if root in first:
            parent[find(it)] = find(first[root])
        else:
            first[root] = it
    groups = collections.defaultdict(list)
    for it in items:
        groups[find(it)].append(it)
    return list(groups.values())


def comb_ports(tree, items):
    """Per item: output ports with combinational fan-in from its inputs, and input ports
    with combinational fan-out to its outputs."""
    ci, out = CombInfo(tree.H), {}
    for it in items:
        m = tree.mod[it]
        co, cin = set(), set()
        for pn, q in tree.H[m]["ports"].items():
            if q["direction"] == "output":
                s = ci.sup(m, pn)
                if s:
                    co.add(pn)
                    cin |= s
        out[it] = (co, cin)
    return out


def net_weights(tree, ports, combp, penalty):
    """Weighted nets between items: a bit costs 1 to cut, or `penalty` when its driver
    port has combinational fan-in or a reader port has combinational fan-out (the cut
    would put a combinational path through a partition: extra evals per cycle)."""
    ends = collections.defaultdict(list)
    for it, con in ports.items():
        dirs = tree.H[tree.mod[it]]["ports"]
        co, cin = combp[it]
        for pn, v in con.items():
            d = dirs.get(pn, {}).get("direction")
            hot = (d == "output" and pn in co) or (d != "output" and pn in cin)
            for n in v:
                if n is not None:
                    ends[n].append((it, hot))
    W = {}
    for n, es in ends.items():
        its = frozenset(it for it, _ in es)
        if len(its) > 1:
            W[its] = W.get(its, 0) + (penalty if any(h for _, h in es) else 1)
    return W


def preclusters(items, cost, W, clusters, cap):
    """Merge clusters joined by expensive nets, heaviest connection first, up to cap."""
    parent = {it: it for it in items}
    size = {}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for cl in clusters:
        for it in cl[1:]:
            parent[find(it)] = find(cl[0])
    for it in items:
        r = find(it)
        size[r] = size.get(r, 0.0) + cost[it]
    pair = collections.Counter()
    for its, w in W.items():
        roots = sorted({find(x) for x in its})
        for i in range(len(roots)):
            for j in range(i + 1, len(roots)):
                pair[(roots[i], roots[j])] += w / max(1, len(roots) - 1)
    for (a, b), w in sorted(pair.items(), key=lambda x: -x[1]):
        ra, rb = find(a), find(b)
        if ra == rb or w < 2:
            continue
        if size[ra] + size[rb] <= cap:
            parent[rb] = ra
            size[ra] += size.pop(rb)
    groups = collections.defaultdict(list)
    for it in items:
        groups[find(it)].append(it)
    return list(groups.values())


def assign(clusters, cost, W, k, seeds=None, passes=30):
    """Balanced assignment of clusters (atomic) to k partitions with weighted-cut
    refinement. seeds: groups of items placed together initially (largest first)."""
    C = len(clusters)
    w = [sum(cost[it] for it in cl) for cl in clusters]
    cl_of = {it: i for i, cl in enumerate(clusters) for it in cl}
    nets, ew = [], []
    for its, wt in W.items():
        s = {cl_of[x] for x in its}
        if len(s) > 1:
            nets.append(s)
            ew.append(wt)
    inc = collections.defaultdict(list)
    for e, s in enumerate(nets):
        for c in s:
            inc[c].append(e)
    part = [-1] * C
    load = [0.0] * k
    groups = [sorted({cl_of[it] for it in g}) for g in (seeds or [[cl[0]] for cl in clusters])]
    gw = [sum(w[c] for c in g) for g in groups]
    for gi in sorted(range(len(groups)), key=lambda i: -gw[i]):
        aff = collections.Counter()
        for c in groups[gi]:
            for e in inc[c]:
                for o in nets[e]:
                    if part[o] >= 0:
                        aff[part[o]] += ew[e]
        best = min(range(k), key=lambda p: (round(load[p] / (sum(w) / k + 1e-12), 2), -aff[p]))
        for c in groups[gi]:
            if part[c] < 0:
                part[c] = best
                load[best] += w[c]

    def cut():
        return sum(wt * (len({part[c] for c in s}) - 1) for s, wt in zip(nets, ew))

    def gain(c, q):
        """Weighted cut reduction of moving cluster c to partition q."""
        p, g = part[c], 0
        for e in inc[c]:
            cnt = collections.Counter(part[o] for o in nets[e])
            g += ew[e] * ((cnt[p] == 1) - (cnt[q] == 0))
        return g
    avg = sum(w) / k
    # balance: move (or swap) clusters off the heaviest partition while that lowers the
    # maximum load, preferring the moves that cost the least cut
    for _ in range(10 * C):
        hi = max(range(k), key=lambda p: load[p])
        if load[hi] <= 1.05 * avg:
            break
        best = None
        for c in range(C):
            if part[c] != hi:
                continue
            for q in range(k):
                if q == hi:
                    continue
                for c2 in [None] + [x for x in range(C) if part[x] == q and w[x] < w[c]]:
                    d = w[c] - (w[c2] if c2 is not None else 0.0)
                    nmax = max(max(load[p] for p in range(k) if p not in (hi, q)) if k > 2 else 0.0,
                               load[hi] - d, load[q] + d)
                    if nmax >= load[hi] - 1e-12:
                        continue
                    g = gain(c, q) + (gain(c2, hi) if c2 is not None else 0)
                    key = (round(nmax / avg, 2), -g)
                    if best is None or key < best[0]:
                        best = (key, c, q, c2, d)
        if best is None:
            break
        _, c, q, c2, d = best
        part[c] = q
        if c2 is not None:
            part[c2] = hi
        load[hi] -= d
        load[q] += d
    for _ in range(passes):
        improved = False
        for c in range(C):
            p = part[c]
            for q in range(k):
                if q == p:
                    continue
                mx_before = max(load)
                load[p] -= w[c]
                load[q] += w[c]
                ok = max(load) <= max(mx_before, 1.03 * avg)
                if ok and gain(c, q) > 0:
                    part[c] = q
                    improved = True
                    break
                load[p] += w[c]
                load[q] -= w[c]
        if not improved:
            break
    return part, load, cut()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("design")
    ap.add_argument("--k", type=int, required=True)
    ap.add_argument("--algo", default="vprof")
    ap.add_argument("--out")
    ap.add_argument("--penalty", type=float, default=32.0,
                    help="cut weight of a bit on a combinational path through its driver or reader")
    ap.add_argument("--cap", type=float, default=0.8,
                    help="largest precluster, as a fraction of total / k")
    a = ap.parse_args()
    cost_name, _, g = a.algo.partition("+")
    G = float(g) if g else 4.0
    tree, own = costs.instance_costs(a.design, cost_name)
    tot = costs.subtree(tree, own)
    items = frontier(tree, tot, own, a.k, G)
    ports, glue = graph(tree, items)
    clusters = comb_clusters(tree, items, ports, glue)
    cost = {it: tot[it] for it in items}
    W = net_weights(tree, ports, comb_ports(tree, items), a.penalty)
    seeds = preclusters(items, cost, W, clusters, a.cap * sum(cost.values()) / a.k)
    part, load, cut = assign(clusters, cost, W, a.k, seeds)
    units = {it: part[i] for i, cl in enumerate(clusters) for it in cl}
    T = sum(load) or 1
    big = sorted(clusters, key=lambda cl: -sum(cost[x] for x in cl))[0]
    print(f"{a.design}: {len(items)} instances, {len(clusters)} clusters, {len(seeds)} seeds ({cost_name} cost, G={G:g}); "
          f"largest cluster {len(big)} instance(s), {100 * sum(cost[x] for x in big) / T:.1f}%; "
          f"loads {', '.join(f'{100 * x / T:.1f}%' for x in load)}; weighted cut {cut:g}")
    res = {"design": a.design, "k": a.k, "algo": a.algo, "units": units,
           "predicted_load": [x / T for x in load], "cut_bits": cut, "cost_unit": cost_name}
    if a.out:
        json.dump(res, open(a.out, "w"), indent=1)


if __name__ == "__main__":
    main()
