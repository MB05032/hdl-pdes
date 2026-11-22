#!/usr/bin/env python3
"""Generic compiled partitioned simulation: any partition of an RTL netlist becomes one
Verilator model per partition, run in parallel under a conservative runtime.

Flow (roadmap phases 2-3):
 1. Re-elaborate the design with tools/synth_word.sh (yosys word-level JSON) and check
    that it reproduces designs/netlists/<design>_rtl.net exactly, so partition files
    (one LP index per hdlpdes cell, from tools/partan.py or `hdlpdes --dump-partition`)
    map onto yosys cells one to one.
 2. Tag every yosys cell with its partition and run `submod`: one flat module per
    partition, boundary signals become ports. Each module is verilated separately.
 3. Analyse each boundary output: the clocks of the flops / memory writes and the
    primary inputs in its combinational fan-in (its "support") tell when it can change.
    A partition whose boundary output depends combinationally on a boundary input
    (a combinational path through it) is rejected: it would need zero-lookahead
    iteration between partitions.
 4. Generate a runtime. Per directed partition pair there is a channel carrying
    messages (time c, horizon h, packed boundary values): the sender publishes one at
    every time its outputs to that receiver can change, with h = the next such time.
    A partition may process time t once every input channel's horizon is >= t; values
    published at c < t are applied first (the receiver's flops at t sample pre-edge
    values, exactly as in the monolithic model). This is Chandy-Misra-Bryant with
    lookahead derived from the design's clocking; it never rolls back.

Stimulus, clock phases and reset are identical to tools/verilator_ref.py, so primary
outputs are compared cycle by cycle against monolithic Verilator.

usage:
  tools/gsplit.py xcheck <design> <partition> [cycles] [seed] [--threads ...]
  tools/gsplit.py bench  <design> <partition> [--threads 1,2,4] [--target-sec S] [--reps N]
  tools/gsplit.py info   <design> <partition>
common options: --clock-ratio clk=2,clk_d1=3,...  --tag NAME (build directory name)
<partition> is a partition file (one LP index per hdlpdes cell), `partan:ALGO:K` (run
tools/partan.py, e.g. partan:metis:4 or 'partan:band:row\\[(\\d+)\\]:4'), `hier:K`, or
`one` (every cell in one partition: the flow's overhead, no parallelism).
"""
import argparse
import collections
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import verilator_ref as vr  # noqa: E402

ROOT = vr.ROOT
BUILD = os.path.join(ROOT, "build", "gsplit")
VINC = "/usr/share/verilator/include"
CFLAGS = "-O2 -march=native"
SEQ = {"$dff": ("Q", "CLK", "CLK_POLARITY")}
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")


def fresh(target, deps):
    return os.path.exists(target) and all(os.path.getmtime(target) >= os.path.getmtime(d) for d in deps)


def sh(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode:
        sys.exit(f"command failed: {' '.join(cmd)[:300]}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
    return r.stdout


def prepare(design):
    """Yosys word-level JSON of the design, checked against the shipped netlist."""
    d = os.path.join(BUILD, design)
    os.makedirs(d, exist_ok=True)
    yj, yn = os.path.join(d, "y.json"), os.path.join(d, "y.net")
    deps = vr.sources(design) + [vr.netlist(design), os.path.join(ROOT, "tools", "synth_word.sh"),
                                 os.path.join(ROOT, "tools", "yosys2wnet.py")]
    if not fresh(yj, deps):
        sh([os.path.join(ROOT, "tools", "synth_word.sh"), design, yj] + vr.sources(design))
        sh([sys.executable, os.path.join(ROOT, "tools", "yosys2wnet.py"), yj, design, yn])
        if open(yn).read() != open(vr.netlist(design)).read():
            os.remove(yj)
            sys.exit(f"{design}: re-elaborated netlist differs from {vr.netlist(design)}; rebuild it (make rtl)")
    return d


def partan_partition(design, algo, k):
    """Run a tools/partan.py partitioner and return its partition file."""
    g = os.path.join(BUILD, design, "graph.json")
    if not fresh(g, [vr.netlist(design)]):
        sh([vr.BIN, "graph", vr.netlist(design), "--out", g, "--profile-cycles", "1000"])
    safe = re.sub(r"[^A-Za-z0-9_.+-]", "_", algo)
    out = os.path.join(BUILD, design, f"partan_{safe}_{k}")
    os.makedirs(out, exist_ok=True)
    sh([sys.executable, os.path.join(ROOT, "tools", "partan.py"), g, "--k", str(k), "--algos", algo,
        "--netlist", vr.netlist(design), "--out", out])
    return os.path.join(out, safe + ".part")


def elaborate(design):
    """Yosys elaboration of the design hierarchy (proc'd, not flattened), cached per
    design: (path of the JSON, its modules)."""
    d = os.path.join(BUILD, design)
    hj = os.path.join(d, "hier.json")
    srcs = vr.sources(design)
    os.makedirs(d, exist_ok=True)
    ys = os.path.join(d, "hier.ys")
    dfl = "".join(f" -D{x}" for x in vr.defines(design))
    script = ("".join(f"read_verilog -sv{dfl} {f}\n" for f in srcs) +
              f"hierarchy -top {design}\nproc\nopt_clean\nmemory_collect\nwrite_json {hj}.tmp\n")
    if not (fresh(hj, srcs) and os.path.exists(ys) and open(ys).read() == script):
        open(ys, "w").write(script)
        sh(["yosys", "-q", "-s", ys])
        os.replace(hj + ".tmp", hj)
    return hj, json.load(open(hj))["modules"]


def ipart_partition(design, algo, k):
    """Run a tools/ipart.py instance-level partitioner and return its partition file."""
    safe = re.sub(r"[^A-Za-z0-9_.+-]", "_", algo)
    out = os.path.join(BUILD, design, "ipart", f"{safe}_{k}.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    sh([sys.executable, os.path.join(ROOT, "tools", "ipart.py"), design, "--k", str(k), "--algo", algo,
        "--out", out])
    return out


def load_partition(design, spec, ncells):
    if spec == "one":
        return [0] * ncells
    if spec.startswith("hier:"):            # hier:K = partan hier:1 into K partitions
        spec = partan_partition(design, "hier:1", int(spec[5:]))
    elif spec.startswith("partan:"):        # partan:ALGO:K, e.g. partan:metis:4
        algo, _, k = spec[7:].rpartition(":")
        spec = partan_partition(design, algo, int(k))
    part = [int(x) for x in open(spec).read().split()]
    if len(part) != ncells:
        sys.exit(f"{spec}: {len(part)} entries, netlist has {ncells} cells")
    return part


# ---------------------------------------------------------------------------------------
# extraction and analysis

def isolate(F, top):
    """Give every cross-partition driver its own wire: bits driven in partition p and
    read elsewhere (or by a primary output) get a fresh bit inside p, joined to the
    original bit by an untagged top-level $pos buffer. Without this, a wire driven
    from several partitions (a bus of per-core signals) becomes an inout port."""
    mods = F["modules"]
    T = mods[top]

    def dirs(c):
        if c["type"] in mods:
            return {pn: q["direction"] for pn, q in mods[c["type"]]["ports"].items()}
        return c.get("port_directions", {})
    part = {cn: c["attributes"]["submod"] for cn, c in T["cells"].items()}
    drv, readers = {}, collections.defaultdict(set)
    for cn, c in T["cells"].items():
        for pn, d in dirs(c).items():
            for x in c["connections"].get(pn, []):
                if isinstance(x, int):
                    if d == "output":
                        drv[x] = cn
                    else:
                        readers[x].add(part[cn])
    outs = {x for q in T["ports"].values() if q["direction"] == "output" for x in q["bits"] if isinstance(x, int)}
    need = set(x for x, cn in drv.items() if (readers[x] - {part[cn]}) or x in outs)
    # a wire with drivers in several partitions becomes a port of each of them, so
    # every bit of it must be isolated, even bits read only where they are driven
    # ... and since isolated bits end up driven from the top level, any wire holding an
    # isolated bit must be isolated entirely (to a fixpoint: bits can be in several wires)
    wires = [[x for x in q["bits"] if isinstance(x, int) and x in drv] for q in T["netnames"].values()]
    changed = True
    while changed:
        changed = False
        for bits in wires:
            if bits and (len({part[drv[x]] for x in bits}) > 1 or need.intersection(bits)) and \
                    not need.issuperset(bits):
                need.update(bits)
                changed = True
    nb = 1 + max([x for q in T["netnames"].values() for x in q["bits"] if isinstance(x, int)] +
                 [x for c in T["cells"].values() for v in c["connections"].values() for x in v if isinstance(x, int)])
    new, groups = {}, []
    for cn, c in list(T["cells"].items()):        # one buffer per (driver, port)
        for pn, d in dirs(c).items():
            if d != "output":
                continue
            g = [x for x in c["connections"].get(pn, []) if isinstance(x, int) and x in need and x not in new]
            for x in g:
                new[x] = nb
                nb += 1
            if g:
                groups.append(g)
    for cn, c in T["cells"].items():
        for pn, d in dirs(c).items():
            v = c["connections"].get(pn, [])
            if d == "output":
                c["connections"][pn] = [new.get(x, x) if isinstance(x, int) else x for x in v]
            else:
                c["connections"][pn] = [new[x] if isinstance(x, int) and x in new and part[drv[x]] == part[cn]
                                        else x for x in v]
    for i, g in enumerate(groups):
        w = str(bin(len(g)))[2:]
        T["cells"][f"$iso${i}"] = {"hide_name": 1, "type": "$pos",
                                   "parameters": {"A_SIGNED": "0", "A_WIDTH": w, "Y_WIDTH": w},
                                   "attributes": {"keep": "1"}, "port_directions": {"A": "input", "Y": "output"},
                                   "connections": {"A": [new[x] for x in g], "Y": g}}
        T["netnames"][f"$isow${i}"] = {"hide_name": 1, "bits": [new[x] for x in g], "attributes": {}}
    return len(need)


SEQ_TYPES = {"$dff", "$dffe", "$sdff", "$sdffe", "$sdffce", "$adff", "$adffe", "$aldff", "$aldffe",
             "$dffsr", "$dffsre", "$mem_v2", "$dlatch", "$adlatch", "$dlatchsr", "$sr"}


def replicate(F, top, assign, fixed, dup=()):
    """Cut only at registers: every combinational glue cell moves to the partitions of
    the registers / memories / unit instances its outputs reach through combinational
    logic, and is replicated (RepCut-style) when they lie in several partitions. Then
    no partition passes a value combinationally from one boundary to another through
    glue logic. Unit instances in `dup` are treated the same way (copied whole, with
    their state, into every partition that reads them). Returns the number of replicas."""
    sys.setrecursionlimit(1000000)
    mods = F["modules"]
    T = mods[top]
    cells = T["cells"]

    def dirs(c):
        if c["type"] in mods:
            return {pn: q["direction"] for pn, q in mods[c["type"]]["ports"].items()}
        return c.get("port_directions", {})

    def comb(cn):
        return cn in dup or (cn not in fixed and cells[cn]["type"] not in SEQ_TYPES and cells[cn]["type"] not in mods)
    drv, readers = {}, collections.defaultdict(list)
    for cn, c in cells.items():
        for pn, d in dirs(c).items():
            for x in c["connections"].get(pn, []):
                if isinstance(x, int):
                    if d == "output":
                        drv[x] = cn
                    else:
                        readers[x].append(cn)
    pos = {x for q in T["ports"].values() if q["direction"] == "output" for x in q["bits"] if isinstance(x, int)}
    # partitions each combinational cell feeds (through combinational cells). Cells can
    # form cycles at cell level without a combinational loop (unit instances: a -> b on
    # one port pair, b -> a on another), so sinks are unions over strongly connected
    # components (iterative Tarjan; SCCs complete in reverse topological order)
    succ, base = {}, {}
    for cn, c in cells.items():
        if not comb(cn):
            continue
        sc, bs = set(), set()
        for pn, d in dirs(c).items():
            if d != "output":
                continue
            for x in c["connections"].get(pn, []):
                if not isinstance(x, int):
                    continue
                if x in pos:
                    bs.add(assign[cn])
                for r in readers[x]:
                    if comb(r):
                        sc.add(r)
                    else:
                        bs.add(assign[r])
        succ[cn], base[cn] = sorted(sc), bs
    S, idx, low, onst, st, n = {}, {}, {}, set(), [], 0
    for root in succ:
        if root in idx:
            continue
        work = [(root, 0)]
        while work:
            v, i = work.pop()
            if i == 0:
                idx[v] = low[v] = n
                n += 1
                st.append(v)
                onst.add(v)
            if i < len(succ[v]):
                work.append((v, i + 1))
                w = succ[v][i]
                if w not in idx:
                    work.append((w, 0))
                elif w in onst:
                    low[v] = min(low[v], idx[w])
                continue
            if low[v] == idx[v]:
                comp = []
                while True:
                    w = st.pop()
                    onst.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                out = set()
                for w in comp:
                    out |= base[w]
                    for r in succ[w]:
                        if r in S:
                            out |= S[r]
                for w in comp:
                    S[w] = out
            if work:
                u = work[-1][0]
                low[u] = min(low[u], low[v])

    def sinks(cn):
        return S[cn] or {assign[cn]}
    copies = {}
    for cn in list(cells):
        if comb(cn):
            ps = sorted(sinks(cn))
            prim = assign[cn] if assign[cn] in ps else ps[0]
            assign[cn] = prim
            copies[(cn, prim)] = cn
            for p in ps:
                if p != prim:
                    copies[(cn, p)] = f"{cn}$rep{p}"
    nb = 1 + max([x for q in T["netnames"].values() for x in q["bits"] if isinstance(x, int)] +
                 [x for c in cells.values() for v in c["connections"].values() for x in v if isinstance(x, int)])
    remap = {}     # (replica name, original bit) -> replica bit
    for (cn, p), name in copies.items():
        if name == cn:
            continue
        c = json.loads(json.dumps(cells[cn]))
        for pn, d in dirs(c).items():
            if d == "output":
                v = []
                for x in c["connections"][pn]:
                    if isinstance(x, int):
                        remap[(name, x)] = nb
                        v.append(nb)
                        nb += 1
                    else:
                        v.append(x)
                c["connections"][pn] = v
        cells[name] = c
        assign[name] = p
    # every reader takes a combinational input from the copy in its own partition
    for name, c in cells.items():
        p = assign[name]
        for pn, d in dirs(c).items():
            if d == "output":
                continue
            v = []
            for x in c["connections"].get(pn, []):
                d0 = drv.get(x) if isinstance(x, int) else None
                if d0 is not None and comb(d0) and (d0, p) in copies:
                    rep = copies[(d0, p)]
                    v.append(x if rep == d0 else remap[(rep, x)])
                else:
                    v.append(x)
            c["connections"][pn] = v
    return sum(1 for (cn, p), nm in copies.items() if nm != cn)


def feedthroughs(H, m, memo):
    """Output bits of module m that are wires from one of its input bits, through any
    depth of submodules: {(out port, idx): (in port, idx)}."""
    if m in memo:
        return memo[m]
    memo[m] = {}
    M = H[m]
    parent = {}

    def find(x):
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x
    for c in M["cells"].values():
        if c["type"] in H:
            for (op, oi), (ip, ii) in feedthroughs(H, c["type"], memo).items():
                o, i = c["connections"][op][oi], c["connections"][ip][ii]
                if isinstance(o, int) and isinstance(i, int):
                    parent[find(o)] = find(i)
    inbit = {}
    for pn, q in M["ports"].items():
        if q["direction"] == "input":
            for i, x in enumerate(q["bits"]):
                if isinstance(x, int):
                    inbit[find(x)] = (pn, i)
    ft = {}
    for pn, q in M["ports"].items():
        if q["direction"] == "output":
            for i, x in enumerate(q["bits"]):
                if isinstance(x, int) and find(x) in inbit:
                    ft[(pn, i)] = inbit[find(x)]
    memo[m] = ft
    return ft


def bypass_feedthroughs(H, top, units):
    """Readers of a unit's feedthrough output read the corresponding input's net instead,
    so clocks and resets distributed through wrapper modules reach every partition as
    the primary signals they are. Returns the number of bypassed bits."""
    memo, sub = {}, {}
    for cn in units:
        c = top["cells"].get(cn)
        if c is None or c["type"] not in H:
            continue
        for (op, oi), (ip, ii) in feedthroughs(H, c["type"], memo).items():
            o, i = c["connections"][op][oi], c["connections"][ip][ii]
            if isinstance(o, int) and o != i:
                sub[o] = i

    def res(x):
        seen = 0
        while x in sub and seen < 1000:
            x, seen = sub[x], seen + 1
        return x
    if not sub:
        return 0
    for cn, c in top["cells"].items():
        dirs = ({pn: q["direction"] for pn, q in H[c["type"]]["ports"].items()} if c["type"] in H
                else c.get("port_directions", {}))
        for pn, v in c["connections"].items():
            if dirs.get(pn) != "output":
                c["connections"][pn] = [res(x) if isinstance(x, int) else x for x in v]
    return len(sub)   # (primary outputs keep the unit's output net, still driven)


def cell_path(cname):
    """Instance path of a flattened cell name (as tools/yosys2wnet.py)."""
    if cname.startswith("$flatten\\"):
        inst = cname[len("$flatten\\"):]
        inst = inst[:inst.rfind(".$")] if ".$" in inst else inst[:inst.rfind(".")]
        return inst.replace("\\", "")
    if cname.startswith("$"):
        return ""
    return cname.replace("\\", "").rpartition(".")[0]

class Split:
    """Partitioned design: modules, ports, channels, stimulus and output maps."""

    def __init__(self, design, spec, tag=None, mode="auto", replicate=True, expand_comb=False, dup_max=0.02):
        self.design, self.mode, self.replicate, self.expand_comb = design, mode, replicate, expand_comb
        self.dup_max = dup_max
        self.notes = []
        if spec.startswith(("inst:", "ipart:")):
            self._init_inst(design, spec, tag)
            return
        d = prepare(design)
        yj = json.load(open(os.path.join(d, "y.json")))
        mod = yj["modules"][design]
        ncells = sum(1 + int(c["parameters"]["RD_PORTS"], 2) if c["type"] == "$mem_v2" else 1
                     for c in mod["cells"].values())
        part = load_partition(design, spec, ncells)
        tag = tag or re.sub(r"[^A-Za-z0-9_]+", "_", spec if ":" in spec else
                            os.path.basename(spec).replace(".part", ""))
        self.dir = os.path.join(d, f"{tag}_{mode}")
        os.makedirs(self.dir, exist_ok=True)
        tj = self._tag_rtl(part) if mode in ("rtl", "auto") else None
        if tj is None:
            self.mode = mode = "netlist"
            tj = self._tag_netlist(yj, mod, part)
        else:
            self.mode = mode = "rtl"
        self._finish(tj)

    def _init_inst(self, design, spec, tag):
        """inst:FILE (JSON {"units": {instance path: partition}}) or ipart:ALGO:K."""
        if spec.startswith("ipart:"):
            algo, _, k = spec[6:].rpartition(":")
            spec = "inst:" + ipart_partition(design, algo, int(k))
        f = spec[5:]
        units = {P: int(q) for P, q in json.load(open(f))["units"].items()}
        tag = tag or re.sub(r"[^A-Za-z0-9_]+", "_", os.path.basename(f).replace(".json", ""))
        self.dir = os.path.join(BUILD, design, f"{tag}_inst" + (f"_d{round(100 * self.dup_max, 2):g}"
                                                                if self.expand_comb else ""))
        os.makedirs(self.dir, exist_ok=True)
        self.mode = "rtl"
        # combinational logic duplication: a unit instance that carries a combinational
        # path from one partition boundary to another is expanded (its logic becomes glue,
        # its child instances units of the same partition), repeatedly, until no unit
        # does; replicate() then copies combinational glue into every partition it feeds,
        # so that cuts fall on registers and no partition needs a combinational phase
        # A wrapper (an instance with child instances) is expanded: its own logic becomes
        # glue, its children units of the same partition. A leaf instance is duplicated
        # whole, compiled from source, into every partition that reads it (state and all:
        # every copy sees the same inputs, so all copies hold the same state).
        # Which: a thin wrapper (own logic <= 10% of its subtree, static cost) is expanded;
        # anything else is duplicated if its subtree costs at most dup_max (fraction of the
        # design), else kept, and its paths run in combinational phases.
        expand, dup, keep, rounds = {}, set(), set(), 0
        own = tot = None
        while True:
            self.notes = []
            self._finish(self._tag_inst(units, expand, dup))
            cu = self._comb_units() if self.expand_comb and self.replicate else {}
            cu = {P: q for P, q in cu.items() if P not in expand and P not in dup and P not in keep}
            if not cu or rounds >= 16:
                break
            if own is None:
                import costs
                tree = costs.Tree(design)
                own = costs.static_costs(tree)
                tot = costs.subtree(tree, own)
            T = tot[""] or 1.0
            for P, q in cu.items():
                if any(c["type"] in self.H for c in self.H[self.units[P][0]]["cells"].values()) and \
                        own.get(P, 0.0) <= 0.1 * tot.get(P, 0.0):
                    expand[P] = q
                elif tot.get(P, 0.0) <= self.dup_max * T:
                    dup.add(P)
                else:
                    keep.add(P)
            rounds += 1
        if expand or dup or keep:
            self.notes.insert(0, f"combinational paths between partitions: expanded {len(expand)} wrapper "
                                 f"instance(s), duplicated {len(dup)} instance(s), kept {len(keep)} "
                                 f"({rounds} round(s))" + (f"; kept: {', '.join(sorted(keep)[:4])}" if keep else ""))
        self.expanded, self.duplicated, self.kept = expand, dup, keep

    def _finish(self, tj):
        design = self.design
        pj = os.path.join(self.dir, "post.json")
        script = f"read_json {tj}\nhierarchy -top {design}\nsubmod\nopt_clean\nwrite_json {pj}\n"
        ys = os.path.join(self.dir, "submod.ys")
        open(ys, "w").write(script)
        sh(["yosys", "-q", "-s", ys])
        self.post = json.load(open(pj))
        self.k = sum(1 for c in self.post["modules"][design]["cells"].values() if c["type"] != "$pos")
        self.ins, self.outs, self.clocks, self.reset = vr.ports(design)
        self._memo, self._minfo = {}, {}
        self._analyse()
        self._write_verilog()

    def _tag_netlist(self, yj, mod, part):
        """Netlist mode: every yosys word-level cell goes to its partition (exact, but
        the partitions are compiled from a flat netlist, which Verilator runs slower)."""
        renum = {p: i for i, p in enumerate(sorted(set(part)))}
        ci = 0
        for c in mod["cells"].values():
            n = 1 + int(c["parameters"]["RD_PORTS"], 2) if c["type"] == "$mem_v2" else 1
            # a memory goes with its (majority) read ports, so that only its write port
            # signals cross a boundary: they are sampled at the write clock edge, like a
            # flop's inputs, while a read across a boundary would be combinational
            own = part[ci + 1:ci + n] or part[ci:ci + 1]
            c.setdefault("attributes", {})["submod"] = f"p{renum[collections.Counter(own).most_common(1)[0][0]]}"
            ci += n
        isolate(yj, self.design)
        tj = os.path.join(self.dir, "tagged.json")
        json.dump(yj, open(tj, "w"))
        return tj

    def _elaborate(self):
        return elaborate(self.design)

    def _tag_inst(self, spec, expand=None, dup=()):
        """Instance flow: the partition names module instances (path -> partition).
        Every other instance that is not an ancestor of a named one is a unit too, placed
        with its neighbours; only the logic of ancestors is flattened (glue).
        expand: further instances to flatten {path: partition} (their child instances
        become units of that partition; their own logic is glue placed there)."""
        design = self.design
        hj, H = self._elaborate()
        expand = expand or {}
        spec = dict(spec)
        anc = set(expand)
        for P in list(spec) + list(expand):
            parts = P.split(".")
            anc |= {".".join(parts[:i]) for i in range(1, len(parts))}
        for P, q in expand.items():
            spec[P] = q
        seen = set()
        forced = set()
        while True:
            units, glue = {}, set()

            def walk(m, prefix, inh):
                for cn, c in H[m]["cells"].items():
                    if c["type"] not in H:
                        continue
                    P = prefix + cn
                    seen.add(P)
                    q = spec.get(P, inh)
                    if P in anc or c["type"] in forced:
                        glue.add(c["type"])
                        walk(c["type"], P + ".", q)
                    else:
                        units[P] = (c["type"], q)
            walk(design, "", None)
            bad = {t for t, _ in units.values()} & glue
            if not bad:
                break
            forced |= bad
        missing = [P for P in spec if P not in seen]
        if missing:
            sys.exit(f"partition names unknown instance(s): {', '.join(missing[:5])}")
        if forced:
            self.notes.append(f"module(s) {', '.join(sorted(forced)[:4])} are both expanded and units: "
                              "flattened everywhere")
        return self._place(hj, H, units, {}, None, glue_hint=expand, dup=dup)

    def _tag_rtl(self, part):
        """RTL mode: snap the partition to module instances. The coarsest instances whose
        cells all lie in one partition become units, compiled from the original Verilog;
        only the logic above them (glue) is flattened into the partition modules."""
        design = self.design
        hj, H = self._elaborate()
        # partition share of every hdlpdes cell path
        paths = {}
        for line in open(vr.netlist(design)):
            if line.startswith("path "):
                _, ci, pth = line.split(None, 2)
                paths[int(ci)] = pth.strip()
        bypath = collections.defaultdict(collections.Counter)
        for ci, pp in enumerate(part):
            bypath[paths.get(ci, "")][pp] += 1

        def share(P):
            c = collections.Counter()
            for q, cnt in bypath.items():
                if q == P or q.startswith(P + "."):
                    c.update(cnt)
            return c

        def is_inst(c):
            return c["type"] in H

        def leaf(m):
            return not any(is_inst(c) for c in H[m]["cells"].values())

        forced_glue = set()
        while True:
            units, glue, conflict = {}, set(), False
            split_leaves = []

            def walk(m, prefix):
                for cn, c in H[m]["cells"].items():
                    if not is_inst(c):
                        continue
                    P = prefix + cn
                    sh_ = share(P)
                    tot = sum(sh_.values())
                    maj, mc = sh_.most_common(1)[0] if tot else (None, 0)
                    # a unit keeps its source RTL; an instance the partition really splits
                    # (< 98% in one partition) is flattened into glue, even a leaf module
                    if c["type"] not in forced_glue and (tot == 0 or mc >= 0.98 * tot):
                        units[P] = (c["type"], maj)
                    else:
                        if leaf(c["type"]) and tot > 50:
                            split_leaves.append(P)
                        glue.add(c["type"])
                        walk(c["type"], P + ".")
            walk(design, "")
            if design in H and not any(is_inst(c) for c in H[design]["cells"].values()):
                split_leaves.append("(top)")     # a flat design: everything would be glue
            bad = {t for t, _ in units.values()} & glue
            if not bad:
                break
            forced_glue |= bad
        if split_leaves and self.mode == "auto":
            self.notes.append(f"partition splits leaf module(s) {', '.join(split_leaves[:3])}: netlist flow")
            return None
        # partitions of units with no hdlpdes cells: their parent's majority
        for P, (t, maj) in list(units.items()):
            if maj is None:
                par = P.rsplit(".", 1)[0] if "." in P else ""
                units[P] = (t, share(par).most_common(1)[0][0] if share(par) else part[0])
        for P, (t, maj) in units.items():
            sh_ = share(P)
            tot = sum(sh_.values())
            if tot and sh_[maj] < tot:
                self.notes.append(f"snapped {tot - sh_[maj]} of {tot} cells of {P} to its majority partition")
        # glue cells: the partition of the hdlpdes cell driving a net of the same public
        # name; cells without one vote with their neighbours; then the instance path
        name2part, netdrv, ci = {}, {}, 0
        for line in open(vr.netlist(design)):
            if line.startswith("c "):
                netdrv[int(line.split()[2])] = ci
                ci += 1
            elif line.startswith("name "):
                _, n, nm = line.split(None, 2)
                if int(n) in netdrv:
                    name2part[nm.strip()] = part[netdrv[int(n)]]

        def glue_part(cn):
            P = cell_path(cn)
            while True:
                sh_ = share(P) if P else collections.Counter(part)
                if sh_:
                    return sh_.most_common(1)[0][0]
                P = P.rsplit(".", 1)[0] if "." in P else ""
        return self._place(hj, H, units, name2part, glue_part)

    def _place(self, hj, H, units, name2part, glue_part, glue_hint=None, dup=()):
        """Flatten everything but the units, place the glue cells, tag them for submod.
        units: path -> (module, partition or None: placed with its neighbours).
        glue_hint: instance path -> partition for the logic flattened from it."""
        design = self.design
        unit_types = {t for t, _ in units.values()}
        fj = os.path.join(self.dir, "flat.json")
        ys = os.path.join(self.dir, "flat.ys")
        HJ = json.load(open(hj))
        for t in unit_types:
            HJ["modules"][t].setdefault("attributes", {})["keep_hierarchy"] = "1"
        kj = os.path.join(self.dir, "keep.json")
        json.dump(HJ, open(kj, "w"))
        open(ys, "w").write(f"read_json {kj}\nhierarchy -top {design}\nflatten\nopt_clean\nwrite_json {fj}\n")
        sh(["yosys", "-q", "-s", ys])
        F = json.load(open(fj))
        top = F["modules"][design]
        nbyp = bypass_feedthroughs(H, top, units)
        if nbyp:
            self.notes.append(f"bypassed {nbyp} feedthrough bit(s) of unit instances (clock/reset distribution)")
        bitname = {}
        for nm, v in sorted(top["netnames"].items(), key=lambda x: len(x[0])):
            if not v.get("hide_name"):
                for x in v["bits"]:
                    if isinstance(x, int):
                        bitname.setdefault(x, nm)

        def cdirs(c):
            if c["type"] in F["modules"]:
                return {pn: q["direction"] for pn, q in F["modules"][c["type"]]["ports"].items()}
            return c.get("port_directions", {})
        assign, obits, ibits = {}, {}, {}
        drv_of, rd_of = {}, collections.defaultdict(list)
        for cn, c in top["cells"].items():
            d = cdirs(c)
            obits[cn] = [x for pn, v in c["connections"].items() if d.get(pn) == "output" for x in v if isinstance(x, int)]
            ibits[cn] = [x for pn, v in c["connections"].items() if d.get(pn) != "output" for x in v if isinstance(x, int)]
            for x in obits[cn]:
                drv_of[x] = cn
            for x in ibits[cn]:
                rd_of[x].append(cn)
            if cn in units:
                if units[cn][1] is not None:
                    assign[cn] = units[cn][1]
                continue
            votes = collections.Counter(name2part[bitname[x]] for x in obits[cn]
                                        if x in bitname and bitname[x] in name2part)
            if votes:
                assign[cn] = votes.most_common(1)[0][0]
            elif glue_hint:
                q = cell_path(cn)
                while q not in glue_hint and q:
                    q = q.rpartition(".")[0]
                if q in glue_hint:
                    assign[cn] = glue_hint[q]
        missing = [P for P in units if P not in top["cells"]]
        if missing:
            sys.exit(f"internal error: unit instance(s) lost in flattening: {', '.join(missing[:3])}")
        if glue_part is None:
            # instance flow: every unplaced cell joins its nearest placed neighbour
            # (breadth first from the named units, through glue and unnamed units)
            frontier = collections.deque(assign)
            while frontier:
                cn = frontier.popleft()
                for x in obits[cn] + ibits[cn]:
                    for nb in ([drv_of[x]] if x in drv_of else []) + rd_of.get(x, []):
                        if nb not in assign:
                            assign[nb] = assign[cn]
                            frontier.append(nb)
            if not assign:
                sys.exit("partition names no instance")
            first = collections.Counter(assign.values()).most_common(1)[0][0]
            glue_part = lambda cn: first  # noqa: E731
            for cn, (t, q) in units.items():
                units[cn] = (t, assign.get(cn, first))
        for _ in range(50):
            changed = False
            for cn in top["cells"]:
                if cn in assign:
                    continue
                votes = collections.Counter()
                for x in ibits[cn]:
                    if drv_of.get(x) in assign and drv_of[x] not in units:
                        votes[assign[drv_of[x]]] += 1
                for x in obits[cn]:
                    for r in rd_of[x]:
                        if r in assign and r not in units:
                            votes[assign[r]] += 1
                if votes:
                    assign[cn] = votes.most_common(1)[0][0]
                    changed = True
            if not changed:
                break
        for cn in top["cells"]:
            if cn not in assign:
                assign[cn] = glue_part(cn)
        # a glue memory goes with the readers of its read data, so that only its write
        # port (sampled at the write clock) crosses a boundary, never its async read
        for cn, c in top["cells"].items():
            if c["type"] == "$mem_v2" and cn not in units:
                votes = collections.Counter(assign[r] for x in c["connections"].get("RD_DATA", [])
                                            if isinstance(x, int) for r in rd_of.get(x, []) if r in assign)
                if votes:
                    assign[cn] = votes.most_common(1)[0][0]
        if self.replicate:
            nrep = replicate(F, design, assign, set(units), set(dup))
            if nrep:
                self.notes.append(f"replicated {nrep} combinational glue cell(s) / duplicated unit(s) "
                                  "so that cuts fall on registers")
        renum = {p: i for i, p in enumerate(sorted(set(assign.values())))}
        counts = collections.Counter()
        for cn, c in top["cells"].items():
            p = assign.get(cn)
            counts[renum[p]] += 1
            c.setdefault("attributes", {})["submod"] = f"p{renum[p]}"
        # drop partitions that ended up empty
        live = sorted(counts)
        rr = {p: i for i, p in enumerate(live)}
        for c in top["cells"].values():
            c["attributes"]["submod"] = f"p{rr[int(c['attributes']['submod'][1:])]}"
        self.units = units
        self.unit_part = {cn: rr[renum[assign[cn]]] for cn in units if cn in assign}
        self.unit_assign = {cn: assign[cn] for cn in units if cn in assign}   # partition numbering of the spec
        self.H = H
        isolate(F, design)
        tj = os.path.join(self.dir, "tagged.json")
        json.dump(F, open(tj, "w"))
        return tj

    def _analyse(self):
        design, post = self.design, self.post
        top = post["modules"][design]
        clockset = set(self.clocks)
        rname = self.reset[0] if self.reset else None
        base, dom = {}, {}
        b = 0
        for q in self.ins:
            base[q["name"]], dom[q["name"]] = b, q["domain"]
            b += q["width"]
        self.base, self.dom = base, dom
        src = {}   # top bit -> ("pi", name, idx) | ("inst", partition, port, idx)
        for pn, p in top["ports"].items():
            if p["direction"] == "input":
                for i, x in enumerate(p["bits"]):
                    src[x] = ("pi", pn, i)
        self.mods = {}     # partition -> module name
        insts = {}
        alias = {}
        for cn, c in top["cells"].items():
            if c["type"] == "$pos":
                for a, y in zip(c["connections"]["A"], c["connections"]["Y"]):
                    alias[y] = a
                continue
            m = re.search(r"_p(\d+)$", c["type"])
            if not m:
                sys.exit(f"unexpected top-level cell {cn} ({c['type']})")
            p = int(m.group(1))
            self.mods[p] = c["type"]
            insts[p] = c
            ports = post["modules"][c["type"]]["ports"]
            for pn, bits in c["connections"].items():
                if ports[pn]["direction"] == "output":
                    for i, x in enumerate(bits):
                        if isinstance(x, int):
                            src[x] = ("inst", p, pn, i)
        for y, a in alias.items():
            while a in alias:
                a = alias[a]
            if a in src:
                src[y] = src[a]
        if sorted(self.mods) != list(range(self.k)):
            sys.exit("submod produced an unexpected set of partitions")
        for p, mn in self.mods.items():     # guard: no port may be driven from both sides
            M, drv, inbit = self._modinfo(mn)
            for pn, q in post["modules"][mn]["ports"].items():
                if q["direction"] == "inout" or (q["direction"] == "input" and
                                                 any(x in drv for x in q["bits"] if isinstance(x, int))):
                    sys.exit(f"internal error: partition {p} port {pn} is driven inside the partition")
        # per partition: classify input port bits into runs
        self.pin = {p: [] for p in range(self.k)}    # (kind, dst port, dst lo, n, a, b)
        self.reads = collections.defaultdict(set)    # (A, B) -> A output ports read by B
        for p, c in insts.items():
            ports = post["modules"][c["type"]]["ports"]
            for pn, bits in c["connections"].items():
                if ports[pn]["direction"] != "input":
                    continue
                runs = []
                for i, x in enumerate(bits):
                    if not isinstance(x, int):
                        key = ("const", 1 if x == "1" else 0, None)
                    else:
                        s = src.get(x)
                        if s is None:
                            key = ("const", 0, None)
                        elif s[0] == "pi":
                            kind = "clock" if s[1] in clockset else "reset" if s[1] == rname else "pi"
                            key = (kind, s[1], s[2])
                        else:
                            if s[1] == p:
                                # a bus this partition drives part of: after isolate() its
                                # own readers use internal copies, so these bits are unused
                                key = ("const", 0, None)
                            else:
                                key = ("bnd", (s[1], s[2]), s[3])
                                self.reads[(s[1], p)].add(s[2])
                    if runs and runs[-1][0] == key[0] and runs[-1][4] == key[1] and \
                            (key[2] is None or runs[-1][5] + runs[-1][3] == key[2]):
                        r = runs[-1]
                        runs[-1] = (r[0], r[1], r[2], r[3] + 1, r[4], r[5])
                    else:
                        runs.append((key[0], pn, i, 1, key[1], key[2]))
                self.pin[p] += runs
        # primary outputs: top output bits -> (partition, port, idx) | const
        self.po = []
        for pn, pw in self.outs:
            bits = top["ports"][pn]["bits"]
            for x in bits:
                if not isinstance(x, int):
                    self.po.append(("const", "1" if x == "1" else "0"))
                    continue
                s = src.get(x)
                if s is None or s[0] != "inst":
                    sys.exit(f"output {pn}: driven directly by {s}; not supported")
                self.po.append(("inst", s[1], s[2], s[3]))
        # support of every boundary output port
        self.support = {}
        for (a, b2), ports in self.reads.items():
            for pn in ports:
                if (a, pn) not in self.support:
                    self.support[(a, pn)] = self._support(a, insts[a], pn)
        self._channels()

    def _channels(self):
        """Channels: per (sender, receiver, combinational depth). A boundary output whose
        values depend combinationally on boundary inputs (e.g. valid -> arbitration ->
        ready in a crossbar) has depth 1 + the largest depth of those inputs; depth-0
        outputs depend only on registers, clocks and primary inputs. A partition publishes
        its depth-d channels in phase d of a time step, after its inputs of smaller depth
        for that step have arrived, and such a channel can change whenever its inputs can.
        Dependencies are tracked per port, so this is runnable unless the ports form a
        combinational cycle (that would need iteration between partitions within a step)."""
        dom = self.dom
        pdeps = {}
        for (a, b2), ports in self.reads.items():
            for pn in ports:
                if (a, pn) in pdeps:
                    continue
                ds = set()
                for sitem in self.support[(a, pn)]:
                    if sitem[0] == "bnd":
                        for r in self.pin[a]:
                            if r[0] == "bnd" and r[1] == sitem[1]:
                                ds.add(r[4])
                pdeps[(a, pn)] = ds
        depth, state, cyc = {}, {}, []

        def dfs(node, stack):
            state[node] = 1
            d = 0
            for dep in pdeps.get(node, ()):
                if state.get(dep) == 1:
                    cyc.append(stack[stack.index(dep):] + [dep] if dep in stack else [dep, node])
                    continue
                if dep not in state:
                    dfs(dep, stack + [dep])
                d = max(d, depth.get(dep, 0) + 1)
            depth[node] = d
            state[node] = 2
        for node in sorted(pdeps):
            if node not in state:
                dfs(node, [node])
        self.comb_through = [(c[0][0], c[0][1], ("bnd", " -> ".join(f"p{x[0]}.{x[1]}" for x in c)))
                             for c in cyc]
        self.chans = []
        key = {}
        for (a, b2) in sorted(self.reads):
            bydepth = collections.defaultdict(list)
            for pn in sorted(self.reads[(a, b2)]):
                bydepth[depth[(a, pn)]].append(pn)
            mports = self.post["modules"][self.mods[a]]["ports"]
            for dd, ports in sorted(bydepth.items()):
                off, lay = 0, {}
                for pn in ports:
                    lay[pn] = (off, len(mports[pn]["bits"]))
                    off += len(mports[pn]["bits"])
                spec = set()
                for pn in ports:
                    for sitem in self.support[(a, pn)]:
                        if sitem[0] == "clk":
                            spec.add((self.clocks.index(sitem[1]), sitem[2]))
                        elif sitem[0] == "pi":
                            spec.add((dom[sitem[1]], 0))
                        elif sitem[0] == "reset":
                            spec.add((-1, 0))   # reset changes only at t = 0 and at its release
                        elif sitem[0] == "clockdata":
                            spec |= {(self.clocks.index(sitem[1]), 0), (self.clocks.index(sitem[1]), 1)}
                for pn in ports:
                    key[(a, b2, pn)] = len(self.chans)
                self.chans.append({"src": a, "dst": b2, "ports": ports, "layout": lay, "bits": off,
                                   "spec": sorted(spec), "depth": dd})
        for ch in self.chans:
            ds = set()
            for pn in ch["ports"]:
                for (sp_, spn) in pdeps[(ch["src"], pn)]:
                    ds.add(key[(sp_, ch["src"], spn)])
            ch["deps"] = sorted(ds)
        for ch in sorted(self.chans, key=lambda c: c["depth"]):     # dependencies first
            sp = set(map(tuple, ch["spec"]))
            for d in ch["deps"]:
                sp |= set(map(tuple, self.chans[d]["spec"]))
            ch["spec"] = sorted(sp)
        self.ncomb = sum(1 for ch in self.chans if ch["deps"])

    def _comb_units(self):
        """Unit instances on a combinational path from a boundary input of their partition
        to one of its combinational channel outputs: {instance path: partition (numbering
        of the partition spec)}."""
        found = {}
        for p, mn in self.mods.items():
            outs = [pn for ch in self.chans if ch["src"] == p and ch["deps"] for pn in ch["ports"]]
            if not outs:
                continue
            M, drv, inbit = self._modinfo(mn)
            mods = self.post["modules"]
            bndport = {r[1] for r in self.pin[p] if r[0] == "bnd"}
            readers = collections.defaultdict(list)
            for cn, c in M["cells"].items():
                t = c["type"]
                dirs = ({q: v["direction"] for q, v in mods[t]["ports"].items()} if t in mods
                        else c.get("port_directions", {}))
                for pn, d in dirs.items():
                    if d != "output":
                        for x in c["connections"].get(pn, []):
                            if isinstance(x, int):
                                readers[x].append((cn, pn))

            def through(cn):
                """{input port: [output ports]} of combinational paths through cell cn."""
                c = M["cells"][cn]
                t = c["type"]
                if t in mods:
                    r = collections.defaultdict(list)
                    for op, v in mods[t]["ports"].items():
                        if v["direction"] == "output":
                            for it in self._modsup(t, op):
                                if it[0] == "in":
                                    r[it[1]].append(op)
                    return r
                if t in self.EDGE:
                    return {}
                if t in self.ASYNC:
                    return {a: ["Q"] for a in self.ASYNC[t]}
                if t == "$mem_v2":
                    return {"RD_ADDR": ["RD_DATA"]}
                dirs = c.get("port_directions", {})
                return {pn: [q for q, d in dirs.items() if d == "output"] for pn, d in dirs.items() if d == "input"}
            thr = {}
            # forward: bits combinationally reachable from boundary inputs
            taint = {x for x, pn in inbit.items() if pn in bndport}
            work = list(taint)
            while work:
                x = work.pop()
                for cn, pn in readers.get(x, ()):
                    if cn not in thr:
                        thr[cn] = through(cn)
                    for op in thr[cn].get(pn, ()):
                        for y in M["cells"][cn]["connections"].get(op, []):
                            if isinstance(y, int) and y not in taint:
                                taint.add(y)
                                work.append(y)
            # backward from combinational outputs, through tainted bits only
            seen = set()
            work = [x for pn in outs for x in M["ports"][pn]["bits"] if isinstance(x, int) and x in taint]
            while work:
                x = work.pop()
                if x in seen or x not in drv:
                    continue
                seen.add(x)
                cn, opn = drv[x]
                if cn not in thr:
                    thr[cn] = through(cn)
                hit = False
                for ip, ops in thr[cn].items():
                    if opn in ops:
                        for y in M["cells"][cn]["connections"].get(ip, []):
                            if isinstance(y, int) and y in taint:
                                hit = True
                                work.append(y)
                if hit and M["cells"][cn]["type"] in mods and cn in self.unit_assign:
                    found[cn] = self.unit_assign[cn]
        return found

    def _clock_comb(self, p):
        "Bits of partition p's module that depend combinationally on a clock input."
        mn = self.mods[p]
        M, drv, inbit = self._modinfo(mn)
        mods = self.post["modules"]
        ckports = {r[1] for r in self.pin[p] if r[0] == "clock"}
        readers = collections.defaultdict(list)
        for cn, c in M["cells"].items():
            t = c["type"]
            dirs = ({q: v["direction"] for q, v in mods[t]["ports"].items()} if t in mods
                    else c.get("port_directions", {}))
            for pn, d in dirs.items():
                if d != "output":
                    for x in c["connections"].get(pn, []):
                        if isinstance(x, int):
                            readers[x].append((cn, pn))
        thr = {}

        def through(cn):
            c = M["cells"][cn]
            t = c["type"]
            if t in mods:
                r = collections.defaultdict(list)
                for op, v in mods[t]["ports"].items():
                    if v["direction"] == "output":
                        for it in self._modsup(t, op):
                            if it[0] == "in":
                                r[it[1]].append(op)
                return r
            if t in self.EDGE:
                return {}
            if t in self.ASYNC:
                return {a: ["Q"] for a in self.ASYNC[t]}
            if t == "$mem_v2":
                return {"RD_ADDR": ["RD_DATA"]}
            dirs = c.get("port_directions", {})
            return {pn: [q for q, d in dirs.items() if d == "output"] for pn, d in dirs.items() if d == "input"}
        taint = {x for x, pn in inbit.items() if pn in ckports}
        work = list(taint)
        while work:
            x = work.pop()
            for cn, pn in readers.get(x, ()):
                if cn not in thr:
                    thr[cn] = through(cn)
                for op in thr[cn].get(pn, ()):
                    for y in M["cells"][cn]["connections"].get(op, []):
                        if isinstance(y, int) and y not in taint:
                            taint.add(y)
                            work.append(y)
        return taint

    def _skip_fall(self, p, header):
        '''Can partition p skip its falling-edge eval when nothing else changed? Verilator
        runs all input-combinational logic on every eval() (the ico region triggers on
        its first iteration), so a falling-edge eval costs that even when it changes
        nothing. It changes nothing if no logic is falling-edge sensitive, no output
        changes at a falling edge, and every edge trigger of the model is a clock port or
        a partition net that does not depend combinationally on a clock (an async reset
        from registers, say): then only the clocks' previous values must be updated.
        Returns the trigger variables of the clock ports, or None if it cannot skip.'''
        if self.negedge or any(ch["src"] == p and any(c >= 0 and not e for c, e in ch["spec"]) for ch in self.chans):
            return None
        mn = self.cls[p]
        ck = {self.pname[(p, r[1])] for r in self.pin[p] if r[0] == "clock"}
        names = re.findall(r"__Vtrigprevexpr___TOP__(\w+?)__0;", header)
        taint = None
        for nm in names:
            if nm in ck:
                continue
            m = re.fullmatch(re.escape(mn) + r"__DOT__(n\d+)", nm)
            if not m:
                return None          # a trigger inside a unit: could be a derived clock
            if taint is None:
                taint = self._clock_comb(p)
            if any(isinstance(x, int) and x in taint for x in self.netbits[p].get(m.group(1), [])):
                return None
        return sorted(ck)

    # flops whose output changes only at a clock edge (other inputs are sampled)
    EDGE = {"$dff", "$dffe", "$sdff", "$sdffe", "$sdffce"}
    # flops with asynchronous inputs: clock edge, plus combinational in those inputs
    ASYNC = {"$adff": ["ARST"], "$adffe": ["ARST"], "$aldff": ["AD", "ALOAD"], "$aldffe": ["AD", "ALOAD"],
             "$dffsr": ["SET", "CLR"], "$dffsre": ["SET", "CLR"]}

    def _modinfo(self, m):
        if m in self._minfo:
            return self._minfo[m]
        M = self.post["modules"][m]
        drv, inbit = {}, {}
        for cn, c in M["cells"].items():
            t = c["type"]
            if t in self.post["modules"]:
                dirs = {pn: q["direction"] for pn, q in self.post["modules"][t]["ports"].items()}
            else:
                dirs = c.get("port_directions", {})
            for pn, d in dirs.items():
                if d == "output":
                    for i, x in enumerate(c["connections"].get(pn, [])):
                        if isinstance(x, int):
                            drv[x] = (cn, pn)
        for pn, q in M["ports"].items():
            if q["direction"] == "input":
                for x in q["bits"]:
                    inbit[x] = pn
        self._minfo[m] = (M, drv, inbit)
        return self._minfo[m]

    def _clock_port(self, m, bit, what):
        M, drv, inbit = self._modinfo(m)
        if bit in inbit:
            return inbit[bit]
        sys.exit(f"{m}: {what} is clocked by a derived (non-input) clock; not supported")

    def _modsup(self, m, port):
        """Support of output `port` of module m, as {("in", P), ("clk", P, polarity)} over
        m's input ports. Recurses through submodule instances (memoized per port)."""
        key = (m, port)
        if key in self._memo:
            return self._memo[key]
        self._memo[key] = set()          # (combinational loops through ports: none expected)
        M, drv, inbit = self._modinfo(m)
        sup, seen = set(), set()
        stack = [x for x in M["ports"][port]["bits"] if isinstance(x, int)]
        while stack:
            x = stack.pop()
            if x in seen:
                continue
            seen.add(x)
            if x in inbit:
                sup.add(("in", inbit[x]))
                continue
            if x not in drv:
                continue
            cn, opn = drv[x]
            c = M["cells"][cn]
            t, con = c["type"], c["connections"]
            if t in self.post["modules"]:            # submodule instance
                for item in self._modsup(t, opn):
                    if item[0] == "in":
                        stack += [y for y in con.get(item[1], []) if isinstance(y, int)]
                    else:
                        ck = con[item[1]][0]
                        sup.add(("clk", self._clock_port(m, ck, f"{cn}.{item[1]}"), item[2]))
                continue
            if t in self.EDGE or t in self.ASYNC:
                pol = int(c["parameters"]["CLK_POLARITY"], 2) & 1
                sup.add(("clk", self._clock_port(m, con["CLK"][0], cn), pol))
                for a in self.ASYNC.get(t, []):
                    stack += [y for y in con[a] if isinstance(y, int)]
                continue
            if t == "$mem_v2":
                par = c["parameters"]
                for w in range(int(par["WR_PORTS"], 2)):
                    pol = (int(par["WR_CLK_POLARITY"], 2) >> w) & 1
                    sup.add(("clk", self._clock_port(m, con["WR_CLK"][w], cn), pol))
                nrd = int(par["RD_PORTS"], 2)
                abits = int(par["ABITS"], 2)
                for r in range(nrd):
                    if (int(par["RD_CLK_ENABLE"], 2) >> r) & 1:
                        pol = (int(par["RD_CLK_POLARITY"], 2) >> r) & 1
                        sup.add(("clk", self._clock_port(m, con["RD_CLK"][r], cn), pol))
                    else:
                        stack += [y for y in con["RD_ADDR"][r * abits:(r + 1) * abits] if isinstance(y, int)]
                continue
            if t.startswith("$") and any(k in t for k in ("dff", "dlatch", "sr")) and t not in ("$dlatch",):
                sys.exit(f"{m}: unsupported sequential cell {t} ({cn})")
            for pn, d in c.get("port_directions", {}).items():   # combinational (and latches)
                if d == "input":
                    stack += [y for y in con[pn] if isinstance(y, int)]
        self._memo[key] = sup
        return sup

    def _support(self, p, inst, port):
        """Support of partition p's output `port` in terms of the design's clocks, primary
        inputs, reset, and other partitions' outputs (the last means a combinational
        path through p)."""
        top = self.post["modules"][self.design]
        topin = {}
        for pn, q in top["ports"].items():
            if q["direction"] == "input":
                for x in q["bits"]:
                    topin[x] = pn
        out = set()
        for item in self._modsup(self.mods[p], port):
            bits = [x for x in inst["connections"][item[1]] if isinstance(x, int)]
            if item[0] == "clk":
                nm = topin.get(bits[0]) if bits else None
                if nm not in self.clocks:
                    sys.exit(f"partition {p}: clock port {item[1]} is not a primary clock")
                out.add(("clk", nm, item[2]))
                continue
            for x in bits:
                nm = topin.get(x)
                if nm is None:
                    out.add(("bnd", item[1]))
                elif nm in self.clocks:
                    out.add(("clockdata", nm))
                elif self.reset and nm == self.reset[0]:
                    out.add(("reset",))
                else:
                    out.add(("pi", nm))
        return out

    def _write_verilog(self):
        """One Verilog file per partition, ports renamed to plain identifiers."""
        post = json.loads(json.dumps(self.post))
        pm = set(self.mods.values())
        units = 0
        for mn in pm:
            for c in post["modules"][mn]["cells"].values():
                t = c["type"]
                if t in self.post["modules"]:
                    # unit instance: the original module and parameters, compiled from source
                    # parameters come from the first elaboration: JSON round trips drop
                    # parameter_default_values from derived modules
                    um = self.post["modules"][t]
                    hm = getattr(self, "H", {}).get(t, um)
                    c["type"] = (hm.get("attributes", {}).get("hdlname") or
                                 um.get("attributes", {}).get("hdlname", t)).split(" ")[-1]
                    if t.startswith("$paramod") and not hm.get("parameter_default_values"):
                        sys.exit(f"no parameter values for derived module {t}")
                    c["parameters"] = dict(hm.get("parameter_default_values") or {})
                    c.pop("port_directions", None)
                    units += 1
        post["modules"] = {mn: post["modules"][mn] for mn in pm}
        self.nunits = units
        # canonical names (ports bp<i>, wires n<i>, cells c<i>) so that structurally
        # identical partitions produce identical Verilog and share one compiled model
        self.pname, self.netbits = {}, {}
        for p, mn in self.mods.items():
            m = post["modules"][mn]
            order = list(m["ports"])
            pren = {pn: f"bp{i}" for i, pn in enumerate(order)}
            for pn in order:
                self.pname[(p, pn)] = pren[pn]
            nn = {}
            for i, (nm, v) in enumerate(m["netnames"].items()):
                nn[pren.get(nm, f"n{i}")] = {"bits": v["bits"], "hide_name": 0, "attributes": {}}
            self.netbits[p] = {k: v["bits"] for k, v in nn.items()}
            m["netnames"] = nn
            m["ports"] = {pren[pn]: m["ports"][pn] for pn in order}
            m["cells"] = {f"c{i}": c for i, c in enumerate(m["cells"].values())}
            for c in m["cells"].values():
                c["attributes"] = {}
            m["attributes"] = {}
        self.width = {(p, pn): len(self.post["modules"][mn]["ports"][pn]["bits"])
                      for p, mn in self.mods.items() for pn in self.post["modules"][mn]["ports"]}
        rj = os.path.join(self.dir, "parts.json")
        json.dump(post, open(rj, "w"))
        tmp = {p: os.path.join(self.dir, f"{mn}.v") for p, mn in self.mods.items()}
        ys = os.path.join(self.dir, "write.ys")
        L = [f"read_json {rj}"]
        for p, mn in self.mods.items():
            L += [f"select {mn}", f"write_verilog -noattr -selected {tmp[p]}", "select -clear"]
        open(ys, "w").write("\n".join(L) + "\n")
        sh(["yosys", "-q", "-s", ys])
        groups, self.cls, self.vfiles = {}, {}, {}
        for p, mn in sorted(self.mods.items()):
            text = re.sub(r"^/\*.*?\*/\s*", "", open(tmp[p]).read(), flags=re.S).replace(mn, "@M@")
            if text not in groups:
                groups[text] = mn
                self.vfiles[mn] = tmp[p]
            self.cls[p] = groups[text]
        self.nclasses = len(groups)
        # falling-edge sensitive logic forbids merging input changes into a falling-edge eval
        self.negedge = False
        for mn, m in self.post["modules"].items():
            for c in m["cells"].values():
                par = c.get("parameters", {})
                if "CLK_POLARITY" in par and not int(par["CLK_POLARITY"], 2) & 1:
                    self.negedge = True
                if c["type"] == "$mem_v2" and int(par["WR_PORTS"], 2):
                    w = int(par["WR_PORTS"], 2)
                    if int(par["WR_CLK_POLARITY"], 2) & ((1 << w) - 1) != (1 << w) - 1:
                        self.negedge = True

    # -----------------------------------------------------------------------------------
    def describe(self):
        top = self.post["modules"]
        L = [f"{self.design}: {self.k} partition(s) ({self.nclasses} distinct), {self.mode} mode"
             + (f", {self.nunits} unit instance(s) compiled from source" if self.mode == "rtl" else "")]
        L += [f"  note: {n}" for n in self.notes[:8]]
        for p, mn in self.mods.items():
            m = top[mn]
            ncell = sum(1 for c in m["cells"].values() if c["type"] not in top)
            nunit = sum(1 for c in m["cells"].values() if c["type"] in top)
            nin = sum(1 for r in self.pin[p] if r[0] == "bnd")
            L.append(f"  p{p}: {nunit} units + {ncell} glue cells, clocks "
                     f"{sorted({r[4] for r in self.pin[p] if r[0] == 'clock'})}, boundary input runs {nin}")
        for ch in self.chans:
            spec = ", ".join("reset" if c < 0 else f"{self.clocks[c]}{'↑' if e else '↓'}"
                             for c, e in ch["spec"]) or "constant"
            L.append(f"  p{ch['src']} -> p{ch['dst']}: {ch['bits']} bits in {len(ch['ports'])} port(s); "
                     f"changes on {spec}" + (f"; combinational from p{', p'.join(str(self.chans[d]['src']) for d in ch['deps'])}"
                                             if ch["deps"] else ""))
        if self.comb_through:
            L.append(f"  COMBINATIONAL CYCLE BETWEEN PARTITIONS: {len(self.comb_through)} "
                     f"(e.g. {self.comb_through[0][2][1]}); not runnable conservatively")
        return "\n".join(L)

    # -----------------------------------------------------------------------------------
    def runtime(self):
        """C++ runtime: one resumable stepper per partition, threads round-robin over them."""
        K = len(self.clocks)
        k = self.k
        L = ['#include <atomic>', '#include <chrono>', '#include <cstdio>', '#include <cstdlib>',
             '#include <cstdint>', '#include <cstring>', '#include <string>', '#include <thread>',
             '#include <vector>', '#include <immintrin.h>', '#include "verilated.h"']
        for mn in self.vfiles:
            L.append(f'#include "V{mn}.h"')
            L.append(f'#include "V{mn}___024root.h"')
        L += [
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
            'static inline uint64_t msk(unsigned n) { return n >= 64 ? ~0ull : ((1ull << n) - 1); }',
            'template <class T> static inline uint64_t rd(const T& v, unsigned lo, unsigned n) {',
            '  return ((uint64_t)v >> lo) & msk(n); }',
            'template <std::size_t N> static inline uint64_t rd(const VlWide<N>& v, unsigned lo, unsigned n) {',
            '  uint64_t r = 0; unsigned got = 0;',
            '  while (got < n) { unsigned b = lo + got, s = b & 31; r |= (uint64_t)(v[b >> 5] >> s) << got; got += 32 - s; }',
            '  return r & msk(n); }',
            'template <class T> static inline void wr(T& v, unsigned lo, unsigned n, uint64_t x) {',
            '  uint64_t m = msk(n) << lo; v = (T)(((uint64_t)v & ~m) | ((x << lo) & m)); }',
            'template <std::size_t N> static inline void wr(VlWide<N>& v, unsigned lo, unsigned n, uint64_t x) {',
            '  unsigned done = 0;',
            '  while (done < n) { unsigned b = lo + done, s = b & 31, take = 32 - s < n - done ? 32 - s : n - done;',
            '    uint32_t m = (uint32_t)(msk(take) << s); v[b >> 5] = (v[b >> 5] & ~m) | ((uint32_t)((x >> done) << s) & m);',
            '    done += take; } }',
            'static inline uint64_t get(const uint64_t* w, unsigned off, unsigned n) {',
            '  uint64_t r = w[off >> 6] >> (off & 63);',
            '  if ((off & 63) + n > 64) r |= w[(off >> 6) + 1] << (64 - (off & 63));',
            '  return r & msk(n); }',
            'static inline void put(uint64_t* w, unsigned off, unsigned n, uint64_t x) {',
            '  x &= msk(n); unsigned s = off & 63;',
            '  w[off >> 6] = (w[off >> 6] & ~(msk(n) << s)) | (x << s);',
            '  if (s + n > 64) { unsigned h = s + n - 64; w[(off >> 6) + 1] = (w[(off >> 6) + 1] & ~msk(h)) | (x >> (64 - s)); } }',
            f'constexpr int K = {K}, NR = 1024;',
            'static int64_t r[K], rst0, T; static uint64_t cycles;',
            'static inline void spin() { _mm_pause(); }',
            '// next time > t at which clock c has a rising (e=1) / falling (e=0, includes t=0) edge',
            'static inline int64_t nextEdge(int64_t t, int c, int e) {',
            '  int64_t m = t < 0 ? 0 : t / r[c] + 1; if ((m & 1) != e) m++; return m * r[c]; }',
            'static inline bool isEdge(int64_t t, int c, int e) { return t % r[c] == 0 && ((t / r[c]) & 1) == e; }',
            '// reset is applied at t = 0 and released at the falling edge of primary cycle rst0',
            'static inline bool isRst(int64_t t) { return t == 0 || t == rst0 * 2 * r[0]; }',
            'static inline int64_t nextRst(int64_t t) { return t < 0 ? 0 : t < rst0 * 2 * r[0] ? rst0 * 2 * r[0] : INT64_MAX; }',
            'struct alignas(64) Chan {',
            '  alignas(64) std::atomic<uint64_t> prod{0};',
            '  alignas(64) std::atomic<uint64_t> cons{0};',
            '  int nw = 1; uint64_t* buf = nullptr;   // NR slots of {c, h, changed, words[nw]}',
            '  uint64_t* slot(uint64_t i) { return buf + (i % NR) * (3 + nw); }',
            '};',
            f'static Chan chan[{max(1, len(self.chans))}];',
            'static bool dump = false;',
            '// HDLPDES_PROF=1: TSC cycles and counts of eval() per partition (0 rising edge, 1 comb phase, 2 inputs, 3 falling edge)',
            'static bool prof = false;',
            '// HDLPDES_CKPT_TEST=N: every N cycles each partition saves its model state, runs three',
            '// real clock cycles on it, and restores it (a rollback; outputs must not change)',
            'static int ckt = 0;',
            'struct Stepper { virtual bool step() = 0; virtual ~Stepper() {} bool done = false; std::string po;',
            '  uint64_t evc[4] = {}, evn[4] = {}; uint64_t idle = 0;',
            '  std::vector<uint64_t> imsg, ichg, ich;   // per input channel: messages, messages changing a value',
            '  virtual void ckpt(uint64_t& bytes, double& save, double& restore) { bytes = 0; save = restore = 0; } };',
            '#define EV(k) do { if (prof) { uint64_t a_ = __rdtsc(); top.eval(); evc[k] += __rdtsc() - a_; evn[k]++; } \\',
            '                   else top.eval(); } while (0)']
        for ci, ch in enumerate(self.chans):
            spec = ch["spec"]
            if spec:
                L.append(f'static inline bool chg{ci}(int64_t t) {{ return ' +
                         " || ".join("isRst(t)" if c < 0 else f"isEdge(t, {c}, {e})" for c, e in spec) + "; }")
                parts = ["nextRst(t)" if c < 0 else f"nextEdge(t, {c}, {e})" for c, e in spec]
                expr = parts[0]
                for q in parts[1:]:
                    expr = f"std::min<int64_t>({expr}, {q})"
                L.append(f'static inline int64_t nxt{ci}(int64_t t) {{ return {expr}; }}')
            else:
                L.append(f'static inline bool chg{ci}(int64_t) {{ return false; }}')
                L.append(f'static inline int64_t nxt{ci}(int64_t) {{ return INT64_MAX; }}')
        for p in range(k):
            L += self._stepper(p)
        L += ['int main(int argc, char** argv) {',
              '  cycles = strtoull(argv[1], 0, 10); seed = strtoull(argv[2], 0, 10);',
              '  const char* pof = strcmp(argv[3], "-") ? argv[3] : nullptr; dump = pof != nullptr;',
              '  int nthr = atoi(argv[4]); prof = getenv("HDLPDES_PROF") != nullptr;',
              '  ckt = getenv("HDLPDES_CKPT_TEST") ? atoi(getenv("HDLPDES_CKPT_TEST")) : 0;',
              '  for (int c = 0; c < K; c++) r[c] = argc > 5 + c ? strtoll(argv[5 + c], 0, 10) : 1;',
              '  int64_t rmax = 1; for (int c = 0; c < K; c++) if (r[c] > rmax) rmax = r[c];',
              '  rst0 = 4 * ((rmax + r[0] - 1) / r[0]);',
              '  T = (int64_t)cycles * 2 * r[0];']
        for ci, ch in enumerate(self.chans):
            nw = max(1, (ch["bits"] + 63) // 64)
            L.append(f'  chan[{ci}].nw = {nw}; chan[{ci}].buf = new uint64_t[NR * (3 + {nw})]();')
        L += [f'  std::vector<Stepper*> P({k}, nullptr);',
              '  auto mk = [&](int p) {', '    switch (p) {']
        for p in range(k):
            L.append(f'      case {p}: P[p] = new S{p}; break;')
        L += ['    } };',
              f'  if (nthr < 1) nthr = 1; if (nthr > {k}) nthr = {k};',
              '  std::atomic<int> ready{0};',
              '  std::chrono::steady_clock::time_point t0;',
              '  auto work = [&](int i) {',
              f'    for (int p = i; p < {k}; p += nthr) mk(p);',
              '    ready.fetch_add(1); while (ready.load() < nthr) spin();',
              '    for (;;) {',
              '      bool any = false, all = true; const uint64_t a_ = prof ? __rdtsc() : 0;',
              f'      for (int p = i; p < {k}; p += nthr) if (!P[p]->done) {{ any |= P[p]->step(); all = false; }}',
              '      if (all) break;',
              '      if (!any) { spin(); if (prof) P[i]->idle += __rdtsc() - a_; }',
              '    } };',
              '  std::vector<std::thread> th;',
              '  for (int i = 1; i < nthr; i++) th.emplace_back(work, i);',
              '  { // thread 0 starts the clock once everyone has built its models',
              f'    for (int p = 0; p < {k}; p += nthr) mk(p);',
              '    ready.fetch_add(1); while (ready.load() < nthr) spin();',
              '    t0 = std::chrono::steady_clock::now();',
              '    for (;;) {',
              '      bool any = false, all = true; const uint64_t a_ = prof ? __rdtsc() : 0;',
              f'      for (int p = 0; p < {k}; p += nthr) if (!P[p]->done) {{ any |= P[p]->step(); all = false; }}',
              '      if (all) break;',
              '      if (!any) { spin(); if (prof) P[0]->idle += __rdtsc() - a_; }',
              '    } }',
              '  for (auto& x : th) x.join();',
              '  double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();',
              '  uint64_t msgs = 0; for (auto& c : chan) msgs += c.prod.load();']
        # PO merge
        L += ['  if (pof) {', '    FILE* f = fopen(pof, "w");',
              f'    std::vector<size_t> w({k});',
              f'    for (int p = 0; p < {k}; p++) w[p] = cycles ? P[p]->po.size() / cycles : 0;',
              '    for (uint64_t c = 0; c < cycles; c++) {',
              '      fprintf(f, "%llu ", (unsigned long long)c);']
        recpos = self._po_layout()
        for item in self.po:
            if item[0] == "const":
                L.append(f"      fputc('{item[1]}', f);")
            else:
                _, p, pn, i = item
                L.append(f"      fputc(P[{p}]->po[c * w[{p}] + {recpos[(p, pn)] + i}], f);")
        L += ["      fputc('\\n', f);", '    }', '    fclose(f);', '  }',
              '  if (prof) {',
              '    printf("{\\"prof\\": [");',
              f'    for (int p = 0; p < {k}; p++) printf("%s[%llu, %llu, %llu, %llu, %llu, %llu, %llu, %llu]", p ? ", " : "",',
              '      (unsigned long long)P[p]->evc[0], (unsigned long long)P[p]->evn[0], (unsigned long long)P[p]->evc[1],',
              '      (unsigned long long)P[p]->evn[1], (unsigned long long)P[p]->evc[2], (unsigned long long)P[p]->evn[2],',
              '      (unsigned long long)P[p]->evc[3], (unsigned long long)P[p]->evn[3]);',
              '    printf("]}\\n");',
              '    printf("{\\"prof2\\": [");',
              f'    for (int p = 0; p < {k}; p++) {{',
              '      uint64_t by; double sv, rs; P[p]->ckpt(by, sv, rs);',
              '      printf("%s{\\"idle\\": %llu, \\"state_bytes\\": %llu, \\"save_tsc\\": %.0f, \\"restore_tsc\\": %.0f, \\"in\\": [",',
              '             p ? ", " : "", (unsigned long long)P[p]->idle, (unsigned long long)by, sv, rs);',
              '      for (size_t i = 0; i < P[p]->ich.size(); i++) printf("%s[%llu, %llu, %llu]", i ? ", " : "",',
              '        (unsigned long long)P[p]->ich[i], (unsigned long long)P[p]->imsg[i], (unsigned long long)P[p]->ichg[i]);',
              '      printf("]}"); }',
              '    printf("]}\\n"); }',
              '  printf("{\\"cycles\\": %llu, \\"wall_sec\\": %.6f, \\"messages\\": %llu}\\n",',
              '         (unsigned long long)cycles, s, (unsigned long long)msgs);',
              '  return 0; }']
        return "\n".join(L) + "\n"

    def _po_layout(self):
        """Per partition: offset of each recorded PO port within its per-cycle record."""
        pos, off = {}, collections.defaultdict(int)
        for item in self.po:
            if item[0] == "inst":
                _, p, pn, _ = item
                if (p, pn) not in pos:
                    pos[(p, pn)] = off[p]
                    off[p] += self.width[(p, pn)]
        return pos

    def _stepper(self, p):
        mn = self.mods[p]
        pn_ = lambda pn: self.pname[(p, pn)]  # noqa: E731
        ins = [(ci, ch) for ci, ch in enumerate(self.chans) if ch["dst"] == p]
        outs = [(ci, ch) for ci, ch in enumerate(self.chans) if ch["src"] == p]
        clocks = sorted({(r[4], r[1]) for r in self.pin[p] if r[0] == "clock"})
        pis = [r for r in self.pin[p] if r[0] == "pi"]
        rst = [r for r in self.pin[p] if r[0] == "reset"]
        consts = [r for r in self.pin[p] if r[0] == "const"]
        ev = {self.clocks.index(c) for c, _ in clocks} | {self.dom[r[4]] for r in pis}
        if rst:
            ev.add(0)
        comb = [(j, ci, ch) for j, (ci, ch) in enumerate(outs) if ch["depth"]]
        plain = [(j, ci, ch) for j, (ci, ch) in enumerate(outs) if not ch["depth"]]
        levels = sorted({ch["depth"] for _, _, ch in comb})
        L = [f'struct S{p} final : Stepper {{',
             '  VerilatedContext ctx;',
             f'  V{self.cls[p]} top{{&ctx}};',
             '  int64_t t = 0; bool pend = false; int rstv = -1; int ph = 0;',
             f'  uint64_t cur[{max(1, len(ins))}] = {{}}; int64_t lh[{max(1, len(ins))}];',
             f'  uint64_t pr[{max(1, len(outs))}] = {{}}, cc[{max(1, len(outs))}] = {{}};']
        # init: constants, settle, publish c = -1
        L.append(f'  S{p}() {{')
        L.append(f'    imsg.assign({len(ins)}, 0); ichg.assign({len(ins)}, 0); ich = {{{", ".join(str(ci) for ci, _ in ins)}}};')
        for i, _ in enumerate(ins):
            L.append(f'    lh[{i}] = -2;')
        for r in consts:
            for lo in range(0, r[3], 64):
                n = min(64, r[3] - lo)
                L.append(f'    wr(top.{pn_(r[1])}, {r[2] + lo}, {n}, {"~0ull" if r[4] else "0"});')
        L += ['    top.eval();']
        for j, (ci, ch) in enumerate(outs):
            L.append(f'    publish{j}(-1);')
        L.append('  }')
        # publish
        for j, (ci, ch) in enumerate(outs):
            L += [f'  void publish{j}(int64_t c) {{',
                  f'    uint64_t* s = chan[{ci}].slot(pr[{j}]);',
                  f'    s[0] = (uint64_t)c; s[1] = (uint64_t)nxt{ci}(c); uint64_t* w = s + 3;']
            for pn in ch["ports"]:
                off, wdt = ch["layout"][pn]
                for lo in range(0, wdt, 64):
                    n = min(64, wdt - lo)
                    L.append(f'    put(w, {off + lo}, {n}, rd(top.{pn_(pn)}, {lo}, {n}));')
            # a message whose values equal the previous one's says so, and its receiver
            # skips applying it (most boundary values do not change from cycle to cycle)
            nw = max(1, (ch["bits"] + 63) // 64)
            L += [f'    const bool d = c < 0 || memcmp(w, last{j}, {8 * nw}) != 0;',
                  f'    s[2] = d; if (d) memcpy(last{j}, w, {8 * nw});',
                  f'    chan[{ci}].prod.store(++pr[{j}], std::memory_order_release);', '  }',
                  f'  uint64_t last{j}[{nw}] = {{}};']
        # apply
        for i, (ci, ch) in enumerate(ins):
            L += [f'  bool apply{i}(const uint64_t* w) {{', '    bool c = false; uint64_t v;']
            for r in self.pin[p]:
                if r[0] != "bnd" or r[4][0] != ch["src"] or r[4][1] not in ch["layout"]:
                    continue
                spn, slo = r[4][1], r[5]
                off = ch["layout"][spn][0] + slo
                for lo in range(0, r[3], 64):
                    n = min(64, r[3] - lo)
                    L.append(f'    v = get(w, {off + lo}, {n}); if (rd(top.{pn_(r[1])}, {r[2] + lo}, {n}) != v) '
                             f'{{ wr(top.{pn_(r[1])}, {r[2] + lo}, {n}, v); c = true; }}')
            L.append('    return c;')
            L.append('  }')
        # checkpoint cost probe (optimism feasibility): copy the model's whole state out
        # and back (the same bytes, so the model is unchanged)
        L += ['  void ckpt(uint64_t& bytes, double& save, double& restore) override {',
              '    auto* r = top.rootp; bytes = sizeof(*r); std::vector<char> b(bytes); const int N = 200;',
              '    uint64_t a = __rdtsc(); for (int i = 0; i < N; i++) { memcpy(b.data(), (void*)r, bytes); __asm__ volatile("" ::: "memory"); }',
              '    save = double(__rdtsc() - a) / N; a = __rdtsc();',
              '    for (int i = 0; i < N; i++) { memcpy((void*)r, b.data(), bytes); __asm__ volatile("" ::: "memory"); }',
              '    restore = double(__rdtsc() - a) / N; }']
        L += ['  bool step() override {', '    bool prog = false;', '    while (t < T) {']
        for li, lv in enumerate(levels):
            # phase li+1: combinational outputs of depth lv, once this step's messages of
            # the inputs they depend on have arrived
            here = [(j, ci, ch) for j, ci, ch in comb if ch["depth"] == lv]
            dep = sorted({i for i, (ci, _) in enumerate(ins) for _, _, och in here if ci in och["deps"]})
            L.append(f'      if (ph == {li + 1}) {{')
            L.append('        if (' + " || ".join(f"chg{ci}(t)" for _, ci, _ in here) + ') {')
            for i in dep:
                ci = ins[i][0]
                L += [f'          if (lh[{i}] <= t) {{ Chan& C = chan[{ci}]; const uint64_t pp = C.prod.load(std::memory_order_acquire);',
                      f'            const uint64_t c0 = cur[{i}];',
                      f'            while (cur[{i}] < pp) {{ const uint64_t* s = C.slot(cur[{i}]);',
                      f'              if ((int64_t)s[0] > t) break;',
                      f'              {{ const bool c_ = s[2] && apply{i}(s + 3); pend |= c_; if (prof) {{ imsg[{i}]++; ichg[{i}] += c_; }} }} lh[{i}] = (int64_t)s[1]; cur[{i}]++; }}',
                      f'            if (cur[{i}] != c0) C.cons.store(cur[{i}], std::memory_order_release);',
                      f'            if (lh[{i}] <= t) return prog; }}']
            L.append('          if (pend) { EV(1); pend = false; }')
            for j, ci, ch in here:
                L.append(f'          if (chg{ci}(t)) publish{j}(t);')
            L.append('        }')
            if li + 1 < len(levels):
                L += [f'        ph = {li + 2}; prog = true; continue;', '      }']
            else:
                L += ['        ph = 0; t++; prog = true; continue;', '      }']
        cond = " || ".join([f"t % r[{c}] == 0" for c in sorted(ev)] + [f"chg{ci}(t)" for _, ci, _ in comb]) or "false"
        L.append(f'      if (!({cond}) && !(dump && t % r[0] == 0)) {{ t++; continue; }}')
        for i, (ci, ch) in enumerate(ins):
            # (messages arrive in time order and the last one received says the channel
            # cannot change before lh: with lh >= t, nothing with c < t is outstanding)
            L += [f'      if (lh[{i}] < t) {{ Chan& C = chan[{ci}]; const uint64_t pp = C.prod.load(std::memory_order_acquire);',
                  f'        const uint64_t c0 = cur[{i}];',
                  f'        while (cur[{i}] < pp) {{ const uint64_t* s = C.slot(cur[{i}]);',
                  f'          if ((int64_t)s[0] >= t) break;',
                  f'          {{ const bool c_ = s[2] && apply{i}(s + 3); pend |= c_; if (prof) {{ imsg[{i}]++; ichg[{i}] += c_; }} }} lh[{i}] = (int64_t)s[1]; cur[{i}]++; }}',
                  f'        if (cur[{i}] != c0) C.cons.store(cur[{i}], std::memory_order_release);',
                  f'        if (lh[{i}] < t) return prog; }}']
        for j, (ci, ch) in enumerate(outs):
            # the consumer's position is re-read only when the ring looks full
            L.append(f'      if (chg{ci}(t) && pr[{j}] - cc[{j}] >= NR && pr[{j}] - (cc[{j}] = chan[{ci}].cons.load(std::memory_order_acquire)) >= NR) return prog;')
        # Evals: Verilator settles input changes before it processes a clock edge in the
        # same eval(), so boundary values (published before t) and, when nothing is
        # falling-edge sensitive, this time's primary-input changes share the clock-edge
        # eval. Inputs that change without a local clock edge stay pending until the next
        # eval, unless outputs must be published now.
        L += ['      if (dump && t % r[0] == 0 && ((t / r[0]) & 1)) { if (pend) { EV(2); pend = false; } record(); }',
              '      bool e = false, d = false, up = false;']
        if clocks:
            ck = pn_(clocks[0][1])
            L += ['      if (ckt && t % r[0] == 0 && ((t / r[0]) & 1) && ((t / r[0]) / 2) % ckt == 0) {',
                  '        std::vector<char> b_(sizeof(*top.rootp)); memcpy(b_.data(), (void*)top.rootp, b_.size());',
                  f'        const auto c0_ = top.{ck};',
                  f'        for (int k_ = 0; k_ < 3; k_++) {{ top.{ck} = 1; top.eval(); top.{ck} = 0; top.eval(); }}',
                  f'        if (!getenv("HDLPDES_CKPT_NORESTORE")) memcpy((void*)top.rootp, b_.data(), b_.size()); (void)c0_;',
                  '      }']
        for c, pn in clocks:
            cidx = self.clocks.index(c)
            L.append(f'      if (t % r[{cidx}] == 0) {{ top.{pn_(pn)} = (t / r[{cidx}]) & 1; e = true; up |= (t / r[{cidx}]) & 1; }}')
        inp = []
        for rr in rst:
            inp += ['      if (t % r[0] == 0 && !((t / r[0]) & 1)) {',
                    f'        const int rv = ((t / r[0]) >> 1) < rst0 ? {self.reset[1]} : {1 - self.reset[1]};',
                    f'        if (rv != rstv) {{ wr(top.{pn_(rr[1])}, {rr[2]}, 1, (uint64_t)rv); rstv = rv; d = true; }}',
                    '      }']
        bydom = collections.defaultdict(list)
        for rr in pis:
            bydom[self.dom[rr[4]]].append(rr)
        for dmn, rs in sorted(bydom.items()):
            inp.append(f'      if (t % r[{dmn}] == 0 && !((t / r[{dmn}]) & 1)) {{')
            inp.append(f'        const uint64_t cyc = (t / r[{dmn}]) >> 1;')
            for rr in rs:
                b0 = self.base[rr[4]] + rr[5]
                for lo in range(0, rr[3], 64):
                    n = min(64, rr[3] - lo)
                    inp.append(f'        wr(top.{pn_(rr[1])}, {rr[2] + lo}, {n}, bits({b0 + lo}, {n}, cyc));')
            inp += ['        d = true;', '      }']
        skip = getattr(self, "skipfall", {}).get(p)
        if skip:
            # nothing changed but the clocks falling: update the clocks' previous values
            # instead of running eval() (see _skip_fall)
            L += inp + ['      if (e && !up && !pend && !d) {'] + \
                [f'        top.rootp->__Vtrigprevexpr___TOP__{c}__0 = top.{c};' for c in skip] + \
                ['        if (prof) evn[3]++;', '      } else if (e) { if (up) EV(0); else EV(3); pend = d = false; }']
        elif not self.negedge:
            L += inp + ['      if (e) { if (up) EV(0); else EV(3); pend = d = false; }']
        else:
            L += ['      if (e) { if (up) EV(0); else EV(3); pend = false; }'] + inp
        L.append('      if (d) pend = true;')
        if plain:
            L.append('      if (pend && (' + " || ".join(f"chg{ci}(t)" for _, ci, _ in plain) +
                     ')) { EV(2); pend = false; }')
        for j, ci, ch in plain:
            L.append(f'      if (chg{ci}(t)) publish{j}(t);')
        if comb:
            L.append('      if (' + " || ".join(f"chg{ci}(t)" for _, ci, _ in comb) + ') { ph = 1; prog = true; continue; }')
        L += ['      t++; prog = true;', '    }', '    done = true; return true;', '  }']
        # record
        L.append('  void record() {')
        recpos = self._po_layout()
        for (pp, pn), _ in sorted(recpos.items(), key=lambda x: x[1]):
            if pp != p:
                continue
            w = self.width[(p, pn)]
            L.append(f'    for (unsigned b = 0; b < {w}; b++) po += (char)(\'0\' + (int)rd(top.{pn_(pn)}, b, 1));')
        L += ['  }', '};']
        return L

    # -----------------------------------------------------------------------------------
    def build(self):
        exe = os.path.join(self.dir, "Vsplit")
        deps = list(self.vfiles.values()) + [os.path.abspath(__file__)] + vr.sources(self.design)
        if fresh(exe, deps) and os.path.exists(exe):
            return exe
        objs = []
        for mn, vf in self.vfiles.items():
            md = os.path.join(self.dir, f"obj_{mn}")
            shutil.rmtree(md, ignore_errors=True)
            srcs = [vf] + (vr.sources(self.design) if self.mode == "rtl" else [])
            sh(["verilator", "--cc", "-O3", "--x-assign", "fast", "--x-initial", "fast", "--noassert",
                "-Wno-fatal", "-Wno-lint", "-Wno-style", "--top-module", mn, "--Mdir", md,
                "-CFLAGS", CFLAGS] + [f"+define+{x}" for x in vr.defines(self.design)] + srcs)
            sh(["make", "-s", "-C", md, "-f", f"V{mn}.mk", "-j", "4", f"V{mn}__ALL.a"])
            objs.append((md, os.path.join(md, f"V{mn}__ALL.a")))
        self.skipfall = {}
        if os.environ.get("HDLPDES_NO_SKIPFALL") is None:
            for p, mn in self.cls.items():
                hdr = open(os.path.join(self.dir, f"obj_{mn}", f"V{mn}___024root.h")).read()
                self.skipfall[p] = self._skip_fall(p, hdr)
        cpp = os.path.join(self.dir, "runtime.cpp")
        open(cpp, "w").write(self.runtime())
        rt = os.path.join(self.dir, "vlrt")
        os.makedirs(rt, exist_ok=True)
        inc = ["-I", VINC, "-I", os.path.join(VINC, "vltstd")]
        vobjs = []
        for src in ("verilated.cpp", "verilated_threads.cpp"):
            o = os.path.join(rt, src.replace(".cpp", ".o"))
            if not os.path.exists(o):
                sh(["g++", "-std=c++20", "-O2", "-c", os.path.join(VINC, src), "-o", o] + inc)
            vobjs.append(o)
        cmd = ["g++", "-std=c++20", "-O2", "-march=native", "-pthread", cpp, "-o", exe] + inc
        for md, _ in objs:
            cmd += ["-I", md]
        cmd += [a for _, a in objs] + vobjs + ["-latomic"]
        sh(cmd)
        return exe


def run(exe, cycles, seed=1, po=None, threads=1, ratios=()):
    out = sh([exe, str(cycles), str(seed), po or "-", str(threads)] + list(ratios))
    return json.loads(out.strip().splitlines()[-1])


def profile(sp, cycles, ratios, threads=1):
    """Per-partition eval() cost (TSC cycles per simulated cycle) from an instrumented run."""
    exe = sp.build()
    args = [exe, str(cycles), "1", "-", str(threads)] + list(vr.ratio_args(sp.design, ratios))
    out = subprocess.run(args, capture_output=True, text=True, check=True,
                         env=dict(os.environ, HDLPDES_PROF="1")).stdout.strip().splitlines()
    pr = next(json.loads(l)["prof"] for l in out if l.startswith('{"prof"'))
    p2 = next(json.loads(l)["prof2"] for l in out if l.startswith('{"prof2"'))
    res = json.loads(out[-1])
    tot = sum(r[0] + r[2] + r[4] + r[6] for r in pr)
    rows = []
    for p, r in enumerate(pr):
        c = r[0] + r[2] + r[4] + r[6]
        rows.append({"p": p, "tsc_per_cycle": c / cycles, "share": c / max(1, tot), "edge": r[0] / cycles,
                     "fall": r[6] / cycles, "comb": r[2] / cycles, "inputs": r[4] / cycles,
                     "evals_per_cycle": (r[1] + r[3] + r[5] + r[7]) / cycles,
                     "idle": p2[p]["idle"] / cycles if threads >= sp.k else None,
                     "state_bytes": p2[p]["state_bytes"], "save_tsc": p2[p]["save_tsc"],
                     "restore_tsc": p2[p]["restore_tsc"],
                     # per input channel: [channel, messages, messages that changed a value]
                     "inputs_activity": p2[p]["in"]})
    if getattr(sp, "unit_part", None):
        # feedback for tools/costs.py (provider fb): measured cost of each partition's units
        with open(os.path.join(BUILD, sp.design, "feedback.jsonl"), "a") as f:
            f.write(json.dumps({"split": os.path.basename(sp.dir), "threads": threads, "cycles": cycles,
                                "units": sp.unit_part, "tsc": [r["tsc_per_cycle"] for r in rows]}) + "\n")
    return rows, res


def xcheck(sp, cycles, seed, ratios, threads):
    exe, ref = sp.build(), vr.build(sp.design, 1)
    ra = vr.ratio_args(sp.design, ratios)
    ok = True
    with tempfile.TemporaryDirectory() as td:
        pv = os.path.join(td, "v.po")
        vr.run(ref, cycles, seed, pv, ra)
        a = open(pv).read().splitlines()
        for th in threads:
            ps = os.path.join(td, f"s{th}.po")
            run(exe, cycles, seed, ps, th, ra)
            b = open(ps).read().splitlines()
            bad = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
            good = not bad and len(a) == len(b)
            ok &= good
            print(f"{sp.design} [{os.path.basename(sp.dir)}, {sp.k} part]{' [' + ratios + ']' if ratios else ''}: "
                  f"{th} thread(s) vs monolithic verilator, {min(len(a), len(b))} cycles: "
                  f"{'MATCH' if good else f'{len(bad)} mismatching cycles, first {bad[:3]}'}", flush=True)
    return ok


def bench(sp, threads, target, reps, ratios, mono=True):
    ra = vr.ratio_args(sp.design, ratios)
    exe = sp.build()
    m1 = vr.build(sp.design, 1)
    probe = vr.run(m1, 2000, ratios=ra)
    cycles = max(2000, int(target * 2000 / max(probe["wall_sec"], 1e-6)))
    rows = []

    def row(kind, th, res):
        w = statistics.median(x["wall_sec"] for x in res)
        rows.append({"design": sp.design, "partition": os.path.basename(sp.dir), "k": sp.k, "kind": kind,
                     "flow": sp.mode, "classes": sp.nclasses,
                     "threads": th, "cycles": cycles, "wall": w, "cycles_per_sec": cycles / w,
                     "messages": res[0].get("messages"), "ratios": ratios})
    if mono:
        row("verilator", 1, [vr.run(m1, cycles, ratios=ra) for _ in range(reps)])
        for th in threads:
            if th > 1:
                m = vr.build(sp.design, th)
                row("verilator", th, [vr.run(m, cycles, ratios=ra) for _ in range(reps)])
    for th in threads:
        if th <= sp.k:
            row("gsplit", th, [run(exe, cycles, threads=th, ratios=ra) for _ in range(reps)])
    base = rows[0]["cycles_per_sec"]
    for r in rows:
        r["speedup_vs_verilator1"] = r["cycles_per_sec"] / base
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["xcheck", "bench", "info", "profile"])
    ap.add_argument("design")
    ap.add_argument("partition")
    ap.add_argument("cycles", nargs="?", type=int, default=2000)
    ap.add_argument("seed", nargs="?", type=int, default=1)
    ap.add_argument("--threads", default=None)
    ap.add_argument("--target-sec", type=float, default=0.7)
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--clock-ratio", default="")
    ap.add_argument("--tag")
    ap.add_argument("--no-replicate", action="store_true", help="rtl flow: keep glue where the partition put it")
    ap.add_argument("--expand-comb", action="store_true",
                    help="instance flow: expand / duplicate unit instances with combinational paths between "
                         "partitions instead of running those paths in combinational phases (on Rocket this "
                         "costs more than the phases it removes; see docs/ROADMAP.md)")
    ap.add_argument("--dup-max", type=float, default=2.0,
                    help="with --expand-comb: duplicate an instance with combinational paths between partitions "
                         "only if it costs at most this percentage of the design (static cost)")
    ap.add_argument("--flow", choices=["auto", "rtl", "netlist"], default="auto",
                    help="rtl: whole module instances compiled from source; netlist: flat word-level netlist; "
                         "auto (default): rtl unless the partition splits a leaf module")
    ap.add_argument("--no-mono", action="store_true", help="bench: skip the monolithic Verilator rows")
    ap.add_argument("--out")
    a = ap.parse_args()
    sp = Split(a.design, a.partition, a.tag, a.flow, not a.no_replicate, a.expand_comb, a.dup_max / 100)
    print(sp.describe(), flush=True)
    if sp.comb_through:
        sys.exit(2)
    th = [int(x) for x in a.threads.split(",")] if a.threads else sorted({1, sp.k})
    if a.mode == "info":
        return
    if a.mode == "xcheck":
        sys.exit(0 if xcheck(sp, a.cycles, a.seed, a.clock_ratio, th) else 1)
    if a.mode == "profile":
        pth = min(th[-1], sp.k)
        rows, res = profile(sp, a.cycles, a.clock_ratio, pth)
        print(f"{pth} thread(s), {res['cycles']} cycles, {res['cycles'] / res['wall_sec']:,.0f} cycles/s (instrumented)")
        for r in rows:
            print(f"  p{r['p']}: {r['tsc_per_cycle']:>10,.0f} TSC/cycle ({100 * r['share']:4.1f}%): edge {r['edge']:,.0f}, "
                  f"fall {r['fall']:,.0f}, comb phase {r['comb']:,.0f}, inputs {r['inputs']:,.0f}; {r['evals_per_cycle']:.2f} evals/cycle"
                  + (f"; idle {r['idle']:,.0f}" if r["idle"] is not None else ""))
            act = [(ci, m, c) for ci, m, c in r["inputs_activity"] if m]
            chg = sum(c for _, _, c in act) / max(1, sum(m for _, m, _ in act))
            print(f"      state {r['state_bytes'] / 1024:,.0f} KiB, checkpoint save {r['save_tsc']:,.0f} / restore "
                  f"{r['restore_tsc']:,.0f} TSC; inputs: {len(act)} channels, {100 * chg:.1f}% of messages change a value"
                  + "".join(f"\n        ch{ci} p{sp.chans[ci]['src']} d{sp.chans[ci]['depth']} {sp.chans[ci]['bits']}b: "
                            f"{100 * c / m:.1f}%" for ci, m, c in act))
        if a.out:
            with open(a.out, "a") as f:
                f.write(json.dumps({"design": sp.design, "partition": os.path.basename(sp.dir), "kind": "profile",
                                    "rows": rows}) + "\n")
        return
    for r in bench(sp, th, a.target_sec, a.reps, a.clock_ratio, not a.no_mono):
        print(f"{r['design']} [{r['partition']}] {r['kind']:9s} threads={r['threads']}: "
              f"{r['cycles_per_sec']:>12,.0f} cycles/s ({r['speedup_vs_verilator1']:.2f}x)"
              + (f"  msgs/cycle {r['messages'] / r['cycles']:.2f}" if r["kind"] == "gsplit" else ""))
        if a.out:
            with open(a.out, "a") as f:
                f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
